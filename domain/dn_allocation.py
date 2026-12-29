"""出库分配规划（纯函数）。

把"从哪些库位各拣多少、剩多少转欠货"这件事，从 440 行的视图里单独抽出来。
抽出来的理由不是"代码长"，而是：这段逻辑**决定了拣货员去哪里拿货**，
一旦算错，现场会白跑、账面还会给出一个看起来合理的数字。

规则（逆向自现有实现，行为保持一致）：
- 按库位顺序依次取，直到满足需求量或库位取尽；
- 单个库位可拣量 = 在库量 - 已被其它单据预占的拣货量；
- 需求超过可拣总量时，剩余转为欠货（back order），不报错。

与旧实现的差别：本函数**只做计算，不改任何数据**。旧实现边算边改，
导致"算到一半失败"时数据已经动了一半。
"""

from dataclasses import dataclass

__all__ = ["BinStock", "PlanLine", "PickLine", "plan_line"]


@dataclass(frozen=True)
class BinStock:
    """某库位某商品的可用情况。"""

    bin_name: str
    on_hand: int      # 该库位在库数量
    picked: int = 0   # 已被其它单据占用的拣货量
    order: int = 0    # 库位顺序（越小越先取），由调用方按业务规则给

    @property
    def free(self) -> int:
        return max(int(self.on_hand) - int(self.picked), 0)


@dataclass(frozen=True)
class PickLine:
    bin_name: str
    qty: int


@dataclass(frozen=True)
class PlanLine:
    goods_code: str
    requested: int
    picks: tuple[PickLine, ...]
    backorder_qty: int

    @property
    def picked_qty(self) -> int:
        return sum(p.qty for p in self.picks)


def plan_line(goods_code: str, requested: int, bins: list[BinStock]) -> PlanLine:
    """为单个明细行规划拣货库位。

    :param bins: 候选库位（调用方负责过滤掉不可用库位，例如冻结/待检/损坏）
    :raises ValueError: 需求量为非正数
    """
    requested = int(requested)
    if requested <= 0:
        raise ValueError("拣货需求必须为正数")

    remaining = requested
    picks: list[PickLine] = []
    for stock in sorted(bins, key=lambda b: (b.order, b.bin_name)):
        if remaining <= 0:
            break
        free = stock.free
        if free <= 0:
            continue
        take = min(remaining, free)
        picks.append(PickLine(bin_name=stock.bin_name, qty=take))
        remaining -= take

    return PlanLine(
        goods_code=str(goods_code),
        requested=requested,
        picks=tuple(picks),
        backorder_qty=max(remaining, 0),
    )

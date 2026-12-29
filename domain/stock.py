"""库存状态词汇与转移值对象（纯逻辑，无框架依赖）。

两条与业务强相关的约定，写在这里而不是散在代码里：

1. **质量状态与业务锁定状态是正交的**。
   「冻结一个不合格批次」这种合法状态，用单一枚举表达不了，所以拆两维。

2. **位置由库位表达，不另设状态**。
   在途、待检区、分拣区都用虚拟库位；因此"可用"= 物理库位 + 合格 + 自由，
   三个条件同时成立，不需要任何减法，也不存在"忘了减掉某个字段"。

转移是**成对**的：从 (库位, 质量, 锁定) 出，到 (库位, 质量, 锁定) 进，数量相等。
"""

from dataclasses import dataclass
from enum import Enum


class QualityState(str, Enum):
    GOOD = "GOOD"          # 合格
    QC = "QC"              # 待检
    REJECT = "REJECT"      # 不合格 / 残损


class BusinessState(str, Enum):
    FREE = "FREE"          # 可用
    HOLD = "HOLD"          # 冻结（质量疑问、召回、待处理）
    LOCKED = "LOCKED"      # 系统锁定（盘点中、超期停销）


@dataclass(frozen=True)
class StockRef:
    """库存位置标识：一个库位里的一种状态。"""

    warehouse_id: int
    bin_id: int
    sku_id: int
    batch_id: int | None
    quality: QualityState
    business: BusinessState

    def as_tuple(self) -> tuple:
        return (
            self.warehouse_id,
            self.bin_id,
            self.sku_id,
            self.batch_id,
            self.quality.value,
            self.business.value,
        )


@dataclass(frozen=True)
class Transfer:
    """一次库存变动：从 src 出、进 dst，数量相等。

    `src` 或 `dst` 允许有一端为 None，表示与"外部"交换：
    - `src=None`：外部来源（期初结转、盘盈、退货入库）；
    - `dst=None`：对外发出（出库交付、报废销毁、盘亏）。
    两端同时为 None 没有意义；两端都存在时，商品与仓库必须一致。
    """

    src: StockRef | None
    dst: StockRef | None
    qty: int

    def __post_init__(self) -> None:
        if int(self.qty) <= 0:
            raise ValueError("转移数量必须为正整数")
        if self.src is None and self.dst is None:
            raise ValueError("来源与去向不能同时为空")
        if self.src is None or self.dst is None:
            return
        if self.src.as_tuple() == self.dst.as_tuple():
            raise ValueError("转移前后位置相同，没有意义")
        if self.src.sku_id != self.dst.sku_id:
            raise ValueError("转移不能改变商品：那是拆并/替换业务，不是库存移动")
        if self.src.warehouse_id != self.dst.warehouse_id:
            raise ValueError("跨仓转移应走调拨单据，不能当作库内转移")

    @property
    def qty_int(self) -> int:
        return int(self.qty)

    @property
    def is_inbound(self) -> bool:
        """外部来源：只有进、没有出。"""
        return self.src is None

    @property
    def is_outbound(self) -> bool:
        """对外发出：只有出、没有进。"""
        return self.dst is None

    @property
    def anchor(self) -> StockRef:
        """用于取仓库/商品/批次的一方（进优先）。"""
        ref = self.dst or self.src
        assert ref is not None
        return ref

"""分拣入库的规则计算（纯函数，无框架依赖）。

原实现把同一套规则在 `asn/views.py` 的 create 与 update 里各写了一遍，
分 shortage / equal / overage / 全缺 四个分支，共约 140 行。整理后发现四支可归并为一条：

    缺口 shortage = max(期望 - 实收, 0)
    溢余 overage  = max(实收 - 期望, 0)
    待分拣桶 pre_sort 减「期望」、已分拣桶 sorted 加「实收」
    总数量 goods_qty 的变动 = overage - shortage
    成本变动 = (overage - shortage) × 单位成本

唯一例外：实收为 0 时，明细成本被**置为零**（绝对值），而不是按差值递减。
这一条与上面公式在"明细成本已被改动过"的情况下结果不同，故单独保留，
并用 FULL_SHORT 标记出来——它是历史行为，不是我们新定的规则。
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class SortDecision:
    """一次分拣对明细与库存的影响（不含任何数据库操作）。"""

    shortage: int          # 缺口数量
    overage: int           # 溢余数量
    detail_status: int     # 明细应进入的状态：4 已分拣 / 5 关闭（实收为 0）
    new_detail_cost: float # 明细成本的目标值
    total_cost_delta: float# 单据总成本的增量
    goods_qty_delta: int   # 库存总数量增量
    pre_sort_delta: int    # 待分拣桶增量（恒为 -期望）
    sorted_delta: int      # 已分拣桶增量（恒为 +实收）
    fully_short: bool      # 是否"全缺"（实收为 0）


def decide(expected: int, actual: int, unit_cost: float, detail_cost: float) -> SortDecision:
    """按历史规则计算一次分拣的结果。

    :param expected: 明细期望数量（goods_qty）
    :param actual: 实收数量（goods_actual_qty）
    :param unit_cost: 商品单位成本（goods.goods_cost）
    :param detail_cost: 明细当前成本（asn_detail.goods_cost）
    """
    expected = int(expected)
    actual = int(actual)
    if expected < 0:
        raise ValueError("期望数量不能为负")
    if actual < 0:
        raise ValueError("实收数量不能为负")

    unit_cost = float(unit_cost)
    detail_cost = float(detail_cost)

    shortage = expected - actual if expected > actual else 0
    overage = actual - expected if actual > expected else 0

    if actual == 0:
        # 历史行为：明细成本直接清零，不走差值
        new_detail_cost = 0.0
        total_cost_delta = -expected * unit_cost
        detail_status = 5
        fully_short = True
    else:
        new_detail_cost = detail_cost + (overage - shortage) * unit_cost
        total_cost_delta = (overage - shortage) * unit_cost
        detail_status = 4
        fully_short = False

    return SortDecision(
        shortage=shortage,
        overage=overage,
        detail_status=detail_status,
        new_detail_cost=new_detail_cost,
        total_cost_delta=total_cost_delta,
        goods_qty_delta=overage - shortage,
        pre_sort_delta=-expected,
        sorted_delta=actual,
        fully_short=fully_short,
    )

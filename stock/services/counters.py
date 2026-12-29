"""旧计数器（stocklist）的统一调整入口。

为什么需要它：视图里散落着 `goods_qty_change = stocklist.objects.filter(...)` 然后直接
`goods_qty_change.goods_qty -= x` 的写法。当库存行不存在时，`goods_qty_change` 是 `None`，
于是抛 `AttributeError` —— 前端看到的是 500，日志里是一句"NoneType has no attribute"，
和业务毫无关系。

本模块把这类操作收成三个约束：
1. 行不存在时**创建**（而不是崩）；
2. 结果为负时**报错**（而不是悄悄变成负数或截断为 0）；
3. 只允许改白名单字段，避免"顺手改了个没想到的字段"。

注意：这是**过渡期工具**。旧字段最终会被账本取代，新功能不应再往这里加字段。
"""

from stock.models import StockListModel as StockList

from domain.errors import PreconditionFailed

__all__ = ["ADJUSTABLE_FIELDS", "adjust_counters", "ensure_row"]

# 允许通过本模块调整的字段（旧系统的库存计数）
# 与 StockListModel 的计数字段一一对应（含 asn 三段：到货/预装/预分拣）
ADJUSTABLE_FIELDS = frozenset({
    "goods_qty", "onhand_stock", "can_order_stock", "ordered_stock",
    "inspect_stock", "hold_stock", "damage_stock", "asn_stock", "dn_stock",
    "pre_load_stock", "pre_sort_stock", "sorted_stock", "pick_stock",
    "picked_stock", "back_order_stock",
})


def ensure_row(tenant_id: str, goods_code: str, goods_desc: str = "") -> StockList:
    """取库存行；没有就建一行（很多流程假定它存在，实际并不）。"""
    row = StockList.objects.filter(openid=tenant_id, goods_code=str(goods_code)).first()
    if row is not None:
        return row
    return StockList.objects.create(
        openid=tenant_id, goods_code=str(goods_code), goods_desc=goods_desc,
    )


def adjust_counters(
    *, tenant_id: str, goods_code: str, goods_desc: str = "", **deltas: int
) -> StockList:
    """按增量调整计数；任一结果为负则整体拒绝。

    :raises PreconditionFailed: 字段不在白名单，或调整后为负
    """
    unknown = set(deltas) - ADJUSTABLE_FIELDS
    if unknown:
        raise PreconditionFailed(f"不可调整的字段: {sorted(unknown)}")

    row = ensure_row(tenant_id, goods_code, goods_desc)
    changed = []
    for field, delta in deltas.items():
        current = int(getattr(row, field) or 0)
        new_value = current + int(delta)
        if new_value < 0:
            raise PreconditionFailed(
                f"{goods_code}.{field} 调整后为负：{current} {delta:+d} = {new_value}"
            )
        setattr(row, field, new_value)
        changed.append(field)

    if changed:
        row.save(update_fields=changed + ["update_time"])
    return row

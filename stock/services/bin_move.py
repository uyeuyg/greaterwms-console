"""库内移库的桶变化（纯函数）。

库位属性决定库存落在哪个桶：Normal→可用、Inspection→待检、Holding→冻结、Damage→不良。
移库就是从「原属性的桶」扣、往「目标属性的桶」加，**总在库不变**。

旧实现在视图里按"原属性 × 目标属性"写了十几个分支，每个分支三行赋值。
这类写法的问题是：写漏一个组合没人发现，而且同属性之间的移动会扣两次。

本函数只做计算，返回各桶的增量；数量守恒由测试穷举 16 种组合验证。
"""

from dataclasses import dataclass

__all__ = ["BUCKET_OF", "BIN_PROPERTIES", "BucketMove", "plan_bucket_move"]

BIN_PROPERTIES = ("Normal", "Inspection", "Holding", "Damage")

# 库位属性 -> 旧库存计数字段（与上架/对账共用一份，见 domain/buckets.py）
from domain.buckets import BIN_PROPERTY_TO_FIELD as BUCKET_OF


@dataclass(frozen=True)
class BucketMove:
    from_property: str
    to_property: str
    qty: int

    @property
    def deltas(self) -> dict[str, int]:
        """各字段的增量；同属性移动为空（原地不动，不该产生任何变化）。"""
        if self.from_property == self.to_property:
            return {}
        src = BUCKET_OF[self.from_property]
        dst = BUCKET_OF[self.to_property]
        return {src: -self.qty, dst: self.qty}

    @property
    def is_noop(self) -> bool:
        return self.from_property == self.to_property

    @property
    def net(self) -> int:
        """增量代数和。恒为 0——移库不改变总在库，这一条是守恒检查。"""
        return sum(self.deltas.values())


def plan_bucket_move(from_property: str, to_property: str, qty: int) -> BucketMove:
    """校验并生成移库的桶变化。

    :raises ValueError: 属性不认识、数量非正
    """
    for p in (from_property, to_property):
        if p not in BUCKET_OF:
            raise ValueError(f"未知库位属性: {p!r}（应为 {BIN_PROPERTIES} 之一）")
    qty = int(qty)
    if qty <= 0:
        raise ValueError("移库数量必须为正")
    return BucketMove(from_property=from_property, to_property=to_property, qty=qty)

"""签收分类（纯函数）。

旧实现把"是否有破损"和"多收/少收/平收"写成 6 个几乎相同的分支，
每个分支重复三行赋值。这类重复的危险不在啰嗦，而在于**六份里改漏一份**
就会出现"有破损时算多收、无破损时算平收"这种自相矛盾。

这里压成一个函数，并显式定义各字段的关系：

    实收 actual = 应到 intransit + 多收 more - 少收 shortage
    破损 damage 是实收中的一个子集（破损品也收到了，只是不能用）

因此 more 与 shortage 不能同时为正；破损不影响多收/少收的计算，
它是**质量维度**，不是**数量维度**。
"""

from dataclasses import dataclass

__all__ = ["ReceiptResult", "classify_receipt"]


@dataclass(frozen=True)
class ReceiptResult:
    intransit: int
    actual: int
    damage: int
    more: int
    shortage: int

    @property
    def kind(self) -> str:
        if self.more > 0:
            return "more"
        if self.shortage > 0:
            return "short"
        return "exact"

    @property
    def net(self) -> int:
        """净差异：正为多收，负为少收。"""
        return self.more - self.shortage


def classify_receipt(intransit: int, actual: int, damage: int) -> ReceiptResult:
    """按应到/实收/破损算出多收与少收。

    :raises ValueError: 任一数量为负，或破损数超过实收数
    """
    intransit, actual, damage = int(intransit), int(actual), int(damage)
    if intransit < 0 or actual < 0 or damage < 0:
        raise ValueError("签收数量不能为负")
    if damage > actual:
        raise ValueError(f"破损数 {damage} 不能超过实收数 {actual}")

    more = max(actual - intransit, 0)
    shortage = max(intransit - actual, 0)
    return ReceiptResult(intransit=intransit, actual=actual, damage=damage,
                         more=more, shortage=shortage)

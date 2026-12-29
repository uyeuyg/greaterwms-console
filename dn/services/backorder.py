"""欠货量：从明细重算，而不是增量维护。

原代码里 `back_order_stock` 有两种写法并存——一处绝对赋值、一处累加（N2）。
追问"该用哪种"其实问错了：**欠货量是明细的函数**，可以随时算出来。

    欠货量(商品) = Σ 未删除、back_order_label=True 的明细行数量

因此本模块不维护增量，而是重算。好处：

- 不存在"漏加一笔就永久偏移"；
- 改单、删除、拆分都不需要各自记得调整计数——改完明细，重算一次即可；
- 对账时可以直接验证"计数 == 明细之和"，这条本身就是不变量。
"""

from dataclasses import dataclass

from django.db.models import Sum

from dn.models import DnDetailModel
from stock.models import StockListModel as StockList

__all__ = ["BackorderDiff", "backorder_diffs", "backorder_total", "recompute_backorder"]


def backorder_total(tenant_id: str, goods_code: str) -> int:
    """按明细算出该商品的欠货总量（事实值）。"""
    total = (
        DnDetailModel.objects.filter(
            openid=tenant_id, goods_code=str(goods_code),
            back_order_label=True, is_delete=False,
        ).aggregate(total=Sum("goods_qty"))["total"]
        or 0
    )
    return int(total)


def recompute_backorder(tenant_id: str, goods_code: str) -> int:
    """把旧计数刷新成事实值；返回刷新后的欠货总量。

    库存行不存在时直接跳过（没有欠货就不该凭空造一行库存）。
    """
    stock = StockList.objects.filter(
        openid=tenant_id, goods_code=str(goods_code)
    ).first()
    if stock is None:
        return 0

    value = backorder_total(tenant_id, goods_code)
    if int(stock.back_order_stock or 0) != value:
        stock.back_order_stock = value
        stock.save(update_fields=["back_order_stock", "update_time"])
    return value


@dataclass(frozen=True)
class BackorderDiff:
    """欠货计数与明细事实不一致。"""

    goods_code: str
    expected: int
    actual: int

    @property
    def delta(self) -> int:
        return self.actual - self.expected


def backorder_diffs(tenant_id: str, stocklist_model) -> list[BackorderDiff]:
    """第四层对账：`back_order_stock` 是否等于未删除欠货明细之和。

    这层能发现"计数漂移"——它不会立刻让盘点不平，但会让采购看到的欠货量是错的，
    进而订错货。属于"数字看着正常、含义已经错了"的典型。
    """
    expected = {
        row["goods_code"]: int(row["total"] or 0)
        for row in (
            DnDetailModel.objects.filter(
                openid=tenant_id, back_order_label=True, is_delete=False
            ).values("goods_code").annotate(total=Sum("goods_qty"))
        )
    }
    actual = {
        row["goods_code"]: int(row["back_order_stock"] or 0)
        for row in stocklist_model.objects.filter(openid=tenant_id).values(
            "goods_code", "back_order_stock"
        )
    }

    diffs: list[BackorderDiff] = []
    for code in set(expected) | {c for c, v in actual.items() if v}:
        exp = expected.get(code, 0)
        act = actual.get(code, 0)
        if exp != act:
            diffs.append(BackorderDiff(goods_code=code, expected=exp, actual=act))
    return sorted(diffs, key=lambda d: d.goods_code)

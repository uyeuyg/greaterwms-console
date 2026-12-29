"""入库账本前置的测试夹具（供 core/tests 下几个 API 用例共用）。

为什么单独抽出来：入库的账本状态是一条链
（在途 → 待卸 → 待分拣 → 已分拣），每个用例需要"上一步已入账"的起点。
写三遍必然有一处漏字段，而漏了的表现是 `PreconditionFailed`，不是断言失败——
很容易被误当成"被测代码有 bug"。
"""

from asn.services.inbound_ledger import (
    record_arrive,
    record_order,
    record_sort_start,
)
from goods.models import ListModel as GoodsModel
from warehouse.models import ListModel as WarehouseModel

__all__ = ["ensure_goods_and_warehouse", "seed_ledger_chain"]

_STAGES = {
    "asn": [record_order],
    "pre_load": [record_order, record_arrive],
    "pre_sort": [record_order, record_arrive, record_sort_start],
}


def ensure_goods_and_warehouse(tenant: str, goods_code: str = "G1",
                               goods_desc: str = "螺丝") -> None:
    GoodsModel.objects.get_or_create(
        openid=tenant, goods_code=goods_code,
        defaults=dict(goods_desc=goods_desc, creater="t", bar_code=""),
    )
    WarehouseModel.objects.get_or_create(
        openid=tenant, warehouse_name="仓",
        defaults=dict(warehouse_city="", warehouse_address="", warehouse_contact="",
                      warehouse_manager="", creater="t"),
    )


def seed_ledger_chain(*, tenant: str, goods_code: str, qty: int, doc_no: str,
                      line_no: int, upto: str = "asn") -> None:
    """把账本推到指定阶段（不含该阶段之后）。"""
    for fn in _STAGES[upto]:
        fn(tenant_id=tenant, goods_code=goods_code, qty=qty, doc_no=doc_no,
           line_no=line_no, operator_id="t")

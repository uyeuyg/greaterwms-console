"""回收站「复制为新草稿」：有明细的单据不能直接复活，只能复制成一张新草稿。

## 为什么走接口而不是复制行

原单删除时旧计数与账本都已回滚。把明细行直接 `bulk_create` 到新单，计数（asn_stock/dn_stock…）
与账本（ASN 阶段余额）都不会动 → 层1 立刻报差异。
所以复制 = **新单号建头 + 逐行调明细接口**（与真人建单完全同一条路），
计数与账本由接口同步。新单号为分配器新发的号，不复用旧号。
"""

from __future__ import annotations

from asn.models import AsnDetailModel, AsnListModel
from core.ai.inproc import InProcessHttp
from core.models import OpsLog
from core.services.doc_number import next_doc_code
from dn.models import DnDetailModel, DnListModel

__all__ = ["copy_as_new_draft"]


def _fail(msg: str) -> None:
    raise ValueError(msg)


def _cleanup_new_doc(http: InProcessHttp, kind: str, code: str) -> None:
    """复制中途失败时删掉刚建的新单头（尽力而为；清理失败不掩盖原始错误）。"""
    try:
        if kind == "dn":
            row = DnListModel.objects.filter(dn_code=code).first()
            if row:
                http.request("DELETE", f"/dn/list/{row.pk}/", None)
        else:
            row = AsnListModel.objects.filter(asn_code=code).first()
            if row:
                http.request("DELETE", f"/asn/list/{row.pk}/", None)
    except Exception:  # noqa: BLE001 - 清理失败不能顶掉原始失败原因
        pass


def copy_as_new_draft(tenant: str, kind: str, code: str, staff_id: str | int) -> dict:
    """复制回收站里的单为新草稿。返回 {new_code, lines}；失败抛 ValueError（人话）。"""
    kind = (kind or "asn").lower()
    http = InProcessHttp(tenant, staff_id)

    if kind == "dn":
        doc = DnListModel.objects.filter(openid=tenant, dn_code=code, is_delete=True).first()
        # 删除单据时明细也一起软删了：复制要连已删明细一起取
        lines = list(DnDetailModel.objects.filter(openid=tenant, dn_code=code))
        if doc is None:
            _fail("回收站里没有这张出库单")
        if not lines:
            _fail("这张单没有明细，直接恢复即可，不需要复制")
        new_code = next_doc_code(tenant, "DN")
        st, body = http.request("POST", f"/dn/list/?custom_dn={new_code}", {
            "dn_code": new_code, "customer": doc.customer, "creater": str(staff_id)})
        if st >= 400:
            _fail(f"建新出库单失败：{str(body)[:120]}")
        st, body = http.request("POST", "/dn/detail/", {
            "dn_code": new_code, "customer": doc.customer,
            "goods_code": [x.goods_code for x in lines],
            "goods_qty": [int(x.goods_qty or 0) for x in lines]})
        if st >= 400:
            _cleanup_new_doc(http, "dn", new_code)
            _fail(f"复制出库明细失败（已清理新单）：{str(body)[:120]}")
        doc_type = "dn"
    else:
        doc = AsnListModel.objects.filter(openid=tenant, asn_code=code, is_delete=True).first()
        lines = list(AsnDetailModel.objects.filter(openid=tenant, asn_code=code))
        if doc is None:
            _fail("回收站里没有这张入库单")
        if not lines:
            _fail("这张单没有明细，直接恢复即可，不需要复制")
        new_code = next_doc_code(tenant, "ASN")
        st, body = http.request("POST", f"/asn/list/?custom_asn={new_code}", {
            "asn_code": new_code, "supplier": doc.supplier, "creater": str(staff_id)})
        if st >= 400:
            _fail(f"建新入库单失败：{str(body)[:120]}")
        st, body = http.request("POST", "/asn/detail/", {
            "asn_code": new_code, "supplier": doc.supplier,
            "goods_code": [x.goods_code for x in lines],
            "goods_qty": [int(x.goods_qty or 0) for x in lines]})
        if st >= 400:
            _cleanup_new_doc(http, "asn", new_code)
            _fail(f"复制入库明细失败（已清理新单）：{str(body)[:120]}")
        doc_type = "asn"

    OpsLog.objects.create(
        tenant_id=tenant, action="manual_fix", operator_id=str(staff_id),
        note=f"回收站复制为新草稿：{code} -> {new_code}（{len(lines)} 行）"[:255],
        payload={"kind": "recycle_copy", "type": doc_type, "from": code, "to": new_code},
    )
    return {"new_code": new_code, "lines": len(lines)}

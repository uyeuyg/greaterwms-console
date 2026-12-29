"""把分拣结果落到数据库（库存桶、明细、单据成本）。

调用方负责事务边界；本模块只做一件事：读-判-写，任何一步不满足就抛
PreconditionFailed 让整个事务回滚。
"""

from asn.models import AsnDetailModel
from domain.errors import PreconditionFailed
from domain.sorting import SortDecision, decide
from .inbound_ledger import record_sort_settle
from goods.models import ListModel as goods
from stock.models import StockListModel as stocklist

__all__ = ["apply_sorting"]


def _to_int(value, field: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise PreconditionFailed(f"{field} 必须是整数，收到 {value!r}") from None


def apply_sorting(*, tenant_id: str, doc, lines, supplier=None) -> list[dict]:
    """按实收数量结算每一行分拣。

    :param tenant_id: 租户键（即 openid）
    :param doc: ASN 单头对象（调用方已确认其状态为 3）
    :param lines: [{"goods_code": str, "goods_actual_qty": int}, ...]
    :param supplier: 若给出，则只匹配该供应商的明细
    :returns: 每行的结算摘要（供测试与后续审计使用）
    """
    results: list[dict] = []

    for raw in lines or []:
        code = str(raw.get("goods_code") or "")
        if not code:
            raise PreconditionFailed("分拣明细缺少商品编码")

        actual = _to_int(raw.get("goods_actual_qty"), f"实收数量({code})")
        if actual < 0:
            raise PreconditionFailed(f"实收数量不能为负: {code} 收到 {actual}")

        filters = dict(
            openid=tenant_id, asn_code=doc.asn_code, goods_code=code,
            asn_status=3, is_delete=False,
        )
        if supplier:
            filters["supplier"] = str(supplier)

        detail = AsnDetailModel.objects.select_for_update().filter(**filters).first()
        if detail is None:
            raise PreconditionFailed(f"待分拣明细不存在或已处理: {code}")

        goods_detail = goods.objects.filter(
            openid=tenant_id, goods_code=code, is_delete=False
        ).first()
        if goods_detail is None:
            raise PreconditionFailed(f"商品主数据不存在: {code}")

        stock = stocklist.objects.select_for_update().filter(
            openid=tenant_id, goods_code=code
        ).first()
        if stock is None:
            raise PreconditionFailed(f"库存记录不存在: {code}")

        decision: SortDecision = decide(
            expected=detail.goods_qty,
            actual=actual,
            unit_cost=goods_detail.goods_cost,
            detail_cost=detail.goods_cost,
        )

        if int(stock.pre_sort_stock) + decision.pre_sort_delta < 0:
            raise PreconditionFailed(
                f"待分拣库存不足: {code} 当前 {stock.pre_sort_stock}, 需要 {-decision.pre_sort_delta}"
            )

        detail.goods_actual_qty = actual
        detail.goods_shortage_qty = decision.shortage
        detail.goods_more_qty = decision.overage
        detail.goods_cost = decision.new_detail_cost
        detail.asn_status = decision.detail_status
        detail.save(update_fields=[
            "goods_actual_qty", "goods_shortage_qty", "goods_more_qty",
            "goods_cost", "asn_status", "update_time",
        ])

        stock.goods_qty = int(stock.goods_qty) + decision.goods_qty_delta
        stock.pre_sort_stock = int(stock.pre_sort_stock) + decision.pre_sort_delta
        stock.sorted_stock = int(stock.sorted_stock) + decision.sorted_delta
        stock.save(update_fields=["goods_qty", "pre_sort_stock", "sorted_stock", "update_time"])

        # 账本双写：待分拣 -> 已分拣（含短收退回、溢余入库，见模块说明）
        record_sort_settle(
            tenant_id=tenant_id,
            goods_code=code,
            expected=int(detail.goods_qty),
            actual=actual,
            doc_no=str(doc.asn_code),
            line_no=int(detail.id),
            operator_id="sorting",
        )

        # 归零不删行（ADR-0002 C2）。
        # 旧行为是"总数量与欠货恰好都为 0 就删掉这条库存记录"，后果是：
        # 这个商品"曾经在库"的事实、以及它的全部历史归零，都没了；
        # 之后按 SKU 的任何追溯都会断在删行那一刻。
        # 归零保留的代价只是行数增长；删行的代价是不可恢复的证据丢失。
        # 全仓其余路径（移库、拣货、发运）早已改为归零保留，此处对齐。
        stock_deleted = False

        doc.total_cost = float(doc.total_cost) + decision.total_cost_delta

        results.append({
            "goods_code": code,
            "shortage": decision.shortage,
            "overage": decision.overage,
            "detail_status": decision.detail_status,
            "stock_deleted": stock_deleted,
        })

    return results

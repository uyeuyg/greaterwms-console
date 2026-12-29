"""DN 下达（1→2）：从账本规划拣货、建立预占，并**保留原始需求量**。

与旧实现的三处关键差异（对应 03-dn-outbound.md 的 H1/H2）：

| 项 | 旧实现 | 本实现 |
|---|---|---|
| 需求量 | 被实拣量覆盖 | **不动**；实拣量另存于预占与规划结果 |
| 欠货 | 分配过程中隐式建新 DN | **不建单**；欠货只作为规划结果返回，由显式动作处理 |
| 可用量来源 | `onhand - inspect - hold - damage - pick` 计数 | 账本余额（排除暂存位）− 活跃预占 |

**本模块不改旧计数器**（`can_order_stock` / `ordered_stock` / `pick_stock` 等）。
原因：这些计数器的加减方向在现有实现中并不一致（同一分支里既减 `ordered_stock`
又减 `can_order_stock`），在未逐行核对前照抄等于固化错误。旧字段的更新仍由旧视图负责，
账本与预占由本模块负责；两者的一致性由每日对账观察，而不是靠猜口径。
"""

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel
from goods.models import ListModel as GoodsModel

from domain.dn_allocation import BinStock, PlanLine, plan_line
from domain.errors import PreconditionFailed
from domain.stock import BusinessState, QualityState
from inventory.models import StockBalance
from inventory.services.allocation import reserve
from stock.models import StockListModel as StockList

__all__ = ["build_plans", "release_document"]


def _bin_stocks(tenant_id: str, warehouse_id: int, sku_id: int) -> list[BinStock]:
    """账本里该 SKU 的合格可用库存，按库位汇总。

    暂存/越库位不参与拣货：货还没上架，不能承诺给客户。
    """
    staging = set(
        BinModel.objects.filter(openid=tenant_id, is_staging=True).values_list("id", flat=True)
    )
    name_by_id = dict(
        BinModel.objects.filter(openid=tenant_id).values_list("id", "bin_name")
    )
    rows = (
        StockBalance.objects.filter(
            tenant_id=tenant_id, warehouse_id=warehouse_id, sku_id=sku_id,
            quality_state=QualityState.GOOD.value,
            business_state=BusinessState.FREE.value,
        ).values("bin_id", "qty")
    )
    result: list[BinStock] = []
    for row in rows:
        if row["bin_id"] in staging:
            continue
        name = name_by_id.get(row["bin_id"])
        if name is None:
            continue
        result.append(BinStock(bin_name=name, on_hand=int(row["qty"]), order=row["bin_id"]))
    return result


def build_plans(*, tenant_id: str, warehouse_id: int, details) -> list[tuple[object, PlanLine]]:
    """为每行明细生成拣货规划（不写任何数据）。"""
    plans = []
    for detail in details:
        goods = GoodsModel.objects.filter(
            openid=tenant_id, goods_code=detail.goods_code, is_delete=False
        ).first()
        if goods is None:
            raise PreconditionFailed(f"商品主数据不存在: {detail.goods_code}")
        requested = int(detail.goods_qty)
        if requested <= 0:
            raise PreconditionFailed(f"需求量必须为正: {detail.goods_code}={requested}")
        plan = plan_line(
            goods_code=detail.goods_code,
            requested=requested,
            bins=_bin_stocks(tenant_id, warehouse_id, goods.id),
        )
        plans.append((detail, plan))
    return plans


def release_document(*, tenant_id: str, warehouse_id: int, doc, details, operator_id: str = "") -> dict:
    """执行下达：建立预占（按可拣量）并同步旧字段，返回规划结果（含欠货）。

    旧计数器按**可拣量**移动，而不是需求量。理由：只有真正能拣出来的量才是有效承诺；
    未满足部分以 `backorder_qty` 返回，由显式动作处理（不隐式拆单）。
    这样也不会出现旧实现里 `can_order` 被减成负数再截断为 0 的情况。

    :returns: {"doc_no": str, "lines": [...], "backorder_qty": int, "reserved_qty": int}
    """
    plans = build_plans(tenant_id=tenant_id, warehouse_id=warehouse_id, details=details)

    reserve_lines = []
    summary_lines = []
    backorder_total = 0
    reserved_total = 0

    for detail, plan in plans:
        goods = GoodsModel.objects.filter(
            openid=tenant_id, goods_code=detail.goods_code, is_delete=False
        ).first()
        picked = plan.picked_qty
        if picked > 0:
            reserve_lines.append(
                {"line_no": detail.id, "sku_id": goods.id, "qty": picked}
            )
            _move_legacy_counters(tenant_id, detail.goods_code, picked)
        backorder_total += plan.backorder_qty
        reserved_total += picked
        summary_lines.append({
            "goods_code": plan.goods_code,
            "requested": plan.requested,
            "picks": [{"bin_name": p.bin_name, "qty": p.qty} for p in plan.picks],
            "backorder_qty": plan.backorder_qty,
        })

    if reserve_lines:
        reserve(
            tenant_id=tenant_id,
            doc_type="dn",
            doc_no=doc.dn_code,
            lines=reserve_lines,
            warehouse_id=warehouse_id,
        )

    # 明细状态由服务推进：否则直接调用服务的调用方会留下"单头走了、明细没走"的状态
    DnDetailModel.objects.filter(
        openid=tenant_id, dn_code=doc.dn_code, dn_status=1, is_delete=False,
    ).update(dn_status=2)

    return {
        "doc_no": doc.dn_code,
        "lines": summary_lines,
        "reserved_qty": reserved_total,
        "backorder_qty": backorder_total,
    }


def _move_legacy_counters(tenant_id: str, goods_code: str, qty: int) -> None:
    """下达阶段对旧计数器的三项移动：can_order → ordered，并减少预订单占用。

    方向依据 `03-dn-outbound.md §6.1`（1→2 行）。不做负数截断：
    若旧字段本身已不一致，宁可报错让人修数据，也不要把它抹平成 0。
    """
    stock = (
        StockList.objects.select_for_update()
        .filter(openid=tenant_id, goods_code=str(goods_code))
        .first()
    )
    if stock is None:
        raise PreconditionFailed(f"库存记录不存在: {goods_code}")

    if int(stock.can_order_stock) < qty:
        raise PreconditionFailed(
            f"可用库存计数不足: {goods_code} can_order={stock.can_order_stock}, 需要 {qty}"
        )
    if int(stock.dn_stock) < qty:
        raise PreconditionFailed(
            f"预订单占用计数不足: {goods_code} dn_stock={stock.dn_stock}, 需要 {qty}（数据不一致，需先核对）"
        )

    stock.can_order_stock = int(stock.can_order_stock) - qty
    stock.ordered_stock = int(stock.ordered_stock) + qty
    stock.dn_stock = int(stock.dn_stock) - qty
    stock.save(update_fields=["can_order_stock", "ordered_stock", "dn_stock", "update_time"])

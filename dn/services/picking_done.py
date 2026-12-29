"""DN 拣货确认（3→4）：货物物理离开库位，进入"已拣暂存"。

旧实现 `DnPickedViewSet.create` 的问题（本轮新发现，记入 03-dn-outbound.md）：

| 编号 | 行为 | 后果 |
|---|---|---|
| N5 | 每次确认前，全库删除 `goods_qty=0 && pick_qty=0 && picked_qty=0` 的 `stockbin` 行 | 销毁库位明细，历史不可回溯（同 D12） |
| N6 | 短拣时 `pick_stock -= dn_detail.pick_qty`（整行合计计划量） | 一行跨多库位时，第二次短拣重复扣同一笔；而 911 行已把它清零，实际扣 0 |
| N7 | 用 `t_code` 定位 `stockbin` 行 | `t_code` 只是库位名 md5，同库位多行时取到任意一行 |
| N8 | 明细 `pick_qty` 被清零 | "计划拣货量"丢失，短拣差额无法再解释 |

本实现：账本把货从库位移到 `__PICKED__`（虚拟，`is_staging=True`），
因此"可用量下降"由账本结构自然表达，不依赖计数相减。
"""

from binset.models import ListModel as BinModel
from cyclecount.models import QTYRecorder as QtyRecorder
from dn.models import DnDetailModel, PickingListModel
from goods.models import ListModel as GoodsModel
from stock.models import StockBinModel as StockBin
from stock.models import StockListModel as StockList

from domain.errors import PreconditionFailed
from domain.stock import BusinessState, QualityState, StockRef, Transfer
from inventory.models import AllocationState, StockAllocation
from inventory.services.transfers import transfer

__all__ = ["PICKED_BIN", "confirm_picking"]

PICKED_BIN = "__PICKED__"


def _picked_bin(tenant_id: str) -> BinModel:
    obj, _ = BinModel.objects.get_or_create(
        openid=tenant_id, bin_name=PICKED_BIN,
        defaults=dict(bin_size="", bin_property="Normal", empty_label=False,
                      creater="system", bar_code="", is_staging=True,
                      is_pick_face=False, distance_rank=0, zone_id=None, capacity=None),
    )
    return obj


def _ref(warehouse_id: int, bin_id: int, sku_id: int) -> StockRef:
    return StockRef(
        warehouse_id=warehouse_id, bin_id=bin_id, sku_id=sku_id, batch_id=None,
        quality=QualityState.GOOD, business=BusinessState.FREE,
    )


def confirm_picking(
    *, tenant_id: str, warehouse_id: int, doc, lines: list[dict],
    staff_name: str, operator_id: str,
) -> dict:
    """确认拣货。

    :param lines: [{"goods_code": str, "t_code": str | None, "bin_name": str | None, "pick_qty": int}]
    :returns: {"picked": int, "short": int, "lines": [...]}
    """
    picked_bin = _picked_bin(tenant_id)
    picked_total = 0
    short_total = 0
    summary: list[dict] = []

    for line in lines:
        goods_code = str(line.get("goods_code") or "")
        try:
            actual = int(line.get("pick_qty"))
        except (TypeError, ValueError):
            raise PreconditionFailed(f"拣货数量必须是整数: {line!r}") from None
        if actual < 0:
            raise PreconditionFailed(f"拣货数量不能为负: {goods_code}")

        task_qs = PickingListModel.objects.select_for_update().filter(
            openid=tenant_id, dn_code=doc.dn_code, picking_status=0,
        )
        t_code = str(line.get("t_code") or "")
        if t_code:
            task = task_qs.filter(t_code=t_code).first()
        else:
            task = task_qs.filter(
                goods_code=goods_code, bin_name=str(line.get("bin_name") or "")
            ).first()
        if task is None:
            raise PreconditionFailed(f"拣货任务不存在或已完成: {goods_code}/{t_code or line.get('bin_name')}")

        planned = int(task.pick_qty)
        if actual > planned:
            raise PreconditionFailed(
                f"拣货量超过计划: {goods_code} 计划 {planned}，上报 {actual}"
            )

        goods = GoodsModel.objects.filter(
            openid=tenant_id, goods_code=goods_code, is_delete=False
        ).first()
        if goods is None:
            raise PreconditionFailed(f"商品主数据不存在: {goods_code}")

        bin_obj = BinModel.objects.filter(openid=tenant_id, bin_name=task.bin_name).first()
        if bin_obj is None:
            raise PreconditionFailed(f"库位不存在: {task.bin_name}")

        # 1) 账本：库位 -> 已拣暂存（可用量因此下降，不靠计数相减）
        if actual > 0:
            transfer(
                tenant_id=tenant_id,
                move=Transfer(
                    src=_ref(warehouse_id, bin_obj.id, goods.id),
                    dst=_ref(warehouse_id, picked_bin.id, goods.id),
                    qty=actual,
                ),
                ref_type="pick",
                ref_no=doc.dn_code,
                ref_line_no=task.id,
                operator_id=operator_id,
                idempotency_key=f"pick:{tenant_id}:{task.id}:{actual}",
            )

        # 2) 库位明细：归零保留，不删除（N5/N7）
        sb = (
            StockBin.objects.select_for_update()
            .filter(openid=tenant_id, bin_name=task.bin_name, goods_code=goods_code)
            .order_by("id")
            .first()
        )
        if sb is None:
            raise PreconditionFailed(f"库位明细不存在: {task.bin_name}/{goods_code}")
        if int(sb.goods_qty) < actual:
            raise PreconditionFailed(
                f"库位在库量不足: {task.bin_name}/{goods_code} 在库 {sb.goods_qty}，本次 {actual}"
            )
        sb.goods_qty = int(sb.goods_qty) - actual
        sb.pick_qty = int(sb.pick_qty) - planned
        sb.picked_qty = int(sb.picked_qty) + actual
        if int(sb.pick_qty) < 0:
            raise PreconditionFailed(f"库位预拣量异常（可能重复确认）: {sb.bin_name}/{goods_code}")
        sb.save(update_fields=["goods_qty", "pick_qty", "picked_qty", "update_time"])

        # 3) 单头计数：本任务的计划量回退，不是整行合计（N6）
        stock = (
            StockList.objects.select_for_update()
            .filter(openid=tenant_id, goods_code=goods_code)
            .first()
        )
        if stock is None:
            raise PreconditionFailed(f"库存记录不存在: {goods_code}")
        stock.onhand_stock = int(stock.onhand_stock) - actual
        stock.pick_stock = int(stock.pick_stock) - planned
        stock.picked_stock = int(stock.picked_stock) + actual
        short = planned - actual
        if short > 0:
            stock.can_order_stock = int(stock.can_order_stock) + short
        stock.save(update_fields=["onhand_stock", "pick_stock", "picked_stock",
                                 "can_order_stock", "update_time"])

        # 4) 任务与明细
        task.picked_qty = actual
        task.picking_status = 1
        task.save(update_fields=["picked_qty", "picking_status", "update_time"])

        detail = DnDetailModel.objects.select_for_update().filter(
            openid=tenant_id, dn_code=doc.dn_code, goods_code=goods_code, is_delete=False,
        ).first()
        if detail is not None:
            detail.picked_qty = int(detail.picked_qty) + actual
            # 计划拣货量保留（N8），不清零
            if detail.dn_status == 3:
                detail.dn_status = 4
            detail.save(update_fields=["picked_qty", "dn_status", "update_time"])
            # 无论是否短拣都要收敛预占：拣出后这批货不再占可用量
            _settle_allocation(tenant_id, doc, detail, short, actual)

        QtyRecorder.objects.create(
            openid=tenant_id, mode_code=doc.dn_code, bin_name=task.bin_name,
            goods_code=goods_code, goods_desc=stock.goods_desc,
            goods_qty=-actual, store_code=task.t_code, creater=str(staff_name),
        )

        picked_total += actual
        short_total += short
        summary.append({
            "goods_code": goods_code, "bin_name": task.bin_name,
            "planned": planned, "picked": actual, "short": short,
        })

    return {"picked": picked_total, "short": short_total, "lines": summary}


def _settle_allocation(tenant_id: str, doc, detail, short: int, picked: int) -> None:
    """拣货完成后收敛预占。

    - 短拣：数量先减到实拣量（差额还给可用量）；
    - 状态一律转为 `picked`：这批货已在"已拣暂存"，不再占用可用量。
      若一件都没拣到（picked=0），直接置 `released`——承诺已消灭。
    """
    alloc = StockAllocation.objects.select_for_update().filter(
        tenant_id=tenant_id, doc_type="dn", doc_no=doc.dn_code,
        line_no=detail.id, state=AllocationState.ALLOCATED.value,
    ).first()
    if alloc is None:
        return

    remain = int(alloc.qty) - short
    if picked <= 0 or remain <= 0:
        alloc.state = AllocationState.RELEASED.value
        alloc.release_reason = "short_pick"
        alloc.save(update_fields=["state", "release_reason", "updated_at"])
        return

    alloc.qty = remain
    alloc.state = AllocationState.PICKED.value
    alloc.save(update_fields=["qty", "state", "updated_at"])

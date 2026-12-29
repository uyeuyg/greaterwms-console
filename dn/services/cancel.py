"""DN 取消（1/2→9，含已拣未发）。

口径（默认方案 A，可逆）：**已拣货物退回原库位**，而不是留在暂存区或直接作废。

| 情形 | 账本 | 旧计数 |
|---|---|---|
| 仅预订单（status=1） | 无 | `dn_stock -= 需求量`（建单时曾 +，取消要对上） |
| 已下达未拣（status=2，无任务） | 无（货没动） | `ordered -= 承诺量`、`can_order += 承诺量` |
| 已分配未拣（有 `picking_status=0` 任务） | 无 | `pick -= 计划量`、`can_order += 计划量`、`stockbin.pick_qty -=` |
| 已拣未发（任务已确认） | `__PICKED__ → 原库位` 反向转移 | `picked -= 实拣量`、`onhand += 实拣量`、`stockbin.picked_qty -=`、`goods_qty +=` |

预占一律释放。库存余额只在"已拣退回"时变动——**没有拣过的货，取消时不该动库存**。

**状态门槛**：只有 1/2/3/4 可取消。此前 5（已发运）也能进来，并且会按任务的
`picked_qty` 从 `__PICKED__` 退货——那批货其实已经出库，退的是**别的单据**暂存的货，
结果货位记错、总量不变、对账零差异。
"""

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, PickingListModel
from goods.models import ListModel as GoodsModel
from stock.models import StockBinModel as StockBin
from stock.models import StockListModel as StockList

from dn.services.picking_done import PICKED_BIN
from domain.documents import DnState
from domain.errors import PreconditionFailed
from domain.stock import BusinessState, QualityState, StockRef, Transfer
from inventory.models import AllocationState, StockAllocation
from inventory.services.transfers import transfer

__all__ = ["cancel_document"]


def _ref(warehouse_id: int, bin_id: int, sku_id: int) -> StockRef:
    return StockRef(
        warehouse_id=warehouse_id, bin_id=bin_id, sku_id=sku_id, batch_id=None,
        quality=QualityState.GOOD, business=BusinessState.FREE,
    )


def cancel_document(
    *, tenant_id: str, warehouse_id: int, doc, operator_id: str, reason: str = "cancel"
) -> dict:
    """取消整单：退回已拣、释放预占、还原计数。"""
    # 判据用"是否已有明细发运"，不用单头状态：
    # 视图是 apply_transition(->9) 之后才调本函数，服务看到的状态永远是 9；
    # 而"这单的货是不是已经出库了"才是能不能取消的根本。
    if DnDetailModel.objects.filter(
        openid=tenant_id, dn_code=doc.dn_code, is_delete=False,
        dn_status=DnState.SHIPPED.legacy_code,
    ).exists():
        raise PreconditionFailed(
            f"单据 {doc.dn_code} 已发运，不可取消（已出库的货请走退货流程）"
        )

    details = list(
        DnDetailModel.objects.select_for_update().filter(
            openid=tenant_id, dn_code=doc.dn_code, is_delete=False,
        )
    )
    if not details:
        raise PreconditionFailed(f"该单没有明细: {doc.dn_code}")

    picked_bin = BinModel.objects.filter(openid=tenant_id, bin_name=PICKED_BIN).first()
    returned = 0
    released_planned = 0
    freed_ordered = 0
    freed_preorder = 0        # 预订单占用的 dn_stock
    preorder_clamped = 0      # 计数已偏低时被截到 0 的部分（说明本来就漂了）

    for detail in details:
        goods = GoodsModel.objects.filter(
            openid=tenant_id, goods_code=detail.goods_code, is_delete=False
        ).first()
        if goods is None:
            raise PreconditionFailed(f"商品主数据不存在: {detail.goods_code}")

        stock = (
            StockList.objects.select_for_update()
            .filter(openid=tenant_id, goods_code=detail.goods_code)
            .first()
        )
        if stock is None:
            raise PreconditionFailed(f"库存记录不存在: {detail.goods_code}")

        # 只处理仍有效的任务：picking_status=2 表示已随此前取消作废，重复取消不得再处理
        tasks = list(PickingListModel.objects.filter(
            openid=tenant_id, dn_code=doc.dn_code, goods_code=detail.goods_code,
            picking_status__in=[0, 1],
        ))
        picked_tasks = [t for t in tasks if int(t.picked_qty) > 0]
        planned_tasks = [t for t in tasks if int(t.picked_qty) == 0]

        # 1) 已拣：退回原库位（账本反向转移）
        for task in picked_tasks:
            qty = int(task.picked_qty)
            bin_obj = BinModel.objects.filter(
                openid=tenant_id, bin_name=task.bin_name
            ).first()
            if bin_obj is None:
                raise PreconditionFailed(f"库位不存在: {task.bin_name}")
            if picked_bin is None:
                raise PreconditionFailed("已拣暂存库位不存在，无法退库")

            transfer(
                tenant_id=tenant_id,
                move=Transfer(
                    src=_ref(warehouse_id, picked_bin.id, goods.id),
                    dst=_ref(warehouse_id, bin_obj.id, goods.id),
                    qty=qty,
                ),
                ref_type="cancel_return",
                ref_no=doc.dn_code,
                ref_line_no=task.id,
                operator_id=operator_id,
                idempotency_key=f"cancel_return:{tenant_id}:{doc.dn_code}:{task.id}",
            )

            row = (
                StockBin.objects.select_for_update()
                .filter(openid=tenant_id, bin_name=task.bin_name, goods_code=detail.goods_code)
                .order_by("id")
                .first()
            )
            if row is None:
                raise PreconditionFailed(f"库位明细不存在: {task.bin_name}/{detail.goods_code}")
            row.goods_qty = int(row.goods_qty) + qty
            row.picked_qty = int(row.picked_qty) - qty
            if int(row.picked_qty) < 0:
                raise PreconditionFailed(f"库位已拣量异常: {row.bin_name}")
            row.save(update_fields=["goods_qty", "picked_qty", "update_time"])

            BinModel.objects.filter(openid=tenant_id, bin_name=task.bin_name).update(
                empty_label=False
            )
            task.picking_status = 2  # 2 = 已作废（随取消）
            task.save(update_fields=["picking_status", "update_time"])
            returned += qty

        # 2) 已分配未拣：撤掉预拣标记
        for task in planned_tasks:
            qty = int(task.pick_qty)
            row = (
                StockBin.objects.select_for_update()
                .filter(openid=tenant_id, bin_name=task.bin_name, goods_code=detail.goods_code)
                .order_by("id")
                .first()
            )
            if row is not None:
                row.pick_qty = int(row.pick_qty) - qty
                if int(row.pick_qty) < 0:
                    raise PreconditionFailed(f"库位预拣量异常: {row.bin_name}")
                row.save(update_fields=["pick_qty", "update_time"])
            task.picking_status = 2
            task.save(update_fields=["picking_status", "update_time"])
            released_planned += qty

        # 3) 旧计数还原（必须按本行明细求和，不能用跨行的累计值）
        picked_here = sum(int(t.picked_qty) for t in picked_tasks)
        planned_here = sum(int(t.pick_qty) for t in planned_tasks)
        stock.onhand_stock = int(stock.onhand_stock) + picked_here
        stock.picked_stock = int(stock.picked_stock) - picked_here
        stock.pick_stock = int(stock.pick_stock) - planned_here
        stock.can_order_stock = int(stock.can_order_stock) + planned_here + picked_here

        # 3.5) 预订单：建单时加的 dn_stock 要退回
        # 没有这一步，取消预订单后层5 会一直报"dn_stock 期望 0 实际 N"。
        if int(detail.dn_status) == 1 and not tasks:
            preorder_here = int(detail.goods_qty)
            stock.dn_stock = int(stock.dn_stock) - preorder_here
            if int(stock.dn_stock) < 0:
                # 计数本来就偏低：不阻断取消，但把偏差暴露出来
                preorder_clamped += -int(stock.dn_stock)
                stock.dn_stock = 0
            freed_preorder += preorder_here

        # 4) 未进入拣货的承诺：从 ordered 退回可用
        alloc = StockAllocation.objects.select_for_update().filter(
            tenant_id=tenant_id, doc_type="dn", doc_no=doc.dn_code, line_no=detail.id,
        ).first()
        # 只在预占仍活跃时退回承诺：重复取消/重试时预占已是 released，
        # 再退一次会让 can_order 凭空变大（12 -> 16），而账本毫无变化。
        if alloc is not None and not tasks and alloc.state in (
            AllocationState.OPEN.value, AllocationState.ALLOCATED.value,
        ):
            committed = int(alloc.qty)
            stock.ordered_stock = int(stock.ordered_stock) - committed
            stock.can_order_stock = int(stock.can_order_stock) + committed
            freed_ordered += committed

        stock.save(update_fields=["onhand_stock", "picked_stock", "pick_stock",
                                  "can_order_stock", "ordered_stock", "dn_stock",
                                  "update_time"])

    # 5) 释放预占（无论此前状态）
    StockAllocation.objects.filter(
        tenant_id=tenant_id, doc_type="dn", doc_no=doc.dn_code,
        state__in=[AllocationState.OPEN.value, AllocationState.ALLOCATED.value,
                   AllocationState.PICKED.value],
    ).update(state=AllocationState.RELEASED.value, release_reason=reason[:64])

    DnDetailModel.objects.filter(openid=tenant_id, dn_code=doc.dn_code, is_delete=False).update(
        dn_status=9
    )

    return {
        "doc_no": doc.dn_code,
        "returned_to_bins": returned,
        "released_planned": released_planned,
        "freed_ordered": freed_ordered,
        "freed_preorder": freed_preorder,
        "preorder_clamped": preorder_clamped,
    }

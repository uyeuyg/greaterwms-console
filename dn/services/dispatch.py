"""DN 发运（4→5）：货真正离开仓库。

旧实现 `DnDispatchViewSet.create` 的问题：

| 编号 | 行为 | 后果 |
|---|---|---|
| N9 | 只改旧计数（`goods_qty -=`、`picked_stock -=`），**不记账本** | 货已出库，账本仍显示在 `__PICKED__`，库存永久高估 |
| N10 | `goods_qty==0 && back_order==0` 时**删除 `stocklist` 行** | 商品库存身份消失，后续无法对账 |
| N11 | `stockbin` 行三项归零即**删除**，并用 `t_code` 定位 | 同 N5/N7：销毁明细 + 可能取错行 |
| N12 | 司机不存在时先改了 `dn_status=5` 再抛错 | 状态已推进但货没发出去（无事务） |

本实现：账本从 `__PICKED__` 对外发出（`dst=None`），旧字段同步减少，**任何行都不删除**。
"""

from django.db import transaction

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, PickingListModel
from goods.models import ListModel as GoodsModel
from stock.models import StockBinModel as StockBin
from stock.models import StockListModel as StockList

from dn.services.picking_done import PICKED_BIN
from domain.errors import PreconditionFailed
from domain.stock import BusinessState, QualityState, StockRef, Transfer
from inventory.models import AllocationState, StockAllocation
from inventory.services.transfers import available_qty, transfer

__all__ = ["dispatch_document"]


def _ref(warehouse_id: int, bin_id: int, sku_id: int) -> StockRef:
    return StockRef(
        warehouse_id=warehouse_id, bin_id=bin_id, sku_id=sku_id, batch_id=None,
        quality=QualityState.GOOD, business=BusinessState.FREE,
    )


def dispatch_document(*args, **kwargs):
    """对外入口：**自带事务**。

    调用方不必再包 `transaction.atomic()`（包了就是嵌套 savepoint，无害）。
    这样无论从视图、命令还是脚本调用，中途异常都不会留下半截数据。
    """
    with transaction.atomic():
        return _dispatch_document(*args, **kwargs)

def _dispatch_document(
    *, tenant_id: str, warehouse_id: int, doc, operator_id: str
) -> dict:
    """发运整单：把已拣货物从 `__PICKED__` 发出，并同步旧字段。"""
    # 注意顺序：先看"有没有已拣明细"，再看"暂存位在不在"。
    # 反过来会让草稿单被报成"暂存库位不存在"，把人引去查拣货确认，
    # 而真实原因是这单根本没拣过。
    from dn.models import DnListModel

    header = DnListModel.objects.filter(
        openid=tenant_id, dn_code=doc.dn_code, is_delete=False,
    ).first()
    header_status = int(header.dn_status) if header is not None else -1

    picked_bin = BinModel.objects.filter(openid=tenant_id, bin_name=PICKED_BIN).first()

    # 判据只能用明细，不能用单头：
    # 视图是先 apply_transition(dn_status->5) 再调本函数，所以首次发运时单头已经是 5。
    from domain.documents import DnState

    shipped = DnState.SHIPPED.legacy_code

    details = list(
        DnDetailModel.objects.select_for_update().filter(
            openid=tenant_id, dn_code=doc.dn_code, dn_status=4, is_delete=False,
        )
    )
    if not details:
        # 没有待发运明细时，区分两种情况，否则会把"已完成"报成"没数据"：
        #   - 已有明细推进到已发运 -> 这是重试，幂等返回完成
        #   - 一条都没有 -> 真的是空单，报错
        already_shipped = DnDetailModel.objects.filter(
            openid=tenant_id, dn_code=doc.dn_code,
            dn_status=shipped, is_delete=False,
        ).exists()
        if already_shipped:
            raise PreconditionFailed(f"单据 {doc.dn_code} 已发运，无需重复操作")
        raise PreconditionFailed(
            f"该单没有已拣明细，不能发运: {doc.dn_code}"
            f"（单头状态 {header_status}；需先完成拣货确认）"
        )

    dispatched = 0
    lines: list[dict] = []

    if picked_bin is None:
        raise PreconditionFailed("已拣暂存库位不存在，无法发运（请检查拣货确认是否完成）")

    for detail in details:
        qty = int(detail.picked_qty)
        if qty <= 0:
            # 一件未拣到：不发运，也不改状态，留给人工处理
            lines.append({"goods_code": detail.goods_code, "dispatched": 0,
                          "reason": "picked_qty=0"})
            continue

        goods = GoodsModel.objects.filter(
            openid=tenant_id, goods_code=detail.goods_code, is_delete=False
        ).first()
        if goods is None:
            raise PreconditionFailed(f"商品主数据不存在: {detail.goods_code}")

        # 1) 账本：已拣暂存 -> 外部（出库）
        record = transfer(
            tenant_id=tenant_id,
            move=Transfer(
                src=_ref(warehouse_id, picked_bin.id, goods.id),
                dst=None,
                qty=qty,
            ),
            ref_type="dispatch",
            ref_no=doc.dn_code,
            ref_line_no=detail.id,
            operator_id=operator_id,
            idempotency_key=f"dispatch:{tenant_id}:{doc.dn_code}:{detail.id}",
        )

        if getattr(record, "replayed", False):
            # 幂等重放：账本与计数都已处理过，仅记录返回，不再改动任何数据。
            lines.append({"goods_code": detail.goods_code, "dispatched": 0,
                          "replayed": True})
            continue

        # 2) 旧计数：减少，但不删除库存行（N10）
        stock = (
            StockList.objects.select_for_update()
            .filter(openid=tenant_id, goods_code=detail.goods_code)
            .first()
        )
        if stock is None:
            raise PreconditionFailed(f"库存记录不存在: {detail.goods_code}")
        stock.goods_qty = int(stock.goods_qty) - qty
        stock.picked_stock = int(stock.picked_stock) - qty
        if int(stock.goods_qty) < 0 or int(stock.picked_stock) < 0:
            raise PreconditionFailed(
                f"发运数量超出账面: {detail.goods_code} goods_qty={stock.goods_qty}, "
                f"picked={stock.picked_stock}"
            )
        stock.save(update_fields=["goods_qty", "picked_stock", "update_time"])

        # 3) 拣货任务与库位明细：归零保留（N11）
        tasks = PickingListModel.objects.filter(
            openid=tenant_id, dn_code=doc.dn_code, goods_code=detail.goods_code,
        )
        for task in tasks:
            row = (
                StockBin.objects.select_for_update()
                .filter(openid=tenant_id, bin_name=task.bin_name, goods_code=task.goods_code)
                .order_by("id")
                .first()
            )
            if row is None:
                raise PreconditionFailed(f"库位明细不存在: {task.bin_name}/{task.goods_code}")
            row.picked_qty = int(row.picked_qty) - int(task.picked_qty)
            if int(row.picked_qty) < 0:
                raise PreconditionFailed(
                    f"库位已拣量异常: {task.bin_name}/{task.goods_code}={row.picked_qty}"
                )
            row.save(update_fields=["picked_qty", "update_time"])

            # 该库位确实没有在库量了，才把库位标回空
            still_has_stock = StockBin.objects.filter(
                openid=tenant_id, bin_name=task.bin_name, goods_qty__gt=0,
            ).exists()
            if not still_has_stock:
                BinModel.objects.filter(
                    openid=tenant_id, bin_name=task.bin_name
                ).update(empty_label=True)

        # 4) 明细推进
        detail.intransit_qty = qty
        detail.dn_status = 5
        detail.save(update_fields=["intransit_qty", "dn_status", "update_time"])

        # 5) 预占收敛到终态
        # 不做的后果：发运后预占永远停在 `picked`，而枚举里的 `shipped` 从没被写入过。
        # 于是"已发运"与"已拣待发"在数据上分不开，后端排查只能靠单据状态反推。
        # 只推进 picked -> shipped：已被短拣置为 released 的行保持原样（那是终态）。
        StockAllocation.objects.filter(
            tenant_id=tenant_id, doc_type="dn", doc_no=doc.dn_code,
            line_no=detail.id, state=AllocationState.PICKED.value,
        ).update(state=AllocationState.SHIPPED.value)

        dispatched += qty
        lines.append({
            "goods_code": detail.goods_code,
            "dispatched": qty,
            "picked_bin_balance": available_qty(
                tenant_id, _ref(warehouse_id, picked_bin.id, goods.id)
            ),
        })

    return {"doc_no": doc.dn_code, "dispatched": dispatched, "lines": lines}

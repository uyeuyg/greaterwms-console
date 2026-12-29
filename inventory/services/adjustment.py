"""盘盈亏调账：把某个库位的账面数量改成实盘数量（显式、留痕、可重放）。

## 为什么需要（以及它不违反 D6）

D6 定的是"**盘点不回写库存**"：盘点单提交时不许自动覆盖账面。
理由很硬——盘点本身可能错（漏盘、串位、拿错货），自动覆盖等于用一次可能错误的
计数去改写权威数据。

但这样一来，**真的盘亏了就没有正规出路**：现场只能手工改库、
或者把货"移库"到一个虚拟位置假装消失。这两条都是屎山的起点，
而且改完没有流水、没有原因、没有操作人。

所以这里做的是**另一个东西**：不是"盘点自动调账"，而是
"主管核对完差异后，显式执行一次调整"。区别在：

| | 盘点自动调账（D6 禁止） | 本模块 |
|---|---|---|
| 触发 | 提交盘点单 | 人工执行命令 |
| 输入 | 盘点结果 | 实盘数量 + **原因** + **操作人** |
| 留痕 | 无 | 账本流水（`ref_type=adjust`）+ 数量变动记录 |
| 可否重放 | — | 幂等：同一目标数量重复执行不重复记账 |

## 保护

- 盘亏不得吃掉已被预占的货（账面 − 差额 低于已预占时拒绝）；
- 盘亏不得把库位明细记成负数；
- 只允许对**真实库位**调账（暂存位属于流程中状态，不该人工改）；
- 账本、旧计数、库位明细三处同事务更新，任一失败整体回滚。
"""

from __future__ import annotations

from binset.models import ListModel as BinModel
from cyclecount.models import QTYRecorder as QtyRecorderModel
from django.db import transaction
from django.utils import timezone
from domain.buckets import field_of_state, state_of_bin_property
from domain.errors import PreconditionFailed
from domain.stock import StockRef, Transfer
from goods.models import ListModel as GoodsModel
from inventory.models import NO_BATCH, StockBalance
from inventory.services.allocation import allocated_qty
from inventory.services.transfers import transfer
from stock.models import StockBinModel
from stock.services.counters import adjust_counters
from warehouse.models import ListModel as WarehouseModel

__all__ = ["adjust_to_actual"]


def _warehouse_id(tenant_id: str, warehouse_id: int | None) -> int:
    if warehouse_id:
        return int(warehouse_id)
    row = WarehouseModel.objects.filter(openid=tenant_id).order_by("id").first()
    if row is None:
        raise PreconditionFailed("仓库主数据不存在，无法调账")
    return int(row.id)


def adjust_to_actual(
    *,
    tenant_id: str,
    bin_name: str,
    goods_code: str,
    actual_qty: int,
    reason: str,
    operator_id: str,
    warehouse_id: int | None = None,
    batch_id: int | None = None,
) -> dict:
    """把 `bin_name` 上 `goods_code` 的账面数量调整为 `actual_qty`。

    :raises PreconditionFailed: 缺原因/操作人、库位是暂存位、盘亏吃掉预占、明细为负
    :returns: {before, after, diff, bucket, replayed}
    """
    reason = str(reason or "").strip()
    if len(reason) < 2:
        raise PreconditionFailed("必须给出调账原因（至少 2 个字），否则事后无法解释这次变动")
    operator = str(operator_id or "").strip()
    if not operator:
        raise PreconditionFailed("必须记录操作人")
    try:
        actual = int(actual_qty)
    except (TypeError, ValueError):
        raise PreconditionFailed(f"实盘数量必须是整数: {actual_qty!r}") from None
    if actual < 0:
        raise PreconditionFailed("实盘数量不能为负")

    bin_obj = BinModel.objects.filter(openid=tenant_id, bin_name=str(bin_name)).first()
    if bin_obj is None:
        raise PreconditionFailed(f"库位不存在: {bin_name}")
    if getattr(bin_obj, "is_staging", False):
        raise PreconditionFailed(
            f"{bin_name} 是流程暂存位，不能做盘盈亏调整；请先上架到真实库位"
        )

    goods = GoodsModel.objects.filter(
        openid=tenant_id, goods_code=str(goods_code), is_delete=False
    ).first()
    if goods is None:
        raise PreconditionFailed(f"商品主数据不存在: {goods_code}")

    wh = _warehouse_id(tenant_id, warehouse_id)
    quality, business = state_of_bin_property(bin_obj.bin_property)
    bucket = field_of_state(quality, business)

    with transaction.atomic():
        # 注意 batch_id 的哨兵：账本里"无批次"存的是 NO_BATCH(0)，不是 NULL。
        # 用 batch_id=None 查会永远查不到 -> before 变成 0 -> 盘亏被算成盘盈。
        batch_key = NO_BATCH if batch_id is None else int(batch_id)
        row = (
            StockBalance.objects.select_for_update()
            .filter(
                tenant_id=tenant_id, warehouse_id=wh, bin_id=bin_obj.id,
                sku_id=goods.id, batch_id=batch_key,
                quality_state=quality.value if hasattr(quality, "value") else quality,
                business_state=business.value if hasattr(business, "value") else business,
            )
            .first()
        )
        before = int(row.qty) if row is not None else 0
        diff = actual - before
        if diff == 0:
            return {"before": before, "after": before, "diff": 0,
                    "bucket": bucket, "replayed": True}

        if diff < 0:
            # 盘亏保护（一）：不能把已预占的货盘没了
            blocking = allocated_qty(tenant_id, goods.id)
            if before + diff < blocking:
                raise PreconditionFailed(
                    f"盘亏后账面 {before + diff} 将低于已预占 {blocking}："
                    "先把相关单据处理完（或改盘别的库位），否则可用量会变成负数"
                )

            # 盘亏保护（二）：库位明细也不能记成负数
            stock_row = (
                StockBinModel.objects.filter(openid=tenant_id, bin_name=bin_obj.bin_name,
                                             goods_code=goods.goods_code)
                .order_by("id")
                .first()
            )
            if stock_row is not None and int(stock_row.goods_qty) + diff < 0:
                raise PreconditionFailed(
                    f"库位明细不足：{bin_obj.bin_name} 现有 {stock_row.goods_qty}，"
                    f"盘亏 {-diff} 会把明细记成负数"
                )

        ref = StockRef(
            warehouse_id=wh, bin_id=bin_obj.id, sku_id=goods.id, batch_id=batch_key,
            quality=quality, business=business,
        )
        if diff > 0:
            move = Transfer(src=None, dst=ref, qty=diff)      # 盘盈：从外部入账
        else:
            move = Transfer(src=ref, dst=None, qty=-diff)     # 盘亏：出到外部

        record = transfer(
            tenant_id=tenant_id,
            move=move,
            ref_type="adjust",
            ref_no=f"ADJ:{reason[:40]}",
            ref_line_no=0,
            operator_id=operator,
            # 键包含"目标数量"与"调整前数量"：同一目标重复执行不重复记账；
            # 不同目标（例如先盘到 8 又盘到 9）视为两次独立调整。
            idempotency_key=(
                f"adjust:{tenant_id}:{bin_obj.bin_name}:{goods.goods_code}:"
                f"{actual}:{before}"
            ),
        )

        if getattr(record, "replayed", False):
            return {"before": before, "after": before, "diff": 0,
                    "bucket": bucket, "replayed": True}

        # 旧计数投影：总量、在库、以及该库位属性对应的桶
        adjust_counters(
            tenant_id=tenant_id,
            goods_code=goods.goods_code,
            goods_desc=goods.goods_desc,
            goods_qty=diff,
            onhand_stock=diff,
            **{bucket: diff},
        )

        # 旧库位明细（层2 靠它对齐）：有行就调，没有就建
        sb = (
            StockBinModel.objects.select_for_update()
            .filter(openid=tenant_id, bin_name=bin_obj.bin_name,
                    goods_code=goods.goods_code)
            .order_by("id")
            .first()
        )
        if sb is None:
            StockBinModel.objects.create(
                openid=tenant_id, bin_name=bin_obj.bin_name, goods_code=goods.goods_code,
                goods_desc=goods.goods_desc, goods_qty=actual,
                bin_size=bin_obj.bin_size, bin_property=bin_obj.bin_property,
                t_code="adjust", create_time=timezone.now(),
            )
        else:
            sb.goods_qty = int(sb.goods_qty) + diff
            if int(sb.goods_qty) < 0:
                raise PreconditionFailed(f"库位明细记为负数: {bin_obj.bin_name}")
            sb.save(update_fields=["goods_qty", "update_time"])

        BinModel.objects.filter(pk=bin_obj.pk).update(empty_label=(actual == 0))

        QtyRecorderModel.objects.create(
            openid=tenant_id, mode_code=f"盘盈亏:{reason[:40]}",
            bin_name=bin_obj.bin_name, goods_code=goods.goods_code,
            goods_desc=goods.goods_desc, goods_qty=diff, store_code="adjust",
            creater=operator,
        )

    return {"before": before, "after": actual, "diff": diff,
            "bucket": bucket, "replayed": False}

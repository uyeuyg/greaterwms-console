"""主数据“改名”的前置校验：有引用就不能改。

## 为什么要有这个

账本用 ID（`sku_id` / `bin_id`），旧表与作业单据用**字符串**（`goods_code` / `bin_name`）。
改一次编码，字符串那一侧全部悬空。实测（在途单据存在时改 `G1 -> G9`）：

```
按旧编码拣货 -> 商品主数据不存在: G1
按新编码拣货 -> 库位明细不存在: A-01/G9
```

**两条路都走不通**，单据永远无法拣货/发运，而它已经下达，预占会永久占住可用量。
更难发现的是：这种单据状态仍是 3（拣货中），孤儿预占检查也不会报——
现场只会看到"有货但下不了单"。

## 所以原则是

**编码是标识，不是可编辑字段。** 要改就必须先让所有引用归零（处理完在途单据、清空库存），
或者走一次性的数据迁移（带映射表、停业窗口、可回滚）。UI 上不做"顺手改一下"。
"""

from __future__ import annotations

from asn.models import AsnDetailModel
from dn.models import DnDetailModel, PickingListModel
from inventory.models import (
    BLOCKING_ALLOCATION_STATES,
    StockAllocation,
    StockBalance,
)
from stock.models import StockBinModel, StockListModel

__all__ = ["goods_rename_blockers", "bin_rename_blockers"]


def _fmt(items: list[str], limit: int = 3) -> str:
    head = "、".join(items[:limit])
    return head + (f" 等 {len(items)} 项" if len(items) > limit else "")


def goods_rename_blockers(tenant_id: str, goods_code: str, goods_id: int) -> list[str]:
    """返回阻止改编码的原因（空列表 = 可以改）。"""
    reasons: list[str] = []

    inflight = list(
        DnDetailModel.objects.filter(
            openid=tenant_id, goods_code=goods_code, is_delete=False,
            dn_status__in=[2, 3, 4],
        ).values_list("dn_code", flat=True)
    )
    if inflight:
        reasons.append(f"{len(inflight)} 行出库明细在途（{_fmt(inflight)}）")

    inflight_asn = list(
        AsnDetailModel.objects.filter(
            openid=tenant_id, goods_code=goods_code, is_delete=False,
            asn_status__in=[2, 3, 4],
        ).values_list("asn_code", flat=True)
    )
    if inflight_asn:
        reasons.append(f"{len(inflight_asn)} 行入库明细在途（{_fmt(inflight_asn)}）")

    tasks = PickingListModel.objects.filter(
        openid=tenant_id, goods_code=goods_code, picking_status=0,
    ).count()
    if tasks:
        reasons.append(f"{tasks} 条未完成拣货任务")

    bin_rows = StockBinModel.objects.filter(openid=tenant_id, goods_code=goods_code)
    bin_qty = sum(
        int(r["goods_qty"] or 0) + int(r["pick_qty"] or 0) + int(r["picked_qty"] or 0)
        for r in bin_rows.values("goods_qty", "pick_qty", "picked_qty")
    )
    if bin_qty:
        reasons.append(f"库位明细仍有 {bin_qty} 件（含待拣/已拣）")

    legacy_stock = sum(
        int(r["goods_qty"] or 0) + int(r["onhand_stock"] or 0)
        for r in StockListModel.objects.filter(
            openid=tenant_id, goods_code=goods_code
        ).values("goods_qty", "onhand_stock")
    )
    if legacy_stock:
        reasons.append(f"库存表仍有数量 {legacy_stock}")

    ledger = sum(
        int(r["qty"] or 0)
        for r in StockBalance.objects.filter(
            tenant_id=tenant_id, sku_id=goods_id
        ).values("qty")
    )
    if ledger:
        reasons.append(f"账本仍有 {ledger} 件（{goods_code}）")

    active_alloc = StockAllocation.objects.filter(
        tenant_id=tenant_id, sku_id=goods_id, state__in=BLOCKING_ALLOCATION_STATES
    ).count()
    if active_alloc:
        reasons.append(f"{active_alloc} 行预占仍占用可用量")

    return reasons


def bin_rename_blockers(tenant_id: str, bin_name: str, bin_id: int) -> list[str]:
    """返回阻止改库位名的原因（空列表 = 可以改）。"""
    reasons: list[str] = []

    rows = StockBinModel.objects.filter(openid=tenant_id, bin_name=bin_name)
    qty = sum(
        int(r["goods_qty"] or 0) + int(r["pick_qty"] or 0) + int(r["picked_qty"] or 0)
        for r in rows.values("goods_qty", "pick_qty", "picked_qty")
    )
    if qty:
        reasons.append(f"该库位库位明细仍有 {qty} 件")

    ledger = sum(
        int(r["qty"] or 0)
        for r in StockBalance.objects.filter(tenant_id=tenant_id, bin_id=bin_id).values("qty")
    )
    if ledger:
        reasons.append(f"账本在该库位仍有 {ledger} 件")

    tasks = PickingListModel.objects.filter(
        openid=tenant_id, bin_name=bin_name, picking_status=0,
    ).count()
    if tasks:
        reasons.append(f"{tasks} 条未完成拣货任务指向该库位（改完就找不到位置）")

    return reasons

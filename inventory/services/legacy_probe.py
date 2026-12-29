"""旧表写入探针（服务层）：给命令和"回滚信号"共用一份实现。

判据：**旧表动了，而账本流水、预占、单据、运维留痕全都没有**。
（运维留痕指 `ops_log` 里窗口内的 人工修数/回滚/切换/停旧写）
- HIGH：账本/预占/单据全无动作，旧表却被改了 —— 基本可确定还有旧路径在写；
- LOW：有其它活动，但某些商品的旧表变更找不到归因 —— 需人工看一眼；
- CLEAN：旧表变更都能归因。

为什么分级：过渡期新代码本来就在写旧表（双写投影），一刀切会天天误报；
天天误报的检查最终一定被关掉。
"""

from __future__ import annotations

from datetime import timedelta

from asn.models import AsnDetailModel, AsnListModel
from django.utils import timezone
from dn.models import DnDetailModel, DnListModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockAllocation, StockMove
from stock.models import StockBinModel, StockListModel

__all__ = ["probe_legacy_writes"]


def probe_legacy_writes(tenant_id: str, minutes: int = 60) -> dict:
    since = timezone.now() - timedelta(minutes=max(1, int(minutes)))

    legacy_codes = set(
        StockListModel.objects.filter(openid=tenant_id, update_time__gte=since)
        .values_list("goods_code", flat=True)
    )
    legacy_codes.update(
        StockBinModel.objects.filter(openid=tenant_id, update_time__gte=since)
        .values_list("goods_code", flat=True)
    )

    sku_to_code = dict(
        GoodsModel.objects.filter(openid=tenant_id).values_list("id", "goods_code")
    )
    ledger_skus = set(
        StockMove.objects.filter(tenant_id=tenant_id, occurred_at__gte=since)
        .values_list("sku_id", flat=True)
    )
    alloc_skus = set(
        StockAllocation.objects.filter(tenant_id=tenant_id, updated_at__gte=since)
        .values_list("sku_id", flat=True)
    )
    ledger_codes = {sku_to_code.get(s) for s in ledger_skus | alloc_skus}
    ledger_codes.discard(None)

    doc_activity = any([
        DnListModel.objects.filter(openid=tenant_id, update_time__gte=since).exists(),
        DnDetailModel.objects.filter(openid=tenant_id, update_time__gte=since).exists(),
        AsnListModel.objects.filter(openid=tenant_id, update_time__gte=since).exists(),
        AsnDetailModel.objects.filter(openid=tenant_id, update_time__gte=since).exists(),
    ])

    # 运维留痕（C5）：窗口内有人登记过"人工修数/回滚/切换"，旧表变更就有了解释。
    # 否则"以账本为准修旧字段"这种合法修复会被误判成"还有旧路径在写"——
    # 越认真修数，越会被自己的监控报成事故。
    from core.models import OpsLog

    ops_activity = OpsLog.objects.filter(
        tenant_id=tenant_id, occurred_at__gte=since,
        action__in=("manual_fix", "rollback", "cutover", "freeze_legacy_write"),
    ).exists()

    suspect = sorted(legacy_codes - ledger_codes)
    if ops_activity:
        suspect = []
    high = bool(legacy_codes) and not ledger_codes and not doc_activity and not ops_activity

    return {
        "tenant": tenant_id,
        "window_minutes": int(minutes),
        "legacy_touched": sorted(legacy_codes),
        "ledger_touched": sorted(ledger_codes),
        "doc_activity": doc_activity,
        "ops_activity": ops_activity,
        "confidence": "HIGH" if high else ("LOW" if suspect else "CLEAN"),
        "suspect": suspect[:10],
        "suspect_count": len(suspect),
    }

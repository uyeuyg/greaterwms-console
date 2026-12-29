"""影子期综合判据：一条命令给结论，并说明差在哪。

`shadow_report` 只看"连续零差异天数"。但有些问题**对账看不出来**：
- 计数字段为负（可能是越界扣减的残留，账本本身仍"平"）
- 缺暂存库位 / 缺仓库主数据（此时部分操作根本无法记账）
- 对账快照太久没更新（零差异只代表"很久以前跑过一次"）

这些项若存在，"连续零差异"就是假象。本命令把所有判据列成清单，
任一不达标即 NOT_READY，并逐条打印原因；全部达标才打印 GO_FOR_CUTOVER。

用法：
    python manage.py shadow_verdict --tenant demo
    python manage.py shadow_verdict --tenant demo --days 7 --streak 3
退出码：0=可切换，1=不可切换（便于脚本化）。
"""

from __future__ import annotations

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from binset.models import ListModel as BinModel
from inventory.models import ReconcileRun
from stock.models import StockBinModel, StockListModel

from asn.services.putaway import STAGE_SORTED_BIN
from dn.services.picking_done import PICKED_BIN

__all__ = []

STALE_HOURS = 36


class Command(BaseCommand):
    help = "影子期综合判据：逐条给出结论与原因"

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True)
        parser.add_argument("--days", type=int, default=7)
        parser.add_argument("--streak", type=int, default=3,
                            help="要求连续零差异天数（默认 3）")
        parser.add_argument("--allow-stale-hours", type=int, default=STALE_HOURS,
                            help="对账快照超过多少小时视为过期（默认 36）")

    # ---------- 各判据 ----------
    def _clean_streak(self, tenant: str, days: int, need: int) -> tuple[bool, str]:
        today = timezone.now().date()
        runs = ReconcileRun.objects.filter(
            tenant_id=tenant, ran_at__date__gte=today - timedelta(days=days - 1)
        ).only("ran_at", "diff_count")

        per_day: dict = {}
        for run in runs:
            per_day.setdefault(run.ran_at.date(), 0)
            per_day[run.ran_at.date()] += run.diff_count

        streak = 0
        for offset in range(days):
            d = today - timedelta(days=offset)
            if per_day.get(d, None) is None:
                break                      # 缺记录即中断：没证据不等于没问题
            if per_day[d] != 0:
                break
            streak += 1
        ok = streak >= need
        return ok, f"连续零差异 {streak} 天（要求 {need}）；窗口 {days} 天"

    def _fresh_evidence(self, tenant: str, hours: int) -> tuple[bool, str]:
        last = (
            ReconcileRun.objects.filter(tenant_id=tenant)
            .order_by("-ran_at")
            .values_list("ran_at", flat=True)
            .first()
        )
        if last is None:
            return False, "没有任何对账快照"
        age_h = (timezone.now() - last).total_seconds() / 3600
        ok = age_h <= hours
        return ok, f"最近一次对账在 {age_h:.1f} 小时前（阈值 {hours}）"

    def _no_negative(self, tenant: str) -> tuple[bool, str]:
        neg_list = StockListModel.objects.filter(openid=tenant).filter(
            Q(goods_qty__lt=0) | Q(onhand_stock__lt=0) | Q(can_order_stock__lt=0)
            | Q(sorted_stock__lt=0) | Q(picked_stock__lt=0) | Q(pick_stock__lt=0)
            | Q(dn_stock__lt=0) | Q(asn_stock__lt=0)
        ).count()
        neg_bin = StockBinModel.objects.filter(openid=tenant).filter(
            Q(goods_qty__lt=0) | Q(pick_qty__lt=0) | Q(picked_qty__lt=0)
        ).count()
        ok = neg_list == 0 and neg_bin == 0
        return ok, f"负数行：库存 {neg_list} / 库位明细 {neg_bin}"

    def _master_ready(self, tenant: str) -> tuple[bool, str]:
        has_wh = StockListModel.objects.filter(openid=tenant).exists()
        missing_bins = [
            name for name in (STAGE_SORTED_BIN, PICKED_BIN)
            if not BinModel.objects.filter(
                openid=tenant, bin_name=name, is_staging=True
            ).exists()
        ]
        # 没数据时不该判"主数据不全"，那属于"尚未迁移"
        if not has_wh:
            return False, "没有库存数据（尚未迁移？）"
        if missing_bins:
            return False, f"缺暂存库位：{', '.join(missing_bins)}"
        return True, "仓库与暂存库位齐全"

    def _live_reconcile(self, tenant: str) -> tuple[bool, str]:
        """实时对账：**当前数据**是否自洽（历史快照不代表现在）。

        流程演练抓到过：历史三天零差异 + 今天刚被改脏 -> 旧版判据仍然放行。
        """
        from inventory.services.projection import (
            reconcile,
            reconcile_allocation,
            reconcile_commitments,
            reconcile_derived,
            reconcile_stockbin,
        )
        from stock.models import StockBinModel, StockListModel

        layers = {
            "单头计数": len(reconcile(tenant, StockListModel)),
            "库位明细": len(reconcile_stockbin(tenant, StockBinModel)),
            "预占": len(reconcile_allocation(tenant)),
            "派生计数": len(reconcile_derived(tenant, StockListModel)),
            "承诺": len(reconcile_commitments(tenant, StockListModel)),
        }
        dirty = {k: v for k, v in layers.items() if v}
        if dirty:
            detail = "，".join(f"{k} {v} 条" for k, v in dirty.items())
            return False, f"当前数据有差异：{detail}"
        return True, "当前六层零差异"

    def handle(self, *args, **options):
        tenant = options["tenant"]
        days = options["days"]
        need = options["streak"]
        hours = options["allow_stale_hours"]

        checks = [
            ("对账快照新鲜度", self._fresh_evidence(tenant, hours)),
            ("连续零差异", self._clean_streak(tenant, days, need)),
            ("无负数计数", self._no_negative(tenant)),
            ("主数据齐全", self._master_ready(tenant)),
            ("实时对账", self._live_reconcile(tenant)),
        ]

        failed = []
        self.stdout.write(f"== 影子期判据：租户 {tenant} ==")
        for name, (ok, detail) in checks:
            mark = "PASS" if ok else "FAIL"
            self.stdout.write(f"  [{mark}] {name}：{detail}")
            if not ok:
                failed.append(f"{name}（{detail}）")

        self.stdout.write("")
        if failed:
            self.stdout.write(self.style.ERROR("NOT_READY_FOR_CUTOVER"))
            self.stdout.write("未达标项：")
            for f in failed:
                self.stdout.write(f"  - {f}")
            # 原因同时放进异常消息：脚本/日志只看 stderr 时也能知道差在哪
            raise CommandError("影子期判据未通过：" + "；".join(failed))

        self.stdout.write(self.style.SUCCESS("GO_FOR_CUTOVER"))
        self.stdout.write("以上 5 项全部达标；切换后再按 runbook 观察 24 小时。")

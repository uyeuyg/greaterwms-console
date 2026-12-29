"""回滚信号：把 D1「是否回滚」从"感觉"变成"看数字"（清单 D1）。

只给建议，**永不自动回滚**。回滚是风险取舍（停机成本 vs 带病运行），必须由人决定；
这里做的是把判断依据摆到台面上，避免"再观察一下"拖成事故。

六项信号与阈值（阈值都对应一句可解释的理由，不是拍的）：

| 信号 | 阈值 | 为什么 |
|---|---|---|
| 新增差异 | > 0 | 说明刚上线的改动引入了新问题 |
| 连续有差异天数 | ≥ 3 | 连续三天都没收干净，说明不是偶发 |
| 预占超卖 | > 0 | 可售量算错，继续发货就是超卖 |
| 负数计数 | > 0 | 越界扣减的残留，账本已不可信 |
| 旧表写入 | HIGH | 混跑中，差异来源无法归因 |
| 快照新鲜度 | > 36h | 判据基于过期数据，等于没有判据 |

聚合规则：任一"回滚"信号 -> 建议回滚；否则任一"暂停" -> 暂停并处理；全绿 -> 继续观察。
"""

import json
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone
from inventory.models import ReconcileRun, StockBalance
from inventory.services.diff_delta import NoBaseline, compare_latest
from inventory.services.legacy_probe import probe_legacy_writes
from inventory.services.projection import reconcile_allocation
from stock.models import StockListModel

COUNTER_FIELDS = ("can_order_stock", "hold_stock", "inspect_stock", "damage_stock",
                  "onhand_stock", "ordered_stock", "pick_stock", "picked_stock")

ROLLBACK, PAUSE, CONTINUE = "建议回滚", "暂停并处理", "继续观察"


class Command(BaseCommand):
    help = "回滚信号：按六项可观察指标给出建议（只建议，不自动回滚）"

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True)
        parser.add_argument("--json", action="store_true")
        parser.add_argument("--fail-on-rollback", action="store_true",
                            help="结论为建议回滚时非零退出（供告警使用）")

    # ---------- 各项信号 ----------
    def _new_diffs(self, tenant):
        try:
            r = compare_latest(tenant, 7)
        except NoBaseline as exc:
            return ("无法判断", "暂停并处理", str(exc))
        if r["missing_layers"]:
            return ("基线缺层", "暂停并处理", "基线未记录 " + "、".join(r["missing_layers"]))
        if r["new_total"]:
            return (f"{r['new_total']} 条", "暂停并处理", "有新出现的差异，先定位来源")
        return ("0 条", CONTINUE, "")

    def _sustained_days(self, tenant):
        """从今天往回数：连续多少天存在"有差异"的快照。"""
        days = 0
        latest = ReconcileRun.objects.filter(tenant_id=tenant).order_by("-ran_at").first()
        if latest is None:
            return ("无快照", PAUSE, "没有任何对账快照，无法判断")
        # 本项目 USE_TZ=False，timezone.localdate() 会对 naive datetime 报错
        # 本项目 USE_TZ=False，timezone.localdate() 会对 naive datetime 报错
        today = timezone.now().date()
        for offset in range(0, 7):
            day = today - timedelta(days=offset)
            # 一天的状态看"当天最后一条快照"：上午出差异、下午修好留了干净快照，
            # 这天算已收干净；只有收工时仍有差异才算"有差异的一天"。
            last = (
                ReconcileRun.objects.filter(tenant_id=tenant, ran_at__date=day)
                .order_by("-ran_at").first()
            )
            if last is not None and last.diff_count > 0:
                days += 1
            else:
                break
        if days >= 3:
            return (f"{days} 天", ROLLBACK, "连续有差异，说明不是偶发")
        return (f"{days} 天", CONTINUE if days == 0 else PAUSE,
                "" if days == 0 else "有差异但未连续，先定位")

    def _over_allocated(self, tenant):
        n = len(reconcile_allocation(tenant))
        if n:
            return (f"{n} 个商品", ROLLBACK, "预占超过可售量，继续发货会超卖")
        return ("0", CONTINUE, "")

    def _negative(self, tenant):
        q = Q()
        for f in COUNTER_FIELDS:
            q |= Q(**{f"{f}__lt": 0})
        rows = StockListModel.objects.filter(q, openid=tenant).count()
        rows += StockBalance.objects.filter(tenant_id=tenant, qty__lt=0).count()
        if rows:
            return (f"{rows} 行", PAUSE, "负数说明有越界扣减，账本已不可信")
        return ("0", CONTINUE, "")

    def _legacy(self, tenant):
        p = probe_legacy_writes(tenant, 60)
        if p["confidence"] == "HIGH":
            return ("HIGH", PAUSE, "旧表被单独写入，差异来源无法归因")
        if p["confidence"] == "LOW":
            return ("LOW", CONTINUE, "有无法归因的旧表变更，建议安静期复查")
        return ("CLEAN", CONTINUE, "")

    def _freshness(self, tenant):
        latest = ReconcileRun.objects.filter(tenant_id=tenant).order_by("-ran_at").first()
        if latest is None:
            return ("无快照", PAUSE, "没有对账快照")
        hours = (timezone.now() - latest.ran_at).total_seconds() / 3600
        if hours > 36:
            return (f"{hours:.0f} 小时", PAUSE, "判据基于过期数据，等于没有判据")
        return (f"{hours:.0f} 小时", CONTINUE, "")

    def handle(self, *args, **options):
        tenant = options["tenant"]
        signals = [
            ("新增差异", *self._new_diffs(tenant)),
            ("连续有差异", *self._sustained_days(tenant)),
            ("预占超卖", *self._over_allocated(tenant)),
            ("负数计数", *self._negative(tenant)),
            ("旧表写入", *self._legacy(tenant)),
            ("快照新鲜度", *self._freshness(tenant)),
        ]

        if any(verdict == ROLLBACK for _n, _v, verdict, _r in signals):
            overall = ROLLBACK
        elif any(verdict == PAUSE for _n, _v, verdict, _r in signals):
            overall = PAUSE
        else:
            overall = CONTINUE

        payload = {
            "tenant": tenant,
            "overall": overall,
            "signals": [
                {"name": n, "value": v, "verdict": verdict, "reason": reason}
                for n, v, verdict, reason in signals
            ],
        }

        if options["json"]:
            self.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            self.stdout.write(f"== 回滚信号：租户 {tenant} ==")
            for name, value, verdict, reason in signals:
                line = f"  [{verdict}] {name}：{value}"
                if reason:
                    line += f"（{reason}）"
                self.stdout.write(line)
            self.stdout.write(f"结论：{overall}")
            if overall == ROLLBACK:
                self.stdout.write(
                    "  建议：按 runbook §5 回滚；回滚后必须用 ops_log 留痕（谁、何时、依据）"
                )
            elif overall == PAUSE:
                self.stdout.write("  建议：先处理上表问题，暂不继续放量/切换")
            else:
                self.stdout.write("  建议：继续观察，按既有节奏推进")

        if options["fail_on_rollback"] and overall == ROLLBACK:
            raise SystemExit(1)

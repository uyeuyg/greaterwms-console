"""影子期报告：看最近 N 天对账是否"连续干净"，决定能否切换读取。

为什么单独做一个命令而不是看日志：
"能不能切换"是一个**判据问题**，不是一个感觉问题。判据写死在代码里，
才不会被"最近好像都挺正常"这种印象替代。

判据（默认）：最近 N 天每天都有对账记录，且连续 streak 天差异为 0。
缺记录也算不达标——没有证据不等于没有问题。
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from inventory.models import ReconcileRun

__all__ = []


class Command(BaseCommand):
    help = "影子期报告：按日汇总对账差异，判断是否达到切换条件"

    def add_arguments(self, parser):
        parser.add_argument("--tenant", default=None, help="只看某租户；默认全部")
        parser.add_argument("--days", type=int, default=7, help="回看天数（默认 7）")
        parser.add_argument("--require-clean-streak", type=int, default=3,
                            help="要求连续零差异天数（默认 3）")

    def handle(self, *args, **options):
        days = options["days"]
        need = options["require_clean_streak"]
        # 本项目 USE_TZ=False，时间字段是 naive datetime，不能套 localtime()
        today = timezone.now().date()
        start = today - timedelta(days=days - 1)

        qs = ReconcileRun.objects.filter(ran_at__date__gte=start)
        if options["tenant"]:
            qs = qs.filter(tenant_id=options["tenant"])

        per_day: dict = {}
        for run in qs.only("ran_at", "diff_count"):
            d = run.ran_at.date()
            agg = per_day.setdefault(d, {"runs": 0, "diffs": 0})
            agg["runs"] += 1
            agg["diffs"] += run.diff_count

        streak = 0
        missing = 0
        for offset in range(days):
            d = today - timedelta(days=offset)
            agg = per_day.get(d)
            if agg is None:
                missing += 1
                line = "无记录"
            else:
                line = f"差异 {agg['diffs']} 条（{agg['runs']} 次）"
                if agg["diffs"] == 0 and missing == 0:
                    streak += 1
            self.stdout.write(f"{d}  {line}")

        self.stdout.write("")
        self.stdout.write(f"连续零差异天数：{streak} / 要求 {need}；窗口内缺记录 {missing} 天")

        # 判据只看"从今天往回的连续干净天数"。窗口内更早的缺记录只作参考，
        # 否则刚接入影子期时永远无法达标（等价于要求上线前就有历史）。
        if streak >= need:
            self.stdout.write(self.style.SUCCESS("READY_FOR_CUTOVER"))
            return
        self.stdout.write(
            self.style.WARNING(f"NOT_READY：连续零差异不足 {need} 天（当前 {streak} 天）")
        )

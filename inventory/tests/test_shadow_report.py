"""影子期测试：快照留档 + 判据（连续零差异 / 缺记录不达标）。

判据必须能拒绝"看起来还行"的情形：
- 昨天有差异，今天为零 -> 不算连续；
- 中间缺记录 -> 不算达标（没有证据 != 没有问题）。
"""

import io
from datetime import timedelta

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from inventory.models import ReconcileRun


class ShadowReportTest(TestCase):
    def _run(self, days_ago, diff_count, tenant="tenant-a"):
        run = ReconcileRun.objects.create(
            tenant_id=tenant, diff_count=diff_count,
            stocklist_diff_count=diff_count, stockbin_diff_count=0,
        )
        stamp = timezone.now() - timedelta(days=days_ago)
        ReconcileRun.objects.filter(pk=run.pk).update(ran_at=stamp)
        return run

    def _report(self, *args):
        out = io.StringIO()
        call_command("shadow_report", *args, stdout=out)
        return out.getvalue()

    def test_ready_when_streak_met(self):
        for d in range(3):
            self._run(d, 0)
        text = self._report("--days", "7", "--require-clean-streak", "3")
        self.assertIn("READY_FOR_CUTOVER", text)

    def test_not_ready_when_yesterday_had_diffs(self):
        self._run(0, 0)
        self._run(1, 2)
        self._run(2, 0)
        text = self._report("--days", "7", "--require-clean-streak", "3")
        self.assertIn("NOT_READY", text)
        self.assertIn("连续零差异不足", text)

    def test_missing_days_block_cutover(self):
        # 昨天缺失 -> 连续被打断：今天 1 天干净不足以达标（要求 3 天）
        self._run(0, 0)
        self._run(2, 0)
        text = self._report("--days", "7", "--require-clean-streak", "3")
        self.assertIn("NOT_READY", text)
        self.assertIn("缺记录", text)

    def test_tenant_filter(self):
        self._run(0, 0, tenant="tenant-a")
        self._run(1, 5, tenant="tenant-b")
        text = self._report("--days", "7", "--require-clean-streak", "1", "--tenant", "tenant-a")
        self.assertIn("READY_FOR_CUTOVER", text, "只看 tenant-a 时不应被 tenant-b 拖累")

    def test_no_records_at_all_is_not_ready(self):
        text = self._report("--days", "3", "--require-clean-streak", "1")
        self.assertIn("NOT_READY", text)

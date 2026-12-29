"""差异基线比对：把 B6「新增还是历史遗留」变成可执行判据。

三层验证：
1. 纯函数（classify_delta）：NEW / PERSISTENT / RESOLVED 的划分；
2. 缺层处理：老快照没记某层明细时，标注"基线未记录该层"，**不能**当成"没差异"；
3. 命令：无快照/无基线时要给可读原因，`--fail-on-new` 有新增时非零退出。
"""

import io
import json

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone
from datetime import timedelta

from inventory.models import ReconcileRun
from inventory.services.diff_delta import classify_delta

TENANT = "tenant-delta"


class ClassifyDeltaTest(TestCase):
    def test_new_persistent_resolved(self):
        current = {
            "stocklist": [
                {"goods_code": "G1", "field": "can_order_stock"},
                {"goods_code": "G2", "field": "can_order_stock"},
            ],
            "stockbin": [{"bin_name": "A-01", "goods_code": "G3"}],
        }
        baseline = {
            "stocklist": [
                {"goods_code": "G2", "field": "can_order_stock"},   # 遗留
                {"goods_code": "G9", "field": "can_order_stock"},   # 已消除
            ],
            "stockbin": [],
        }
        r = classify_delta(current, baseline)

        self.assertEqual(r["layers"]["stocklist"]["new_count"], 1)
        self.assertEqual(r["layers"]["stocklist"]["persistent_count"], 1)
        self.assertEqual(r["layers"]["stocklist"]["resolved_count"], 1)
        self.assertEqual(r["new_total"], 2)          # 单头 1 + 库位 1
        self.assertEqual(r["persistent_total"], 1)
        self.assertEqual(r["resolved_total"], 1)

    def test_same_goods_different_field_is_a_different_diff(self):
        """同一个商品的两个字段是两条差异，不能因为商品相同就合并。"""
        current = {"stocklist": [{"goods_code": "G1", "field": "onhand_stock"}]}
        baseline = {"stocklist": [{"goods_code": "G1", "field": "can_order_stock"}]}
        r = classify_delta(current, baseline)
        self.assertEqual(r["layers"]["stocklist"]["new_count"], 1)
        self.assertEqual(r["layers"]["stocklist"]["resolved_count"], 1)
        self.assertEqual(r["layers"]["stocklist"]["persistent_count"], 0)

    def test_missing_layer_is_reported_not_treated_as_clean(self):
        """老快照缺层：必须标注，不能当成"该层无差异"。"""
        current = {"commitment": [{"goods_code": "G1", "field": "pick_stock"}]}
        baseline = {"stocklist": []}          # 完全没有 commitment 层
        r = classify_delta(current, baseline)
        self.assertIn("承诺", r["missing_layers"])
        self.assertEqual(r["new_total"], 0, "缺层时不参与新增统计，但会被标出来")


class DiffDeltaCommandTest(TestCase):
    @staticmethod
    def _full(**layers):
        """六层齐全的快照：真实 record 会写全六层，缺层只应出现在老数据里。"""
        base = {"stocklist": [], "stockbin": [], "allocation": [],
                "backorder": [], "derived": [], "commitment": []}
        base.update(layers)
        return base

    def _run(self, *args):
        out = io.StringIO()
        call_command("diff_delta", "--tenant", TENANT, *args, stdout=out)
        return out.getvalue()

    def _snapshot(self, days_ago, detail, diff_count=None):
        stocklist = detail.get("stocklist", [])
        run = ReconcileRun.objects.create(
            tenant_id=TENANT,
            diff_count=len(stocklist) if diff_count is None else diff_count,
            stocklist_diff_count=len(stocklist),
            stockbin_diff_count=len(detail.get("stockbin", [])),
            detail=detail,
        )
        run.ran_at = timezone.now() - timedelta(days=days_ago)
        run.save(update_fields=["ran_at"])
        return run

    def test_requires_snapshots(self):
        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("没有任何对账快照", str(ctx.exception))

    def test_requires_baseline(self):
        self._snapshot(0, self._full())
        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("没有更早的快照", str(ctx.exception))

    def test_reports_new_against_baseline(self):
        self._snapshot(3, self._full(
            stocklist=[{"goods_code": "G1", "field": "can_order_stock"}]))
        self._snapshot(0, self._full(stocklist=[
            {"goods_code": "G1", "field": "can_order_stock"},
            {"goods_code": "G2", "field": "can_order_stock"},
        ]))
        text = self._run()
        self.assertIn("新增 1", text, text)
        self.assertIn("遗留 1", text)
        self.assertIn("[新增] G2/can_order_stock", text)

    def test_fail_on_new_exits_nonzero(self):
        self._snapshot(3, self._full())
        self._snapshot(0, self._full(
            stocklist=[{"goods_code": "G2", "field": "can_order_stock"}]))
        with self.assertRaises(SystemExit) as ctx:
            self._run("--fail-on-new")
        self.assertEqual(ctx.exception.code, 1)

    def test_no_new_means_clean_exit(self):
        self._snapshot(3, self._full(
            stocklist=[{"goods_code": "G1", "field": "can_order_stock"}]))
        self._snapshot(0, self._full(
            stocklist=[{"goods_code": "G1", "field": "can_order_stock"}]))
        text = self._run("--fail-on-new")      # 不应抛出
        self.assertIn("没有新增", text)

    def test_fail_on_new_also_fails_when_baseline_lacks_layers(self):
        """基线缺层时必须失败：无法比对 ≠ 没有新增。"""
        self._snapshot(3, {})                  # 老快照完全没记明细
        self._snapshot(0, self._full())
        text = self._run()                     # 不带 fail-on-new 时只提示
        self.assertIn("无法证明没有新增", text)
        with self.assertRaises(SystemExit) as ctx:
            self._run("--fail-on-new")
        self.assertEqual(ctx.exception.code, 1)

    def test_json_output(self):
        self._snapshot(3, self._full())
        self._snapshot(0, self._full(
            stocklist=[{"goods_code": "G2", "field": "can_order_stock"}]))
        payload = json.loads(self._run("--json"))
        self.assertEqual(payload["tenant"], TENANT)
        self.assertEqual(payload["new_total"], 1)
        self.assertIn("missing_layers", payload)

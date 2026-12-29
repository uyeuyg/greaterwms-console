"""回滚信号（D1）：只建议、不自动回滚。

要点：
1. 全绿 -> 继续观察；连续 3 天有差异 -> 建议回滚；预占超卖 -> 建议回滚；
2. 负数计数 / 旧表写入 HIGH / 快照过期 -> 暂停并处理；
3. 没有快照、基线缺层 -> 一律"无法判断"，**不能当成正常**。

第 3 条是本文件最想守住的东西：判据失效时给绿灯，比报警更危险。
"""

import io
import json
from datetime import timedelta

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from goods.models import ListModel as GoodsModel
from inventory.models import ReconcileRun, StockAllocation, StockMove
from stock.models import StockBinModel, StockListModel

TENANT = "tenant-risk"


class RiskSignalsTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, goods_qty=10,
            onhand_stock=10, can_order_stock=10,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=10, bin_property="Normal", t_code="t", create_time=timezone.now(),
        )

    def _run(self, *args):
        out = io.StringIO()
        call_command("risk_signals", "--tenant", TENANT, *args, stdout=out)
        return out.getvalue()

    def _snapshot(self, hours_ago=0, diff_count=0):
        run = ReconcileRun.objects.create(
            tenant_id=TENANT, diff_count=diff_count,
            detail={"stocklist": [], "stockbin": [], "allocation": [],
                    "backorder": [], "derived": [], "commitment": []},
        )
        run.ran_at = timezone.now() - timedelta(hours=hours_ago)
        run.save(update_fields=["ran_at"])
        return run

    def _move(self):
        """让旧表变更"可归因"，否则探针会判 HIGH。"""
        StockMove.objects.create(
            tenant_id=TENANT, warehouse_id=1, sku_id=self.goods.id, batch_id=None,
            from_bin_id=None, to_bin_id=1, qty=1, ref_type="adjust", ref_no="ADJ",
            ref_line_no=0,
            idempotency_key=f"k-{timezone.now().timestamp()}", operator_id="t",
        )

    # ---------- 正常 ----------
    def test_clean_tenant_says_continue(self):
        self._move()
        self._snapshot(0, 0)
        text = self._run()
        self.assertIn("继续观察", text, text)

    # ---------- 回滚信号 ----------
    def test_three_sustained_days_trigger_rollback(self):
        self._move()
        for d in range(3):
            run = ReconcileRun.objects.create(tenant_id=TENANT, diff_count=1,
                                              detail={"stocklist": [], "stockbin": [],
                                                      "allocation": [], "backorder": [],
                                                      "derived": [], "commitment": []})
            run.ran_at = timezone.now() - timedelta(days=d, minutes=1)
            run.save(update_fields=["ran_at"])
        text = self._run()
        self.assertIn("建议回滚", text)
        self.assertIn("连续有差异", text)

    def test_over_allocation_triggers_rollback(self):
        self._move()
        self._snapshot(0, 0)
        StockAllocation.objects.create(
            tenant_id=TENANT, doc_type="dn", doc_no="DN-1", line_no=1,
            sku_id=self.goods.id, qty=5,
        )
        text = self._run()
        self.assertIn("建议回滚", text)
        self.assertIn("预占超卖", text)

    def test_fail_on_rollback_exits_nonzero(self):
        self._move()
        self._snapshot(0, 0)
        StockAllocation.objects.create(
            tenant_id=TENANT, doc_type="dn", doc_no="DN-1", line_no=1,
            sku_id=self.goods.id, qty=5,
        )
        with self.assertRaises(SystemExit) as ctx:
            self._run("--fail-on-rollback")
        self.assertEqual(ctx.exception.code, 1)

    # ---------- 暂停信号 ----------
    def test_negative_counter_is_pause_not_rollback(self):
        self._move()
        self._snapshot(0, 0)
        StockListModel.objects.filter(openid=TENANT).update(can_order_stock=-1)
        text = self._run()
        self.assertIn("暂停并处理", text)
        self.assertIn("负数计数", text)
        self.assertNotIn("建议回滚", text)

    def test_stale_snapshot_is_pause(self):
        self._move()
        self._snapshot(hours_ago=48, diff_count=0)
        text = self._run()
        self.assertIn("快照新鲜度", text)
        self.assertIn("暂停并处理", text)

    def test_legacy_high_is_pause(self):
        # 不写 StockMove：旧表变更不可归因 -> HIGH
        self._snapshot(0, 0)
        text = self._run()
        self.assertIn("旧表写入", text)
        self.assertIn("HIGH", text)
        self.assertIn("暂停并处理", text)

    # ---------- 判据失效 ----------
    def test_no_snapshot_is_not_green(self):
        """没有快照时不能说"继续观察"——判据失效给绿灯比报警更危险。"""
        self._move()
        text = self._run()
        self.assertIn("暂停并处理", text)
        self.assertNotIn("结论：继续观察", text)

    def test_same_day_fixed_counts_as_clean(self):
        """当天最后一条快照干净，就不算"有差异的一天"。"""
        self._move()
        # 上午：有差异
        run = ReconcileRun.objects.create(tenant_id=TENANT, diff_count=1,
                                          detail={"stocklist": [], "stockbin": [],
                                                  "allocation": [], "backorder": [],
                                                  "derived": [], "commitment": []})
        run.ran_at = timezone.now() - timedelta(hours=3)
        run.save(update_fields=["ran_at"])
        # 下午：修好，留干净快照
        self._snapshot(0, 0)
        payload = json.loads(self._run("--json"))
        sustained = [x for x in payload["signals"] if x["name"] == "连续有差异"][0]
        self.assertTrue(sustained["value"].startswith("0 "), sustained)

    def test_json_output(self):
        self._move()
        self._snapshot(0, 0)
        payload = json.loads(self._run("--json"))
        self.assertEqual(payload["tenant"], TENANT)
        self.assertEqual(len(payload["signals"]), 6)
        self.assertIn(payload["overall"], {"建议回滚", "暂停并处理", "继续观察"})

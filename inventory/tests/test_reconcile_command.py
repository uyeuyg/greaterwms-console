"""对账命令测试：一致时通过、有差异时可非零退出、JSON 输出可被机器读。

告警任务最怕"永远成功"——所以必须验证**有差异时真的失败**。
"""

import io
import json

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from stock.models import StockBinModel, StockListModel

TENANT = "tenant-a"
WH = 1


class ReconcileCommandTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="G1", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal",
            creater="t", openid=TENANT, bar_code="",
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.bin.id, sku_id=self.goods.id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=5,
        )

    def _legacy(self, stock_qty=5, bin_qty=5):
        StockListModel.objects.create(
            goods_code="G1", goods_desc="G1", openid=TENANT,
            can_order_stock=stock_qty, onhand_stock=stock_qty,
            goods_qty=bin_qty,
        )
        StockBinModel.objects.create(
            bin_name="A-01", goods_code="G1", goods_desc="G1", goods_qty=bin_qty,
            bin_property="Normal", openid=TENANT, create_time=timezone.now(),
        )

    def test_consistent_passes(self):
        self._legacy()
        out = io.StringIO()
        call_command("reconcile_inventory", "--tenant", TENANT, "--fail-on-diff", stdout=out)
        self.assertIn("对账一致", out.getvalue())

    def test_diff_fails_when_flag_set(self):
        self._legacy(stock_qty=3, bin_qty=5)
        with self.assertRaises(CommandError):
            call_command("reconcile_inventory", "--tenant", TENANT, "--fail-on-diff",
                         stdout=io.StringIO())

    def test_diff_reported_without_flag(self):
        self._legacy(stock_qty=3, bin_qty=5)
        out = io.StringIO()
        call_command("reconcile_inventory", "--tenant", TENANT, stdout=out)
        text = out.getvalue()
        self.assertIn("can_order_stock", text)
        self.assertIn("+2", text)

    def test_json_output_is_machine_readable(self):
        self._legacy(stock_qty=3, bin_qty=4)
        out = io.StringIO()
        call_command("reconcile_inventory", "--tenant", TENANT, "--json", stdout=out)
        payload = json.loads(out.getvalue())
        # 单头 1 条（can_order）+ 库位 1 条 + 派生 2 条（onhand、goods_qty）
        # goods_qty 是后加的总持有量校验：本例旧总量 4 而账本 5，确实对不上
        self.assertEqual(payload["total_diffs"], 4)
        entry = payload["tenants"][0]
        self.assertEqual(entry["tenant"], TENANT)

    def test_no_tenant_data_is_not_an_error(self):
        out = io.StringIO()
        call_command("reconcile_inventory", "--tenant", "nobody", stdout=out)
        self.assertIn("对账一致", out.getvalue())

    def test_record_writes_snapshot(self):
        from inventory.models import ReconcileRun

        self._legacy(stock_qty=3, bin_qty=4)
        out = io.StringIO()
        call_command("reconcile_inventory", "--tenant", TENANT, "--record", stdout=out)

        run = ReconcileRun.objects.get(tenant_id=TENANT)
        # 单头层 1 条（can_order）+ 库位层 1 条 + 第五层派生 2 条（onhand、goods_qty）
        self.assertEqual(run.stocklist_diff_count, 1)
        self.assertEqual(run.stockbin_diff_count, 1)
        self.assertEqual(run.diff_count, 4)
        self.assertTrue(run.detail.get("stocklist"))

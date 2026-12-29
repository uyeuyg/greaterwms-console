"""预检命令测试：只读、能拦住不该开工的情形、WARN 与 FAIL 分级。

预检的意义是"拦住带病上线"。所以测试的重点不是输出好看，
而是**该失败的时候真的失败**。
"""

import io

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-a"
WH = 1


class PreflightTest(TestCase):
    def setUp(self):
        self.warehouse = WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", zone_id=1, capacity=100,
        )
        for name in ("__STAGE_SORTED__", "__PICKED__"):
            BinModel.objects.create(
                bin_name=name, bin_size="", bin_property="Normal", creater="system",
                openid=TENANT, bar_code="", is_staging=True,
            )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.bin.id, sku_id=self.goods.id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=5,
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            can_order_stock=5, onhand_stock=5, sorted_stock=0, picked_stock=0, dn_stock=0,
            goods_qty=5,   # 总持有量（派生层会校验）
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=5, bin_property="Normal", t_code="t", create_time=timezone.now(),
        )

    def _run(self, *args):
        out = io.StringIO()
        call_command("preflight", "--tenant", TENANT, *args, stdout=out)
        return out.getvalue()

    def test_clean_environment_passes(self):
        self.assertIn("预检通过", self._run())

    def test_missing_staging_bin_fails(self):
        BinModel.objects.filter(bin_name="__PICKED__").delete()
        out = io.StringIO()
        with self.assertRaises(CommandError):
            call_command("preflight", "--tenant", TENANT, stdout=out)
        self.assertIn("__PICKED__", out.getvalue())

    def test_negative_balance_blocked_at_db_level(self):
        """负余额在数据库层就被 CHECK 约束拒绝——预检里那道检查是纵深防御。

        这条测试记录的是"约束确实生效"，而不是"预检会报错"：
        如果哪天约束被去掉，这里会立刻红。
        """
        from django.db import IntegrityError

        with self.assertRaises(IntegrityError):
            StockBalance.objects.filter(tenant_id=TENANT).update(qty=-1)

    def test_existing_diffs_block_start(self):
        StockListModel.objects.filter(goods_code="G1").update(can_order_stock=99)
        out = io.StringIO()
        with self.assertRaises(CommandError):
            call_command("preflight", "--tenant", TENANT, stdout=out)
        self.assertIn("差异", out.getvalue(), "细节要打印出来，否则运维不知道从哪查")

    def test_missing_zone_and_capacity_is_warning(self):
        BinModel.objects.filter(bin_name="A-01").update(zone_id=None, capacity=None)
        text = self._run()
        self.assertIn("未设置区域", text)
        self.assertIn("未设置容量", text)
        self.assertIn("预检通过", text, "仅 WARN 时默认不阻断")

    def test_strict_mode_blocks_on_warning(self):
        BinModel.objects.filter(bin_name="A-01").update(zone_id=None)
        with self.assertRaises(CommandError):
            self._run("--strict")

    def test_read_only(self):
        before = (
            BinModel.objects.count(), StockBalance.objects.count(),
            StockListModel.objects.count(), StockBinModel.objects.count(),
        )
        self._run()
        after = (
            BinModel.objects.count(), StockBalance.objects.count(),
            StockListModel.objects.count(), StockBinModel.objects.count(),
        )
        self.assertEqual(before, after, "预检不得改数据")

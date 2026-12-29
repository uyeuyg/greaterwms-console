"""预检新增检查的测试：多仓拦截、六层对账（而非三层）。"""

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


class PreflightGuardsTest(TestCase):
    def setUp(self):
        WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            id=100, goods_code="G1", goods_desc="G1", openid=TENANT, creater="t", bar_code="",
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
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.bin.id, sku_id=100,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=5,
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="G1", openid=TENANT,
            can_order_stock=5, onhand_stock=5, sorted_stock=0, picked_stock=0, dn_stock=0,
            goods_qty=5,   # 总持有量（派生层会校验）
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="G1",
            goods_qty=5, bin_property="Normal", t_code="t", create_time=timezone.now(),
        )

    def _run(self):
        out = io.StringIO()
        call_command("preflight", "--tenant", TENANT, stdout=out)
        return out.getvalue()

    def test_single_warehouse_passes(self):
        self.assertIn("预检通过", self._run())
        self.assertIn("六层对账当前无差异", self._run())

    def test_multiple_warehouses_blocked(self):
        WarehouseModel.objects.create(
            warehouse_name="二仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        out = io.StringIO()
        with self.assertRaises(CommandError):
            call_command("preflight", "--tenant", TENANT, stdout=out)
        self.assertIn("2 个仓库", out.getvalue())
        self.assertIn("单仓实现", out.getvalue())

    def test_derived_layer_drift_blocks(self):
        StockListModel.objects.filter(goods_code="G1").update(onhand_stock=99)
        out = io.StringIO()
        with self.assertRaises(CommandError):
            call_command("preflight", "--tenant", TENANT, stdout=out)
        self.assertIn("派生", out.getvalue(), "预检必须查派生层，不能只说'三层无差异'")

    def test_commitment_layer_drift_blocks(self):
        StockListModel.objects.filter(goods_code="G1").update(pick_stock=7)
        out = io.StringIO()
        with self.assertRaises(CommandError):
            call_command("preflight", "--tenant", TENANT, stdout=out)
        self.assertIn("承诺", out.getvalue())

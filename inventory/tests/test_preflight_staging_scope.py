"""预检的库位警告口径：暂存位不参与区域/容量检查。

为什么值得测：这类"永远存在的警告"会让 `--strict` 永远过不去，
而人一旦习惯忽略预检，真正的问题也会被忽略。
"""

import io

from django.core.management import call_command
from django.test import TestCase

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import NO_BATCH, StockBalance
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

from asn.services.putaway import STAGE_SORTED_BIN
from dn.services.picking_done import PICKED_BIN

TENANT = "tenant-pf"


class PreflightStagingScopeTest(TestCase):
    def setUp(self):
        WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        for name in (STAGE_SORTED_BIN, PICKED_BIN):
            BinModel.objects.create(bin_name=name, bin_size="", bin_property="Normal",
                                    creater="t", openid=TENANT, bar_code="", is_staging=True)
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", zone_id=1, capacity=100,
        )
        goods = GoodsModel.objects.create(
            id=900, goods_code="G1", goods_desc="x", openid=TENANT, creater="t", bar_code="",
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="x", openid=TENANT,
            goods_qty=10, onhand_stock=10, can_order_stock=10,
        )
        # create_time 为非空列（无 auto_now），必须显式给值
        from django.utils import timezone

        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="x",
            goods_qty=10, pick_qty=0, picked_qty=0, bin_property="Normal",
            t_code="t", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=1, bin_id=self.bin.id, sku_id=900,
            batch_id=NO_BATCH, quality_state="GOOD", business_state="FREE", qty=10,
        )

    def _run(self, *args):
        out = io.StringIO()
        err = io.StringIO()
        call_command("preflight", "--tenant", TENANT, *args, stdout=out, stderr=err)
        return out.getvalue() + err.getvalue()

    def test_staging_bins_do_not_trigger_zone_capacity_warning(self):
        text = self._run()
        self.assertNotIn("未设置区域", text, "暂存位不该被要求配区域")
        self.assertNotIn("未设置容量", text, "暂存位不该被要求配容量")

    def test_regular_bin_without_zone_still_warns(self):
        BinModel.objects.filter(bin_name="A-01").update(zone_id=None)
        self.assertIn("未设置区域", self._run())

    def test_strict_passes_when_only_staging_lacks_fields(self):
        # 只有暂存位缺区域/容量时，严格预检应当通过（不再被"永远存在的警告"卡住）
        self._run("--strict")     # 不抛异常即通过

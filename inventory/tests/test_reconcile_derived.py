"""第五层（派生计数）对账测试：onhand / sorted / picked / dn_stock 四个字段。"""

import io
import json

from django.core.management import call_command
from django.test import TestCase

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from inventory.services.projection import reconcile_derived
from stock.models import StockListModel

TENANT = "tenant-a"
WH = 1


class DerivedReconcileTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            id=100, goods_code="G1", goods_desc="G1", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", zone_id=1, capacity=100,
        )
        self.stage = BinModel.objects.create(
            bin_name="__STAGE_SORTED__", bin_size="", bin_property="Normal",
            creater="system", openid=TENANT, bar_code="", is_staging=True,
        )
        self.picked = BinModel.objects.create(
            bin_name="__PICKED__", bin_size="", bin_property="Normal",
            creater="system", openid=TENANT, bar_code="", is_staging=True,
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="G1", openid=TENANT,
            onhand_stock=5, can_order_stock=5, sorted_stock=0, picked_stock=0, dn_stock=0,
            # 总持有量必须与账本全量一致（派生层现在会校验它）：
            # 漏了它，反查"总库存为什么是 0"会在发运时爆出来
            goods_qty=5,
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.bin.id, sku_id=100,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=5,
        )

    def _diff(self):
        return reconcile_derived(TENANT, StockListModel)

    def test_consistent_returns_empty(self):
        self.assertEqual(self._diff(), [])

    def test_onhand_mismatch(self):
        self.stock.onhand_stock = 6
        self.stock.save()
        diffs = self._diff()
        self.assertEqual([(d.field, d.expected, d.actual) for d in diffs],
                         [("onhand_stock", 5, 6)])

    def test_sorted_mismatch(self):
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.stage.id, sku_id=100,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=3,
        )
        # 货确实在（暂存 3），总量也应是 5+3；本用例只想验证 sorted 计数差异
        StockListModel.objects.filter(pk=self.stock.pk).update(goods_qty=8)
        diffs = self._diff()
        self.assertEqual([(d.field, d.expected, d.actual) for d in diffs],
                         [("sorted_stock", 3, 0)])

    def test_picked_mismatch(self):
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.picked.id, sku_id=100,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=2,
        )
        StockListModel.objects.filter(pk=self.stock.pk).update(goods_qty=7)
        diffs = self._diff()
        self.assertEqual([(d.field, d.expected, d.actual) for d in diffs],
                         [("picked_stock", 2, 0)])

    def test_dn_stock_mismatch(self):
        DnListModel.objects.create(
            dn_code="DN-1", dn_status=1, creater="t", openid=TENANT, customer="C1",
            bar_code="",
        )
        DnDetailModel.objects.create(
            dn_code="DN-1", dn_status=1, goods_code="G1", goods_desc="G1",
            goods_qty=4, openid=TENANT, customer="C1", creater="t",
        )
        diffs = self._diff()
        self.assertEqual([(d.field, d.expected, d.actual) for d in diffs],
                         [("dn_stock", 4, 0)])

    def test_command_reports_derived(self):
        self.stock.onhand_stock = 9
        self.stock.save()

        out = io.StringIO()
        call_command("reconcile_inventory", "--tenant", TENANT, "--json", stdout=out)
        payload = json.loads(out.getvalue())
        fields = [d["field"] for d in payload["tenants"][0]["derived_diffs"]]
        self.assertIn("onhand_stock", fields)

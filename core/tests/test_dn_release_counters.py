"""下达服务新增行为的测试：旧计数器三项移动、绝不截断为 0。"""

from django.test import TestCase

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel
from dn.services.release import release_document
from domain.errors import PreconditionFailed
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from stock.models import StockListModel

TENANT = "tenant-a"
WH = 1


class LegacyCounterTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t", openid=TENANT,
            bar_code="",
        )
        self.doc = DnListModel.objects.create(
            dn_code="DN-9", dn_status=1, creater="t", openid=TENANT, customer="C1", bar_code="",
        )
        self.detail = DnDetailModel.objects.create(
            dn_code="DN-9", dn_status=2, goods_code="G1", goods_desc="螺丝",
            goods_qty=6, openid=TENANT, customer="C1", creater="t",
        )

    def _stock(self, qty=6):
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.bin.id, sku_id=self.goods.id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=qty,
        )

    def _legacy(self, can_order=6, dn_stock=6, ordered=0):
        return StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            can_order_stock=can_order, ordered_stock=ordered, dn_stock=dn_stock,
        )

    def _release(self):
        return release_document(
            tenant_id=TENANT, warehouse_id=WH, doc=self.doc, details=[self.detail],
            operator_id="u-1",
        )

    def test_counters_move_by_picked_qty(self):
        self._stock(4)
        stock = self._legacy(can_order=10, dn_stock=10)

        result = self._release()
        self.assertEqual(result["reserved_qty"], 4)
        self.assertEqual(result["backorder_qty"], 2)

        stock.refresh_from_db()
        self.assertEqual(stock.can_order_stock, 6, "按可拣量 4 减，不是按需求 6 减")
        self.assertEqual(stock.ordered_stock, 4)
        self.assertEqual(stock.dn_stock, 6)

    def test_counter_shortage_rejected_not_clamped(self):
        self._stock(4)
        self._legacy(can_order=2, dn_stock=10)
        with self.assertRaises(PreconditionFailed) as ctx:
            self._release()
        self.assertIn("can_order", str(ctx.exception))

        stock = StockListModel.objects.get()
        self.assertEqual(stock.can_order_stock, 2, "失败时不得改动计数")

    def test_dn_stock_inconsistency_reported(self):
        self._stock(4)
        self._legacy(can_order=10, dn_stock=1)
        with self.assertRaises(PreconditionFailed) as ctx:
            self._release()
        self.assertIn("dn_stock", str(ctx.exception))

    def test_no_stock_means_no_counter_change(self):
        stock = self._legacy(can_order=10, dn_stock=10)
        result = self._release()
        self.assertEqual(result["reserved_qty"], 0)

        stock.refresh_from_db()
        self.assertEqual((stock.can_order_stock, stock.ordered_stock, stock.dn_stock), (10, 0, 10))

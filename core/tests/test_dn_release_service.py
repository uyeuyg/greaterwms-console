"""DN 下达服务测试：账本规划、预占建立、需求量保留、欠货不建单。

最关键的一条：`detail.goods_qty`（订单需求量）**不能被改写**。
旧实现在这里用实拣量覆盖，导致原始需求永久丢失（H1）。
"""

from django.test import TestCase

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel
from dn.services.release import release_document
from domain.errors import PreconditionFailed
from goods.models import ListModel as GoodsModel
from inventory.models import StockAllocation, StockBalance
from inventory.services.allocation import available_for
from stock.models import StockListModel

TENANT = "tenant-a"
WH = 1


class ReleaseDocumentTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.bin1 = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t", openid=TENANT,
            bar_code="",
        )
        self.bin2 = BinModel.objects.create(
            bin_name="A-02", bin_size="M", bin_property="Normal", creater="t", openid=TENANT,
            bar_code="",
        )
        self.stage = BinModel.objects.create(
            bin_name="__STAGE_SORTED__", bin_size="", bin_property="Normal",
            creater="system", openid=TENANT, bar_code="", is_staging=True,
        )
        self.doc = DnListModel.objects.create(
            dn_code="DN-1", dn_status=1, creater="t", openid=TENANT, customer="C1",
            bar_code="",
        )
        self.detail = DnDetailModel.objects.create(
            dn_code="DN-1", dn_status=2, goods_code="G1", goods_desc="螺丝",
            goods_qty=10, openid=TENANT, customer="C1", creater="t",
        )

    def _legacy(self, can_order=10, dn_stock=10):
        return StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            can_order_stock=can_order, dn_stock=dn_stock,
        )

    def _stock(self, bin_obj, qty):
        if not StockListModel.objects.filter(openid=TENANT, goods_code="G1").exists():
            self._legacy()
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=bin_obj.id, sku_id=self.goods.id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=qty,
        )

    def _release(self, details=None):
        return release_document(
            tenant_id=TENANT, warehouse_id=WH, doc=self.doc,
            details=details if details is not None else [self.detail],
        )

    def test_plan_across_bins_and_reserve(self):
        self._stock(self.bin1, 4)
        self._stock(self.bin2, 10)

        result = self._release()
        self.assertEqual(result["reserved_qty"], 10)
        self.assertEqual(result["backorder_qty"], 0)
        picks = result["lines"][0]["picks"]
        self.assertEqual([(p["bin_name"], p["qty"]) for p in picks],
                         [("A-01", 4), ("A-02", 6)])

        self.assertEqual(available_for(TENANT, self.goods.id), 4, "10 件可拣中预占 10 件后应剩 4")
        self.assertEqual(StockAllocation.objects.count(), 1)

    def test_requested_qty_is_preserved(self):
        self._stock(self.bin1, 4)
        self._release()

        self.detail.refresh_from_db()
        self.assertEqual(self.detail.goods_qty, 10, "订单需求量不得被实拣量覆盖")

    def test_backorder_does_not_create_new_document(self):
        self._stock(self.bin1, 4)
        result = self._release()

        self.assertEqual(result["backorder_qty"], 6)
        self.assertEqual(DnListModel.objects.count(), 1, "不应隐式生成欠货单")
        self.assertEqual(DnDetailModel.objects.count(), 1)

    def test_no_stock_reserves_nothing(self):
        result = self._release()
        self.assertEqual(result["reserved_qty"], 0)
        self.assertEqual(result["backorder_qty"], 10)
        self.assertEqual(StockAllocation.objects.count(), 0)

    def test_staging_stock_not_plannable(self):
        self._stock(self.stage, 99)
        result = self._release()
        self.assertEqual(result["reserved_qty"], 0, "暂存位未上架，不能承诺给客户")

    def test_duplicate_release_rejected(self):
        self._stock(self.bin1, 10)
        self._release()
        with self.assertRaises(PreconditionFailed):
            self._release()

    def test_two_lines_accumulate_reservation(self):
        detail2 = DnDetailModel.objects.create(
            dn_code="DN-1", dn_status=2, goods_code="G1", goods_desc="螺丝",
            goods_qty=3, openid=TENANT, customer="C1", creater="t",
        )
        self._stock(self.bin1, 20)
        # 旧计数与账本一致：can_order 20
        StockListModel.objects.filter(openid=TENANT, goods_code="G1").update(
            can_order_stock=20, dn_stock=20
        )
        result = self._release(details=[self.detail, detail2])
        self.assertEqual(result["reserved_qty"], 13)
        self.assertEqual(StockAllocation.objects.count(), 2)

    def test_missing_goods_rejected(self):
        self.detail.goods_code = "NOPE"
        self.detail.save()
        with self.assertRaises(PreconditionFailed):
            self._release()

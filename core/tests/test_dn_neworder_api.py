"""DN 下达接口测试：1→2 走状态机 + 预占 + 旧计数器，且不截断、不改需求。"""

from types import SimpleNamespace

from django.test import TestCase
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from binset.models import ListModel as BinModel
from core.api import DomainAPIException
from core.models import StateTransition
from dn.models import DnDetailModel, DnListModel
from dn.views import DnNewOrderViewSet
from goods.models import ListModel as GoodsModel
from inventory.models import StockAllocation, StockBalance
from stock.models import StockListModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-a"


class DnNewOrderApiTest(TestCase):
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
            openid=TENANT, bar_code="",
        )
        self.doc = DnListModel.objects.create(
            dn_code="DN-5", dn_status=1, creater="t", openid=TENANT, customer="C1", bar_code="",
        )
        self.detail = DnDetailModel.objects.create(
            dn_code="DN-5", dn_status=1, goods_code="G1", goods_desc="螺丝",
            goods_qty=5, openid=TENANT, customer="C1", creater="t",
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            can_order_stock=8, ordered_stock=0, dn_stock=8,
        )

    def _call(self, pk=None):
        pk = self.doc.pk if pk is None else pk
        factory = APIRequestFactory()
        raw = factory.post(f"/dn/neworder/{pk}/", {}, format="json", HTTP_OPERATOR="u-1")
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=TENANT)
        request.user = SimpleNamespace(is_authenticated=True)

        view = DnNewOrderViewSet()
        view.request = request
        view.kwargs = {"pk": pk}
        view.action = "create"
        view.format_kwarg = None
        return view.create(request, pk)

    def _stock_in_bin(self, qty):
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=self.warehouse.id, bin_id=self.bin.id,
            sku_id=self.goods.id, batch_id=None,
            quality_state="GOOD", business_state="FREE", qty=qty,
        )

    def test_release_success(self):
        self._stock_in_bin(5)
        resp = self._call()
        self.assertEqual(resp.status_code, 200)

        self.doc.refresh_from_db()
        self.stock.refresh_from_db()
        self.detail.refresh_from_db()
        self.assertEqual(self.doc.dn_status, 2)
        self.assertEqual(self.detail.dn_status, 2)
        self.assertEqual((self.stock.can_order_stock, self.stock.ordered_stock), (3, 5))
        self.assertEqual(self.stock.dn_stock, 3)
        self.assertEqual(StockAllocation.objects.count(), 1)
        self.assertEqual(StateTransition.objects.filter(event="release").count(), 1)
        self.assertEqual(self.detail.goods_qty, 5, "需求量不得被改动")

    def test_partial_stock_commits_only_picked(self):
        self._stock_in_bin(3)
        self._call()
        self.stock.refresh_from_db()
        self.assertEqual((self.stock.can_order_stock, self.stock.ordered_stock), (5, 3))
        self.assertEqual(StockAllocation.objects.get().qty, 3)

    def test_wrong_state_rejected(self):
        DnListModel.objects.filter(pk=self.doc.pk).update(dn_status=2)
        with self.assertRaises(DomainAPIException) as ctx:
            self._call()
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(StateTransition.objects.count(), 0)

    def test_no_details_rejected(self):
        DnDetailModel.objects.all().delete()
        with self.assertRaises(DomainAPIException) as ctx:
            self._call()
        self.assertEqual(ctx.exception.status_code, 422)

    def test_counter_shortage_rolls_back_document_state(self):
        self._stock_in_bin(5)
        StockListModel.objects.filter(pk=self.stock.pk).update(can_order_stock=1)
        with self.assertRaises(DomainAPIException) as ctx:
            self._call()
        self.assertEqual(ctx.exception.status_code, 422)

        self.doc.refresh_from_db()
        self.detail.refresh_from_db()
        self.assertEqual(self.doc.dn_status, 1)
        self.assertEqual(self.detail.dn_status, 1)
        self.assertEqual(StockAllocation.objects.count(), 0)
        self.assertEqual(StateTransition.objects.count(), 0)

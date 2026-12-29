"""DN 分配接口测试（2→3）：生成拣货任务、单头 2→3、批量只处理待分配单据。"""

from types import SimpleNamespace

from django.test import TestCase
from django.utils import timezone
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from binset.models import ListModel as BinModel
from core.api import DomainAPIException
from core.models import StateTransition
from dn.models import DnDetailModel, DnListModel, PickingListModel
from dn.views import DnOrderReleaseViewSet
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-a"


class DnOrderReleaseApiTest(TestCase):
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
            dn_code="DN-7", dn_status=2, creater="t", openid=TENANT, customer="C1", bar_code="",
        )
        self.detail = DnDetailModel.objects.create(
            dn_code="DN-7", dn_status=2, goods_code="G1", goods_desc="螺丝",
            goods_qty=5, openid=TENANT, customer="C1", creater="t",
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, ordered_stock=5, pick_stock=0,
        )

    def _seed_stock(self, qty=5):
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=self.warehouse.id, bin_id=self.bin.id,
            sku_id=self.goods.id, batch_id=None,
            quality_state="GOOD", business_state="FREE", qty=qty,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=qty, bin_size="M", bin_property="Normal", t_code="t",
            create_time=timezone.now(),
        )

    def _view(self, method, path, pk=None, action="update"):
        factory = APIRequestFactory()
        raw = getattr(factory, method)(path, {}, format="json", HTTP_OPERATOR="u-1")
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=TENANT)
        request.user = SimpleNamespace(is_authenticated=True)

        view = DnOrderReleaseViewSet()
        view.request = request
        view.kwargs = {"pk": pk} if pk is not None else {}
        view.action = action
        view.format_kwarg = None
        return view, request

    def test_update_allocates_single_document(self):
        self._seed_stock(5)
        view, request = self._view("put", f"/dn/orderrelease/{self.doc.pk}/",
                                   pk=self.doc.pk, action="update")
        resp = view.update(request, self.doc.pk)
        self.assertEqual(resp.status_code, 200)

        self.doc.refresh_from_db()
        self.detail.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(self.doc.dn_status, 3)
        self.assertEqual(self.detail.dn_status, 3)
        self.assertEqual((self.stock.ordered_stock, self.stock.pick_stock), (0, 5))
        self.assertEqual(PickingListModel.objects.count(), 1)
        self.assertEqual(StateTransition.objects.filter(event="start_pick").count(), 1)

    def test_create_batch_skips_documents_without_pending_details(self):
        self._seed_stock(5)
        other = DnListModel.objects.create(
            dn_code="DN-8", dn_status=2, creater="t", openid=TENANT, customer="C2", bar_code="",
        )
        view, request = self._view("post", "/dn/orderrelease/", action="create")
        resp = view.create(request)
        self.assertEqual(resp.status_code, 200)

        self.assertEqual(len(resp.data["documents"]), 1, "没有待分配明细的单据不应被处理")
        other.refresh_from_db()
        self.assertEqual(other.dn_status, 2)
        self.assertEqual(StateTransition.objects.count(), 1)

    def test_no_pending_details_rejected(self):
        DnDetailModel.objects.filter(pk=self.detail.pk).update(dn_status=3)
        view, request = self._view("put", "/dn/orderrelease/1/", pk=self.doc.pk, action="update")
        with self.assertRaises(DomainAPIException) as ctx:
            view.update(request, self.doc.pk)
        self.assertEqual(ctx.exception.status_code, 422)

    def test_wrong_state_rejected(self):
        from django.http import Http404

        DnListModel.objects.filter(pk=self.doc.pk).update(dn_status=3)
        view, request = self._view("put", "/dn/orderrelease/1/", pk=self.doc.pk, action="update")
        with self.assertRaises(Http404):
            view.update(request, self.doc.pk)

    def test_ordered_shortage_rolls_back(self):
        self._seed_stock(5)
        StockListModel.objects.filter(pk=self.stock.pk).update(ordered_stock=1)
        view, request = self._view("put", "/dn/orderrelease/1/", pk=self.doc.pk, action="update")
        with self.assertRaises(DomainAPIException) as ctx:
            view.update(request, self.doc.pk)
        self.assertEqual(ctx.exception.status_code, 422)

        self.doc.refresh_from_db()
        self.assertEqual(self.doc.dn_status, 2)
        self.assertEqual(PickingListModel.objects.count(), 0)
        self.assertEqual(StateTransition.objects.count(), 0)

    def test_partial_stock_creates_partial_task_without_backorder_doc(self):
        self._seed_stock(2)
        view, request = self._view("put", "/dn/orderrelease/1/", pk=self.doc.pk, action="update")
        resp = view.update(request, self.doc.pk)

        lines = resp.data["documents"][0]["lines"]
        self.assertEqual(lines[0]["backorder_qty"], 3)
        self.assertEqual(DnListModel.objects.count(), 1, "不应生成欠货单")
        self.detail.refresh_from_db()
        self.assertFalse(self.detail.is_delete, "不得软删原明细")
        self.assertEqual(self.detail.goods_qty, 5)

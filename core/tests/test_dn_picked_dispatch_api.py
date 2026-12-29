"""3→4 与 4→5 接口测试：拣货确认与发运。

前者验证"全部任务完成才推进单头"，后者验证"司机校验前置 + 账本出库"。
"""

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
from dn.services.picking_done import PICKED_BIN
from dn.views import DnDispatchViewSet, DnPickedViewSet
from driver.models import DispatchListModel as DriverDispatch
from driver.models import ListModel as DriverModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance, StockMove
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-a"


def _req(method, path, payload=None):
    factory = APIRequestFactory()
    raw = getattr(factory, method)(path, payload or {}, format="json", HTTP_OPERATOR="u-1")
    request = Request(raw, parsers=[JSONParser()])
    request.auth = SimpleNamespace(openid=TENANT)
    request.user = SimpleNamespace(is_authenticated=True)
    return request


class PickedApiTest(TestCase):
    def setUp(self):
        self.warehouse = WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.bin1 = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        self.bin2 = BinModel.objects.create(
            bin_name="A-02", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        self.doc = DnListModel.objects.create(
            dn_code="DN-P", dn_status=3, creater="t", openid=TENANT, customer="C1", bar_code="",
        )
        self.detail = DnDetailModel.objects.create(
            dn_code="DN-P", dn_status=3, goods_code="G1", goods_desc="螺丝",
            goods_qty=10, pick_qty=10, openid=TENANT, customer="C1", creater="t",
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            onhand_stock=10, pick_stock=10, picked_stock=0,
        )
        for name, qty, code in (("A-01", 4, "tc1"), ("A-02", 6, "tc2")):
            PickingListModel.objects.create(
                openid=TENANT, dn_code="DN-P", bin_name=name, goods_code="G1",
                pick_qty=qty, picked_qty=0, picking_status=0, creater="t", t_code=code,
            )
            bin_obj = BinModel.objects.get(bin_name=name)
            StockBinModel.objects.create(
                openid=TENANT, bin_name=name, goods_code="G1", goods_desc="螺丝",
                goods_qty=qty, pick_qty=qty, picked_qty=0, bin_size="M",
                bin_property="Normal", t_code=code, create_time=timezone.now(),
            )
            StockBalance.objects.create(
                tenant_id=TENANT, warehouse_id=self.warehouse.id, bin_id=bin_obj.id,
                sku_id=self.goods.id, batch_id=None,
                quality_state="GOOD", business_state="FREE", qty=qty,
            )

    def _view(self, payload, pk=None):
        request = _req("post", "/dn/picked/", payload)
        view = DnPickedViewSet()
        view.request = request
        view.kwargs = {"pk": pk or self.doc.pk}
        view.action = "create"
        view.format_kwarg = None
        return view, request

    def test_partial_confirm_keeps_document_at_3(self):
        view, request = self._view(
            {"dn_code": "DN-P", "goodsData": [{"goods_code": "G1", "t_code": "tc1", "pick_qty": 4}]}
        )
        resp = view.create(request, self.doc.pk)
        self.assertEqual(resp.status_code, 200)

        self.doc.refresh_from_db()
        self.assertEqual(self.doc.dn_status, 3, "还有任务未完成，单头不推进")
        self.assertEqual(PickingListModel.objects.filter(picking_status=0).count(), 1)

    def test_all_confirmed_advances_to_4(self):
        view, request = self._view({
            "dn_code": "DN-P",
            "goodsData": [
                {"goods_code": "G1", "t_code": "tc1", "pick_qty": 4},
                {"goods_code": "G1", "t_code": "tc2", "pick_qty": 6},
            ],
        })
        resp = view.create(request, self.doc.pk)
        self.assertEqual(resp.status_code, 200)

        self.doc.refresh_from_db()
        self.assertEqual(self.doc.dn_status, 4)
        self.assertEqual(StateTransition.objects.filter(event="confirm_pick").count(), 1)

    def test_over_pick_rolls_back(self):
        view, request = self._view(
            {"dn_code": "DN-P", "goodsData": [{"goods_code": "G1", "t_code": "tc1", "pick_qty": 9}]}
        )
        with self.assertRaises(DomainAPIException) as ctx:
            view.create(request, self.doc.pk)
        self.assertEqual(ctx.exception.status_code, 422)

        self.doc.refresh_from_db()
        self.assertEqual(self.doc.dn_status, 3)
        self.assertEqual(PickingListModel.objects.filter(picking_status=0).count(), 2)

    def test_update_entry_accepts_picked_qty_field(self):
        request = _req("put", "/dn/picked/", {
            "dn_code": "DN-P", "customer": "C1",
            "goodsData": [{"goods_code": "G1", "t_code": "tc1", "picked_qty": 4}],
        })
        view = DnPickedViewSet()
        view.request = request
        view.kwargs = {"pk": self.doc.pk}
        view.action = "update"
        view.format_kwarg = None
        resp = view.update(request)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(PickingListModel.objects.get(t_code="tc1").picked_qty, 4)


class DispatchApiTest(TestCase):
    def setUp(self):
        self.warehouse = WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.picked_bin = BinModel.objects.create(
            bin_name=PICKED_BIN, bin_size="", bin_property="Normal", creater="system",
            openid=TENANT, bar_code="", is_staging=True,
        )
        self.doc = DnListModel.objects.create(
            dn_code="DN-D", dn_status=4, creater="t", openid=TENANT, customer="C1", bar_code="",
        )
        self.detail = DnDetailModel.objects.create(
            dn_code="DN-D", dn_status=4, goods_code="G1", goods_desc="螺丝",
            goods_qty=5, pick_qty=5, picked_qty=5, openid=TENANT, customer="C1", creater="t",
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, goods_qty=5, picked_stock=5,
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=self.warehouse.id, bin_id=self.picked_bin.id,
            sku_id=self.goods.id, batch_id=None,
            quality_state="GOOD", business_state="FREE", qty=5,
        )
        DriverModel.objects.create(
            driver_name="李四", contact="13800000000", license_plate="京A1", openid=TENANT,
            creater="t",
        )

    def _view(self, payload):
        request = _req("post", "/dn/dispatch/", payload)
        view = DnDispatchViewSet()
        view.request = request
        view.kwargs = {"pk": self.doc.pk}
        view.action = "create"
        view.format_kwarg = None
        return view, request

    def test_dispatch_success(self):
        view, request = self._view({"dn_code": "DN-D", "driver": "李四"})
        resp = view.create(request, self.doc.pk)
        self.assertEqual(resp.status_code, 200)

        self.doc.refresh_from_db()
        self.assertEqual(self.doc.dn_status, 5)
        self.assertEqual(DriverDispatch.objects.count(), 1)
        self.assertEqual(StockMove.objects.filter(ref_type="dispatch").count(), 1)

    def test_missing_driver_keeps_state(self):
        view, request = self._view({"dn_code": "DN-D", "driver": "查无此人"})
        with self.assertRaises(DomainAPIException) as ctx:
            view.create(request, self.doc.pk)
        self.assertEqual(ctx.exception.status_code, 422)

        self.doc.refresh_from_db()
        self.assertEqual(self.doc.dn_status, 4, "司机不存在时状态不得推进（N12）")
        self.assertEqual(DriverDispatch.objects.count(), 0)
        self.assertEqual(StockMove.objects.filter(ref_type="dispatch").count(), 0)

    def test_wrong_state_rejected(self):
        DnListModel.objects.filter(pk=self.doc.pk).update(dn_status=3)
        view, request = self._view({"dn_code": "DN-D", "driver": "李四"})
        with self.assertRaises(DomainAPIException) as ctx:
            view.create(request, self.doc.pk)
        self.assertEqual(ctx.exception.status_code, 409)

"""移库接口测试：批量、整批回滚、幂等头、非法行。

旧实现一次请求多行、无事务：第 3 行失败时前两行已经落库。
这里要证明失败是**整批回滚**。
"""

from types import SimpleNamespace

from django.test import TestCase
from django.utils import timezone
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from binset.models import ListModel as BinModel
from core.api import DomainAPIException
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance, StockMove
from stock.models import StockBinModel, StockListModel
from stock.views import StockBinViewSet
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-a"
WH = 1


class MoveApiTest(TestCase):
    def setUp(self):
        self.warehouse = WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.a01 = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        self.b01 = BinModel.objects.create(
            bin_name="B-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, can_order_stock=20,
        )
        for bin_obj, qty in ((self.a01, 10), (self.b01, 10)):
            StockBinModel.objects.create(
                openid=TENANT, bin_name=bin_obj.bin_name, goods_code="G1",
                goods_desc="螺丝", goods_qty=qty, bin_size="M", bin_property="Normal",
                t_code="tc1", create_time=timezone.now(),
            )
            StockBalance.objects.create(
                tenant_id=TENANT, warehouse_id=self.warehouse.id, bin_id=bin_obj.id, sku_id=self.goods.id,
                batch_id=None, quality_state="GOOD", business_state="FREE", qty=qty,
            )

    def _view(self, payload, request_id=None):
        factory = APIRequestFactory()
        extra = {"HTTP_X_REQUEST_ID": request_id} if request_id else {}
        raw = factory.put("/stock/bin/", payload, format="json", HTTP_OPERATOR="u-1", **extra)
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=TENANT)
        request.user = SimpleNamespace(is_authenticated=True)

        view = StockBinViewSet()
        view.request = request
        view.action = "update"
        view.format_kwarg = None
        return view, request

    def _qty(self, bin_obj):
        row = StockBalance.objects.filter(tenant_id=TENANT, bin_id=bin_obj.id).first()
        return row.qty if row else 0

    def test_batch_move(self):
        view, request = self._view([
            {"bin_name": "A-01", "move_to_bin": "B-01", "goods_code": "G1", "move_qty": 4},
        ], request_id="req-1")
        resp = view.update(request)
        self.assertEqual(resp.status_code, 200)

        self.assertEqual(self._qty(self.a01), 6)
        self.assertEqual(self._qty(self.b01), 14)
        self.assertEqual(StockMove.objects.filter(ref_type="bin_move").count(), 1)

    def test_failure_rolls_back_whole_batch(self):
        view, request = self._view([
            {"bin_name": "A-01", "move_to_bin": "B-01", "goods_code": "G1", "move_qty": 2},
            {"bin_name": "A-01", "move_to_bin": "B-01", "goods_code": "G1", "move_qty": 999},
        ], request_id="req-2")
        with self.assertRaises(DomainAPIException) as ctx:
            view.update(request)
        self.assertEqual(ctx.exception.status_code, 422)

        self.assertEqual(self._qty(self.a01), 10, "第一行也必须回滚")
        self.assertEqual(self._qty(self.b01), 10)
        self.assertEqual(StockMove.objects.count(), 0)

    def test_same_request_id_is_idempotent(self):
        line = {"bin_name": "A-01", "move_to_bin": "B-01", "goods_code": "G1", "move_qty": 3}

        view, request = self._view([line], request_id="req-3")
        view.update(request)

        view2, request2 = self._view([line], request_id="req-3")
        view2.update(request2)

        self.assertEqual(self._qty(self.a01), 7, "同一 request_id 重放不应重复扣减")
        self.assertEqual(StockMove.objects.count(), 1)

    def test_missing_field_rejected(self):
        view, request = self._view([{"bin_name": "A-01", "goods_code": "G1", "move_qty": 1}])
        with self.assertRaises(DomainAPIException) as ctx:
            view.update(request)
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("move_to_bin", str(ctx.exception))

    def test_empty_payload_rejected(self):
        view, request = self._view([])
        with self.assertRaises(DomainAPIException):
            view.update(request)

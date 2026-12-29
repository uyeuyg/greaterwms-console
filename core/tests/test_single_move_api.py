"""单条移库接口（StockBinViewSet.create）测试。

它和批量移库（update）走同一个服务，所以要验证的关键点是：
**同一个动作的两个入口不会再各自演化**——规则一致、账本一致、幂等一致。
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


class SingleMoveApiTest(TestCase):
    def setUp(self):
        self.warehouse = WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.src_bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        self.dst_bin = BinModel.objects.create(
            bin_name="B-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", empty_label=True,
        )
        self.source = StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=10, bin_size="M", bin_property="Normal", t_code="t1",
            create_time=timezone.now(),
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, can_order_stock=10,
            onhand_stock=10,
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=self.warehouse.id, bin_id=self.src_bin.id, sku_id=self.goods.id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=10,
        )

    def _call(self, payload, request_id="req-1"):
        factory = APIRequestFactory()
        raw = factory.post(
            "/stock/bin/", payload, format="json",
            HTTP_OPERATOR="u-1", HTTP_X_REQUEST_ID=request_id,
        )
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=TENANT)
        request.user = SimpleNamespace(is_authenticated=True)

        view = StockBinViewSet()
        view.request = request
        view.kwargs = {"pk": self.source.pk}
        view.action = "create"
        view.format_kwarg = None
        return view, request

    def test_move_writes_ledger(self):
        view, request = self._call(
            {"move_to_bin": "B-01", "goods_code": "G1", "move_qty": 4}
        )
        resp = view.create(request, self.source.pk)
        self.assertEqual(resp.status_code, 200)

        self.assertEqual(StockMove.objects.filter(ref_type="bin_move").count(), 1)
        self.assertEqual(
            StockBalance.objects.get(tenant_id=TENANT, bin_id=self.dst_bin.id).qty, 4
        )
        self.assertEqual(
            StockBalance.objects.get(tenant_id=TENANT, bin_id=self.src_bin.id).qty, 6
        )

    def test_same_request_id_is_idempotent(self):
        payload = {"move_to_bin": "B-01", "goods_code": "G1", "move_qty": 3}

        view, request = self._call(payload, request_id="dup")
        view.create(request, self.source.pk)

        view2, request2 = self._call(payload, request_id="dup")
        view2.create(request2, self.source.pk)

        self.assertEqual(
            StockBalance.objects.get(tenant_id=TENANT, bin_id=self.src_bin.id).qty, 7,
            "同一 request_id 重放不应重复扣减",
        )

    def test_insufficient_movable_rejected(self):
        StockBinModel.objects.filter(pk=self.source.pk).update(pick_qty=9)
        view, request = self._call(
            {"move_to_bin": "B-01", "goods_code": "G1", "move_qty": 5}
        )
        with self.assertRaises(DomainAPIException) as ctx:
            view.create(request, self.source.pk)
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("可移动量不足", str(ctx.exception))

    def test_missing_field_rejected(self):
        view, request = self._call({"goods_code": "G1", "move_qty": 1})
        with self.assertRaises(DomainAPIException) as ctx:
            view.create(request, self.source.pk)
        self.assertIn("move_to_bin", str(ctx.exception))

    def test_no_negative_bucket(self):
        """移库不改总在库：源减、目标加，桶增量代数和为零。"""
        StockListModel.objects.filter(goods_code="G1").update(
            can_order_stock=10, onhand_stock=10,
        )
        view, request = self._call(
            {"move_to_bin": "B-01", "goods_code": "G1", "move_qty": 6}
        )
        view.create(request, self.source.pk)

        stock = StockListModel.objects.get(goods_code="G1")
        self.assertEqual(stock.can_order_stock, 10, "同属性移库不应改变桶计数")

"""上架接口测试：单行（create）与批量（update）合并为一条路径后的行为。

重点：
1. 两条入口都能完成上架，且结果一致；
2. 全部明细上架完毕后，单头由 4 → 5 并留审计；
3. 失败整单回滚（账本、旧字段、明细、流水一起回退）；
4. 重复上架同一明细返回 422（明细已不在待上架状态）。
"""

from types import SimpleNamespace

from django.db import transaction
from django.test import TestCase
from django.utils import timezone
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from asn.models import AsnDetailModel, AsnListModel
from asn.services.putaway import STAGE_SORTED_BIN
from asn.views import MoveToBinViewSet
from binset.models import ListModel as BinModel
from core.api import DomainAPIException
from core.models import StateTransition
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance, StockMove
from staff.models import ListModel as StaffModel
from stock.models import StockListModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-a"


class MoveToBinApiTest(TestCase):
    def setUp(self):
        self.staff = StaffModel.objects.create(
            staff_name="张三", staff_type="In", openid=TENANT,
        )
        self.warehouse = WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.stage = BinModel.objects.create(
            bin_name=STAGE_SORTED_BIN, bin_size="", bin_property="Normal",
            creater="system", openid=TENANT, bar_code="", is_staging=True,
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal",
            creater="t", openid=TENANT, bar_code="",
        )
        self.doc = AsnListModel.objects.create(
            asn_code="ASN-7", asn_status=4, creater="t", openid=TENANT,
            supplier="", bar_code="",
        )
        self.detail = AsnDetailModel.objects.create(
            asn_code="ASN-7", asn_status=4, goods_code="G1", goods_desc="螺丝",
            goods_qty=5, goods_actual_qty=5, sorted_qty=0, openid=TENANT,
            supplier="", creater="t",
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", goods_qty=5, sorted_stock=5,
            onhand_stock=0, can_order_stock=0, openid=TENANT, supplier="",
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=self.warehouse.id, bin_id=self.stage.id,
            sku_id=self.goods.id, batch_id=None,
            quality_state="GOOD", business_state="FREE", qty=5,
        )

    def _view(self, method, path, payload, action):
        factory = APIRequestFactory()
        raw = getattr(factory, method)(path, payload, format="json",
                                       HTTP_OPERATOR=str(self.staff.id))
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=TENANT)
        request.user = SimpleNamespace(is_authenticated=True)

        view = MoveToBinViewSet()
        view.request = request
        view.kwargs = {"pk": self.detail.pk}
        view.action = action
        view.format_kwarg = None
        return view, request

    def test_create_single_line_putaway(self):
        view, request = self._view(
            "post", f"/asn/movetobin/{self.detail.pk}/",
            {"asn_code": "ASN-7", "goods_code": "G1", "bin_name": "A-01", "qty": 5},
            "create",
        )
        resp = view.create(request, self.detail.pk)
        self.assertEqual(resp.status_code, 200)

        self.doc.refresh_from_db()
        self.detail.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(self.doc.asn_status, 5, "明细全部上架后单头关闭")
        self.assertEqual(self.detail.asn_status, 5)
        self.assertEqual((self.stock.sorted_stock, self.stock.onhand_stock), (0, 5))
        self.assertEqual(StockMove.objects.filter(ref_type="putaway").count(), 1)
        self.assertEqual(StateTransition.objects.filter(event="putaway").count(), 1)

    def test_update_batch_lines(self):
        AsnDetailModel.objects.create(
            asn_code="ASN-7", asn_status=4, goods_code="G2", goods_desc="螺母",
            goods_qty=2, goods_actual_qty=2, sorted_qty=0, openid=TENANT,
            supplier="", creater="t",
        )
        goods2 = GoodsModel.objects.create(
            goods_code="G2", goods_desc="螺母", openid=TENANT, creater="t", bar_code="",
        )
        StockListModel.objects.create(
            goods_code="G2", goods_desc="螺母", goods_qty=2, sorted_stock=2,
            openid=TENANT, supplier="",
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=self.warehouse.id, bin_id=self.stage.id,
            sku_id=goods2.id, batch_id=None,
            quality_state="GOOD", business_state="FREE", qty=2,
        )

        view, request = self._view(
            "put", "/asn/movetobin/", {
                "asn_code": "ASN-7", "bin_name": "A-01",
                "res_data": [
                    {"goods_code": "G1", "qty": 5},
                    {"goods_code": "G2", "qty": 2},
                ],
            },
            "update",
        )
        resp = view.update(request)
        self.assertEqual(resp.status_code, 200)

        self.doc.refresh_from_db()
        self.assertEqual(self.doc.asn_status, 5)
        self.assertEqual(StockMove.objects.filter(ref_type="putaway").count(), 2)

    def test_missing_bin_returns_422(self):
        view, request = self._view(
            "post", "/asn/movetobin/1/",
            {"asn_code": "ASN-7", "goods_code": "G1", "bin_name": "NOPE", "qty": 5},
            "create",
        )
        with self.assertRaises(DomainAPIException) as ctx:
            view.create(request, self.detail.pk)
        self.assertEqual(ctx.exception.status_code, 422)

    def test_over_qty_rolls_back_document_state(self):
        view, request = self._view(
            "post", "/asn/movetobin/1/",
            {"asn_code": "ASN-7", "goods_code": "G1", "bin_name": "A-01", "qty": 99},
            "create",
        )
        with self.assertRaises(DomainAPIException) as ctx:
            view.create(request, self.detail.pk)
        self.assertEqual(ctx.exception.status_code, 422)

        self.doc.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(self.doc.asn_status, 4)
        self.assertEqual(self.stock.sorted_stock, 5)
        self.assertEqual(StateTransition.objects.count(), 0)

    def test_repeat_putaway_returns_422(self):
        view, request = self._view(
            "post", "/asn/movetobin/1/",
            {"asn_code": "ASN-7", "goods_code": "G1", "bin_name": "A-01", "qty": 5},
            "create",
        )
        view.create(request, self.detail.pk)

        AsnListModel.objects.filter(pk=self.doc.pk).update(asn_status=4)  # 人为回退单头
        with self.assertRaises(DomainAPIException) as ctx:
            view.create(request, self.detail.pk)
        self.assertEqual(ctx.exception.status_code, 422, "明细已上架完，不得重复上架")


    def test_auto_assigns_empty_normal_bin(self):
        view, request = self._view(
            "post", "/asn/movetobin/1/",
            {"asn_code": "ASN-7", "goods_code": "G1", "qty": 5},
            "create",
        )
        resp = view.create(request, self.detail.pk)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["assignment"], [{"goods_code": "G1", "bin_name": "A-01"}])

        self.detail.refresh_from_db()
        self.assertEqual(self.detail.asn_status, 5)

    def test_auto_rejects_when_only_frozen_bins(self):
        BinModel.objects.filter(pk=self.bin.pk).update(bin_property="Holding")
        view, request = self._view(
            "post", "/asn/movetobin/1/",
            {"asn_code": "ASN-7", "goods_code": "G1", "qty": 5},
            "create",
        )
        with self.assertRaises(DomainAPIException) as ctx:
            view.create(request, self.detail.pk)
        self.assertEqual(ctx.exception.status_code, 422)

        self.detail.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(self.detail.asn_status, 4)
        self.assertEqual(self.stock.sorted_stock, 5)
        self.assertEqual(StockMove.objects.filter(ref_type="putaway").count(), 0)

    def test_auto_assigns_two_skus_to_different_bins(self):
        goods2 = GoodsModel.objects.create(
            goods_code="G2", goods_desc="螺母", openid=TENANT, creater="t", bar_code="",
        )
        AsnDetailModel.objects.create(
            asn_code="ASN-7", asn_status=4, goods_code="G2", goods_desc="螺母",
            goods_qty=2, goods_actual_qty=2, sorted_qty=0, openid=TENANT,
            supplier="", creater="t",
        )
        StockListModel.objects.create(
            goods_code="G2", goods_desc="螺母", goods_qty=2, sorted_stock=2,
            openid=TENANT, supplier="",
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=self.warehouse.id, bin_id=self.stage.id,
            sku_id=goods2.id, batch_id=None, quality_state="GOOD", business_state="FREE", qty=2,
        )
        BinModel.objects.create(
            bin_name="A-02", bin_size="M", bin_property="Normal",
            creater="t", openid=TENANT, bar_code="",
        )

        view, request = self._view(
            "put", "/asn/movetobin/", {
                "asn_code": "ASN-7",
                "res_data": [{"goods_code": "G1", "qty": 5}, {"goods_code": "G2", "qty": 2}],
            },
            "update",
        )
        resp = view.update(request)
        self.assertEqual(resp.status_code, 200)
        bins = {a["goods_code"]: a["bin_name"] for a in resp.data["assignment"]}
        self.assertEqual(set(bins.values()), {"A-01", "A-02"}, "两行不能挤进同一库位")

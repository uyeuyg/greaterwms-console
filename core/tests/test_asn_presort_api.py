"""接口级测试：ASN 到货/分拣准备（POST /asn/presort/<pk>/）。

状态 2 -> 3，库存桶 pre_load -> pre_sort。
与确认动作同一套约束：状态优先(409)、前置次之(422)、失败整单回滚、禁止静默截断。
"""

from types import SimpleNamespace

from django.http import Http404
from django.test import TestCase
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from asn.models import AsnDetailModel, AsnListModel
from asn.views import AsnPreSortViewSet
from core.api import DomainAPIException
from core.models import StateTransition
from stock.models import StockListModel
from warehouse.models import ListModel as WarehouseModel
from core.tests.asn_ledger_fixture import (
    ensure_goods_and_warehouse, seed_ledger_chain,
)


class AsnPreSortApiTest(TestCase):
    def setUp(self):
        self.doc = AsnListModel.objects.create(
            asn_code="ASN-2", asn_status=2, creater="t", openid="tenant-a",
            supplier="", bar_code="",
        )
        self.detail = AsnDetailModel.objects.create(
            asn_code="ASN-2", asn_status=2, goods_code="G1", goods_desc="螺丝",
            goods_qty=5, openid="tenant-a", supplier="", creater="t",
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", goods_qty=5, asn_stock=0,
            pre_load_stock=5, pre_sort_stock=0, onhand_stock=0,
            openid="tenant-a", supplier="",
        )

        # 账本前置：把链条推到本用例所在阶段（视图现在会双写账本）
        ensure_goods_and_warehouse("tenant-a")
        seed_ledger_chain(tenant="tenant-a", goods_code="G1", qty=5, doc_no="ASN-1", line_no=self.detail.id, upto="pre_load")



    def _call(self, pk=None, openid="tenant-a", operator="u-1"):
        pk = self.doc.pk if pk is None else pk
        factory = APIRequestFactory()
        raw = factory.post(f"/asn/presort/{pk}/", {}, format="json", HTTP_OPERATOR=operator)
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=openid)
        request.user = SimpleNamespace(is_authenticated=True)

        view = AsnPreSortViewSet()
        view.request = request
        view.kwargs = {"pk": pk}
        view.action = "create"
        view.format_kwarg = None
        return view.create(request, pk)

    def test_arrive_moves_state_and_bucket(self):
        resp = self._call()
        self.assertEqual(resp.status_code, 200)

        self.doc.refresh_from_db()
        self.stock.refresh_from_db()
        self.detail.refresh_from_db()

        self.assertEqual(self.doc.asn_status, 3)
        self.assertEqual((self.stock.pre_load_stock, self.stock.pre_sort_stock), (0, 5))
        self.assertEqual(self.detail.asn_status, 3)
        row = StateTransition.objects.get()
        self.assertEqual((row.from_state, row.to_state, row.event), ("confirmed", "arrived", "arrive"))

    def test_duplicate_returns_409_and_no_side_effects(self):
        self._call()
        snapshot = StockListModel.objects.get(pk=self.stock.pk)

        with self.assertRaises(DomainAPIException) as ctx:
            self._call()
        self.assertEqual(ctx.exception.status_code, 409)

        self.stock.refresh_from_db()
        self.assertEqual(StateTransition.objects.count(), 1)
        self.assertEqual(self.stock.pre_load_stock, snapshot.pre_load_stock)
        self.assertEqual(self.stock.pre_sort_stock, snapshot.pre_sort_stock)

    def test_wrong_start_state_returns_409(self):
        AsnListModel.objects.filter(pk=self.doc.pk).update(asn_status=1)
        with self.assertRaises(DomainAPIException) as ctx:
            self._call()
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(StateTransition.objects.count(), 0)

    def test_insufficient_pre_load_is_rejected_not_clamped(self):
        StockListModel.objects.filter(pk=self.stock.pk).update(pre_load_stock=2)
        with self.assertRaises(DomainAPIException) as ctx:
            self._call()
        self.assertEqual(ctx.exception.status_code, 422)
        self.stock.refresh_from_db()
        self.doc.refresh_from_db()
        self.assertEqual(self.stock.pre_load_stock, 2)
        self.assertEqual(self.stock.pre_sort_stock, 0)
        self.assertEqual(self.doc.asn_status, 2)
        self.assertEqual(StateTransition.objects.count(), 0)

    def test_missing_stock_row_rolls_back(self):
        StockListModel.objects.all().delete()
        with self.assertRaises(DomainAPIException) as ctx:
            self._call()
        self.assertEqual(ctx.exception.status_code, 422)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.asn_status, 2)
        self.assertEqual(StateTransition.objects.count(), 0)

    def test_no_pending_detail_returns_422(self):
        AsnDetailModel.objects.all().delete()
        with self.assertRaises(DomainAPIException) as ctx:
            self._call()
        self.assertEqual(ctx.exception.status_code, 422)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.asn_status, 2)

    def test_cross_tenant_is_404(self):
        with self.assertRaises(Http404):
            self._call(openid="tenant-b")

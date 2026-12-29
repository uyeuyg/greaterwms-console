"""接口级测试：ASN 分拣结算（POST /asn/sorted/<pk>/ 与 PUT /asn/sorted/）。

覆盖四个分支（足量/短缺/溢余/全缺）、重复提交、以及失败整单回滚。
期望值均按原实现逐行推导，用于证明重构后行为不变。
"""

from types import SimpleNamespace

from django.test import TestCase
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from asn.models import AsnDetailModel, AsnListModel
from asn.views import AsnSortedViewSet
from core.api import DomainAPIException
from core.models import StateTransition
from goods.models import ListModel as GoodsModel
from stock.models import StockListModel
from warehouse.models import ListModel as WarehouseModel
from core.tests.asn_ledger_fixture import (
    ensure_goods_and_warehouse, seed_ledger_chain,
)


class AsnSortedApiTest(TestCase):
    def setUp(self):
        self.doc = AsnListModel.objects.create(
            asn_code="ASN-3", asn_status=3, creater="t", openid="tenant-a",
            supplier="S1", bar_code="", total_cost=50.0,
        )
        self.detail = AsnDetailModel.objects.create(
            asn_code="ASN-3", asn_status=3, goods_code="G1", goods_desc="螺丝",
            goods_qty=5, goods_cost=50.0, openid="tenant-a", supplier="S1", creater="t",
        )
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", goods_cost=10.0,
            openid="tenant-a", goods_supplier="S1", creater="t", bar_code="",
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", goods_qty=5, pre_sort_stock=5,
            sorted_stock=0, onhand_stock=0, openid="tenant-a", supplier="S1",
        )

        # 账本前置：把链条推到本用例所在阶段（视图现在会双写账本）
        ensure_goods_and_warehouse("tenant-a")
        seed_ledger_chain(tenant="tenant-a", goods_code="G1", qty=5, doc_no="ASN-1", line_no=self.detail.id, upto="pre_sort")



    # ---- 请求构造 ----
    def _post(self, actual=5, code="G1", pk=None, operator="u-1", state_check=True):
        pk = self.doc.pk if pk is None else pk
        body = {"asn_code": "ASN-3", "supplier": "S1",
                "goodsData": [{"goods_code": code, "goods_actual_qty": actual}]}
        factory = APIRequestFactory()
        raw = factory.post(f"/asn/sorted/{pk}/", body, format="json", HTTP_OPERATOR=operator)
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid="tenant-a")
        request.user = SimpleNamespace(is_authenticated=True)

        view = AsnSortedViewSet()
        view.request = request
        view.kwargs = {"pk": pk}
        view.action = "create"
        view.format_kwarg = None
        return view.create(request, pk)

    # ---- 分支 ----
    def test_equal_quantity(self):
        resp = self._post(actual=5)
        self.assertEqual(resp.status_code, 200)

        self.doc.refresh_from_db()
        self.detail.refresh_from_db()
        self.stock.refresh_from_db()

        self.assertEqual(self.doc.asn_status, 4, "还有待上架明细，单头停在 4")
        self.assertEqual((self.detail.goods_shortage_qty, self.detail.goods_more_qty), (0, 0))
        self.assertEqual(self.detail.asn_status, 4)
        self.assertEqual((self.stock.pre_sort_stock, self.stock.sorted_stock), (0, 5))
        self.assertEqual(self.stock.goods_qty, 5)
        self.assertAlmostEqual(self.doc.total_cost, 50.0)
        self.assertAlmostEqual(self.detail.goods_cost, 50.0)

    def test_shortage(self):
        self._post(actual=3)
        self.doc.refresh_from_db()
        self.detail.refresh_from_db()
        self.stock.refresh_from_db()

        self.assertEqual(self.detail.goods_shortage_qty, 2)
        self.assertEqual(self.detail.goods_actual_qty, 3)
        self.assertAlmostEqual(self.detail.goods_cost, 30.0)      # 50 - 2*10
        self.assertAlmostEqual(self.doc.total_cost, 30.0)
        self.assertEqual(self.stock.goods_qty, 3)                  # 5 - 2
        self.assertEqual((self.stock.pre_sort_stock, self.stock.sorted_stock), (0, 3))
        self.assertEqual(self.detail.asn_status, 4)

    def test_overage(self):
        self._post(actual=7)
        self.doc.refresh_from_db()
        self.detail.refresh_from_db()
        self.stock.refresh_from_db()

        self.assertEqual(self.detail.goods_more_qty, 2)
        self.assertAlmostEqual(self.detail.goods_cost, 70.0)       # 50 + 2*10
        self.assertAlmostEqual(self.doc.total_cost, 70.0)
        self.assertEqual(self.stock.goods_qty, 7)                   # 5 + 2
        self.assertEqual((self.stock.pre_sort_stock, self.stock.sorted_stock), (0, 7))

    def test_full_shortage_closes_line_and_document(self):
        self._post(actual=0)
        self.doc.refresh_from_db()
        self.detail.refresh_from_db()

        self.assertEqual(self.detail.goods_shortage_qty, 5)
        self.assertEqual(self.detail.goods_actual_qty, 0)
        self.assertAlmostEqual(self.detail.goods_cost, 0.0)
        self.assertAlmostEqual(self.doc.total_cost, 0.0)
        self.assertEqual(self.detail.asn_status, 5)
        self.assertEqual(self.doc.asn_status, 5, "无待上架明细 -> 单头直接关闭")

        # 归零保留行（ADR-0002 C2）：
        # 旧实现会在总数量与欠货都为 0 时删除该库存行，导致"这个商品曾经在库"
        # 的事实与整条历史归零，之后按 SKU 的追溯断在删行那一刻。
        # 全仓其余路径（移库/拣货/发运）早已归零保留，此处对齐。
        kept = StockListModel.objects.filter(pk=self.stock.pk).first()
        self.assertIsNotNone(kept, "库存归零后行不应被删除")
        self.assertEqual(kept.goods_qty, 0)
        self.assertEqual((kept.pre_sort_stock, kept.sorted_stock), (0, 0))

        events = list(StateTransition.objects.order_by("seq").values_list("event", flat=True))
        self.assertEqual(events, ["sort", "putaway"])

    # ---- 守卫 ----
    def test_duplicate_submission_returns_409(self):
        self._post(actual=5)
        with self.assertRaises(DomainAPIException) as ctx:
            self._post(actual=5)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(StateTransition.objects.count(), 1)

    def test_wrong_state_returns_409(self):
        AsnListModel.objects.filter(pk=self.doc.pk).update(asn_status=1)
        with self.assertRaises(DomainAPIException) as ctx:
            self._post(actual=5)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(StateTransition.objects.count(), 0)

    def test_unknown_detail_returns_422_and_rolls_back(self):
        with self.assertRaises(DomainAPIException) as ctx:
            self._post(actual=5, code="NOT-EXIST")
        self.assertEqual(ctx.exception.status_code, 422)

        self.doc.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(self.doc.asn_status, 3)
        self.assertEqual((self.stock.pre_sort_stock, self.stock.sorted_stock), (5, 0))
        self.assertAlmostEqual(self.doc.total_cost, 50.0)
        self.assertEqual(StateTransition.objects.count(), 0)

    def test_negative_actual_returns_422(self):
        with self.assertRaises(DomainAPIException) as ctx:
            self._post(actual=-1)
        self.assertEqual(ctx.exception.status_code, 422)

    def test_empty_lines_returns_422(self):
        factory = APIRequestFactory()
        raw = factory.post(f"/asn/sorted/{self.doc.pk}/", {"asn_code": "ASN-3", "goodsData": []},
                           format="json", HTTP_OPERATOR="u-1")
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid="tenant-a")
        request.user = SimpleNamespace(is_authenticated=True)

        view = AsnSortedViewSet()
        view.request = request
        view.kwargs = {"pk": self.doc.pk}
        view.action = "create"
        view.format_kwarg = None

        with self.assertRaises(DomainAPIException) as ctx:
            view.create(request, self.doc.pk)
        self.assertEqual(ctx.exception.status_code, 422)

    def test_update_endpoint_requires_pk_and_code_to_match(self):
        """历史行为：PUT 按 pk 与 body.asn_code 双重定位，二者必须指向同一张单。"""
        factory = APIRequestFactory()
        body = {"asn_code": "ASN-3", "supplier": "S1",
                "goodsData": [{"goods_code": "G1", "goods_actual_qty": 5}]}
        raw = factory.put(f"/asn/sorted/{self.doc.pk}/", body, format="json", HTTP_OPERATOR="u-1")
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid="tenant-a")
        request.user = SimpleNamespace(is_authenticated=True)

        view = AsnSortedViewSet()
        view.request = request
        view.kwargs = {"pk": self.doc.pk}
        view.action = "update"
        view.format_kwarg = None
        resp = view.update(request)

        self.assertEqual(resp.status_code, 200)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.asn_status, 4)

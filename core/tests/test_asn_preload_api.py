"""接口级测试：ASN 确认（POST /asn/preload/<pk>/）接线后的行为。

不依赖鉴权栈：直接构造 DRF Request 并给视图注入 auth.openid，
这样测的是"视图 + 服务 + 领域"的行为，而不是 JWT 解析。

关键性质：
1. 成功：状态 1->2、库存分桶移动、审计恰一条；
2. 重复确认：409，且库存与审计都不再变化（旧实现是静默再跑一遍）；
3. 任一步失败：状态、库存、审计全部回滚（旧实现是四张表各写各的）。
"""

from types import SimpleNamespace

from django.http import Http404
from django.test import TestCase
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from asn.models import AsnDetailModel, AsnListModel
from asn.views import AsnPreLoadViewSet
from core.api import DomainAPIException
from core.models import StateTransition
from stock.models import StockListModel
from warehouse.models import ListModel as WarehouseModel
from core.tests.asn_ledger_fixture import (
    ensure_goods_and_warehouse, seed_ledger_chain,
)


class AsnPreLoadApiTest(TestCase):
    def setUp(self):
        self.doc = AsnListModel.objects.create(
            asn_code="ASN-1", asn_status=1, creater="t", openid="tenant-a",
            supplier="", bar_code="",
        )
        self.detail = AsnDetailModel.objects.create(
            asn_code="ASN-1", asn_status=1, goods_code="G1", goods_desc="螺丝",
            goods_qty=5, openid="tenant-a", supplier="", creater="t",
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", goods_qty=5, asn_stock=5,
            pre_load_stock=0, onhand_stock=0, openid="tenant-a", supplier="",
        )

        # 账本前置：把链条推到本用例所在阶段（视图现在会双写账本）
        ensure_goods_and_warehouse("tenant-a")
        seed_ledger_chain(tenant="tenant-a", goods_code="G1", qty=5, doc_no="ASN-1", line_no=self.detail.id, upto="asn")



    def _call(self, pk=None, openid="tenant-a", operator="u-1", payload=None):
        pk = self.doc.pk if pk is None else pk
        factory = APIRequestFactory()
        raw = factory.post(f"/asn/preload/{pk}/", payload or {}, format="json",
                           HTTP_OPERATOR=operator)
        # 直接构造 DRF Request 时必须显式给 parsers，否则 .data 解析会报 UnsupportedMediaType
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=openid)
        request.user = SimpleNamespace(is_authenticated=True)

        view = AsnPreLoadViewSet()
        view.request = request
        view.kwargs = {"pk": pk}
        view.action = "create"
        view.format_kwarg = None
        return view.create(request, pk)

    def test_confirm_moves_state_stock_and_writes_one_audit(self):
        resp = self._call()
        self.assertEqual(resp.status_code, 200)

        self.doc.refresh_from_db()
        self.stock.refresh_from_db()
        self.detail.refresh_from_db()

        self.assertEqual(self.doc.asn_status, 2)
        self.assertEqual((self.stock.asn_stock, self.stock.pre_load_stock), (0, 5))
        self.assertEqual(self.detail.asn_status, 2)
        self.assertEqual(StateTransition.objects.count(), 1)
        row = StateTransition.objects.get()
        self.assertEqual((row.from_state, row.to_state, row.event), ("draft", "confirmed", "confirm"))
        self.assertEqual(row.operator_id, "u-1")

    def test_duplicate_confirm_returns_409_without_side_effects(self):
        self._call()
        stock_before = StockListModel.objects.get(pk=self.stock.pk)

        with self.assertRaises(DomainAPIException) as ctx:
            self._call()
        self.assertEqual(ctx.exception.status_code, 409)

        self.doc.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(self.doc.asn_status, 2)
        self.assertEqual(StateTransition.objects.count(), 1)
        self.assertEqual(self.stock.asn_stock, stock_before.asn_stock)
        self.assertEqual(self.stock.pre_load_stock, stock_before.pre_load_stock)

    def test_missing_detail_returns_422_and_keeps_state(self):
        AsnDetailModel.objects.all().delete()
        with self.assertRaises(DomainAPIException) as ctx:
            self._call()
        self.assertEqual(ctx.exception.status_code, 422)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.asn_status, 1)
        self.assertEqual(StateTransition.objects.count(), 0)

    def test_tenant_mismatch_is_not_reachable(self):
        # 查询集按 openid 过滤，跨租户单据根本取不到 -> 404（比 403 更少泄露存在性）
        with self.assertRaises(Http404):
            self._call(openid="tenant-b")
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.asn_status, 1)
        self.assertEqual(StateTransition.objects.count(), 0)

    def test_missing_stock_row_returns_422_not_500(self):
        StockListModel.objects.all().delete()
        with self.assertRaises(DomainAPIException) as ctx:
            self._call()
        self.assertEqual(ctx.exception.status_code, 422)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.asn_status, 1)
        self.assertEqual(StateTransition.objects.count(), 0)

    def test_insufficient_asn_stock_is_rejected_not_clamped(self):
        StockListModel.objects.filter(pk=self.stock.pk).update(asn_stock=2)
        with self.assertRaises(DomainAPIException) as ctx:
            self._call()
        self.assertEqual(ctx.exception.status_code, 422)
        self.stock.refresh_from_db()
        self.doc.refresh_from_db()
        self.assertEqual(self.stock.asn_stock, 2, "不允许把负数截断为 0")
        self.assertEqual(self.doc.asn_status, 1)
        self.assertEqual(StateTransition.objects.count(), 0)

    def test_failure_on_second_line_rolls_back_everything(self):
        # 第二行对应商品没有库存记录 -> 整单回滚，第一行的库存移动也必须撤销
        AsnDetailModel.objects.create(
            asn_code="ASN-1", asn_status=1, goods_code="G2", goods_desc="螺母",
            goods_qty=3, openid="tenant-a", supplier="", creater="t",
        )
        with self.assertRaises(DomainAPIException) as ctx:
            self._call()
        self.assertEqual(ctx.exception.status_code, 422)

        self.doc.refresh_from_db()
        self.stock.refresh_from_db()
        self.detail.refresh_from_db()
        self.assertEqual(self.doc.asn_status, 1)
        self.assertEqual((self.stock.asn_stock, self.stock.pre_load_stock), (5, 0))
        self.assertEqual(self.detail.asn_status, 1)
        self.assertEqual(StateTransition.objects.count(), 0)

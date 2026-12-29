"""签收（5→6）接口测试：多收/少收/破损、字段名兼容、失败不动状态。"""

from types import SimpleNamespace

from django.test import TestCase
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from core.api import DomainAPIException
from core.models import StateTransition
from dn.models import DnDetailModel, DnListModel
from dn.views import DnPODViewSet

TENANT = "tenant-a"


class PodApiTest(TestCase):
    def setUp(self):
        self.doc = DnListModel.objects.create(
            dn_code="DN-POD", dn_status=5, creater="t", openid=TENANT, customer="C1",
            bar_code="",
        )
        self.detail = DnDetailModel.objects.create(
            dn_code="DN-POD", dn_status=5, goods_code="G1", goods_desc="螺丝",
            goods_qty=10, picked_qty=10, intransit_qty=10, openid=TENANT,
            customer="C1", creater="t",
        )

    def _view(self, payload):
        factory = APIRequestFactory()
        raw = factory.post("/dn/pod/", payload, format="json", HTTP_OPERATOR="u-1")
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=TENANT)
        request.user = SimpleNamespace(is_authenticated=True)

        view = DnPODViewSet()
        view.request = request
        view.kwargs = {"pk": self.doc.pk}
        view.action = "create"
        view.format_kwarg = None
        return view, request

    def _pod(self, **line):
        view, request = self._view({"dn_code": "DN-POD", "customer": "C1",
                                    "goodsData": [dict(goods_code="G1", **line)]})
        return view.create(request, self.doc.pk)

    def test_exact_receipt(self):
        resp = self._pod(delivery_actual_qty=10, delivery_damage_qty=0)
        self.assertEqual(resp.status_code, 200)

        self.doc.refresh_from_db()
        self.detail.refresh_from_db()
        self.assertEqual(self.doc.dn_status, 6)
        self.assertEqual(self.detail.dn_status, 6)
        self.assertEqual((self.detail.delivery_actual_qty, self.detail.delivery_shortage_qty,
                          self.detail.delivery_more_qty), (10, 0, 0))
        self.assertEqual(StateTransition.objects.filter(event="close").count(), 1)

    def test_shortage_and_damage(self):
        self._pod(delivery_actual_qty=7, delivery_damage_qty=2)
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.delivery_shortage_qty, 3)
        self.assertEqual(self.detail.delivery_damage_qty, 2)
        self.assertEqual(self.detail.delivery_more_qty, 0)

    def test_more_received(self):
        self._pod(delivery_actual_qty=12, delivery_damage_qty=0)
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.delivery_more_qty, 2)
        self.assertEqual(self.detail.delivery_shortage_qty, 0)

    def test_legacy_field_name_accepted(self):
        # 旧前端把实收量放在 intransit_qty（N15）
        self._pod(intransit_qty=9, delivery_damage_qty=0)
        self.detail.refresh_from_db()
        self.assertEqual((self.detail.delivery_actual_qty, self.detail.delivery_shortage_qty), (9, 1))

    def test_damage_over_actual_rejected_and_state_kept(self):
        with self.assertRaises(DomainAPIException) as ctx:
            self._pod(delivery_actual_qty=5, delivery_damage_qty=6)
        self.assertEqual(ctx.exception.status_code, 422)

        self.doc.refresh_from_db()
        self.detail.refresh_from_db()
        self.assertEqual(self.doc.dn_status, 5, "校验失败时单头不得推进（N13）")
        self.assertEqual(self.detail.delivery_actual_qty, 0)
        self.assertEqual(StateTransition.objects.count(), 0)

    def test_unknown_goods_rejected(self):
        view, request = self._view({"dn_code": "DN-POD", "goodsData": [
            {"goods_code": "NOPE", "delivery_actual_qty": 1}]})
        with self.assertRaises(DomainAPIException) as ctx:
            view.create(request, self.doc.pk)
        self.assertEqual(ctx.exception.status_code, 422)

    def test_wrong_state_rejected(self):
        DnListModel.objects.filter(pk=self.doc.pk).update(dn_status=4)
        with self.assertRaises(DomainAPIException) as ctx:
            self._pod(delivery_actual_qty=10)
        self.assertEqual(ctx.exception.status_code, 409)

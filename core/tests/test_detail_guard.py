"""明细行的增删改必须服从单头状态。

单头有状态机把着，但明细行走的是另一套视图（`detail/` 的 post/put/delete）。
旧系统经典缺陷是"单头锁住了、明细没锁"——已发运的单据还能加一行需求，
或者把已上架的入库行删掉，账本与计数各说各话。

本文件守：单头一旦离开草稿，明细**不允许新增**；修改只在草稿态；删除只允许欠货行。
"""

from types import SimpleNamespace

from django.test import TestCase
from rest_framework.exceptions import APIException
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from asn.models import AsnDetailModel, AsnListModel
from asn.views import AsnDetailViewSet
from customer.models import ListModel as CustomerModel
from dn.models import DnDetailModel, DnListModel
from dn.views import DnDetailViewSet
from goods.models import ListModel as GoodsModel
from staff.models import ListModel as StaffModel
from supplier.models import ListModel as SupplierModel
from userprofile.models import Users as UsersModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-detail-guard"


class _RequestMixin:
    def _post(self, path, payload):
        factory = APIRequestFactory()
        raw = factory.post(path, payload, format="json", HTTP_OPERATOR="1")
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=TENANT)
        request.user = SimpleNamespace(is_authenticated=True)
        return request

    def _masters(self, supplier: bool = False):
        GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t",
            bar_code="", goods_weight=1, unit_volume=1, goods_price=10, goods_cost=8,
        )
        UsersModel.objects.create(
            openid=TENANT, name="测试", appid="wx-test", t_code="t", ip="127.0.0.1",
        )
        StaffModel.objects.create(id=1, staff_name="张三", staff_type="普通",
                                  openid=TENANT)
        WarehouseModel.objects.create(
            warehouse_name="仓", warehouse_city="上海", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        if supplier:
            SupplierModel.objects.create(supplier_name="S1", openid=TENANT, creater="t")


class DnDetailGuardTest(_RequestMixin, TestCase):
    def setUp(self):
        self._masters()
        CustomerModel.objects.create(customer_name="C1", customer_city="上海",
                                     openid=TENANT, creater="t")

    def _payload(self):
        return {"dn_code": "DN-1", "customer": "C1", "creater": "张三",
                "goods_code": ["G1"], "goods_desc": ["螺丝"], "goods_qty": [3]}

    def _create_detail(self):
        view = DnDetailViewSet()
        request = self._post("/dn/detail/", self._payload())
        view.request = request
        view.action = "create"
        view.format_kwarg = None
        view.kwargs = {}
        return view.create(request)

    def _dn(self, status):
        return DnListModel.objects.create(
            openid=TENANT, dn_code="DN-1", dn_status=status, customer="C1", creater="t",
        )

    def test_cannot_add_line_to_shipped_document(self):
        self._dn(5)
        before = DnDetailModel.objects.count()

        with self.assertRaises(APIException) as ctx:
            self._create_detail()
        self.assertIn("状态", str(ctx.exception), f"实际：{ctx.exception}")
        self.assertEqual(DnDetailModel.objects.count(), before, "被拒后不得新增明细行")

    def test_cannot_add_line_to_picking_document(self):
        self._dn(3)
        with self.assertRaises(APIException) as ctx:
            self._create_detail()
        self.assertIn("状态", str(ctx.exception), f"实际：{ctx.exception}")

    def test_can_add_line_to_draft_document(self):
        self._dn(1)
        resp = self._create_detail()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(DnDetailModel.objects.filter(openid=TENANT).count(), 1)


class AsnDetailGuardTest(_RequestMixin, TestCase):
    def setUp(self):
        self._masters(supplier=True)

    def _payload(self):
        return {"asn_code": "ASN-1", "supplier": "S1", "creater": "张三",
                "goods_code": ["G1"], "goods_desc": ["螺丝"], "goods_qty": [3]}

    def _create_detail(self):
        view = AsnDetailViewSet()
        request = self._post("/asn/detail/", self._payload())
        view.request = request
        view.action = "create"
        view.format_kwarg = None
        view.kwargs = {}
        return view.create(request)

    def test_cannot_add_line_to_received_document(self):
        AsnListModel.objects.create(openid=TENANT, asn_code="ASN-1", asn_status=4,
                                    supplier="S1", creater="t", bar_code="")
        before = AsnDetailModel.objects.count()

        with self.assertRaises(APIException) as ctx:
            self._create_detail()
        self.assertIn("状态", str(ctx.exception), f"实际：{ctx.exception}")
        self.assertEqual(AsnDetailModel.objects.count(), before)

    def test_can_add_line_to_draft_document(self):
        AsnListModel.objects.create(openid=TENANT, asn_code="ASN-1", asn_status=1,
                                    supplier="S1", creater="t", bar_code="")
        resp = self._create_detail()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(AsnDetailModel.objects.filter(openid=TENANT).count(), 1)

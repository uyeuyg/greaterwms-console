"""单号重复：证明"同号即串单"，并守住两处建头的事务。

背景：单号是"读最后一个号 +1"，`asnlist/dnlist` 上没有唯一约束，明细按 `asn_code`
字符串关联。并发建单（或补录）撞号后，两家供应商的明细会出现在同一张单下，
收货、分拣、发运都照单执行——这是数据正确性问题，不是显示问题。
"""

import io
from types import SimpleNamespace
from unittest.mock import patch

from asn.models import AsnDetailModel, AsnListModel
from asn.views import AsnListViewSet
from core.management.commands.doc_code_dupes import Command as DupesCommand
from dn.models import DnListModel
from dn.views import DnListViewSet
from django.core.management import call_command
from django.test import TestCase
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory
from scanner.models import ListModel as ScannerModel
from staff.models import ListModel as StaffModel
from supplier.models import ListModel as SupplierModel
from userprofile.models import Users as UsersModel
from warehouse.models import ListModel as WarehouseModel

T = "tenant-dupe"


class DocCodeCollisionTest(TestCase):
    def setUp(self):
        WarehouseModel.objects.create(
            warehouse_name="仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=T,
        )
        UsersModel.objects.create(openid=T, name="张三", appid="wx", t_code="t", ip="1")
        StaffModel.objects.create(id=1, staff_name="张三", staff_type="普通", openid=T)
        SupplierModel.objects.create(supplier_name="S1", openid=T, creater="t")

    # ---------- 1. 同号的后果 ----------
    def test_same_code_merges_details_of_two_documents(self):
        AsnListModel.objects.create(openid=T, asn_code="ASN-DUP", asn_status=1,
                                    supplier="S1", creater="t", bar_code="")
        AsnListModel.objects.create(openid=T, asn_code="ASN-DUP", asn_status=1,
                                    supplier="S2", creater="t", bar_code="")
        AsnDetailModel.objects.create(openid=T, asn_code="ASN-DUP", asn_status=1,
                                      supplier="S1", goods_code="G1", goods_qty=5,
                                      creater="t")
        AsnDetailModel.objects.create(openid=T, asn_code="ASN-DUP", asn_status=1,
                                      supplier="S2", goods_code="G1", goods_qty=7,
                                      creater="t")

        lines = AsnDetailModel.objects.filter(openid=T, asn_code="ASN-DUP", is_delete=False)
        self.assertEqual(lines.count(), 2)
        self.assertEqual(sorted(lines.values_list("supplier", flat=True)), ["S1", "S2"],
                         "同号单据的明细已经混在一起——按单号查就是两家供应商的货")
        self.assertEqual(AsnListModel.objects.filter(openid=T, asn_code="ASN-DUP").count(), 2,
                         "库里允许两单同号（没有唯一约束）")

    # ---------- 2. 检测命令 ----------
    def test_dupes_command_finds_and_fails(self):
        AsnListModel.objects.create(openid=T, asn_code="ASN-DUP", asn_status=1,
                                    supplier="S1", creater="t", bar_code="")
        AsnListModel.objects.create(openid=T, asn_code="ASN-DUP", asn_status=1,
                                    supplier="S2", creater="t", bar_code="")

        out = io.StringIO()
        call_command("doc_code_dupes", "--tenant", T, stdout=out)
        text = out.getvalue()
        self.assertIn("ASN-DUP", text)

        with self.assertRaises(SystemExit) as ctx:
            call_command("doc_code_dupes", "--tenant", T, "--fail-on-dupes",
                         stdout=io.StringIO())
        self.assertEqual(ctx.exception.code, 1)

    def test_dupes_command_clean_exits_zero(self):
        AsnListModel.objects.create(openid=T, asn_code="ASN-1", asn_status=1,
                                    supplier="S1", creater="t", bar_code="")
        out = io.StringIO()
        call_command("doc_code_dupes", "--tenant", T, "--fail-on-dupes", stdout=out)
        self.assertIn("无重复单号", out.getvalue())

    # ---------- 3. 建头事务 ----------
    def _request(self, payload):
        raw = APIRequestFactory().post("/asn/", payload, format="json", HTTP_OPERATOR="1")
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=T)
        request.user = SimpleNamespace(is_authenticated=True)
        return request

    def test_asn_header_creation_is_atomic(self):
        payload = {"asn_code": "ASN-NEW", "supplier": "S1", "asn_status": 1,
                   "bar_code": "x", "creater": "t"}
        view = AsnListViewSet()
        request = self._request(payload)
        view.request = request
        view.action = "create"
        view.format_kwarg = None
        view.kwargs = {}

        with patch.object(ScannerModel, "objects") as manager:
            manager.create.side_effect = RuntimeError("模拟建扫码码失败")
            with self.assertRaises(RuntimeError):
                view.create(request)

        self.assertEqual(AsnListModel.objects.filter(openid=T).count(), 0,
                         "建扫码码失败后，单据头必须回滚（否则留下缺条码的单据）")

    def test_dn_header_creation_is_atomic(self):
        from customer.models import ListModel as CustomerModel

        CustomerModel.objects.create(customer_name="C1", customer_city="上海",
                                     openid=T, creater="t")
        payload = {"dn_code": "DN-NEW", "customer": "C1", "dn_status": 1,
                   "bar_code": "x", "creater": "t"}
        view = DnListViewSet()
        raw = APIRequestFactory().post("/dn/", payload, format="json", HTTP_OPERATOR="1")
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=T)
        request.user = SimpleNamespace(is_authenticated=True)
        view.request = request
        view.action = "create"
        view.format_kwarg = None
        view.kwargs = {}

        with patch.object(ScannerModel, "objects") as manager:
            manager.create.side_effect = RuntimeError("模拟建扫码码失败")
            with self.assertRaises(RuntimeError):
                view.create(request)

        self.assertEqual(DnListModel.objects.filter(openid=T).count(), 0,
                         "建扫码码失败后，出库单头必须回滚")

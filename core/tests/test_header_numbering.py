"""建头改走分配器：连建两张单，单号必须不同且递增。

这是"同号即串单"的正面防线：只要 create 又退回"读末号 +1"，本用例在并发下才会红，
所以这里额外断言"分配器真的被调用了"（单据号符合分配器格式，且 seq 表被推进）。
"""

from types import SimpleNamespace

from core.models import DocNumberSeq
from django.test import TestCase
from django.utils import timezone
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory
from asn.views import AsnListViewSet
from staff.models import ListModel as StaffModel
from supplier.models import ListModel as SupplierModel
from userprofile.models import Users as UsersModel
from warehouse.models import ListModel as WarehouseModel

T = "tenant-callsite"


class HeaderNumberingTest(TestCase):
    def setUp(self):
        WarehouseModel.objects.create(
            warehouse_name="仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=T,
        )
        UsersModel.objects.create(openid=T, name="张三", appid="wx", t_code="t", ip="1")
        StaffModel.objects.create(id=1, staff_name="张三", staff_type="普通", openid=T)
        SupplierModel.objects.create(supplier_name="S1", openid=T, creater="t")

    def _create(self, query=""):
        payload = {"supplier": "S1", "asn_status": 1, "bar_code": "x", "creater": "t"}
        raw = APIRequestFactory().post(f"/asn/{query}", payload, format="json",
                                      HTTP_OPERATOR="1")
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=T)
        request.user = SimpleNamespace(is_authenticated=True)
        view = AsnListViewSet()
        view.request = request
        view.action = "create"
        view.format_kwarg = None
        view.kwargs = {}
        return view.create(request).data["asn_code"]

    def test_two_creates_get_distinct_increasing_codes(self):
        day = timezone.now().strftime("%Y%m%d")
        first = self._create()
        second = self._create()
        self.assertEqual(first, f"ASN{day}1")
        self.assertEqual(second, f"ASN{day}2")
        self.assertNotEqual(first, second)

        row = DocNumberSeq.objects.get(tenant_id=T, doc_type="ASN")
        self.assertEqual(row.last_no, 2, "分配器应当被推进（说明真的走了分配器）")

    def test_custom_code_still_wins(self):
        code = self._create("?custom_asn=ASN-CUSTOM-1")
        self.assertEqual(code, "ASN-CUSTOM-1")
        self.assertFalse(DocNumberSeq.objects.filter(tenant_id=T).exists(),
                         "自定义单号不该推进分配器")

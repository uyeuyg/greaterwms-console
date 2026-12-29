"""盘点列表接口的租户隔离：GET 不得删除或返回别家的盘点行。

缺陷（修复前）：`GET /cyclecount/goods/?goods_code=G1` 内部的删除与查询都缺 `openid`。
库位名在各租户高度重名（A-01 几乎人人都有），所以这不是理论问题：
A 租户打开盘点页会删掉 B 租户同行同商品的盘点行，并把 B 的行一起返回。
"""

from types import SimpleNamespace

from binset.models import ListModel as BinModel
from cyclecount.models import ManualCyclecountModeModel
from cyclecount.views import GetGoodsCyclecountViewSet
from django.test import TestCase
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory
from staff.models import ListModel as StaffModel
from userprofile.models import Users as UsersModel
from stock.models import StockBinModel

A = "tenant-cc-a"
B = "tenant-cc-b"
CODE = "G1"


class CyclecountListTenantScopeTest(TestCase):
    def setUp(self):
        UsersModel.objects.create(openid=A, name="张三", appid="wx", t_code="t", ip="1")
        StaffModel.objects.create(id=1, staff_name="张三", staff_type="普通", openid=A)
        BinModel.objects.create(bin_name="A-01", bin_size="M", bin_property="Normal",
                                creater="t", openid=A, bar_code="", empty_label=False)
        StockBinModel.objects.create(
            openid=A, bin_name="A-01", goods_code=CODE, goods_desc="螺丝",
            goods_qty=5, bin_property="Normal", t_code="t",
            create_time=__import__("django.utils.timezone", fromlist=["now"]).now(),
        )
        # 另一个租户在同一个库位名、同一个商品上已有盘点行
        ManualCyclecountModeModel.objects.create(
            openid=B, creater="李四", cyclecount_status=0, bin_name="A-01",
            goods_code=CODE, goods_qty=9, physical_inventory=0, difference=0, t_code="x",
        )

    def _request(self):
        factory = APIRequestFactory()
        raw = factory.get(f"/cyclecount/goods/?goods_code={CODE}",
                          HTTP_OPERATOR="1", HTTP_LANGUAGE="zh-hans")
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=A)
        request.user = SimpleNamespace(is_authenticated=True)
        return request

    def test_does_not_touch_or_return_other_tenant_rows(self):
        view = GetGoodsCyclecountViewSet()
        request = self._request()
        view.request = request
        view.action = "list"
        view.format_kwarg = None
        view.kwargs = {}

        response = view.list(request)

        b_rows = ManualCyclecountModeModel.objects.filter(openid=B)
        self.assertEqual(b_rows.count(), 1, "别家的盘点行被删掉了")
        self.assertEqual(int(b_rows.first().goods_qty), 9, "别家的盘点行被改动了")

        payload = response.data
        rows = payload["results"] if isinstance(payload, dict) and "results" in payload else payload
        for row in rows:
            self.assertNotIn(9, [row.get("goods_qty")], "返回结果里混进了别家的行")

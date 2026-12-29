"""写路径的原子性：中途失败必须整段回滚，不许留下"没有单据的在途货"。

缺陷证据（修复前实测）：
`asn/detail/` 建两行明细，第 2 行记账抛错后——
明细=0、流水=1、账本余额=5、计数 G1=(5,5) G2=(7,7)。
也就是凭空多出 12 件"在途货"：没有单据认领，也没有明细可收货，
而且**层1 对账不一定报错**（计数器与流水一起动了），现场根本查不出来。

修法：给写视图加 `@transaction.atomic`（不重排缩进，异常穿出即回滚）。
本文件用"第 2 次调用抛错"的桩来复现并守住这个不变量。
"""

from types import SimpleNamespace
from unittest.mock import patch

from asn.models import AsnDetailModel, AsnListModel
from asn.views import AsnDetailViewSet
from customer.models import ListModel as CustomerModel
from dn.models import DnDetailModel, DnListModel
from dn.views import DnDetailViewSet
from domain.errors import PreconditionFailed
from django.test import TestCase
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance, StockMove
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory
from staff.models import ListModel as StaffModel
from stock.models import StockListModel
from supplier.models import ListModel as SupplierModel
from userprofile.models import Users as UsersModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-atomic"


class _Base(TestCase):
    def setUp(self):
        WarehouseModel.objects.create(
            warehouse_name="仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        UsersModel.objects.create(openid=TENANT, name="测试", appid="wx", t_code="t", ip="1")
        StaffModel.objects.create(id=1, staff_name="张三", staff_type="普通", openid=TENANT)
        SupplierModel.objects.create(supplier_name="S1", openid=TENANT, creater="t")
        CustomerModel.objects.create(customer_name="C1", customer_city="上海",
                                     openid=TENANT, creater="t")
        for code in ("G1", "G2"):
            GoodsModel.objects.create(
                goods_code=code, goods_desc=code, openid=TENANT, creater="t",
                bar_code="", goods_weight=1, unit_volume=1, goods_price=10, goods_cost=8,
            )
            StockListModel.objects.create(goods_code=code, goods_desc=code, openid=TENANT)

    def _request(self, path, payload):
        raw = APIRequestFactory().post(path, payload, format="json", HTTP_OPERATOR="1")
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=TENANT)
        request.user = SimpleNamespace(is_authenticated=True)
        return request

    def _assert_untouched(self, label):
        stock = {
            s.goods_code: (int(s.goods_qty), int(s.asn_stock), int(s.dn_stock))
            for s in StockListModel.objects.filter(openid=TENANT)
        }
        self.assertEqual(StockMove.objects.filter(tenant_id=TENANT).count(), 0,
                         f"{label}：不应留下流水")
        self.assertEqual(
            sum(StockBalance.objects.filter(tenant_id=TENANT).values_list("qty", flat=True)), 0,
            f"{label}：不应留下账本余额",
        )
        for code, (qty, asn_stock, dn_stock) in stock.items():
            self.assertEqual((qty, asn_stock, dn_stock), (0, 0, 0),
                             f"{label}：{code} 的计数未回滚")


class AsnDetailAtomicityTest(_Base):
    def test_partial_failure_rolls_back_everything(self):
        AsnListModel.objects.create(openid=TENANT, asn_code="ASN-1", asn_status=1,
                                    supplier="S1", creater="t", bar_code="")
        import asn.views as asn_views

        real = asn_views.record_order
        calls = {"n": 0}

        def flaky(**kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise PreconditionFailed("模拟第 2 行记账失败")
            return real(**kwargs)

        view = AsnDetailViewSet()
        request = self._request("/asn/detail/", {
            "asn_code": "ASN-1", "supplier": "S1",
            "goods_code": ["G1", "G2"], "goods_qty": [5, 7],
        })
        view.request = request
        view.action = "create"
        view.format_kwarg = None
        view.kwargs = {}

        with patch.object(asn_views, "record_order", side_effect=flaky):
            with self.assertRaises(PreconditionFailed):
                view.create(request)

        self.assertEqual(AsnDetailModel.objects.filter(openid=TENANT).count(), 0)
        self._assert_untouched("ASN 建明细")


class DnDetailAtomicityTest(_Base):
    def test_partial_failure_rolls_back_everything(self):
        DnListModel.objects.create(openid=TENANT, dn_code="DN-1", dn_status=1,
                                   customer="C1", creater="t")
        import dn.views as dn_views

        real = dn_views.adjust_counters
        calls = {"n": 0}

        def flaky(**kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise PreconditionFailed("模拟第 2 行扣占用失败")
            return real(**kwargs)

        view = DnDetailViewSet()
        request = self._request("/dn/detail/", {
            "dn_code": "DN-1", "customer": "C1",
            "goods_code": ["G1", "G2"], "goods_qty": [5, 7],
        })
        view.request = request
        view.action = "create"
        view.format_kwarg = None
        view.kwargs = {}

        with patch.object(dn_views, "adjust_counters", side_effect=flaky):
            with self.assertRaises(PreconditionFailed):
                view.create(request)

        self.assertEqual(DnDetailModel.objects.filter(openid=TENANT).count(), 0)
        self._assert_untouched("DN 建明细")

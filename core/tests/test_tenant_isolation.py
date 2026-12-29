"""租户隔离测试：一个租户不得通过接口操作另一个租户的单据。

为什么单独测这一层：
所有查询都带 `openid=request.auth.openid`，看起来天然隔离；但只要有一个接口
用 `get_object()` 取单据而查询集没带租户条件，就会变成"能看、能改别人的单"。
这类漏洞不会在日常使用中暴露，只会在出事时暴露。

测试策略：造 A、B 两个租户各一张单，用 A 的身份去打 B 的单据，
要求**拒绝**（404 或业务错误），且 B 的数据不得被改动。
"""

import io
from types import SimpleNamespace

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from asn.models import AsnDetailModel, AsnListModel
from asn.services.putaway import STAGE_SORTED_BIN
from binset.models import ListModel as BinModel
from django.core.management.base import CommandError
from core.api import DomainAPIException
from dn.models import DnDetailModel, DnListModel, PickingListModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

A = "tenant-a"
B = "tenant-b"


def _req(method, path, payload=None, tenant=A):
    factory = APIRequestFactory()
    raw = getattr(factory, method)(path, payload or {}, format="json", HTTP_OPERATOR="u-1")
    request = Request(raw, parsers=[JSONParser()])
    request.auth = SimpleNamespace(openid=tenant)
    request.user = SimpleNamespace(is_authenticated=True)
    return request


class TenantIsolationTest(TestCase):
    def setUp(self):
        # 两个租户各自的主数据
        for tenant in (A, B):
            WarehouseModel.objects.create(
                warehouse_name=f"仓-{tenant}", warehouse_city="", warehouse_address="",
                warehouse_contact="", warehouse_manager="", creater="t", openid=tenant,
            )
            GoodsModel.objects.create(
                goods_code="G1", goods_desc="螺丝", openid=tenant, creater="t", bar_code="",
            )
            BinModel.objects.create(
                bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
                openid=tenant, bar_code="", zone_id=1, capacity=100,
            )
            BinModel.objects.create(
                bin_name=STAGE_SORTED_BIN, bin_size="", bin_property="Normal",
                creater="system", openid=tenant, bar_code="", is_staging=True,
            )
            StockListModel.objects.create(
                goods_code="G1", goods_desc="螺丝", openid=tenant,
                can_order_stock=10, onhand_stock=10, sorted_stock=10, dn_stock=0,
            )

        self.dn_b = DnListModel.objects.create(
            dn_code="DN-B", dn_status=1, creater="t", openid=B, customer="CB", bar_code="",
        )
        DnDetailModel.objects.create(
            dn_code="DN-B", dn_status=1, goods_code="G1", goods_desc="螺丝",
            goods_qty=5, openid=B, customer="CB", creater="t",
        )

        self.asn_b = AsnListModel.objects.create(
            asn_code="ASN-B", asn_status=4, creater="t", openid=B, supplier="SB", bar_code="",
        )
        AsnDetailModel.objects.create(
            asn_code="ASN-B", asn_status=4, goods_code="G1", goods_desc="螺丝",
            goods_qty=5, goods_actual_qty=5, sorted_qty=0, openid=B, supplier="SB", creater="t",
        )

        StockBalance.objects.create(
            tenant_id=B, warehouse_id=1,
            bin_id=BinModel.objects.get(openid=B, bin_name=STAGE_SORTED_BIN).id,
            sku_id=GoodsModel.objects.get(openid=B, goods_code="G1").id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=5,
        )

    # ---------- 出库 ----------
    def _run_capturing(self, **kwargs) -> tuple[str, bool]:
        """运行体检并返回 (输出, 是否以失败退出)。"""
        from django.core.management.base import CommandError as _CE

        out = io.StringIO()
        failed = False
        try:
            call_command("inventory_check", stdout=out, **kwargs)
        except _CE:
            failed = True
        return out.getvalue(), failed

    def test_cannot_release_other_tenant_document(self):
        from dn.views import DnNewOrderViewSet

        request = _req("post", "/dn/neworder/1/", tenant=A)
        view = DnNewOrderViewSet()
        view.request = request
        view.kwargs = {"pk": self.dn_b.pk}
        view.action = "create"
        view.format_kwarg = None

        with self.assertRaises((DomainAPIException, Exception)):
            view.create(request, self.dn_b.pk)

        self.dn_b.refresh_from_db()
        self.assertEqual(self.dn_b.dn_status, 1, "别家单据状态不得被改动")

    def test_cannot_allocate_other_tenant_document(self):
        from django.http import Http404

        from dn.views import DnOrderReleaseViewSet

        DnListModel.objects.filter(pk=self.dn_b.pk).update(dn_status=2)
        request = _req("put", "/dn/orderrelease/1/", tenant=A)
        view = DnOrderReleaseViewSet()
        view.request = request
        view.kwargs = {"pk": self.dn_b.pk}
        view.action = "update"
        view.format_kwarg = None

        with self.assertRaises(Http404):
            view.update(request, self.dn_b.pk)   # 查询集按租户过滤 -> 看不到

        self.assertEqual(PickingListModel.objects.filter(openid=B).count(), 0)

    def test_cannot_view_other_tenant_dn_detail(self):
        from django.http import Http404

        from dn.views import DnDetailViewSet

        request = _req("get", "/dn/detail/1/", tenant=A)
        view = DnDetailViewSet()
        view.request = request
        view.kwargs = {"pk": self.dn_b.pk}
        view.action = "retrieve"
        view.format_kwarg = None

        with self.assertRaises(Http404):
            view.get_object()      # get_object 走查询集，租户不符即 404

    # ---------- 入库 ----------
    def test_cannot_putaway_other_tenant_detail(self):
        from django.http import Http404

        from asn.views import MoveToBinViewSet

        detail_b = AsnDetailModel.objects.get(openid=B, asn_code="ASN-B")
        request = _req("post", "/asn/movetobin/1/", {
            "asn_code": "ASN-B", "goods_code": "G1", "bin_name": "A-01", "qty": 5,
        }, tenant=A)
        view = MoveToBinViewSet()
        view.request = request
        view.kwargs = {"pk": detail_b.pk}
        view.action = "create"
        view.format_kwarg = None

        with self.assertRaises(Http404):
            view.create(request, detail_b.pk)

        self.assertEqual(
            StockBalance.objects.filter(tenant_id=B).count(), 1,
            "别家账本不得被写入",
        )

    # ---------- 对账与体检 ----------
    def test_check_reports_only_its_own_tenant(self):
        from inventory.management.commands.inventory_check import Command
        import io

        cmd = Command(stdout=io.StringIO(), stderr=io.StringIO(), no_color=True)
        try:
            cmd.handle(tenant=A)
        except CommandError:
            pass      # 有问题的场景下以失败退出（新契约），输出仍要检查
        out = cmd.stdout.getvalue()
        self.assertIn(A, out)
        self.assertNotIn(f"租户 {B}", out, "不得把别家租户纳入体检输出")

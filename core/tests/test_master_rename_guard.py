"""主数据改名的前置拦截 + 悬空引用兜底。

背景（实测）：在途单据存在时把 `G1` 改成 `G9`，之后
- 按旧编码拣货 -> "商品主数据不存在: G1"
- 按新编码拣货 -> "库位明细不存在: A-01/G9"

两条路都走不通，单据永久卡在"拣货中"，预占一直占着可用量；
而账本用 ID，完全正常，所以对账不会报警。

要证的四件事：
1. 有引用时改名被拒，且**拒的理由能指导现场**（说清被什么引用）；
2. 没有引用时可以改名（否则这功能等于废掉，人会去直接改库）；
3. 库位改名同理；
4. 历史已经悬空的数据，体检要能看见。
"""

from types import SimpleNamespace

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone
from rest_framework.exceptions import APIException
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from binproperty.models import ListModel as BinProperty
from binset.models import ListModel as BinModel
from binsize.models import ListModel as BinSize
from core.master_refs import bin_rename_blockers, goods_rename_blockers
from dn.models import DnDetailModel, PickingListModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from stock.models import StockBinModel, StockListModel

TENANT = "tenant-rename"


class RenameBlockerUnitTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )

    def test_goods_blocked_by_inflight_detail(self):
        DnDetailModel.objects.create(
            openid=TENANT, dn_code="DN-1", dn_status=3, goods_code="G1",
            goods_qty=5, creater="t",
        )
        reasons = goods_rename_blockers(TENANT, "G1", self.goods.id)
        self.assertTrue(reasons, "在途明细存在时必须阻止改名")
        self.assertIn("在途", "；".join(reasons))
        self.assertIn("DN-1", "；".join(reasons), "要能看出是哪张单")

    def test_goods_blocked_by_ledger_balance(self):
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=1, bin_id=self.bin.id, sku_id=self.goods.id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=7,
        )
        reasons = goods_rename_blockers(TENANT, "G1", self.goods.id)
        self.assertIn("账本", "；".join(reasons))

    def test_goods_allowed_when_nothing_references_it(self):
        self.assertEqual(
            goods_rename_blockers(TENANT, "G1", self.goods.id), [],
            "没有任何引用时必须允许改名，否则现场会绕过系统直接改库",
        )

    def test_bin_blocked_by_stock(self):
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=3, bin_property="Normal", t_code="t",
            create_time=timezone.now(),
        )
        reasons = bin_rename_blockers(TENANT, "A-01", self.bin.id)
        self.assertIn("库位明细", "；".join(reasons))

    def test_bin_allowed_when_empty(self):
        self.assertEqual(bin_rename_blockers(TENANT, "A-01", self.bin.id), [])


class RenameGuardThroughViewTest(TestCase):
    def setUp(self):
        BinSize.objects.create(openid=TENANT, bin_size="M", creater="t")
        BinProperty.objects.create(openid=TENANT, bin_property="Normal", creater="t")
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )

    def _request(self, method, payload):
        factory = APIRequestFactory()
        raw = getattr(factory, method)("/x/1/", payload, format="json", HTTP_OPERATOR="u-9")
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=TENANT)
        request.user = SimpleNamespace(is_authenticated=True)
        return request

    def test_goods_view_rejects_rename_with_inflight_doc(self):
        from goods.views import APIViewSet

        DnDetailModel.objects.create(
            openid=TENANT, dn_code="DN-1", dn_status=2, goods_code="G1",
            goods_qty=5, creater="t",
        )
        # 视图在改名守卫之前会先按 w/d/h 算体积，所以要带上这三个字段
        request = self._request("put", {"goods_code": "G9", "goods_w": 1.0,
                                        "goods_d": 1.0, "goods_h": 1.0})
        view = APIViewSet()
        view.request = request
        view.action = "update"
        view.format_kwarg = None
        view.kwargs = {"pk": self.goods.pk}

        with self.assertRaises(APIException) as ctx:
            view.update(request, self.goods.pk)
        self.assertIn("不能改编码", str(ctx.exception))
        self.goods.refresh_from_db()
        self.assertEqual(self.goods.goods_code, "G1", "被拒后编码不得变化")

    def test_bin_view_rejects_rename_with_stock(self):
        from binset.views import APIViewSet

        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=3, bin_property="Normal", t_code="t",
            create_time=timezone.now(),
        )
        request = self._request("put", {"bin_name": "A-99", "bin_size": "M",
                                        "bin_property": "Normal", "creater": "t"})
        view = APIViewSet()
        view.request = request
        view.action = "update"
        view.format_kwarg = None
        view.kwargs = {"pk": self.bin.pk}

        with self.assertRaises(APIException) as ctx:
            view.update(request, self.bin.pk)
        self.assertIn("不能改名", str(ctx.exception))
        self.bin.refresh_from_db()
        self.assertEqual(self.bin.bin_name, "A-01")


class StrandedRefCheckTest(TestCase):
    def test_open_task_pointing_to_missing_bin_is_reported(self):
        GoodsModel.objects.create(goods_code="G1", goods_desc="x", openid=TENANT,
                                  creater="t", bar_code="")
        BinModel.objects.create(bin_name="A-01", bin_size="M", bin_property="Normal",
                                creater="t", openid=TENANT, bar_code="")
        PickingListModel.objects.create(
            openid=TENANT, dn_code="DN-1", goods_code="G1", bin_name="A-01",
            pick_qty=5, picked_qty=0, picking_status=0, t_code="t", creater="t",
        )
        # 模拟改名：库位换成 A-99，任务仍指 A-01
        BinModel.objects.filter(openid=TENANT).update(bin_name="A-99")

        out = []

        class _Out:
            def write(self, msg=""):
                out.append(str(msg))

        with self.assertRaises(CommandError) as ctx:
            call_command("inventory_check", "--tenant", TENANT, stdout=_Out())
        self.assertIn("指向不存在的商品或库位", str(ctx.exception))
        self.assertIn("悬空引用", "".join(out), "样例行要能直接看到是哪条任务")

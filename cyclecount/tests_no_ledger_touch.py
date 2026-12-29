"""盘点不得污染账本：只写自己的表。

D6 的结论是"盘点不自动调账，只出报告"。既然不调账，就必须保证盘点过程**碰不到账本**，
否则"只出报告"就成了一句空话。

本测试在盘点前后对账本与旧表做快照，断言完全不变：
- `stock_balance` 行数与总量
- `stock_move` 笔数
- `stockbin` / `stocklist` 数量
"""

from types import SimpleNamespace

from django.test import TestCase
from django.utils import timezone
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from cyclecount.models import CyclecountModeDayModel
from cyclecount.views import CyclecountModeDayViewSet
from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import NO_BATCH, StockBalance, StockMove
from stock.models import StockBinModel, StockListModel

TENANT = "tenant-cc"


class CyclecountDoesNotTouchLedgerTest(TestCase):
    def setUp(self):
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        goods = GoodsModel.objects.create(
            id=1100, goods_code="G1", goods_desc="螺丝", openid=TENANT,
            creater="t", bar_code="",
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            goods_qty=10, onhand_stock=10, can_order_stock=10,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=10, pick_qty=0, picked_qty=0, bin_property="Normal",
            t_code="tc-1", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=1, bin_id=self.bin.id, sku_id=1100,
            batch_id=NO_BATCH, quality_state="GOOD", business_state="FREE", qty=10,
        )
        self.count_row = CyclecountModeDayModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1",
            goods_qty=10, physical_inventory=10, difference=0,
            t_code="tc-1", creater="t", cyclecount_status=0,
        )

    def _call(self, action, payload):
        factory = APIRequestFactory()
        raw = factory.post("/cyclecount/day/", payload, format="json")
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=TENANT)
        request.user = SimpleNamespace(is_authenticated=True)

        view = CyclecountModeDayViewSet()
        view.request = request
        view.action = action
        view.format_kwarg = None
        view.kwargs = {}
        return getattr(view, action)(request)

    def _snapshot(self):
        return {
            "balance_rows": StockBalance.objects.filter(tenant_id=TENANT).count(),
            "balance_qty": sum(
                StockBalance.objects.filter(tenant_id=TENANT).values_list("qty", flat=True)
            ),
            "moves": StockMove.objects.filter(tenant_id=TENANT).count(),
            "bin_qty": StockBinModel.objects.get(bin_name="A-01").goods_qty,
            "stock_qty": StockListModel.objects.get(goods_code="G1").goods_qty,
            "can_order": StockListModel.objects.get(goods_code="G1").can_order_stock,
        }

    def test_create_does_not_touch_ledger(self):
        before = self._snapshot()
        self._call("create", [{"t_code": "tc-1", "physical_inventory": 8,
                               "goods_qty": 10}])
        self.assertEqual(before, self._snapshot(), "盘点录入不得改动账本或旧表")
        self.count_row.refresh_from_db()
        self.assertEqual(self.count_row.difference, -2)

    def test_update_does_not_touch_ledger(self):
        before = self._snapshot()
        self._call("update", [{"t_code": "tc-1", "physical_inventory": 9,
                               "goods_qty": 10}])
        self.assertEqual(before, self._snapshot(), "盘点修改不得改动账本或旧表")

    def test_update_with_unknown_code_raises_instead_of_crashing(self):
        """找不到盘点行时必须给出可读错误，而不是 AttributeError -> 500。"""
        from rest_framework.exceptions import APIException

        with self.assertRaises(APIException) as ctx:
            self._call("update", [{"t_code": "no-such", "physical_inventory": 1,
                                   "goods_qty": 10}])
        self.assertIn("盘点", str(ctx.exception))

    def test_create_reports_how_many_rows_matched(self):
        """匹配不到行时以往也返回 success，现场会以为盘点成功了。"""
        resp = self._call("create", [{"t_code": "no-such", "physical_inventory": 5,
                                      "goods_qty": 10}])
        self.assertEqual(resp.data.get("updated"), 0, "应如实报告匹配行数")

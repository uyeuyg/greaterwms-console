"""库位删除的两道防线（D12）测试。

1. 有货的库位：删除必须被拒，并说明"先移空或走盘亏/报损"；
2. 空库位：删除照常；
3. 历史数据（改动之前就被删掉的）由体检报出来——界面看不到，账本仍算。
"""

import io
from types import SimpleNamespace

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone
from rest_framework.exceptions import APIException
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import NO_BATCH, StockBalance
from stock.models import StockBinModel, StockListModel

TENANT = "tenant-del"


class BinDeleteGuardTest(TestCase):
    def setUp(self):
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        self.empty_bin = BinModel.objects.create(
            bin_name="Z-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", empty_label=True,
        )
        self.goods = GoodsModel.objects.create(
            id=1200, goods_code="G1", goods_desc="螺丝", openid=TENANT,
            creater="t", bar_code="",
        )

    def _destroy(self, bin_obj):
        from binset.views import APIViewSet

        factory = APIRequestFactory()
        raw = factory.delete(f"/binset/{bin_obj.pk}/")
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=TENANT)
        request.user = SimpleNamespace(is_authenticated=True)

        view = APIViewSet()
        view.request = request
        view.action = "destroy"
        view.format_kwarg = None
        view.kwargs = {"pk": bin_obj.pk}
        return view.destroy(request, bin_obj.pk)

    def test_delete_blocked_when_ledger_has_balance(self):
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=1, bin_id=self.bin.id, sku_id=1200,
            batch_id=NO_BATCH, quality_state="GOOD", business_state="FREE", qty=5,
        )
        with self.assertRaises(APIException) as ctx:
            self._destroy(self.bin)
        self.assertIn("不允许删除", str(ctx.exception))
        self.assertIn("先移空", str(ctx.exception))
        self.bin.refresh_from_db()
        self.assertFalse(self.bin.is_delete, "被拒时不得改动删除标记")

    def test_delete_blocked_when_legacy_row_has_qty(self):
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=3, pick_qty=0, picked_qty=0, bin_property="Normal",
            t_code="t", create_time=timezone.now(),
        )
        with self.assertRaises(APIException):
            self._destroy(self.bin)

    def test_delete_allowed_when_empty(self):
        resp = self._destroy(self.empty_bin)
        self.assertEqual(resp.status_code, 200)
        self.empty_bin.refresh_from_db()
        self.assertTrue(self.empty_bin.is_delete)

    def test_zero_qty_rows_do_not_block_delete(self):
        """三项归零的行不算"有货"（我们保留零行，不能因此永远删不掉库位）。"""
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=0, pick_qty=0, picked_qty=0, bin_property="Normal",
            t_code="t", create_time=timezone.now(),
        )
        self._destroy(self.bin)      # 不抛异常
        self.bin.refresh_from_db()
        self.assertTrue(self.bin.is_delete)


class DeletedBinHealthTest(TestCase):
    def setUp(self):
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", is_delete=True,
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            onhand_stock=0, can_order_stock=0, goods_qty=0,
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=1, bin_id=self.bin.id, sku_id=1,
            batch_id=NO_BATCH, quality_state="GOOD", business_state="FREE", qty=4,
        )

    def test_health_reports_deleted_bin_with_stock(self):
        out = io.StringIO()
        with self.assertRaises(CommandError):
            call_command("inventory_check", "--tenant", TENANT, stdout=out)
        text = out.getvalue()
        self.assertIn("已删除但仍有货的库位：1 个", text)
        self.assertIn("A-01", text)

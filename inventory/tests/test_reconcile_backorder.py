"""第四层对账（欠货计数 vs 明细）测试。"""

import io
import json

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel
from dn.services.backorder import backorder_diffs
from stock.models import StockBinModel, StockListModel

TENANT = "tenant-a"


class BackorderReconcileTest(TestCase):
    def setUp(self):
        self.doc = DnListModel.objects.create(
            dn_code="DN-B", dn_status=2, creater="t", openid=TENANT, customer="C1",
            bar_code="", back_order_label=True,
        )

    def _line(self, code, qty, deleted=False):
        DnDetailModel.objects.create(
            dn_code="DN-B", dn_status=2, goods_code=code, goods_desc=code,
            goods_qty=qty, openid=TENANT, customer="C1", creater="t",
            back_order_label=True, is_delete=deleted,
        )

    def _stock(self, code, bo=0, qty=0):
        return StockListModel.objects.create(
            goods_code=code, goods_desc=code, openid=TENANT,
            back_order_stock=bo, goods_qty=qty, can_order_stock=qty,
        )

    def test_consistent_returns_empty(self):
        self._line("G1", 5)
        self._stock("G1", bo=5)
        self.assertEqual(backorder_diffs(TENANT, StockListModel), [])

    def test_drift_detected(self):
        self._line("G1", 5)
        self._stock("G1", bo=9)
        diffs = backorder_diffs(TENANT, StockListModel)
        self.assertEqual(len(diffs), 1)
        self.assertEqual((diffs[0].expected, diffs[0].actual, diffs[0].delta), (5, 9, 4))

    def test_counter_without_detail_detected(self):
        self._stock("G2", bo=3)
        diffs = backorder_diffs(TENANT, StockListModel)
        self.assertEqual([(d.goods_code, d.expected, d.actual) for d in diffs], [("G2", 0, 3)])

    def test_deleted_detail_not_counted(self):
        self._line("G1", 5, deleted=True)
        self._stock("G1", bo=0)
        self.assertEqual(backorder_diffs(TENANT, StockListModel), [])

    def test_command_reports_fourth_layer(self):
        self._line("G1", 5)
        self._stock("G1", bo=9)
        # 让前三层保持一致，只留第四层有问题
        BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", zone_id=1, capacity=100,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="G1",
            goods_qty=0, bin_property="Normal", t_code="t", create_time=timezone.now(),
        )

        out = io.StringIO()
        call_command("reconcile_inventory", "--tenant", TENANT, "--json", stdout=out)
        payload = json.loads(out.getvalue())
        entry = payload["tenants"][0]
        self.assertEqual(len(entry["backorder_diffs"]), 1)
        self.assertEqual(entry["backorder_diffs"][0]["delta"], 4)
        self.assertEqual(payload["total_diffs"], 1, "只应有第四层这一条差异")

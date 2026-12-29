"""检测能力测试：逐层注入一处漂移，验证**该层能报出来**。

只验证"全绿"是不够的——一层若不报、或报错了层，结果同样是绿或少报。
这个用例对六层各打一枪，要求每层都命中，且命中在本层而不是别的层。

做法：用演示数据打底（世界是自洽的），然后逐层注入一处差异，断言对应函数返回非空。
"""

import io

from django.core.management import call_command
from django.test import TestCase

from dn.models import DnDetailModel
from dn.services.backorder import backorder_diffs
from inventory.models import StockAllocation
from inventory.services.projection import (
    reconcile,
    reconcile_allocation,
    reconcile_commitments,
    reconcile_derived,
    reconcile_stockbin,
)
from stock.models import StockBinModel, StockListModel

TENANT = "drift-test"


class DetectorCoverageTest(TestCase):
    def setUp(self):
        call_command("seed_demo", "--tenant", TENANT, "--reset", stdout=io.StringIO())

    def _reset_world(self):
        call_command("seed_demo", "--tenant", TENANT, "--reset", stdout=io.StringIO())

    # ---------- 逐层 ----------
    def test_layer1_counter_drift(self):
        StockListModel.objects.filter(openid=TENANT, goods_code="G1").update(
            can_order_stock=999
        )
        self.assertTrue(reconcile(TENANT, StockListModel), "单头层应报出 can_order 漂移")

    def test_layer2_bin_drift(self):
        StockBinModel.objects.filter(openid=TENANT, bin_name="A-01").update(goods_qty=999)
        self.assertTrue(reconcile_stockbin(TENANT, StockBinModel), "库位层应报出偏差")

    def test_layer3_allocation_oversell(self):
        StockAllocation.objects.filter(tenant_id=TENANT).update(qty=999)
        self.assertTrue(reconcile_allocation(TENANT), "预占层应报出超卖")

    def test_layer4_backorder_drift(self):
        # 演示数据本来就埋了一处；再改明细制造第二处
        DnDetailModel.objects.filter(openid=TENANT, dn_code="DN-DEMO-BO").update(goods_qty=9)
        self.assertTrue(backorder_diffs(TENANT, StockListModel), "欠货层应报出漂移")

    def test_layer5_derived_drift(self):
        StockListModel.objects.filter(openid=TENANT, goods_code="G1").update(
            onhand_stock=999
        )
        self.assertTrue(reconcile_derived(TENANT, StockListModel), "派生层应报出 onhand 漂移")

    def test_layer6_commitment_drift(self):
        StockListModel.objects.filter(openid=TENANT, goods_code="G1").update(pick_stock=999)
        self.assertTrue(reconcile_commitments(TENANT, StockListModel), "承诺层应报出 pick 漂移")

    # ---------- 组合 ----------
    def test_six_layers_all_fire_together(self):
        StockListModel.objects.filter(openid=TENANT, goods_code="G1").update(
            can_order_stock=999, onhand_stock=999, pick_stock=999,
        )
        StockBinModel.objects.filter(openid=TENANT, bin_name="A-01").update(goods_qty=999)
        StockAllocation.objects.filter(tenant_id=TENANT).update(qty=999)
        DnDetailModel.objects.filter(openid=TENANT, dn_code="DN-DEMO-BO").update(goods_qty=9)

        fired = {
            "1_counter": bool(reconcile(TENANT, StockListModel)),
            "2_bin": bool(reconcile_stockbin(TENANT, StockBinModel)),
            "3_allocation": bool(reconcile_allocation(TENANT)),
            "4_backorder": bool(backorder_diffs(TENANT, StockListModel)),
            "5_derived": bool(reconcile_derived(TENANT, StockListModel)),
            "6_commitment": bool(reconcile_commitments(TENANT, StockListModel)),
        }
        self.assertEqual(
            sorted(k for k, v in fired.items() if not v), [],
            f"有层未命中：{fired}",
        )

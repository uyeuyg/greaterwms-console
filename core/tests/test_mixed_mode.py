"""新旧混跑：旧写入路径仍在改旧表时，系统会怎样。

切换窗口期最现实的局面不是"一刀切"，而是**一段时间里两边同时有写入**：
新流程写账本，老页面/老脚本仍直接改 `stocklist`。

要确认三件事：
1. 这种漂移**必须被看见**（对账/体检能报出来），不能悄悄发生；
2. 业务决策**不能被带偏**（可用量仍看账本，不会因为旧表被改就卖错）；
3. 漂移是**稳定**的，不会被新流程放大也不会被它悄悄抹平——
   因为新流程对旧计数的调整是"在当前值上加减"，漂移量会原样保留。
   这一点很重要：它意味着"混跑期漂移不会自己消失"，必须靠停旧写入来终止。
"""

from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from inventory.services.allocation import available_for
from inventory.services.projection import reconcile
from stock.models import StockBinModel, StockListModel
from stock.services.bin_move_service import move_bin_stock

TENANT = "tenant-mixed"
WH = 1


class MixedModeTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            id=800, goods_code="G1", goods_desc="螺丝", openid=TENANT,
            creater="t", bar_code="",
        )
        self.bin_a = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        self.bin_b = BinModel.objects.create(
            bin_name="B-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", empty_label=True,
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            goods_qty=100, onhand_stock=100, can_order_stock=100,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=100, pick_qty=0, picked_qty=0, bin_property="Normal",
            t_code="t", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.bin_a.id, sku_id=800,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=100,
        )

    def _legacy_external_write(self, **changes):
        """模拟老页面/老脚本直接改旧表（不经过新流程）。"""
        StockListModel.objects.filter(openid=TENANT).update(**changes)

    def test_drift_is_detected_by_reconcile(self):
        self._legacy_external_write(can_order_stock=60, onhand_stock=60)

        diffs = reconcile(TENANT, StockListModel)
        self.assertTrue(diffs, "旧表被外部改动后，对账必须报出来")
        self.assertGreaterEqual(len(diffs), 1)

    def test_decision_still_follows_ledger(self):
        self._legacy_external_write(can_order_stock=0, onhand_stock=0)
        self.assertEqual(available_for(TENANT, 800), 100,
                         "可用量必须仍按账本，不能被外部改动带偏")

    def test_new_flow_preserves_the_drift(self):
        """新流程在旧值上加减：漂移量原样保留，不会被悄悄抹平也不会放大。"""
        self._legacy_external_write(onhand_stock=90, can_order_stock=90)  # 漂移 10
        move_bin_stock(
            tenant_id=TENANT, warehouse_id=WH, goods_code="G1",
            from_bin="A-01", to_bin="B-01", qty=5, operator_id="u-1",
            idempotency_key="mixed-1",
        )

        self.stock.refresh_from_db()
        self.assertEqual(int(self.stock.onhand_stock), 90,
                         "同属性移库不改总在库，漂移量保持不变（不会自动修好）")
        # 账本按 100 -> 移 5 -> 95，与旧表仍是 5 件差异
        ledger_total = sum(
            StockBalance.objects.filter(tenant_id=TENANT).values_list("qty", flat=True)
        )
        self.assertEqual(ledger_total, 100)
        self.assertEqual(ledger_total - int(self.stock.onhand_stock), 10,
                         "漂移量 10（账本 100 vs 旧表 90）应保持不变")

    def test_drift_persists_after_multiple_operations(self):
        self._legacy_external_write(onhand_stock=90, can_order_stock=90)
        for i in range(3):
            move_bin_stock(
                tenant_id=TENANT, warehouse_id=WH, goods_code="G1",
                from_bin="A-01", to_bin="B-01", qty=1, operator_id="u-1",
                idempotency_key=f"mixed-multi-{i}",
            )
        self.stock.refresh_from_db()
        self.assertEqual(int(self.stock.onhand_stock), 90,
                         "多次操作后漂移仍然存在，说明只能靠停旧写入终止")
        self.assertTrue(reconcile(TENANT, StockListModel),
                        "此时对账仍必须报差异（不会自己变干净）")

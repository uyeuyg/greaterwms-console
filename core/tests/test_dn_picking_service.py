"""DN 分配（2→3）服务测试：按库位生成拣货任务、只动三项计数、不拆单不改需求。"""

from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel, PickingListModel
from dn.services.picking import create_picking_tasks
from dn.services.release import build_plans
from domain.errors import PreconditionFailed
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from stock.models import StockBinModel, StockListModel

TENANT = "tenant-a"
WH = 1


class PickingTasksTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.bin1 = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        self.bin2 = BinModel.objects.create(
            bin_name="A-02", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        self.doc = DnListModel.objects.create(
            dn_code="DN-3", dn_status=2, creater="t", openid=TENANT, customer="C1", bar_code="",
        )
        self.detail = DnDetailModel.objects.create(
            dn_code="DN-3", dn_status=2, goods_code="G1", goods_desc="螺丝",
            goods_qty=10, openid=TENANT, customer="C1", creater="t",
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            ordered_stock=10, pick_stock=0,
        )

    def _seed(self, qty1, qty2):
        for bin_obj, qty in ((self.bin1, qty1), (self.bin2, qty2)):
            if qty <= 0:
                continue
            StockBalance.objects.create(
                tenant_id=TENANT, warehouse_id=WH, bin_id=bin_obj.id, sku_id=self.goods.id,
                batch_id=None, quality_state="GOOD", business_state="FREE", qty=qty,
            )
            StockBinModel.objects.create(
                openid=TENANT, bin_name=bin_obj.bin_name, goods_code="G1", goods_desc="螺丝",
                goods_qty=qty, bin_size="M", bin_property="Normal", t_code="t",
                create_time=timezone.now(),
            )

    def _run(self):
        plans = build_plans(tenant_id=TENANT, warehouse_id=WH, details=[self.detail])
        return create_picking_tasks(
            tenant_id=TENANT, doc=self.doc, plans=plans, staff_name="张三",
        )

    def test_generates_task_per_bin(self):
        self._seed(4, 6)
        summary = self._run()

        tasks = PickingListModel.objects.order_by("bin_name")
        self.assertEqual([(t.bin_name, t.pick_qty) for t in tasks],
                         [("A-01", 4), ("A-02", 6)])
        self.assertEqual(summary[0]["backorder_qty"], 0)

    def test_ordered_moves_to_pick_only(self):
        self._seed(10, 0)
        self._run()
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.ordered_stock, 0)
        self.assertEqual(self.stock.pick_stock, 10)
        self.assertEqual(self.stock.can_order_stock, 0, "2→3 不得再动 can_order（N4）")
        self.assertEqual(self.stock.back_order_stock, 0, "2→3 不得动 back_order（N2）")

    def test_stockbin_pick_qty_marked_not_onhand(self):
        self._seed(10, 0)
        self._run()
        row = StockBinModel.objects.get(bin_name="A-01")
        self.assertEqual(row.pick_qty, 10)
        self.assertEqual(row.goods_qty, 10, "在库量到 3→4 才减")

    def test_partial_stock_leaves_backorder_without_new_document(self):
        self._seed(4, 0)
        summary = self._run()

        self.assertEqual(summary[0]["backorder_qty"], 6)
        self.assertEqual(DnListModel.objects.count(), 1, "不应隐式生成欠货单")
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.goods_qty, 10, "需求量不得被覆盖")

    def test_idempotent_guard(self):
        self._seed(10, 0)
        self._run()
        with self.assertRaises(PreconditionFailed):
            self._run()
        self.assertEqual(PickingListModel.objects.count(), 1)

    def test_ordered_shortage_rejected(self):
        self._seed(10, 0)
        StockListModel.objects.filter(pk=self.stock.pk).update(ordered_stock=3)
        with self.assertRaises(PreconditionFailed) as ctx:
            self._run()
        self.assertIn("ordered", str(ctx.exception))
        self.assertEqual(PickingListModel.objects.count(), 0)

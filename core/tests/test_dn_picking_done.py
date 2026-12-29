"""拣货确认（3→4）服务测试：账本位移、短拣释放、归零不删行、计数按任务而非整行。"""

from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel, PickingListModel
from dn.services.picking_done import PICKED_BIN, confirm_picking
from domain.errors import PreconditionFailed
from goods.models import ListModel as GoodsModel
from inventory.models import AllocationState, StockAllocation, StockBalance
from inventory.services.allocation import available_for
from stock.models import StockBinModel, StockListModel

TENANT = "tenant-a"
WH = 1


class ConfirmPickingTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        self.doc = DnListModel.objects.create(
            dn_code="DN-4", dn_status=3, creater="t", openid=TENANT, customer="C1", bar_code="",
        )
        self.detail = DnDetailModel.objects.create(
            dn_code="DN-4", dn_status=3, goods_code="G1", goods_desc="螺丝",
            goods_qty=10, pick_qty=10, openid=TENANT, customer="C1", creater="t",
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            onhand_stock=10, pick_stock=10, picked_stock=0,
        )
        self.task = PickingListModel.objects.create(
            openid=TENANT, dn_code="DN-4", bin_name="A-01", goods_code="G1",
            pick_qty=10, picked_qty=0, picking_status=0, creater="t", t_code="tcode1",
        )
        self.sb = StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=10, pick_qty=10, picked_qty=0, bin_size="M",
            bin_property="Normal", t_code="tcode1", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.bin.id, sku_id=self.goods.id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=10,
        )
        StockAllocation.objects.create(
            tenant_id=TENANT, warehouse_id=WH, doc_type="dn", doc_no="DN-4",
            line_no=self.detail.id, sku_id=self.goods.id, qty=10,
            state=AllocationState.ALLOCATED.value,
        )

    def _confirm(self, qty=10):
        return confirm_picking(
            tenant_id=TENANT, warehouse_id=WH, doc=self.doc,
            lines=[{"goods_code": "G1", "t_code": "tcode1", "pick_qty": qty}],
            staff_name="张三", operator_id="u-1",
        )

    def _qty_in(self, bin_name):
        bin_obj = BinModel.objects.get(bin_name=bin_name)
        row = StockBalance.objects.filter(tenant_id=TENANT, bin_id=bin_obj.id).first()
        return row.qty if row else 0

    def test_full_pick_moves_stock_to_picked_bin(self):
        result = self._confirm(10)
        self.assertEqual(result["picked"], 10)
        self.assertEqual(result["short"], 0)

        self.assertEqual(self._qty_in("A-01"), 0)
        self.assertEqual(self._qty_in(PICKED_BIN), 10)
        self.assertEqual(available_for(TENANT, self.goods.id), 0, "已拣货不再算可用，且不得出现负值")
        self.assertEqual(StockAllocation.objects.get().state, AllocationState.PICKED.value)

        self.stock.refresh_from_db()
        self.assertEqual((self.stock.onhand_stock, self.stock.pick_stock, self.stock.picked_stock),
                         (0, 0, 10))
        self.detail.refresh_from_db()
        self.assertEqual((self.detail.picked_qty, self.detail.dn_status), (10, 4))
        self.assertEqual(self.detail.pick_qty, 10, "计划拣货量必须保留（N8）")

    def test_stockbin_row_kept_at_zero(self):
        self._confirm(10)
        self.sb.refresh_from_db()
        self.assertEqual((self.sb.goods_qty, self.sb.pick_qty, self.sb.picked_qty), (0, 0, 10))
        self.assertTrue(StockBinModel.objects.filter(pk=self.sb.pk).exists(), "归零不得删行（N5）")

    def test_short_pick_returns_remainder_to_available(self):
        result = self._confirm(6)
        self.assertEqual(result["short"], 4)

        self.stock.refresh_from_db()
        self.assertEqual((self.stock.onhand_stock, self.stock.pick_stock, self.stock.picked_stock),
                         (4, 0, 6))
        self.assertEqual(self.stock.can_order_stock, 4)

        alloc = StockAllocation.objects.get()
        self.assertEqual(alloc.qty, 6, "短拣差额释放后，预占收敛到实拣量")
        self.assertEqual(alloc.state, AllocationState.PICKED.value)
        self.assertEqual(available_for(TENANT, self.goods.id), 4, "库位剩下 4 件未被预占")

    def test_zero_pick_releases_whole_allocation(self):
        result = self._confirm(0)
        self.assertEqual(result["picked"], 0)
        self.assertEqual(StockAllocation.objects.get().state, AllocationState.RELEASED.value)
        self.assertEqual(self._qty_in("A-01"), 10, "未拣到货，库位不变")

    def test_over_pick_rejected(self):
        with self.assertRaises(PreconditionFailed):
            self._confirm(11)
        self.assertEqual(self._qty_in("A-01"), 10)

    def test_unknown_task_rejected(self):
        with self.assertRaises(PreconditionFailed):
            confirm_picking(
                tenant_id=TENANT, warehouse_id=WH, doc=self.doc,
                lines=[{"goods_code": "G1", "t_code": "nope", "pick_qty": 1}],
                staff_name="张三", operator_id="u-1",
            )

    def test_repeat_confirmation_rejected(self):
        self._confirm(10)
        with self.assertRaises(PreconditionFailed):
            self._confirm(10)

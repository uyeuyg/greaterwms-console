"""取消（1/2→9）服务测试：已拣退回原库位、未拣只释放承诺、预占一律释放。"""

from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel, PickingListModel
from dn.services.cancel import cancel_document
from dn.services.picking_done import PICKED_BIN
from domain.errors import PreconditionFailed
from goods.models import ListModel as GoodsModel
from inventory.models import AllocationState, StockAllocation, StockBalance, StockMove
from inventory.services.allocation import available_for
from stock.models import StockBinModel, StockListModel

TENANT = "tenant-a"
WH = 1


class CancelTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        self.picked_bin = BinModel.objects.create(
            bin_name=PICKED_BIN, bin_size="", bin_property="Normal", creater="system",
            openid=TENANT, bar_code="", is_staging=True,
        )
        self.doc = DnListModel.objects.create(
            dn_code="DN-X", dn_status=3, creater="t", openid=TENANT, customer="C1", bar_code="",
        )
        self.detail = DnDetailModel.objects.create(
            dn_code="DN-X", dn_status=3, goods_code="G1", goods_desc="螺丝",
            goods_qty=10, pick_qty=10, openid=TENANT, customer="C1", creater="t",
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            onhand_stock=4, pick_stock=6, picked_stock=6, ordered_stock=0,
        )

    def _picked_task(self, qty=6):
        PickingListModel.objects.create(
            openid=TENANT, dn_code="DN-X", bin_name="A-01", goods_code="G1",
            pick_qty=qty, picked_qty=qty, picking_status=1, creater="t", t_code="tc1",
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=4, pick_qty=0, picked_qty=qty, bin_size="M",
            bin_property="Normal", t_code="tc1", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.bin.id, sku_id=self.goods.id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=4,
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.picked_bin.id,
            sku_id=self.goods.id, batch_id=None,
            quality_state="GOOD", business_state="FREE", qty=qty,
        )
        StockAllocation.objects.create(
            tenant_id=TENANT, warehouse_id=WH, doc_type="dn", doc_no="DN-X",
            line_no=self.detail.id, sku_id=self.goods.id, qty=qty,
            state=AllocationState.PICKED.value,
        )

    def _planned_task(self, qty=4):
        PickingListModel.objects.create(
            openid=TENANT, dn_code="DN-X", bin_name="A-01", goods_code="G1",
            pick_qty=qty, picked_qty=0, picking_status=0, creater="t", t_code="tc2",
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=qty, pick_qty=qty, picked_qty=0, bin_size="M",
            bin_property="Normal", t_code="tc2", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.bin.id, sku_id=self.goods.id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=qty,
        )
        StockAllocation.objects.create(
            tenant_id=TENANT, warehouse_id=WH, doc_type="dn", doc_no="DN-X",
            line_no=self.detail.id, sku_id=self.goods.id, qty=qty,
            state=AllocationState.ALLOCATED.value,
        )

    def _cancel(self):
        return cancel_document(
            tenant_id=TENANT, warehouse_id=WH, doc=self.doc, operator_id="u-1",
        )

    def test_picked_goods_return_to_origin_bin(self):
        self._picked_task(6)
        before = available_for(TENANT, self.goods.id)

        result = self._cancel()
        self.assertEqual(result["returned_to_bins"], 6)

        bin_bal = StockBalance.objects.get(tenant_id=TENANT, bin_id=self.bin.id)
        picked_bal = StockBalance.objects.get(tenant_id=TENANT, bin_id=self.picked_bin.id)
        self.assertEqual((bin_bal.qty, picked_bal.qty), (10, 0), "货应退回原库位")
        self.assertEqual(available_for(TENANT, self.goods.id), 10)
        self.assertGreater(available_for(TENANT, self.goods.id), before)

        self.stock.refresh_from_db()
        self.assertEqual((self.stock.onhand_stock, self.stock.picked_stock), (10, 0))
        self.assertEqual(StockMove.objects.filter(ref_type="cancel_return").count(), 1)

    def test_planned_only_releases_without_moving_stock(self):
        StockListModel.objects.filter(pk=self.stock.pk).update(pick_stock=4)
        self._planned_task(4)
        result = self._cancel()
        self.assertEqual(result["released_planned"], 4)

        bin_bal = StockBalance.objects.get(tenant_id=TENANT, bin_id=self.bin.id)
        self.assertEqual(bin_bal.qty, 4, "未拣的货本来就在库位上，取消不得改库存")

        self.stock.refresh_from_db()
        self.assertEqual(self.stock.pick_stock, 0)
        self.assertEqual(self.stock.can_order_stock, 4)

    def test_allocation_released_and_details_closed(self):
        self._picked_task(6)
        self._cancel()

        self.assertEqual(StockAllocation.objects.get().state, AllocationState.RELEASED.value)
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.dn_status, 9)

    def test_task_marked_void(self):
        self._picked_task(6)
        self._cancel()
        self.assertEqual(PickingListModel.objects.get().picking_status, 2)

    def test_repeat_cancel_is_idempotent_for_allocation(self):
        self._planned_task(4)
        self._cancel()
        # 再次取消：已无可退/可释放，不应报错，也不应二次改动库存
        result = self._cancel()
        self.assertEqual(result["returned_to_bins"], 0)
        bin_bal = StockBalance.objects.get(tenant_id=TENANT, bin_id=self.bin.id)
        self.assertEqual(bin_bal.qty, 4)

    def test_missing_goods_rejected(self):
        self.detail.goods_code = "NOPE"
        self.detail.save()
        with self.assertRaises(PreconditionFailed):
            self._cancel()

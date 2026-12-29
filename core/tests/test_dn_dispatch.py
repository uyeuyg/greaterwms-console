"""发运（4→5）服务测试：账本真正出库、行不删除、库位回空、异常拒绝。"""

from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel, PickingListModel
from dn.services.dispatch import dispatch_document
from dn.services.picking_done import PICKED_BIN
from domain.errors import PreconditionFailed
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance, StockMove
from stock.models import StockBinModel, StockListModel

TENANT = "tenant-a"
WH = 1


class DispatchTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        self.picked = BinModel.objects.create(
            bin_name=PICKED_BIN, bin_size="", bin_property="Normal", creater="system",
            openid=TENANT, bar_code="", is_staging=True,
        )
        self.doc = DnListModel.objects.create(
            dn_code="DN-6", dn_status=4, creater="t", openid=TENANT, customer="C1", bar_code="",
        )
        self.detail = DnDetailModel.objects.create(
            dn_code="DN-6", dn_status=4, goods_code="G1", goods_desc="螺丝",
            goods_qty=10, pick_qty=10, picked_qty=10, openid=TENANT,
            customer="C1", creater="t",
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            goods_qty=10, picked_stock=10,
        )
        PickingListModel.objects.create(
            openid=TENANT, dn_code="DN-6", bin_name="A-01", goods_code="G1",
            pick_qty=10, picked_qty=10, picking_status=1, creater="t", t_code="tc1",
        )
        self.sb = StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=0, pick_qty=0, picked_qty=10, bin_size="M",
            bin_property="Normal", t_code="tc1", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.picked.id, sku_id=self.goods.id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=10,
        )

    def _dispatch(self):
        return dispatch_document(
            tenant_id=TENANT, warehouse_id=WH, doc=self.doc, operator_id="u-1",
        )

    def test_dispatch_clears_picked_bin_in_ledger(self):
        result = self._dispatch()
        self.assertEqual(result["dispatched"], 10)

        bal = StockBalance.objects.filter(tenant_id=TENANT, bin_id=self.picked.id).first()
        self.assertEqual(bal.qty, 0, "货已出库，已拣暂存应为 0（旧实现会一直挂着）")

        moves = StockMove.objects.filter(ref_type="dispatch")
        self.assertEqual(moves.count(), 1)
        move = moves.get()
        self.assertEqual(move.to_bin_id, None, "对外发出：去向为外部")
        self.assertEqual(move.qty, 10)

    def test_legacy_counters_decrease_but_rows_kept(self):
        self._dispatch()
        self.stock.refresh_from_db()
        self.assertEqual((self.stock.goods_qty, self.stock.picked_stock), (0, 0))
        self.assertTrue(StockListModel.objects.filter(goods_code="G1").exists(),
                        "商品库存行归零也不得删除（N10）")

        self.sb.refresh_from_db()
        self.assertEqual(self.sb.picked_qty, 0)
        self.assertTrue(StockBinModel.objects.filter(pk=self.sb.pk).exists(),
                        "库位明细归零也不得删除（N11）")

    def test_detail_and_bin_state(self):
        self._dispatch()
        self.detail.refresh_from_db()
        self.assertEqual((self.detail.dn_status, self.detail.intransit_qty), (5, 10))
        self.assertTrue(BinModel.objects.get(pk=self.bin.pk).empty_label, "库位已空应标记")

    def test_zero_picked_detail_is_skipped(self):
        DnDetailModel.objects.filter(pk=self.detail.pk).update(picked_qty=0)
        result = self._dispatch()
        self.assertEqual(result["dispatched"], 0)
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.dn_status, 4, "未拣到的行不应推进状态")

    def test_duplicate_dispatch_rejected(self):
        self._dispatch()
        with self.assertRaises(PreconditionFailed):
            self._dispatch()

    def test_missing_picked_bin_rejected(self):
        BinModel.objects.filter(bin_name=PICKED_BIN).delete()
        with self.assertRaises(PreconditionFailed):
            self._dispatch()
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.dn_status, 4)

    def test_ledger_shortage_rejected(self):
        StockBalance.objects.filter(tenant_id=TENANT, bin_id=self.picked.id).update(qty=3)
        with self.assertRaises(PreconditionFailed):
            self._dispatch()
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.goods_qty, 10, "失败时不得改旧计数")

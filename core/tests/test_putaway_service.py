"""上架服务测试：账本与旧字段同事务双写、超量拒绝、损坏位隔离、失败全回滚。"""

from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from asn.models import AsnDetailModel, AsnListModel
from asn.services.putaway import STAGE_SORTED_BIN, putaway_lines
from binset.models import ListModel as BinModel
from cyclecount.models import CyclecountModeDayModel as CyclecountDay
from cyclecount.models import QTYRecorder as QtyRecorder
from domain.errors import PreconditionFailed
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance, StockMove
from stock.models import StockBinModel as StockBin
from stock.models import StockListModel as StockList

TENANT = "tenant-a"
WH = 1


class PutawayServiceTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.stage = BinModel.objects.create(
            bin_name=STAGE_SORTED_BIN, bin_size="", bin_property="Normal",
            creater="system", openid=TENANT, bar_code="", is_staging=True,
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal",
            creater="t", openid=TENANT, bar_code="",
        )
        self.doc = AsnListModel.objects.create(
            asn_code="ASN-9", asn_status=4, creater="t", openid=TENANT,
            supplier="", bar_code="",
        )
        self.detail = AsnDetailModel.objects.create(
            asn_code="ASN-9", asn_status=4, goods_code="G1", goods_desc="螺丝",
            goods_qty=5, goods_actual_qty=5, sorted_qty=0, openid=TENANT,
            supplier="", creater="t",
        )
        self.stock = StockList.objects.create(
            goods_code="G1", goods_desc="螺丝", goods_qty=5, sorted_stock=5,
            onhand_stock=0, can_order_stock=0, openid=TENANT, supplier="",
        )
        # 期初：暂存区有 5 件待上架
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.stage.id, sku_id=self.goods.id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=5,
        )

    def _run(self, lines, bin_obj=None, staff="张三"):
        with transaction.atomic():
            return putaway_lines(
                tenant_id=TENANT, warehouse_id=WH, doc=self.doc, lines=lines,
                bin_obj=bin_obj or self.bin, operator_id="u-1", staff_name=staff,
            )

    def _qty(self, bin_id, quality="GOOD", business="FREE"):
        row = StockBalance.objects.filter(
            tenant_id=TENANT, bin_id=bin_id, sku_id=self.goods.id,
            quality_state=quality, business_state=business,
        ).first()
        return row.qty if row else 0

    def test_full_putaway_moves_ledger_and_legacy(self):
        self._run([{"goods_code": "G1", "qty": 5}])

        self.assertEqual(self._qty(self.stage.id), 0)
        self.assertEqual(self._qty(self.bin.id), 5)

        self.stock.refresh_from_db()
        self.detail.refresh_from_db()
        self.assertEqual((self.stock.sorted_stock, self.stock.onhand_stock), (0, 5))
        self.assertEqual(self.stock.can_order_stock, 5)
        self.assertEqual(self.detail.sorted_qty, 5)
        self.assertEqual(self.detail.asn_status, 5)

        self.assertEqual(StockBin.objects.filter(bin_name="A-01").count(), 1)
        self.assertEqual(QtyRecorder.objects.count(), 1)
        self.assertEqual(CyclecountDay.objects.filter(bin_name="A-01").first().goods_qty, 5)
        self.assertEqual(StockMove.objects.filter(ref_type="putaway").count(), 1)

    def test_partial_then_rest(self):
        self._run([{"goods_code": "G1", "qty": 3}])
        self.detail.refresh_from_db()
        self.assertEqual((self.detail.sorted_qty, self.detail.asn_status), (3, 4))

        self._run([{"goods_code": "G1", "qty": 2}])
        self.detail.refresh_from_db()
        self.assertEqual((self.detail.sorted_qty, self.detail.asn_status), (5, 5))
        self.assertEqual(self._qty(self.bin.id), 5)
        self.assertEqual(StockMove.objects.filter(ref_type="putaway").count(), 2)

    def test_over_quantity_rejected_and_rolled_back(self):
        with self.assertRaises(PreconditionFailed):
            self._run([{"goods_code": "G1", "qty": 6}])

        self.stock.refresh_from_db()
        self.detail.refresh_from_db()
        self.assertEqual(self.stock.sorted_stock, 5)
        self.assertEqual(self.stock.onhand_stock, 0)
        self.assertEqual(self.detail.sorted_qty, 0)
        self.assertEqual(StockMove.objects.filter(ref_type="putaway").count(), 0)
        self.assertEqual(self._qty(self.stage.id), 5)

    def test_damage_bin_sets_damage_bucket_and_detail_qty(self):
        damaged = BinModel.objects.create(
            bin_name="D-01", bin_size="M", bin_property="Damage",
            creater="t", openid=TENANT, bar_code="",
        )
        self._run([{"goods_code": "G1", "qty": 5}], bin_obj=damaged)

        self.stock.refresh_from_db()
        self.detail.refresh_from_db()
        self.assertEqual(self.stock.damage_stock, 5)
        self.assertEqual(self.stock.can_order_stock, 0)
        self.assertEqual(self.detail.goods_damage_qty, 5)

    def test_missing_stage_bin_rejected(self):
        self.stage.delete()
        with self.assertRaises(PreconditionFailed):
            self._run([{"goods_code": "G1", "qty": 1}])
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.sorted_stock, 5)

    def test_unknown_detail_rejected(self):
        with self.assertRaises(PreconditionFailed):
            self._run([{"goods_code": "NOT-EXIST", "qty": 1}])

    def test_zero_or_negative_qty_rejected(self):
        for bad in (0, -1):
            with self.assertRaises(PreconditionFailed):
                self._run([{"goods_code": "G1", "qty": bad}])

    def test_bin_marked_non_empty_after_putaway(self):
        self.assertTrue(BinModel.objects.get(pk=self.bin.pk).empty_label)
        self._run([{"goods_code": "G1", "qty": 1}])
        self.assertFalse(BinModel.objects.get(pk=self.bin.pk).empty_label)

    def test_day_cyclecount_accumulates(self):
        self._run([{"goods_code": "G1", "qty": 2}])
        self._run([{"goods_code": "G1", "qty": 3}])
        rows = CyclecountDay.objects.filter(bin_name="A-01")
        self.assertEqual(rows.count(), 1, "同一天同库位同商品只留一条")
        self.assertEqual(rows.first().goods_qty, 5)

    def test_day_cyclecount_is_bin_total_not_daily_delta(self):
        # 旧口径：记录的是「库位当前总量 + 本次」，即盘点基准，而非当日累加。
        # 已有 10 件存量在库，再上架 2 件，基准应为 12 而不是 2。
        StockBin.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=10, bin_size="M", bin_property="Normal", t_code="x",
            create_time=timezone.now(),
        )
        self._run([{"goods_code": "G1", "qty": 2}])
        self.assertEqual(CyclecountDay.objects.get(bin_name="A-01").goods_qty, 12)

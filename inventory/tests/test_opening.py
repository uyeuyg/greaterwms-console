"""期初结转测试：阶段桶进暂存位、库位明细进真实位、重复执行不翻倍。"""

from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance, StockMove
from inventory.services.opening import STAGE_FIELDS, seed_opening_balance
from stock.models import StockBinModel, StockListModel

TENANT = "tenant-a"
WH = 1


class OpeningSeedTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="G1", openid=TENANT, creater="t", bar_code="",
        )
        self.real_bin = BinModel.objects.create(
            bin_name="A-01", bin_size="", bin_property="Normal",
            creater="t", openid=TENANT, bar_code="",
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", openid=TENANT, goods_desc="G1",
            asn_stock=0, pre_load_stock=0, pre_sort_stock=0, sorted_stock=6,
            can_order_stock=0, hold_stock=0, inspect_stock=0, damage_stock=0,
        )

    def _seed(self):
        return seed_opening_balance(tenant_id=TENANT, warehouse_id=WH, operator_id="opening")

    def test_sorted_stock_goes_to_stage_bin(self):
        report = self._seed()
        self.assertEqual(report["staged"], 1)

        stage = BinModel.objects.get(bin_name=STAGE_FIELDS["sorted_stock"])
        self.assertTrue(stage.is_staging)
        bal = StockBalance.objects.get(
            tenant_id=TENANT, bin_id=stage.id, sku_id=self.goods.id,
            quality_state="GOOD", business_state="FREE",
        )
        self.assertEqual(bal.qty, 6)

    def test_bin_detail_goes_to_real_bin_with_property_state(self):
        StockBinModel.objects.create(
            bin_name="A-01", goods_code="G1", goods_desc="G1", goods_qty=3,
            bin_property="Inspection", openid=TENANT,
            create_time=timezone.now(),   # 该表 create_time 无 auto_now_add，必须显式给
        )
        report = self._seed()
        self.assertEqual(report["binned"], 1)

        bal = StockBalance.objects.get(
            tenant_id=TENANT, bin_id=self.real_bin.id, sku_id=self.goods.id,
        )
        self.assertEqual((bal.qty, bal.quality_state, bal.business_state), (3, "QC", "HOLD"))

    def test_idempotent(self):
        self._seed()
        second = self._seed()
        self.assertEqual(second["staged"], 0)
        self.assertEqual(second["binned"], 0)
        self.assertEqual(StockMove.objects.filter(ref_type="opening").count(), 1)
        total = sum(StockBalance.objects.values_list("qty", flat=True))
        self.assertEqual(total, 6)

    def test_missing_goods_is_reported_not_silently_dropped(self):
        StockListModel.objects.filter(pk=self.stock.pk).update(goods_code="G-MISSING")
        report = self._seed()
        self.assertEqual(report["staged"], 0)
        self.assertTrue(any(s["why"] == "商品主数据缺失" for s in report["skipped"]))

    def test_commitment_buckets_not_seeded(self):
        # ordered / pick / back_order 是"承诺"，不是货：账本里没有它们的位置。
        StockListModel.objects.filter(pk=self.stock.pk).update(
            ordered_stock=9, pick_stock=9, back_order_stock=9,
        )
        self._seed()
        total = sum(StockBalance.objects.values_list("qty", flat=True))
        self.assertEqual(total, 6, "承诺不是库存，不能结转进账本")

    def test_picked_stock_is_seeded(self):
        """`picked_stock` 与承诺不同：货已经从货架拣出来了，物理上在暂存区。

        不结转它，迁移后这批货会在账本里"消失"，派生层（picked_stock）立刻报差异。
        """
        StockListModel.objects.filter(pk=self.stock.pk).update(picked_stock=9)
        self._seed()
        total = sum(StockBalance.objects.values_list("qty", flat=True))
        self.assertEqual(total, 15, "已拣未发应结转到 __PICKED__ 暂存位")

"""旧数据兼容：同一库位同一商品存在多行时，对账必须仍然平。

为什么这条重要：旧实现每次移库都 `create` 一行，所以真实库里极可能存在
「A-01 / G1」多行的情况（原库位剩余 + 多次移入各一行）。

如果 `reconcile_stockbin` 是按行比对（账本一行 vs stockbin 一行），
这些库位在影子期会全部报差异——而且看起来像是"历史脏数据"，
实际只是对账口径不兼容旧结构。
"""

from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from inventory.services.projection import reconcile_stockbin
from stock.models import StockBinModel, StockListModel

TENANT = "tenant-a"
WH = 1


class LegacyMultiRowBinTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            id=100, goods_code="G1", goods_desc="螺丝", openid=TENANT,
            creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", zone_id=1, capacity=100,
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            can_order_stock=13, onhand_stock=13,
        )
        # 账本只有一行（新模型：同库位同商品同属性唯一）
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.bin.id, sku_id=100,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=13,
        )

    def _legacy_row(self, qty):
        return StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=qty, bin_property="Normal", t_code="t", create_time=timezone.now(),
        )

    def test_multi_row_bin_reconciles_when_total_matches(self):
        self._legacy_row(5)
        self._legacy_row(8)          # 旧结构：两次移入，各一行

        self.assertEqual(
            reconcile_stockbin(TENANT, StockBinModel), [],
            "总量一致就应通过；若失败说明对账按行比，无法兼容旧数据",
        )

    def test_multi_row_bin_reports_total_gap(self):
        self._legacy_row(5)
        self._legacy_row(5)          # 合计 10，账本 13

        diffs = reconcile_stockbin(TENANT, StockBinModel)
        self.assertEqual(len(diffs), 1, f"应只报一条库位差异，实际 {diffs}")
        self.assertEqual((diffs[0].ledger_qty, diffs[0].legacy_qty), (13, 10))

    def test_zero_rows_are_ignored(self):
        self._legacy_row(13)
        self._legacy_row(0)          # 旧代码会删零行，但历史数据里可能残留
        self.assertEqual(reconcile_stockbin(TENANT, StockBinModel), [],
                         "零行不应影响库位比对")

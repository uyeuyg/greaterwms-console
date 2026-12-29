"""库位"空/非空"标记测试。

这条标记给现场看：哪个架子空了可以放货。搬空不更新，等于给了错信息——
拣货员跑到货架前发现是空的，或者反过来。

注意判定必须按"还有没有数量"，不能按"还有没有行"：我们保留零行，
按行判断会永远为真，让这段逻辑静默失效。
"""

from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from stock.models import StockBinModel, StockListModel
from stock.services.bin_move_service import move_bin_stock

TENANT = "tenant-a"
WH = 1


class BinEmptyLabelTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.src = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", empty_label=False,
        )
        self.dst = BinModel.objects.create(
            bin_name="B-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", empty_label=True,
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, can_order_stock=5,
            onhand_stock=5,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=5, bin_property="Normal", t_code="t1", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.src.id, sku_id=self.goods.id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=5,
        )

    def _move(self, qty):
        return move_bin_stock(
            tenant_id=TENANT, warehouse_id=WH, goods_code="G1",
            from_bin="A-01", to_bin="B-01", qty=qty, operator_id="u-1",
            idempotency_key=f"k{qty}",
        )

    def test_partial_move_keeps_source_non_empty(self):
        self._move(3)
        self.src.refresh_from_db()
        self.assertFalse(self.src.empty_label, "还有 2 件，不应标记为空")

    def test_full_move_marks_source_empty(self):
        self._move(5)
        self.src.refresh_from_db()
        self.assertTrue(self.src.empty_label, "搬空后应标记为空")

    def test_destination_becomes_non_empty(self):
        self._move(5)
        self.dst.refresh_from_db()
        self.assertFalse(self.dst.empty_label)

    def test_zero_row_does_not_block_empty_marking(self):
        """移空后源库位仍留有零行——按行判断会永远为真，必须按数量判断。"""
        self._move(5)
        self.assertTrue(
            StockBinModel.objects.filter(bin_name="A-01").exists(),
            "前置：零行应被保留（这是我们的既定行为）",
        )
        self.src.refresh_from_db()
        self.assertTrue(self.src.empty_label)

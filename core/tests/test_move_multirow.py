"""移库对「旧数据多行」的兼容测试（D7）。

真实库里同一(库位,商品)常有多行（旧代码每次移库都新建一行）。
若实现只看第一行，会出现两种错误：
1. 明明有货却报"可移动量不足"；
2. 只扣第一行，其余行不动，导致旧明细与账本对不上。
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


class MoveMultiRowTest(TestCase):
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
            goods_code="G1", goods_desc="螺丝", openid=TENANT, can_order_stock=13,
            onhand_stock=13,
        )
        # 旧结构：两行，合计 13
        self.row1 = StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=5, bin_property="Normal", t_code="t1", create_time=timezone.now(),
        )
        self.row2 = StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=8, bin_property="Normal", t_code="t1", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.src.id, sku_id=self.goods.id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=13,
        )

    def _move(self, qty, key=None):
        return move_bin_stock(
            tenant_id=TENANT, warehouse_id=WH, goods_code="G1",
            from_bin="A-01", to_bin="B-01", qty=qty, operator_id="u-1",
            idempotency_key=key or f"k{qty}",
        )

    def test_movable_uses_sum_across_rows(self):
        """合计 13 时可移 10，不能被第一行的 5 卡住。"""
        self._move(10)
        self.row1.refresh_from_db()
        self.row2.refresh_from_db()
        self.assertEqual(int(self.row1.goods_qty) + int(self.row2.goods_qty), 3)

    def test_consumes_first_row_then_second(self):
        self._move(10)
        self.row1.refresh_from_db()
        self.row2.refresh_from_db()
        self.assertEqual(int(self.row1.goods_qty), 0, "先扣第一行")
        self.assertEqual(int(self.row2.goods_qty), 3, "再扣第二行")

    def test_ledger_matches_legacy_total_after_move(self):
        self._move(10)
        src_total = sum(
            int(r.goods_qty) for r in StockBinModel.objects.filter(bin_name="A-01")
        )
        ledger = StockBalance.objects.get(tenant_id=TENANT, bin_id=self.src.id).qty
        self.assertEqual(src_total, ledger, "旧明细合计必须与账本一致")

    def test_over_qty_still_rejected(self):
        from core.api import DomainAPIException  # noqa: F401  (保持与视图层一致的异常族)

        from domain.errors import PreconditionFailed

        with self.assertRaises(PreconditionFailed) as ctx:
            self._move(14)
        self.assertIn("可移动量不足", str(ctx.exception))
        self.assertIn("13", str(ctx.exception), "错误信息应给出合计，而不是第一行的数量")

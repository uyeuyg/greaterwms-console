"""决策源验证：可用量决策必须看账本，不看旧字段。

为什么单独测：切换（cue）后"以账本为准"如果只体现在写入流程，
而某个判断仍偷偷读旧字段，就会出现——账本还有货、系统却说不足，
或者账本已空、系统仍允许下单。这类问题在影子期"账平"的时候完全看不出来，
因为两边数值一样；只有在出现差异的那一刻才暴露。

本测试故意制造差异（旧字段与账本不一致），断言决策跟账本走。
"""

from django.test import TestCase

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from inventory.services.allocation import available_for, reserve
from inventory.services.putaway import suggest_putaway
from stock.models import StockListModel

TENANT = "tenant-src"
WH = 1


class DecisionSourceTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            id=500, goods_code="G1", goods_desc="螺丝", openid=TENANT,
            creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", capacity=100,
        )

    def _legacy(self, **over):
        base = dict(goods_code="G1", goods_desc="螺丝", openid=TENANT)
        base.update(over)
        StockListModel.objects.create(**base)

    def _ledger(self, qty):
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.bin.id, sku_id=500,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=qty,
        )

    def _reserve(self, qty):
        return reserve(tenant_id=TENANT, doc_type="dn", doc_no="DN-1",
                       lines=[{"line_no": 1, "sku_id": 500, "qty": qty}],
                       warehouse_id=WH)

    # ---------- 预占 ----------
    def test_available_comes_from_ledger_not_legacy(self):
        """旧字段说 0，账本说 100 -> 可用量必须是 100。"""
        self._legacy(can_order_stock=0, dn_stock=0)
        self._ledger(100)
        self.assertEqual(available_for(TENANT, 500), 100)

    def test_reserve_succeeds_when_only_ledger_has_stock(self):
        self._legacy(can_order_stock=0, dn_stock=0)
        self._ledger(50)
        created = self._reserve(20)          # 旧字段为 0 也不该拦
        self.assertEqual(len(created), 1)

    def test_reserve_rejected_when_ledger_empty_despite_legacy(self):
        """旧字段说 100，账本为 0 -> 必须拒绝（否则卖出了不存在的东西）。"""
        from domain.errors import PreconditionFailed

        self._legacy(can_order_stock=100, dn_stock=0)
        self.assertEqual(available_for(TENANT, 500), 0)
        with self.assertRaises(PreconditionFailed) as ctx:
            self._reserve(1)
        self.assertIn("可用库存不足", str(ctx.exception))

    # ---------- 上架推荐 ----------
    def test_putaway_suggestion_uses_ledger(self):
        self._legacy(can_order_stock=0, onhand_stock=0)
        self._ledger(30)
        decision = suggest_putaway(tenant_id=TENANT, warehouse_id=WH, sku_id=500, qty=5)
        self.assertIsNotNone(decision.bin_id, "账本有货时应给出库位建议")

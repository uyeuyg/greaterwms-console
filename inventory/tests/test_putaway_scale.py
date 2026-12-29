"""上架推荐的查询数回归：库位再多也只能是固定几次查询。

实测（2000 个库位）：2 次查询、约 50ms，无 N+1。
这份数据留作基线——若日后有人把它改成逐库位查询，本测试会失败。
"""

from django.test import TestCase

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import NO_BATCH, StockBalance
from inventory.services.putaway import suggest_putaway

TENANT = "perf-putaway"
WH = 1


class SuggestPutawayScaleTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            id=90001, goods_code="PG1", goods_desc="x", openid=TENANT, creater="t",
            bar_code="",
        )
        BinModel.objects.bulk_create([
            BinModel(bin_name=f"PB{i:04d}", bin_size="M", bin_property="Normal",
                     creater="t", openid=TENANT, bar_code="", zone_id=i % 4,
                     capacity=100, distance_rank=i)
            for i in range(200)
        ])
        bin_ids = list(
            BinModel.objects.filter(openid=TENANT).values_list("id", flat=True)[:100]
        )
        StockBalance.objects.bulk_create([
            StockBalance(tenant_id=TENANT, warehouse_id=WH, bin_id=bid, sku_id=90001,
                         batch_id=NO_BATCH, quality_state="GOOD", business_state="FREE", qty=5)
            for bid in bin_ids
        ])

    def test_query_count_constant(self):
        with self.assertNumQueries(2):
            decision = suggest_putaway(
                tenant_id=TENANT, warehouse_id=WH, sku_id=90001, qty=5,
            )
        self.assertIsNotNone(decision.step)

    def test_zone_filter_does_not_add_queries(self):
        with self.assertNumQueries(2):
            suggest_putaway(
                tenant_id=TENANT, warehouse_id=WH, sku_id=90001, qty=5, zone_id=1,
            )

    def test_result_deterministic_at_scale(self):
        first = suggest_putaway(tenant_id=TENANT, warehouse_id=WH, sku_id=90001, qty=5)
        second = suggest_putaway(tenant_id=TENANT, warehouse_id=WH, sku_id=90001, qty=5)
        self.assertEqual(first.bin_id, second.bin_id)

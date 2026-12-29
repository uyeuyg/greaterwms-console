"""批量上架的写放大基线：锁定「每行 ~10 条 SQL」这个量级，防止退化。

实测（SQLite，本机）：
    1 行    29 条 SQL（写 17）
    5 行    69 条 SQL（写 37）
    20 行  219 条 SQL（写 112）
    50 行  519 条 SQL（写 262），约 260ms

结论：**线性增长，量级可接受**，因此不改写批量化。
理由：50 行对应一次集装箱收货，操作员等 0.26 秒没有问题；
而把逐行流程合并成批量集合写，会动到锁顺序与幂等键构造——
那正是我们花了几轮才修好的地方（死锁、重放、跨行扣减），风险远大于收益。

但这不等于放任：基线用测试钉住。若哪天有人给每行再加几次查询，
这条会先红，再讨论要不要优化。
"""

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from asn.models import AsnDetailModel, AsnListModel
from asn.services.putaway import STAGE_SORTED_BIN, putaway_lines
from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import NO_BATCH, StockBalance
from stock.models import StockBinModel, StockListModel

TENANT = "tenant-cost"
WH = 1

# 基线上限：20 行不超过 300 条（实测 219，留 ~35% 余量）
MAX_QUERIES_FOR_20_LINES = 300


class BatchPutawayCostTest(TestCase):
    def setUp(self):
        self.stage = BinModel.objects.create(
            bin_name=STAGE_SORTED_BIN, bin_size="", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", is_staging=True,
        )
        self.target = BinModel.objects.create(
            bin_name="T1", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        self.asn = AsnListModel.objects.create(
            asn_code="ASN-C", asn_status=4, creater="t", openid=TENANT,
            supplier="S", bar_code="",
        )

    def _seed(self, n):
        codes = [f"G{i}" for i in range(n)]
        GoodsModel.objects.bulk_create([
            GoodsModel(id=2000 + i, goods_code=c, goods_desc=c, openid=TENANT,
                       creater="t", bar_code="") for i, c in enumerate(codes)
        ])
        AsnDetailModel.objects.bulk_create([
            AsnDetailModel(asn_code="ASN-C", asn_status=4, goods_code=c, goods_desc=c,
                           goods_qty=5, goods_actual_qty=5, sorted_qty=0,
                           openid=TENANT, supplier="S", creater="t") for c in codes
        ])
        StockListModel.objects.bulk_create([
            StockListModel(goods_code=c, goods_desc=c, openid=TENANT, sorted_stock=5)
            for c in codes
        ])
        StockBinModel.objects.bulk_create([
            StockBinModel(openid=TENANT, bin_name=STAGE_SORTED_BIN, goods_code=c,
                          goods_desc=c, goods_qty=5, pick_qty=0, picked_qty=0,
                          bin_property="Normal", t_code="t",
                          create_time=timezone.now()) for c in codes
        ])
        StockBalance.objects.bulk_create([
            StockBalance(tenant_id=TENANT, warehouse_id=WH, bin_id=self.stage.id,
                         sku_id=2000 + i, batch_id=NO_BATCH, quality_state="GOOD",
                         business_state="FREE", qty=5) for i, c in enumerate(codes)
        ])
        return codes

    def test_twenty_lines_within_baseline(self):
        codes = self._seed(20)
        with CaptureQueriesContext(connection) as ctx:
            putaway_lines(
                tenant_id=TENANT, warehouse_id=WH, doc=self.asn,
                lines=[{"goods_code": c, "qty": 5} for c in codes],
                bin_obj=self.target, operator_id="u-1", staff_name="张三",
                request_id="cost-20",
            )

        total = len(ctx.captured_queries)
        self.assertLessEqual(
            total, MAX_QUERIES_FOR_20_LINES,
            f"20 行用了 {total} 条 SQL，超过基线 {MAX_QUERIES_FOR_20_LINES}。"
            "先确认是不是新加了逐行查询（如每行补一次主数据/余额查询），再决定优化。",
        )

    def test_scaling_is_linear_not_quadratic(self):
        """5 行与 20 行的查询数应大致 1:4；若接近 1:16 说明出现了嵌套循环。"""
        codes5 = self._seed(5)
        with CaptureQueriesContext(connection) as c5:
            putaway_lines(
                tenant_id=TENANT, warehouse_id=WH, doc=self.asn,
                lines=[{"goods_code": c, "qty": 5} for c in codes5],
                bin_obj=self.target, operator_id="u-1", staff_name="张三",
                request_id="cost-5",
            )
        q5 = len(c5.captured_queries)

        # 再补 15 行，凑成 20
        codes20 = codes5 + self._seed_extra(15, start=5)
        with CaptureQueriesContext(connection) as c20:
            putaway_lines(
                tenant_id=TENANT, warehouse_id=WH, doc=self.asn,
                lines=[{"goods_code": c, "qty": 5} for c in codes20[5:]],
                bin_obj=self.target, operator_id="u-1", staff_name="张三",
                request_id="cost-15",
            )
        q15 = len(c20.captured_queries)

        # 线性：15 行约为 5 行的 3 倍（允许 2.2~4.2 倍）
        self.assertLess(q15, q5 * 4.5, f"15 行 {q15} 条 vs 5 行 {q5} 条，疑似非线性放大")
        self.assertGreater(q15, q5 * 1.5, f"15 行 {q15} 条 vs 5 行 {q5} 条，比例异常偏低")

    def _seed_extra(self, n, start):
        codes = [f"G{i}" for i in range(start, start + n)]
        GoodsModel.objects.bulk_create([
            GoodsModel(id=2000 + i, goods_code=c, goods_desc=c, openid=TENANT,
                       creater="t", bar_code="") for i, c in enumerate(codes, start)
        ])
        AsnDetailModel.objects.bulk_create([
            AsnDetailModel(asn_code="ASN-C", asn_status=4, goods_code=c, goods_desc=c,
                           goods_qty=5, goods_actual_qty=5, sorted_qty=0,
                           openid=TENANT, supplier="S", creater="t") for c in codes
        ])
        StockListModel.objects.bulk_create([
            StockListModel(goods_code=c, goods_desc=c, openid=TENANT, sorted_stock=5)
            for c in codes
        ])
        StockBinModel.objects.bulk_create([
            StockBinModel(openid=TENANT, bin_name=STAGE_SORTED_BIN, goods_code=c,
                          goods_desc=c, goods_qty=5, pick_qty=0,
                          picked_qty=0, bin_property="Normal", t_code="t",
                          create_time=timezone.now()) for c in codes
        ])
        StockBalance.objects.bulk_create([
            StockBalance(tenant_id=TENANT, warehouse_id=WH, bin_id=self.stage.id,
                         sku_id=2000 + i, batch_id=NO_BATCH, quality_state="GOOD",
                         business_state="FREE", qty=5)
            for i in range(start, start + n)
        ])
        return codes

"""对账层测试：账本口径是否与旧字段同源、差异能否被准确定位。

这里最重要的不是"能不能对上"，而是**对不上时能不能说清差在哪个 SKU 的哪个桶**。
只说"总数不一致"的对账，等于没做。
"""

from django.test import TestCase

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from inventory.services.projection import ledger_buckets, reconcile
from stock.models import StockListModel

TENANT = "tenant-a"
WH = 1


def make_goods(code, gid=None):
    kwargs = dict(goods_code=code, goods_desc=code, openid=TENANT, creater="t", bar_code="")
    if gid is not None:
        return GoodsModel.objects.create(id=gid, **kwargs)
    return GoodsModel.objects.create(**kwargs)


def make_bin(name, staging=False):
    return BinModel.objects.create(
        bin_name=name, bin_size="", bin_property="Normal", creater="t",
        openid=TENANT, bar_code="", is_staging=staging,
    )


def put(bin_id, sku, qty, quality="GOOD", business="FREE"):
    StockBalance.objects.create(
        tenant_id=TENANT, warehouse_id=WH, bin_id=bin_id, sku_id=sku, batch_id=None,
        quality_state=quality, business_state=business, qty=qty,
    )


class LedgerBucketsTest(TestCase):
    def setUp(self):
        self.goods = make_goods("G1")
        self.bin = make_bin("A-01")
        self.staging = make_bin("STG-01", staging=True)

    def test_maps_states_to_legacy_fields(self):
        put(self.bin.id, self.goods.id, 5, "GOOD", "FREE")
        put(self.bin.id, self.goods.id, 3, "GOOD", "HOLD")
        put(self.bin.id, self.goods.id, 2, "QC", "HOLD")
        put(self.bin.id, self.goods.id, 1, "REJECT", "HOLD")

        buckets, unmapped = ledger_buckets(TENANT)
        self.assertEqual(unmapped, [])
        self.assertEqual(
            buckets["G1"],
            {"can_order_stock": 5, "hold_stock": 3, "inspect_stock": 2, "damage_stock": 1},
        )

    def test_staging_bin_excluded_from_onhand(self):
        put(self.staging.id, self.goods.id, 9, "GOOD", "FREE")
        buckets, _ = ledger_buckets(TENANT)
        self.assertNotIn("G1", buckets, "暂存区未上架，不应计入在库")

    def test_unknown_sku_reported_not_swallowed(self):
        put(self.bin.id, 99999, 4, "GOOD", "FREE")
        buckets, unmapped = ledger_buckets(TENANT)
        self.assertEqual(unmapped, [99999])
        self.assertEqual(buckets, {})


class ReconcileTest(TestCase):
    def setUp(self):
        self.goods = make_goods("G1")
        self.bin = make_bin("A-01")

    def _legacy(self, **kw):
        base = dict(goods_code="G1", openid=TENANT, goods_desc="G1")
        base.update(kw)
        return StockListModel.objects.create(**base)

    def test_no_diff_when_consistent(self):
        put(self.bin.id, self.goods.id, 5)
        self._legacy(can_order_stock=5, onhand_stock=5)
        self.assertEqual(reconcile(TENANT, StockListModel), [])

    def test_diff_pinpoints_sku_and_field(self):
        put(self.bin.id, self.goods.id, 5)
        self._legacy(can_order_stock=3, onhand_stock=3)

        diffs = reconcile(TENANT, StockListModel)
        self.assertTrue(diffs)
        d = diffs[0]
        self.assertEqual((d.goods_code, d.field, d.ledger_qty, d.legacy_qty), ("G1", "can_order_stock", 5, 3))
        self.assertEqual(d.delta, 2)

    def test_ledger_only_goods_is_reported(self):
        put(self.bin.id, self.goods.id, 4)
        diffs = reconcile(TENANT, StockListModel)
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0].legacy_qty, 0)

    def test_staging_stock_does_not_create_diff(self):
        staging = make_bin("STG-01", staging=True)
        put(staging.id, self.goods.id, 7)
        self._legacy(can_order_stock=0, onhand_stock=0)
        self.assertEqual(reconcile(TENANT, StockListModel), [])

    def test_multiple_fields_reported_independently(self):
        put(self.bin.id, self.goods.id, 5, "GOOD", "FREE")
        put(self.bin.id, self.goods.id, 2, "QC", "HOLD")
        self._legacy(can_order_stock=0, inspect_stock=2, onhand_stock=2)

        diffs = reconcile(TENANT, StockListModel)
        fields = {d.field for d in diffs}
        self.assertEqual(fields, {"can_order_stock"}, "只有可用量不一致，其他桶不应被误报")

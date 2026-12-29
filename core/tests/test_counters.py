"""计数器统一入口测试：缺行能建、变负拒绝、白名单拦截。

这三条对应视图里最常见的三种翻车方式：
行不存在 -> AttributeError(500)；减过头 -> 负数入库；写错字段名 -> 静默改错列。
"""

from django.test import TestCase

from domain.errors import PreconditionFailed
from stock.models import StockListModel
from stock.services.counters import adjust_counters, ensure_row

TENANT = "tenant-a"


class CountersTest(TestCase):
    def test_adjust_existing_row(self):
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, goods_qty=10,
        )
        row = adjust_counters(tenant_id=TENANT, goods_code="G1", goods_qty=-3)
        self.assertEqual(row.goods_qty, 7)
        self.assertEqual(StockListModel.objects.get(goods_code="G1").goods_qty, 7)

    def test_creates_row_when_missing(self):
        row = adjust_counters(
            tenant_id=TENANT, goods_code="NEW", goods_desc="新商品", asn_stock=5,
        )
        self.assertEqual((row.goods_code, row.asn_stock), ("NEW", 5))
        self.assertTrue(StockListModel.objects.filter(goods_code="NEW").exists())

    def test_negative_result_rejected(self):
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, goods_qty=2,
        )
        with self.assertRaises(PreconditionFailed) as ctx:
            adjust_counters(tenant_id=TENANT, goods_code="G1", goods_qty=-3)
        self.assertIn("goods_qty", str(ctx.exception))
        self.assertEqual(StockListModel.objects.get(goods_code="G1").goods_qty, 2,
                         "拒绝时不得留下半截修改")

    def test_multiple_fields_atomic(self):
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, goods_qty=5, asn_stock=5,
        )
        # 第二个字段会变负 -> 第一个也不应生效
        with self.assertRaises(PreconditionFailed):
            adjust_counters(
                tenant_id=TENANT, goods_code="G1", goods_qty=-1, asn_stock=-99,
            )
        row = StockListModel.objects.get(goods_code="G1")
        self.assertEqual((row.goods_qty, row.asn_stock), (5, 5))

    def test_unknown_field_rejected(self):
        with self.assertRaises(PreconditionFailed):
            adjust_counters(tenant_id=TENANT, goods_code="G1", not_a_field=1)

    def test_ensure_row_idempotent(self):
        first = ensure_row(TENANT, "G1", "螺丝")
        second = ensure_row(TENANT, "G1", "螺丝")
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(StockListModel.objects.filter(goods_code="G1").count(), 1)

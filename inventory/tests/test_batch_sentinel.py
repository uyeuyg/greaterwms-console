"""批次列约束：NULL 必须在数据库层被拒绝，而不只是 save() 里被改写。

为什么值得一条测试：
改成 NOT NULL 之后，任何绕过 `save()` 的写（`bulk_create` / 原生 SQL / `queryset.update`）
会在**写入时**报错，而不是悄悄再造出"唯一约束失效"的 NULL 行。

这条测试断言的是"报错本身"——它是防线，不是缺陷。
"""

from django.db import IntegrityError, transaction
from django.test import TestCase

from goods.models import ListModel as GoodsModel
from inventory.models import NO_BATCH, StockBalance


class BatchSentinelTest(TestCase):
    TENANT = "tenant-a"

    def setUp(self):
        self.goods = GoodsModel.objects.create(
            id=100, goods_code="G1", goods_desc="螺丝", openid=self.TENANT,
            creater="t", bar_code="",
        )

    def _row(self, **over):
        kwargs = dict(
            tenant_id=self.TENANT, warehouse_id=1, bin_id=1, sku_id=100,
            quality_state="GOOD", business_state="FREE", qty=1,
        )
        kwargs.update(over)
        return StockBalance(**kwargs)

    def test_field_is_not_null_with_sentinel_default(self):
        field = StockBalance._meta.get_field("batch_id")
        self.assertFalse(field.null, "batch_id 必须非空，否则唯一约束在 PG 上失效")
        self.assertEqual(field.default, NO_BATCH)

    def test_save_normalises_none_to_sentinel(self):
        row = self._row(batch_id=None)
        row.save()
        row.refresh_from_db()
        self.assertEqual(row.batch_id, NO_BATCH)

    def test_bulk_create_with_none_is_rejected_loudly(self):
        """bulk_create 绕过 save()：以前会静默建 NULL 行，现在必须报错。"""
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                StockBalance.objects.bulk_create([self._row(batch_id=None)])

    def test_queryset_update_with_none_is_rejected(self):
        row = self._row()
        row.save()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                StockBalance.objects.filter(pk=row.pk).update(batch_id=None)

    def test_same_business_key_twice_is_rejected(self):
        """单行唯一：同业务键第二次插入应报错（约束真的在起作用）。"""
        self._row().save()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self._row(qty=9).save()

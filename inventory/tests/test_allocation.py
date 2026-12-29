"""预占服务测试：可用量推导、超占拒绝、重复预占、释放恢复。

这些用例锁定的核心是：**预占不改变库存余额**，只改变"可承诺量"。
如果哪天有人把预占写成动余额，这些测试会立刻红。
"""

from django.test import TestCase

from binset.models import ListModel as BinModel
from domain.errors import PreconditionFailed
from inventory.models import AllocationState, StockAllocation, StockBalance
from inventory.services.allocation import (
    allocated_qty,
    available_for,
    release,
    reserve,
)

TENANT = "tenant-a"
WH = 1
SKU = 100


class AllocationTest(TestCase):
    def setUp(self):
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal",
            creater="t", openid=TENANT, bar_code="",
        )
        self.stage = BinModel.objects.create(
            bin_name="__STAGE_SORTED__", bin_size="", bin_property="Normal",
            creater="system", openid=TENANT, bar_code="", is_staging=True,
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.bin.id, sku_id=SKU,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=10,
        )

    def _reserve(self, qty=4, line_no=1, sku=SKU):
        return reserve(
            tenant_id=TENANT, doc_type="dn", doc_no="DN-1",
            lines=[{"line_no": line_no, "sku_id": sku, "qty": qty}],
            warehouse_id=WH,
        )

    def test_reserve_reduces_available_not_balance(self):
        self._reserve(qty=4)
        self.assertEqual(available_for(TENANT, SKU), 6)
        self.assertEqual(allocated_qty(TENANT, SKU), 4)
        bal = StockBalance.objects.get(tenant_id=TENANT, sku_id=SKU)
        self.assertEqual(bal.qty, 10, "预占不得改动库存余额")

    def test_over_reserve_rejected_without_rows(self):
        with self.assertRaises(PreconditionFailed):
            self._reserve(qty=11)
        self.assertEqual(StockAllocation.objects.count(), 0)
        self.assertEqual(available_for(TENANT, SKU), 10)

    def test_second_reserve_accumulates(self):
        self._reserve(qty=4, line_no=1)
        self._reserve(qty=5, line_no=2)
        self.assertEqual(available_for(TENANT, SKU), 1)
        with self.assertRaises(PreconditionFailed):
            self._reserve(qty=2, line_no=3)

    def test_duplicate_doc_line_rejected(self):
        self._reserve(qty=1, line_no=1)
        with self.assertRaises(PreconditionFailed) as ctx:
            self._reserve(qty=1, line_no=1)
        self.assertIn("已预占", str(ctx.exception))
        self.assertEqual(StockAllocation.objects.count(), 1)

    def test_release_restores_availability(self):
        self._reserve(qty=7)
        self.assertEqual(available_for(TENANT, SKU), 3)

        released = release(tenant_id=TENANT, doc_type="dn", doc_no="DN-1", reason="客户取消")
        self.assertEqual(released, 1)
        self.assertEqual(available_for(TENANT, SKU), 10)
        self.assertEqual(
            StockAllocation.objects.get().state, AllocationState.RELEASED.value
        )

    def test_shipped_allocation_no_longer_blocks(self):
        self._reserve(qty=10)
        StockAllocation.objects.update(state=AllocationState.SHIPPED.value)
        self.assertEqual(available_for(TENANT, SKU), 10, "已发运的预占不再占用可用量")

    def test_staging_stock_not_available_for_allocation(self):
        StockBalance.objects.filter(tenant_id=TENANT).update(bin_id=self.stage.id)
        self.assertEqual(available_for(TENANT, SKU), 0)
        with self.assertRaises(PreconditionFailed):
            self._reserve(qty=1)

    def test_invalid_qty_rejected(self):
        for bad in (0, -3):
            with self.assertRaises(PreconditionFailed):
                self._reserve(qty=bad)

    def test_other_tenant_isolated(self):
        self._reserve(qty=10)
        self.assertEqual(available_for("tenant-b", SKU), 0)

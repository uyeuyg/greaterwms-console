"""预占超卖对账测试：承诺量不得超过可用量。

这一层的价值在于"提前发现"——预占错了不会立刻让盘点不平，
但会让可卖量算错，等客户下单发不出货时才发现就晚了。
"""

import io
import json

from django.core.management import call_command
from django.test import TestCase

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import (
    NO_BATCH,
    AllocationState,
    StockAllocation,
    StockBalance,
)
from inventory.services.projection import reconcile_allocation

TENANT = "tenant-a"
WH = 1
SKU = 100


class AllocationReconcileTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            id=SKU, goods_code="G1", goods_desc="G1", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        self.stage = BinModel.objects.create(
            bin_name="__STAGE_SORTED__", bin_size="", bin_property="Normal",
            creater="system", openid=TENANT, bar_code="", is_staging=True,
        )

    def _balance(self, qty, bin_obj=None):
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=(bin_obj or self.bin).id, sku_id=SKU,
            batch_id=NO_BATCH, quality_state="GOOD", business_state="FREE", qty=qty,
        )

    def _alloc(self, qty, state=AllocationState.ALLOCATED.value, line_no=1):
        StockAllocation.objects.create(
            tenant_id=TENANT, warehouse_id=WH, doc_type="dn", doc_no=f"DN-{line_no}",
            line_no=line_no, sku_id=SKU, qty=qty, state=state,
        )

    def test_consistent_returns_empty(self):
        self._balance(10)
        self._alloc(4)
        self.assertEqual(reconcile_allocation(TENANT), [])

    def test_over_allocation_detected(self):
        self._balance(10)
        self._alloc(8, line_no=1)
        self._alloc(5, line_no=2)

        diffs = reconcile_allocation(TENANT)
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0].active_qty, 13)
        self.assertEqual(diffs[0].available_qty, 10)
        self.assertEqual(diffs[0].over_qty, 3)

    def test_picked_allocation_not_counted(self):
        self._balance(10)
        self._alloc(10, state=AllocationState.PICKED.value, line_no=1)
        self._alloc(3, line_no=2)
        self.assertEqual(reconcile_allocation(TENANT), [], "已拣的预占不再占可用量")

    def test_shipped_allocation_not_counted(self):
        self._balance(2)
        self._alloc(9, state=AllocationState.SHIPPED.value)
        self.assertEqual(reconcile_allocation(TENANT), [])

    def test_staging_stock_not_available(self):
        self._balance(10, bin_obj=self.stage)
        self._alloc(5)
        diffs = reconcile_allocation(TENANT)
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0].available_qty, 0)


    def test_query_count_does_not_grow_with_skus(self):
        """50 个 SKU 与 5 个 SKU 的查询数必须相同。

        原实现逐 SKU 调 `_physical_available()`（N+1），300 个 SKU 要 602 次查询。
        这里用断言把"批量查询"锁住，防止日后被改回循环。
        """
        from goods.models import ListModel as GoodsModel

        goods = [
            GoodsModel(id=5000 + i, goods_code=f"Q{i}", goods_desc="q",
                       openid=TENANT, creater="t", bar_code="")
            for i in range(50)
        ]
        GoodsModel.objects.bulk_create(goods)
        StockBalance.objects.bulk_create([
            StockBalance(tenant_id=TENANT, warehouse_id=WH, bin_id=self.bin.id,
                         sku_id=5000 + i, batch_id=NO_BATCH,
                         quality_state="GOOD", business_state="FREE", qty=10)
            for i in range(50)
        ])
        StockAllocation.objects.bulk_create([
            StockAllocation(tenant_id=TENANT, warehouse_id=WH, doc_type="dn",
                            doc_no=f"QD{i}", line_no=i, sku_id=5000 + i,
                            qty=3, state=AllocationState.ALLOCATED.value)
            for i in range(50)
        ])

        with self.assertNumQueries(4):
            diffs = reconcile_allocation(TENANT)

        self.assertEqual(diffs, [], "50 个 SKU 各占 3 件、余额 10 件，不应超卖")

    def test_command_reports_and_counts(self):
        from django.utils import timezone
        from stock.models import StockBinModel, StockListModel

        self._balance(10)
        # 让前两层（单头计数、库位明细）保持一致，只留预占这一层有问题
        StockListModel.objects.create(
            goods_code="G1", goods_desc="G1", openid=TENANT, can_order_stock=10,
            onhand_stock=10, goods_qty=10,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="G1",
            goods_qty=10, bin_property="Normal", t_code="t", create_time=timezone.now(),
        )
        self._alloc(12)
        out = io.StringIO()
        call_command("reconcile_inventory", "--tenant", TENANT, "--json", stdout=out)
        payload = json.loads(out.getvalue())
        entry = payload["tenants"][0]
        self.assertEqual(len(entry["allocation_diffs"]), 1)
        self.assertEqual(entry["allocation_diffs"][0]["over"], 2)
        # 超卖时两层报：预占超可用 + can_order 与可用量不符。
        # 夹具已设 onhand/goods_qty=10 与账本一致，所以派生层不再报（早先缺字段时会报到 3 条）。
        self.assertEqual(payload["total_diffs"], 2)

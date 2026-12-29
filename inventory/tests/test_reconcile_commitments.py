"""第六层（承诺类计数）测试：ordered 与 pick 的推导与口径。

`pick_stock` 采用"只剩余量"口径：已拣部分不再计入（与账本把已拣货移入 __PICKED__ 一致）。
若日后改为"保留计划量"，这里的用例会红——那正是提醒改口径要同步改测试的地方。
"""

from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel, PickingListModel
from goods.models import ListModel as GoodsModel
from inventory.models import AllocationState, StockAllocation
from inventory.services.projection import reconcile_commitments
from stock.models import StockListModel

TENANT = "tenant-a"
WH = 1


class CommitmentReconcileTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            id=100, goods_code="G1", goods_desc="G1", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", zone_id=1, capacity=100,
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="G1", openid=TENANT,
            ordered_stock=0, pick_stock=0,
        )
        self.doc = DnListModel.objects.create(
            dn_code="DN-C", dn_status=2, creater="t", openid=TENANT, customer="C1",
            bar_code="",
        )

    def _detail(self, status=2):
        return DnDetailModel.objects.create(
            dn_code="DN-C", dn_status=status, goods_code="G1", goods_desc="G1",
            goods_qty=8, openid=TENANT, customer="C1", creater="t",
        )

    def _alloc(self, qty, state=AllocationState.ALLOCATED.value, line_no=None):
        return StockAllocation.objects.create(
            tenant_id=TENANT, warehouse_id=WH, doc_type="dn", doc_no="DN-C",
            line_no=line_no, sku_id=100, qty=qty, state=state,
        )

    def _task(self, planned, picked=0, status=0):
        return PickingListModel.objects.create(
            openid=TENANT, dn_code="DN-C", bin_name="A-01", goods_code="G1",
            pick_qty=planned, picked_qty=picked, picking_status=status,
            creater="t", t_code=f"t{planned}{picked}{status}",
        )

    def test_consistent_without_commitment(self):
        self.assertEqual(reconcile_commitments(TENANT, StockListModel), [])

    def test_ordered_from_allocated_on_status2_detail(self):
        detail = self._detail(status=2)
        self._alloc(8, line_no=detail.id)

        self.stock.ordered_stock = 8
        self.stock.save()
        self.assertEqual(reconcile_commitments(TENANT, StockListModel), [])

    def test_ordered_not_counted_once_detail_in_picking(self):
        detail = self._detail(status=3)
        self._alloc(8, line_no=detail.id)
        self.stock.ordered_stock = 8
        self.stock.save()

        diffs = reconcile_commitments(TENANT, StockListModel)
        self.assertEqual([(d.field, d.expected, d.actual) for d in diffs],
                         [("ordered_stock", 0, 8)],
                         "明细已进入拣货，ordered 不应再持有承诺")

    def test_pick_counts_remaining_only(self):
        self._task(planned=8, picked=3)
        self.stock.pick_stock = 5
        self.stock.save()
        self.assertEqual(reconcile_commitments(TENANT, StockListModel), [],
                         "只剩余量：计划 8 已拣 3，应计 5")

    def test_pick_under_planned_quantity_detected(self):
        self._task(planned=8, picked=3)
        self.stock.pick_stock = 8          # 旧实现可能保留全量
        self.stock.save()

        diffs = reconcile_commitments(TENANT, StockListModel)
        self.assertEqual([(d.field, d.expected, d.actual) for d in diffs],
                         [("pick_stock", 5, 8)])

    def test_completed_task_not_counted(self):
        self._task(planned=8, picked=8, status=1)
        self.stock.pick_stock = 0
        self.stock.save()
        self.assertEqual(reconcile_commitments(TENANT, StockListModel), [],
                         "已完成的任务不再占用 pick")

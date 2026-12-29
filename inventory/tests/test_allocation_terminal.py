"""预占终态不变量：单据走到终点时，预占不能停在“仍占用货”的中间状态。

背景：`AllocationState` 定义了 open/allocated/picked/shipped/released 五个状态，
但 `shipped` 在代码里**从未被写入**。后果不是账错，而是**数据上分不开**：

    已发运（货已出库） 与 已拣待发（货还在已拣暂存） 的预占行长得一模一样

排查"这批货到底走没走"时只能靠单据状态反推，一旦单据状态也被改坏就无从下手。

本测试固定三件事：
1. 发运后预占必须是 shipped；
2. 任何终点之后，不存在仍占用可用量的中间态（open/allocated/picked）；
3. shipped 是**终态**：释放逻辑不会把它改回 released（否则一次清理就能让已发运的货"复活"成可用）。
"""

from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel, PickingListModel
from dn.services.cancel import cancel_document
from dn.services.dispatch import dispatch_document
from dn.services.picking import create_picking_tasks
from dn.services.picking_done import PICKED_BIN, confirm_picking
from dn.services.release import build_plans, release_document
from goods.models import ListModel as GoodsModel
from inventory.models import (
    BLOCKING_ALLOCATION_STATES,
    AllocationState,
    StockAllocation,
    StockBalance,
)
from inventory.services.allocation import available_for, release
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-alloc"
STAGE_SORTED_BIN = "__STAGE_SORTED__"


class AllocationTerminalStateTest(TestCase):
    def setUp(self):
        self.wh = WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.src = self._bin("A-01")
        self._bin(STAGE_SORTED_BIN, is_staging=True)
        self._bin(PICKED_BIN, is_staging=True)

        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            goods_qty=100, onhand_stock=100, can_order_stock=100, dn_stock=10,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=100, bin_property="Normal", t_code="t", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=self.wh.id, bin_id=self.src.id,
            sku_id=self.goods.id, batch_id=None, quality_state="GOOD",
            business_state="FREE", qty=100,
        )
        self.dn = DnListModel.objects.create(
            openid=TENANT, dn_code="DN-1", dn_status=1, customer="c", creater="t",
        )
        self.detail = DnDetailModel.objects.create(
            openid=TENANT, dn_code="DN-1", dn_status=1, goods_code="G1",
            goods_qty=10, creater="t",
        )

    def _bin(self, name, is_staging=False):
        return BinModel.objects.create(
            bin_name=name, bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", empty_label=False, is_staging=is_staging,
        )

    # ---------- 流程 ----------
    def _release(self):
        release_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=self.dn,
                         details=[self.detail], operator_id="u-1")
        self.dn.refresh_from_db()

    def _start_pick(self):
        plans = build_plans(tenant_id=TENANT, warehouse_id=self.wh.id,
                            details=[self.detail])
        create_picking_tasks(tenant_id=TENANT, doc=self.dn, plans=plans,
                             staff_name="s")
        DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=3)
        task = PickingListModel.objects.get(openid=TENANT, dn_code="DN-1")
        task.bin_name = "A-01"
        task.pick_qty = 10
        task.save(update_fields=["bin_name", "pick_qty"])
        return task

    def _pick(self, task, qty=10):
        confirm_picking(
            tenant_id=TENANT, warehouse_id=self.wh.id, doc=self.dn,
            lines=[{"goods_code": "G1", "t_code": task.t_code,
                    "bin_name": "A-01", "pick_qty": qty}],
            staff_name="s", operator_id="u-1",
        )

    def _ship(self):
        DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=4)
        self.dn.refresh_from_db()
        dispatch_document(tenant_id=TENANT, warehouse_id=self.wh.id,
                          doc=self.dn, operator_id="u-1")

    def _assert_no_live_residue(self, why):
        live = StockAllocation.objects.filter(
            tenant_id=TENANT,
            state__in=[AllocationState.OPEN.value,
                       AllocationState.ALLOCATED.value,
                       AllocationState.PICKED.value],
        ).count()
        self.assertEqual(live, 0, f"{why}后仍有 {live} 行预占停在中间态（会占用或混淆可用量）")

    # ---------- 用例 ----------
    def test_ship_turns_allocation_into_shipped(self):
        self._release()
        task = self._start_pick()
        self._pick(task)
        alloc = StockAllocation.objects.get(tenant_id=TENANT)
        self.assertEqual(alloc.state, AllocationState.PICKED.value,
                         "拣货完成后应为 picked（货在已拣暂存）")

        self._ship()
        alloc.refresh_from_db()
        self.assertEqual(alloc.state, AllocationState.SHIPPED.value,
                         "发运后预占必须变成 shipped；停在 picked 会让'已发运'与"
                         "'已拣待发'在数据上分不开")
        self._assert_no_live_residue("发运")

    def test_cancel_after_pick_releases_and_returns_stock(self):
        self._release()
        task = self._start_pick()
        self._pick(task)

        cancel_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=self.dn,
                        operator_id="u-1", reason="user_cancel")

        alloc = StockAllocation.objects.get(tenant_id=TENANT)
        self.assertEqual(alloc.state, AllocationState.RELEASED.value,
                         "取消后预占必须释放，否则可用量被永久占掉（账本仍平，无人报警）")
        self._assert_no_live_residue("取消")

        # 货退回原库位，可用量恢复
        self.assertEqual(available_for(TENANT, self.goods.id), 100,
                         "取消后可用量应恢复为 100")

    def test_shipped_allocation_is_terminal_for_release(self):
        self._release()
        task = self._start_pick()
        self._pick(task)
        self._ship()

        # 已发运的单据不允许取消（状态机保证），但即便有人直接调释放函数，
        # 也不得把 shipped 改回 released——那等于让已出库的货"复活"成可用量。
        affected = release(tenant_id=TENANT, doc_type="dn", doc_no="DN-1",
                           reason="manual_cleanup")
        self.assertEqual(affected, 0, "shipped 是终态，释放逻辑不应命中它")

        alloc = StockAllocation.objects.get(tenant_id=TENANT)
        self.assertEqual(alloc.state, AllocationState.SHIPPED.value)

    def test_shipped_state_does_not_block_availability(self):
        self._release()
        task = self._start_pick()
        self._pick(task)
        before = available_for(TENANT, self.goods.id)
        self._ship()
        after = available_for(TENANT, self.goods.id)

        self.assertEqual(before, after,
                         "推进到 shipped 不应改变可用量（它本就不在阻塞集合里）")
        self.assertNotIn(AllocationState.SHIPPED.value, BLOCKING_ALLOCATION_STATES,
                         "若把 shipped 加进阻塞集合，已发运的货会再压一次可用量")

"""拣货任务的状态语义：它是"拣货事实"，不承担"发运事实"。

背景：发运之后任务仍停留在 `picking_status=1`（已拣），看起来像"还有货没发"。
查下来这是**良性残留**，但结论必须写死，否则以后有人"顺手清理"会引入新问题：

1. 没有任何逻辑按任务状态统计"待发运"——层6 承诺只看 `picking_status=0`（未开始），
   体检的"未开始任务"同样只看 0；
2. 重复确认拣货会被挡住，因为 `confirm_picking` 只挑 `picking_status=0` 的任务；
3. 因此发运后任务停在 1，既不影响对账，也不影响发货安全。

反过来说：**如果哪天把 `picking_status=1` 也算进"待发运"或"可确认"，
就会出现重复拣货/重复扣账**。这三条用例就是这道底线。
"""

from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel, PickingListModel
from dn.services.backorder import backorder_diffs
from dn.services.dispatch import dispatch_document
from dn.services.picking import create_picking_tasks
from dn.services.picking_done import confirm_picking
from dn.services.release import build_plans, release_document
from domain.errors import PreconditionFailed
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from inventory.services.opening import seed_opening_balance
from inventory.services.projection import (
    reconcile,
    reconcile_allocation,
    reconcile_commitments,
    reconcile_derived,
    reconcile_stockbin,
)
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-task"


class PickingTaskResidualTest(TestCase):
    def setUp(self):
        self.wh = WarehouseModel.objects.create(
            warehouse_name="仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        BinModel.objects.create(bin_name="A-01", bin_size="M", bin_property="Normal",
                                creater="t", openid=TENANT, bar_code="",
                                empty_label=False)
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, goods_qty=10,
            onhand_stock=10, can_order_stock=10,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=10, bin_property="Normal", t_code="t",
            create_time=timezone.now(),
        )
        seed_opening_balance(tenant_id=TENANT, warehouse_id=self.wh.id,
                             operator_id="open")

        self.dn = DnListModel.objects.create(
            openid=TENANT, dn_code="DN-1", dn_status=1, customer="c", creater="t",
        )
        self.detail = DnDetailModel.objects.create(
            openid=TENANT, dn_code="DN-1", dn_status=1, goods_code="G1",
            goods_qty=4, creater="t",
        )
        StockListModel.objects.filter(openid=TENANT).update(dn_stock=4)

        release_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=self.dn,
                         details=[self.detail], operator_id="u")
        DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=2)
        plans = build_plans(tenant_id=TENANT, warehouse_id=self.wh.id,
                            details=[self.detail])
        create_picking_tasks(tenant_id=TENANT, doc=self.dn, plans=plans,
                             staff_name="s")
        DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=3)
        self.task = PickingListModel.objects.get(openid=TENANT, dn_code="DN-1")

    def _confirm(self, qty=4):
        return confirm_picking(
            tenant_id=TENANT, warehouse_id=self.wh.id, doc=self.dn,
            lines=[{"goods_code": "G1", "t_code": self.task.t_code,
                    "bin_name": self.task.bin_name, "pick_qty": qty}],
            staff_name="s", operator_id="u",
        )

    def _ledger_total(self):
        return sum(StockBalance.objects.filter(tenant_id=TENANT)
                   .values_list("qty", flat=True))

    def _six_zero(self, stage):
        self.assertEqual(reconcile(TENANT, StockListModel), [], f"{stage}：层1")
        self.assertEqual(reconcile_stockbin(TENANT, StockBinModel), [], f"{stage}：层2")
        self.assertEqual(reconcile_allocation(TENANT), [], f"{stage}：层3")
        self.assertEqual(backorder_diffs(TENANT, StockListModel), [], f"{stage}：层4")
        self.assertEqual(reconcile_derived(TENANT, StockListModel), [], f"{stage}：层5")
        self.assertEqual(reconcile_commitments(TENANT, StockListModel), [], f"{stage}：层6")

    def test_double_confirm_is_rejected_and_does_not_move_stock(self):
        """重复确认拣货：任务已不是"未开始"，必须拒绝，账本不得再动一次。"""
        self._confirm(4)
        total_after_first = self._ledger_total()

        with self.assertRaises(PreconditionFailed) as ctx:
            self._confirm(4)
        self.assertIn("拣货任务不存在", str(ctx.exception), f"实际：{ctx.exception}")
        self.assertEqual(self._ledger_total(), total_after_first,
                         "被拒的重拣不得再扣一次账本")
        self._six_zero("重复确认后")

    def test_confirm_is_still_rejected_after_shipping(self):
        """发运后任务仍是已拣，但不能拿来再拣一次。"""
        self._confirm(4)
        DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=4)
        dispatch_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=self.dn,
                          operator_id="u")
        DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=5)
        total = self._ledger_total()

        with self.assertRaises(PreconditionFailed):
            self._confirm(4)
        self.assertEqual(self._ledger_total(), total)

    def test_shipped_task_does_not_pollute_commitments_or_open_tasks(self):
        """发运后任务停在已拣，但层6 与"未开始任务"口径都不受影响。"""
        self._confirm(4)
        DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=4)
        dispatch_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=self.dn,
                          operator_id="u")
        DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=5)

        self.task.refresh_from_db()
        self.assertEqual(self.task.picking_status, 1, "任务仍记为已拣（历史事实）")
        self.assertEqual(self.task.picked_qty, 4)
        self._six_zero("发运后")
        open_tasks = PickingListModel.objects.filter(
            openid=TENANT, picking_status=0,
        ).count()
        self.assertEqual(open_tasks, 0, "已发运的任务不得算进'未开始任务'")

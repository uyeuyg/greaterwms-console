"""服务层在错误状态下被直接调用时，必须明确拒绝且不留副作用。

为什么单独测：视图有状态机把着，但服务函数可以被脚本、命令、重试任务直接调用
（本项目已经证明过这条路存在）。这组用例只做一件事——
**把服务放到它不该在的状态里，看它是"明确拒绝"还是"勉强跑完"**。

本文件覆盖两个最危险的动作：
1. `cancel_document` 对已发运的单——原来会成功，并且会拿**别的单据**的已拣货去退库：
   货位记错、账本总量不变、六层零差异，属于对账看不出来的错误。
2. `dispatch_document` 对草稿/拣货中的单——原来先撞上"暂存位不存在"，
   报错信息把人引向"检查拣货确认"，而真实原因是这单根本没拣过。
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
from domain.errors import PreconditionFailed
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from inventory.services.allocation import available_for
from inventory.services.opening import seed_opening_balance
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-state-guard"


class _Base(TestCase):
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
            goods_code="G1", goods_desc="螺丝", openid=TENANT, goods_qty=20,
            onhand_stock=20, can_order_stock=20,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=20, bin_property="Normal", t_code="t",
            create_time=timezone.now(),
        )
        seed_opening_balance(tenant_id=TENANT, warehouse_id=self.wh.id,
                             operator_id="open")
        # 保证 __PICKED__ 存在：否则"暂存位不存在"会掩盖真正的状态问题
        BinModel.objects.get_or_create(
            openid=TENANT, bin_name=PICKED_BIN,
            defaults=dict(bin_size="", bin_property="Normal", creater="t",
                          bar_code="", is_staging=True, empty_label=True),
        )

    def _new_doc(self, code, qty):
        dn = DnListModel.objects.create(openid=TENANT, dn_code=code, dn_status=1,
                                        customer="c", creater="t")
        detail = DnDetailModel.objects.create(
            openid=TENANT, dn_code=code, dn_status=1, goods_code="G1",
            goods_qty=qty, creater="t",
        )
        StockListModel.objects.filter(openid=TENANT).update(
            dn_stock=int(StockListModel.objects.get(openid=TENANT).dn_stock) + qty)
        return dn, detail

    def _picked_doc(self, code, qty):
        dn, detail = self._new_doc(code, qty)
        release_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=dn,
                         details=[detail], operator_id="u")
        DnListModel.objects.filter(pk=dn.pk).update(dn_status=2)
        plans = build_plans(tenant_id=TENANT, warehouse_id=self.wh.id,
                            details=[detail])
        create_picking_tasks(tenant_id=TENANT, doc=dn, plans=plans, staff_name="s")
        DnListModel.objects.filter(pk=dn.pk).update(dn_status=3)
        task = PickingListModel.objects.get(openid=TENANT, dn_code=code)
        confirm_picking(tenant_id=TENANT, warehouse_id=self.wh.id, doc=dn,
                        lines=[{"goods_code": "G1", "t_code": task.t_code,
                                "bin_name": task.bin_name, "pick_qty": qty}],
                        staff_name="s", operator_id="u")
        DnListModel.objects.filter(pk=dn.pk).update(dn_status=4)
        return dn, detail

    def _ledger(self):
        names = dict(BinModel.objects.filter(openid=TENANT).values_list("id", "bin_name"))
        return {names.get(b, b): q for b, q in
                StockBalance.objects.filter(tenant_id=TENANT).values_list("bin_id", "qty")
                if q}


class CancelShippedGuardTest(_Base):
    def test_cancel_shipped_is_rejected(self):
        dn, _ = self._picked_doc("DN-1", 4)
        dispatch_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=dn,
                          operator_id="u")
        DnListModel.objects.filter(pk=dn.pk).update(dn_status=5)

        with self.assertRaises(PreconditionFailed) as ctx:
            cancel_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=dn,
                            operator_id="u", reason="客户取消")
        self.assertIn("不可取消", str(ctx.exception), f"实际：{ctx.exception}")

    def test_cancel_shipped_does_not_steal_other_docs_picked_goods(self):
        """核心场景：A 已拣未发、B 已发运；取消 B 不得动 A 的已拣货。"""
        self._picked_doc("DN-A", 4)          # 拣了不发
        before = self._ledger()
        self.assertEqual(before.get(PICKED_BIN), 4, "A 的 4 件应躺在已拣暂存位")

        b_dn, _ = self._picked_doc("DN-B", 4)
        dispatch_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=b_dn,
                          operator_id="u")
        DnListModel.objects.filter(pk=b_dn.pk).update(dn_status=5)
        mid = self._ledger()
        avail_before = available_for(TENANT, self.goods.id)      # 取消前一刻的基准

        with self.assertRaises(PreconditionFailed):
            cancel_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=b_dn,
                            operator_id="u", reason="客户取消")

        after = self._ledger()
        self.assertEqual(after, mid, "被拒的取消不得改动任何账本余额")
        self.assertEqual(after.get(PICKED_BIN), 4, "A 的已拣货必须还在暂存位")
        self.assertEqual(available_for(TENANT, self.goods.id), avail_before,
                         "可用量也不能因为这次被拒的取消而变化")

    def test_cancel_cancelled_is_harmless(self):
        """已取消的单再取消一次：不报错，也不动任何数据。"""
        dn, _ = self._new_doc("DN-1", 4)
        DnListModel.objects.filter(pk=dn.pk).update(dn_status=9)
        before = self._ledger()
        cancel_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=dn,
                        operator_id="u", reason="重复取消")
        self.assertEqual(self._ledger(), before)


class DispatchStateGuardTest(_Base):
    def test_dispatch_draft_is_rejected_with_state_message(self):
        dn, _ = self._new_doc("DN-1", 4)
        with self.assertRaises(PreconditionFailed) as ctx:
            dispatch_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=dn,
                              operator_id="u")
        self.assertIn("没有已拣明细", str(ctx.exception), f"实际：{ctx.exception}")
        self.assertIn("单头状态 1", str(ctx.exception), "错误信息要写明单头状态")

    def test_dispatch_picking_is_rejected(self):
        dn, detail = self._new_doc("DN-1", 4)
        release_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=dn,
                         details=[detail], operator_id="u")
        DnListModel.objects.filter(pk=dn.pk).update(dn_status=3)
        with self.assertRaises(PreconditionFailed) as ctx:
            dispatch_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=dn,
                              operator_id="u")
        self.assertIn("没有已拣明细", str(ctx.exception))

    def test_dispatch_draft_leaves_ledger_untouched(self):
        dn, _ = self._new_doc("DN-1", 4)
        before = self._ledger()
        with self.assertRaises(PreconditionFailed):
            dispatch_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=dn,
                              operator_id="u")
        self.assertEqual(self._ledger(), before)

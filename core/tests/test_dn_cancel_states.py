"""出库取消的四个状态：账本、计数、预占都要退干净。

为什么单独测：取消是唯一"逆向"操作，涉及账本反向转移、三套计数回吐、预占释放。
写错了不会报错，只会让对账每天多一条差异，或者让可用量悄悄变多/变少。

覆盖：预订单(1) / 已下达(2) / 拣货中(3) / 已拣(4)，以及重复取消。
"""

from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel, PickingListModel
from dn.services.backorder import backorder_diffs
from dn.services.cancel import cancel_document
from dn.services.picking import create_picking_tasks
from dn.services.picking_done import PICKED_BIN, confirm_picking
from dn.services.release import build_plans, release_document
from goods.models import ListModel as GoodsModel
from inventory.models import AllocationState, StockAllocation
from inventory.services.allocation import available_for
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

TENANT = "tenant-cancel"
DEMAND = 4


class DnCancelStatesTest(TestCase):
    def setUp(self):
        self.wh = WarehouseModel.objects.create(
            warehouse_name="仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", empty_label=False,
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, goods_qty=12,
            onhand_stock=12, can_order_stock=12,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=12, bin_property="Normal", t_code="t", create_time=timezone.now(),
        )
        seed_opening_balance(tenant_id=TENANT, warehouse_id=self.wh.id,
                             operator_id="open")

        self.dn = DnListModel.objects.create(
            openid=TENANT, dn_code="DN-1", dn_status=1, customer="c", creater="t",
        )
        self.detail = DnDetailModel.objects.create(
            openid=TENANT, dn_code="DN-1", dn_status=1, goods_code="G1",
            goods_qty=DEMAND, creater="t",
        )
        # 建单时视图会给预订单占用计数（不然后续下达的前置校验会拒绝）
        StockListModel.objects.filter(openid=TENANT).update(dn_stock=DEMAND)

    # ---------- 推进到指定状态 ----------
    def _to_state(self, target: int):
        if target >= 2:
            release_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=self.dn,
                             details=[self.detail], operator_id="u-1")
            DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=2)
        if target >= 3:
            plans = build_plans(tenant_id=TENANT, warehouse_id=self.wh.id,
                                details=[self.detail])
            create_picking_tasks(tenant_id=TENANT, doc=self.dn, plans=plans,
                                 staff_name="s")
            DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=3)
        if target >= 4:
            task = PickingListModel.objects.get(openid=TENANT, dn_code="DN-1")
            confirm_picking(
                tenant_id=TENANT, warehouse_id=self.wh.id, doc=self.dn,
                lines=[{"goods_code": "G1", "t_code": task.t_code,
                        "bin_name": task.bin_name, "pick_qty": DEMAND}],
                staff_name="s", operator_id="u-1",
            )
            DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=4)

    def _cancel(self):
        result = cancel_document(tenant_id=TENANT, warehouse_id=self.wh.id,
                                 doc=self.dn, operator_id="u-1", reason="test")
        DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=9)
        return result

    def _six_zero(self, stage: str):
        self.assertEqual(reconcile(TENANT, StockListModel), [], f"{stage}：层1")
        self.assertEqual(reconcile_stockbin(TENANT, StockBinModel), [], f"{stage}：层2")
        self.assertEqual(reconcile_allocation(TENANT), [], f"{stage}：层3 预占")
        self.assertEqual(backorder_diffs(TENANT, StockListModel), [], f"{stage}：层4 欠货")
        self.assertEqual(reconcile_derived(TENANT, StockListModel), [], f"{stage}：层5 派生")
        self.assertEqual(reconcile_commitments(TENANT, StockListModel), [], f"{stage}：层6 承诺")

    # ---------- 用例 ----------
    def test_cancel_preorder_returns_reservation_counter(self):
        """预订单取消：建单时加的 dn_stock 必须退回，否则层5 天天报差异。"""
        self._six_zero("建单后")
        result = self._cancel()

        self.assertEqual(result["freed_preorder"], DEMAND)
        stock = StockListModel.objects.get(openid=TENANT)
        self.assertEqual(stock.dn_stock, 0, "预订单占用未退回")
        self._six_zero("取消预订单后")

    def test_cancel_allocated_restores_availability(self):
        self._to_state(2)
        self.assertEqual(available_for(TENANT, self.goods.id), 12 - DEMAND)
        self._cancel()

        self.assertEqual(available_for(TENANT, self.goods.id), 12, "取消后可用量应恢复")
        self._six_zero("取消已下达后")

    def test_cancel_picking_restores_availability(self):
        self._to_state(3)
        self._cancel()
        self.assertEqual(available_for(TENANT, self.goods.id), 12)
        self._six_zero("取消拣货中后")

    def test_cancel_picked_returns_goods_to_bin(self):
        self._to_state(4)
        self._cancel()

        self.assertEqual(available_for(TENANT, self.goods.id), 12,
                         "已拣货物应退回货架并恢复可用")
        self._six_zero("取消已拣后")

    def test_repeat_cancel_does_not_free_twice(self):
        """重复取消（响应丢失后重试）不得把承诺退两次。

        这类双退不报错：可用量凭空变多，只有对账能看出来。
        """
        self._to_state(2)
        self._cancel()
        before = available_for(TENANT, self.goods.id)
        stock_before = StockListModel.objects.get(openid=TENANT)

        self._cancel()          # 再来一次

        self.assertEqual(available_for(TENANT, self.goods.id), before,
                         "重复取消让可用量变多了")
        stock_after = StockListModel.objects.get(openid=TENANT)
        self.assertEqual(stock_after.can_order_stock, stock_before.can_order_stock)
        self.assertEqual(stock_after.ordered_stock, stock_before.ordered_stock)
        self._six_zero("重复取消后")

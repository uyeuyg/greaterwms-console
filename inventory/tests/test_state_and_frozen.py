"""库位状态与冻结货：仓库最常见的两个"看起来没事、其实容易错"的动作。

1. **库位属性变化**（正常→冻结/待检/破损）：账本状态要跟着变，
   旧计数的四个桶（can_order/hold/inspect/damage）也要跟着走。
   只改一边的表现是：每天对账多一条差异，看代码却觉得"我只是移动了一下"。

2. **冻结货不可卖**：可用 4 + 冻结 2 时下达 6 件，正确行为是
   "预占 4、缺口 2、只分派 4"，而不是把冻结的 2 件也拣走。
   这类错误后果很重：冻结通常意味着"质量待判"或"客户已订"，卖出去就是事故。
"""

from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel, PickingListModel
from dn.services.backorder import backorder_diffs
from dn.services.picking import create_picking_tasks
from dn.services.picking_done import confirm_picking
from dn.services.release import build_plans, release_document
from goods.models import ListModel as GoodsModel
from inventory.models import StockAllocation, StockBalance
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
from stock.services.bin_move_service import move_bin_stock
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-states"


class BinStateMoveTest(TestCase):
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
        for name, prop in (("H-01", "Holding"), ("I-01", "Inspection"),
                           ("D-01", "Damage")):
            BinModel.objects.create(bin_name=name, bin_size="M", bin_property=prop,
                                    creater="t", openid=TENANT, bar_code="",
                                    empty_label=True)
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

    def _six_zero(self, stage: str):
        self.assertEqual(reconcile(TENANT, StockListModel), [], f"{stage}：层1")
        self.assertEqual(reconcile_stockbin(TENANT, StockBinModel), [], f"{stage}：层2")
        self.assertEqual(reconcile_allocation(TENANT), [], f"{stage}：层3")
        self.assertEqual(backorder_diffs(TENANT, StockListModel), [], f"{stage}：层4")
        self.assertEqual(reconcile_derived(TENANT, StockListModel), [], f"{stage}：层5")
        self.assertEqual(reconcile_commitments(TENANT, StockListModel), [], f"{stage}：层6")

    def test_move_to_holding_moves_bucket(self):
        move_bin_stock(tenant_id=TENANT, warehouse_id=self.wh.id, goods_code="G1",
                       from_bin="A-01", to_bin="H-01", qty=2, operator_id="u-1",
                       idempotency_key="mv-h")
        stock = StockListModel.objects.get(openid=TENANT)
        self.assertEqual((stock.can_order_stock, stock.hold_stock), (8, 2))
        self.assertEqual(stock.onhand_stock, 10, "移库不改变在库总量")
        self.assertEqual(available_for(TENANT, self.goods.id), 8, "冻结货不可用")
        self._six_zero("移到冻结位后")

    def test_move_to_inspection_and_damage(self):
        move_bin_stock(tenant_id=TENANT, warehouse_id=self.wh.id, goods_code="G1",
                       from_bin="A-01", to_bin="I-01", qty=2, operator_id="u-1",
                       idempotency_key="mv-i")
        move_bin_stock(tenant_id=TENANT, warehouse_id=self.wh.id, goods_code="G1",
                       from_bin="A-01", to_bin="D-01", qty=2, operator_id="u-1",
                       idempotency_key="mv-d")
        stock = StockListModel.objects.get(openid=TENANT)
        self.assertEqual(
            (stock.can_order_stock, stock.inspect_stock, stock.damage_stock),
            (6, 2, 2),
        )
        self.assertEqual(available_for(TENANT, self.goods.id), 6)
        self._six_zero("移到待检/破损位后")

    def test_ledger_state_matches_bin_property(self):
        move_bin_stock(tenant_id=TENANT, warehouse_id=self.wh.id, goods_code="G1",
                       from_bin="A-01", to_bin="D-01", qty=3, operator_id="u-1",
                       idempotency_key="mv-d2")
        d_bin = BinModel.objects.get(openid=TENANT, bin_name="D-01")
        bal = StockBalance.objects.get(tenant_id=TENANT, bin_id=d_bin.id)
        self.assertEqual((bal.quality_state, bal.business_state), ("REJECT", "HOLD"),
                         "破损位对应 REJECT/HOLD，账本必须如实记录")


class FrozenStockNotSellableTest(TestCase):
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
        BinModel.objects.create(bin_name="H-01", bin_size="M", bin_property="Holding",
                                creater="t", openid=TENANT, bar_code="",
                                empty_label=False)
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, goods_qty=6,
            onhand_stock=6, can_order_stock=4, hold_stock=2,
        )
        StockBinModel.objects.create(openid=TENANT, bin_name="A-01", goods_code="G1",
                                     goods_desc="螺丝", goods_qty=4,
                                     bin_property="Normal", t_code="t",
                                     create_time=timezone.now())
        StockBinModel.objects.create(openid=TENANT, bin_name="H-01", goods_code="G1",
                                     goods_desc="螺丝", goods_qty=2,
                                     bin_property="Holding", t_code="t",
                                     create_time=timezone.now())
        seed_opening_balance(tenant_id=TENANT, warehouse_id=self.wh.id,
                             operator_id="open")

    def test_release_only_reserves_free_stock(self):
        dn = DnListModel.objects.create(openid=TENANT, dn_code="DN-1", dn_status=1,
                                        customer="c", creater="t")
        detail = DnDetailModel.objects.create(
            openid=TENANT, dn_code="DN-1", dn_status=1, goods_code="G1",
            goods_qty=6, creater="t",
        )
        StockListModel.objects.filter(openid=TENANT).update(dn_stock=6)

        release_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=dn,
                         details=[detail], operator_id="u-1")

        alloc = StockAllocation.objects.filter(tenant_id=TENANT)
        self.assertEqual([(a.qty, a.state) for a in alloc], [(4, "allocated")],
                         "只能预占 4 件可用货，不能把冻结的 2 件算进来")
        self.assertEqual(available_for(TENANT, self.goods.id), 0)

    def test_picking_only_from_free_bins(self):
        dn = DnListModel.objects.create(openid=TENANT, dn_code="DN-1", dn_status=1,
                                        customer="c", creater="t")
        detail = DnDetailModel.objects.create(
            openid=TENANT, dn_code="DN-1", dn_status=1, goods_code="G1",
            goods_qty=6, creater="t",
        )
        StockListModel.objects.filter(openid=TENANT).update(dn_stock=6)
        release_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=dn,
                         details=[detail], operator_id="u-1")
        DnListModel.objects.filter(pk=dn.pk).update(dn_status=2)

        plans = build_plans(tenant_id=TENANT, warehouse_id=self.wh.id,
                            details=[detail])
        created = create_picking_tasks(tenant_id=TENANT, doc=dn, plans=plans,
                                       staff_name="s")

        self.assertEqual(created[0]["backorder_qty"], 2, "缺 2 件要报出来")
        tasks = list(PickingListModel.objects.filter(openid=TENANT))
        self.assertEqual([(t.bin_name, t.pick_qty) for t in tasks], [("A-01", 4)],
                         "冻结库位不得生成拣货任务")

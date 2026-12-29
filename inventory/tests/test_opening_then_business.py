"""期初结转之后，第一批真实业务能不能跑通。

已有的迁移演练只验到"结转后六层为零"。但上线第一天不会停在那里——
结转完立刻就有收货上架、移库、发货、盘点。所以这里接着往下跑：

1. 上架：期初留在分拣暂存的货，上到真实库位；
2. 移库：货架间移动；
3. 发货：下达 -> 拣货 -> 发运（含期初"已拣未发"那部分）；
4. 盘点：录入实盘（按 D6 不调账）。

每步之后都要求**六层仍为零**。要证明的不是"某一步能跑通"，而是
**账本没有依赖任何"历史流水"**——期初是把存量一次性放进来的，
后续每一步都必须能在这个基础上继续增量，而不是偷偷依赖首笔流水的特殊处理。
"""

import io

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from asn.models import AsnDetailModel, AsnListModel
from asn.services.putaway import STAGE_SORTED_BIN, putaway_lines
from binset.models import ListModel as BinModel
from cyclecount.models import CyclecountModeDayModel
from dn.models import DnDetailModel, DnListModel
from dn.services.backorder import backorder_diffs
from dn.services.dispatch import dispatch_document
from dn.services.picking import create_picking_tasks
from dn.services.picking_done import PICKED_BIN, confirm_picking
from dn.services.release import build_plans, release_document
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from inventory.services.allocation import available_for
from inventory.services.opening import seed_opening_balance
from inventory.services.projection import (
    reconcile,
    reconcile_allocation,
    reconcile_commitments,
    reconcile_derived,
    reconcile_stockbin,
)
from stock.services.bin_move_service import move_bin_stock
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "opening-biz"


class OpeningThenBusinessTest(TestCase):
    def setUp(self):
        self.warehouse = WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            id=100, goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t",
            bar_code="",
        )
        self.bin_a = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", zone_id=1, capacity=100, empty_label=False,
        )
        self.bin_b = BinModel.objects.create(
            bin_name="B-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", zone_id=1, capacity=100, empty_label=True,
        )
        BinModel.objects.create(
            bin_name="H-01", bin_size="M", bin_property="Holding", creater="t",
            openid=TENANT, bar_code="", zone_id=1, capacity=100, empty_label=False,
        )

        # 旧格式数据（与迁移演练同口径）：
        #   货架可用 10 + 冻结 2 = 12；分拣待上架 5、已拣未发 3（暂存，不计 onhand）
        #   goods_qty = 总持有量 = 12 + 5 + 3 = 20（发运的前置校验用它，必须给对）
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            can_order_stock=10, hold_stock=2, onhand_stock=12,
            sorted_stock=5, picked_stock=3, dn_stock=2, goods_qty=20,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=10, bin_property="Normal", t_code="t1", create_time=timezone.now(),
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="H-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=2, bin_property="Holding", t_code="t2", create_time=timezone.now(),
        )

        self.dn = DnListModel.objects.create(
            dn_code="DN-INFLIGHT", dn_status=1, creater="t", openid=TENANT,
            customer="C1", bar_code="",
        )
        self.dn_detail = DnDetailModel.objects.create(
            dn_code="DN-INFLIGHT", dn_status=1, goods_code="G1", goods_desc="螺丝",
            goods_qty=2, openid=TENANT, customer="C1", creater="t",
        )

        seed_opening_balance(tenant_id=TENANT, warehouse_id=self.warehouse.id,
                            operator_id="opening")

    # ---------- 断言 ----------
    def _assert_six_zero(self, stage: str):
        self.assertEqual(reconcile(TENANT, StockListModel), [], f"{stage}：第1层 单头计数")
        self.assertEqual(reconcile_stockbin(TENANT, StockBinModel), [], f"{stage}：第2层 库位明细")
        self.assertEqual(reconcile_allocation(TENANT), [], f"{stage}：第3层 预占")
        self.assertEqual(backorder_diffs(TENANT, StockListModel), [], f"{stage}：第4层 欠货")
        self.assertEqual(reconcile_derived(TENANT, StockListModel), [], f"{stage}：第5层 派生")
        self.assertEqual(reconcile_commitments(TENANT, StockListModel), [], f"{stage}：第6层 承诺")

    def _ledger_total(self) -> int:
        return sum(StockBalance.objects.filter(tenant_id=TENANT).values_list("qty", flat=True))

    # ---------- 用例 ----------
    def test_after_opening_is_clean(self):
        self._assert_six_zero("期初结转后")
        self.assertEqual(self._ledger_total(), 20, "账本总量 = 12 在库 + 5 待上架 + 3 已拣")

    def test_putaway_after_opening(self):
        asn = AsnListModel.objects.create(
            asn_code="ASN-1", asn_status=4, creater="t", openid=TENANT,
            supplier="S", bar_code="",
        )
        AsnDetailModel.objects.create(
            asn_code="ASN-1", asn_status=4, goods_code="G1", goods_desc="螺丝",
            goods_qty=5, goods_actual_qty=5, sorted_qty=0, openid=TENANT,
            supplier="S", creater="t",
        )
        putaway_lines(
            tenant_id=TENANT, warehouse_id=self.warehouse.id, doc=asn,
            lines=[{"goods_code": "G1", "qty": 5}],
            bin_obj=self.bin_b, operator_id="u-1", staff_name="s",
        )
        self._assert_six_zero("期初后上架 5 件")
        self.assertEqual(self._ledger_total(), 20, "上架只是搬位置，总量不变")

    def test_move_after_opening(self):
        move_bin_stock(
            tenant_id=TENANT, warehouse_id=self.warehouse.id, goods_code="G1",
            from_bin="A-01", to_bin="B-01", qty=4,
            operator_id="u-1", idempotency_key="mv-1",
        )
        self._assert_six_zero("期初后移库 4 件")
        self.assertEqual(self._ledger_total(), 20)

    def test_ship_after_opening(self):
        # 下达 -> 生成任务 -> 拣货 -> 发运，其中 2 件来自期初的在途预订单
        with self.db_transaction():
            release_document(tenant_id=TENANT, warehouse_id=self.warehouse.id,
                             doc=self.dn, details=[self.dn_detail], operator_id="u-1")
        DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=2)
        self._assert_six_zero("期初后下达")

        plans = build_plans(tenant_id=TENANT, warehouse_id=self.warehouse.id,
                            details=[self.dn_detail])
        create_picking_tasks(tenant_id=TENANT, doc=self.dn, plans=plans, staff_name="s")
        DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=3)
        self._assert_six_zero("期初后分派")

        task = self.dn_detail
        from dn.models import PickingListModel

        p_task = PickingListModel.objects.get(openid=TENANT, dn_code="DN-INFLIGHT")
        confirm_picking(
            tenant_id=TENANT, warehouse_id=self.warehouse.id, doc=self.dn,
            lines=[{"goods_code": "G1", "t_code": p_task.t_code,
                    "bin_name": p_task.bin_name, "pick_qty": 2}],
            staff_name="s", operator_id="u-1",
        )
        DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=4)
        self._assert_six_zero("期初后拣货")

        with self.db_transaction():
            dispatch_document(tenant_id=TENANT, warehouse_id=self.warehouse.id,
                              doc=self.dn, operator_id="u-1")
        DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=5)
        self._assert_six_zero("期初后发运")
        self.assertEqual(self._ledger_total(), 18, "发运 2 件后总量应减 2")

    def test_goods_qty_drift_is_detected(self):
        """总持有量漂了必须报出来：发运的前置校验用的就是它。"""
        StockListModel.objects.filter(openid=TENANT).update(goods_qty=15)
        diffs = reconcile_derived(TENANT, StockListModel)
        self.assertEqual([(d.field, d.expected, d.actual) for d in diffs],
                         [("goods_qty", 20, 15)])

    def test_in_transit_is_counted_in_goods_qty(self):
        """在途（__STAGE_ASN__）**要**算进 goods_qty。

        依据：ASN 建单时就 `goods_qty += qty`（同时在途桶 +qty），取消时对称减回。
        所以 goods_qty 是从建单起累计的总量，等于账本全量（含所有暂存位）。
        这一条守的是口径：写成"只算过了分拣的货"会让在途库存天天被误报。
        """
        BinModel.objects.create(
            bin_name="__STAGE_ASN__", bin_size="", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", is_staging=True, empty_label=False,
        )
        asn_bin = BinModel.objects.get(openid=TENANT, bin_name="__STAGE_ASN__")
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=self.warehouse.id, bin_id=asn_bin.id,
            sku_id=self.goods.id, batch_id=None, quality_state="GOOD",
            business_state="FREE", qty=4,
        )
        # 在途 4 件进了账本，总量就该是 24；旧字段还写 20 时必须报出来
        diffs = reconcile_derived(TENANT, StockListModel)
        self.assertIn(("goods_qty", 24, 20),
                      [(d.field, d.expected, d.actual) for d in diffs],
                      "在途货已入账，总量对不上必须报")

        StockListModel.objects.filter(openid=TENANT).update(goods_qty=24)
        self._assert_six_zero("在途 4 件对齐总量后")

    def test_cyclecount_after_opening_does_not_touch_ledger(self):
        before = self._ledger_total()
        CyclecountModeDayModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_qty=10,
            physical_inventory=8, difference=-2, t_code="cc-1", creater="t",
            cyclecount_status=0,
        )
        self.assertEqual(self._ledger_total(), before, "盘点按 D6 不调账")
        self._assert_six_zero("期初后盘点")

    # 兼容：Django TestCase 已包事务，这里只做显式语义
    def db_transaction(self):
        from django.db import transaction

        return transaction.atomic()

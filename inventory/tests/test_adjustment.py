"""盘盈亏调账：把账面改成实盘，且必须留下能解释这次变动的东西。

要证的四件事：
1. 盘亏/盘盈都只动"该动的三处"（账本、旧计数、库位明细），六层仍为零；
2. 盘亏不得吃掉已被预占的货（拒绝并说明原因）；
3. 同一目标数量重复执行不重复记账（命令可安全重试）；
4. 破损库位调亏动的是 damage 桶，不是可用量。
"""

import io

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from cyclecount.models import QTYRecorder as QtyRecorder
from dn.models import DnDetailModel, DnListModel
from dn.services.backorder import backorder_diffs
from dn.services.release import release_document
from domain.errors import PreconditionFailed
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from inventory.services.adjustment import adjust_to_actual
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

TENANT = "tenant-adj"


class AdjustToActualTest(TestCase):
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
        BinModel.objects.create(bin_name="D-01", bin_size="M", bin_property="Damage",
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

    def _six_zero(self, stage: str):
        self.assertEqual(reconcile(TENANT, StockListModel), [], f"{stage}：层1")
        self.assertEqual(reconcile_stockbin(TENANT, StockBinModel), [], f"{stage}：层2")
        self.assertEqual(reconcile_allocation(TENANT), [], f"{stage}：层3")
        self.assertEqual(backorder_diffs(TENANT, StockListModel), [], f"{stage}：层4")
        self.assertEqual(reconcile_derived(TENANT, StockListModel), [], f"{stage}：层5")
        self.assertEqual(reconcile_commitments(TENANT, StockListModel), [], f"{stage}：层6")

    def _adjust(self, actual, reason="盘亏", bin_name="A-01"):
        return adjust_to_actual(
            tenant_id=TENANT, bin_name=bin_name, goods_code="G1",
            actual_qty=actual, reason=reason, operator_id="张三",
            warehouse_id=self.wh.id,
        )

    # ---------- 正常路径 ----------
    def test_shrink_adjusts_ledger_counters_and_bin_row(self):
        result = self._adjust(8)

        self.assertEqual((result["before"], result["after"], result["diff"]), (10, 8, -2))
        self.assertEqual(result["bucket"], "can_order_stock")

        bal = StockBalance.objects.get(tenant_id=TENANT, sku_id=self.goods.id)
        self.assertEqual(bal.qty, 8)
        stock = StockListModel.objects.get(openid=TENANT)
        self.assertEqual((stock.goods_qty, stock.onhand_stock, stock.can_order_stock),
                         (8, 8, 8), "总量/在库/可用都要减")
        sb = StockBinModel.objects.get(openid=TENANT, bin_name="A-01")
        self.assertEqual(sb.goods_qty, 8)
        self.assertEqual(available_for(TENANT, self.goods.id), 8)
        self._six_zero("盘亏后")

    def test_grow_adjusts_upward(self):
        result = self._adjust(12, reason="盘盈")
        self.assertEqual(result["diff"], 2)
        self.assertEqual(StockBalance.objects.get(tenant_id=TENANT).qty, 12)
        self.assertEqual(available_for(TENANT, self.goods.id), 12)
        self._six_zero("盘盈后")

    def test_same_quantity_is_noop_and_writes_nothing(self):
        result = self._adjust(10, reason="复点一致")
        self.assertTrue(result["replayed"], "账面等于实盘应当什么都不做")
        self.assertEqual(result["diff"], 0)
        self.assertFalse(QtyRecorder.objects.filter(openid=TENANT).exists())

    def test_repeat_with_same_target_does_not_book_twice(self):
        self._adjust(8)
        qty_after_first = StockBalance.objects.get(tenant_id=TENANT).qty
        second = self._adjust(8)
        self.assertTrue(second["replayed"], "同目标重复执行应当是幂等空操作")
        self.assertEqual(StockBalance.objects.get(tenant_id=TENANT).qty, qty_after_first)
        self._six_zero("重复调账后")

    def test_damage_bin_hits_damage_bucket(self):
        """破损库位盘亏动 damage 桶，不动可用量。"""
        StockBinModel.objects.filter(openid=TENANT, bin_name="A-01").update(goods_qty=8)
        StockListModel.objects.filter(openid=TENANT).update(
            can_order_stock=8, damage_stock=2)
        StockBalance.objects.filter(tenant_id=TENANT).update(qty=8)
        d_bin = BinModel.objects.get(openid=TENANT, bin_name="D-01")
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=self.wh.id, bin_id=d_bin.id,
            sku_id=self.goods.id, batch_id=None, quality_state="REJECT",
            business_state="HOLD", qty=2,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="D-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=2, bin_property="Damage", t_code="t", create_time=timezone.now(),
        )
        self._six_zero("准备破损货后")

        result = self._adjust(1, reason="破损复核", bin_name="D-01")
        self.assertEqual(result["bucket"], "damage_stock")
        stock = StockListModel.objects.get(openid=TENANT)
        self.assertEqual((stock.damage_stock, stock.can_order_stock), (1, 8),
                         "破损盘亏只能动 damage 桶")
        self._six_zero("破损盘亏后")

    # ---------- 保护 ----------
    def test_shrink_blocked_when_goods_are_reserved(self):
        """盘亏吃到预占时必须拒绝：被承诺的货不能靠盘亏抹掉。"""
        dn = DnListModel.objects.create(openid=TENANT, dn_code="DN-1", dn_status=1,
                                        customer="c", creater="t")
        detail = DnDetailModel.objects.create(
            openid=TENANT, dn_code="DN-1", dn_status=1, goods_code="G1",
            goods_qty=9, creater="t",
        )
        StockListModel.objects.filter(openid=TENANT).update(dn_stock=9)
        release_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=dn,
                         details=[detail], operator_id="u-1")
        self.assertEqual(available_for(TENANT, self.goods.id), 1)

        with self.assertRaises(PreconditionFailed) as ctx:
            self._adjust(0)
        # 断言必须指向"预占"这条保护：adjust_counters 的"调整后为负"提示里也有"负"字，
        # 只断言"负"会让用例以错误理由通过（本条用例曾经就是这样假绿的）。
        self.assertIn("已预占", str(ctx.exception), f"实际：{ctx.exception}")
        self.assertEqual(StockBalance.objects.get(tenant_id=TENANT).qty, 10,
                         "被拒绝的调账不得改动账本")

    def test_reason_and_operator_are_required(self):
        with self.assertRaises(PreconditionFailed):
            adjust_to_actual(tenant_id=TENANT, bin_name="A-01", goods_code="G1",
                             actual_qty=8, reason="", operator_id="张三",
                             warehouse_id=self.wh.id)
        with self.assertRaises(PreconditionFailed):
            adjust_to_actual(tenant_id=TENANT, bin_name="A-01", goods_code="G1",
                             actual_qty=8, reason="盘亏", operator_id=" ",
                             warehouse_id=self.wh.id)

    def test_staging_bin_is_rejected(self):
        BinModel.objects.create(bin_name="__STAGE_SORTED__", bin_size="",
                                bin_property="Normal", creater="t", openid=TENANT,
                                bar_code="", is_staging=True, empty_label=True)
        with self.assertRaises(PreconditionFailed) as ctx:
            self._adjust(1, bin_name="__STAGE_SORTED__")
        self.assertIn("暂存位", str(ctx.exception))


class AdjustCommandTest(TestCase):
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

    def test_dry_run_does_not_write(self):
        out = io.StringIO()
        call_command("adjust_inventory", "--tenant", TENANT, "--bin", "A-01",
                     "--goods", "G1", "--actual", "8", "--reason", "盘亏",
                     "--operator", "张三", "--dry-run", stdout=out)

        self.assertIn("dry-run", out.getvalue())
        self.assertEqual(StockBalance.objects.get(tenant_id=TENANT).qty, 10,
                         "dry-run 不得改动账本")

    def test_command_requires_reason(self):
        with self.assertRaises(CommandError):
            call_command("adjust_inventory", "--tenant", TENANT, "--bin", "A-01",
                         "--goods", "G1", "--actual", "8", "--reason", " ",
                         "--operator", "张三")

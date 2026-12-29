"""故障注入：中途崩溃/连接中断时，账本与旧表不得留半截。

现有测试覆盖的是「业务性部分成功」（短拣、部分上架），那是**合法**的部分结果。
这里要证相反的一件事：**写到一半时抛异常（进程崩溃、DB 连接被断、约束冲突），
事务必须整体回滚**，不能出现"账本加了、旧表没减"或"扣了源没进目标"的半截状态。

为什么必须做：半截状态不报错、不告警，只会让账面慢慢歪；而且只在真实故障时发生，
测试之外几乎无法发现。用 mock 在关键写入点抛异常，等于低成本复现崩溃。

四组：
1. 移库：账本已转移、旧库位行未更新时崩溃  -> 两侧与流水全部回滚
2. 上架：第一行写完后崩溃                  -> 账本、旧表、单据状态全部回滚
3. 发运：账本已发出、计数写入失败           -> 单据状态与计数回滚
4. 业务异常（对照组）                       -> 同样不留半截
"""

from unittest.mock import patch

from django.db import InterfaceError
from django.test import TestCase
from django.utils import timezone

from asn.models import AsnDetailModel, AsnListModel
from asn.services.putaway import STAGE_SORTED_BIN, putaway_lines
from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel, PickingListModel
from dn.services.dispatch import dispatch_document
from dn.services.picking_done import PICKED_BIN
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance, StockMove
from stock.models import StockBinModel, StockListModel
from stock.services.bin_move_service import move_bin_stock
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-fault"
WH = 1


class FailureInjectionTest(TestCase):
    def setUp(self):
        WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.g1 = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.src = self._make_bin("A-01")
        self.dst = self._make_bin("B-01", empty_label=True)
        self.sorted_bin = self._make_bin(STAGE_SORTED_BIN, is_staging=True)
        self.picked_bin = self._make_bin(PICKED_BIN, is_staging=True)

    def _make_bin(self, name, empty_label=False, is_staging=False):
        return BinModel.objects.create(
            bin_name=name, bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", empty_label=empty_label, is_staging=is_staging,
        )

    def _balance(self, bin_obj, sku, qty):
        return StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=bin_obj.id, sku_id=sku.id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=qty,
        )

    def _stock_row(self, bin_name, code, qty, pick=0, picked=0):
        return StockBinModel.objects.create(
            openid=TENANT, bin_name=bin_name, goods_code=code, goods_desc=code,
            goods_qty=qty, pick_qty=pick, picked_qty=picked, bin_property="Normal",
            t_code="t", create_time=timezone.now(),
        )

    def _seed_g1_in_src(self, qty=10):
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            can_order_stock=qty, onhand_stock=qty,
        )
        self._stock_row("A-01", "G1", qty)
        self._balance(self.src, self.g1, qty)

    # ---------- 1. 移库中途崩溃 ----------
    def test_move_rolls_back_when_legacy_update_fails(self):
        self._seed_g1_in_src()

        def boom(*a, **kw):
            raise InterfaceError("simulated connection loss")

        with self.assertRaises(InterfaceError):
            # 注意：这里**不**自己包 atomic —— 要证明服务自身具备原子性
            with patch.object(StockBinModel, "save", boom):
                move_bin_stock(
                        tenant_id=TENANT, warehouse_id=WH, goods_code="G1",
                        from_bin="A-01", to_bin="B-01", qty=4, operator_id="u-1",
                        idempotency_key="fail-move",
                    )

        self.assertEqual(
            StockBalance.objects.get(tenant_id=TENANT, bin_id=self.src.id).qty, 10,
            "源库位账本必须回滚",
        )
        self.assertFalse(
            StockBalance.objects.filter(tenant_id=TENANT, bin_id=self.dst.id).exists(),
            "目标库位账本不该出现",
        )
        self.assertEqual(StockMove.objects.filter(tenant_id=TENANT).count(), 0,
                         "库存流水不该留下")
        self.assertEqual(int(StockBinModel.objects.get(bin_name="A-01").goods_qty), 10,
                         "旧库位行不该被扣")

    # ---------- 2. 上架中途崩溃（多行） ----------
    def test_putaway_rolls_back_midway(self):
        asn = AsnListModel.objects.create(
            asn_code="ASN-F", asn_status=4, creater="t", openid=TENANT,
            supplier="S", bar_code="",
        )
        g2 = GoodsModel.objects.create(
            goods_code="G2", goods_desc="螺母", openid=TENANT, creater="t", bar_code="",
        )
        for code, goods in (("G1", self.g1), ("G2", g2)):
            AsnDetailModel.objects.create(
                asn_code="ASN-F", asn_status=4, goods_code=code, goods_desc=code,
                goods_qty=3, goods_actual_qty=3, sorted_qty=0, openid=TENANT,
                supplier="S", creater="t",
            )
            StockListModel.objects.create(
                goods_code=code, goods_desc=code, openid=TENANT,
                can_order_stock=3, onhand_stock=3, sorted_stock=3,
            )
            self._stock_row(STAGE_SORTED_BIN, code, 3)
            self._balance(self.sorted_bin, goods, 3)

        calls = {"n": 0}
        original = StockBinModel.objects.create

        def flaky(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 2:            # 第二行写入时崩溃
                raise InterfaceError("simulated crash on second line")
            return original(*a, **kw)

        with self.assertRaises(InterfaceError):
            with patch.object(StockBinModel.objects, "create", flaky):
                putaway_lines(
                    tenant_id=TENANT, warehouse_id=WH, doc=asn,
                    lines=[{"goods_code": "G1", "qty": 3},
                           {"goods_code": "G2", "qty": 3}],
                    bin_obj=self.src, operator_id="u-1", staff_name="张三",
                )

        self.assertEqual(
            StockBinModel.objects.filter(openid=TENANT, bin_name="A-01").count(), 0,
            "第一行虽已写入，也必须随事务回滚",
        )
        self.assertEqual(StockMove.objects.filter(tenant_id=TENANT).count(), 0)
        self.assertEqual(
            AsnDetailModel.objects.filter(openid=TENANT, asn_status=5).count(), 0,
            "单据状态不该被推进",
        )
        self.assertEqual(
            StockBalance.objects.get(tenant_id=TENANT, bin_id=self.sorted_bin.id,
                                     sku_id=self.g1.id).qty, 3,
            "暂存区账本不该被扣走",
        )

    # ---------- 3. 发运中途崩溃 ----------
    def test_dispatch_rolls_back_when_counter_fails(self):
        dn = DnListModel.objects.create(
            dn_code="DN-F", dn_status=4, creater="t", openid=TENANT,
            customer="C", bar_code="",
        )
        DnDetailModel.objects.create(
            dn_code="DN-F", dn_status=4, goods_code="G1", goods_desc="螺丝",
            goods_qty=2, picked_qty=2, openid=TENANT, customer="C", creater="t",
        )
        PickingListModel.objects.create(
            dn_code="DN-F", goods_code="G1", bin_name="A-01",
            pick_qty=2, picked_qty=2, picking_status=1, t_code="t",
            openid=TENANT, creater="t",
        )
        stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            goods_qty=2, picked_stock=2, onhand_stock=2, can_order_stock=2,
        )
        self._stock_row(PICKED_BIN, "G1", 2, picked=2)
        self._balance(self.picked_bin, self.g1, 2)

        with self.assertRaises(InterfaceError):
            # 账本已发出、旧计数写入时崩溃
            with patch.object(StockListModel, "save",
                              side_effect=InterfaceError("counter write lost")):
                dispatch_document(
                    tenant_id=TENANT, warehouse_id=WH, doc=dn, operator_id="u-1",
                )

        dn.refresh_from_db()
        stock.refresh_from_db()
        self.assertEqual(dn.dn_status, 4, "单据状态必须回滚")
        self.assertEqual(int(stock.picked_stock), 2, "已拣计数不该被改")
        self.assertEqual(StockMove.objects.filter(tenant_id=TENANT).count(), 0)
        self.assertEqual(
            StockBalance.objects.get(tenant_id=TENANT,
                                     bin_id=self.picked_bin.id).qty, 2,
            "已拣暂存区账本不该被清空",
        )

    # ---------- 4. 业务异常（对照组） ----------
    def test_business_error_rolls_back_too(self):
        from domain.errors import PreconditionFailed

        self._seed_g1_in_src()

        with self.assertRaises(PreconditionFailed):
            move_bin_stock(
                    tenant_id=TENANT, warehouse_id=WH, goods_code="G1",
                from_bin="A-01", to_bin="B-01", qty=999, operator_id="u-1",
                idempotency_key="too-much",
            )

        self.assertEqual(
            StockBalance.objects.get(tenant_id=TENANT, bin_id=self.src.id).qty, 10
        )
        self.assertEqual(StockMove.objects.filter(tenant_id=TENANT).count(), 0)

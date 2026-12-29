"""崩溃后的重试语义：同一次操作重试必须**恰好生效一次**。

场景比"重复点击"更真实：
  第一次请求写到一半崩溃（事务回滚）-> 用户/前端重试同一个操作 -> 必须成功且只生效一次。

关键点在于：失败那次**不能留下幂等记录**。
如果幂等键在回滚前已被写入（或写在独立事务里），重试会被判成"已处理"而直接跳过，
结果是**货没动、系统认为动了**——比重复扣减更隐蔽。

三组：移库、上架、发运。每组都做"失败 -> 重试 -> 再重试"三步。
"""

from unittest.mock import patch

from django.db import InterfaceError
from django.test import TestCase
from django.utils import timezone

from asn.models import AsnDetailModel, AsnListModel
from asn.services.putaway import STAGE_SORTED_BIN, _putaway_lines, putaway_lines
from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel, PickingListModel
from dn.services.dispatch import dispatch_document
from dn.services.picking_done import PICKED_BIN
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance, StockMove
from stock.models import StockBinModel, StockListModel
from stock.services.bin_move_service import move_bin_stock
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-retry"
WH = 1


class CrashThenRetryTest(TestCase):
    def setUp(self):
        WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.src = self._bin("A-01")
        self.dst = self._bin("B-01", empty_label=True)
        self.sorted_bin = self._bin(STAGE_SORTED_BIN, is_staging=True)
        self.picked_bin = self._bin(PICKED_BIN, is_staging=True)
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            can_order_stock=10, onhand_stock=10, sorted_stock=0, picked_stock=0,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=10, bin_property="Normal", t_code="t", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.src.id, sku_id=self.goods.id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=10,
        )

    def _bin(self, name, empty_label=False, is_staging=False):
        return BinModel.objects.create(
            bin_name=name, bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", empty_label=empty_label, is_staging=is_staging,
        )

    # ---------- 1. 移库：失败 -> 重试 -> 再重试 ----------
    def test_move_retry_after_crash_applies_once(self):
        def boom(*a, **kw):
            raise InterfaceError("crash after ledger write")

        with self.assertRaises(InterfaceError):
            with patch.object(StockBinModel, "save", boom):
                move_bin_stock(
                    tenant_id=TENANT, warehouse_id=WH, goods_code="G1",
                    from_bin="A-01", to_bin="B-01", qty=4, operator_id="u-1",
                    idempotency_key="retry-move",
                )

        self.assertEqual(
            StockMove.objects.filter(tenant_id=TENANT, idempotency_key="retry-move").count(),
            0, "失败的一笔不得留下幂等记录，否则重试会被误判为已处理",
        )

        # 重试：应真正生效
        move_bin_stock(
            tenant_id=TENANT, warehouse_id=WH, goods_code="G1",
            from_bin="A-01", to_bin="B-01", qty=4, operator_id="u-1",
            idempotency_key="retry-move",
        )
        self.assertEqual(
            StockBalance.objects.get(tenant_id=TENANT, bin_id=self.src.id).qty, 6
        )
        self.assertEqual(
            StockBalance.objects.get(tenant_id=TENANT, bin_id=self.dst.id).qty, 4
        )

        # 再重试一次：不得重复扣
        move_bin_stock(
            tenant_id=TENANT, warehouse_id=WH, goods_code="G1",
            from_bin="A-01", to_bin="B-01", qty=4, operator_id="u-1",
            idempotency_key="retry-move",
        )
        self.assertEqual(
            StockBalance.objects.get(tenant_id=TENANT, bin_id=self.src.id).qty, 6,
            "同一幂等键第三次调用不得再次扣减",
        )
        self.assertEqual(
            StockMove.objects.filter(tenant_id=TENANT, idempotency_key="retry-move").count(), 1
        )

    # ---------- 2. 上架：失败 -> 重试 ----------
    def test_putaway_retry_after_crash_applies_once(self):
        asn = AsnListModel.objects.create(
            asn_code="ASN-R", asn_status=4, creater="t", openid=TENANT,
            supplier="S", bar_code="",
        )
        AsnDetailModel.objects.create(
            asn_code="ASN-R", asn_status=4, goods_code="G1", goods_desc="螺丝",
            goods_qty=4, goods_actual_qty=4, sorted_qty=0, openid=TENANT,
            supplier="S", creater="t",
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name=STAGE_SORTED_BIN, goods_code="G1", goods_desc="螺丝",
            goods_qty=4, bin_property="Normal", t_code="t", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.sorted_bin.id,
            sku_id=self.goods.id, batch_id=None,
            quality_state="GOOD", business_state="FREE", qty=4,
        )

        with self.assertRaises(InterfaceError):
            with patch.object(StockBinModel.objects, "create",
                              side_effect=InterfaceError("crash on legacy row")):
                putaway_lines(
                    tenant_id=TENANT, warehouse_id=WH, doc=asn,
                    lines=[{"goods_code": "G1", "qty": 4}],
                    bin_obj=self.dst, operator_id="u-1", staff_name="张三",
                )

        self.assertEqual(
            StockMove.objects.filter(tenant_id=TENANT,
                                     idempotency_key__startswith="putaway:").count(),
            0, "失败的一笔不得留下流水",
        )

        putaway_lines(
            tenant_id=TENANT, warehouse_id=WH, doc=asn,
            lines=[{"goods_code": "G1", "qty": 4}],
            bin_obj=self.dst, operator_id="u-1", staff_name="张三",
        )
        self.assertEqual(
            StockBalance.objects.get(tenant_id=TENANT, bin_id=self.dst.id).qty, 4
        )
        moved = StockMove.objects.filter(tenant_id=TENANT,
                                         idempotency_key__startswith="putaway:")
        self.assertEqual(moved.count(), 1, "重试后应只有一笔流水")

    # ---------- 3. 发运：失败 -> 重试 ----------
    def test_dispatch_retry_after_crash_applies_once(self):
        dn = DnListModel.objects.create(
            dn_code="DN-R", dn_status=4, creater="t", openid=TENANT,
            customer="C", bar_code="",
        )
        DnDetailModel.objects.create(
            dn_code="DN-R", dn_status=4, goods_code="G1", goods_desc="螺丝",
            goods_qty=3, picked_qty=3, openid=TENANT, customer="C", creater="t",
        )
        PickingListModel.objects.create(
            dn_code="DN-R", goods_code="G1", bin_name="A-01",
            pick_qty=3, picked_qty=3, picking_status=1, t_code="t",
            openid=TENANT, creater="t",
        )
        StockListModel.objects.filter(goods_code="G1").update(
            goods_qty=3, picked_stock=3, onhand_stock=3, can_order_stock=3,
        )
        # 拣货确认后，原库位行仍记着已拣量（发运时才会清零）
        StockBinModel.objects.filter(bin_name="A-01").update(goods_qty=7, picked_qty=3)
        StockBinModel.objects.create(
            openid=TENANT, bin_name=PICKED_BIN, goods_code="G1", goods_desc="螺丝",
            goods_qty=3, picked_qty=3, bin_property="Normal", t_code="t",
            create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.picked_bin.id,
            sku_id=self.goods.id, batch_id=None,
            quality_state="GOOD", business_state="FREE", qty=3,
        )

        with self.assertRaises(InterfaceError):
            with patch.object(StockListModel, "save",
                              side_effect=InterfaceError("crash on counter")):
                dispatch_document(
                    tenant_id=TENANT, warehouse_id=WH, doc=dn, operator_id="u-1",
                )

        self.assertEqual(
            StockMove.objects.filter(tenant_id=TENANT,
                                     idempotency_key__startswith="dispatch:").count(),
            0, "失败的一笔不得留下流水",
        )

        dispatch_document(tenant_id=TENANT, warehouse_id=WH, doc=dn, operator_id="u-1")

        # 出库后账本行保留但数量为 0（零行不删，这是既定行为 D2）
        self.assertEqual(
            StockBalance.objects.get(tenant_id=TENANT,
                                     bin_id=self.picked_bin.id).qty, 0,
            "发运成功后暂存区数量应清零",
        )
        self.assertEqual(
            StockMove.objects.filter(tenant_id=TENANT,
                                     idempotency_key__startswith="dispatch:").count(),
            1, "重试后应只有一笔流水",
        )

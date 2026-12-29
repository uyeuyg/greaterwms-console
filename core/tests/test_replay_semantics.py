"""重复提交的语义：同一请求重放只生效一次；并明确记录"无 request_id"的已知限制。

三类调用方的键稳定性不同，必须分别验证：
- 移库：调用方给 `idempotency_key`，稳定。
- 发运：键由 (租户, 单据, 明细) 组成，稳定。
- 上架：键原先含"已上架量"（可变）→ 重试会重复执行；
  现在有 `request_id` 时用请求级键，稳定。没有 request_id 时仍是旧行为，
  这里**显式断言该限制**，避免它悄悄变化或被误当成已修复。
"""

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

TENANT = "tenant-replay"
WH = 1


class ReplaySemanticsTest(TestCase):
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
        self.stage = self._bin(STAGE_SORTED_BIN, is_staging=True)
        self.picked = self._bin(PICKED_BIN, is_staging=True)
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            goods_qty=100, onhand_stock=100, can_order_stock=100,
            sorted_stock=0, picked_stock=0,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=100, bin_property="Normal", t_code="t", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.src.id, sku_id=self.goods.id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=100,
        )

    def _bin(self, name, empty_label=False, is_staging=False):
        return BinModel.objects.create(
            bin_name=name, bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", empty_label=empty_label, is_staging=is_staging,
        )

    # ---------- 移库 ----------
    def test_move_replay_keeps_legacy_row_untouched(self):
        kw = dict(tenant_id=TENANT, warehouse_id=WH, goods_code="G1",
                  from_bin="A-01", to_bin="B-01", qty=7, operator_id="u-1",
                  idempotency_key="same-key")
        move_bin_stock(**kw)
        move_bin_stock(**kw)          # 重放

        self.assertEqual(int(StockBinModel.objects.get(bin_name="A-01").goods_qty), 93,
                         "重放不得再扣旧明细")
        self.assertEqual(
            StockBalance.objects.get(tenant_id=TENANT, bin_id=self.src.id).qty, 93
        )
        self.assertEqual(
            StockMove.objects.filter(tenant_id=TENANT).count(), 1, "只应留一笔流水"
        )

    # ---------- 上架：有 request_id ----------
    def _putaway_fixture(self):
        asn = AsnListModel.objects.create(
            asn_code="ASN-P", asn_status=4, creater="t", openid=TENANT,
            supplier="S", bar_code="",
        )
        AsnDetailModel.objects.create(
            asn_code="ASN-P", asn_status=4, goods_code="G1", goods_desc="螺丝",
            goods_qty=10, goods_actual_qty=10, sorted_qty=0, openid=TENANT,
            supplier="S", creater="t",
        )
        StockListModel.objects.filter(goods_code="G1").update(
            sorted_stock=10, onhand_stock=0, can_order_stock=0, goods_qty=0,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name=STAGE_SORTED_BIN, goods_code="G1", goods_desc="螺丝",
            goods_qty=10, bin_property="Normal", t_code="t", create_time=timezone.now(),
        )
        StockBalance.objects.filter(tenant_id=TENANT, bin_id=self.src.id).delete()
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.stage.id,
            sku_id=self.goods.id, batch_id=None,
            quality_state="GOOD", business_state="FREE", qty=10,
        )
        return asn

    def test_putaway_with_request_id_applies_once(self):
        asn = self._putaway_fixture()
        kw = dict(tenant_id=TENANT, warehouse_id=WH, doc=asn,
                  lines=[{"goods_code": "G1", "qty": 4}], bin_obj=self.dst,
                  operator_id="u-1", staff_name="张三", request_id="req-1")
        putaway_lines(**kw)
        putaway_lines(**kw)           # 同一请求重放

        self.assertEqual(StockListModel.objects.get().sorted_stock, 6,
                         "重放不得再次扣减待上架量")
        self.assertEqual(StockMove.objects.filter(tenant_id=TENANT).count(), 1)
        self.assertEqual(
            sum(int(r.goods_qty) for r in StockBinModel.objects.filter(bin_name="B-01")),
            4, "目标库位应只有 4 件",
        )

    # ---------- 上架：无 request_id（已知限制，显式断言） ----------
    def test_putaway_without_request_id_double_applies_known_limitation(self):
        asn = self._putaway_fixture()
        kw = dict(tenant_id=TENANT, warehouse_id=WH, doc=asn,
                  lines=[{"goods_code": "G1", "qty": 4}], bin_obj=self.dst,
                  operator_id="u-1", staff_name="张三")
        putaway_lines(**kw)
        putaway_lines(**kw)

        # 这是未带 request_id 时的真实行为：键含"已上架量"，重试被当成新操作。
        # 显式断言它，一是让限制可见，二是若将来改成稳定键，这条会红、提醒更新文档。
        self.assertEqual(StockListModel.objects.get().sorted_stock, 2,
                         "无 request_id 时会被执行两次（已知限制）")
        self.assertEqual(StockMove.objects.filter(tenant_id=TENANT).count(), 2)

    # ---------- 发运 ----------
    def test_dispatch_replay_applies_once(self):
        dn = DnListModel.objects.create(
            dn_code="DN-P", dn_status=4, creater="t", openid=TENANT,
            customer="C", bar_code="",
        )
        DnDetailModel.objects.create(
            dn_code="DN-P", dn_status=4, goods_code="G1", goods_desc="螺丝",
            goods_qty=3, picked_qty=3, openid=TENANT, customer="C", creater="t",
        )
        PickingListModel.objects.create(
            dn_code="DN-P", goods_code="G1", bin_name="A-01",
            pick_qty=3, picked_qty=3, picking_status=1, t_code="t",
            openid=TENANT, creater="t",
        )
        StockListModel.objects.filter(goods_code="G1").update(
            goods_qty=3, picked_stock=3, onhand_stock=3, can_order_stock=3,
        )
        StockBinModel.objects.filter(bin_name="A-01").update(goods_qty=0, picked_qty=3)
        StockBinModel.objects.create(
            openid=TENANT, bin_name=PICKED_BIN, goods_code="G1", goods_desc="螺丝",
            goods_qty=3, picked_qty=3, bin_property="Normal", t_code="t",
            create_time=timezone.now(),
        )
        StockBalance.objects.filter(tenant_id=TENANT, bin_id=self.src.id).delete()
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.picked.id,
            sku_id=self.goods.id, batch_id=None,
            quality_state="GOOD", business_state="FREE", qty=3,
        )

        dispatch_document(tenant_id=TENANT, warehouse_id=WH, doc=dn, operator_id="u-1")
        stock_after_first = StockListModel.objects.get().picked_stock

        # 既有契约：重复发运必须报错（test_duplicate_dispatch_rejected 断言过），
        # 这里额外验证：报错的同时**不再重复扣减**。
        from domain.errors import PreconditionFailed

        with self.assertRaises(PreconditionFailed) as ctx:
            dispatch_document(tenant_id=TENANT, warehouse_id=WH, doc=dn, operator_id="u-1")
        self.assertIn("已发运", str(ctx.exception), "文案应指导现场，而不是说'没有明细'")

        self.assertEqual(StockListModel.objects.get().picked_stock, stock_after_first,
                         "重放被拒时也不得再扣已拣计数")
        self.assertEqual(StockMove.objects.filter(tenant_id=TENANT).count(), 1,
                         "只应留一笔发运流水")

"""库内移库服务测试：账本转移、桶变化、合并目标行、可移量约束。

重点断言"总在库不变"——移库只是搬家，任何一层凭空多出或少掉都是错。
"""

from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from domain.errors import PreconditionFailed
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance, StockMove
from inventory.services.putaway import bin_state
from stock.models import StockBinModel, StockListModel
from stock.services.bin_move_service import move_bin_stock

TENANT = "tenant-a"
WH = 1


class MoveBinStockTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.src = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        self.dst = BinModel.objects.create(
            bin_name="B-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", empty_label=True,
        )
        self.damage = BinModel.objects.create(
            bin_name="D-01", bin_size="M", bin_property="Damage", creater="t",
            openid=TENANT, bar_code="",
        )
        self.staging = BinModel.objects.create(
            bin_name="__PICKED__", bin_size="", bin_property="Normal", creater="system",
            openid=TENANT, bar_code="", is_staging=True,
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, can_order_stock=10,
        )

    def _seed(self, bin_obj, qty, prop=None, pick_qty=0):
        prop = prop or bin_obj.bin_property
        StockBinModel.objects.create(
            openid=TENANT, bin_name=bin_obj.bin_name, goods_code="G1", goods_desc="螺丝",
            goods_qty=qty, pick_qty=pick_qty, picked_qty=0, bin_size="M",
            bin_property=prop, t_code="tc1", create_time=timezone.now(),
        )
        quality, business = bin_state(prop)
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=bin_obj.id, sku_id=self.goods.id,
            batch_id=None, quality_state=quality.value, business_state=business.value, qty=qty,
        )

    def _move(self, qty=4, to="B-01", frm="A-01", key=None):
        return move_bin_stock(
            tenant_id=TENANT, warehouse_id=WH, goods_code="G1",
            from_bin=frm, to_bin=to, qty=qty, operator_id="u-1",
            idempotency_key=key or f"mv-{frm}-{to}-{qty}-{timezone.now().timestamp()}",
        )

    def _row(self, bin_name):
        return StockBinModel.objects.get(bin_name=bin_name, goods_code="G1")

    def _ledger(self, bin_obj, prop=None):
        quality, business = bin_state(prop or bin_obj.bin_property)
        row = StockBalance.objects.filter(
            tenant_id=TENANT, bin_id=bin_obj.id, sku_id=self.goods.id,
            quality_state=quality.value, business_state=business.value,
        ).first()
        return row.qty if row else 0

    def test_normal_to_normal_moves_without_bucket_change(self):
        self._seed(self.src, 10)
        result = self._move(4)

        self.assertEqual(self._ledger(self.src), 6)
        self.assertEqual(self._ledger(self.dst), 4)
        self.assertEqual(result["bucket_deltas"], {}, "同属性移库不改任何桶计数")
        self.assertEqual(StockListModel.objects.get().can_order_stock, 10, "总可用不变")
        self.assertEqual(StockMove.objects.filter(ref_type="bin_move").count(), 1)

    def test_damage_to_normal_changes_buckets(self):
        self._seed(self.damage, 5, prop="Damage")
        self.stock.can_order_stock = 2
        self.stock.damage_stock = 5
        self.stock.save()

        result = self._move(3, frm="D-01", to="B-01")
        self.assertEqual(result["bucket_deltas"], {"damage_stock": -3, "can_order_stock": 3})

        self.stock.refresh_from_db()
        self.assertEqual((self.stock.damage_stock, self.stock.can_order_stock), (2, 5))
        self.assertEqual(self._ledger(self.damage), 2)
        self.assertEqual(self._ledger(self.dst), 3)

    def test_cannot_move_reserved_quantity(self):
        self._seed(self.src, 10, pick_qty=8)     # 只有 2 件可移
        with self.assertRaises(PreconditionFailed) as ctx:
            self._move(3)
        self.assertIn("可移动量不足", str(ctx.exception))

        self.assertEqual(self._row("A-01").goods_qty, 10, "失败不得改动库位明细")
        self.assertEqual(self._ledger(self.src), 10)

    def test_exact_movable_quantity_allowed(self):
        self._seed(self.src, 10, pick_qty=8)
        self._move(2)                              # 恰好移完可移量（旧实现此处失败）
        self.assertEqual(self._row("A-01").goods_qty, 8)
        self.assertEqual(self._row("A-01").pick_qty, 8)

    def test_merges_into_existing_target_row(self):
        self._seed(self.src, 10)
        self._seed(self.dst, 2)
        self._move(3)

        rows = StockBinModel.objects.filter(bin_name="B-01", goods_code="G1")
        self.assertEqual(rows.count(), 1, "同库位同商品同属性应合并，不应新建行")
        self.assertEqual(rows.first().goods_qty, 5)

    def test_same_bin_rejected(self):
        self._seed(self.src, 10)
        with self.assertRaises(PreconditionFailed):
            self._move(1, frm="A-01", to="A-01")

    def test_staging_target_rejected(self):
        self._seed(self.src, 10)
        with self.assertRaises(PreconditionFailed):
            self._move(1, to="__PICKED__")

    def test_zero_row_kept(self):
        self._seed(self.src, 4)
        self._move(4)
        self.assertEqual(self._row("A-01").goods_qty, 0)
        self.assertTrue(StockBinModel.objects.filter(bin_name="A-01").exists(),
                        "移空后归零保留，不删除行")

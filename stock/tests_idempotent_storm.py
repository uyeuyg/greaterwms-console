"""重试风暴：前端拿同一个 request_id 并发重试，必须只生效一次。

场景很现实：接口超时（网络慢、锁等待），前端按「可重试」提示自动重试 3 次，
加上用户自己也点了几次——同一个请求在几毫秒内被提交多遍。

正确语义只有一种：**恰好一次**。
- 多生效一次 = 多扣一次货，账面少一件（且现场货还在，永远对不上）
- 少生效（全被判定为重复）= 货没动但系统认为动了

这里用 8 个线程同一把幂等键同时下单，断言：
1. 库存只因一次转移而减少；
2. `stock_move` 只有一笔；
3. 所有线程都拿到结果（幂等重放应返回既有流水，而不是抛错给前端）。

只跑 PostgreSQL：SQLite 的库级写锁天然串行，测不出竞态。
"""

import os
import threading
import unittest

from django.db import connection
from django.test import TransactionTestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import NO_BATCH, StockBalance, StockMove
from stock.models import StockBinModel, StockListModel
from stock.services.bin_move_service import move_bin_stock

TENANT = "tenant-storm"
WH = 1
GOODS = "G-STORM"
KEY = "storm-key-1"


def _is_postgres() -> bool:
    try:
        return connection.vendor == "postgresql"
    except Exception:
        return bool(os.environ.get("WMS_PG_DSN", ""))


ON_POSTGRES = _is_postgres()


@unittest.skipUnless(ON_POSTGRES, "需要 PostgreSQL：SQLite 库级锁会掩盖竞态")
class RetryStormTest(TransactionTestCase):
    def setUp(self):
        self.src = BinModel.objects.create(
            openid=TENANT, bin_name="S1", bin_property="Normal", bin_size="M",
            is_delete=False, empty_label=False,
        )
        self.dst = BinModel.objects.create(
            openid=TENANT, bin_name="S2", bin_property="Normal", bin_size="M",
            is_delete=False, empty_label=True,
        )
        self.goods = GoodsModel.objects.create(
            openid=TENANT, goods_code=GOODS, goods_desc="重试测试物料",
            goods_cost=1.0, is_delete=False, creater="t", bar_code="",
        )
        StockListModel.objects.create(
            goods_code=GOODS, goods_desc="重试测试物料", openid=TENANT,
            goods_qty=100, onhand_stock=100, can_order_stock=100,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="S1", goods_code=GOODS, goods_desc="重试测试物料",
            goods_qty=100, pick_qty=0, picked_qty=0, bin_property="Normal",
            bin_size="M", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.src.id,
            sku_id=self.goods.id, batch_id=NO_BATCH,
            quality_state="GOOD", business_state="FREE", qty=100,
        )

    def _storm(self, n=8, qty=7):
        errors: list[str] = []
        barrier = threading.Barrier(n)

        def worker():
            try:
                barrier.wait(timeout=10)
                move_bin_stock(
                    tenant_id=TENANT, warehouse_id=WH, goods_code=GOODS,
                    from_bin="S1", to_bin="S2", qty=qty,
                    operator_id="t", idempotency_key=KEY,
                )
            except Exception as exc:                       # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")
            finally:
                connection.close()

        threads = [threading.Thread(target=worker) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        return errors

    def test_same_key_storm_applies_exactly_once(self):
        errors = self._storm()

        self.assertEqual(errors, [], "幂等重放应返回既有流水，不该把错误抛给前端")

        moves = StockMove.objects.filter(tenant_id=TENANT, idempotency_key=KEY)
        self.assertEqual(moves.count(), 1, "同一幂等键只能留一笔流水")

        src_qty = StockBalance.objects.get(tenant_id=TENANT, bin_id=self.src.id).qty
        dst_qty = StockBalance.objects.get(tenant_id=TENANT, bin_id=self.dst.id).qty
        self.assertEqual(src_qty, 93, "源库位只应被扣一次")
        self.assertEqual(dst_qty, 7, "目标库位只应被加一次")

    def test_total_conserved_under_storm(self):
        self._storm()
        total = (
            StockBalance.objects.get(tenant_id=TENANT, bin_id=self.src.id).qty
            + StockBalance.objects.get(tenant_id=TENANT, bin_id=self.dst.id).qty
        )
        self.assertEqual(total, 100, "移库不改总量，风暴下也必须守恒")

    def test_legacy_row_matches_ledger_after_storm(self):
        self._storm()
        legacy = int(StockBinModel.objects.get(bin_name="S1").goods_qty)
        ledger = StockBalance.objects.get(tenant_id=TENANT, bin_id=self.src.id).qty
        self.assertEqual(legacy, ledger, "旧明细与账本必须一致（都只扣一次）")

    def test_different_keys_apply_separately(self):
        """对照组：不同幂等键必须各自生效，否则去重把正常业务也挡了。"""
        move_bin_stock(tenant_id=TENANT, warehouse_id=WH, goods_code=GOODS,
                       from_bin="S1", to_bin="S2", qty=5, operator_id="t",
                       idempotency_key="storm-key-a")
        move_bin_stock(tenant_id=TENANT, warehouse_id=WH, goods_code=GOODS,
                       from_bin="S1", to_bin="S2", qty=5, operator_id="t",
                       idempotency_key="storm-key-b")
        self.assertEqual(
            StockMove.objects.filter(tenant_id=TENANT).count(), 2,
            "不同键应各留一笔",
        )
        self.assertEqual(
            StockBalance.objects.get(tenant_id=TENANT, bin_id=self.src.id).qty, 90
        )

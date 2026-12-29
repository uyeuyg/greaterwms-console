"""流水余额回填（from_balance_after / to_balance_after）在并发下的可信度。

## 为什么专门验这个
事后复盘时，"那一刻结余是多少"几乎全靠这两个字段。如果并发下它们错乱：
- 会出现两条流水写着同一个结余，但数量不同；
- 或者结余链断裂（上一条说剩 95，下一条说剩 97）；
- 而**账面总数仍然是对的**——因为数量和流水是分开写的。

也就是说，这类错误不会触发任何对账告警，只在"查历史"时把人带沟里。

## 断言
6 个并发各移 1 件（A→B，初始 100/0）：
1. 每条流水自洽：`from_balance_after - qty == to_balance_after`；
2. 结余值互不重复，且恰好是 99..94 与 1..6；
3. 最终账面 = 94 / 6；
4. 结余链与最终值一致（最大值/最小值对得上）。

只跑 PostgreSQL：SQLite 库级锁天然串行，测不出并发交错。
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
from stock.models import StockBinModel
from stock.services.bin_move_service import move_bin_stock

TENANT = "tenant-backfill"
WH = 1
GOODS = "G-BF"
N = 6


def _is_postgres() -> bool:
    try:
        return connection.vendor == "postgresql"
    except Exception:
        return bool(os.environ.get("WMS_PG_DSN", ""))


ON_POSTGRES = _is_postgres()


@unittest.skipUnless(ON_POSTGRES, "需要 PostgreSQL：SQLite 库级锁会掩盖并发交错")
class BalanceBackfillTest(TransactionTestCase):
    def setUp(self):
        self.a = BinModel.objects.create(openid=TENANT, bin_name="A1", bin_property="Normal",
                                         bin_size="M", is_delete=False, empty_label=False)
        self.b = BinModel.objects.create(openid=TENANT, bin_name="B1", bin_property="Normal",
                                         bin_size="M", is_delete=False, empty_label=True)
        self.goods = GoodsModel.objects.create(openid=TENANT, goods_code=GOODS,
                                               goods_desc="回填测试", goods_cost=1.0,
                                               is_delete=False, creater="t", bar_code="")
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A1", goods_code=GOODS, goods_desc="回填测试",
            goods_qty=100, pick_qty=0, picked_qty=0, bin_property="Normal",
            bin_size="M", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.a.id, sku_id=self.goods.id,
            batch_id=NO_BATCH, quality_state="GOOD", business_state="FREE", qty=100,
        )

    def _run_concurrent(self):
        barrier = threading.Barrier(N)
        errors: list[str] = []

        def worker(i):
            try:
                barrier.wait(timeout=10)
                move_bin_stock(tenant_id=TENANT, warehouse_id=WH, goods_code=GOODS,
                               from_bin="A1", to_bin="B1", qty=1, operator_id="t",
                               idempotency_key=f"bf-{i}")
            except Exception as exc:                        # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")
            finally:
                connection.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(N)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        return errors

    def test_backfill_is_self_consistent(self):
        errors = self._run_concurrent()
        self.assertEqual(errors, [], "并发移库不应报错")

        moves = list(StockMove.objects.filter(tenant_id=TENANT).order_by("id"))
        self.assertEqual(len(moves), N)

        for m in moves:
            self.assertIsNotNone(m.from_balance_after)
            self.assertIsNotNone(m.to_balance_after)
            # 移库不改变总量：源结余 + 目标结余必须恒等于 100。
            # （第一版写成 "源 - qty == 目标"，那只有同库位进出才成立，断言本身是错的）
            self.assertEqual(m.from_balance_after + m.to_balance_after, 100,
                             f"流水 {m.pk} 的结余不自洽：{m.from_balance_after} + "
                             f"{m.to_balance_after} != 100")

    def test_backfill_values_are_unique_and_complete(self):
        self._run_concurrent()
        moves = list(StockMove.objects.filter(tenant_id=TENANT))

        froms = sorted(m.from_balance_after for m in moves)
        tos = sorted(m.to_balance_after for m in moves)
        self.assertEqual(froms, list(range(94, 100)),
                         "源库位结余应恰好覆盖 94..99，重复或缺失说明回填错乱")
        self.assertEqual(tos, list(range(1, 7)),
                         "目标库位结余应恰好覆盖 1..6")

    def test_final_balance_matches_max_backfill(self):
        self._run_concurrent()
        src = StockBalance.objects.get(tenant_id=TENANT, bin_id=self.a.id).qty
        dst = StockBalance.objects.get(tenant_id=TENANT, bin_id=self.b.id).qty
        self.assertEqual((src, dst), (94, 6))

        moves = list(StockMove.objects.filter(tenant_id=TENANT))
        self.assertEqual(min(m.from_balance_after for m in moves), src,
                         "最小结余应等于最终源库位余额（最后一条流水）")
        self.assertEqual(max(m.to_balance_after for m in moves), dst,
                         "最大结余应等于最终目标库位余额")

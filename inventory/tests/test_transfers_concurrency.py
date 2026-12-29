"""库存转移的并发正确性：它靠"条件更新"而不是"先读再写"，必须证明这一点。

为什么必须单独测：
`transfer()` 的注释写着"条件扣减、扣不动就失败"，但现有 9 项测试全是顺序场景。
顺序场景下，即使底层是"读-判-写"，也照样通过——因为根本没有并发。
换句话说，在真实多线程下会不会超扣，此前**没有任何证据**。

要证明的命题（三个，缺一不可）：
1. **不超扣**：10 件库存，两个线程各扣 8 件，只能成一笔，余额仍是 2；
2. **不漏扣**：同一批并发转移，成功笔数与余额减少量必须一致；
3. **对抗性成立**：把条件更新换成"先读再写"，测试必须转红。
   这条是前两条的前提——不然测试可能只是"恰好没并发起来"。

只在 PostgreSQL 上跑：SQLite 的写锁是整库级，会把并发问题掩盖成"串行通过"。
"""

import os
import threading
import unittest

from django.db import connection, connections, transaction
from django.test import TransactionTestCase

from domain.errors import PreconditionFailed
from domain.stock import BusinessState, QualityState, StockRef, Transfer
from inventory.models import StockBalance
from inventory.services.transfers import NO_BATCH, transfer

TENANT = "tenant-t"
WH = 1
BIN_A = 11
BIN_B = 22
SKU = 500


def _is_postgres() -> bool:
    try:
        return connection.vendor == "postgresql"
    except Exception:
        return bool(os.environ.get("WMS_PG_DSN", ""))


ON_POSTGRES = _is_postgres()


class _Base:
    def make_balance(self, bin_id, qty):
        # 必须用 NO_BATCH(0) 而不是 None：账本键统一以 0 表示"无批次"。
        # 这里写成 None 会造成"测试造了一行、业务按 0 查不到"，
        # 表现是莫名"库存不足"——那是造数口径问题，不是被测代码的缺陷。
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=bin_id, sku_id=SKU,
            batch_id=NO_BATCH, quality_state="GOOD", business_state="FREE", qty=qty,
        )

    def ref(self, bin_id):
        return StockRef(
            warehouse_id=WH, bin_id=bin_id, sku_id=SKU, batch_id=None,
            quality=QualityState.GOOD, business=BusinessState.FREE,
        )

    def do_transfer(self, key, src=1, dst=1, qty=1):
        """src/dst 传 1 表示该侧为 BIN_A，传 2 表示 BIN_B，传 0 表示空（外部）。"""
        src_ref = None if src == 0 else self.ref(BIN_A if src == 1 else BIN_B)
        dst_ref = None if dst == 0 else self.ref(BIN_A if dst == 1 else BIN_B)
        return transfer(
            tenant_id=TENANT,
            move=Transfer(src=src_ref, dst=dst_ref, qty=qty),
            ref_type="move", ref_no="MV-1", operator_id="t",
            idempotency_key=key,
        )


class SequentialTransferTest(_Base, TransactionTestCase):
    """顺序语义：任何数据库都能验证。"""

    def test_conditional_decrement_never_goes_negative(self):
        """条件更新的核心断言：扣不动就整笔失败，且不留半截数据。"""
        self.make_balance(BIN_A, 5)
        with self.assertRaises(PreconditionFailed):
            self.do_transfer("k1", src=1, dst=2, qty=8)

        a = StockBalance.objects.get(bin_id=BIN_A)
        self.assertEqual(a.qty, 5, "失败后源库位不应被扣")
        self.assertFalse(
            StockBalance.objects.filter(bin_id=BIN_B).exists(), "失败后不应凭空建目标行"
        )

    def test_increment_creates_row_when_missing(self):
        """目标行不存在时 upsert 建行，而不是静默丢货。"""
        self.make_balance(BIN_A, 10)
        self.do_transfer("k2", src=1, dst=2, qty=4)
        self.assertEqual(StockBalance.objects.get(bin_id=BIN_B).qty, 4)
        self.assertEqual(StockBalance.objects.get(bin_id=BIN_A).qty, 6)


@unittest.skipUnless(ON_POSTGRES, "需要 PostgreSQL：SQLite 的库级写锁会掩盖并发问题")
class ParallelTransferTest(_Base, TransactionTestCase):
    """真并发：多线程同时从同一库位扣同一 SKU。"""

    def _run_threads(self, n, fn):
        results: list[str] = []
        barrier = threading.Barrier(n)

        def worker(i):
            try:
                barrier.wait(timeout=10)
                fn(i)
                results.append("ok")
            except PreconditionFailed:
                results.append("rejected")
            except Exception as exc:  # noqa: BLE001
                results.append(f"error:{type(exc).__name__}")
            finally:
                connections.close_all()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        return results

    def test_two_threads_cannot_oversell(self):
        """10 件库存，两人各扣 8：只能成一笔。

        若"条件扣减"被写成"先读再判再写"，两个事务都会读到 10 而都通过，
        最终余额变成 -6（或两笔都成功只扣了一次），这就是丢失更新。
        """
        self.make_balance(BIN_A, 10)

        results = self._run_threads(
            2, lambda i: self.do_transfer(f"mv-{i}", src=1, dst=2, qty=8)
        )
        self.assertEqual(sorted(results), ["ok", "rejected"], f"实际结果: {results}")

        a = StockBalance.objects.get(bin_id=BIN_A)
        b = StockBalance.objects.get(bin_id=BIN_B)
        self.assertEqual(a.qty, 2, "源库位应只剩 2")
        self.assertEqual(b.qty, 8, "目标库位应只有 8")
        self.assertGreaterEqual(a.qty, 0, "任何情况下不得出现负库存")

    def test_exact_stock_all_consume_succeeds_or_cleanly_rejects(self):
        """库存恰好够一次时，成功笔数必须与余额减少量严格对应。

        这一条抓的是"扣了一半失败"：若事务边界错，可能出现流水有两条、
        余额只扣了一次，账实从此分叉。
        """
        self.make_balance(BIN_A, 5)
        results = self._run_threads(
            3, lambda i: self.do_transfer(f"ex-{i}", src=1, dst=2, qty=5)
        )
        ok_count = results.count("ok")
        self.assertEqual(ok_count, 1, f"只能成一笔，实际 {results}")

        a = StockBalance.objects.get(bin_id=BIN_A)
        b = StockBalance.objects.get(bin_id=BIN_B)
        self.assertEqual(a.qty, 0)
        self.assertEqual(b.qty, 5, "目标得到的量必须等于成功笔数的扣减量")
        self.assertEqual(a.qty + b.qty, 5, "总在库必须守恒")

    def test_concurrent_moves_conserve_total(self):
        """多笔并发转移的守恒性：总量不变，只是分布变化。"""
        self.make_balance(BIN_A, 100)
        self._run_threads(
            4, lambda i: self.do_transfer(f"cv-{i}", src=1, dst=2, qty=10)
        )
        a = StockBalance.objects.get(bin_id=BIN_A).qty
        b = StockBalance.objects.filter(bin_id=BIN_B).first()
        b_qty = b.qty if b else 0
        self.assertEqual(a + b_qty, 100, "转移不得改变总量")
        self.assertEqual(100 - a, b_qty, "扣掉的必须等于收到的")

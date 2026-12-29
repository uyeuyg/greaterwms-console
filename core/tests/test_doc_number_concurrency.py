"""单号分配器的并发正确性（只在 PostgreSQL 上有效）。

为什么必须上 PG：SQLite 的库级写锁天然把并发串行化，`select_for_update` 是空实现，
在 SQLite 上"测不重号"等于没测。

判据很硬：N 个线程同时要号，**N 个号必须互不相同**。
如果分配器退化成"读末号 +1"，这里立刻会看到重复号——而重复单号在业务上
意味着两家供应商的明细混进一张单（见 test_doc_code_collision）。
"""

import os
import threading
import unittest

from core.services.doc_number import next_doc_code
from django.db import connection, connections
from django.test import TransactionTestCase

TENANT = "tenant-seq-conc"


def _is_postgres() -> bool:
    try:
        return connection.vendor == "postgresql"
    except Exception:
        return bool(os.environ.get("WMS_PG_DSN", ""))


@unittest.skipUnless(_is_postgres(), "并发正确性只在 PostgreSQL 上有效")
class NextDocCodeConcurrencyTest(TransactionTestCase):
    N = 12

    def test_parallel_allocation_never_duplicates(self):
        codes: list[str] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(self.N)

        def worker():
            try:
                barrier.wait(timeout=20)      # 尽量同时起跑
                codes.append(next_doc_code(TENANT, "ASN"))
            except Exception as exc:          # noqa: BLE001 — 收集起来统一断言
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=worker) for _ in range(self.N)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)

        self.assertEqual(errors, [], f"并发要号出现异常：{errors[:3]}")
        self.assertEqual(len(codes), self.N, "有线程没拿到号（可能卡住或异常被吞）")
        self.assertEqual(len(set(codes)), self.N,
                         f"出现重复单号：{sorted(codes)}")

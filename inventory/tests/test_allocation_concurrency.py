"""并发预占：能证明什么、不能证明什么，写清楚。

- **顺序语义**（任何数据库都能验证）：前一笔提交后，后一笔必须看到减少后的可用量并拒绝。
- **真正并行**（只有 PostgreSQL 能验证）：两个线程同时进入"读-判-写"，必须只有一个成功。

跳过条件按**实际数据库引擎**判断，不只看环境变量。
原因：原实现只读 `WMS_PG_DSN`，导致两种错误——
  - 在 SQLite 上只要设了该变量就会跑，而 SQLite 忽略 `FOR UPDATE`，"通过"是假的；
  - 在 PostgreSQL 上若改用其他方式切库（如独立 settings），变量为空就被跳过，
    等于最关键的安全断言从来没执行过。

另附一条实测结论（2026-12-13，PostgreSQL 14，三组对照）：
  - 原样                     → 通过
  - 仅去掉 `FOR UPDATE`      → **仍通过**
  - 完全去掉 `lock_sku` 调用 → **失败（两笔都成功，超卖复现）**
说明：防超卖是必需的，但**真正起作用的是 `get_or_create` 建锁行 + 外层事务**，
`FOR UPDATE` 本身在这一场景下不是救命的那一环。因此只看"去掉 FOR UPDATE 会红"
并不足以证明锁的意义；必须整段去掉才会暴露。
"""

import os
import threading
import unittest

from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase

from binset.models import ListModel as BinModel
from domain.errors import PreconditionFailed
from inventory.models import StockAllocation, StockBalance, StockLock
from inventory.services.allocation import available_for, lock_sku, reserve

TENANT = "tenant-a"
WH = 1
SKU = 100


def _is_postgres() -> bool:
    """按真实连接的引擎判断，而不是看环境变量。"""
    try:
        return connection.vendor == "postgresql"
    except Exception:  # 连接尚未建立时退化为看变量
        return bool(os.environ.get("WMS_PG_DSN", ""))


PG_DSN = os.environ.get("WMS_PG_DSN", "")
ON_POSTGRES = _is_postgres()


class _Base:
    def make_world(self, qty=10):
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.bin.id, sku_id=SKU,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=qty,
        )

    def reserve_from(self, doc_no, qty, line_no=1):
        return reserve(
            tenant_id=TENANT, doc_type="dn", doc_no=doc_no,
            lines=[{"line_no": line_no, "sku_id": SKU, "qty": qty}],
            warehouse_id=WH,
        )


class SequentialGuaranteeTest(_Base, TestCase):
    """顺序场景：锁行存在与否都会通过；这里固定"锁行被创建"这一事实。"""

    def setUp(self):
        self.make_world(10)

    def test_lock_row_created_on_reserve(self):
        self.reserve_from("DN-1", 3)
        self.assertTrue(
            StockLock.objects.filter(tenant_id=TENANT, sku_id=SKU).exists(),
            "预占必须留下锁行，否则并发时无处加锁",
        )

    def test_second_reserve_sees_reduced_availability(self):
        self.reserve_from("DN-1", 8)
        with self.assertRaises(PreconditionFailed):
            self.reserve_from("DN-2", 5)
        self.assertEqual(available_for(TENANT, SKU), 2)

    def test_lock_available_without_any_balance(self):
        StockBalance.objects.all().delete()
        lock_sku(TENANT, SKU)  # 没有余额也能锁：这正是独立锁表的意义
        self.assertTrue(StockLock.objects.filter(sku_id=SKU).exists())


@unittest.skipUnless(ON_POSTGRES, "需要 PostgreSQL：SQLite 会忽略 SELECT ... FOR UPDATE")
class ParallelOversellTest(_Base, TransactionTestCase):
    """真并发：两线程抢同一 SKU 的 10 件，各要 8 件，只能成一笔。"""

    def test_only_one_reservation_wins(self):
        self.make_world(10)
        results: list[str] = []
        barrier = threading.Barrier(2)

        def worker(doc_no: str):
            try:
                barrier.wait(timeout=5)
                with transaction.atomic():
                    self.reserve_from(doc_no, 8)
                results.append("ok")
            except PreconditionFailed:
                results.append("rejected")
            except Exception as exc:  # noqa: BLE001
                results.append(f"error:{type(exc).__name__}")
            finally:
                connections.close_all()

        threads = [threading.Thread(target=worker, args=(f"DN-{i}",)) for i in (1, 2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(sorted(results), ["ok", "rejected"], f"实际结果: {results}")
        self.assertLessEqual(available_for(TENANT, SKU), 2, "不得超卖")
        self.assertEqual(
            StockAllocation.objects.filter(tenant_id=TENANT).count(), 1,
            "只能留下一笔预占",
        )

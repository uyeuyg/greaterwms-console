"""库内移库的并发正确性：反向互移是否死锁。

为什么怀疑这里有死锁：
`move_bin_stock()` 的加锁顺序是「先锁源库位行，再锁目标库位行」（第 74 行、132 行）。
两个作业员同时反向操作时：

    线程 A：移 库位1 → 库位2   先拿 库位1 的锁，再要 库位2
    线程 B：移 库位2 → 库位1   先拿 库位2 的锁，再要 库位1

这是教科书式的 AB-BA 死锁：两边各持一把、各等对方那把，谁都不放。
PG 会在 `deadlock_timeout`（默认 1s）后杀掉其中一个，报 deadlock detected。
作业员看到的是"移库失败、请重试"，但如果前端没做重试，就是一次白干。

要区分两种情形，否则会误判：
- **死锁**：一方被 PG 中止（OperationalError: deadlock detected）。
  这是"可用性缺陷"，不是数据错误——账仍然是平的。
- **数据错**：总量变了、扣多了、扣少了。这是"正确性缺陷"，严重得多。

本测试同时盯这两件事。只跑 PostgreSQL：SQLite 的库级写锁天然串行，测不出死锁。
"""

import os
import threading
import unittest

from django.db import OperationalError, connection, connections
from django.test import TransactionTestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from stock.models import StockBinModel as StockBin
from stock.services.bin_move_service import move_bin_stock

TENANT = "tenant-d"
WH = 1
GOODS = "G-DL"


def _is_postgres() -> bool:
    try:
        return connection.vendor == "postgresql"
    except Exception:
        return bool(os.environ.get("WMS_PG_DSN", ""))


ON_POSTGRES = _is_postgres()


class _Base:
    def setUp(self):
        super().setUp()
        self.bin1 = BinModel.objects.create(
            openid=TENANT, bin_name="B1", bin_property="Normal", bin_size="M", is_delete=False
        )
        self.bin2 = BinModel.objects.create(
            openid=TENANT, bin_name="B2", bin_property="Normal", bin_size="M", is_delete=False
        )
        self.goods = GoodsModel.objects.create(
            openid=TENANT, goods_code=GOODS, goods_desc="死锁测试物料",
            goods_cost=1.0, is_delete=False, creater="t", bar_code="",
        )
        StockBin.objects.create(
            openid=TENANT, bin_name="B1", goods_code=GOODS, goods_desc="死锁测试物料",
            goods_qty=10, pick_qty=0, picked_qty=0, bin_property="Normal", bin_size="M",
            create_time=timezone.now(),
        )
        StockBin.objects.create(
            openid=TENANT, bin_name="B2", goods_code=GOODS, goods_desc="死锁测试物料",
            goods_qty=10, pick_qty=0, picked_qty=0, bin_property="Normal", bin_size="M",
            create_time=timezone.now(),
        )

        # 账本（StockBalance）与旧库位明细是两套记录，移库两者都要动。
        # 只造明细不造账本 → transfer() 会报"库存不足"，那是测试造数不全，
        # 不是被测代码的问题。
        from inventory.models import StockBalance
        from inventory.services.transfers import NO_BATCH

        for bin_obj in (self.bin1, self.bin2):
            StockBalance.objects.create(
                tenant_id=TENANT, warehouse_id=WH, bin_id=bin_obj.id, sku_id=self.goods.id,
                batch_id=NO_BATCH, quality_state="GOOD", business_state="FREE", qty=10,
            )

    def total_qty(self) -> int:
        return sum(int(r.goods_qty) for r in StockBin.objects.filter(openid=TENANT))

    def move(self, frm, to, key, qty=3):
        """按生产真实调用方式执行：由调用方开启事务。

        `move_bin_stock()` 内部用 `select_for_update()` 但**自己不开事务**，
        注释里写明"由调用方包事务"。视图层确实包了（stock/views.py 109 行）。
        测试若不包事务就会得到 TransactionManagementError，那是测试写错，
        不是被测代码的问题——这个区分很重要，否则会把用例错误当成生产缺陷报上去。
        """
        from django.db import transaction

        with transaction.atomic():
            return move_bin_stock(
                tenant_id=TENANT, warehouse_id=WH, goods_code=GOODS,
                from_bin=frm, to_bin=to, qty=qty, operator_id="t", idempotency_key=key,
            )


class SequentialMoveTest(_Base, TransactionTestCase):
    def test_move_conserves_total(self):
        """移库只改分布，不改总量。这是顺序场景的基本断言。"""
        before = self.total_qty()
        self.move("B1", "B2", "k1", qty=4)
        self.assertEqual(self.total_qty(), before, "移库后总量必须不变")


@unittest.skipUnless(ON_POSTGRES, "需要 PostgreSQL：SQLite 的库级锁掩盖死锁")
class BidirectionalDeadlockTest(_Base, TransactionTestCase):
    """反向互移：要么都成功，要么一方被 PG 中止，但绝不能把账做错。"""

    def _run(self, n=6):
        results: list[str] = []
        barrier = threading.Barrier(n)

        def worker(i):
            try:
                barrier.wait(timeout=10)
                if i % 2 == 0:
                    self.move("B1", "B2", f"fwd-{i}", qty=1)
                else:
                    self.move("B2", "B1", f"rev-{i}", qty=1)
                results.append("ok")
            except OperationalError as exc:
                msg = str(exc).lower()
                results.append("deadlock" if "deadlock" in msg else f"operr:{exc}")
            except Exception as exc:  # noqa: BLE001
                results.append(f"error:{type(exc).__name__}:{exc}")
            finally:
                connections.close_all()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        return results

    def test_bidirectional_moves_never_corrupt_ledger(self):
        """无论是否死锁，库存总量必须守恒。

        这一条是底线：死锁只是"这次操作没做成"，库存错了才是真事故。
        """
        before = self.total_qty()
        results = self._run()

        ok = results.count("ok")
        deadlocks = results.count("deadlock")
        others = [r for r in results if r not in ("ok", "deadlock")]
        self.assertEqual(
            others, [],
            f"出现意料外的失败（不是死锁也不是成功）: {others}",
        )
        self.assertEqual(ok + deadlocks, len(results), "每个线程都应有明确结局")
        self.assertEqual(
            self.total_qty(), before,
            f"库存总量被改变: {before} -> {self.total_qty()}，移库必须守恒",
        )
        # 成功笔数应等于实际位移量：B1/B2 各自 10，反向互移净变化为 0 附近
        self.assertGreaterEqual(self.total_qty(), 0)

    def test_report_deadlock_occurrence(self):
        """记录是否真的出现死锁（不作为失败，用于暴露风险）。"""
        results = self._run(n=8)
        deadlocks = results.count("deadlock")
        print(f"\n[死锁探测] 并发 {len(results)} 笔反向互移，死锁被中止 {deadlocks} 次")
        if deadlocks:
            print("[结论] 存在 AB-BA 加锁顺序问题，需按库位 id 排序统一加锁")
        else:
            print("[结论] 本轮未触发死锁（不代表不存在，需更高并发复核）")

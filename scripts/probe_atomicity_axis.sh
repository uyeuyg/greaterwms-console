#!/bin/sh
# 查清：为什么把扣减改成"先读再写"，并发用例仍然通过？
#
# 假设：`_apply_ordered` 在 `transaction.atomic()` 内执行，
# 两线程的事务在"给同一行做 UPDATE"时已经被行锁串行化了。
# 也就是说——**加锁顺序的修复，顺带把原子性也保住了**：
# 即使 `_decrement` 写成先读再写，第二个事务也必须等第一个提交，
# 重新读到的是已扣减的值，不会出现丢失更新。
#
# 如果这个假设成立，那"断言 3"这个变异就不该再期望转红——
# 不是测试失效，而是**被测对象变了**。需要改成验证"事务隔离是否真的在起作用"。
set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT" || exit 1
PY=${PY:-}
if [ -z "$PY" ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then PY="$ROOT/.venv/bin/python"; else PY=python3; fi
fi

sudo -u postgres env PYTHONPATH="/tmp:$ROOT" WMS_ROOT="$ROOT" HOME=/tmp \
  WMS_PG_DSN="host=/var/run/postgresql dbname=wms_concurrency_probe user=postgres" \
  "$PY" - <<'PY'
import os, sys, threading, time
sys.path.insert(0, os.environ["WMS_ROOT"])
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "pg_settings")
import django
django.setup()
from django.test.utils import setup_test_environment, get_runner
from django.conf import settings

setup_test_environment()
runner = get_runner(settings)()
old = runner.setup_databases()
try:
    from django.db import connections, transaction
    from django.db.models import F
    from inventory.models import StockBalance

    T, WH, BIN, SKU = "probe", 1, 5, 900
    StockBalance.objects.create(tenant_id=T, warehouse_id=WH, bin_id=BIN, sku_id=SKU,
                                batch_id=0, quality_state="GOOD", business_state="FREE", qty=10)
    key = dict(tenant_id=T, warehouse_id=WH, bin_id=BIN, sku_id=SKU,
               batch_id=0, quality_state="GOOD", business_state="FREE")

    # 实验 A：模拟"先读再写"（非原子），但各自在独立事务里，看是否丢失更新
    res, bar = [], threading.Barrier(2)
    def naive(qty):
        try:
            bar.wait(timeout=10)
            with transaction.atomic():
                row = StockBalance.objects.filter(**key).values_list("id", "qty").first()
                time.sleep(0.05)
                if row and int(row[1]) >= qty:
                    StockBalance.objects.filter(pk=row[0]).update(qty=int(row[1]) - qty)
                    res.append("ok")
                else:
                    res.append("rejected")
        except Exception as e:
            res.append(f"{type(e).__name__}")
        finally:
            connections.close_all()

    ts = [threading.Thread(target=naive, args=(8,)) for _ in range(2)]
    for t in ts: t.start()
    for t in ts: t.join(20)
    final = StockBalance.objects.filter(**key).values_list("qty", flat=True).first()
    print("实验A（独立事务内的先读再写）:", res, "最终余额:", final)
    print("  → 若两个都 ok 且余额 2，说明 PG 的可重复读/行锁挡住了丢失更新")

    # 实验 B：显式不加事务（autocommit），模拟最坏情况
    StockBalance.objects.filter(**key).update(qty=10)
    res2, bar2 = [], threading.Barrier(2)
    def naive2(qty):
        try:
            bar2.wait(timeout=10)
            row = StockBalance.objects.filter(**key).values_list("id", "qty").first()
            time.sleep(0.05)
            if row and int(row[1]) >= qty:
                StockBalance.objects.filter(pk=row[0]).update(qty=int(row[1]) - qty)
                res2.append("ok")
            else:
                res2.append("rejected")
        except Exception as e:
            res2.append(f"{type(e).__name__}")
        finally:
            connections.close_all()

    ts = [threading.Thread(target=naive2, args=(8,)) for _ in range(2)]
    for t in ts: t.start()
    for t in ts: t.join(20)
    final2 = StockBalance.objects.filter(**key).values_list("qty", flat=True).first()
    print("实验B（无事务，autocommit）:", res2, "最终余额:", final2)
    print("  → 若两个都 ok 且余额 2，则真的丢失更新了（10-8=2，本应只有一笔）")
finally:
    runner.teardown_databases(old)
PY

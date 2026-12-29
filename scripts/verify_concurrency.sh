#!/bin/sh
# 一键验收：并发安全。四条断言，任一不成立即非零退出。
#
# 为什么需要"去锁必须红""改串行必须红"这两条：
# 并发测试的"通过"有两种来源——
#   (1) 机制真的在保护；(2) 测试压根没并发起来。
# 只有把机制故意破坏、看它是否转红，才能区分这两者。
# 这正是本项目上一轮踩过的坑（去掉 FOR UPDATE 仍通过，被误读成"锁验证过了"）。
set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT" || exit 1
PY=${PY:-}
if [ -z "$PY" ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then PY="$ROOT/.venv/bin/python"; else PY=python3; fi
fi
ALLOC=inventory/services/allocation.py
TRANS=inventory/services/transfers.py
FAIL=0

pg_test() {
  # 注意：多个测试标签必须逐个作为独立参数传给 manage.py，
  # 整串传进去会被当成一个不存在的模块名（会报 errors=1 且只跑 1 个「测试」）。
  sudo -u postgres env PYTHONPATH="/tmp:$ROOT" HOME=/tmp \
    WMS_PG_DSN="host=/var/run/postgresql dbname=wms_concurrency_probe user=postgres" \
    "$PY" manage.py test $1 -v 1 --settings=pg_settings 2>&1
}

echo "=== 断言 1：PG 上全部并发用例执行且通过 ==="
# 直接调 runner，避免"验收只跑两个模块、runner 跑六个"的双份清单分叉。
OUT=$(bash scripts/run_concurrency_pg.sh 2>&1)
PG_RC=$?
echo "$OUT" | sed -n '/^Ran \|^OK\|FAILED/p'
if echo "$OUT" | grep -q "skipped.*FOR UPDATE"; then
  echo "[FAIL] 并发用例被跳过，等于没验证"; FAIL=1
elif [ "$PG_RC" -ne 0 ]; then
  echo "[FAIL] 并发用例未通过（runner 退出码 $PG_RC）"; FAIL=1
elif echo "$OUT" | grep -q "^OK"; then
  echo "[PASS] 并发用例已执行并通过"
else
  echo "[FAIL] 并发用例输出里看不到 OK"; FAIL=1
fi

echo ""
echo "=== 断言 2：预占去掉整段锁 → 必须红 ==="
cp "$ALLOC" /tmp/alloc.bak
sed -i 's/^            lock_sku(tenant_id, sku_id)$/            pass  # mutated/' "$ALLOC"
OUT2=$(pg_test inventory.tests.test_allocation_concurrency.ParallelOversellTest)
cp /tmp/alloc.bak "$ALLOC"
echo "$OUT2" | grep -q "FAILED" \
  && echo "[PASS] 去锁后复现超卖，测试确实在验证锁" \
  || { echo "[FAIL] 去锁后仍通过，测试没有验证到锁"; FAIL=1; }

echo ""
echo "=== 断言 3：破坏「排序 + 原子扣减」→ 必须红 ==="
# 说明：只把 _decrement 改成先读再写**不足以**转红。
# 双边转移走 _apply_ordered，它先 SELECT 出行 id 再在同一事务里 UPDATE，
# 两个线程在 UPDATE 同一行时已被行锁串行化，后到的重新读到的是扣减后的值。
# 也就是说"按 id 排序"这个修复顺带把原子性也保住了。
# 所以要同时破坏两处：不排序 + 非原子扣减。这才是真正的防线。
cp "$TRANS" /tmp/trans.bak
python3 - "$TRANS" <<'PY' || { echo "[ABORT] 变异失败"; cp /tmp/trans.bak "$TRANS"; FAIL=1; }
import sys
p = sys.argv[1]
s = open(p, encoding='utf-8').read()
old1 = '''    updated = (
        StockBalance.objects.filter(**key)
        .filter(qty__gte=qty)
        .update(qty=F("qty") - qty, version=F("version") + 1, updated_at=timezone.now())
    )
    if updated != 1:'''
new1 = '''    import time as _t
    row = StockBalance.objects.filter(**key).values_list("id", "qty").first()
    _t.sleep(0.02)
    if row is None or int(row[1]) < qty:
        updated = 0
    else:
        StockBalance.objects.filter(pk=row[0]).update(
            qty=int(row[1]) - qty, version=F("version") + 1, updated_at=timezone.now()
        )
        updated = 1
    if updated != 1:'''
old2 = '''    steps.sort(key=lambda item: (item[0], 0 if item[1] == "src" else 1))'''
new2 = '''    steps = [(0, "src", move.src), (1, "dst", move.dst)]'''
if old1 not in s or old2 not in s:
    print("MISS"); raise SystemExit(2)
s = s.replace(old1, new1).replace(old2, new2)
open(p, "w", encoding='utf-8').write(s)
print("MUTATED")
PY

# 语法自检：变异后必须能编译，否则"失败"是假信号
if ! "$PY" -m py_compile "$TRANS" 2>/dev/null; then
  echo "[ABORT] 变异后语法错误，测试无法执行，本次结论无效"
  cp /tmp/trans.bak "$TRANS"; FAIL=1
else
  OUT3=$(pg_test inventory.tests.test_transfers_concurrency.ParallelTransferTest)
  cp /tmp/trans.bak "$TRANS"
  echo "$OUT3" | grep -q "FAILED" \
    && echo "[PASS] 破坏排序+原子性后复现丢失更新，测试确实在验证防线" \
    || { echo "[FAIL] 破坏后仍通过，测试没有验证到防线"; FAIL=1; }
fi

echo ""
echo "=== 断言 4：SQLite 默认流程下并发用例跳过 ==="
OUT4=$("$PY" manage.py test inventory.tests.test_allocation_concurrency -v 2 2>&1)
echo "$OUT4" | grep -q "ParallelOversellTest.*skipped" \
  && echo "[PASS] SQLite 下已跳过，不产生假证据" \
  || { echo "[FAIL] SQLite 下竟执行了并发用例，结论不可信"; FAIL=1; }

echo ""
echo "=== 断言 5：移库反向互移死锁数必须为 0 ==="
OUT5=$(pg_test stock.tests_bin_move_concurrency.BidirectionalDeadlockTest.test_report_deadlock_occurrence)
echo "$OUT5" | sed -n '/死锁探测|结论/p'
DL=$(echo "$OUT5" | sed -n 's/.*死锁被中止 \([0-9]*\) 次.*/\1/p' | head -1)
if [ -z "$DL" ]; then
  echo "[FAIL] 未取到死锁计数，断言无法判定"; FAIL=1
elif [ "$DL" -eq 0 ]; then
  echo "[PASS] 死锁 0 次"
else
  echo "[FAIL] 死锁 $DL 次，加锁顺序回退了"; FAIL=1
fi

echo ""
echo "=== 源码还原确认 ==="
grep -c "mutated" "$ALLOC" || true
grep -c "values_list(\"id\", \"qty\").first()" "$TRANS" || true

echo ""
[ "$FAIL" -eq 0 ] && echo "CONCURRENCY_VERIFIED=ALL PASS" || echo "CONCURRENCY_VERIFIED=FAILED"
exit "$FAIL"

#!/bin/sh
# 断言 3（修正版）：验证「双边转移的原子性」这条防线真的在起作用。
#
# 为什么原来的变异失效了：
# 变异只把 `_decrement` 改成"先读再写"，而双边转移走的是 `_apply_ordered`——
# 它先 SELECT 出行 id、再在同一个事务里 UPDATE。两个线程在 UPDATE 同一行时
# 已经被行锁串行化，后到的那个重新读到的就是扣减后的值，
# 所以"先读再写"也不会丢更新。
# 换句话说：**按 id 排序的修复顺带把原子性也保住了**，
# 原变异已经无法制造丢失更新，不是测试失效，而是期望过期了。
#
# 现在改成同时破坏两件事：去掉排序（恢复成先源后目标的随机顺序）
# 且扣减改成非原子。此时并发写入必然丢失更新，用例应当转红。
set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT" || exit 1
PY=${PY:-}
if [ -z "$PY" ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then PY="$ROOT/.venv/bin/python"; else PY=python3; fi
fi
F=inventory/services/transfers.py
BAK=/tmp/trans_mut.bak
cp "$F" "$BAK"

python3 - "$F" <<'PY' || { echo "[ABORT] 变异失败"; cp /tmp/trans_mut.bak "$F"; exit 2; }
import sys
p = sys.argv[1]
s = open(p, encoding='utf-8').read()

# 1) 扣减改成非原子
old1 = """    updated = (
        StockBalance.objects.filter(**key)
        .filter(qty__gte=qty)
        .update(qty=F("qty") - qty, version=F("version") + 1, updated_at=timezone.now())
    )
    if updated != 1:"""
new1 = """    # MUTATION: 非原子扣减
    import time as _t
    row = StockBalance.objects.filter(**key).values_list("id", "qty").first()
    _t.sleep(0.02)
    if row is None or int(row[1]) < qty:
        updated = 0
    else:
        StockBalance.objects.filter(pk=row[0]).update(
            qty=int(row[1]) - qty, version=F("version") + 1, updated_at=timezone.now()
        )
        updated = 1
    if updated != 1:"""
if old1 not in s:
    print("MISS1"); raise SystemExit(2)
s = s.replace(old1, new1)

# 2) 让 _apply_ordered 退化为「先源后目标」的固定顺序（不按 id 排序）。
#    注意不能删掉调用语句——删掉会留下悬空缩进块，直接语法错误，
#    测试根本没跑起来，那种"失败"是假信号（本轮已踩过一次）。
old2 = """    steps.sort(key=lambda item: (item[0], 0 if item[1] == "src" else 1))"""
new2 = """    # MUTATION: 不排序，固定先源后目标（并发反向时顺序不一致）
    steps = [(0, "src", move.src), (1, "dst", move.dst)]"""
if old2 not in s:
    print("MISS2"); raise SystemExit(2)
s = s.replace(old2, new2)
open(p, "w", encoding='utf-8').write(s)
print("MUTATED")
PY

if ! grep -q "MUTATION: 非原子扣减" "$F"; then
  echo "[ABORT] 变异未落地"; cp "$BAK" "$F"; exit 2
fi

# 语法自检：变异后代码必须能被编译。
# 这一步很关键——本轮踩过：删掉调用语句留下悬空缩进，直接 IndentationError，
# 测试根本没执行，那种"失败"是假信号。
if ! "$PY" -m py_compile "$F" 2>/dev/null; then
  echo "[ABORT] 变异后文件语法错误，测试无法执行，本次结论无效"
  cp "$BAK" "$F"; exit 2
fi
echo "[OK] 变异已落地且语法正确"

echo "--- 期望：并发用例转红 ---"
OUT=$(sudo -u postgres env PYTHONPATH="/tmp:$ROOT" HOME=/tmp \
  WMS_PG_DSN="host=/var/run/postgresql dbname=wms_concurrency_probe user=postgres" \
  "$PY" manage.py test \
  inventory.tests.test_transfers_concurrency.ParallelTransferTest -v 1 --settings=pg_settings 2>&1)
echo "$OUT" | grep -E "^(OK|FAILED)|Ran |AssertionError|实际结果|总量"

cp "$BAK" "$F"
grep -q "MUTATION" "$F" && echo "[WARN] 未还原" || echo "[OK] 已还原"

echo "$OUT" | grep -q "FAILED" && exit 0 || exit 1

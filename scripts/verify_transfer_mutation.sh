#!/bin/sh
# 变异检验：把「条件扣减」改成「先读再写」，并发测试必须转红。
#
# 这是本轮最关键的一步。转移服务的正确性完全依赖一个设计假设：
#   出方用 `filter(qty__gte=n).update(qty=F(qty)-n)` 原子扣减。
# 如果把它换成教科书式的"读出来、判断够不够、再写回去"，
# 在并发下就会出现丢失更新（两个事务都读到 10，都写 8，结果只扣了一次）。
#
# 若换成这种写法测试仍然通过，说明我们的并发用例**没有真的并发起来**，
# 那么之前所有的"通过"都不可信。所以这条必须先红。
set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT" || exit 1
PY=${PY:-}
if [ -z "$PY" ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then PY="$ROOT/.venv/bin/python"; else PY=python3; fi
fi
F=inventory/services/transfers.py
BAK=/tmp/transfers.py.bak
cp "$F" "$BAK"

python3 - "$F" <<'PY'
import sys, re
p = sys.argv[1]
s = open(p, encoding='utf-8').read()

old = '''def _decrement(tenant_id: str, ref: StockRef, qty: int) -> None:
    key = _key(tenant_id, ref)
    updated = (
        StockBalance.objects.filter(**key)
        .filter(qty__gte=qty)
        .update(qty=F("qty") - qty, version=F("version") + 1, updated_at=timezone.now())
    )
    if updated != 1:'''

new = '''def _decrement(tenant_id: str, ref: StockRef, qty: int) -> None:
    key = _key(tenant_id, ref)
    # MUTATION: 先读再写（非原子），用于验证并发测试是否真的能抓到丢失更新
    import time as _t
    row = StockBalance.objects.filter(**key).values_list("id", "qty").first()
    _t.sleep(0.05)
    if row is None or int(row[1]) < qty:
        updated = 0
    else:
        StockBalance.objects.filter(pk=row[0]).update(
            qty=int(row[1]) - qty, version=F("version") + 1, updated_at=timezone.now()
        )
        updated = 1
    if updated != 1:'''

assert old in s, "未找到目标函数，脚本需更新"
open(p, "w", encoding='utf-8').write(s.replace(old, new))
print("MUTATED")
PY

echo "--- 期望：并发用例失败 ---"
sudo -u postgres env PYTHONPATH="/tmp:$ROOT" HOME=/tmp \
  WMS_PG_DSN="host=/var/run/postgresql dbname=wms_concurrency_probe user=postgres" \
  "$PY" manage.py test \
  inventory.tests.test_transfers_concurrency.ParallelTransferTest -v 1 --settings=pg_settings 2>&1 \
  | grep -E "^(OK|FAILED)|Ran |AssertionError|实际结果" | head -8

echo "--- 还原 ---"
cp "$BAK" "$F"
grep -c "MUTATION" "$F" || echo "0 (已清除)"
echo "RESTORED"

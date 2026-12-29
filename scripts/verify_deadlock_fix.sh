#!/bin/sh
# 变异检验（修正版）：把"统一加锁顺序"改回"先源后目标"，死锁必须重新出现。
#
# 上一版失败的原因值得记下来：Python 断言没匹配到文本，脚本 `exit` 于断言，
# 而 shell 里的 `set -u` 不会因之终止，于是**代码根本没被改**，
# 测试却照常跑出"0 次死锁"。这等于做了一次无效的反向验证——
# 结论看起来完美，实际什么都没验。
#
# 本版加两道保险：
#   1) 改完后 grep 确认 MUTATION 标记真的出现，否则中止；
#   2) 还原后再 grep 确认标记消失。
set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT" || exit 1
PY=${PY:-}
if [ -z "$PY" ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then PY="$ROOT/.venv/bin/python"; else PY=python3; fi
fi
F=stock/services/bin_move_service.py
BAK=/tmp/binmove.bak
cp "$F" "$BAK"

python3 - "$F" <<'PY' || { echo "[ABORT] 变异失败，未匹配到目标代码"; exit 2; }
import sys
p = sys.argv[1]
s = open(p, encoding='utf-8').read()

old = '''    locked_rows = list(
        StockBin.objects.select_for_update()
        .filter(openid=tenant_id, goods_code=str(goods_code))
        .filter(Q(bin_name=str(from_bin)) | Q(bin_name=str(to_bin)))
        .order_by("bin_name", "id")
    )'''
new = '''    locked_rows = src_rows = list(  # MUTATION: 退回只锁源库位
        StockBin.objects.select_for_update()
        .filter(openid=tenant_id, bin_name=str(from_bin), goods_code=str(goods_code))
        .order_by("id")
    )'''
if old not in s:
    print("MISS: 未找到排序加锁段")
    raise SystemExit(2)
s = s.replace(old, new)

old2 = '''    src_rows = [r for r in locked_rows if r.bin_name == str(from_bin)]'''
if old2 not in s:
    print("MISS: 未找到 src_rows 赋值")
    raise SystemExit(2)
s = s.replace(old2, '''    # src_rows 已在上方赋值（MUTATION）''')

old3 = '''    dst_row = next(
        (
            r
            for r in locked_rows
            if r.bin_name == str(to_bin) and r.bin_property == dst_property
        ),
        None,
    )'''
new3 = '''    dst_row = StockBin.objects.select_for_update().filter(  # MUTATION: 二次独立加锁
        openid=tenant_id, bin_name=str(to_bin), goods_code=str(goods_code),
        bin_property=dst_property,
    ).order_by("id").first()'''
if old3 not in s:
    print("MISS: 未找到 dst_row 段")
    raise SystemExit(2)
s = s.replace(old3, new3)
open(p, "w", encoding='utf-8').write(s)
print("MUTATED OK")
PY

# 保险 1：确认改动真的落地
if ! grep -q "MUTATION" "$F"; then
  echo "[ABORT] 未检测到 MUTATION 标记，变异未生效，本次结论无效"
  cp "$BAK" "$F"
  exit 2
fi
echo "[OK] 变异已落地"

echo "--- 期望：死锁重新出现（次数应 > 0）---"
sudo -u postgres env PYTHONPATH="/tmp:$ROOT" HOME=/tmp \
  WMS_PG_DSN="host=/var/run/postgresql dbname=wms_concurrency_probe user=postgres" \
  "$PY" manage.py test \
  stock.tests_bin_move_concurrency.BidirectionalDeadlockTest.test_report_deadlock_occurrence \
  -v 1 --settings=pg_settings 2>&1 | grep -E "死锁探测|结论|^OK|FAILED"

echo "--- 还原 ---"
cp "$BAK" "$F"
# 保险 2：确认标记已清除
if grep -q "MUTATION" "$F"; then
  echo "[WARN] 还原后仍存在 MUTATION 标记，请人工检查"
else
  echo "[OK] 已完全还原"
fi

#!/bin/sh
# 回滚演练：用"切换前的备份"真的恢复一次，验证恢复后业务能继续跑。
#
# 为什么必须演练：
# runbook 写着"切换后 24 小时内可回滚"，但**回滚从未被执行过**。
# 备份能恢复（verify_backup_restore.sh 已证）不等于"恢复后系统可用"——
# 恢复出来的库可能少迁移、少数据、或旧表与账本不一致，业务一动就崩。
#
# 判定三件事：
#   1) 恢复库上六层对账零差异；
#   2) 恢复库上能做一次移库，且之后仍零差异（数据自洽）；
#   3) 反面：未恢复（被人为破坏）的库必须校验失败，且失败原因是"有差异"（退出码 2/3），
#      不能是"连接不上/缺表"（那会给出假通过 —— 第一版就栽在这里）。
set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT" || exit 1
PY=${PY:-}
if [ -z "$PY" ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then PY="$ROOT/.venv/bin/python"; else PY=python3; fi
fi
SRC=wms_rollback_src
DST=wms_rollback_dst
FAIL=0
say() { echo "  $1"; }

run_py() {                     # $1=库名 $2=动作；返回脚本退出码
    sudo -u postgres env PYTHONPATH="$ROOT" HOME=/tmp WMS_DRILL_DB="$1" \
        "$PY" "$ROOT/scripts/rollback_drill.py" "$2"
}

for db in "$SRC" "$DST"; do
    sudo -u postgres dropdb --if-exists "$db" >/dev/null 2>&1
    sudo -u postgres createdb "$db" || { echo "ROLLBACK_FAILED"; exit 1; }
done

say "准备源库（迁移 + 一致夹具）"
run_py "$SRC" migrate >/dev/null || { say "迁移失败"; echo "ROLLBACK_FAILED"; exit 1; }
run_py "$SRC" seed >/tmp/rollback_seed.log 2>&1 || { say "种子失败"; echo "ROLLBACK_FAILED"; exit 1; }
sed 's/^/    /' /tmp/rollback_seed.log

# 备份（模拟切换前 5 分钟做的备份）
DUMP="/tmp/wms_rollback_$$.dump"
: > "$DUMP" && chmod 666 "$DUMP"
sudo -u postgres pg_dump -Fc -f "$DUMP" "$SRC" || { echo "DUMP_FAILED"; exit 1; }
say "已备份 $(du -h "$DUMP" | cut -f1)"

# 模拟切换后发生的漂移
run_py "$SRC" damage >/tmp/rollback_damage.log 2>&1
sed 's/^/    /' /tmp/rollback_damage.log

# 回滚：恢复备份到新库
sudo -u postgres pg_restore -d "$DST" --no-owner --no-privileges "$DUMP" >/tmp/rollback_restore.log 2>&1
if grep -qi "error" /tmp/rollback_restore.log; then
    say "恢复报错："; grep -i error /tmp/rollback_restore.log | head -3
    echo "ROLLBACK_FAILED"; exit 1
fi
say "已恢复到 $DST"

# 1+2) 恢复库必须自洽且可继续作业
# 不能写成 `if run_py ... | sed`：管道后判断的是 sed 的退出码，会把失败吞掉
run_py "$DST" verify >/tmp/rollback_verify_dst.log 2>&1
DST_RC=$?
sed 's/^/    /' /tmp/rollback_verify_dst.log
if [ "$DST_RC" -eq 0 ]; then
    say "[PASS] 恢复后六层零差异，且一次移库后仍零差异"
else
    say "[FAIL] 恢复后业务不可用（见上面输出）"
    FAIL=1
fi

# 3) 反面：被破坏的源库必须因"有差异"而不通过（退出码 2/3），不能是脚本错误(4)
run_py "$SRC" verify >/dev/null 2>&1
NEG_RC=$?
if [ "$NEG_RC" -eq 2 ] || [ "$NEG_RC" -eq 3 ]; then
    say "[PASS] 被破坏的库校验因'有差异'而不通过（退出码 $NEG_RC）"
elif [ "$NEG_RC" -eq 0 ]; then
    say "[FAIL] 被破坏的库校验竟然通过 —— 校验无效"
    FAIL=1
else
    say "[FAIL] 被破坏的库是脚本级错误（退出码 $NEG_RC），不能当作'预期失败'"
    FAIL=1
fi

for db in "$SRC" "$DST"; do
    sudo -u postgres dropdb --if-exists "$db" >/dev/null 2>&1
done
rm -f "$DUMP"

if [ "$FAIL" -eq 0 ]; then echo "ROLLBACK_OK"; else echo "ROLLBACK_FAILED"; exit 1; fi

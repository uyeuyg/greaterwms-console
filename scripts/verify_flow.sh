#!/bin/sh
# 端到端流程演练：按上线清单 A→B 段顺序真跑，检查"串起来会不会断"。
#
# 单项都能跑通不等于流程能跑通。常见断点：
#   - 前一条的落库是后一条的前提，顺序反了给出误导结论；
#   - 某条在"还没数据"时崩掉，而不是给出可读提示；
#   - 预检通过但对账有差异（口径不一致）。
#
# 顺序（与 runbook 一致）：
#   1) 建表 + 干净数据
#   2) preflight --strict          期望通过
#   3) reconcile_inventory --record 期望零差异并留档
#   4) 造 3 天零差异快照 -> shadow_report / shadow_verdict 期望"可切换"
#   5) inventory_check              期望零差异
#   6) 反向：制造漂移 -> 判据必须 NOT_READY，体检必须指出"单头计数"
#   7) 顺序反了：清空快照后直接跑判据 -> 给可读原因（而非崩溃）
#
# 实现注意：所有命令都写日志文件后判断，**不用 `| sed` 或 `$(...)` 取退出码**——
# 管道后判断的是 sed 的状态，会把失败吞掉（这类假通过已经踩过两次）。
set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT" || exit 1
DB=wms_flow_probe
PY=${PY:-}
if [ -z "$PY" ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then PY="$ROOT/.venv/bin/python"; else PY=python3; fi
fi
LOG=/tmp/flow_step.log
FAIL=0
RC=0

say() { echo "  $1"; }

drill() {                       # 调演练脚本：$1=动作，其余透传
    action="$1"; shift
    sudo -u postgres env PYTHONPATH="$ROOT:$ROOT/scripts" HOME=/tmp \
        WMS_DRILL_DB="$DB" "$PY" "$ROOT/scripts/flow_drill.py" "$action" "$@" \
        >"$LOG" 2>&1
    RC=$?
    sed 's/^/    /' "$LOG"
    return 0
}

manage() {                      # 调管理命令：必须指定演练 settings，否则会连默认 SQLite
    sudo -u postgres env PYTHONPATH="$ROOT:$ROOT/scripts" HOME=/tmp \
        WMS_DRILL_DB="$DB" DJANGO_SETTINGS_MODULE=drill_settings \
        "$PY" manage.py "$@" >"$LOG" 2>&1
    RC=$?
    sed 's/^/    /' "$LOG"
    return 0
}

expect_ok() {   # 正向下一个调用的退出码必须是 0
    if [ "$RC" -ne 0 ]; then
        say "[FAIL] $1（退出码 $RC，预期 0）"
        FAIL=1
    fi
}

expect_fail() { # 负向断言：退出码必须非 0
    if [ "$RC" -eq 0 ]; then
        say "[FAIL] $1（退出码 0，预期非零）"
        FAIL=1
    fi
}

has() { grep -q "$1" "$LOG"; }

sudo -u postgres dropdb --if-exists "$DB" >/dev/null 2>&1
sudo -u postgres createdb "$DB" || { echo "FLOW_FAILED"; exit 1; }

say "1) 建表 + 干净数据"
drill migrate
if [ "$RC" -ne 0 ]; then say "[FAIL] 建表失败"; echo "FLOW_FAILED"; exit 1; fi
drill seed
if [ "$RC" -ne 0 ]; then say "[FAIL] 种子失败"; echo "FLOW_FAILED"; exit 1; fi

say "2) 严格预检（A1/A2）"
manage preflight --tenant flow --strict
if [ "$RC" -eq 0 ]; then say "[PASS] 严格预检通过"; else say "[FAIL] 干净数据下严格预检不通过"; FAIL=1; fi

say "2a) 单号唯一性（A8）"
manage doc_code_dupes --tenant flow --fail-on-dupes
if [ "$RC" -eq 0 ] && has "无重复单号"; then
    say "[PASS] 单号无重复（同号会让两家供应商的明细混在一张单里）"
else
    say "[FAIL] 存在重复单号：明细已混单，需先清理"; FAIL=1
fi

say "2b) 旧表写入探针（C3 半自动）"
# 正向在这里只做诊断、不断言：
#   `drill seed` 直接写库存行与余额、不落 StockMove（日志里"流水 0 笔"），
#   所以"业务活动期应可归因于双写"这个前提在演练环境里并不成立。
#   CLEAN / LOW / HIGH 三种结论由单元测试覆盖（core.tests.test_legacy_write_probe）。
manage legacy_write_probe --tenant flow --minutes 30
expect_ok "旧表写入探针可运行"
say "    （诊断输出，不作断言：演练种子不落流水，前提不成立）"

# 反向必须断言：只有旧表被写时，探针要判 HIGH 并非零退出。
drill touch_legacy_only
expect_ok "只改旧表（为探针制造反证）"
manage legacy_write_probe --tenant ghost --minutes 30 --fail-on-suspect
expect_fail "只改旧表会被判为可疑（反证成功）"
if [ "$RC" -ne 0 ]; then
    say "[PASS] 反证有效：只改旧表会被判为高置信可疑"
else
    say "[FAIL] 反证失效：只改旧表却没被检出"; FAIL=1
fi

say "3) 对账留档（B1）"
manage reconcile_inventory --tenant flow --record
expect_ok "对账并留档"
if [ "$RC" -eq 0 ] && has "差异 0 条"; then
    say "[PASS] 对账零差异并留档"
else
    say "[FAIL] 对账未零差异或未留档"; FAIL=1
fi

say "4) 造 3 天零差异快照，再看趋势与判据（B2/B3）"
drill snapshots 3
expect_ok "回填三天快照"
manage shadow_report --tenant flow --days 3
expect_ok "shadow_report 可运行"
if has "READY_FOR_CUTOVER"; then say "[PASS] shadow_report 判定可切换"; else say "[FAIL] 趋势未达可切换"; FAIL=1; fi

manage shadow_verdict --tenant flow
expect_ok "干净数据下判定可切换"
if has "GO_FOR_CUTOVER"; then say "[PASS] shadow_verdict 判定可切换"; else say "[FAIL] 综合判据未通过"; FAIL=1; fi

manage inventory_check --tenant flow
if [ "$RC" -eq 0 ]; then say "[PASS] 体检零差异"; else say "[FAIL] 体检有差异"; FAIL=1; fi
# B5：旧结构健康度必须干净（只看入口能跑不够，要断言结论）
if has "多行库位 0 组" && has "标记空但有货 0" && has "负数量 0 行"; then
    say "[PASS] 旧结构健康度干净（多行/标注不符/负数 均为 0）"
else
    say "[FAIL] 旧结构健康度不干净"; FAIL=1
fi

say "5) 反向：制造漂移后必须 NOT_READY，且指出差在单头计数（B4）"
drill drift
expect_ok "制造一处漂移"
manage shadow_verdict --tenant flow
expect_fail "有漂移时必须拒绝切换"
if has "NOT_READY_FOR_CUTOVER"; then say "[PASS] 漂移后判据正确拒绝"; else say "[FAIL] 漂移后仍报可切换"; FAIL=1; fi

manage inventory_check --tenant flow
expect_fail "体检应报出差异（非零退出）"
if has "单头计数=1"; then say "[PASS] 体检指出差异在单头计数层"; else say "[FAIL] 体检未指出差异所在层"; FAIL=1; fi

say "5a) 差异基线比对（B6 半自动）"
# 先留一条含差异的快照，再与窗口内最早的快照比：
# 基线是 0 差异，所以这次必须报出"新增 1 条"，且 --fail-on-new 非零退出。
manage reconcile_inventory --tenant flow --record
expect_ok "留一条含差异的快照"
manage diff_delta --tenant flow --fail-on-new
expect_fail "--fail-on-new 必须非零退出"
if [ "$RC" -ne 0 ]; then
    say "[PASS] 新增差异被识别（不是笼统报'有差异'）"
else
    say "[FAIL] 新增差异没有被识别出来"; FAIL=1
fi

say "5b) 审计与流水一致性（B7）"
manage trace_audit --tenant flow
expect_ok "审计视图可运行"
if has "TRACE_CONSISTENT"; then say "[PASS] 追责链闭合（无孤立流水/无缺失流水）"; else say "[FAIL] 审计与流水存在缺口"; FAIL=1; fi

say "5c) 运维留痕（C5）"
manage ops_log --tenant flow --action cutover --operator 验收 --note "演练：切换留痕"
expect_ok "记录切换留痕"
manage ops_log --tenant flow --list
expect_ok "留痕可列出"
if has "cutover" && has "验收"; then
    say "[PASS] 切换动作能留痕并查得到（操作人+说明）"
else
    say "[FAIL] 运维留痕没生效或查不到"; FAIL=1
fi

say "5d) 回滚信号（D1 半自动）"
# 此时数据是"有差异 + 旧表被单独写"的状态，结论必须非绿；
# 只断言"不是继续观察"，不断言具体是回滚还是暂停（组合会随场景变化）。
manage risk_signals --tenant flow
expect_ok "风险信号可运行"
if has "暂停并处理" || has "建议回滚"; then
    say "[PASS] 异常状态下不会给绿灯"
else
    say "[FAIL] 异常状态下仍报继续观察"; FAIL=1
fi

say "6) 顺序反了：清空快照后直接跑判据，必须给可读提示而不是崩溃"
sudo -u postgres psql -d "$DB" -q -c "DELETE FROM inventory_reconcile_run" >/dev/null
manage shadow_verdict --tenant flow
expect_fail "最终仍应拒绝切换"
if [ "$RC" -eq 1 ] && has "没有任何对账快照"; then
    say "[PASS] 缺快照时给可读原因并拒绝（退出码 1，不是崩溃）"
else
    say "[FAIL] 缺快照场景表现异常（退出码 $RC）"; FAIL=1
fi

sudo -u postgres dropdb --if-exists "$DB" >/dev/null 2>&1
if [ "$FAIL" -eq 0 ]; then echo "FLOW_OK"; else echo "FLOW_FAILED"; exit 1; fi

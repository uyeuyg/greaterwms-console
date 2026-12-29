#!/bin/sh
# 一键跑完全部验收（顺序执行，任一失败即非零退出）。
#
# 为什么需要它：验收脚本已有 8 个，分散在不同时刻写成；
# 单跑某一个都绿，不代表整套在当前提交上是绿的——
# 我在改动移库/批次约束之后，就需要一次性确认既有验收没有被弄坏。
#
# 分层：
#   1) 测试闸          run-tests.sh（文档一致性 / 领域 / 静态 / 迁移漂移 / Django）
#   2) 迁移正反向      verify_migration.sh（PG，0006/0007/0008 + 往返）
#   3) 并发与死锁      verify_concurrency.sh（含去锁反证、SQLite 不产假证据）
#   4) 死锁修复反证    verify_deadlock_fix.sh（退回旧顺序应复现死锁）
#   5) 原子性/转移变异  verify_atomicity_mutation.sh, verify_transfer_mutation.sh
#
# 变异类脚本的"成功"标准与普通脚本相反：**测试必须变红**才算证明有效。
set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT" || exit 1
FAIL=0

step() {
    name="$1"; shift
    echo ""
    echo "########## $name ##########"
    if "$@" >/tmp/acceptance_step.log 2>&1; then
        echo "  OK"
    else
        echo "  FAILED (见 /tmp/acceptance_step.log 尾部)"
        tail -n 12 /tmp/acceptance_step.log
        FAIL=1
    fi
}

step "1/10 测试闸（含文档一致性/静态/漂移）" sh scripts/run-tests.sh
step "2/10 迁移正反向（PG）"                  bash scripts/verify_migration.sh
step "3/10 并发与死锁（PG + 反证）"            bash scripts/verify_concurrency.sh
step "4/10 死锁修复反证（PG）"                 bash scripts/verify_deadlock_fix.sh
step "5/10 原子性变异反证（PG）"              bash scripts/verify_atomicity_mutation.sh
step "6/10 转移变异反证（PG）"                bash scripts/verify_transfer_mutation.sh
step "7/10 备份恢复演练（PG）"                  bash scripts/verify_backup_restore.sh
step "8/10 锁等待超时有界（PG）"                bash scripts/verify_lock_wait.sh
step "9/10 回滚演练（备份恢复后业务可用）"      bash scripts/verify_rollback.sh
step "10/10 端到端流程（清单 A→B 段串跑，PG）"   bash scripts/verify_flow.sh

echo ""
if [ "$FAIL" -eq 0 ]; then
    echo "ACCEPTANCE=ALL PASS"
else
    echo "ACCEPTANCE=FAILED"
    exit 1
fi

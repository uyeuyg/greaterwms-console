#!/bin/sh
# 锁等待超时：证明设了 lock_timeout 之后，等待是有界的、报错是可辨识的。
#
# 为什么必须验：
# 一个卡住的作业（人手误操作、进程挂起）会长期持有某行锁，之后所有操作这个
# 库位/商品的请求都会排在它后面。没有 lock_timeout 时，请求会一直等，
# 前端表现为"转圈、超时、重复点击"，进而把连接与线程一起耗光——
# 从"一个作业卡住"升级成"整个系统不可用"。
#
# 本脚本用两个会话验证：
#   会话 A：BEGIN; SELECT ... FOR UPDATE; 持有锁，然后睡眠
#   会话 B：SET lock_timeout='1s'; 尝试更新同一行 -> 必须 ~1s 内报 lock timeout
#
# 同时校验报错文案包含 handler 用来识别的关键字（canceling statement due to lock timeout）。
set -u
DB=wms_concurrency_probe
FAIL=0
say() { echo "  $1"; }

sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='$DB'" | grep -q 1 \
    || { say "缺库 $DB：请先跑 scripts/verify_migration.sh"; echo "LOCK_WAIT_FAILED"; exit 1; }

# 准备一行专用数据（不碰业务表：用临时表，会话结束即消失不可行——需要跨会话可见，故建普通表再删）
sudo -u postgres psql -d "$DB" -q -c "DROP TABLE IF EXISTS lock_probe" >/dev/null 2>&1
sudo -u postgres psql -d "$DB" -q -c "CREATE TABLE lock_probe (id int primary key, v int)" >/dev/null
sudo -u postgres psql -d "$DB" -q -c "INSERT INTO lock_probe VALUES (1, 0)" >/dev/null

# 会话 A：持锁 5 秒（后台）
(
  sudo -u postgres psql -d "$DB" -q <<'SQL'
BEGIN;
SELECT v FROM lock_probe WHERE id = 1 FOR UPDATE;
SELECT pg_sleep(5);
COMMIT;
SQL
) >/dev/null 2>&1 &
HOLDER=$!

sleep 1   # 确保锁已被持有

# 会话 B：设置 lock_timeout 后尝试更新
START=$(date +%s)
OUT=$(sudo -u postgres psql -d "$DB" -tAc "
    SET lock_timeout = '1s';
    UPDATE lock_probe SET v = 1 WHERE id = 1;" 2>&1)
RC=$?
END=$(date +%s)
ELAPSED=$((END - START))

if [ "$RC" -eq 0 ]; then
    say "[FAIL] 更新竟然成功了 —— 说明没拿到锁，验证无效"
    FAIL=1
else
    say "报错原文：$(echo "$OUT" | tr '\n' ' ' | cut -c1-120)"
    if echo "$OUT" | grep -qi "lock timeout"; then
        say "[PASS] 报错含 lock timeout（handler 可识别）"
    else
        say "[FAIL] 报错文案变了，handler 的匹配会失效"; FAIL=1
    fi
    if [ "$ELAPSED" -le 3 ]; then
        say "[PASS] 等待有界：${ELAPSED}s（阈值 3s）"
    else
        say "[FAIL] 等待 ${ELAPSED}s，仍偏长"; FAIL=1
    fi
fi

wait "$HOLDER" 2>/dev/null
sudo -u postgres psql -d "$DB" -q -c "DROP TABLE lock_probe" >/dev/null 2>&1

if [ "$FAIL" -eq 0 ]; then
    echo "LOCK_WAIT_OK"
else
    echo "LOCK_WAIT_FAILED"
    exit 1
fi

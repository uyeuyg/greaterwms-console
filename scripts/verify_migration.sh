#!/bin/sh
# 迁移安全性验证：造出"旧状态"（batch_id 为 NULL 且有同键重复行），跑迁移，看结果。
#
# 为什么必须验：迁移会改存量数据，这是不可逆操作（合并行后无法还原）。
# 只验"新库能建表"毫无意义——真实客户库里是既有的 NULL 数据。
# 要证明的是三件事：
#   1) NULL 全部变成 0；
#   2) 因 NULL 失效而产生的同键多行被合并、数量未丢；
#   3) 不同业务键（不同质量状态）不能被错误合并。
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
import os, sys
sys.path.insert(0, os.environ["WMS_ROOT"])
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "pg_settings")
import django
django.setup()
from django.core.management import call_command
from django.db import connection

# 先退到 0005，确保 0006 是"待执行"状态
call_command("migrate", "inventory", "0005", verbosity=0)
call_command("migrate", verbosity=0)

from django.db import connections
cur = connections["default"].cursor()

# 直接绕过 ORM 写入 NULL，模拟旧状态（ORM 的 save() 已会归一）
cur.execute("DELETE FROM stock_balance")
# 关键：数据造好之后必须把 0006 退回未应用状态，
# 否则 call_command("migrate","0006") 发现它已应用，直接跳过 → 数据不变，
# 看起来像"迁移无效"，实际是验证脚本自己在验空气。
call_command("migrate", "inventory", "0005", verbosity=0)

rows = [
    # 同一业务键 3 行（NULL 失效导致），数量 10/20/30 → 应合并为 60
    ("t1", 1, 5, 100, None, "GOOD", "FREE", 10),
    ("t1", 1, 5, 100, None, "GOOD", "FREE", 20),
    ("t1", 1, 5, 100, None, "GOOD", "FREE", 30),
    # 不同质量状态，不能被合并
    ("t1", 1, 5, 100, None, "BAD", "FREE", 7),
    # 不同库位，不能被合并
    ("t1", 1, 6, 100, None, "GOOD", "FREE", 4),
    # NULL 行与既有 0 行撞键：迁移必须把 50 并入 8，得 58
    ("t1", 1, 7, 100, None, "GOOD", "FREE", 50),
    ("t1", 1, 7, 100, 0, "GOOD", "FREE", 8),
]
for r in rows:
    cur.execute("INSERT INTO stock_balance (tenant_id,warehouse_id,bin_id,sku_id,batch_id,"
                "quality_state,business_state,qty,version,updated_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,0,now())", r)
print(f"迁移前插入 {len(rows)} 行（含 3 行同键、1 行不同质量、1 行不同库位）")

# 执行待验证的迁移
call_command("migrate", "inventory", "0006", verbosity=0)

cur.execute("SELECT tenant_id,warehouse_id,bin_id,sku_id,batch_id,quality_state,business_state,qty "
            "FROM stock_balance ORDER BY bin_id, quality_state")
out = cur.fetchall()
print("\n迁移后:")
for r in out:
    print("   ", r)

ok = True
nulls = [r for r in out if r[4] is None]
if nulls:
    print(f"[FAIL] 仍有 {len(nulls)} 行 batch_id 为 NULL"); ok = False
else:
    print("[PASS] 无 NULL 批次")

good = [r for r in out if r[5] == "GOOD" and r[2] == 5]
if len(good) == 1 and good[0][7] == 60:
    print("[PASS] 同键 3 行已合并、数量合计 60")
else:
    print(f"[FAIL] 同键合并不正确: {good}"); ok = False

bad = [r for r in out if r[5] == "BAD"]
if len(bad) == 1 and bad[0][7] == 7:
    print("[PASS] 不同质量状态未被误并")
else:
    print(f"[FAIL] 不同质量状态被误并: {bad}"); ok = False

other_bin = [r for r in out if r[2] == 6]
if len(other_bin) == 1 and other_bin[0][7] == 4:
    print("[PASS] 不同库位未被误并")
else:
    print(f"[FAIL] 不同库位被误并: {other_bin}"); ok = False

collide = [r for r in out if r[2] == 7]
if len(collide) == 1 and collide[0][7] == 58:
    print("[PASS] NULL 与既有 0 行撞键已正确并入（8 + 50 = 58）")
else:
    print(f"[FAIL] 撞键合并不正确: {collide}"); ok = False

total_before = sum(r[7] for r in rows)
total_after = sum(r[7] for r in out)
if total_before == total_after:
    print(f"[PASS] 总量守恒 {total_before} == {total_after}")
else:
    print(f"[FAIL] 总量丢失 {total_before} -> {total_after}"); ok = False

# ---------------- 0007：批次列 NOT NULL ----------------
# 为什么不只看模型定义：模型说非空，数据库仍可能可空（迁移没跑/被跳过）。
# 而且真正拦住"绕过 save() 的写入"的是数据库约束，必须先证明它在。
call_command("migrate", "inventory", "0008", verbosity=0)

cur.execute("""
    SELECT is_nullable, column_default
    FROM information_schema.columns
    WHERE table_name = 'stock_balance' AND column_name = 'batch_id'
""")
nullable, default = cur.fetchone()
if nullable == "NO":
    print("[PASS] batch_id 在数据库层为 NOT NULL")
else:
    print(f"[FAIL] batch_id 仍可空（is_nullable={nullable}）"); ok = False

if default is not None and "0" in str(default):
    print(f"[PASS] batch_id 有默认值 {default}")
else:
    print(f"[FAIL] batch_id 默认值异常: {default}"); ok = False

# 直接 INSERT NULL：必须被数据库拒绝（应用层的 save() 归一挡不住裸 SQL）
try:
    cur.execute(
        "INSERT INTO stock_balance (tenant_id,warehouse_id,bin_id,sku_id,batch_id,"
        "quality_state,business_state,qty,version,updated_at) "
        "VALUES ('t9',1,9,999,NULL,'GOOD','FREE',1,0,now())"
    )
    print("[FAIL] 数据库仍接受 batch_id=NULL —— 唯一约束会再次静默失效"); ok = False
except Exception as exc:                      # noqa: BLE001 约束类异常种类随驱动而异
    connection.rollback()
    print(f"[PASS] 裸 INSERT NULL 被拒绝（{type(exc).__name__}）")

# 反向也验一次：哨兵 0 必须能正常插入（否则误锁太严）
cur.execute("DELETE FROM stock_balance WHERE tenant_id='t9'")
cur.execute(
    "INSERT INTO stock_balance (tenant_id,warehouse_id,bin_id,sku_id,batch_id,"
    "quality_state,business_state,qty,version,updated_at) "
    "VALUES ('t9',1,9,999,0,'GOOD','FREE',1,0,now())"
)
print("[PASS] 哨兵 0 可正常写入")
cur.execute("DELETE FROM stock_balance WHERE tenant_id='t9'")

# ---------------- 可回退性：0008 -> 0007 -> 0008 往返 ----------------
# 只读文档无法证明"能退"。这里真退一次再进一次：
#   退：默认值必须消失（列仍 NOT NULL）
#   进：默认值必须回来，且存量行不受影响
call_command("migrate", "inventory", "0007", verbosity=0)
cur.execute("""
    SELECT is_nullable, column_default
    FROM information_schema.columns
    WHERE table_name = 'stock_balance' AND column_name = 'batch_id'
""")
nullable, default = cur.fetchone()
if nullable == "NO" and default is None:
    print("[PASS] 退到 0007：默认值已移除，NOT NULL 保留")
else:
    print(f"[FAIL] 退到 0007 后状态异常（is_nullable={nullable}, default={default}）"); ok = False

call_command("migrate", "inventory", "0008", verbosity=0)
cur.execute("""
    SELECT is_nullable, column_default
    FROM information_schema.columns
    WHERE table_name = 'stock_balance' AND column_name = 'batch_id'
""")
nullable, default = cur.fetchone()
if nullable == "NO" and default is not None and "0" in str(default):
    print("[PASS] 再进到 0008：默认值恢复为 0")
else:
    print(f"[FAIL] 再进后默认值未恢复（{default}）"); ok = False

cur.execute("SELECT count(*) FROM stock_balance WHERE batch_id IS NULL")
if cur.fetchone()[0] == 0:
    print("[PASS] 往返后仍无 NULL 批次")
else:
    print("[FAIL] 往返后出现 NULL 批次"); ok = False

print("\nMIGRATION_OK" if ok else "\nMIGRATION_FAILED")
PY

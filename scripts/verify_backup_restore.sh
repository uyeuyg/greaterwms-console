#!/bin/sh
# 备份恢复演练：证明 pg_dump 的备份能恢复，且恢复后数据、约束、迁移状态都一致。
#
# 为什么必须演练：
# "有备份" 和 "备份能恢复" 是两件事。备份每天成功，但恢复从没做过——
# 真出事才发现 dump 缺表、约束没跟过来、或迁移状态对不上，那时没有第二次机会。
#
# 只在独立库上操作，绝不碰业务库：
#   源库：$DB_SRC（复用并发探测库，含真实迁移链）
#   目标：$DB_DST（每次演练重建）
#
# 五个步骤：
#   1) 源库写入可自清的夹具（空表比不出东西）
#   2) pg_dump -> 恢复到全新库
#   3) 六项指纹：余额行数/库存总量/预占行数/库位行数/迁移条数/最新迁移
#   4) 恢复后的 DDL 约束（batch_id 必须仍 NOT NULL）+ 夹具行数
#   5) 反向验证：清空一张表，指纹必须报差异（否则"一致"是假象）
set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT" || exit 1
PY=${PY:-}
if [ -z "$PY" ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then PY="$ROOT/.venv/bin/python"; else PY=python3; fi
fi
DB_SRC=wms_concurrency_probe
DB_DST=wms_restore_probe
FAIL=0

say() { echo "  $1"; }

# ---------- 1. 源库存在性 ----------
if ! sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='$DB_SRC'" | grep -q 1; then
    say "源库 $DB_SRC 不存在：请先跑 scripts/verify_migration.sh 或 run_concurrency_pg.sh"
    echo "RESTORE_DRILL_FAILED"
    exit 1
fi

# ---------- 1b. 夹具（用 ORM，让模型默认值补齐非空列） ----------
# 为什么不用裸 SQL：stockbin 有 bin_size / pick_qty / picked_qty 等多个非空列，
# 手写列名既容易漏，也会随模型改动失效。ORM 走模型定义，天然跟随。
sudo -u postgres env PYTHONPATH="/tmp:$ROOT" WMS_ROOT="$ROOT" HOME=/tmp \
    WMS_PG_DSN="host=/var/run/postgresql dbname=$DB_SRC user=postgres" \
    "$PY" - <<'PY' || { echo "SEED_FAILED"; exit 1; }
import os, sys
sys.path.insert(0, os.environ["WMS_ROOT"])
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "pg_settings")
import django
django.setup()

from django.utils import timezone

from inventory.models import NO_BATCH, StockAllocation, StockBalance
from stock.models import StockBinModel

tenant = "drill"
StockBalance.objects.filter(tenant_id=tenant).delete()
StockBinModel.objects.filter(openid=tenant).delete()
StockAllocation.objects.filter(tenant_id=tenant).delete()

for i, qty in enumerate((7, 11, 13)):
    StockBalance.objects.create(
        tenant_id=tenant, warehouse_id=1, bin_id=10 + i, sku_id=100,
        batch_id=NO_BATCH, quality_state="GOOD", business_state="FREE", qty=qty,
    )
    StockBinModel.objects.create(
        openid=tenant, bin_name=f"D-{i}", goods_code="G1", goods_desc="drill",
        goods_qty=qty, bin_property="Normal", t_code="t",
        create_time=timezone.now(),   # 该列无 auto_now，非空且无语义默认
    )
StockAllocation.objects.create(
    tenant_id=tenant, warehouse_id=1, doc_type="dn", doc_no="DN-DRILL",
    line_no=1, sku_id=100, qty=5, state="allocated",
)
print("夹具：3 行余额 / 3 行库位 / 1 行预占（租户 drill）")
PY

# ---------- 2. 重建目标库并恢复 ----------
sudo -u postgres dropdb --if-exists "$DB_DST" >/dev/null 2>&1
sudo -u postgres createdb "$DB_DST" || { echo "RESTORE_DRILL_FAILED"; exit 1; }

# mktemp 建的文件属主是当前用户且 600，postgres 读不到：
# 先建空文件放开权限，再用 -f 让 pg_dump 自己写（不要用 shell 重定向）
DUMP="/tmp/wms_backup_$$.dump"
: > "$DUMP" && chmod 666 "$DUMP"

sudo -u postgres pg_dump -Fc -f "$DUMP" "$DB_SRC" || { echo "DUMP_FAILED"; exit 1; }
say "已 dump $(du -h "$DUMP" | cut -f1) 到 $DUMP"

sudo -u postgres pg_restore -d "$DB_DST" --no-owner --no-privileges "$DUMP" >/tmp/restore.log 2>&1
RC=$?
if [ "$RC" -ne 0 ]; then
    say "pg_restore 返回 $RC，检查是否有实质错误："
    grep -E "error|FATAL" /tmp/restore.log | head -5
    if grep -qiE "error" /tmp/restore.log; then
        echo "RESTORE_DRILL_FAILED"
        exit 1
    fi
fi

# ---------- 3. 六项指纹比对 ----------
# 必须是一条语句（UNION ALL）：psql -c 传多条时**只返回最后一个结果集**。
# 第一版就是这样——看着"指纹一致"，其实只比了迁移版本，行数与库存总量没参与，
# 是第 5 步反向验证（清空表仍报一致）抓出来的。
fingerprint() {
    sudo -u postgres psql -d "$1" -tAc "
        SELECT 'balance_rows=' || count(*) FROM stock_balance
        UNION ALL SELECT 'balance_qty=' || coalesce(sum(qty),0) FROM stock_balance
        UNION ALL SELECT 'alloc_rows='  || count(*) FROM stock_allocation
        UNION ALL SELECT 'bin_rows='    || count(*) FROM stockbin
        UNION ALL SELECT 'migrations='  || count(*) FROM django_migrations
        UNION ALL SELECT 'latest='      || coalesce(max(name),'') FROM django_migrations
                                        WHERE app='inventory'
    " | sed '/^$/d'
}

fingerprint "$DB_SRC" > /tmp/fp_src.txt
fingerprint "$DB_DST" > /tmp/fp_dst.txt
if diff -q /tmp/fp_src.txt /tmp/fp_dst.txt >/dev/null; then
    say "指纹一致（$(grep -c . /tmp/fp_src.txt) 项）：行数 / 库存总量 / 迁移版本"
    sed 's/^/    /' /tmp/fp_src.txt
else
    say "指纹不一致："
    diff /tmp/fp_src.txt /tmp/fp_dst.txt | sed 's/^/    /'
    FAIL=1
fi

# ---------- 4. 约束与夹具行数 ----------
NULLABLE=$(sudo -u postgres psql -d "$DB_DST" -tAc "
    SELECT is_nullable FROM information_schema.columns
    WHERE table_name='stock_balance' AND column_name='batch_id'")
if [ "$NULLABLE" = "NO" ]; then
    say "[PASS] 恢复后 batch_id 仍为 NOT NULL（约束随备份恢复）"
else
    say "[FAIL] 恢复后 batch_id 可空（is_nullable=$NULLABLE）"; FAIL=1
fi

DRILL_ROWS=$(sudo -u postgres psql -d "$DB_DST" -tAc "
    SELECT count(*) FROM stock_balance WHERE tenant_id='drill'")
if [ "$DRILL_ROWS" = "3" ]; then
    say "[PASS] 夹具 3 行完整恢复"
else
    say "[FAIL] 夹具恢复 $DRILL_ROWS/3 行"; FAIL=1
fi

# ---------- 5. 反向验证：缺数据必须能被发现 ----------
sudo -u postgres psql -d "$DB_DST" -q -c "TRUNCATE stock_balance" >/dev/null 2>&1
fingerprint "$DB_DST" > /tmp/fp_broken.txt
if diff -q /tmp/fp_src.txt /tmp/fp_broken.txt >/dev/null; then
    say "[FAIL] 清空表后指纹仍一致 —— 比对方式无效（会给出假保证）"
    FAIL=1
else
    say "[PASS] 清空表后指纹差异被识别（比对有效）"
fi

# ---------- 清理（源库夹具 + 目标库 + dump） ----------
sudo -u postgres psql -d "$DB_SRC" -q -c "
    DELETE FROM stock_balance    WHERE tenant_id='drill';
    DELETE FROM stockbin         WHERE openid='drill';
    DELETE FROM stock_allocation WHERE tenant_id='drill';
" >/dev/null 2>&1

sudo -u postgres dropdb --if-exists "$DB_DST" >/dev/null 2>&1
rm -f "$DUMP"

if [ "$FAIL" -eq 0 ]; then
    echo "RESTORE_DRILL_OK"
else
    echo "RESTORE_DRILL_FAILED"
    exit 1
fi

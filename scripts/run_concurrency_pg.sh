#!/bin/sh
# 在真 PostgreSQL 上跑任意并发测试目标（默认跑全部已知并发用例）。
#
# 用法：
#   bash scripts/run_concurrency_pg.sh                 # 跑全部并发用例
#   bash scripts/run_concurrency_pg.sh <测试标签>       # 跑指定目标
#
# 前提：/tmp/pg_settings.py 存在（由首次运行自动生成），指向独立库
#       wms_concurrency_probe，与业务库 wms 完全隔离。
set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT" || exit 1
PY=${PY:-}
if [ -z "$PY" ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then PY="$ROOT/.venv/bin/python"; else PY=python3; fi
fi
DB=wms_concurrency_probe

# 首次运行：建库 + 生成 PG settings
if [ ! -f /tmp/pg_settings.py ] || ! grep -qF "$ROOT/greaterwms/settings.py" /tmp/pg_settings.py; then
  sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='$DB'" | grep -q 1 \
    || sudo -u postgres createdb "$DB"
  cat > /tmp/pg_settings.py <<'PY'
import importlib.util

_spec = importlib.util.spec_from_file_location(
    "wms_base_settings", "@ROOT@/greaterwms/settings.py"
)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

for _k, _v in vars(_mod).items():
    if _k.isupper():
        globals()[_k] = _v

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "wms_concurrency_probe",
        "USER": "postgres",
        "PASSWORD": "",
        "HOST": "",
        "PORT": "5432",
        "TEST": {"NAME": "test_wms_concurrency_probe"},
    }
}
PY
  sed -i "s|@ROOT@|$ROOT|g" /tmp/pg_settings.py
  chmod 644 /tmp/pg_settings.py
fi

# 默认跑全部并发用例（新增的用例要加进这里，否则 acceptance 覆盖不到）
TARGET="${1:-inventory.tests.test_allocation_concurrency inventory.tests.test_transfers_concurrency stock.tests_bin_move_concurrency stock.tests_idempotent_storm stock.tests_balance_backfill}"

echo "=== 运行于 PostgreSQL（独立测试库 $DB）==="
# 先落文件再过滤：管道会把 python 的退出码换成 grep 的退出码，
# 测试失败时手动跑也会"看起来成功"。
RAW=/tmp/concurrency_raw.log
sudo -u postgres env PYTHONPATH="/tmp:$ROOT" HOME=/tmp \
  WMS_PG_DSN="host=/var/run/postgresql dbname=$DB user=postgres" \
  "$PY" manage.py test $TARGET -v 2 --settings=pg_settings > "$RAW" 2>&1
RC=$?
grep -vE "^  Applying|^Running migrations|^Operations to perform|^Synchronize|^  Creating|^    Running" "$RAW"
exit "$RC"

#!/bin/sh
# run-tests.sh - 单一入口跑全部测试：领域层（纯 Python）+ Django 集成层。
# 用法：bash scripts/run-tests.sh（可用 PY=/path/to/venv/bin/python 指定解释器；默认 .venv 或 python3）
#
# 注意：这里用 `manage.py test core inventory ...` 显式列举要跑的应用。
# 漏写一个应用等于该应用没有测试——2012-12 曾因只写 core 而漏掉 inventory。
set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT" || exit 1
PY=${PY:-}
if [ -z "$PY" ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then PY="$ROOT/.venv/bin/python"; else PY=python3; fi
fi
FAIL=0

echo "=== 0/3 docs <-> code consistency ==="
$PY scripts/check_docs.py || FAIL=1

echo "=== 1/3a domain unit tests (no Django, no DB) ==="
$PY -m unittest discover -s tests -t . -q || FAIL=1

echo "=== 1/3b static check (pyflakes, our modules only) ==="
if $PY -c "import pyflakes" 2>/dev/null; then
    $PY -m pyflakes \
        domain/*.py \
        inventory/services/*.py inventory/management/commands/*.py inventory/models.py \
        dn/services/*.py dn/management/commands/*.py \
        asn/services/*.py stock/services/*.py \
        core/api.py core/services/*.py \
        integration/services.py integration/ports.py integration/management/commands/*.py || FAIL=1
else
    echo "pyflakes 未安装，跳过（安装：pip install pyflakes）"
fi

echo "=== 1/3c migration drift check (model vs migrations) ==="
$PY manage.py makemigrations --check --dry-run || FAIL=1

echo "=== 2/3 django tests (core + inventory + integration + asn zero-row, in-memory DB) ==="
# asn / binset / cyclecount 原本只在门禁里跑了单个文件，等于这些 app 的测试没人看。
# 并发类用例（stock.tests_*_concurrency、tests_idempotent_storm）仍需 PG，见 run_concurrency_pg.sh。
$PY manage.py test core inventory integration asn binset cyclecount -v 1 || FAIL=1

if [ "$FAIL" -ne 0 ]; then
    echo "RESULT=FAILED"
    exit 1
fi
echo "RESULT=ALL GREEN"

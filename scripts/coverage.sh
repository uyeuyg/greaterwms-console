#!/bin/sh
# 覆盖率测量（只统计改造模块）。必须 LF 换行，否则 sh 报 Bad fd number。
# 用法：PY=/path/to/venv/bin/python sh scripts/coverage.sh（默认取 .venv 或 python3）
set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT" || exit 1
PY=${PY:-}
if [ -z "$PY" ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then PY="$ROOT/.venv/bin/python"; else PY=python3; fi
fi
"$PY" -m pip install --quiet coverage 2>&1 | tail -n 1
"$PY" -m coverage erase
"$PY" -m coverage run --source=domain,inventory,asn,dn,stock,core manage.py test core inventory >/tmp/cov_test.log 2>&1
echo "DJANGO_EXIT=$?"
"$PY" -m coverage run --append -m unittest discover -s tests -t . >>/tmp/cov_test.log 2>&1
echo "UNIT_EXIT=$?"
tail -n 3 /tmp/cov_test.log
echo "== 覆盖率 =="
"$PY" -m coverage report --include="domain/*,inventory/services/*,inventory/management/*,asn/services/*,dn/services/*,stock/services/*,core/api.py,core/services/*"

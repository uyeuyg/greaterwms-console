#!/usr/bin/env sh
# Linux 快速部署：建虚拟环境 -> 装依赖 -> 迁移 -> 建演示数据 -> 起控制台
set -eu
cd "$(dirname "$0")/../.."

PY=python3
command -v "$PY" >/dev/null 2>&1 || { echo "ERROR: python3 not found. Install python3 first."; exit 1; }

if [ ! -d .venv ]; then
  "$PY" -m venv .venv
fi
. .venv/bin/activate
python -m pip install -r requirements.txt
python manage.py migrate --noinput
python manage.py seed_console
python manage.py seed_sim_company

echo ""
echo "Console:"
echo "  minimal demo : http://127.0.0.1:8000/ai/console/?token=console"
echo "  full demo    : http://127.0.0.1:8000/ai/console/?token=sim_co"
echo "Stop: Ctrl+C"
exec python manage.py runserver 0.0.0.0:8000 --noreload

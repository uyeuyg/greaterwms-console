#!/bin/sh
# 死锁量化：多轮重复，看死锁率是否稳定，排除"偶然碰上一次"。
#
# 为什么需要多轮：单次 8 线程可能刚好错开而侥幸不死锁，
# 一次结果不足以支撑"这是系统性问题"的结论。
# 交易系统里的死锁是"偶发但必然"——流量够大就一定会撞上，
# 所以要看重复多轮后的稳定性，而不是单次概率。
set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT" || exit 1
PY=${PY:-}
if [ -z "$PY" ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then PY="$ROOT/.venv/bin/python"; else PY=python3; fi
fi

echo "=== 连续 5 轮反向互移，观察死锁次数 ==="
i=1
while [ "$i" -le 5 ]; do
  echo "--- 第 $i 轮 ---"
  sudo -u postgres env PYTHONPATH="/tmp:$ROOT" WMS_ROOT="$ROOT" HOME=/tmp \
    WMS_PG_DSN="host=/var/run/postgresql dbname=wms_concurrency_probe user=postgres" \
    "$PY" manage.py test \
    stock.tests_bin_move_concurrency.BidirectionalDeadlockTest.test_report_deadlock_occurrence \
    -v 1 --settings=pg_settings 2>&1 \
    | grep -E "死锁探测|结论|^OK|FAILED"
  i=$((i + 1))
done

echo ""
echo "=== 因果验证：把线程数降到 2（最小可复现） ==="
sudo -u postgres env PYTHONPATH="/tmp:$ROOT" WMS_ROOT="$ROOT" HOME=/tmp \
  WMS_PG_DSN="host=/var/run/postgresql dbname=wms_concurrency_probe user=postgres" \
  "$PY" - <<'PY'
import os, sys, threading
sys.path.insert(0, os.environ["WMS_ROOT"])
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "pg_settings")
import django
django.setup()
from django.test.utils import setup_test_environment, get_runner
from django.conf import settings

setup_test_environment()
runner = get_runner(settings)()
old = runner.setup_databases()

try:
    from django.db import connections, OperationalError, transaction
    from binset.models import ListModel as BinModel
    from goods.models import ListModel as GoodsModel
    from stock.models import StockBinModel as StockBin
    from inventory.models import StockBalance
    from stock.services.bin_move_service import move_bin_stock
    from django.utils import timezone

    T, WH, G = "t2", 1, "G2"
    b1 = BinModel.objects.create(openid=T, bin_name="X1", bin_property="Normal", bin_size="M", is_delete=False)
    b2 = BinModel.objects.create(openid=T, bin_name="X2", bin_property="Normal", bin_size="M", is_delete=False)
    g = GoodsModel.objects.create(openid=T, goods_code=G, goods_desc="d", goods_cost=1.0, is_delete=False, creater="t", bar_code="")
    for bn in ("X1", "X2"):
        StockBin.objects.create(openid=T, bin_name=bn, goods_code=G, goods_desc="d",
                                goods_qty=10, pick_qty=0, picked_qty=0, bin_property="Normal",
                                bin_size="M", create_time=timezone.now())
    for bo in (b1, b2):
        StockBalance.objects.create(tenant_id=T, warehouse_id=WH, bin_id=bo.id, sku_id=g.id,
                                    batch_id=None, quality_state="GOOD", business_state="FREE", qty=10)

    res = []
    bar = threading.Barrier(2)
    def w(frm, to, key):
        try:
            bar.wait(timeout=10)
            with transaction.atomic():
                move_bin_stock(tenant_id=T, warehouse_id=WH, goods_code=G, from_bin=frm,
                               to_bin=to, qty=2, operator_id="t", idempotency_key=key)
            res.append("ok")
        except OperationalError as e:
            res.append("deadlock" if "deadlock" in str(e).lower() else "operr")
        except Exception as e:
            res.append(type(e).__name__)
        finally:
            connections.close_all()

    ts = [threading.Thread(target=w, args=("X1", "X2", "a")),
          threading.Thread(target=w, args=("X2", "X1", "b"))]
    for t in ts: t.start()
    for t in ts: t.join(20)
    print("2 线程反向互移结果:", res)
    total = sum(int(r.goods_qty) for r in StockBin.objects.filter(openid=T))
    print("总量:", total, "(应为 20)")
finally:
    runner.teardown_databases(old)
PY

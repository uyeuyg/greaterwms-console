"""回滚演练用的种子与校验脚本（由 verify_rollback.sh 调用）。

## 关键点：连接哪个库必须在 `django.setup()` 之前决定
第一版是在 setup 之后修改 `settings.DATABASES`，结果连接仍然指向 SQLite——
迁移与种子写进了开发库，PG 里的库是空的，校验自然失败。
而"失败"又被当成"被破坏的库校验不通过"，于是演练给出了假通过。

现在用"动态构建设置模块"的方式：先按基础 settings 造一个模块，
把库名按环境变量改好并注册进 sys.modules，再 setup。

## 退出码约定（shell 侧据此判断，而不是"非零就算预期"）
    0  一切正常
    2  六层对账有差异（回滚后不该出现）
    3  恢复后能对账，但一次操作后立刻又不平（更糟：数据不自洽）
    4  无法连接/缺表等脚本级错误（必须让演练失败，不能当"预期失败"）
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

DB = os.environ.get("WMS_DRILL_DB", "")

sys.path.insert(0, str(Path(__file__).resolve().parent))
import drill_env  # noqa: E402

drill_env.setup(DB)

from django.core.management import call_command  # noqa: E402
from django.db import InterfaceError, OperationalError  # noqa: E402

TENANT = "drill"
WH = 1


def seed() -> None:
    from django.utils import timezone

    from binset.models import ListModel as BinModel
    from goods.models import ListModel as GoodsModel
    from inventory.models import NO_BATCH, StockBalance
    from stock.models import StockBinModel, StockListModel
    from warehouse.models import ListModel as WarehouseModel

    WarehouseModel.objects.create(
        warehouse_name="主仓", warehouse_city="", warehouse_address="",
        warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
    )
    bin_a = BinModel.objects.create(bin_name="A-01", bin_size="M", bin_property="Normal",
                                    creater="t", openid=TENANT, bar_code="")
    BinModel.objects.create(bin_name="B-01", bin_size="M", bin_property="Normal",
                            creater="t", openid=TENANT, bar_code="", empty_label=True)
    goods = GoodsModel.objects.create(goods_code="G1", goods_desc="x", openid=TENANT,
                                      creater="t", bar_code="")
    StockListModel.objects.create(goods_code="G1", goods_desc="x", openid=TENANT,
                                  goods_qty=100, onhand_stock=100, can_order_stock=100)
    StockBinModel.objects.create(openid=TENANT, bin_name="A-01", goods_code="G1",
                                 goods_desc="x", goods_qty=100, pick_qty=0, picked_qty=0,
                                 bin_property="Normal", t_code="t",
                                 create_time=timezone.now())
    StockBalance.objects.create(tenant_id=TENANT, warehouse_id=WH, bin_id=bin_a.id,
                                sku_id=goods.id, batch_id=NO_BATCH,
                                quality_state="GOOD", business_state="FREE", qty=100)
    print(f"SEED_OK({DB})")


def _layer_diff_count() -> dict[str, int]:
    from inventory.services.projection import (
        reconcile,
        reconcile_allocation,
        reconcile_commitments,
        reconcile_derived,
        reconcile_stockbin,
    )
    from stock.models import StockBinModel, StockListModel

    return {
        "单头计数": len(reconcile(TENANT, StockListModel)),
        "库位明细": len(reconcile_stockbin(TENANT, StockBinModel)),
        "预占": len(reconcile_allocation(TENANT)),
        "派生计数": len(reconcile_derived(TENANT, StockListModel)),
        "承诺": len(reconcile_commitments(TENANT, StockListModel)),
    }


def verify() -> None:
    from stock.services.bin_move_service import move_bin_stock

    layers = _layer_diff_count()
    dirty = {k: v for k, v in layers.items() if v}
    if dirty:
        print(f"RESTORED_DIRTY({DB}): {dirty}")
        raise SystemExit(2)

    # 恢复后业务必须能继续跑——这才是"可回滚"的实质，不只是数据在
    move_bin_stock(tenant_id=TENANT, warehouse_id=WH, goods_code="G1",
                   from_bin="A-01", to_bin="B-01", qty=1,
                   operator_id="rollback", idempotency_key="rollback-probe")
    after = {k: v for k, v in _layer_diff_count().items() if v}
    if after:
        print(f"RESTORED_UNSTABLE({DB}): 一次操作后出现 {after}")
        raise SystemExit(3)
    print(f"RESTORED_OK({DB})")


def damage() -> None:
    from stock.models import StockListModel

    StockListModel.objects.filter(openid=TENANT).update(can_order_stock=40)
    print(f"DAMAGED({DB})")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("migrate", "seed", "verify", "damage"))
    args = parser.parse_args()

    try:
        if args.action == "migrate":
            call_command("migrate", verbosity=0)
            print("MIGRATE_OK")
        elif args.action == "seed":
            seed()
        elif args.action == "damage":
            damage()
        else:
            verify()
    except (OperationalError, InterfaceError) as exc:
        print(drill_env.explain_db_error(exc, DB), file=sys.stderr)
        raise SystemExit(4)


if __name__ == "__main__":
    main()

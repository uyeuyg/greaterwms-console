"""端到端流程演练：按上线清单 A→B 段顺序真跑一遍。

## 要回答的问题
清单里每条命令单独都能跑通，但**串起来会不会断**？
典型断点：
- 前一条命令的输出/落库是后一条的前提，顺序反了就报错或给出误导结论；
- 某条命令在"还没数据"时崩掉，而不是给出可读提示；
- 预检说"通过"，但对账那边其实有差异（口径不一致）。

本脚本按 runbook 顺序执行，并在关键节点断言**结论本身**，而不只是退出码。

子命令：
    migrate            建表
    seed               造"干净可上线"的数据（仓库/暂存位/库位/商品/账本/旧表）
    snapshots N        造 N 天连续零差异的对账快照（回填日期）
    drift              制造一处漂移（旧表被外部改）
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import drill_env  # noqa: E402

drill_env.setup(os.environ.get("WMS_DRILL_DB", ""))

from django.core.management import call_command  # noqa: E402
from django.db import InterfaceError, OperationalError  # noqa: E402
from django.utils import timezone  # noqa: E402

TENANT = "flow"
DB = os.environ.get("WMS_DRILL_DB", "")
WH = 1


def cmd_migrate() -> None:
    call_command("migrate", verbosity=0)
    print("MIGRATE_OK")


def cmd_seed() -> None:
    from binset.models import ListModel as BinModel
    from goods.models import ListModel as GoodsModel
    from inventory.models import NO_BATCH, StockBalance
    from stock.models import StockBinModel, StockListModel
    from warehouse.models import ListModel as WarehouseModel

    from asn.services.putaway import STAGE_SORTED_BIN
    from dn.services.picking_done import PICKED_BIN

    WarehouseModel.objects.create(
        warehouse_name="主仓", warehouse_city="", warehouse_address="",
        warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
    )
    for name in (STAGE_SORTED_BIN, PICKED_BIN):
        BinModel.objects.create(bin_name=name, bin_size="", bin_property="Normal",
                                creater="t", openid=TENANT, bar_code="", is_staging=True)

    # empty_label 默认为 True：带库存建库位时必须显式置 False，
    # 否则体检会报"标记空但有货"（真实导入脚本也很容易漏这一条）
    bin_a = BinModel.objects.create(bin_name="A-01", bin_size="M", bin_property="Normal",
                                    creater="t", openid=TENANT, bar_code="",
                                    zone_id=1, capacity=100, empty_label=False)
    bin_b = BinModel.objects.create(bin_name="B-01", bin_size="M", bin_property="Normal",
                                    creater="t", openid=TENANT, bar_code="",
                                    empty_label=True, zone_id=1, capacity=100)
    goods = GoodsModel.objects.create(goods_code="G1", goods_desc="螺丝", openid=TENANT,
                                      creater="t", bar_code="")
    StockListModel.objects.create(goods_code="G1", goods_desc="螺丝", openid=TENANT,
                                  goods_qty=30, onhand_stock=30, can_order_stock=30,
                                  sorted_stock=0, picked_stock=0)
    StockBinModel.objects.create(openid=TENANT, bin_name="A-01", goods_code="G1",
                                 goods_desc="螺丝", goods_qty=30, pick_qty=0, picked_qty=0,
                                 bin_property="Normal", t_code="t",
                                 create_time=timezone.now())
    StockBalance.objects.create(tenant_id=TENANT, warehouse_id=WH, bin_id=bin_a.id,
                                sku_id=goods.id, batch_id=NO_BATCH,
                                quality_state="GOOD", business_state="FREE", qty=30)
    _ = bin_b
    print("SEED_OK")


def cmd_snapshots(n: int) -> None:
    from datetime import timedelta

    from inventory.models import ReconcileRun

    for d in range(n):
        run = ReconcileRun.objects.create(
            tenant_id=TENANT, diff_count=0, stocklist_diff_count=0, stockbin_diff_count=0,
            # 六层都写空列表：这才是"0 条差异"的真实形态。
            # 写成 detail={} 会让基线"缺层"，B6 无法比对（也容易被误当成没差异）。
            detail={"stocklist": [], "stockbin": [], "allocation": [],
                    "backorder": [], "derived": [], "commitment": []},
        )
        run.ran_at = timezone.now() - timedelta(days=d)
        run.save(update_fields=["ran_at"])
    print(f"SNAPSHOTS_OK({n})")


def cmd_drift() -> None:
    """模拟旧表被外部改写：这是"新增差异"的最小形态。"""
    from stock.models import StockListModel

    StockListModel.objects.filter(openid=TENANT).update(can_order_stock=10)
    print("DRIFT_OK")


def cmd_touch_legacy_only() -> None:
    """造一个"只有旧表被写、没有任何账本/预占/单据动作"的租户。

    用途：反证 `legacy_write_probe` 真的能抓到旧路径写入。
    单独用 ghost 租户，避免污染 flow 租户后续的对账步骤。
    """
    from goods.models import ListModel as Goods
    from stock.models import StockListModel

    Goods.objects.get_or_create(
        openid="ghost", goods_code="G1",
        defaults=dict(goods_desc="幽灵商品", creater="t", bar_code=""),
    )
    StockListModel.objects.create(
        openid="ghost", goods_code="G1", goods_desc="幽灵商品",
        goods_qty=1, onhand_stock=1, can_order_stock=1,
    )
    print("GHOST_OK")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("migrate", "seed", "snapshots", "drift",
                                          "touch_legacy_only"))
    parser.add_argument("n", nargs="?", type=int, default=3)
    args = parser.parse_args()

    try:
        if args.action == "migrate":
            cmd_migrate()
        elif args.action == "seed":
            cmd_seed()
        elif args.action == "snapshots":
            cmd_snapshots(args.n)
        elif args.action == "touch_legacy_only":
            cmd_touch_legacy_only()
        else:
            cmd_drift()
    except (OperationalError, InterfaceError) as exc:
        # 只兜数据库层可预期的故障；其它异常继续保持 traceback（那是代码问题，藏了更糟）
        print(drill_env.explain_db_error(exc, DB), file=sys.stderr)
        raise SystemExit(4)


if __name__ == "__main__":
    main()

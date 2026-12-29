"""每日对账命令：账本 vs 旧字段（单头计数 + 库位明细）。

用法：
    python manage.py reconcile_inventory                # 查所有租户，有差异只报告
    python manage.py reconcile_inventory --fail-on-diff # 有差异则非零退出（供 cron/告警）
    python manage.py reconcile_inventory --tenant t1 --json

设计取舍：
- **只报告，不自动修**。自动覆盖会把"账本错了"和"旧字段错了"两种完全不同的
  故障都抹成同一个结果，事后无法追查是谁错了。
- 退出码是给外部告警用的，所以 `--fail-on-diff` 必须真的非零退出，不能只打印。
"""

import json

from django.core.management.base import BaseCommand, CommandError

from inventory.models import ReconcileRun, StockBalance
from inventory.services.projection import (
    reconcile,
    reconcile_allocation,
    reconcile_commitments,
    reconcile_derived,
    reconcile_stockbin,
)
from dn.services.backorder import backorder_diffs
from stock.models import StockBinModel, StockListModel


# 已被不变量覆盖的字段（改动这里要同时改文档 §覆盖边界）
COVERED_FIELDS = (
    "can_order_stock", "hold_stock", "inspect_stock", "damage_stock",
    "onhand_stock", "sorted_stock", "picked_stock", "dn_stock",
    "back_order_stock",
)

# 尚无不变量的字段：零差异不代表这些字段正确
UNCOVERED_FIELDS: tuple[str, ...] = ()


class Command(BaseCommand):
    help = "对账：账本 vs 旧 stocklist 计数 与 stockbin 库位明细"

    def add_arguments(self, parser):
        parser.add_argument("--tenant", action="append", dest="tenants", default=None,
                            help="只对指定租户（可重复）；默认所有出现过的租户")
        parser.add_argument("--json", action="store_true", help="以 JSON 输出")
        parser.add_argument("--fail-on-diff", action="store_true",
                            help="存在差异时以非零退出码结束")
        parser.add_argument("--record", action="store_true",
                            help="把本次结果写入 ReconcileRun（影子期留档用）")

    def handle(self, *args, **options):
        tenants = options["tenants"] or list(
            StockBalance.objects.values_list("tenant_id", flat=True).distinct()
        )
        if not tenants:
            self.stdout.write("没有需要核对的租户（账本为空）")
            return

        report = {"tenants": [], "total_diffs": 0,
                  "uncovered_fields": list(UNCOVERED_FIELDS)}
        for tenant in tenants:
            bucket_diffs = reconcile(tenant, StockListModel)
            bin_diffs = reconcile_stockbin(tenant, StockBinModel)
            alloc_diffs = reconcile_allocation(tenant)
            bo_diffs = backorder_diffs(tenant, StockListModel)
            derived_diffs = reconcile_derived(tenant, StockListModel)
            commitment_diffs = reconcile_commitments(tenant, StockListModel)
            entry = {
                "tenant": tenant,
                "stocklist_diffs": [
                    {"goods_code": d.goods_code, "field": d.field,
                     "ledger": d.ledger_qty, "legacy": d.legacy_qty, "delta": d.delta}
                    for d in bucket_diffs
                ],
                "stockbin_diffs": [
                    {"bin_name": d.bin_name, "goods_code": d.goods_code,
                     "ledger": d.ledger_qty, "legacy": d.legacy_qty, "delta": d.delta}
                    for d in bin_diffs
                ],
                "allocation_diffs": [
                    {"goods_code": d.goods_code, "active": d.active_qty,
                     "available": d.available_qty, "over": d.over_qty}
                    for d in alloc_diffs
                ],
                "backorder_diffs": [
                    {"goods_code": d.goods_code, "expected": d.expected,
                     "actual": d.actual, "delta": d.delta}
                    for d in bo_diffs
                ],
                "derived_diffs": [
                    {"goods_code": d.goods_code, "field": d.field,
                     "expected": d.expected, "actual": d.actual, "delta": d.delta}
                    for d in derived_diffs
                ],
                "commitment_diffs": [
                    {"goods_code": d.goods_code, "field": d.field,
                     "expected": d.expected, "actual": d.actual, "delta": d.delta}
                    for d in commitment_diffs
                ],
            }
            entry["diff_count"] = (
                len(entry["stocklist_diffs"])
                + len(entry["stockbin_diffs"])
                + len(entry["allocation_diffs"])
                + len(entry["backorder_diffs"])
                + len(entry["derived_diffs"])
                + len(entry["commitment_diffs"])
            )
            report["total_diffs"] += entry["diff_count"]
            report["tenants"].append(entry)

        if options["record"]:
            ReconcileRun.objects.bulk_create([
                ReconcileRun(
                    tenant_id=entry["tenant"],
                    diff_count=entry["diff_count"],
                    stocklist_diff_count=len(entry["stocklist_diffs"]),
                    stockbin_diff_count=len(entry["stockbin_diffs"]),
                    # 六层全部留档：只存层1/层2 时，B6「这是新增还是历史」只能答一半
                    detail={
                        "stocklist": entry["stocklist_diffs"],
                        "stockbin": entry["stockbin_diffs"],
                        "allocation": entry["allocation_diffs"],
                        "backorder": entry["backorder_diffs"],
                        "derived": entry["derived_diffs"],
                        "commitment": entry["commitment_diffs"],
                    },
                )
                for entry in report["tenants"]
            ])
            self.stdout.write(f"已记录 {len(report['tenants'])} 条对账快照")

        if options["json"]:
            self.stdout.write(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            for entry in report["tenants"]:
                self.stdout.write(f"[{entry['tenant']}] 差异 {entry['diff_count']} 条")
                for d in entry["stocklist_diffs"]:
                    self.stdout.write(
                        f"  stocklist {d['goods_code']}.{d['field']}: "
                        f"账本 {d['ledger']} / 旧值 {d['legacy']} (差 {d['delta']:+d})"
                    )
                for d in entry["stockbin_diffs"]:
                    self.stdout.write(
                        f"  stockbin  {d['bin_name']}/{d['goods_code']}: "
                        f"账本 {d['ledger']} / 旧值 {d['legacy']} (差 {d['delta']:+d})"
                    )
                for d in entry["allocation_diffs"]:
                    self.stdout.write(
                        f"  allocation {d['goods_code']}: "
                        f"预占 {d['active']} 超过可用 {d['available']} (超 {d['over']})"
                    )
                for d in entry["backorder_diffs"]:
                    self.stdout.write(
                        f"  backorder {d['goods_code']}: "
                        f"计数 {d['actual']} / 明细应为 {d['expected']} (差 {d['delta']:+d})"
                    )
                for d in entry["derived_diffs"]:
                    self.stdout.write(
                        f"  derived   {d['goods_code']}.{d['field']}: "
                        f"应为 {d['expected']} / 实际 {d['actual']} (差 {d['delta']:+d})"
                    )
                for d in entry["commitment_diffs"]:
                    self.stdout.write(
                        f"  commitment {d['goods_code']}.{d['field']}: "
                        f"应为 {d['expected']} / 实际 {d['actual']} (差 {d['delta']:+d})"
                    )

        if report["total_diffs"] and options["fail_on_diff"]:
            raise CommandError(f"对账发现 {report['total_diffs']} 条差异")
        if not options["json"]:
            if not report["total_diffs"]:
                self.stdout.write(self.style.SUCCESS("对账一致（已覆盖字段）"))
            if UNCOVERED_FIELDS:
                self.stdout.write(
                    "未覆盖字段（零差异不代表其正确）：" + ", ".join(UNCOVERED_FIELDS)
                )

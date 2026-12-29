"""上线前预检：影子期开始之前必须跑一遍。

只读，不改任何数据。输出 PASS/WARN/FAIL，出现 FAIL 时非零退出。

为什么要有它：影子期想看的"每日零差异"能否成立，取决于前置条件是否成立。
前置条件不满足时，差异会天天出现，而人会把它们当成噪声忽略——
这比不做影子期更糟，因为会得到一个"跑过了、没问题"的错误结论。
"""

from django.core.management.base import BaseCommand, CommandError

from binset.models import ListModel as BinModel
from inventory.models import StockBalance
from dn.services.backorder import backorder_diffs
from inventory.services.projection import (
    reconcile,
    reconcile_allocation,
    reconcile_commitments,
    reconcile_derived,
    reconcile_stockbin,
)
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

REQUIRED_STAGING = ("__STAGE_SORTED__", "__PICKED__")


class Command(BaseCommand):
    help = "影子期上线前预检（只读）"

    def add_arguments(self, parser):
        parser.add_argument("--tenant", default=None, help="只检查某租户；默认全部")
        parser.add_argument("--strict", action="store_true", help="WARN 也视为失败")

    def handle(self, *args, **options):
        tenants = (
            [options["tenant"]] if options["tenant"]
            else list(StockBalance.objects.values_list("tenant_id", flat=True).distinct())
        )
        if not tenants:
            self.stdout.write("没有账本数据，无需预检（尚未迁移？）")
            return

        failed = 0
        warned = 0
        for tenant in tenants:
            self.stdout.write(f"== 租户 {tenant} ==")
            failed += self._check_master(tenant)
            failed += self._check_warehouses(tenant)
            failed += self._check_staging(tenant)
            warned += self._check_bin_master(tenant)
            failed += self._check_negative(tenant)
            failed += self._check_reconcile(tenant)

        # 超时参数是数据库级别的，与租户无关：放循环外，避免 N 个租户打 N 遍同样的警告。
        warned += self._check_db_timeouts()

        self.stdout.write("")
        self.stdout.write(f"失败 {failed} 项，警告 {warned} 项")
        if failed or (options["strict"] and warned):
            raise CommandError("预检未通过，不建议开始影子期")
        self.stdout.write(self.style.SUCCESS("预检通过"))

    def _say(self, level: str, msg: str) -> None:
        self.stdout.write(f"  [{level}] {msg}")

    def _check_db_timeouts(self) -> int:
        """数据库超时参数是否已设置。返回警告数（0/1）。"""
        from django.db import connection

        if connection.vendor != "postgresql":
            return 0
        with connection.cursor() as cur:
            cur.execute("SHOW lock_timeout")
            lock_timeout = str(cur.fetchone()[0])
            cur.execute("SHOW statement_timeout")
            statement_timeout = str(cur.fetchone()[0])

        if lock_timeout == "0":
            self._say("WARN", "lock_timeout 未设置（0=无限等待）：一个卡住的作业会让后续请求一直排队")
        if statement_timeout == "0":
            self._say("WARN", "statement_timeout 未设置：慢查询可能占满连接")
        if lock_timeout == "0" or statement_timeout == "0":
            self._say("INFO", "建议连接参数：-c lock_timeout=5000 -c statement_timeout=30000")
            return 1
        return 0

    def _check_master(self, tenant: str) -> int:
        if not WarehouseModel.objects.filter(openid=tenant).exists():
            self._say("FAIL", "缺少仓库主数据：账本无法记录 warehouse_id")
            return 1
        return 0

    def _check_warehouses(self, tenant: str) -> int:
        """当前服务假定单仓：多仓会静默记到第一个仓库上，必须拦住。"""
        count = WarehouseModel.objects.filter(openid=tenant).count()
        if count > 1:
            names = ", ".join(
                WarehouseModel.objects.filter(openid=tenant)
                .values_list("warehouse_name", flat=True)[:3]
            )
            self._say(
                "FAIL",
                f"检测到 {count} 个仓库（{names}...）：当前服务按单仓实现，"
                "会把流水记到第一个仓库上。多仓支持完成前不要开影子期",
            )
            return 1
        if count == 0:
            return 0  # 已由 _check_master 报过
        return 0

    def _check_staging(self, tenant: str) -> int:
        missing = [
            name for name in REQUIRED_STAGING
            if not BinModel.objects.filter(openid=tenant, bin_name=name, is_staging=True).exists()
        ]
        if missing:
            self._say("FAIL", f"缺少暂存库位：{', '.join(missing)}（上架/拣货会失败）")
            return 1
        return 0

    def _check_bin_master(self, tenant: str) -> int:
        # 暂存位不参与区域/容量要求：它们是流程内的临时区，不是拣货面。
        # 把它们算进来会让严格预检出现"永远存在的警告"，最终教人忽略预检。
        pickable = BinModel.objects.filter(
            openid=tenant, is_delete=False, is_staging=False
        )
        total = pickable.count()
        if total == 0:
            self._say("WARN", "没有任何常规库位记录（只有暂存位）")
            return 1
        no_zone = pickable.filter(zone_id__isnull=True).count()
        no_cap = pickable.filter(capacity__isnull=True).count()
        if no_zone:
            self._say("WARN", f"{no_zone}/{total} 个库位未设置区域：区域亲和会退化为默认顺序")
        if no_cap:
            self._say("WARN", f"{no_cap}/{total} 个库位未设置容量：容量约束不生效")
        return 1 if (no_zone or no_cap) else 0

    def _check_negative(self, tenant: str) -> int:
        bad = StockBalance.objects.filter(tenant_id=tenant, qty__lt=0).count()
        if bad:
            self._say("FAIL", f"{bad} 条账本余额为负：说明历史数据已不一致")
            return 1
        return 0

    def _check_reconcile(self, tenant: str) -> int:
        """六层全查：只查三层却宣称"对账无差异"，等于给了一个假保证。"""
        layers = {
            "单头": len(reconcile(tenant, StockListModel)),
            "库位": len(reconcile_stockbin(tenant, StockBinModel)),
            "预占": len(reconcile_allocation(tenant)),
            "欠货": len(backorder_diffs(tenant, StockListModel)),
            "派生": len(reconcile_derived(tenant, StockListModel)),
            "承诺": len(reconcile_commitments(tenant, StockListModel)),
        }
        total = sum(layers.values())
        if total:
            detail = " / ".join(f"{k} {v}" for k, v in layers.items() if v)
            self._say("FAIL", f"当前已有 {total} 条差异（{detail}）：先修数据再开影子期")
            return 1
        self._say("PASS", "六层对账当前无差异")
        return 0

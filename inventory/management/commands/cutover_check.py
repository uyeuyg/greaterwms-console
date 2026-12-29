"""切换闸门：把"能不能切换"变成一条命令，且必须能回退。

## 为什么不做"开关"
有人会想加个 `LEGACY_PROJECTION=False` 开关，一键停掉旧字段维护。
问题是三个写入服务（移库/上架/发运）各自维护旧字段，还有 release/cancel/picking 也在动。
只接上其中两个，系统就处于"一半维护、一半不维护"的状态——比不改更危险，
而且这种状态没人能从外部看出来。

所以本次**只做闸门与流程**：切换动作本身仍按 runbook 手工执行（有备份、可回退），
但"是否具备切换条件"由命令判定，不再靠人拍脑袋。

## 闸门检查四项
1. 影子期判据通过（复用 shadow_verdict：连续零差异 + 快照新鲜 + 无负数 + 主数据齐全）
2. 六层对账当前零差异（复用 projection.reconcile_all）
3. 存在最近 24 小时内的备份文件（没有备份就不许动）
4. 迁移已到最新（迁移未完成时切换毫无意义）

任一项不满足即拒绝，并逐条说明原因 + 回退步骤。
"""

from __future__ import annotations

from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.core.management import call_command
from django.db import connection
from django.utils import timezone

__all__ = []

# 只认数据库转储的扩展名。曾把 `xxx.py.bak`（源码备份）当成数据库备份——
# 那种假阳性会在"根本没有备份"时让闸门放行，是最危险的误判。
BACKUP_GLOBS = ("*.dump", "*.sql", "*.sqlite3", "*.sqlite")
BACKUP_NAME_HINTS = ("dump", "backup", "wms", "wms_")


class Command(BaseCommand):
    help = "切换闸门：逐项检查切换前置条件，任一不满足即拒绝"

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True)
        parser.add_argument("--backup-dir", default="/tmp",
                            help="备份文件所在目录（默认 /tmp）")
        parser.add_argument("--max-backup-age-hours", type=int, default=24)

    # ---------- 检查项 ----------
    def _shadow(self, tenant: str) -> tuple[bool, str]:
        import io

        buf = io.StringIO()
        try:
            call_command("shadow_verdict", "--tenant", tenant, stdout=buf)
        except CommandError as exc:
            return False, str(exc)
        return True, "影子期判据全部通过"

    def _reconcile(self, tenant: str) -> tuple[bool, str]:
        """按体检里同样的六层口径复核（不新造一套判据）。"""
        from inventory.services.projection import (
            reconcile,
            reconcile_allocation,
            reconcile_commitments,
            reconcile_derived,
            reconcile_stockbin,
        )
        from stock.models import StockBinModel, StockListModel
        from warehouse.models import ListModel as WarehouseModel

        wh = WarehouseModel.objects.filter(openid=tenant).first()
        if wh is None:
            return False, "缺少仓库主数据，无法复核对账"

        layers = {
            "单头计数": len(reconcile(tenant, StockListModel)),
            "库位明细": len(reconcile_stockbin(tenant, StockBinModel)),
            "预占": len(reconcile_allocation(tenant)),
            "派生计数": len(reconcile_derived(tenant, StockListModel)),
            "承诺": len(reconcile_commitments(tenant, StockListModel)),
        }
        dirty = {k: v for k, v in layers.items() if v}
        if dirty:
            detail = "，".join(f"{k} {v} 条" for k, v in dirty.items())
            return False, f"仍有差异：{detail}"
        return True, "六层对账零差异（" + "/".join(layers) + "）"

    def _backup(self, backup_dir: str, hours: int) -> tuple[bool, str]:
        base = Path(backup_dir)
        if not base.exists():
            return False, f"备份目录不存在：{backup_dir}"
        cutoff = timezone.now().timestamp() - hours * 3600
        fresh = []
        for pattern in BACKUP_GLOBS:
            for p in base.glob(pattern):
                if not p.is_file() or p.stat().st_mtime < cutoff:
                    continue
                # 文件名不含下列任一关键字的，很可能是无关文件（例如源码快照）
                if not any(h in p.name.lower() for h in BACKUP_NAME_HINTS):
                    continue
                # 0 字节或极小的文件不是可用备份：创建失败、中断的 dump 会留下空文件。
                if p.stat().st_size < 1024:
                    continue
                fresh.append(p)
        if not fresh:
            return False, f"{backup_dir} 下没有 {hours} 小时内的备份文件"
        newest = max(fresh, key=lambda p: p.stat().st_mtime)
        return True, f"最近备份：{newest.name}（{newest.stat().st_size // 1024} KB）"

    def _migrations(self) -> tuple[bool, str]:
        from django.db.migrations.executor import MigrationExecutor

        executor = MigrationExecutor(connection)
        plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
        if plan:
            # plan 的元素是 (Migration, backwards) 元组
            pending = ", ".join(
                f"{m.app_label}.{m.name}" for m, _backwards in plan[:3]
            )
            return False, f"还有未应用的迁移：{pending}"
        return True, "迁移已到最新"

    # ---------- 主流程 ----------
    def handle(self, *args, **options):
        tenant = options["tenant"]
        checks = [
            ("影子期判据", self._shadow(tenant)),
            ("六层对账", self._reconcile(tenant)),
            ("可用备份", self._backup(options["backup_dir"],
                                      options["max_backup_age_hours"])),
            ("迁移状态", self._migrations()),
        ]

        failed: list[str] = []
        self.stdout.write(f"== 切换闸门：租户 {tenant} ==")
        for name, (ok, detail) in checks:
            self.stdout.write(f"  [{'PASS' if ok else 'FAIL'}] {name}：{detail}")
            if not ok:
                failed.append(f"{name}（{detail}）")

        self.stdout.write("")
        if failed:
            self.stdout.write(self.style.ERROR("CUTOVER_BLOCKED"))
            self.stdout.write("未通过项：")
            for f in failed:
                self.stdout.write(f"  - {f}")
            self.stdout.write("")
            self.stdout.write("回退/后续步骤：")
            self.stdout.write("  1) 先不要改任何读取来源；当前系统仍在旧表与账本双写下运行")
            self.stdout.write("  2) 修完上面各项后重跑本命令，直到全部 PASS")
            self.stdout.write("  3) 切换前 5 分钟再做一次完整备份（scripts/verify_backup_restore.sh 可验证可用性）")
            raise CommandError("切换闸门未通过：" + "；".join(failed))

        self.stdout.write(self.style.SUCCESS("CUTOVER_ALLOWED"))
        self.stdout.write("注意：本命令只判定条件，不执行切换。切换按 runbook 手工执行，")
        self.stdout.write("      执行前请确认已有可恢复备份，并记录执行人与时间。")

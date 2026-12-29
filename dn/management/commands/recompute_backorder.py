"""欠货量重算命令：把旧计数刷新成明细事实值。

用途：
- 迁移后一次性对齐（历史数据里 back_order_stock 可能已经偏了）；
- 影子期发现"计数 != 明细之和"时，用它修正**旧字段**（账本不受影响）。

注意：它只改旧字段，不改任何单据，也不改账本。修完必须能在对账里看到变化，
否则说明问题不在这一层。
"""

from django.core.management.base import BaseCommand
from django.db.models import Sum

from dn.models import DnDetailModel
from dn.services.backorder import recompute_backorder

__all__ = []


class Command(BaseCommand):
    help = "按未删除的欠货明细重算 stocklist.back_order_stock"

    def add_arguments(self, parser):
        # 写命令必须指明租户：缺省扫全租户意味着一`次误操作同时改所有租户的旧计数。
        # 只读报告命令默认全租户是运维便利，写命令不该沿用这个便利。
        parser.add_argument("--tenant", required=True, help="要修哪个租户（必填）")
        parser.add_argument("--dry-run", action="store_true", help="只报告不写库")

    def handle(self, *args, **options):
        qs = DnDetailModel.objects.filter(
            back_order_label=True, is_delete=False, openid=options["tenant"],
        )

        pairs = (
            qs.values("openid", "goods_code")
            .annotate(total=Sum("goods_qty"))
            .order_by("openid", "goods_code")
        )

        changed = 0
        for row in pairs:
            tenant, code, expected = row["openid"], row["goods_code"], int(row["total"] or 0)
            if options["dry_run"]:
                self.stdout.write(f"[dry] {tenant}/{code}: 应为 {expected}")
                changed += 1
                continue
            actual = recompute_backorder(tenant, code)
            if actual != expected:
                self.stdout.write(
                    f"异常：{tenant}/{code} 重算后 {actual}，与明细和 {expected} 不一致"
                )
                continue
            self.stdout.write(f"{tenant}/{code}: -> {actual}")
            changed += 1

        self.stdout.write(f"处理 {changed} 个商品")

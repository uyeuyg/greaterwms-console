"""单号重复检测（只读）:给"要不要加唯一约束"提供事实，而不是先改表再发现数据脏。

为什么要它：单号是"读最后一个号 + 1"生成的，且 `asnlist/dnlist` 上**没有唯一约束**，
而明细是按 `asn_code` 字符串关联的。两单同号 = 两家供应商的明细混在一张单里，
收货/分拣会照单全收。

要先知道库里到底有没有同号，才能决定：
- 有 -> 先人工清理，再加约束；
- 没有 -> 可以先加约束，把问题挡在门外。

用法：
    manage.py doc_code_dupes                 # 全租户扫描
    manage.py doc_code_dupes --tenant t
    manage.py doc_code_dupes --fail-on-dupes # 有重复时非零退出（切上线闸门用）
"""

from django.core.management.base import BaseCommand
from django.db.models import Count

from asn.models import AsnListModel
from dn.models import DnListModel


class Command(BaseCommand):
    help = "检测入库单/出库单的单号重复（同租户内），只读"

    def add_arguments(self, parser):
        parser.add_argument("--tenant", default=None, help="只看某租户；默认全部")
        parser.add_argument("--fail-on-dupes", action="store_true",
                            help="发现重复时非零退出")

    def _dupes(self, model, field, tenant):
        qs = model.objects.filter(is_delete=False)
        if tenant:
            qs = qs.filter(openid=tenant)
        return list(
            qs.values("openid", field)
            .annotate(n=Count("id"))
            .filter(n__gt=1)
            .order_by("openid", field)
        )

    def handle(self, *args, **options):
        tenant = options["tenant"]
        asn = self._dupes(AsnListModel, "asn_code", tenant)
        dn = self._dupes(DnListModel, "dn_code", tenant)

        for label, rows in (("入库单", asn), ("出库单", dn)):
            if not rows:
                self.stdout.write(f"{label}：无重复单号")
                continue
            self.stdout.write(f"{label}：{len(rows)} 个单号重复")
            for r in rows[:10]:
                code = r.get("asn_code") or r.get("dn_code")
                self.stdout.write(f"  {r['openid']} / {code} × {r['n']}")
            self.stdout.write(
                "  -> 这些单号下的明细已被混在一起；先按 ops_log 记录清理，再考虑加唯一约束"
            )

        total = len(asn) + len(dn)
        if options["fail_on_dupes"] and total:
            raise SystemExit(1)

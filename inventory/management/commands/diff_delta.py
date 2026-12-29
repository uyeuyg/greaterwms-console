"""B6 半自动：把"这是新增差异还是历史遗留"变成一条命令。

用法：
    manage.py diff_delta --tenant <t>                 # 与窗口内最早的快照比
    manage.py diff_delta --tenant <t> --baseline-days 7 --fail-on-new
    manage.py diff_delta --tenant <t> --json

结论三种：NEW（今天才有）/ PERSISTENT（两次都有）/ RESOLVED（基线有、今天没有）。
基线快照缺某一层明细时判为"不可比"：`--fail-on-new` 同样非零退出——
**无法比对 ≠ 没有新增**。
"""

from django.core.management.base import BaseCommand, CommandError
from inventory.services.diff_delta import NoBaseline, compare_latest


class Command(BaseCommand):
    help = "对比两次对账快照，区分新增差异与历史遗留"

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True)
        parser.add_argument("--baseline-days", type=int, default=7,
                            help="基线取窗口内最早的快照（天），默认 7")
        parser.add_argument("--json", action="store_true")
        parser.add_argument("--fail-on-new", action="store_true",
                            help="出现新增差异时非零退出（供切换闸门/告警使用）")

    def handle(self, *args, **options):
        try:
            result = compare_latest(options["tenant"], options["baseline_days"])
        except NoBaseline as exc:
            raise CommandError(str(exc)) from exc

        if options["json"]:
            import json

            self.stdout.write(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            self.stdout.write(
                f"租户 {result['tenant']}：本次 {result['latest_diff_count']} 条"
                f"（{result['latest_at'][5:16]}） vs 基线 {result['baseline_diff_count']} 条"
                f"（{result['baseline_at'][5:16]}）"
            )
            for layer, info in result["layers"].items():
                if not (info["new_count"] or info["persistent_count"] or info["resolved_count"]):
                    continue
                self.stdout.write(
                    f"  {info['label']}：新增 {info['new_count']} / 遗留 "
                    f"{info['persistent_count']} / 已消除 {info['resolved_count']}"
                )
                for key in info["new"][:3]:
                    self.stdout.write(f"    [新增] {'/'.join(k for k in key if k)}")
            if result["missing_layers"]:
                self.stdout.write(
                    "  基线未记录这些层的明细（不当成无差异）："
                    + "、".join(result["missing_layers"])
                )
            if result["missing_layers"]:
                self.stdout.write(
                    "结论：基线缺层，**无法证明没有新增**（不能当成干净）"
                )
            elif result["new_total"]:
                self.stdout.write(
                    f"结论：有 {result['new_total']} 条新增差异，需要解释来源"
                )
            elif result["persistent_total"]:
                self.stdout.write(
                    f"结论：没有新增；{result['persistent_total']} 条为历史遗留"
                )
            else:
                self.stdout.write("结论：没有差异，也没有历史遗留")

        # 缺层同样非零退出：无法比对 ≠ 没有新增。把它当成干净，是最容易骗过自己的一种错。
        if options["fail_on_new"] and (result["new_total"] or result["missing_layers"]):
            raise SystemExit(1)

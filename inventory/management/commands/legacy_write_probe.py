"""探测"是否还有旧路径在写旧表"（把 C3 从纯人工变成半自动）。

## 为什么需要

清单 C3 是"停止一切对旧表的写入"，判定方式只能人工——但混跑漂移是**永不消失**的
差异来源：只要还有一个旧页面/旧脚本在写 `stocklist`，对账就会一直冒出差异，
而且这些差异会掩盖真实问题。

问题是"旧表被写"本身不能直接当信号：**新代码也在写旧表**（过渡期的双写投影）。
所以要看的是"**旧表动了，但账本/预占/单据都没有对应动作**"。

## 两级置信度（避免变成天天叫的警报）

| 情况 | 判定 | 含义 |
|---|---|---|
| 窗口内**没有任何**账本流水、预占变更、单据更新，但旧表有变更 | **HIGH** | 基本可以确定是旧路径在写 |
| 窗口内有其它活动，但某些商品的旧表变更找不到对应流水/预占/单据 | LOW | 可能只是单据编辑，需人工看一眼 |

只在 HIGH 时建议失败退出（`--fail-on-suspect`）；LOW 只提示。
一条会天天误报的检查最终一定被关掉——所以宁可分级，也不要"一有疑问就红"。

## 已知边界（必须说清）

- 旧页面若"连单据一起改"，本探针抓不到（单据时间戳会掩盖掉）；
- 因此它的最佳用法是**在业务安静期跑**（下班后/周末），此时 HIGH 的结论最可信。
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from inventory.services.legacy_probe import probe_legacy_writes

__all__ = []


class Command(BaseCommand):
    help = "探测是否还有旧路径在写旧表（旧表动了但账本/预占/单据都没动）"

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True, help="租户（openid）")
        parser.add_argument("--minutes", type=int, default=60,
                            help="回看窗口（分钟），默认 60")
        parser.add_argument("--fail-on-suspect", action="store_true",
                            help="出现高置信可疑写入时非零退出（供切换闸门/告警使用）")
        parser.add_argument("--json", action="store_true", help="机器可读输出")

    def handle(self, *args, **options):
        payload = probe_legacy_writes(options["tenant"], options["minutes"])

        if options["json"]:
            import json

            self.stdout.write(json.dumps(payload, ensure_ascii=False))
        else:
            self.stdout.write(
                f"窗口 {payload['window_minutes']} 分钟：旧表变更 "
                f"{len(payload['legacy_touched'])} 个商品，账本/预占变更 "
                f"{len(payload['ledger_touched'])} 个，单据变更={payload['doc_activity']}"
            )
            conf = payload["confidence"]
            if conf == "HIGH":
                self.stdout.write(
                    "LEGACY_WRITE_HIGH：账本/预占/单据全都没动，旧表却被改了"
                    f"（样例：{', '.join(payload['suspect'][:5]) or '-'}）"
                    " —— 基本可以确定还有旧页面或脚本在写旧表"
                )
            elif conf == "LOW":
                self.stdout.write(
                    "LEGACY_WRITE_LOW：以下商品的旧表变更找不到对应流水/预占"
                    f"（样例：{', '.join(payload['suspect'][:5])}）。"
                    "可能只是单据编辑，建议在业务安静期再跑一次"
                )
            else:
                self.stdout.write("LEGACY_WRITE_CLEAN：没有发现旧表被单独写入")

        if payload["confidence"] == "HIGH" and options["fail_on_suspect"]:
            raise SystemExit(1)

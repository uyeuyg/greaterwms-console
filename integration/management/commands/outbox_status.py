"""外发事件运维命令：查看积压、手动投递、重投判死的事件。

为什么要有命令而不是只靠定时任务：判死的事件需要人看一眼才知道该重投还是该改配置，
而"看一眼"必须有个入口。没有入口的机制，在生产上等于不存在。
"""

import json

from django.core.management.base import BaseCommand

from domain.outbox import OutboxState
from integration.models import OutboxEvent
from integration.services import dispatch_pending


class Command(BaseCommand):
    help = "外发事件：查看积压 / 投递 / 重投判死事件"

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True, help="租户（openid）")
        parser.add_argument("--dispatch", action="store_true", help="执行一轮投递")
        parser.add_argument("--limit", type=int, default=200, help="本轮投递上限")
        parser.add_argument(
            "--revive-dead",
            action="store_true",
            help="把判死事件改回待投（修好配置后人工重投）",
        )
        parser.add_argument("--json", action="store_true", help="以 JSON 输出")

    def handle(self, *args, **opts):
        tenant = opts["tenant"]
        result = {"revived": 0, "dispatch": None, "counts": {}}

        if opts["revive_dead"]:
            result["revived"] = OutboxEvent.objects.filter(
                tenant_id=tenant, state=OutboxState.DEAD.value
            ).update(
                state=OutboxState.PENDING.value,
                attempt=0,
                next_retry_at=None,
                dead_reason=None,
            )

        if opts["dispatch"]:
            result["dispatch"] = dispatch_pending(tenant, limit=opts["limit"])

        for state in OutboxState:
            result["counts"][state.value] = OutboxEvent.objects.filter(
                tenant_id=tenant, state=state.value
            ).count()

        if opts["json"]:
            self.stdout.write(json.dumps(result, ensure_ascii=False))
            return

        if opts["revive_dead"]:
            self.stdout.write(f"已复活 {result['revived']} 条判死事件，下一轮会重新投递")
        if result["dispatch"]:
            s = result["dispatch"]
            self.stdout.write(
                f"本轮处理 {s['attempted']} 条：成功 {s['sent']} / "
                f"失败待重试 {s['failed']} / 判死 {s['dead']}"
            )

        counts = result["counts"]
        self.stdout.write("积压情况：" + " / ".join(f"{k} {v}" for k, v in counts.items()))

        dead = OutboxEvent.objects.filter(
            tenant_id=tenant, state=OutboxState.DEAD.value
        ).order_by("-id")[:10]
        for event in dead:
            self.stdout.write(
                f"  判死 {event.event_type}:{event.aggregate_no} "
                f"尝试{event.attempt}次 原因={event.dead_reason} "
                f"末次错误={(event.last_error or '')[:80]}"
            )
        if counts[OutboxState.DEAD.value]:
            self.stdout.write(
                "判死事件不会自动重投；确认对端已修好后用 --revive-dead 重投"
            )

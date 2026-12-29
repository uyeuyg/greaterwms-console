"""运维动作留痕命令（清单 C5）。

用法：
    manage.py ops_log --tenant t --action cutover --operator 张三 \\
        --note "切换完成，备份 2026-12-14 03:00" [--payload '{"version":"abc123"}']
    manage.py ops_log --tenant t --list [--json]

设计取舍：
- `action` 走白名单（见 OpsLog.ACTION_CHOICES），避免"cutover/切换/切"三种写法并存；
- `note` 必填且不为空：没有说明的留痕等于没留；
- 不提供修改/删除：留痕一旦可改就失去意义。
"""

import json

from core.models import OpsLog
from django.core.management.base import BaseCommand, CommandError

VALID_ACTIONS = dict(OpsLog.ACTION_CHOICES)


class Command(BaseCommand):
    help = "记录/查看运维动作（切换、回滚、停旧写、人工修数）"

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True)
        parser.add_argument("--action", choices=list(VALID_ACTIONS), help="动作类型")
        parser.add_argument("--operator", help="操作人")
        parser.add_argument("--note", help="说明（必填）")
        parser.add_argument("--payload", help="附加信息（JSON 字符串）")
        parser.add_argument("--list", action="store_true", help="查看最近记录")
        parser.add_argument("--limit", type=int, default=20)
        parser.add_argument("--json", action="store_true")

    def handle(self, *args, **options):
        tenant = options["tenant"]

        if options["list"]:
            rows = list(OpsLog.objects.filter(tenant_id=tenant)
                        .order_by("-id")[: max(1, options["limit"])])
            if options["json"]:
                self.stdout.write(json.dumps([
                    {"action": r.action, "operator": r.operator_id, "note": r.note,
                     "payload": r.payload, "at": r.occurred_at.isoformat()}
                    for r in rows
                ], ensure_ascii=False, indent=2))
                return
            if not rows:
                self.stdout.write("没有运维记录（切换/回滚/停旧写/人工修数都应当留痕）")
                return
            for r in rows:
                self.stdout.write(
                    f"{r.occurred_at:%m-%d %H:%M}  {r.action:<20} {r.operator_id}  {r.note}"
                )
            return

        # 追加模式
        action = options.get("action")
        operator = (options.get("operator") or "").strip()
        note = (options.get("note") or "").strip()

        if not action:
            raise CommandError("必须用 --action 指定动作类型（" + "/".join(VALID_ACTIONS) + "）")
        if not operator:
            raise CommandError("必须记录操作人（--operator）：没有人的留痕无法追责")
        if len(note) < 2:
            raise CommandError("必须写说明（--note，至少 2 个字）：没有说明的留痕等于没留")

        payload = {}
        if options.get("payload"):
            try:
                payload = json.loads(options["payload"])
            except json.JSONDecodeError as exc:
                raise CommandError(f"--payload 不是合法 JSON：{exc}") from exc
            if not isinstance(payload, dict):
                raise CommandError("--payload 必须是 JSON 对象")

        record = OpsLog.objects.create(
            tenant_id=tenant, action=action, operator_id=operator,
            note=note[:255], payload=payload,
        )
        self.stdout.write(
            f"OPS_LOGGED {record.action} by {record.operator_id} "
            f"at {record.occurred_at:%Y-%m-%d %H:%M:%S}"
        )

"""运维留痕（C5）：切换/回滚这类动作必须能回答"谁、何时、依据什么"。

为什么单独测：这张表的价值全在"不能改、必须填全"上——
一旦允许空说明或自由文本，半年后就会出现"cutover/切换/切"三种写法并存，
统计不了也追不了责。
"""

import io
import json

from core.models import OpsLog
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

TENANT = "tenant-ops"


class OpsLogCommandTest(TestCase):
    def _call(self, *args):
        out = io.StringIO()
        call_command("ops_log", *args, stdout=out)
        return out.getvalue()

    def test_add_requires_operator_and_note(self):
        with self.assertRaises(CommandError) as ctx:
            self._call("--tenant", TENANT, "--action", "cutover", "--note", "切换完成")
        self.assertIn("操作人", str(ctx.exception))

        with self.assertRaises(CommandError) as ctx:
            self._call("--tenant", TENANT, "--action", "cutover", "--operator", "张三",
                       "--note", " ")
        self.assertIn("说明", str(ctx.exception))

    def test_action_must_be_whitelisted(self):
        with self.assertRaises(CommandError):
            self._call("--tenant", TENANT, "--action", "随便写", "--operator", "张三",
                       "--note", "试试")

    def test_log_then_list(self):
        self._call("--tenant", TENANT, "--action", "cutover", "--operator", "张三",
                   "--note", "切换完成，备份 03:00",
                   "--payload", '{"version": "abc123"}')

        row = OpsLog.objects.get(tenant_id=TENANT)
        self.assertEqual((row.action, row.operator_id), ("cutover", "张三"))
        self.assertEqual(row.payload, {"version": "abc123"})

        text = self._call("--tenant", TENANT, "--list")
        self.assertIn("cutover", text)
        self.assertIn("张三", text)
        self.assertIn("切换完成", text)

    def test_list_is_tenant_scoped(self):
        self._call("--tenant", TENANT, "--action", "cutover", "--operator", "张三",
                   "--note", "我们的")
        self._call("--tenant", "other", "--action", "rollback", "--operator", "李四",
                   "--note", "别人的")

        text = self._call("--tenant", TENANT, "--list")
        self.assertIn("我们的", text)
        self.assertNotIn("别人的", text, "运维记录不能跨租户可见")

    def test_empty_list_gives_readable_hint(self):
        text = self._call("--tenant", TENANT, "--list")
        self.assertIn("没有运维记录", text)

    def test_json_list(self):
        self._call("--tenant", TENANT, "--action", "freeze_legacy_write",
                   "--operator", "王五", "--note", "旧页面已下线")
        payload = json.loads(self._call("--tenant", TENANT, "--list", "--json"))
        self.assertEqual(payload[0]["action"], "freeze_legacy_write")
        self.assertEqual(payload[0]["operator"], "王五")
        self.assertIn("at", payload[0])

    def test_payload_must_be_object(self):
        with self.assertRaises(CommandError):
            self._call("--tenant", TENANT, "--action", "manual_fix", "--operator", "张三",
                       "--note", "修数", "--payload", "[1,2,3]")

"""控制台测试：租户隔离、只能人停用、停用立刻生效、流水只给 AI 相关。

为什么这些必须测：控制台是"人能随时接管"的唯一入口。
它自己错了（比如能看别家、或 AI 能自己给自己解禁），比没有控制台更危险。
"""

import json

from core.ai.operator import AiOperator
from core.ai.policy import AiDenied, register_agent
from core.models import OpsLog
from core.tests.test_ai_operator_inbound import DrfHttpClient
from django.test import TestCase
from rest_framework.test import APIClient
from staff.models import ListModel as StaffModel
from userprofile.models import Users as UsersModel

A = "tenant-console-a"
B = "tenant-console-b"


class AiConsoleTest(TestCase):
    def setUp(self):
        # staff 主键是全局的（不是每租户自增），两个租户要用不同 id
        for idx, tenant in enumerate((A, B), start=1):
            UsersModel.objects.create(openid=tenant, name=tenant, appid="wx",
                                      t_code="t", ip="1")
            StaffModel.objects.create(id=idx, staff_name="张三", staff_type="普通",
                                      openid=tenant)
        register_agent(tenant_id=A, agent_id="a-ai", full_access=True, created_by="1")
        register_agent(tenant_id=B, agent_id="b-ai", full_access=True, created_by="1")

    def _get(self, path, token=A):
        client = APIClient()
        resp = client.get(path, HTTP_TOKEN=token)
        return resp.status_code, resp.json()

    def _post(self, path, payload, token=A):
        client = APIClient()
        resp = client.post(path, data=json.dumps(payload), content_type="application/json",
                           HTTP_TOKEN=token)
        return resp.status_code, resp.json()

    def test_page_renders_without_quasar(self):
        # 页面是 HTML，不是 JSON
        client = APIClient()
        resp = client.get("/ai/console/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"\xe4\xbb\x93\xe5\xba\x93\xe7\xae\xa1\xe7\x90\x86\xe5\x8f\xb0", resp.content)

    def test_agents_are_tenant_scoped(self):
        status, body = self._get("/ai/api/agents/", token=A)
        self.assertEqual(status, 200)
        ids = [r["agent_id"] for r in body["results"]]
        self.assertEqual(ids, ["a-ai"], "不能看到别的租户的 AI")

    def test_toggle_must_be_human_and_is_logged(self):
        status, body = self._post("/ai/api/agents/a-ai/toggle/",
                                  {"enabled": False, "by": "ai:a-ai"}, token=A)
        self.assertEqual(body.get("status_code"), 403)
        self.assertIn("必须由人", body["detail"])

        status, body = self._post("/ai/api/agents/a-ai/toggle/",
                                  {"enabled": False, "by": "1"}, token=A)
        self.assertEqual(body.get("enabled"), False)
        self.assertTrue(
            OpsLog.objects.filter(tenant_id=A, action="ai_admin", operator_id="1").exists(),
            "启停要留痕（谁在什么时候停的）",
        )

    def test_disabled_agent_is_blocked_immediately(self):
        """停用后立刻拒绝——控制台的意义就在"马上能停"。"""
        self._post("/ai/api/agents/a-ai/toggle/", {"enabled": False, "by": "1"}, token=A)

        ai = AiOperator(client=DrfHttpClient(A, "1"), tenant_id=A,
                        agent_id="a-ai", staff_id=1)
        with self.assertRaises(AiDenied) as ctx:
            ai.create_asn({"supplier": "S1"})
        self.assertEqual(ctx.exception.code, "agent_disabled")

    def test_logs_are_all_actions_for_this_tenant_only(self):
        """全景台的日志是全量留痕（AI 动作 + 运维动作），但仍只给本租户。"""
        OpsLog.objects.create(tenant_id=A, action="ai_denied", operator_id="ai:a-ai",
                              note="测试拒绝")
        OpsLog.objects.create(tenant_id=A, action="cutover", operator_id="1",
                              note="切换")
        OpsLog.objects.create(tenant_id=B, action="rollback", operator_id="1",
                              note="B 的回滚")
        status, body = self._get("/ai/api/logs/", token=A)
        actions = {r["action"] for r in body["results"]}
        self.assertIn("ai_denied", actions)
        self.assertIn("cutover", actions, "全景台日志应包含运维动作")
        self.assertNotIn("rollback", actions, "不能看到别的租户的留痕")

    def test_cross_tenant_toggle_is_404(self):
        status, body = self._post("/ai/api/agents/b-ai/toggle/",
                                  {"enabled": False, "by": "1"}, token=A)
        self.assertEqual(body.get("status_code"), 404)

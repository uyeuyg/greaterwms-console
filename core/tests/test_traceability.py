"""可观测性：失败必须留下能对上号的痕迹。

三件事要验证：
1. 中间件给每个请求分配 request_id，并回写到响应头（前端带了就沿用）；
2. 错误响应体里带 request_id（前端报错时把这个 id 给运维即可）；
3. 失败会写一条结构化日志，字段包含 request_id / 租户 / 操作人 / 错误码。

为什么值得测：失败的操作会被事务整体回滚，数据库里没有痕迹。
若日志里也没有 id，现场说"刚才失败了几次"就只能靠猜——影子期排查会很难受。
"""

from types import SimpleNamespace

from django.db import OperationalError
from django.test import RequestFactory, TestCase
from rest_framework.exceptions import ValidationError

from core.middleware import RequestIDMiddleware
from utils.my_exceptions import custom_exception_handler


class RequestIDMiddlewareTest(TestCase):
    def test_generates_request_id_and_echoes_header(self):
        def view(request):
            from django.http import HttpResponse
            return HttpResponse("ok", content_type="text/plain")

        mw = RequestIDMiddleware(view)
        resp = mw(RequestFactory().get("/x"))
        self.assertTrue(resp["X-Request-ID"], "响应头必须回写 request_id")
        self.assertEqual(len(resp["X-Request-ID"]), 32, "默认生成 32 位十六进制")

    def test_reuses_incoming_request_id(self):
        def view(request):
            from django.http import HttpResponse
            return HttpResponse("ok", content_type="text/plain")

        mw = RequestIDMiddleware(view)
        resp = mw(RequestFactory().get("/x", HTTP_X_REQUEST_ID="from-gateway"))
        self.assertEqual(resp["X-Request-ID"], "from-gateway",
                         "前端/网关带了就沿用，保证能跨系统串联")


class ErrorTraceabilityTest(TestCase):
    def _req(self, rid="rid-1"):
        req = RequestFactory().post("/api/x", HTTP_OPERATOR="u-9",
                                    HTTP_X_REQUEST_ID=rid)
        req.request_id = rid
        req.auth = SimpleNamespace(openid="tenant-a")
        return req

    def test_error_body_carries_request_id(self):
        ctx = {"request": self._req(), "view": SimpleNamespace(action="create")}
        with self.assertLogs("wms.api", level="WARNING"):     # 保持测试输出干净
            resp = custom_exception_handler(ValidationError("字段不对"), ctx)
        self.assertIsNotNone(resp)
        self.assertEqual(resp.data["request_id"], "rid-1")
        self.assertEqual(resp.data["status_code"], 400)

    def test_failure_is_logged_with_context(self):
        ctx = {"request": self._req("rid-log"), "view": SimpleNamespace(action="create")}
        with self.assertLogs("wms.api", level="WARNING") as captured:
            custom_exception_handler(ValidationError("参数缺失"), ctx)

        line = "\n".join(captured.output)
        for token in ("request_id=rid-log", "tenant=tenant-a", "operator=u-9",
                      "action=create", "path=/api/x"):
            self.assertIn(token, line, f"日志缺少 {token}")

    def test_db_failure_is_logged_and_tagged(self):
        ctx = {"request": self._req("rid-db"), "view": SimpleNamespace(action="update")}
        with self.assertLogs("wms.api", level="WARNING") as captured:
            resp = custom_exception_handler(OperationalError("lock timeout"), ctx)

        self.assertEqual(resp.data["domain_code"], "db_lock_timeout")
        self.assertEqual(resp.data["request_id"], "rid-db")
        self.assertIn("code=db_lock_timeout", "\n".join(captured.output))

    def test_no_request_in_context_does_not_crash(self):
        """后台任务/命令里调用时没有 request，处理器不能因此崩掉。"""
        resp = custom_exception_handler(ValidationError("x"), {})
        self.assertIsNotNone(resp)
        self.assertNotIn("request_id", resp.data)

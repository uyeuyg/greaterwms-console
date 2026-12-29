"""进程内 HTTP 适配：让"对话里下命令"执行时仍走**同一套接口**。

为什么不直接调服务层：会绕过租户校验、状态机前置、旧计数同步、审计——
这正是一直坚持"AI 走人走的路"的原因。对话发生在 Django 进程内，
没有真实端口可连，所以用 Django 的 WSGI 测试句柄在进程内跑完 URL 路由 → 视图 → 序列化。

注意：这是"请求栈模拟"，不是测试专用逻辑；它没有绕过任何中间件与校验。
"""

from __future__ import annotations

import json

from django.test import Client

__all__ = ["InProcessHttp"]


class InProcessHttp:
    def __init__(self, tenant_id: str, staff_id: str | int):
        self._c = Client()
        self.tenant = str(tenant_id)
        self.staff = str(staff_id)

    def request(self, method: str, path: str, payload: dict | None) -> tuple[int, object]:
        kw = {"HTTP_TOKEN": self.tenant, "HTTP_OPERATOR": self.staff}
        if method.upper() == "GET":
            resp = self._c.get(path, **kw)
        else:
            resp = self._c.generic(method.upper(), path,
                                   data=json.dumps(payload or {}),
                                   content_type="application/json", **kw)
        try:
            body = resp.json()
        except Exception:                     # noqa: BLE001 - 非 JSON 响应也要能回传
            body = {"raw": resp.content[:200].decode("utf-8", "replace")}
        return resp.status_code, body

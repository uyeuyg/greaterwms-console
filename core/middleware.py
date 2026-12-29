"""请求标识中间件：给每个请求一个可追查的 id。

为什么需要：失败的操作会被事务整体回滚，数据库里不留痕迹；
现场报"刚才失败了几次"时，没有 id 就无法把用户描述和服务器日志对上。

取舍：id 一律回写到响应头 `X-Request-ID`（不改响应体，避免影响前端解析）；
前端已带（网关或客户端生成）则沿用，保证跨系统可串联。
"""

from uuid import uuid4

HEADER = "X-Request-ID"


class RequestIDMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        incoming = request.META.get("HTTP_X_REQUEST_ID", "").strip()
        request.request_id = incoming or uuid4().hex
        response = self.get_response(request)
        response[HEADER] = request.request_id
        return response

"""全局异常处理器：在**不改变现有约定**的前提下补齐数据库故障提示。

两个约定（原样保留，改动会破坏前端）：
1. HTTP 状态恒为 200，真实状态码放在 body 的 `status_code`；
2. 业务异常（DRF APIException）由 DRF 默认处理器转换，这里只加字段。

补充的部分：数据库故障原先被 `pass` 吞掉，前端只能看到"未知错误"。
仓库作业最常见的两类是锁等待超时与连接中断，必须给出可辨识、可重试的提示。
"""

from django.db import DatabaseError, InterfaceError
from rest_framework.response import Response
from rest_framework.views import exception_handler

# 这些片段出现在 psycopg 的错误消息里（PG 原文，中文环境也是英文）
LOCK_HINTS = ("lock timeout", "canceling statement due to lock", "deadlock detected",
              "statement timeout", "canceling statement due to statement timeout")
CONN_HINTS = ("connection", "server closed the connection", "terminating connection",
              "could not connect", "connection reset")


def describe_db_error(exc: DatabaseError) -> tuple[str, str, bool]:
    """返回 (用户可读消息, 错误码, 是否可重试)。"""
    text = str(exc).lower()
    if any(h in text for h in LOCK_HINTS):
        if "deadlock" in text:
            return ("该货物正被其它作业占用（死锁），请稍后重试", "db_deadlock", True)
        return ("系统繁忙：该货物正被其它作业处理，请稍后重试", "db_lock_timeout", True)
    if isinstance(exc, InterfaceError) or any(h in text for h in CONN_HINTS):
        return ("数据库连接中断，请重试；若持续出现请联系管理员", "db_connection_lost", True)
    return ("数据库错误，请稍后重试", "db_error", False)


import logging

api_logger = logging.getLogger("wms.api")


def _log_failure(exc, context, status: int, code: str) -> None:
    """失败留痕：一次操作失败时，数据库会整体回滚，日志是唯一线索。"""
    request = (context or {}).get("request")
    if request is None:
        return
    auth = getattr(request, "auth", None)
    api_logger.warning(
        "api_failure request_id=%s tenant=%s operator=%s action=%s "
        "method=%s path=%s code=%s status=%s detail=%s",
        getattr(request, "request_id", "-"),
        getattr(auth, "openid", "-"),
        request.META.get("HTTP_OPERATOR", "-"),
        getattr((context or {}).get("view"), "action", "-"),
        getattr(request, "method", "-"),
        getattr(request, "path", "-"),
        code,
        status,
        str(exc)[:200],
    )


def _with_request_id(data, context):
    request = (context or {}).get("request")
    rid = getattr(request, "request_id", "") if request is not None else ""
    if not rid:
        return data
    if isinstance(data, dict):
        data.setdefault("request_id", rid)
        return data
    return {"detail": data, "request_id": rid}


def custom_exception_handler(exc, context):
    response = exception_handler(exc, context)

    if response is not None:
        # DRF 的错误体不一定是 dict：ValidationError 传入列表时 data 是 list，
        # 原实现直接下标赋值会抛 TypeError，把「参数校验失败」变成 500。
        _log_failure(exc, context, response.status_code,
                     getattr(exc, "domain_code", type(exc).__name__))
        if isinstance(response.data, dict):
            response.data["status_code"] = response.status_code
            return Response(_with_request_id(response.data, context))
        return Response(_with_request_id({
            "detail": response.data,
            "status_code": response.status_code,
        }, context))

    # 以下只处理 DRF 未识别的异常；保持 HTTP 200 + body.status_code 的既有约定
    if isinstance(exc, DatabaseError):
        detail, code, retryable = describe_db_error(exc)
        status = 503 if code.startswith("db_") else 500
        _log_failure(exc, context, status, code)
        return Response(_with_request_id({
            "detail": detail,
            "domain_code": code,
            "retryable": retryable,
            "status_code": status,
        }, context))

    return None

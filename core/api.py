"""领域异常与 HTTP 的唯一转换边界。

视图层不再自己编状态码：领域说什么，这里就映射成什么。
为兼容既有前端，响应体仍保持 `{"detail": "..."}` 的形状，只把状态码从
一律 500 改成有语义的 409 / 422 / 403。
"""

from rest_framework.exceptions import APIException

from domain.errors import DomainError

__all__ = ["DomainAPIException", "payload_for_audit", "resolve_operator"]


class DomainAPIException(APIException):
    """把 DomainError 转成 DRF 异常，保留状态码与领域 code。"""

    def __init__(self, exc: DomainError):
        self.status_code = exc.http_status
        self.domain_code = exc.code
        super().__init__(detail=str(exc))


def resolve_operator(request) -> str:
    """取操作人，用于审计。

    优先 HTTP_OPERATOR（现有前端在扫码/作业场景会带）；缺失时降级为租户键，
    仍可追溯到户，但不精确到人——这是已知的可观测性缺口，记录在案。
    """
    operator = request.META.get("HTTP_OPERATOR")
    if operator:
        return str(operator)
    auth = getattr(request, "auth", None)
    openid = getattr(auth, "openid", None)
    return str(openid) if openid else "unknown"


def payload_for_audit(request) -> dict:
    """把请求体压成可 JSON 序列化的字典，用于审计指纹。"""
    data = getattr(request, "data", None)
    if isinstance(data, dict):
        return dict(data)
    if hasattr(data, "dict"):
        return dict(data.dict())
    return {"raw": str(data)}


def staff_name_of(request) -> str:
    """把 HTTP_OPERATOR 解析成员工姓名；非数字或查不到时回退为操作者标识。

    旧实现直接 filter(id=HTTP_OPERATOR)：请求头不是纯数字时抛 ValueError（500），
    查不到时取 None.staff_name 抛 AttributeError（500）。两种都兜住。
    """
    from staff.models import ListModel as StaffModel

    raw = request.META.get("HTTP_OPERATOR")
    try:
        staff_id = int(raw)
    except (TypeError, ValueError):
        return resolve_operator(request)
    obj = StaffModel.objects.filter(openid=request.auth.openid, id=staff_id).first()
    return obj.staff_name if obj is not None else resolve_operator(request)

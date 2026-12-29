"""领域异常：把"操作非法"和"服务打挂了"分开。

对外映射由接口层负责，这里只声明语义与默认 HTTP 状态码。
"""


class DomainError(Exception):
    """所有领域异常的根。消息只写给人看，程序员判断请用 code。"""

    code = "domain_error"
    http_status = 500

    def to_api_error(self) -> dict:
        return {"code": self.code, "detail": str(self)}


class IllegalTransition(DomainError):
    """当前状态不接受该事件。含重复提交同一事件：第二次必然命中。"""

    code = "illegal_transition"
    http_status = 409


class PreconditionFailed(DomainError):
    """状态允许该事件，但业务前置不满足（无明细、库位不存在、数量不合法等）。"""

    code = "precondition_failed"
    http_status = 422


class PermissionDenied(DomainError):
    """非本租户或无权操作该单据。"""

    code = "permission_denied"
    http_status = 403

"""数据库故障到接口提示的映射测试。

为什么要测：锁等待超时、连接中断是生产里最常见的两类故障，
若被吞成「未知错误」，现场只会重复点击、把压力放大。
这里验证三件事：
1. 锁超时给出"请稍后重试"且 retryable=True；
2. 连接中断给出对应提示；
3. 其它数据库错误不会被误标成可重试（避免误导前端无限重试）。
4. 既有约定不变：业务异常的 body 里仍带 status_code。
"""

from django.db import DatabaseError, InterfaceError, OperationalError
from django.test import TestCase
from rest_framework.exceptions import ValidationError

from utils.my_exceptions import custom_exception_handler, describe_db_error


class DbErrorMappingTest(TestCase):
    def test_lock_timeout_is_retryable(self):
        exc = OperationalError(
            "canceling statement due to lock timeout"
        )
        detail, code, retryable = describe_db_error(exc)
        self.assertEqual(code, "db_lock_timeout")
        self.assertTrue(retryable)
        self.assertIn("稍后重试", detail)

    def test_deadlock_has_its_own_code(self):
        _detail, code, retryable = describe_db_error(
            OperationalError("deadlock detected")
        )
        self.assertEqual(code, "db_deadlock")
        self.assertTrue(retryable)

    def test_statement_timeout_is_retryable(self):
        _d, code, retryable = describe_db_error(
            OperationalError("canceling statement due to statement timeout")
        )
        self.assertEqual(code, "db_lock_timeout")
        self.assertTrue(retryable)

    def test_connection_lost(self):
        _d, code, retryable = describe_db_error(
            InterfaceError("server closed the connection unexpectedly")
        )
        self.assertEqual(code, "db_connection_lost")
        self.assertTrue(retryable)

    def test_generic_db_error_not_retryable(self):
        """不能把"约束冲突"这类错标成可重试：前端会无限重试。"""
        _d, code, retryable = describe_db_error(
            DatabaseError('duplicate key value violates unique constraint')
        )
        self.assertEqual(code, "db_error")
        self.assertFalse(retryable)

    def test_handler_returns_retryable_body(self):
        resp = custom_exception_handler(OperationalError("lock timeout"), {})
        self.assertIsNotNone(resp)
        self.assertEqual(resp.status_code, 200, "既有约定：HTTP 恒为 200")
        self.assertEqual(resp.data["status_code"], 503)
        self.assertTrue(resp.data["retryable"])

    def test_business_exception_body_keeps_status_code(self):
        resp = custom_exception_handler(ValidationError("字段不对"), {})
        self.assertIsNotNone(resp)
        self.assertEqual(resp.data["status_code"], 400)
        self.assertNotIn("retryable", resp.data)

    def test_unknown_exception_is_not_swallowed(self):
        """未知异常交回 DRF（表现为 500），不要伪装成"可重试"。"""
        self.assertIsNone(custom_exception_handler(RuntimeError("boom"), {}))

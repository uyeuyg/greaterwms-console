"""大模型适配层（本地 / 外部）与对话工具调用闭环。

不打真实网络：用 mock 顶替 urlopen，断言请求 URL、鉴权头、请求体；
再用 mock 的 complete 跑通"模型要求调工具 → 执行 → 模型收尾"的闭环。
"""

import io
import json
import os
import urllib.error
from unittest.mock import MagicMock, patch

from core.ai import chat, llm
from core.ai.llm import LlmError
from core.ai.policy import register_agent
from django.test import TestCase

LOCAL = {"WMS_LOCAL_LLM_BASE_URL": "http://127.0.0.1:11434/v1",
         "WMS_LOCAL_LLM_MODEL": "qwen2.5:7b"}
EXTERNAL = {"WMS_LLM_BASE_URL": "https://api.example.com/v1",
            "WMS_LLM_API_KEY": "sk-test", "WMS_LLM_MODEL": "gpt-4o-mini"}


def _env(**extra):
    base = {k: "" for k in ("WMS_LOCAL_LLM_BASE_URL", "WMS_LOCAL_LLM_MODEL",
                            "WMS_LOCAL_LLM_API_KEY", "WMS_LLM_BASE_URL", "WMS_LLM_API_KEY",
                            "WMS_LLM_MODEL", "WMS_LLM_PROVIDER",
                            "WMS_LOCAL_LLM_TIMEOUT", "WMS_LLM_TIMEOUT")}
    base.update(extra)
    return patch.dict(os.environ, base, clear=False)


class FakeResp:
    def __init__(self, body):
        self._b = json.dumps(body).encode("utf-8")

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class ProviderSelectTest(TestCase):
    def test_none_configured(self):
        with _env():
            self.assertEqual(llm.available_providers(), [])
            self.assertIsNone(llm.choose_provider())

    def test_auto_prefers_local_then_external(self):
        with _env(**LOCAL):
            self.assertEqual(llm.choose_provider().name, "local")
        with _env(**EXTERNAL):
            self.assertEqual(llm.choose_provider().name, "external")
        with _env(**{**LOCAL, **EXTERNAL}):
            self.assertEqual(llm.choose_provider().name, "local", "auto 本地优先")

    def test_explicit_provider(self):
        with _env(WMS_LLM_PROVIDER="external", **{**LOCAL, **EXTERNAL}):
            self.assertEqual(llm.choose_provider().name, "external")
        with _env(WMS_LLM_PROVIDER="local", **EXTERNAL):
            self.assertIsNone(llm.choose_provider(), "指定本但只配了外部 -> None")


class CompleteTest(TestCase):
    def _payload(self, **extra):
        return {"choices": [{"message": {"content": "你好", "tool_calls": list(extra.get("calls", []))}}]}

    def test_local_has_no_auth_header(self):
        with _env(**LOCAL), patch("urllib.request.urlopen") as up:
            up.return_value = FakeResp(self._payload())
            out = llm.complete([{"role": "user", "content": "hi"}])
            req = up.call_args[0][0]
            self.assertEqual(req.full_url, "http://127.0.0.1:11434/v1/chat/completions")
            self.assertIsNone(req.get_header("Authorization"))
            self.assertEqual(out["content"], "你好")
            self.assertEqual(out["provider"], "local")
            body = json.loads(req.data)
            self.assertEqual(body["model"], "qwen2.5:7b")
            self.assertEqual(body["temperature"], 0)
            self.assertNotIn("tools", body)

    def test_external_sends_bearer_and_tools(self):
        with _env(**EXTERNAL), patch("urllib.request.urlopen") as up:
            up.return_value = FakeResp(self._payload())
            tools = [{"type": "function", "function": {"name": "x", "parameters": {}}}]
            llm.complete([{"role": "user", "content": "hi"}], tools=tools)
            req = up.call_args[0][0]
            self.assertEqual(req.get_header("Authorization"), "Bearer sk-test")
            body = json.loads(req.data)
            self.assertEqual(body["tool_choice"], "auto")
            self.assertEqual(len(body["tools"]), 1)

    def test_http_error_wrapped_without_key(self):
        err = urllib.error.HTTPError("u", 401, "Unauthorized", {}, io.BytesIO(b"bad key"))
        with _env(**EXTERNAL), patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(LlmError) as ctx:
                llm.complete([{"role": "user", "content": "hi"}])
            self.assertIn("401", str(ctx.exception))
            self.assertNotIn("sk-test", str(ctx.exception), "错误信息里不能带 key")

    def test_network_error_wrapped(self):
        with _env(**LOCAL), patch("urllib.request.urlopen", side_effect=ConnectionError("boom")):
            with self.assertRaises(LlmError):
                llm.complete([{"role": "user", "content": "hi"}])

    def test_no_provider_raises(self):
        with _env():
            with self.assertRaises(LlmError):
                llm.complete([{"role": "user", "content": "hi"}])


class LlmToolLoopTest(TestCase):
    def test_tool_call_executes_then_model_wraps_up(self):
        register_agent(tenant_id="t-llm", agent_id="a1", full_access=True)
        first = {"content": "", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "asn_receive", "arguments": '{"doc":"ASN-X"}'}}],
            "provider": "local", "model": "m"}
        second = {"content": "已经帮你到货确认好了。", "tool_calls": [],
                  "provider": "local", "model": "m"}

        with _env(**LOCAL), \
             patch("core.ai.llm.complete", side_effect=[first, second]) as comp, \
             patch("core.ai.chat.execute", return_value={
                 "ok": True, "action": "asn.receive", "reply": "已完成到货确认",
                 "evidence": ["asn.receive ASN-X"]}) as ex:
            out = chat.llm_try("t-llm", "a1", "1", "帮我把 ASN-X 到货")

        self.assertEqual(out["reply"], "已经帮你到货确认好了。")
        self.assertEqual(out["executed"], ["asn.receive"])
        self.assertTrue(any(e.startswith("model=local/") for e in out["evidence"]))
        ex.assert_called_once()
        self.assertEqual(ex.call_args[0][3], "asn.receive")
        self.assertEqual(comp.call_count, 2)

    def test_no_provider_returns_none(self):
        with _env():
            self.assertIsNone(chat.llm_try("t", "a", "1", "hi"))


class LlmGuardsTest(TestCase):
    """模型不可信：重复调用不重复执行、动作有上限、轮次用完要文字收尾。"""

    def _call(self, name, args, cid="c1"):
        return {"id": cid, "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}

    def test_duplicate_tool_call_executed_once(self):
        from core.ai import chat as c
        register_agent(tenant_id="t-g", agent_id="a1", full_access=True)
        dup = self._call("asn_receive", {"doc": "ASN-1"}, "c1")
        dup2 = self._call("asn_receive", {"doc": "ASN-1"}, "c2")
        first = {"content": "", "tool_calls": [dup], "provider": "local", "model": "m"}
        second = {"content": "", "tool_calls": [dup2], "provider": "local", "model": "m"}
        third = {"content": "好了", "tool_calls": [], "provider": "local", "model": "m"}
        with _env(**LOCAL), \
             patch("core.ai.llm.complete", side_effect=[first, second, third]), \
             patch("core.ai.chat.execute", return_value={
                 "ok": True, "action": "asn.receive", "reply": "完成", "evidence": []}) as ex:
            out = c.llm_try("t-g", "a1", "1", "到货 ASN-1")
        self.assertEqual(ex.call_count, 1, "同一动作同一参数只应执行一次")
        self.assertEqual(out["executed"], ["asn.receive"])

    def test_actions_capped_at_three(self):
        from core.ai import chat as c
        register_agent(tenant_id="t-g2", agent_id="a1", full_access=True)
        calls = [self._call("asn_receive", {"doc": f"ASN-{i}"}, f"c{i}") for i in range(5)]
        rounds = [{"content": "", "tool_calls": [calls[0], calls[1], calls[2]],
                   "provider": "local", "model": "m"},
                  {"content": "", "tool_calls": [calls[3]], "provider": "local", "model": "m"},
                  {"content": "收尾", "tool_calls": [], "provider": "local", "model": "m"}]
        with _env(**LOCAL), \
             patch("core.ai.llm.complete", side_effect=rounds), \
             patch("core.ai.chat.execute", return_value={
                 "ok": True, "action": "asn.receive", "reply": "完成", "evidence": []}) as ex:
            c.llm_try("t-g2", "a1", "1", "批量到货")
        self.assertEqual(ex.call_count, 3, "最多执行 3 个动作")

    def test_exhausted_rounds_asks_text_only_tail(self):
        from core.ai import chat as c
        register_agent(tenant_id="t-g3", agent_id="a1", full_access=True)
        tc = {"content": "", "tool_calls": [self._call("asn_receive", {"doc": "ASN-X"})],
              "provider": "local", "model": "m"}
        seen_tools_flags = []

        def fake_complete(messages, tools=None, provider=None, provider_name=None):
            seen_tools_flags.append(tools is not None)
            if len(seen_tools_flags) <= 3:
                return dict(tc)
            return {"content": "收尾了", "tool_calls": [], "provider": "local", "model": "m"}

        with _env(**LOCAL), \
             patch("core.ai.llm.complete", side_effect=fake_complete), \
             patch("core.ai.chat.execute", return_value={
                 "ok": True, "action": "asn.receive", "reply": "完成", "evidence": []}):
            out = c.llm_try("t-g3", "a1", "1", "到货")
        self.assertEqual(seen_tools_flags[-1], False, "最后一轮应不带 tools 只要文字")
        self.assertIn("收尾", out["reply"])

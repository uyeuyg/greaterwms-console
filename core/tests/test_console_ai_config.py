"""控制台「模型接入」：运行时配置的保存 / 掩码 / 优先级 / 测试连接 / 留痕。

安全约束（都在这里钉死）：

1. 接口与日志**永不出现明文密钥**（只回掩码；OpsLog 的 note/payload 都不带 key）；
2. 保存的文件是运行机本地 `runtime/llm_config.json`（0600，可用 WMS_LLM_CONFIG_FILE 改路径）；
3. 控制台保存的配置优先于环境变量；清除后回落环境变量 / 规则模式；
4. `test` 只发最小请求，不落盘不写日志；错误信息不能把 key 带出去；
5. 写操作不得由 AI 触发（by 不能以 ai: 开头），非法输入统一 422 人话。
"""

import contextlib
import io
import json
import os
import pathlib
import stat
import tempfile
import urllib.error
from unittest.mock import patch

from core.ai import llm
from core.models import OpsLog
from django.test import TestCase
from rest_framework.test import APIClient
from userprofile.models import Users as UsersModel

TENANT = "tenant-ai-cfg"
KEY = "sk-verysecret-abcd1234"

_ENV_KEYS = ("WMS_LOCAL_LLM_BASE_URL", "WMS_LOCAL_LLM_MODEL", "WMS_LOCAL_LLM_API_KEY",
             "WMS_LLM_BASE_URL", "WMS_LLM_API_KEY", "WMS_LLM_MODEL", "WMS_LLM_PROVIDER",
             "WMS_LOCAL_LLM_TIMEOUT", "WMS_LLM_TIMEOUT")


@contextlib.contextmanager
def sandbox(config_path, **extra):
    """清空所有 WMS_LLM_* 环境变量并把配置文件指到临时路径（防本机配置/真实网络干扰）。"""
    env = {k: "" for k in _ENV_KEYS}
    env["WMS_LLM_CONFIG_FILE"] = str(config_path)
    env.update(extra)
    with patch.dict(os.environ, env, clear=False):
        yield


class FakeResp:
    def __init__(self, body):
        self._b = json.dumps(body).encode("utf-8")

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class AiConfigApiTest(TestCase):
    def setUp(self):
        UsersModel.objects.create(openid=TENANT, name=TENANT, appid="wx", t_code="t", ip="1")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cfg = pathlib.Path(self._tmp.name) / "llm_config.json"

    def _get(self, path="/ai/api/ai-config/", token=TENANT):
        r = APIClient().get(path, HTTP_TOKEN=token)
        return r.status_code, r.json()

    def _post(self, body, token=TENANT):
        r = APIClient().post("/ai/api/ai-config/", data=json.dumps(body),
                             content_type="application/json", HTTP_TOKEN=token)
        return r.status_code, r.json()

    # ---------- 读取 / 未配置 ----------
    def test_get_requires_token(self):
        r = APIClient().get("/ai/api/ai-config/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json().get("status_code"), 403)

    def test_get_default_not_configured(self):
        with sandbox(self.cfg):
            _, body = self._get()
            self.assertIsNone(body["effective"]["provider"])
            self.assertFalse(body["runtime"]["saved"])
            self.assertFalse(body["env"]["external"]["has_key"])

    # ---------- 保存 / 掩码 / 文件 ----------
    def test_save_masks_key_and_takes_effect(self):
        with sandbox(self.cfg):
            _, body = self._post({
                "action": "save", "base_url": "https://api.example.com/v1/",
                "model": "test-model", "api_key": KEY, "timeout": 15})
            self.assertTrue(body.get("ok"), body)
            self.assertTrue(body["runtime"]["saved"])
            self.assertEqual(body["runtime"]["base_url"], "https://api.example.com/v1")
            self.assertEqual(body["effective"]["provider"], "external")
            self.assertEqual(body["effective"]["source"], "runtime")
            self.assertEqual(body["effective"]["model"], "test-model")
            self.assertTrue(body["effective"]["has_key"])
            self.assertNotIn(KEY, json.dumps(body), "接口响应不能回显明文 key")
            self.assertIn("…", body["effective"]["key_hint"])

            self.assertTrue(self.cfg.exists())
            stored = json.loads(self.cfg.read_text(encoding="utf-8"))
            self.assertEqual(stored["api_key"], KEY)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(self.cfg.stat().st_mode), 0o600)

            prov = llm.choose_provider()
            self.assertEqual((prov.name, prov.base_url, prov.model, prov.api_key, prov.source),
                             ("external", "https://api.example.com/v1", "test-model", KEY, "runtime"))

            _, view = self._get()
            self.assertNotIn(KEY, json.dumps(view))
            self.assertEqual(view["effective"]["key_hint"], llm.mask_key(KEY))

    def test_blank_key_falls_back_to_env_then_keeps_saved(self):
        env = {"WMS_LLM_BASE_URL": "https://env.example.com/v1", "WMS_LLM_MODEL": "env-model",
               "WMS_LLM_API_KEY": "sk-env-secret-9999"}
        with sandbox(self.cfg, **env):
            _, view = self._get()
            self.assertEqual(view["effective"]["source"], "env")
            self.assertNotIn("sk-env-secret-9999", json.dumps(view))

            # 控制台只改 URL/模型、key 留空 -> 用环境变量里的那把；runtime 优先
            _, body = self._post({"action": "save", "base_url": "https://console.example.com/v1",
                                  "model": "console-model", "api_key": "", "timeout": 20})
            self.assertTrue(body["ok"])
            self.assertFalse(body["runtime"]["has_key"])
            self.assertEqual(body["effective"]["source"], "runtime")
            self.assertTrue(body["effective"]["has_key"])
            self.assertEqual(llm.choose_provider().api_key, "sk-env-secret-9999")

            # 填了新 key -> 用新的；再留空 -> 保留上一把
            self._post({"action": "save", "base_url": "https://console.example.com/v1",
                        "model": "console-model", "api_key": "sk-new-key-123456"})
            self.assertEqual(llm.choose_provider().api_key, "sk-new-key-123456")
            self._post({"action": "save", "base_url": "https://console.example.com/v1",
                        "model": "console-model", "api_key": ""})
            self.assertEqual(llm.choose_provider().api_key, "sk-new-key-123456")

    def test_explicit_local_mode_wins_over_runtime(self):
        with sandbox(self.cfg, WMS_LLM_PROVIDER="local",
                     WMS_LOCAL_LLM_BASE_URL="http://127.0.0.1:11434/v1",
                     WMS_LOCAL_LLM_MODEL="qwen2.5:7b"):
            self._post({"action": "save", "base_url": "https://api.example.com/v1",
                        "model": "m", "api_key": KEY})
            self.assertEqual(llm.choose_provider().name, "local")

    def test_clear_removes_file_and_falls_back(self):
        env = {"WMS_LLM_BASE_URL": "https://env.example.com/v1", "WMS_LLM_MODEL": "env-model",
               "WMS_LLM_API_KEY": "sk-env-secret-9999"}
        with sandbox(self.cfg, **env):
            self._post({"action": "save", "base_url": "https://api.example.com/v1",
                        "model": "m", "api_key": KEY})
            self.assertTrue(self.cfg.exists())
            _, body = self._post({"action": "clear"})
            self.assertTrue(body["ok"])
            self.assertTrue(body["removed"])
            self.assertFalse(self.cfg.exists())
            self.assertEqual(body["effective"]["source"], "env")
            _, again = self._post({"action": "clear"})
            self.assertFalse(again["removed"])

    def test_corrupt_runtime_file_is_ignored(self):
        self.cfg.write_text("{not json", encoding="utf-8")
        with sandbox(self.cfg):
            self.assertIsNone(llm.runtime_config())
            self.assertIsNone(llm.choose_provider())
            _, view = self._get()
            self.assertFalse(view["runtime"]["saved"])

    def test_non_http_scheme_is_rejected(self):
        # 手改配置文件成 file:// 时当未配置；环境变量给 file:// 时在发请求前拒绝（不调用 urlopen）
        self.cfg.write_text(json.dumps({"base_url": "file:///etc/passwd", "model": "m"}),
                            encoding="utf-8")
        with sandbox(self.cfg):
            self.assertIsNone(llm.runtime_config())
            self.assertIsNone(llm.choose_provider())
        env = {"WMS_LLM_BASE_URL": "file:///tmp/model", "WMS_LLM_API_KEY": "sk-test-abcdef",
               "WMS_LLM_MODEL": "m"}
        with sandbox(self.cfg, **env), patch("core.ai.llm.urllib.request.urlopen") as up:
            with self.assertRaises(llm.LlmError):
                llm.complete([{"role": "user", "content": "hi"}])
            up.assert_not_called()

    # ---------- 校验 ----------
    def test_validation_rejects_bad_input(self):
        bad = [
            {"base_url": "ftp://x/v1", "model": "m"},
            {"base_url": "not a url", "model": "m"},
            {"base_url": "https://user:pass@api.example.com/v1", "model": "m"},
            {"base_url": "https://api.example.com/v1", "model": ""},
            {"base_url": "https://api.example.com/v1", "model": "x" * 121},
            {"base_url": "https://api.example.com/v1", "model": "m", "timeout": 0},
            {"base_url": "https://api.example.com/v1", "model": "m", "timeout": 500},
            {"base_url": "https://api.example.com/v1", "model": "m", "timeout": "abc"},
            {"base_url": "https://api.example.com/v1", "model": "m", "api_key": "sk-bad\nnewline"},
        ]
        with sandbox(self.cfg):
            for item in bad:
                _, body = self._post({"action": "save", **item})
                self.assertEqual(body.get("status_code"), 422, item)
                self.assertFalse(self.cfg.exists(), item)

    # ---------- 测试连接 ----------
    def test_probe_sends_minimal_request_and_does_not_persist(self):
        with sandbox(self.cfg), patch("core.ai.llm.urllib.request.urlopen") as up:
            up.return_value = FakeResp({"model": "test-model",
                                        "choices": [{"message": {"content": "pong"}}]})
            _, body = self._post({"action": "test", "base_url": "https://api.example.com/v1",
                                  "model": "test-model", "api_key": KEY, "timeout": 9})
            self.assertTrue(body["ok"], body)
            self.assertEqual(body["model"], "test-model")
            self.assertIsInstance(body["latency_ms"], int)
            req = up.call_args[0][0]
            self.assertEqual(req.full_url, "https://api.example.com/v1/chat/completions")
            self.assertEqual(req.get_header("Authorization"), f"Bearer {KEY}")
            sent = json.loads(req.data)
            self.assertEqual(sent["model"], "test-model")
            self.assertEqual(sent["max_tokens"], 8)
            self.assertNotIn("tools", sent)
            self.assertFalse(self.cfg.exists(), "测试连接不能落盘")
            kinds = [x.payload.get("kind") for x in OpsLog.objects.filter(tenant_id=TENANT)]
            self.assertNotIn("llm_config_save", kinds)

    def test_probe_failure_hides_key(self):
        err = urllib.error.HTTPError("u", 401, "Unauthorized", {}, io.BytesIO(b"invalid api key"))
        with sandbox(self.cfg), patch("core.ai.llm.urllib.request.urlopen", side_effect=err):
            _, body = self._post({"action": "test", "base_url": "https://api.example.com/v1",
                                  "model": "m", "api_key": KEY})
            self.assertFalse(body["ok"])
            self.assertIn("401", body["detail"])
            self.assertNotIn(KEY, body["detail"])

    def test_probe_uses_saved_values_when_blank(self):
        with sandbox(self.cfg), patch("core.ai.llm.urllib.request.urlopen") as up:
            up.return_value = FakeResp({"choices": [{"message": {"content": "ok"}}]})
            self._post({"action": "save", "base_url": "https://api.example.com/v1",
                        "model": "saved-model", "api_key": KEY})
            _, body = self._post({"action": "test", "base_url": "", "model": "",
                                  "api_key": "", "timeout": ""})
            self.assertTrue(body["ok"], body)
            req = up.call_args[0][0]
            self.assertEqual(req.full_url, "https://api.example.com/v1/chat/completions")
            self.assertEqual(json.loads(req.data)["model"], "saved-model")
            self.assertEqual(req.get_header("Authorization"), f"Bearer {KEY}")

    def test_probe_with_nothing_saved_is_422(self):
        with sandbox(self.cfg):
            _, body = self._post({"action": "test", "base_url": "", "model": "", "api_key": ""})
            self.assertEqual(body.get("status_code"), 422)

    # ---------- 留痕 / 权限 / 坏请求 ----------
    def test_ops_log_has_no_key(self):
        with sandbox(self.cfg):
            self._post({"action": "save", "base_url": "https://api.example.com/v1",
                        "model": "m1", "api_key": KEY})
            logs = list(OpsLog.objects.filter(tenant_id=TENANT, action="ai_admin"))
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0].operator_id, "console")
            self.assertNotIn(KEY, logs[0].note)
            self.assertNotIn(KEY, json.dumps(logs[0].payload))
            self.assertEqual(logs[0].payload.get("kind"), "llm_config_save")
            self.assertIn("api.example.com", logs[0].note)
            self._post({"action": "clear"})
            logs2 = list(OpsLog.objects.filter(tenant_id=TENANT, action="ai_admin").order_by("id"))
            self.assertEqual(logs2[-1].payload.get("kind"), "llm_config_clear")
            self.assertNotIn("api_key", json.dumps(logs2[0].payload))

    def test_ai_cannot_change_config(self):
        with sandbox(self.cfg):
            for act in ("save", "test", "clear"):
                _, body = self._post({"action": act, "by": "ai:rules-v1",
                                      "base_url": "https://api.example.com/v1", "model": "m"})
                self.assertEqual(body.get("status_code"), 403, act)
            self.assertFalse(self.cfg.exists())

    def test_bad_requests_are_400_not_500(self):
        with sandbox(self.cfg):
            r = APIClient().post("/ai/api/ai-config/", data="[]",
                                 content_type="application/json", HTTP_TOKEN=TENANT)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json().get("status_code"), 400)
            _, body = self._post({"action": "explode"})
            self.assertEqual(body.get("status_code"), 400)

    def test_config_view_never_exposes_env_key(self):
        env = {"WMS_LLM_BASE_URL": "https://env.example.com/v1", "WMS_LLM_MODEL": "env-model",
               "WMS_LLM_API_KEY": "sk-envsecret12345"}
        with sandbox(self.cfg, **env):
            _, view = self._get()
            self.assertNotIn("sk-envsecret12345", json.dumps(view))
            self.assertEqual(view["effective"]["key_hint"], llm.mask_key("sk-envsecret12345"))

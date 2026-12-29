"""大模型适配层：本地模型、外部模型与「控制台保存的配置」都走 OpenAI 兼容协议。

## 配置从哪来

| 来源 | 位置 | 说明 |
|---|---|---|
| 控制台（运行时配置） | `runtime/llm_config.json`（可用 `WMS_LLM_CONFIG_FILE` 改路径） | 在控制台「AI 大脑 → 模型接入」填写 URL / 密钥 / 模型名后落盘；**0600，不进仓库、源码包与日志** |
| 环境变量（外部） | `WMS_LLM_BASE_URL` / `WMS_LLM_API_KEY` / `WMS_LLM_MODEL` | 兼容原有部署方式 |
| 环境变量（本地） | `WMS_LOCAL_LLM_BASE_URL` / `WMS_LOCAL_LLM_MODEL`（可选 `WMS_LOCAL_LLM_API_KEY`） | Ollama、vLLM、LM Studio：`http://127.0.0.1:11434/v1` |

选择规则（`choose_provider`）：

1. `WMS_LLM_PROVIDER` 显式指定 `local` / `external` 时按指定的找；
2. `auto`（默认）：**控制台保存过外部配置就直接用它**（用户刚填的应当生效），
   否则本地优先、其次外部（数据不出机器、免费、快）；
3. 一个都没配时返回 None，对话自动退回规则引擎（离线也能用）。

## 为什么只做"最小必要"

- 只做 `chat/completions`（含 `tools`），不做流式、不做多模态——用不到的都先不加。
- **发送给模型的内容由调用方决定**：`chat.py` 只送"完成这条命令必需的片段"
  （用户那句话 + 极少量上下文），不送整表、不送客户/供应商名。
- 日志与接口响应里**永不出现明文 api_key**（只给掩码）；错误信息只保留状态码与响应体前 200 字。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "LlmError", "Provider", "available_providers", "choose_provider", "complete",
    "probe", "runtime_config", "config_view", "save_runtime_config",
    "clear_runtime_config", "saved_api_key", "mask_key",
]

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "runtime" / "llm_config.json"
TIMEOUT_MIN, TIMEOUT_MAX = 1.0, 120.0
DEFAULT_TIMEOUT = 20.0


class LlmError(Exception):
    """调用模型失败（网络/认证/格式）。调用方应回退规则引擎，而不是把错误甩给用户。"""


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    model: str
    api_key: str
    timeout: float
    source: str = "env"


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def mask_key(key: str) -> str:
    """密钥只回显掩码：够看出"是不是那一把"，不够还原。"""
    if not key:
        return ""
    if len(key) <= 8:
        return "••••"
    return f"{key[:3]}…{key[-4:]}"


# ---------- 运行时配置（控制台保存，运行机级） ----------
def config_path() -> Path:
    override = _env("WMS_LLM_CONFIG_FILE")
    return Path(override) if override else DEFAULT_CONFIG_PATH


def runtime_config() -> dict | None:
    """读控制台保存的配置。不存在/损坏/必填缺失一律当"未配置"（坏文件不能拖垮对话）。"""
    try:
        raw = json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    base = str(raw.get("base_url") or "").strip().rstrip("/")
    model = str(raw.get("model") or "").strip()
    if not (base and model):
        return None
    parts = urllib.parse.urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    try:
        timeout = float(raw.get("timeout") or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT
    if not (TIMEOUT_MIN <= timeout <= TIMEOUT_MAX):
        timeout = DEFAULT_TIMEOUT
    return {"base_url": base, "model": model,
            "api_key": str(raw.get("api_key") or "").strip(), "timeout": timeout}


def _clean_endpoint(base_url, model, timeout) -> tuple[str, str, float]:
    """校验 URL / 模型名 / 超时；不合格抛 ValueError（人话）。"""
    base = str(base_url or "").strip()
    parts = urllib.parse.urlsplit(base)
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or parts.username or parts.password or any(ch.isspace() for ch in base)
            or len(base) > 300):
        raise ValueError("接口地址必须是 http(s) URL（例：https://api.example.com/v1）")
    model = str(model or "").strip()
    if not model or len(model) > 120 or any(ord(c) < 32 for c in model):
        raise ValueError("请填写模型名称（不超过 120 个字符）")
    try:
        tmo = float(DEFAULT_TIMEOUT if timeout in (None, "") else timeout)
    except (TypeError, ValueError):
        raise ValueError("超时必须是 1–120 之间的秒数")
    if tmo != tmo or not (TIMEOUT_MIN <= tmo <= TIMEOUT_MAX):
        raise ValueError("超时必须是 1–120 之间的秒数")
    return base.rstrip("/"), model, tmo


def _clean_key(api_key) -> str:
    key = str(api_key or "").strip()
    if len(key) > 400 or any(ord(c) < 32 for c in key):
        raise ValueError("API Key 格式不正确")
    return key


def save_runtime_config(*, base_url, api_key, model, timeout=DEFAULT_TIMEOUT,
                        by: str = "console") -> dict:
    """保存控制台配置（原子写、0600）。留空 key = 保留原值（或回落环境变量）。"""
    base, model, tmo = _clean_endpoint(base_url, model, timeout)
    key = _clean_key(api_key)
    old = runtime_config()
    if not key and old:
        key = old["api_key"]

    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    payload = {"version": 1, "base_url": base, "model": model, "api_key": key,
               "timeout": tmo, "updated_by": str(by)[:60]}
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    return {"base_url": base, "model": model, "timeout": tmo,
            "has_key": bool(key), "key_hint": mask_key(key)}


def clear_runtime_config() -> bool:
    """删除控制台配置；返回是否真的删了文件（删后回落到环境变量/规则模式）。"""
    path = config_path()
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


# ---------- provider 解析 ----------
def _local() -> Provider | None:
    base = _env("WMS_LOCAL_LLM_BASE_URL")
    model = _env("WMS_LOCAL_LLM_MODEL")
    if not base or not model:
        return None
    return Provider("local", base.rstrip("/"), model, _env("WMS_LOCAL_LLM_API_KEY"),
                    float(_env("WMS_LOCAL_LLM_TIMEOUT", "20")))


def _external() -> Provider | None:
    rt = runtime_config()
    if rt is not None:
        # 运行时配置优先于环境变量；密钥留空时回落环境变量里的那把
        key = rt["api_key"] or _env("WMS_LLM_API_KEY")
        return Provider("external", rt["base_url"], rt["model"], key, rt["timeout"], "runtime")
    base, key, model = (_env("WMS_LLM_BASE_URL"), _env("WMS_LLM_API_KEY"),
                        _env("WMS_LLM_MODEL"))
    if not (base and key and model):
        return None
    return Provider("external", base.rstrip("/"), model, key,
                    float(_env("WMS_LLM_TIMEOUT", "20")))


def available_providers() -> list[Provider]:
    return [p for p in (_local(), _external()) if p is not None]


def choose_provider(name: str | None = None) -> Provider | None:
    """按 `WMS_LLM_PROVIDER` 选 provider；`auto`：控制台配置优先，其次本地优先、再外部。"""
    want = (name or _env("WMS_LLM_PROVIDER", "auto")).lower()
    provs = {p.name: p for p in available_providers()}
    if want in ("local", "external"):
        return provs.get(want)
    ext = provs.get("external")
    if ext is not None and ext.source == "runtime":
        return ext
    return provs.get("local") or ext


def saved_api_key() -> str:
    """测试连接时补全密钥用：控制台保存的 key，其次环境变量外部 key。"""
    rt = runtime_config()
    return (rt["api_key"] if rt else "") or _env("WMS_LLM_API_KEY")


def config_view() -> dict:
    """给控制台看的状态：只含掩码与来源，绝不含明文密钥。"""
    rt = runtime_config()
    eff = choose_provider()
    env_ext_base, env_ext_model = _env("WMS_LLM_BASE_URL"), _env("WMS_LLM_MODEL")
    env_ext_key = bool(_env("WMS_LLM_API_KEY"))
    env_local_base, env_local_model = _env("WMS_LOCAL_LLM_BASE_URL"), _env("WMS_LOCAL_LLM_MODEL")
    return {
        "runtime": {
            "saved": rt is not None,
            "base_url": rt["base_url"] if rt else "",
            "model": rt["model"] if rt else "",
            "has_key": bool(rt and rt["api_key"]),
            "key_hint": mask_key(rt["api_key"]) if rt and rt["api_key"] else "",
            "timeout": rt["timeout"] if rt else DEFAULT_TIMEOUT,
        },
        "env": {
            "external": {"base_url": env_ext_base, "model": env_ext_model,
                         "has_key": env_ext_key},
            "local": {"base_url": env_local_base, "model": env_local_model},
        },
        "effective": {
            "provider": eff.name if eff else None,
            "source": eff.source if eff else None,
            "base_url": eff.base_url if eff else "",
            "model": eff.model if eff else "",
            "has_key": bool(eff and eff.api_key),
            "key_hint": mask_key(eff.api_key) if eff and eff.api_key else "",
            "timeout": eff.timeout if eff else DEFAULT_TIMEOUT,
        },
    }


# ---------- HTTP 调用（OpenAI 兼容 chat/completions） ----------
def _chat_request(prov: Provider, body: dict) -> dict:
    # 无论配置来自控制台文件还是环境变量，都只允许 http(s)：urlopen 还支持 file: 等 scheme
    if urllib.parse.urlsplit(prov.base_url).scheme not in ("http", "https"):
        raise LlmError("模型接口地址必须是 http(s) URL")
    req = urllib.request.Request(
        f"{prov.base_url}/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={**({"Authorization": f"Bearer {prov.api_key}"} if prov.api_key else {}),
                 "Content-Type": "application/json"},
        method="POST",
    )
    try:
        # scheme 在 _chat_request 开头已限定 http(s)，这里只放行 B310
        with urllib.request.urlopen(req, timeout=prov.timeout) as resp:  # nosec B310
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        # 不把 key 带出去；只留状态码与尾部摘要
        raise LlmError(f"模型返回 HTTP {exc.code}：{exc.read(200)!r}") from exc
    except Exception as exc:  # noqa: BLE001 - 网络层任何异常都归为"模型不可用"
        raise LlmError(f"模型连接失败：{type(exc).__name__}: {str(exc)[:120]}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise LlmError(f"模型返回格式不认识：{raw[:160]}") from exc
    if not isinstance(data, dict):
        raise LlmError(f"模型返回格式不认识：{raw[:160]}")
    return data


def complete(messages: list[dict], *, tools: list[dict] | None = None,
             provider: Provider | None = None, provider_name: str | None = None) -> dict:
    """调一次 chat/completions。返回 {"content": str, "tool_calls": list, "provider", "model"}。"""
    prov = provider or choose_provider(provider_name)
    if prov is None:
        raise LlmError("未配置任何模型 provider（本地/外部都没有）")

    body: dict = {"model": prov.model, "messages": messages, "temperature": 0}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"

    data = _chat_request(prov, body)
    try:
        msg = data["choices"][0]["message"]
    except Exception as exc:  # noqa: BLE001
        raise LlmError(f"模型返回格式不认识：{json.dumps(data, ensure_ascii=False)[:160]}") from exc

    return {"content": msg.get("content") or "",
            "tool_calls": msg.get("tool_calls") or [],
            "provider": prov.name, "model": prov.model}


def probe(*, base_url, api_key, model, timeout=DEFAULT_TIMEOUT) -> dict:
    """用最小请求验证连通性/鉴权/模型名（不改配置、不写日志）。

    成功返回 {"model": 实际模型名, "reply": 回复片段}；失败抛 LlmError。
    """
    base, model, tmo = _clean_endpoint(base_url, model, timeout)
    key = _clean_key(api_key)
    prov = Provider("probe", base, model, key, min(tmo, 30.0), "probe")
    data = _chat_request(prov, {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "temperature": 0, "max_tokens": 8,
    })
    try:
        content = data["choices"][0]["message"].get("content") or ""
    except Exception:  # noqa: BLE001 - 200 但结构不对：连通但不可用，按成功返回空回复
        content = ""
    return {"model": str(data.get("model") or model), "reply": str(content)[:80]}

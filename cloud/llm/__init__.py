"""统一 LLM 适配层：``chat_complete(provider, model, messages, ...)``。

零第三方依赖；所有 HTTP 走 :mod:`cloud.llm.http`（urllib + 退避重试 + 脱敏）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from cloud.env_utils import get_api_key, get_env
from cloud.llm import http as H
from cloud.llm.dashscope import (UNSUPPORTED_SCHEMA_KEYWORDS, DashScopeClient,
                                 clean_json_schema)
from cloud.llm.deepseek import DeepSeekClient
from cloud.llm.extract import (extract_code_block, extract_json_object,
                               extract_slir_text, strip_code_fences)
from cloud.llm.pricing import (USD_CNY_RATE, cost_bundle, estimate_cost_cny,
                               estimate_cost_usd, load_prices, model_price,
                               price_table, usd_cny_rate)

LlmHttpError = H.LlmHttpError
LlmOutputError = H.LlmOutputError
LlmTimeoutError = H.LlmTimeoutError

__all__ = [
    "chat_complete", "provider_client", "available_providers", "provider_status",
    "DeepSeekClient", "DashScopeClient",
    "LlmHttpError", "LlmOutputError", "LlmTimeoutError",
    "extract_slir_text", "extract_json_object", "extract_code_block", "strip_code_fences",
    "estimate_cost_usd", "estimate_cost_cny", "cost_bundle", "model_price",
    "usd_cny_rate", "USD_CNY_RATE", "load_prices", "price_table",
    "clean_json_schema", "UNSUPPORTED_SCHEMA_KEYWORDS",
    "config_path", "load_model_config", "resolve_model", "resolve_asr_tts_config",
    "default_provider",
]

_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config_models.json"
_CLIENT_CACHE: dict[str, Any] = {}


def config_path() -> Path:
    return _CONFIG_PATH


def load_model_config() -> dict:
    """读取 ``cloud/config_models.json``（模型 ID / base_url / 默认参数）。"""
    try:
        return json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _provider_section(provider: str) -> dict:
    cfg = load_model_config()
    p = _canonical(provider)
    if p == "deepseek":
        return dict(cfg.get("deepseek") or {})
    if p == "dashscope":
        return dict(cfg.get("dashscope") or {})
    return {}


def _canonical(provider: str) -> str:
    p = (provider or "").strip().lower()
    if p in ("ds",):
        return "deepseek"
    if p in ("qwen", "bailian", "bailian_deepseek", "aliyun", "bailiand", "dashscope-deepseek"):
        return "dashscope"
    return p


def default_provider() -> str:
    """默认 provider：``TRUSTLOGIC_PROVIDER`` > 配置文件 ``default_provider`` > dashscope。"""
    env_value = get_env("TRUSTLOGIC_PROVIDER")
    if env_value:
        return _canonical(env_value)
    cfg = load_model_config()
    return _canonical(str(cfg.get("default_provider") or "dashscope"))


def resolve_model(provider: str, model: str | None = None, *, purpose: str = "chat") -> str:
    """解析最终模型 ID：显式参数 > 环境变量 > 配置文件 > 内置兜底（不写死在业务逻辑里）。"""
    p = _canonical(provider)
    section = _provider_section(p)
    if model:
        return model
    if p == "deepseek":
        env_name = "TRUSTLOGIC_DEEPSEEK_MODEL" if purpose != "code" else "TRUSTLOGIC_DEEPSEEK_CODE_MODEL"
        return (get_env(env_name) or section.get(f"{purpose}_model")
                or section.get("chat_model") or "deepseek-flash")
    if p == "dashscope":
        # 新名 TRUSTLOGIC_DASHSCOPE_MODEL 优先，兼容旧的 TRUSTLOGIC_QWEN_MODEL
        if purpose != "code":
            env_names = ("TRUSTLOGIC_DASHSCOPE_MODEL", "TRUSTLOGIC_QWEN_MODEL")
        else:
            env_names = ("TRUSTLOGIC_DASHSCOPE_CODE_MODEL", "TRUSTLOGIC_QWEN_CODE_MODEL")
        for env_name in env_names:
            value = get_env(env_name)
            if value:
                return value
        return (section.get(f"{purpose}_model") or section.get("chat_model")
                or "deepseek-v4.1-flash-1214")
    return model or ""


def resolve_asr_tts_config() -> dict:
    """ASR/TTS 模型名、音色与端点（均可用 .env 覆盖）。"""
    section = _provider_section("dashscope")
    return {
        "asr_model": get_env("TRUSTLOGIC_ASR_MODEL") or section.get("asr_model") or "qwen-audio-4-asr",
        "tts_model": get_env("TRUSTLOGIC_TTS_MODEL") or section.get("tts_model") or "cosyvoice-v3-flash",
        "tts_voice": get_env("TRUSTLOGIC_TTS_VOICE") or section.get("tts_voice") or "longanyang",
    }


def provider_client(provider: str, *, model: str | None = None, timeout_s: float = 60.0,
                    retries: int = 3, api_key: str | None = None,
                    base_url: str | None = None):
    """取得（缓存）对应 provider 的客户端实例。"""
    p = _canonical(provider)
    cache_key = f"{p}:{model}:{timeout_s}:{retries}:{base_url}:{bool(api_key)}"
    if cache_key in _CLIENT_CACHE:
        return _CLIENT_CACHE[cache_key]
    resolved = resolve_model(p, model)
    if p == "deepseek":
        client: Any = DeepSeekClient(api_key=api_key, base_url=base_url, model=resolved,
                                     timeout_s=timeout_s, retries=retries)
    elif p == "dashscope":
        client = DashScopeClient(api_key=api_key, base_url=base_url, model=resolved,
                                 timeout_s=timeout_s, retries=retries)
    else:
        raise ValueError(f"未知 LLM provider：{provider!r}（支持 deepseek / dashscope）")
    _CLIENT_CACHE[cache_key] = client
    return client


def available_providers() -> list[str]:
    return ["deepseek", "dashscope"]


def provider_status() -> list[dict]:
    """返回各 provider 的配置状态（**绝不含 key 值**，只说明是否已配置）。"""
    out = []
    preferred = default_provider()
    for p in available_providers():
        section = _provider_section(p)
        key = get_api_key(p)
        base_env = "DEEPSEEK_BASE_URL" if p == "deepseek" else "DASHSCOPE_BASE_URL"
        out.append({
            "provider": p,
            "configured": bool(key),
            "default": p == preferred,
            "key_env": "DEEPSEEK_API_KEY" if p == "deepseek" else "DASHSCOPE_API_KEY",
            "base_url": get_env(base_env) or section.get("base_url"),
            "chat_model": resolve_model(p),
        })
    return out


def chat_complete(
    provider: str,
    model: str | None,
    messages: list[dict],
    response_format: dict | str | None = None,
    temperature: float = 0.2,
    timeout_s: float = 60.0,
    *,
    seed: int | None = None,
    tools: list[dict] | None = None,
    tool_choice: str | dict | None = None,
    max_tokens: int | None = None,
    retries: int = 3,
    api_key: str | None = None,
    base_url: str | None = None,
    client: Any = None,
    enable_thinking: bool | None = None,
) -> dict:
    """统一入口：返回 ``{content, tool_calls, usage, latency_ms, raw_model, provider, cost}``。

    空内容不在此处抛错（由调用方用 :func:`extract_slir_text` / :func:`extract_json_object`
    抛 :class:`LlmOutputError`），但 HTTP 层错误一律抛 :class:`LlmHttpError`。
    ``enable_thinking``：百炼托管 deepseek 默认为 False（防止思考链吃掉 max_tokens）。
    """
    if client is None:
        client = provider_client(provider, model=model, timeout_s=timeout_s, retries=retries,
                                 api_key=api_key, base_url=base_url)
    result = client.chat(
        messages,
        model=model,
        response_format=response_format,
        temperature=temperature,
        seed=seed,
        tools=tools,
        tool_choice=tool_choice,
        max_tokens=max_tokens,
        timeout_s=timeout_s,
        enable_thinking=enable_thinking,
    )
    result.setdefault("usage", {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
    result.setdefault("latency_ms", 0.0)
    return result

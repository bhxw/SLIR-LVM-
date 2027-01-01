"""DeepSeek OpenAI 兼容 Chat Completions 客户端（纯标准库 urllib）。

官方文档（2026-12 核对）：
* Chat Completions：``POST https://api.deepseek.com/chat/completions``
* 模型列表：``GET https://api.deepseek.com/models``
  —— https://api-docs.deepseek.com/zh-cn/api/list-models
* 价格：https://api-docs.deepseek.com/zh-cn/quick_start/pricing/

支持：普通文本（SLIR 文本生成，配 ```slir 围栏剥离）、``response_format={"type":"json_object"}``、
tools / function calling（RQ5 可选工具模式实验）、temperature/seed 透传、
429/5xx 指数退避重试（1s/2s/4s，最多 3 次）、usage token 提取（含缓存命中细分）。
"""
from __future__ import annotations

import time

from cloud.env_utils import get_api_key, get_env, require_env
from cloud.llm import http as H
from cloud.llm.extract import extract_json_object, extract_slir_text
from cloud.llm.pricing import cost_bundle

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_CHAT_MODEL = "deepseek-flash"
DEFAULT_CODE_MODEL = "deepseek-flash"


def resolve_base_url(base_url: str | None = None) -> str:
    url = base_url or get_env("DEEPSEEK_BASE_URL") or DEFAULT_BASE_URL
    return url.rstrip("/")


def _normalize_response_format(response_format: dict | str | None) -> dict | None:
    if response_format is None:
        return None
    if isinstance(response_format, str):
        value = response_format.strip().lower()
        if value in ("json", "json_object"):
            return {"type": "json_object"}
        if value in ("text", "plain", ""):
            return None
        raise ValueError(f"不支持的 response_format 字符串：{response_format!r}")
    return dict(response_format)


class DeepSeekClient:
    """DeepSeek 客户端。``api_key`` 缺省时从 ``DEEPSEEK_API_KEY`` / ``trustlogic/.env`` 读取。"""

    provider = "deepseek"

    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 model: str | None = None, timeout_s: float = H.DEFAULT_TIMEOUT_S,
                 retries: int = H.DEFAULT_RETRIES):
        self._api_key = api_key
        self.base_url = resolve_base_url(base_url)
        self.model = model or get_env("TRUSTLOGIC_DEEPSEEK_MODEL") or DEFAULT_CHAT_MODEL
        self.timeout_s = timeout_s
        self.retries = retries

    @property
    def api_key(self) -> str:
        if self._api_key:
            return self._api_key
        return require_env("DEEPSEEK_API_KEY")

    def has_credentials(self) -> bool:
        return bool(self._api_key or get_api_key("deepseek"))

    # ---------- 模型列表 ----------
    def list_models(self, timeout_s: float | None = None) -> list[dict]:
        """``GET {base_url}/models`` 返回模型元数据列表。"""
        data = H.get_json(f"{self.base_url}/models", auth=self.api_key,
                          timeout_s=timeout_s or self.timeout_s, retries=self.retries)
        items = data.get("data")
        if not isinstance(items, list):
            raise H.LlmOutputError("GET /models 响应缺少 data 列表")
        return [item for item in items if isinstance(item, dict)]

    def model_ids(self, timeout_s: float | None = None) -> list[str]:
        return [str(item.get("id")) for item in self.list_models(timeout_s)]

    # ---------- 对话 ----------
    def chat(
        self,
        messages: list[dict],
        *,
        model: str | None = None,
        response_format: dict | str | None = None,
        temperature: float = 0.2,
        seed: int | None = None,
        tools: list[dict] | None = None,
        tool_choice: str | dict | None = None,
        max_tokens: int | None = None,
        timeout_s: float | None = None,
        enable_thinking: bool | None = None,
        extra: dict | None = None,
    ) -> dict:
        """调用 Chat Completions，返回统一 dict（content/tool_calls/usage/latency_ms/raw_model）。"""
        effective_model = model or self.model
        payload: dict = {"model": effective_model, "messages": messages, "stream": False}
        if temperature is not None:
            payload["temperature"] = float(temperature)
        if seed is not None:
            payload["seed"] = int(seed)
        if max_tokens:
            payload["max_tokens"] = int(max_tokens)
        fmt = _normalize_response_format(response_format)
        if fmt is not None:
            payload["response_format"] = fmt
        if tools:
            payload["tools"] = tools
            if tool_choice:
                payload["tool_choice"] = tool_choice
        if extra:
            payload.update(extra)
        # 官方直连（api.deepseek.com）的思考开关不在本适配器强加；如需对照请通过 extra 显式传入。
        _ = enable_thinking

        started = time.perf_counter()
        data = H.post_json(f"{self.base_url}/chat/completions", payload, auth=self.api_key,
                           timeout_s=timeout_s or self.timeout_s, retries=self.retries)
        latency_ms = (time.perf_counter() - started) * 1000.0
        result = self._parse_completion(data, latency_ms, effective_model)
        # 空内容兜底：有 tool_calls 属正常（tool 模式），否则视为输出异常（绝不把空串当代码）
        content_missing = not (isinstance(result.get("content"), str) and result["content"].strip())
        if content_missing and not result.get("tool_calls"):
            reason = ("finish_reason=length" if result.get("finish_reason") == "length"
                      else ("含 reasoning_content 但无 content" if result.get("reasoning_content")
                            else "content 为空/全空格"))
            result["empty_reason"] = reason
            raise H.LlmOutputError(f"LLM 返回空内容（{reason}），拒绝把空串当作合法输出")
        result["cost"] = self.cost(result["usage"], model=result["raw_model"])
        return result

    def _parse_completion(self, data: dict, latency_ms: float, model: str) -> dict:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise H.LlmOutputError(f"Chat Completions 响应缺少 choices：{str(data)[:300]}")
        choice = choices[0] or {}
        message = choice.get("message") or {}
        if not isinstance(message, dict):
            raise H.LlmOutputError("Chat Completions 响应 message 字段格式异常")
        usage = data.get("usage") or {}
        usage_out = {
            "prompt_tokens": int(usage.get("prompt_tokens", 0) or 0),
            "completion_tokens": int(usage.get("completion_tokens", 0) or 0),
            "total_tokens": int(usage.get("total_tokens", 0) or 0),
        }
        # DeepSeek 返回缓存命中/未命中的细分 token，用于精确成本估算
        if "prompt_cache_hit_tokens" in usage:
            usage_out["prompt_cache_hit_tokens"] = int(usage.get("prompt_cache_hit_tokens") or 0)
        if "prompt_cache_miss_tokens" in usage:
            usage_out["prompt_cache_miss_tokens"] = int(usage.get("prompt_cache_miss_tokens") or 0)
        return {
            "content": message.get("content"),
            "tool_calls": message.get("tool_calls"),
            "reasoning_content": message.get("reasoning_content"),
            "finish_reason": choice.get("finish_reason"),
            "usage": usage_out,
            "latency_ms": round(latency_ms, 3),
            "raw_model": str(data.get("model") or model),
            "provider": "deepseek",
            "request_id": data.get("id") or data.get("request_id"),
        }

    # ---------- 便利封装 ----------
    def chat_slir(self, messages: list[dict], **kwargs) -> dict:
        """普通文本模式生成 SLIR，返回字典并附加 ``slir_text``（空内容抛 LlmOutputError）。"""
        result = self.chat(messages, **kwargs)
        result["slir_text"] = extract_slir_text(result.get("content") or "")
        return result

    def chat_json(self, messages: list[dict], **kwargs) -> dict:
        """JSON mode 生成结构化输出，返回字典并附加 ``json_obj``。"""
        kwargs.setdefault("response_format", {"type": "json_object"})
        result = self.chat(messages, **kwargs)
        result["json_obj"] = extract_json_object(result.get("content") or "")
        return result

    def cost(self, usage: dict, *, model: str | None = None) -> dict:
        usage = usage or {}
        hit = int(usage.get("prompt_cache_hit_tokens", 0) or 0)
        return cost_bundle(model or self.model, int(usage.get("prompt_tokens", 0) or 0),
                           int(usage.get("completion_tokens", 0) or 0), hit)

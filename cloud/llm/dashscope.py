"""阿里云百炼（DashScope）OpenAI 兼容模式客户端 + JSON Schema 关键字清洗。

端点（官方文档 2026-12 核对）：
* 兼容模式 Chat：``POST {base_url}/chat/completions``
  默认 ``https://dashscope.aliyuncs.com/compatible-mode/v1``（``DASHSCOPE_BASE_URL`` 可覆盖）
* 兼容模式模型列表：``GET {base_url}/models``
* 百炼对 JSON Schema 支持不完整，以下关键字递归剔除并记录：
  ``multipleOf, uniqueItems, patternProperties, propertyNames``（见 clean_json_schema）。

**思考模式（已实测）**：百炼托管的 ``deepseek-v4.1-flash-1214`` 默认开启思考，
``max_tokens`` 较小时 ``reasoning_tokens`` 会吃光预算导致 ``content=""``。
本客户端默认在请求体顶层传 ``enable_thinking: false``（可用参数/环境变量
``TRUSTLOGIC_ENABLE_THINKING=1`` 打开做对照），并对空内容做一次自动重试（提高 max_tokens + 关思考）。
"""
from __future__ import annotations

import time

from cloud.env_utils import env_bool, get_api_key, get_env, require_env
from cloud.llm import http as H
from cloud.llm.extract import extract_json_object, extract_slir_text
from cloud.llm.pricing import cost_bundle

DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_CHAT_MODEL = "deepseek-v4.1-flash-1214"

# 百炼兼容模式不支持的 JSON Schema 关键字（递归剔除，剔除项会被记录供审计）。
UNSUPPORTED_SCHEMA_KEYWORDS = ("multipleOf", "uniqueItems", "patternProperties", "propertyNames")


def resolve_base_url(base_url: str | None = None) -> str:
    url = base_url or get_env("DASHSCOPE_BASE_URL") or DEFAULT_BASE_URL
    return url.rstrip("/")


def default_enable_thinking() -> bool:
    """默认关闭思考模式（``TRUSTLOGIC_ENABLE_THINKING=1`` 可全局打开做对照实验）。"""
    return env_bool("TRUSTLOGIC_ENABLE_THINKING", False)


def clean_json_schema(schema: object, *, removed: list[str] | None = None,
                      path: str = "$") -> tuple[object, list[str]]:
    """递归剔除百炼不支持的关键字。返回 ``(cleaned_schema, removed_paths)``。"""
    removed = removed if removed is not None else []
    if isinstance(schema, list):
        return [clean_json_schema(item, removed=removed, path=f"{path}[{i}]")[0]
                for i, item in enumerate(schema)], removed
    if not isinstance(schema, dict):
        return schema, removed
    cleaned: dict = {}
    for key, value in schema.items():
        if key in UNSUPPORTED_SCHEMA_KEYWORDS:
            removed.append(f"{path}.{key}")
            continue
        if isinstance(value, (dict, list)):
            cleaned[key], _ = clean_json_schema(value, removed=removed, path=f"{path}.{key}")
        else:
            cleaned[key] = value
    return cleaned, removed


def model_supports_thinking(model: str) -> bool:
    """只有 deepseek / qwen3 系列接受 ``enable_thinking`` 参数（其它模型传了会 400）。"""
    name = (model or "").lower()
    return ("deepseek" in name) or name.startswith("qwen3") or ("qwen3" in name)


def _is_blank(text: object) -> bool:
    return not (isinstance(text, str) and text.strip())


class DashScopeClient:
    """百炼兼容模式客户端（key 来自 ``DASHSCOPE_API_KEY``）。"""

    provider = "dashscope"

    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 model: str | None = None, timeout_s: float = H.DEFAULT_TIMEOUT_S,
                 retries: int = H.DEFAULT_RETRIES, enable_thinking: bool | None = None,
                 auto_retry_empty: bool = True):
        self._api_key = api_key
        self.base_url = resolve_base_url(base_url)
        self.model = model or get_env("TRUSTLOGIC_QWEN_MODEL") or DEFAULT_CHAT_MODEL
        self.timeout_s = timeout_s
        self.retries = retries
        self.enable_thinking = default_enable_thinking() if enable_thinking is None else bool(enable_thinking)
        self.auto_retry_empty = auto_retry_empty
        self.last_schema_removals: list[str] = []

    @property
    def api_key(self) -> str:
        if self._api_key:
            return self._api_key
        return require_env("DASHSCOPE_API_KEY")

    def has_credentials(self) -> bool:
        return bool(self._api_key or get_api_key("dashscope"))

    def list_models(self, timeout_s: float | None = None) -> list[dict]:
        data = H.get_json(f"{self.base_url}/models", auth=self.api_key,
                          timeout_s=timeout_s or self.timeout_s, retries=self.retries)
        items = data.get("data")
        if not isinstance(items, list):
            raise H.LlmOutputError("GET /models 响应缺少 data 列表")
        return [item for item in items if isinstance(item, dict)]

    def model_ids(self, timeout_s: float | None = None) -> list[str]:
        return [str(item.get("id")) for item in self.list_models(timeout_s)]

    def _normalize_response_format(self, response_format: dict | str | None) -> dict | None:
        if response_format is None:
            return None
        if isinstance(response_format, str):
            value = response_format.strip().lower()
            if value in ("json", "json_object"):
                return {"type": "json_object"}
            if value in ("text", "plain", ""):
                return None
            raise ValueError(f"不支持的 response_format 字符串：{response_format!r}")
        fmt = dict(response_format)
        if fmt.get("type") == "json_schema":
            inner = dict(fmt.get("json_schema") or {})
            schema = inner.get("schema")
            if isinstance(schema, dict):
                cleaned, removed = clean_json_schema(schema)
                self.last_schema_removals = removed
                inner["schema"] = cleaned
            inner.setdefault("name", "slir_ast")
            inner.setdefault("strict", True)
            fmt["json_schema"] = inner
        return fmt

    def _build_payload(self, messages: list[dict], *, model: str, response_format, temperature,
                       seed, tools, tool_choice, max_tokens, enable_thinking, extra) -> dict:
        payload: dict = {"model": model, "messages": messages, "stream": False}
        if temperature is not None:
            payload["temperature"] = float(temperature)
        if seed is not None:
            payload["seed"] = int(seed)
        if max_tokens:
            payload["max_tokens"] = int(max_tokens)
        fmt = self._normalize_response_format(response_format)
        if fmt is not None:
            payload["response_format"] = fmt
        if tools:
            # tools/function calling：百炼托管 deepseek 支持 strict 参数
            payload["tools"] = tools
            if tool_choice:
                payload["tool_choice"] = tool_choice
        thinking = self.enable_thinking if enable_thinking is None else bool(enable_thinking)
        if model_supports_thinking(model):
            payload["enable_thinking"] = bool(thinking)
        if extra:
            payload.update(extra)
        return payload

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
        effective_model = model or self.model
        url = f"{self.base_url}/chat/completions"
        payload = self._build_payload(messages, model=effective_model,
                                      response_format=response_format, temperature=temperature,
                                      seed=seed, tools=tools, tool_choice=tool_choice,
                                      max_tokens=max_tokens, enable_thinking=enable_thinking,
                                      extra=extra)
        started = time.perf_counter()
        data = H.post_json(url, payload, auth=self.api_key,
                           timeout_s=timeout_s or self.timeout_s, retries=self.retries)
        latency_ms = (time.perf_counter() - started) * 1000.0
        result = self._parse_completion(data, latency_ms, effective_model)

        # ---- 空内容兜底：思考链吃光预算时自动提高 max_tokens + 关思考重试一次 ----
        if _is_blank(result.get("content")) and not result.get("tool_calls"):
            reason = ("finish_reason=length（max_tokens 被思考链耗尽）"
                      if result.get("finish_reason") == "length"
                      else ("响应含 reasoning_content 但无 content" if result.get("reasoning_content")
                            else "content 为空/全空格"))
            result["empty_reason"] = reason
            if self.auto_retry_empty:
                retry_payload = dict(payload)
                retry_payload["enable_thinking"] = False
                retry_payload["max_tokens"] = max(1024, int(max_tokens or 0) * 4 or 1024)
                retry_payload.pop("response_format", None) if response_format is None else None
                t2 = time.perf_counter()
                data2 = H.post_json(url, retry_payload, auth=self.api_key,
                                    timeout_s=timeout_s or self.timeout_s, retries=self.retries)
                latency2 = (time.perf_counter() - t2) * 1000.0
                result2 = self._parse_completion(data2, latency2, effective_model)
                result2["retried_empty"] = True
                result2["empty_retry_reason"] = reason
                result2["first_latency_ms"] = result.get("latency_ms")
                result2["latency_ms"] = round(float(result.get("latency_ms", 0.0)) + latency2, 3)
                if _is_blank(result2.get("content")) and not result2.get("tool_calls"):
                    raise H.LlmOutputError(
                        f"LLM 连续两次返回空内容（{reason}）；已在关闭思考模式并提高 max_tokens 后重试仍为空")
                result2["cost"] = self.cost(result2["usage"], model=result2["raw_model"])
                return result2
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
        details = usage.get("completion_tokens_details")
        if isinstance(details, dict) and details.get("reasoning_tokens") is not None:
            usage_out["reasoning_tokens"] = int(details.get("reasoning_tokens") or 0)
        for key in ("prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "cached_tokens"):
            if key in usage:
                usage_out[key] = int(usage.get(key) or 0)
        tool_calls = message.get("tool_calls")
        return {
            "content": message.get("content"),
            "tool_calls": tool_calls,
            "reasoning_content": message.get("reasoning_content"),
            "finish_reason": choice.get("finish_reason"),
            "usage": usage_out,
            "latency_ms": round(latency_ms, 3),
            "raw_model": str(data.get("model") or model),
            "provider": "dashscope",
            "request_id": data.get("id") or data.get("request_id"),
            "schema_keywords_removed": list(self.last_schema_removals),
            "enable_thinking": None if not model_supports_thinking(model) else self.enable_thinking,
        }

    # ---- 便利封装 ----
    def chat_slir(self, messages: list[dict], **kwargs) -> dict:
        result = self.chat(messages, **kwargs)
        result["slir_text"] = extract_slir_text(result.get("content") or "")
        return result

    def chat_json(self, messages: list[dict], schema: dict | None = None, **kwargs) -> dict:
        if schema is None:
            kwargs.setdefault("response_format", {"type": "json_object"})
        else:
            kwargs.setdefault("response_format", {
                "type": "json_schema",
                "json_schema": {"name": "slir_ast", "strict": True, "schema": schema},
            })
        result = self.chat(messages, **kwargs)
        result["json_obj"] = extract_json_object(result.get("content") or "")
        return result

    def cost(self, usage: dict, *, model: str | None = None) -> dict:
        usage = usage or {}
        hit = int(usage.get("prompt_cache_hit_tokens", usage.get("cached_tokens", 0)) or 0)
        return cost_bundle(model or self.model, int(usage.get("prompt_tokens", 0) or 0),
                           int(usage.get("completion_tokens", 0) or 0), hit)

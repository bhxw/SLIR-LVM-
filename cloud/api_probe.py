"""云端 API 连通性探测 CLI（``python -m cloud.api_probe``）。

行为：
* 从环境变量 / ``trustlogic/.env`` 读 key；缺默认 provider 的 key 时**优雅打印缺少的变量名并以退出码 2
  退出**（不抛栈，方便自动化判断）；
* 有 key 时按 **默认 provider（百炼 dashscope）优先** 的顺序探测：
  ``GET /models`` → 普通 chat → JSON object mode → JSON schema mode（含 schema 关键字清洗记录）
  → tools/function-calling 模式 →（可选 ``--thinking``）思考模式对照 →（可选）ASR/TTS 最小调用；
* 结果写 ``cloud/probe_result.json``（**不写 artifacts/metrics 避免与其它任务重名冲突**）；
* 全程 :func:`cloud.env_utils.redact` 脱敏，绝不输出 Key / Authorization 头。

退出码：0 = 关键项全通过；2 = 缺 key（优雅退出）；1 = 有 key 但关键项失败。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from cloud.env_utils import (get_api_key, get_env, key_env_name, load_dotenv,
                             mask_key, redact)
from cloud.llm import (LlmHttpError, LlmOutputError, chat_complete, default_provider,
                       provider_status, resolve_model)

PROBE_RESULT_PATH = Path(__file__).resolve().parent / "probe_result.json"

JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "task": {"type": "string"},
        "period_ms": {"type": "integer", "minimum": 20, "maximum": 1000, "multipleOf": 10},
        "writes": {"type": "array", "items": {"type": "string",
                                              "enum": ["servo1", "servo2", "led_on",
                                                       "led_blink", "alarm"]},
                   "uniqueItems": True},
    },
    "required": ["task", "period_ms"],
    "additionalProperties": False,
}

TOOLS_SPEC = [{
    "type": "function",
    "function": {
        "name": "emit_scene",
        "description": "输出一个 TrustLogic 场景的结构化描述",
        "strict": True,
        "parameters": {
            "type": "object",
            "properties": {
                "task": {"type": "string"},
                "period_ms": {"type": "integer", "minimum": 20, "maximum": 1000},
            },
            "required": ["task", "period_ms"],
            "additionalProperties": False,
        },
    },
}]


def _log(message: str) -> None:
    print(redact(message), flush=True)


def _short(exc: Exception) -> str:
    return redact(str(exc))[:300]


def _json_or_empty(content: str) -> dict:
    try:
        obj = json.loads((content or "").strip())
        return obj if isinstance(obj, dict) else {}
    except json.JSONDecodeError:
        return {}


def probe_models(provider: str, record: dict) -> bool:
    try:
        if not get_api_key(provider):
            record["models"] = {"ok": False, "reason_zh": f"缺少 {key_env_name(provider)}"}
            return False
        from cloud.llm import provider_client
        client = provider_client(provider)
        models = client.list_models()
        ids = [str(m.get("id")) for m in models]
        record["models"] = {"ok": True, "count": len(ids), "ids": ids[:60]}
        _log(f"[{provider}] GET /models 成功，{len(ids)} 个模型：{', '.join(ids[:10])}")
        return True
    except Exception as exc:
        record["models"] = {"ok": False, "reason_zh": _short(exc)}
        _log(f"[{provider}] GET /models 失败：{_short(exc)}")
        return False


def probe_chat(provider: str, record: dict) -> bool:
    model = resolve_model(provider)
    try:
        resp = chat_complete(provider, model, [
            {"role": "system", "content": "你是连通性探测助手，只回一个词。"},
            {"role": "user", "content": "请只回复：OK"},
        ], temperature=0.0, timeout_s=60.0, max_tokens=64, enable_thinking=False)
        content = (resp.get("content") or "").strip()
        usage = resp.get("usage") or {}
        record["chat"] = {
            "ok": bool(content), "model": resp.get("raw_model"), "content": content[:100],
            "usage": usage, "latency_ms": resp.get("latency_ms"),
            "has_reasoning_content": bool(resp.get("reasoning_content")),
            "retried_empty": bool(resp.get("retried_empty")),
            "cost": resp.get("cost"),
        }
        _log(f"[{provider}] chat ok={bool(content)} model={resp.get('raw_model')} "
             f"tokens={usage.get('prompt_tokens')}/{usage.get('completion_tokens')} "
             f"reasoning={usage.get('reasoning_tokens')} latency={resp.get('latency_ms')}ms")
        return bool(content)
    except Exception as exc:
        record["chat"] = {"ok": False, "reason_zh": _short(exc)}
        _log(f"[{provider}] chat 失败：{_short(exc)}")
        return False


def probe_json_mode(provider: str, record: dict) -> bool:
    model = resolve_model(provider)
    try:
        resp = chat_complete(provider, model, [
            {"role": "system", "content": "只输出严格 JSON，不要解释。"},
            {"role": "user", "content": '输出 {"task":"probe","period_ms":50} 这个 JSON。'},
        ], response_format={"type": "json_object"}, temperature=0.0, timeout_s=60.0,
            max_tokens=128, enable_thinking=False)
        content = (resp.get("content") or "").strip()
        parsed = _json_or_empty(content)
        record["json_mode"] = {"ok": bool(parsed), "model": resp.get("raw_model"),
                               "content": content[:200], "usage": resp.get("usage")}
        _log(f"[{provider}] JSON object mode ok={bool(parsed)}")
        return bool(parsed)
    except Exception as exc:
        record["json_mode"] = {"ok": False, "reason_zh": _short(exc)}
        _log(f"[{provider}] JSON object mode 失败：{_short(exc)}")
        return False


def probe_json_schema(provider: str, record: dict) -> bool:
    model = resolve_model(provider)
    try:
        from cloud.llm import provider_client
        client = provider_client(provider)
        resp = client.chat(
            [{"role": "system", "content": "只输出严格 JSON，不要解释。"},
             {"role": "user", "content": "生成一个 task=probe、period_ms=50 的 JSON。"}],
            model=model,
            response_format={"type": "json_schema",
                             "json_schema": {"name": "probe", "strict": True, "schema": JSON_SCHEMA}},
            temperature=0.0, timeout_s=60.0, max_tokens=256, enable_thinking=False)
        content = (resp.get("content") or "").strip()
        parsed = _json_or_empty(content)
        record["json_schema"] = {
            "ok": bool(parsed), "model": resp.get("raw_model"), "content": content[:300],
            "removed_schema_keywords": resp.get("schema_keywords_removed"),
            "usage": resp.get("usage"),
        }
        _log(f"[{provider}] JSON schema mode ok={bool(parsed)} "
             f"removed={resp.get('schema_keywords_removed')}")
        return bool(parsed)
    except Exception as exc:
        record["json_schema"] = {"ok": False, "reason_zh": _short(exc)}
        _log(f"[{provider}] JSON schema mode 失败（模型可能不支持，可回退 json_object）：{_short(exc)}")
        return False


def probe_tools(provider: str, record: dict) -> bool:
    model = resolve_model(provider)
    try:
        from cloud.llm import provider_client
        client = provider_client(provider)
        resp = client.chat(
            [{"role": "system", "content": "需要输出场景时调用 emit_scene 函数。"},
             {"role": "user", "content": "帮我生成一个周期 50ms 的探测场景。"}],
            model=model, tools=TOOLS_SPEC, tool_choice="auto",
            temperature=0.0, timeout_s=60.0, max_tokens=512, enable_thinking=False)
        calls = resp.get("tool_calls") or []
        args = {}
        if calls:
            raw_args = ((calls[0] or {}).get("function") or {}).get("arguments")
            if isinstance(raw_args, str):
                args = _json_or_empty(raw_args)
            elif isinstance(raw_args, dict):
                args = raw_args
        record["tools_mode"] = {
            "ok": bool(calls) and bool(args), "model": resp.get("raw_model"),
            "finish_reason": resp.get("finish_reason"),
            "tool_calls": len(calls), "args": args,
            "usage": resp.get("usage"),
            "note_zh": "tools 模式参数包装有额外 token 开销（实测约 304 tokens），成本表需注明",
        }
        _log(f"[{provider}] tools mode ok={record['tools_mode']['ok']} "
             f"tool_calls={len(calls)} args={args}")
        return record["tools_mode"]["ok"]
    except Exception as exc:
        record["tools_mode"] = {"ok": False, "reason_zh": _short(exc)}
        _log(f"[{provider}] tools mode 失败：{_short(exc)}")
        return False


def probe_thinking(provider: str, record: dict) -> dict:
    """思考模式对照：同一 prompt 分别关/开思考，记录 content 是否为空与 token 差异。"""
    model = resolve_model(provider)
    out: dict = {"model": model, "modes": {}}
    for enabled in (False, True):
        key = "on" if enabled else "off"
        try:
            t0 = time.perf_counter()
            resp = chat_complete(provider, model, [
                {"role": "user", "content": "只回复 JSON：{\"ok\":true}"}],
                response_format={"type": "json_object"}, temperature=0.0,
                timeout_s=60.0, max_tokens=64, enable_thinking=enabled)
            out["modes"][key] = {
                "ok": bool((resp.get("content") or "").strip()),
                "content": (resp.get("content") or "")[:80],
                "usage": resp.get("usage"),
                "has_reasoning_content": bool(resp.get("reasoning_content")),
                "latency_ms": resp.get("latency_ms"),
                "wall_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }
        except Exception as exc:
            out["modes"][key] = {"ok": False, "reason_zh": _short(exc)}
    record["thinking_compare"] = out
    off = out["modes"].get("off", {})
    on = out["modes"].get("on", {})
    _log(f"[{provider}] thinking off ok={off.get('ok')} tokens={off.get('usage')} | "
         f"on ok={on.get('ok')} tokens={on.get('usage')}")
    return out


def probe_audio(provider: str, record: dict) -> dict:
    """ASR/TTS 最小调用（仅在有 dashscope key 时；失败只记录不视为关键项）。"""
    if not get_api_key("dashscope"):
        record["audio"] = {"ok": False, "skipped": True, "reason_zh": "缺少 DASHSCOPE_API_KEY"}
        return record["audio"]
    out_dir = Path(__file__).resolve().parent / "probe_audio"
    out_dir.mkdir(parents=True, exist_ok=True)
    wav_path = out_dir / "probe_tts.wav"
    result: dict = {"ok": False, "steps": {}}
    try:
        from cloud import voice
        tts = voice.synthesize_tts("现在开始测试语音控制指令。", wav_path)
        result["steps"]["tts"] = {k: v for k, v in tts.items() if k in
                                  ("ok", "path", "model", "voice", "kind", "reason_zh",
                                   "endpoint")}
        if tts.get("ok"):
            asr = voice.transcribe_wav(wav_path)
            result["steps"]["asr"] = {k: v for k, v in asr.items() if k in
                                      ("ok", "text", "model", "kind", "endpoint",
                                       "reason_zh")}
            result["ok"] = bool(asr.get("ok"))
        _log(f"[audio] TTS ok={tts.get('ok')} "
             f"ASR ok={result['steps'].get('asr', {}).get('ok')}")
    except Exception as exc:
        result["reason_zh"] = _short(exc)
        _log(f"[audio] 探测异常：{_short(exc)}")
    record["audio"] = result
    return result


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    skip_audio = "--skip-audio" in argv
    do_thinking = "--thinking" in argv
    load_dotenv()
    started = time.time()
    status = provider_status()
    keys = {s["provider"]: s["configured"] for s in status}
    pref = default_provider()
    _log("== TrustLogic 云端 API 连通性探测 ==")
    for s in status:
        _log(f"  {s['provider']}{'(默认)' if s.get('default') else ''}: "
             f"key={mask_key(get_api_key(s['provider'])) or '(未配置)'} "
             f"env={s['key_env']} model={s['chat_model']} base={s['base_url']}")

    if not keys.get(pref):
        missing = [key_env_name(pref)]
        _log("缺少默认 provider 的环境变量：" + "、".join(missing))
        _log("请在 trustlogic/.env 中写入（KEY=VALUE）或先导出环境变量后重试。")
        return 2

    record: dict = {
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(started)),
        "default_provider": pref,
        "providers": [{"provider": s["provider"], "configured": s["configured"],
                       "default": s.get("default"), "key_env": s["key_env"],
                       "base_url": s["base_url"], "chat_model": s["chat_model"]}
                      for s in status],
        "keys_present": keys,
        "checks": {},
    }
    checks = record["checks"]
    results: dict[str, bool] = {}

    # 默认 provider 优先
    order = [pref] + [p for p in ("dashscope", "deepseek") if p != pref]
    for provider in order:
        if not keys.get(provider):
            checks.setdefault(provider, {})["skipped"] = {
                "reason_zh": f"缺少 {key_env_name(provider)}（跳过）"}
            continue
        section = checks.setdefault(provider, {})
        results[f"{provider}_models"] = probe_models(provider, section)
        results[f"{provider}_chat"] = probe_chat(provider, section)
        results[f"{provider}_json_mode"] = probe_json_mode(provider, section)
        results[f"{provider}_json_schema"] = probe_json_schema(provider, section)
        results[f"{provider}_tools"] = probe_tools(provider, section)
        if do_thinking:
            probe_thinking(provider, section)

    if keys.get("dashscope") and not skip_audio:
        audio = probe_audio("dashscope", record)
        results["audio"] = bool(audio.get("ok"))

    critical = [v for k, v in results.items() if not k.startswith("audio")]
    record["ok"] = all(critical) if critical else False
    record["results"] = results
    record["elapsed_s"] = round(time.time() - started, 2)
    record["note_zh"] = ("本文件不含任何 API Key / Authorization 头内容；"
                         "ASR/TTS 端点来源见 cloud/voice.py 顶部注释。")
    try:
        PROBE_RESULT_PATH.write_text(
            redact(json.dumps(record, ensure_ascii=False, indent=2)), encoding="utf-8")
        _log(f"结果已写入 {PROBE_RESULT_PATH}")
    except OSError as exc:
        _log(f"写结果文件失败：{exc}")
    _log(f"== 完成 ok={record['ok']} 耗时 {record['elapsed_s']}s ==")
    return 0 if record["ok"] else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except LlmHttpError as exc:  # 兜底：不打印堆栈
        print(redact(f"HTTP 错误：{exc}"), file=sys.stderr)
        sys.exit(1)
    except LlmOutputError as exc:
        print(redact(f"输出错误：{exc}"), file=sys.stderr)
        sys.exit(1)

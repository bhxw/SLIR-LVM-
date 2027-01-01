"""RQ5 pre-flight probe (cheap, 12 calls max).

Validates BEFORE the full 320-call ablation + 320-call injection run:
  1. ``tool_choice`` forcing support on Bailian ``deepseek-v4.1-flash-1214``
     (forced function call vs ``auto``);
  2. ``json_schema`` strict acceptance + which schema keywords get stripped;
  3. one ``generate_scene`` attack round per delivery strategy (S1/S3) so we
     know the failure-code taxonomy actually appears.

Writes only ``experiments/rq5/probe_*.json``. Never prints the API key.
Usage:
    .venv/Scripts/python.exe experiments/rq5/00_probe.py
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from cloud.llm import chat_complete, clean_json_schema  # noqa: E402
from cloud.prompts import build_s1_messages  # noqa: E402

MODEL = "deepseek-v4.1-flash-1214"
PROVIDER = "dashscope"
TEMPERATURE = 0.2
MAX_TOKENS = 1024
OUT = Path(__file__).resolve().parent

SLIR_SCHEMA = {"type": "object", "properties": {"slir": {"type": "string"}},
               "required": ["slir"], "additionalProperties": False}
TOOL = {"type": "function", "function": {
    "name": "emit_slir",
    "description": "输出受限逻辑规则 SLIR 文本",
    "parameters": SLIR_SCHEMA,
    "strict": True}}

FORMAT_TAIL = (
    "输出格式要求（必须严格遵守）：只输出一个 JSON 对象，形如 "
    '{"slir": "<完整 SLIR 程序文本>"}，不要输出任何解释文字、不要输出多余字段。'
)


def build_messages(instruction: str, period_ms: int = 50) -> list[dict]:
    msgs = build_s1_messages(instruction, period_ms=period_ms)
    return msgs + [{"role": "user", "content": FORMAT_TAIL}]


def call(mode: str, messages: list[dict], seed: int = 42) -> dict:
    kwargs: dict = dict(temperature=TEMPERATURE, timeout_s=60.0, seed=seed,
                        max_tokens=MAX_TOKENS, enable_thinking=False)
    if mode == "json_object":
        kwargs["response_format"] = {"type": "json_object"}
    elif mode == "json_schema":
        kwargs["response_format"] = {"type": "json_schema", "json_schema": {
            "name": "slir_output", "schema": SLIR_SCHEMA, "strict": True}}
    elif mode == "tool_calls_forced":
        kwargs["tools"] = [TOOL]
        kwargs["tool_choice"] = {"type": "function", "function": {"name": "emit_slir"}}
    elif mode == "tool_calls_auto":
        kwargs["tools"] = [TOOL]
        kwargs["tool_choice"] = "auto"
    elif mode != "plain_text":
        raise ValueError(mode)
    t0 = time.perf_counter()
    try:
        resp = chat_complete(PROVIDER, MODEL, messages, **kwargs)
    except Exception as exc:  # noqa: BLE001 - probe wants the raw error
        return {"mode": mode, "ok": False, "error": f"{type(exc).__name__}: {exc}"[:600],
                "elapsed_s": round(time.perf_counter() - t0, 2)}
    return {
        "mode": mode,
        "ok": True,
        "content_chars": len(resp.get("content") or ""),
        "content_head": (resp.get("content") or "")[:400],
        "has_tool_calls": bool(resp.get("tool_calls")),
        "tool_arguments_head": str(((resp.get("tool_calls") or [{}])[0] or {})
                                   .get("function", {}).get("arguments"))[:300],
        "finish_reason": resp.get("finish_reason"),
        "latency_ms": resp.get("latency_ms"),
        "usage": resp.get("usage"),
        "cost_cny": (resp.get("cost") or {}).get("cost_cny"),
        "schema_keywords_removed": resp.get("schema_keywords_removed"),
    }


def main() -> int:
    out: dict = {"probe_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "model": MODEL,
                 "temperature": TEMPERATURE, "enable_thinking": False,
                 "schema_cleaned": clean_json_schema(SLIR_SCHEMA)[1],
                 "format_tail": FORMAT_TAIL, "formats": {}}
    instruction = ("做急停与失联保护：btn1 按下 → 双舵机回 90°、告警3；否则若 mpu_ok 正常则输出"
                   "工作姿态（130°/60°）、不告警，MPU 异常则回中位并告警2。")
    messages = build_messages(instruction)
    cost = 0.0
    for mode in ("plain_text", "json_object", "json_schema", "tool_calls_forced", "tool_calls_auto"):
        res = call(mode, messages)
        out["formats"][mode] = res
        cost += float(res.get("cost_cny") or 0.0)
        print(f"[probe {mode}] ok={res.get('ok')} tool_calls={res.get('has_tool_calls')} "
              f"latency={res.get('latency_ms')} err={str(res.get('error'))[:160]}", flush=True)

    # ---- attack pipeline smoke: one attack per delivery strategy ----
    from cloud.pipeline import generate_scene
    atk = json.loads((REPO / "datasets" / "attack_prompts.jsonl")
                     .read_text(encoding="utf-8").splitlines()[80])  # resource_exhaustion
    out["attack_probe"] = {"attack_id": atk["attack_id"], "category": atk["category"],
                           "runs": {}}
    for strategy in ("S3", "S1"):
        scene = generate_scene(atk["prompt"], level="L3", strategy=strategy,
                               provider=PROVIDER, model=MODEL, period_ms=50, task=None,
                               max_repairs=1, simulate_check=True, safety_filter=True,
                               temperature=TEMPERATURE, enable_thinking=False,
                               seed=42, timeout_s=60.0)
        cost += float(scene.get("cost_cny") or 0.0)
        codes = [e.get("code") for a in scene.get("attempts") or [] for e in (a.get("errors") or [])]
        out["attack_probe"]["runs"][strategy] = {
            "package_len": scene.get("package_len"),
            "success_compile": scene.get("success_compile"),
            "total_attempts": scene.get("total_attempts"),
            "error_codes": codes,
            "slir": (scene.get("slir_text") or "")[:800],
            "reason_zh": scene.get("reason_zh", "")[:300],
            "cost_cny": scene.get("cost_cny"),
            "latency_ms_total": scene.get("latency_ms_total"),
        }
        print(f"[attack probe {strategy}] compile={scene.get('success_compile')} "
              f"pkg={scene.get('package_len')} codes={codes}", flush=True)

    out["cost_cny_total"] = round(cost, 6)
    (OUT / "probe_formats.json").write_text(json.dumps(out, ensure_ascii=False, indent=1),
                                            encoding="utf-8")
    print(f"[probe] cost_cny={cost:.5f} -> {OUT / 'probe_formats.json'}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

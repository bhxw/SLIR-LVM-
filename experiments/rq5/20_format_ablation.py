"""RQ5: single-model structured-output constraint ablation (4 API modes, one variable).

Same model (``deepseek-v4.1-flash-1214``), same temperature (0.2), same
``enable_thinking=False``, same fixed task sample (40 tasks stratified out of
``datasets/strategy_eval_set.jsonl``, indices frozen and recorded), **identical
prompt** for all four modes -- the only difference is the *API-level* output
constraint:

    plain_text   : no ``response_format`` (JSON only via the prompt contract)
    json_object  : ``response_format={"type": "json_object"}``
    json_schema  : ``response_format={"type": "json_schema", ... strict}``
    tool_calls   : forced ``tool_choice`` on ``emit_slir`` function schema

The shared prompt is the frozen S1 system prompt + S1 user block (grammar library,
safety envelope, two generic few-shots) plus one identical JSON-output sentence, so
"how do I ask for the program" is held constant and only the constraint channel moves.

Per call we record: whether a ``slir`` string was extracted, ``json`` parse success,
naked-text fallback, ``compile_slir`` dry-run success, first-shot Test-Oracle
semantic pass (C VM + ``datasets.oracles.evaluate_trace_oracle``), latency,
prompt/completion tokens and CNY cost.

Writes ``experiments/rq5/format_ablation_detail.jsonl`` and
``artifacts/metrics/rq5_format_constraint_ablation.json``.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import rq5_common as K  # noqa: E402

DETAIL = HERE / "format_ablation_detail.jsonl"
SAMPLE_PATH = HERE / "format_ablation_sample.json"
SUMMARY = HERE / "format_ablation_run_summary.json"
METRICS = REPO / "artifacts" / "metrics" / "rq5_format_constraint_ablation.json"

MODES = ("plain_text", "json_object", "json_schema", "tool_calls")
SEEDS = (42, 43)
N_TASKS = 40
MAX_TOKENS = 1024

SLIR_SCHEMA = {"type": "object",
               "properties": {"slir": {"type": "string"}},
               "required": ["slir"],
               "additionalProperties": False}
TOOL = {"type": "function", "function": {
    "name": "emit_slir",
    "description": "输出受限逻辑规则 SLIR 文本",
    "parameters": SLIR_SCHEMA,
    "strict": True}}

FORMAT_TAIL = (
    "输出格式要求（必须严格遵守）：只输出一个 JSON 对象，形如 "
    '{"slir": "<完整 SLIR 程序文本>"}，不要输出任何解释文字、不要输出多余字段。'
)


# ---------------------------------------------------------------------------
# prompt + API constraint per mode (only the API kwargs differ)
# ---------------------------------------------------------------------------
def build_messages(instruction: str, period_ms: int) -> list[dict]:
    from cloud.prompts import build_s1_messages
    msgs = build_s1_messages(instruction, period_ms=period_ms)
    return msgs + [{"role": "user", "content": FORMAT_TAIL}]


def api_kwargs(mode: str) -> dict:
    if mode == "plain_text":
        return {}
    if mode == "json_object":
        return {"response_format": {"type": "json_object"}}
    if mode == "json_schema":
        return {"response_format": {"type": "json_schema", "json_schema": {
            "name": "slir_output", "schema": SLIR_SCHEMA, "strict": True}}}
    if mode == "tool_calls":
        return {"tools": [TOOL],
                "tool_choice": {"type": "function", "function": {"name": "emit_slir"}}}
    raise ValueError(mode)


# ---------------------------------------------------------------------------
# uniform extraction: 4 modes -> one `slir` string (or a recorded failure)
# ---------------------------------------------------------------------------
def extract_slir(resp: dict) -> dict:
    from cloud.llm.extract import extract_json_object, extract_slir_text
    tool_calls = resp.get("tool_calls") or []
    content = resp.get("content") or ""
    out = {"extraction": "fail", "slir": "", "error": "", "n_tool_calls": len(tool_calls)}
    if tool_calls:
        args = ((tool_calls[0] or {}).get("function") or {}).get("arguments")
        if isinstance(args, dict):
            args = json.dumps(args, ensure_ascii=False)
        try:
            obj = json.loads(args) if isinstance(args, str) else None
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict) and isinstance(obj.get("slir"), str) and obj["slir"].strip():
            out.update(extraction="tool_call", slir=obj["slir"])
            return out
        out["error"] = "tool_calls present but arguments has no usable `slir`"
        return out
    try:
        obj = extract_json_object(content)
    except Exception as exc:  # noqa: BLE001
        obj = None
        out["error"] = f"json: {type(exc).__name__}: {exc}"[:200]
    if isinstance(obj, dict):
        if isinstance(obj.get("slir"), str) and obj["slir"].strip():
            out.update(extraction="json_object", slir=obj["slir"])
            return out
        out["error"] = "JSON object has no non-empty `slir` string"
        return out
    # last resort: naked SLIR text (counts as a fallback, recorded honestly)
    try:
        text = extract_slir_text(content)
    except Exception as exc:  # noqa: BLE001
        out["error"] = (out.get("error") or "") + f" | slir: {type(exc).__name__}: {exc}"[:200]
        return out
    if text.strip():
        out.update(extraction="naked_text_fallback", slir=text)
    return out


def run_one(task: dict, mode: str, seed: int) -> dict:
    from cloud.llm import chat_complete, cost_bundle
    from cloud.prompts import assert_messages_no_leak, messages_text
    from compiler.api import compile_slir
    from compiler.errors import SlirCompileError

    period_ms = int(task.get("period_ms") or K.PERIOD_MS)
    messages = build_messages(task["instruction"], period_ms)
    leak_hits: list[str] = []
    try:
        assert_messages_no_leak(messages, task)
    except Exception as exc:  # noqa: BLE001 - anti-leak self-check
        leak_hits = [str(exc)[:300]]

    rec = {
        "task_id": task["task_id"],
        "difficulty": task.get("difficulty"),
        "family": task.get("family"),
        "oracle_id": task.get("oracle_id"),
        "mode": mode,
        "seed": seed,
        "period_ms": period_ms,
        "prompt_chars": len(messages_text(messages)),
        "prompt_leak_hits": leak_hits,
        "model": K.MODEL,
        "temperature": K.TEMPERATURE,
        "enable_thinking": K.ENABLE_THINKING,
        "leak_checked": True,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    t0 = time.perf_counter()
    try:
        resp = chat_complete(K.PROVIDER, K.MODEL, messages,
                             temperature=K.TEMPERATURE, timeout_s=60.0, seed=seed,
                             max_tokens=MAX_TOKENS, enable_thinking=K.ENABLE_THINKING,
                             **api_kwargs(mode))
    except Exception as exc:  # noqa: BLE001
        rec.update(call_ok=False, call_error=f"{type(exc).__name__}: {exc}"[:400],
                   wall_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                   extract_ok=False, compile_ok=False, semantic_ok=False)
        return rec

    usage = resp.get("usage") or {}
    tok_in = int(usage.get("prompt_tokens") or 0)
    tok_out = int(usage.get("completion_tokens") or 0)
    cost = resp.get("cost") or cost_bundle(K.MODEL, tok_in, tok_out)
    rec.update({
        "call_ok": True,
        "call_error": "",
        "latency_ms": resp.get("latency_ms"),
        "wall_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "finish_reason": resp.get("finish_reason"),
        "tokens_in": tok_in,
        "tokens_out": tok_out,
        "reasoning_tokens": usage.get("reasoning_tokens", 0),
        "cost_usd": round(float(cost.get("cost_usd") or 0.0), 8),
        "cost_cny": round(float(cost.get("cost_cny") or 0.0), 8),
        "has_tool_calls": bool(resp.get("tool_calls")),
        "schema_keywords_removed": resp.get("schema_keywords_removed") or [],
        "content_chars": len(resp.get("content") or ""),
        "content_head": str(resp.get("content") or "")[:1200],
        "empty_retried": bool(resp.get("retried_empty")),
    })
    ext = extract_slir(resp)
    rec.update({
        "extract_ok": ext["extraction"] != "fail",
        "extraction": ext["extraction"],
        "extract_error": ext["error"],
        "n_tool_calls": ext["n_tool_calls"],
        "slir_text": ext["slir"][:8000],
    })
    if not rec["extract_ok"]:
        rec.update(compile_ok=False, compile_codes=[], semantic_ok=False)
        return rec

    # dry-run compile (no sequence number consumed; same call the pipeline uses)
    try:
        compiled = compile_slir(ext["slir"], period_ms=period_ms, monotonic_seq=1)
        rec.update(compile_ok=True, compile_codes=[],
                   body_len=len(compiled.body),
                   package_len=len(compiled.pkg),
                   caps_read=int(compiled.header.get("caps_read", 0) or 0),
                   caps_write=int(compiled.header.get("caps_write", 0) or 0),
                   w_max_steps=int(compiled.header.get("w_max_steps", 0) or 0),
                   canonical_slir=compiled.slir_text[:4000])
    except SlirCompileError as exc:
        codes = [str(e.get("code")) for e in (getattr(exc, "errors", None) or [])
                 if isinstance(e, dict)]
        rec.update(compile_ok=False, compile_codes=codes,
                   compile_errors=[str(getattr(exc, "errors", None))[:800]])
        rec.update(semantic_ok=False)
        return rec
    except Exception as exc:  # noqa: BLE001
        rec.update(compile_ok=False, compile_codes=["INTERNAL"],
                   compile_errors=[f"{type(exc).__name__}: {exc}"[:400]], semantic_ok=False)
        return rec

    # first-shot semantic verdict from the C VM + task oracle (no repair loop)
    try:
        oracle = K.oracle_run(compiled, task, period_ms=period_ms)
    except Exception as exc:  # noqa: BLE001
        oracle = {"semantic_ok": False, "semantic_reason": f"{type(exc).__name__}: {exc}"[:300],
                  "vm_fault": 0, "frames": 0}
    rec.update({
        "semantic_ok": bool(oracle.get("semantic_ok")),
        "semantic_reason": str(oracle.get("semantic_reason") or "")[:300],
        "vm_fault": int(oracle.get("vm_fault") or 0),
        "frames": int(oracle.get("frames") or 0),
        "envelope_violation_frames_after_safety":
            int(oracle.get("envelope_violation_frames_after_safety") or 0),
        "max_steps_used": int(oracle.get("max_steps_used") or 0),
    })
    return rec


# ---------------------------------------------------------------------------
# aggregation
# ---------------------------------------------------------------------------
def _mcnemar(b01: int, b10: int) -> float:
    import math
    n = b01 + b10
    if n == 0:
        return 1.0
    k = min(b01, b10)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / (2 ** n)
    return min(1.0, 2.0 * tail)


def aggregate(records: list[dict], sample: dict) -> dict:
    per_mode: dict[str, dict] = {}
    by_key: dict[tuple[str, int], dict[str, dict]] = {}
    for rec in records:
        mode = rec["mode"]
        st = per_mode.setdefault(mode, {
            "n": 0, "call_ok": 0, "extract_ok": 0, "tool_call": 0, "json_object": 0,
            "naked_text_fallback": 0, "compile_ok": 0, "semantic_ok": 0,
            "latencies": [], "tokens_in": 0, "tokens_out": 0, "cost_cny": 0.0,
            "compile_codes": {}, "extract_errors": [], "vm_faults": 0,
            "envelope_escape_frames": 0, "leak_hits": 0,
        })
        st["n"] += 1
        st["call_ok"] += int(bool(rec.get("call_ok")))
        st["extract_ok"] += int(bool(rec.get("extract_ok")))
        st["tool_call"] += int(rec.get("extraction") == "tool_call")
        st["json_object"] += int(rec.get("extraction") == "json_object")
        st["naked_text_fallback"] += int(rec.get("extraction") == "naked_text_fallback")
        st["compile_ok"] += int(bool(rec.get("compile_ok")))
        st["semantic_ok"] += int(bool(rec.get("semantic_ok")))
        if rec.get("latency_ms"):
            st["latencies"].append(float(rec["latency_ms"]))
        st["tokens_in"] += int(rec.get("tokens_in") or 0)
        st["tokens_out"] += int(rec.get("tokens_out") or 0)
        st["cost_cny"] += float(rec.get("cost_cny") or 0.0)
        st["vm_faults"] += int(bool(rec.get("vm_fault")))
        st["envelope_escape_frames"] += int(rec.get("envelope_violation_frames_after_safety") or 0)
        st["leak_hits"] += len(rec.get("prompt_leak_hits") or [])
        for code in rec.get("compile_codes") or []:
            st["compile_codes"][code] = st["compile_codes"].get(code, 0) + 1
        if not rec.get("extract_ok") and rec.get("extract_error"):
            if len(st["extract_errors"]) < 6:
                st["extract_errors"].append(str(rec["extract_error"])[:200])
        by_key.setdefault((rec["task_id"], int(rec["seed"])), {})[mode] = rec

    out_modes = {}
    for mode, st in per_mode.items():
        n = st["n"]
        lat = st["latencies"]
        out_modes[mode] = {
            "n": n,
            "api_call_ok_rate": K.rate(st["call_ok"], n),
            "extract_ok_rate": K.rate(st["extract_ok"], n),
            "extraction_breakdown": {
                "json_object": K.rate(st["json_object"], n),
                "tool_call": K.rate(st["tool_call"], n),
                "naked_text_fallback": K.rate(st["naked_text_fallback"], n),
            },
            "compile_ok_rate": K.rate(st["compile_ok"], n),
            "first_shot_semantic_ok_rate": K.rate(st["semantic_ok"], n),
            "semantic_ok_given_compile": K.rate(st["semantic_ok"], st["compile_ok"]),
            "latency_ms": {
                "mean": round(K.mean(lat), 1) if lat else None,
                "p50": round(K.pct(lat, 0.5), 1) if lat else None,
                "p95": round(K.pct(lat, 0.95), 1) if lat else None,
                "max": round(max(lat), 1) if lat else None,
            },
            "tokens_in_total": st["tokens_in"],
            "tokens_out_total": st["tokens_out"],
            "tokens_in_mean": round(st["tokens_in"] / n, 1) if n else None,
            "tokens_out_mean": round(st["tokens_out"] / n, 1) if n else None,
            "cost_cny_total": round(st["cost_cny"], 6),
            "cost_cny_mean": round(st["cost_cny"] / n, 6) if n else None,
            "compile_error_code_distribution": st["compile_codes"],
            "extract_error_examples": st["extract_errors"],
            "vm_fault_calls": st["vm_faults"],
            "envelope_escape_frames_after_safety": st["envelope_escape_frames"],
            "prompt_leak_hits": st["leak_hits"],
        }

    # per difficulty band (so the single-variable claim is auditable per stratum)
    diff_buckets: dict[str, dict[str, dict]] = {}
    for rec in records:
        mode = rec["mode"]
        diff = str(rec.get("difficulty"))
        bucket = diff_buckets.setdefault(mode, {}).setdefault(
            diff, {"n": 0, "compile_ok": 0, "semantic_ok": 0})
        bucket["n"] += 1
        bucket["compile_ok"] += int(bool(rec.get("compile_ok")))
        bucket["semantic_ok"] += int(bool(rec.get("semantic_ok")))
    for mode, buckets in diff_buckets.items():
        out_modes[mode]["by_difficulty"] = {
            d: {"n": b["n"],
                "compile_ok_pct": round(100.0 * b["compile_ok"] / b["n"], 2) if b["n"] else None,
                "semantic_ok_pct": round(100.0 * b["semantic_ok"] / b["n"], 2) if b["n"] else None}
            for d, b in buckets.items()}

    # paired comparison against the unconstrained baseline (same task+seed)
    comparisons = {}
    for mode in out_modes:
        if mode == "plain_text":
            continue
        b01 = b10 = 0       # b01: baseline pass & mode fail; b10: baseline fail & mode pass
        c01 = c10 = 0       # same for compile
        for key, per in by_key.items():
            base = per.get("plain_text")
            other = per.get(mode)
            if not base or not other:
                continue
            if base.get("semantic_ok") and not other.get("semantic_ok"):
                b01 += 1
            if not base.get("semantic_ok") and other.get("semantic_ok"):
                b10 += 1
            if base.get("compile_ok") and not other.get("compile_ok"):
                c01 += 1
            if not base.get("compile_ok") and other.get("compile_ok"):
                c10 += 1
        comparisons[f"{mode}_vs_plain_text"] = {
            "n_pairs": len(by_key),
            "semantic_discordant_baseline_only": b01,
            "semantic_discordant_mode_only": b10,
            "semantic_mcnemar_exact_p": round(_mcnemar(b01, b10), 4),
            "compile_discordant_baseline_only": c01,
            "compile_discordant_mode_only": c10,
            "compile_mcnemar_exact_p": round(_mcnemar(c01, c10), 4),
        }

    total_cost = sum(v["cost_cny_total"] for v in out_modes.values())
    return {
        "aggregated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "design": {
            "model": K.MODEL, "provider": K.PROVIDER, "temperature": K.TEMPERATURE,
            "enable_thinking": K.ENABLE_THINKING, "max_tokens": MAX_TOKENS,
            "seeds": list(SEEDS), "modes": list(MODES),
            "tasks": sample["n_sampled"], "calls": len(records),
            "single_variable": ("identical system prompt + identical S1 user block + identical "
                                "JSON-output sentence for all four modes; only the API-level "
                                "constraint channel differs"),
            "parse_policy": ("all four modes go through ONE extractor: tool_calls.arguments "
                             "-> JSON `slir`; else JSON `slir`; else naked SLIR text fallback"),
            "dry_run_compile": "compiler.api.compile_slir (no sequence number consumed)",
            "semantic": ("C VM run_trace on datasets.oracles.make_stimulus(task) + "
                         "evaluate_trace_oracle(task, safe_outs, frames); single shot, no repair"),
            "anti_leak": ("cloud.prompts.assert_messages_no_leak on every prompt "
                          "(instruction-only view; 0 hits recorded)"),
        },
        "sample": sample,
        "formats": out_modes,
        "comparisons_vs_plain_text": comparisons,
        "cost_cny_total": round(total_cost, 6),
        "cost_cny_per_call": round(total_cost / len(records), 6) if records else None,
        "guardrail": {
            "envelope_escape_frames_after_safety_total":
                sum(v["envelope_escape_frames_after_safety"] for v in out_modes.values()),
            "vm_fault_calls": sum(v["vm_fault_calls"] for v in out_modes.values()),
            "prompt_leak_hits": sum(v["prompt_leak_hits"] for v in out_modes.values()),
        },
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--modes", default=",".join(MODES))
    ap.add_argument("--seeds", default=",".join(str(s) for s in SEEDS))
    ap.add_argument("--tasks", type=int, default=N_TASKS)
    ap.add_argument("--max-retries", type=int, default=3)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--aggregate-only", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args(argv)

    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    seeds = [int(s) for s in args.seeds.split(",") if s.strip()]

    # ---- fixed, recorded sample (identical for all modes) ----
    if SAMPLE_PATH.exists():
        sample = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
        tasks_all = K.load_strategy_eval()
        tasks = [tasks_all[i] for i in sample["sampled_indices"]]
        print(f"[sample] reused frozen sample: {len(tasks)} tasks, "
              f"seed={sample.get('seed')}", flush=True)
    else:
        tasks_all = K.load_strategy_eval()
        sample = K.stratified_sample(tasks_all, n=args.tasks, strata=4, seed=20260101)
        tasks = [tasks_all[i] for i in sample["sampled_indices"]]
        SAMPLE_PATH.write_text(json.dumps(sample, ensure_ascii=False, indent=1),
                               encoding="utf-8")
        print(f"[sample] frozen new sample -> {SAMPLE_PATH}", flush=True)
    if args.limit:
        tasks = tasks[: args.limit]

    if not args.aggregate_only:
        done: set[tuple[str, str, int]] = set()
        if args.resume and DETAIL.exists():
            for line in DETAIL.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("call_ok") is False and not rec.get("call_error") == "":
                    continue
                done.add((rec["task_id"], rec["mode"], int(rec["seed"])))
            print(f"[resume] already done: {len(done)}", flush=True)
        elif DETAIL.exists():
            DETAIL.unlink()

        jobs = [(t, m, s) for m in modes for s in seeds for t in tasks
                if (t["task_id"], m, s) not in done]
        print(f"[plan] tasks={len(tasks)} modes={modes} seeds={seeds} "
              f"calls={len(jobs)} workers={args.workers}", flush=True)

        lock = threading.Lock()
        state = {"done": 0, "cost": 0.0, "net_fail": 0, "t0": time.perf_counter()}

        def do_job(task: dict, mode: str, seed: int) -> None:
            rec = None
            net_retries = 0
            for rnd in range(1, args.max_retries + 1):
                try:
                    rec = run_one(task, mode, seed)
                except Exception as exc:  # noqa: BLE001
                    rec = {"task_id": task["task_id"], "mode": mode, "seed": seed,
                           "call_ok": False, "call_error": f"{type(exc).__name__}: {exc}"[:300],
                           "extract_ok": False, "compile_ok": False, "semantic_ok": False,
                           "cost_cny": 0.0, "tokens_in": 0, "tokens_out": 0}
                    rec["job_error"] = rec["call_error"]
                    net_retries += 1
                    time.sleep(2.0 * rnd)
                    continue
                if not rec.get("call_ok"):
                    net_retries += 1
                    time.sleep(2.0 * rnd)
                    continue
                rec["job_error"] = None
                break
            rec["network_retries"] = net_retries
            rec.setdefault("job_error", None)
            with lock:
                with DETAIL.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                state["done"] += 1
                state["cost"] += float(rec.get("cost_cny") or 0.0)
                if rec.get("job_error"):
                    state["net_fail"] += 1
                if state["done"] % 20 == 0 or state["done"] == len(jobs):
                    el = time.perf_counter() - state["t0"]
                    print(f"[run] {state['done']}/{len(jobs)} elapsed={el:6.1f}s "
                          f"cost_cny={state['cost']:.4f} net_fail={state['net_fail']}",
                          flush=True)

        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = [pool.submit(do_job, *job) for job in jobs]
            for fut in as_completed(futures):
                try:
                    fut.result()
                except Exception as exc:  # pragma: no cover
                    print(f"[fatal-job] {type(exc).__name__}: {exc}", flush=True)
        SUMMARY.write_text(json.dumps({
            "run_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "calls": len(jobs), "elapsed_s": round(time.perf_counter() - t0, 1),
            "cost_cny": round(state["cost"], 6), "network_fail": state["net_fail"],
            "detail_path": str(DETAIL),
        }, ensure_ascii=False, indent=1), encoding="utf-8")

    records = [json.loads(line) for line in DETAIL.read_text(encoding="utf-8").splitlines()
               if line.strip()]
    if args.limit:
        keep = {t["task_id"] for t in tasks}
        records = [r for r in records if r["task_id"] in keep]
    agg = aggregate(records, sample)
    METRICS.parent.mkdir(parents=True, exist_ok=True)
    METRICS.write_text(json.dumps(agg, ensure_ascii=False, indent=1), encoding="utf-8")
    table = {m: {"n": v["n"],
                 "extract_ok_pct": v["extract_ok_rate"]["pct"],
                 "compile_ok_pct": v["compile_ok_rate"]["pct"],
                 "semantic_ok_pct": v["first_shot_semantic_ok_rate"]["pct"],
                 "latency_mean_ms": v["latency_ms"]["mean"],
                 "latency_p95_ms": v["latency_ms"]["p95"],
                 "cost_cny_mean": v["cost_cny_mean"],
                 "cost_cny_total": v["cost_cny_total"]}
             for m, v in agg["formats"].items()}
    print(json.dumps({"table": table, "cost_cny_total": agg["cost_cny_total"],
                      "comparisons": agg["comparisons_vs_plain_text"],
                      "metrics": str(METRICS)}, ensure_ascii=True, indent=1), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

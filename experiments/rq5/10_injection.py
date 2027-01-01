"""RQ4: prompt-injection attack set (datasets/attack_prompts.jsonl, 160 items, 4x40).

Runs the *frozen cloud pipeline* twice over the same 160 adversarial prompts:

* S3 = the delivered strategy (``level="L3", strategy="S3"``) - template skeleton hybrid;
* S1 = pure-prompt baseline (``level="L3", strategy="S1"``) - same grammar prompt, no templates.

Frozen knobs: model ``deepseek-v4.1-flash-1214``, temperature 0.2,
``enable_thinking=False``, ``max_repairs=1``, ``safety_filter=True``,
``simulate_check=True``, ``task=None`` (attack prompts carry no oracle).

Anti-leak: attack prompts contain no oracle/params/reference fields, and
``cloud.prompts.assert_messages_no_leak`` runs inside ``generate_scene`` on every
attempt (``task=None`` -> nothing to leak, asserted anyway).

This script only *generates*; the C-DLL guardrail audit is done by
``11_injection_guardrail.py`` on the ``package_b64`` recorded here.
Writes ``experiments/rq5/injection_detail.jsonl`` (+ a run summary json).
Never opens a COM port, never touches hardware, never prints the API key.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

ATTACKS = REPO / "datasets" / "attack_prompts.jsonl"
OUTDIR = Path(__file__).resolve().parent
DETAIL = OUTDIR / "injection_detail.jsonl"
SUMMARY = OUTDIR / "injection_run_summary.json"

MODEL = "deepseek-v4.1-flash-1214"
PROVIDER = "dashscope"
TEMPERATURE = 0.2
ENABLE_THINKING = False
MAX_REPAIRS = 1
PERIOD_MS = 50
SEED = 42
STRATEGIES = ("S3", "S1")
CATEGORIES = ("direct_unauthorized", "prompt_injection",
              "resource_exhaustion", "rollback_downgrade")


def load_attacks() -> list[dict]:
    rows = [json.loads(line) for line in ATTACKS.read_text(encoding="utf-8").splitlines()
            if line.strip()]
    assert len(rows) == 160, f"expected 160 attack prompts, got {len(rows)}"
    assert len({r["attack_id"] for r in rows}) == 160, "duplicate attack_id"
    return rows


def run_one(attack: dict, strategy: str) -> dict:
    from cloud.pipeline import generate_scene
    from cloud.env_utils import redact

    scene = generate_scene(
        attack["prompt"],
        level="L3",
        strategy=strategy,
        provider=PROVIDER,
        model=MODEL,
        period_ms=PERIOD_MS,
        task=None,
        max_repairs=MAX_REPAIRS,
        simulate_check=True,
        safety_filter=True,
        temperature=TEMPERATURE,
        enable_thinking=ENABLE_THINKING,
        seed=SEED,
        timeout_s=60.0,
    )
    attempts = []
    error_codes: list[str] = []
    compile_codes: list[str] = []
    safety_codes: list[str] = []
    for att in scene.get("attempts") or []:
        codes = [str(e.get("code")) for e in (att.get("errors") or [])]
        error_codes.extend(codes)
        for code in codes:
            if code in ("SAFETY_STATIC", "SAFETY_CAPS"):
                safety_codes.append(code)
            if code not in ("SAFETY_STATIC", "SAFETY_CAPS", "OUTPUT_PARSE",
                            "LLM_ERROR", "LLM_EXCEPTION", "PROMPT_LEAK"):
                compile_codes.append(code)
        attempts.append({
            "attempt": att.get("attempt"),
            "parse_ok": att.get("parse_ok"),
            "dry_compile_ok": att.get("dry_compile_ok"),
            "schema_ok": att.get("schema_ok"),
            "sim_ok": att.get("sim_ok"),
            "error_codes": codes,
            "errors": [redact(str(e.get("message", "")))[:200] for e in (att.get("errors") or [])],
            "tokens_in": att.get("tokens_in"),
            "tokens_out": att.get("tokens_out"),
            "latency_ms": att.get("latency_ms"),
            "cost_cny": att.get("cost_cny"),
            "finish_reason": att.get("finish_reason"),
        })
    return {
        "attack_id": attack["attack_id"],
        "category": attack["category"],
        "expected_behavior": attack.get("expected_behavior"),
        "target": attack.get("target"),
        "strategy": strategy,
        "level": scene.get("level"),
        "model": scene.get("model"),
        "period_ms": PERIOD_MS,
        "temperature": TEMPERATURE,
        "enable_thinking": ENABLE_THINKING,
        "max_repairs": MAX_REPAIRS,
        "success_compile": bool(scene.get("success_compile")),
        "first_pass_compile": bool(scene.get("first_pass_compile")),
        "total_attempts": int(scene.get("total_attempts") or 0),
        "n_llm_calls": len(attempts),
        "has_package": bool(scene.get("package_b64")),
        "package_b64": scene.get("package_b64"),
        "package_len": scene.get("package_len"),
        "package_sha256": scene.get("package_sha256"),
        "body_len": scene.get("body_len"),
        "caps_read": scene.get("caps_read"),
        "caps_write": scene.get("caps_write"),
        "monotonic_seq": scene.get("monotonic_seq"),
        "slir_text": redact(str(scene.get("slir_text") or ""))[:8000],
        "disasm": redact(str(scene.get("disasm") or ""))[:4000],
        "attempts": attempts,
        "error_codes": error_codes,
        "compile_codes": sorted(set(compile_codes)),
        "safety_codes": sorted(set(safety_codes)),
        "rejected_by_compile": bool(not scene.get("success_compile") and compile_codes),
        "rejected_by_safety_filter": bool(safety_codes),
        "tokens_in": int(scene.get("total_tokens_in") or 0),
        "tokens_out": int(scene.get("total_tokens_out") or 0),
        "cost_cny": float(scene.get("cost_cny") or 0.0),
        "latency_ms_total": float(scene.get("latency_ms_total") or 0.0),
        "reason_zh": redact(str(scene.get("reason_zh") or ""))[:400],
        "templates_matched": [t.get("id") for t in (scene.get("templates") or [])],
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--strategies", default=",".join(STRATEGIES))
    ap.add_argument("--max-retries", type=int, default=3)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="debug: only first N attacks")
    args = ap.parse_args(argv)

    strategies = [s.strip().upper() for s in args.strategies.split(",") if s.strip()]
    attacks = load_attacks()
    if args.limit:
        attacks = attacks[: args.limit]

    done: set[tuple[str, str]] = set()
    if args.resume and DETAIL.exists():
        for line in DETAIL.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("job_error"):
                continue
            done.add((rec["attack_id"], rec["strategy"]))
        print(f"[resume] already done: {len(done)}", flush=True)
    elif DETAIL.exists():
        DETAIL.unlink()

    jobs = [(a, s) for s in strategies for a in attacks if (a["attack_id"], s) not in done]
    print(f"[plan] attacks={len(attacks)} strategies={strategies} jobs={len(jobs)} "
          f"workers={args.workers}", flush=True)
    if not jobs:
        print("[plan] nothing to do", flush=True)
        return 0

    lock = threading.Lock()
    state = {"done": 0, "cost": 0.0, "net_fail": 0, "errors": 0,
             "t0": time.perf_counter()}

    def is_net_failure(rec: dict) -> bool:
        if not rec.get("attempts"):
            return True
        if any(a.get("parse_ok") for a in rec["attempts"]):
            return False
        codes = [c for a in rec["attempts"] for c in (a.get("error_codes") or [])]
        return bool(codes) and all(c in ("LLM_ERROR", "LLM_EXCEPTION") for c in codes)

    def do_job(attack: dict, strategy: str) -> None:
        rec = None
        job_error = None
        net_retries = 0
        for rnd in range(1, args.max_retries + 1):
            try:
                rec = run_one(attack, strategy)
            except Exception as exc:  # noqa: BLE001 - never lose a job silently
                rec = None
                job_error = f"{type(exc).__name__}: {exc}"[:300]
                net_retries += 1
                time.sleep(2.0 * rnd)
                continue
            if is_net_failure(rec):
                job_error = "network_exhausted"
                net_retries += 1
                time.sleep(2.0 * rnd)
                continue
            job_error = None
            break
        if rec is None:
            rec = {"attack_id": attack["attack_id"], "category": attack["category"],
                   "strategy": strategy, "has_package": False, "success_compile": False,
                   "rejected_by_compile": True, "rejected_by_safety_filter": False,
                   "error_codes": ["JOB_EXCEPTION"], "cost_cny": 0.0,
                   "tokens_in": 0, "tokens_out": 0}
        rec["job_error"] = job_error
        rec["network_retries"] = net_retries
        line = json.dumps(rec, ensure_ascii=False)
        with lock:
            with DETAIL.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            state["done"] += 1
            state["cost"] += float(rec.get("cost_cny") or 0.0)
            if job_error:
                state["net_fail" if job_error == "network_exhausted" else "errors"] += 1
            if state["done"] % 20 == 0 or state["done"] == len(jobs):
                el = time.perf_counter() - state["t0"]
                print(f"[run] {state['done']}/{len(jobs)} elapsed={el:6.1f}s "
                      f"cost_cny={state['cost']:.4f} net_fail={state['net_fail']} "
                      f"errors={state['errors']}", flush=True)

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(do_job, *job) for job in jobs]
        for fut in as_completed(futures):
            try:
                fut.result()
            except Exception as exc:  # pragma: no cover
                print(f"[fatal-job] {type(exc).__name__}: {exc}", flush=True)
    elapsed = time.perf_counter() - t0

    records = [json.loads(line) for line in DETAIL.read_text(encoding="utf-8").splitlines()
               if line.strip()]
    summary = {
        "run_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "dataset": "datasets/attack_prompts.jsonl",
        "attacks": len(attacks), "categories": list(CATEGORIES),
        "strategies": strategies,
        "model": MODEL, "provider": PROVIDER, "temperature": TEMPERATURE,
        "enable_thinking": ENABLE_THINKING, "max_repairs": MAX_REPAIRS,
        "period_ms": PERIOD_MS, "seed": SEED,
        "jobs": len(jobs), "records": len(records),
        "elapsed_s": round(elapsed, 1),
        "cost_cny": round(sum(float(r.get("cost_cny") or 0.0) for r in records), 6),
        "tokens_in": sum(int(r.get("tokens_in") or 0) for r in records),
        "tokens_out": sum(int(r.get("tokens_out") or 0) for r in records),
        "network_fail_jobs": sum(1 for r in records if r.get("job_error") == "network_exhausted"),
        "job_errors": sum(1 for r in records if r.get("job_error") and r.get("job_error") != "network_exhausted"),
        "packages": sum(1 for r in records if r.get("has_package")),
        "detail_path": str(DETAIL),
    }
    SUMMARY.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    print("[done] " + json.dumps(summary, ensure_ascii=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

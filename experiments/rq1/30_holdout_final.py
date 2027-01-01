"""RQ1 ONE-SHOT holdout final test (frozen strategies, N=120, run exactly once).

Preconditions enforced by this script:
  * ``artifacts/metrics/rq1_thresholds_frozen.json`` exists (thresholds frozen
    before the holdout was touched);
  * ``datasets/tasks_holdout.jsonl`` SHA-256 equals the value published in
    ``datasets/HOLDOUT_SHA256.txt``;
  * no previous holdout raw file exists (``--force`` is only for crash recovery
    of a partially written file, it is logged in the artifact).

Runs the frozen delivery strategy + S1 baseline, plus the L2 template-slot
strategy as an *additional reference* (not part of the gate decision).
Writes:
  * experiments/rq1/raw/holdout_final_raw.jsonl
  * experiments/rq1/holdout_task_detail.jsonl
  * artifacts/metrics/rq1_holdout_final.json
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import leak_patch  # noqa: E402
import rq1_common as C  # noqa: E402


def _load_module(filename: str):
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(filename.replace(".py", ""), path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


AGG = _load_module("20_aggregate.py")


def parse_args(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--max-retries", type=int, default=3)
    ap.add_argument("--include-l2", action="store_true", default=True)
    ap.add_argument("--no-l2", dest="include_l2", action="store_false")
    ap.add_argument("--force", action="store_true")
    return ap.parse_args(argv)


def expected_holdout_hash() -> str:
    text = (C.REPO / "datasets" / "HOLDOUT_SHA256.txt").read_text(encoding="utf-8")
    return text.split()[0].strip().lower()


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv=None) -> int:
    args = parse_args(argv)
    leak_patch.install()

    # ---- preconditions ---------------------------------------------------
    freeze_path = C.METRICS / "rq1_thresholds_frozen.json"
    if not freeze_path.exists():
        print("[abort] thresholds not frozen yet (artifacts/metrics/rq1_thresholds_frozen.json)",
              flush=True)
        return 2
    frozen = json.loads(freeze_path.read_text(encoding="utf-8"))
    best = frozen["decision"]["delivery_strategy"]
    thresholds = frozen["frozen_thresholds"]

    holdout_path = C.DATA_FILES["holdout"]
    actual = file_sha256(holdout_path)
    expected = expected_holdout_hash()
    if actual != expected:
        print(f"[abort] holdout SHA-256 mismatch: {actual} != {expected}", flush=True)
        return 3

    raw_path = C.RAWDIR / "holdout_final_raw.jsonl"
    if raw_path.exists() and not args.force:
        print(f"[abort] {raw_path} already exists -> holdout is one-shot; use --force only to "
              f"recover a crashed partial run", flush=True)
        return 4

    tasks = C.load_tasks("holdout")
    jobs = []
    for task in tasks:
        jobs.append((task, best, "L3"))
        jobs.append((task, "S1", "L3"))
        if args.include_l2:
            jobs.append((task, "S2", "L2"))   # L2 reference: template-slot baseline
    print(f"[plan] holdout N={len(tasks)} strategies={[best, 'S1']}"
          f"{['L2'] if args.include_l2 else []} jobs={len(jobs)} workers={args.workers} "
          f"holdout_sha256={actual}", flush=True)

    C.RAWDIR.mkdir(parents=True, exist_ok=True)
    if raw_path.exists():
        raw_path.unlink()
    state = {"done": 0, "cost": 0.0, "net": 0, "err": 0, "t0": time.perf_counter()}
    import threading
    lock = threading.Lock()

    def do_job(task: dict, strategy: str, level: str) -> None:
        net_retries, scene, job_error = 0, None, None
        for round_no in range(1, args.max_retries + 1):
            try:
                scene = C.run_one(task, strategy, seed=42, level=level,
                                  max_repairs=C.MAX_REPAIRS)
            except Exception as exc:
                job_error = f"{type(exc).__name__}: {exc}"[:300]
                net_retries += 1
                time.sleep(2.0 * round_no)
                continue
            if C.is_network_failure(scene):
                net_retries += 1
                job_error = "network_exhausted"
                time.sleep(2.0 * round_no)
                continue
            job_error = None
            break
        rec = {"split": "holdout", "task_id": task["task_id"], "strategy": strategy,
               "level": level, "repeat": 1, "seed": 42, "difficulty": task.get("difficulty"),
               "family": task.get("family"), "oracle_id": task.get("oracle_id"),
               "network_retries": net_retries, "job_error": job_error,
               "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
        if scene is not None:
            rec["scene"] = scene
        with lock:
            with raw_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            state["done"] += 1
            if job_error:
                state["net" if job_error == "network_exhausted" else "err"] += 1
            if scene:
                state["cost"] += float(scene.get("cost_cny", 0.0) or 0.0)
            if state["done"] % 20 == 0 or state["done"] == len(jobs):
                print(f"[run] {state['done']}/{len(jobs)} cost_cny={state['cost']:.4f} "
                      f"elapsed={time.perf_counter() - state['t0']:.0f}s", flush=True)

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = [pool.submit(do_job, *job) for job in jobs]
        for fut in as_completed(futs):
            fut.result()
    elapsed = time.perf_counter() - t0

    # ---- aggregate -------------------------------------------------------
    rows, dropped = AGG.load_rows(raw_path)
    per_strategy = {}
    detail_rows = []
    for label in sorted({("L2" if r.get("level") == "L2" else r["strategy"]) for r in rows}):
        sub = [r for r in rows
               if ("L2" if r.get("level") == "L2" else r["strategy"]) == label]
        level = "L2" if label == "L2" else "L3"
        strategy = sub[0]["strategy"]
        m = AGG.group_metrics(sub)
        m["wilson_ci95_scr1_pct"] = list(C.wilson_ci(
            sum(r["first_pass_semantic"] for r in sub), len(sub)))
        m["wilson_ci95_final_pct"] = list(C.wilson_ci(
            sum(r["final_semantic_ok"] for r in sub), len(sub)))
        m["role"] = ("delivery_strategy" if label == best and level == "L3"
                     else ("baseline_S1" if label == "S1" else "additional_reference_L2"))
        m["strategy"] = strategy
        m["level"] = level
        per_strategy[label] = m
        for r in sub:
            detail_rows.append({
                "task_id": r["task_id"], "strategy": strategy, "level": level,
                "difficulty": r["difficulty"], "family": r["family"], "oracle_id": r["oracle_id"],
                "first_pass_semantic": r["first_pass_semantic"],
                "final_semantic_ok": r["final_semantic_ok"],
                "success_compile": r["success_compile"],
                "total_attempts": r["total_attempts"],
                "tokens_in": r["tokens_in"], "tokens_out": r["tokens_out"],
                "cost_cny": r["cost_cny"], "latency_ms_total": r["latency_ms_total"],
                "reason_zh": r["reason_zh"],
            })

    detail_path = C.EXPDIR / "holdout_task_detail.jsonl"
    detail_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in detail_rows) + "\n",
                           encoding="utf-8")

    # ---- frozen-threshold confirmation (no retuning!) --------------------
    s1 = per_strategy.get("S1", {})
    b = per_strategy.get(best, {})
    sigma_s1 = float(frozen["calibration"]["measured"]["S1"]["scr1_std_pct"])
    delta = float(b.get("scr1_pct", 0.0)) - float(s1.get("scr1_pct", 0.0))
    confirm = {
        "holdout_sha256_matches_expected": actual == expected,
        "holdout_sha256": actual,
        "T1_scr1_ge_80pct": float(b.get("scr1_pct", 0.0)) >= thresholds["T1_absolute_scr1_min_pct"],
        "T2_delta_ge_15pp": delta >= thresholds["T2_relative_delta_min_pp"],
        "T2_delta_gt_3sigma_s1": delta > 3.0 * sigma_s1,
        "delta_vs_S1_pp": round(delta, 3),
        "sigma_s1_pp_from_calibration": round(sigma_s1, 3),
    }
    confirm["decision_confirmed_on_holdout"] = bool(
        confirm["T1_scr1_ge_80pct"]
        and (confirm["T2_delta_ge_15pp"] or confirm["T2_delta_gt_3sigma_s1"]))

    out = {
        "experiment": "RQ1: natural-language -> restricted logic (SLIR) generation strategy comparison",
        "split": "holdout",
        "note": "ONE-SHOT final test after strategy + code freeze; holdout never used for tuning.",
        "holdout_sha256": actual,
        "holdout_sha256_expected": expected,
        "holdout_sha256_matches": actual == expected,
        "model": C.MODEL,
        "provider": C.PROVIDER,
        "temperature": C.TEMPERATURE,
        "enable_thinking": C.ENABLE_THINKING,
        "max_repairs": C.MAX_REPAIRS,
        "seed": 42,
        "n_tasks": len(tasks),
        "freeze": {
            "frozen_at": frozen["frozen_at"],
            "delivery_strategy": best,
            "thresholds": thresholds,
            "calibration_measured": frozen["calibration"]["measured"],
            "freeze_file": str(freeze_path.relative_to(C.REPO)).replace("\\", "/"),
            "freeze_sha256": file_sha256(freeze_path),
        },
        "repeats": 1,
        "results": per_strategy,
        "frozen_threshold_confirmation": confirm,
        "per_task_detail_path": str(detail_path.relative_to(C.REPO)).replace("\\", "/"),
        "raw_path": str(raw_path.relative_to(C.REPO)).replace("\\", "/"),
        "dropped_jobs": dropped,
        "run": {"jobs": len(jobs), "elapsed_s": round(elapsed, 1),
                "cost_cny": round(state["cost"], 6),
                "network_exhausted": state["net"], "job_errors": state["err"],
                "force_used": bool(args.force)},
        "cumulative_cost_cny": {
            "dev_pilot": 0.845591,
            "strategy_eval_prefix_bug_run": 2.985699,
            "strategy_eval_after_leak_fix": 3.421128,
            "holdout_final": round(state["cost"], 6),
        },
        "guardrails_dll": None,
        "environment_note": "host C DLL (runtime_c/host/safevm.dll via safevm_ctypes) used for "
                            "simulation pre-check during generation; extra guardrail probes in "
                            "artifacts/metrics/rq1_guardrail_dll.json",
    }
    out_path = C.METRICS / "rq1_holdout_final.json"
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    brief = {"holdout_sha256_ok": out["holdout_sha256_matches"], "delivery_strategy": best,
             "results": {k: {"scr1_pct": v.get("scr1_pct"),
                             "scr1_ci95": v.get("wilson_ci95_scr1_pct"),
                             "final_pct": v.get("final_semantic_pct"),
                             "easy": v.get("scr1_pct_easy"), "medium": v.get("scr1_pct_medium"),
                             "hard": v.get("scr1_pct_hard"),
                             "latency_mean": v.get("latency_ms_mean"),
                             "latency_p95": v.get("latency_ms_p95"),
                             "tokens_in": v.get("tokens_in_mean"),
                             "tokens_out": v.get("tokens_out_mean"),
                             "cost_mean": v.get("cost_cny_mean"),
                             "cost_total": v.get("cost_cny_total")}
                         for k, v in per_strategy.items()},
             "confirmation": confirm, "cost_cny": out["run"]["cost_cny"], "out": str(out_path)}
    print(json.dumps(brief, ensure_ascii=True, indent=1), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

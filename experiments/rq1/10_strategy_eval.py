"""RQ1 strategy round: S1 / S2 / S3 x 3 independent repeats on strategy_eval_set (N=60).

Runs the frozen v2 pipeline via ``cloud.pipeline.generate_scene`` with the
semantic Test Oracle (``task=task``), max_repairs=2, temperature 0.2,
enable_thinking=False, model deepseek-v4.1-flash-1214.

Concurrency: N worker threads; every job is appended atomically to a JSONL raw
log so an interrupted run can resume with ``--resume``.

Usage (PowerShell, from trustlogic/):
    .venv/Scripts/python.exe experiments/rq1/10_strategy_eval.py --workers 5
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import rq1_common as C  # noqa: E402
import leak_patch  # noqa: E402


def parse_args(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="strategy_eval", choices=["strategy_eval", "dev", "holdout"])
    ap.add_argument("--strategies", default="S1,S2,S3")
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--seeds", default=",".join(str(s) for s in C.SEEDS))
    ap.add_argument("--max-retries", type=int, default=3,
                    help="job-level retries when every attempt failed in the LLM transport")
    ap.add_argument("--out", default="")
    ap.add_argument("--resume", action="store_true")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    # Experiment-scoped fix for the anti-leak false positive on public grammar
    # identifiers ("btn0"/"btn1" appearing inside task['params']); see
    # experiments/rq1/leak_patch.py for the audit trail.
    leak_patch.install()
    strategies = [s.strip().upper() for s in args.strategies.split(",") if s.strip()]
    seeds = [int(s) for s in args.seeds.split(",") if s.strip()]
    if len(seeds) < args.repeats:
        seeds = [42 + i for i in range(args.repeats)]
    tasks = C.load_tasks(args.split)

    C.RAWDIR.mkdir(parents=True, exist_ok=True)
    out_path = Path(args.out) if args.out else C.RAWDIR / f"{args.split}_raw.jsonl"
    if out_path.exists() and not args.resume:
        out_path.unlink()

    done: set[tuple[str, str, int]] = set()
    if args.resume and out_path.exists():
        for line in out_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("job_error") in ("network_exhausted",):
                continue
            done.add((rec["task_id"], rec["strategy"], int(rec["repeat"])))
        print(f"[resume] already completed jobs: {len(done)}", flush=True)

    jobs = []
    for rep in range(1, args.repeats + 1):
        seed = seeds[rep - 1]
        for task in tasks:
            for strategy in strategies:
                key = (task["task_id"], strategy, rep)
                if key in done:
                    continue
                jobs.append((task, strategy, rep, seed))
    print(f"[plan] split={args.split} tasks={len(tasks)} strategies={strategies} "
          f"repeats={args.repeats} seeds={seeds[:args.repeats]} jobs={len(jobs)} "
          f"workers={args.workers} raw={out_path}", flush=True)
    if not jobs:
        print("[plan] nothing to do", flush=True)
        return 0

    lock = threading.Lock()
    state = {"done": 0, "cost": 0.0, "net_exhausted": 0, "errors": 0,
             "tokens_in": 0, "tokens_out": 0, "t0": time.perf_counter()}

    def log_record(rec: dict) -> None:
        line = json.dumps(rec, ensure_ascii=False)
        with lock:
            with out_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def do_job(task: dict, strategy: str, rep: int, seed: int) -> dict:
        net_retries = 0
        scene = None
        job_error = None
        for attempt_round in range(1, args.max_retries + 1):
            try:
                scene = C.run_one(task, strategy, seed=seed)
            except Exception as exc:  # defensive: never lose a job silently
                job_error = f"{type(exc).__name__}: {exc}"[:300]
                net_retries += 1
                time.sleep(2.0 * attempt_round)
                continue
            if C.is_network_failure(scene):
                net_retries += 1
                job_error = "network_exhausted"
                time.sleep(2.0 * attempt_round)
                continue
            job_error = None
            break
        rec = {
            "split": args.split,
            "task_id": task["task_id"],
            "strategy": strategy,
            "repeat": rep,
            "seed": seed,
            "difficulty": task.get("difficulty"),
            "family": task.get("family"),
            "oracle_id": task.get("oracle_id"),
            "network_retries": net_retries,
            "job_error": job_error,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        if scene is not None:
            rec["scene"] = scene
        log_record(rec)
        with lock:
            state["done"] += 1
            if job_error == "network_exhausted" or job_error:
                state["net_exhausted" if job_error == "network_exhausted" else "errors"] += 1
            if scene:
                state["cost"] += float(scene.get("cost_cny", 0.0) or 0.0)
                state["tokens_in"] += int(scene.get("total_tokens_in", 0) or 0)
                state["tokens_out"] += int(scene.get("total_tokens_out", 0) or 0)
            if state["done"] % 10 == 0 or state["done"] == len(jobs):
                el = time.perf_counter() - state["t0"]
                print(f"[run] {state['done']}/{len(jobs)} elapsed={el:6.1f}s "
                      f"cost_cny={state['cost']:.4f} net_exhausted={state['net_exhausted']} "
                      f"errors={state['errors']}", flush=True)
        return rec

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(do_job, *job) for job in jobs]
        for fut in as_completed(futures):
            try:
                fut.result()
            except Exception as exc:  # pragma: no cover
                print(f"[fatal-job] {type(exc).__name__}: {exc}", flush=True)

    elapsed = time.perf_counter() - t0
    summary = {
        "split": args.split,
        "strategies": strategies,
        "repeats": args.repeats,
        "seeds": seeds[:args.repeats],
        "jobs": len(jobs),
        "elapsed_s": round(elapsed, 1),
        "cost_cny": round(state["cost"], 6),
        "tokens_in": state["tokens_in"],
        "tokens_out": state["tokens_out"],
        "network_exhausted_jobs": state["net_exhausted"],
        "job_errors": state["errors"],
        "raw_path": str(out_path),
        "model": C.MODEL,
        "temperature": C.TEMPERATURE,
        "enable_thinking": C.ENABLE_THINKING,
        "max_repairs": C.MAX_REPAIRS,
        "leak_adapter": "public grammar identifiers filtered from assert_messages_no_leak "
                        "(see experiments/rq1/leak_patch.py; core files untouched)",
        "leak_adapter_filtered": leak_patch.drain(),
    }
    C.METRICS.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    (C.METRICS / f"rq1_run_{args.split}_{stamp}.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    print("[done] " + json.dumps(summary, ensure_ascii=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

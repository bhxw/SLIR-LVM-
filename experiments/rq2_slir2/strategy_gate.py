#!/usr/bin/env python3
"""Expressive Logic Benchmark (ELB) strategy-gate evaluation & one-shot frozen holdout.

Strategies:
  B1 (SLIR 1.0 baseline): grammar_version='v1', strategy='S2', baseline fair hint
      that set_tilt_warn(N) can report values (clamped 500..4500 cdeg) and emit N
      pulses can report counts (500 ms Safety cooldown).
  E1 (SLIR 2.0 strategy): grammar_version='v2', strategy='S2' with built-in SLIR 2.0
      physical-unit knowledge card (report(), every, lin_acc, gyro*dt_ms/100).

Usage:
  # 1) Run on eval split (60 tasks) for both strategies to measure variance before freezing
  python experiments/rq2_slir2/strategy_gate.py --split eval --strategies B1,E1 --repeats 1 --workers 6

  # 2) Freeze thresholds in docs/gates/slir-expressive-extension/attempts.md, then ONE-SHOT holdout:
  python experiments/rq2_slir2/strategy_gate.py --split holdout --strategies B1,E1 --repeats 1 --workers 6 --final
"""
from __future__ import annotations
import argparse
import json
import math
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from cloud.pipeline import generate_scene
from datasets.expressive_oracles import make_expressive_stimulus, evaluate_expressive_oracle
from compiler import constants as C

B1_FAIR_CONTEXT = (
    "【基线 SLIR 1.0 可用能力补充提示】当前环境使用 SLIR 1.0 基础文法：可用的传感输入只有 pitch()/roll()/"
    "acc()(合加速度mg)/gyro()(Z轴角速度0.1°/s)/lux()/uptime_ms() 与按钮标志，不支持 lin_acc()/gyro_abs()/dt_ms() "
    "等扩展函数，不支持 every 并行块和 report() 语句，wait 只能是 20..5000 ms 整数毫秒。\n"
    "若需要把计数结果报告给电脑，你可以使用两种受限方式之一：① 用 `emit <1..63>` 产生事件脉冲（注意 Safety Kernel "
    "对非零事件有 500ms 冷却，间隔小于 500ms 的事件会被内核滤除，统计时可按冷却期合并事件个数）；② 用 `set_tilt_warn(<整数>)` "
    "把参数写到 param_id=1（内核会把数值夹紧在 500..4500 之间并透传上报给上位机），若次数小于 500 可乘以 10 倍上报并在规则里按倍数换算。\n"
    "请在你仅有的这些能力下尽最大努力写出满足用户需求的程序。"
)


def load_split(split: str) -> list[dict]:
    p = ROOT / "datasets" / f"expressive_{split}.jsonl"
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def oracle_eval_fn(task: dict):
    def _ev(safe_outs: list[dict], frames: list[dict]):
        return evaluate_expressive_oracle(task, safe_outs)
    return _ev


def run_one(task: dict, strategy: str, seed: int) -> dict:
    is_b1 = strategy.upper() == "B1"
    t0 = time.time()
    try:
        scene = generate_scene(
            task["instruction"],
            target_node=1,
            level="L3",
            strategy="S2",
            period_ms=int(task.get("period_ms", 20)),
            max_repairs=2,
            simulate_check=True,
            safety_filter=True,
            task=task,
            oracle_eval=oracle_eval_fn(task),
            temperature=0.2,
            seed=seed,
            enable_thinking=False,
            grammar_version="v1" if is_b1 else "v2",
            extra_prompt_context=B1_FAIR_CONTEXT if is_b1 else None,
        )
    except Exception as exc:
        return {"task_id": task["task_id"], "family": task["family"], "strategy": strategy,
                "error": f"{type(exc).__name__}: {exc}", "scr_1": False, "final_ok": False, "cost_cny": 0.0}

    attempts = scene.get("attempts") or []
    scr_1 = bool(attempts and attempts[0].get("semantic_ok") is True)
    final_ok = bool(scene.get("final_semantic_ok") is True)
    compile_ok = bool(scene.get("success_compile"))
    cost_cny = round(float(scene.get("cost_cny", 0.0) or 0.0), 6)
    last_slir = ""
    for a in reversed(attempts):
        if a.get("slir_text"):
            last_slir = a["slir_text"]
            break
    # Check Safety-after envelope compliance on last body if present
    return {
        "task_id": task["task_id"], "family": task["family"], "strategy": strategy,
        "seed": seed, "grammar_version": "v1" if is_b1 else "v2",
        "scr_1": scr_1, "final_ok": final_ok, "compile_ok": compile_ok,
        "attempts": len(attempts), "cost_cny": cost_cny,
        "latency_s": round(time.time() - t0, 2),
        "slir_last": last_slir[:1500],
        "attempt_reasons": [a.get("sim_reason_zh", "")[:160] for a in attempts],
        "error_codes": [[e.get("code") for e in (a.get("errors") or [])] for a in attempts],
        "first_attempt_slir": (attempts[0].get("slir_text", "")[:1500] if attempts else ""),
    }


def wilson95(k: int, n: int) -> list[float]:
    if n == 0:
        return [0.0, 0.0]
    z = 1.959964
    p = k / n
    den = 1 + z * z / n
    c = p + z * z / (2 * n)
    d = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return [round(max(0.0, (c - d) / den), 4), round(min(1.0, (c + d) / den), 4)]


def mcnemar_exact_p(b: int, c: int) -> float:
    """Two-sided exact McNemar binomial test where b = E1 only pass, c = B1 only pass."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    # P(X <= k) for X ~ Binom(n, 0.5) doubled
    from math import comb
    p_low = sum(comb(n, i) for i in range(0, k + 1)) / (2 ** n)
    return min(1.0, 2.0 * p_low)


def summarize(rows: list[dict], label: str) -> dict:
    summary = {"label": label, "n_jobs": len(rows), "strategies": {}}
    for st in sorted(set(r["strategy"] for r in rows)):
        sub = [r for r in rows if r["strategy"] == st]
        n = len(sub)
        k1 = sum(1 for r in sub if r.get("scr_1"))
        kf = sum(1 for r in sub if r.get("final_ok"))
        cost = sum(float(r.get("cost_cny", 0.0) or 0.0) for r in sub)
        by_fam = {}
        for fam in ("period_oscillate", "seq_loop", "shake_count", "turns_count"):
            fsub = [r for r in sub if r.get("family") == fam]
            fn = len(fsub)
            by_fam[fam] = {
                "n": fn,
                "scr_1": sum(1 for r in fsub if r.get("scr_1")),
                "scr_1_pct": round(100.0 * sum(1 for r in fsub if r.get("scr_1")) / fn, 2) if fn else None,
                "final_ok_pct": round(100.0 * sum(1 for r in fsub if r.get("final_ok")) / fn, 2) if fn else None,
            }
        summary["strategies"][st] = {
            "n": n, "scr_1_pass": k1, "scr_1_pct": round(100.0 * k1 / n, 2) if n else 0.0,
            "scr_1_wilson95": wilson95(k1, n),
            "final_ok_pass": kf, "final_ok_pct": round(100.0 * kf / n, 2) if n else 0.0,
            "compile_ok_pct": round(100.0 * sum(1 for r in sub if r.get("compile_ok")) / n, 2) if n else 0.0,
            "total_cost_cny": round(cost, 4),
            "by_family": by_fam,
        }
    # Paired McNemar on (task_id, repeat) when both strategies present
    by_key: dict[tuple, dict] = {}
    for r in rows:
        key = (r["task_id"], r.get("seed"))
        by_key.setdefault(key, {})[r["strategy"]] = bool(r.get("scr_1"))
    b1_only = 0
    e1_only = 0
    for d in by_key.values():
        if "B1" in d and "E1" in d:
            if d["E1"] and not d["B1"]:
                e1_only += 1
            elif d["B1"] and not d["E1"]:
                b1_only += 1
    summary["paired"] = {"E1_only_pass": e1_only, "B1_only_pass": b1_only, "mcnemar_p": round(mcnemar_exact_p(e1_only, b1_only), 6)}
    return summary


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=["dev", "eval", "holdout", "confirm"], default="eval")
    ap.add_argument("--strategies", default="B1,E1")
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--seed-base", type=int, default=20260101)
    ap.add_argument("--final", action="store_true", help="One-shot holdout run; refuses to overwrite existing final json")
    args = ap.parse_args()

    strategies = [s.strip().upper() for s in args.strategies.split(",") if s.strip()]
    tasks = load_split(args.split)
    fname_final = "slir2_confirm_final.json" if args.split == "confirm" else "slir2_holdout_final.json"
    out_json = ROOT / "artifacts" / "metrics" / (fname_final if args.final else f"slir2_strategy_{args.split}.json")
    raw_path = ROOT / "artifacts" / "tmp" / f"slir2_raw_{args.split}_{'final' if args.final else 'iter'}.jsonl"
    if args.final and out_json.exists():
        raise SystemExit(f"Refusing to overwrite one-shot holdout result {out_json} (holdout 只跑一次铁律！)")
    # Write SHA-256 verification for holdout before running
    if args.split in ("holdout", "confirm"):
        import hashlib
        sha_file = ROOT / "datasets" / "EXPRESSIVE_HOLDOUT_SHA256.txt"
        commit_lines = {}
        for l in sha_file.read_text(encoding="utf-8").splitlines():
            l = l.strip()
            if not l:
                continue
            parts = l.split()
            if len(parts) >= 2:
                commit_lines[parts[-1]] = parts[0]
        target_name = f"expressive_{args.split}.jsonl"
        actual = hashlib.sha256((ROOT / "datasets" / target_name).read_bytes()).hexdigest()
        assert commit_lines.get(target_name) == actual, f"{target_name} SHA-256 mismatch vs frozen commitment!"

    raw_path.parent.mkdir(parents=True, exist_ok=True)
    done_keys = set()
    existing_rows: list[dict] = []
    if raw_path.exists() and not args.final:
        for line in raw_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                if not r.get("error"):
                    existing_rows.append(r)
                    done_keys.add((r["task_id"], r["strategy"], r.get("seed")))
    rows = list(existing_rows)
    jobs = []
    for rep in range(args.repeats):
        seed = args.seed_base + rep
        for t in tasks:
            for st in strategies:
                if (t["task_id"], st, seed) not in done_keys:
                    jobs.append((t, st, seed))
    print(f"[plan] split={args.split} tasks={len(tasks)} strategies={strategies} remaining_jobs={len(jobs)} -> {out_json.name}", flush=True)
    t_start = time.time()
    lock = threading.Lock()
    with ThreadPoolExecutor(max_workers=args.workers) as pool, raw_path.open("a", encoding="utf-8") as fp:
        futs = {pool.submit(run_one, t, st, sd): (t, st, sd) for (t, st, sd) in jobs}
        n_done = 0
        for fut in as_completed(futs):
            r = fut.result()
            with lock:
                rows.append(r)
                fp.write(json.dumps(r, ensure_ascii=False) + "\n")
                fp.flush()
                n_done += 1
                if n_done % 12 == 0 or n_done == len(jobs):
                    ok_e1 = sum(1 for x in rows if x["strategy"] == "E1" and x.get("scr_1"))
                    ok_b1 = sum(1 for x in rows if x["strategy"] == "B1" and x.get("scr_1"))
                    cost = sum(float(x.get("cost_cny", 0.0)) for x in rows)
                    print(f"  progress {n_done}/{len(jobs)} E1_scr1={ok_e1} B1_scr1={ok_b1} cum_cost≈¥{cost:.3f} ({time.time()-t_start:.0f}s)", flush=True)

    summ = summarize(rows, f"{args.split}_{'final' if args.final else 'iter'}")
    summ["split"] = args.split
    summ["wall_s"] = round(time.time() - t_start, 1)
    summ["strategies_tested"] = strategies
    summ["one_shot_holdout"] = bool(args.final)
    out_json.write_text(json.dumps(summ, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summ["strategies"], ensure_ascii=False, indent=2), flush=True)
    print("Paired:", summ["paired"], flush=True)
    print("Saved:", out_json, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

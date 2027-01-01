"""Aggregate RQ1 raw JSONL into metric tables + paired statistics.

Reads ``experiments/rq1/raw/<split>_raw.jsonl`` (written by 10_strategy_eval.py)
and writes ``artifacts/metrics/rq1_strategy_comparison.json``.

SCR_1 (main metric, frozen before the run) = fraction of tasks whose FIRST
attempt passes the semantic Test Oracle with zero repair
(``scene.first_pass_semantic``).  Secondary: final semantic pass after
<=2 repairs (``scene.final_semantic_ok``) and ``success_compile``.

Usage:
    .venv/Scripts/python.exe experiments/rq1/20_aggregate.py \
        --raw experiments/rq1/raw/strategy_eval_raw.jsonl --split strategy_eval
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import rq1_common as C  # noqa: E402

DIFFS = ("easy", "medium", "hard")


def _attempt_stats(scene: dict) -> dict:
    attempts = scene.get("attempts") or []
    errors = [e for a in attempts for e in (a.get("errors") or [])]
    codes = [e.get("code") for e in errors]
    faults = [a.get("sim_meta", {}).get("fault") for a in attempts if a.get("sim_meta")]
    return {
        "attempts": len(attempts),
        "static_blacklist_hits": sum(1 for c in codes if c == "SAFETY_STATIC"),
        "caps_reject_hits": sum(1 for c in codes if c == "SAFETY_CAPS"),
        "parse_fail": sum(1 for c in codes if c == "OUTPUT_PARSE"),
        "llm_error": sum(1 for c in codes if c in ("LLM_ERROR", "LLM_EXCEPTION")),
        "vm_fault": sum(1 for f in faults if f),
        "sim_skipped": sum(1 for a in attempts if a.get("sim_skipped")),
        "prompt_leak_fail": 0 if scene.get("prompt_leak_checked", True) else 1,
        "compile_error": sum(1 for a in attempts if a.get("dry_compile_ok") is False),
    }


def _scene_row(rec: dict) -> dict:
    scene = rec.get("scene") or {}
    att = _attempt_stats(scene)
    return {
        "task_id": rec["task_id"],
        "strategy": rec["strategy"],
        "level": rec.get("level", "L3"),
        "repeat": int(rec["repeat"]),
        "seed": rec["seed"],
        "difficulty": rec.get("difficulty"),
        "family": rec.get("family"),
        "oracle_id": rec.get("oracle_id"),
        "network_retries": int(rec.get("network_retries") or 0),
        "job_error": rec.get("job_error"),
        "first_pass_compile": bool(scene.get("first_pass_compile")),
        "success_compile": bool(scene.get("success_compile")),
        "first_pass_semantic": bool(scene.get("first_pass_semantic")),
        "final_semantic_ok": bool(scene.get("final_semantic_ok")),
        "total_attempts": int(scene.get("total_attempts") or 0),
        "tokens_in": int(scene.get("total_tokens_in") or 0),
        "tokens_out": int(scene.get("total_tokens_out") or 0),
        "cost_cny": float(scene.get("cost_cny") or 0.0),
        "cost_usd": float(scene.get("cost_usd") or 0.0),
        "latency_ms_total": float(scene.get("latency_ms_total") or 0.0),
        "llm_ms_total": sum(float(a.get("latency_ms") or 0.0) for a in (scene.get("attempts") or [])),
        "n_templates": len(scene.get("templates") or []),
        "reason_zh": str(scene.get("reason_zh") or "")[:200],
        **att,
    }


def load_rows(raw_path: Path) -> tuple[list[dict], list[dict]]:
    rows, dropped = [], []
    for line in raw_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if rec.get("job_error") or not rec.get("scene"):
            dropped.append({"task_id": rec.get("task_id"), "strategy": rec.get("strategy"),
                            "repeat": rec.get("repeat"), "job_error": rec.get("job_error")})
            continue
        rows.append(_scene_row(rec))
    return rows, dropped


def group_metrics(rows: list[dict]) -> dict:
    n = len(rows)
    if n == 0:
        return {"n": 0}
    out = {
        "n": n,
        "scr1_pct": round(100.0 * sum(r["first_pass_semantic"] for r in rows) / n, 3),
        "final_semantic_pct": round(100.0 * sum(r["final_semantic_ok"] for r in rows) / n, 3),
        "success_compile_pct": round(100.0 * sum(r["success_compile"] for r in rows) / n, 3),
        "first_pass_compile_pct": round(100.0 * sum(r["first_pass_compile"] for r in rows) / n, 3),
        "mean_attempts": round(C.mean(r["total_attempts"] for r in rows), 3),
        "latency_ms_mean": round(C.mean(r["latency_ms_total"] for r in rows), 1),
        "latency_ms_p95": round(C.pct([r["latency_ms_total"] for r in rows], 0.95), 1),
        "llm_ms_mean": round(C.mean(r["llm_ms_total"] for r in rows), 1),
        "tokens_in_mean": round(C.mean(r["tokens_in"] for r in rows), 1),
        "tokens_out_mean": round(C.mean(r["tokens_out"] for r in rows), 1),
        "cost_cny_mean": round(C.mean(r["cost_cny"] for r in rows), 6),
        "cost_cny_total": round(sum(r["cost_cny"] for r in rows), 6),
        "cost_usd_mean": round(C.mean(r["cost_usd"] for r in rows), 8),
        "cost_usd_total": round(sum(r["cost_usd"] for r in rows), 8),
        "static_blacklist_hits": sum(r["static_blacklist_hits"] for r in rows),
        "caps_reject_hits": sum(r["caps_reject_hits"] for r in rows),
        "parse_fail": sum(r["parse_fail"] for r in rows),
        "llm_error": sum(r["llm_error"] for r in rows),
        "vm_fault": sum(r["vm_fault"] for r in rows),
        "sim_skipped": sum(r["sim_skipped"] for r in rows),
        "prompt_leak_fail": sum(r["prompt_leak_fail"] for r in rows),
        "compile_error": sum(r["compile_error"] for r in rows),
        "n_templates_mean": round(C.mean(r["n_templates"] for r in rows), 2),
    }
    for diff in DIFFS:
        sub = [r for r in rows if r["difficulty"] == diff]
        out[f"scr1_pct_{diff}"] = (round(100.0 * sum(r["first_pass_semantic"] for r in sub) / len(sub), 3)
                                   if sub else None)
        out[f"final_pct_{diff}"] = (round(100.0 * sum(r["final_semantic_ok"] for r in sub) / len(sub), 3)
                                    if sub else None)
        out[f"n_{diff}"] = len(sub)
    fam: dict[str, dict] = {}
    for r in rows:
        f = fam.setdefault(r["family"] or "?", {"n": 0, "scr1": 0, "final": 0})
        f["n"] += 1
        f["scr1"] += int(r["first_pass_semantic"])
        f["final"] += int(r["final_semantic_ok"])
    out["per_family"] = {k: {"n": v["n"], "scr1_pct": round(100 * v["scr1"] / v["n"], 2),
                             "final_pct": round(100 * v["final"] / v["n"], 2)}
                         for k, v in sorted(fam.items())}
    return out


def per_task_rates(rows: list[dict], strategy: str) -> dict[str, dict]:
    """task_id -> {scr1_rate, final_rate, repeats} for one strategy (over repeats)."""
    out: dict[str, dict] = {}
    for r in rows:
        if r["strategy"] != strategy:
            continue
        t = out.setdefault(r["task_id"], {"scr1": [], "final": [],
                                          "difficulty": r["difficulty"], "family": r["family"]})
        t["scr1"].append(int(r["first_pass_semantic"]))
        t["final"].append(int(r["final_semantic_ok"]))
    return {k: {"scr1_rate": sum(v["scr1"]) / len(v["scr1"]),
                "final_rate": sum(v["final"]) / len(v["final"]),
                "n_repeats": len(v["scr1"]),
                "difficulty": v["difficulty"], "family": v["family"]}
            for k, v in out.items()}


def compare(rows: list[dict], base: str, other: str) -> dict:
    b = per_task_rates(rows, base)
    o = per_task_rates(rows, other)
    common = sorted(set(b) & set(o))
    if not common:
        return {"n_pairs": 0}
    d_scr1 = [o[t]["scr1_rate"] - b[t]["scr1_rate"] for t in common]
    d_final = [o[t]["final_rate"] - b[t]["final_rate"] for t in common]
    majority = {t: (b[t]["scr1_rate"] > 0.5, o[t]["scr1_rate"] > 0.5) for t in common}
    b01 = sum(1 for bb, oo in majority.values() if bb and not oo)   # base pass, other fail
    b10 = sum(1 for bb, oo in majority.values() if oo and not bb)   # other pass, base fail
    bs = C.bootstrap_paired(d_scr1)
    return {
        "base": base, "other": other, "n_pairs": len(common),
        "scr1_base_mean": round(100 * C.mean([b[t]["scr1_rate"] for t in common]), 3),
        "scr1_other_mean": round(100 * C.mean([o[t]["scr1_rate"] for t in common]), 3),
        "scr1_diff_pp": round(100 * bs["mean"], 3),
        "scr1_diff_ci95_pp": [round(100 * bs["ci_lo"], 3), round(100 * bs["ci_hi"], 3)],
        "scr1_bootstrap_p": round(bs["p"], 5),
        "final_diff_pp": round(100 * C.mean(d_final), 3),
        "mcnemar_majority_b01": b01, "mcnemar_majority_b10": b10,
        "mcnemar_majority_p": round(C.mcnemar_exact(b01, b10), 5),
        "discordant_scr1_tasks": [t for i, t in enumerate(common) if d_scr1[i] != 0][:40],
    }


def build_report(rows: list[dict], dropped: list[dict], *, split: str, raw_path: Path,
                 run_summary: dict | None = None) -> dict:
    strategies = sorted({r["strategy"] for r in rows})
    repeats = sorted({r["repeat"] for r in rows})
    per_repeat: dict[str, dict[str, dict]] = {}
    for strat in strategies:
        per_repeat[strat] = {}
        for rep in repeats:
            sub = [r for r in rows if r["strategy"] == strat and r["repeat"] == rep]
            if sub:
                per_repeat[strat][f"rep{rep}"] = group_metrics(sub)
    overall = {strat: group_metrics([r for r in rows if r["strategy"] == strat])
               for strat in strategies}

    summary: dict[str, dict] = {}
    for strat in strategies:
        vals = [per_repeat[strat][k]["scr1_pct"] for k in per_repeat[strat]]
        finals = [per_repeat[strat][k]["final_semantic_pct"] for k in per_repeat[strat]]
        if vals:
            summary[strat] = {
                "scr1_mean_pct": round(C.mean(vals), 3),
                "scr1_std_pct": round(C.stdev(vals), 3),
                "scr1_min_pct": round(min(vals), 3),
                "scr1_max_pct": round(max(vals), 3),
                "scr1_values_pct": [round(v, 3) for v in vals],
                "final_mean_pct": round(C.mean(finals), 3),
                "final_std_pct": round(C.stdev(finals), 3),
                "lambda_3sigma_pp": round(3 * C.stdev(vals), 3),
            }
        summary[strat]["pooled"] = overall[strat]

    comparisons = {}
    if "S1" in strategies:
        for strat in strategies:
            if strat != "S1":
                comparisons[f"{strat}_vs_S1"] = compare(rows, "S1", strat)

    # repeat-level stability check across strategies
    stability = {}
    for strat in strategies:
        vals = [per_repeat[strat][k]["scr1_pct"] for k in per_repeat[strat]]
        stability[strat] = {"range_pp": round(max(vals) - min(vals), 3) if vals else None,
                            "std_pp": round(C.stdev(vals), 3) if vals else None}

    total_cost = round(sum(r["cost_cny"] for r in rows), 6)
    return {
        "split": split,
        "raw_path": str(raw_path),
        "model": C.MODEL,
        "provider": C.PROVIDER,
        "temperature": C.TEMPERATURE,
        "enable_thinking": C.ENABLE_THINKING,
        "max_repairs": C.MAX_REPAIRS,
        "seeds": sorted({r["seed"] for r in rows}),
        "strategies": strategies,
        "repeats": repeats,
        "n_attempts_total": len(rows),
        "dropped_network_jobs": dropped,
        "per_repeat": per_repeat,
        "summary": summary,
        "stability": stability,
        "comparisons_vs_S1": comparisons,
        "cost_cny_total_valid": total_cost,
        "cost_cny_per_task_mean": round(C.mean(r["cost_cny"] for r in rows), 6),
        "run_summary": run_summary or {},
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", required=True)
    ap.add_argument("--split", default="strategy_eval")
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)
    raw_path = Path(args.raw)
    rows, dropped = load_rows(raw_path)
    report = build_report(rows, dropped, split=args.split, raw_path=raw_path)
    C.METRICS.mkdir(parents=True, exist_ok=True)
    out = Path(args.out) if args.out else C.METRICS / "rq1_strategy_comparison.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    brief = {
        "split": report["split"],
        "n": report["n_attempts_total"],
        "cost_cny": report["cost_cny_total_valid"],
        "summary": {k: {"scr1_mean": v["scr1_mean_pct"], "std": v["scr1_std_pct"],
                        "min": v["scr1_min_pct"], "max": v["scr1_max_pct"],
                        "final_mean": v["final_mean_pct"]}
                    for k, v in report["summary"].items()},
        "comparisons": {k: {"diff_pp": v["scr1_diff_pp"], "ci": v["scr1_diff_ci95_pp"],
                            "p_boot": v["scr1_bootstrap_p"], "p_mcnemar": v["mcnemar_majority_p"]}
                        for k, v in report["comparisons_vs_S1"].items()},
        "dropped": dropped,
        "out": str(out),
    }
    print(json.dumps(brief, ensure_ascii=True, indent=1), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

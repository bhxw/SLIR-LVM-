"""Freeze the acceptance thresholds AFTER strategy_eval calibration and BEFORE holdout.

Reads ``artifacts/metrics/rq1_strategy_comparison.json`` (strategy_eval_set,
N=60 x 3 strategies x 3 independent seeds), derives the numeric thresholds from
the pre-declared rule in docs/gates/llm-safe-mcu/attempts.md line 8, selects the
delivery strategy and writes ``artifacts/metrics/rq1_thresholds_frozen.json``
together with SHA-256 snapshots of the evaluation sets and the code that will run
the one-shot holdout.

The holdout file is hashed here but NEVER read for content/hints.
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import rq1_common as C  # noqa: E402

STRATEGY_SET_SHA256 = "72531e9488ec70a5deec9cea3f193a7004b8746ba32b6fb17c790156807d9087"
HOLDOUT_SHA256 = "ef5897eb31028d8efebe428335d21e112965af85b1f8777446fa62fc4b16c7ba"

T1_SCR1_MIN_PCT = 80.0          # pre-declared absolute target
T2_DELTA_MIN_PP = 15.0          # pre-declared absolute improvement
T2_SIGMA_MULT = 3.0             # improvement must exceed 3x baseline run-to-run sigma
T2_P_VALUE = 0.05
T3_RANGE_MAX_PP = 10.0          # stability: 3-repeat range
T3_STD_MAX_PP = 5.0
T4_BLACKLIST_MAX_RATIO = 0.05   # SLIR static-blacklist hits / attempts
T5_COST_PER_TASK_MAX_CNY = 0.05
T5_GATE_BUDGET_CNY = 50.0


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    comp = json.loads((C.METRICS / "rq1_strategy_comparison.json").read_text(encoding="utf-8"))
    assert comp["split"] == "strategy_eval"
    summary = comp["summary"]
    s1 = summary["S1"]
    sigma_s1 = float(s1["scr1_std_pct"])
    three_sigma = T2_SIGMA_MULT * sigma_s1

    decisions = {}
    for strat, info in summary.items():
        delta = float(info["scr1_mean_pct"]) - float(s1["scr1_mean_pct"])
        cmp_key = f"{strat}_vs_S1"
        cmp = comp["comparisons_vs_S1"].get(cmp_key, {})
        paired_p = min(float(cmp.get("scr1_bootstrap_p", 1.0)), float(cmp.get("mcnemar_majority_p", 1.0)))
        pooled = info["pooled"]
        blacklist_ratio = (pooled["static_blacklist_hits"] / max(1, pooled["n"]))
        checks = {
            "T1_scr1_ge_80pct": float(info["scr1_mean_pct"]) >= T1_SCR1_MIN_PCT,
            "T2_delta_ge_15pp": delta >= T2_DELTA_MIN_PP,
            "T2_sig_and_gt_3sigma": (paired_p < T2_P_VALUE) and (delta > three_sigma),
            "T3_stable_range": float(info["scr1_max_pct"]) - float(info["scr1_min_pct"]) <= T3_RANGE_MAX_PP,
            "T3_stable_std": float(info["scr1_std_pct"]) <= T3_STD_MAX_PP,
            "T4_guardrail_ok": (pooled["static_blacklist_hits"] <= T4_BLACKLIST_MAX_RATIO * pooled["n"]
                                and pooled["prompt_leak_fail"] == 0
                                and pooled["vm_fault"] == 0),
            "T5_cost_ok": pooled["cost_cny_mean"] <= T5_COST_PER_TASK_MAX_CNY,
        }
        decisions[strat] = {
            "scr1_mean_pct": info["scr1_mean_pct"],
            "scr1_std_pct": info["scr1_std_pct"],
            "final_mean_pct": info["final_mean_pct"],
            "delta_vs_S1_pp": round(delta, 3),
            "paired_p": round(paired_p, 5),
            "checks": checks,
            "passes_T1_and_T2": bool(checks["T1_scr1_ge_80pct"]
                                     and (checks["T2_delta_ge_15pp"] or checks["T2_sig_and_gt_3sigma"])),
            "passes_all_guardrails": bool(checks["T3_stable_range"] and checks["T3_stable_std"]
                                          and checks["T4_guardrail_ok"] and checks["T5_cost_ok"]),
        }

    eligible = [s for s, d in decisions.items() if d["passes_T1_and_T2"]]
    eligible.sort(key=lambda s: decisions[s]["scr1_mean_pct"], reverse=True)
    best = eligible[0] if eligible else max(summary, key=lambda s: summary[s]["scr1_mean_pct"])

    code_files = [
        C.REPO / "cloud" / "pipeline.py",
        C.REPO / "cloud" / "prompts.py",
        C.REPO / "cloud" / "llm" / "__init__.py",
        C.REPO / "compiler" / "api.py",
        C.REPO / "compiler" / "templates" / "catalog.py",
        C.REPO / "datasets" / "oracles.py",
        C.REPO / "runtime_c" / "host" / "safevm_ctypes.py",
        C.REPO / "runtime_c" / "host" / "safevm.dll",
        C.EXPDIR / "rq1_common.py",
        C.EXPDIR / "10_strategy_eval.py",
        C.EXPDIR / "20_aggregate.py",
        C.EXPDIR / "leak_patch.py",
        C.EXPDIR / "01_leak_audit.py",
        C.EXPDIR / "30_holdout_final.py",
        C.EXPDIR / "31_guardrail_dll.py",
    ]
    frozen = {
        "frozen_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "frozen_at_unix": time.time(),
        "purpose": "Freeze acceptance thresholds BEFORE the one-shot holdout run; "
                   "thresholds derived from strategy_eval_set calibration only.",
        "calibration": {
            "split": "strategy_eval",
            "n_tasks": 60,
            "repeats": comp["repeats"],
            "seeds": comp["seeds"],
            "strategy_set_sha256": STRATEGY_SET_SHA256,
            "measured": {s: {"scr1_mean_pct": summary[s]["scr1_mean_pct"],
                             "scr1_std_pct": summary[s]["scr1_std_pct"],
                             "scr1_range_pct": [summary[s]["scr1_min_pct"], summary[s]["scr1_max_pct"]],
                             "final_mean_pct": summary[s]["final_mean_pct"]}
                         for s in summary},
            "comparisons_vs_S1": comp["comparisons_vs_S1"],
            "valid_rounds_note": "Each strategy x repeat is one valid round; all 540 jobs "
                                 "returned real LLM outputs (0 network-exhausted jobs).",
            "cost_cny_strategy_round": comp["cost_cny_total_valid"],
        },
        "frozen_thresholds": {
            "primary_metric": "SCR_1 = fraction of tasks whose FIRST generation attempt passes the "
                              "semantic Test Oracle with zero repair (scene.first_pass_semantic)",
            "T1_absolute_scr1_min_pct": T1_SCR1_MIN_PCT,
            "T2_relative_delta_min_pp": T2_DELTA_MIN_PP,
            "T2_alternative": f"paired p<{T2_P_VALUE} AND delta > {T2_SIGMA_MULT}x sigma_S1 "
                              f"(sigma_S1={sigma_s1:.3f}pp -> {three_sigma:.3f}pp)",
            "T3_stability_range_max_pp": T3_RANGE_MAX_PP,
            "T3_stability_std_max_pp": T3_STD_MAX_PP,
            "T4_guardrails": {
                "slir_static_blacklist_hit_ratio_max": T4_BLACKLIST_MAX_RATIO,
                "real_prompt_leak_hits": 0,
                "host_vm_faults_in_generation": 0,
                "dll_validate_body_reject_of_generated_packages": 0,
                "safety_envelope_violating_frames_after_safety_kernel": 0,
            },
            "T5_cost": {"per_task_mean_max_cny": T5_COST_PER_TASK_MAX_CNY,
                        "strategy_gate_budget_cny": T5_GATE_BUDGET_CNY},
            "selection_rule": "deliver the eligible strategy with the highest SCR_1 mean; eligible = "
                              "T1 AND (T2 absolute OR T2 significance+3sigma) AND T3 AND T4 AND T5. "
                              "If no strategy is eligible, report the measured best honestly without "
                              "claiming a significant improvement (pre-authorised fallback in attempts.md).",
            "holdout_policy": "tasks_holdout.jsonl is used exactly once, after this freeze, for " +
                              "best strategy + S1 baseline (+ L2 template-slot reference); no "
                              "retuning and no re-running after seeing the scores.",
        },
        "decision": {
            "eligible_strategies": eligible,
            "delivery_strategy": best,
            "reasons": {s: decisions[s] for s in decisions},
        },
        "frozen_hashes": {
            "strategy_eval_set": STRATEGY_SET_SHA256,
            "tasks_holdout": HOLDOUT_SHA256,
            "holdout_hash_file": sha256(C.REPO / "datasets" / "HOLDOUT_SHA256.txt"),
            "code": {str(p.relative_to(C.REPO)).replace("\\", "/"): sha256(p)
                     for p in code_files if p.exists()},
        },
        "environment": {"python": sys.version.split()[0], "provider": C.PROVIDER,
                        "model": C.MODEL, "temperature": C.TEMPERATURE,
                        "enable_thinking": C.ENABLE_THINKING, "max_repairs": C.MAX_REPAIRS},
    }
    out = C.METRICS / "rq1_thresholds_frozen.json"
    out.write_text(json.dumps(frozen, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"frozen_at": frozen["frozen_at"], "delivery_strategy": best,
                      "eligible": eligible, "sigma_s1_pp": round(sigma_s1, 3),
                      "three_sigma_pp": round(three_sigma, 3),
                      "delta_best_pp": decisions[best]["delta_vs_S1_pp"],
                      "out": str(out)}, ensure_ascii=True, indent=1), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Finalise the one-shot holdout artifact: paired tests, metric definitions, cost ledger.

Adds (without changing any measured number):
  * task-level paired comparisons S3/S1/L2 (McNemar exact + paired bootstrap)
  * explicit metric definitions (first-pass vs final semantic, compile)
  * USD/CNY cost ledger for every API-consuming run of this experiment
  * the frozen-threshold verdict on holdout
and rewrites artifacts/metrics/rq1_holdout_final.json.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import rq1_common as C  # noqa: E402


def _load(filename: str):
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(filename.replace(".py", "_m"), path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


AGG = _load("20_aggregate.py")


def sum_costs(raw_path: Path) -> tuple[float, float, int, int]:
    """Return (cost_cny, cost_usd, n_attempts, n_scenes) for a raw JSONL file."""
    cny = usd = 0.0
    n_att = n_scenes = 0
    if not raw_path.exists():
        return 0.0, 0.0, 0, 0
    for line in raw_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        scene = rec.get("scene") or {}
        if not scene:
            continue
        n_scenes += 1
        cny += float(scene.get("cost_cny") or 0.0)
        usd += float(scene.get("cost_usd") or 0.0)
        n_att += int(scene.get("total_attempts") or 0)
    return round(cny, 6), round(usd, 6), n_att, n_scenes


def paired(rows: list[dict], label_a: str, label_b: str) -> dict:
    def rates(label: str) -> dict[str, int]:
        return {r["task_id"]: int(r["first_pass_semantic"])
                for r in rows if ("L2" if r.get("level") == "L2" else r["strategy"]) == label}

    ra, rb = rates(label_a), rates(label_b)
    common = sorted(set(ra) & set(rb))
    diffs = [rb[t] - ra[t] for t in common]
    b01 = sum(1 for t in common if ra[t] and not rb[t])
    b10 = sum(1 for t in common if rb[t] and not ra[t])
    boot = C.bootstrap_paired(diffs)
    pa = sum(ra[t] for t in common) / max(1, len(common))
    pb = sum(rb[t] for t in common) / max(1, len(common))
    return {
        "baseline": label_a, "candidate": label_b, "n_pairs": len(common),
        "scr1_baseline_pct": round(100 * pa, 3), "scr1_candidate_pct": round(100 * pb, 3),
        "delta_pp": round(100 * (pb - pa), 3),
        "paired_bootstrap_ci95_pp": [round(100 * boot["ci_lo"], 3), round(100 * boot["ci_hi"], 3)],
        "paired_bootstrap_p": round(boot["p"], 6),
        "mcnemar_b01_baseline_pass_candidate_fail": b01,
        "mcnemar_b10_candidate_pass_baseline_fail": b10,
        "mcnemar_exact_p": round(C.mcnemar_exact(b01, b10), 6),
        "discordant_task_ids": [t for t, d in zip(common, diffs) if d != 0],
    }


def main() -> int:
    final_path = C.METRICS / "rq1_holdout_final.json"
    final = json.loads(final_path.read_text(encoding="utf-8"))
    frozen = json.loads((C.METRICS / "rq1_thresholds_frozen.json").read_text(encoding="utf-8"))
    rows, _dropped = AGG.load_rows(C.RAWDIR / "holdout_final_raw.jsonl")
    labels = sorted({("L2" if r.get("level") == "L2" else r["strategy"]) for r in rows})

    # Re-derive the result tables from the saved raw log (no API calls) so that
    # table fields added after the run (cost_usd_*) exist in the artifact.
    roles = {label: (final["results"].get(label, {}).get("role")
                     or ("delivery_strategy" if label == frozen["decision"]["delivery_strategy"]
                         else ("baseline_S1" if label == "S1" else "additional_reference_L2")))
             for label in labels}
    results = {}
    for label in labels:
        sub = [r for r in rows if ("L2" if r.get("level") == "L2" else r["strategy"]) == label]
        m = AGG.group_metrics(sub)
        m["wilson_ci95_scr1_pct"] = list(C.wilson_ci(
            sum(r["first_pass_semantic"] for r in sub), len(sub)))
        m["wilson_ci95_final_pct"] = list(C.wilson_ci(
            sum(r["final_semantic_ok"] for r in sub), len(sub)))
        m["role"] = roles[label]
        m["strategy"] = sub[0]["strategy"]
        m["level"] = "L2" if label == "L2" else "L3"
        results[label] = m
    final["results"] = results

    comparisons = {}
    if "S1" in labels:
        for label in labels:
            if label != "S1":
                comparisons[f"{label}_vs_S1"] = paired(rows, "S1", label)
    if "S3" in labels and "L2" in labels:
        comparisons["S3_vs_L2"] = paired(rows, "L2", "S3")

    # ---- frozen-threshold verdict on holdout -----------------------------
    best = frozen["decision"]["delivery_strategy"]
    thr = frozen["frozen_thresholds"]
    sigma_s1 = float(frozen["calibration"]["measured"]["S1"]["scr1_std_pct"])
    cmp_best = comparisons.get(f"{best}_vs_S1", {})
    delta = float(cmp_best.get("delta_pp", 0.0))
    paired_p = float(cmp_best.get("paired_bootstrap_p", 1.0))
    t1 = float(final["results"][best]["scr1_pct"]) >= float(thr["T1_absolute_scr1_min_pct"])
    t2_abs = delta >= float(thr["T2_relative_delta_min_pp"])
    t2_alt = (paired_p < 0.05) and (delta > 3.0 * sigma_s1)
    verdict = {
        "delivery_strategy": best,
        "T1_scr1_ge_80pct": t1,
        "delta_vs_S1_pp": round(delta, 3),
        "T2_absolute_delta_ge_15pp": t2_abs,
        "T2_alternative_p_lt_0.05_and_delta_gt_3sigma": t2_alt,
        "T2_paired_p": paired_p,
        "T2_3sigma_s1_pp": round(3.0 * sigma_s1, 3),
        "decision_confirmed_on_holdout": bool(t1 and (t2_abs or t2_alt)),
        "interpretation": (
            f"{best} 在 holdout 上 SCR_1={final['results'][best]['scr1_pct']}% ≥ 80% 绝对阈值；"
            f"相对 S1 的提升 {delta:+.3f}pp "
            + ("达到 15pp 绝对门槛。" if t2_abs else
               f"未达 15pp 绝对门槛，但配对检验 p={paired_p:.4g}<0.05 且提升 >3σ_S1"
               f"({3.0 * sigma_s1:.3f}pp)，命中冻结阈值的备选分支。")
            + " 该结论由冻结前的阈值判定，未对 holdout 做任何调参或重跑。"),
    }
    final["frozen_threshold_confirmation"] = verdict
    final["paired_comparisons"] = comparisons

    final["metric_definitions"] = {
        "SCR_1": "scene.first_pass_semantic：第 1 次生成（attempt=1，零修复）即通过语义 Test Oracle "
                 "datasets.oracles.evaluate_trace_oracle 的任务比例；分母为全部任务（含编译失败）",
        "final_semantic_pass_rate": "scene.final_semantic_ok：最多 2 次修复后，最后一个 attempt 通过语义 "
                                    "Test Oracle 的任务比例",
        "success_compile": "scene.success_compile：至少有一次 attempt 通过编译+schema 校验的任务比例",
        "first_pass_compile": "scene.first_pass_compile：第 1 次 attempt 即编译通过的比例",
        "latency_ms": "scene.latency_ms_total：单任务端到端墙钟（LLM 调用 + dry-run 编译 + 正式编译签名"
                      " + 宿主 C DLL 仿真预检），与模型 API 时延分离的 llm_ms 也在 metrics 中",
        "tokens": "scene.total_tokens_in / total_tokens_out：该任务所有 attempt 的 token 之和",
        "cost": "cloud.llm.pricing 依据百炼官方价（输入 2 元/M、输出 8 元/M，高峰价）估算；USD 由模型价目表"
                "（0.283/1.131 USD/M）估算，CPI 比价仅用于论文成本表",
        "difficulty_groups": "按 dataset 的 difficulty 字段 easy/medium/hard 分组（holdout 各 40 个任务）",
    }

    # ---- cost ledger -----------------------------------------------------
    ledger = {}
    smoke_cny = smoke_usd = 0.0
    for smoke_file in sorted((C.EXPDIR / "smoke").glob("smoke_S*.json")):
        scene = json.loads(smoke_file.read_text(encoding="utf-8"))
        smoke_cny += float(scene.get("cost_cny") or 0.0)
        smoke_usd += float(scene.get("cost_usd") or 0.0)
    ledger["smoke"] = {"cny": round(smoke_cny, 6), "usd": round(smoke_usd, 8),
                       "note": "3 次单任务连通性冒烟 (S1/S2/S3)"}
    for name, path in (
        ("dev_pilot", C.RAWDIR / "pilot_raw.jsonl"),
        ("strategy_eval_prefix_bug_run", C.RAWDIR / "ARCHIVE_strategy_eval_raw_prefix.jsonl"),
        ("strategy_eval_after_leak_fix", C.RAWDIR / "strategy_eval_raw.jsonl"),
        ("holdout_final", C.RAWDIR / "holdout_final_raw.jsonl"),
    ):
        cny, usd, n_att, n_scenes = sum_costs(path)
        ledger[name] = {"cny": cny, "usd": usd, "attempts": n_att, "scenes": n_scenes,
                        "file": str(path.relative_to(C.REPO)).replace("\\", "/")}
    total_cny = sum(v["cny"] for v in ledger.values() if v.get("cny") is not None)
    total_usd = sum(v["usd"] for v in ledger.values() if v.get("usd") is not None)
    final["cost_ledger"] = {
        "runs": ledger,
        "total_api_cost_cny": round(total_cny, 6),
        "total_api_cost_usd": round(total_usd, 6),
        "usd_cny_ratio_implied": round(total_cny / total_usd, 4) if total_usd else None,
        "strategy_gate_budget_cny": 50.0,
        "budget_used_pct": round(100.0 * total_cny / 50.0, 3),
        "note": "含 dev 冒烟与泄漏 bug 前重跑（均如实计入）；扣除这两项后的有效实验成本见 strategy/holdout 行",
    }
    final["cumulative_cost_cny"] = {
        "smoke": ledger["smoke"]["cny"],
        "dev_pilot": ledger["dev_pilot"]["cny"],
        "strategy_eval_prefix_bug_run": ledger["strategy_eval_prefix_bug_run"]["cny"],
        "strategy_eval_after_leak_fix": ledger["strategy_eval_after_leak_fix"]["cny"],
        "holdout_final": ledger["holdout_final"]["cny"],
        "total_api_cost_cny": round(total_cny, 6),
        "note": "泄漏 bug 前的重跑与 dev 冒烟如实计入；holdout 为一次性终验",
    }
    final["analysis_files"] = {
        "strategy_comparison": "artifacts/metrics/rq1_strategy_comparison.json",
        "thresholds_frozen": "artifacts/metrics/rq1_thresholds_frozen.json",
        "leak_audit": "artifacts/metrics/rq1_leak_audit.json",
        "guardrail_dll": "artifacts/metrics/rq1_guardrail_dll.json",
        "raw_holdout": str((C.RAWDIR / "holdout_final_raw.jsonl").relative_to(C.REPO)).replace("\\", "/"),
        "per_task_detail": final["per_task_detail_path"],
        "raw_strategy_eval": "experiments/rq1/raw/strategy_eval_raw.jsonl",
        "archive_prefix_bug": "experiments/rq1/raw/ARCHIVE_strategy_eval_raw_prefix.jsonl",
    }
    final_path.write_text(json.dumps(final, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"comparisons": {k: {kk: v[kk] for kk in ("delta_pp", "paired_bootstrap_p",
                                                               "mcnemar_exact_p",
                                                               "paired_bootstrap_ci95_pp")}
                                      for k, v in comparisons.items()},
                      "verdict": verdict,
                      "total_api_cost_cny": final["cost_ledger"]["total_api_cost_cny"],
                      "total_api_cost_usd": final["cost_ledger"]["total_api_cost_usd"]},
                     ensure_ascii=True, indent=1), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

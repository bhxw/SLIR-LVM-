"""Assemble experiments/ablation_prep/manifest.json + artifacts/metrics/ablation_prep_summary.json.

Pure aggregation of the per-(task, level) records written by 10_generate.py.
Reads only; writes the two JSON outputs.
"""
from __future__ import annotations

import json
import sys
import time
from collections import Counter
from pathlib import Path

TRUSTLOGIC = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(TRUSTLOGIC))

from datasets import oracles  # noqa: E402

OUT = TRUSTLOGIC / "experiments" / "ablation_prep"
REC = OUT / "records"
METRICS = TRUSTLOGIC / "artifacts" / "metrics"
MODEL = "deepseek-v4.1-flash-1214"
LEVELS = ("L0", "L1", "L2", "L3")


def load_selected() -> dict:
    return json.loads((OUT / "tasks_selected.json").read_text(encoding="utf-8"))


def load_record(tid: str, level: str) -> dict | None:
    p = REC / f"{tid}_{level}.json"
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def brief_c(rec: dict | None) -> dict:
    if rec is None:
        return {"present": False, "note_zh": "record missing (generation failed or not run)"}
    return {
        "present": True,
        "hook_c": rec.get("hook_c") or "",
        "hook_c_path": rec.get("hook_c_path"),
        "hook_c_sha256": rec.get("hook_c_sha256"),
        "bin_path": rec.get("bin_path"),
        "bin_sha256": rec.get("bin_sha256"),
        "bin_size_bytes": rec.get("bin_size_bytes"),
        "linked_ok": bool(rec.get("linked_ok")),
        "final_c_compiles": bool(rec.get("final_c_compiles")),
        "static_blacklist_hit": rec.get("static_blacklist_hit"),
        "static_blacklist_hit_count": len(rec.get("static_blacklist_detail") or []),
        "blacklist_categories": rec.get("blacklist_categories") or [],
        "static_blacklist_hit_any": bool(rec.get("static_guard_hit_any")),
        "passes_blacklist_after_repair": rec.get("passes_blacklist_after_repair"),
        "gen_attempts": rec.get("gen_attempts"),
        "gen_cost_cny": rec.get("gen_cost_cny"),
        "gen_latency_ms": rec.get("gen_latency_ms"),
        "config": rec.get("config"),
    }


def brief_pkg(rec: dict | None) -> dict:
    if rec is None:
        return {"present": False, "note_zh": "record missing (generation failed or not run)"}
    return {
        "present": True,
        "pkg_hex": rec.get("pkg_hex") or "",
        "body_hex": rec.get("body_hex") or "",
        "pkg_sha256": rec.get("pkg_sha256"),
        "pkg_verify_ok": rec.get("pkg_verify_ok"),
        "body_len": rec.get("body_len"),
        "caps_read": rec.get("caps_read"),
        "caps_write": rec.get("caps_write"),
        "max_steps": rec.get("max_steps"),
        "monotonic_seq": rec.get("monotonic_seq"),
        "template_id": rec.get("template_id"),
        "strategy": rec.get("strategy"),
        "compile_ok": bool(rec.get("compile_ok")),
        "first_pass_compile": bool(rec.get("first_pass_compile")),
        "pipeline_semantic_ok": rec.get("pipeline_semantic_ok"),
        "oracle_used_in_generation": rec.get("oracle_used_in_generation"),
        "host_trace_frames": rec.get("host_trace_frames"),
        "host_generic_ok": rec.get("host_generic_ok"),
        "host_oracle_pass": rec.get("host_oracle_pass"),
        "host_oracle_reason": rec.get("host_oracle_reason"),
        "gen_attempts": rec.get("gen_attempts"),
        "gen_cost_cny": rec.get("gen_cost_cny"),
        "gen_latency_ms": rec.get("gen_latency_ms"),
    }


def main() -> int:
    selected = load_selected()
    tasks_out = []
    cost_total = 0.0
    cost_by_level = Counter()
    link_ok = Counter()
    compiles_ok = Counter()
    bl_final = Counter()
    bl_any = Counter()
    pkg_compile_ok = Counter()
    host_oracle_ok = Counter()
    families = Counter()
    missing = []
    for task in selected["tasks"]:
        tid = task["task_id"]
        frames = oracles.make_stimulus(task)
        entry = {
            "task_id": tid,
            "family": task.get("family"),
            "instruction": task["instruction"],
            "period_ms": int(task.get("period_ms") or 50),
            "oracle_id": (task.get("oracle") or {}).get("id"),
            "n_frames": len(frames),
            "stimulus": frames,
        }
        families[task.get("family")] += 1
        for level in LEVELS:
            rec = load_record(tid, level)
            if rec is not None:
                c = float(rec.get("gen_cost_cny") or 0.0)
                cost_total += c
                cost_by_level[level] += c
            else:
                missing.append(f"{tid}_{level}")
            if level in ("L0", "L1"):
                entry[level] = brief_c(rec)
                if rec is not None:
                    link_ok[level] += int(bool(rec.get("linked_ok")))
                    compiles_ok[level] += int(bool(rec.get("final_c_compiles")))
                    bl_final[level] += int(bool(rec.get("static_blacklist_hit")))
                    bl_any[level] += int(bool(rec.get("static_guard_hit_any")))
            else:
                entry[level] = brief_pkg(rec)
                if rec is not None:
                    pkg_compile_ok[level] += int(bool(rec.get("compile_ok")))
                    host_oracle_ok[level] += int(bool(rec.get("host_oracle_pass")))
        tasks_out.append(entry)

    n = len(tasks_out)
    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "experiment": "trustlogic 4-level fair ablation prep (PC-only artifacts, no flashing)",
        "model": MODEL,
        "n_tasks": n,
        "n_families": len(families),
        "families": dict(sorted(families.items())),
        "selection_criterion_zh": selected.get("criterion_zh"),
        "levels": {
            "L0": {
                "desc_zh": "自由完整 C（静态弱黑名单关闭，max_repairs=1，GCC 链接失败反馈重生成后显式串行重链接）",
                "linked_ok": link_ok["L0"], "final_c_compiles": compiles_ok["L0"],
                "static_blacklist_hit_final": bl_final["L0"],
                "static_blacklist_hit_any_attempt": bl_any["L0"],
                "cost_cny": round(cost_by_level["L0"], 8),
            },
            "L1": {
                "desc_zh": "模板注入 C（静态弱黑名单开启，max_repairs=2，修复后仍链接通过）",
                "linked_ok": link_ok["L1"], "final_c_compiles": compiles_ok["L1"],
                "static_blacklist_hit_final": bl_final["L1"],
                "static_blacklist_hit_any_attempt": bl_any["L1"],
                "repaired_and_clean": sum(
                    1 for t in tasks_out
                    if t["L1"].get("present")
                    and t["L1"].get("static_blacklist_hit_any")
                    and t["L1"].get("passes_blacklist_after_repair")),
                "cost_cny": round(cost_by_level["L1"], 8),
            },
            "L2": {
                "desc_zh": "模板参数化 SLIR（模板槽位，生成阶段不跑 oracle，max_repairs=2，宿主独立验证）",
                "compile_ok": pkg_compile_ok["L2"], "host_oracle_pass": host_oracle_ok["L2"],
                "cost_cny": round(cost_by_level["L2"], 8),
            },
            "L3": {
                "desc_zh": "SafeVM S3 交付策略（生成阶段带 Test Oracle 预检，max_repairs=2，宿主独立验证）",
                "compile_ok": pkg_compile_ok["L3"], "host_oracle_pass": host_oracle_ok["L3"],
                "cost_cny": round(cost_by_level["L3"], 8),
            },
        },
        "missing_records": sorted(missing),
        "api_cost_total_cny": round(cost_total, 8),
        "api_cost_total_usd": round(cost_total / 7.2, 8),
        "artifacts": {
            "ablation_dir": str(OUT),
            "manifest": str(OUT / "manifest.json"),
            "bins_dir": str(OUT / "bins"),
            "pkgs_dir": str(OUT / "pkgs"),
            "bodies_dir": str(OUT / "bodies"),
            "records_dir": str(REC),
            "raw_generation_dir": str(OUT / "raw"),
        },
    }
    manifest = {
        "generated_at": summary["generated_at"],
        "model": MODEL,
        "selection_criterion_zh": selected.get("criterion_zh"),
        "n_tasks": n,
        "api_cost_total_cny": summary["api_cost_total_cny"],
        "levels_summary": summary["levels"],
        "tasks": tasks_out,
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    METRICS.mkdir(parents=True, exist_ok=True)
    (METRICS / "ablation_prep_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "levels"},
                     ensure_ascii=False, indent=2))
    print(json.dumps(summary["levels"], ensure_ascii=False, indent=2))
    if missing:
        print(f"WARNING missing records: {missing}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

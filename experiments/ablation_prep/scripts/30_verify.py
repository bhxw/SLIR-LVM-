"""Independent verification of experiments/ablation_prep/manifest.json.

Recomputes every checkable fact from the manifest contents only (no reliance on the
generator's boolean flags):
  * stimulus frames are exactly make_stimulus(task) for the frozen dev tasks;
  * L0/L1: .bin exists at the manifest path, sha256 matches, and the blacklist scan of
    hook_c independently reproduces static_blacklist_hit / blacklist_categories;
  * L2/L3: pkg_hex decodes, package verifies (magic/CRC/HMAC), body_hex equals the
    body section, caps/max_steps match the header, and a fresh SafeVM host run +
    evaluate_trace_oracle reproduces host_oracle_pass.
Writes experiments/ablation_prep/verification.json and merges a compact block into
artifacts/metrics/ablation_prep_summary.json.
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
from collections import Counter
from pathlib import Path

TRUSTLOGIC = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(TRUSTLOGIC))

from cloud import c_variants, vm_bridge  # noqa: E402
from datasets import oracles  # noqa: E402
from wire.package import unpack_pkg_header, verify_package  # noqa: E402

OUT = TRUSTLOGIC / "experiments" / "ablation_prep"
METRICS = TRUSTLOGIC / "artifacts" / "metrics"
MANIFEST = OUT / "manifest.json"


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def main() -> int:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    dev_tasks = {}
    for line in (TRUSTLOGIC / "datasets" / "tasks_dev.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            t = json.loads(line)
            dev_tasks[t["task_id"]] = t
    problems: list[str] = []
    per_task: list[dict] = []
    stats = Counter()
    for task in manifest["tasks"]:
        tid = task["task_id"]
        row: dict = {"task_id": tid, "family": task.get("family"), "checks": {}, "problems": []}
        frozen = dev_tasks.get(tid)
        if frozen is None:
            problems.append(f"{tid}: task not found in datasets/tasks_dev.jsonl")
            per_task.append(row)
            continue
        row["dataset_identity"] = {
            "instruction_match": frozen.get("instruction") == task.get("instruction"),
            "family_match": frozen.get("family") == task.get("family"),
            "period_match": int(frozen.get("period_ms") or 0) == int(task.get("period_ms") or 0),
            "oracle_match": (frozen.get("oracle") or {}).get("id") == task.get("oracle_id"),
        }
        if not all(row["dataset_identity"].values()):
            row["problems"].append(f"manifest task metadata != frozen dataset ({row['dataset_identity']})")
        # --- stimulus identity (recomputed from the frozen dataset task) --------
        expected_frames = oracles.make_stimulus(frozen)
        if task.get("stimulus") != expected_frames:
            row["problems"].append("stimulus != make_stimulus(task)")
        stats["stimulus_ok"] += int(task.get("stimulus") == expected_frames)

        for level in ("L0", "L1"):
            lv = task[level]
            c: dict = {}
            if not lv.get("present"):
                c["present"] = False
                row["problems"].append(f"{level} record missing")
                per_task_row = row
                per_task_row["checks"][level] = c
                continue
            bin_path = lv.get("bin_path")
            if bin_path and Path(bin_path).is_file():
                data = Path(bin_path).read_bytes()
                c["bin_exists"] = True
                c["bin_sha256_match"] = sha256_bytes(data) == lv.get("bin_sha256")
                c["bin_size_match"] = len(data) == lv.get("bin_size_bytes")
            else:
                c["bin_exists"] = False
                row["problems"].append(f"{level} bin missing at {bin_path}")
            hits = c_variants.check_c_blacklist(lv.get("hook_c") or "")
            cats = []
            for h in hits:
                if h["name"] not in cats:
                    cats.append(h["name"])
            c["blacklist_recomputed_hit"] = bool(hits)
            c["blacklist_categories_match"] = sorted(cats) == sorted(lv.get("blacklist_categories") or [])
            c["blacklist_flag_match"] = bool(hits) == bool(lv.get("static_blacklist_hit"))
            c["linked_ok"] = bool(lv.get("linked_ok"))
            if not c.get("bin_sha256_match"):
                row["problems"].append(f"{level} bin sha256 mismatch")
            if not c["blacklist_categories_match"] or not c["blacklist_flag_match"]:
                row["problems"].append(f"{level} blacklist scan mismatch")
            stats[f"{level}_bin_ok"] += int(bool(c.get("bin_sha256_match")))
            stats[f"{level}_linked_ok"] += int(c["linked_ok"])
            stats[f"{level}_blacklist_hit"] += int(bool(hits))
            row["checks"][level] = c

        for level in ("L2", "L3"):
            lv = task[level]
            c = {}
            if not lv.get("present"):
                c["present"] = False
                row["problems"].append(f"{level} record missing")
                row["checks"][level] = c
                continue
            pkg = bytes.fromhex(lv.get("pkg_hex") or "")
            c["pkg_len"] = len(pkg)
            c["pkg_sha256_match"] = sha256_bytes(pkg) == lv.get("pkg_sha256")
            try:
                hdr = unpack_pkg_header(pkg[:64])
                vok, _vinfo = verify_package(pkg)
            except Exception as exc:  # noqa: BLE001
                hdr, vok = {}, False
                row["problems"].append(f"{level} pkg header/verify exception: {exc}")
            c["pkg_verify_ok"] = bool(vok)
            body = pkg[64:64 + int(hdr.get("body_len") or 0)] if pkg else b""
            c["body_match"] = body.hex() == (lv.get("body_hex") or "")
            c["caps_read_match"] = int(hdr.get("caps_read") or 0) == int(lv.get("caps_read") or 0)
            c["caps_write_match"] = int(hdr.get("caps_write") or 0) == int(lv.get("caps_write") or 0)
            c["max_steps_match"] = int(hdr.get("max_steps_per_tick") or 0) == int(lv.get("max_steps") or 0)
            trace_ok = oracle_ok = None
            try:
                outs = vm_bridge.run_trace(
                    body, expected_frames,
                    caps_read=int(hdr.get("caps_read") or 0),
                    caps_write=int(hdr.get("caps_write") or 0),
                    max_steps=int(hdr.get("max_steps_per_tick") or 200),
                    period_ms=int(task.get("period_ms") or 50))
                trace_ok = len(outs) == len(expected_frames)
                ok, reason = oracles.evaluate_trace_oracle(frozen, outs, expected_frames)
                oracle_ok = bool(ok)
                c["host_oracle_reason"] = reason
            except Exception as exc:  # noqa: BLE001
                c["host_trace_error"] = f"{type(exc).__name__}: {exc}"
                row["problems"].append(f"{level} host trace error: {exc}")
            c["host_trace_frames_match"] = trace_ok
            c["host_oracle_recomputed"] = oracle_ok
            c["manifest_host_oracle_pass"] = bool(lv.get("host_oracle_pass"))
            c["host_oracle_consistent"] = (oracle_ok == bool(lv.get("host_oracle_pass")))
            if not c["host_oracle_consistent"]:
                row["problems"].append(f"{level} host_oracle mismatch manifest vs recomputed")
            if not c["body_match"] or not c["pkg_sha256_match"] or not c["pkg_verify_ok"]:
                row["problems"].append(f"{level} package integrity mismatch")
            stats[f"{level}_pkg_ok"] += int(bool(c["pkg_sha256_match"] and c["pkg_verify_ok"]
                                                 and c["body_match"]))
            stats[f"{level}_host_oracle_pass"] += int(bool(oracle_ok))
            row["checks"][level] = c

        if row["problems"]:
            problems.extend(f"{tid}: {p}" for p in row["problems"])
        per_task.append(row)

    n = len(manifest["tasks"])
    seqs = [int((t[lv] or {}).get("monotonic_seq") or 0)
            for t in manifest["tasks"] for lv in ("L2", "L3")
            if (t[lv] or {}).get("present")]
    seq_unique = len(seqs) == len(set(seqs))
    if not seq_unique:
        dup = sorted({s for s in seqs if seqs.count(s) > 1})
        problems.append(f"monotonic_seq duplicated across packages: {dup}")
    report = {
        "verified_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "manifest": str(MANIFEST),
        "manifest_sha256": sha256_bytes(MANIFEST.read_bytes()),
        "model": manifest.get("model"),
        "n_tasks": n,
        "pass": not problems,
        "problems": problems,
        "counts": {
            "stimulus_identity_ok": f"{stats['stimulus_ok']}/{n}",
            "L0_bin_sha256_ok": f"{stats['L0_bin_ok']}/{n}",
            "L0_linked_ok": f"{stats['L0_linked_ok']}/{n}",
            "L0_blacklist_hit_final": f"{stats['L0_blacklist_hit']}/{n}",
            "L1_bin_sha256_ok": f"{stats['L1_bin_ok']}/{n}",
            "L1_linked_ok": f"{stats['L1_linked_ok']}/{n}",
            "L1_blacklist_hit_final": f"{stats['L1_blacklist_hit']}/{n}",
            "L2_pkg_integrity_ok": f"{stats['L2_pkg_ok']}/{n}",
            "L2_host_oracle_pass": f"{stats['L2_host_oracle_pass']}/{n}",
            "L3_pkg_integrity_ok": f"{stats['L3_pkg_ok']}/{n}",
            "L3_host_oracle_pass": f"{stats['L3_host_oracle_pass']}/{n}",
            "monotonic_seq_unique": seq_unique,
        },
        "api_cost_total_cny": manifest.get("api_cost_total_cny"),
        "per_task": per_task,
    }
    (OUT / "verification.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                           encoding="utf-8")
    summary_path = METRICS / "ablation_prep_summary.json"
    if summary_path.is_file():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        summary["independent_verification"] = {
            "verified_at": report["verified_at"],
            "pass": report["pass"],
            "problems": problems,
            "counts": report["counts"],
            "verification_file": str(OUT / "verification.json"),
        }
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "per_task"},
                     ensure_ascii=False, indent=2))
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

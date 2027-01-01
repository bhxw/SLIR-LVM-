"""Cross-check: does the *current* host C DLL reproduce every recorded semantic verdict?

During this experiment another agent rebuilt ``runtime_c/host/safevm.dll``
(same byte size, same sources) and regenerated ``runtime_c/include/safevm_abi.h``.
The strategy round and the holdout ran against the pre-rebuild DLL; this script
replays both raw logs against the current DLL and compares every judgeable
verdict:

  * final package: run_trace(oracle stimulus) + evaluate_trace_oracle vs
    ``scene.final_semantic_ok``;
  * first attempt: recompile the stored ``attempts[0].slir_text`` and evaluate the
    same way vs ``scene.first_pass_semantic``.

Any mismatch would mean the DLL rebuild changed semantics; the counts are written
to artifacts/metrics/rq1_dll_crosscheck.json and linked from the holdout artifact.
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import rq1_common as C  # noqa: E402

from compiler.api import compile_slir  # noqa: E402
from datasets.oracles import evaluate_trace_oracle, make_stimulus  # noqa: E402
from runtime_c.host import safevm_ctypes as SVM  # noqa: E402
from wire.package import unpack_pkg_header, verify_package  # noqa: E402


def trace_and_judge(body: bytes, task: dict, *, caps_read: int, caps_write: int,
                    max_steps: int) -> dict:
    frames = make_stimulus(task)
    res = SVM.run_trace(body, frames, max_steps=max_steps, period_ms=int(task["period_ms"]),
                        apply_safety=True, validate=False,
                        caps_read=caps_read, caps_write=caps_write)
    if not res.get("valid") or res.get("vm_fault"):
        return {"valid": res.get("valid"), "vm_fault": res.get("vm_fault"),
                "semantic_ok": False, "reason": "vm_fault/invalid"}
    ok, reason = evaluate_trace_oracle(task, res["safe_outs"], frames)
    return {"valid": True, "vm_fault": 0, "semantic_ok": bool(ok), "reason": str(reason)[:160]}


def main() -> int:
    tasks = {split: {t["task_id"]: t for t in C.load_tasks(split)}
             for split in ("strategy_eval", "holdout")}
    report = {"dll": str(Path(SVM.__file__).parent / "safevm.dll"),
              "splits": {}}
    for split, raw_name in (("strategy_eval", "strategy_eval_raw.jsonl"),
                            ("holdout", "holdout_final_raw.jsonl")):
        raw_path = C.RAWDIR / raw_name
        records = [json.loads(l) for l in raw_path.read_text(encoding="utf-8").splitlines() if l.strip()]
        stats = {"scenes": 0, "final_judged": 0, "final_agree": 0,
                 "first_attempt_judged": 0, "first_agree": 0,
                 "final_mismatches": [], "first_mismatches": [], "dll_rejects": 0}
        for rec in records:
            scene = rec.get("scene") or {}
            if not scene:
                continue
            task = tasks[split][rec["task_id"]]
            stats["scenes"] += 1
            # ---- final package ----
            pkg_b64 = scene.get("package_b64")
            if pkg_b64:
                pkg = base64.b64decode(pkg_b64)
                hdr = unpack_pkg_header(pkg[:64])
                body = pkg[64:64 + int(hdr["body_len"])]
                ok_sig, _ = verify_package(pkg)
                if not ok_sig:
                    stats["dll_rejects"] += 1
                j = trace_and_judge(body, task, caps_read=int(hdr["caps_read"]),
                                    caps_write=int(hdr["caps_write"]),
                                    max_steps=int(hdr.get("max_steps_per_tick", 200) or 200))
                stats["final_judged"] += 1
                if j["semantic_ok"] == bool(scene.get("final_semantic_ok")):
                    stats["final_agree"] += 1
                else:
                    stats["final_mismatches"].append({"task_id": rec["task_id"],
                                                      "strategy": rec["strategy"],
                                                      "replay": j["semantic_ok"],
                                                      "recorded": scene.get("final_semantic_ok"),
                                                      "reason": j["reason"]})
            # ---- first attempt (recompiled from stored slir_text) ----
            attempts = scene.get("attempts") or []
            if attempts:
                slir = attempts[0].get("slir_text") or ""
                if slir.strip():
                    try:
                        compiled = compile_slir(slir, period_ms=int(task["period_ms"]),
                                                monotonic_seq=1)
                        hdr = compiled.header
                        j = trace_and_judge(compiled.body, task,
                                            caps_read=int(hdr["caps_read"]),
                                            caps_write=int(hdr["caps_write"]),
                                            max_steps=int(hdr.get("max_steps_per_tick", 200) or 200))
                        recorded = attempts[0].get("semantic_ok")
                        if recorded is not None:
                            stats["first_attempt_judged"] += 1
                            if j["semantic_ok"] == bool(recorded):
                                stats["first_agree"] += 1
                            else:
                                stats["first_mismatches"].append({
                                    "task_id": rec["task_id"], "strategy": rec["strategy"],
                                    "replay": j["semantic_ok"], "recorded": recorded,
                                    "reason": j["reason"]})
                    except Exception as exc:
                        stats.setdefault("recompile_errors", []).append(
                            {"task_id": rec["task_id"], "error": f"{type(exc).__name__}: {exc}"[:160]})
        stats["final_agreement_pct"] = (round(100.0 * stats["final_agree"] / stats["final_judged"], 3)
                                        if stats["final_judged"] else None)
        stats["first_attempt_agreement_pct"] = (
            round(100.0 * stats["first_agree"] / stats["first_attempt_judged"], 3)
            if stats["first_attempt_judged"] else None)
        report["splits"][split] = stats
        print(f"[{split}] scenes={stats['scenes']} final_judged={stats['final_judged']} "
              f"final_agree={stats['final_agree']} ({stats['final_agreement_pct']}%) "
              f"first_judged={stats['first_attempt_judged']} first_agree={stats['first_agree']} "
              f"({stats['first_attempt_agreement_pct']}%) "
              f"final_mismatch={len(stats['final_mismatches'])} "
              f"first_mismatch={len(stats['first_mismatches'])} "
              f"recompile_errors={len(stats.get('recompile_errors', []))}", flush=True)

    out = C.METRICS / "rq1_dll_crosscheck.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[done] {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

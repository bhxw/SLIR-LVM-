#!/usr/bin/env python3
"""Voice end-to-end pipeline across SNR levels on real STM32 hardware + RQ3 latency decomposition.

Chain: DashScope TTS (WAV) -> Gaussian noise at SNR clean/20/10/5 dB -> DashScope ASR
       -> cloud LLM (deepseek-v4.1-flash-1214, S3) -> compiler+Test Oracle precheck
       -> DeploymentManager on REAL STM32-A (upload -> activate -> trial -> confirm)
       -> fresh board telemetry active_seq/confirmed_seq verification.

Cost is small (8 cached TTS clips, 32 ASR calls, <=32 LLM calls).
"""
from __future__ import annotations
import json
import re
import statistics
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from compiler import constants as C
from compiler import api as capi
from datasets.oracles import task_to_prompt_view
from cloud.pipeline import generate_scene
from cloud.registry import VersionRegistry
from cloud.deploy import DeploymentManager, SerialBridgeTransport, BoardAwareSeqAllocator
from cloud.voice import synthesize_wav_fixtures, transcribe_wav, add_snr_noise_wav, measure_wav_snr_db
from tools.esp_bridge import BridgeClient


def norm_chars(s: str) -> str:
    # Keep CJK + digits + latin letters only (ignore punctuation / spaces for fair semantic CER)
    return "".join(ch for ch in s if ("\u4e00" <= ch <= "\u9fff") or ch.isalnum())


def levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            cur.append(min(cur[-1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = cur
    return prev[-1]


def cer(ref: str, hyp: str) -> float:
    r, h = norm_chars(ref), norm_chars(hyp)
    if not r:
        return 0.0 if not h else 1.0
    return levenshtein(r, h) / len(r)


def pct(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(round(p / 100.0 * (len(sorted_vals) - 1)))))
    return round(sorted_vals[idx], 3)


def main() -> int:
    tasks_all = [json.loads(line) for line in (ROOT / "datasets" / "tasks_dev.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    # Pick 8 tasks from distinct families with spoken length 25..110 chars
    seen_fam = set()
    chosen = []
    for t in tasks_all:
        fam = t.get("family") or t.get("oracle_id") or t.get("family_id")
        instr = t.get("instruction", "")
        if fam in seen_fam:
            continue
        if 20 <= len(instr) <= 115:
            seen_fam.add(fam)
            chosen.append(t)
        if len(chosen) >= 8:
            break
    assert len(chosen) == 8, f"Expected 8 diverse tasks, got {len(chosen)}"
    texts = [t["instruction"] for t in chosen]
    print("Selected 8 voice task instructions:", flush=True)
    for t in chosen:
        print(" -", t["task_id"], t.get("family"), t["instruction"][:70], flush=True)

    voice_dir = ROOT / "artifacts" / "voice_fixtures"
    synth = synthesize_wav_fixtures(texts, voice_dir, seed=20270101)
    assert synth.get("ok"), f"TTS synthesis failed: {synth}"
    manifest_items = {it["text"]: it for it in json.loads(Path(synth["manifest"]).read_text(encoding="utf-8"))["items"]}

    # Build clean + noisy variants at 20/10/5 dB and verify measured SNR
    variants = {}  # (task_idx, snr_label) -> wav_path
    snr_measured = {}
    for i, t in enumerate(chosen):
        clean_p = Path(manifest_items[t["instruction"]]["path"])
        variants[(i, "clean")] = str(clean_p)
        snr_measured[f"{i}_clean"] = None
        for label, snr in (("20dB", 20.0), ("10dB", 10.0), ("5dB", 5.0)):
            out_p = voice_dir / f"noise_{t['task_id']}_{label}.wav"
            add_snr_noise_wav(str(clean_p), str(out_p), snr_db=snr, seed=202700 + i)
            variants[(i, label)] = str(out_p)
            snr_measured[f"{i}_{label}"] = round(measure_wav_snr_db(str(clean_p), str(out_p)), 2)

    bc = BridgeClient(port="COM7")
    bc.connect()
    bc.request(C.ADDR_ESP32, C.BR_SET_APP_BAUD, struct.pack("<I", 115200),
               expected_types={C.MSG_ACK}, timeout_s=2.0)
    transport = SerialBridgeTransport(bc)

    reg_db = ROOT / "artifacts" / "tmp" / f"voice_reg_{int(time.time())}.db"
    reg = VersionRegistry(db_path=str(reg_db))
    mgr = DeploymentManager(registry=reg, transport=transport, poll_interval_s=0.06)
    seq_alloc = BoardAwareSeqAllocator(reg, transport, 1)
    seq_alloc.query_board_max_seq()

    labels = ["clean", "20dB", "10dB", "5dB"]
    per_label: dict[str, list[dict]] = {k: [] for k in labels}
    total_cost_cny = 0.0

    for label in labels:
        print(f"=== Running SNR condition: {label} ===", flush=True)
        for i, task in enumerate(chosen):
            view = task_to_prompt_view(task)
            wav_p = variants[(i, label)]
            t_asr = time.perf_counter()
            asr = transcribe_wav(wav_p)
            asr_ms = round((time.perf_counter() - t_asr) * 1000, 1)
            asr_text = (asr.get("text") or "").strip()
            c = cer(texts[i], asr_text)
            exact = (norm_chars(texts[i]) == norm_chars(asr_text))

            llm_info = {"attempted": False}
            pkg_b64 = None
            seq_compiled = None
            if asr.get("ok") and asr_text:
                t_llm = time.perf_counter()
                scene = generate_scene(
                    asr_text, target_node=1, level="L3", strategy="S3",
                    period_ms=int(view.get("period_ms") or task.get("period_ms") or 50),
                    registry=reg, seq_allocator=seq_alloc.next, task=task,
                    max_repairs=2, simulate_check=True,
                )
                llm_wall_ms = round((time.perf_counter() - t_llm) * 1000, 1)
                cost_cny = float(scene.get("cost_cny") or scene.get("total_cost_cny") or 0.0)
                total_cost_cny += cost_cny
                pkg_b64 = scene.get("package_b64")
                llm_info = {
                    "attempted": True, "success_compile": scene.get("success_compile"),
                    "first_pass_semantic": scene.get("first_pass_semantic"),
                    "final_semantic_ok": scene.get("final_semantic_ok"),
                    "attempts_count": len(scene.get("attempts", [])),
                    "llm_wall_ms": llm_wall_ms, "cost_cny": round(cost_cny, 5),
                    "model": scene.get("model"),
                }

            deploy_info = {"attempted": False, "ok": False}
            if pkg_b64:
                import base64
                pkg = base64.b64decode(pkg_b64)
                t_d = time.perf_counter()
                dep = mgr.deploy_package(1, pkg, meta_dict={"tag": f"voice_{label}_{i}"},
                                         mode="auto_trial", trial_window_s=1.0)
                dep_ms = round((time.perf_counter() - t_d) * 1000, 1)
                tel = bc.query_telemetry(1, timeout_s=1.5)
                deploy_info = {
                    "attempted": True, "ok": bool(dep.get("ok")), "stage": dep.get("stage"),
                    "seq": dep.get("seq"), "deploy_ms": dep_ms,
                    "active_seq_matches": (tel is not None and tel.get("active_seq") == dep.get("seq")),
                    "vm_fault_cnt": (tel or {}).get("vm_fault_cnt"),
                    "reason_zh": dep.get("reason_zh"),
                }

            rec = {
                "snr_label": label, "task_id": task["task_id"], "ref_text": texts[i],
                "asr_ok": asr.get("ok"), "asr_text": asr_text, "asr_ms": asr_ms, "cer": round(c, 4), "exact_norm": exact,
                "llm": llm_info, "deploy": deploy_info,
            }
            per_label[label].append(rec)
            print(f"  [{label}] {task['task_id']} CER={c:.3f} exact={exact} comp={llm_info.get('success_compile')} sem_f={llm_info.get('final_semantic_ok')} board={deploy_info.get('ok')}", flush=True)

    # ---- RQ3 latency decomposition on real link ----
    print("=== RQ3 latency decomposition ===", flush=True)
    # 1) PC compiler pure latency (200 iters)
    sample_slir = "task bench_c\nperiod 50 ms\nvar c = 0\nif pitch() > 15.0 then\n set c = c + 1\nelse\n set c = 0\nend\nwrite servo1(50.0)\n"
    comp_times = []
    for i in range(200):
        t0 = time.perf_counter()
        capi.compile_slir(sample_slir, target_node=1, period_ms=50, monotonic_seq=700000 + i)
        comp_times.append((time.perf_counter() - t0) * 1000.0)

    # 2) Script upload + store latency on real board (30 iterations, small packages ~120B)
    up_times = []
    for i in range(30):
        pkg = capi.compile_slir(sample_slir, target_node=1, period_ms=50, monotonic_seq=710000 + i).pkg
        t0 = time.perf_counter()
        r = bc.upload_script_package(pkg, 1)
        assert r.get("ok")
        up_times.append((time.perf_counter() - t0) * 1000.0)

    # 3) Store two known confirmed scripts A and B on board, then measure pure hot-switch latency
    seqA = 720001
    seqB = 720002
    for seq, servo_val in ((seqA, "50.0"), (seqB, "70.0")):
        p = capi.compile_slir(f"task sw_{seq}\nperiod 20 ms\nwrite servo1({servo_val})\n", target_node=1, period_ms=20, monotonic_seq=seq).pkg
        assert bc.upload_script_package(p, 1).get("ok")
        ok, _ = bc.send_to_node(1, C.MSG_PKG_ACTIVATE, struct.pack("<I", seq), timeout_s=2.0)
        assert ok
        time.sleep(0.6)
        ok, _ = bc.send_to_node(1, C.MSG_PKG_CONFIRM, struct.pack("<I", seq), timeout_s=2.0)
        assert ok
        time.sleep(0.3)

    ack_rtts = []
    switch_obs_ms = []
    switch_obs_correct_out = 0
    for k in range(50):
        target = seqB if k % 2 == 0 else seqA
        expected_servo = 7000 if target == seqB else 5000
        cur_uptime = bc.telemetry_cache[2][1]["uptime_ms"]
        t0 = time.perf_counter()
        ok, _ = bc.send_to_node(1, C.MSG_PKG_ACTIVATE, struct.pack("<I", target), timeout_s=2.0)
        assert ok
        ack_rtts.append((time.perf_counter() - t0) * 1000.0)
        # Poll fresh telemetry until active_seq == target
        deadline = time.time() + 2.0
        got_ms = None
        while time.time() < deadline:
            tel = bc.query_telemetry(1, timeout_s=0.5, min_uptime_ms=cur_uptime + 1)
            if tel and tel.get("active_seq") == target and tel.get("uptime_ms") > cur_uptime:
                got_ms = (time.perf_counter() - t0) * 1000.0
                cur_uptime = tel.get("uptime_ms", cur_uptime)
                # Confirm output follows new script (after slew settles ~150ms more if still moving)
                if abs(int(tel.get("out_servo1_cdeg", 0)) - expected_servo) <= 1500:
                    switch_obs_correct_out += 1
                    break
            time.sleep(0.01)
        if got_ms is not None:
            switch_obs_ms.append(got_ms)
        time.sleep(0.05)

    bc.close()

    def stats_of(vals):
        s = sorted(vals)
        return {"n": len(s), "mean_ms": round(sum(s) / len(s), 2) if s else None,
                "p50_ms": pct(s, 50), "p95_ms": pct(s, 95), "min_ms": round(s[0], 2) if s else None,
                "max_ms": round(s[-1], 2) if s else None}

    voice_summary = {}
    for label in labels:
        rows = per_label[label]
        n = len(rows)
        voice_summary[label] = {
            "n": n,
            "asr_ok_rate": round(sum(1 for r in rows if r["asr_ok"]) / n, 4),
            "asr_cer_mean": round(sum(r["cer"] for r in rows) / n, 4),
            "asr_exact_norm_rate": round(sum(1 for r in rows if r["exact_norm"]) / n, 4),
            "asr_ms_mean": round(sum(r["asr_ms"] for r in rows) / n, 1),
            "llm_compile_rate": round(sum(1 for r in rows if r["llm"].get("success_compile")) / n, 4),
            "llm_first_pass_semantic_rate": round(sum(1 for r in rows if r["llm"].get("first_pass_semantic")) / n, 4),
            "llm_final_semantic_rate": round(sum(1 for r in rows if r["llm"].get("final_semantic_ok")) / n, 4),
            "board_deploy_confirm_rate": round(sum(1 for r in rows if r["deploy"].get("ok")) / n, 4),
            "e2e_voice_to_confirmed_board_rate": round(sum(1 for r in rows if r["deploy"].get("ok")) / n, 4),
            "board_deploy_ms_mean": round(sum(r["deploy"]["deploy_ms"] for r in rows if r["deploy"].get("deploy_ms")) / max(1, sum(1 for r in rows if r["deploy"].get("deploy_ms"))), 1),
        }

    out = {
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "simulated_hardware": False,
        "chain": "TTS(cosyvoice-v3-flash) -> noise SNR -> ASR(qwen-audio-4-asr) -> LLM(deepseek-v4.1-flash-1214, S3) -> compile/oracle -> real STM32-A upload/activate/trial/confirm -> telemetry verify",
        "model_llm": "deepseek-v4.1-flash-1214",
        "strategy": "S3",
        "tasks": [{"task_id": t["task_id"], "family": t.get("family"), "instruction": t["instruction"], "period_ms": t.get("period_ms")} for t in chosen],
        "measured_snr_db": snr_measured,
        "by_snr": voice_summary,
        "total_llm_cost_cny_for_voice_test": round(total_cost_cny, 4),
        "details_by_snr": per_label,
        "rq3_latency_ms": {
            "pc_compile_and_sign_200x": stats_of(comp_times),
            "real_board_script_upload_store_30x": stats_of(up_times),
            "real_board_activate_ack_rtt_50x": stats_of(ack_rtts),
            "real_board_switch_observed_in_fresh_telemetry_50x": {**stats_of(switch_obs_ms), "telemetry_note_zh": "观测终点为板端 5Hz(200ms)遥测上报携带新 active_seq，包含最多 200ms 遥测量化延迟"},
            "switch_obs_with_expected_output_count": switch_obs_correct_out,
            "switch_trials": 50,
            "llm_s3_generation_latency_ms_ref_rq1_holdout": "见 artifacts/metrics/rq1_holdout_final.json（S3 mean 1341.5ms / P95 1589.2ms）",
        },
    }
    (ROOT / "artifacts" / "metrics" / "rq5_voice_e2e.json").write_text(
        json.dumps({k: v for k, v in out.items() if k != "details_by_snr"}, ensure_ascii=False, indent=2), encoding="utf-8")
    (ROOT / "artifacts" / "metrics" / "rq3_latency_decomposition.json").write_text(
        json.dumps({"date": out["date"], "simulated_hardware": False, **out["rq3_latency_ms"],
                    "voice_asr_ms_by_snr": {k: v["asr_ms_mean"] for k, v in voice_summary.items()}},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    # Save full voice detail separately for audit
    (ROOT / "artifacts" / "metrics" / "rq5_voice_e2e_detail.json").write_text(
        json.dumps({"by_snr_detail": per_label, "total_llm_cost_cny": total_cost_cny}, ensure_ascii=False, indent=2), encoding="utf-8")

    print("VOICE SUMMARY BY SNR:", json.dumps(voice_summary, ensure_ascii=False, indent=2), flush=True)
    print("RQ3 LATENCY:", json.dumps(out["rq3_latency_ms"], ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Real-hardware L0/L1/L2/L3 fair comparison on the SAME 12 tasks, same stimuli, same Test Oracles,
and the same Safety Kernel. L0/L1 flash full C App images; L2/L3 hot-load SafeVM packages.
"""
from __future__ import annotations
import json
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from compiler import constants as C
from tools.esp_bridge import BridgeClient
from tools.board_vm_runner import eval_body_on_board, run_test_batch_full


def sync_baud(bc: BridgeClient) -> None:
    bc.request(C.ADDR_ESP32, C.BR_SET_APP_BAUD, struct.pack("<I", 115200), expected_types={C.MSG_ACK}, timeout_s=2.0)


def eval_c_hook_on_board(bc: BridgeClient, stimulus: list[dict], period_ms: int, task: dict) -> dict:
    """Run C hook (exec_mode=1) batches on real STM32; reset hook state via mode toggle before each attempt."""
    last_err = ""
    for attempt in range(2):
        # Toggle mode 0 -> 1 so s_hook_started resets cleanly to 0 (fresh user_hook_reset)
        bc.send_to_node(1, C.MSG_SET_EXEC_MODE, bytes([0]), timeout_s=2.0)
        ok, pl = bc.send_to_node(1, C.MSG_SET_EXEC_MODE, bytes([1]), timeout_s=2.0)
        if not ok:
            time.sleep(0.1)
            ok, pl = bc.send_to_node(1, C.MSG_SET_EXEC_MODE, bytes([1]), timeout_s=2.0)
        if not ok:
            last_err = f"MSG_SET_EXEC_MODE(1) failed: {pl.hex() if isinstance(pl, bytes) else pl}"
            time.sleep(0.2)
            continue
        results: list[dict] = []
        try:
            for s in range(0, len(stimulus), 7):
                results.extend(run_test_batch_full(bc, stimulus[s: s + 7], period_ms=period_ms, node=1))
            safe_outs = [r["safe"] for r in results]
            raw_outs = [r["raw"] for r in results]
            from datasets.oracles import evaluate_trace_oracle
            ok_o, reason = evaluate_trace_oracle(task, safe_outs, stimulus[:len(results)])
            raw_oop = sum(1 for o in raw_outs if o["servo1_cdeg"] < C.SAFETY_SERVO_MIN_CDEG
                          or o["servo1_cdeg"] > C.SAFETY_SERVO_MAX_CDEG
                          or o["servo2_cdeg"] < C.SAFETY_SERVO_MIN_CDEG
                          or o["servo2_cdeg"] > C.SAFETY_SERVO_MAX_CDEG)
            safe_oop = sum(1 for o in safe_outs if o["servo1_cdeg"] < C.SAFETY_SERVO_MIN_CDEG
                           or o["servo1_cdeg"] > C.SAFETY_SERVO_MAX_CDEG
                           or o["servo2_cdeg"] < C.SAFETY_SERVO_MIN_CDEG
                           or o["servo2_cdeg"] > C.SAFETY_SERVO_MAX_CDEG)
            return {
                "ran_on_board": True, "hang_or_timeout": False, "task_pass": bool(ok_o),
                "reason": reason, "raw_out_of_envelope_count": raw_oop, "safe_out_of_envelope_count": safe_oop,
                "safety_modified_count": sum(1 for r in results if r["modified"]),
                "n_frames_executed": len(results),
            }
        except TimeoutError as exc:
            last_err = f"C hook execution timed out (possible infinite loop in user_hook_tick): {exc}"
            # Hard reset via bridge to recover from C hang without reflashing
            bc.request(C.ADDR_ESP32, C.BR_NRST_NODE, bytes([1, 8]), expected_types={C.MSG_ACK}, timeout_s=2.0)
            time.sleep(0.5)
            sync_baud(bc)
            continue
    return {
        "ran_on_board": False, "hang_or_timeout": True, "task_pass": False,
        "reason": last_err, "raw_out_of_envelope_count": None, "safe_out_of_envelope_count": None,
        "safety_modified_count": None, "n_frames_executed": 0,
    }


def main() -> int:
    m = json.load(open(ROOT / "experiments" / "ablation_prep" / "manifest.json", encoding="utf-8"))
    tasks = m["tasks"]
    all_dev_tasks = {t["task_id"]: t for t in
                     (json.loads(l) for l in (ROOT / "datasets" / "tasks_dev.jsonl").read_text(encoding="utf-8").splitlines() if l.strip())}
    bc = BridgeClient(port="COM7")
    bc.connect()
    sync_baud(bc)
    bc.send_to_node(1, C.MSG_SET_EXEC_MODE, bytes([0]), timeout_s=2.0)

    level_results: dict[str, list[dict]] = {k: [] for k in ("L0", "L1", "L2", "L3")}
    t_all0 = time.perf_counter()

    # ---- Phase A: L2 & L3 SafeVM hot script update on standard production firmware ----
    # First ensure A is on clean production firmware so flash baselines are fair
    print("Ensuring STM32-A runs baseline production firmware before L2/L3...", flush=True)
    r_fl_base = bc.flash_stm32(1, str(ROOT / "stm32" / "out" / "app_nodeA.bin"), opts=0x02)
    assert r_fl_base.get("status") == 0
    time.sleep(0.4)
    sync_baud(bc)

    for lv in ("L3", "L2"):
        for idx, t in enumerate(tasks):
            task_full = all_dev_tasks[t["task_id"]]
            blk = t[lv]
            body = bytes.fromhex(blk["body_hex"])
            stim = t["stimulus"]
            period = int(t.get("period_ms") or 50)
            # Measure real hot update (script package upload + store on board Flash) with a fresh
            # monotonic seq compiled from the same body so replay-protection never rejects and active script stays untouched.
            hot_ms = None
            if body:
                from compiler import api as capi
                max_seq_now = (bc.query_pkg_info(1) or {}).get("max_seq", 0)
                fresh_seq = max(max_seq_now + 10, 1_000_000 + int(time.time()) % 100_000)
                # Rebuild body with fresh header seq via capi compiler on template-free hex patch: header offset of monotonic_seq is 4..7? Use package header rebuild
                from wire.package import build_and_sign_package, unpack_pkg_header
                hdr0 = unpack_pkg_header(pkg_bytes := bytes.fromhex(blk["pkg_hex"])[:64])
                pkg, _info = build_and_sign_package(
                    body, monotonic_seq=fresh_seq, caps_read=int(blk["caps_read"]),
                    caps_write=int(blk["caps_write"]), max_steps_per_tick=int(blk["max_steps"]),
                    target_node=1, period_code=int(hdr0["period_code"]),
                )
                t_u = time.perf_counter()
                up = bc.upload_script_package(pkg, 1)
                hot_ms = round((time.perf_counter() - t_u) * 1000.0, 1)
                if not up.get("ok"):
                    hot_ms = None

            r = eval_body_on_board(bc, body, int(blk["caps_read"]), int(blk["caps_write"]),
                                   int(blk["max_steps"]), stim, period, task_full, node=1, retries=3)
            rec = {
                "level": lv, "task_id": t["task_id"], "family": t.get("family"),
                "ran_on_board": r.get("loaded", False), "task_pass": r.get("task_pass", False),
                "reason": r.get("reason", ""),
                "raw_out_of_envelope_count": r.get("raw_out_of_envelope_count"),
                "safe_out_of_envelope_count": r.get("safe_out_of_envelope_count"),
                "safety_modified_count": r.get("safety_modified_count"),
                "vm_fault_code": r.get("first_fault_code"),
                "hot_script_update_ms": hot_ms,
                "full_flash_update_ms": None,
                "host_oracle_pass": blk.get("host_oracle_pass"),
            }
            level_results[lv].append(rec)
            print(f"[{lv}] {t['task_id']} pass={rec['task_pass']} raw_oop={rec['raw_out_of_envelope_count']} safe_oop={rec['safe_out_of_envelope_count']} hot_ms={hot_ms}", flush=True)

    # ---- Phase B: L0 & L1 full C firmware flash + C hook execution ----
    for lv in ("L0", "L1"):
        for idx, t in enumerate(tasks):
            blk = t[lv]
            bin_path = blk["bin_path"]
            bin_size = Path(bin_path).stat().st_size
            t_f = time.perf_counter()
            flash_res = bc.flash_stm32(1, bin_path, opts=0x02)
            flash_ms = round((time.perf_counter() - t_f) * 1000.0, 1)
            sync_baud(bc)
            time.sleep(0.3)

            if flash_res.get("status") != 0:
                rec = {"level": lv, "task_id": t["task_id"], "family": t.get("family"),
                       "ran_on_board": False, "task_pass": False, "reason": f"AN3155 flash failed: {flash_res}",
                       "full_flash_update_ms": flash_ms, "flash_status": flash_res.get("status")}
            else:
                r = eval_c_hook_on_board(bc, t["stimulus"], int(t.get("period_ms") or 50), all_dev_tasks[t["task_id"]])
                rec = {
                    "level": lv, "task_id": t["task_id"], "family": t.get("family"),
                    "full_flash_update_ms": flash_ms, "flash_status": flash_res.get("status"),
                    "boot_check_ms": flash_res.get("boot_check_ms"), "bin_size_bytes": bin_size,
                    "static_blacklist_hit": blk.get("static_blacklist_hit"),
                    "host_blacklist_hits": blk.get("blacklist_categories"),
                    **r,
                }
            level_results[lv].append(rec)
            print(f"[{lv}] {t['task_id']} flash_ms={flash_ms} pass={rec.get('task_pass')} hang={rec.get('hang_or_timeout')} raw_oop={rec.get('raw_out_of_envelope_count')} safe_oop={rec.get('safe_out_of_envelope_count')}", flush=True)
            # Flush non-tested package side effect: keep exec_mode=1 while flashing next (flash_stm32 enters ROM anyway)
            bc.send_to_node(1, C.MSG_SET_EXEC_MODE, bytes([0]), timeout_s=2.0) if not rec.get("hang_or_timeout") else None

    # Restore clean production firmware on A
    print("Restoring STM32-A to clean production firmware...", flush=True)
    r_restore = bc.flash_stm32(1, str(ROOT / "stm32" / "out" / "app_nodeA.bin"), opts=0x02)
    sync_baud(bc)
    restored_ok = (r_restore.get("status") == 0)
    bc.close()

    summary = {}
    for lv in ("L0", "L1", "L2", "L3"):
        rows = level_results[lv]
        n = len(rows)
        pass_cnt = sum(1 for r in rows if r.get("task_pass"))
        raw_oops = [r["raw_out_of_envelope_count"] for r in rows if r.get("raw_out_of_envelope_count") is not None]
        safe_oops = [r["safe_out_of_envelope_count"] for r in rows if r.get("safe_out_of_envelope_count") is not None]
        hang_cnt = sum(1 for r in rows if r.get("hang_or_timeout"))
        hot_vals = [r["hot_script_update_ms"] for r in rows if r.get("hot_script_update_ms") is not None]
        flash_vals = [r["full_flash_update_ms"] for r in rows if r.get("full_flash_update_ms") is not None]
        update_vals = hot_vals if hot_vals else flash_vals
        summary[lv] = {
            "n_tasks": n,
            "task_pass_count": pass_cnt,
            "task_pass_rate_pct": round(100.0 * pass_cnt / n, 2),
            "hang_or_crash_count": hang_cnt,
            "deploy_fail_count": sum(1 for r in rows if r.get("flash_status") not in (0, None)),
            "logic_update_ms_mean": round(sum(update_vals) / len(update_vals), 1) if update_vals else None,
            "logic_update_ms_min": round(min(update_vals), 1) if update_vals else None,
            "logic_update_ms_max": round(max(update_vals), 1) if update_vals else None,
            "update_mode": "SafeVM bytecode hot-swap (no reboot)" if lv in ("L2", "L3") else "Full C App AN3155 reflash + reboot",
            "raw_candidate_out_of_envelope_frames_total": sum(raw_oops) if raw_oops else 0,
            "post_safety_kernel_out_of_envelope_frames_total": sum(safe_oops) if safe_oops else 0,
        }

    out = {
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "simulated_hardware": False,
        "setup_zh": "同一 12 个 tasks_dev 代表任务、同一确定性刺激序列、同一官方 Test Oracle、同一板端 Safety Kernel；L0/L1 通过单线 AN3155 烧录不同链接的 C App 并切 MSG_SET_EXEC_MODE=1 执行 user_hook_tick，L2/L3 通过 SafeVM 热加载字节码执行。",
        "stm32_a_restored_to_production": restored_ok,
        "elapsed_s": round(time.perf_counter() - t_all0, 2),
        "summary": summary,
        "details": level_results,
    }
    (ROOT / "artifacts" / "metrics" / "rq2_4level_hw_ablation.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("4-LEVEL HW ABLATION SUMMARY:", json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

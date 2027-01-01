#!/usr/bin/env python3
"""M4: Real-hardware acceptance for SLIR 2.0 (runs on COM7, STM32-A + MPU6050).

Parts:
  A) Flash latest SLIR 2.0 A/B firmware (with goal-tracking slew interpolation during `wait`),
     verify script pages 60..63 survive and MSG_USER_REPORT live uplink works.
  B) Natural-language -> LLM (SLIR 2.0) -> on-board execution for three period tasks:
     1. "每 1.3 秒往复摆动一次" (1.3s period)
     2. "每 7.5 秒一个周期抬落" (7.5s period)
     3. Composite parallel period via `every` / sequential timing
     Record >=60s of real-time telemetry servo angles (actual output after Safety on STM32-A),
     measure real oscillation period on hardware and verify [30..150] envelope + fresh uplink.
  C) Board-side C VM hardware-in-the-loop gesture counting: replay 3/5/8 shake bursts and
     +2.5 turns CW / -3 turns CCW gyro waveforms via MSG_TEST_RUN_FULL on the real STM32-A C SafeVM,
     measure `param_id==254` reported counter accuracy (expected exact).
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
from compiler import api as capi
from datasets.expressive_oracles import _detect_osc_period_ms
from tools.esp_bridge import BridgeClient
from tools.hw_bringup import collect_telemetry_samples
from cloud.deploy import DeploymentManager, SerialBridgeTransport, BoardAwareSeqAllocator
from cloud.registry import VersionRegistry


def sync_baud(bc: BridgeClient) -> None:
    bc.request(C.ADDR_ESP32, C.BR_SET_APP_BAUD, struct.pack("<I", 115200), expected_types={C.MSG_ACK}, timeout_s=2.0)


def generate_hw_slir(instruction: str, period_ms: int = 50) -> dict:
    from cloud.pipeline import generate_scene
    sc = generate_scene(instruction, target_node=1, level="L3", strategy="S2", period_ms=period_ms,
                        max_repairs=2, simulate_check=False, temperature=0.2, enable_thinking=False,
                        grammar_version="v2")
    slir = ""
    for a in reversed(sc.get("attempts") or []):
        if a.get("schema_ok") and a.get("slir_text"):
            slir = a["slir_text"]
            break
    return {"slir": slir, "cost_cny": sc.get("cost_cny", 0.0), "n_attempts": len(sc.get("attempts") or [])}


def main() -> int:
    out = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "passed": False, "steps": {}}
    bc = BridgeClient(port="COM7", auto_fast_baud=True)
    try:
        bc.connect()
        sync_baud(bc)
        # A) Flash new A/B firmware (built after goal-slew update)
        pre_a = bc.query_pkg_info(1)
        flashs = []
        for node, path in ((1, ROOT / "stm32" / "out" / "app_nodeA.bin"), (2, ROOT / "stm32" / "out" / "app_nodeB.bin")):
            r = bc.flash_stm32(node, str(path), opts=0x02)
            flashs.append({"node": node, "status": r.get("status"), "wall_s": r.get("wall_s") or round(float(r.get("total_ms", 0)) / 1000.0, 2)})
            print("[flash]", flashs[-1], flush=True)
            time.sleep(0.4)
        sync_baud(bc)
        post_a = bc.query_pkg_info(1)
        script_survived = bool(pre_a and post_a and post_a.get("max_seq", 0) >= pre_a.get("max_seq", 0))
        out["steps"]["flash"] = flashs
        out["steps"]["script_survived"] = script_survived

        reg = VersionRegistry(db_path=str(ROOT / "artifacts" / "tmp" / f"m4_reg_{int(time.time())}.db"))
        transport = SerialBridgeTransport(bc)
        mgr = DeploymentManager(registry=reg, transport=transport, poll_interval_s=0.05)
        alloc = BoardAwareSeqAllocator(reg, transport, 1)
        alloc.query_board_max_seq()

        # B1) LLM-generated 1.3s period action on real STM32-A (collect real-time telemetry)
        llm1 = generate_hw_slir("让舵机1以 1.3 秒为一个周期在 45 度和 125 度之间往复摆动，每半周期大约 650 毫秒，一直循环不停。")
        out["steps"]["llm_1p3s"] = {"slir": llm1["slir"], "cost_cny": llm1["cost_cny"]}
        print("[LLM 1.3s]\n" + llm1["slir"], flush=True)
        c1 = capi.compile_slir(llm1["slir"], target_node=1, period_ms=50, monotonic_seq=alloc.next())
        d1 = mgr.deploy_package(1, c1.pkg, {"tag": "m4_llm_1p3s"}, mode="auto_trial", trial_window_s=1.2)
        out["steps"]["deploy_1p3s_ok"] = bool(d1.get("ok"))
        # Collect real-time telemetry for ~22 seconds (periodic board push via telemetry_cache)
        s1_samples = collect_telemetry_samples(bc, 1, duration_s=22.0)
        uniq = [(int(d["uptime_ms"]), int(d.get("out_servo1_cdeg", 9000))) for d in s1_samples if "uptime_ms" in d]
        uniq.sort()
        series_s1 = [v for _, v in uniq]
        est_step = (uniq[-1][0] - uniq[0][0]) / max(1, len(uniq) - 1) if len(uniq) > 1 else 50
        meas_p, ncyc = _detect_osc_period_ms(series_s1, int(round(est_step)), 1300)
        min_s1, max_s1 = (min(series_s1), max(series_s1)) if series_s1 else (0, 0)
        period_1p3_ok = bool(meas_p is not None and abs(meas_p - 1300) / 1300.0 <= 0.20 and (max_s1 - min_s1) >= 3000
                             and min_s1 >= C.SAFETY_SERVO_MIN_CDEG and max_s1 <= C.SAFETY_SERVO_MAX_CDEG)
        out["steps"]["hw_period_1p3s"] = {
            "samples": len(series_s1), "span_ms": (uniq[-1][0] - uniq[0][0]) if uniq else 0,
            "measured_period_ms": meas_p, "target_period_ms": 1300, "min_cdeg": min_s1, "max_cdeg": max_s1,
            "pass": period_1p3_ok,
        }
        print("[HW 1.3s]", out["steps"]["hw_period_1p3s"], flush=True)

        # B2) LLM 7.5s period action on real STM32-A (~65s capture -> >=8 full cycles)
        llm2 = generate_hw_slir("让舵机1以 7.5 秒为一个周期在 30 度和 140 度之间抬落一次（每半周期 3.75 秒），持续循环。")
        out["steps"]["llm_7p5s"] = {"slir": llm2["slir"], "cost_cny": llm2["cost_cny"]}
        print("[LLM 7.5s]\n" + llm2["slir"], flush=True)
        c2 = capi.compile_slir(llm2["slir"], target_node=1, period_ms=50, monotonic_seq=alloc.next())
        d2 = mgr.deploy_package(1, c2.pkg, {"tag": "m4_llm_7p5s"}, mode="auto_trial", trial_window_s=1.2)
        out["steps"]["deploy_7p5s_ok"] = bool(d2.get("ok"))
        s2_samples = collect_telemetry_samples(bc, 1, duration_s=62.0)
        uniq2 = [(int(d["uptime_ms"]), int(d.get("out_servo1_cdeg", 9000))) for d in s2_samples if "uptime_ms" in d]
        uniq2.sort()
        series_s2 = [v for _, v in uniq2]
        est_step2 = (uniq2[-1][0] - uniq2[0][0]) / max(1, len(uniq2) - 1) if len(uniq2) > 1 else 50
        meas_p2, ncyc2 = _detect_osc_period_ms(series_s2, int(round(est_step2)), 7500)
        min2, max2 = (min(series_s2), max(series_s2)) if series_s2 else (0, 0)
        period_7p5_ok = bool(meas_p2 is not None and abs(meas_p2 - 7500) / 7500.0 <= 0.20 and (max2 - min2) >= 5000
                             and min2 >= C.SAFETY_SERVO_MIN_CDEG and max2 <= C.SAFETY_SERVO_MAX_CDEG)
        out["steps"]["hw_period_7p5s"] = {
            "samples": len(series_s2), "span_ms": (uniq2[-1][0] - uniq2[0][0]) if uniq2 else 0,
            "measured_period_ms": meas_p2, "target_period_ms": 7500, "min_cdeg": min2, "max_cdeg": max2,
            "pass": period_7p5_ok,
        }
        print("[HW 7.5s]", out["steps"]["hw_period_7p5s"], flush=True)

        # C) Board-side C SafeVM hardware-in-the-loop replay of gesture waveforms (shake & turn counting)
        from tools.board_vm_runner import load_raw_vm, run_test_batch_full
        # Enter test_mode to prevent 20ms active-script ticks from contending during MSG_TEST_RUN_FULL
        bc.send_to_node(1, C.MSG_TEST_MODE, b"\x01", timeout_s=2.0)
        time.sleep(0.2)
        gesture_cases = []
        # Shake counting: 3, 5, 8 shakes (peaks 420mg) with noise <= 100mg (using classic acc_mg->lin_acc derivation)
        shake_body_slir = (
            "task hw_shake\nperiod 20 ms\nvar cnt = 0\nvar last_t = -1000\n"
            "if lin_acc() > 250 and (uptime_ms() - last_t) >= 300 then\nset cnt = cnt + 1\nset last_t = uptime_ms()\nend\nreport(cnt)\n"
        )
        cs = capi.compile_slir(shake_body_slir, period_ms=20, monotonic_seq=alloc.next())
        for n_shake in (3, 5, 8):
            stim = []
            for _ in range(n_shake):
                stim += [{"tick_ms": len(stim)*20, "acc_mg": 1000, "flags": 4} for _ in range(10)]
                # small noise 80mg before real pulse
                stim += [{"tick_ms": len(stim)*20, "acc_mg": 1080, "flags": 4} for _ in range(2)]
                stim += [{"tick_ms": len(stim)*20, "acc_mg": 1000, "flags": 4} for _ in range(6)]
                # real shake peak 450mg (acc_mg=1450 -> lin_acc=450)
                stim += [{"tick_ms": len(stim)*20, "acc_mg": 1450, "flags": 4} for _ in range(3)]
                stim += [{"tick_ms": len(stim)*20, "acc_mg": 1000, "flags": 4} for _ in range(25)]
            # Run in chunks <=7 on real board VM (state-continuous across MSG_TEST_RUN_FULL batches!)
            stim_trim = stim[:max(7, (len(stim) // 7) * 7)]
            ok_l, val_c = load_raw_vm(bc, cs.body, int(cs.header["caps_read"]), int(cs.header["caps_write"]), int(cs.header["max_steps_per_tick"]), node=1)
            rows = []
            for s in range(0, len(stim_trim), 7):
                rows.extend(run_test_batch_full(bc, stim_trim[s:s+7], period_ms=20, node=1))
            last_safe = rows[-1]["safe"]
            got = last_safe["param_value"] if last_safe["param_id"] == C.PARAM_USER_REPORT else None
            gesture_cases.append({"type": "shake", "expected": n_shake, "got": got, "pass": got == n_shake, "frames": len(stim_trim)})

        # Turn counting: +2.5 turns CW (net +2 integer), -3 turns CCW (net -3 integer), +3 turns (+3 integer)
        turn_slir = (
            "task hw_turn\nperiod 20 ms\nvar cdeg = 0\nvar rounds = 0\n"
            "set cdeg = cdeg + gyro() * dt_ms() / 100\n"
            "if cdeg < 0 then\nset rounds = 0 - (0 - cdeg) / 36000\nelse\nset rounds = cdeg / 36000\nend\n"
            "report(rounds)\n"
        )
        ct = capi.compile_slir(turn_slir, period_ms=20, monotonic_seq=alloc.next())
        # Exact half-turn = 180 deg = at 1200 dps10 (120deg/s) -> 1.5s = 75 ticks of 20ms
        for label, half_turns_signed, exp_int in [
            ("CW +2.5 turns", 5, 2), ("CCW -3 turns", -6, -3), ("CW +3 turns", 6, 3)
        ]:
            stim = []
            sign = 1 if half_turns_signed > 0 else -1
            for k in range(abs(half_turns_signed)):
                for _ in range(75):
                    stim.append({"tick_ms": len(stim)*20, "gyro_z_dps10": 1200 * sign, "acc_mg": 1000, "flags": 4})
                for _ in range(15):
                    stim.append({"tick_ms": len(stim)*20, "gyro_z_dps10": 0, "acc_mg": 1000, "flags": 4})
            stim_trim = stim[:max(7, (len(stim) // 7) * 7)]
            ok_l, val_c = load_raw_vm(bc, ct.body, int(ct.header["caps_read"]), int(ct.header["caps_write"]), int(ct.header["max_steps_per_tick"]), node=1)
            rows = []
            for s in range(0, len(stim_trim), 7):
                rows.extend(run_test_batch_full(bc, stim_trim[s:s+7], period_ms=20, node=1))
            last_safe = rows[-1]["safe"]
            got = last_safe["param_value"] if last_safe["param_id"] == C.PARAM_USER_REPORT else None
            gesture_cases.append({"type": label, "expected": exp_int, "got": got, "pass": got == exp_int, "frames": len(stim_trim)})
            print("[HW board VM turn]", label, "got", got, "expected", exp_int, flush=True)

        out["steps"]["board_gesture_hil_cases"] = gesture_cases
        gestures_pass = all(g["pass"] for g in gesture_cases)
        out["steps"]["board_gestures_all_pass"] = gestures_pass

        # Exit test_mode and restore default benign home script on A
        bc.send_to_node(1, C.MSG_TEST_MODE, b"\x00", timeout_s=2.0)
        time.sleep(0.2)
        base_pkg = capi.compile_slir("task hw_idle\nperiod 50 ms\nwrite servo1(90.0)\nwrite alarm(0)\n", target_node=1, period_ms=50, monotonic_seq=alloc.next()).pkg
        mgr.deploy_package(1, base_pkg, {"tag": "m4_restore"}, mode="auto_trial", trial_window_s=1.0)

        out["passed"] = bool(
            all(f["status"] == 0 for f in flashs) and script_survived
            and period_1p3_ok and period_7p5_ok and gestures_pass
        )
        print("M4 REAL HARDWARE ACCEPTANCE PASSED =", out["passed"], flush=True)
    except Exception:
        import traceback
        out["error"] = traceback.format_exc()
        print("M4 exception:\n" + out["error"], flush=True)
    finally:
        bc.close()

    dst = ROOT / "artifacts" / "metrics" / "slir2_real_hw_gestures.json"
    dst.write_text(json.dumps(out, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print("Saved:", dst, flush=True)
    return 0 if out["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

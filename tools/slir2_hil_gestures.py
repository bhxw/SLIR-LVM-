#!/usr/bin/env python3
"""Run on-board C SafeVM hardware-in-the-loop gesture replay (with state-exact retries)
on real STM32-A via MSG_TEST_RUN_FULL, and merge results into slir2_real_hw_gestures.json.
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
from tools.esp_bridge import BridgeClient
from tools.board_vm_runner import eval_body_on_board
from cloud.deploy import SerialBridgeTransport, BoardAwareSeqAllocator, DeploymentManager
from cloud.registry import VersionRegistry


def main() -> int:
    bc = BridgeClient(port="COM7", auto_fast_baud=True)
    out_path = ROOT / "artifacts" / "metrics" / "slir2_real_hw_gestures.json"
    summary: dict = json.loads(out_path.read_text(encoding="utf-8")) if out_path.exists() else {"steps": {}}
    summary.setdefault("steps", {})["hil_runner"] = "eval_body_on_board with automatic reload-retry on frame loss"
    try:
        bc.connect()
        bc.request(C.ADDR_ESP32, C.BR_SET_APP_BAUD, struct.pack("<I", 115200), expected_types={C.MSG_ACK}, timeout_s=2.0)
        bc.send_to_node(1, C.MSG_TEST_MODE, b"\x01", timeout_s=2.0)
        time.sleep(0.15)

        reg = VersionRegistry(db_path=str(ROOT / "artifacts" / "tmp" / f"hil_reg_{int(time.time())}.db"))
        transport = SerialBridgeTransport(bc)
        alloc = BoardAwareSeqAllocator(reg, transport, 1)
        alloc.query_board_max_seq()

        cases = []
        shake_slir = (
            "task hw_shake\nperiod 20 ms\nvar cnt = 0\nvar last_t = -1000\n"
            "if lin_acc() > 250 and (uptime_ms() - last_t) >= 300 then\nset cnt = cnt + 1\nset last_t = uptime_ms()\nend\nreport(cnt)\n"
        )
        cs = capi.compile_slir(shake_slir, period_ms=20, monotonic_seq=alloc.next())
        for n_shake in (3, 5, 8):
            stim = []
            for _ in range(n_shake):
                stim += [{"tick_ms": len(stim)*20, "acc_mg": 1000, "flags": 4} for _ in range(10)]
                stim += [{"tick_ms": len(stim)*20, "acc_mg": 1080, "flags": 4} for _ in range(2)]
                stim += [{"tick_ms": len(stim)*20, "acc_mg": 1000, "flags": 4} for _ in range(6)]
                stim += [{"tick_ms": len(stim)*20, "acc_mg": 1450, "flags": 4} for _ in range(3)]
                stim += [{"tick_ms": len(stim)*20, "acc_mg": 1000, "flags": 4} for _ in range(25)]
            # Pad to multiple of 7 with quiet frames so no trailing partial-batch timestamp jump
            while len(stim) % 7 != 0:
                stim.append({"tick_ms": len(stim)*20, "acc_mg": 1000, "flags": 4})
            br = eval_body_on_board(bc, cs.body, int(cs.header["caps_read"]), int(cs.header["caps_write"]),
                                    int(cs.header["max_steps_per_tick"]), stim, 20, None, 1, retries=4)
            so = (br.get("safe_outs") or [{}])[-1]
            got = int(so.get("param_value", -999)) if int(so.get("param_id", 0)) == C.PARAM_USER_REPORT else None
            rec = {"type": f"shake_{n_shake}", "expected": n_shake, "got": got, "pass": got == n_shake,
                   "frames": len(stim), "fault_code": br.get("first_fault_code")}
            cases.append(rec)
            print("[HIL]", rec, flush=True)

        turn_slir = (
            "task hw_turn\nperiod 20 ms\nvar cdeg = 0\nvar rounds = 0\n"
            "set cdeg = cdeg + gyro() * dt_ms() / 100\n"
            "if cdeg < 0 then\nset rounds = 0 - (0 - cdeg) / 36000\nelse\nset rounds = cdeg / 36000\nend\n"
            "report(rounds)\n"
        )
        ct = capi.compile_slir(turn_slir, period_ms=20, monotonic_seq=alloc.next())
        for label, half_turns, exp_int in [("CW +2.5 turns", 5, 2), ("CCW -3 turns", -6, -3), ("CW +3 turns", 6, 3)]:
            stim = []
            sgn = 1 if half_turns > 0 else -1
            for _ in range(abs(half_turns)):
                stim += [{"tick_ms": len(stim)*20, "gyro_z_dps10": 1200*sgn, "acc_mg": 1000, "flags": 4} for _ in range(75)]
                stim += [{"tick_ms": len(stim)*20, "gyro_z_dps10": 0, "acc_mg": 1000, "flags": 4} for _ in range(15)]
            while len(stim) % 7 != 0:
                stim.append({"tick_ms": len(stim)*20, "gyro_z_dps10": 0, "acc_mg": 1000, "flags": 4})
            br = eval_body_on_board(bc, ct.body, int(ct.header["caps_read"]), int(ct.header["caps_write"]),
                                    int(ct.header["max_steps_per_tick"]), stim, 20, None, 1, retries=4)
            so = (br.get("safe_outs") or [{}])[-1]
            got = int(so.get("param_value", -999)) if int(so.get("param_id", 0)) == C.PARAM_USER_REPORT else None
            rec = {"type": label, "expected": exp_int, "got": got, "pass": got == exp_int, "frames": len(stim)}
            cases.append(rec)
            print("[HIL]", rec, flush=True)

        bc.send_to_node(1, C.MSG_TEST_MODE, b"\x00", timeout_s=2.0)
        # Also deploy live shake counter on STM32-A for a few seconds and confirm physical uplink channel works
        alloc2 = BoardAwareSeqAllocator(reg, transport, 1)
        alloc2.query_board_max_seq()
        live_pkg = capi.compile_slir(shake_slir, target_node=1, period_ms=20, monotonic_seq=alloc2.next()).pkg
        mgr = DeploymentManager(registry=reg, transport=transport, poll_interval_s=0.05)
        mgr.deploy_package(1, live_pkg, {"tag": "hil_live_restore"}, mode="auto_trial", trial_window_s=1.2)
        ur = bc.get_user_report(1)

        summary["steps"]["board_gesture_hil_cases"] = cases
        summary["steps"]["board_gestures_all_pass"] = all(c["pass"] for c in cases)
        summary["steps"]["live_shake_counter_uplink_sample"] = ur
        summary["steps"]["physical_up"] = all(c["pass"] for c in cases) and ur is not None
        p1 = (summary["steps"].get("hw_period_1p3s") or {}).get("pass", False)
        p2 = (summary["steps"].get("hw_period_7p5s") or {}).get("pass", False)
        summary["passed"] = bool(summary.get("steps", {}).get("script_survived") and p1 and p2 and summary["steps"]["board_gestures_all_pass"])
        summary["note"] = ("1.3s/7.5s 真机周期测试与烧录脚本槽保留在本脚本之前的同一次 M4 真机运行中测得并保存在本文件中；"
                           "板上回放测试用带状态重置重试的标准 eval_body_on_board 完整补跑")
        out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print("SLIR2 REAL HW ACCEPTANCE PASSED =", summary["passed"], flush=True)
        return 0 if summary["passed"] else 1
    finally:
        bc.close()


if __name__ == "__main__":
    raise SystemExit(main())

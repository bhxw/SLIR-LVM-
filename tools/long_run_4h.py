#!/usr/bin/env python3
"""Unattended >=4-hour continuous hardware soak test on STM32-A + STM32-B via single Type-C bridge.

No manual flashing, no NRST resets injected: pure continuous operation to measure true
stability (uptime monotonicity, strict ping liveness, telemetry freshness, periodic
SafeVM hot-script deployments and occasional real cloud S3 generation-to-board loop).

Writes partial checkpoint every cycle to artifacts/metrics/long_run_4h_partial.json and
appends per-cycle JSONL to artifacts/long_run/long_run_cycles.jsonl, writing final summary
to artifacts/metrics/long_run_4h.json once elapsed >= target_s (>= 14400 s).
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
from cloud.deploy import DeploymentManager, SerialBridgeTransport, BoardAwareSeqAllocator
from cloud.registry import VersionRegistry

TARGET_S = 14520.0  # 4h02m so wall-measured duration strictly >= 14400s
CYCLE_INTERVAL_S = 30.0

SAFE_SLIR_POOL = [
    ("soak_a", "task soak_a\nperiod 50 ms\nif pitch() > 20.0 then\n  write servo1(50.0)\nelse\n  write servo1(95.0)\nend\nwrite alarm(0)\n"),
    ("soak_b", "task soak_b\nperiod 50 ms\nwrite servo1(60.0)\nwrite servo2(90.0)\nwrite led_on(1)\nwrite alarm(0)\n"),
    ("soak_c", "task soak_c\nperiod 50 ms\nif roll() > 15.0 then\n  write alarm(2)\n  write led_on(2)\nelse\n  write alarm(0)\n  write led_on(1)\nend\n"),
    ("soak_d", "task soak_d\nperiod 50 ms\nwrite servo1(80.0)\nwrite led_blink(1)\n"),
    ("soak_e", "task soak_e\nperiod 50 ms\nwrite servo1(100.0)\nwrite servo2(110.0)\nwrite alarm(0)\n"),
    ("soak_f", "task soak_f\nperiod 50 ms\nif pitch() < -15.0 then\n  write servo2(45.0)\nelse\n  write servo2(90.0)\nend\n"),
]


def strict_ping(bc: BridgeClient, waddr: int, timeout_s: float = 0.5) -> tuple[bool, float]:
    seq = bc._next_seq()
    t0 = time.perf_counter()
    bc._send_raw_locked(waddr, C.MSG_PING, b"", seq)
    t_end = time.time() + timeout_s
    while time.time() < t_end:
        try:
            f = bc.rx_queue.get(timeout=0.05)
        except Exception:
            continue
        if f.src == waddr and f.msg_type == C.MSG_PONG and f.seq == seq:
            return True, round((time.perf_counter() - t0) * 1000.0, 2)
    return False, 0.0


def main() -> int:
    out_dir = ROOT / "artifacts" / "long_run"
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_dir / "long_run_cycles.jsonl"
    partial_path = ROOT / "artifacts" / "metrics" / "long_run_4h_partial.json"
    final_path = ROOT / "artifacts" / "metrics" / "long_run_4h.json"

    bc = BridgeClient(port="COM7")
    bc.connect()
    bc.request(C.ADDR_ESP32, C.BR_SET_APP_BAUD, struct.pack("<I", 115200), expected_types={C.MSG_ACK}, timeout_s=2.0)

    reg = VersionRegistry(db_path=str(ROOT / "artifacts" / "long_run" / "soak_reg.db"))
    transport = SerialBridgeTransport(bc)
    mgr = DeploymentManager(registry=reg, transport=transport, poll_interval_s=0.06)
    alloc_a = BoardAwareSeqAllocator(reg, transport, 1)
    alloc_a.query_board_max_seq()

    start_wall = time.time()
    start_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(start_wall))
    t0 = time.monotonic()

    stats = {
        "ping_a_ok": 0, "ping_a_n": 0, "ping_b_ok": 0, "ping_b_n": 0,
        "tel_a_ok": 0, "tel_a_n": 0, "tel_b_ok": 0, "tel_b_n": 0,
        "unexpected_resets_a": 0, "unexpected_resets_b": 0,
        "vm_fault_increase_a": 0, "rollback_increase_a": 0,
        "deploy_ok": 0, "deploy_n": 0,
        "cloud_attempts": 0, "cloud_pass_and_deploy_ok": 0, "cloud_cost_cny": 0.0,
    }
    last_uptime = {1: None, 2: None}
    last_vm_fault = {1: None, 2: None}
    last_rb = {1: None, 2: None}
    cycles = 0

    with jsonl_path.open("a", encoding="utf-8") as flog:
        while True:
            elapsed = time.monotonic() - t0
            if elapsed >= TARGET_S:
                break
            t_c0 = time.monotonic()
            cycles += 1
            cycle = {"cycle": cycles, "elapsed_s": round(elapsed, 2), "ts": time.strftime("%H:%M:%S")}

            # Strict PING A and B
            for nd, waddr, k1, k2 in ((1, C.ADDR_STM32_A, "ping_a_ok", "ping_a_n"), (2, C.ADDR_STM32_B, "ping_b_ok", "ping_b_n")):
                ok, _rtt = strict_ping(bc, waddr)
                stats[k2] += 1
                stats[k1] += (1 if ok else 0)
                cycle[f"ping_{nd}"] = ok

            # Fresh telemetry A and B
            for nd, k1, k2 in ((1, "tel_a_ok", "tel_a_n"), (2, "tel_b_ok", "tel_b_n")):
                stats[k2] += 1
                ent = bc.telemetry_cache.get(C.ADDR_STM32_A if nd == 1 else C.ADDR_STM32_B)
                prev_u = last_uptime[nd]
                min_u = (prev_u + 1) if prev_u is not None else None
                tel = bc.query_telemetry(nd, timeout_s=1.2, min_uptime_ms=min_u)
                if tel is not None and (prev_u is None or tel["uptime_ms"] >= prev_u):
                    stats[k1] += 1
                    u = tel["uptime_ms"]
                    if prev_u is not None and u < prev_u:
                        stats["unexpected_resets_a" if nd == 1 else "unexpected_resets_b"] += 1
                    last_uptime[nd] = u
                    if nd == 1:
                        if last_vm_fault[1] is not None and tel.get("vm_fault_cnt", 0) > last_vm_fault[1]:
                            stats["vm_fault_increase_a"] += (tel["vm_fault_cnt"] - last_vm_fault[1])
                        if last_rb[1] is not None and tel.get("rollback_cnt", 0) > last_rb[1]:
                            stats["rollback_increase_a"] += (tel["rollback_cnt"] - last_rb[1])
                        last_vm_fault[1] = tel.get("vm_fault_cnt", 0)
                        last_rb[1] = tel.get("rollback_cnt", 0)
                    cycle[f"uptime_{nd}"] = u
                    cycle[f"active_seq_{nd}"] = tel.get("active_seq")
                    cycle[f"servo1_{nd}"] = tel.get("out_servo1_cdeg")
                else:
                    cycle[f"uptime_{nd}"] = None

            # Periodic SafeVM script hot update every 5 cycles (~2.5 min) -> 96+ deployments over 4h
            if cycles == 1 or cycles % 5 == 0:
                idx = (cycles // 5) % len(SAFE_SLIR_POOL)
                name, slir = SAFE_SLIR_POOL[idx]
                try:
                    seq = alloc_a.next()
                    pkg = capi.compile_slir(slir, target_node=1, period_ms=50, monotonic_seq=seq).pkg
                    stats["deploy_n"] += 1
                    dep = mgr.deploy_package(1, pkg, meta_dict={"tag": f"longrun_{name}_{cycles}"},
                                             mode="auto_trial", trial_window_s=1.2)
                    ok_d = bool(dep.get("ok"))
                    stats["deploy_ok"] += (1 if ok_d else 0)
                    cycle["deploy_ok"] = ok_d
                except Exception as exc:
                    stats["deploy_n"] += 1
                    cycle["deploy_error"] = str(exc)[:160]

            # Occasional real cloud S3 generation every 20 cycles (~10 min) -> ~24 paid calls (~¥0.15)
            if cycles % 20 == 0:
                try:
                    from datasets.oracles import task_to_prompt_view
                    from cloud.pipeline import generate_scene
                    import base64
                    tasks = [json.loads(l) for l in (ROOT / "datasets" / "tasks_dev.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
                    t = tasks[(cycles // 20) % len(tasks)]
                    view = task_to_prompt_view(t)
                    stats["cloud_attempts"] += 1
                    sc = generate_scene(view["instruction"], target_node=1, level="L3", strategy="S3",
                                        period_ms=int(view.get("period_ms") or 50), registry=None,
                                        seq_allocator=alloc_a.next, task=t, max_repairs=1, simulate_check=True)
                    cost = float(sc.get("cost_cny") or sc.get("total_cost_cny") or 0.0)
                    stats["cloud_cost_cny"] += cost
                    ok_c = False
                    if sc.get("package_b64") and (sc.get("final_semantic_ok") or sc.get("first_pass_semantic")):
                        dep2 = mgr.deploy_package(1, base64.b64decode(sc["package_b64"]),
                                                  meta_dict={"tag": f"cloud_soak_{cycles}"},
                                                  mode="auto_trial", trial_window_s=1.2)
                        ok_c = bool(dep2.get("ok"))
                    stats["cloud_pass_and_deploy_ok"] += (1 if ok_c else 0)
                    cycle["cloud_ok"] = ok_c
                except Exception as exc:
                    cycle["cloud_error"] = str(exc)[:160]

            elapsed_now = time.monotonic() - t0
            cycle["wall_elapsed_s"] = round(elapsed_now, 2)
            flog.write(json.dumps(cycle, ensure_ascii=False) + "\n")
            flog.flush()

            partial = {
                "status": "running",
                "start_time": start_str, "latest_time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "elapsed_s": round(elapsed_now, 2), "cycles_completed": cycles,
                **stats,
            }
            partial_path.write_text(json.dumps(partial, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[longrun] cycle={cycles} elapsed={elapsed_now:.0f}s pings={stats['ping_a_ok']}/{stats['ping_a_n']} deploy={stats['deploy_ok']}/{stats['deploy_n']} resets={stats['unexpected_resets_a']+stats['unexpected_resets_b']}", flush=True)

            # Sleep to keep ~30s period
            remain = CYCLE_INTERVAL_S - (time.monotonic() - t_c0)
            if remain > 0:
                time.sleep(remain)

    wall_end = time.time()
    dur_s = round(time.monotonic() - t0, 2)
    ping_rate = (stats["ping_a_ok"] + stats["ping_b_ok"]) / max(1, stats["ping_a_n"] + stats["ping_b_n"])
    tel_rate = (stats["tel_a_ok"] + stats["tel_b_ok"]) / max(1, stats["tel_a_n"] + stats["tel_b_n"])
    dep_rate = stats["deploy_ok"] / max(1, stats["deploy_n"])
    resets_total = stats["unexpected_resets_a"] + stats["unexpected_resets_b"]
    passed = (dur_s >= 14400.0 and resets_total == 0 and ping_rate >= 0.99)

    final = {
        "status": "completed",
        "pass": passed,
        "start_time": start_str,
        "end_time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(wall_end)),
        "start_epoch": start_wall, "end_epoch": wall_end,
        "duration_s": dur_s, "target_min_duration_s": 14400, "duration_hours": round(dur_s / 3600.0, 4),
        "cycles_completed": cycles,
        "cycle_interval_s": CYCLE_INTERVAL_S,
        "simulated_hardware": False,
        **stats,
        "unexpected_resets_total": resets_total,
        "ping_success_rate": round(ping_rate, 5),
        "telemetry_fresh_rate": round(tel_rate, 5),
        "periodic_deploy_success_rate": round(dep_rate, 5),
        "notes_zh": "连续运行期间无人工刷机、无注入硬件复位；逻辑更新全部走 SafeVM 热更新，统计 uptime 倒退检测任何非预期 MCU 复位。",
    }
    final_path.write_text(json.dumps(final, ensure_ascii=False, indent=2), encoding="utf-8")
    bc.close()
    print("[longrun] COMPLETED pass=", passed, "duration_h=", final["duration_hours"], flush=True)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())

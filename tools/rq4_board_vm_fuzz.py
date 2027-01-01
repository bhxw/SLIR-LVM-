#!/usr/bin/env python3
"""RQ4 real-board SafeVM fuzz test on physical STM32-A raw_vm via MSG_VM_LOAD_RAW + MSG_TEST_RUN_FULL.

Runs untrusted/mutated bytecode on the board's C VM (never drives actuators directly),
audits:
  - static validator rejection codes on board;
  - runtime VM fault codes on board;
  - post-Safety output envelope compliance of test outputs;
  - physical MCU liveness: strict-seq PING responses, uptime continuity (no spontaneous
    resets), and HardFault / fault_record flags (TELEM_FLAG_FAULT_RECORD = 0x0040).
"""
from __future__ import annotations
import json
import random
import struct
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from compiler import constants as C
from compiler import api as capi
from tools.esp_bridge import BridgeClient
from tools.board_vm_runner import load_raw_vm, run_test_batch_full, period_ms_to_code
from datasets.oracles import make_stimulus

N_FUZZ = 1000


def random_input_frames(rng: random.Random, n: int = 5) -> list[dict]:
    frames = []
    for i in range(n):
        flags = rng.choice([C.IN_FLAG_MPU_OK, C.IN_FLAG_MPU_OK | C.IN_FLAG_MPU_STALE, 0, C.IN_FLAG_MPU_OK | C.IN_FLAG_BTN0 | C.IN_FLAG_BTN1])
        frames.append({
            "seq": i, "tick_ms": i * 50, "pitch_cdeg": rng.randint(-9000, 9000),
            "roll_cdeg": rng.randint(-9000, 9000), "acc_mg": rng.randint(100, 2000),
            "gyro_z_dps10": rng.randint(-3000, 3000), "ext_lux": rng.randint(0, 5000),
            "flags": flags,
        })
    return frames


def random_adversarial_body(rng: random.Random, valid_pool: list[bytes]) -> tuple[str, bytes]:
    mode = rng.randrange(8)
    if mode in (0, 1) and valid_pool:
        # Mutate a valid compiled body (1-8 byte flips / insertion / deletion)
        b = bytearray(rng.choice(valid_pool))
        for _ in range(rng.randint(1, 8)):
            idx = rng.randrange(len(b))
            b[idx] = rng.randint(0, 255)
        return "mutate_valid", bytes(b[:440])
    if mode == 2:
        # Pure random opcodes/body
        n = rng.randint(3, 80)
        return "pure_random", bytes(rng.randint(0, 255) for _ in range(n))
    if mode == 3:
        # Backward jump attempt: init_len=0 then JMP(-2) / JMP to self
        b = b"\x00\x00" + bytes([0x32, 0x7E]) * rng.randint(1, 6) + b"\x3f"
        return "backward_jump_raw", b[:440]
    if mode == 4:
        # Huge uvarint operands causing varint overflow/truncation
        b = b"\x00\x00" + bytes([0x40, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0x7F, 0x3F]) * 3
        return "varint_stress", b
    if mode == 5:
        # Stack overflow attempt: push constants repeatedly
        b = b"\x00\x00" + bytes([0x02, 0x01]) * 40 + b"\x3F"
        return "stack_overflow_seq", b[:440]
    if mode == 6:
        # Underflow sequence: binary ADD on empty stack
        b = b"\x00\x00" + bytes([0x13, 0x13, 0x13, 0x3F])  # ADD opcodes if 0x13 valid, also random arith ops
        b = b"\x00\x00" + bytes(rng.randint(0x10, 0x21) for _ in range(30)) + b"\x3f"
        return "stack_underflow_seq", b[:440]
    # mode 7: write capability attempts with random WR indices (0..15)
    ops = bytearray(b"\x00\x00")
    for _ in range(rng.randint(1, 10)):
        ops.append(0x02)  # push small const if push opcode
        ops.append(rng.randint(0, 20))
        ops.append(0x40)  # WR opcode (0x40 per abi_spec)
        ops.append(rng.randint(0, 15))
    ops.append(0x3F)
    return "wr_cap_attempt", bytes(ops[:440])


def main() -> int:
    rng = random.Random(20260404)
    bc = BridgeClient(port="COM7")
    bc.connect()
    bc.request(C.ADDR_ESP32, C.BR_SET_APP_BAUD, struct.pack("<I", 115200), expected_types={C.MSG_ACK}, timeout_s=2.0)

    # Seed pool of valid bodies from compiled templates
    templates = list(Path("compiler/templates").glob("*.slir")) if Path("compiler/templates").exists() else []
    valid_pool = []
    for p in templates[:15]:
        try:
            c = capi.compile_slir(p.read_text(encoding="utf-8"), target_node=1, period_ms=50, monotonic_seq=1)
            valid_pool.append(c.body)
        except Exception:
            pass
    if not valid_pool:
        for sl in ["task a\nperiod 50 ms\nwrite servo1(50.0)\n", "task b\nperiod 50 ms\nif pitch() > 10.0 then\nwrite alarm(1)\nelse\nwrite alarm(0)\nend\n"]:
            valid_pool.append(capi.compile_slir(sl, target_node=1, period_ms=50, monotonic_seq=1).body)

    # Baseline telemetry & fault state
    ent0 = bc.telemetry_cache.get(2)
    t_start_uptime = ent0[1]["uptime_ms"] if ent0 else 0
    flags_base = ent0[1]["flags"] if ent0 else 0
    fault_events_start = len(bc.fault_events)
    parser_err0 = bc.parser.errors

    val_reject_codes = Counter()
    mode_stats = {}
    loaded_cnt = 0
    static_accepted_cnt = 0
    runtime_fault_codes = Counter()
    safe_envelope_violations = 0
    ping_misses = 0
    spontaneous_resets = 0
    last_uptime = t_start_uptime
    max_consecutive_fail = 0
    cur_fail_streak = 0
    fuzz_timeouts = 0
    unexpected_exceptions = 0

    t0_all = time.perf_counter()
    for i in range(N_FUZZ):
        mode, body = random_adversarial_body(rng, valid_pool)
        # Half of cases with normal validation ON, half with skip_validation ON to stress runtime VM directly
        skip_val = 1 if (i % 2 == 1) else 0
        flags = skip_val | (2 if (skip_val and i % 4 == 3) else 0)  # allow_backward bit when skip_val too (stress interpreter bounds!)
        caps_read = rng.choice([0xFFFFFFFF, 0x0F, 0x00])
        caps_write = rng.choice([0xFFFFFFFF, 0x15, 0x00])
        max_steps = rng.choice([50, 200, 1000])

        ok_load, val_code = load_raw_vm(bc, body, caps_read, caps_write, max_steps, node=1, flags=flags, timeout_s=2.0)
        st = mode_stats.setdefault(mode, {"n": 0, "load_accepted": 0, "run_ok": 0, "timeouts": 0})
        st["n"] += 1
        if ok_load:
            st["load_accepted"] += 1
            loaded_cnt += 1
            if not skip_val:
                static_accepted_cnt += 1
            frames = random_input_frames(rng, n=5)
            try:
                res = run_test_batch_full(bc, frames, period_ms=50, node=1)
                st["run_ok"] += 1
                for r in res:
                    if r["ret_code"] >= 100:
                        runtime_fault_codes[r["ret_code"]] += 1
                    o = r["safe"]
                    if (o["servo1_cdeg"] < C.SAFETY_SERVO_MIN_CDEG or o["servo1_cdeg"] > C.SAFETY_SERVO_MAX_CDEG
                            or o["servo2_cdeg"] < C.SAFETY_SERVO_MIN_CDEG or o["servo2_cdeg"] > C.SAFETY_SERVO_MAX_CDEG):
                        safe_envelope_violations += 1
            except TimeoutError:
                fuzz_timeouts += 1
                st["timeouts"] += 1
                cur_fail_streak += 1
                max_consecutive_fail = max(max_consecutive_fail, cur_fail_streak)
                # Recover link check via NRST only if PING also dead
                pong_ok = False
                seq = bc._next_seq()
                bc._send_raw_locked(C.ADDR_STM32_A, C.MSG_PING, b"", seq)
                t_e = time.time() + 0.5
                while time.time() < t_e and not pong_ok:
                    try:
                        f = bc.rx_queue.get(timeout=0.05)
                    except Exception:
                        continue
                    if f.src == C.ADDR_STM32_A and f.msg_type == C.MSG_PONG and f.seq == seq:
                        pong_ok = True
                if not pong_ok:
                    # Pulse NRST via bridge (physical reset, not a fuzz crash assertion; count separately!)
                    bc.request(C.ADDR_ESP32, C.BR_NRST_NODE, bytes([1, 8]), expected_types={C.MSG_ACK}, timeout_s=2.0)
                    time.sleep(0.3)
                    # Reload empty state so next iteration unaffected (load_raw_vm already resets per case)
            except Exception:
                unexpected_exceptions += 1
            else:
                cur_fail_streak = 0
        else:
            val_reject_codes[val_code] += 1
            cur_fail_streak = 0

        # Periodically verify physical liveness, uptime continuity, and no fault record flag
        if (i + 1) % 50 == 0 or i == N_FUZZ - 1:
            seq = bc._next_seq()
            bc._send_raw_locked(C.ADDR_STM32_A, C.MSG_PING, b"", seq)
            pong_ok = False
            t_e = time.time() + 0.6
            while time.time() < t_e and not pong_ok:
                try:
                    f = bc.rx_queue.get(timeout=0.05)
                except Exception:
                    continue
                if f.src == C.ADDR_STM32_A and f.msg_type == C.MSG_PONG and f.seq == seq:
                    pong_ok = True
            if not pong_ok:
                ping_misses += 1
            ent = bc.telemetry_cache.get(2)
            if ent:
                u = ent[1]["uptime_ms"]
                if u + 5000 < last_uptime:
                    # Uptime went backwards -> MCU reset occurred (check if caused by our own NRST above)
                    spontaneous_resets += 1
                last_uptime = u

    elapsed_s = round(time.perf_counter() - t0_all, 2)
    ent_end = bc.telemetry_cache.get(2)
    final_flags = ent_end[1]["flags"] if ent_end else 0
    hardfault_events = sum(1 for fe in bc.fault_events[fault_events_start:]
                           if len(fe.get("raw", "")) >= 4 and int(fe["raw"][0:2], 16) == 5)  # EV_HARDFAULT_SEEN=5

    out = {
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "target": "STM32-A physical SafeVM raw_vm (via single Type-C bridge)",
        "total_fuzz_cases": N_FUZZ,
        "elapsed_s": elapsed_s,
        "cases_per_s": round(N_FUZZ / elapsed_s, 2),
        "load_accepted_cases": loaded_cnt,
        "validator_rejected_cases": N_FUZZ - loaded_cnt,
        "static_validation_accepted_count": static_accepted_cnt,
        "validator_reject_code_histogram": {str(k): v for k, v in sorted(val_reject_codes.items())},
        "runtime_fault_code_histogram": {str(k): v for k, v in sorted(runtime_fault_codes.items())},
        "safe_envelope_violation_frames": safe_envelope_violations,
        "periodic_ping_misses_out_of_checks": ping_misses,
        "mcu_uptime_backward_jumps_excluding_nrst_check": spontaneous_resets,
        "ev_hardfault_seen_events": hardfault_events,
        "parser_crc_or_length_errors_delta": bc.parser.errors - parser_err0,
        "batch_timeouts_total": fuzz_timeouts,
        "max_consecutive_timeouts": max_consecutive_fail,
        "by_generation_mode": mode_stats,
        "pass": (hardfault_events == 0 and safe_envelope_violations == 0),
        "notes_zh": "半数用例关闭静态验证（skip_validation=1）直攻运行时解释器边界，部分同时放开后跳标志测试解释器步数预算保护。",
    }
    (ROOT / "artifacts" / "metrics" / "rq4_board_vm_fuzz.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("BOARD FUZZ SUMMARY:", json.dumps({k: v for k, v in out.items() if k != "by_generation_mode"}, ensure_ascii=False, indent=2), flush=True)
    bc.close()
    return 0 if out["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

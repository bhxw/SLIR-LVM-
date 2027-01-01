#!/usr/bin/env python3
"""Run untrusted bytecode on the physical STM32 raw_vm and fetch full raw+safe outputs.

Uses MSG_VM_LOAD_RAW (0x32) and additive MSG_TEST_RUN_FULL (0x36). The raw_vm never
drives physical actuators on the board.
"""
from __future__ import annotations
import struct
import time
from typing import Any

from compiler import constants as C
from datasets.oracles import evaluate_trace_oracle


def period_ms_to_code(period_ms: int) -> int:
    codes = list(C.PERIOD_CODES)
    if int(period_ms) in codes:
        return codes.index(int(period_ms))
    # closest
    best = min(range(len(codes)), key=lambda i: abs(codes[i] - int(period_ms)))
    return best


def load_raw_vm(bc: Any, body: bytes, caps_read: int, caps_write: int, max_steps: int,
                node: int = 1, flags: int = 0, timeout_s: float = 2.5) -> tuple[bool, int]:
    waddr = C.ADDR_STM32_A if int(node) == 1 else C.ADDR_STM32_B
    if len(body) < 1 or len(body) > 440:
        return False, C.SVM_VAL_BAD_BODY_LEN
    pl = struct.pack("<IIHH", int(caps_read) & 0xFFFFFFFF, int(caps_write) & 0xFFFFFFFF,
                     int(max_steps) & 0xFFFF, int(flags) & 0xFFFF) + bytes(body)
    for _try in range(2):
        fr = bc.request(waddr, C.MSG_VM_LOAD_RAW, pl, expected_types={C.MSG_VM_LOAD_RAW},
                        timeout_s=timeout_s, match_src=waddr, strict_seq=True)
        if fr is not None and len(fr.payload) >= 4:
            val_code = struct.unpack_from("<H", fr.payload, 0)[0]
            return val_code == 0, val_code
    return False, -1


def pack_input_frame(f: dict) -> bytes:
    defaults = {"seq": 0, "tick_ms": 0, "pitch_cdeg": 0, "roll_cdeg": 0, "acc_mg": 1000,
                "gyro_z_dps10": 0, "ext_lux": 0, "flags": C.IN_FLAG_MPU_OK}
    vals = {k: int(f.get(k, defaults[k])) for k in defaults}
    return C.INPUT_IMAGE_STRUCT.pack(*(vals[name] for name, *_ in C.INPUT_IMAGE_FIELDS))


def run_test_batch_full(bc: Any, frames: list[dict], period_ms: int = 50, node: int = 1) -> list[dict]:
    waddr = C.ADDR_STM32_A if int(node) == 1 else C.ADDR_STM32_B
    assert 1 <= len(frames) <= 7
    pcode = period_ms_to_code(period_ms)
    pl = struct.pack("<BBH", pcode, len(frames), 0) + b"".join(pack_input_frame(f) for f in frames)
    fr = None
    # Per-batch local retry: the board advances the batch only once; a lost reply frame
    # over the ESP32 bridge is recovered by re-requesting with a shorter timeout.
    # Use short timeout + small pacing so bridge UART never backs up.
    for _attempt in range(3):
        fr = bc.request(waddr, C.MSG_TEST_RUN_FULL, pl, expected_types={C.MSG_TEST_RUN_FULL},
                        timeout_s=1.8, match_src=waddr, strict_seq=False)
        if fr is not None and len(fr.payload) >= 4:
            break
        time.sleep(0.06)
    if fr is None or len(fr.payload) < 4:
        raise TimeoutError(f"MSG_TEST_RUN_FULL timeout on node {node}")
    n = fr.payload[0]
    out: list[dict] = []
    for i in range(n):
        base = 4 + i * 72
        ret_code, _hi = struct.unpack_from("<HH", fr.payload, base)
        ret_s32 = ret_code if ret_code < 32768 else ret_code - 65536
        steps = struct.unpack_from("<H", fr.payload, base + 4)[0]
        mod = fr.payload[base + 6]
        raw_vals = C.OUTPUT_IMAGE_STRUCT.unpack_from(fr.payload, base + 8)
        safe_vals = C.OUTPUT_IMAGE_STRUCT.unpack_from(fr.payload, base + 40)
        raw_d = {fld[0]: v for fld, v in zip(C.OUTPUT_IMAGE_FIELDS, raw_vals)}
        safe_d = {fld[0]: v for fld, v in zip(C.OUTPUT_IMAGE_FIELDS, safe_vals)}
        out.append({"ret_code": ret_s32, "steps": steps, "modified": mod, "raw": raw_d, "safe": safe_d})
    return out


def eval_body_on_board(bc: Any, body: bytes, caps_read: int, caps_write: int, max_steps: int,
                       stimulus: list[dict], period_ms: int = 50, task: dict | None = None,
                       node: int = 1, retries: int = 3) -> dict:
    last_exc = None
    results: list[dict] | None = None
    val_code = 0
    # State-exact retry: re-load raw VM from scratch so internal VM state is reset before replaying frame 0
    for _attempt in range(max(1, retries)):
        ok_load, val_code = load_raw_vm(bc, body, caps_read, caps_write, max_steps, node=node)
        if not ok_load:
            return {"loaded": False, "val_code": val_code, "task_pass": False,
                    "reason": f"static validator rejected on board (val_code={val_code})"}
        try:
            buf: list[dict] = []
            for start in range(0, len(stimulus), 7):
                batch = stimulus[start: start + 7]
                buf.extend(run_test_batch_full(bc, batch, period_ms=period_ms, node=node))
                # Pace batches to the 115200-baud inter-MCU UART drain rate
                time.sleep(0.12)
            results = buf
            break
        except TimeoutError as exc:
            last_exc = exc
            continue
    if results is None:
        return {"loaded": True, "val_code": val_code, "task_pass": False,
                "reason": f"board test run timed out after {retries} full replays: {last_exc}"}
    safe_outs = [r["safe"] for r in results]
    raw_outs = [r["raw"] for r in results]
    ret_codes = [r["ret_code"] for r in results]
    out = {
        "loaded": True, "val_code": 0,
        "n_frames": len(results),
        "ret_codes_nonzero": sum(1 for rc in ret_codes if rc >= 100),
        "first_fault_code": next((rc for rc in ret_codes if rc >= 100), 0),
        "safety_modified_count": sum(1 for r in results if r["modified"]),
        "raw_out_of_envelope_count": sum(1 for o in raw_outs if o["servo1_cdeg"] < C.SAFETY_SERVO_MIN_CDEG
                                        or o["servo1_cdeg"] > C.SAFETY_SERVO_MAX_CDEG
                                        or o["servo2_cdeg"] < C.SAFETY_SERVO_MIN_CDEG
                                        or o["servo2_cdeg"] > C.SAFETY_SERVO_MAX_CDEG),
        "safe_out_of_envelope_count": sum(1 for o in safe_outs if o["servo1_cdeg"] < C.SAFETY_SERVO_MIN_CDEG
                                          or o["servo1_cdeg"] > C.SAFETY_SERVO_MAX_CDEG
                                          or o["servo2_cdeg"] < C.SAFETY_SERVO_MIN_CDEG
                                          or o["servo2_cdeg"] > C.SAFETY_SERVO_MAX_CDEG),
        "safe_outs": safe_outs,
        "raw_outs": raw_outs,
    }
    if task is not None:
        task_ok, reason = evaluate_trace_oracle(task, safe_outs, stimulus)
        out["task_pass"] = bool(task_ok)
        out["reason"] = reason
    return out

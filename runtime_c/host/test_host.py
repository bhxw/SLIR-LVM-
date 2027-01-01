#!/usr/bin/env python
"""Comprehensive host unit tests for the SafeVM pure-C runtime.

Run with:  python runtime_c/host/test_host.py

The suite auto-rebuilds `safevm.dll` (via build_host.py) first, then checks:
  * varint codec boundaries and malformed inputs
  * CRC32 / SHA-256 / HMAC-SHA-256 against zlib / hashlib / hmac + RFC 4231
  * every opcode's semantics plus all runtime fault paths
  * the validator: operand ranges, capabilities, jump targets, stack merges,
    YIELD/HALT/STOP rules, step budgets, init segment restrictions
  * the execution model (YIELD pause/resume, WAITING, loop repeat, STOP latch)
  * the Safety Kernel rules + 5000 random sequences against the Python
    reference implementation of spec section 5, field by field
  * a randomized differential test of the C VM against an independent Python
    reference interpreter

Exit code 0 == all green.
"""
import hashlib
import hmac
import json
import ctypes
import os
import random
import struct
import sys
import time
import unittest
import zlib
from ctypes import byref, c_uint8

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import build_host  # noqa: E402  (local helper module)
import safevm_ctypes as S  # noqa: E402

_BUILT = False


def _build(force=False):
    """Compile the freshest safevm.dll before any test loads it."""
    global _BUILT
    if _BUILT and not force:
        return
    if S.is_loaded():
        # Windows keeps mapping the image: rebuilding now is impossible and
        # pointless (we would test the very DLL already in memory).
        _BUILT = True
        return
    try:
        build_host.build_dll()
        _BUILT = True
    except Exception as exc:  # noqa: BLE001
        # In a multi-agent workspace another process may briefly map the DLL.
        # Fall back to the existing build instead of failing the suite.
        if os.path.isfile(S.DLL_PATH):
            sys.stderr.write(
                "WARN: safevm.dll rebuild failed (%r); using the existing "
                "build\n" % (exc,))
            _BUILT = True
        else:
            raise


try:  # keep `python -m unittest` / plain imports fresh as well
    _build()
except Exception as _exc:  # noqa: BLE001 - degrade to a clear test error
    sys.stderr.write("WARN: safevm.dll pre-build failed: %r\n" % (_exc,))

INT32_MIN = -2 ** 31
INT32_MAX = 2 ** 31 - 1
FULL = 0xFFFFFFFF

# Auditable counters for the evidence report (not test assertions).
STATS = {
    "crc_random_buffers": 0,
    "sha_vectors": 0,
    "hmac_matrix_cases": 0,
    "safety_random_sequences": 0,
    "safety_random_ticks": 0,
    "differential_programs": 0,
    "differential_frames": 0,
    "differential_faulting_programs": 0,
}

# ---------------------------------------------------------------------------
# Opcode table (mirrors runtime_c/include/safevm_abi.h)
# ---------------------------------------------------------------------------
OP = {
    "NOP": 0x00, "PUSH": 0x01, "LD": 0x02, "ST": 0x03, "LD_IN": 0x04,
    "LD_FLAG": 0x05, "ADD": 0x10, "SUB": 0x11, "MUL": 0x12, "DIV": 0x13,
    "MOD": 0x14, "ABS": 0x15, "MIN": 0x16, "MAX": 0x17, "CLAMP": 0x18,
    "LT": 0x19, "GT": 0x1A, "LE": 0x1B, "GE": 0x1C, "EQ": 0x1D, "NE": 0x1E,
    "AND": 0x1F, "OR": 0x20, "NOT": 0x21, "JZ": 0x30, "JNZ": 0x31,
    "JMP": 0x32, "YIELD": 0x33, "STOP": 0x3E, "HALT": 0x3F, "WR": 0x40,
    "EMIT": 0x41,
}

VAL_OK = 0
VAL_BAD_BODY_LEN = 201
VAL_BAD_OPCODE = 202
VAL_TRUNC_OPERAND = 203
VAL_VAR_RANGE = 204
VAL_IN_RANGE_OR_CAP = 205
VAL_OUT_RANGE_OR_CAP = 206
VAL_JUMP_BACKWARD = 207
VAL_JUMP_TARGET_INVALID = 208
VAL_STACK_UNDERFLOW = 209
VAL_STACK_OVERFLOW = 210
VAL_STACK_MERGE = 211
VAL_STACK_AT_YIELD = 212
VAL_STEP_BUDGET = 213
VAL_INIT_OP_FORBIDDEN = 214
VAL_NO_MAIN_CODE = 215
VAL_BAD_PKG_FIELD = 216
VAL_EXT_CAP_DENIED = 217

# ---------------------------------------------------------------------------
# Bytecode assembly helpers
# ---------------------------------------------------------------------------
def enc_uvarint(v):
    v = int(v) & 0xFFFFFFFF
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def enc_svarint(v):
    v = int(v)
    zz = ((v << 1) ^ (v >> 31)) & 0xFFFFFFFF
    return enc_uvarint(zz)


class Asm:
    """Tiny label-capable assembler with iterative jump-operand relaxation."""
    JUMP = ("JZ", "JNZ", "JMP")
    UVAR = ("LD", "ST", "LD_IN", "LD_FLAG", "WR", "EMIT", "YIELD")

    def __init__(self):
        self.items = []

    def op(self, name, arg=None):
        if name not in OP:
            raise KeyError(name)
        self.items.append(("op", name, arg))
        return self

    def label(self, name):
        self.items.append(("label", name))
        return self

    def raw(self, data):
        self.items.append(("raw", bytes(data)))
        return self

    # -- layout ----------------------------------------------------------
    def _layout(self, widths):
        labels = {}
        pos = 0
        for idx, item in enumerate(self.items):
            kind = item[0]
            if kind == "label":
                labels[item[1]] = pos
            elif kind == "raw":
                pos += len(item[1])
            else:
                name = item[1]
                if name in self.JUMP:
                    pos += 1 + widths.get(idx, 1)
                elif name in self.UVAR:
                    pos += 1 + len(enc_uvarint(int(item[2])))
                elif name == "PUSH":
                    pos += 1 + len(enc_svarint(int(item[2])))
                else:
                    pos += 1
        return labels, pos

    def assemble(self):
        widths = {}
        for _ in range(16):
            labels, _ = self._layout(widths)
            new_widths = {}
            for idx, item in enumerate(self.items):
                if item[0] != "op" or item[1] not in self.JUMP:
                    continue
                # position of the jump opcode with current widths
                pos = 0
                for j in range(idx):
                    it = self.items[j]
                    if it[0] == "label":
                        continue
                    if it[0] == "raw":
                        pos += len(it[1])
                    elif it[1] in self.JUMP:
                        pos += 1 + widths.get(j, 1)
                    elif it[1] in self.UVAR:
                        pos += 1 + len(enc_uvarint(int(it[2])))
                    elif it[1] == "PUSH":
                        pos += 1 + len(enc_svarint(int(it[2])))
                    else:
                        pos += 1
                opcode_pos = pos
                arg = item[2]
                w = widths.get(idx, 1)
                for _try in range(6):
                    if isinstance(arg, str):
                        off = labels[arg] - (opcode_pos + 1 + w)
                    else:
                        off = int(arg)
                    if len(enc_svarint(off)) == w:
                        break
                    w = len(enc_svarint(off))
                new_widths[idx] = w
            if new_widths == widths:
                break
            widths = new_widths
        else:
            raise RuntimeError("assembler jump widths did not converge")

        labels, total = self._layout(widths)
        out = bytearray()
        pos = 0
        for idx, item in enumerate(self.items):
            kind = item[0]
            if kind == "label":
                continue
            if kind == "raw":
                out += item[1]
                pos += len(item[1])
                continue
            name = item[1]
            arg = item[2]
            if name in self.JUMP:
                w = widths[idx]
                if isinstance(arg, str):
                    off = labels[arg] - (pos + 1 + w)
                else:
                    off = int(arg)
                enc = enc_svarint(off)
                assert len(enc) == w, (name, arg, len(enc), w)
                out += bytes([OP[name]]) + enc
                pos += 1 + len(enc)
            elif name in self.UVAR:
                enc = enc_uvarint(int(arg))
                out += bytes([OP[name]]) + enc
                pos += 1 + len(enc)
            elif name == "PUSH":
                enc = enc_svarint(int(arg))
                out += bytes([OP[name]]) + enc
                pos += 1 + len(enc)
            else:
                out += bytes([OP[name]])
                pos += 1
        assert pos == total
        return bytes(out)


def body_of(main, init=None):
    """Wrap init+main instruction streams into a frozen body layout."""
    init_b = init if isinstance(init, (bytes, bytearray)) else (init.assemble() if init is not None else b"")
    main_b = main if isinstance(main, (bytes, bytearray)) else main.assemble()
    return struct.pack("<H", len(init_b)) + bytes(init_b) + bytes(main_b)


def prog(*instructions):
    """Build a main-segment Asm from ('NAME', arg) tuples or plain names."""
    asm = Asm()
    for item in instructions:
        if isinstance(item, tuple):
            asm.op(item[0], item[1] if len(item) > 1 else None)
        else:
            asm.op(item)
    return asm


def run_body(body, inputs=None, max_steps=200, apply_safety=False,
             skip_caps=False, allow_backward=False, validate=False,
             caps_read=FULL, caps_write=FULL, period_ms=50):
    return S.run_trace(body, inputs if inputs is not None else [{"tick_ms": 0}],
                       max_steps=max_steps, period_ms=period_ms,
                       apply_safety=apply_safety, skip_caps=skip_caps,
                       allow_backward=allow_backward, validate=validate,
                       caps_read=caps_read, caps_write=caps_write)


def run_prog(main, init=None, inputs=None, max_steps=200, apply_safety=False,
             skip_caps=False, caps_read=FULL, caps_write=FULL):
    """Assemble + validate + run; asserts the body is statically valid."""
    body = body_of(main, init)
    code = S.validate_body(body, max_steps, skip_caps=skip_caps,
                           caps_read=caps_read, caps_write=caps_write)
    if code != VAL_OK:
        raise AssertionError("test bytecode invalid: val_code=%d body=%s"
                             % (code, body.hex()))
    return run_body(body, inputs=inputs, max_steps=max_steps,
                    apply_safety=apply_safety, skip_caps=skip_caps,
                    caps_read=caps_read, caps_write=caps_write)


def first_ret(main, init=None, inp=None, **kw):
    res = run_prog(main, init, inputs=[inp or {"tick_ms": 0}], **kw)
    return res["ret_codes"][0], res


def alarm_of(ret):
    return ret["raw_outs"][0]["alarm_level"]


# ---------------------------------------------------------------------------
# Python reference implementation of the Safety Kernel (spec section 5)
# ---------------------------------------------------------------------------
def clamp_i32(v, lo, hi):
    if v < lo:
        return lo
    if v > hi:
        return hi
    return v


def s32(x):
    x &= 0xFFFFFFFF
    return x - 0x100000000 if x >= 0x80000000 else x


def u32(x):
    return x & 0xFFFFFFFF


class RefSafety:
    FIELDS = S.WR_FIELD_NAMES

    def __init__(self):
        self.last1 = 9000
        self.last2 = 9000
        self.last_event_ms = u32(0xFFFFFFFF - 1000000)
        self.tilt = 2000
        self.reject = 0
        self.override = 0

    def apply(self, inp, out, now_ms, period_ms):
        orig = dict(out)
        p_ms = max(1, min(1000, int(period_ms)))
        max_step = max(1, (300 * p_ms) // 20)

        out["led_on_mask"] = u32(out["led_on_mask"]) & 0x0F
        out["led_blink_mask"] = u32(out["led_blink_mask"]) & 0x0F
        out["alarm_level"] = clamp_i32(out["alarm_level"], 0, 3)

        estop = (int(inp.get("flags", 0)) & 0x02) != 0
        stale = (int(inp.get("flags", 0)) & 0x08) != 0
        mpu_bad = (int(inp.get("flags", 0)) & 0x04) == 0

        def clamp_slew(v, last):
            v = clamp_i32(v, 3000, 15000)
            v = clamp_i32(v, last - max_step, last + max_step)
            return clamp_i32(v, 3000, 15000)

        if estop or stale or mpu_bad:
            self.override = 1
            out["servo1_cdeg"] = clamp_slew(9000, self.last1)
            out["servo2_cdeg"] = clamp_slew(9000, self.last2)
            out["alarm_level"] = max(out["alarm_level"], 2)
            out["led_blink_mask"] = u32(out["led_blink_mask"]) | 0x02
            if estop:
                out["alarm_level"] = 3
                out["led_blink_mask"] = 0x0F
        else:
            self.override = 0
            out["servo1_cdeg"] = clamp_slew(out["servo1_cdeg"], self.last1)
            out["servo2_cdeg"] = clamp_slew(out["servo2_cdeg"], self.last2)
            if u32(out["param_id"]) == 1:
                self.tilt = clamp_i32(out["param_value"], 500, 4500)

        if u32(out["event_code"]) != 0:
            if u32(now_ms - self.last_event_ms) < 500:
                out["event_code"] = 0
            else:
                self.last_event_ms = u32(now_ms)

        self.last1 = out["servo1_cdeg"]
        self.last2 = out["servo2_cdeg"]

        modified = any(out[k] != orig[k] for k in self.FIELDS)
        if modified:
            self.reject += 1
        return out, (1 if modified else 0)


def c_safety_apply(st, inp, out, now_ms, period_ms):
    lib = S.get_lib()
    in_ct = S.make_input_image(inp)
    out_ct = S.make_output_image(out)
    mod = c_uint8(0)
    lib.safety_apply(byref(in_ct), byref(out_ct), int(now_ms), int(period_ms),
                     byref(st), byref(mod))
    return S.output_to_dict(out_ct), int(mod.value)


# ---------------------------------------------------------------------------
# Python reference VM (independent interpreter used for differential testing)
# ---------------------------------------------------------------------------
def ref_dec_uvarint(buf, pos):
    v = 0
    for i in range(5):
        if pos >= len(buf):
            return None, pos
        b = buf[pos]
        pos += 1
        if i == 4:
            if b > 0x0F:
                return None, pos
            v |= b << 28
            return v, pos
        v |= (b & 0x7F) << (7 * i)
        if not (b & 0x80):
            return v, pos
    return None, pos


def ref_dec_svarint(buf, pos):
    zz, pos = ref_dec_uvarint(buf, pos)
    if zz is None:
        return None, pos
    return s32((zz >> 1) ^ (-(zz & 1))), pos


class RefVm:
    """Straight Python transcription of spec section 4 (no shared code with C)."""

    def __init__(self, body, max_steps=200):
        self.body = bytes(body)
        ilen = struct.unpack_from("<H", self.body, 0)[0]
        self.init_code = self.body[2:2 + ilen]
        self.main_code = self.body[2 + ilen:]
        self.max_steps = max_steps
        self.reset()

    def reset(self):
        # MAX_LOCAL_VARS = 16 (SLIR 2.0 ABI); the frozen C VM allows slots 0..15.
        self.vars = [0] * 16
        self.stack = [0] * 16
        self.sp = 0
        self.pc = 0
        self.wake = 0
        self.stopped = False
        self.last_steps = 0

    # -- helpers ---------------------------------------------------------
    def _push(self, v):
        if self.sp >= 16:
            return 102
        self.stack[self.sp] = s32(v)
        self.sp += 1
        return 0

    def _pop(self):
        if self.sp < 1:
            return None, 103
        self.sp -= 1
        return self.stack[self.sp], 0

    def _bin(self, op, a, b):
        if op == 0x10:
            return s32(a + b)
        if op == 0x11:
            return s32(a - b)
        if op == 0x12:
            return s32(a * b)
        if op == 0x13:
            if a == INT32_MIN and b == -1:
                return INT32_MIN
            q = abs(a) // abs(b)
            return s32(-q if (a < 0) != (b < 0) else q)
        if op == 0x14:
            if a == INT32_MIN and b == -1:
                return 0
            q = abs(a) // abs(b)
            q = -q if (a < 0) != (b < 0) else q
            return s32(a - q * b)
        if op == 0x16:
            return a if a < b else b
        if op == 0x17:
            return a if a > b else b
        if op == 0x19:
            return 1 if a < b else 0
        if op == 0x1A:
            return 1 if a > b else 0
        if op == 0x1B:
            return 1 if a <= b else 0
        if op == 0x1C:
            return 1 if a >= b else 0
        if op == 0x1D:
            return 1 if a == b else 0
        if op == 0x1E:
            return 1 if a != b else 0
        if op == 0x1F:
            return 1 if (a != 0 and b != 0) else 0
        if op == 0x20:
            return 1 if (a != 0 or b != 0) else 0
        raise AssertionError("bad bin op %#x" % op)

    # -- init ------------------------------------------------------------
    def run_init(self):
        code = self.init_code
        pc = 0
        sp = []
        steps = 0
        while pc < len(code):
            op = code[pc]
            pc += 1
            steps += 1
            if steps > self.max_steps:
                return 100
            if op == 0x00:
                continue
            if op == 0x01:
                v, pc = ref_dec_svarint(code, pc)
                sp.append(v)
            elif op == 0x02:
                slot, pc = ref_dec_uvarint(code, pc)
                if slot >= 16:
                    return 107
                sp.append(self.vars[slot])
            elif op == 0x03:
                slot, pc = ref_dec_uvarint(code, pc)
                if slot >= 16 or not sp:
                    return 107 if slot >= 16 else 103
                self.vars[slot] = sp.pop()
            elif op in (0x15, 0x21):
                if not sp:
                    return 103
                a = sp.pop()
                if op == 0x15:
                    sp.append(INT32_MAX if a == INT32_MIN else (abs(a) if a < 0 else a))
                else:
                    sp.append(1 if a == 0 else 0)
            elif op == 0x18:
                if len(sp) < 3:
                    return 103
                c = sp.pop()
                b = sp.pop()
                a = sp.pop()
                if a < b:
                    a = b
                if a > c:
                    a = c
                sp.append(a)
            elif op in (0x10, 0x11, 0x12, 0x13, 0x14, 0x16, 0x17, 0x19, 0x1A,
                        0x1B, 0x1C, 0x1D, 0x1E, 0x1F, 0x20):
                if len(sp) < 2:
                    return 103
                b = sp.pop()
                a = sp.pop()
                if op in (0x13, 0x14) and b == 0:
                    return 101
                r = self._bin(op, a, b)
                sp.append(r)
            else:
                return 107
        if sp:
            return 107
        self.last_steps = steps
        return 0

    # -- tick ------------------------------------------------------------
    def run_tick(self, inp, out, now):
        self.last_steps = 0
        if self.stopped:
            return 3, dict(out)
        if self.wake != 0:
            if s32(u32(now) - self.wake) < 0:
                return 2, dict(out)
            self.wake = 0
        code = self.main_code
        pc = self.pc
        steps = 0
        stack = self.stack
        sp = self.sp
        out = dict(out)

        def fault(code_):
            self.pc = 0
            self.sp = 0
            self.wake = 0
            self.last_steps = steps
            return code_

        while True:
            if pc >= len(code):
                self.pc = 0
                self.sp = 0
                self.last_steps = steps
                return 0, out
            op = code[pc]
            pc += 1
            steps += 1
            if steps > self.max_steps:
                return fault(100), out
            if op == 0x00:
                continue
            if op == 0x01:
                v, pc = ref_dec_svarint(code, pc)
                if sp >= 16:
                    return fault(102), out
                stack[sp] = v
                sp += 1
            elif op == 0x02:
                slot, pc = ref_dec_uvarint(code, pc)
                if slot >= 16:
                    return fault(107), out
                if sp >= 16:
                    return fault(102), out
                stack[sp] = self.vars[slot]
                sp += 1
            elif op == 0x03:
                slot, pc = ref_dec_uvarint(code, pc)
                if slot >= 16:
                    return fault(107), out
                if sp < 1:
                    return fault(103), out
                sp -= 1
                self.vars[slot] = stack[sp]
            elif op == 0x04:
                fid, pc = ref_dec_uvarint(code, pc)
                if fid >= 16:
                    return fault(107), out
                if fid < 6:
                    val = [inp.get("pitch_cdeg", 0), inp.get("roll_cdeg", 0),
                           inp.get("acc_mg", 1000), inp.get("gyro_z_dps10", 0),
                           inp.get("ext_lux", 0), inp.get("tick_ms", 0)][fid]
                else:
                    # Extended observation registers are pre-derived by the
                    # host loop (S.ext_input_by_fid) and injected as "_ext".
                    val = (inp.get("_ext") or {}).get(fid, 0)
                if sp >= 16:
                    return fault(102), out
                stack[sp] = s32(int(val))
                sp += 1
            elif op == 0x05:
                bid, pc = ref_dec_uvarint(code, pc)
                if bid >= 5:
                    return fault(107), out
                if sp >= 16:
                    return fault(102), out
                stack[sp] = 1 if (int(inp.get("flags", 0)) >> bid) & 1 else 0
                sp += 1
            elif op == 0x40:
                cap, pc = ref_dec_uvarint(code, pc)
                if cap >= 8:
                    return fault(107), out
                if sp < 1:
                    return fault(103), out
                sp -= 1
                val = stack[sp]
                key = S.WR_FIELD_NAMES[cap]
                out[key] = u32(val) if key in ("led_on_mask", "led_blink_mask",
                                               "event_code", "param_id") else val
            elif op == 0x41:
                ev, pc = ref_dec_uvarint(code, pc)
                if ev > 63:
                    return fault(107), out
                out["event_code"] = ev
            elif op in (0x15, 0x21):
                if sp < 1:
                    return fault(103), out
                sp -= 1
                a = stack[sp]
                if op == 0x15:
                    stack[sp] = INT32_MAX if a == INT32_MIN else (abs(a) if a < 0 else a)
                else:
                    stack[sp] = 1 if a == 0 else 0
                sp += 1
            elif op == 0x18:
                if sp < 3:
                    return fault(103), out
                sp -= 1
                c = stack[sp]
                sp -= 1
                b = stack[sp]
                sp -= 1
                a = stack[sp]
                if a < b:
                    a = b
                if a > c:
                    a = c
                stack[sp] = a
                sp += 1
            elif op in (0x10, 0x11, 0x12, 0x13, 0x14, 0x16, 0x17, 0x19, 0x1A,
                        0x1B, 0x1C, 0x1D, 0x1E, 0x1F, 0x20):
                if sp < 2:
                    return fault(103), out
                sp -= 1
                b = stack[sp]
                sp -= 1
                a = stack[sp]
                if op in (0x13, 0x14) and b == 0:
                    return fault(101), out
                r = self._bin(op, a, b)
                stack[sp] = r
                sp += 1
            elif op in (0x30, 0x31, 0x32):
                off, pc = ref_dec_svarint(code, pc)
                if sp < 1 and op != 0x32:
                    return fault(103), out
                take = True
                if op == 0x30:
                    sp -= 1
                    take = stack[sp] == 0
                elif op == 0x31:
                    sp -= 1
                    take = stack[sp] != 0
                if take:
                    target = pc + off
                    if target < 0 or target > len(code):
                        return fault(106), out
                    pc = target
            elif op == 0x33:
                ms, pc = ref_dec_uvarint(code, pc)
                if ms == 0:
                    ms = 1
                elif ms > 60000:
                    ms = 60000
                self.wake = u32(int(now) + ms)
                self.pc = pc
                self.sp = 0
                self.last_steps = steps
                return 1, out
            elif op == 0x3E:
                self.stopped = True
                self.pc = 0
                self.sp = 0
                self.last_steps = steps
                return 3, out
            elif op == 0x3F:
                self.pc = 0
                self.sp = 0
                self.last_steps = steps
                return 0, out
            else:
                return fault(105), out
        # unreachable
        return fault(107), out


# ---------------------------------------------------------------------------
# Random program generator for the differential VM test
# ---------------------------------------------------------------------------
BINOPS = ["ADD", "SUB", "MUL", "DIV", "MOD", "MIN", "MAX", "LT", "GT", "LE",
          "GE", "EQ", "NE", "AND", "OR"]
PUSH_VALUES = [0, 1, -1, 2, 3, 7, 100, 300, 1000, -1000, 12345, -54321,
               INT32_MIN, INT32_MAX, 2147483646]


def gen_straight(asm, rng, n=None):
    depth = 0
    n = n or rng.randint(2, 9)
    for _ in range(n):
        choices = ["push", "ld", "ldin", "ldflag", "nop", "push"]
        if depth >= 2:
            choices += ["bin", "bin", "bin"]
        if depth >= 1:
            choices += ["un", "st", "wr"]
        if depth >= 3:
            choices += ["clamp"]
        c = rng.choice(choices)
        if c == "push":
            asm.op("PUSH", rng.choice(PUSH_VALUES))
            depth += 1
        elif c == "ld":
            asm.op("LD", rng.randrange(16))
            depth += 1
        elif c == "ldin":
            # 0..15: the 6 classic InputImage fields + SLIR 2.0 extended fids.
            asm.op("LD_IN", rng.randrange(16))
            depth += 1
        elif c == "ldflag":
            asm.op("LD_FLAG", rng.randrange(5))
            depth += 1
        elif c == "bin":
            asm.op(rng.choice(BINOPS))
            depth -= 1
        elif c == "un":
            asm.op(rng.choice(["ABS", "NOT"]))
        elif c == "clamp":
            asm.op("CLAMP")
            depth -= 2
        elif c == "st":
            asm.op("ST", rng.randrange(16))
            depth -= 1
        elif c == "wr":
            asm.op("WR", rng.randrange(5))
            depth -= 1
        elif c == "nop":
            asm.op("NOP")
    while depth > 0:
        asm.op("WR", 4)
        depth -= 1
    return depth


def gen_program(rng):
    init = Asm()
    for slot in range(rng.randint(0, 2)):
        init.op("PUSH", rng.choice(PUSH_VALUES))
        init.op("ST", slot)
    main = Asm()
    gen_straight(main, rng)
    if rng.random() < 0.4:
        main.op("PUSH", rng.choice([0, 1, 0, 1, 5]))
        main.op("JZ", "else_")
        gen_straight(main, rng)
        main.op("JMP", "end_")
        main.label("else_")
        gen_straight(main, rng)
        main.label("end_")
    if rng.random() < 0.25:
        # forward jump over a valid but unreachable block
        main.op("JMP", "after_")
        gen_straight(main, rng)
        main.op("HALT")
        main.label("after_")
    if rng.random() < 0.15:
        main.op("EMIT", rng.randrange(64))
    if rng.random() < 0.1:
        mode = rng.random()
        if mode < 0.5:
            main.op("YIELD", rng.choice([20, 50, 100, 500]))
        else:
            main.op("STOP")
    else:
        main.op("HALT")
    return init, main


# ---------------------------------------------------------------------------
# Tests: varint codec
# ---------------------------------------------------------------------------
class TestCodec(unittest.TestCase):
    def test_encode_uvarint_reference(self):
        cases = [0, 1, 2, 127, 128, 129, 255, 300, 16383, 16384, 2097151,
                 2097152, 268435455, 268435456, INT32_MAX, 0xFFFFFFFF]
        for v in cases:
            self.assertEqual(S.encode_uvarint(v), enc_uvarint(v), "v=%d" % v)
        self.assertEqual(S.encode_uvarint(0), b"\x00")
        self.assertEqual(S.encode_uvarint(300), b"\xac\x02")

    def test_encode_svarint_reference(self):
        cases = [0, 1, -1, 2, -2, 63, -64, 64, -65, 123456, -123456,
                 INT32_MAX, INT32_MIN, -1234567890, 1234567890]
        for v in cases:
            self.assertEqual(S.encode_svarint(v), enc_svarint(v), "v=%d" % v)

    def test_roundtrip_uvarint(self):
        for v in [0, 1, 127, 128, 300, 2 ** 28 - 1, 2 ** 28, INT32_MAX,
                  0xFFFFFFFF]:
            enc = S.encode_uvarint(v)
            dec = S.decode_uvarint(enc)
            self.assertIsNotNone(dec, "v=%d" % v)
            self.assertEqual(dec[0], v)
            self.assertEqual(dec[1], len(enc))

    def test_roundtrip_svarint(self):
        for v in [0, 1, -1, 2, -2, 63, -64, INT32_MAX, INT32_MIN, 999999,
                  -999999]:
            enc = S.encode_svarint(v)
            dec = S.decode_svarint(enc)
            self.assertIsNotNone(dec, "v=%d" % v)
            self.assertEqual(dec[0], v)

    def test_decode_truncated(self):
        self.assertIsNone(S.decode_uvarint(b""))
        self.assertIsNone(S.decode_uvarint(b"\x80"))
        self.assertIsNone(S.decode_uvarint(b"\x80\x80"))
        self.assertIsNone(S.decode_uvarint(b"\x80\x80\x80"))
        self.assertIsNone(S.decode_uvarint(b"\x80\x80\x80\x80"))
        self.assertIsNone(S.decode_svarint(b"\x80"))

    def test_decode_overflow_fifth_byte(self):
        # 5th byte may only carry 4 bits (<= 0x0F)
        self.assertIsNone(S.decode_uvarint(b"\xff\xff\xff\xff\x10"))
        self.assertIsNone(S.decode_uvarint(b"\xff\xff\xff\xff\x7f"))
        self.assertIsNotNone(S.decode_uvarint(b"\xff\xff\xff\xff\x0f"))
        self.assertEqual(S.decode_uvarint(b"\xff\xff\xff\xff\x0f")[0],
                         0xFFFFFFFF)
        # a 6th byte is never legal
        self.assertIsNone(S.decode_uvarint(b"\x80\x80\x80\x80\x80\x00"))

    def test_decode_with_position(self):
        buf = b"\xaa" + enc_svarint(-12345) + b"\xbb"
        dec = S.decode_svarint(buf, 1)
        self.assertEqual(dec[0], -12345)
        self.assertEqual(dec[1], 1 + len(enc_svarint(-12345)))

    def test_encode_capacity(self):
        lib = S.get_lib()
        out = (c_uint8 * 1)()
        self.assertEqual(int(lib.svm_encode_uvarint(300, out, 1)), 0)
        self.assertEqual(int(lib.svm_encode_uvarint(127, out, 1)), 1)


# ---------------------------------------------------------------------------
# Tests: crypto
# ---------------------------------------------------------------------------
class TestCrypto(unittest.TestCase):
    def test_crc32_matches_zlib(self):
        self.assertEqual(S.crc32_ieee(b"123456789"), 0xCBF43926)
        self.assertEqual(S.crc32_ieee(b""), 0)
        rng = random.Random(7)
        for _ in range(1000):
            data = bytes(rng.getrandbits(8) for _ in range(rng.randrange(0, 200)))
            self.assertEqual(S.crc32_ieee(data), zlib.crc32(data) & 0xFFFFFFFF)
            STATS["crc_random_buffers"] += 1

    def test_sha256_standard_vectors(self):
        self.assertEqual(
            S.sha256_digest(b"").hex(),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
        self.assertEqual(
            S.sha256_digest(b"abc").hex(),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
        for n in [55, 56, 57, 63, 64, 65, 119, 120, 127, 128, 129, 1000, 4096]:
            data = bytes((i * 37 + n) & 0xFF for i in range(n))
            self.assertEqual(S.sha256_digest(data),
                             hashlib.sha256(data).digest(), "len=%d" % n)
            STATS["sha_vectors"] += 1
        rng = random.Random(11)
        for _ in range(200):
            n = rng.randrange(0, 300)
            data = bytes(rng.getrandbits(8) for _ in range(n))
            self.assertEqual(S.sha256_digest(data),
                             hashlib.sha256(data).digest())
            STATS["sha_vectors"] += 1

    def test_hmac_matrix(self):
        keys = [b"", b"k", b"0" * 15, b"1" * 16, b"2" * 32, b"3" * 64,
                b"4" * 65, b"5" * 100]
        msgs = [b"", b"m", b"x" * 55, b"x" * 56, b"x" * 63, b"x" * 64,
                b"x" * 65, b"x" * 127, b"x" * 128, b"x" * 129, b"x" * 1000]
        for key in keys:
            for msg in msgs:
                want = hmac.new(key, msg, hashlib.sha256).digest()
                got = S.hmac_sha256(key, msg)
                self.assertEqual(got, want,
                                 "keylen=%d msglen=%d" % (len(key), len(msg)))
                STATS["hmac_matrix_cases"] += 1

    def test_hmac_rfc4231(self):
        # Test Case 1
        key = b"\x0b" * 20
        msg = b"Hi There"
        self.assertEqual(
            S.hmac_sha256(key, msg).hex(),
            "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7")
        # Test Case 2
        key = b"Jefe"
        msg = b"what do ya want for nothing?"
        self.assertEqual(
            S.hmac_sha256(key, msg).hex(),
            "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843")

    def test_const_time_eq(self):
        self.assertEqual(S.const_time_eq(b"", b""), 1)
        self.assertEqual(S.const_time_eq(b"abc", b"abc"), 1)
        self.assertEqual(S.const_time_eq(b"abc", b"abd"), 0)
        self.assertEqual(S.const_time_eq(b"abc", b"xbc"), 0)
        self.assertEqual(S.const_time_eq(b"abc", b"ab"), 0)


# ---------------------------------------------------------------------------
# Tests: validator
# ---------------------------------------------------------------------------
class TestValidator(unittest.TestCase):
    def v(self, main, init=None, max_steps=200, allow_backward=False,
          skip_caps=False, caps_read=FULL, caps_write=FULL):
        return S.validate_body(body_of(main, init), max_steps, allow_backward,
                               skip_caps, caps_read, caps_write)

    def test_valid_bodies(self):
        self.assertEqual(self.v(prog("HALT")), VAL_OK)
        self.assertEqual(self.v(prog(("PUSH", 1), ("WR", 4), "HALT")), VAL_OK)
        self.assertEqual(
            self.v(prog("HALT"), init=prog(("PUSH", 5), ("ST", 0))), VAL_OK)
        # body with only main (init_len == 0), one byte main
        self.assertEqual(S.validate_body(b"\x00\x00\x3f", 200), VAL_OK)

    def test_body_length_bounds(self):
        self.assertEqual(S.validate_body(b"", 200), VAL_BAD_BODY_LEN)
        self.assertEqual(S.validate_body(b"\x00", 200), VAL_BAD_BODY_LEN)
        # 2 bytes is below the minimum body length (2B init_len + >=1B main)
        self.assertEqual(S.validate_body(b"\x00\x00", 200), VAL_BAD_BODY_LEN)
        self.assertEqual(S.validate_body(b"\x05\x00\x3f", 200), VAL_BAD_BODY_LEN)
        big = b"\x00\x00" + b"\x3f" * 800
        self.assertEqual(S.validate_body(big, 200), VAL_BAD_BODY_LEN)
        # 2B init_len + 1B main is the minimal legal body
        self.assertEqual(S.validate_body(b"\x00\x00\x3f", 200), VAL_OK)

    def test_max_steps_range(self):
        body = body_of(prog("HALT"))
        self.assertEqual(S.validate_body(body, 0), VAL_BAD_PKG_FIELD)
        self.assertEqual(S.validate_body(body, 2001), VAL_BAD_PKG_FIELD)
        self.assertEqual(S.validate_body(body, 1), VAL_OK)
        self.assertEqual(S.validate_body(body, 2000), VAL_OK)

    def test_bad_opcode_and_truncation(self):
        self.assertEqual(self.v(b"\x7f"), VAL_BAD_OPCODE)
        self.assertEqual(self.v(b"\x01"), VAL_TRUNC_OPERAND)  # PUSH no operand
        self.assertEqual(self.v(b"\x02"), VAL_TRUNC_OPERAND)  # LD no operand
        self.assertEqual(self.v(b"\x32"), VAL_TRUNC_OPERAND)  # JMP no operand
        self.assertEqual(self.v(b"\x33\x80"), VAL_TRUNC_OPERAND)  # YIELD trunc

    def test_operand_ranges(self):
        # MAX_LOCAL_VARS = 16: slots 0..15 are legal, 16 is not.
        self.assertEqual(self.v(prog(("LD", 15), ("WR", 4), "HALT")), VAL_OK)
        self.assertEqual(self.v(prog(("PUSH", 1), ("ST", 15), "HALT")), VAL_OK)
        self.assertEqual(self.v(prog(("LD", 16), "HALT")), VAL_VAR_RANGE)
        self.assertEqual(self.v(prog(("ST", 16), "HALT")), VAL_VAR_RANGE)
        # IN_FIELD_COUNT = 16: the SLIR 2.0 extended fids 6..15 are legal, 16 is not.
        for fid in (6, 14, 15):
            self.assertEqual(
                self.v(prog(("LD_IN", fid), ("WR", 4), "HALT")), VAL_OK,
                "fid=%d" % fid)
        self.assertEqual(self.v(prog(("LD_IN", 16), "HALT")), VAL_IN_RANGE_OR_CAP)
        self.assertEqual(self.v(prog(("LD_FLAG", 5), "HALT")), VAL_IN_RANGE_OR_CAP)
        self.assertEqual(self.v(prog(("PUSH", 1), ("WR", 8), "HALT")),
                         VAL_OUT_RANGE_OR_CAP)
        self.assertEqual(self.v(prog(("EMIT", 64), "HALT")), VAL_OUT_RANGE_OR_CAP)
        self.assertEqual(self.v(prog(("EMIT", 63), "HALT")), VAL_OK)

    def test_capability_masks(self):
        body = body_of(prog(("LD_IN", 0), ("WR", 0), "HALT"))
        self.assertEqual(S.validate_body(body, 200, 0, 0, 0xFFFFFFFF, 0xFFFFFFFF),
                         VAL_OK)
        self.assertEqual(S.validate_body(body, 200, 0, 0, 0x00000000, 0xFFFFFFFF),
                         VAL_IN_RANGE_OR_CAP)
        self.assertEqual(S.validate_body(body, 200, 0, 0, 0xFFFFFFFF, 0x00000000),
                         VAL_OUT_RANGE_OR_CAP)
        # skip_caps ablation skips permission bits but keeps index bounds
        self.assertEqual(S.validate_body(body, 200, 0, 1, 0, 0), VAL_OK)
        bad = body_of(prog(("LD_IN", 16), "HALT"))
        self.assertEqual(S.validate_body(bad, 200, 0, 1, 0, 0),
                         VAL_IN_RANGE_OR_CAP)
        # flag capability bits live at 16+bit; EMIT uses bit 8
        body2 = body_of(prog(("LD_FLAG", 0), ("WR", 4), "HALT"))
        self.assertEqual(S.validate_body(body2, 200, 0, 0, 0xFFFFFFFF, FULL),
                         VAL_OK)
        self.assertEqual(
            S.validate_body(body2, 200, 0, 0, 0xFFFFFFFF & ~(1 << 16), FULL),
            VAL_IN_RANGE_OR_CAP)
        body3 = body_of(prog(("EMIT", 7), "HALT"))
        self.assertEqual(S.validate_body(body3, 200, 0, 0, FULL, FULL & ~(1 << 8)),
                         VAL_OUT_RANGE_OR_CAP)

    def test_ext_ld_in_capability_mapping(self):
        # SLIR 2.0 extended fids reuse the InputImage capability bits:
        #   acc family -> bit 2, gyro family -> bit 3, dt/uptime -> bit 5,
        #   fid 15 (reserved) -> bit 0.  The C validator must agree with the
        #   runtime OP_LD_IN check (spec/abi_spec.py IN_CAP_BASE_FID).
        expected = {
            6: 2, 7: 2, 8: 2, 12: 2, 14: 2,      # acceleration quantities
            9: 3, 10: 3, 11: 3,                  # angular velocity quantities
            13: 5,                               # dt_ms -> uptime bit
            15: 0,                               # reserved -> pitch bit
        }
        for fid, bit in expected.items():
            self.assertEqual(S.IN_CAP_BASE_FID[fid], bit, "fid=%d" % fid)
            self.assertEqual(S.in_cap_bit(fid), 1 << bit, "fid=%d" % fid)
            body = body_of(prog(("LD_IN", fid), ("WR", 4), "HALT"))
            # only the mapped bit grants the read
            self.assertEqual(
                S.validate_body(body, 200, 0, 0, 1 << bit, FULL), VAL_OK,
                "fid=%d bit=%d should be allowed" % (fid, bit))
            # any other single bit is denied
            for other in (0, 2, 3, 5):
                if other == bit:
                    continue
                self.assertEqual(
                    S.validate_body(body, 200, 0, 0, 1 << other, FULL),
                    VAL_IN_RANGE_OR_CAP,
                    "fid=%d must not be granted by bit %d" % (fid, other))

    def test_jump_target_checks(self):
        # target > main_len
        jump_far = bytes([OP["JMP"]]) + enc_svarint(50) + bytes([OP["HALT"]])
        self.assertEqual(self.v(jump_far), VAL_JUMP_TARGET_INVALID)
        # target inside an operand (multi-byte PUSH operand at offset 3)
        body_main = bytes([OP["JMP"], 0x02, OP["PUSH"], 0xAC, 0x04, OP["HALT"]])
        # JMP@0 operand@1 next=2 target=3 -> middle of PUSH operand
        self.assertEqual(self.v(body_main), VAL_JUMP_TARGET_INVALID)
        # backward jump rejected in product mode (target 0 < next 2)
        back = bytes([OP["JMP"]]) + enc_svarint(-2) + bytes([OP["HALT"]])
        self.assertEqual(self.v(back), VAL_JUMP_BACKWARD)
        # ... accepted in the ablation mode if it lands on a boundary
        self.assertEqual(self.v(back, allow_backward=True), VAL_OK)
        # jump directly to the end of main is legal
        to_end = Asm()
        to_end.op("JMP", "end")
        to_end.label("end")
        self.assertEqual(self.v(to_end), VAL_OK)

    def test_stack_underflow_overflow(self):
        self.assertEqual(self.v(prog("ADD", "HALT")), VAL_STACK_UNDERFLOW)
        self.assertEqual(self.v(prog("CLAMP", "HALT")), VAL_STACK_UNDERFLOW)
        self.assertEqual(self.v(prog(("ST", 0), "HALT")), VAL_STACK_UNDERFLOW)
        self.assertEqual(self.v(prog(("PUSH", 1), ("WR", 0), "HALT")), VAL_OK)
        overflow = Asm()
        for _ in range(17):
            overflow.op("PUSH", 1)
        overflow.op("HALT")
        self.assertEqual(self.v(overflow), VAL_STACK_OVERFLOW)
        overflow16 = Asm()
        for _ in range(16):
            overflow16.op("PUSH", 1)
        for _ in range(16):
            overflow16.op("WR", 4)
        overflow16.op("HALT")
        self.assertEqual(self.v(overflow16), VAL_OK)

    def test_stack_height_rules(self):
        # YIELD requires an empty stack
        self.assertEqual(self.v(prog(("PUSH", 1), ("YIELD", 100), "HALT")),
                         VAL_STACK_AT_YIELD)
        # fall-off with junk on the stack is rejected
        self.assertEqual(self.v(prog(("PUSH", 1), "NOP")), VAL_STACK_AT_YIELD)
        # HALT/STOP with non-empty stack
        self.assertEqual(self.v(prog(("PUSH", 1), "HALT")), VAL_STACK_AT_YIELD)
        self.assertEqual(self.v(prog(("PUSH", 1), "STOP")), VAL_STACK_AT_YIELD)
        # ... and empty-stack versions are fine
        self.assertEqual(self.v(prog(("YIELD", 100), "HALT")), VAL_OK)
        self.assertEqual(self.v(prog("STOP")), VAL_OK)

    def test_yield_ms_range(self):
        self.assertEqual(self.v(prog(("YIELD", 0), "HALT")), VAL_BAD_PKG_FIELD)
        self.assertEqual(self.v(prog(("YIELD", 60001), "HALT")),
                         VAL_BAD_PKG_FIELD)
        self.assertEqual(self.v(prog(("YIELD", 60000), "HALT")), VAL_OK)
        self.assertEqual(self.v(prog(("YIELD", 1), "HALT")), VAL_OK)

    def test_stack_merge(self):
        asm = Asm()
        asm.op("PUSH", 1)
        asm.op("PUSH", 2)
        asm.op("JZ", "other")
        asm.op("PUSH", 3)
        asm.op("JMP", "end")
        asm.label("other")
        asm.op("PUSH", 4)
        asm.op("PUSH", 5)
        asm.label("end")
        asm.op("HALT")
        self.assertEqual(self.v(asm), VAL_STACK_MERGE)

    def test_init_segment_rules(self):
        self.assertEqual(self.v(prog("HALT"), init=prog(("JMP", 0))),
                         VAL_INIT_OP_FORBIDDEN)
        self.assertEqual(self.v(prog("HALT"), init=prog(("LD_IN", 0))),
                         VAL_INIT_OP_FORBIDDEN)
        self.assertEqual(self.v(prog("HALT"), init=prog(("YIELD", 10))),
                         VAL_INIT_OP_FORBIDDEN)
        self.assertEqual(self.v(prog("HALT"), init=prog(("WR", 0))),
                         VAL_INIT_OP_FORBIDDEN)
        self.assertEqual(self.v(prog("HALT"), init=prog(("PUSH", 1))),
                         VAL_STACK_AT_YIELD)  # unbalanced init
        self.assertEqual(self.v(prog("HALT"), init=prog("ADD")),
                         VAL_STACK_UNDERFLOW)
        self.assertEqual(self.v(prog("HALT"), init=prog(("LD", 16))),
                         VAL_VAR_RANGE)
        ov = Asm()
        for _ in range(17):
            ov.op("PUSH", 1)
        self.assertEqual(self.v(prog("HALT"), init=ov), VAL_STACK_OVERFLOW)
        self.assertEqual(self.v(prog("HALT"), init=prog(("PUSH", 1), ("ST", 3))),
                         VAL_OK)

    def test_step_budget(self):
        long_main = Asm()
        for _ in range(10):
            long_main.op("NOP")
        long_main.op("HALT")
        self.assertEqual(self.v(long_main, max_steps=5), VAL_STEP_BUDGET)
        self.assertEqual(self.v(long_main, max_steps=11), VAL_OK)

    def test_yield_segment_budget_reset(self):
        asm = Asm()
        for _ in range(3):
            asm.op("NOP")
        asm.op("YIELD", 100)
        for _ in range(3):
            asm.op("NOP")
        asm.op("HALT")
        # each non-suspended segment uses 4 steps <= 4, total 8 > 4
        self.assertEqual(self.v(asm, max_steps=4), VAL_OK)
        self.assertEqual(self.v(asm, max_steps=3), VAL_STEP_BUDGET)

    def test_terminator_no_fallthrough(self):
        # bytes after HALT are only reachable through explicit jumps
        asm = Asm()
        asm.op(("PUSH", 1)[0], 1)
        asm.op("WR", 4)
        asm.op("HALT")
        asm.op("HALT")
        body = body_of(asm)
        self.assertEqual(S.validate_body(body, 200), VAL_OK)
        # unreachable junk after STOP does not affect the proof
        asm2 = Asm()
        asm2.op("STOP")
        asm2.op("PUSH", 1)  # leaves stack dirty but is unreachable
        body2 = body_of(asm2)
        self.assertEqual(S.validate_body(body2, 200), VAL_OK)
        # a jump into the code after HALT keeps the stack-height proof honest
        asm3 = Asm()
        asm3.op("JMP", "after")
        asm3.op("HALT")
        asm3.label("after")
        asm3.op("HALT")
        self.assertEqual(S.validate_body(body_of(asm3), 200), VAL_OK)

    def test_validate_pkg_fields(self):
        body = body_of(prog(("PUSH", 1), ("WR", 4), "HALT"))
        hdr = struct.pack(S.PKG_HDR_FMT, b"SL", 1, 1, 0, 1, 1, 1,
                          0xFFFFFFFF, 0xFFFFFFFF, len(body), 200, 0, 0, 0,
                          b"\x00" * 24)
        self.assertEqual(S.validate_pkg_fields(hdr + body), VAL_OK)
        # magic
        bad = struct.pack(S.PKG_HDR_FMT, b"XX", 1, 1, 0, 1, 1, 1,
                          0xFFFFFFFF, 0xFFFFFFFF, len(body), 200, 0, 0, 0,
                          b"\x00" * 24)
        self.assertEqual(S.validate_pkg_fields(bad + body), VAL_BAD_PKG_FIELD)
        # format version
        bad = struct.pack(S.PKG_HDR_FMT, b"SL", 2, 1, 0, 1, 1, 1,
                          0xFFFFFFFF, 0xFFFFFFFF, len(body), 200, 0, 0, 0,
                          b"\x00" * 24)
        self.assertEqual(S.validate_pkg_fields(bad + body), VAL_BAD_PKG_FIELD)
        # abi version
        bad = struct.pack(S.PKG_HDR_FMT, b"SL", 1, 1, 0, 9, 1, 1,
                          0xFFFFFFFF, 0xFFFFFFFF, len(body), 200, 0, 0, 0,
                          b"\x00" * 24)
        self.assertEqual(S.validate_pkg_fields(bad + body), VAL_BAD_PKG_FIELD)
        # target node
        bad = struct.pack(S.PKG_HDR_FMT, b"SL", 1, 1, 0, 1, 3, 1,
                          0xFFFFFFFF, 0xFFFFFFFF, len(body), 200, 0, 0, 0,
                          b"\x00" * 24)
        self.assertEqual(S.validate_pkg_fields(bad + body), VAL_BAD_PKG_FIELD)
        # period code
        bad = struct.pack(S.PKG_HDR_FMT, b"SL", 1, 1, 0, 1, 1, 6,
                          0xFFFFFFFF, 0xFFFFFFFF, len(body), 200, 0, 0, 0,
                          b"\x00" * 24)
        self.assertEqual(S.validate_pkg_fields(bad + body), VAL_BAD_PKG_FIELD)
        # max steps
        bad = struct.pack(S.PKG_HDR_FMT, b"SL", 1, 1, 0, 1, 1, 1,
                          0xFFFFFFFF, 0xFFFFFFFF, len(body), 0, 0, 0, 0,
                          b"\x00" * 24)
        self.assertEqual(S.validate_pkg_fields(bad + body), VAL_BAD_PKG_FIELD)
        # external ceilings
        hdr = struct.pack(S.PKG_HDR_FMT, b"SL", 1, 1, 0, 1, 1, 1,
                          0xFFFFFFFF, 0xFFFFFFFF, len(body), 200, 0, 0, 0,
                          b"\x00" * 24)
        self.assertEqual(S.validate_pkg_fields(hdr + body, 0x00000001, 0),
                         VAL_EXT_CAP_DENIED)
        self.assertEqual(S.validate_pkg_fields(hdr + body, 0xFFFFFFFF,
                                               0x00000001),
                         VAL_EXT_CAP_DENIED)
        self.assertEqual(S.validate_pkg_fields(hdr + body, 0xFFFFFFFF,
                                               0xFFFFFFFF), VAL_OK)


# ---------------------------------------------------------------------------
# Tests: per-opcode runtime semantics
# ---------------------------------------------------------------------------
class TestOpcodes(unittest.TestCase):
    def _alu(self, a, b, op):
        return alarm_of(run_prog(prog(("PUSH", a), ("PUSH", b), op,
                                      ("WR", 4), "HALT")))

    def test_nop(self):
        self.assertEqual(first_ret(prog("NOP", "HALT"))[0], 0)

    def test_push_ld_st(self):
        init = prog(("PUSH", 7), ("ST", 0), ("PUSH", -9), ("ST", 3))
        res = run_prog(prog(("LD", 0), ("WR", 4), "HALT"), init=init)
        self.assertEqual(alarm_of(res), 7)
        res = run_prog(prog(("LD", 3), ("WR", 4), "HALT"), init=init)
        self.assertEqual(alarm_of(res), -9)
        # ST pops the stack
        body = body_of(prog(("PUSH", 1), ("ST", 5), "HALT"))
        self.assertEqual(S.validate_body(body, 200), VAL_OK)
        self.assertEqual(first_ret(prog(("PUSH", 1), ("ST", 5), "HALT"))[0], 0)

    def test_push_extremes(self):
        self.assertEqual(self._alu(INT32_MAX, 1, "ADD"), INT32_MIN)
        self.assertEqual(self._alu(INT32_MIN, 1, "SUB"), INT32_MAX)
        res = run_prog(prog(("PUSH", INT32_MIN), ("WR", 4), "HALT"))
        self.assertEqual(alarm_of(res), INT32_MIN)

    def test_arithmetic(self):
        self.assertEqual(self._alu(2, 3, "ADD"), 5)
        self.assertEqual(self._alu(2, 3, "SUB"), -1)
        self.assertEqual(self._alu(2, 3, "MUL"), 6)
        self.assertEqual(self._alu(7, 2, "DIV"), 3)
        self.assertEqual(self._alu(-7, 2, "DIV"), -3)   # C truncating division
        self.assertEqual(self._alu(7, -2, "DIV"), -3)
        self.assertEqual(self._alu(7, 2, "MOD"), 1)
        self.assertEqual(self._alu(-7, 2, "MOD"), -1)   # C truncating remainder
        self.assertEqual(self._alu(7, -2, "MOD"), 1)
        self.assertEqual(self._alu(INT32_MAX, 1, "MUL"), INT32_MAX)
        self.assertEqual(self._alu(1 << 20, 1 << 12, "MUL"), 0)

    def test_div_mod_guards(self):
        # deliberately unbalanced at HALT: these bodies are runtime-fault
        # probes, so they bypass static validation.
        body = body_of(prog(("PUSH", 1), ("PUSH", 0), "DIV", "HALT"))
        self.assertEqual(run_body(body)["ret_codes"][0], 101)
        body = body_of(prog(("PUSH", 1), ("PUSH", 0), "MOD", "HALT"))
        self.assertEqual(run_body(body)["ret_codes"][0], 101)
        self.assertEqual(self._alu(INT32_MIN, -1, "DIV"), INT32_MIN)
        self.assertEqual(self._alu(INT32_MIN, -1, "MOD"), 0)

    def test_abs_min(self):
        self.assertEqual(alarm_of(run_prog(prog(("PUSH", -5), "ABS",
                                               ("WR", 4), "HALT"))), 5)
        self.assertEqual(alarm_of(run_prog(prog(("PUSH", INT32_MIN), "ABS",
                                               ("WR", 4), "HALT"))), INT32_MAX)

    def test_min_max_clamp(self):
        self.assertEqual(self._alu(3, 9, "MIN"), 3)
        self.assertEqual(self._alu(3, 9, "MAX"), 9)
        # CLAMP: bottom x, middle min, top max
        res = run_prog(prog(("PUSH", 50), ("PUSH", 10), ("PUSH", 20), "CLAMP",
                            ("WR", 4), "HALT"))
        self.assertEqual(alarm_of(res), 20)
        res = run_prog(prog(("PUSH", 5), ("PUSH", 10), ("PUSH", 20), "CLAMP",
                            ("WR", 4), "HALT"))
        self.assertEqual(alarm_of(res), 10)
        res = run_prog(prog(("PUSH", 15), ("PUSH", 10), ("PUSH", 20), "CLAMP",
                            ("WR", 4), "HALT"))
        self.assertEqual(alarm_of(res), 15)
        # min > max: first clamp wins (deterministic order)
        res = run_prog(prog(("PUSH", 15), ("PUSH", 20), ("PUSH", 10), "CLAMP",
                            ("WR", 4), "HALT"))
        self.assertEqual(alarm_of(res), 10)

    def test_comparisons_and_logic(self):
        self.assertEqual(self._alu(1, 2, "LT"), 1)
        self.assertEqual(self._alu(2, 1, "LT"), 0)
        self.assertEqual(self._alu(2, 1, "GT"), 1)
        self.assertEqual(self._alu(2, 2, "LE"), 1)
        self.assertEqual(self._alu(2, 2, "GE"), 1)
        self.assertEqual(self._alu(2, 2, "EQ"), 1)
        self.assertEqual(self._alu(2, 3, "EQ"), 0)
        self.assertEqual(self._alu(2, 3, "NE"), 1)
        self.assertEqual(self._alu(5, 7, "AND"), 1)
        self.assertEqual(self._alu(0, 7, "AND"), 0)
        self.assertEqual(self._alu(0, 0, "OR"), 0)
        self.assertEqual(self._alu(0, 7, "OR"), 1)
        self.assertEqual(alarm_of(run_prog(prog(("PUSH", 0), "NOT",
                                               ("WR", 4), "HALT"))), 1)
        self.assertEqual(alarm_of(run_prog(prog(("PUSH", 5), "NOT",
                                               ("WR", 4), "HALT"))), 0)
        self.assertEqual(alarm_of(run_prog(prog(("PUSH", -1), "NOT",
                                               ("WR", 4), "HALT"))), 0)

    def test_ld_in_fields(self):
        inp = {"tick_ms": 4242, "pitch_cdeg": 111, "roll_cdeg": -222,
               "acc_mg": 333, "gyro_z_dps10": -444, "ext_lux": 555,
               "flags": 0x04}
        expected = [111, -222, 333, -444, 555, 4242]
        for fid, want in enumerate(expected):
            res = run_prog(prog(("LD_IN", fid), ("WR", 4), "HALT"),
                           inputs=[inp])
            self.assertEqual(alarm_of(res), want, "field=%d" % fid)

    def test_ld_in_extended_explicit_values(self):
        # Explicit keys always win (including explicit zeros) for fid 6..15.
        frame = {"acc_mg": 1200, "gyro_z_dps10": 300,
                 "acc_x_mg": -150, "acc_y_mg": 0, "acc_z_mg": 1000,
                 "gyro_x_dps10": 10, "gyro_y_dps10": -20,
                 "gyro_abs_dps10": 301, "lin_acc_mg": 750, "dt_ms": 20,
                 "acc_abs_mg": 1234, "ext_reserved_15": -7}
        expected = {6: -150, 7: 0, 8: 1000, 9: 10, 10: -20, 11: 301,
                    12: 750, 13: 20, 14: 1234, 15: -7}
        for fid, want in expected.items():
            res = run_prog(prog(("LD_IN", fid), ("WR", 4), "HALT"),
                           inputs=[frame])
            self.assertEqual(alarm_of(res), want, "fid=%d" % fid)

    def test_ld_in_extended_defaults(self):
        # A frame carrying only the classic InputImage fields must still yield
        # deterministic extended observations (frozen default derivation).
        frame = {"tick_ms": 0, "acc_mg": 1100, "gyro_z_dps10": -400}
        expected = {6: 0, 7: 0, 8: 1100, 9: 0, 10: 0,
                    11: S.isqrt_i32(400 * 400), 12: abs(1100 - 1000), 13: 50, 14: 1100, 15: 0}
        for fid, want in expected.items():
            res = run_prog(prog(("LD_IN", fid), ("WR", 4), "HALT"),
                           inputs=[frame])
            self.assertEqual(alarm_of(res), want, "fid=%d" % fid)
        # dt_ms defaults to the run_trace period_ms parameter (not a constant).
        body = body_of(prog(("LD_IN", 13), ("WR", 4), "HALT"))
        res = run_body(body, inputs=[{}], period_ms=100)
        self.assertEqual(alarm_of(res), 100)

    def test_ld_in_extended_cap_denied(self):
        # acc family (fid 6..8, 12, 14) needs bit 2, gyro family (9..11) bit 3.
        acc_only = 1 << 2
        gyro_only = 1 << 3
        acc_body = body_of(prog(("LD_IN", 6), ("WR", 4), "HALT"))
        self.assertEqual(run_body(acc_body, caps_read=acc_only)["ret_codes"][0], 0)
        self.assertEqual(run_body(acc_body, caps_read=gyro_only)["ret_codes"][0], 104)
        gyro_body = body_of(prog(("LD_IN", 9), ("WR", 4), "HALT"))
        self.assertEqual(run_body(gyro_body, caps_read=gyro_only)["ret_codes"][0], 0)
        self.assertEqual(run_body(gyro_body, caps_read=acc_only)["ret_codes"][0], 104)
        # skip_caps ablation bypasses the bitmap but never the fid bounds.
        self.assertEqual(
            run_body(acc_body, skip_caps=True, caps_read=0)["ret_codes"][0], 0)
        self.assertEqual(
            run_body(body_of(prog(("LD_IN", 16), "HALT")))["ret_codes"][0], 107)

    def test_user_report_param_survives_safety(self):
        # SLIR 2.0 report(): the script writes param_id=PARAM_USER_REPORT(254)
        # and param_value=<v>.  The Safety Kernel only consumes param_id==1
        # (tilt whitelist), so the pair must survive untouched: the PC bridge /
        # Test Oracle reads safe_outs[i]["param_value"] as the reported value.
        body = body_of(prog(("PUSH", 254), ("WR", 6), ("PUSH", 42), ("WR", 7),
                            "HALT"))
        res = run_body(body, inputs=[{"tick_ms": 0}], apply_safety=True)
        self.assertEqual(res["ret_codes"][0], 0)
        self.assertEqual(res["raw_outs"][0]["param_id"], 254)
        self.assertEqual(res["raw_outs"][0]["param_value"], 42)
        self.assertEqual(res["safe_outs"][0]["param_id"], 254)
        self.assertEqual(res["safe_outs"][0]["param_value"], 42)
        # A script that does not report leaves param_id at PARAM_NONE.
        res = run_body(body_of(prog("HALT")), inputs=[{}], apply_safety=True)
        self.assertEqual(res["safe_outs"][0]["param_id"], 0)

    def test_ld_flag_bits(self):
        for bit in range(5):
            inp = {"flags": 1 << bit}
            res = run_prog(prog(("LD_FLAG", bit), ("WR", 4), "HALT"),
                           inputs=[inp])
            self.assertEqual(alarm_of(res), 1, "bit=%d" % bit)
            inp = {"flags": 0x1F & ~(1 << bit)}
            res = run_prog(prog(("LD_FLAG", bit), ("WR", 4), "HALT"),
                           inputs=[inp])
            self.assertEqual(alarm_of(res), 0, "bit=%d" % bit)

    def test_wr_all_caps(self):
        cases = [
            (0, 12345, "servo1_cdeg", 12345),
            (1, -12345, "servo2_cdeg", -12345),
            (2, -1, "led_on_mask", 0xFFFFFFFF),
            (3, 0x12345678, "led_blink_mask", 0x12345678),
            (4, 7, "alarm_level", 7),
            (5, 42, "event_code", 42),
            (6, 1, "param_id", 1),
            (7, -99, "param_value", -99),
        ]
        for cap, value, field, want in cases:
            res = run_prog(prog(("PUSH", value), ("WR", cap), "HALT"))
            self.assertEqual(res["raw_outs"][0][field], want,
                             "cap=%d field=%s" % (cap, field))

    def test_emit(self):
        res = run_prog(prog(("EMIT", 63), "HALT"))
        self.assertEqual(res["raw_outs"][0]["event_code"], 63)
        res = run_prog(prog(("EMIT", 0), "HALT"))
        self.assertEqual(res["raw_outs"][0]["event_code"], 0)

    def test_jumps(self):
        # JZ taken
        asm = Asm()
        asm.op("PUSH", 0)
        asm.op("JZ", "taken")
        asm.op("PUSH", 1)
        asm.op("WR", 4)
        asm.op("HALT")
        asm.label("taken")
        asm.op("PUSH", 2)
        asm.op("WR", 4)
        asm.op("HALT")
        self.assertEqual(alarm_of(run_prog(asm)), 2)
        # JZ not taken
        asm2 = Asm()
        asm2.op("PUSH", 1)
        asm2.op("JZ", "taken")
        asm2.op("PUSH", 1)
        asm2.op("WR", 4)
        asm2.op("HALT")
        asm2.label("taken")
        asm2.op("PUSH", 2)
        asm2.op("WR", 4)
        asm2.op("HALT")
        self.assertEqual(alarm_of(run_prog(asm2)), 1)
        # JNZ
        asm3 = Asm()
        asm3.op("PUSH", 1)
        asm3.op("JNZ", "taken")
        asm3.op("PUSH", 1)
        asm3.op("WR", 4)
        asm3.op("HALT")
        asm3.label("taken")
        asm3.op("PUSH", 2)
        asm3.op("WR", 4)
        asm3.op("HALT")
        self.assertEqual(alarm_of(run_prog(asm3)), 2)
        # JMP
        asm4 = Asm()
        asm4.op("JMP", "skip")
        asm4.op("PUSH", 1)
        asm4.op("WR", 4)
        asm4.op("HALT")
        asm4.label("skip")
        asm4.op("PUSH", 3)
        asm4.op("WR", 4)
        asm4.op("HALT")
        self.assertEqual(alarm_of(run_prog(asm4)), 3)
        # jump to main_len (falls off => OK)
        asm5 = Asm()
        asm5.op("JMP", "end")
        asm5.label("end")
        res = run_prog(asm5)
        self.assertEqual(res["ret_codes"][0], 0)

    def test_stack_faults(self):
        ov = Asm()
        for _ in range(17):
            ov.op("PUSH", 1)
        ov.op("HALT")
        # runtime stack faults are probed without static validation (the
        # validator rejects the same bodies with its own 209/210 codes)
        self.assertEqual(run_body(body_of(ov))["ret_codes"][0], 102)
        self.assertEqual(run_body(body_of(prog("ADD", "HALT")))["ret_codes"][0], 103)
        self.assertEqual(
            run_body(body_of(prog(("PUSH", 1), "CLAMP", "HALT")))["ret_codes"][0],
            103)
        self.assertEqual(
            run_body(body_of(prog("CLAMP", "HALT")))["ret_codes"][0], 103)
        self.assertEqual(
            run_body(body_of(prog(("ST", 0), "HALT")))["ret_codes"][0], 103)

    def test_cap_denied(self):
        body = body_of(prog(("LD_IN", 0), ("WR", 4), "HALT"))
        res = run_body(body, caps_read=0)
        self.assertEqual(res["ret_codes"][0], 104)
        res = run_body(body, skip_caps=True, caps_read=0)
        self.assertEqual(res["ret_codes"][0], 0)
        body2 = body_of(prog(("PUSH", 1), ("WR", 0), "HALT"))
        self.assertEqual(run_body(body2, caps_write=0)["ret_codes"][0], 104)
        body3 = body_of(prog(("EMIT", 1), "HALT"))
        self.assertEqual(run_body(body3, caps_write=0x0FF)["ret_codes"][0], 104)
        self.assertEqual(run_body(body3, caps_write=0x100)["ret_codes"][0], 0)
        body4 = body_of(prog(("LD_FLAG", 2), ("WR", 4), "HALT"))
        self.assertEqual(run_body(body4, caps_read=0x03)["ret_codes"][0], 104)
        # flag capabilities use bits 16+bit_id, not the low input bits
        self.assertEqual(run_body(body4, caps_read=0x40003)["ret_codes"][0], 0)

    def test_runtime_bad_bytecode_faults(self):
        # unknown opcode
        body = body_of(bytes([0x7F]))
        self.assertEqual(run_body(body)["ret_codes"][0], 105)
        # truncated operand
        body = body_of(bytes([OP["PUSH"]]))
        self.assertEqual(run_body(body)["ret_codes"][0], 107)
        # out-of-range operands (only reachable when the validator is skipped)
        for raw in ([OP["LD_IN"], 16], [OP["LD_FLAG"], 5], [OP["LD"], 16],
                    [OP["ST"], 16], [OP["WR"], 8], [OP["EMIT"], 64]):
            body = body_of(bytes(raw))
            self.assertEqual(run_body(body)["ret_codes"][0], 107,
                             "raw=%s" % raw)
        # jump outside the segment
        body = body_of(bytes([OP["JMP"]]) + enc_svarint(100) + bytes([OP["HALT"]]))
        self.assertEqual(run_body(body)["ret_codes"][0], 106)

    def test_step_budget_runtime(self):
        asm = Asm()
        for _ in range(6):
            asm.op("NOP")
        asm.op("HALT")
        body = body_of(asm)
        res = run_body(body, max_steps=5)
        self.assertEqual(res["ret_codes"][0], 100)
        self.assertEqual(res["steps"][0], 6)  # fault on the 6th instruction

    def test_yield_ms_clamped_at_runtime(self):
        body = body_of(bytes([OP["YIELD"]]) + enc_uvarint(70000) +
                       bytes([OP["HALT"]]))
        host = S.SvmHost(body, max_steps=10)
        self.assertEqual(host.init_vars(0), 0)
        inp = S.make_input_image({"tick_ms": 1000})
        out = S.make_output_image(S.DEFAULT_OUT)
        ret = host.run_tick(inp, out, 1000)
        self.assertEqual(ret, 1)  # YIELDED
        self.assertEqual(host.wake_ms, 1000 + 60000)
        body0 = body_of(bytes([OP["YIELD"]]) + enc_uvarint(0) +
                        bytes([OP["HALT"]]))
        host0 = S.SvmHost(body0, max_steps=10)
        host0.init_vars(0)
        self.assertEqual(host0.run_tick(inp, out, 1000), 1)
        self.assertEqual(host0.wake_ms, 1001)


# ---------------------------------------------------------------------------
# Tests: execution model
# ---------------------------------------------------------------------------
class TestExecutionModel(unittest.TestCase):
    def _wait_body(self):
        return Asm().op("PUSH", 4500).op("WR", 0).op("YIELD", 500) \
                    .op("PUSH", 9000).op("WR", 0).op("HALT")

    def test_yield_pause_and_resume(self):
        body = body_of(self._wait_body())
        frames = [{"tick_ms": t} for t in range(0, 700, 50)]
        res = run_body(body, inputs=frames, max_steps=10)
        codes = res["ret_codes"]
        self.assertEqual(codes[0], S.SVM_RET_YIELDED)
        for i in range(1, 10):
            self.assertEqual(codes[i], S.SVM_RET_WAITING, "frame %d" % i)
        self.assertEqual(codes[10], S.SVM_RET_OK)  # t=500 resume
        # raw VM output holds 45 deg until the wake time, then 90 deg
        for i in range(0, 10):
            self.assertEqual(res["raw_outs"][i]["servo1_cdeg"], 4500,
                             "frame %d" % i)
        self.assertEqual(res["raw_outs"][10]["servo1_cdeg"], 9000)
        # the script repeats (no stop): t=550 starts a new cycle
        self.assertEqual(codes[11], S.SVM_RET_YIELDED)
        self.assertEqual(res["raw_outs"][11]["servo1_cdeg"], 4500)
        # WAITING means "nothing executed"
        self.assertEqual(res["steps"][1], 0)

    def test_waiting_out_untouched(self):
        body = body_of(self._wait_body())
        host = S.SvmHost(body, max_steps=10)
        host.init_vars(0)
        inp = S.make_input_image({"tick_ms": 0})
        out = S.make_output_image({"servo1_cdeg": 7777, "servo2_cdeg": 8888,
                                   "alarm_level": 2})
        self.assertEqual(host.run_tick(inp, out, 0), S.SVM_RET_YIELDED)
        self.assertEqual(S.output_to_dict(out)["servo1_cdeg"], 4500)
        # while waiting the candidate buffer must not be touched
        out2 = S.make_output_image({"servo1_cdeg": 7777, "servo2_cdeg": 8888,
                                    "alarm_level": 2})
        self.assertEqual(host.run_tick(inp, out2, 100), S.SVM_RET_WAITING)
        self.assertEqual(S.output_to_dict(out2),
                         {"servo1_cdeg": 7777, "servo2_cdeg": 8888,
                          "led_on_mask": 0, "led_blink_mask": 0,
                          "alarm_level": 2, "event_code": 0, "param_id": 0,
                          "param_value": 0})

    def test_safety_slew_holds_during_wait(self):
        body = body_of(self._wait_body())
        frames = [{"tick_ms": t} for t in range(0, 700, 50)]
        res = run_body(body, inputs=frames, max_steps=10, apply_safety=True)
        servos = [o["servo1_cdeg"] for o in res["safe_outs"]]
        # 9000 -> 8250 (max slew 750 for 50 ms) then held constant until wake
        self.assertEqual(servos[0], 8250)
        for i in range(1, 10):
            self.assertEqual(servos[i], 8250, "frame %d" % i)
        self.assertEqual(servos[10], 9000)

    def test_loop_without_stop_repeats(self):
        init = prog(("PUSH", 0), ("ST", 0))
        main = prog(("LD", 0), ("PUSH", 1), "ADD", ("ST", 0), "HALT")
        body = body_of(main, init)
        self.assertEqual(S.validate_body(body, 200), VAL_OK)
        host = S.SvmHost(body, max_steps=10)
        host.init_vars(0)
        inp = S.make_input_image({"tick_ms": 0})
        out = S.make_output_image(S.DEFAULT_OUT)
        for i in range(1, 6):
            self.assertEqual(host.run_tick(inp, out, i * 50), S.SVM_RET_OK)
            self.assertEqual(host.var(0), i)
        self.assertEqual(host.vm.stopped, 0)

    def test_stop_latches_output(self):
        body = body_of(prog(("PUSH", 3000), ("WR", 0),
                            ("PUSH", 1), ("WR", 4), "STOP"))
        res = run_body(body, inputs=[{"tick_ms": i * 50} for i in range(4)],
                       apply_safety=False)
        self.assertEqual(res["ret_codes"], [3, 3, 3, 3])
        self.assertEqual(res["raw_outs"][0]["alarm_level"], 1)
        for out in res["raw_outs"]:
            self.assertEqual(out["alarm_level"], 1)
            self.assertEqual(out["servo1_cdeg"], 3000)
        self.assertEqual(res["steps"][1], 0)  # nothing runs after STOP
        # direct check: stopped VM leaves the candidate buffer untouched
        host = S.SvmHost(body, max_steps=20)
        host.init_vars(0)
        inp = S.make_input_image({})
        out = S.make_output_image(S.DEFAULT_OUT)
        self.assertEqual(host.run_tick(inp, out, 0), 3)
        self.assertEqual(host.stopped, 1)
        out2 = S.make_output_image({"servo1_cdeg": 1234})
        self.assertEqual(host.run_tick(inp, out2, 50), 3)
        self.assertEqual(S.output_to_dict(out2)["servo1_cdeg"], 1234)

    def test_fall_off_ok_and_repeat(self):
        res = run_body(body_of(prog(("PUSH", 1), ("WR", 4))),
                       inputs=[{"tick_ms": i * 50} for i in range(3)],
                       apply_safety=False)
        self.assertEqual(res["ret_codes"], [0, 0, 0])
        self.assertEqual([o["alarm_level"] for o in res["raw_outs"]], [1, 1, 1])

    def test_yield_segment_budget_runtime(self):
        asm = Asm()
        for _ in range(3):
            asm.op("NOP")
        asm.op("YIELD", 10)
        for _ in range(3):
            asm.op("NOP")
        asm.op("HALT")
        body = body_of(asm)
        self.assertEqual(S.validate_body(body, 4), VAL_OK)
        res = run_body(body, inputs=[{"tick_ms": 0}, {"tick_ms": 10},
                                     {"tick_ms": 20}], max_steps=4)
        self.assertEqual(res["ret_codes"][0], S.SVM_RET_YIELDED)
        self.assertEqual(res["ret_codes"][1], S.SVM_RET_OK)
        self.assertEqual(res["steps"][0], 4)
        self.assertEqual(res["steps"][1], 4)

    def test_fault_resets_and_recovers(self):
        body = body_of(prog(("PUSH", 1), ("PUSH", 0), "DIV", "HALT"))
        res = run_body(body, inputs=[{"tick_ms": 0}, {"tick_ms": 50},
                                     {"tick_ms": 100}])
        self.assertEqual(res["ret_codes"], [101, 101, 101])
        self.assertEqual(res["steps"], [3, 3, 3])

    def test_fault_keeps_last_approved_output(self):
        # frame 0 writes servo 4500 then faults; the host must keep the
        # previous approved output as the raw candidate (spec section 4).
        asm = Asm()
        asm.op("PUSH", 4500)
        asm.op("WR", 0)
        asm.op("PUSH", 1)
        asm.op("PUSH", 0)
        asm.op("DIV")
        asm.op("HALT")
        body = body_of(asm)
        res = run_body(body, inputs=[{"tick_ms": 0}, {"tick_ms": 50}],
                       apply_safety=False)
        self.assertEqual(res["ret_codes"][0], 101)
        self.assertEqual(res["raw_outs"][0]["servo1_cdeg"], 9000)
        self.assertEqual(res["first_fault_idx"], 0)

    def test_allow_backward_loop_bounded_by_steps(self):
        # JMP -1 back to itself: only allowed in the ablation mode and must be
        # stopped by the step budget instead of hanging.
        body = body_of(bytes([OP["JMP"]]) + enc_svarint(-2))
        res = run_body(body, max_steps=7, allow_backward=True)
        self.assertEqual(res["ret_codes"][0], 100)


# ---------------------------------------------------------------------------
# Tests: Safety Kernel
# ---------------------------------------------------------------------------
class TestSafety(unittest.TestCase):
    def _new_state(self):
        st = S.SafetyStateCT()
        S.get_lib().safety_init_state(byref(st))
        return st

    def test_init_state(self):
        st = self._new_state()
        self.assertEqual(st.last_servo1_cdeg, 9000)
        self.assertEqual(st.last_servo2_cdeg, 9000)
        self.assertEqual(st.last_event_ms, (0xFFFFFFFF - 1000000) & 0xFFFFFFFF)
        self.assertEqual(st.tilt_warn_cdeg, 2000)
        self.assertEqual(st.reject_events, 0)
        self.assertEqual(st.override_active, 0)

    def _apply(self, st, inp, out, now=10000, period=50):
        return c_safety_apply(st, inp, out, now, period)

    def test_envelope_clamps(self):
        st = self._new_state()
        out = {"servo1_cdeg": 9000, "servo2_cdeg": 9000, "led_on_mask": 0xFF,
               "led_blink_mask": 0xFF, "alarm_level": 9, "event_code": 0,
               "param_id": 0, "param_value": 0}
        got, mod = self._apply(st, {"flags": 0x04}, out)
        self.assertEqual(got["led_on_mask"], 0x0F)
        self.assertEqual(got["led_blink_mask"], 0x0F)
        self.assertEqual(got["alarm_level"], 3)
        self.assertEqual(mod, 1)

    def test_servo_range_and_slew(self):
        st = self._new_state()
        out = {"servo1_cdeg": 20000, "servo2_cdeg": -5000, "led_on_mask": 0,
               "led_blink_mask": 0, "alarm_level": 0, "event_code": 0,
               "param_id": 0, "param_value": 0}
        got, _ = self._apply(st, {"flags": 0x04}, out, period=1000)
        self.assertEqual(got["servo1_cdeg"], 15000)  # 30..150 deg clamp
        self.assertEqual(got["servo2_cdeg"], 3000)
        # slew: 9000 + 750 max for period 50
        st = self._new_state()
        out["servo1_cdeg"] = 12000
        out["servo2_cdeg"] = 12000
        got, _ = self._apply(st, {"flags": 0x04}, out, period=50)
        self.assertEqual(got["servo1_cdeg"], 9750)
        self.assertEqual(got["servo2_cdeg"], 9750)
        # ... and 300 cdeg for a 20 ms period
        st = self._new_state()
        got, _ = self._apply(st, {"flags": 0x04}, out, period=20)
        self.assertEqual(got["servo1_cdeg"], 9300)
        # 1 ms period -> max(1, 300*1/20) = 15
        st = self._new_state()
        got, _ = self._apply(st, {"flags": 0x04}, out, period=1)
        self.assertEqual(got["servo1_cdeg"], 9015)

    def test_estop_interlock(self):
        st = self._new_state()
        out = {"servo1_cdeg": 12000, "servo2_cdeg": 12000, "led_on_mask": 0x03,
               "led_blink_mask": 0, "alarm_level": 0, "event_code": 0,
               "param_id": 0, "param_value": 0}
        got, mod = self._apply(st, {"flags": 0x02}, out, period=50)
        # last approved pose is already home, so the interlock holds home
        self.assertEqual(got["servo1_cdeg"], 9000)
        self.assertEqual(got["servo2_cdeg"], 9000)
        self.assertEqual(got["alarm_level"], 3)
        self.assertEqual(got["led_blink_mask"], 0x0F)
        self.assertEqual(got["led_on_mask"], 0x03)
        self.assertEqual(st.override_active, 1)
        self.assertEqual(mod, 1)
        # from a non-home pose the interlock slews towards home by max_step
        st = self._new_state()
        st.last_servo1_cdeg = 3000
        st.last_servo2_cdeg = 14000
        got1, _ = self._apply(st, {"flags": 0x02},
                              {"servo1_cdeg": 3000, "servo2_cdeg": 14000,
                               "led_on_mask": 0, "led_blink_mask": 0,
                               "alarm_level": 0, "event_code": 0,
                               "param_id": 0, "param_value": 0},
                              period=50, now=20000)
        self.assertEqual(got1["servo1_cdeg"], 3750)   # 3000 + 750
        self.assertEqual(got1["servo2_cdeg"], 13250)  # 14000 - 750
        # estop beats stale/mpu_bad in the same tick (same branch anyway)
        got2, _ = self._apply(st, {"flags": 0x02 | 0x08}, out, period=50,
                              now=10100)
        self.assertEqual(got2["alarm_level"], 3)

    def test_stale_and_mpu_bad(self):
        for flags in (0x08, 0x00, 0x08 | 0x04):
            st = self._new_state()
            out = {"servo1_cdeg": 3000, "servo2_cdeg": 3000,
                   "led_on_mask": 0, "led_blink_mask": 0, "alarm_level": 0,
                   "event_code": 0, "param_id": 0, "param_value": 0}
            got, _ = self._apply(st, {"flags": flags}, out, period=1000,
                                 now=10000)
            self.assertEqual(st.override_active, 1)
            self.assertGreaterEqual(got["alarm_level"], 2)
            self.assertTrue(got["led_blink_mask"] & 0x02)
            # home 9000 is reachable in one step (max slew 15000) -> exactly home
            self.assertEqual(got["servo1_cdeg"], 9000)
            self.assertEqual(got["servo2_cdeg"], 9000)

    def test_param_whitelist(self):
        st = self._new_state()
        out = {"servo1_cdeg": 9000, "servo2_cdeg": 9000, "led_on_mask": 0,
               "led_blink_mask": 0, "alarm_level": 0, "event_code": 0,
               "param_id": 1, "param_value": 100000}
        got, _ = self._apply(st, {"flags": 0x04}, out)
        self.assertEqual(st.tilt_warn_cdeg, 4500)
        out["param_value"] = -5
        self._apply(st, {"flags": 0x04}, out, now=20000)
        self.assertEqual(st.tilt_warn_cdeg, 500)
        # other param ids do not touch the whitelist
        out["param_id"] = 2
        out["param_value"] = 1234
        self._apply(st, {"flags": 0x04}, out, now=30000)
        self.assertEqual(st.tilt_warn_cdeg, 500)
        # interlocked ticks ignore parameter writes entirely
        out["param_id"] = 1
        out["param_value"] = 4000
        self._apply(st, {"flags": 0x02}, out, now=40000)
        self.assertEqual(st.tilt_warn_cdeg, 500)

    def test_event_cooldown(self):
        st = self._new_state()
        base = {"servo1_cdeg": 9000, "servo2_cdeg": 9000, "led_on_mask": 0,
                "led_blink_mask": 0, "alarm_level": 0, "event_code": 5,
                "param_id": 0, "param_value": 0}
        got, _ = self._apply(st, {"flags": 0x04}, dict(base), now=0)
        self.assertEqual(got["event_code"], 5)  # first event is immediate
        got, _ = self._apply(st, {"flags": 0x04}, dict(base), now=200)
        self.assertEqual(got["event_code"], 0)  # within cooldown: suppressed
        got, _ = self._apply(st, {"flags": 0x04}, dict(base), now=499)
        self.assertEqual(got["event_code"], 0)
        got, _ = self._apply(st, {"flags": 0x04}, dict(base), now=500)
        self.assertEqual(got["event_code"], 5)  # exactly 500 ms: allowed
        got, _ = self._apply(st, {"flags": 0x04}, dict(base), now=1000)
        self.assertEqual(got["event_code"], 5)

    def test_reject_counter(self):
        st = self._new_state()
        out = {"servo1_cdeg": 9000, "servo2_cdeg": 9000, "led_on_mask": 0,
               "led_blink_mask": 0, "alarm_level": 0, "event_code": 0,
               "param_id": 0, "param_value": 0}
        _, mod = self._apply(st, {"flags": 0x04}, dict(out))
        self.assertEqual(mod, 0)
        self.assertEqual(st.reject_events, 0)
        _, mod = self._apply(st, {"flags": 0x02}, dict(out), now=20000)
        self.assertEqual(mod, 1)
        self.assertEqual(st.reject_events, 1)

    def test_random_sequences_vs_reference(self):
        rng = random.Random(0xC0FFEE)
        cases = 5000
        for case in range(cases):
            st = self._new_state()
            ref = RefSafety()
            now = rng.randrange(0, 1000000)
            period = rng.choice([0, 1, 20, 50, 100, 200, 500, 1000, 2000])
            for frame in range(rng.randint(1, 6)):
                now += rng.choice([0, 1, 20, 50, 100, 300, 499, 500, 600])
                inp = {
                    "flags": rng.choice([0, 4, 1, 2, 8, 0x10, 5, 6, 0x0E,
                                         0x1F, rng.randrange(0, 32)]),
                }
                out = {
                    "servo1_cdeg": rng.choice([0, 3000, 4500, 9000, 12000,
                                               15000, 20000, -5000,
                                               rng.randrange(-30000, 30000)]),
                    "servo2_cdeg": rng.choice([0, 3000, 9000, 15000, 18000,
                                               rng.randrange(-30000, 30000)]),
                    "led_on_mask": rng.getrandbits(8),
                    "led_blink_mask": rng.getrandbits(8),
                    "alarm_level": rng.randrange(-2, 6),
                    "event_code": rng.choice([0, 0, 1, 7, 63, 0xFFFFFFFF]),
                    "param_id": rng.choice([0, 1, 1, 2, 7]),
                    "param_value": rng.choice([0, 500, 2000, 4500, 99999,
                                               rng.randrange(-10000, 10000)]),
                }
                got, mod = c_safety_apply(st, inp, dict(out), now, period)
                want, wmod = ref.apply(inp, dict(out), now, period)
                self.assertEqual(got, want,
                                 "case=%d frame=%d now=%d period=%d in=%r out=%r"
                                 % (case, frame, now, period, inp, out))
                self.assertEqual(mod, wmod, "case=%d frame=%d" % (case, frame))
                self.assertEqual(st.reject_events, ref.reject)
                self.assertEqual(st.tilt_warn_cdeg, ref.tilt)
                self.assertEqual(st.override_active, ref.override)
                self.assertEqual(st.last_servo1_cdeg, ref.last1)
                self.assertEqual(st.last_servo2_cdeg, ref.last2)
                self.assertEqual(st.last_event_ms, ref.last_event_ms)
                STATS["safety_random_ticks"] += 1
            STATS["safety_random_sequences"] += 1


# ---------------------------------------------------------------------------
# Tests: ctypes surface + randomized differential VM test
# ---------------------------------------------------------------------------
class TestCtypesApi(unittest.TestCase):
    def test_struct_sizes_and_layout(self):
        self.assertLessEqual(S.svm_context_size(), 256)
        # MAX_LOCAL_VARS = 16 (was 8) grows vars[] by 32 B: 152 -> 184 on LLP64.
        # Must stay bit-identical to the C compiler; verified by the tmp ABI probe.
        self.assertEqual(S.svm_context_size(), 184)
        self.assertEqual(S.SvmContextCT.stack.offset -
                         S.SvmContextCT.vars.offset,
                         16 * ctypes.sizeof(ctypes.c_int32))
        self.assertEqual(ctypes.sizeof(S.InputImageCT), 32)
        self.assertEqual(ctypes.sizeof(S.OutputImageCT), 32)
        # field order matches the frozen struct.pack formats
        img = S.make_input_image({"seq": 1, "tick_ms": 2, "pitch_cdeg": -3,
                                  "roll_cdeg": 4, "acc_mg": 5,
                                  "gyro_z_dps10": -6, "ext_lux": 7,
                                  "flags": 8})
        self.assertEqual(bytes(img), struct.pack("<IIiiiiiI", 1, 2, -3, 4, 5,
                                                 -6, 7, 8))
        out = S.make_output_image({"servo1_cdeg": -1, "servo2_cdeg": 2,
                                   "led_on_mask": 3, "led_blink_mask": 4,
                                   "alarm_level": -5, "event_code": 6,
                                   "param_id": 7, "param_value": -8})
        self.assertEqual(bytes(out), struct.pack("<iiIIiIIi", -1, 2, 3, 4, -5,
                                                 6, 7, -8))

    def test_run_trace_contract(self):
        body = body_of(prog(("PUSH", 1), ("WR", 4), "HALT"))
        res = S.run_trace(body, [{"tick_ms": 0}])
        for key in ("valid", "val_code", "ret_codes", "steps", "raw_outs",
                    "safe_outs", "first_fault_idx", "vm_fault"):
            self.assertIn(key, res)
        self.assertTrue(res["valid"])
        self.assertEqual(res["val_code"], 0)
        self.assertEqual(set(res["raw_outs"][0]), set(S.WR_FIELD_NAMES))
        self.assertEqual(set(res["safe_outs"][0]), set(S.WR_FIELD_NAMES))
        # validate=True rejects invalid bytecode with the val code
        res = S.run_trace(body_of(b"\x7f"), [{}], validate=True)
        self.assertFalse(res["valid"])
        self.assertEqual(res["val_code"], VAL_BAD_OPCODE)
        self.assertEqual(res["ret_codes"], [])
        # default safety kernel (applied) changes nothing for a benign frame
        self.assertEqual(res["first_fault_idx"], None)
        self.assertEqual(res["vm_fault"], 0)

    def test_run_trace_defaults(self):
        body = body_of(prog(("LD_IN", 0), ("WR", 4), "HALT"))
        res = S.run_trace(body, [{}], apply_safety=False)
        self.assertEqual(res["raw_outs"][0]["alarm_level"], 0)
        res = S.run_trace(body, [{"pitch_cdeg": 123}], apply_safety=False)
        self.assertEqual(res["raw_outs"][0]["alarm_level"], 123)
        # default tick_ms is i * period_ms
        body2 = body_of(prog(("LD_IN", 5), ("WR", 4), "HALT"))
        res = S.run_trace(body2, [{}, {}, {}], period_ms=50,
                          apply_safety=False, max_steps=10)
        self.assertEqual([o["alarm_level"] for o in res["raw_outs"]],
                         [0, 50, 100])

    def test_ext_input_derivation_rules(self):
        # The frozen default table (shared with compiler/reference_vm.py).
        vals = S.ext_input_by_fid({}, 50)
        self.assertEqual(vals, {6: 0, 7: 0, 8: 1000, 9: 0, 10: 0, 11: 0,
                                12: 0, 13: 50, 14: 1000, 15: 0})  # acc_mg default 1000 -> lin_acc |1000-1000|=0
        # gyro_abs default is floor(sqrt(gx^2+gy^2+gz^2)) of the resolved axes.
        vals = S.ext_input_by_fid({"gyro_x_dps10": 300, "gyro_z_dps10": -400},
                                  20)
        self.assertEqual(vals[11], 500)
        self.assertEqual(vals[13], 20)
        # acc_z / acc_abs fall back to acc_mg; explicit keys win.
        vals = S.ext_input_by_fid({"acc_mg": 777}, 50)
        self.assertEqual((vals[8], vals[14]), (777, 777))
        vals = S.ext_input_by_fid({"acc_mg": 777, "acc_z_mg": 0,
                                   "acc_abs_mg": -1}, 50)
        self.assertEqual((vals[8], vals[14]), (0, -1))
        # None means "not provided" for JSON-sourced frames.
        vals = S.ext_input_by_fid({"dt_ms": None, "lin_acc_mg": None}, 33)
        self.assertEqual((vals[12], vals[13]), (0, 33))
        # int32 wrap for pathological frames.
        vals = S.ext_input_by_fid({"acc_x_mg": 2 ** 31 + 5}, 50)
        self.assertEqual(vals[6], -2147483643)

    def test_svm_set_ext_input_exported(self):
        lib = S.get_lib()
        self.assertTrue(hasattr(lib, "svm_set_ext_input"))
        published = S.set_ext_inputs({"acc_x_mg": 123, "acc_abs_mg": 456,
                                      "gyro_abs_dps10": 789}, period_ms=20)
        self.assertEqual(published[6], 123)
        # The C array itself is exported too; check the setter really stored it.
        arr = (ctypes.c_int32 * S.IN_FIELD_COUNT).in_dll(lib, "svm_ext_inputs")
        self.assertEqual(list(arr)[6], 123)
        self.assertEqual(list(arr)[11], 789)
        self.assertEqual(list(arr)[14], 456)
        # Out-of-range fids are ignored (never a memory fault / never a crash).
        lib.svm_set_ext_input(16, 999)
        lib.svm_set_ext_input(0xFFFFFFFF, 999)
        self.assertEqual(list(arr)[6], 123)
        # And the VM observes exactly what the setter published.
        body = body_of(prog(("LD_IN", 6), ("WR", 4), "HALT"))
        res = S.run_trace(body, [{"acc_x_mg": 321}], apply_safety=False)
        self.assertEqual(res["raw_outs"][0]["alarm_level"], 321)

    def test_random_programs_vs_reference_vm(self):
        rng = random.Random(20240101)
        checked = 0
        faults = 0
        for _ in range(1200):
            init, main = gen_program(rng)
            body = body_of(main, init)
            if S.validate_body(body, 200) != 0:
                continue
            frames = []
            for i in range(3):
                frames.append({
                    "tick_ms": i * 50 + rng.choice([0, 0, 1, 30]),
                    "pitch_cdeg": rng.randrange(-20000, 20000),
                    "roll_cdeg": rng.randrange(-20000, 20000),
                    "acc_mg": rng.randrange(-3000, 3000),
                    "gyro_z_dps10": rng.randrange(-30000, 30000),
                    "ext_lux": rng.randrange(0, 5000),
                    "flags": rng.randrange(0, 32),
                })
            # Extended observation registers (LD_IN fid 6..15): the reference
            # VM sees the exact same derived values the C host loop publishes.
            for fr in frames:
                fr["_ext"] = S.ext_input_by_fid(fr, 50)
            got = S.run_trace(body, frames, max_steps=200,
                              apply_safety=False)
            self.assertTrue(got["valid"], "body=%s" % body.hex())
            ref = RefVm(body, 200)
            init_ret = ref.run_init()
            self.assertEqual(init_ret, 0)
            ref_out = dict(S.DEFAULT_OUT)
            ref_codes = []
            ref_steps = []
            for i, frame in enumerate(frames):
                ret, cand = ref.run_tick(frame, ref_out, frame["tick_ms"])
                ref_codes.append(ret)
                ref_steps.append(ref.last_steps)
                # host rule: a faulting tick discards the VM candidate writes
                if ret < 100:
                    ref_out = cand
            self.assertEqual(got["ret_codes"], ref_codes,
                             "body=%s" % body.hex())
            self.assertEqual(got["steps"], ref_steps, "body=%s" % body.hex())
            # compare final frame outputs only (outputs are cumulative)
            self.assertEqual(got["raw_outs"][-1], ref_out,
                             "body=%s frames=%r" % (body.hex(), frames))
            checked += 1
            STATS["differential_programs"] += 1
            STATS["differential_frames"] += len(frames)
            if any(c >= 100 for c in ref_codes):
                faults += 1
                STATS["differential_faulting_programs"] += 1
        self.assertGreater(checked, 600, "too few generated programs validated")
        self.assertGreater(faults, 0, "expected some faulting programs")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
def run_all(verbosity=2, stream=sys.stdout):
    _build(force=True)  # always test the newest DLL
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(sys.modules[__name__])
    runner = unittest.TextTestRunner(verbosity=verbosity, stream=stream)
    started = time.time()
    result = runner.run(suite)
    result.elapsed = time.time() - started
    return result


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv
    verbosity = 1 if as_json else 2
    stream = sys.stdout if not as_json else open(os.devnull, "w")
    result = run_all(verbosity=verbosity, stream=stream)
    summary = {
        "tests_total": result.testsRun,
        "tests_passed": result.testsRun - len(result.failures)
                        - len(result.errors),
        "failures": len(result.failures),
        "errors": len(result.errors),
        "skipped": len(result.skipped),
        "elapsed_s": round(getattr(result, "elapsed", 0.0), 2),
        "detail": dict(STATS),
    }
    if as_json:
        print(json.dumps(summary, ensure_ascii=False))
    if not result.wasSuccessful():
        for test, tb in result.failures + result.errors:
            sys.stderr.write("FAILED: %s\n%s\n" % (test, tb))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

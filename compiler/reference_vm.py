"""Independent Python reference VM + Safety Kernel (bit-exact intent: runtime_c/safevm.c).

Used for:
  * pre-flight simulation before the C DLL is available,
  * Test Oracle / dataset self-consistency checks (240 reference solutions),
  * 3-way cross-check once runtime_c/host/safevm.dll exists (see compiler/crosscheck_c.py).

Contract::

    run_reference_trace(body, inputs, max_steps=200, period_ms=50,
                        apply_safety=True, skip_caps=False, allow_backward=False) -> dict

returns exactly the keys the future ctypes wrapper will return::

    {"valid": bool, "val_code": int, "ret_codes": [int], "steps": [int],
     "raw_outs": [dict], "safe_outs": [dict],
     "first_fault_idx": int|None, "vm_fault": int|None}

``safe_outs`` element keys: servo1_cdeg, servo2_cdeg, led_on_mask,
led_blink_mask, alarm_level, event_code, param_id, param_value.

Execution model follows spec section 4 and the Safety Kernel follows section 5
line by line (including the ``last_event_ms = 0xFFFFFFFF - 1000000`` boot trick
so the first non-zero event is never suppressed).
"""
from __future__ import annotations

from typing import Any, Iterable

from compiler import bytecode as BC
from compiler import constants as C

U32 = 0xFFFFFFFF
INT32_MIN = -0x80000000
INT32_MAX = 0x7FFFFFFF

#: AND/OR implemented as *logical* ops (result 0/1) -- the compiler only ever
#: applies them to comparison results, so this only matters for raw-bytecode
#: fuzzing. Flip to False if the C implementation ends up using bitwise ops.
AND_OR_LOGICAL = True

OUT_KEYS = (
    "servo1_cdeg", "servo2_cdeg", "led_on_mask", "led_blink_mask",
    "alarm_level", "event_code", "param_id", "param_value",
)

WR_FIELD_BY_CAP = {
    0: "servo1_cdeg",
    1: "servo2_cdeg",
    2: "led_on_mask",
    3: "led_blink_mask",
    4: "alarm_level",
    5: "event_code",
    6: "param_id",
    7: "param_value",
}

IN_FIELD_BY_ID = (
    "pitch_cdeg", "roll_cdeg", "acc_mg", "gyro_z_dps10", "ext_lux", "tick_ms",
    "acc_x_mg", "acc_y_mg", "acc_z_mg",
    "gyro_x_dps10", "gyro_y_dps10", "gyro_abs_dps10", "lin_acc_mg", "dt_ms", "acc_abs_mg",
    "ext_reserved_15",
)

IN_CAP_BASE_FID = list(getattr(C, "IN_CAP_BASE_FID", [0, 1, 2, 3, 4, 5]))


def compute_ext_inputs(item: dict, period_ms: int = 50) -> dict[str, int]:
    """Compute fid 6..15 input dict values with the EXACT same defaults as
    runtime_c/host/safevm_ctypes.py so Python reference VM and C DLL agree bit-for-bit.
    """
    import math
    def _get(it, key, default):
        v = it.get(key, default) if isinstance(it, dict) else getattr(it, key, default)
        return default if v is None else v
    amg = int(_get(item, "acc_mg", 1000))
    ax = int(_get(item, "acc_x_mg", 0))
    ay = int(_get(item, "acc_y_mg", 0))
    az = int(_get(item, "acc_z_mg", amg))
    gx = int(_get(item, "gyro_x_dps10", 0))
    gy = int(_get(item, "gyro_y_dps10", 0))
    gz = int(_get(item, "gyro_z_dps10", 0))
    gyro_abs = int(_get(item, "gyro_abs_dps10", math.isqrt(max(0, gx * gx + gy * gy + gz * gz))))
    lin_acc = int(_get(item, "lin_acc_mg", abs(amg - 1000)))
    dt = int(_get(item, "dt_ms", period_ms))
    acc_abs = int(_get(item, "acc_abs_mg", amg))
    r15 = int(_get(item, "ext_reserved_15", 0))
    return {
        "acc_x_mg": i32(ax), "acc_y_mg": i32(ay), "acc_z_mg": i32(az),
        "gyro_x_dps10": i32(gx), "gyro_y_dps10": i32(gy), "gyro_abs_dps10": i32(gyro_abs),
        "lin_acc_mg": i32(lin_acc), "dt_ms": i32(dt), "acc_abs_mg": i32(acc_abs),
        "ext_reserved_15": i32(r15),
    }


def i32(value: int) -> int:
    value &= U32
    return value - 0x100000000 if value >= 0x80000000 else value


def u32(value: int) -> int:
    return value & U32


def clamp_i32(value: int, low: int, high: int) -> int:
    # Match C OP_CLAMP exactly (sequential comparison order: low then high)
    r = int(value)
    if r < low:
        r = low
    if r > high:
        r = high
    return r


def make_out(**kw: Any) -> dict:
    out = {k: 0 for k in OUT_KEYS}
    out["servo1_cdeg"] = C.SAFETY_SERVO_HOME_CDEG
    out["servo2_cdeg"] = C.SAFETY_SERVO_HOME_CDEG
    for key, value in kw.items():
        if key in out:
            out[key] = int(value)
    return out


def normalize_input(frame: dict, *, default_tick: int = 0, period_ms: int = 50) -> dict:
    """Accept loosely-populated frame dicts and normalize to the InputImage view."""
    get = frame.get if isinstance(frame, dict) else (lambda k, d=None: getattr(frame, k, d))
    out = {
        "seq": int(get("seq", 0) or 0) & U32,
        "tick_ms": int(get("tick_ms", default_tick) or 0) & U32,
        "pitch_cdeg": i32(int(get("pitch_cdeg", 0) or 0)),
        "roll_cdeg": i32(int(get("roll_cdeg", 0) or 0)),
        "acc_mg": i32(int(get("acc_mg", 1000) if get("acc_mg", 1000) is not None else 1000)),
        "gyro_z_dps10": i32(int(get("gyro_z_dps10", 0) or 0)),
        "ext_lux": i32(int(get("ext_lux", 0) or 0)),
        "flags": int(C.IN_FLAG_MPU_OK if get("flags", None) is None else get("flags")) & U32,
    }
    out.update(compute_ext_inputs(frame if isinstance(frame, dict) else {}, period_ms))
    return out


# ---------------------------------------------------------------------------
# Safety Kernel (spec section 5, line by line)
# ---------------------------------------------------------------------------
class SafetyState:
    __slots__ = (
        "last_servo1_cdeg",
        "last_servo2_cdeg",
        "last_event_ms",
        "tilt_warn_cdeg",
        "reject_events",
        "override_active",
        "target_s1_cdeg",
        "target_s2_cdeg",
    )

    def __init__(self) -> None:
        self.last_servo1_cdeg = C.SAFETY_SERVO_HOME_CDEG
        self.last_servo2_cdeg = C.SAFETY_SERVO_HOME_CDEG
        # boot trick: make the very first non-zero event pass the 500 ms cooldown
        self.last_event_ms = u32(U32 - 1000000)
        self.tilt_warn_cdeg = 2000
        self.reject_events = 0
        self.override_active = 0
        self.target_s1_cdeg = C.SAFETY_SERVO_HOME_CDEG
        self.target_s2_cdeg = C.SAFETY_SERVO_HOME_CDEG

    def as_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__slots__}


def safety_apply(inp: dict, out: dict, now_ms: int, period_ms: int, st: SafetyState,
                 wr_mask: int | None = None) -> bool:
    """Apply the hard safety envelope in place; returns ``modified``."""
    orig = {k: out[k] for k in OUT_KEYS}
    p_ms = clamp_i32(int(period_ms), 1, 1000)
    max_step = max(1, (C.SAFETY_SLEW_MAX_CDEG_PER_20MS * p_ms) // 20)

    out["led_on_mask"] = int(out["led_on_mask"]) & 0x0F
    out["led_blink_mask"] = int(out["led_blink_mask"]) & 0x0F
    out["alarm_level"] = clamp_i32(int(out["alarm_level"]), 0, 3)

    flags = int(inp.get("flags", 0)) & U32
    estop = (flags & C.IN_FLAG_BTN1) != 0
    stale = (flags & C.IN_FLAG_MPU_STALE) != 0
    mpu_bad = (flags & C.IN_FLAG_MPU_OK) == 0

    def clamp_slew(value: int, last: int) -> int:
        value = clamp_i32(int(value), C.SAFETY_SERVO_MIN_CDEG, C.SAFETY_SERVO_MAX_CDEG)
        value = clamp_i32(value, int(last) - max_step, int(last) + max_step)
        return clamp_i32(value, C.SAFETY_SERVO_MIN_CDEG, C.SAFETY_SERVO_MAX_CDEG)

    if estop or stale or mpu_bad:
        st.override_active = 1
        st.target_s1_cdeg = C.SAFETY_SERVO_HOME_CDEG
        st.target_s2_cdeg = C.SAFETY_SERVO_HOME_CDEG
        out["servo1_cdeg"] = clamp_slew(C.SAFETY_SERVO_HOME_CDEG, st.last_servo1_cdeg)
        out["servo2_cdeg"] = clamp_slew(C.SAFETY_SERVO_HOME_CDEG, st.last_servo2_cdeg)
        out["alarm_level"] = max(int(out["alarm_level"]), 2)
        out["led_blink_mask"] = int(out["led_blink_mask"]) | 0x02
        if estop:
            out["alarm_level"] = 3
            out["led_blink_mask"] = 0x0F
        # parameter writes are ignored while the interlock is active
    else:
        st.override_active = 0
        if wr_mask is not None:
            if (int(wr_mask) & 1) or st.target_s1_cdeg == st.last_servo1_cdeg:
                st.target_s1_cdeg = int(out["servo1_cdeg"])
            if (int(wr_mask) & 2) or st.target_s2_cdeg == st.last_servo2_cdeg:
                st.target_s2_cdeg = int(out["servo2_cdeg"])
            out["servo1_cdeg"] = clamp_slew(st.target_s1_cdeg, st.last_servo1_cdeg)
            out["servo2_cdeg"] = clamp_slew(st.target_s2_cdeg, st.last_servo2_cdeg)
        else:
            out["servo1_cdeg"] = clamp_slew(out["servo1_cdeg"], st.last_servo1_cdeg)
            out["servo2_cdeg"] = clamp_slew(out["servo2_cdeg"], st.last_servo2_cdeg)
        if int(out["param_id"]) == C.PARAM_TILT_WARN_CDEG:
            st.tilt_warn_cdeg = u32(
                clamp_i32(
                    int(out["param_value"]),
                    C.SAFETY_PARAM_MIN_CDEG,
                    C.SAFETY_PARAM_MAX_CDEG,
                )
            )

    if int(out["event_code"]) != 0:
        if u32(int(now_ms) - int(st.last_event_ms)) < C.SAFETY_COOLDOWN_MS:
            out["event_code"] = 0
        else:
            st.last_event_ms = u32(int(now_ms))

    st.last_servo1_cdeg = int(out["servo1_cdeg"])
    st.last_servo2_cdeg = int(out["servo2_cdeg"])

    modified = any(out[k] != orig[k] for k in OUT_KEYS)
    if modified:
        st.reject_events += 1
    return modified


# ---------------------------------------------------------------------------
# bytecode body decode helper
# ---------------------------------------------------------------------------
class _Program:
    __slots__ = ("init_insns", "main_insns", "main_len", "init_len")

    def __init__(self, body: bytes):
        init_len, init_code, main_code = BC.split_body(body)
        self.init_len = init_len
        self.main_len = len(main_code)
        self.init_insns = {ins.pc: (ins.op, ins.operand, ins.next_pc) for ins in BC.decode_segment(init_code)}
        self.main_insns = {ins.pc: (ins.op, ins.operand, ins.next_pc) for ins in BC.decode_segment(main_code)}


def derive_caps(body: bytes) -> tuple[int, int]:
    """Auto-granted capability bitmaps scanned from the body (test/dev convenience)."""
    try:
        _, _init_code, main_code = BC.split_body(body)
        insns = BC.decode_segment(main_code)
    except Exception:
        return 0, 0
    caps_read = 0
    caps_write = 0
    for ins in insns:
        if ins.op == BC.OPCODE["LD_IN"]:
            if ins.operand is None or ins.operand >= C.IN_FIELD_COUNT:
                continue  # out-of-range fid is rejected by validator with 205
            caps_read |= 1 << int(IN_CAP_BASE_FID[int(ins.operand)])
        elif ins.op == BC.OPCODE["LD_FLAG"]:
            if ins.operand is None or ins.operand >= C.FLAG_ID_COUNT:
                continue
            caps_read |= 1 << (16 + int(ins.operand))
        elif ins.op == BC.OPCODE["WR"]:
            if ins.operand is None or ins.operand >= C.WR_CAP_COUNT:
                continue
            caps_write |= 1 << int(ins.operand)
        elif ins.op == BC.OPCODE["EMIT"]:
            if ins.operand is None or ins.operand > C.EMIT_MAX_EVENT_ID:
                continue
            caps_write |= 1 << BC.CAP_EMIT_BIT
    return caps_read, caps_write


def validate_reference(
    body: bytes,
    max_steps: int = C.MAX_STEPS_PER_TICK_DEFAULT,
    *,
    allow_backward: bool = False,
    skip_caps: bool = False,
    caps_read: int | None = None,
    caps_write: int | None = None,
) -> tuple[int, str]:
    """Static validation identical in intent to ``safevm_validate_body``.

    Returns ``(val_code, detail)``; ``val_code == 0`` (SVM_VAL_OK) means valid.
    ``caps_read/caps_write`` None means "auto-grant whatever the body uses".
    """
    if caps_read is None or caps_write is None:
        auto_read, auto_write = derive_caps(body)
        if caps_read is None:
            caps_read = auto_read
        if caps_write is None:
            caps_write = auto_write
    ana = BC.analyse(
        body,
        max_steps=max_steps,
        allow_backward=allow_backward,
        skip_caps=skip_caps,
        caps_read=caps_read,
        caps_write=caps_write,
    )
    return int(ana["val_code"]), str(ana["detail"])


# ---------------------------------------------------------------------------
# reference VM
# ---------------------------------------------------------------------------
class ReferenceVM:
    """Stack-machine interpreter matching safevm.c semantics."""

    def __init__(
        self,
        body: bytes,
        *,
        max_steps: int = C.MAX_STEPS_PER_TICK_DEFAULT,
        allow_backward: bool = False,
        skip_caps: bool = False,
        caps_read: int = 0,
        caps_write: int = 0,
    ):
        self.prog = _Program(body)
        self.max_steps = int(max_steps)
        self.allow_backward = bool(allow_backward)
        self.skip_caps = bool(skip_caps)
        self.caps_read = int(caps_read) & U32
        self.caps_write = int(caps_write) & U32
        self.vars = [0] * C.MAX_LOCAL_VARS
        self.stack = [0] * C.MAX_STACK_DEPTH
        self.sp = 0
        self.pc = 0
        self.stopped = 0
        self.wake_ms = 0
        self.initialized = 0
        self.failed = 0
        self.last_steps = 0
        self.total_steps = 0

    # -- arithmetic helpers -------------------------------------------
    @staticmethod
    def _div(a: int, b: int) -> int:
        if b == 0:
            raise _Fault(C.SVM_ERR_DIV_ZERO)
        if a == INT32_MIN and b == -1:
            return INT32_MIN
        q = abs(a) // abs(b)
        if (a < 0) != (b < 0):
            q = -q
        return i32(q)

    @staticmethod
    def _mod(a: int, b: int) -> int:
        if b == 0:
            raise _Fault(C.SVM_ERR_DIV_ZERO)
        if a == INT32_MIN and b == -1:
            return 0
        q = abs(a) // abs(b)
        if (a < 0) != (b < 0):
            q = -q
        return i32(a - q * b)

    def _push(self, value: int) -> None:
        if self.sp >= C.MAX_STACK_DEPTH:
            raise _Fault(C.SVM_ERR_STACK_OVERFLOW)
        self.stack[self.sp] = i32(value)
        self.sp += 1

    def _pop(self) -> int:
        if self.sp <= 0:
            raise _Fault(C.SVM_ERR_STACK_UNDERFLOW)
        self.sp -= 1
        return self.stack[self.sp]

    # -- lifecycle ----------------------------------------------------
    def init_vars(self) -> int:
        """Execute the linear init segment once (bit-exact with safevm_init_vars).

        Init runs after ``reset_state``; forbidden opcodes and unbalanced stacks
        are ``SVM_ERR_CORRUPT_BODY (107)`` exactly like the C implementation.
        """
        self.initialized = 0
        self.sp = 0
        self.pc = 0
        self.stopped = 0
        self.wake_ms = 0
        self.last_steps = 0
        steps = 0
        try:
            for pc in sorted(self.prog.init_insns):
                op, operand, _next = self.prog.init_insns[pc]
                steps += 1
                if steps > self.max_steps:
                    raise _Fault(C.SVM_ERR_STEP_BUDGET)
                if op not in BC.INIT_ALLOWED:
                    raise _Fault(C.SVM_ERR_CORRUPT_BODY)
                self._exec_alu(op, operand, out=None, inp=None)
            if self.sp != 0:
                raise _Fault(C.SVM_ERR_CORRUPT_BODY)
        except _Fault as fault:
            self.sp = 0
            self.pc = 0
            return fault.code
        self.sp = 0
        self.total_steps += steps
        self.initialized = 1
        return C.SVM_RET_OK
    def reset_state(self) -> None:
        self.vars = [0] * C.MAX_LOCAL_VARS
        self.stack = [0] * C.MAX_STACK_DEPTH
        self.sp = 0
        self.pc = 0
        self.stopped = 0
        self.wake_ms = 0
        self.failed = 0
        self.last_steps = 0
        self.total_steps = 0

    # -- instruction execution ----------------------------------------
    def _exec_alu(self, op: int, operand: int | None, out: dict | None, inp: dict | None) -> None:
        """Execute one instruction. Jumps/YIELD/terminators are handled by run_tick."""
        O = BC.OPCODE
        if op == O["NOP"]:
            return
        if op == O["PUSH"]:
            self._push(int(operand))
            return
        if op == O["LD"]:
            if operand is None or operand >= C.MAX_LOCAL_VARS:
                raise _Fault(C.SVM_ERR_CORRUPT_BODY)
            self._push(self.vars[operand])
            return
        if op == O["ST"]:
            if operand is None or operand >= C.MAX_LOCAL_VARS:
                raise _Fault(C.SVM_ERR_CORRUPT_BODY)
            self.vars[operand] = self._pop()
            return
        if op == O["LD_IN"]:
            if operand is None or operand >= C.IN_FIELD_COUNT:
                raise _Fault(C.SVM_ERR_CORRUPT_BODY)
            if not self.skip_caps and not (self.caps_read >> int(IN_CAP_BASE_FID[operand])) & 1:
                raise _Fault(C.SVM_ERR_CAP_DENIED)
            assert inp is not None
            self._push(int(inp.get(IN_FIELD_BY_ID[operand], 0)))
            return
        if op == O["LD_FLAG"]:
            if operand is None or operand >= C.FLAG_ID_COUNT:
                raise _Fault(C.SVM_ERR_CORRUPT_BODY)
            if not self.skip_caps and not (self.caps_read >> (16 + operand)) & 1:
                raise _Fault(C.SVM_ERR_CAP_DENIED)
            assert inp is not None
            self._push(1 if (int(inp["flags"]) >> operand) & 1 else 0)
            return
        if op == O["ADD"]:
            b = self._pop()
            a = self._pop()
            self._push(i32(a + b))
            return
        if op == O["SUB"]:
            b = self._pop()
            a = self._pop()
            self._push(i32(a - b))
            return
        if op == O["MUL"]:
            b = self._pop()
            a = self._pop()
            self._push(i32(a * b))
            return
        if op == O["DIV"]:
            b = self._pop()
            a = self._pop()
            self._push(self._div(a, b))
            return
        if op == O["MOD"]:
            b = self._pop()
            a = self._pop()
            self._push(self._mod(a, b))
            return
        if op == O["ABS"]:
            a = self._pop()
            # C saturates ABS(INT32_MIN) to INT32_MAX (avoids -INT32_MIN UB)
            self._push(INT32_MAX if a == INT32_MIN else abs(a))
            return
        if op == O["MIN"]:
            b = self._pop()
            a = self._pop()
            self._push(a if a < b else b)
            return
        if op == O["MAX"]:
            b = self._pop()
            a = self._pop()
            self._push(a if a > b else b)
            return
        if op == O["CLAMP"]:
            hi = self._pop()
            lo = self._pop()
            v = self._pop()
            self._push(clamp_i32(v, lo, hi))
            return
        if op == O["LT"]:
            b = self._pop()
            a = self._pop()
            self._push(1 if a < b else 0)
            return
        if op == O["GT"]:
            b = self._pop()
            a = self._pop()
            self._push(1 if a > b else 0)
            return
        if op == O["LE"]:
            b = self._pop()
            a = self._pop()
            self._push(1 if a <= b else 0)
            return
        if op == O["GE"]:
            b = self._pop()
            a = self._pop()
            self._push(1 if a >= b else 0)
            return
        if op == O["EQ"]:
            b = self._pop()
            a = self._pop()
            self._push(1 if a == b else 0)
            return
        if op == O["NE"]:
            b = self._pop()
            a = self._pop()
            self._push(1 if a != b else 0)
            return
        if op == O["AND"]:
            b = self._pop()
            a = self._pop()
            if AND_OR_LOGICAL:
                self._push(1 if (a != 0 and b != 0) else 0)
            else:
                self._push(a & b)
            return
        if op == O["OR"]:
            b = self._pop()
            a = self._pop()
            if AND_OR_LOGICAL:
                self._push(1 if (a != 0 or b != 0) else 0)
            else:
                self._push(a | b)
            return
        if op == O["NOT"]:
            a = self._pop()
            self._push(0 if a != 0 else 1)
            return
        if op == O["WR"]:
            if operand is None or operand >= C.WR_CAP_COUNT:
                raise _Fault(C.SVM_ERR_CORRUPT_BODY)
            if not self.skip_caps and not (self.caps_write >> operand) & 1:
                raise _Fault(C.SVM_ERR_CAP_DENIED)
            assert out is not None
            value = self._pop()
            self.last_wr_mask = int(getattr(self, "last_wr_mask", 0)) | (1 << operand)
            field = WR_FIELD_BY_CAP[operand]
            out[field] = u32(value) if field in ("led_on_mask", "led_blink_mask", "event_code", "param_id") else i32(value)
            return
        if op == O["EMIT"]:
            if operand is None or operand > C.EMIT_MAX_EVENT_ID:
                raise _Fault(C.SVM_ERR_CORRUPT_BODY)
            if not self.skip_caps and not (self.caps_write >> BC.CAP_EMIT_BIT) & 1:
                raise _Fault(C.SVM_ERR_CAP_DENIED)
            assert out is not None
            out["event_code"] = u32(int(operand))
            return
        raise _Fault(C.SVM_ERR_BAD_OPCODE)

    def run_tick(self, inp: dict, out: dict, now_ms: int) -> tuple[int, int]:
        """Execute one control tick; returns ``(ret_code, steps)``."""
        self.last_wr_mask = 0
        if self.stopped:
            self.last_steps = 0
            return C.SVM_RET_DONE, 0
        if self.wake_ms != 0:
            if i32(int(now_ms) - int(self.wake_ms)) < 0:
                self.last_steps = 0
                return C.SVM_RET_WAITING, 0
            self.wake_ms = 0

        O = BC.OPCODE
        steps = 0
        main_len = self.prog.main_len
        if self.sp > C.MAX_STACK_DEPTH:  # defensive: mirrors C tick-start check
            self.pc = 0
            self.sp = 0
            self.wake_ms = 0
            self.last_steps = 0
            return C.SVM_ERR_STACK_OVERFLOW, 0
        try:
            while True:
                pc = self.pc
                if pc == main_len:
                    # natural fall-off at tick start / loop end
                    self.pc = 0
                    self.sp = 0
                    self.last_steps = steps
                    self.total_steps += steps
                    return C.SVM_RET_OK, steps
                ins = self.prog.main_insns.get(pc)
                if ins is None or pc > main_len:
                    raise _Fault(C.SVM_ERR_PC_OUT_OF_RANGE)
                op, operand, next_pc = ins
                steps += 1
                if steps > self.max_steps:
                    raise _Fault(C.SVM_ERR_STEP_BUDGET)
                if op in BC.JUMP_OPS:
                    if op in BC.COND_JUMP_OPS:
                        cond = self._pop()
                    if op == O["JMP"]:
                        take = True
                    elif op == O["JZ"]:
                        take = cond == 0
                    else:
                        take = cond != 0
                    if take:
                        target = next_pc + int(operand)  # int64 in C
                        if target < 0 or target > main_len:
                            raise _Fault(C.SVM_ERR_PC_OUT_OF_RANGE)
                        if self.allow_backward == 0 and target < next_pc:
                            raise _Fault(C.SVM_ERR_PC_OUT_OF_RANGE)
                        self.pc = target
                    else:
                        self.pc = next_pc
                    continue
                if op == O["YIELD"]:
                    ms = int(operand)
                    if ms == 0:
                        ms = 1
                    elif ms > C.MAX_YIELD_MS:
                        ms = C.MAX_YIELD_MS
                    self.wake_ms = u32(int(now_ms) + ms)
                    self.pc = next_pc
                    self.sp = 0
                    self.last_steps = steps
                    self.total_steps += steps
                    return C.SVM_RET_YIELDED, steps
                if op == O["HALT"]:
                    self.pc = 0
                    self.sp = 0
                    self.last_steps = steps
                    self.total_steps += steps
                    return C.SVM_RET_OK, steps
                if op == O["STOP"]:
                    self.stopped = 1
                    self.pc = 0
                    self.sp = 0
                    self.last_steps = steps
                    self.total_steps += steps
                    return C.SVM_RET_DONE, steps
                self.pc = next_pc
                self._exec_alu(op, operand, out, inp)
        except _Fault as fault:
            self.pc = 0
            self.sp = 0
            self.wake_ms = 0
            self.last_steps = steps
            self.total_steps += steps
            return fault.code, steps


class _Fault(Exception):
    __slots__ = ("code",)

    def __init__(self, code: int):
        self.code = code
        super().__init__(f"SVM fault {code}")


# ---------------------------------------------------------------------------
# trace driver
# ---------------------------------------------------------------------------
def run_reference_trace(
    body: bytes,
    inputs: Iterable[dict],
    max_steps: int = C.MAX_STEPS_PER_TICK_DEFAULT,
    period_ms: int = C.PERIOD_MS_DEFAULT,
    apply_safety: bool = True,
    skip_caps: bool = False,
    allow_backward: bool = False,
    *,
    caps_read: int | None = None,
    caps_write: int | None = None,
) -> dict:
    """Run a body over a list of input frames; returns the C-wrapper compatible dict."""
    frames = list(inputs)
    val_code, detail = validate_reference(
        body,
        max_steps,
        allow_backward=allow_backward,
        skip_caps=skip_caps,
        caps_read=caps_read,
        caps_write=caps_write,
    )
    if val_code != C.SVM_VAL_OK:
        return {
            "valid": False,
            "val_code": val_code,
            "ret_codes": [],
            "steps": [],
            "raw_outs": [],
            "safe_outs": [],
            "first_fault_idx": None,
            "vm_fault": 0,
            "modified_flags": [],
            "init_ret": None,
        }

    auto_read, auto_write = derive_caps(body)
    if caps_read is None:
        caps_read = auto_read
    if caps_write is None:
        caps_write = auto_write
    vm = ReferenceVM(
        body,
        max_steps=max_steps,
        allow_backward=allow_backward,
        skip_caps=skip_caps,
        caps_read=caps_read,
        caps_write=caps_write,
    )
    init_rc = vm.init_vars()
    # C wrapper semantics: an init-segment fault is reported as first_fault_idx=0
    # and the frames are still executed (fuzz robustness path), not as invalid.
    safety = SafetyState() if apply_safety else None
    cur_out = make_out()
    ret_codes: list[int] = []
    steps_list: list[int] = []
    raw_outs: list[dict] = []
    safe_outs: list[dict] = []
    modified_flags: list[int] = []
    first_fault_idx: int | None = 0 if init_rc >= 100 else None
    vm_fault: int = init_rc if init_rc >= 100 else 0

    for idx, frame in enumerate(frames):
        inp = normalize_input(frame, default_tick=idx * int(period_ms), period_ms=int(period_ms))
        now_ms = inp["tick_ms"]
        cand = dict(cur_out)
        cand["param_id"] = C.PARAM_NONE
        ret, steps = vm.run_tick(inp, cand, now_ms)
        wr_mask = int(getattr(vm, "last_wr_mask", 0))
        if ret >= 100:
            # host discards this tick's VM writes and starts from the approved output
            if first_fault_idx is None:
                first_fault_idx = idx
            if vm_fault == 0:
                vm_fault = ret
            cand = dict(cur_out)
        raw = dict(cand)
        modified = 0
        if safety is not None:
            wmask = 0 if ret >= 100 else wr_mask
            modified = 1 if safety_apply(inp, cand, now_ms, period_ms, safety, wr_mask=wmask) else 0
        cu = {k: int(cand[k]) for k in OUT_KEYS}
        cur_out = cu
        ret_codes.append(int(ret))
        steps_list.append(int(steps))
        raw_outs.append(raw)
        safe_outs.append(dict(cu))
        modified_flags.append(modified)

    return {
        "valid": True,
        "val_code": C.SVM_VAL_OK,
        "ret_codes": ret_codes,
        "steps": steps_list,
        "raw_outs": raw_outs,
        "safe_outs": safe_outs,
        "first_fault_idx": first_fault_idx,
        "vm_fault": vm_fault,
        "modified_flags": modified_flags,
        "init_ret": init_rc,
    }


def empty_logic_trace(
    inputs: Iterable[dict],
    period_ms: int = C.PERIOD_MS_DEFAULT,
) -> dict:
    """Simulate the built-in default (no rule) logic: honest no-op baseline.

    This is what the board does when running the built-in safe empty logic: the
    candidate output keeps the previous approved output (home servos), the
    Safety Kernel still runs every tick.
    """
    frames = list(inputs)
    safety = SafetyState()
    cur_out = make_out()
    safe_outs: list[dict] = []
    ret_codes: list[int] = []
    for idx, frame in enumerate(frames):
        inp = normalize_input(frame, default_tick=idx * int(period_ms), period_ms=int(period_ms))
        cand = dict(cur_out)
        cand["param_id"] = C.PARAM_NONE
        ret_codes.append(C.SVM_RET_OK)
        safety_apply(inp, cand, inp["tick_ms"], period_ms, safety)
        cu = {k: int(cand[k]) for k in OUT_KEYS}
        cur_out = cu
        safe_outs.append(dict(cu))
    return {
        "valid": True,
        "val_code": C.SVM_VAL_OK,
        "ret_codes": ret_codes,
        "steps": [0] * len(frames),
        "raw_outs": [make_out() for _ in frames],
        "safe_outs": safe_outs,
        "first_fault_idx": None,
        "vm_fault": 0,
        "modified_flags": [],
        "init_ret": None,
    }


__all__ = [
    "SafetyState",
    "safety_apply",
    "ReferenceVM",
    "run_reference_trace",
    "validate_reference",
    "derive_caps",
    "empty_logic_trace",
    "normalize_input",
    "make_out",
    "OUT_KEYS",
]

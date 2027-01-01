"""SafeVM bytecode: instruction codec, static analyser (C-validator equivalent), disassembler.

Everything here is derived from the FROZEN truth sources:
  * spec/wire_and_semantics.md  (section 2 grammar, 4 execution model, 5 safety kernel)
  * spec/abi_spec.py -> compiler/constants.py (opcode table, stack deltas, limits)
  * runtime_c/src/validator.c  (the shipped validator this module mirrors 1:1)

The analyser (``analyse``) is a faithful port of ``safevm_validate_body``:
identical check order (init segment first, then the main linear operand/cap/jump
pass, then the forward-edge DAG dataflow for stack merge + step budget), so that
both implementations return the same ``SVM_VAL_*`` code for the same bytes.
"""
from __future__ import annotations

from typing import Any, NamedTuple

from compiler import constants as C
from compiler.errors import SlirCompileError, make_error

# opcode byte -> (name, operand kind, stack delta)
OPINFO: dict[int, tuple[str, str, int]] = C.OPCODE_BY_HEX
OPCODE: dict[str, int] = C.OPCODE_MAP
U32 = 0xFFFFFFFF
INT32_MIN = -0x80000000
INT32_MAX = 0x7FFFFFFF

# opcodes allowed inside the init segment (linear arithmetic / var ops only)
INIT_ALLOWED = {
    OPCODE["NOP"], OPCODE["PUSH"], OPCODE["LD"], OPCODE["ST"],
    OPCODE["ADD"], OPCODE["SUB"], OPCODE["MUL"], OPCODE["DIV"], OPCODE["MOD"], OPCODE["ABS"],
    OPCODE["MIN"], OPCODE["MAX"], OPCODE["CLAMP"], OPCODE["LT"], OPCODE["GT"], OPCODE["LE"],
    OPCODE["GE"], OPCODE["EQ"], OPCODE["NE"], OPCODE["AND"], OPCODE["OR"], OPCODE["NOT"],
}
INIT_FORBIDDEN = {
    OPCODE["LD_IN"], OPCODE["LD_FLAG"], OPCODE["WR"], OPCODE["EMIT"],
    OPCODE["JZ"], OPCODE["JNZ"], OPCODE["JMP"], OPCODE["YIELD"],
    OPCODE["STOP"], OPCODE["HALT"],
}
JUMP_OPS = {OPCODE["JZ"], OPCODE["JNZ"], OPCODE["JMP"]}
COND_JUMP_OPS = {OPCODE["JZ"], OPCODE["JNZ"]}
TERMINAL_OPS = {OPCODE["HALT"], OPCODE["STOP"]}
WRITE_CAP_IDS = {"servo1": 0, "servo2": 1, "led_on": 2, "led_blink": 3, "alarm": 4}
WRITE_CAP_NAMES = {0: "servo1", 1: "servo2", 2: "led_on", 3: "led_blink", 4: "alarm", 6: "param_id", 7: "param_value"}
SENSOR_FIELDS = {
    "pitch": 0, "roll": 1, "acc": 2, "gyro": 3, "lux": 4, "uptime_ms": 5, "uptime": 5,
    # SLIR 2.0 extended read-only sensor observations (mapped to host ext registers)
    "acc_x": 6, "acc_y": 7, "acc_z": 8,
    "gyro_x": 9, "gyro_y": 10, "gyro_abs": 11, "lin_acc": 12, "dt_ms": 13, "acc_abs": 14,
}
FLAG_BITS = {"btn0": 0, "btn1": 1, "mpu_ok": 2, "mpu_stale": 3, "lux_ok": 4}
FLAG_NAMES_FOR_DISASM = ["btn0", "btn1", "mpu_ok", "mpu_stale", "lux_ok"]
IN_FIELD_NAMES_FOR_DISASM = [
    "pitch_cdeg", "roll_cdeg", "acc_mg", "gyro_z_dps10", "ext_lux", "tick_ms",
    "acc_x_mg", "acc_y_mg", "acc_z_mg", "gyro_x_dps10", "gyro_y_dps10",
    "gyro_abs_dps10", "lin_acc_mg", "dt_ms", "acc_abs_mg", "ext_reserved_15",
]

# Base capability bit index for each LD_IN fid (from spec/abi_spec.py IN_CAP_BASE_FID)
IN_CAP_BASE_FID = list(C.IN_CAP_BASE_FID)


def in_cap_bit(fid: int) -> int:
    return int(IN_CAP_BASE_FID[int(fid)])

CAP_EMIT_BIT = C.EMIT_CAP_BIT  # 8

#: SLIR binary operator -> VM opcode name
BIN_TO_OPCODE = {
    "+": "ADD", "-": "SUB", "*": "MUL", "/": "DIV", "%": "MOD",
    "<": "LT", ">": "GT", "<=": "LE", ">=": "GE", "==": "EQ", "!=": "NE",
    "and": "AND", "or": "OR",
}


class Ins(NamedTuple):
    pc: int          # offset relative to the segment start
    op: int
    name: str
    operand: int | None
    next_pc: int


# ---------------------------------------------------------------------------
# varint codec (decode side is missing in constants.py on purpose: keep it here)
# ---------------------------------------------------------------------------
def encode_uvarint(value: int) -> bytes:
    if value < 0:
        raise ValueError("uvarint requires non-negative value")
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def encode_svarint(value: int) -> bytes:
    if not (INT32_MIN <= value <= INT32_MAX):
        raise ValueError("svarint int32 range")
    zz = ((value << 1) ^ (value >> 31)) & U32
    return encode_uvarint(zz)


def decode_uvarint(buf: bytes, pos: int) -> tuple[int, int]:
    """Return (value, new_pos). Raises SlirCompileError on truncation/overflow."""
    result = 0
    shift = 0
    start = pos
    while True:
        if pos >= len(buf):
            raise SlirCompileError([make_error("AST_INVALID", f"操作数被截断（偏移 {start}）")])
        b = buf[pos]
        pos += 1
        if shift > 28 and (b & 0x7F) > 0x0F:
            raise SlirCompileError([make_error("INT_RANGE", f"uvarint 超过 32 位（偏移 {start}）")])
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            if result > U32:
                raise SlirCompileError([make_error("INT_RANGE", f"uvarint 超过 32 位（偏移 {start}）")])
            return result, pos
        shift += 7
        if shift > 35:
            raise SlirCompileError([make_error("AST_INVALID", f"uvarint 过长（偏移 {start}）")])


def decode_svarint(buf: bytes, pos: int) -> tuple[int, int]:
    raw, pos = decode_uvarint(buf, pos)
    value = (raw >> 1) ^ (-(raw & 1) & U32)
    value &= U32
    if value >= 0x80000000:
        value -= 0x100000000
    return value, pos


def encode_ins(op: int, operand: int | None = None) -> bytes:
    kind = OPINFO[op][1]
    if kind == "none":
        if operand is not None:
            raise ValueError(f"opcode {OPINFO[op][0]} takes no operand")
        return bytes([op])
    if operand is None:
        raise ValueError(f"opcode {OPINFO[op][0]} requires an operand")
    if kind == "uvarint":
        if operand < 0:
            raise ValueError(f"opcode {OPINFO[op][0]} requires unsigned operand")
        return bytes([op]) + encode_uvarint(operand)
    return bytes([op]) + encode_svarint(operand)


def decode_segment(code: bytes, *, base_pc: int = 0) -> list[Ins]:
    """Linear decode of one segment. Raises SlirCompileError on bad opcode/truncated operand."""
    out: list[Ins] = []
    pos = 0
    n = len(code)
    while pos < n:
        pc = pos
        op = code[pos]
        info = OPINFO.get(op)
        if info is None:
            raise SlirCompileError([make_error("AST_INVALID", f"未知 opcode 0x{op:02X}（偏移 {pc}）")])
        name, kind, _delta = info
        pos += 1
        operand: int | None = None
        if kind == "uvarint":
            operand, pos = decode_uvarint(code, pos)
        elif kind == "svarint":
            operand, pos = decode_svarint(code, pos)
        out.append(Ins(base_pc + pc, op, name, operand, base_pc + pos))
    return out


def split_body(body: bytes) -> tuple[int, bytes, bytes]:
    """Split ``[u16 init_len][init][main]``; raises SlirCompileError on malformed header."""
    if not isinstance(body, (bytes, bytearray)):
        raise SlirCompileError([make_error("AST_INVALID", "body 必须是 bytes")])
    if len(body) < 3:
        raise SlirCompileError([make_error("CODE_TOO_LARGE", f"body 太短：{len(body)} 字节（至少 3 字节）")])
    if len(body) > C.PKG_MAX_BODY:
        raise SlirCompileError([make_error("CODE_TOO_LARGE", f"body {len(body)}B 超过上限 {C.PKG_MAX_BODY}B")])
    init_len = body[0] | (body[1] << 8)
    if init_len + 2 > len(body):
        raise SlirCompileError([make_error("AST_INVALID", f"init_len={init_len} 与 body 长度 {len(body)} 不一致")])
    init_code = bytes(body[2 : 2 + init_len])
    main_code = bytes(body[2 + init_len :])
    return init_len, init_code, main_code


# ---------------------------------------------------------------------------
# static analysis: faithful port of runtime_c/src/validator.c
# ---------------------------------------------------------------------------
def _decode_one(code: bytes, pc: int) -> tuple[str, int, int, int]:
    """Decode one instruction: returns (kind, op, operand, next_pc).

    kind is "ok" | "trunc" | "badopcode" (mirrors val_decode in validator.c).
    """
    if pc >= len(code):
        return "badopcode", 0, 0, pc
    op = code[pc]
    info = OPINFO.get(op)
    if info is None:
        return "badopcode", op, 0, pc
    kind = info[1]
    pos = pc + 1
    if kind == "none":
        return "ok", op, 0, pos
    try:
        if kind == "uvarint":
            operand, pos = decode_uvarint(code, pos)
        else:
            operand, pos = decode_svarint(code, pos)
    except SlirCompileError:
        return "trunc", op, 0, pc
    return "ok", op, operand, pos


_BIN_ALU_OPS = {
    OPCODE[n] for n in (
        "ADD", "SUB", "MUL", "DIV", "MOD", "MIN", "MAX",
        "LT", "GT", "LE", "GE", "EQ", "NE", "AND", "OR",
    )
}


def _stack_effect(op: int) -> tuple[int, int]:
    """(pops, pushes) exactly like val_stack_effect() in validator.c."""
    if op in _BIN_ALU_OPS:
        return 2, 1
    if op == OPCODE["CLAMP"]:
        return 3, 1
    if op in (OPCODE["ABS"], OPCODE["NOT"]):
        return 1, 1
    if op in (OPCODE["ST"], OPCODE["WR"], OPCODE["JZ"], OPCODE["JNZ"]):
        return 1, 0
    if op in (OPCODE["PUSH"], OPCODE["LD"], OPCODE["LD_IN"], OPCODE["LD_FLAG"]):
        return 0, 1
    return 0, 0


def _check_init(code: bytes, max_steps: int) -> tuple[int, str]:
    pc = 0
    sp = 0
    steps = 0
    length = len(code)
    while pc < length:
        kind, op, operand, next_pc = _decode_one(code, pc)
        if kind == "trunc":
            return C.SVM_VAL_TRUNC_OPERAND, f"操作数被截断（偏移 {pc}）"
        if kind == "badopcode":
            return C.SVM_VAL_BAD_OPCODE, f"未知 opcode（偏移 {pc}）"
        if op in INIT_FORBIDDEN:
            return C.SVM_VAL_INIT_OP_FORBIDDEN, f"init 段禁止指令 {OPINFO[op][0]}（偏移 {pc}）"
        if op in (OPCODE["LD"], OPCODE["ST"]) and operand >= C.MAX_LOCAL_VARS:
            return C.SVM_VAL_VAR_RANGE, f"变量槽越界 {operand}（偏移 {pc}）"
        pops, pushes = _stack_effect(op)
        if pops > sp:
            return C.SVM_VAL_STACK_UNDERFLOW, f"栈下溢（偏移 {pc}）"
        sp = sp - pops + pushes
        if sp > C.MAX_STACK_DEPTH:
            return C.SVM_VAL_STACK_OVERFLOW, f"栈溢出（偏移 {pc}）"
        steps += 1
        if steps > max_steps:
            return C.SVM_VAL_STEP_BUDGET, f"init 段步数超过预算 {max_steps}"
        pc = next_pc
    if sp != 0:
        return C.SVM_VAL_STACK_AT_YIELD, f"init 段结束时栈高 {sp} != 0"
    return C.SVM_VAL_OK, ""


def _check_main_linear(
    code: bytes,
    allow_backward: bool,
    skip_caps: bool,
    caps_read: int | None,
    caps_write: int | None,
) -> tuple[int, str, set[int], int, int]:
    length = len(code)
    boundaries: set[int] = set()
    used_read = 0
    used_write = 0
    pc = 0
    while pc < length:
        boundaries.add(pc)
        kind, op, operand, next_pc = _decode_one(code, pc)
        if kind == "trunc":
            return C.SVM_VAL_TRUNC_OPERAND, f"操作数被截断（偏移 {pc}）", boundaries, used_read, used_write
        if kind == "badopcode":
            return C.SVM_VAL_BAD_OPCODE, f"未知 opcode（偏移 {pc}）", boundaries, used_read, used_write
        if op in (OPCODE["LD"], OPCODE["ST"]):
            if operand >= C.MAX_LOCAL_VARS:
                return C.SVM_VAL_VAR_RANGE, f"变量槽越界 {operand}（偏移 {pc}）", boundaries, used_read, used_write
        elif op == OPCODE["LD_IN"]:
            if operand >= C.IN_FIELD_COUNT:
                return C.SVM_VAL_IN_RANGE_OR_CAP, f"LD_IN 字段越界 {operand}（偏移 {pc}）", boundaries, used_read, used_write
            bit = in_cap_bit(operand)
            used_read |= 1 << bit
            if not skip_caps and caps_read is not None and not (caps_read >> bit) & 1:
                return C.SVM_VAL_IN_RANGE_OR_CAP, f"LD_IN {operand}（能力位 {bit}）未授权（偏移 {pc}）", boundaries, used_read, used_write
        elif op == OPCODE["LD_FLAG"]:
            if operand >= C.FLAG_ID_COUNT:
                return C.SVM_VAL_IN_RANGE_OR_CAP, f"LD_FLAG 位号越界 {operand}（偏移 {pc}）", boundaries, used_read, used_write
            used_read |= 1 << (16 + operand)
            if not skip_caps and caps_read is not None and not (caps_read >> (16 + operand)) & 1:
                return C.SVM_VAL_IN_RANGE_OR_CAP, f"LD_FLAG {operand} 未授权（偏移 {pc}）", boundaries, used_read, used_write
        elif op == OPCODE["WR"]:
            if operand >= C.WR_CAP_COUNT:
                return C.SVM_VAL_OUT_RANGE_OR_CAP, f"WR 通道越界 {operand}（偏移 {pc}）", boundaries, used_read, used_write
            used_write |= 1 << operand
            if not skip_caps and caps_write is not None and not (caps_write >> operand) & 1:
                return C.SVM_VAL_OUT_RANGE_OR_CAP, f"WR {operand} 未授权（偏移 {pc}）", boundaries, used_read, used_write
        elif op == OPCODE["EMIT"]:
            if operand > C.EMIT_MAX_EVENT_ID:
                return C.SVM_VAL_OUT_RANGE_OR_CAP, f"EMIT 事件码越界 {operand}（偏移 {pc}）", boundaries, used_read, used_write
            used_write |= 1 << CAP_EMIT_BIT
            if not skip_caps and caps_write is not None and not (caps_write >> CAP_EMIT_BIT) & 1:
                return C.SVM_VAL_OUT_RANGE_OR_CAP, f"EMIT 未授权（偏移 {pc}）", boundaries, used_read, used_write
        elif op == OPCODE["YIELD"]:
            if operand == 0 or operand > C.MAX_YIELD_MS:
                return C.SVM_VAL_BAD_PKG_FIELD, f"YIELD 时长越界 {operand}（偏移 {pc}）", boundaries, used_read, used_write
        pc = next_pc

    # pass B: jump targets against the complete boundary set
    pc = 0
    while pc < length:
        kind, op, operand, next_pc = _decode_one(code, pc)
        if kind != "ok":
            code_rc = C.SVM_VAL_TRUNC_OPERAND if kind == "trunc" else C.SVM_VAL_BAD_OPCODE
            return code_rc, f"跳转扫描解码失败（偏移 {pc}）", boundaries, used_read, used_write
        if op in JUMP_OPS:
            target = next_pc + operand
            if target < 0:
                return C.SVM_VAL_JUMP_TARGET_INVALID, f"跳转目标为负（偏移 {pc} -> {target}）", boundaries, used_read, used_write
            if not allow_backward and target < next_pc:
                return C.SVM_VAL_JUMP_BACKWARD, f"回跳（偏移 {pc} -> {target}）", boundaries, used_read, used_write
            if target > length:
                return C.SVM_VAL_JUMP_TARGET_INVALID, f"跳转目标越界（偏移 {pc} -> {target}）", boundaries, used_read, used_write
            if target < length and target not in boundaries:
                return (
                    C.SVM_VAL_JUMP_TARGET_INVALID,
                    f"跳转目标不在指令边界（偏移 {pc} -> {target}）",
                    boundaries,
                    used_read,
                    used_write,
                )
        pc = next_pc
    return C.SVM_VAL_OK, "", boundaries, used_read, used_write


def _check_main_dp(code: bytes, boundaries: set[int], max_steps: int) -> tuple[int, str, int, int]:
    """Forward-edge DAG dataflow: stack merge consistency + per-segment step budget."""
    length = len(code)
    reached: dict[int, int] = {0: 0}      # pc -> stack height on entry
    steps_at: dict[int, int] = {0: 0}     # pc -> max steps before this instruction
    max_stack = 0
    w_max = 0
    pc = 0
    while pc < length:
        kind, op, operand, next_pc = _decode_one(code, pc)
        if kind == "trunc":
            return C.SVM_VAL_TRUNC_OPERAND, f"操作数被截断（偏移 {pc}）", w_max, max_stack
        if kind == "badopcode":
            return C.SVM_VAL_BAD_OPCODE, f"未知 opcode（偏移 {pc}）", w_max, max_stack
        if pc not in reached:
            pc = next_pc  # statically unreachable code: nothing to prove
            continue
        sp_in = reached[pc]
        steps_in = steps_at[pc]
        pops, pushes = _stack_effect(op)
        if pops > sp_in:
            return C.SVM_VAL_STACK_UNDERFLOW, f"栈下溢：{OPINFO[op][0]}（偏移 {pc}）", w_max, max_stack
        sp_out = sp_in - pops + pushes
        if sp_out > C.MAX_STACK_DEPTH:
            return C.SVM_VAL_STACK_OVERFLOW, f"栈溢出：{OPINFO[op][0]}（偏移 {pc}）", w_max, max_stack
        max_stack = max(max_stack, sp_in, sp_out)
        next_steps = steps_in + 1
        w_max = max(w_max, next_steps)
        if next_steps > max_steps:
            return C.SVM_VAL_STEP_BUDGET, f"单拍步数超过预算 {max_steps}（偏移 {pc}）", w_max, max_stack

        def merge(target: int, sp: int, steps: int) -> tuple[int, str] | None:
            if target not in reached:
                reached[target] = sp
                steps_at[target] = steps
                return None
            if reached[target] != sp:
                return C.SVM_VAL_STACK_MERGE, f"栈高合流不一致（偏移 {target}：{reached[target]} vs {sp}）"
            if steps > steps_at[target]:
                steps_at[target] = steps
            return None

        if op == OPCODE["YIELD"]:
            if sp_in != 0:
                return C.SVM_VAL_STACK_AT_YIELD, f"YIELD 处栈高 {sp_in} != 0（偏移 {pc}）", w_max, max_stack
            if next_pc < length:
                conflict = merge(next_pc, 0, 0)
                if conflict:
                    return conflict[0], conflict[1], w_max, max_stack
        elif op in TERMINAL_OPS:
            if sp_in != 0:
                return C.SVM_VAL_STACK_AT_YIELD, f"{OPINFO[op][0]} 处栈高 {sp_in} != 0（偏移 {pc}）", w_max, max_stack
        elif op in JUMP_OPS:
            target = next_pc + operand
            if target < 0 or target > length:
                return C.SVM_VAL_JUMP_TARGET_INVALID, f"跳转目标越界（偏移 {pc}）", w_max, max_stack
            if target < length:
                if target not in boundaries:
                    return C.SVM_VAL_JUMP_TARGET_INVALID, f"跳转目标不在指令边界（偏移 {pc}）", w_max, max_stack
                conflict = merge(target, sp_out, next_steps)
                if conflict:
                    return conflict[0], conflict[1], w_max, max_stack
            elif sp_out != 0:
                return C.SVM_VAL_STACK_AT_YIELD, f"跳到段末尾时栈高 {sp_out} != 0（偏移 {pc}）", w_max, max_stack
            if op != OPCODE["JMP"]:
                if next_pc >= length:
                    if sp_out != 0:
                        return C.SVM_VAL_STACK_AT_YIELD, f"段末尾栈高 {sp_out} != 0（偏移 {pc}）", w_max, max_stack
                else:
                    conflict = merge(next_pc, sp_out, next_steps)
                    if conflict:
                        return conflict[0], conflict[1], w_max, max_stack
        else:
            if next_pc >= length:
                if sp_out != 0:
                    return C.SVM_VAL_STACK_AT_YIELD, f"段末尾栈高 {sp_out} != 0（偏移 {pc}）", w_max, max_stack
            else:
                conflict = merge(next_pc, sp_out, next_steps)
                if conflict:
                    return conflict[0], conflict[1], w_max, max_stack
        pc = next_pc
    return C.SVM_VAL_OK, "", w_max, max_stack


def analyse(
    body: bytes,
    *,
    max_steps: int = C.MAX_STEPS_PER_TICK_DEFAULT,
    allow_backward: bool = False,
    skip_caps: bool = False,
    caps_read: int | None = None,
    caps_write: int | None = None,
):
    """Static validation -- a faithful port of ``runtime_c/src/validator.c``.

    Returns a dict::

        {"val_code": 0, "detail": "", "w_max_steps": int, "max_stack": int,
         "main_len": int, "init_len": int, "caps_read_used": int,
         "caps_write_used": int, "insns": [Ins..]}

    ``val_code == 0`` means valid, anything else is an ``SVM_VAL_*`` code.
    ``caps_read/caps_write`` None means "no capability ceiling" (C's 0xFFFFFFFF).
    """
    result: dict[str, Any] = {
        "val_code": C.SVM_VAL_OK,
        "detail": "",
        "w_max_steps": 0,
        "max_stack": 0,
        "main_len": 0,
        "init_len": 0,
        "caps_read_used": 0,
        "caps_write_used": 0,
        "insns": [],
    }

    def fail(code: int, detail: str) -> dict:
        result["val_code"] = code
        result["detail"] = detail
        return result

    if not isinstance(body, (bytes, bytearray)):
        return fail(C.SVM_VAL_BAD_BODY_LEN, "body 必须是 bytes")
    if len(body) < 3 or len(body) > C.PKG_MAX_BODY:
        return fail(C.SVM_VAL_BAD_BODY_LEN, f"body 长度非法：{len(body)}")
    if not (1 <= int(max_steps) <= C.MAX_STEPS_PER_TICK_LIMIT):
        return fail(C.SVM_VAL_BAD_PKG_FIELD, f"max_steps 越界：{max_steps}")
    init_len = body[0] | (body[1] << 8)
    if 2 + init_len > len(body):
        return fail(C.SVM_VAL_BAD_BODY_LEN, f"init_len={init_len} 与 body_len={len(body)} 不一致")
    init_code = bytes(body[2 : 2 + init_len])
    main_code = bytes(body[2 + init_len :])
    main_len = len(main_code)
    result["init_len"] = init_len
    result["main_len"] = main_len
    if main_len < 1:
        return fail(C.SVM_VAL_NO_MAIN_CODE, "main 段为空")

    # ---- init segment (linear, value-stack ops only) -------------------
    rc, detail = _check_init(init_code, int(max_steps))
    if rc != C.SVM_VAL_OK:
        return fail(rc, "init 段：" + detail)

    # ---- main segment: linear decode / operand / cap / jump target ----
    rc, detail, boundaries, used_read, used_write = _check_main_linear(
        main_code, bool(allow_backward), bool(skip_caps), caps_read, caps_write
    )
    if rc != C.SVM_VAL_OK:
        return fail(rc, detail)
    result["caps_read_used"] = used_read
    result["caps_write_used"] = used_write
    try:
        result["insns"] = decode_segment(main_code)
    except SlirCompileError:  # pragma: no cover - linear pass already decoded it
        return fail(C.SVM_VAL_BAD_OPCODE, "main 段解码失败")

    # ---- forward-edge DAG dataflow (skipped in the backward-jump ablation)
    if not allow_backward:
        rc, detail, w_max, max_stack = _check_main_dp(main_code, boundaries, int(max_steps))
        if rc != C.SVM_VAL_OK:
            return fail(rc, detail)
        result["w_max_steps"] = w_max
        result["max_stack"] = max_stack
    else:
        result["w_max_steps"] = int(max_steps) + 1  # loops bounded only at runtime
    return result


# ---------------------------------------------------------------------------
# disassembler
# ---------------------------------------------------------------------------
def _insn_comment(ins: Ins) -> str:
    if ins.op == OPCODE["LD_IN"] and ins.operand is not None:
        idx = ins.operand
        if 0 <= idx < len(IN_FIELD_NAMES_FOR_DISASM):
            return f"; {IN_FIELD_NAMES_FOR_DISASM[idx]}"
    if ins.op == OPCODE["LD_FLAG"] and ins.operand is not None:
        idx = ins.operand
        if 0 <= idx < len(FLAG_NAMES_FOR_DISASM):
            return f"; {FLAG_NAMES_FOR_DISASM[idx]}"
    if ins.op == OPCODE["WR"] and ins.operand is not None:
        name = WRITE_CAP_NAMES.get(ins.operand, f"cap{ins.operand}")
        return f"; out.{name}"
    if ins.op == OPCODE["EMIT"] and ins.operand is not None:
        return f"; event={ins.operand}"
    if ins.op == OPCODE["YIELD"] and ins.operand is not None:
        return f"; sleep {ins.operand} ms"
    if ins.op in JUMP_OPS and ins.operand is not None:
        target = ins.next_pc + ins.operand
        return f"; -> {target:04X}"
    if ins.op in (OPCODE["LD"], OPCODE["ST"]) and ins.operand is not None:
        return f"; var#{ins.operand}"
    return ""


def _format_insns(prefix: str, insns: list[Ins]) -> list[str]:
    lines = []
    for ins in insns:
        operand = "" if ins.operand is None else f" {ins.operand}"
        comment = _insn_comment(ins)
        pad = " " * max(1, 20 - len(f"{ins.name}{operand}"))
        lines.append(f"{prefix} {ins.pc:04X}: {ins.name}{operand}{pad}{comment}".rstrip())
    return lines


def disassemble_body(body: bytes) -> str:
    """Human readable listing of a bare bytecode body."""
    init_len, init_code, main_code = split_body(body)
    lines = [f"; TrustLogic SafeVM bytecode  body={len(body)}B  init_len={init_len}B  main_len={len(main_code)}B"]
    try:
        init_insns = decode_segment(init_code)
    except SlirCompileError as exc:
        lines.append(f"; init 段解码失败：{exc.errors[0]['message']}")
        init_insns = []
    lines.extend(_format_insns("init", init_insns))
    try:
        main_insns = decode_segment(main_code)
    except SlirCompileError as exc:
        lines.append(f"; main 段解码失败：{exc.errors[0]['message']}")
        main_insns = []
    lines.extend(_format_insns("main", main_insns))
    return "\n".join(lines)


def hexdump(data: bytes, base: int = 0) -> str:
    lines = []
    for off in range(0, len(data), 16):
        chunk = data[off : off + 16]
        hexpart = " ".join(f"{b:02X}" for b in chunk)
        ascii_part = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"{base + off:04X}: {hexpart:<47}  {ascii_part}")
    return "\n".join(lines)

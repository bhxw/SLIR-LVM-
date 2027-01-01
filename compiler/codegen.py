"""AST -> SafeVM bytecode lowering (shared backend for text SLIR and JSON AST).

Layout::

    body = struct.pack('<H', init_len) + init_code + main_code

* init segment: ``PUSH init_i ; ST i`` for each declared var (executed once).
* main segment: statements; each statement starts and ends with stack height 0.
* ``HALT`` is appended when the last emitted instruction is neither HALT nor STOP.
* ``repeat`` blocks are statically expanded at the AST layer (ast_check.expand).
* jumps use a two-pass label scheme so varint length changes can never shift a
  target: offsets are iterated to a fixed point (<= 16 rounds, converges in 2),
  then encoded as ``off = target_pc - pc_after_operand`` with zig-zag svarint.
  All generated jumps go strictly forward (``off > 0``), which trivially
  satisfies the validator rule ``target in [pc_next, main_len]``.
"""
from __future__ import annotations

from typing import Any

from compiler import ast_check
from compiler import bytecode as BC
from compiler import constants as C
from compiler.errors import SlirCompileError, make_error

OP = BC.OPCODE


class CodeGenResult:
    __slots__ = (
        "body",
        "init_code",
        "main_code",
        "init_len",
        "caps_read",
        "caps_write",
        "w_max_steps",
        "max_stack",
        "main_len",
    )

    def __init__(self, **kw: Any):
        for key in self.__slots__:
            setattr(self, key, kw.get(key))

    def as_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__slots__}


def _ins(op: int, operand: int | None = None) -> tuple:
    return ("op", op, operand)


def _label(name: str) -> tuple:
    return ("label", name)


class _Emitter:
    def __init__(self) -> None:
        self.items: list[tuple] = []
        self._label_seq = 0
        self._stack = 0
        self.max_stack = 0

    def new_label(self, prefix: str) -> str:
        self._label_seq += 1
        return f"{prefix}_{self._label_seq}"

    def emit(self, op: int, operand: int | None = None) -> None:
        delta = BC.OPINFO[op][2]
        after = self._stack + delta
        if after < 0:
            raise SlirCompileError([make_error("INTERNAL", f"代码生成栈下溢（{BC.OPINFO[op][0]}）")])
        if after > C.MAX_STACK_DEPTH:
            raise SlirCompileError(
                [make_error("STACK_OVERFLOW", f"表达式求值栈深 {after} 超过 {C.MAX_STACK_DEPTH}，请拆成多步 set")]
            )
        self._stack = after
        self.max_stack = max(self.max_stack, self._stack)
        self.items.append(_ins(op, operand))

    def mark(self, name: str) -> None:
        self.items.append(_label(name))

    def expr(self, e: dict) -> None:
        if "num" in e:
            value = int(e["num"])
            if not (-0x80000000 <= value <= 0x7FFFFFFF):
                raise SlirCompileError([make_error("INT_RANGE", f"常量 {value} 超出 int32")])
            self.emit(OP["PUSH"], value)
            return
        if "slot" in e:
            self.emit(OP["LD"], int(e["slot"]))
            return
        if "var" in e:
            raise SlirCompileError([make_error("INTERNAL", "var 节点应在进入 codegen 前解析为槽位")])
        if "call" in e and "args" in e:
            for a in e["args"]:
                self.expr(a)
            self.emit(OP[str(e["call"]).upper()])
            return
        if "call" in e:
            name = e["call"]
            if name in BC.SENSOR_FIELDS:
                self.emit(OP["LD_IN"], BC.SENSOR_FIELDS[name])
            else:
                self.emit(OP["LD_FLAG"], BC.FLAG_BITS[name])
            return
        if "bin" in e:
            self.expr(e["l"])
            self.expr(e["r"])
            opname = BC.BIN_TO_OPCODE[e["bin"]]
            self.emit(OP[opname])
            return
        if "un" in e:
            if e["un"] == "-":
                self.emit(OP["PUSH"], 0)
                self.expr(e["e"])
                self.emit(OP["SUB"])
            else:
                self.expr(e["e"])
                self.emit(OP["NOT"])
            return
        raise SlirCompileError([make_error("AST_UNKNOWN_EXPR", f"未知表达式节点 {e!r}")])


def _expr_with_slots(e: dict, slots: dict[str, int]) -> dict:
    """Replace {"var": name} leaves with {"slot": idx} for the emitter."""
    if "var" in e:
        name = e["var"]
        if name not in slots:
            raise SlirCompileError([make_error("VAR_SCOPE", f"变量 '{name}' 未声明")])
        return {"slot": slots[name]}
    if "call" in e and "args" in e:
        return {"call": e["call"], "args": [_expr_with_slots(a, slots) for a in e["args"]]}
    if "bin" in e:
        return {"bin": e["bin"], "l": _expr_with_slots(e["l"], slots), "r": _expr_with_slots(e["r"], slots)}
    if "un" in e:
        return {"un": e["un"], "e": _expr_with_slots(e["e"], slots)}
    return e


def _emit_expr(em: _Emitter, e: dict, slots: dict[str, int]) -> None:
    if "slot" in e:
        em.emit(OP["LD"], int(e["slot"]))
        return
    if "call" in e and "args" in e:
        for a in e["args"]:
            _emit_expr(em, a, slots)
        em.emit(OP[str(e["call"]).upper()])
        return
    if "bin" in e:
        _emit_expr(em, e["l"], slots)
        _emit_expr(em, e["r"], slots)
        em.emit(OP[BC.BIN_TO_OPCODE[e["bin"]]])
        return
    if "un" in e:
        if e["un"] == "-":
            em.emit(OP["PUSH"], 0)
            _emit_expr(em, e["e"], slots)
            em.emit(OP["SUB"])
        else:
            _emit_expr(em, e["e"], slots)
            em.emit(OP["NOT"])
        return
    if "call" in e and "args" in e:
        for a in e["args"]:
            _emit_expr(em, _expr_with_slots(a, slots), slots)
        em.emit(OP[str(e["call"]).upper()])
        return
    em.expr(e)


def _emit_stmts(em: _Emitter, body: list[dict], slots: dict[str, int]) -> None:
    for stmt in body:
        _emit_stmt(em, stmt, slots)


def _emit_stmt(em: _Emitter, stmt: dict, slots: dict[str, int]) -> None:
    op = stmt["op"]
    if op == "set":
        _emit_expr(em, _expr_with_slots(stmt["expr"], slots), slots)
        em.emit(OP["ST"], slots[stmt["var"]])
        return
    if op == "write":
        _emit_expr(em, _expr_with_slots(stmt["expr"], slots), slots)
        em.emit(OP["WR"], BC.WRITE_CAP_IDS[stmt["cap"]])
        return
    if op == "set_tilt_warn":
        em.emit(OP["PUSH"], C.PARAM_TILT_WARN_CDEG)   # param_id = 1
        em.emit(OP["WR"], 6)                          # out.param_id
        _emit_expr(em, _expr_with_slots(stmt["expr"], slots), slots)
        em.emit(OP["WR"], 7)                          # out.param_value
        return
    if op == "report":
        em.emit(OP["PUSH"], int(getattr(C, "PARAM_USER_REPORT", 254)))
        em.emit(OP["WR"], 6)                          # out.param_id = PARAM_USER_REPORT
        _emit_expr(em, _expr_with_slots(stmt["expr"], slots), slots)
        em.emit(OP["WR"], 7)                          # out.param_value = expr
        return
    if op == "every":
        # Parallel timer block: slot k holds next target timestamp in ms.
        # Verified stack order: LD_IN 5 pushes now (bottom); LD k pushes target (top);
        # LT pops b=target, a=now -> computes (now < target). JNZ skip jumps forward when not due.
        k_slot = int(stmt["slot"])
        period_ms = int(stmt["ms"])
        lbl_skip = em.new_label("evskip")
        em.emit(OP["LD_IN"], 5)
        em.emit(OP["LD"], k_slot)
        em.emit(OP["LT"])
        em.emit(OP["JNZ"], 0)
        jnz_idx = len(em.items) - 1
        _emit_stmts(em, ast_check.expand(stmt["body"]), slots)
        em.emit(OP["LD"], k_slot)
        em.emit(OP["PUSH"], period_ms)
        em.emit(OP["ADD"])
        em.emit(OP["ST"], k_slot)
        em.mark(lbl_skip)
        em.items[jnz_idx] = ("op", OP["JNZ"], lbl_skip)
        return
    if op == "emit":
        em.emit(OP["EMIT"], int(stmt["event"]))
        return
    if op == "wait":
        em.emit(OP["YIELD"], int(stmt["ms"]))
        return
    if op == "stop":
        em.emit(OP["STOP"])
        return
    if op == "if":
        cond = _expr_with_slots(stmt["cond"], slots)
        then_em = _Emitter()
        _emit_stmts(then_em, stmt["then"], slots)
        else_em = _Emitter()
        _emit_stmts(else_em, stmt["else"], slots)
        if not then_em.items and not else_em.items:
            return  # empty if -> no code at all (keeps every jump offset > 0)
        if not else_em.items:
            lbl_end = em.new_label("endif")
            _emit_expr(em, cond, slots)
            em.emit(OP["JZ"], 0)
            jz_idx = len(em.items) - 1
            _emit_stmts(em, stmt["then"], slots)
            em.mark(lbl_end)
            em.items[jz_idx] = ("op", OP["JZ"], lbl_end)
            return
        if not then_em.items:
            lbl_else = em.new_label("else")
            lbl_end = em.new_label("endif")
            _emit_expr(em, cond, slots)
            em.emit(OP["JZ"], 0)
            jz_idx = len(em.items) - 1
            em.emit(OP["JMP"], 0)
            jmp_idx = len(em.items) - 1
            em.mark(lbl_else)
            _emit_stmts(em, stmt["else"], slots)
            em.mark(lbl_end)
            em.items[jz_idx] = ("op", OP["JZ"], lbl_else)
            em.items[jmp_idx] = ("op", OP["JMP"], lbl_end)
            return
        lbl_else = em.new_label("else")
        lbl_end = em.new_label("endif")
        _emit_expr(em, cond, slots)
        em.emit(OP["JZ"], 0)
        jz_idx = len(em.items) - 1
        _emit_stmts(em, stmt["then"], slots)
        em.emit(OP["JMP"], 0)
        jmp_idx = len(em.items) - 1
        em.mark(lbl_else)
        _emit_stmts(em, stmt["else"], slots)
        em.mark(lbl_end)
        em.items[jz_idx] = ("op", OP["JZ"], lbl_else)
        em.items[jmp_idx] = ("op", OP["JMP"], lbl_end)
        return
    if op == "repeat":
        # repeat is expanded before codegen; reaching here means expand() was skipped
        raise SlirCompileError([make_error("INTERNAL", "repeat 未经静态展开就进入 codegen")])
    raise SlirCompileError([make_error("AST_UNKNOWN_OP", f"未知语句 op={op!r}")])


def _assemble(items: list[tuple]) -> tuple[bytes, list[BC.Ins]]:
    """Two-pass label resolution with varint length fixpoint iteration."""
    # opcode + operand length table; jump operands are labels -> start with 1 byte
    lengths: list[int] = []
    for item in items:
        if item[0] == "label":
            lengths.append(0)
            continue
        _, op, operand = item
        kind = BC.OPINFO[op][1]
        if kind == "none":
            lengths.append(1)
        elif isinstance(operand, str):
            lengths.append(2)  # placeholder: opcode + 1-byte zigzag operand
        else:
            operand_bytes = BC.encode_uvarint(operand) if kind == "uvarint" else BC.encode_svarint(operand)
            lengths.append(1 + len(operand_bytes))

    jump_offsets: dict[int, int] = {}
    for _round in range(16):
        addr = 0
        label_addr: dict[str, int] = {}
        start_addr: dict[int, int] = {}
        for idx, item in enumerate(items):
            start_addr[idx] = addr
            if item[0] == "label":
                label_addr[item[1]] = addr
            else:
                addr += lengths[idx]
        changed = False
        for idx, item in enumerate(items):
            if item[0] == "label":
                continue
            _, op, operand = item
            if not isinstance(operand, str):
                continue
            if operand not in label_addr:
                raise SlirCompileError([make_error("INTERNAL", f"未定义的跳转标签 {operand}")])
            pc_next = start_addr[idx] + lengths[idx]
            off = label_addr[operand] - pc_next
            jump_offsets[idx] = off
            if off <= 0:
                # never emit self/backward jumps: keep every edge strictly forward
                raise SlirCompileError([make_error("INTERNAL", f"生成的回跳/自跳偏移 {off}（{operand}）")])
            new_len = 1 + len(BC.encode_svarint(off))
            if new_len != lengths[idx]:
                lengths[idx] = new_len
                changed = True
        if not changed:
            break
    else:  # pragma: no cover - 16 rounds is far beyond what is needed
        raise SlirCompileError([make_error("INTERNAL", "跳转偏移迭代未能收敛")])

    # final encode + self-verify
    out = bytearray()
    for idx, item in enumerate(items):
        if item[0] == "label":
            continue
        _, op, operand = item
        if isinstance(operand, str):
            out += BC.encode_ins(op, jump_offsets[idx])
        else:
            out += BC.encode_ins(op, operand)
    code = bytes(out)
    insns = BC.decode_segment(code)
    addr_of = {ins.pc: ins for ins in insns}
    for ins in insns:
        if ins.op in BC.JUMP_OPS:
            target = ins.next_pc + int(ins.operand)
            if target != len(code) and target not in addr_of:
                raise SlirCompileError(
                    [make_error("INTERNAL", f"跳转目标 {target} 不在指令边界（pc={ins.pc}）")]
                )
            if target < ins.next_pc:
                raise SlirCompileError([make_error("INTERNAL", f"检测到回跳 pc={ins.pc} -> {target}")])
            if target == ins.next_pc:
                raise SlirCompileError([make_error("INTERNAL", f"检测到 nop 跳转 pc={ins.pc}")])
    return code, insns


def compile_body(ast_norm: dict, *, max_steps_per_tick: int = C.MAX_STEPS_PER_TICK_DEFAULT) -> CodeGenResult:
    """Lower a normalised AST into the SafeVM body image (with static self-checks)."""
    if max_steps_per_tick is None:
        max_steps_per_tick = C.MAX_STEPS_PER_TICK_DEFAULT
    if isinstance(max_steps_per_tick, bool) or not isinstance(max_steps_per_tick, int):
        raise SlirCompileError([make_error("BUDGET_PARAM", f"max_steps_per_tick 必须是整数，实际 {max_steps_per_tick!r}")])
    if not (1 <= max_steps_per_tick <= C.MAX_STEPS_PER_TICK_LIMIT):
        raise SlirCompileError(
            [
                make_error(
                    "BUDGET_PARAM",
                    f"max_steps_per_tick 必须在 1..{C.MAX_STEPS_PER_TICK_LIMIT}，实际 {max_steps_per_tick}",
                )
            ]
        )

    slots: dict[str, int] = {}
    init_em = _Emitter()
    for decl in ast_norm.get("vars") or []:
        if decl["name"] not in slots:
            slots[decl["name"]] = len(slots)
        init_em.emit(OP["PUSH"], int(decl["init"]))
        init_em.emit(OP["ST"], slots[decl["name"]])
    init_code = b"".join(
        BC.encode_ins(item[1], item[2]) for item in init_em.items if item[0] == "op"
    )
    if init_em._stack != 0:
        raise SlirCompileError([make_error("INTERNAL", "init 段结束时栈高不为 0")])
    if len(init_code) > 0xFFFF:
        raise SlirCompileError([make_error("CODE_TOO_LARGE", "init 段超过 65535 字节")])

    main_em = _Emitter()
    expanded = ast_check.expand(ast_norm["body"])
    _emit_stmts(main_em, expanded, slots)
    if main_em.items:
        last_op = None
        for item in reversed(main_em.items):
            if item[0] == "op":
                last_op = item[1]
                break
        if last_op not in (OP["HALT"], OP["STOP"]):
            main_em.emit(OP["HALT"])
    else:
        main_em.emit(OP["HALT"])
    if main_em._stack != 0:
        raise SlirCompileError([make_error("INTERNAL", f"main 段结束时栈高 {main_em._stack} != 0")])

    main_code, insns = _assemble(main_em.items)
    if len(main_code) < 1:
        raise SlirCompileError([make_error("CODE_TOO_LARGE", "main 段为空")])

    body = bytes([len(init_code) & 0xFF, (len(init_code) >> 8) & 0xFF]) + init_code + main_code
    if len(body) > C.PKG_MAX_BODY:
        raise SlirCompileError(
            [
                make_error(
                    "CODE_TOO_LARGE",
                    f"编译后 body {len(body)} 字节超过上限 {C.PKG_MAX_BODY} 字节"
                    f"（init {len(init_code)}B + main {len(main_code)}B）；请减少语句/嵌套/动作数量",
                )
            ]
        )

    # capability bitmaps derived by scanning the final bytecode (spec section 3)
    caps_read = 0
    caps_write = 0
    for ins in insns:
        if ins.op == OP["LD_IN"]:
            caps_read |= 1 << BC.in_cap_bit(int(ins.operand))
        elif ins.op == OP["LD_FLAG"]:
            caps_read |= 1 << (16 + int(ins.operand))
        elif ins.op == OP["WR"]:
            caps_write |= 1 << int(ins.operand)
        elif ins.op == OP["EMIT"]:
            caps_write |= 1 << BC.CAP_EMIT_BIT

    # static validation with the derived caps (must pass: it is our own output)
    ana = BC.analyse(
        body,
        max_steps=C.MAX_STEPS_PER_TICK_LIMIT,
        allow_backward=False,
        skip_caps=False,
        caps_read=caps_read,
        caps_write=caps_write,
    )
    if ana["val_code"] == C.SVM_VAL_STEP_BUDGET:
        raise SlirCompileError(
            [
                make_error(
                    "STEP_BUDGET_EXCEEDED",
                    f"单拍最坏步数超过上限 {C.MAX_STEPS_PER_TICK_LIMIT}（{ana['detail']}）；"
                    "请在长逻辑中插入 `wait 20 ms` 分段",
                )
            ]
        )
    if ana["val_code"] != C.SVM_VAL_OK:
        raise SlirCompileError(
            [make_error("INTERNAL", f"编译器自检失败：val_code={ana['val_code']} {ana['detail']}")]
        )
    w_max_steps = int(ana["w_max_steps"])
    max_stack = int(ana["max_stack"])
    if slots:
        max_stack = max(max_stack, 1)
    if w_max_steps > C.MAX_STEPS_PER_TICK_LIMIT:
        raise SlirCompileError(
            [
                make_error(
                    "STEP_BUDGET_EXCEEDED",
                    f"单拍最坏步数 {w_max_steps} 超过上限 {C.MAX_STEPS_PER_TICK_LIMIT}；"
                    "请在长逻辑中插入 `wait 20 ms` 分段",
                )
            ]
        )
    # the package header must advertise a budget big enough for the validator
    budget = min(C.MAX_STEPS_PER_TICK_LIMIT, max(int(max_steps_per_tick), w_max_steps))
    ana_budget = BC.analyse(
        body,
        max_steps=budget,
        allow_backward=False,
        skip_caps=False,
        caps_read=caps_read,
        caps_write=caps_write,
    )
    if ana_budget["val_code"] != C.SVM_VAL_OK:
        raise SlirCompileError(
            [make_error("INTERNAL", f"预算自检失败：{ana_budget['val_code']} {ana_budget['detail']}")]
        )

    return CodeGenResult(
        body=body,
        init_code=init_code,
        main_code=main_code,
        init_len=len(init_code),
        caps_read=caps_read,
        caps_write=caps_write,
        w_max_steps=w_max_steps,
        max_stack=max_stack,
        main_len=len(main_code),
    )

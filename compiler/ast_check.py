"""Strict AST validation / normalisation / lowering helpers.

Single shared semantic front-end used by both ``compile_slir`` (text) and
``compile_ast`` (JSON): text is parsed into exactly the same canonical AST that
``compile_ast`` accepts, then both run through ``normalise`` -> ``expand`` ->
``codegen``, which guarantees identical bytecode for equivalent inputs.
"""
from __future__ import annotations

import copy
import re
from typing import Any

from compiler import bytecode as BC
from compiler import constants as C
from compiler.errors import SlirCompileError, make_error

IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
INT32_MIN = -0x80000000
INT32_MAX = 0x7FFFFFFF
U32 = 0xFFFFFFFF
MAX_EXPR_DEPTH = 64
MAX_EXPANDED_STMTS = 1200
MAX_REPEAT_DEPTH = 3
MAX_STMT_DEPTH = 16
AST_KEYS = {"task", "period_ms", "vars", "body", "grammar_version"}
VAR_KEYS = {"name", "init"}
STMT_KEYS = {
    "set": {"op", "var", "expr"},
    "write": {"op", "cap", "expr"},
    "set_tilt_warn": {"op", "expr"},
    "emit": {"op", "event"},
    "if": {"op", "cond", "then", "else"},
    "repeat": {"op", "times", "body"},
    "wait": {"op", "ms"},
    "stop": {"op"},
    "report": {"op", "expr"},
    "every": {"op", "ms", "slot", "body"},
}
RESERVED_VAR_NAMES = set(BC.SENSOR_FIELDS) | set(BC.FLAG_BITS) | {
    "task", "period", "ms", "var", "set", "write", "emit", "if", "then", "else", "end",
    "repeat", "times", "wait", "stop", "and", "or", "not", "set_tilt_warn",
    "every", "do", "s", "report", "abs", "min", "max", "clamp",
} | {"__ev" + str(i) for i in range(64)}
BIN_OPS = {"+", "-", "*", "/", "%", "<", "<=", ">", ">=", "==", "!=", "and", "or"}
UN_OPS = {"-", "not"}
MATH_FN_ARITY = {"abs": 1, "min": 2, "max": 2, "clamp": 3}


def _err(code: str, msg: str, line: int = 0, col: int = 0) -> SlirCompileError:
    return SlirCompileError([make_error(code, msg, line, col)])


def i32(value: int) -> int:
    """Wrap a Python int into int32 (two's complement) -- C arithmetic semantics."""
    value &= U32
    return value - 0x100000000 if value >= 0x80000000 else value


def num_to_cdeg(value: Any) -> int:
    """Convert an AST ``num`` payload into an int32 cdeg-scaled constant.

    ints are used verbatim; floats with at most 2 decimals are multiplied by
    exactly 100 using their decimal repr (never float multiplication).
    """
    if isinstance(value, bool):
        raise _err("AST_INVALID", f"num 不能是布尔值：{value!r}")
    if isinstance(value, int):
        if not (INT32_MIN <= value <= INT32_MAX):
            raise _err("INT_RANGE", f"整数常量超出 int32：{value}")
        return int(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise _err("AST_INVALID", f"num 不能是 NaN/Inf：{value!r}")
        sign = -1 if value < 0 else 1
        text = repr(abs(value))
        if "e" in text or "E" in text:
            raise _err("DEC_FORMAT", f"不支持科学计数法，请写成最多 2 位小数的普通小数：{value!r}")
        from compiler.slir_parser import decimal_to_cdeg

        scaled = decimal_to_cdeg(text)
        return i32(sign * scaled)
    raise _err("AST_INVALID", f"num 必须是数字，实际 {type(value).__name__}")


# ---------------------------------------------------------------------------
# expressions
# ---------------------------------------------------------------------------
def expr_is_const(expr: Any) -> bool:
    if not isinstance(expr, dict):
        return False
    if "num" in expr:
        return True
    if "un" in expr:
        return expr_is_const(expr.get("e"))
    if "bin" in expr:
        return expr_is_const(expr.get("l")) and expr_is_const(expr.get("r"))
    return False


def _const_bin(op: str, a: int, b: int) -> int:
    if op == "+":
        return i32(a + b)
    if op == "-":
        return i32(a - b)
    if op == "*":
        return i32(a * b)
    if op in ("/", "%"):
        if b == 0:
            raise _err("DIV_ZERO", f"常量表达式里出现{'除以' if op == '/' else '对'} 0")
        if a == INT32_MIN and b == -1:
            return INT32_MIN if op == "/" else 0
        q = abs(a) // abs(b)
        if (a < 0) != (b < 0):
            q = -q
        return i32(q) if op == "/" else i32(a - q * b)
    raise _err("VAR_INIT", f"常量表达式只允许 + - * / %，出现 '{op}'")


def fold_const(expr: Any, line: int = 0, col: int = 0) -> int:
    """Compile-time constant folding with C int32 arithmetic."""
    try:
        return _fold(expr)
    except SlirCompileError as exc:
        for e in exc.errors:
            e["line"] = e.get("line") or line
            e["col"] = e.get("col") or col
        raise


def _fold(expr: Any) -> int:
    if not isinstance(expr, dict):
        raise _err("VAR_INIT", "常量表达式节点非法")
    if "num" in expr:
        return num_to_cdeg(expr["num"])
    if "un" in expr and set(expr.keys()) == {"un", "e"}:
        val = _fold(expr["e"])
        if expr["un"] == "-":
            return i32(-val)
        if expr["un"] == "not":
            return 0 if val != 0 else 1
        raise _err("VAR_INIT", f"未知一元运算符 '{expr['un']}'")
    if "bin" in expr and set(expr.keys()) == {"bin", "l", "r"}:
        op = expr["bin"]
        if op not in BIN_OPS:
            raise _err("VAR_INIT", f"未知二元运算符 '{op}'")
        return _const_bin(op, _fold(expr["l"]), _fold(expr["r"]))
    raise _err("VAR_INIT", "变量初值只能是常量算术表达式（不能调用传感器/引用变量）")


def expr_stack_depth(expr: dict) -> int:
    """Max operand-stack depth needed to evaluate this expression in the VM."""
    if "call" in expr and "args" in expr:
        peak = 0
        for i, a in enumerate(expr["args"]):
            peak = max(peak, i + expr_stack_depth(a))
        return max(peak, len(expr["args"]))
    if "num" in expr or "var" in expr or "call" in expr:
        return 1
    if "un" in expr:
        inner = expr["e"]
        if expr["un"] == "-":
            return 1 + expr_stack_depth(inner)  # PUSH 0; <inner>; SUB
        return expr_stack_depth(inner)          # <inner>; NOT
    if "bin" in expr:
        return max(expr_stack_depth(expr["l"]), 1 + expr_stack_depth(expr["r"]))
    raise _err("AST_UNKNOWN_EXPR", "未知表达式节点")


def expr_text(expr: dict) -> str:
    """Canonical SLIR text rendering of an expression (re-parsable, round-trip exact)."""
    if "num" in expr:
        return str(int(expr["num"]))
    if "var" in expr:
        return str(expr["var"])
    if "call" in expr:
        if "args" in expr:
            return f"{expr['call']}({', '.join(expr_text(a) for a in expr['args'])})"
        return f"{expr['call']}()"
    if "bin" in expr:
        return f"({expr_text(expr['l'])} {expr['bin']} {expr_text(expr['r'])})"
    if "un" in expr:
        return f"({expr['un']} {expr_text(expr['e'])})"
    raise _err("AST_UNKNOWN_EXPR", f"未知表达式节点 {expr!r}")


def _normalise_expr(expr: Any, var_slots: dict[str, int], depth: int = 0, grammar_version: str = "v2") -> dict:
    if depth > MAX_EXPR_DEPTH:
        raise _err("AST_TOO_DEEP", f"表达式嵌套超过 {MAX_EXPR_DEPTH} 层，请拆成多步 set")
    if not isinstance(expr, dict) or not expr:
        raise _err("AST_INVALID", f"表达式必须是对象，实际 {type(expr).__name__}")
    if "call" in expr and expr.get("call") in MATH_FN_ARITY and "args" in expr:
        if grammar_version == "v1":
            raise _err("GRAMMAR_V1_UNSUPPORTED", f"SLIR 1.0 基线文法不支持带参函数 {expr['call']}()")
        name = expr["call"]
        args = expr["args"]
        if not isinstance(args, list) or len(args) != MATH_FN_ARITY[name]:
            raise _err("CALL_ARGS", f"{name}() 需要 {MATH_FN_ARITY[name]} 个参数")
        return {
            "call": name,
            "args": [_normalise_expr(a, var_slots, depth + 1, grammar_version) for a in args],
        }
    if "args" in expr and "call" in expr:
        raise _err("CALL_UNKNOWN", f"函数 '{expr['call']}' 不接受参数（传感器/标志函数均为无参调用）")
    keys = set(expr.keys())
    if keys == {"num"}:
        return {"num": num_to_cdeg(expr["num"])}
    if keys == {"var"}:
        name = expr["var"]
        if not isinstance(name, str):
            raise _err("AST_INVALID", f"var 名字必须是字符串，实际 {type(name).__name__}")
        if name not in var_slots:
            raise _err("VAR_SCOPE", f"变量 '{name}' 未声明（先用 `var {name} = <常量>` 声明，最多 {C.MAX_LOCAL_VARS} 个）")
        return {"var": name}
    if keys == {"call"}:
        name = expr["call"]
        if not isinstance(name, str) or (name not in BC.SENSOR_FIELDS and name not in BC.FLAG_BITS):
            raise _err("CALL_UNKNOWN", f"未知函数 '{name}'（只支持 pitch/roll/acc/gyro/lux/uptime_ms 与 btn0/btn1/mpu_ok/mpu_stale/lux_ok）")
        if grammar_version == "v1" and name in BC.SENSOR_FIELDS and BC.SENSOR_FIELDS[name] >= 6:
            raise _err("GRAMMAR_V1_UNSUPPORTED", f"SLIR 1.0 基线文法不支持扩展观测函数 {name}()（基线只有 pitch/roll/acc/gyro/lux/uptime_ms）")
        return {"call": name}
    if keys == {"bin", "l", "r"}:
        op = expr["bin"]
        if op not in BIN_OPS:
            raise _err("AST_INVALID", f"未知二元运算符 '{op}'（支持 + - * / % < <= > >= == != and or）")
        return {
            "bin": op,
            "l": _normalise_expr(expr["l"], var_slots, depth + 1, grammar_version),
            "r": _normalise_expr(expr["r"], var_slots, depth + 1, grammar_version),
        }
    if keys == {"un", "e"}:
        op = expr["un"]
        if op not in UN_OPS:
            raise _err("AST_INVALID", f"未知一元运算符 '{op}'（支持 - 和 not）")
        inner = _normalise_expr(expr["e"], var_slots, depth + 1, grammar_version)
        # constant-fold unary operators so that text ``-16`` and AST {"num": -16}
        # (or {"un": "-", "e": {"num": 16}}) lower to *byte-identical* code
        if "num" in inner:
            value = int(inner["num"])
            if op == "-":
                return {"num": i32(-value)}
            return {"num": 0 if value else 1}
        if op == "-" and "un" in inner and inner["un"] == "-":
            return inner["e"]
        return {"un": op, "e": inner}
    raise _err("AST_UNKNOWN_EXPR", f"未知表达式节点，键为 {sorted(keys)}（允许 num/var/call/bin/un）")


# ---------------------------------------------------------------------------
# statements
# ---------------------------------------------------------------------------
def _normalise_stmt(stmt: Any, var_slots: dict[str, int], repeat_depth: int, stmt_depth: int = 0,
                    grammar_version: str = "v2", ev_slots: list[str] | None = None,
                    ev_init_ms: list[int] | None = None, in_every: bool = False) -> dict:
    if stmt_depth > MAX_STMT_DEPTH:
        raise _err("AST_TOO_DEEP", f"语句嵌套超过 {MAX_STMT_DEPTH} 层，请拆分逻辑")
    if not isinstance(stmt, dict):
        raise _err("AST_INVALID", f"语句必须是对象，实际 {type(stmt).__name__}")
    op = stmt.get("op")
    if not isinstance(op, str) or op not in STMT_KEYS:
        raise _err(
            "AST_UNKNOWN_OP",
            f"未知语句 op={op!r}（允许 set/write/set_tilt_warn/emit/if/repeat/wait/stop" + ("/report/every" if grammar_version != "v1" else "") + "）",
        )
    if grammar_version == "v1" and op in ("report", "every"):
        raise _err("GRAMMAR_V1_UNSUPPORTED", f"SLIR 1.0 基线文法不支持 `{op}` 语句（基线只支持 write/set/if/repeat/wait/emit/stop）")
    allowed = STMT_KEYS[op]
    extra = set(stmt.keys()) - allowed
    if extra:
        raise _err("AST_INVALID", f"{op} 语句包含多余字段 {sorted(extra)}（字段必须严格匹配 schema）")
    missing = allowed - set(stmt.keys()) - ({"else"} if op == "if" else set()) - ({"slot"} if op == "every" else set())
    if missing:
        raise _err("AST_INVALID", f"{op} 语句缺少必需字段 {sorted(missing)}")

    if op == "set":
        var = stmt["var"]
        if not isinstance(var, str) or var not in var_slots:
            raise _err("VAR_SCOPE", f"set 的变量 '{var}' 未声明")
        return {"op": "set", "var": var, "expr": _normalise_expr(stmt["expr"], var_slots, grammar_version=grammar_version)}
    if op == "write":
        cap = stmt["cap"]
        if not isinstance(cap, str) or cap not in BC.WRITE_CAP_IDS:
            raise _err("WRITE_CAP", f"未知输出通道 '{cap}'（只能是 servo1/servo2/led_on/led_blink/alarm）")
        return {"op": "write", "cap": cap, "expr": _normalise_expr(stmt["expr"], var_slots, grammar_version=grammar_version)}
    if op == "set_tilt_warn":
        return {"op": "set_tilt_warn", "expr": _normalise_expr(stmt["expr"], var_slots, grammar_version=grammar_version)}
    if op == "emit":
        event = stmt["event"]
        if isinstance(event, bool) or not isinstance(event, int):
            raise _err("AST_INVALID", f"emit 的 event 必须是整数，实际 {event!r}")
        if not (0 <= event <= C.EMIT_MAX_EVENT_ID):
            raise _err("EMIT_RANGE", f"emit 事件码必须在 0..{C.EMIT_MAX_EVENT_ID}，实际 {event}")
        return {"op": "emit", "event": int(event)}
    if op == "if":
        cond = _normalise_expr(stmt["cond"], var_slots, grammar_version=grammar_version)
        then_body = _normalise_stmts(stmt["then"], var_slots, repeat_depth, stmt_depth + 1, grammar_version, ev_slots, ev_init_ms, in_every)
        else_body = _normalise_stmts(stmt.get("else") or [], var_slots, repeat_depth, stmt_depth + 1, grammar_version, ev_slots, ev_init_ms, in_every)
        return {"op": "if", "cond": cond, "then": then_body, "else": else_body}
    if op == "repeat":
        times = stmt["times"]
        if isinstance(times, bool) or not isinstance(times, int):
            raise _err("AST_INVALID", f"repeat 的 times 必须是整数，实际 {times!r}")
        max_rep = 16 if grammar_version == "v1" else 32
        if not (1 <= times <= max_rep):
            raise _err("REPEAT_RANGE", f"repeat 次数必须在 1..{max_rep}，实际 {times}")
        if repeat_depth + 1 > MAX_REPEAT_DEPTH:
            raise _err("REPEAT_DEPTH", f"repeat 嵌套最多 {MAX_REPEAT_DEPTH} 层")
        return {
            "op": "repeat",
            "times": int(times),
            "body": _normalise_stmts(stmt["body"], var_slots, repeat_depth + 1, stmt_depth + 1, grammar_version, ev_slots, ev_init_ms, in_every),
        }
    if op == "wait":
        if in_every:
            raise _err("EVERY_BODY_RESTRICTED", "`every` 块内不能写 `wait`（并行节拍块请直接写 `write`/`set` 动作；需要暂停顺序执行请用顶层 `wait`）")
        ms = stmt["ms"]
        if isinstance(ms, bool) or not isinstance(ms, (int, float)):
            raise _err("AST_INVALID", f"wait 的 ms 必须是数字，实际 {ms!r}")
        if isinstance(ms, float):
            from decimal import Decimal, ROUND_HALF_UP
            ms = int(Decimal(str(ms)).to_integral_value(rounding=ROUND_HALF_UP))
        max_wait = 5000 if grammar_version == "v1" else 60000
        if not (20 <= ms <= max_wait):
            raise _err("WAIT_RANGE", f"wait 时长必须在 20..{max_wait} ms，实际 {ms}")
        return {"op": "wait", "ms": int(ms)}
    if op == "stop":
        if in_every:
            raise _err("EVERY_BODY_RESTRICTED", "`every` 块内不能写 `stop`（如需周期内条件跳过请用 `if`）")
        return {"op": "stop"}
    if op == "report":
        return {"op": "report", "expr": _normalise_expr(stmt["expr"], var_slots, grammar_version=grammar_version)}
    if op == "every":
        if in_every:
            raise _err("EVERY_BODY_RESTRICTED", "`every` 周期块不支持嵌套 `every`（同一层的多个 `every` 块天然并行）")
        ms = stmt["ms"]
        if isinstance(ms, bool) or not isinstance(ms, (int, float)):
            raise _err("AST_INVALID", f"every 周期必须是数字毫秒，实际 {ms!r}")
        if isinstance(ms, float):
            from decimal import Decimal, ROUND_HALF_UP
            ms = int(Decimal(str(ms)).to_integral_value(rounding=ROUND_HALF_UP))
        if not (20 <= ms <= 60000):
            raise _err("WAIT_RANGE", f"every 周期必须在 20..60000 ms 之间，实际 {ms}")
        if ev_slots is None or ev_init_ms is None:
            raise _err("INTERNAL", "every 缺少符号表上下文")
        if len(ev_slots) >= 32:
            raise _err("VAR_COUNT", "every 周期块数量过多（最多 32 个）")
        ev_idx = len(ev_slots)
        hname = f"__ev{ev_idx}"
        var_slots[hname] = len(var_slots)
        ev_slots.append(hname)
        ev_init_ms.append(int(ms))
        body = _normalise_stmts(stmt["body"], var_slots, repeat_depth, stmt_depth + 1, grammar_version, ev_slots, ev_init_ms, True)
        if not body:
            raise _err("EVERY_EMPTY", "`every ... do ... end` 块内至少需要一条动作语句")
        return {"op": "every", "ms": int(ms), "slot": int(var_slots[hname]), "body": body}
    raise _err("AST_UNKNOWN_OP", f"未知语句 op={op!r}")  # pragma: no cover - covered above


def _normalise_stmts(
    body: Any, var_slots: dict[str, int], repeat_depth: int, stmt_depth: int = 0,
    grammar_version: str = "v2", ev_slots: list[str] | None = None,
    ev_init_ms: list[int] | None = None, in_every: bool = False,
) -> list[dict]:
    if body is None:
        return []
    if not isinstance(body, list):
        raise _err("AST_INVALID", f"语句列表必须是数组，实际 {type(body).__name__}")
    out = []
    for stmt in body:
        out.append(_normalise_stmt(stmt, var_slots, repeat_depth, stmt_depth, grammar_version, ev_slots, ev_init_ms, in_every))
    return out


def count_expanded(body: list[dict]) -> int:
    total = 0
    for stmt in body:
        if stmt["op"] == "repeat":
            total += stmt["times"] * count_expanded(stmt["body"])
        elif stmt["op"] == "if":
            total += 1 + count_expanded(stmt["then"]) + count_expanded(stmt["else"])
        elif stmt["op"] == "every":
            total += 8 + count_expanded(stmt["body"])
        else:
            total += 1
    return total


def expand(body: list[dict]) -> list[dict]:
    """Statically expand ``repeat`` blocks (schema keeps them for readability)."""
    out: list[dict] = []
    for stmt in body:
        op = stmt["op"]
        if op == "repeat":
            inner = expand(stmt["body"])
            for _ in range(stmt["times"]):
                out.extend(copy.deepcopy(inner))
        elif op == "if":
            out.append(
                {
                    "op": "if",
                    "cond": stmt["cond"],
                    "then": expand(stmt["then"]),
                    "else": expand(stmt["else"]),
                }
            )
        elif op == "every":
            # Keep `every` block structure for codegen's timer-slot lowering, but
            # statically expand `repeat` inside its body so no `repeat` reaches codegen.
            out.append({
                "op": "every",
                "ms": stmt["ms"],
                "slot": stmt["slot"],
                "body": expand(stmt["body"]),
            })
        else:
            out.append(copy.deepcopy(stmt))
    return out


# ---------------------------------------------------------------------------
# whole-program normalisation
# ---------------------------------------------------------------------------
def normalise(ast: Any, grammar_version: str = "v2") -> dict:
    """Validate + canonicalise an AST dict. Raises SlirCompileError."""
    grammar_version = str(grammar_version or "v2").lower()
    if grammar_version not in ("v1", "v2"):
        raise _err("GRAMMAR_VERSION", f"grammar_version 只支持 v1 或 v2，实际 {grammar_version!r}")
    if not isinstance(ast, dict):
        raise _err("AST_INVALID", f"AST 必须是 JSON 对象，实际 {type(ast).__name__}")
    extra = set(ast.keys()) - AST_KEYS
    if extra:
        raise _err("AST_INVALID", f"顶层包含多余字段 {sorted(extra)}（只允许 task/period_ms/vars/body/grammar_version）")
    if "task" not in ast:
        raise _err("AST_INVALID", "缺少必需字段 'task'")
    task = ast["task"]
    if not isinstance(task, str):
        raise _err("AST_INVALID", f"task 必须是字符串，实际 {type(task).__name__}")
    if not IDENT_RE.match(task) or len(task) > 48:
        raise _err("TASK_NAME", f"任务名必须是 ASCII 标识符且不超过 48 字符，实际 '{task}'")

    out: dict = {"task": task}
    if "period_ms" in ast and ast["period_ms"] is not None:
        period = ast["period_ms"]
        if isinstance(period, bool) or not isinstance(period, (int, float)):
            raise _err("AST_INVALID", f"period_ms 必须是整数，实际 {period!r}")
        if isinstance(period, float):
            if period != int(period):
                raise _err("PERIOD_INVALID", f"period_ms 必须是整数，实际 {period!r}")
            period = int(period)
        if period not in C.PERIOD_CODES:
            raise _err("PERIOD_INVALID", f"period_ms 只支持 {C.PERIOD_CODES}，实际 {period}")
        out["period_ms"] = int(period)

    raw_vars = ast.get("vars") or []
    if not isinstance(raw_vars, list):
        raise _err("AST_INVALID", "vars 必须是数组")
    max_user_vars = 8 if grammar_version == "v1" else C.MAX_LOCAL_VARS
    if len(raw_vars) > max_user_vars:
        raise _err("VAR_COUNT", f"变量最多 {max_user_vars} 个，实际 {len(raw_vars)}")
    var_slots: dict[str, int] = {}
    vars_out: list[dict] = []
    for idx, decl in enumerate(raw_vars):
        if not isinstance(decl, dict):
            raise _err("AST_INVALID", f"vars[{idx}] 必须是对象")
        if decl.get("hidden"):
            continue  # internal timer slots are re-allocated deterministically from `every` stmts
        extra = set(decl.keys()) - VAR_KEYS - {"hidden"}
        if extra:
            raise _err("AST_INVALID", f"vars[{idx}] 包含多余字段 {sorted(extra)}")
        if "name" not in decl or "init" not in decl:
            raise _err("AST_INVALID", f"vars[{idx}] 必须包含 name 和 init")
        name = decl["name"]
        if not isinstance(name, str) or not IDENT_RE.match(name) or len(name) > 24:
            raise _err("VAR_SCOPE", f"变量名非法：{name!r}")
        if name in RESERVED_VAR_NAMES or name.startswith("__ev"):
            raise _err("VAR_SCOPE", f"变量名 '{name}' 与关键字/函数名/内部保留名冲突，请换一个名字")
        if name in var_slots:
            raise _err("VAR_SCOPE", f"变量 '{name}' 重复声明")
        var_slots[name] = idx
        try:
            init = num_to_cdeg(decl["init"])
        except SlirCompileError as exc:
            for e in exc.errors:
                e["code"] = "VAR_INIT"
                e["message"] = f"变量 '{name}' 的初值非法：{e['message']}"
            raise
        vars_out.append({"name": name, "init": init})

    raw_body = ast.get("body")
    if not isinstance(raw_body, list):
        raise _err("AST_INVALID", "body 必须是语句数组")
    if not raw_body:
        raise _err("SYNTAX", "body 为空：至少需要一条动作语句（例如 `write servo1 ( 90.0 )` 或 `stop`）")
    ev_slots: list[str] = []
    ev_init_ms: list[int] = []
    body = _normalise_stmts(raw_body, var_slots, 0, 0, grammar_version, ev_slots, ev_init_ms, False)
    # Append hidden timer slots to `vars` (after user vars) so codegen's init segment initialises them
    for hname, hinit in zip(ev_slots, ev_init_ms):
        vars_out.append({"name": hname, "init": int(hinit), "hidden": True})
    if len(var_slots) > C.MAX_LOCAL_VARS:
        raise _err("VAR_COUNT", f"用户变量 + every 周期块占用的总槽位数 {len(var_slots)} 超过物理槽上限 {C.MAX_LOCAL_VARS}；请减少变量数量、减少并行 every 块，或改用顺序 `wait` 编排")
    if vars_out:
        out["vars"] = vars_out
    out["grammar_version"] = grammar_version
    if grammar_version == "v1":
        out.pop("grammar_version", None)  # keep v1 canonical AST identical to historical SLIR1
    total = count_expanded(body)
    if total > MAX_EXPANDED_STMTS:
        raise _err(
            "STMT_COUNT",
            f"repeat 静态展开后语句总数 {total} 超过上限 {MAX_EXPANDED_STMTS}，请减少 repeat 次数",
        )
    # per-expression operand stack depth
    for stmt, expr in _iter_stmt_exprs(body):
        depth = expr_stack_depth(expr)
        if depth > C.MAX_STACK_DEPTH:
            raise _err(
                "STACK_OVERFLOW",
                f"{stmt} 的表达式求值需要 {depth} 层栈，超过上限 {C.MAX_STACK_DEPTH}；请拆成多步 set",
            )
    out["body"] = body
    return out


def _iter_stmt_exprs(body: list[dict]):
    for stmt in body:
        op = stmt["op"]
        if op in ("set", "write", "set_tilt_warn", "report"):
            yield op, stmt["expr"]
        elif op == "if":
            yield "if", stmt["cond"]
            yield from _iter_stmt_exprs(stmt["then"])
            yield from _iter_stmt_exprs(stmt["else"])
        elif op == "repeat":
            yield from _iter_stmt_exprs(stmt["body"])
        elif op == "every":
            yield from _iter_stmt_exprs(stmt["body"])


# ---------------------------------------------------------------------------
# canonical rendering back to text SLIR
# ---------------------------------------------------------------------------
def _render_stmts(body: list[dict], indent: int, lines: list[str]) -> None:
    pad = "  " * indent
    for stmt in body:
        op = stmt["op"]
        if op == "set":
            lines.append(f"{pad}set {stmt['var']} = {expr_text(stmt['expr'])}")
        elif op == "write":
            lines.append(f"{pad}write {stmt['cap']} ( {expr_text(stmt['expr'])} )")
        elif op == "set_tilt_warn":
            lines.append(f"{pad}set_tilt_warn ( {expr_text(stmt['expr'])} )")
        elif op == "emit":
            lines.append(f"{pad}emit {stmt['event']}")
        elif op == "wait":
            lines.append(f"{pad}wait {stmt['ms']} ms")
        elif op == "stop":
            lines.append(f"{pad}stop")
        elif op == "if":
            lines.append(f"{pad}if {expr_text(stmt['cond'])} then")
            _render_stmts(stmt["then"], indent + 1, lines)
            if stmt["else"]:
                lines.append(f"{pad}else")
                _render_stmts(stmt["else"], indent + 1, lines)
            lines.append(f"{pad}end")
        elif op == "repeat":
            lines.append(f"{pad}repeat {stmt['times']} times")
            _render_stmts(stmt["body"], indent + 1, lines)
            lines.append(f"{pad}end")
        elif op == "report":
            lines.append(f"{pad}report ( {expr_text(stmt['expr'])} )")
        elif op == "every":
            lines.append(f"{pad}every {stmt['ms']} ms do")
            _render_stmts(stmt["body"], indent + 1, lines)
            lines.append(f"{pad}end")
        else:  # pragma: no cover - normalise() rejects unknown ops
            raise _err("AST_UNKNOWN_OP", f"未知 op {op!r}")


def to_text(ast: dict, *, period_ms: int | None = None) -> str:
    """Render a normalised AST back into canonical text SLIR (round-trip exact)."""
    lines = [f"task {ast['task']}"]
    period = period_ms if period_ms is not None else ast.get("period_ms")
    if period is not None:
        lines.append(f"period {period} ms")
    for decl in ast.get("vars") or []:
        if not decl.get("hidden"):
            lines.append(f"var {decl['name']} = {decl['init']}")
    body = ast["body"]
    _render_stmts(body, 0, lines)
    return "\n".join(lines) + "\n"

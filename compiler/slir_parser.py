"""Text SLIR tokenizer + recursive-descent parser producing the canonical AST dict.

Grammar (spec/wire_and_semantics.md section 2.1, FROZEN v1)::

    program   := 'task' IDENT [ 'period' INT 'ms' ] { 'var' IDENT '=' const_expr } stmt_list
    stmt      := 'set' IDENT '=' expr
               | 'write' cap '(' expr ')'
               | 'set_tilt_warn' '(' expr ')'
               | 'emit' INT
               | 'if' expr 'then' stmt_list [ 'else' stmt_list ] 'end'
               | 'repeat' INT 'times' stmt_list 'end'
               | 'wait' INT 'ms'
               | 'stop'
    expr      := or_expr ; or < and < cmp < add < mul < unary < primary

Statements are separated by newlines or ';'; '#' and '//' start line comments.
Decimal literals are scaled by exactly 100 using decimal string arithmetic
(``90.0`` -> 9000, ``12.5`` -> 1250, ``0.05`` -> 5) so angle math matches the
cdeg fixed-point convention without any float rounding.
"""
from __future__ import annotations

import re
from typing import Any

from compiler import ast_check
from compiler import bytecode as BC
from compiler import constants as C
from compiler.errors import SlirCompileError, make_error

KEYWORDS = {
    "task", "period", "ms", "var", "set", "write", "emit", "if", "then", "else", "end",
    "repeat", "times", "wait", "stop", "and", "or", "not", "set_tilt_warn",
    "every", "do", "s", "report",
}
CALL_NAMES = set(BC.SENSOR_FIELDS) | set(BC.FLAG_BITS)
MATH_CALL_ARITY = {"abs": 1, "min": 2, "max": 2, "clamp": 3}
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
CMP_OPS = {"<", "<=", ">", ">=", "==", "!="}
ADD_OPS = {"+", "-"}
MUL_OPS = {"*", "/", "%"}


class Tok:
    __slots__ = ("kind", "value", "line", "col")

    def __init__(self, kind: str, value: Any, line: int, col: int):
        self.kind = kind
        self.value = value
        self.line = line
        self.col = col

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"Tok({self.kind},{self.value!r},L{self.line}:C{self.col})"


def _err(code: str, msg: str, line: int = 0, col: int = 0) -> SlirCompileError:
    return SlirCompileError([make_error(code, msg, line, col)])


def decimal_to_cdeg(text: str, line: int = 0, col: int = 0) -> int:
    """Exact decimal-string * 100 conversion (never uses float multiplication)."""
    if text.count(".") != 1:
        raise _err("DEC_FORMAT", f"小数格式非法：'{text}'", line, col)
    ipart, fpart = text.split(".")
    if not ipart.isdigit() or not fpart.isdigit():
        raise _err("DEC_FORMAT", f"小数格式非法：'{text}'", line, col)
    if len(fpart) > 2:
        raise _err("DEC_FORMAT", f"角度/数值小数字面量最多 2 位：'{text}'（例如 12.5 / -0.05 / 90.0；时长单位请用 ms 或 s）", line, col)
    if len(ipart) > 12:
        raise _err("INT_RANGE", f"小数字面量整数部分过长：'{text}'", line, col)
    value = int(ipart) * 100 + int(fpart.ljust(2, "0"))
    if value > 0x7FFFFFFF:
        raise _err("INT_RANGE", f"小数字面量超出 int32：'{text}' -> {value}", line, col)
    return value


def parse_duration_ms(tok: Tok, unit_tok: Tok, what: str = "wait") -> int:
    """Convert a duration token (INT or DEC) followed by unit `ms` or `s` into integer ms.

    Uses exact decimal arithmetic (Decimal on string tokens) so `1.3 s` -> 1300ms
    without float rounding. Raises WAIT_RANGE outside 20..60000 ms.
    """
    from decimal import Decimal, ROUND_HALF_UP

    if tok.kind == "DEC":
        text = tok.value
        # Duration supports up to 3 decimals (millisecond precision, e.g. 0.125s = 125ms)
        if len(text.split(".")[1]) > 3:
            raise _err("DEC_FORMAT", f"时长小数最多 3 位：'{text}'", tok.line, tok.col)
    elif tok.kind == "INT":
        text = str(tok.value)
    else:
        raise _err("SYNTAX", f"{what} 时长必须是数字，实际 {tok.value!r}", tok.line, tok.col)
    if unit_tok.value == "s":
        if unit_tok.kind == "OP":
            raise _err("SYNTAX", f"{what} 单位只支持 ms 或 s", unit_tok.line, unit_tok.col)
        ms_dec = Decimal(text) * Decimal(1000)
    elif unit_tok.value == "ms":
        ms_dec = Decimal(text)
    else:
        raise _err("SYNTAX", f"{what} 单位必须是 ms 或 s（例如 `wait 1.3 s` 或 `wait 200 ms`）", unit_tok.line, unit_tok.col)
    ms = int(ms_dec.to_integral_value(rounding=ROUND_HALF_UP))
    if not (20 <= ms <= 60000):
        raise _err("WAIT_RANGE", f"{what} 时长必须在 20..60000 ms（0.02s..60s）之间，实际 {text} {unit_tok.value} = {ms} ms", tok.line, tok.col)
    return int(ms)


def _expect_duration_unit(p: "Parser", msg: str) -> Tok:
    p.skip_sep()
    tok = p.cur()
    if tok.kind == "IDENT" and tok.value in ("ms", "s"):
        p.advance()
        return tok
    raise _err("SYNTAX", msg, tok.line, tok.col)


def tokenize(text: str) -> list[Tok]:
    if not isinstance(text, str):
        raise _err("SYNTAX", "SLIR 源码必须是字符串")
    toks: list[Tok] = []
    i, n = 0, len(text)
    line, col = 1, 1

    def push(kind: str, value: Any, ln: int, cl: int) -> None:
        if kind == "SEP" and toks and toks[-1].kind == "SEP":
            return
        toks.append(Tok(kind, value, ln, cl))

    while i < n:
        ch = text[i]
        if ch == "\r":
            i += 1
            continue
        if ch == "\n":
            push("SEP", "\n", line, col)
            i += 1
            line += 1
            col = 1
            continue
        if ch in " \t":
            i += 1
            col += 1
            continue
        if ch == "#" or (ch == "/" and i + 1 < n and text[i + 1] == "/"):
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == ";":
            push("SEP", ";", line, col)
            i += 1
            col += 1
            continue
        if ch.isdigit():
            start_i, start_col = i, col
            while i < n and text[i].isdigit():
                i += 1
                col += 1
            if i < n and text[i] == ".":
                i += 1
                col += 1
                fdigits = 0
                while i < n and text[i].isdigit():
                    i += 1
                    col += 1
                    fdigits += 1
                if fdigits == 0:
                    raise _err("DEC_FORMAT", "小数点后缺少数字（应写成 15.0）", line, start_col)
                if fdigits > 3:
                    raise _err("DEC_FORMAT", "小数最多 3 位（角度如 15.5 / 0.05，时长如 0.125s）", line, start_col)
                push("DEC", text[start_i:i], line, start_col)
            else:
                push("INT", int(text[start_i:i]), line, start_col)
            continue
        if ch.isalpha() or ch == "_":
            start_i, start_col = i, col
            while i < n and (text[i].isalnum() or text[i] == "_"):
                if ord(text[i]) > 127:  # identifiers are ASCII only
                    break
                i += 1
                col += 1
            word = text[start_i:i]
            if not IDENT_RE.match(word):
                raise _err("TOKEN", f"非法标识符 '{word}'", line, start_col)
            push("IDENT", word, line, start_col)
            continue
        two = text[i : i + 2]
        if two in ("<=", ">=", "==", "!="):
            push("OP", two, line, col)
            i += 2
            col += 2
            continue
        if ch in "<>+-*/%=(),":
            push("OP", ch, line, col)
            i += 1
            col += 1
            continue
        raise _err(
            "TOKEN",
            f"非法字符 {ch!r}（仅支持 ASCII 字母/数字/运算符/括号；注释用 # 或 //）",
            line,
            col,
        )
    push("SEP", "\n", line, col)
    toks.append(Tok("EOF", None, line, col))
    return toks


class Parser:
    def __init__(self, toks: list[Tok]):
        self.toks = toks
        self.pos = 0

    # -- token helpers --------------------------------------------------
    def cur(self) -> Tok:
        return self.toks[self.pos]

    def at_end(self) -> bool:
        return self.cur().kind == "EOF"

    def advance(self) -> Tok:
        tok = self.toks[self.pos]
        if tok.kind != "EOF":
            self.pos += 1
        return tok

    def skip_sep(self) -> None:
        while self.cur().kind == "SEP":
            self.advance()

    def peek(self) -> Tok:
        self.skip_sep()
        return self.cur()

    def is_kw(self, *words: str) -> bool:
        tok = self.peek()
        return tok.kind == "IDENT" and tok.value in words

    def eat_kw(self, word: str) -> bool:
        if self.is_kw(word):
            self.advance()
            return True
        return False

    def expect_kw(self, word: str, msg: str | None = None) -> Tok:
        self.skip_sep()
        tok = self.cur()
        if tok.kind == "IDENT" and tok.value == word:
            self.advance()
            return tok
        raise _err("SYNTAX", msg or f"此处应为 '{word}'，实际是 {self._describe(tok)}", tok.line, tok.col)

    def expect_op(self, symbol: str) -> Tok:
        self.skip_sep()
        tok = self.cur()
        if tok.kind == "OP" and tok.value == symbol:
            self.advance()
            return tok
        raise _err("SYNTAX", f"此处应为 '{symbol}'，实际是 {self._describe(tok)}", tok.line, tok.col)

    def expect_ident(self, what: str = "标识符") -> Tok:
        self.skip_sep()
        tok = self.cur()
        if tok.kind == "IDENT" and tok.value not in KEYWORDS:
            self.advance()
            return tok
        raise _err("SYNTAX", f"此处应为{what}，实际是 {self._describe(tok)}", tok.line, tok.col)

    def expect_int(self, what: str = "整数") -> Tok:
        self.skip_sep()
        tok = self.cur()
        if tok.kind == "INT":
            self.advance()
            return tok
        raise _err("SYNTAX", f"此处应为{what}（整数字面量），实际是 {self._describe(tok)}", tok.line, tok.col)

    @staticmethod
    def _describe(tok: Tok) -> str:
        if tok.kind == "EOF":
            return "文件结尾"
        if tok.kind == "SEP":
            return "换行/分号"
        return f"'{tok.value}'"

    # -- program --------------------------------------------------------
    def parse_program(self) -> dict:
        self.skip_sep()
        if self.at_end():
            raise _err("TASK_HEADER", "SLIR 内容为空：第一条语句必须是 `task <name>`")
        tok = self.cur()
        if not (tok.kind == "IDENT" and tok.value == "task"):
            raise _err("TASK_HEADER", f"第一条语句必须是 `task <name>`，实际是 {self._describe(tok)}", tok.line, tok.col)
        self.advance()
        name_tok = self.expect_ident("任务名")
        task = name_tok.value
        if not IDENT_RE.match(task) or len(task) > 48:
            raise _err("TASK_NAME", f"任务名非法：'{task}'", name_tok.line, name_tok.col)

        period_ms: int | None = None
        vars_decl: list[dict] = []
        while True:
            self.skip_sep()
            if self.at_end():
                break
            if self.is_kw("period"):
                if period_ms is not None:
                    tok = self.peek()
                    raise _err("SYNTAX", "period 只能声明一次", tok.line, tok.col)
                self.advance()
                ms_tok = self.expect_int("周期毫秒数")
                self.expect_kw("ms", "period 语句格式为 `period 50 ms`")
                if ms_tok.value not in C.PERIOD_CODES:
                    raise _err(
                        "PERIOD_INVALID",
                        f"period 只支持 {C.PERIOD_CODES} ms，实际 {ms_tok.value}",
                        ms_tok.line,
                        ms_tok.col,
                    )
                period_ms = int(ms_tok.value)
                continue
            if self.is_kw("var"):
                if len(vars_decl) >= C.MAX_LOCAL_VARS:
                    tok = self.peek()
                    raise _err(
                        "VAR_COUNT",
                        f"变量最多 {C.MAX_LOCAL_VARS} 个（已声明 {len(vars_decl)} 个），请合并复用",
                        tok.line,
                        tok.col,
                    )
                self.advance()
                vname_tok = self.expect_ident("变量名")
                if any(v["name"] == vname_tok.value for v in vars_decl):
                    raise _err("VAR_SCOPE", f"变量 '{vname_tok.value}' 重复声明", vname_tok.line, vname_tok.col)
                self.expect_op("=")
                expr = self.parse_expr()
                if not ast_check.expr_is_const(expr):
                    raise _err(
                        "VAR_INIT",
                        f"变量 '{vname_tok.value}' 的初值必须是纯常量算术表达式（不能调用传感器或引用变量）",
                        vname_tok.line,
                        vname_tok.col,
                    )
                init = ast_check.fold_const(expr, vname_tok.line, vname_tok.col)
                vars_decl.append({"name": vname_tok.value, "init": init})
                continue
            break

        body = self.parse_stmt_list(stop_words=set())
        self.skip_sep()
        tok = self.cur()
        if tok.kind != "EOF":
            if tok.kind == "IDENT" and tok.value in ("end", "else"):
                raise _err("SYNTAX", f"多余的 '{tok.value}'：没有与之匹配的 if/repeat", tok.line, tok.col)
            raise _err("UNKNOWN_KEYWORD", f"无法解析的内容 {self._describe(tok)}", tok.line, tok.col)
        ast: dict = {"task": task, "body": body}
        if period_ms is not None:
            ast["period_ms"] = period_ms
        if vars_decl:
            ast["vars"] = vars_decl
        if not body:
            raise _err("SYNTAX", "至少需要一条动作语句（例如 `write servo1 ( 90.0 )` 或 `stop`）")
        return ast

    # -- statements -----------------------------------------------------
    def parse_stmt_list(self, stop_words: set[str]) -> list[dict]:
        out: list[dict] = []
        while True:
            self.skip_sep()
            tok = self.cur()
            if tok.kind == "EOF":
                if stop_words:
                    raise _err(
                        "SYNTAX",
                        "块没有闭合：缺少 '" + "'/'".join(sorted(stop_words)) + "'",
                        tok.line,
                        tok.col,
                    )
                break
            if tok.kind == "IDENT" and tok.value in stop_words:
                break
            out.append(self.parse_stmt())
        return out

    def parse_stmt(self) -> dict:
        self.skip_sep()
        tok = self.cur()
        if tok.kind != "IDENT":
            raise _err("SYNTAX", f"此处应为一条语句，实际是 {self._describe(tok)}", tok.line, tok.col)
        word = tok.value
        if word == "set":
            self.advance()
            name_tok = self.expect_ident("变量名")
            self.expect_op("=")
            expr = self.parse_expr()
            return {"op": "set", "var": name_tok.value, "expr": expr}
        if word == "write":
            self.advance()
            cap_tok = self.expect_ident("输出通道")
            if cap_tok.value not in BC.WRITE_CAP_IDS:
                raise _err(
                    "WRITE_CAP",
                    f"未知输出通道 '{cap_tok.value}'（只能是 servo1/servo2/led_on/led_blink/alarm）",
                    cap_tok.line,
                    cap_tok.col,
                )
            self.expect_op("(")
            expr = self.parse_expr()
            self.expect_op(")")
            return {"op": "write", "cap": cap_tok.value, "expr": expr}
        if word == "set_tilt_warn":
            self.advance()
            self.expect_op("(")
            expr = self.parse_expr()
            self.expect_op(")")
            return {"op": "set_tilt_warn", "expr": expr}
        if word == "emit":
            self.advance()
            int_tok = self.expect_int("事件码")
            if not (0 <= int_tok.value <= C.EMIT_MAX_EVENT_ID):
                raise _err(
                    "EMIT_RANGE",
                    f"emit 的事件码必须在 0..{C.EMIT_MAX_EVENT_ID} 之间，实际 {int_tok.value}",
                    int_tok.line,
                    int_tok.col,
                )
            return {"op": "emit", "event": int(int_tok.value)}
        if word == "if":
            self.advance()
            cond = self.parse_expr()
            self.expect_kw("then", "if 语句格式为 `if <条件> then ... [else ...] end`")
            then_body = self.parse_stmt_list(stop_words={"else", "end"})
            else_body: list[dict] = []
            if self.eat_kw("else"):
                else_body = self.parse_stmt_list(stop_words={"end"})
            self.expect_kw("end", "if 语句缺少 end")
            return {"op": "if", "cond": cond, "then": then_body, "else": else_body}
        if word == "repeat":
            self.advance()
            int_tok = self.expect_int("重复次数")
            if not (1 <= int_tok.value <= 16):
                raise _err(
                    "REPEAT_RANGE",
                    f"repeat 次数必须在 1..16 之间，实际 {int_tok.value}",
                    int_tok.line,
                    int_tok.col,
                )
            self.expect_kw("times", "repeat 语句格式为 `repeat N times ... end`")
            body = self.parse_stmt_list(stop_words={"end"})
            self.expect_kw("end", "repeat 语句缺少 end")
            return {"op": "repeat", "times": int(int_tok.value), "body": body}
        if word == "wait":
            self.advance()
            self.skip_sep()
            num_tok = self.cur()
            if num_tok.kind not in ("INT", "DEC"):
                raise _err("SYNTAX", f"wait 后应为数字时长，实际是 {self._describe(num_tok)}", num_tok.line, num_tok.col)
            self.advance()
            unit_tok = _expect_duration_unit(self, "wait 时长单位必须是 ms 或 s（例如 `wait 500 ms` 或 `wait 1.5 s`）")
            ms = parse_duration_ms(num_tok, unit_tok, "wait")
            return {"op": "wait", "ms": int(ms)}
        if word == "every":
            self.advance()
            self.skip_sep()
            num_tok = self.cur()
            if num_tok.kind not in ("INT", "DEC"):
                raise _err("SYNTAX", f"every 后应为周期数字，实际是 {self._describe(num_tok)}", num_tok.line, num_tok.col)
            self.advance()
            unit_tok = _expect_duration_unit(self, "every 周期单位必须是 ms 或 s（例如 `every 1.3 s do`）")
            ms = parse_duration_ms(num_tok, unit_tok, "every")
            self.expect_kw("do", "every 语句格式为 `every 1.3 s do ... end`（单位后可写 do）")
            body = self.parse_stmt_list(stop_words={"end"})
            self.expect_kw("end", "every 语句缺少 end")
            return {"op": "every", "ms": int(ms), "body": body}
        if word == "report":
            self.advance()
            self.skip_sep()
            # Accept both `report(expr)` and `report expr`
            if self.cur().kind == "OP" and self.cur().value == "(":
                # Only consume '(' as part of report call if the matching ')' wraps the whole expr
                # Try sub-parser parse_expr then ')': standard report(expr)
                save = self.pos
                self.advance()
                expr = self.parse_expr()
                if self.cur().kind == "OP" and self.cur().value == ")":
                    self.advance()
                else:
                    # Expression had internal parens e.g. report((x+1)/2): rewind and parse full expression
                    self.pos = save
                    expr = self.parse_expr()
            else:
                expr = self.parse_expr()
            return {"op": "report", "expr": expr}
        if word == "stop":
            self.advance()
            return {"op": "stop"}
        if word == "task":
            raise _err("SYNTAX", "`task` 只能出现在第一行", tok.line, tok.col)
        if word == "var":
            raise _err("SYNTAX", "`var` 声明必须写在所有动作语句之前", tok.line, tok.col)
        if word == "period":
            raise _err("SYNTAX", "`period` 必须写在所有动作语句之前", tok.line, tok.col)
        if word in ("then", "else", "end", "times", "ms", "s", "do"):
            raise _err("SYNTAX", f"位置错误的 '{word}'", tok.line, tok.col)
        if word in ("and", "or", "not"):
            raise _err("SYNTAX", f"表达式运算符 '{word}' 不能作为语句开头", tok.line, tok.col)
        raise _err("UNKNOWN_KEYWORD", f"未知语句关键字 '{word}'", tok.line, tok.col)

    # -- expressions ----------------------------------------------------
    def parse_expr(self) -> dict:
        return self.parse_or()

    def parse_or(self) -> dict:
        left = self.parse_and()
        while self.is_kw("or"):
            self.advance()
            right = self.parse_and()
            left = {"bin": "or", "l": left, "r": right}
        return left

    def parse_and(self) -> dict:
        left = self.parse_cmp()
        while self.is_kw("and"):
            self.advance()
            right = self.parse_cmp()
            left = {"bin": "and", "l": left, "r": right}
        return left

    def _cur_cmp_op(self) -> str | None:
        tok = self.peek()
        if tok.kind == "OP" and tok.value in CMP_OPS:
            return tok.value
        return None

    def parse_cmp(self) -> dict:
        left = self.parse_add()
        op = self._cur_cmp_op()
        if op is None:
            return left
        self.advance()
        right = self.parse_add()
        node = {"bin": op, "l": left, "r": right}
        if self._cur_cmp_op() is not None:
            tok = self.peek()
            raise _err(
                "SYNTAX",
                "不支持连续比较（例如 a < b < c），请用 and 组合成 (a < b) and (b < c)",
                tok.line,
                tok.col,
            )
        return node

    def parse_add(self) -> dict:
        left = self.parse_mul()
        while True:
            tok = self.peek()
            if tok.kind == "OP" and tok.value in ADD_OPS:
                self.advance()
                right = self.parse_mul()
                left = {"bin": tok.value, "l": left, "r": right}
            else:
                return left

    def parse_mul(self) -> dict:
        left = self.parse_unary()
        while True:
            tok = self.peek()
            if tok.kind == "OP" and tok.value in MUL_OPS:
                self.advance()
                right = self.parse_unary()
                left = {"bin": tok.value, "l": left, "r": right}
            else:
                return left

    def parse_unary(self) -> dict:
        tok = self.peek()
        if tok.kind == "OP" and tok.value == "-":
            self.advance()
            return {"un": "-", "e": self.parse_unary()}
        if tok.kind == "IDENT" and tok.value == "not":
            self.advance()
            return {"un": "not", "e": self.parse_unary()}
        return self.parse_primary()

    def parse_primary(self) -> dict:
        tok = self.peek()
        if tok.kind == "INT":
            self.advance()
            if not (-0x80000000 <= tok.value <= 0x7FFFFFFF):
                raise _err("INT_RANGE", f"整数常量超出 int32：{tok.value}", tok.line, tok.col)
            return {"num": int(tok.value)}
        if tok.kind == "DEC":
            self.advance()
            return {"num": decimal_to_cdeg(tok.value, tok.line, tok.col)}
        if tok.kind == "OP" and tok.value == "(":
            self.advance()
            expr = self.parse_expr()
            self.expect_op(")")
            return expr
        if tok.kind == "IDENT":
            word = tok.value
            if word in MATH_CALL_ARITY:
                self.advance()
                self.expect_op("(")
                args: list[dict] = []
                self.skip_sep()
                if not (self.cur().kind == "OP" and self.cur().value == ")"):
                    while True:
                        args.append(self.parse_expr())
                        if self.cur().kind == "OP" and self.cur().value == ",":
                            self.advance()
                            continue
                        break
                self.expect_op(")")
                arity = MATH_CALL_ARITY[word]
                if len(args) != arity:
                    raise _err("CALL_ARGS", f"{word}() 需要 {arity} 个参数，实际给了 {len(args)} 个", tok.line, tok.col)
                # Map directly to bytecode unary/binary/ternary function names
                # For abs: single arg -> {"call": "abs", "args": [...]}
                if len(args) == 1:
                    return {"call": word, "args": args}
                return {"call": word, "args": args}
            if word in CALL_NAMES:
                self.advance()
                if not (self.peek().kind == "OP" and self.peek().value == "("):
                    nxt = self.peek()
                    raise _err("CALL_ARGS", f"{word} 是无参函数，必须写成 {word}() 形式", nxt.line, nxt.col)
                self.advance()
                self.skip_sep()
                if not (self.cur().kind == "OP" and self.cur().value == ")"):
                    nxt = self.cur()
                    raise _err("CALL_ARGS", f"{word}() 不接受参数，请写成 {word}()", nxt.line, nxt.col)
                self.advance()
                return {"call": word}
            if word in KEYWORDS:
                raise _err("SYNTAX", f"此处应为表达式，实际是关键字 '{word}'", tok.line, tok.col)
            self.advance()
            if self.peek().kind == "OP" and self.peek().value == "(":
                nxt = self.peek()
                raise _err(
                    "CALL_UNKNOWN",
                    f"未知函数 '{word}'；只支持 pitch/roll/acc/gyro/lux/uptime_ms 与 "
                    "btn0/btn1/mpu_ok/mpu_stale/lux_ok",
                    nxt.line,
                    nxt.col,
                )
            return {"var": word}
        raise _err("SYNTAX", f"此处应为表达式，实际是 {self._describe(tok)}", tok.line, tok.col)


def parse(text: str) -> dict:
    """Parse text SLIR into the canonical AST dict (schema: schemas/slir_ast.schema.json)."""
    toks = tokenize(text)
    parser = Parser(toks)
    return parser.parse_program()

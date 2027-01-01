"""FROZEN public compiler API -- see spec/compiler_api_contract.md.

    compile_slir(text, *, target_node=1, period_ms=None, max_steps_per_tick=200,
                 monotonic_seq=1, parent_seq=0, template_id=0, flags=0, key=None)
    compile_ast(ast_dict, *, ...same keywords...)
    parse_slir(text) -> dict
    disassemble(pkg_or_body: bytes) -> str
    summarize_ast_zh(ast) -> str
    format_feedback_zh(errors) -> str
    SlirCompileError
    CompiledPackage            # dataclass

Text SLIR and JSON AST share one semantic backend (ast_check -> codegen), so two
equivalent programs compile to *byte-identical* bodies.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from compiler import ast_check
from compiler import bytecode as BC
from compiler import codegen
from compiler import constants as C
from compiler import schema_check
from compiler import slir_parser
from compiler.errors import SlirCompileError, format_feedback_zh, make_error
from wire.package import build_and_sign_package, unpack_pkg_header, verify_package

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCHEMA_DIR = _REPO_ROOT / "schemas"

COMPILER_VERSION = "1.0.0"


@dataclass
class CompiledPackage:
    """Compiled SLIR rule: raw body + signed package + metadata."""

    body: bytes
    pkg: bytes
    header: dict
    ast: dict
    slir_text: str
    summary_zh: str
    code_bytes_len: int = 0
    w_max_steps: int = 0
    max_stack: int = 0
    warnings: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.code_bytes_len:
            self.code_bytes_len = len(self.body)


# ---------------------------------------------------------------------------
# schema helpers
# ---------------------------------------------------------------------------
@lru_cache(maxsize=8)
def _load_schema(name: str) -> dict | None:
    path = _SCHEMA_DIR / name
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # pragma: no cover - corrupt schema is a dev error
        return None


def _schema_errors(instance: Any, schema_name: str) -> list[str]:
    schema = _load_schema(schema_name)
    if not schema:
        return []
    try:
        errs = schema_check.validate(instance, schema)
    except schema_check.SchemaError:  # pragma: no cover
        return []
    if errs:
        return errs
    # optional secondary validation when the real library happens to be installed
    try:
        import jsonschema  # type: ignore
    except Exception:
        return []
    try:
        jsonschema.validate(instance, schema)
    except Exception as exc:  # pragma: no cover - only when library present
        return [f"jsonschema: {getattr(exc, 'message', exc)}"]
    return []


def validate_ast_schema(ast: dict) -> None:
    """Reject ASTs that violate schemas/slir_ast.schema.json (strict, extra keys rejected)."""
    errs = _schema_errors(ast, "slir_ast.schema.json")
    if errs:
        raise SlirCompileError([make_error("AST_INVALID", msg) for msg in errs[:8]])


# ---------------------------------------------------------------------------
# period / header parameter helpers
# ---------------------------------------------------------------------------
def _resolve_period(norm_ast: dict, period_ms: int | None) -> tuple[int, int]:
    if period_ms is not None:
        if isinstance(period_ms, bool) or not isinstance(period_ms, int) or period_ms not in C.PERIOD_CODES:
            raise SlirCompileError(
                [make_error("PERIOD_INVALID", f"period_ms 只支持 {C.PERIOD_CODES}，实际 {period_ms!r}")]
            )
        resolved = int(period_ms)
    elif norm_ast.get("period_ms") is not None:
        resolved = int(norm_ast["period_ms"])
    else:
        resolved = C.PERIOD_MS_DEFAULT
    return resolved, C.PERIOD_CODES.index(resolved)


def _check_u32(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SlirCompileError([make_error("PARAM_RANGE", f"{name} 必须是整数，实际 {value!r}")])
    if not (0 <= value <= 0xFFFFFFFF):
        raise SlirCompileError([make_error("PARAM_RANGE", f"{name} 必须在 0..4294967295，实际 {value}")])
    return int(value)


def _compile_normalised(
    norm_ast: dict,
    *,
    target_node: int,
    period_ms: int | None,
    max_steps_per_tick: int,
    monotonic_seq: int,
    parent_seq: int,
    template_id: int,
    flags: int,
    key: bytes | None,
) -> CompiledPackage:
    if target_node not in (C.NODE_A_PKG, C.NODE_B_PKG):
        raise SlirCompileError(
            [make_error("TARGET_NODE", f"target_node 只能是 {C.NODE_A_PKG} 或 {C.NODE_B_PKG}，实际 {target_node!r}")]
        )
    seq = _check_u32("monotonic_seq", monotonic_seq)
    parent = _check_u32("parent_seq", parent_seq)
    tid = _check_u32("template_id", template_id)
    flag_bits = _check_u32("flags", flags)
    resolved_period, period_code = _resolve_period(norm_ast, period_ms)

    cg = codegen.compile_body(norm_ast, max_steps_per_tick=max_steps_per_tick)
    body = cg.body
    budget = min(C.MAX_STEPS_PER_TICK_LIMIT, max(int(max_steps_per_tick), int(cg.w_max_steps)))

    pkg, header = build_and_sign_package(
        body,
        monotonic_seq=seq,
        caps_read=cg.caps_read,
        caps_write=cg.caps_write,
        max_steps_per_tick=budget,
        target_node=target_node,
        period_code=period_code,
        parent_seq=parent,
        template_id=tid,
        flags=flag_bits,
        key=key,
    )
    header = dict(header)
    header["period_ms"] = resolved_period
    header["task"] = norm_ast["task"]
    header["w_max_steps"] = int(cg.w_max_steps)
    header["max_stack"] = int(cg.max_stack)
    header["compiler_version"] = COMPILER_VERSION

    ok, detail = verify_package(pkg, key=key)
    if not ok:  # pragma: no cover - defensive self-check
        raise SlirCompileError([make_error("INTERNAL", f"编译产出的签名包无法自验：{detail}")])

    slir_text = ast_check.to_text(norm_ast, period_ms=resolved_period)
    summary = summarize_ast_zh(norm_ast)
    return CompiledPackage(
        body=body,
        pkg=pkg,
        header=header,
        ast=norm_ast,
        slir_text=slir_text,
        summary_zh=summary,
        code_bytes_len=len(body),
        w_max_steps=int(cg.w_max_steps),
        max_stack=int(cg.max_stack),
    )


# ---------------------------------------------------------------------------
# public compile entry points
# ---------------------------------------------------------------------------
def parse_slir(text: str) -> dict:
    """Parse text SLIR into the canonical AST dict (validated against the JSON schema)."""
    try:
        raw = slir_parser.parse(text)
        norm = ast_check.normalise(raw, grammar_version="v2")
        validate_ast_schema(norm)
        return norm
    except SlirCompileError:
        raise
    except Exception as exc:  # pragma: no cover - contract: never leak raw exceptions
        raise SlirCompileError([make_error("INTERNAL", f"{type(exc).__name__}: {exc}")])


def compile_slir(
    text: str,
    *,
    target_node: int = 1,
    period_ms: int | None = None,
    max_steps_per_tick: int = C.MAX_STEPS_PER_TICK_DEFAULT,
    monotonic_seq: int = 1,
    parent_seq: int = 0,
    template_id: int = 0,
    flags: int = 0,
    key: bytes | None = None,
    grammar_version: str = "v2",
) -> CompiledPackage:
    try:
        if grammar_version == "v1":
            raw = slir_parser.parse(text)
            norm = ast_check.normalise(raw, grammar_version="v1")
            validate_ast_schema(norm)
        else:
            norm = parse_slir(text)
        return _compile_normalised(
            norm,
            target_node=target_node,
            period_ms=period_ms,
            max_steps_per_tick=max_steps_per_tick,
            monotonic_seq=monotonic_seq,
            parent_seq=parent_seq,
            template_id=template_id,
            flags=flags,
            key=key,
        )
    except SlirCompileError:
        raise
    except Exception as exc:  # pragma: no cover
        raise SlirCompileError([make_error("INTERNAL", f"{type(exc).__name__}: {exc}")])


def compile_ast(
    ast_dict: dict,
    *,
    target_node: int = 1,
    period_ms: int | None = None,
    max_steps_per_tick: int = C.MAX_STEPS_PER_TICK_DEFAULT,
    monotonic_seq: int = 1,
    parent_seq: int = 0,
    template_id: int = 0,
    flags: int = 0,
    key: bytes | None = None,
    grammar_version: str = "v2",
) -> CompiledPackage:
    try:
        if isinstance(ast_dict, CompiledPackage):  # convenience, not part of the contract
            norm = ast_check.normalise(ast_dict.ast, grammar_version=grammar_version)
        else:
            validate_ast_schema(ast_dict)
            norm = ast_check.normalise(ast_dict, grammar_version=grammar_version)
            validate_ast_schema(norm)
        return _compile_normalised(
            norm,
            target_node=target_node,
            period_ms=period_ms,
            max_steps_per_tick=max_steps_per_tick,
            monotonic_seq=monotonic_seq,
            parent_seq=parent_seq,
            template_id=template_id,
            flags=flags,
            key=key,
        )
    except SlirCompileError:
        raise
    except Exception as exc:  # pragma: no cover
        raise SlirCompileError([make_error("INTERNAL", f"{type(exc).__name__}: {exc}")])


# ---------------------------------------------------------------------------
# disassembler
# ---------------------------------------------------------------------------
def disassemble(pkg_or_body: bytes) -> str:
    """Disassemble a signed package (64B header + body + 32B HMAC) or a bare body."""
    data = bytes(pkg_or_body)
    lines: list[str] = []
    if (
        len(data) >= C.PKG_HDR_SIZE + C.PKG_HMAC_SIZE
        and data[0] == C.PKG_MAGIC_BYTES[0]
        and data[1] == C.PKG_MAGIC_BYTES[1]
    ):
        try:
            hdr = unpack_pkg_header(data[: C.PKG_HDR_SIZE])
        except ValueError as exc:
            raise SlirCompileError([make_error("DISASM", f"包头解析失败：{exc}")])
        blen = int(hdr["body_len"])
        if len(data) != C.PKG_HDR_SIZE + blen + C.PKG_HMAC_SIZE:
            raise SlirCompileError([make_error("DISASM", f"包头 body_len={blen} 与总长 {len(data)} 不匹配")])
        body = data[C.PKG_HDR_SIZE : C.PKG_HDR_SIZE + blen]
        lines.append(
            "; TrustLogic SafeVM disassembly (signed package)"
            f"  seq={hdr['monotonic_seq']} parent={hdr['parent_seq']} node={hdr['target_node']}"
            f" period={hdr['period_ms']}ms"
        )
        lines.append(
            f"; caps_read=0x{hdr['caps_read']:08X} caps_write=0x{hdr['caps_write']:08X}"
            f" steps={hdr['max_steps_per_tick']} template={hdr['template_id']}"
            f" body={blen}B crc32=0x{hdr['body_crc32']:08X}"
        )
    else:
        body = data
    try:
        lines.append(BC.disassemble_body(body))
    except SlirCompileError as exc:
        raise SlirCompileError([make_error("DISASM", f"字节码反汇编失败：{exc.errors[0]['message']}")])
    text = "\n".join(lines)
    return text if text else "; (empty disassembly)"


# ---------------------------------------------------------------------------
# Chinese human-readable summary
# ---------------------------------------------------------------------------
_SENSOR_ZH = {
    "pitch": "俯仰角",
    "roll": "横滚角",
    "acc": "加速度",
    "gyro": "角速度",
    "lux": "光照",
    "uptime_ms": "运行时长",
    "uptime": "运行时长",
}
_FLAG_ZH = {
    "btn0": ("按键0按下", "按键0未按下"),
    "btn1": ("急停按键按下", "急停按键未按下"),
    "mpu_ok": ("MPU数据正常", "MPU数据异常"),
    "mpu_stale": ("MPU数据陈旧", "MPU数据不陈旧"),
    "lux_ok": ("光照数据有效", "光照数据无效"),
}
_CAP_ZH = {"servo1": "舵机1", "servo2": "舵机2", "led_on": "LED常亮", "led_blink": "LED闪烁", "alarm": "告警等级"}
_BIN_ZH = {
    "+": "+",
    "-": "-",
    "*": "*",
    "/": "/",
    "%": "取模",
    "<": "小于",
    "<=": "小于等于",
    ">": "大于",
    ">=": "大于等于",
    "==": "等于",
    "!=": "不等于",
    "and": "且",
    "or": "或",
}
_ANGLE_CALLS = {"pitch", "roll"}


def _cdeg_text(value: int) -> str:
    sign = "-" if value < 0 else ""
    av = abs(int(value))
    return f"{sign}{av // 100}.{av % 100:02d}°"


def _num_zh(value: int, unit: str | None) -> str:
    if unit == "cdeg":
        return _cdeg_text(int(value))
    return str(int(value))


def _contains_angle(expr: dict) -> bool:
    if "call" in expr and expr["call"] in _ANGLE_CALLS:
        return True
    if "bin" in expr:
        return _contains_angle(expr["l"]) or _contains_angle(expr["r"])
    if "un" in expr:
        return _contains_angle(expr["e"])
    return False


def _expr_zh(expr: dict, unit: str | None = None) -> str:
    if "num" in expr:
        return _num_zh(int(expr["num"]), unit)
    if "var" in expr:
        return str(expr["var"])
    if "call" in expr:
        return _SENSOR_ZH.get(expr["call"], expr["call"])
    if "un" in expr:
        if expr["un"] == "not":
            inner = expr["e"]
            if "call" in inner and inner["call"] in _FLAG_ZH:
                return _FLAG_ZH[inner["call"]][1]
            return f"非({_expr_zh(inner)})"
        return f"-{_expr_zh(expr['e'], unit)}"
    if "bin" in expr:
        op = expr["bin"]
        if op in ("and", "or"):
            left = _expr_zh(expr["l"])
            right = _expr_zh(expr["r"])
            return f"{left} 且 {right}" if op == "and" else f"({left} 或 {right})"
        if op in ("<", "<=", ">", ">=", "==", "!="):
            return _cmp_zh(expr["l"], op, expr["r"])
        lunit = unit if ("num" in expr["l"]) else None
        runit = unit if ("num" in expr["r"]) else None
        return f"{_expr_zh(expr['l'], lunit)} {_BIN_ZH.get(op, op)} {_expr_zh(expr['r'], runit)}"
    return "?"


def _cmp_zh(left: dict, op: str, right: dict) -> str:
    # flag predicates: btn0() == 1 / btn0() == 0 / not btn0() ...
    if "call" in left and left["call"] in _FLAG_ZH and "num" in right and int(right["num"]) in (0, 1):
        flag = left["call"]
        truthy = int(right["num"]) == 1
        if op == "!=":
            truthy = not truthy
        elif op in (">", ">="):
            truthy = True
        elif op in ("<", "<="):
            truthy = False
        pos, neg = _FLAG_ZH[flag]
        return pos if truthy else neg
    unit = "cdeg" if (_contains_angle(left) or _contains_angle(right)) else None
    return f"{_expr_zh(left, unit)} {_BIN_ZH.get(op, op)} {_expr_zh(right, unit)}"


def _stmt_zh(stmt: dict) -> str:
    op = stmt["op"]
    if op == "set":
        return f"{stmt['var']} = {_expr_zh(stmt['expr'])}"
    if op == "write":
        cap = stmt["cap"]
        name = _CAP_ZH[cap]
        expr = stmt["expr"]
        if cap in ("servo1", "servo2"):
            if "num" in expr:
                return f"{name}转到 {_cdeg_text(int(expr['num']))}"
            if "var" in expr:
                return f"{name}转到 {_expr_zh(expr)}（百分度）"
            return f"{name}设为 {_expr_zh(expr, 'cdeg')}"
        if cap == "alarm":
            if "num" in expr:
                lvl = int(expr["num"])
                words = {0: "正常", 1: "提示", 2: "警告", 3: "严重"}
                return f"告警等级设为 {lvl}（{words.get(lvl, '自定义')}）"
            return f"告警等级设为 {_expr_zh(expr)}"
        if "num" in expr:
            v = int(expr["num"])
            if cap == "led_on":
                return f"LED 常亮掩码设为 {v}（0b{v & 0x0F:04b}）"
            return f"LED 闪烁掩码设为 {v}（0b{v & 0x0F:04b}）"
        return f"{name}掩码设为 {_expr_zh(expr)}"
    if op == "set_tilt_warn":
        expr = stmt["expr"]
        if "num" in expr:
            return f"把倾角告警阈值参数写为 {_cdeg_text(int(expr['num']))}（param_id=1）"
        return f"把倾角告警阈值参数写为 {_expr_zh(expr)}（param_id=1）"
    if op == "emit":
        return f"向上位机发射事件码 {stmt['event']}"
    if op == "wait":
        ms = int(stmt["ms"])
        return f"非阻塞等待 {ms} ms" + (f"（{ms / 1000.0:.2f} 秒）" if ms >= 1000 else "")
    if op == "every":
        return f"每 {int(stmt['ms'])} ms 并行触发一次（{_stmts_zh(stmt['body'])}）"
    if op == "report":
        return f"向上位机上报数值 {_expr_zh(stmt['expr'])}（param_id=254）"
    if op == "stop":
        return "停机（此后保持最终输出，不再执行）"
    if op == "if":
        then_text = _stmts_zh(stmt["then"])
        else_text = _stmts_zh(stmt["else"])
        cond = _expr_zh(stmt["cond"])
        if else_text:
            return f"若 {cond}：{then_text}；否则：{else_text}"
        return f"若 {cond}：{then_text}"
    if op == "repeat":
        return f"重复 {stmt['times']} 次：{_stmts_zh(stmt['body'])}"
    return op


def _stmts_zh(body: list[dict]) -> str:
    if not body:
        return "什么都不做"
    parts = [_stmt_zh(stmt) for stmt in body]
    if len(parts) == 1:
        return parts[0]
    return "、".join(parts)


def summarize_ast_zh(ast: dict) -> str:
    """Generate a fluent Chinese rule summary (thresholds/angles rendered readably)."""
    try:
        norm = ast_check.normalise(ast)
        period = norm.get("period_ms") or C.PERIOD_MS_DEFAULT
        lines: list[str] = [f"任务 {norm['task']}（控制周期 {period} ms）"]
        decls = norm.get("vars") or []
        if decls:
            lines.append("局部变量：" + "、".join(f"{d['name']}（初值 {d['init']}）" for d in decls))
        else:
            lines.append("局部变量：无（纯组合逻辑）")
        lines.append("动作序列（按顺序执行，遇到 wait 暂停、遇到 stop 后保持输出）：")
        for idx, stmt in enumerate(norm["body"], 1):
            lines.append(f"{idx}. {_stmt_zh(stmt)}")
        has_wait = _has_op(norm["body"], "wait")
        lines.append(
            "执行方式：每 "
            + str(period)
            + " ms 执行一遍上述逻辑"
            + ("；遇到 wait 会暂停后续语句直到计时到点" if has_wait else "；每个控制周期完整执行一遍")
            + "。"
        )
        return "\n".join(lines)
    except SlirCompileError:
        raise
    except Exception as exc:  # pragma: no cover
        raise SlirCompileError([make_error("INTERNAL", f"生成中文摘要失败：{type(exc).__name__}: {exc}")])


def _has_op(body: list[dict], op_name: str) -> bool:
    for stmt in body:
        if stmt["op"] == op_name:
            return True
        if stmt["op"] == "if" and (_has_op(stmt["then"], op_name) or _has_op(stmt["else"], op_name)):
            return True
        if stmt["op"] == "repeat" and _has_op(stmt["body"], op_name):
            return True
    return False


__all__ = [
    "CompiledPackage",
    "SlirCompileError",
    "compile_slir",
    "compile_ast",
    "parse_slir",
    "disassemble",
    "summarize_ast_zh",
    "format_feedback_zh",
    "validate_ast_schema",
    "COMPILER_VERSION",
]

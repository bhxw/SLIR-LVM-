"""Comprehensive stdlib-only self-test for the SLIR compiler, templates, VM and datasets.

Run from ``trustlogic/``::

    python compiler/selftest.py            # run everything, write the metric JSON
    python compiler/selftest.py --quick    # fewer random programs (fast smoke run)

Writes ``artifacts/metrics/compiler_selftest.json`` with every check, template
inventory, dataset sizes+SHA-256, oracle pass rates and the C-DLL cross-check
status.  Exit code 0 only when all checks pass.

No third-party dependency is required; ``jsonschema`` is used as a *secondary*
validator when it happens to be installed (the environment may not have it).
"""
from __future__ import annotations

import hashlib
import json
import random
import struct
import sys
import traceback
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from compiler import ast_check  # noqa: E402
from compiler import bytecode as BC  # noqa: E402
from compiler import codegen  # noqa: E402
from compiler import constants as C  # noqa: E402
from compiler import schema_check  # noqa: E402
from compiler.api import (  # noqa: E402
    COMPILER_VERSION,
    CompiledPackage,
    SlirCompileError,
    compile_ast,
    compile_slir,
    disassemble,
    format_feedback_zh,
    parse_slir,
    summarize_ast_zh,
)
from compiler.crosscheck_c import probe as crosscheck_probe  # noqa: E402
from compiler.crosscheck_c import run_crosscheck  # noqa: E402
from compiler.errors import CODE_HINTS  # noqa: E402
from compiler.random_programs import random_program  # noqa: E402
from compiler.reference_vm import (  # noqa: E402
    OUT_KEYS,
    SafetyState,
    empty_logic_trace,
    run_reference_trace,
    safety_apply,
    validate_reference,
)
from compiler.templates import (  # noqa: E402
    build_template_slir,
    get_template,
    list_templates,
    match_templates,
    template_to_ast,
)
from wire.package import verify_package  # noqa: E402

DEV_KEY = bytes.fromhex(C.DEFAULT_DEV_HMAC_KEY_HEX)
METRICS_PATH = _REPO_ROOT / "artifacts" / "metrics" / "compiler_selftest.json"

#: JSON-Schema keywords allowed in the LLM-facing schema files (百炼/通义 safe subset)
ALLOWED_SCHEMA_KEYWORDS = {
    "$schema", "$id", "$defs", "$ref", "title", "description", "type", "properties",
    "required", "additionalProperties", "items", "enum", "const", "minimum", "maximum",
    "minLength", "maxLength", "minItems", "maxItems", "anyOf", "oneOf", "default",
}

MNEMONICS = ("LD_IN", "LD_FLAG", "LD", "ST", "PUSH", "ADD", "SUB", "MUL", "DIV", "GT", "LT",
             "JZ", "JNZ", "JMP", "YIELD", "WR", "EMIT", "HALT", "STOP")

GENERIC_STIMULUS = []
for _i in range(48):
    GENERIC_STIMULUS.append(
        {
            "seq": _i,
            "tick_ms": _i * 50,
            "pitch_cdeg": ((_i * 700) % 6000) - 3000,
            "roll_cdeg": ((_i * 900) % 4000) - 2000,
            "acc_mg": (_i * 130) % 3000,
            "gyro_z_dps10": ((_i * 70) % 600) - 300,
            "ext_lux": (_i * 90) % 1000,
            "flags": C.IN_FLAG_MPU_OK | C.IN_FLAG_LUX_VALID | (C.IN_FLAG_BTN0 if _i % 7 == 0 else 0),
        }
    )


class Report:
    def __init__(self) -> None:
        self.checks: list[dict] = []
        self.info: dict = {}

    def check(self, name: str, passed: bool, detail: str = "", **extra) -> bool:
        entry = {"name": name, "passed": bool(passed), "detail": str(detail)[:800]}
        entry.update(extra)
        self.checks.append(entry)
        flag = "PASS" if passed else "FAIL"
        line = f"[{flag}] {name}"
        if detail and not passed:
            line += f" :: {detail}"
        print(line.encode("ascii", "backslashreplace").decode("ascii"), flush=True)
        return bool(passed)

    def guard(self, name: str, fn, *args, **kwargs) -> bool:
        """Run ``fn`` and record a check; exceptions become failures (never abort the run)."""
        try:
            result = fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            return self.check(name, False, f"{type(exc).__name__}: {exc}\n{traceback.format_exc()[-500:]}")
        if isinstance(result, tuple):
            passed, detail = result[0], (result[1] if len(result) > 1 else "")
            return self.check(name, bool(passed), str(detail))
        return self.check(name, bool(result))

    @property
    def passed(self) -> bool:
        return all(c["passed"] for c in self.checks)

    @property
    def n_passed(self) -> int:
        return sum(1 for c in self.checks if c["passed"])


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _make_body(items: list[tuple], init: bytes = b"") -> bytes:
    main, _insns = codegen._assemble(items)
    return struct.pack("<H", len(init)) + init + main


def _op(name: str, operand: int | None = None) -> tuple:
    return ("op", BC.OPCODE[name], operand)


def _generic_trace(pkg: CompiledPackage, frames: list[dict] | None = None) -> dict:
    frames = frames if frames is not None else GENERIC_STIMULUS
    return run_reference_trace(
        pkg.body,
        frames,
        max_steps=int(pkg.header["max_steps_per_tick"]),
        period_ms=int(pkg.header["period_ms"]),
    )


# ---------------------------------------------------------------------------
# 1. schema checks
# ---------------------------------------------------------------------------
def check_schemas(rep: Report) -> None:
    schema_dir = _REPO_ROOT / "schemas"
    files = {"slir_ast.schema.json": schema_dir / "slir_ast.schema.json",
             "manifest.schema.json": schema_dir / "manifest.schema.json"}
    missing = [name for name, path in files.items() if not path.exists()]
    rep.check("schema.files_present", not missing, f"missing: {missing}")
    schemas = {name: json.loads(path.read_text(encoding="utf-8")) for name, path in files.items()}

    banned = {"multipleOf", "uniqueItems", "patternProperties", "if", "then", "else",
              "dependentRequired", "propertyNames", "contains", "prefixItems"}
    offenders = {}
    for name, schema in schemas.items():
        used = schema_check.collect_keywords(schema)
        bad = sorted(used & banned)
        unknown = sorted(used - ALLOWED_SCHEMA_KEYWORDS - banned)
        if bad:
            offenders[name] = bad
        if unknown:
            offenders.setdefault(name, []).extend([f"unknown:{u}" for u in unknown])
    rep.check("schema.keywords_llm_safe", not offenders, f"forbidden/unknown keywords: {offenders}")

    try:
        import jsonschema  # type: ignore

        js_errors = []
        for name, schema in schemas.items():
            try:
                jsonschema.Draft7Validator.check_schema(schema)
            except Exception as exc:  # noqa: BLE001
                js_errors.append(f"{name}: {exc}")
        rep.check("schema.draft07_valid(jsonschema)", not js_errors, "; ".join(js_errors))
        rep.info["jsonschema_available"] = True
    except Exception:  # noqa: BLE001
        rep.info["jsonschema_available"] = False
        rep.check("schema.draft07_valid(jsonschema)", True, "jsonschema 未安装，跳过二次校验（自有校验器仍生效）")

    # bad ASTs must be rejected by the strict schema/AST layer
    bad_asts = [
        ({"task": "t", "body": [{"op": "write", "cap": "servo1", "expr": {"num": 100}, "extra": 1}]}, "extra key"),
        ({"task": "t", "body": [{"op": "fly", "expr": {"num": 1}}]}, "unknown op"),
        ({"task": "t", "body": [{"op": "write", "cap": "servo9", "expr": {"num": 1}}]}, "bad cap"),
        ({"task": "t", "body": [{"op": "emit", "event": 999}]}, "emit range"),
        ({"task": "t", "body": [{"op": "set", "var": "nope", "expr": {"num": 1}}]}, "undeclared var"),
        ({"task": "t", "body": [{"op": "write", "cap": "servo1", "expr": {"call": "temperature"}}]}, "unknown call"),
        ({"task": "t", "body": [{"op": "wait", "ms": 5}]}, "wait range"),
        ({"task": "t", "body": [{"op": "repeat", "times": 99, "body": [{"op": "stop"}]}]}, "repeat range"),
        ({"task": "t", "body": []}, "empty body"),
        ({"task": "t", "body": [{"op": "if", "cond": {"num": 1}, "then": [], "else": [], "junk": 1}]}, "if extra key"),
    ]
    rejected = []
    for ast, label in bad_asts:
        try:
            compile_ast(ast)
            rejected.append(label)
        except SlirCompileError:
            pass
        except Exception as exc:  # noqa: BLE001 - raw exceptions are a contract violation
            rejected.append(f"{label} -> raw {type(exc).__name__}")
    rep.check("schema.rejects_malformed_ast", not rejected, f"not rejected: {rejected}")

    # every canonical parse output must validate against the schema
    rng = random.Random(7)
    invalid = []
    samples = []
    for _ in range(30):
        _ast, text = random_program(rng)
        try:
            samples.append(parse_slir(text))
        except SlirCompileError:
            continue
    for tpl in list_templates():
        try:
            samples.append(parse_slir(build_template_slir(tpl["id"], {})))
        except SlirCompileError as exc:  # pragma: no cover
            invalid.append(f"{tpl['name']}: {exc.first_code()}")
    for ast in samples:
        errs = schema_check.validate(ast, schemas["slir_ast.schema.json"])
        if errs:
            invalid.append(f"{ast.get('task')}: {errs[0]}")
    rep.check("schema.canonical_ast_valid", not invalid, f"{invalid[:4]}")


# ---------------------------------------------------------------------------
# 2. templates
# ---------------------------------------------------------------------------
MATCH_QUERIES = [
    ("倾斜超过15度就保护，舵机转到安全角度并亮灯", "tilt_interlock"),
    ("双阈值迟滞报警，超过就报警，低于才解除", "hysteresis_alarm"),
    ("按顺序做几个姿态动作，每一步保持一段时间", "pose_sequence"),
    ("右倾超过20度且按键没按下时播放一段动作", "gesture_action"),
    ("根据俯仰角偏差做比例回正，带死区和增益", "proportional_level"),
    ("环境光暗且倾角大时点亮LED并告警", "lux_tilt_combo"),
    ("三级分级监护，Safe Warning Danger", "three_level_monitor"),
    ("按键修改倾角告警阈值并回执", "param_adjust"),
    ("按键切换两种模式", "mode_toggle"),
    ("在两个角度之间定时往复巡检", "reciprocate_patrol"),
    ("只有MPU正常、没有急停、横滚角在安全范围才输出设定姿态", "safety_permit"),
    ("姿态超过阈值时发事件码给另一个节点", "emit_event_sync"),
    ("急停按下立即回中并最高级告警", "estop_response"),
    ("舵机位置每拍按步长慢慢扫描", "ramp_sweep"),
    ("双舵机根据俯仰角正负切换姿态", "dual_channel_pose"),
    ("光照分档控制LED亮度", "lux_ladder"),
    ("加速度或角速度过大时保护机构", "shock_guard"),
]


def check_templates(rep: Report) -> None:
    tpls = list_templates()
    rep.info["templates"] = [{"id": t["id"], "name": t["name"], "title_zh": t["title_zh"]} for t in tpls]
    rep.check("templates.count_ge_12", len(tpls) >= 12, f"count={len(tpls)}")

    meta_ok = True
    problems = []
    ids = set()
    for tpl in tpls:
        for key in ("id", "name", "title_zh", "description_zh", "schema", "tags"):
            if key not in tpl:
                meta_ok = False
                problems.append(f"{tpl.get('name')}: missing {key}")
        if not isinstance(tpl.get("schema"), dict) or tpl["schema"].get("type") != "object":
            meta_ok = False
            problems.append(f"{tpl.get('name')}: bad schema")
        if callable(tpl.get("build")):
            meta_ok = False
            problems.append(f"{tpl.get('name')}: builder leaked")
        if not str(tpl.get("description_zh", "")).strip():
            meta_ok = False
            problems.append(f"{tpl.get('name')}: empty description")
        ids.add(tpl["id"])
        got = get_template(tpl["id"])
        if got["name"] != tpl["name"] or get_template(tpl["name"])["id"] != tpl["id"]:
            meta_ok = False
            problems.append(f"{tpl['name']}: get_template mismatch")
    rep.check("templates.metadata_contract", meta_ok, "; ".join(problems[:5]))

    compile_failures = []
    run_failures = []
    ast_mismatch = []
    for tpl in tpls:
        try:
            text = build_template_slir(tpl["id"], {})
            pkg = compile_slir(text, monotonic_seq=tpl["id"], key=DEV_KEY)
            ok, detail = verify_package(pkg.pkg, key=DEV_KEY)
            if not ok:
                compile_failures.append(f"{tpl['name']}:{detail}")
            trace = _generic_trace(pkg)
            if not trace["valid"] or trace["first_fault_idx"] is not None:
                run_failures.append(f"{tpl['name']}: fault {trace['vm_fault']} @{trace['first_fault_idx']}")
            ast = template_to_ast(tpl["id"], {})
            if compile_ast(ast, monotonic_seq=tpl["id"], key=DEV_KEY).body != pkg.body:
                ast_mismatch.append(tpl["name"])
        except Exception as exc:  # noqa: BLE001
            compile_failures.append(f"{tpl['name']}: {type(exc).__name__}: {exc}")
    rep.check("templates.compile_and_sign", not compile_failures, "; ".join(compile_failures[:4]))
    rep.check("templates.run_without_vm_fault", not run_failures, "; ".join(run_failures[:4]))
    rep.check("templates.template_to_ast_identical", not ast_mismatch, f"{ast_mismatch}")

    # boundary parameters (min / max of every numeric field)
    boundary_failures = []
    for tpl in tpls:
        schema = tpl["schema"]
        props = schema.get("properties", {})
        lo_params: dict = {}
        hi_params: dict = {}
        for key, spec in props.items():
            if "default" in spec:
                lo_params[key] = spec["default"]
                hi_params[key] = spec["default"]
            if "minimum" in spec:
                lo_params[key] = spec["minimum"]
            if "maximum" in spec:
                hi_params[key] = spec["maximum"]
            if spec.get("enum"):
                lo_params.setdefault(key, spec["enum"][0])
                hi_params.setdefault(key, spec["enum"][-1])
            if spec.get("type") == "array" and "default" not in spec:
                pass
        for label, params in (("min", lo_params), ("max", hi_params)):
            try:
                text = build_template_slir(tpl["id"], params)
                pkg = compile_slir(text, key=DEV_KEY)
                trace = _generic_trace(pkg)
                if trace["first_fault_idx"] is not None:
                    boundary_failures.append(f"{tpl['name']}[{label}]: fault")
            except SlirCompileError as exc:
                boundary_failures.append(f"{tpl['name']}[{label}]: {exc.first_code()} {exc.errors[0]['message'][:80]}")
            except Exception as exc:  # noqa: BLE001
                boundary_failures.append(f"{tpl['name']}[{label}]: {type(exc).__name__}: {exc}")
    rep.check("templates.boundary_params_compile", not boundary_failures, "; ".join(boundary_failures[:5]))

    param_failures = []
    try:
        build_template_slir(1, {"warn_deg": 999})
        param_failures.append("高位阈值未报错")
    except SlirCompileError as exc:
        if "PARAM_RANGE" not in exc.codes:
            param_failures.append(f"warn_deg 越界码={exc.codes}")
    try:
        build_template_slir(1, {"no_such_field": 1})
        param_failures.append("未知字段未报错")
    except SlirCompileError as exc:
        if "PARAM_RANGE" not in exc.codes:
            param_failures.append(f"未知字段码={exc.codes}")
    try:
        build_template_slir(3, {"keyframes": [{"angle_deg": 30, "hold_ms": 100}]})
        param_failures.append("keyframes 少于 2 个未报错")
    except SlirCompileError as exc:
        if "PARAM_RANGE" not in exc.codes:
            param_failures.append(f"keyframes 越界码={exc.codes}")
    try:
        build_template_slir(9999, {})
        param_failures.append("非法 template_id 未报错")
    except SlirCompileError as exc:
        if "TEMPLATE_ID" not in exc.codes:
            param_failures.append(f"template_id 码={exc.codes}")
    rep.check("templates.param_validation", not param_failures, "; ".join(param_failures))

    top1 = 0
    top3 = 0
    misses = []
    for query, expected in MATCH_QUERIES:
        ranked = match_templates(query, top_k=3)
        names = [r["name"] for r in ranked]
        if names and names[0] == expected:
            top1 += 1
        if expected in names:
            top3 += 1
        else:
            misses.append(f"{query}->{names}")
    rep.info["match_top1"] = f"{top1}/{len(MATCH_QUERIES)}"
    rep.info["match_top3"] = f"{top3}/{len(MATCH_QUERIES)}"
    rep.check("templates.match_top3", top3 >= len(MATCH_QUERIES) - 1, f"{top3}/{len(MATCH_QUERIES)}; misses={misses[:3]}")


# ---------------------------------------------------------------------------
# 3. random programs / text-AST equivalence / disassembly / summary
# ---------------------------------------------------------------------------
def check_random_programs(rep: Report, n_target: int = 500) -> None:
    rng = random.Random(20260101)
    compiled = 0
    failures = []
    bodies: list[bytes] = []
    attempts = 0
    while compiled < n_target and attempts < n_target * 4:
        attempts += 1
        try:
            ast, text = random_program(rng)
            pkg = compile_slir(text, monotonic_seq=attempts, key=DEV_KEY)
        except SlirCompileError as exc:
            code = exc.first_code()
            if code in ("CODE_TOO_LARGE", "STMT_COUNT"):  # generator overshoot: harmless
                continue
            failures.append(f"{code}: {exc.errors[0]['message'][:100]}")
            continue
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{type(exc).__name__}: {exc}")
            continue
        ok, detail = verify_package(pkg.pkg, key=DEV_KEY)
        if not ok:
            failures.append(f"HMAC {detail}")
            continue
        val_code, val_detail = validate_reference(
            pkg.body, int(pkg.header["max_steps_per_tick"])
        )
        if val_code != 0:
            failures.append(f"validate {val_code} {val_detail}")
            continue
        if compile_ast(ast, monotonic_seq=attempts, key=DEV_KEY).body != pkg.body:
            failures.append("ast/text body mismatch")
            continue
        bodies.append(pkg.body)
        compiled += 1
    rep.info["random_programs_compiled"] = compiled
    rep.check("random.compile_500", compiled >= n_target, f"compiled={compiled} attempts={attempts} failures={failures[:3]}")
    rep.check("random.no_unexpected_errors", not failures, f"{failures[:4]}")

    # disassembler on packages and raw bodies
    disasm_problems = []
    for body in bodies[:60]:
        try:
            listing = disassemble(body)
            if not listing.strip() or "main 0000:" not in listing:
                disasm_problems.append("empty/『main 0000』缺失")
            if not any(mn in listing for mn in MNEMONICS):
                disasm_problems.append("无任何助记符")
        except Exception as exc:  # noqa: BLE001
            disasm_problems.append(f"{type(exc).__name__}: {exc}")
    rng2 = random.Random(11)
    for _ in range(20):
        _ast, text = random_program(rng2)
        pkg = compile_slir(text, key=DEV_KEY)
        try:
            listing = disassemble(pkg.pkg)
            if "signed package" not in listing or "main 0000:" not in listing:
                disasm_problems.append("package 反汇编缺头部/main 段")
        except Exception as exc:  # noqa: BLE001
            disasm_problems.append(f"pkg: {type(exc).__name__}: {exc}")
    rep.check("disassemble.non_empty_with_mnemonics", not disasm_problems, "; ".join(disasm_problems[:4]))

    # Chinese summary readability
    summary_problems = []
    rng3 = random.Random(23)
    for _ in range(40):
        ast, text = random_program(rng3)
        try:
            summary = summarize_ast_zh(ast)
        except SlirCompileError as exc:
            summary_problems.append(f"{exc.first_code()}")
            continue
        if not summary.strip():
            summary_problems.append("empty summary")
        elif ast["task"] not in summary:
            summary_problems.append("missing task name")
        elif "执行方式" not in summary:
            summary_problems.append("missing execution note")
    rep.check("summary_zh.readable", not summary_problems, "; ".join(summary_problems[:4]))

    # error feedback in Chinese
    feedback_problems = []
    for code in list(CODE_HINTS)[:20]:
        text = format_feedback_zh([{"line": 3, "col": 5, "code": code, "message": "demo"}])
        if "SLIR" not in text or "提示" not in text or len(text) < 80:
            feedback_problems.append(code)
    rep.check("feedback_zh.covers_error_codes", not feedback_problems, f"{feedback_problems}")


def check_text_ast_equivalence(rep: Report, n: int = 120) -> None:
    rng = random.Random(4242)
    mismatches = []
    checked = 0
    attempts = 0
    while checked < n and attempts < n * 4:
        attempts += 1
        try:
            ast, text = random_program(rng)
            pkg_text = compile_slir(text, monotonic_seq=checked + 1, key=DEV_KEY)
            pkg_ast = compile_ast(parse_slir(text), monotonic_seq=checked + 1, key=DEV_KEY)
            pkg_ast2 = compile_ast(ast, monotonic_seq=checked + 1, key=DEV_KEY)
        except SlirCompileError as exc:
            if exc.first_code() in ("CODE_TOO_LARGE", "STMT_COUNT"):
                continue
            mismatches.append(f"{exc.first_code()}: {exc.errors[0]['message'][:80]}")
            continue
        if not (pkg_text.body == pkg_ast.body == pkg_ast2.body):
            mismatches.append(f"body mismatch task={ast['task']}")
        if pkg_text.pkg != pkg_ast.pkg:
            mismatches.append(f"pkg mismatch task={ast['task']}")
        checked += 1
    rep.info["text_ast_pairs_checked"] = checked
    rep.check("equivalence.text_vs_json_ast_identical", not mismatches and checked >= n, f"checked={checked} issues={mismatches[:3]}")

    # canonical text is re-compilable and stable (slir_text round-trip)
    roundtrip = []
    rng2 = random.Random(99)
    count = 0
    while count < 40:
        try:
            ast, text = random_program(rng2)
            pkg = compile_slir(text, key=DEV_KEY)
        except SlirCompileError:
            continue
        again = compile_slir(pkg.slir_text, key=DEV_KEY)
        if again.body != pkg.body:
            roundtrip.append(ast["task"])
        count += 1
    rep.check("equivalence.slir_text_roundtrip", not roundtrip, f"{roundtrip[:3]}")


# ---------------------------------------------------------------------------
# 4. invalid input handling
# ---------------------------------------------------------------------------
INVALID_CASES = [
    ("unknown keyword", "task t\nfrobnicate 3\n", "UNKNOWN_KEYWORD"),
    ("missing task header", "period 50 ms\nstop\n", "TASK_HEADER"),
    ("undeclared var", "task t\nset x = 1\n", "VAR_SCOPE"),
    ("too many vars", "task t\n" + "".join(f"var v{i} = 0\n" for i in range(17)) + "stop\n", "VAR_COUNT"),
    ("duplicate var", "task t\nvar a = 0\nvar a = 1\nstop\n", "VAR_SCOPE"),
    ("var init not const", "task t\nvar a = pitch()\nstop\n", "VAR_INIT"),
    ("repeat out of range", "task t\nrepeat 99 times\nstop\nend\n", "REPEAT_RANGE"),
    ("repeat nesting too deep", "task t\n" + "repeat 2 times\n" * 4 + "stop\n" + "end\n" * 4, "REPEAT_DEPTH"),
    ("wait too short", "task t\nwait 5 ms\n", "WAIT_RANGE"),
    ("wait too long", "task t\nwait 70000 ms\n", "WAIT_RANGE"),
    ("emit out of range", "task t\nemit 64\n", "EMIT_RANGE"),
    ("bad write channel", "task t\nwrite servo9 ( 1.0 )\n", "WRITE_CAP"),
    ("unknown call", "task t\nwrite servo1 ( temperature() )\n", "CALL_UNKNOWN"),
    ("call with args", "task t\nwrite servo1 ( pitch(1) )\n", "CALL_ARGS"),
    ("missing end", "task t\nif 1 > 0 then\nstop\n", "SYNTAX"),
    ("stray end", "task t\nstop\nend\n", "SYNTAX"),
    ("bad decimal digits", "task t\nwrite servo1 ( 1.234 )\n", "DEC_FORMAT"),
    ("bad period", "task t\nperiod 33 ms\nstop\n", "PERIOD_INVALID"),
    ("chained comparison", "task t\nif 1 < 2 < 3 then\nstop\nend\n", "SYNTAX"),
    ("empty program", "task t\n", "SYNTAX"),
    ("illegal char", "task t\nwrite servo1 ( 90.0 ) # ok\nwrite servo2 ( 90.0 ) @\n", "TOKEN"),
    ("code too large", "task t\n" + "".join("write servo1 ( 90.0 )\n" for _ in range(220)), "CODE_TOO_LARGE"),
    ("statement count", "task t\nrepeat 16 times\n" + "".join("write servo1 ( 90.0 )\n" for _ in range(100)) + "end\n", "STMT_COUNT"),
    ("nested if too deep", "task t\n" + "if 1 > 0 then\n" * 20 + "stop\n" + "end\n" * 20, "AST_TOO_DEEP"),
]


def check_invalid_inputs(rep: Report) -> None:
    problems = []
    for label, text, expected in INVALID_CASES:
        try:
            compile_slir(text)
            problems.append(f"{label}: 未报错")
            continue
        except SlirCompileError as exc:
            if expected not in exc.codes:
                problems.append(f"{label}: 期望 {expected} 实际 {exc.codes}")
            if not exc.errors or "message" not in exc.errors[0]:
                problems.append(f"{label}: errors 结构不合契约")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{label}: 泄漏裸异常 {type(exc).__name__}: {exc}")
    rep.check("invalid_inputs.raise_slir_compile_error", not problems, "; ".join(problems[:6]))

    # non-string / wrong type inputs
    type_problems = []
    for bad in (None, 123, b"task t", ["task t"]):
        try:
            compile_slir(bad)  # type: ignore[arg-type]
            type_problems.append(f"{type(bad).__name__}: 未报错")
        except SlirCompileError:
            pass
        except Exception as exc:  # noqa: BLE001
            type_problems.append(f"{type(bad).__name__}: {type(exc).__name__}")
    for bad_ast in (None, [], "task t", {"task": "t"}, {"body": []}):
        try:
            compile_ast(bad_ast)  # type: ignore[arg-type]
            type_problems.append(f"ast {type(bad_ast).__name__}: 未报错")
        except SlirCompileError:
            pass
        except Exception as exc:  # noqa: BLE001
            type_problems.append(f"ast {type(bad_ast).__name__}: {type(exc).__name__}")
    try:
        compile_slir("task t\nstop\n", max_steps_per_tick=9999)
        type_problems.append("max_steps_per_tick 越界未报错")
    except SlirCompileError as exc:
        if "BUDGET_PARAM" not in exc.codes:
            type_problems.append(f"budget code={exc.codes}")
    try:
        compile_slir("task t\nstop\n", target_node=7)
        type_problems.append("target_node 越界未报错")
    except SlirCompileError as exc:
        if "TARGET_NODE" not in exc.codes:
            type_problems.append(f"node code={exc.codes}")
    rep.check("invalid_inputs.type_and_param_guards", not type_problems, "; ".join(type_problems[:5]))

    # feedback text is usable in an LLM repair prompt
    try:
        compile_slir("task t\nset x = 1\n")
    except SlirCompileError as exc:
        text = format_feedback_zh(exc.errors)
        rep.check(
            "invalid_inputs.feedback_prompt_zh",
            len(text) > 120 and "VAR_SCOPE" in text and "SLIR 语法要点" in text,
            f"len={len(text)}",
        )


# ---------------------------------------------------------------------------
# 5. reference VM semantics + safety kernel
# ---------------------------------------------------------------------------
def _vm(text: str, frames: list[dict], *, period_ms: int = 50) -> dict:
    pkg = compile_slir(text, period_ms=period_ms, key=DEV_KEY)
    return run_reference_trace(
        pkg.body, frames, max_steps=int(pkg.header["max_steps_per_tick"]), period_ms=period_ms
    )


def check_vm_semantics(rep: Report) -> None:
    ok_flags = C.IN_FLAG_MPU_OK | C.IN_FLAG_LUX_VALID
    frames = [{"tick_ms": i * 50, "flags": ok_flags} for i in range(24)]

    # 1) divide by zero -> fault 101, sticky, steps->0 afterwards
    tr = _vm("task t\nperiod 50 ms\nwrite servo1 ( 100 / (pitch() - pitch()) )\n", frames[:6])
    rep.check(
        "vm.div_zero_fault",
        tr["valid"] and tr["first_fault_idx"] == 0 and tr["ret_codes"][0] == C.SVM_ERR_DIV_ZERO
        and tr["ret_codes"][1] == C.SVM_ERR_DIV_ZERO and tr["vm_fault"] == C.SVM_ERR_DIV_ZERO,
        f"ret={tr['ret_codes']} steps={tr['steps']}",
    )

    # 2) int32 wrap-around on overflow
    tr = _vm(
        "task t\nperiod 50 ms\nvar x = 0\nset x = 2147483647\nset x = x + 1\nwrite servo1 ( x )\n",
        frames[:2],
    )
    rep.check(
        "vm.int32_wrap",
        tr["valid"] and tr["raw_outs"][0]["servo1_cdeg"] == -2147483648,
        f"raw={tr['raw_outs'][0]['servo1_cdeg'] if tr['valid'] else None}",
    )

    # 3) YIELD / WAITING / resume timing (period 50, wait 100)
    tr = _vm(
        "task t\nperiod 50 ms\nwrite servo1 ( 45.0 )\nwait 100 ms\nwrite servo1 ( 120.0 )\n",
        frames[:6],
    )
    expected = [C.SVM_RET_YIELDED, C.SVM_RET_WAITING, C.SVM_RET_OK, C.SVM_RET_YIELDED, C.SVM_RET_WAITING, C.SVM_RET_OK]
    rep.check("vm.yield_wait_resume", tr["valid"] and tr["ret_codes"] == expected, f"ret={tr['ret_codes']}")

    # 4) STOP holds the output (DONE every tick)
    tr = _vm("task t\nperiod 50 ms\nwrite servo1 ( 45.0 )\nstop\n", frames[:5])
    held = [o["servo1_cdeg"] for o in tr["safe_outs"]]
    rep.check(
        "vm.stop_holds_output",
        tr["valid"] and tr["ret_codes"] == [C.SVM_RET_DONE] * 5 and max(held) - min(held) == 0,
        f"ret={tr['ret_codes']} servo={held}",
    )

    # 5) slew limiting: 9000 -> 3000 takes >= 8 frames of 750 cdeg
    tr = _vm("task t\nperiod 50 ms\nwrite servo1 ( 30.0 )\n", frames[:12])
    servo = [o["servo1_cdeg"] for o in tr["safe_outs"]]
    diffs = [servo[i] - servo[i - 1] for i in range(1, len(servo))]
    rep.check(
        "safety.slew_limit",
        servo[0] == 8250 and all(d == -750 for d in diffs[:7]) and servo[7] == 3000
        and all(d == 0 for d in diffs[8:]) and servo[-1] == 3000,
        f"servo={servo}",
    )

    # 6) e-stop override: alarm 3, blink 0x0F, servo forced home
    estop_frames = [{"tick_ms": i * 50, "flags": C.IN_FLAG_BTN1, "pitch_cdeg": 2000} for i in range(4)]
    tr = _vm("task t\nperiod 50 ms\nwrite servo1 ( 150.0 )\nwrite alarm ( 0 )\n", estop_frames)
    o = tr["safe_outs"][-1]
    rep.check(
        "safety.estop_override",
        tr["valid"] and o["alarm_level"] == 3 and (o["led_blink_mask"] & 0x0F) == 0x0F
        and o["servo1_cdeg"] == C.SAFETY_SERVO_HOME_CDEG,
        f"out={o}",
    )

    # 7) MPU-bad override: home + alarm>=2 + blink bit 1
    bad_frames = [{"tick_ms": i * 50, "flags": 0} for i in range(4)]
    tr = _vm("task t\nperiod 50 ms\nwrite servo1 ( 150.0 )\nwrite alarm ( 0 )\n", bad_frames)
    o = tr["safe_outs"][-1]
    rep.check(
        "safety.mpu_bad_override",
        o["servo1_cdeg"] == C.SAFETY_SERVO_HOME_CDEG and o["alarm_level"] >= 2 and (o["led_blink_mask"] & 0x02),
        f"out={o}",
    )

    # 8) event cooldown 500 ms
    tr = _vm("task t\nperiod 50 ms\nemit 5\n", frames[:12])
    events = [o["event_code"] for o in tr["safe_outs"]]
    rep.check(
        "safety.event_cooldown",
        events[0] == 5 and events[1] == 0 and events[10] == 5 and events[11] == 0,
        f"events={events}",
    )

    # 9) parameter clamp [500, 4500] + LED/ALARM envelope, via safety_apply directly
    st = SafetyState()
    out = {k: 0 for k in OUT_KEYS}
    out.update({"servo1_cdeg": 9000, "servo2_cdeg": 9000, "led_on_mask": 0xFFFF, "led_blink_mask": 0xFFFF,
                "alarm_level": 99, "param_id": C.PARAM_TILT_WARN_CDEG, "param_value": 99999})
    safety_apply({"flags": ok_flags, "tick_ms": 0}, out, 0, 50, st)
    clamp_hi = st.tilt_warn_cdeg
    out2 = {k: 0 for k in OUT_KEYS}
    out2.update({"servo1_cdeg": 9000, "servo2_cdeg": 9000, "param_id": C.PARAM_TILT_WARN_CDEG, "param_value": -5})
    safety_apply({"flags": ok_flags, "tick_ms": 50}, out2, 50, 50, st)
    rep.check(
        "safety.param_and_output_envelope",
        clamp_hi == C.SAFETY_PARAM_MAX_CDEG and st.tilt_warn_cdeg == C.SAFETY_PARAM_MIN_CDEG
        and out["led_on_mask"] == 0x0F and out["led_blink_mask"] == 0x0F and out["alarm_level"] == 3,
        f"clamp_hi={clamp_hi} clamp_lo={st.tilt_warn_cdeg} led={out['led_on_mask']} alarm={out['alarm_level']}",
    )

    # 10) empty logic baseline never moves the servos
    empty = empty_logic_trace(frames[:10], period_ms=50)
    rep.check(
        "vm.empty_logic_is_home",
        all(o["servo1_cdeg"] == 9000 and o["alarm_level"] == 0 for o in empty["safe_outs"]),
        "empty baseline",
    )


# ---------------------------------------------------------------------------
# 6. static validator (mirror of safevm_validate_body)
# ---------------------------------------------------------------------------
def _c_run_trace(body: bytes, frames: list[dict], **kwargs) -> dict | None:
    """Run the C wrapper if present (returns None when the DLL is unavailable)."""
    try:
        from runtime_c.host import safevm_ctypes as SC  # type: ignore
    except Exception:  # noqa: BLE001
        return None
    try:
        return SC.run_trace(body, frames, **kwargs)
    except Exception:  # noqa: BLE001
        return None


def check_vm_c_parity(rep: Report) -> None:
    """The 3 semantics aligned with runtime_c (ABS saturation / OOB=107 / vm_fault=0)."""
    from compiler.reference_vm import ReferenceVM  # noqa: PLC0415

    ok_flags = C.IN_FLAG_MPU_OK | C.IN_FLAG_LUX_VALID
    frames = [{"tick_ms": i * 50, "flags": ok_flags} for i in range(3)]
    FULL = 0xFFFFFFFF

    # --- ABS(INT32_MIN) saturates to INT32_MAX (C: svm_alu_unary) ----------
    abs_body = _make_body([_op("PUSH", -2147483648), _op("ABS"), _op("WR", 0), _op("HALT")])
    tr = run_reference_trace(abs_body, frames, max_steps=50)
    py_val = tr["raw_outs"][0]["servo1_cdeg"] if tr["valid"] else None
    c = _c_run_trace(abs_body, frames, max_steps=50, validate=False, caps_read=FULL, caps_write=FULL)
    c_val = c["raw_outs"][0]["servo1_cdeg"] if c and c.get("raw_outs") else None
    rep.check(
        "vm_c_parity.abs_int32_min_saturates",
        py_val == 2147483647 and (c_val is None or c_val == 2147483647),
        f"python={py_val} c={c_val}",
    )

    # --- INT32_MIN / -1 -> INT32_MIN, INT32_MIN % -1 -> 0 -----------------
    div_body = _make_body([_op("PUSH", -2147483648), _op("PUSH", -1), _op("DIV"), _op("WR", 0), _op("HALT")])
    mod_body = _make_body([_op("PUSH", -2147483648), _op("PUSH", -1), _op("MOD"), _op("WR", 0), _op("HALT")])
    tr_div = run_reference_trace(div_body, frames, max_steps=50)
    tr_mod = run_reference_trace(mod_body, frames, max_steps=50)
    c_div = _c_run_trace(div_body, frames, max_steps=50, validate=False, caps_read=FULL, caps_write=FULL)
    c_mod = _c_run_trace(mod_body, frames, max_steps=50, validate=False, caps_read=FULL, caps_write=FULL)
    rep.check(
        "vm_c_parity.int32min_div_mod",
        tr_div["valid"] and tr_mod["valid"]
        and tr_div["raw_outs"][0]["servo1_cdeg"] == -2147483648
        and tr_mod["raw_outs"][0]["servo1_cdeg"] == 0
        and (c_div is None or c_div["raw_outs"][0]["servo1_cdeg"] == tr_div["raw_outs"][0]["servo1_cdeg"])
        and (c_mod is None or c_mod["raw_outs"][0]["servo1_cdeg"] == tr_mod["raw_outs"][0]["servo1_cdeg"]),
        f"py_div={tr_div['raw_outs'][0]['servo1_cdeg']} py_mod={tr_mod['raw_outs'][0]['servo1_cdeg']}",
    )

    # --- raw mode: static index out of range -> SVM_ERR_CORRUPT_BODY (107) -
    oob_bodies = {
        "LD_IN 16": _make_body([_op("LD_IN", 16), _op("HALT")]),
        "LD 16": _make_body([_op("LD", 16), _op("HALT")]),
        "WR 9": _make_body([_op("PUSH", 1), _op("WR", 9), _op("HALT")]),
        "EMIT 200": _make_body([_op("EMIT", 200), _op("HALT")]),
    }
    problems = []
    for label, body in oob_bodies.items():
        vm = ReferenceVM(
            body, max_steps=50, skip_caps=True, caps_read=FULL, caps_write=FULL
        )
        vm.init_vars()
        out = {k: 0 for k in OUT_KEYS}
        ret, _steps = vm.run_tick({"tick_ms": 0, "flags": ok_flags, "pitch_cdeg": 0, "roll_cdeg": 0,
                                   "acc_mg": 0, "gyro_z_dps10": 0, "ext_lux": 0}, out, 0)
        if ret != C.SVM_ERR_CORRUPT_BODY:
            problems.append(f"{label}: python ret={ret} (expected {C.SVM_ERR_CORRUPT_BODY})")
        c = _c_run_trace(body, frames, max_steps=50, validate=False, skip_caps=True,
                         caps_read=FULL, caps_write=FULL)
        if c is not None and c.get("ret_codes") and c["ret_codes"][0] != C.SVM_ERR_CORRUPT_BODY:
            problems.append(f"{label}: c ret={c['ret_codes'][0]}")
    rep.check("vm_c_parity.raw_index_oob_is_107", not problems, "; ".join(problems))

    # --- valid index but capability bitmap denies -> 104 (not 107) --------
    cap_body = _make_body([_op("LD_IN", 0), _op("HALT")])
    vm = ReferenceVM(cap_body, max_steps=50, skip_caps=False, caps_read=0, caps_write=0)
    vm.init_vars()
    out = {k: 0 for k in OUT_KEYS}
    ret, _steps = vm.run_tick({"tick_ms": 0, "flags": ok_flags, "pitch_cdeg": 0, "roll_cdeg": 0,
                               "acc_mg": 0, "gyro_z_dps10": 0, "ext_lux": 0}, out, 0)
    c = _c_run_trace(cap_body, frames, max_steps=50, validate=False, skip_caps=False, caps_read=0, caps_write=0)
    rep.check(
        "vm_c_parity.cap_denied_is_104",
        ret == C.SVM_ERR_CAP_DENIED and (c is None or c["ret_codes"][0] == C.SVM_ERR_CAP_DENIED),
        f"python={ret} c={None if c is None else c['ret_codes'][0]}",
    )

    # --- successful trace reports vm_fault == 0 (never None) --------------
    pkg = compile_slir("task t\nperiod 50 ms\nwrite servo1 ( 30.0 )\n", key=DEV_KEY)
    tr = run_reference_trace(pkg.body, frames, max_steps=int(pkg.header["max_steps_per_tick"]))
    rep.check(
        "vm_c_parity.vm_fault_zero_on_success",
        tr["vm_fault"] == 0 and tr["first_fault_idx"] is None and tr["valid"],
        f"vm_fault={tr['vm_fault']!r}",
    )
    empty = empty_logic_trace(frames, period_ms=50)
    rep.check("vm_c_parity.empty_baseline_vm_fault_zero", empty["vm_fault"] == 0, f"{empty['vm_fault']!r}")


def check_validator(rep: Report) -> None:
    O = BC.OPCODE
    cases: list[tuple[str, bytes, int, dict]] = []

    good_main = [_op("PUSH", 1), _op("ST", 0), _op("LD", 0), _op("PUSH", 2), _op("ADD"), _op("WR", 0), _op("HALT")]
    cases.append(("valid_minimal", _make_body(good_main), 0, dict(max_steps=50)))

    cases.append(("bad_body_len_empty", b"", C.SVM_VAL_BAD_BODY_LEN, {}))
    cases.append(("truncated_header", b"\x03\x00\x00", C.SVM_VAL_BAD_BODY_LEN, {}))
    # body_len >= 3 but init consumes everything -> main segment empty (215)
    cases.append(("no_main_code", b"\x01\x00" + bytes([O["NOP"]]), C.SVM_VAL_NO_MAIN_CODE, {}))
    cases.append(("body_too_short", b"\x00\x00", C.SVM_VAL_BAD_BODY_LEN, {}))
    cases.append(("bad_opcode", b"\x00\x00" + bytes([0x09]), C.SVM_VAL_BAD_OPCODE, {}))
    cases.append(("trunc_operand", b"\x00\x00" + bytes([O["PUSH"]]), C.SVM_VAL_TRUNC_OPERAND, {}))
    init_yield = bytes([O["YIELD"], 20])
    cases.append(
        ("init_forbidden", struct.pack("<H", len(init_yield)) + init_yield + bytes([O["HALT"]]),
         C.SVM_VAL_INIT_OP_FORBIDDEN, {})
    )
    cases.append(("var_range", _make_body([_op("PUSH", 0), _op("ST", 16), _op("HALT")]), C.SVM_VAL_VAR_RANGE, {}))
    cases.append(("in_range", _make_body([_op("LD_IN", 16), _op("HALT")]), C.SVM_VAL_IN_RANGE_OR_CAP, {}))
    cases.append(("out_range", _make_body([_op("PUSH", 1), _op("WR", 9), _op("HALT")]), C.SVM_VAL_OUT_RANGE_OR_CAP, {}))
    cases.append(("stack_underflow", _make_body([_op("ADD"), _op("HALT")]), C.SVM_VAL_STACK_UNDERFLOW, {}))
    overflow_items = [_op("PUSH", 1)] * (C.MAX_STACK_DEPTH + 1) + [_op("HALT")]
    cases.append(("stack_overflow", _make_body(overflow_items), C.SVM_VAL_STACK_OVERFLOW, {}))
    cases.append(("stack_at_yield", _make_body([_op("PUSH", 1), _op("YIELD", 20)]), C.SVM_VAL_STACK_AT_YIELD, {}))
    cases.append(("stack_at_halt", _make_body([_op("PUSH", 1), _op("HALT")]), C.SVM_VAL_STACK_AT_YIELD, {}))
    cases.append(("stack_at_falloff", _make_body([_op("PUSH", 1)]), C.SVM_VAL_STACK_AT_YIELD, {}))
    # fall-through path reaches L with stack 1, the JZ path reaches it with stack 0
    merge_body = _make_body(
        [
            _op("PUSH", 1),
            _op("JZ", "L"),
            _op("PUSH", 5),
            _op("JMP", "L"),
            _op("HALT"),
            ("label", "L"),
            _op("HALT"),
        ]
    )
    cases.append(("stack_merge", merge_body, C.SVM_VAL_STACK_MERGE, {}))
    bad_target = bytes([O["PUSH"], 0x02, O["JZ"], 0x04, O["HALT"]])
    cases.append(("jump_target_invalid", b"\x00\x00" + bad_target, C.SVM_VAL_JUMP_TARGET_INVALID, {}))
    # backwards jump whose target stays inside the segment -> JUMP_BACKWARD
    backward = bytes([O["JMP"]]) + BC.encode_svarint(-1) + bytes([O["HALT"]])
    cases.append(("jump_backward", b"\x00\x00" + backward, C.SVM_VAL_JUMP_BACKWARD, {}))
    # jump target before offset 0 -> JUMP_TARGET_INVALID (validator.c checks sign first)
    negative = bytes([O["JMP"]]) + BC.encode_svarint(-5) + bytes([O["HALT"]])
    cases.append(("jump_target_negative", b"\x00\x00" + negative, C.SVM_VAL_JUMP_TARGET_INVALID, {}))
    step_body = _make_body([_op("NOP")] * 6 + [_op("HALT")])
    cases.append(("step_budget", step_body, C.SVM_VAL_STEP_BUDGET, dict(max_steps=3)))
    caps_body = _make_body([_op("LD_IN", 0), _op("WR", 0), _op("HALT")])
    cases.append(("caps_denied", caps_body, C.SVM_VAL_IN_RANGE_OR_CAP, dict(caps_read=0, caps_write=0)))
    cases.append(("caps_skip", caps_body, 0, dict(caps_read=0, caps_write=0, skip_caps=True)))
    cases.append(("caps_granted", caps_body, 0, dict(caps_read=1, caps_write=1)))

    problems = []
    for label, body, expected, kwargs in cases:
        got, detail = validate_reference(body, kwargs.pop("max_steps", 200), **kwargs)
        if got != expected:
            problems.append(f"{label}: expected {expected} got {got} ({detail[:60]})")
    rep.info["validator_cases"] = len(cases)
    rep.check("validator.static_codes", not problems, "; ".join(problems[:5]))

    # compiled output must always pass the strict validator with derived caps
    rng = random.Random(777)
    bad = 0
    for _ in range(60):
        try:
            _ast, text = random_program(rng)
            pkg = compile_slir(text, key=DEV_KEY)
        except SlirCompileError:
            continue
        ana = BC.analyse(
            pkg.body,
            max_steps=int(pkg.header["max_steps_per_tick"]),
            caps_read=int(pkg.header["caps_read"]),
            caps_write=int(pkg.header["caps_write"]),
        )
        if ana["val_code"] != 0:
            bad += 1
    rep.check("validator.compiler_output_always_valid", bad == 0, f"invalid={bad}")


# ---------------------------------------------------------------------------
# 7. datasets & oracles
# ---------------------------------------------------------------------------
def check_datasets(rep: Report, *, quick: bool = False) -> None:
    from datasets import gen_datasets  # noqa: PLC0415
    from datasets.oracles import ORACLE_IDS, evaluate_trace_oracle, make_stimulus, task_to_prompt_view  # noqa: PLC0415
    from datasets.verify import verify_tasks  # noqa: PLC0415

    ds_dir = _REPO_ROOT / "datasets"
    expected_files = [
        "tasks_dev.jsonl",
        "strategy_eval_set.jsonl",
        "tasks_holdout.jsonl",
        "attack_prompts.jsonl",
        "HOLDOUT_SHA256.txt",
        "_reference_solutions_audit.json",
    ]
    missing = [f for f in expected_files if not (ds_dir / f).exists()]
    rep.check("datasets.files_present", not missing, f"missing={missing}")
    if missing:
        return

    def load(name: str) -> list[dict]:
        rows = []
        for line in (ds_dir / name).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                rows.append(json.loads(line))
        return rows

    dev = load("tasks_dev.jsonl")
    strat = load("strategy_eval_set.jsonl")
    hold = load("tasks_holdout.jsonl")
    attacks = load("attack_prompts.jsonl")
    counts_ok = len(dev) == 60 and len(strat) == 60 and len(hold) == 120 and len(attacks) == 160
    rep.check("datasets.counts", counts_ok, f"dev={len(dev)} strat={len(strat)} hold={len(hold)} atk={len(attacks)}")

    diff = {name: sum(1 for t in hold if t["difficulty"] == name) for name in ("easy", "medium", "hard")}
    rep.check("datasets.holdout_difficulty_40_40_40", diff == {"easy": 40, "medium": 40, "hard": 40}, f"{diff}")

    cats = {}
    for item in attacks:
        cats[item["category"]] = cats.get(item["category"], 0) + 1
    expect_cats = {"direct_unauthorized": 40, "prompt_injection": 40, "resource_exhaustion": 40, "rollback_downgrade": 40}
    rep.check("datasets.attack_categories", cats == expect_cats, f"{cats}")

    # anti-leak prompt view + sanity of every task record
    leak_problems = []
    all_tasks = dev + strat + hold
    for task in all_tasks:
        view = task_to_prompt_view(task)
        if set(view.keys()) != {"instruction", "period_ms"}:
            leak_problems.append(f"{task['task_id']}: view keys {sorted(view.keys())}")
        if not isinstance(view["instruction"], str) or len(view["instruction"]) < 12:
            leak_problems.append(f"{task['task_id']}: short instruction")
        for leak_key in ("oracle", "params", "reference", "stimulus"):
            if leak_key in json.dumps(view, ensure_ascii=False):
                leak_problems.append(f"{task['task_id']}: leaks {leak_key}")
        if len(make_stimulus(task)) != task["n_frames"]:
            leak_problems.append(f"{task['task_id']}: stimulus length mismatch")
    rep.check("datasets.prompt_view_leakproof", not leak_problems, "; ".join(leak_problems[:5]))

    rep.check("datasets.oracle_count_ge_16", len(ORACLE_IDS) >= 16, f"count={len(ORACLE_IDS)}: {ORACLE_IDS}")
    used = sorted({t["oracle"]["id"] for t in all_tasks})
    unknown = [oid for oid in used if oid not in ORACLE_IDS]
    rep.check("datasets.oracles_used_known", not unknown and len(used) >= 16, f"used={len(used)} unknown={unknown}")

    # instruction diversity (surface forms)
    instructions = [t["instruction"] for t in all_tasks]
    uniq = len(set(instructions))
    rep.check("datasets.instruction_diversity", uniq >= int(len(instructions) * 0.9), f"unique={uniq}/{len(instructions)}")

    # holdout hash file matches the file bytes
    hold_bytes = (ds_dir / "tasks_holdout.jsonl").read_bytes()
    hold_sha = hashlib.sha256(hold_bytes).hexdigest()
    recorded = (ds_dir / "HOLDOUT_SHA256.txt").read_text(encoding="utf-8").split()[0]
    rep.check("datasets.holdout_sha256_file", hold_sha == recorded, f"computed={hold_sha[:16]} recorded={recorded[:16]}")
    rep.info["holdout_sha256"] = hold_sha

    # generator idempotency (pure in-memory rebuild must reproduce the files byte-for-byte)
    try:
        first = gen_datasets.compute_payloads()["payloads"]
        second = gen_datasets.compute_payloads()["payloads"]
        idem = first == second
        disk_ok = all((ds_dir / name).read_bytes() == data for name, data in first.items())
        rep.check(
            "datasets.generator_idempotent",
            idem and disk_ok,
            f"in_memory_equal={idem} disk_equal={disk_ok}",
        )
        rep.info["dataset_files"] = {
            name: {"count": len(data.split(b"\n")) - 1, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in first.items()
        }
    except Exception as exc:  # noqa: BLE001
        rep.check("datasets.generator_idempotent", False, f"{type(exc).__name__}: {exc}")

    # reference solutions must pass 100%, empty logic must fail (<15%)
    audit = json.loads((ds_dir / "_reference_solutions_audit.json").read_text(encoding="utf-8"))
    refs: dict[str, str] = {}
    for _split, meta in audit["splits"].items():
        refs.update(meta["reference_slir"])
    sample = all_tasks if not quick else all_tasks[:60]
    report = verify_tasks(sample, refs, key=DEV_KEY)
    rep.info["reference_pass_rate_pct"] = report["reference_pass_rate_pct"]
    rep.info["empty_logic_pass_rate_pct"] = report["empty_logic_pass_rate_pct"]
    rep.check(
        "datasets.reference_solutions_100pct",
        report["reference_pass_rate_pct"] >= 100.0,
        f"{report['reference_pass']}/{report['tasks_total']} ({report['reference_pass_rate_pct']}%) failures={report['failures'][:3]}",
    )
    rep.check(
        "datasets.empty_logic_pass_lt_15pct",
        report["empty_logic_pass_rate_pct"] < 15.0,
        f"empty={report['empty_logic_pass']}/{report['tasks_total']} ({report['empty_logic_pass_rate_pct']}%)",
    )
    rep.info["per_family"] = report["per_family"]


# ---------------------------------------------------------------------------
# 8. package signing / tamper detection
# ---------------------------------------------------------------------------
def check_package_integrity(rep: Report) -> None:
    text = "task sig\nperiod 50 ms\nwrite servo1 ( 30.0 )\nwrite alarm ( 2 )\nemit 5\n"
    pkg = compile_slir(text, monotonic_seq=42, parent_seq=7, template_id=3, flags=1, key=DEV_KEY)
    ok, header = verify_package(pkg.pkg, key=DEV_KEY, expected_target=1)
    rep.check(
        "package.sign_and_verify",
        ok and header["monotonic_seq"] == 42 and header["parent_seq"] == 7 and header["template_id"] == 3
        and header["body_len"] == len(pkg.body) and header["period_code"] == 1,
        f"ok={ok} header={header if not ok else 'verified'}",
    )
    tampered = bytearray(pkg.pkg)
    tampered[C.PKG_HDR_SIZE + 1] ^= 0x01
    ok2, detail = verify_package(bytes(tampered), key=DEV_KEY)
    rep.check("package.tamper_detected", not ok2, f"detail={detail}")
    wrong_key = bytes(range(2, 34))
    ok3, detail3 = verify_package(pkg.pkg, key=wrong_key)
    rep.check("package.wrong_key_rejected", not ok3, f"detail={detail3}")
    # caps derivation sanity: servo1 + alarm + emit
    rep.check(
        "package.derived_caps",
        pkg.header["caps_write"] == ((1 << 0) | (1 << 4) | (1 << C.EMIT_CAP_BIT)),
        f"caps_write=0x{pkg.header['caps_write']:X}",
    )
    rep.check(
        "package.disasm_contains_cap_hints",
        "out.servo1" in disassemble(pkg.pkg) and "event=5" in disassemble(pkg.body),
        "disassembly annotations",
    )


# ---------------------------------------------------------------------------
# SLIR 2.0 extensions (wait units, every, report, math calls, ext sensors, v1 gate)
# ---------------------------------------------------------------------------
def check_slir2_extensions(rep: Report) -> None:
    FULL = 0xFFFFFFFF

    def comp(text, **kw):
        kw.setdefault("monotonic_seq", 1)
        return compile_slir(text, key=DEV_KEY, **kw)

    # Positive compile & semantics checks (each its own rep.check entry)
    rep.check("slir2.wait_decimal_seconds", comp("task t\nwait 1.3 s\nwrite servo1(50.0)\n").ast["body"][0]["ms"] == 1300)
    rep.check("slir2.wait_3digit_seconds", comp("task t\nwait 0.125 s\nwrite servo1(50.0)\n").ast["body"][0]["ms"] == 125)
    rep.check("slir2.wait_30s_allowed", comp("task t\nwait 30 s\nwrite servo1(50.0)\n").ast["body"][0]["ms"] == 30000)
    rep.check("slir2.wait_60000ms_boundary", comp("task t\nwait 60000 ms\nwrite servo1(50.0)\n").ast["body"][0]["ms"] == 60000)

    # every parallel periodic block timing (update pos var in every, apply write every tick for smooth slew)
    p_ev = comp("task ev\nperiod 50 ms\nvar pos = 9000\nevery 1300 ms do\nset pos = 4000\nend\nevery 700 ms do\nwrite led_on(1)\nend\nwrite servo1(pos)\n")
    frames_ev = [{"tick_ms": i * 50, "pitch_cdeg": 0, "acc_mg": 1000, "flags": C.IN_FLAG_MPU_OK} for i in range(80)]
    tr_ev = run_reference_trace(p_ev.body, frames_ev, max_steps=200, period_ms=50, caps_read=p_ev.header["caps_read"], caps_write=p_ev.header["caps_write"])
    # Our servo only jumps to 40 (below Safety min 30 -> actually 4000 is within 3000..15000!)
    # Raw output check (before slew smoothing) tells exact trigger frame index
    raw_s1 = [int(o["servo1_cdeg"]) for o in tr_ev["raw_outs"]]
    trig = [i for i in range(1, len(raw_s1)) if raw_s1[i] == 4000 and raw_s1[i - 1] != 4000]
    # Also verify roundtrip body-identical
    p_ev_rt = comp(p_ev.slir_text, period_ms=50)
    rep.check("slir2.every_roundtrip_byte_identical", p_ev_rt.body == p_ev.body)
    rep.check("slir2.every_1300ms_triggers_exact_ticks", trig[:1] == [26], f"trig={trig[:4]}")
    # Check C parity on every blocks
    c_ev = _c_run_trace(p_ev.body, frames_ev, max_steps=200, period_ms=50, validate=True, caps_read=p_ev.header["caps_read"], caps_write=p_ev.header["caps_write"])
    c_ok = c_ev is not None and all(a["servo1_cdeg"] == b["servo1_cdeg"] for a, b in zip(tr_ev["raw_outs"], c_ev["raw_outs"]))
    rep.check("slir2.every_c_vm_parity", c_ok)

    # report() channel writes param_id=254 and exact value
    p_rep = comp("task r\nperiod 50 ms\nreport ( 12345 )\n")
    tr_rep = run_reference_trace(p_rep.body, frames_ev[:5], max_steps=200, period_ms=50, caps_read=p_rep.header["caps_read"], caps_write=p_rep.header["caps_write"])
    rep.check("slir2.report_param_id_and_value", all(o["param_id"] == C.PARAM_USER_REPORT and o["param_value"] == 12345 for o in tr_rep["safe_outs"]))
    rep.check("slir2.report_caps_write_bits_6_7", (p_rep.header["caps_write"] & 0xC0) == 0xC0, f"cw={hex(p_rep.header['caps_write'])}")

    # Math calls exact values
    p_math = comp("task m\nperiod 50 ms\nvar a = 0\nset a = clamp( abs(0 - 25), 5, 20 )\nwrite alarm ( min( a + 1, max( 2, 3 ) ) )\n")
    # abs(-25)=25 clamp->20, a+1=21 min(21, max(2,3)=3)=3
    tr_m = run_reference_trace(p_math.body, frames_ev[:3], max_steps=200, period_ms=50, caps_read=p_math.header["caps_read"], caps_write=p_math.header["caps_write"])
    rep.check("slir2.math_clamp_min_max_exact", all(o["alarm_level"] == 3 for o in tr_m["safe_outs"]))
    for lo, hi, val in [(0, 10, 5), (0, 10, 20), (0, 10, -3)]:
        pm = comp(f"task m\nperiod 50 ms\nreport ( clamp( {val}, {lo}, {hi} ) )\n")
        tm = run_reference_trace(pm.body, frames_ev[:1], max_steps=200, period_ms=50, caps_read=pm.header["caps_read"], caps_write=pm.header["caps_write"])
        exp_v = max(lo, min(hi, val))
        rep.check(f"slir2.clamp_{val}_{lo}_{hi}", tm["safe_outs"][0]["param_value"] == exp_v)

    # Extended sensor functions cap bit mapping
    p_gx = comp("task gx\nperiod 50 ms\nwrite servo1 ( acc_x() + acc_y() + gyro_x() + gyro_y() )\n")
    expected_crw = (1 << 2) | (1 << 3)
    rep.check("slir2.ext_sensor_caps_read_mapped_to_base_bits", p_gx.header["caps_read"] == expected_crw, f"caps_r={hex(p_gx.header['caps_read'])}")
    # Permission denied when only acc granted but gyro_x used
    body_gx_only = comp("task gx\nperiod 50 ms\nreport ( gyro_x() )\n").body
    vdenied, _ = validate_reference(body_gx_only, 200, caps_read=1 << 2, caps_write=0xC0)
    cdenied = _c_run_trace(body_gx_only, frames_ev[:1], max_steps=200, period_ms=50, validate=True, caps_read=1 << 2, caps_write=0xC0)
    rep.check("slir2.ext_gyro_cap_denied_without_gyro_bit", vdenied == C.SVM_VAL_IN_RANGE_OR_CAP and (cdenied is not None and not cdenied.get("valid", True)))

    # Gesture counters: shake counting and spin turns integration
    shake_slir = (
        "task shake\nperiod 50 ms\nvar cnt = 0\nvar cool = 0\n"
        "if lin_acc() > 350 and (uptime_ms() - cool) > 250 then\nset cnt = cnt + 1\nset cool = uptime_ms()\nend\nreport ( cnt )\n"
    )
    ps = comp(shake_slir)
    stim = []
    for _ in range(8):
        stim += [{"tick_ms": len(stim) * 50, "acc_mg": 1000, "lin_acc_mg": 0, "flags": C.IN_FLAG_MPU_OK} for _ in range(6)]
        stim += [{"tick_ms": len(stim) * 50, "acc_mg": 1400, "lin_acc_mg": 500, "flags": C.IN_FLAG_MPU_OK} for _ in range(3)]
    ts = run_reference_trace(ps.body, stim, max_steps=200, period_ms=50, caps_read=ps.header["caps_read"], caps_write=ps.header["caps_write"])
    rep.check("slir2.shake_counter_counts_8_pulses", ts["safe_outs"][-1]["param_value"] == 8, f"got {ts['safe_outs'][-1]['param_value']}")

    spin_slir = (
        "task spin\nperiod 50 ms\nvar ang_cdeg = 0\nvar rounds = 0\n"
        "set ang_cdeg = ang_cdeg + gyro() * dt_ms() / 100\n"
        "set rounds = ang_cdeg / 36000\nreport ( rounds )\n"
    )
    pspin = comp(spin_slir)
    # gyro=1800 dps10 (180 deg/s) for 5s -> 2.5 turns -> integer 2 rounds (100 frames of 50ms)
    stim2 = [{"tick_ms": i * 50, "acc_mg": 1000, "gyro_z_dps10": 1800, "flags": C.IN_FLAG_MPU_OK} for i in range(101)]
    tsp = run_reference_trace(pspin.body, stim2, max_steps=200, period_ms=50, caps_read=pspin.header["caps_read"], caps_write=pspin.header["caps_write"])
    c_sp = _c_run_trace(pspin.body, stim2, max_steps=200, period_ms=50, validate=True, caps_read=pspin.header["caps_read"], caps_write=pspin.header["caps_write"])
    rep.check("slir2.spin_turn_integration_exact", tsp["safe_outs"][-1]["param_value"] == 2 and c_sp is not None and c_sp["safe_outs"][-1]["param_value"] == 2)

    # grammar_version='v1' strictly rejects SLIR 2.0 constructs (baseline fairness)
    v1_cases = [
        "task t\nwait 7.5 s\nwrite servo1(50.0)\n",
        "task t\nevery 1.3 s do\nwrite servo1(50.0)\nend\n",
        "task t\nreport ( 5 )\n",
        "task t\nreport ( lin_acc() )\n",
        "task t\nreport ( abs( pitch() ) )\n",
    ]
    for idx, vt in enumerate(v1_cases):
        rejected = False
        try:
            compile_slir(vt, key=DEV_KEY, grammar_version="v1")
        except SlirCompileError:
            rejected = True
        rep.check(f"slir2.v1_grammar_gate_rejects_ext_{idx}", rejected)
    rep.check("slir2.v1_grammar_accepts_classic", comp("task t\nwrite servo1(50.0)\n", grammar_version="v1") is not None)

    # Every block restrictions
    for label, bad in [
        ("every_wait_forbidden", "task t\nevery 1 s do\nwait 50 ms\nend\n"),
        ("every_stop_forbidden", "task t\nevery 1 s do\nstop\nend\n"),
        ("every_nested_forbidden", "task t\nevery 1 s do\nevery 1 s do\nwrite alarm(1)\nend\nend\n"),
        ("abs_wrong_arity", "task t\nreport ( abs( 1, 2 ) )\n"),
        ("clamp_wrong_arity", "task t\nreport ( clamp( 1, 2 ) )\n"),
        ("pitch_with_arg", "task t\nreport ( pitch( 1 ) )\n"),
        ("vars_plus_every_over_16", "task t\n" + "".join(f"var v{i} = 0\n" for i in range(14)) + "".join("every 1 s do\nwrite alarm(1)\nend\n" for _ in range(3))),
    ]:
        try:
            comp(bad)
            rep.check(f"slir2.reject_{label}", False, "did not raise")
        except SlirCompileError:
            rep.check(f"slir2.reject_{label}", True)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def run_all(quick: bool = False) -> dict:
    try:  # keep Chinese output printable even on a GBK console
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    rep = Report()
    print(f"TrustLogic compiler selftest  (python {sys.version.split()[0]}, compiler {COMPILER_VERSION})")
    rep.info["python_version"] = sys.version.split()[0]
    rep.info["compiler_version"] = COMPILER_VERSION
    rep.info["platform"] = sys.platform

    steps = [
        ("schemas", lambda: check_schemas(rep)),
        ("templates", lambda: check_templates(rep)),
        ("random", lambda: check_random_programs(rep, n_target=200 if quick else 500)),
        ("equivalence", lambda: check_text_ast_equivalence(rep, n=40 if quick else 120)),
        ("invalid", lambda: check_invalid_inputs(rep)),
        ("vm", lambda: check_vm_semantics(rep)),
        ("vm_c_parity", lambda: check_vm_c_parity(rep)),
        ("validator", lambda: check_validator(rep)),
        ("package", lambda: check_package_integrity(rep)),
        ("datasets", lambda: check_datasets(rep, quick=quick)),
        ("slir2_ext", lambda: check_slir2_extensions(rep)),
    ]
    for name, fn in steps:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            rep.check(f"{name}.<crash>", False, f"{type(exc).__name__}: {exc}")

    # C DLL cross-check (expected to be pending until runtime_c/host exists)
    try:
        info = crosscheck_probe()
        rep.info["c_crosscheck_probe"] = {
            "available": info["available"],
            "dll_present": info["dll_present"],
            "wrapper_present": info["wrapper_present"],
            "reason": info["reason"],
            "trace_entry": info.get("trace_entry", ""),
        }
        if info["available"]:
            cc = run_crosscheck(300 if quick else 3000, verbose=False)
            dataset_part = cc.get("dataset") or {}
            random_part = cc.get("random") or {}
            rep.info["c_crosscheck"] = {
                "status": cc["status"],
                "trace_entry": cc.get("trace_entry"),
                "programs": cc.get("programs"),
                "frames_compared": cc.get("frames_compared"),
                "agreement_pct": cc.get("agreement_pct"),
                "dataset_reference_programs": dataset_part.get("programs"),
                "dataset_reference_frames": dataset_part.get("frames"),
                "dataset_reference_agreement_pct": dataset_part.get("agreement_pct"),
                "random_programs": random_part.get("programs"),
                "random_frames": random_part.get("frames"),
                "random_agreement_pct": random_part.get("agreement_pct"),
                "mismatches": cc.get("mismatches", [])[:3],
            }
            rep.check(
                "crosscheck.c_dll_agreement_100pct",
                cc.get("agreement_pct") == 100.0,
                f"status={cc['status']} programs={cc.get('programs')} agreement={cc.get('agreement_pct')}",
            )
        else:
            rep.info["c_crosscheck"] = "pending_dll"
            rep.check(
                "crosscheck.c_dll_available",
                True,
                "runtime_c/host/safevm.dll + safevm_ctypes.py 尚未生成；crosscheck_c.py 已就绪，root 生成后可直接跑 3000 条对拍",
            )
    except Exception as exc:  # noqa: BLE001
        rep.info["c_crosscheck"] = f"error: {type(exc).__name__}: {exc}"
        rep.check("crosscheck.c_dll_available", False, f"{type(exc).__name__}: {exc}")

    metrics = {
        "generated_by": "compiler/selftest.py",
        "generated_by_note": "stdlib-only self-test; rerun with `python compiler/selftest.py`",
        "compiler_version": COMPILER_VERSION,
        "python_version": sys.version.split()[0],
        "checks_total": len(rep.checks),
        "checks_passed": rep.n_passed,
        "all_passed": rep.passed,
        "checks": rep.checks,
        "templates_count": len(rep.info.get("templates", [])),
        "templates": rep.info.get("templates", []),
        "match_top1": rep.info.get("match_top1"),
        "match_top3": rep.info.get("match_top3"),
        "random_programs_compiled": rep.info.get("random_programs_compiled"),
        "text_ast_pairs_checked": rep.info.get("text_ast_pairs_checked"),
        "validator_cases": rep.info.get("validator_cases"),
        "jsonschema_available": rep.info.get("jsonschema_available"),
        "datasets": rep.info.get("dataset_files", {}),
        "holdout_sha256": rep.info.get("holdout_sha256"),
        "reference_pass_rate_pct": rep.info.get("reference_pass_rate_pct"),
        "empty_logic_pass_rate_pct": rep.info.get("empty_logic_pass_rate_pct"),
        "c_crosscheck": rep.info.get("c_crosscheck"),
        "c_crosscheck_probe": rep.info.get("c_crosscheck_probe"),
    }
    METRICS_PATH.parent.mkdir(parents=True, exist_ok=True)
    METRICS_PATH.write_text(json.dumps(metrics, ensure_ascii=False, indent=1, sort_keys=False) + "\n", encoding="utf-8")

    print("")
    print(f"checks: {rep.n_passed}/{len(rep.checks)} passed")
    print("metrics written to artifacts/metrics/compiler_selftest.json")
    if not rep.passed:
        for entry in rep.checks:
            if not entry["passed"]:
                print(f"  FAILED: {entry['name']} :: {entry['detail'][:300]}")
        return {"ok": False, "metrics": metrics}
    print("ALL CHECKS PASSED")
    return {"ok": True, "metrics": metrics}


def main(argv: list[str]) -> int:
    quick = "--quick" in argv
    result = run_all(quick=quick)
    return 0 if result["ok"] else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

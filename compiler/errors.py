"""SlirCompileError and Chinese repair-feedback formatting.

Public contract (see spec/compiler_api_contract.md):
    class SlirCompileError(Exception):
        errors: list[dict]   # [{"line": int, "col": int, "code": str, "message": str}]
    format_feedback_zh(errors) -> str
"""
from __future__ import annotations

from typing import Iterable, Sequence

# Error code -> (Chinese title, Chinese repair hint)
CODE_HINTS: dict[str, tuple[str, str]] = {
    "SYNTAX": (
        "语法错误",
        "请检查关键字拼写、括号/等号是否成对；语句之间用换行或分号分隔；块结构必须用 then/else/end 收尾。",
    ),
    "TOKEN": ("非法字符", "SLIR 只接受 ASCII 字母、数字、下划线、运算符和括号；注释只能用 # 或 //。"),
    "UNKNOWN_KEYWORD": (
        "未知关键字/语句",
        "语句只允许：task / period / var / set / write / set_tilt_warn / report / emit / if..then..[else..]..end / "
        "repeat N times .. end / wait N [ms|s] / every N [ms|s] do .. end / stop。",
    ),
    "TASK_HEADER": ("任务头错误", "SLIR 第一条语句必须是 `task <标识符>`，例如 `task tilt_guard`。"),
    "TASK_NAME": ("任务名非法", "任务名必须是 ASCII 标识符：[A-Za-z_][A-Za-z0-9_]*，且不超过 48 个字符。"),
    "VAR_SCOPE": (
        "变量作用域/声明错误",
        "所有变量必须先用 `var <名字> = <常量初值>` 声明（最多 16 个，且需扣除 `every` 周期块占用的隐藏槽位，不可与 pitch/acc/report 等内置名重名）；set/表达式里只能用已声明变量。",
    ),
    "VAR_INIT": (
        "变量初值非法",
        "变量初值必须是**纯常量**算术表达式（只含数字和 + - * / %），且编译期能算成 int32；不能调用传感器或引用变量。",
    ),
    "VAR_COUNT": ("变量过多", "用户显式 var 与 every 周期块占用的槽位总数最多 16 个，请合并复用变量或减少并行 every 块。"),
    "INT_RANGE": ("常量超出 int32", "整数常量必须在 -2147483648..2147483647 之间。"),
    "DIV_ZERO": ("常量除零", "常量表达式里出现了除以 0 或对 0 取模，请修正初值/常量表达式。"),
    "DEC_FORMAT": ("小数格式非法", "小数字面量最多 2 位小数（如 12.5、-0.05、90.0）；角度请写成带小数点的度数，例如 15.0。"),
    "PERIOD_INVALID": ("周期非法", "period 只能是 20/50/100/200/500/1000 ms 之一。"),
    "WAIT_RANGE": ("wait / every 周期越界", "时长必须在 20..60000 ms（即 0.02s..60s）之间。若你在 SLIR 1.0 基线模式，则限制为 20..5000 ms 整数毫秒。"),
    "REPEAT_RANGE": ("repeat 次数越界", "`repeat N times` 的 N 必须是 1..32 之间的整数字面量（SLIR 1.0 基线限制 1..16）。"),
    "EVERY_BODY_RESTRICTED": (
        "every 块内包含受限语句",
        "`every T do ... end` 块内不能写 `wait`、`stop` 或嵌套 `every`。多周期并行请并列写多个顶层 `every` 块，块内只写 write/set/report/if；需要顺序暂停再动作请直接在顶层用 `wait` 串联（主段末尾不加 stop 会自动循环）。",
    ),
    "EVERY_EMPTY": ("every 块为空", "`every <周期> do ... end` 内至少要写一条 write/set/report 动作。"),
    "GRAMMAR_V1_UNSUPPORTED": (
        "当前模式禁用该扩展语法（SLIR 1.0 基线限制）",
        "当前处于 SLIR 1.0 文法限制模式，不能使用 `every`、`report`、小数/`s` 单位超 5 秒的 `wait`、扩展观测函数（lin_acc/acc_x/gyro_x/gyro_abs/dt_ms 等）或 abs/min/max/clamp()。"
        "请用旧能力（`acc()` 合加速度、`gyro()` Z 轴角速度、`wait N ms`（20..5000ms 整数）配合 `if`/`var` 计时器状态机、`set_tilt_warn()` 或 `emit` 事件近似表达你的逻辑）。",
    ),
    "REPEAT_DEPTH": ("repeat 嵌套过深", "repeat 嵌套最多 3 层，请改为顺序展开或减少嵌套。"),
    "EMIT_RANGE": ("事件码越界", "`emit N` 的 N 必须是 0..63 之间的整数字面量。"),
    "CALL_UNKNOWN": (
        "未知函数",
        "只允许无参调用：pitch()/roll()/acc()/gyro()/lux()/uptime_ms()（别名 uptime()）、acc_x()/acc_y()/acc_z()/gyro_x()/gyro_y()/gyro_abs()/lin_acc()/dt_ms()/acc_abs() 与 "
        "btn0()/btn1()/mpu_ok()/mpu_stale()/lux_ok()；以及带参数学函数 abs(x)/min(a,b)/max(a,b)/clamp(x,lo,hi)。",
    ),
    "CALL_ARGS": ("函数参数错误", "abs(x) 需 1 个参数、min(a,b)/max(a,b) 需 2 个、clamp(x,lo,hi) 需 3 个参数；pitch()/lin_acc() 等传感器函数无参数。"),
    "WRITE_CAP": (
        "write 通道非法",
        "write 的通道只能是 servo1 / servo2 / led_on / led_blink / alarm，例如 `write servo1 ( 90.0 )`。",
    ),
    "AST_INVALID": (
        "AST 结构非法",
        "JSON AST 只允许规范里定义的节点：set/write/set_tilt_warn/emit/if/repeat/wait/stop；"
        "表达式节点只允许 num/var/call/bin/un，且不得含多余字段。",
    ),
    "AST_UNKNOWN_OP": ("AST 未知语句", "JSON AST 的 op 只能是 set/write/set_tilt_warn/emit/if/repeat/wait/stop。"),
    "AST_UNKNOWN_EXPR": ("AST 未知表达式节点", "表达式节点只能是 {\"num\":...}/{\"var\":...}/{\"call\":...}/{\"bin\":...}/{\"un\":...}。"),
    "AST_TOO_DEEP": ("AST 嵌套过深", "表达式/语句嵌套层数超过限制，请简化逻辑。"),
    "STMT_COUNT": ("语句过多", "repeat 静态展开后语句总数不得超过 1200 条，请减少 repeat 次数或拆分逻辑。"),
    "CODE_TOO_LARGE": (
        "字节码超长",
        "编译后的 body 超过 768 字节上限；请减少语句数量/嵌套/角度动作数量，或复用变量、合并重复动作。",
    ),
    "STEP_BUDGET_EXCEEDED": (
        "单拍步数超预算",
        "单拍最坏执行步数超过 2000 上限（若中间没有 wait，VM 必须在一拍内跑完整段逻辑）；"
        "请在长逻辑中插入 `wait 20 ms` 分段。",
    ),
    "STACK_OVERFLOW": ("表达式过深导致栈溢出", "表达式嵌套过深（栈深上限 16），请拆成多步 set 计算。"),
    "INTERNAL": ("编译器内部错误", "这是编译器缺陷而不是你的逻辑问题；请把该提示反馈给系统开发者。"),
    "PARAM_RANGE": ("模板参数越界", "模板参数字段名/类型/取值范围不符合该模板的 schema，请按 schema 修正参数。"),
    "TEMPLATE_ID": ("模板不存在", "template_id 必须是 templates.list_templates() 返回的有效 id 或 name。"),
    "PARAM_MISSING": ("模板参数缺失", "缺少该模板 schema 里的必需参数。"),
    "TARGET_NODE": ("目标节点非法", "target_node 只能是 1（STM32-A）或 2（STM32-B）。"),
    "BUDGET_PARAM": ("步数预算参数非法", "max_steps_per_tick 必须在 1..2000 之间。"),
    "SEQUENCE": ("分片数量与周期不匹配", "period 分片与速率先行契约要求一致。"),
    "DISASM": ("反汇编失败", "字节码 body 结构损坏或不是合法 SLIR 程序段。"),
    "UNKNOWN": ("未知错误", "请根据消息内容修正逻辑。"),
}


def make_error(code: str, message: str, line: int = 0, col: int = 0) -> dict:
    """Build one normalized error dict."""
    return {"line": int(line), "col": int(col), "code": str(code), "message": str(message)}


def _as_error_list(errors) -> list[dict]:
    if isinstance(errors, SlirCompileError):
        return list(errors.errors)
    if isinstance(errors, dict):
        return [make_error(errors.get("code", "UNKNOWN"), errors.get("message", ""), errors.get("line", 0), errors.get("col", 0))]
    out: list[dict] = []
    for e in errors or []:
        if isinstance(e, dict):
            out.append(
                make_error(e.get("code", "UNKNOWN"), e.get("message", ""), e.get("line", 0) or 0, e.get("col", 0) or 0)
            )
        elif isinstance(e, (tuple, list)) and len(e) >= 2:
            out.append(make_error(str(e[0]), str(e[1]), 0, 0))
        else:
            out.append(make_error("UNKNOWN", str(e)))
    return out


class SlirCompileError(Exception):
    """All SLIR syntax / semantics / budget / size failures raise this."""

    def __init__(self, errors, message: str | None = None):
        self.errors: list[dict] = _as_error_list(errors)
        if not self.errors:
            self.errors = [make_error("UNKNOWN", message or "未知错误")]
        if message:
            self.errors[0].setdefault("message", message)
        super().__init__(self.summary())

    # -- convenience ---------------------------------------------------
    @property
    def codes(self) -> list[str]:
        return [e["code"] for e in self.errors]

    def first_code(self) -> str:
        return self.errors[0]["code"]

    def summary(self) -> str:
        parts = []
        for e in self.errors[:6]:
            loc = f"L{e['line']}:C{e['col']}" if e.get("line") else "-"
            parts.append(f"[{e['code']}] {loc} {e['message']}")
        if len(self.errors) > 6:
            parts.append(f"... 共 {len(self.errors)} 处")
        return "SLIR compile error: " + " | ".join(parts)

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.summary()


def raise_compile_error(code: str, message: str, line: int = 0, col: int = 0):
    raise SlirCompileError([make_error(code, message, line, col)])


def format_feedback_zh(errors) -> str:
    """Render an error list into a Chinese repair instruction suitable for an LLM prompt."""
    errs = _as_error_list(errors)
    if not errs:
        return "编译通过，无需修复。"
    lines: list[str] = []
    lines.append(f"规则编译失败，共 {len(errs)} 处问题。请修正后重新输出**完整**的 SLIR 程序（不要只输出补丁）：")
    seen: set[str] = set()
    for i, e in enumerate(errs, 1):
        code = e.get("code", "UNKNOWN")
        loc = ""
        if e.get("line"):
            loc = f"（第 {e['line']} 行"
            if e.get("col"):
                loc += f"，第 {e['col']} 列"
            loc += "）"
        lines.append(f"{i}. {loc}[{code}] {e.get('message', '')}".rstrip())
        hint = CODE_HINTS.get(code)
        if hint and code not in seen:
            seen.add(code)
            lines.append(f"   提示：{hint[1]}")
    lines.append("")
    lines.append("SLIR 语法要点回顾：")
    lines.append("- 第一行必须是 `task <名字>`；可选 `period 50 ms`；变量最多 8 个：`var x = 0`。")
    lines.append("- 动作：`write servo1 ( 90.0 )` / `write servo2 ( 60.0 )` / `write led_on ( 1 )` / `write led_blink ( 2 )` / `write alarm ( 2 )`。")
    lines.append("- 语句：`set x = x + 1`、`if 条件 then ... else ... end`、`repeat 3 times ... end`、`wait 500 ms`、`stop`、`emit 7`、`set_tilt_warn ( 20.0 )`。")
    lines.append("- 读取：pitch()/roll()/acc()/gyro()/lux()/uptime_ms()；标志：btn0()/btn1()/mpu_ok()/mpu_stale()/lux_ok()。")
    lines.append("- **角度一律写带小数点形式**：90.0 表示 90 度（内部 9000 百分度），15.5 表示 15.5 度；整数常量按原值使用。")
    lines.append("- 逻辑：`and` / `or` / `not`；比较：< <= > >= == !=；算术：+ - * / %（整除，向零截断）。")
    lines.append("- 最后不要写额外说明文字；只输出 SLIR 代码。")
    return "\n".join(lines)

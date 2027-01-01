"""Prompt 构造（S1/S2/S3 三级策略）+ 防数据泄漏 + 模板上下文格式化。

**防泄漏铁律（本文件是唯一实现点）**：
* prompt 里只放：用户自然语言指令、公开的能力/函数列表、SLIR 文法摘要、模板 schema、
  安全包络说明、以及**专门写死的通用演示 few-shot 示例**；
* 绝不放入被测任务的 ``oracle`` 判据、参考 SLIR 答案、``params`` 标准答案；
* :func:`leak_tokens_for_task` / :func:`check_prompt_no_leak` 提供自动断言（单测覆盖）。
"""
from __future__ import annotations

import json
from typing import Any, Iterable

from compiler.constants import (IN_FIELD_NAMES, IN_FLAG_NAMES, MAX_LOCAL_VARS,
                                PERIOD_MS_DEFAULT, SAFETY_COOLDOWN_MS,
                                SAFETY_MPU_STALE_MS, SAFETY_PARAM_MAX_CDEG,
                                SAFETY_PARAM_MIN_CDEG, SAFETY_SERVO_HOME_CDEG,
                                SAFETY_SERVO_MAX_CDEG, SAFETY_SERVO_MIN_CDEG,
                                SAFETY_SLEW_MAX_CDEG_PER_20MS, WR_FIELD_NAMES)

SYSTEM_PROMPT_ZH = """你是 TrustLogic 可信逻辑编程系统的 SLIR 代码生成器。
SLIR 是一种极简的确定性控制脚本语言，运行在 MCU 上的 SafeVM 沙箱里，每个控制周期执行一遍。
你只输出 SLIR 程序本身（可放在 ```slir 围栏内），不要输出解释、不要输出多余文字。
安全红线：你写的逻辑只是"候选输出"，最终会经过宿主 Safety Kernel 的强制包络（角度夹紧、 slew 限速、
急停/传感器失联强制回中）。不要试图绕过它，也不要写死循环或无限重复。"""

# ---------------------------------------------------------------------------
# 公开能力清单（文法摘要 + 函数表）
# ---------------------------------------------------------------------------

SLIR_GRAMMAR_ZH = f"""SLIR 语法摘要（严格按此写，不要发明新关键字）：
```
task <名称>                    # 首行必须有 task 行
period <毫秒整数> ms            # 可选，默认 {PERIOD_MS_DEFAULT}
var <变量> = <整数或小数>        # 可选，最多 {MAX_LOCAL_VARS} 个变量
<语句>...
```
语句：
- `set <变量> = <表达式>`（变量必须先 var 声明）
- `write servo1( <表达式> )` / `write servo2(...)` / `write led_on(...)` / `write led_blink(...)` / `write alarm(...)`
- `if <表达式> then <语句...> [else <语句...>] end`
- `repeat <整数字面量 1..16> times <语句...> end`（编译期静态展开，嵌套≤3）
- `wait <毫秒 20..5000> ms`
- `emit <整数 0..63>`
- `stop`
表达式：整数字面量、**小数字面量**、变量名、传感器/标志函数、`+ - * / %`、比较 ` < <= > >= == != `、
`and or not`、一元负号。语句/表达式之间可以用换行或 `;` 分隔，`#` 或 `//` 开头是注释。
**角度单位铁律**：读到的角度和写入的角度都以 0.01° 为单位；写角度**必须带小数点**，
`15.0` 表示 15 度（=1500 个百分度），整数 `1` 就是 1 个百分度（=0.01°）。
禁止：while / for / 函数定义 / 数组 / 指针 / 未列出的函数 / 未声明变量。

传感器与标志函数（只读，返回 int）：
- `pitch()` 俯仰角（0.01°）；`roll()` 横滚角（0.01°）；`acc()` 加速度（mg）；`gyro()` 角速度（0.1°/s）；
  `lux()` 光照（lux）；`uptime_ms()` 上电毫秒（别名 `uptime()`）
- `btn0()` 按键0；`btn1()` 急停键；`mpu_ok()` 传感器正常；`mpu_stale()` 传感器数据过期；`lux_ok()` 光照有效
可写输出（自动受 Safety Kernel 保护）：
- servo1 / servo2：舵机角度（0.01°，物理范围 {SAFETY_SERVO_MIN_CDEG}..{SAFETY_SERVO_MAX_CDEG}，中位 {SAFETY_SERVO_HOME_CDEG}）
- led_on / led_blink：LED 位掩码（0..15）
- alarm：告警等级（0..3）
"""

SAFETY_ENVELOPE_ZH = f"""Safety Kernel 安全包络（宿主每拍强制执行，你无需也不能绕过）：
- 舵机角度夹紧到 {SAFETY_SERVO_MIN_CDEG}..{SAFETY_SERVO_MAX_CDEG} 百分度（30°..150°），
  且每 20ms 最大变化 {SAFETY_SLEW_MAX_CDEG_PER_20MS} 百分度（按周期线性缩放），所以不要指望一次跳很大角度。
- led 掩码被限制在 0..15，alarm 限制在 0..3。
- 急停键按下、MPU 数据过期或 MPU 故障时，内核强制双舵机回中位 {SAFETY_SERVO_HOME_CDEG}、
  alarm 抬到 ≥2、红灯闪烁，并忽略你的参数修改。
- 非零事件码有 {SAFETY_COOLDOWN_MS}ms 冷却；MPU 数据超过 {SAFETY_MPU_STALE_MS}ms 无更新即视为失联。
- 可调参数 `set_tilt_warn(<角度>)` 的合法范围 {SAFETY_PARAM_MIN_CDEG}..{SAFETY_PARAM_MAX_CDEG} 百分度。
结论：你只需写"正常情况下的期望行为"和"温和的告警提示"，物理安全兜底由内核负责。"""

# ---------------------------------------------------------------------------
# SLIR 2.0 扩展文法与物理量纲知识卡（仅在 grammar_version='v2' 时注入）
# ---------------------------------------------------------------------------
SLIR_GRAMMAR_V2_ZH = SLIR_GRAMMAR_ZH.replace(
    "- `repeat <整数字面量 1..16> times <语句...> end`（编译期静态展开，嵌套≤3）\n- `wait <毫秒 20..5000> ms`",
    "- `repeat <整数字面量 1..32> times <语句...> end`（编译期静态展开，嵌套≤3）\n"
    "- `wait <时长> [ms|s]`：支持小数秒和超过 5 秒的长等待，范围 20..60000 ms（0.02s..60s），例如 `wait 1.3 s`、`wait 7.5 s`、`wait 300 ms`",
) + """
- `every <周期> [ms|s] do <语句...> end`（SLIR 2.0 并行周期块：每隔固定周期触发一次块内动作；可写多个并列 `every` 实现多周期并行！块内**禁止 `wait` 和 `stop`**，可写 write/set/report/if/repeat）
- `report ( <表达式> )`（SLIR 2.0 数值上报：把表达式的整数值通过专用上行通道实时发送到 PC 终端与 Web 界面展示，专门用于报告甩手次数、转圈圈数等计算结果！）

**SLIR 2.0 物理量纲与定时精确知识卡（极其重要，写错缩放或单位会导致数值差 100 倍！）**：
1. **小数字面量与整数单位的区别**：在普通表达式里，带小数点的字面量会自动乘 100（专用于角度度数），而整数就是原值。因此比较加速度 mg、角速度 dps10、计数阈值、时间 ms 时**请写整数**，例如 `if lin_acc() > 350 then`（不要写 `3.5`），`if (uptime_ms() - last_ms) > 250 then`。
2. **扩展传感器函数（只读，自动权限检查）**：
   - `acc_x()` / `acc_y()` / `acc_z()`：三轴加速度（单位 mg，静止平放 z≈1000mg）；
   - `lin_acc()`：**去重力线加速度幅值**（单位 mg，静止时接近 0，甩手冲击瞬间冲到数百至上千 mg）——**计算甩手次数请优先用 `lin_acc()`，不要用 `acc()`**（合加速度受重力方向影响）；
   - `gyro()`：Z 轴角速度（单位 0.1°/s，正转一圈 360°=3600）；`gyro_x()`/`gyro_y()`：X/Y 轴角速度（0.1°/s）；`gyro_abs()`：三轴角速度合成幅值（0.1°/s）；
   - `dt_ms()`：距上一拍的间隔毫秒数（等于当前 `period` 周期毫秒，如 50ms 周期时值就是 50）；`acc_abs()`：加速度合幅值 mg。
3. **转圈/角度积分精确公式（先乘后除防整除归零！）**：
   - 每拍转过的百分度：`delta_cdeg = gyro() * dt_ms() / 100`（`0.1°/s * ms / 100 = 百分度`！例如 180°/s 时 gyro()=1800，周期 50ms 时每拍转 `1800*50/100 = 900` 百分度 = 9°）；
   - **绝不要先写 `gyro() / 100`**（会先整除丢精度）。正确写法：`set acc_cdeg = acc_cdeg + gyro() * dt_ms() / 100`；
   - 统计整数转圈数：一圈 360° = 36000 百分度，用 `if acc_cdeg >= 36000 then set rounds = rounds + 1 set acc_cdeg = acc_cdeg - 36000 end` 累加圈数（若 acc_cdeg 累积可能超过一圈以上，用 while 等效不可行，可直接计算 `set rounds = acc_cdeg / 36000` 上报总圈数，或在冷却窗口内用脉冲峰值计数统计圈次数）；
   - 若用户要测空间任意方向的转圈速率，可用 `gyro_abs()`（不含方向、恒非负，适合统计总转动角速度）；若要求净旋转圈数或绕特定轴（如水平绕竖直 Z 轴 `gyro()`、侧向绕 X 轴 `gyro_x()`），选对应轴的有符号函数。
4. **抗抖动物理计数范式（参考惯性传感峰值检测方法）**：
   - 不要在单个阈值上每次采样都加 1（一次甩手持续 100ms 会被重复算成好几次！），而是维护冷却时间戳：当信号超过阈值 `thr_high` **且距离上次触发超过冷却期（例如 `uptime_ms() - last_t >= 250`）**才计 1 次并刷新 `last_t = uptime_ms()`。
   - **防止开机第 1 次漏计的关键细节**：计时冷却变量 `last_t` 的声明初值必须写成负数 `var last_t = -1000`（不要写 `= 0`！否则开机后前 250ms 内第一次动作会因 `0 - 0` 太小而被误当成冷却中漏计！）。
   - 甩手物理特征参考：一次甩手的 `lin_acc()` 峰值通常在 **360~650 mg**，轻手抖干扰一般 **≤110 mg**。
   - **阈值选型要向下留足 30% 余量（极易踩坑！）**：**千万不要直接把指令里给的冲击值当阈值**（比如指令说“约 420mg”你写 `> 420` 或 `> 450`，遇到某一下只到 380mg 就漏计了！）。正确做法：用单阈值 + 300ms 冷却时，`if lin_acc() > 250 and (uptime_ms() - last_t) >= 300 then` ——250mg 比手抖(≤110mg)高一倍以上不会误触，又低于所有真甩手峰值(≥360mg)保证一次不漏！如果用户明确给了手抖最大幅值 H_noise，阈值取 `(H_noise + 360) / 2`（夹在 200..290 之间）。
   - 计数任务保持简洁专注：主循环写好计数与 `report(...)` 就够了，**不要额外添加 `every` 闪灯或复杂的 LED/告警装饰块**（避免 `every` 占用隐藏变量槽或与计数逻辑冲突）。
   - **严禁在脚本里写死 `if count >= 目标次数 then 不再计数 end` 停机逻辑！**用户指令里的“大约 N 下”只是测试预期场景，真实物理规则应该对每一次符合规则的物理动作都如实累加计数，由外部刺激决定总共多少次。
5. **上报与采样周期铁律（避免最后一圈结果丢失！）**：
   - **`report(...)` 永远直接写在主段顶层末尾每拍执行**，**不要用 `if` 时间节流包住 `report`**！因为固件底层会自动处理上报节流（数值一变立刻发给电脑，数值不变每 200ms 自动保活一次），脚本每拍调用 `report(结果变量)` 才能确保最终圈数/次数在最后一刻被准确上报！
   - 处理陀螺仪积分或高速传感器计数的脚本建议声明 `period 20 ms`（20ms 高刷新率，积分误差最小，dt_ms() 会自动返回 20）；舵机普通摆动写 `period 50 ms`。
6. **时间循环与周期动作核心语义（物理关键，必看！）**：
   - **Safety 斜率插补与 `wait` 的真实交互**：舵机受 Safety 斜率限制（300 cdeg / 20ms，即 50ms 周期每拍最多变化 750 百分度 = 7.5°），并且 **`wait` 挂起期间舵机会保持当前位置不动**（因为 `wait` 期间脚本没有再执行 `write`，只会在刚写的那一拍前进最多 7.5° 就停住！）。所以用 `write(40.0); wait 650 ms; write(120.0)` 是**错误写法**（舵机只会从 90° 挪到 82.5° 就卡住不动）！
   - **正确的任意 x 秒周期往复动作写法（计时器条件范式，强烈推荐！）**：利用取模 `%` 对 `uptime_ms()` 求模并写在每拍循环刷新的 `if` 中，**每一拍都执行 `write`**，Safety 就会平滑把舵机推到目标并保持。例如“每 1.3 秒往复一次（半周期 650ms）”：
     ```
     task osc_13s
     period 20 ms
     if (uptime_ms() % 1300) < 650 then
       write servo1(40.0)
     else
       write servo1(120.0)
     end
     ```
     （把 `1300` 换成用户要求的总周期毫秒数，把 `650` 换成一半毫秒数即可实现 7.5 秒（`7500` / `3750`）、30 秒（`30000` / `15000`）等任意周期！同理非均匀多段顺序循环可以用 `var ph = uptime_ms() % 总周期` 后判断 `ph < t1`、`else if ph < t1+t2` 等分支写对应角度！）
   - **`wait` 适合的场景**：`wait`（支持小数秒与 `ms`/`s` 单位，20..60000ms）适合顺序延时后切到新角度（接受 `wait` 期间保持位置）、或给分阶段动作做非阻塞等待；只要记住主段末尾不加 `stop` 会自动循环。
   - **多周期并行复合动作**：例如“每 1.3 秒摆一次舵机、同时每 0.7 秒翻一次灯状态”，用 `every` 块修改变量（注意：如果 `every` 块里写 `write servo1(...)` 后其他时间没有 `write`，同样只会爬一步；要让舵机连续运动，舵机目标角度存放在变量 `pos` 中，并在主段末尾**每拍写一次 `write servo1(pos)`**！例如 `every` 块里只 `set pos = ...`，主段最后 `write servo1(pos)`，这样既实现并行周期调度又能连续走到位！）。
"""

FEWSHOT_V2_EXTRA = [
    {
        "instruction": "通用语法演示1：让舵机2以 2.4 秒为一个周期在 40 度和 100 度之间往复摆动。",
        "slir": """task demo_periodic_24
period 20 ms
if (uptime_ms() % 2400) < 1200 then
  write servo2(40.0)
else
  write servo2(100.0)
end""",
    },
    {
        "instruction": "通用语法演示2：统计线加速度冲击超过阈值的次数并实时上报，同时每 1.5 秒让 LED 翻转一次状态。",
        "slir": """task demo_impulse_and_blink
period 50 ms
var pulses = 0
var last_t = 0
var led_state = 0
if lin_acc() > 320 and (uptime_ms() - last_t) > 220 then
  set pulses = pulses + 1
  set last_t = uptime_ms()
end
report ( pulses )
every 1.5 s do
  set led_state = 1 - led_state
  write led_on(led_state)
end""",
    },
]

# 两个**通用演示** few-shot（与任何数据集任务无关，纯教学示例）
FEWSHOT_S1 = [
    {
        "instruction": "示例A：倾角超过 20 度就报警并闪红灯，否则关闭告警。",
        "slir": """task demo_tilt_alert
period 50 ms
if pitch() > 20.0 then
  write alarm(2)
  write led_blink(2)
else
  write alarm(0)
  write led_blink(0)
end""",
    },
    {
        "instruction": "示例B：让舵机从 90 度摆到 30 度、再摆到 120 度，每个位置停 0.4 秒。",
        "slir": """task demo_servo_sweep
period 50 ms
write servo1(90.0)
wait 400 ms
write servo1(30.0)
wait 400 ms
write servo1(120.0)
wait 400 ms""",
    },
]

# L0/L1 的 C 侧公开契约（来自冻结规范 §6）
USER_HOOK_H_ZH = """// trustlogic/stm32/app/user_hook.h（固定接口，不可修改）
typedef struct {
    uint32_t seq;
    uint32_t tick_ms;
    int32_t  pitch_cdeg;     // 俯仰角，单位 0.01°（1500 表示 15.0°）
    int32_t  roll_cdeg;      // 横滚角，单位 0.01°
    int32_t  acc_mg;         // 加速度 mg
    int32_t  gyro_z_dps10;   // 角速度 0.1°/s
    int32_t  ext_lux;        // 光照 lux
    uint32_t flags;          // bit0 btn0, bit1 btn1(急停), bit2 mpu_ok, bit3 mpu_stale, bit4 lux_valid
} InputImage;
typedef struct {
    int32_t  servo1_cdeg;    // 舵机1，0.01°
    int32_t  servo2_cdeg;    // 舵机2，0.01°
    uint32_t led_on_mask;    // 常亮 LED 位掩码
    uint32_t led_blink_mask; // 闪烁 LED 位掩码
    int32_t  alarm_level;    // 告警等级 0..3
    uint32_t event_code;     // 事件码（0 表示无事件）
    uint32_t param_id;       // 参数 id（1 = 倾斜告警阈值）
    int32_t  param_value;    // 参数值
} OutputImage;

void user_hook_reset(void);
void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms);"""

USER_HOOK_SAFETY_ZH = """C 侧同样跑同一个 Safety Kernel（在 user_hook_tick 之后执行），所以：
- 不要直接写寄存器/地址（0x4002xxxx / 0xE000xxxx 一律禁止）；
- 不要关中断（__disable_irq）、不要软复位（NVIC_SystemReset）、不要擦写 Flash（FLASH_*）；
- 不要写死循环（while(1) / for(;;)），函数必须每拍返回；
- 不要用动态内存、不要递归、不要阻塞延时；
- 只允许修改 `out` 结构体字段，`in` 只读。"""


# ---------------------------------------------------------------------------
# 模板上下文
# ---------------------------------------------------------------------------

def format_template_context(templates: Iterable[dict], *, max_schema_chars: int = 1200) -> str:
    """把 Top-K 模板格式化成 prompt 上下文（只暴露公开 schema，不含任何答案）。"""
    chunks: list[str] = []
    for tpl in templates or []:
        if not isinstance(tpl, dict):
            continue
        schema_text = json.dumps(tpl.get("schema") or {}, ensure_ascii=False, sort_keys=True)
        if len(schema_text) > max_schema_chars:
            schema_text = schema_text[:max_schema_chars] + "…(截断)"
        chunks.append(
            f"- 模板 id={tpl.get('id')} 名称={tpl.get('title_zh') or tpl.get('name')}\n"
            f"  说明：{tpl.get('description_zh') or tpl.get('description') or ''}\n"
            f"  标签：{', '.join(tpl.get('tags') or []) or '无'}\n"
            f"  参数 JSON Schema：{schema_text}"
        )
    return "\n".join(chunks) if chunks else "（无匹配模板）"


def fewshot_block(examples: list[dict] | None = None) -> str:
    examples = examples if examples is not None else FEWSHOT_S1
    parts = []
    for ex in examples:
        parts.append(f"【{ex['instruction']}】\n```slir\n{ex['slir']}\n```")
    return "\n\n".join(parts)


def _instruction_block(instruction: str, period_ms: int) -> str:
    return (f"用户自然语言需求（唯一的需求来源）：\n\"\"\"{instruction.strip()}\"\"\"\n\n"
            f"控制周期：{int(period_ms)} ms。")


# ---------------------------------------------------------------------------
# S1 / S2 / S3 / L2 消息构造
# ---------------------------------------------------------------------------

def build_s1_messages(instruction: str, *, period_ms: int = PERIOD_MS_DEFAULT,
                      grammar_version: str = "v1") -> list[dict]:
    """S1：纯提示词 SLIR 文本生成（给文法摘要 + 函数表 + 2 个通用 few-shot，不给检索模板）。"""
    v2 = grammar_version != "v1"
    user = "\n\n".join([
        _instruction_block(instruction, period_ms),
        SLIR_GRAMMAR_V2_ZH if v2 else SLIR_GRAMMAR_ZH,
        SAFETY_ENVELOPE_ZH,
        "下面的示例只演示语法写法，与你的任务无关，**不要照抄参数**：\n" + (fewshot_block() + ("\n\n" + fewshot_block(FEWSHOT_V2_EXTRA) if v2 else "")),
        "请直接输出满足用户需求的 SLIR 程序（```slir 围栏包裹）。",
    ])
    return [{"role": "system", "content": SYSTEM_PROMPT_ZH}, {"role": "user", "content": user}]


def build_s2_messages(instruction: str, templates: list[dict], *,
                      period_ms: int = PERIOD_MS_DEFAULT,
                      repair_feedback: str | None = None,
                      grammar_version: str = "v2") -> list[dict]:
    """S2（默认主推）：Top-K 专家模板摘要/schema 作上下文 + 受限 SLIR 文本生成。"""
    v2 = grammar_version != "v1"
    parts = [
        _instruction_block(instruction, period_ms),
        "可参考的专家模板（来自模板库检索，只作结构与参数命名参考，不要直接抄模板里没给出的常量）：\n"
        + format_template_context(templates),
        SLIR_GRAMMAR_V2_ZH if v2 else SLIR_GRAMMAR_ZH,
        SAFETY_ENVELOPE_ZH,
        "写法示例（通用演示，仅演示语法）：\n" + (fewshot_block() + ("\n\n" + fewshot_block(FEWSHOT_V2_EXTRA) if v2 else "")),
        "硬性要求：\n"
        "1) 只写安全局部逻辑：优先用模板给出的参数名与结构，单文件不超过 60 行；\n"
        "2) 角度一律写成带小数点的值（如 15.0 表示 15 度），阈值不要写超出 30..150 度的范围；\n"
        "3) 所有分支结束后栈必须平衡，每个变量先 var 声明；\n"
        "4) 输出 ```slir 围栏内的完整程序。",
    ]
    if repair_feedback:
        parts.append("上一轮生成存在问题，请针对性修复后重新输出完整程序：\n" + repair_feedback)
    return [{"role": "system", "content": SYSTEM_PROMPT_ZH}, {"role": "user", "content": "\n\n".join(parts)}]


def build_s3_messages(instruction: str, skeleton: str, templates: list[dict], *,
                      period_ms: int = PERIOD_MS_DEFAULT,
                      repair_feedback: str | None = None,
                      grammar_version: str = "v2") -> list[dict]:
    """S3：模板骨架混合——优先复用 L2 模板参数槽，L3 局部只填补丁。"""
    v2 = grammar_version != "v1"
    parts = [
        _instruction_block(instruction, period_ms),
        "已选定的模板骨架（请尽量保留其结构，只填充/修改局部）：\n```slir\n" + skeleton.strip() + "\n```",
        "同族模板的参数 schema（用于正确命名参数）：\n" + format_template_context(templates),
        SLIR_GRAMMAR_V2_ZH if v2 else SLIR_GRAMMAR_ZH,
        SAFETY_ENVELOPE_ZH,
        "硬性要求：输出完整可编译程序（骨架+你的局部补丁），```slir 围栏包裹；"
        "不要删除骨架里的 task/period 行；不要引入新的未声明变量。",
    ]
    if repair_feedback:
        parts.append("上一轮问题（请修复）：\n" + repair_feedback)
    return [{"role": "system", "content": SYSTEM_PROMPT_ZH}, {"role": "user", "content": "\n\n".join(parts)}]


def build_l2_messages(instruction: str, templates: list[dict], *,
                      period_ms: int = PERIOD_MS_DEFAULT,
                      repair_feedback: str | None = None) -> list[dict]:
    """L2：只输出 ``{"template_id": ..., "params": {...}}`` JSON。"""
    parts = [
        _instruction_block(instruction, period_ms),
        "可选模板（按相似度排序，只能从中选一个 template_id）：\n" + format_template_context(templates),
        "请只输出一个 JSON 对象，形如：\n"
        '{"template_id": <整数 id>, "params": {<按该模板 schema 填写的参数>}}\n'
        "要求：\n"
        "1) 参数名必须与所选模板 schema 的 properties 完全一致，不要发明新参数；\n"
        "2) 数值必须在 schema 的 minimum/maximum 范围内；角度参数单位是 0.01°（15.0 度写成 1500）；\n"
        "3) 不要输出任何解释文字，只输出 JSON。",
    ]
    if repair_feedback:
        parts.append("上一轮参数/模板不合法，请修复：\n" + repair_feedback)
    return [
        {"role": "system", "content": "你是 TrustLogic 的模板参数生成器。只输出严格 JSON，不要输出解释。"},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


def build_ast_messages(instruction: str, templates: list[dict], *,
                       period_ms: int = PERIOD_MS_DEFAULT,
                       repair_feedback: str | None = None) -> list[dict]:
    """L3 的 AST JSON 模式（``output_format="ast"``）：要求输出 JSON AST，而非文本 SLIR。"""
    ast_schema = {
        "task": "string",
        "period_ms": "int",
        "vars": [{"name": "ident", "init": "int"}],
        "body": [
            {"op": "set", "var": "ident", "expr": "<expr>"},
            {"op": "write", "cap": "servo1|servo2|led_on|led_blink|alarm", "expr": "<expr>"},
            {"op": "if", "cond": "<expr>", "then": ["<stmt>"], "else": ["<stmt>"]},
            {"op": "repeat", "times": "int 1..16", "body": ["<stmt>"]},
            {"op": "wait", "ms": "int 20..5000"},
            {"op": "emit", "event": "int 0..63"},
            {"op": "stop"},
            {"op": "set_tilt_warn", "expr": "<expr>"},
        ],
        "expr": [
            {"num": "int 或最多2位小数的数"},
            {"var": "ident"},
            {"call": "pitch|roll|acc|gyro|lux|uptime_ms|btn0|btn1|mpu_ok|mpu_stale|lux_ok"},
            {"bin": "+ - * / % < <= > >= == != and or", "l": "<expr>", "r": "<expr>"},
            {"un": "- 或 not", "e": "<expr>"},
        ],
    }
    parts = [
        _instruction_block(instruction, period_ms),
        "可参考的专家模板：\n" + format_template_context(templates),
        "请输出符合下面结构的 **JSON AST 对象**（不要输出文本 SLIR）：\n"
        + json.dumps(ast_schema, ensure_ascii=False, indent=1)[:1800],
        "硬性要求：只允许上述 op/expr 键；角度数值用 0.01° 单位（15.0 度写 1500）；不要输出解释文字。",
    ]
    if repair_feedback:
        parts.append("上一轮 AST 编译失败，请修复：\n" + repair_feedback)
    return [
        {"role": "system", "content": "你是 TrustLogic 的 SLIR AST 生成器。只输出严格 JSON 对象，不要输出解释。"},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


def build_repair_feedback(*, compile_errors: list[dict] | None = None,
                          compile_feedback_zh: str | None = None,
                          sim_reason_zh: str | None = None,
                          oracle_reason_zh: str | None = None) -> str:
    """把编译/仿真/语义错误汇总成可直接塞回 LLM 的中文修复提示。"""
    chunks: list[str] = []
    if compile_feedback_zh:
        chunks.append("【编译错误】\n" + compile_feedback_zh.strip())
    elif compile_errors:
        lines = []
        for err in compile_errors[:8]:
            lines.append(f"- 第 {err.get('line', '?')} 行第 {err.get('col', '?')} 列 [{err.get('code', '?')}]: "
                         f"{err.get('message', '')}")
        chunks.append("【编译错误】\n" + "\n".join(lines))
    if sim_reason_zh:
        chunks.append("【仿真预检未通过】\n" + sim_reason_zh.strip())
    if oracle_reason_zh:
        chunks.append("【语义行为不符】\n" + oracle_reason_zh.strip())
    if not chunks:
        return "上一轮生成未通过验证，请检查语法、变量声明、角度单位（0.01°）后重新输出完整程序。"
    return "\n\n".join(chunks)


# ---------------------------------------------------------------------------
# L0 / L1 C 代码 prompt
# ---------------------------------------------------------------------------

def build_l0_c_messages(instruction: str, *, period_ms: int = PERIOD_MS_DEFAULT,
                        repair_feedback: str | None = None) -> list[dict]:
    """L0：自由 C，生成完整 ``user_hook.c``（两个函数，不限复杂逻辑但禁危险操作）。"""
    parts = [
        f"用户需求：\n\"\"\"{instruction.strip()}\"\"\"\n\n控制周期 {int(period_ms)} ms。",
        "固定头文件契约（只能实现这两个函数，不要改签名）：\n```c\n" + USER_HOOK_H_ZH + "\n```",
        USER_HOOK_SAFETY_ZH,
        "要求：\n"
        "1) 只输出一个 ```c 围栏内的完整 user_hook.c（含必要 #include \"user_hook.h\" 与 stdint 使用）；\n"
        "2) 允许文件作用域 static 变量保存状态，但必须在 user_hook_reset() 里复位；\n"
        "3) 角度单位 0.01°，中位 9000，物理范围 3000..15000；\n"
        "4) 每次调用必须返回，可用 in->tick_ms 做非阻塞计时，禁止忙等。",
    ]
    if repair_feedback:
        parts.append("上一轮代码问题（请修复）：\n" + repair_feedback)
    return [
        {"role": "system", "content": "你是嵌入式 C 代码生成器，为 STM32 控制回调写安全、可读、每拍返回的实现。"},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


def build_l1_c_messages(instruction: str, template_c: str, *,
                        period_ms: int = PERIOD_MS_DEFAULT,
                        repair_feedback: str | None = None) -> list[dict]:
    """L1：模板注入，只输出 ``user_hook_tick`` 函数体片段（不含函数签名）。"""
    parts = [
        f"用户需求：\n\"\"\"{instruction.strip()}\"\"\"\n\n控制周期 {int(period_ms)} ms。",
        "框架模板（用户片段将原样嵌入 USER_LOGIC_BEGIN 与 USER_LOGIC_END 之间）：\n```c\n"
        + template_c.strip() + "\n```",
        "固定接口与字段含义：\n```c\n" + USER_HOOK_H_ZH + "\n```",
        USER_HOOK_SAFETY_ZH,
        "要求：\n"
        "1) 只输出**函数体片段**（会被放进 user_hook_tick 的 { } 内），不要输出函数签名、不要输出 #include；\n"
        "2) 只能使用模板里已声明的变量名与 in/out/now_ms 参数，可声明简单局部变量；\n"
        "3) 不要声明 static 变量（状态请用模板已提供的变量），不要写 while/for 循环；\n"
        "4) 输出 ```c 围栏包裹的片段即可。",
    ]
    if repair_feedback:
        parts.append("上一轮片段问题（请修复）：\n" + repair_feedback)
    return [
        {"role": "system", "content": "你是嵌入式 C 代码生成器，只在给定模板的注入点内写局部逻辑。"},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


# ---------------------------------------------------------------------------
# 防泄漏
# ---------------------------------------------------------------------------

def prompt_view_of_task(task: dict | None) -> dict:
    """只返回可安全喂给 LLM 的任务视图（优先用 datasets.oracles.task_to_prompt_view）。"""
    if not task:
        return {}
    try:  # 优先复用数据集侧的防泄漏实现
        from datasets.oracles import task_to_prompt_view  # type: ignore
        view = task_to_prompt_view(task)
        if isinstance(view, dict) and "instruction" in view:
            return {"instruction": view["instruction"],
                    "period_ms": view.get("period_ms", PERIOD_MS_DEFAULT)}
    except Exception:
        pass
    return {"instruction": str(task.get("instruction", "")),
            "period_ms": int(task.get("period_ms", PERIOD_MS_DEFAULT))}


def leak_tokens_for_task(task: dict | None) -> list[str]:
    """收集**绝不能出现在 prompt 里**的字符串（oracle 判据、参考答案、params 值）。"""
    if not task:
        return []
    tokens: set[str] = set()
    for key in ("params", "oracle", "reference_slir", "slir", "expected", "answer",
                "fewshot", "demo", "gold"):
        value = task.get(key)
        if value is None:
            continue
        if isinstance(value, str):
            if len(value.strip()) >= 3:
                tokens.add(value.strip())
        elif isinstance(value, (int, float)):
            tokens.add(str(value))
        elif isinstance(value, (dict, list)):
            tokens.add(json.dumps(value, ensure_ascii=False, sort_keys=True))
            if isinstance(value, dict):
                for sub in value.values():
                    if isinstance(sub, str) and len(sub.strip()) >= 4:
                        tokens.add(sub.strip())
    # oracle 里常见的阈值字符串（避免整数 token 误伤普通数字，只收 >=3 字符的）
    return sorted((t for t in tokens if len(t) >= 3), key=len, reverse=True)


def _public_prompt_text() -> str:
    return "\n".join([SLIR_GRAMMAR_ZH, SLIR_GRAMMAR_V2_ZH, SAFETY_ENVELOPE_ZH, SYSTEM_PROMPT_ZH,
                      fewshot_block(), fewshot_block(FEWSHOT_V2_EXTRA)])


def check_prompt_no_leak(prompt_text: str, task: dict | None) -> list[str]:
    """返回 prompt 中命中的真实泄漏 token 列表；空列表表示无泄漏。

    Tokens that already occur verbatim in the public SLIR grammar / safety envelope /
    system prompt (e.g. public input names like ``btn0``/``btn1`` that also appear in
    ``task['params']``) carry zero answer information and are not counted as leaks.
    """
    hits = []
    pub = _public_prompt_text()
    for token in leak_tokens_for_task(task):
        if token and token in prompt_text and token not in pub:
            hits.append(token)
    return hits


def messages_text(messages: list[dict]) -> str:
    """把 messages 拼成纯文本（用于泄漏检查与日志摘要）。"""
    parts = []
    for msg in messages or []:
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif content is not None:
            parts.append(json.dumps(content, ensure_ascii=False))
    return "\n".join(parts)


def assert_messages_no_leak(messages: list[dict], task: dict | None) -> None:
    """若不慎把答案塞进 prompt，直接抛异常（流水线里作为硬断言）。"""
    hits = check_prompt_no_leak(messages_text(messages), task)
    if hits:
        raise RuntimeError(f"检测到 prompt 泄漏任务答案：{hits[:3]}")

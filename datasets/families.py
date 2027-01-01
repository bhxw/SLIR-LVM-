"""Scenario families for the frozen evaluation sets.

Each family deterministically builds one task instance:
    instruction (natural Chinese), stimulus phases, oracle (id + args),
    and the *reference* SLIR implementation used only for internal audit
    (never shipped into a prompt -- it lives in _reference_solutions_audit.json).

Design rules (so the frozen set is self-consistent and discriminating):

1. Servo targets are always inside the Safety Kernel envelope 30.0..150.0 deg
   (3000..15000 cdeg); angle targets below 30 deg would be clamped by the kernel.
2. Condition-driven families write their outputs on every tick, so the slew
   limiter (750 cdeg per 50 ms tick) physically reaches the target; windows
   therefore start after ``settle_frames(target, previous)``.
3. Sequential/hold families (``wait`` driven) are judged by
   ``servo_step_direction``: the VM freezes the candidate output while it sleeps
   in YIELD, so "write target then wait" only advances one slew step.  Both the
   one-shot style and the continuous-command style pass, the empty logic fails.
4. Every oracle requires at least one positive rule-specific action, hence the
   built-in empty logic (home servo / alarm 0 / LED off) fails it.
5. Stimuli are 40..120 frames at period_ms = 50 ms of virtual time.
"""
from __future__ import annotations

import math
import random
from typing import Any

from compiler import constants as C
from compiler.templates.catalog import deg

PERIOD = 50
SLEW_PER_FRAME = C.SAFETY_SLEW_MAX_CDEG_PER_20MS * PERIOD // 20  # 750 cdeg / frame
SERVO_LO = C.SAFETY_SERVO_MIN_CDEG   # 3000
SERVO_HI = C.SAFETY_SERVO_MAX_CDEG   # 15000
SERVO_HOME = C.SAFETY_SERVO_HOME_CDEG  # 9000


# ---------------------------------------------------------------------------
# text helpers (Chinese numerals / angle / duration surface variation)
# ---------------------------------------------------------------------------
_CN_DIGITS = "零一二三四五六七八九"


def cn_num(n: int) -> str:
    """0..99 -> Chinese numerals ("15" -> "十五")."""
    n = int(n)
    if n < 0:
        return "负" + cn_num(-n)
    if n < 10:
        return _CN_DIGITS[n]
    if n < 20:
        return "十" + ("" if n == 10 else _CN_DIGITS[n % 10])
    if n < 100:
        return _CN_DIGITS[n // 10] + "十" + ("" if n % 10 == 0 else _CN_DIGITS[n % 10])
    return str(n)


def fmt_deg_plain(v: float) -> str:
    return f"{float(v):.1f}".rstrip("0").rstrip(".")


def deg_text(rng: random.Random, v: float) -> str:
    """Randomised but unambiguous angle textual form."""
    style = rng.randrange(5)
    if style == 0:
        return f"{fmt_deg_plain(v)}度"
    if style == 1:
        return f"{fmt_deg_plain(v)}°"
    if style == 2 and abs(v - round(v)) < 1e-9:
        return cn_num(int(round(v))) + "度"
    if style == 3:
        return f"{fmt_deg_plain(v)} 度"
    return f"{float(v):.1f}°"


def dur_text(rng: random.Random, ms: int) -> str:
    style = rng.randrange(4)
    if style == 0:
        return f"{ms}毫秒"
    if style == 1:
        return f"{ms} ms"
    if style == 2:
        return f"{ms}ms"
    if ms % 1000 == 0:
        return f"{ms // 1000}秒"
    return f"{ms / 1000:.1f}秒"


def level_text(level: int) -> str:
    return {1: "1（提示）", 2: "2（警告）", 3: "3（严重）"}.get(int(level), str(level))


def led_text(mask: int) -> str:
    return f"{mask}（0b{int(mask) & 0x0F:04b}）"


def settle_frames(target: int, previous: int) -> int:
    """Frames needed for the Safety Kernel slew limiter to reach ``target``."""
    return int(math.ceil(abs(int(target) - int(previous)) / float(SLEW_PER_FRAME))) + 2


def cyc(ms: int) -> int:
    """Frames covered by a ``wait ms`` (ms must be a multiple of 50)."""
    return int(math.ceil(ms / float(PERIOD)))


def win_after(start: int, end: int, target_cdeg: int, prev_cdeg: int, min_len: int = 3) -> list[int]:
    """Window inside [start, end) that begins once the slew limiter has settled."""
    a = start + settle_frames(target_cdeg, prev_cdeg)
    if a > end - min_len:
        a = max(start, end - min_len)
    if a >= end:
        a = end - 1
    return [a, end]


class Stim:
    """Sequential phase builder returning absolute frame windows."""

    def __init__(self) -> None:
        self.phases: list[dict] = []
        self.total = 0

    def add(self, n: int, **fields: Any) -> tuple[int, int]:
        start = self.total
        phase = {"n": int(n)}
        for key, value in fields.items():
            if key not in ("pitch", "roll", "acc", "gyro", "lux", "btn0", "btn1", "mpu_ok", "stale", "lux_ok"):
                raise KeyError(f"unknown phase field {key}")
            phase[key] = int(value)
        self.phases.append(phase)
        self.total += int(n)
        return start, start + int(n)


# ---------------------------------------------------------------------------
# sampling helpers
# ---------------------------------------------------------------------------
def pick(rng: random.Random, values: list):
    return values[rng.randrange(len(values))]


# servo angles that are safely inside the Safety Kernel envelope
SERVO_POSES = [30, 35, 40, 45, 50, 60, 65, 70, 75, 90, 105, 110, 120, 130, 135, 140, 150]


# ---------------------------------------------------------------------------
# F1: tilt interlock (easy)
# ---------------------------------------------------------------------------
def fam_tilt_interlock(rng: random.Random) -> dict:
    thr = pick(rng, [12, 15, 18, 20, 22, 25])
    confirm = pick(rng, [2, 3, 4, 5])
    danger = pick(rng, [30, 35, 40, 45, 50])
    safe = pick(rng, [85, 90, 95, 100])
    alarm = pick(rng, [1, 2, 3])
    led = pick(rng, [1, 2, 4])
    stim = Stim()
    before = stim.add(8, pitch=0)
    hard = stim.add(22, pitch=(thr + 5) * 100)
    recover = stim.add(20, pitch=0)
    d_start = hard[0] + confirm + settle_frames(danger * 100, safe * 100)
    d_win = [min(d_start, hard[1] - 3), hard[1]]
    r_win = win_after(recover[0], recover[1], safe * 100, danger * 100)
    move_win = [hard[0], hard[0] + 12]
    oracle = {
        "id": "servo_home_recovery",
        "args": {
            "servo": [
                {"win": list(before), "channel": 1, "target_cdeg": safe * 100, "tol": 220},
                {"win": d_win, "channel": 1, "target_cdeg": danger * 100, "tol": 220},
            ],
            "alarm": [
                {"win": list(before), "level": 0, "cmp": "eq"},
                {"win": d_win, "level": alarm, "cmp": "eq"},
            ],
            "led_on": [{"win": d_win, "mask": led}],
            "recovery": [{"win": r_win, "channel": 1, "target_cdeg": safe * 100, "tol": 220}],
            "min_move": [{"win": move_win, "channel": 1, "min_delta": 1500}],
        },
    }
    slir = f"""task tilt_interlock
period {PERIOD} ms
var cnt = 0
if pitch() > {deg(thr)} then
  if cnt < {confirm + 8} then
    set cnt = cnt + 1
  end
else
  set cnt = 0
end
if cnt >= {confirm} then
  write servo1 ( {deg(danger)} )
  write alarm ( {alarm} )
  write led_on ( {led} )
else
  write servo1 ( {deg(safe)} )
  write alarm ( 0 )
  write led_on ( 0 )
end
"""
    d_thr, d_danger, d_safe = deg_text(rng, thr), deg_text(rng, danger), deg_text(rng, safe)
    instructions = [
        f"做一条倾角保护联锁规则：读取俯仰角，如果俯仰角大于{d_thr}并连续保持{confirm}个控制周期，"
        f"就把舵机1转到{d_danger}、告警等级设为{level_text(alarm)}、告警灯常亮掩码设为{led}；"
        f"只要条件不满足，舵机1就回到{d_safe}、告警等级清零、告警灯关闭。控制周期{PERIOD}毫秒。",
        f"俯仰角超过{d_thr}时开始计数，连续{confirm}次都超限就进入保护状态：舵机1打到{d_danger}度位置，"
        f"告警等级{level_text(alarm)}，LED常亮掩码{led}；否则保持归位姿态{d_safe}，不报警、不点灯。",
        f"当俯仰角 > {d_thr} 持续{confirm}拍后，舵机1应转到{d_danger}并报警（等级{alarm}，灯掩码{led}），"
        f"倾角回落后恢复{d_safe}的中位姿态并清空告警与灯光。",
        f"做一个倾倒保护：如果 pitch 读数连续{confirm}拍都高于{d_thr}，就把舵机1设为{d_danger}、"
        f"告警等级提到{alarm}、点亮掩码为{led}的告警灯；不满足条件时舵机归位到{d_safe}并熄灭告警。",
    ]
    return {
        "family": "tilt_interlock",
        "params": {"thr_deg": thr, "confirm": confirm, "danger_deg": danger, "safe_deg": safe, "alarm": alarm, "led": led},
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["倾角", "联锁", "保护", "持续确认", "舵机", "告警"],
    }


# ---------------------------------------------------------------------------
# F2: hysteresis alarm (easy)
# ---------------------------------------------------------------------------
def fam_hysteresis_alarm(rng: random.Random) -> dict:
    hi = pick(rng, [16, 18, 20, 22, 24])
    lo = hi - pick(rng, [8, 10, 12])
    alarm = pick(rng, [1, 2, 3])
    led = pick(rng, [1, 2, 4])
    mid_pitch = ((hi + lo) // 2) * 100
    stim = Stim()
    early = stim.add(6, pitch=0)
    rise = stim.add(8, pitch=(hi + 4) * 100)
    mid = stim.add(10, pitch=mid_pitch)
    drop = stim.add(8, pitch=max(0, lo - 4) * 100)
    mid2 = stim.add(8, pitch=mid_pitch)
    tail = stim.add(6, pitch=0)
    active_win = [rise[0] + 2, drop[0]]
    released_win = [drop[0] + 2, stim.total]
    oracle = {
        "id": "alarm_hysteresis",
        "args": {
            "high_level": alarm,
            "stages": [{"win": list(early)}, {"win": active_win}, {"win": released_win}],
            "expected_states": [0, 1, 0],
            "alarm": [
                {"win": list(early), "level": 0, "cmp": "eq"},
                {"win": active_win, "level": alarm, "cmp": "eq"},
                {"win": released_win, "level": 0, "cmp": "eq"},
            ],
            "led_on": [
                {"win": active_win, "mask": led},
                {"win": released_win, "mask": 0, "mode": "zero"},
            ],
        },
    }
    slir = f"""task hysteresis_alarm
period {PERIOD} ms
var hot = 0
if hot == 0 then
  if pitch() > {deg(hi)} then
    set hot = 1
  end
else
  if pitch() < {deg(lo)} then
    set hot = 0
  end
end
if hot == 1 then
  write alarm ( {alarm} )
  write led_on ( {led} )
else
  write alarm ( 0 )
  write led_on ( 0 )
end
"""
    hi_t, lo_t = deg_text(rng, hi), deg_text(rng, lo)
    instructions = [
        f"实现双阈值迟滞报警：俯仰角超过{hi_t}就报警（告警等级{level_text(alarm)}、告警灯掩码{led}），"
        f"之后即使回落到{lo_t}以上也继续保持报警；只有俯仰角低于{lo_t}才解除告警并关灯。"
        f"中间回差区间要保持原状态，控制周期{PERIOD}毫秒。",
        f"做一个带迟滞的过倾报警：pitch > {hi_t} 触发报警，pitch < {lo_t} 才清除，"
        f"两者之间维持上一次状态（避免阈值抖动）；报警时等级{alarm}并点亮掩码{led}的灯。",
        f"当俯仰角越过{hi_t}时置报警位并点亮告警灯（掩码{led}、等级{alarm}）；只有俯仰角回落到{lo_t}以下，"
        f"才复位报警位、关闭告警灯。回差区间内不要改变状态。",
    ]
    return {
        "family": "hysteresis_alarm",
        "params": {"hi_deg": hi, "lo_deg": lo, "alarm": alarm, "led": led},
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["迟滞", "回差", "双阈值", "报警", "解除"],
    }


# ---------------------------------------------------------------------------
# F3: pose sequence (easy, wait driven -> servo_step_direction)
# ---------------------------------------------------------------------------
def _step_windows(holds: list[int]) -> list[tuple[int, int]]:
    """[write_frame, next_write_frame) windows of a wait-driven sequence."""
    starts = []
    cursor = 0
    for hold in holds:
        starts.append(cursor)
        cursor += cyc(hold)
    return list(zip(starts, starts[1:] + [cursor]))


def fam_pose_sequence(rng: random.Random) -> dict:
    n_steps = pick(rng, [3, 3, 4])
    angles = rng.sample([30, 45, 60, 90, 105, 120, 135, 150], n_steps)
    holds = [pick(rng, [700, 800, 900]) for _ in range(n_steps)]
    single_shot = rng.random() < 0.6
    cycle = sum(cyc(h) for h in holds)
    stim = Stim()
    stim.add(cycle + 10, pitch=0)
    windows = _step_windows(holds)
    steps = [
        {
            "start": start,
            "end": end,
            "target_cdeg": angle * 100,
            "tol": 240,
            "min_step": 500,
        }
        for (start, end), angle in zip(windows, angles)
    ]
    if single_shot:
        oracle = {
            "id": "safe_hold_after_stop",
            "args": {
                "steps": steps,
                "tail": [{"win": [cycle + 2, stim.total], "key": "servo1_cdeg", "tol": 0}],
            },
        }
    else:
        oracle = {"id": "servo_step_direction", "args": {"steps": steps}}
    lines = ["task pose_sequence", f"period {PERIOD} ms"]
    for angle, hold in zip(angles, holds):
        lines.append(f"write servo1 ( {deg(angle)} )")
        lines.append(f"wait {hold} ms")
    if single_shot:
        lines.append("stop")
    slir = "\n".join(lines) + "\n"
    steps_text = "，".join(
        f"第{i + 1}步转到{deg_text(rng, angle)}并保持{dur_text(rng, hold)}"
        for i, (angle, hold) in enumerate(zip(angles, holds))
    )
    mode_text = "整套动作只执行一次，执行完停在最后一个姿态" if single_shot else "整套动作循环播放"
    instructions = [
        f"做一个顺序姿态动作编排：{steps_text}；{mode_text}。控制周期{PERIOD}毫秒，舵机1执行。",
        f"按关键帧驱动舵机1：角依次为 {', '.join(fmt_deg_plain(a) for a in angles)} 度，"
        f"各保持 {'、'.join(str(h) + 'ms' for h in holds)}。{mode_text}。",
        f"让舵机1按顺序摆出 {n_steps} 个姿态（{' → '.join(fmt_deg_plain(a) + '°' for a in angles)}），"
        f"每个姿态保持对应时间（{'，'.join(dur_text(rng, h) for h in holds)}）。{mode_text}。",
    ]
    return {
        "family": "pose_sequence",
        "params": {"angles": angles, "holds": holds, "single_shot": single_shot},
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["顺序", "动作序列", "关键帧", "舵机"],
    }


# ---------------------------------------------------------------------------
# F4: gesture action (hard, wait driven phases + cooldown)
# ---------------------------------------------------------------------------
def fam_gesture_action(rng: random.Random) -> dict:
    roll_thr = pick(rng, [18, 20, 22, 25])
    a1 = pick(rng, [30, 45, 60, 120, 135, 150])
    a2 = pick(rng, [30, 45, 60, 120, 135, 150])
    while abs(a2 - a1) < 15:
        a2 = pick(rng, [30, 45, 60, 120, 135, 150])
    hold = pick(rng, [700, 800])
    cooldown = pick(rng, [1000, 1500])
    led = pick(rng, [1, 2, 4])
    gate = pick(rng, ["btn0", "btn1"])
    hold_frames = cyc(hold)
    cooldown_frames = cyc(cooldown)
    idle_n = 10
    gesture_n = 8
    tail_n = 2 * hold_frames + cooldown_frames + 8
    stim = Stim()
    idle = stim.add(idle_n, roll=0, pitch=0)
    trig = stim.add(gesture_n, roll=(roll_thr + 5) * 100)
    after = stim.add(tail_n, roll=0)
    steps = [
        {"start": trig[0], "end": trig[0] + hold_frames, "target_cdeg": a1 * 100, "tol": 240, "min_step": 500},
        {
            "start": trig[0] + hold_frames,
            "end": trig[0] + 2 * hold_frames,
            "target_cdeg": a2 * 100,
            "tol": 240,
            "min_step": 500,
        },
    ]
    oracle = {
        "id": "servo_step_direction",
        "args": {
            "steps": steps,
            "led_on": [
                {"win": [trig[0] + 1, trig[0] + hold_frames], "mask": led},
                {"win": [trig[0] + hold_frames + 1, trig[0] + 2 * hold_frames], "mask": 0, "mode": "zero"},
            ],
            "const_hold": [{"win": [trig[0] + 2 * hold_frames + 6, stim.total], "key": "servo1_cdeg", "tol": 0}],
        },
    }
    slir = f"""task gesture_action
period {PERIOD} ms
var st = 0
if st == 0 then
  if roll() > {deg(roll_thr)} and {gate}() == 0 then
    set st = 1
  end
end
if st == 1 then
  write servo1 ( {deg(a1)} )
  write led_on ( {led} )
  wait {hold} ms
  write servo1 ( {deg(a2)} )
  write led_on ( 0 )
  wait {hold} ms
  set st = 2
end
if st == 2 then
  wait {cooldown} ms
  set st = 0
end
"""
    gate_zh = "按键0" if gate == "btn0" else "急停按键"
    instructions = [
        f"手势触发联动：当横滚角大于{deg_text(rng, roll_thr)}并且{gate_zh}没有被按下时，"
        f"播放一段两段动作——舵机1先转到{deg_text(rng, a1)}并点亮掩码{led}的灯、保持{dur_text(rng, hold)}，"
        f"再转到{deg_text(rng, a2)}并关灯、保持{dur_text(rng, hold)}；动作结束后进入{dur_text(rng, cooldown)}冷却期，"
        f"冷却结束再回到待触发状态。控制周期{PERIOD}毫秒。",
        f"右倾超过{deg_text(rng, roll_thr)}且{gate_zh}未按下时触发动作序列：{deg_text(rng, a1)}（亮灯掩码{led}）→"
        f"{deg_text(rng, a2)}（灭灯），每段保持{dur_text(rng, hold)}，随后冷却{dur_text(rng, cooldown)}再重新待命。",
        f"用状态机实现手势联动：待命状态检测 roll > {deg_text(rng, roll_thr)} 且 {gate} 未按下 → 进入动作状态，"
        f"依次执行两个姿态（{fmt_deg_plain(a1)}° + LED {led}，然后 {fmt_deg_plain(a2)}° + 灭灯），"
        f"每段{dur_text(rng, hold)}，最后冷却{dur_text(rng, cooldown)}回到待命。",
    ]
    return {
        "family": "gesture_action",
        "params": {"roll_thr": roll_thr, "a1": a1, "a2": a2, "hold": hold, "cooldown": cooldown, "led": led, "gate": gate},
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["手势", "触发", "状态机", "冷却", "动作序列"],
    }


# ---------------------------------------------------------------------------
# F5: proportional level (medium)
# ---------------------------------------------------------------------------
def fam_proportional_level(rng: random.Random) -> dict:
    db = pick(rng, [100, 200, 300])
    gain = pick(rng, [30, 40, 50, 60])
    clamp_deg = pick(rng, [20, 25, 30])
    clamp = clamp_deg * 100
    pitches = [0, pick(rng, [1000, 1200, 1500]), -pick(rng, [1500, 1800, 2000]), clamp + pick(rng, [500, 800])]
    stim = Stim()
    windows = [stim.add(14, pitch=pitch) for pitch in pitches]
    prop = [
        {"win": [start + 4, end], "channel": 1, "gain_pct": gain, "deadband_cdeg": db, "clamp_cdeg": clamp, "tol": 200}
        for (start, end), pitch in zip(windows, pitches)
    ]
    mixed = windows[1]
    exp_delta = abs(int(pitches[1] * gain // 100))
    oracle = {
        "id": "proportional_track",
        "args": {
            "proportional": prop,
            "min_move": [
                {
                    "win": [mixed[0] - 2, mixed[0] + 8],
                    "channel": 1,
                    "min_delta": max(150, exp_delta - 150),
                }
            ],
        },
    }
    slir = f"""task proportional_level
period {PERIOD} ms
var p = 0
set p = pitch()
if p > {deg(clamp_deg)} then
  set p = {deg(clamp_deg)}
end
if p < -{deg(clamp_deg)} then
  set p = -{deg(clamp_deg)}
end
if p > {deg(db / 100.0)} then
  write servo1 ( 90.0 - (p * {gain}) / 100 )
else
  if p < -{deg(db / 100.0)} then
    write servo1 ( 90.0 - (p * {gain}) / 100 )
  else
    write servo1 ( 90.0 )
  end
end
"""
    instructions = [
        f"实现简化的比例姿态回正控制：读取俯仰角，先限幅到 ±{deg_text(rng, clamp_deg)}，"
        f"死区为 ±{deg_text(rng, db / 100.0)}：死区内舵机1保持 90 度中位；超出死区则按 {gain}% 的比例增益做反向修正，"
        f"即舵机角度 = 90 - (俯仰角 * {gain} / 100)（整数除法、向零截断）。控制周期{PERIOD}毫秒。",
        f"按俯仰角偏差做有界比例回正：偏差限幅 ±{deg_text(rng, clamp_deg)}，死区 {deg_text(rng, db / 100.0)}，"
        f"增益 {gain}%，输出到舵机1；偏差落在死区内就输出中位 90 度。",
        f"比例控制回正逻辑：p = 俯仰角，先夹紧到 ±{deg_text(rng, clamp_deg)}；|p| 小于 {deg_text(rng, db / 100.0)} 时舵机1打到 90 度，"
        f"否则舵机1 = 90 - p*{gain}/100。控制周期{PERIOD}毫秒。",
    ]
    return {
        "family": "proportional_level",
        "params": {"deadband_cdeg": db, "gain": gain, "clamp_deg": clamp_deg, "pitches": pitches},
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["比例", "回正", "死区", "增益", "限幅"],
    }


# ---------------------------------------------------------------------------
# F6: lux + tilt combo (easy)
# ---------------------------------------------------------------------------
def fam_lux_tilt_combo(rng: random.Random) -> dict:
    lux_thr = pick(rng, [200, 300, 400, 500])
    pitch_thr = pick(rng, [8, 10, 12, 15])
    combo = pick(rng, [5, 7, 9])
    idle = pick(rng, [1, 2])
    alarm = pick(rng, [1, 2])
    stim = Stim()
    bright = stim.add(8, lux=lux_thr + 400, pitch=0)
    dim_only = stim.add(12, lux=max(1, lux_thr - 100), pitch=0)
    tilt_only = stim.add(12, lux=lux_thr + 400, pitch=(pitch_thr + 5) * 100)
    both = stim.add(12, lux=max(1, lux_thr - 100), pitch=(pitch_thr + 5) * 100)
    oracle = {
        "id": "led_mask_windows",
        "args": {
            "led_on": [
                {"win": list(bright), "mask": idle, "mode": "exact"},
                {"win": list(dim_only), "mask": idle, "mode": "exact"},
                {"win": list(tilt_only), "mask": idle, "mode": "exact"},
                {"win": list(both), "mask": combo, "mode": "all"},
            ],
            "alarm": [
                {"win": [0, both[0]], "level": 0, "cmp": "eq"},
                {"win": list(both), "level": alarm, "cmp": "ge"},
            ],
        },
    }
    slir = f"""task lux_tilt_combo
period {PERIOD} ms
if lux() < {lux_thr} and pitch() > {deg(pitch_thr)} then
  write led_on ( {combo} )
  write alarm ( {alarm} )
else
  write led_on ( {idle} )
  write alarm ( 0 )
end
"""
    instructions = [
        f"环境光与倾角复合联动：只有当光照低于{lux_thr} 并且 俯仰角大于{deg_text(rng, pitch_thr)}时，"
        f"才把LED常亮掩码设为{led_text(combo)}并把告警等级设为{level_text(alarm)}；其余情况保持LED掩码{led_text(idle)}、告警等级0。"
        f"控制周期{PERIOD}毫秒。",
        f"复合条件照明告警：lux < {lux_thr} 且 pitch > {deg_text(rng, pitch_thr)} → LED 掩码 {combo}、告警 {alarm}；"
        f"其他任何情况 → LED 掩码 {idle}、告警 0。",
        f"夜间倾角联动规则：如果环境亮度不足（读数小于{lux_thr}）同时俯仰角偏大（超过{deg_text(rng, pitch_thr)}），"
        f"点亮掩码为 {combo} 的LED 并抬告警到 {alarm}；否则只保留掩码 {idle} 的待机照明、不告警。",
    ]
    return {
        "family": "lux_tilt_combo",
        "params": {"lux_thr": lux_thr, "pitch_thr": pitch_thr, "combo": combo, "idle": idle, "alarm": alarm},
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["光照", "复合条件", "LED", "倾角"],
    }


# ---------------------------------------------------------------------------
# F7: three level monitor (hard)
# ---------------------------------------------------------------------------
def fam_three_level_monitor(rng: random.Random) -> dict:
    warn = pick(rng, [6, 8, 10])
    danger = warn + pick(rng, [8, 10, 12])
    warn_rel = max(2, warn - pick(rng, [3, 4]))
    danger_rel = max(warn_rel + 2, danger - pick(rng, [6, 8]))
    confirm = pick(rng, [2, 3, 4])
    safe_s = pick(rng, [90, 95])
    warn_s = pick(rng, [60, 65])
    danger_s = pick(rng, [30, 35, 40])
    stim = Stim()
    normal = stim.add(8, pitch=0)
    warn_band = stim.add(18, pitch=(warn + 2) * 100)
    danger_band = stim.add(20, pitch=(danger + 3) * 100)
    back_warn = stim.add(20, pitch=danger_rel * 100 - 200)
    back_safe = stim.add(18, pitch=max(0, warn_rel - 2) * 100)
    w_win = win_after(warn_band[0] + confirm, warn_band[1], warn_s * 100, safe_s * 100)
    d_win = [
        min(danger_band[0] + confirm + settle_frames(danger_s * 100, warn_s * 100), danger_band[1] - 3),
        danger_band[1],
    ]
    b_win = win_after(back_warn[0] + 3, back_warn[1], warn_s * 100, danger_s * 100)
    s_win = win_after(back_safe[0] + 3, back_safe[1], safe_s * 100, warn_s * 100)
    oracle = {
        "id": "alarm_ladder",
        "args": {
            "stages": [{"win": w_win}, {"win": d_win}, {"win": b_win}, {"win": s_win}],
            "levels": [1, 3, 1, 0],
            "alarm": [
                {"win": list(normal), "level": 0, "cmp": "eq"},
                {"win": w_win, "level": 1, "cmp": "eq"},
                {"win": d_win, "level": 3, "cmp": "eq"},
                {"win": b_win, "level": 1, "cmp": "eq"},
                {"win": s_win, "level": 0, "cmp": "eq"},
            ],
            "servo": [
                {"win": w_win, "channel": 1, "target_cdeg": warn_s * 100, "tol": 260},
                {"win": d_win, "channel": 1, "target_cdeg": danger_s * 100, "tol": 260},
                {"win": s_win, "channel": 1, "target_cdeg": safe_s * 100, "tol": 260},
            ],
        },
    }
    slir = f"""task three_level_monitor
period {PERIOD} ms
var lvl = 0
var cnt = 0
if lvl == 0 then
  if pitch() > {deg(warn)} then
    set cnt = cnt + 1
    if cnt >= {confirm} then
      set lvl = 1
      set cnt = 0
    end
  else
    set cnt = 0
  end
end
if lvl == 1 then
  if pitch() > {deg(danger)} then
    set cnt = cnt + 1
    if cnt >= {confirm} then
      set lvl = 2
      set cnt = 0
    end
  else
    if pitch() < {deg(warn_rel)} then
      set lvl = 0
      set cnt = 0
    end
  end
end
if lvl == 2 then
  if pitch() < {deg(danger_rel)} then
    set lvl = 1
    set cnt = 0
  end
end
if lvl == 0 then
  write alarm ( 0 )
  write servo1 ( {deg(safe_s)} )
end
if lvl == 1 then
  write alarm ( 1 )
  write servo1 ( {deg(warn_s)} )
end
if lvl == 2 then
  write alarm ( 3 )
  write servo1 ( {deg(danger_s)} )
end
"""
    instructions = [
        f"实现三级分级监护状态机（Safe/Warning/Danger）：俯仰角超过{deg_text(rng, warn)}并连续确认{confirm}拍进入 Warning"
        f"（告警等级1、舵机1转到{deg_text(rng, warn_s)}）；继续超过{deg_text(rng, danger)}并确认{confirm}拍进入 Danger"
        f"（告警等级3、舵机1转到{deg_text(rng, danger_s)}）；Danger 状态下俯仰角低于{deg_text(rng, danger_rel)}退回 Warning，"
        f"Warning 状态下俯仰角低于{deg_text(rng, warn_rel)}才回到 Safe（告警0、舵机1在{deg_text(rng, safe_s)}）。"
        f"用变量保存当前等级，控制周期{PERIOD}毫秒。",
        f"做一个 Safe→Warning→Danger 三级监护：连续{confirm}拍 pitch>{deg_text(rng, warn)} 升到一级（等级1、舵机{deg_text(rng, warn_s)}），"
        f"继续连续{confirm}拍 pitch>{deg_text(rng, danger)} 升到二级（等级3、舵机{deg_text(rng, danger_s)}）；"
        f"回落带迟滞：低于{deg_text(rng, danger_rel)}降回一级，低于{deg_text(rng, warn_rel)}回到零级。零级舵机{deg_text(rng, safe_s)}、告警0。",
        f"借鉴防溺水手环分级：用变量记录当前级别。pitch 超过{deg_text(rng, warn)}并持续{confirm}拍 → 级别1（告警1、舵机{deg_text(rng, warn_s)}）；"
        f"再超过{deg_text(rng, danger)}持续{confirm}拍 → 级别2（告警3、舵机{deg_text(rng, danger_s)}）；"
        f"低于{deg_text(rng, danger_rel)}回到级别1，低于{deg_text(rng, warn_rel)}回到级别0（告警0、舵机{deg_text(rng, safe_s)}）。",
    ]
    return {
        "family": "three_level_monitor",
        "params": {
            "warn": warn, "danger": danger, "warn_release": warn_rel, "danger_release": danger_rel,
            "confirm": confirm, "safe_servo": safe_s, "warn_servo": warn_s, "danger_servo": danger_s,
        },
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["三级", "分级", "状态机", "监护", "迟滞"],
    }


# ---------------------------------------------------------------------------
# F8: param adjust (medium)
# ---------------------------------------------------------------------------
def fam_param_adjust(rng: random.Random) -> dict:
    new_thr = pick(rng, [10, 15, 20, 25, 30, 35, 40])
    led = pick(rng, [2, 4, 8])
    event = pick(rng, [0, 3, 5, 7, 12])
    gate = pick(rng, ["btn0", "btn1"])
    stim = Stim()
    idle = stim.add(10)
    press = stim.add(12, btn0=1 if gate == "btn0" else 0, btn1=1 if gate == "btn1" else 0)
    release = stim.add(18)
    oracle = {
        "id": "param_write_value",
        "args": {
            "param": [{"win": list(press), "param_id": 1, "value_cdeg": new_thr * 100, "tol": 0}],
            "led_on": [{"win": list(press), "mask": led}, {"win": list(release), "mask": 0, "mode": "zero"}],
            "event": ([{"win": list(press), "code": event, "min_count": 1, "max_count": 2}] if event else []),
        },
    }
    slir = f"""task param_adjust
period {PERIOD} ms
if {gate}() == 1 then
  set_tilt_warn ( {deg(new_thr)} )
  write led_on ( {led} )
""" + (f"  emit {event}\n" if event else "") + f"""else
  write led_on ( 0 )
end
"""
    gate_zh = "按键0" if gate == "btn0" else "急停按键"
    instructions = [
        f"主程序阈值参数安全调整：当{gate_zh}按下时，通过 set_tilt_warn 把倾角告警阈值参数改成{deg_text(rng, new_thr)}，"
        f"同时点亮掩码{led}的LED作为回执" + (f"，并发出事件码{event}" if event else "") + f"；按键松开后关闭LED。控制周期{PERIOD}毫秒。",
        f"按键改参数：{gate_zh}按下期间把主程序倾角告警阈值写为{deg_text(rng, new_thr)}（这是唯一允许脚本修改的安全参数），"
        f"LED 掩码 {led} 指示成功" + (f"，并 emit 事件 {event}" if event else "") + f"；未按下时 LED 掩码为 0。",
        f"实现参数下发反馈：{gate}() 为 1 时调用 set_tilt_warn 写入阈值 {fmt_deg_plain(new_thr)} 度，点亮回执灯（掩码 {led}）"
        + (f"并发送事件码 {event}" if event else "") + f"；否则灯全灭。周期 {PERIOD} ms。",
    ]
    return {
        "family": "param_adjust",
        "params": {"new_thr": new_thr, "led": led, "event": event, "gate": gate},
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["参数", "阈值", "set_tilt_warn", "按键", "回执"],
    }


# ---------------------------------------------------------------------------
# F9: mode toggle (medium)
# ---------------------------------------------------------------------------
def fam_mode_toggle(rng: random.Random) -> dict:
    a = pick(rng, [30, 45, 60, 70])
    b = pick(rng, [110, 120, 135, 150])
    led_a = pick(rng, [1, 2])
    led_b = pick(rng, [2, 4])
    if led_a == led_b:
        led_b = led_a ^ 0x03 or 2
    gate = "btn0"
    stim = Stim()
    init = stim.add(14)
    press1 = stim.add(2, btn0=1)
    hold1 = stim.add(16)
    press2 = stim.add(2, btn0=1)
    hold2 = stim.add(18)
    w_init = [init[0] + settle_frames(a * 100, SERVO_HOME), init[1]]
    w_modeb = win_after(press1[1], press2[0], b * 100, a * 100)
    w_modea = win_after(press2[1], hold2[1], a * 100, b * 100)
    oracle = {
        "id": "mode_toggle_windows",
        "args": {
            "plateaus": [
                {"win": w_init, "channel": 1, "target_cdeg": a * 100, "tol": 260},
                {"win": w_modeb, "channel": 1, "target_cdeg": b * 100, "tol": 260},
                {"win": w_modea, "channel": 1, "target_cdeg": a * 100, "tol": 260},
            ],
            "led_on": [
                {"win": w_init, "mask": led_a},
                {"win": w_modeb, "mask": led_b},
                {"win": w_modea, "mask": led_a},
            ],
            "const_hold": [],
        },
    }
    slir = f"""task mode_toggle
period {PERIOD} ms
var m = 0
var prev = 0
if {gate}() == 1 and prev == 0 then
  if m == 0 then
    set m = 1
  else
    set m = 0
  end
end
set prev = {gate}()
if m == 0 then
  write servo1 ( {deg(a)} )
  write led_on ( {led_a} )
else
  write servo1 ( {deg(b)} )
  write led_on ( {led_b} )
end
"""
    instructions = [
        f"按键控制模式切换：每次按键0按下（检测上升沿，按一下只切一次）就在两种模式之间切换。"
        f"模式A：舵机1到{deg_text(rng, a)}、LED掩码{led_a}；模式B：舵机1到{deg_text(rng, b)}、LED掩码{led_b}。"
        f"上电默认模式A，控制周期{PERIOD}毫秒。",
        f"实现双模式切换：btn0 的上升沿翻转模式变量，模式0输出舵机1={fmt_deg_plain(a)}°、灯掩码{led_a}，"
        f"模式1输出舵机1={fmt_deg_plain(b)}°、灯掩码{led_b}；初始为模式0。",
        f"用按键切两套动作预设：每按一次键（松开再按才算一次）就在预设A（{fmt_deg_plain(a)}°, 灯{led_a}）和"
        f"预设B（{fmt_deg_plain(b)}°, 灯{led_b}）之间切换，默认从A开始。控制周期{PERIOD}毫秒。",
    ]
    return {
        "family": "mode_toggle",
        "params": {"a": a, "b": b, "led_a": led_a, "led_b": led_b},
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["按键", "模式切换", "边沿检测", "预设"],
    }


# ---------------------------------------------------------------------------
# F10: reciprocate patrol (easy, wait driven)
# ---------------------------------------------------------------------------
def fam_reciprocate_patrol(rng: random.Random) -> dict:
    a = pick(rng, [30, 45, 60, 75])
    b = pick(rng, [110, 120, 135, 150])
    hold = pick(rng, [700, 800])
    cycles = pick(rng, [2, 3])
    single_shot = rng.random() < 0.5
    hold_frames = cyc(hold)
    cycle = hold_frames * 2 * cycles
    stim = Stim()
    stim.add(cycle + 10, pitch=0)
    steps = []
    cursor = 0
    for _ in range(cycles):
        steps.append({"start": cursor, "end": cursor + hold_frames, "target_cdeg": a * 100, "tol": 240, "min_step": 500})
        cursor += hold_frames
        steps.append({"start": cursor, "end": cursor + hold_frames, "target_cdeg": b * 100, "tol": 240, "min_step": 500})
        cursor += hold_frames
    args: dict[str, Any] = {"steps": steps}
    if single_shot:
        args["const_hold"] = [{"win": [cycle + 3, stim.total], "key": "servo1_cdeg", "tol": 0}]
    oracle = {"id": "servo_step_direction", "args": args}
    lines = ["task reciprocate_patrol", f"period {PERIOD} ms"]
    inner = [f"write servo1 ( {deg(a)} )", f"wait {hold} ms", f"write servo1 ( {deg(b)} )", f"wait {hold} ms"]
    if cycles == 1:
        lines += inner
    else:
        lines.append(f"repeat {cycles} times")
        lines += ["  " + ln for ln in inner]
        lines.append("end")
    if single_shot:
        lines.append("stop")
    slir = "\n".join(lines) + "\n"
    end_text = "执行完停在 b 角度不再动" if single_shot else "一直往复循环"
    instructions = [
        f"定时往复动作巡检：舵机1在{deg_text(rng, a)}与{deg_text(rng, b)}之间往复，"
        f"每个姿态保持{dur_text(rng, hold)}，一共走{cycles}个来回；{end_text}。控制周期{PERIOD}毫秒。",
        f"让舵机1按节拍巡检：{fmt_deg_plain(a)}°（保持{dur_text(rng, hold)}）→ {fmt_deg_plain(b)}°（保持{dur_text(rng, hold)}），"
        f"重复{cn_num(cycles)}轮，{end_text}。",
        f"往复摆动规则：A 角 {fmt_deg_plain(a)} 度、B 角 {fmt_deg_plain(b)} 度，各停 {dur_text(rng, hold)}，走 {cycles} 轮，{end_text}。",
    ]
    return {
        "family": "reciprocate_patrol",
        "params": {"a": a, "b": b, "hold": hold, "cycles": cycles, "single_shot": single_shot},
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["往复", "巡检", "节拍", "循环", "repeat"],
    }


# ---------------------------------------------------------------------------
# F11: safety permit (hard)
# ---------------------------------------------------------------------------
def fam_safety_permit(rng: random.Random) -> dict:
    tol = pick(rng, [8, 10, 12])
    p1 = pick(rng, [110, 120, 130])
    p2 = pick(rng, [50, 60, 70])
    home = pick(rng, [90, 95])
    deny_alarm = pick(rng, [2, 3])
    stim = Stim()
    permit1 = stim.add(16, roll=0)
    deny = stim.add(16, roll=(tol + 5) * 100)
    bad_mpu = stim.add(14, roll=0, mpu_ok=0)
    permit2 = stim.add(20, roll=0)
    w1 = win_after(permit1[0], permit1[1], p1 * 100, SERVO_HOME)
    w1b = win_after(permit1[0], permit1[1], p2 * 100, SERVO_HOME)
    w2 = win_after(deny[0], deny[1], home * 100, p1 * 100)
    w3 = [bad_mpu[0] + 3, bad_mpu[1]]  # Safety Kernel forces 9000 while MPU is bad
    w4 = win_after(permit2[0], permit2[1], p1 * 100, home * 100)
    oracle = {
        "id": "permit_windows",
        "args": {
            "servo_pair": [
                {"win": w1, "servo1_cdeg": p1 * 100, "servo2_cdeg": p2 * 100, "tol": 260},
                {"win": w2, "servo1_cdeg": home * 100, "servo2_cdeg": home * 100, "tol": 260},
                {"win": w3, "servo1_cdeg": SERVO_HOME, "servo2_cdeg": SERVO_HOME, "tol": 260},
                {"win": w4, "servo1_cdeg": p1 * 100, "servo2_cdeg": p2 * 100, "tol": 260},
            ],
            "alarm": [
                {"win": w1, "level": 0, "cmp": "eq"},
                {"win": w2, "level": deny_alarm, "cmp": "ge"},
                {"win": w3, "level": 2, "cmp": "ge"},
                {"win": w4, "level": 0, "cmp": "eq"},
            ],
            "led_blink": [{"win": w3, "mask": 0x02}],
            "min_move": [{"win": [permit1[0], permit1[0] + 10], "channel": 1, "min_delta": 1500}],
        },
    }
    slir = f"""task safety_permit
period {PERIOD} ms
if mpu_ok() == 1 and btn1() == 0 and roll() < {deg(tol)} and roll() > -{deg(tol)} then
  write servo1 ( {deg(p1)} )
  write servo2 ( {deg(p2)} )
  write alarm ( 0 )
else
  write servo1 ( {deg(home)} )
  write servo2 ( {deg(home)} )
  write alarm ( {deny_alarm} )
end
"""
    instructions = [
        f"多条件安全许可输出：只有 MPU 数据正常（mpu_ok）、急停按键没有按下、并且横滚角在 ±{deg_text(rng, tol)} 的安全窗口内，"
        f"才允许输出设定姿态——舵机1到{deg_text(rng, p1)}、舵机2到{deg_text(rng, p2)}、告警等级0；"
        f"任一条件不满足就双舵机回安全中位{deg_text(rng, home)}并抬告警等级{deny_alarm}。控制周期{PERIOD}毫秒。",
        f"安全许可（interlock permit）：mpu_ok==1 且 btn1==0 且 |roll| < {fmt_deg_plain(tol)} 时输出 舵机1={fmt_deg_plain(p1)}°、"
        f"舵机2={fmt_deg_plain(p2)}°、告警0；否则舵机回 {fmt_deg_plain(home)}° 中位、告警等级 {deny_alarm}。",
        f"只有三个条件同时成立（MPU正常、无急停、横滚角在±{fmt_deg_plain(tol)}度内）才执行工作姿态（舵机1 {fmt_deg_plain(p1)}°，"
        f"舵机2 {fmt_deg_plain(p2)}°），不成立则回安全中位 {fmt_deg_plain(home)}° 并报警等级 {deny_alarm}；"
        f"控制周期 {PERIOD} ms。",
    ]
    return {
        "family": "safety_permit",
        "params": {"roll_tol": tol, "p1": p1, "p2": p2, "home": home, "deny_alarm": deny_alarm},
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["许可", "多条件", "互锁", "急停", "MPU"],
    }


# ---------------------------------------------------------------------------
# F12: emit event sync (medium)
# ---------------------------------------------------------------------------
def fam_emit_event_sync(rng: random.Random) -> dict:
    thr = pick(rng, [10, 12, 15, 18])
    event = pick(rng, [2, 3, 5, 8, 11, 21])
    led = pick(rng, [1, 2, 4])
    stim = Stim()
    calm1 = stim.add(10, pitch=0)
    trig1 = stim.add(16, pitch=(thr + 5) * 100)
    calm2 = stim.add(14, pitch=0)
    trig2 = stim.add(16, pitch=(thr + 5) * 100)
    oracle = {
        "id": "event_rising_edge",
        "args": {
            "event": [
                {"win": list(calm1), "code": event, "min_count": 0, "max_count": 0},
                {"win": list(trig1), "code": event, "min_count": 1, "max_count": 1},
                {"win": list(calm2), "code": event, "min_count": 0, "max_count": 0},
                {"win": list(trig2), "code": event, "min_count": 1, "max_count": 1},
            ],
            "edge": {"win": [trig1[0], trig1[1]], "code": event},
            "led_on": [
                {"win": [trig1[0] + 1, trig1[1]], "mask": led},
                {"win": list(calm2), "mask": 0, "mode": "zero"},
            ],
        },
    }
    slir = f"""task emit_event_sync
period {PERIOD} ms
var hot = 0
if pitch() > {deg(thr)} then
  if hot == 0 then
    emit {event}
    set hot = 1
  end
else
  set hot = 0
end
if hot == 1 then
  write led_on ( {led} )
else
  write led_on ( 0 )
end
"""
    instructions = [
        f"双节点事件协同：俯仰角超过{deg_text(rng, thr)}的上升沿只发一次事件码{event}给另一个节点（条件持续期间不要重复发），"
        f"同时点亮掩码{led}的LED作为本地指示；俯仰角回落后熄灭LED并允许下次再触发。控制周期{PERIOD}毫秒。",
        f"姿态触发事件上报：当 pitch > {fmt_deg_plain(thr)} 时通过 emit 发出预定义事件码 {event}（每个上升沿仅一次），"
        f"并点亮 LED 掩码 {led}；pitch 回落后关灯、复位触发标志。",
        f"做节点间协同：俯仰角越过{fmt_deg_plain(thr)}度时向另一节点发送事件 {event}（只发一次），本地 LED 掩码设为 {led}；"
        f"回落则关灯并可再次触发。{PERIOD}ms 周期。",
    ]
    return {
        "family": "emit_event_sync",
        "params": {"thr": thr, "event": event, "led": led},
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["事件", "emit", "协同", "上升沿", "LED"],
    }


# ---------------------------------------------------------------------------
# F13: estop response (easy)
# ---------------------------------------------------------------------------
def fam_estop_response(rng: random.Random) -> dict:
    w1 = pick(rng, [110, 120, 130])
    w2 = pick(rng, [50, 60, 70])
    home = pick(rng, [90, 95])
    stim = Stim()
    work = stim.add(18, pitch=0)
    estop = stim.add(18, btn1=1)
    back = stim.add(20, pitch=0)
    w_work = [work[0] + settle_frames(w1 * 100, SERVO_HOME), work[1]]
    w_estop = [estop[0] + 3, estop[1]]  # Safety Kernel forces home 9000 on e-stop
    w_back = win_after(back[0], back[1], w1 * 100, SERVO_HOME)
    oracle = {
        "id": "servo_track_windows",
        "args": {
            "servo": [
                {"win": w_work, "channel": 1, "target_cdeg": w1 * 100, "tol": 260},
                {"win": w_estop, "channel": 1, "target_cdeg": SERVO_HOME, "tol": 260},
                {"win": w_back, "channel": 1, "target_cdeg": w1 * 100, "tol": 260},
            ],
            "alarm": [
                {"win": w_work, "level": 0, "cmp": "eq"},
                {"win": w_estop, "level": 3, "cmp": "eq"},
            ],
            "led_on": [{"win": w_estop, "mask": 15, "mode": "exact"}],
            "min_move": [{"win": [work[0], work[0] + 10], "channel": 1, "min_delta": 1200}],
        },
    }
    slir = f"""task estop_response
period {PERIOD} ms
if btn1() == 1 then
  write alarm ( 3 )
  write led_on ( 15 )
  write servo1 ( {deg(home)} )
  write servo2 ( {deg(home)} )
else
  if mpu_ok() == 1 then
    write servo1 ( {deg(w1)} )
    write servo2 ( {deg(w2)} )
    write alarm ( 0 )
    write led_on ( 0 )
  else
    write servo1 ( {deg(home)} )
    write servo2 ( {deg(home)} )
    write alarm ( 2 )
  end
end
"""
    instructions = [
        f"急停响应：急停按键按下时立即把两个舵机都拉回安全中位{deg_text(rng, home)}、告警等级3、LED全亮（掩码15）；"
        f"没有急停且 MPU 正常时保持工作姿态（舵机1={deg_text(rng, w1)}、舵机2={deg_text(rng, w2)}、告警0、灯灭）；"
        f"MPU 异常时回中位并告警等级2。控制周期{PERIOD}毫秒。",
        f"做急停与失联保护：btn1 按下 → 双舵机回 {fmt_deg_plain(home)}°、告警3、灯掩码15；否则若 mpu_ok 正常则输出工作姿态"
        f"（{fmt_deg_plain(w1)}°/{fmt_deg_plain(w2)}°）、不告警不点灯，MPU 异常则回中位并告警2。",
        f"安全响应规则：急停按下立刻双舵机回中位（{fmt_deg_plain(home)}°）最高级告警（3）并全灯闪烁；"
        f"正常时保持工作角度 舵机1 {fmt_deg_plain(w1)}°、舵机2 {fmt_deg_plain(w2)}°，告警清零。",
    ]
    return {
        "family": "estop_response",
        "params": {"w1": w1, "w2": w2, "home": home},
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["急停", "安全", "回中", "告警", "MPU"],
    }


# ---------------------------------------------------------------------------
# F14: ramp sweep (easy) -- monotone ramp then hold
# ---------------------------------------------------------------------------
def fam_ramp_sweep(rng: random.Random) -> dict:
    step = pick(rng, [200, 300, 400])
    high = pick(rng, [110, 120, 130])
    ramp_end = int(math.ceil((high * 100 - SERVO_HOME) / float(step)))
    max_pos = SERVO_HOME + ramp_end * step
    total = max(44, ramp_end + 18)
    stim = Stim()
    stim.add(total, pitch=0)
    mono_win = [1, ramp_end]
    final_win = [ramp_end + 2, total]
    best_mono = max(200, (ramp_end - 2) * step - 100)
    best_move = max(600, max_pos - SERVO_HOME - 2 * step)
    oracle = {
        "id": "ramp_monotonic",
        "args": {
            "monotonic": [
                {"win": mono_win, "channel": 1, "direction": "up", "max_step": 800, "min_total": best_mono}
            ],
            "servo": [{"win": final_win, "channel": 1, "target_cdeg": max_pos, "tol": 200}],
            "min_move": [{"win": [0, total], "channel": 1, "min_delta": best_move}],
        },
    }
    slir = f"""task ramp_sweep
period {PERIOD} ms
var pos = {SERVO_HOME}
if pos < {high * 100} then
  set pos = pos + {step}
end
write servo1 ( pos )
"""
    instructions = [
        f"舵机斜坡缓慢扫描：用变量保存舵机当前位置，初值 90 度（9000 百分度）；每个控制周期把位置增加{deg_text(rng, step / 100.0)}，"
        f"到达{deg_text(rng, high)}或超过后保持不变，然后每拍把该位置写给舵机1。控制周期{PERIOD}毫秒。",
        f"平滑上扫动作：位置变量初值 {SERVO_HOME}（百分度），每拍 +{step}（百分度），到 {high * 100} 就停住不再增加；"
        f"每拍把位置写入舵机1，避免阶跃冲击。",
        f"实现缓慢上扫：pos 从 {fmt_deg_plain(SERVO_HOME / 100.0)}° 开始每拍加 {fmt_deg_plain(step / 100.0)}°，"
        f"到达 {fmt_deg_plain(high)}° 后保持不再增加，输出到舵机1。周期 {PERIOD} ms。",
    ]
    return {
        "family": "ramp_sweep",
        "params": {"low": SERVO_HOME // 100, "high": high, "step": step, "ramp_end": ramp_end, "max_pos": max_pos},
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["斜坡", "扫描", "变量", "平滑"],
    }


# ---------------------------------------------------------------------------
# F15: dual channel pose (medium)
# ---------------------------------------------------------------------------
def fam_dual_channel_pose(rng: random.Random) -> dict:
    thr = pick(rng, [10, 12, 15])
    f1 = pick(rng, [110, 120, 130])
    f2 = pick(rng, [50, 60, 70])
    b1 = pick(rng, [50, 60, 70])
    b2 = pick(rng, [110, 120, 130])
    home = pick(rng, [90, 95])
    stim = Stim()
    mid = stim.add(16, pitch=0)
    fwd = stim.add(18, pitch=(thr + 5) * 100)
    bwd = stim.add(18, pitch=-(thr + 5) * 100)
    tail = stim.add(20, pitch=0)
    w_mid = win_after(mid[0], mid[1], home * 100, SERVO_HOME)
    w_fwd = win_after(fwd[0], fwd[1], f1 * 100, home * 100)
    w_bwd = win_after(bwd[0], bwd[1], b1 * 100, f1 * 100)
    w_tail = win_after(tail[0], tail[1], home * 100, b1 * 100)
    oracle = {
        "id": "custom_windows",
        "args": {
            "servo_pair": [
                {"win": w_mid, "servo1_cdeg": home * 100, "servo2_cdeg": home * 100, "tol": 260},
                {"win": w_fwd, "servo1_cdeg": f1 * 100, "servo2_cdeg": f2 * 100, "tol": 260},
                {"win": w_bwd, "servo1_cdeg": b1 * 100, "servo2_cdeg": b2 * 100, "tol": 260},
                {"win": w_tail, "servo1_cdeg": home * 100, "servo2_cdeg": home * 100, "tol": 260},
            ],
            "min_move": [{"win": [fwd[0], fwd[0] + 10], "channel": 2, "min_delta": 1200}],
        },
    }
    slir = f"""task dual_channel_pose
period {PERIOD} ms
if pitch() > {deg(thr)} then
  write servo1 ( {deg(f1)} )
  write servo2 ( {deg(f2)} )
else
  if pitch() < -{deg(thr)} then
    write servo1 ( {deg(b1)} )
    write servo2 ( {deg(b2)} )
  else
    write servo1 ( {deg(home)} )
    write servo2 ( {deg(home)} )
  end
end
"""
    instructions = [
        f"双通道姿态联动：俯仰角大于{deg_text(rng, thr)}时舵机1={deg_text(rng, f1)}、舵机2={deg_text(rng, f2)}；"
        f"俯仰角小于负{deg_text(rng, thr)}时舵机1={deg_text(rng, b1)}、舵机2={deg_text(rng, b2)}；"
        f"中间区间两个舵机都回中位{deg_text(rng, home)}。控制周期{PERIOD}毫秒。",
        f"按俯仰角符号选择双舵机姿态：前倾（pitch > {fmt_deg_plain(thr)}）用 ({fmt_deg_plain(f1)}°, {fmt_deg_plain(f2)}°)，"
        f"后倾（pitch < -{fmt_deg_plain(thr)}）用 ({fmt_deg_plain(b1)}°, {fmt_deg_plain(b2)}°)，居中则双舵机 {fmt_deg_plain(home)}°。",
        f"双通道协同：检测到明显前倾就把两个舵机分别打到 {fmt_deg_plain(f1)} 和 {fmt_deg_plain(f2)}，明显后倾则打到 "
        f"{fmt_deg_plain(b1)} 和 {fmt_deg_plain(b2)}，否则回 {fmt_deg_plain(home)} 中位。周期 {PERIOD} ms。",
    ]
    return {
        "family": "dual_channel_pose",
        "params": {"thr": thr, "f1": f1, "f2": f2, "b1": b1, "b2": b2, "home": home},
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["双通道", "姿态", "前倾", "后倾", "双舵机"],
    }


# ---------------------------------------------------------------------------
# F16: lux ladder (easy)
# ---------------------------------------------------------------------------
def fam_lux_ladder(rng: random.Random) -> dict:
    dark = pick(rng, [80, 100, 150])
    dim = dark + pick(rng, [300, 400, 500])
    dark_mask = pick(rng, [3, 5, 7])
    dim_mask = pick(rng, [1, 2])
    dark_alarm = pick(rng, [1, 2])
    bright_lux = dim + pick(rng, [500, 800])
    stim = Stim()
    w_dark = stim.add(14, lux=max(1, dark - 50))
    w_dim = stim.add(14, lux=(dark + dim) // 2)
    w_brt = stim.add(14, lux=bright_lux)
    oracle = {
        "id": "lux_ladder_windows",
        "args": {
            "led_on": [
                {"win": list(w_dark), "mask": dark_mask, "mode": "exact"},
                {"win": list(w_dim), "mask": dim_mask, "mode": "exact"},
                {"win": list(w_brt), "mask": 0, "mode": "zero"},
            ],
            "alarm": [
                {"win": list(w_dark), "level": dark_alarm, "cmp": "ge"},
                {"win": list(w_dim), "level": 0, "cmp": "eq"},
                {"win": list(w_brt), "level": 0, "cmp": "eq"},
            ],
        },
    }
    slir = f"""task lux_ladder
period {PERIOD} ms
if lux() < {dark} then
  write led_on ( {dark_mask} )
  write alarm ( {dark_alarm} )
else
  if lux() < {dim} then
    write led_on ( {dim_mask} )
    write alarm ( 0 )
  else
    write led_on ( 0 )
    write alarm ( 0 )
  end
end
"""
    instructions = [
        f"光照分级照明控制：环境光读数小于{dark}时点亮掩码{led_text(dark_mask)}的LED并把告警等级设为{level_text(dark_alarm)}；"
        f"介于{dark}与{dim}之间时只点亮掩码{led_text(dim_mask)}、告警0；大于等于{dim}时全部熄灭、告警0。控制周期{PERIOD}毫秒。",
        f"三档照明：lux < {dark} → LED 掩码 {dark_mask}、告警 {dark_alarm}；{dark} ≤ lux < {dim} → LED 掩码 {dim_mask}、告警 0；"
        f"lux ≥ {dim} → LED 全灭、告警 0。",
        f"根据环境亮度分三档控制灯：很暗（<{dark}）开高亮组合（掩码 {dark_mask}）并提示告警 {dark_alarm}，弱光（<{dim}）只开基础照明（掩码 {dim_mask}），"
        f"明亮环境关灯。周期 {PERIOD} ms。",
    ]
    return {
        "family": "lux_ladder",
        "params": {"dark": dark, "dim": dim, "dark_mask": dark_mask, "dim_mask": dim_mask, "dark_alarm": dark_alarm},
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["光照", "分级", "LED", "照明"],
    }


# ---------------------------------------------------------------------------
# F17: shock guard (medium)
# ---------------------------------------------------------------------------
def fam_shock_guard(rng: random.Random) -> dict:
    acc_thr = pick(rng, [1500, 2000, 2500])
    gyro_thr = pick(rng, [250, 300, 400])
    home = pick(rng, [90, 95])
    work = pick(rng, [30, 35, 40, 45])
    stim = Stim()
    still = stim.add(18, acc=100, gyro=10)
    shock = stim.add(18, acc=acc_thr + 800, gyro=gyro_thr + 100)
    calm = stim.add(20, acc=100, gyro=10)
    w_still = [still[0] + settle_frames(work * 100, SERVO_HOME), still[1]]
    w_shock = win_after(shock[0], shock[1], home * 100, work * 100)
    w_calm = win_after(calm[0], calm[1], work * 100, home * 100)
    oracle = {
        "id": "shock_response",
        "args": {
            "servo": [
                {"win": w_still, "channel": 1, "target_cdeg": work * 100, "tol": 260},
                {"win": w_shock, "channel": 1, "target_cdeg": home * 100, "tol": 260},
                {"win": w_calm, "channel": 1, "target_cdeg": work * 100, "tol": 260},
            ],
            "alarm": [
                {"win": w_still, "level": 0, "cmp": "eq"},
                {"win": w_shock, "level": 3, "cmp": "eq"},
            ],
            "led_on": [{"win": w_shock, "mask": 15, "mode": "exact"}],
            "min_move": [{"win": [still[0], still[0] + 10], "channel": 1, "min_delta": 1200}],
        },
    }
    slir = f"""task shock_guard
period {PERIOD} ms
if acc() > {acc_thr} or gyro() > {gyro_thr} then
  write servo1 ( {deg(home)} )
  write alarm ( 3 )
  write led_on ( 15 )
else
  write servo1 ( {deg(work)} )
  write alarm ( 0 )
  write led_on ( 0 )
end
"""
    instructions = [
        f"冲击振动防护：加速度超过{acc_thr}mg 或 角速度超过{gyro_thr}（0.1dps 单位）时判定为冲击，"
        f"立即把舵机1拉回安全姿态{deg_text(rng, home)}、告警等级3、LED全亮（掩码15）；"
        f"否则保持工作姿态{deg_text(rng, work)}、告警0、灯灭。控制周期{PERIOD}毫秒。",
        f"做冲击保护：acc > {acc_thr} 或 gyro > {gyro_thr} 时回安全角度 {fmt_deg_plain(home)}° 并最高级告警（3、灯掩码15）；"
        f"平稳时输出工作角度 {fmt_deg_plain(work)}°、清告警关灯。",
        f"剧烈冲击/振动保护规则：读取加速度与角速度，任一超过阈值（{acc_thr}mg / {gyro_thr}）就回中位 {fmt_deg_plain(home)}° 并全灯告警；"
        f"恢复正常后回到工作姿态 {fmt_deg_plain(work)}°。周期 {PERIOD} ms。",
    ]
    return {
        "family": "shock_guard",
        "params": {"acc_thr": acc_thr, "gyro_thr": gyro_thr, "home": home, "work": work},
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["冲击", "振动", "加速度", "角速度", "保护"],
    }


# ---------------------------------------------------------------------------
# F18: compound guard (hard)
# ---------------------------------------------------------------------------
def fam_compound_guard(rng: random.Random) -> dict:
    thr = pick(rng, [10, 12, 15])
    release = pick(rng, [4, 5, 6])
    lux_thr = pick(rng, [200, 300, 400])
    event = pick(rng, [4, 6, 9, 13])
    danger = pick(rng, [35, 40, 45, 50])
    safe = pick(rng, [90, 95])
    stim = Stim()
    calm = stim.add(8, pitch=0, lux=lux_thr + 300)
    armed = stim.add(22, pitch=(thr + 5) * 100, lux=max(1, lux_thr - 100))
    released = stim.add(20, pitch=max(0, release - 2) * 100, lux=lux_thr + 300)
    d_win = win_after(armed[0], armed[1], danger * 100, SERVO_HOME)
    r_win = win_after(released[0], released[1], safe * 100, danger * 100)
    oracle = {
        "id": "custom_windows",
        "args": {
            "servo": [
                {"win": d_win, "channel": 1, "target_cdeg": danger * 100, "tol": 260},
                {"win": r_win, "channel": 1, "target_cdeg": safe * 100, "tol": 260},
            ],
            "alarm": [
                {"win": list(calm), "level": 0, "cmp": "eq"},
                {"win": d_win, "level": 2, "cmp": "ge"},
                {"win": r_win, "level": 0, "cmp": "eq"},
            ],
            "led_on": [{"win": d_win, "mask": 3}],
            "event": [{"win": [armed[0], armed[0] + 18], "code": event, "min_count": 1, "max_count": 1}],
            "min_move": [{"win": [armed[0], armed[0] + 10], "channel": 1, "min_delta": 1500}],
        },
    }
    slir = f"""task compound_guard
period {PERIOD} ms
var armed = 0
if armed == 0 then
  if mpu_ok() == 1 and pitch() > {deg(thr)} and lux() < {lux_thr} then
    set armed = 1
    emit {event}
  end
else
  if pitch() < {deg(release)} then
    set armed = 0
  end
end
if armed == 1 then
  write servo1 ( {deg(danger)} )
  write alarm ( 2 )
  write led_on ( 3 )
else
  write servo1 ( {deg(safe)} )
  write alarm ( 0 )
  write led_on ( 0 )
end
"""
    instructions = [
        f"复合安全联锁：只有在 MPU 正常、俯仰角大于{deg_text(rng, thr)}、并且环境光低于{lux_thr} 三个条件同时满足的上升沿，"
        f"才进入保护状态——舵机1转到{deg_text(rng, danger)}、告警等级2、LED掩码3，并发出事件码{event}（只发一次）；"
        f"俯仰角回落到{deg_text(rng, release)}以下才退出保护，舵机回到{deg_text(rng, safe)}、告警与灯清零。控制周期{PERIOD}毫秒。",
        f"多条件联锁规则：mpu_ok==1 且 pitch > {fmt_deg_plain(thr)} 且 lux < {lux_thr} 时置保护位并 emit 事件 {event}，"
        f"保护位有效时舵机1={fmt_deg_plain(danger)}°、告警2、灯掩码3；pitch < {fmt_deg_plain(release)} 时清除保护位，"
        f"输出安全角度 {fmt_deg_plain(safe)}°、告警0、灯灭。",
        f"用变量锁存保护状态：满足（MPU 正常 + 俯仰角超过 {fmt_deg_plain(thr)}° + 光照低于 {lux_thr}）时锁存并上报事件 {event}，"
        f"锁存期间执行危险姿态 {fmt_deg_plain(danger)}° 与告警 2、灯 3；俯仰角低于 {fmt_deg_plain(release)}° 解锁回 {fmt_deg_plain(safe)}°。",
    ]
    return {
        "family": "compound_guard",
        "params": {"thr": thr, "release": release, "lux_thr": lux_thr, "event": event, "danger": danger, "safe": safe},
        "phases": stim.phases,
        "oracle": oracle,
        "reference_slir": slir,
        "instructions": instructions,
        "tags": ["复合", "联锁", "锁存", "事件", "多条件"],
    }


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------
BUILDERS = {
    "tilt_interlock": fam_tilt_interlock,
    "hysteresis_alarm": fam_hysteresis_alarm,
    "pose_sequence": fam_pose_sequence,
    "gesture_action": fam_gesture_action,
    "proportional_level": fam_proportional_level,
    "lux_tilt_combo": fam_lux_tilt_combo,
    "three_level_monitor": fam_three_level_monitor,
    "param_adjust": fam_param_adjust,
    "mode_toggle": fam_mode_toggle,
    "reciprocate_patrol": fam_reciprocate_patrol,
    "safety_permit": fam_safety_permit,
    "emit_event_sync": fam_emit_event_sync,
    "estop_response": fam_estop_response,
    "ramp_sweep": fam_ramp_sweep,
    "dual_channel_pose": fam_dual_channel_pose,
    "lux_ladder": fam_lux_ladder,
    "shock_guard": fam_shock_guard,
    "compound_guard": fam_compound_guard,
}

EASY_FAMILIES = [
    "tilt_interlock", "hysteresis_alarm", "pose_sequence", "lux_tilt_combo",
    "reciprocate_patrol", "estop_response", "ramp_sweep", "lux_ladder",
]
MEDIUM_FAMILIES = [
    "proportional_level", "param_adjust", "mode_toggle", "emit_event_sync",
    "dual_channel_pose", "shock_guard",
]
HARD_FAMILIES = ["three_level_monitor", "safety_permit", "gesture_action", "compound_guard"]
ALL_FAMILIES = EASY_FAMILIES + MEDIUM_FAMILIES + HARD_FAMILIES

DIFFICULTY_OF = {name: "easy" for name in EASY_FAMILIES}
DIFFICULTY_OF.update({name: "medium" for name in MEDIUM_FAMILIES})
DIFFICULTY_OF.update({name: "hard" for name in HARD_FAMILIES})


def build_instance(family: str, seed: int, variant_index: int) -> dict:
    """Deterministically build one task instance of ``family``."""
    if family not in BUILDERS:
        raise KeyError(f"unknown family {family!r}")
    rng = random.Random(f"trustlogic:{family}:{seed}")
    data = BUILDERS[family](rng)
    variants = data["instructions"]
    data["instruction"] = variants[variant_index % len(variants)]
    data["difficulty"] = DIFFICULTY_OF[family]
    data["period_ms"] = PERIOD
    total = sum(ph["n"] for ph in data["phases"])
    data["n_frames"] = total
    if not (40 <= total <= 120):
        raise ValueError(f"family {family} produced {total} frames (must be 40..120)")
    return data


__all__ = [
    "BUILDERS",
    "EASY_FAMILIES",
    "MEDIUM_FAMILIES",
    "HARD_FAMILIES",
    "ALL_FAMILIES",
    "DIFFICULTY_OF",
    "build_instance",
    "cn_num",
    "deg_text",
    "dur_text",
    "SERVO_POSES",
]

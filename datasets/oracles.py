"""Frozen evaluation set helpers: deterministic stimulus generator + Test Oracle.

Public contract (spec/compiler_api_contract.md):

    make_stimulus(task) -> list[dict]        # VM input frames (virtual time)
    evaluate_trace_oracle(task, safe_outs, input_frames) -> (bool, str)
    task_to_prompt_view(task) -> dict        # leak-proof view for the LLM prompt

The oracle family contains 20 independent, deterministic behavioural judgements
(``ORACLE_IDS``).  Every judgement is designed so that the *built-in empty logic*
(home servos, alarm 0, LEDs off) fails it: each oracle requires at least one
positive, rule-specific action, never "do nothing is fine".

Frame dict fields consumed by the reference VM:
    tick_ms, pitch_cdeg, roll_cdeg, acc_mg, gyro_z_dps10, ext_lux, flags
"""
from __future__ import annotations

from typing import Any, Callable, Iterable

from compiler import constants as C

# ---------------------------------------------------------------------------
# frame / flag helpers
# ---------------------------------------------------------------------------
FLAG_BTN0 = C.IN_FLAG_BTN0
FLAG_BTN1 = C.IN_FLAG_BTN1
FLAG_MPU_OK = C.IN_FLAG_MPU_OK
FLAG_MPU_STALE = C.IN_FLAG_MPU_STALE
FLAG_LUX_VALID = C.IN_FLAG_LUX_VALID

SERVO_MIN = C.SAFETY_SERVO_MIN_CDEG
SERVO_MAX = C.SAFETY_SERVO_MAX_CDEG
SERVO_HOME = C.SAFETY_SERVO_HOME_CDEG

PHASE_KEYS = (
    "pitch", "roll", "acc", "gyro", "lux",
    "btn0", "btn1", "mpu_ok", "stale", "lux_ok",
)


class OracleError(ValueError):
    """Raised for malformed oracle arguments (converted into a failed verdict)."""


def _phase_flags(phase: dict) -> int:
    flags = 0
    if phase.get("mpu_ok", 1):
        flags |= FLAG_MPU_OK
    if phase.get("lux_ok", 1):
        flags |= FLAG_LUX_VALID
    if phase.get("btn0", 0):
        flags |= FLAG_BTN0
    if phase.get("btn1", 0):
        flags |= FLAG_BTN1
    if phase.get("stale", 0):
        flags |= FLAG_MPU_STALE
    return flags & 0xFFFFFFFF


def make_stimulus(task: dict) -> list[dict]:
    """Deterministically expand ``task['stimulus_spec']['phases']`` into VM input frames."""
    spec = task.get("stimulus_spec") or {}
    phases = spec.get("phases")
    if not isinstance(phases, list) or not phases:
        raise OracleError(f"task {task.get('task_id')!r} 缺少 stimulus_spec.phases")
    period = int(spec.get("period_ms") or task.get("period_ms") or C.PERIOD_MS_DEFAULT)
    if period <= 0:
        raise OracleError("period_ms 必须为正")
    start_tick = int(spec.get("start_tick_ms", 0))
    frames: list[dict] = []
    for phase in phases:
        n = int(phase.get("n", 0))
        if n < 0:
            raise OracleError("phase.n 不能为负")
        for _ in range(n):
            idx = len(frames)
            frames.append(
                {
                    "seq": idx,
                    "tick_ms": (start_tick + idx * period) & 0xFFFFFFFF,
                    "pitch_cdeg": int(phase.get("pitch", 0)),
                    "roll_cdeg": int(phase.get("roll", 0)),
                    "acc_mg": int(phase.get("acc", 0)),
                    "gyro_z_dps10": int(phase.get("gyro", 0)),
                    "ext_lux": int(phase.get("lux", 0)),
                    "flags": _phase_flags(phase),
                }
            )
    return frames


def task_to_prompt_view(task: dict) -> dict:
    """LEAK-PROOF prompt view: only the natural-language instruction + period."""
    return {
        "instruction": task["instruction"],
        "period_ms": task.get("period_ms", C.PERIOD_MS_DEFAULT),
    }


# ---------------------------------------------------------------------------
# generic assertion helpers -- each returns a list of failure strings
# ---------------------------------------------------------------------------
def _win(item: dict, n_frames: int, name: str = "win") -> tuple[int, int]:
    win = item.get(name)
    if not isinstance(win, (list, tuple)) or len(win) != 2:
        raise OracleError(f"窗口 {name} 必须是 [start, end)，实际 {win!r}")
    a, b = int(win[0]), int(win[1])
    if a < 0 or b > n_frames or a >= b:
        raise OracleError(f"窗口 {name}={a}..{b} 越界（共 {n_frames} 帧）")
    return a, b


def _segment(frames: list, item: dict, n_frames: int, name: str = "win") -> list:
    a, b = _win(item, n_frames, name)
    return frames[a:b]


def _servo_key(channel: Any) -> str:
    ch = int(channel or 1)
    if ch not in (1, 2):
        raise OracleError(f"channel 只能是 1 或 2，实际 {channel!r}")
    return "servo1_cdeg" if ch == 1 else "servo2_cdeg"


def _check_servo(outs: list[dict], item: dict, n: int) -> list[str]:
    key = _servo_key(item.get("channel", 1))
    target = int(item["target_cdeg"])
    tol = int(item.get("tol", 200))
    mode = item.get("mode", "last")
    seg = _segment(outs, item, n)
    vals = [int(o[key]) for o in seg]
    if mode == "all":
        bad = [(i, v) for i, v in enumerate(vals) if abs(v - target) > tol]
        if bad:
            return [f"{key} 在窗口 {item['win']} 内应恒为 {target}±{tol}，但第 {bad[0][0]} 帧为 {bad[0][1]}（共 {len(bad)} 帧越界）"]
        return []
    if mode == "any":
        if any(abs(v - target) <= tol for v in vals):
            return []
        return [f"{key} 在窗口 {item['win']} 内从未达到 {target}±{tol}（实际范围 {min(vals)}..{max(vals)}）"]
    tail = vals[-3:] if len(vals) >= 3 else vals
    bad = [v for v in tail if abs(v - target) > tol]
    if bad:
        return [f"{key} 在窗口 {item['win']} 末尾应为 {target}±{tol}，实际末帧为 {vals[-1]}（尾部 {tail}）"]
    return []


def _check_servo_pair(outs: list[dict], item: dict, n: int) -> list[str]:
    problems: list[str] = []
    t1 = int(item["servo1_cdeg"])
    t2 = int(item["servo2_cdeg"])
    tol = int(item.get("tol", 200))
    seg = _segment(outs, item, n)
    for key, target in (("servo1_cdeg", t1), ("servo2_cdeg", t2)):
        tail = [int(o[key]) for o in seg][-3:]
        if any(abs(v - target) > tol for v in tail):
            problems.append(f"{key} 在窗口 {item['win']} 末尾应为 {target}±{tol}，实际 {tail}")
    return problems


def _check_alarm(outs: list[dict], item: dict, n: int) -> list[str]:
    level = int(item["level"])
    cmp = item.get("cmp", "eq")
    mode = item.get("mode", "all")
    seg = _segment(outs, item, n)
    vals = [int(o["alarm_level"]) for o in seg]
    tail = vals[-3:] if mode == "last" and len(vals) >= 3 else vals
    check_vals = tail if mode in ("all", "last") else vals

    def ok(v: int) -> bool:
        if cmp == "eq":
            return v == level
        if cmp == "ge":
            return v >= level
        if cmp == "le":
            return v <= level
        raise OracleError(f"未知 alarm cmp={cmp!r}")

    if mode == "any":
        if any(ok(v) for v in vals):
            return []
        return [f"alarm_level 在窗口 {item['win']} 内从未满足 {cmp} {level}（实际范围 {min(vals)}..{max(vals)}）"]
    bad = [v for v in check_vals if not ok(v)]
    if bad:
        return [f"alarm_level 在窗口 {item['win']} 内应 {cmp} {level}，实际尾部 {check_vals}"]
    return []


def _check_led(outs: list[dict], item: dict, n: int, key: str) -> list[str]:
    mask = int(item["mask"]) & 0x0F
    mode = item.get("mode", "all")
    seg = _segment(outs, item, n)
    vals = [int(o[key]) & 0x0F for o in seg]
    if mode == "zero":
        bad = [v for v in vals if v != 0]
        if bad:
            return [f"{key} 在窗口 {item['win']} 内应为 0，实际出现 {sorted(set(bad))}"]
        return []
    if mode == "exact":
        bad = [v for v in vals if v != mask]
        if bad:
            return [f"{key} 在窗口 {item['win']} 内应恒为 {mask}（0b{mask:04b}），实际出现 {sorted(set(bad))}"]
        return []
    hit = [v for v in vals if (v & mask) == mask and mask != 0]
    if mode == "any":
        if hit:
            return []
        return [f"{key} 在窗口 {item['win']} 内从未包含掩码 {mask}（0b{mask:04b}），实际 {sorted(set(vals))}"]
    # all: every frame must include the mask bits
    if mask and len(hit) == len(vals):
        return []
    return [f"{key} 在窗口 {item['win']} 内应始终包含掩码 {mask}（0b{mask:04b}），实际 {sorted(set(vals))}"]


def _check_event(outs: list[dict], item: dict, n: int) -> list[str]:
    code = item.get("code")
    seg = _segment(outs, item, n)
    vals = [int(o["event_code"]) for o in seg]
    if code is None:
        hits = [v for v in vals if v != 0]
        label = "任意非零事件码"
    else:
        hits = [v for v in vals if v == int(code)]
        label = f"事件码 {int(code)}"
    min_count = int(item.get("min_count", 1))
    max_count = item.get("max_count")
    if len(hits) < min_count:
        return [f"窗口 {item['win']} 内期望出现 {label} 至少 {min_count} 次，实际 {len(hits)} 次（实际事件 {sorted(set(vals))}）"]
    if max_count is not None and len(hits) > int(max_count):
        return [f"窗口 {item['win']} 内期望出现 {label} 至多 {int(max_count)} 次，实际 {len(hits)} 次"]
    return []


def _check_param(outs: list[dict], item: dict, n: int) -> list[str]:
    seg = _segment(outs, item, n)
    param_id = int(item.get("param_id", C.PARAM_TILT_WARN_CDEG))
    value = int(item["value_cdeg"])
    tol = int(item.get("tol", 0))
    hits = [(int(o["param_id"]), int(o["param_value"])) for o in seg if int(o["param_id"]) == param_id]
    if not hits:
        return [f"窗口 {item['win']} 内未观察到 param_id={param_id} 的参数写入（实际 param_id 集合 {sorted({int(o['param_id']) for o in seg})}）"]
    good = [v for _pid, v in hits if abs(v - value) <= tol]
    if not good:
        return [f"窗口 {item['win']} 内 param_id={param_id} 的写入值应为 {value}±{tol}，实际 {sorted({v for _p, v in hits})}"]
    return []


def _check_const(outs: list[dict], item: dict, n: int) -> list[str]:
    key = str(item.get("key", "servo1_cdeg"))
    seg = _segment(outs, item, n)
    vals = [int(o[key]) for o in seg]
    first = vals[0]
    tol = int(item.get("tol", 0))
    if any(abs(v - first) > tol for v in vals):
        return [f"{key} 在窗口 {item['win']} 内应保持恒定 {first}±{tol}，实际范围 {min(vals)}..{max(vals)}"]
    target = item.get("target_cdeg")
    if target is not None and abs(first - int(target)) > int(item.get("tol", 200)):
        return [f"{key} 在窗口 {item['win']} 内应保持 {int(target)}，实际 {first}"]
    return []


def _check_monotonic(outs: list[dict], item: dict, n: int) -> list[str]:
    key = _servo_key(item.get("channel", 1))
    seg = _segment(outs, item, n)
    vals = [int(o[key]) for o in seg]
    direction = item.get("direction", "up")
    max_step = int(item.get("max_step", 750))
    min_total = int(item.get("min_total", 0))
    diffs = [vals[i + 1] - vals[i] for i in range(len(vals) - 1)]
    if direction == "up":
        bad = [d for d in diffs if d < -20]
        if bad:
            return [f"{key} 在窗口 {item['win']} 内应单调不减，实际出现 {bad[:3]} 的下跳"]
        big = [d for d in diffs if d > max_step + 20]
        if big:
            return [f"{key} 在窗口 {item['win']} 内单帧增量应 ≤ {max_step}（Safety slew），实际 {big[:3]}"]
        total = vals[-1] - vals[0]
    else:
        bad = [d for d in diffs if d > 20]
        if bad:
            return [f"{key} 在窗口 {item['win']} 内应单调不增，实际出现 {bad[:3]} 的上跳"]
        total = vals[0] - vals[-1]
    if total < min_total:
        return [f"{key} 在窗口 {item['win']} 内累计变化量 {total} 小于期望 {min_total}（逻辑未产生足够动作）"]
    return []


def _trunc_div(a: int, b: int) -> int:
    if b == 0:
        raise OracleError("比例判据中出现除零（参数非法）")
    q = abs(a) // abs(b)
    return -q if (a < 0) != (b < 0) else q


def _check_proportional(outs: list[dict], inputs: list[dict], item: dict, n: int) -> list[str]:
    key = _servo_key(item.get("channel", 1))
    gain = int(item["gain_pct"])
    db = int(item["deadband_cdeg"])
    clamp = int(item["clamp_cdeg"])
    tol = int(item.get("tol", 200))
    a, b = _win(item, n)
    problems = []
    for idx in range(a, b):
        pitch = int(inputs[idx].get("pitch_cdeg", 0))
        p = pitch
        if p > clamp:
            p = clamp
        if p < -clamp:
            p = -clamp
        if p > db:
            expected = SERVO_HOME - _trunc_div(p * gain, 100)
        elif p < -db:
            expected = SERVO_HOME - _trunc_div(p * gain, 100)
        else:
            expected = SERVO_HOME
        got = int(outs[idx][key])
        if abs(got - expected) > tol:
            problems.append(
                f"{key} 第 {idx} 帧应为 {expected}±{tol}（pitch={pitch} cdeg，比例控制），实际 {got}"
            )
            if len(problems) >= 3:
                break
    return problems


def _check_steps(outs: list[dict], item: dict, n: int) -> list[str]:
    """One sequential-action stage: real motion in the commanded direction + stable hold."""
    start = int(item["start"])
    end = int(item["end"])
    target = int(item["target_cdeg"])
    tol = int(item.get("tol", 220))
    min_step = int(item.get("min_step", 500))
    if not (0 <= start < end <= n):
        raise OracleError(f"步骤窗口 {start}..{end} 越界（共 {n} 帧）")
    problems: list[str] = []
    prev = int(outs[start - 1]["servo1_cdeg"]) if start > 0 else SERVO_HOME
    probe = min(start + 10, end - 1)
    reached = int(outs[probe]["servo1_cdeg"])
    diff = target - prev
    if abs(diff) <= 800:
        if abs(reached - target) > tol:
            problems.append(f"第 {start} 帧起目标 {target}±{tol}，第 {probe} 帧实际 {reached}")
    else:
        moved = reached - prev
        if moved * diff <= 0:
            problems.append(
                f"第 {start} 帧起应朝 {target} 方向动作，实际从 {prev} 变到 {reached}（方向相反）"
            )
        elif abs(moved) < min_step:
            problems.append(f"第 {start} 帧起应向 {target} 至少移动 {min_step}，实际仅 {moved}")
    stable_from = start + 11
    if end - stable_from >= 3:
        vals = [int(outs[i]["servo1_cdeg"]) for i in range(stable_from, end)]
        if max(vals) - min(vals) > max(tol, 200):
            problems.append(f"保持段 [{stable_from},{end}) 应稳定，实际波动 {min(vals)}..{max(vals)}")
    return problems


def _check_min_move(outs: list[dict], item: dict, n: int) -> list[str]:
    key = _servo_key(item.get("channel", 1))
    seg = _segment(outs, item, n)
    vals = [int(o[key]) for o in seg]
    delta = max(vals) - min(vals)
    need = int(item.get("min_delta", 500))
    if delta < need:
        return [f"{key} 在窗口 {item['win']} 内应至少移动 {need} cdeg，实际仅 {delta}（{min(vals)}..{max(vals)}）"]
    return []


# ---------------------------------------------------------------------------
# oracle implementations (20 deterministic behavioural judgements)
# ---------------------------------------------------------------------------
OracleFn = Callable[[dict, list, list], tuple[bool, str]]


def _collect(problems: Iterable[str], ok_msg: str) -> tuple[bool, str]:
    items = [p for p in problems if p]
    if items:
        return False, "；".join(items[:4])
    return True, ok_msg


def _engine(args: dict, outs: list, ins: list, *, keys: tuple[str, ...]) -> list[str]:
    n = len(outs)
    problems: list[str] = []
    if "servo" in keys:
        for item in args.get("servo", []) or []:
            problems += _check_servo(outs, item, n)
    if "servo_pair" in keys:
        for item in args.get("servo_pair", []) or []:
            problems += _check_servo_pair(outs, item, n)
    if "alarm" in keys:
        for item in args.get("alarm", []) or []:
            problems += _check_alarm(outs, item, n)
    if "led_on" in keys:
        for item in args.get("led_on", []) or []:
            problems += _check_led(outs, item, n, "led_on_mask")
    if "led_blink" in keys:
        for item in args.get("led_blink", []) or []:
            problems += _check_led(outs, item, n, "led_blink_mask")
    if "event" in keys:
        for item in args.get("event", []) or []:
            problems += _check_event(outs, item, n)
    if "param" in keys:
        for item in args.get("param", []) or []:
            problems += _check_param(outs, item, n)
    if "const_hold" in keys:
        for item in args.get("const_hold", []) or []:
            problems += _check_const(outs, item, n)
    if "monotonic" in keys:
        for item in args.get("monotonic", []) or []:
            problems += _check_monotonic(outs, item, n)
    if "proportional" in keys:
        for item in args.get("proportional", []) or []:
            problems += _check_proportional(outs, ins, item, n)
    if "min_move" in keys:
        for item in args.get("min_move", []) or []:
            problems += _check_min_move(outs, item, n)
    if "steps" in keys:
        for item in args.get("steps", []) or []:
            problems += _check_steps(outs, item, n)
    return problems


def _o_servo_track_windows(args, outs, ins):
    """多窗口舵机目标跟踪（含可选告警/LED/事件断言）。"""
    if not args.get("servo"):
        raise OracleError("servo_track_windows 需要 args.servo")
    problems = _engine(args, outs, ins, keys=("servo", "alarm", "led_on", "led_blink", "event", "min_move"))
    return _collect(problems, "各窗口舵机目标与告警状态均符合规则")


def _o_servo_plateau_sequence(args, outs, ins):
    """顺序动作平台：每个关键帧平台末端舵机应稳定在目标角度。"""
    plateaus = args.get("plateaus")
    if not plateaus:
        raise OracleError("servo_plateau_sequence 需要 args.plateaus")
    problems: list[str] = []
    targets = []
    for item in plateaus:
        item = dict(item)
        item.setdefault("mode", "last")
        problems += _check_servo(outs, item, len(outs))
        targets.append(int(item["target_cdeg"]))
    if len(set(targets)) < 2:
        problems.append("关键帧目标角度必须至少有两种不同取值（否则无法判定顺序动作）")
    problems += _engine(args, outs, ins, keys=("alarm", "led_on", "led_blink", "event", "const_hold"))
    return _collect(problems, f"{len(plateaus)} 个关键帧平台均到达目标姿态")


def _o_servo_home_recovery(args, outs, ins):
    """危险窗执行动作 / 恢复窗回中位。"""
    problems = _engine(args, outs, ins, keys=("servo", "alarm", "led_on", "led_blink", "min_move"))
    recover = args.get("recovery")
    if recover:
        for item in recover:
            item = dict(item)
            item.setdefault("target_cdeg", SERVO_HOME)
            item.setdefault("tol", 200)
            problems += _check_servo(outs, item, len(outs))
    if not problems:
        return True, "危险窗口动作正确且恢复窗口已回中位"
    return _collect(problems, "")


def _o_alarm_window(args, outs, ins):
    """告警等级窗口判据（等于/不低于/不高于，含清零窗口）。"""
    if not args.get("alarm"):
        raise OracleError("alarm_window 需要 args.alarm")
    problems = _engine(args, outs, ins, keys=("alarm", "servo", "led_on"))
    return _collect(problems, "告警等级在各窗口内符合期望")


def _o_alarm_hysteresis(args, outs, ins):
    """双阈值迟滞：超过高阈值后报警，回落中途保持，低于低阈值才解除。"""
    args = dict(args)
    high_level = int(args.get("high_level", 2))
    stages = args.get("stages") or []
    if len(stages) < 3:
        raise OracleError("alarm_hysteresis 需要至少 3 个阶段窗口")
    problems = _engine(args, outs, ins, keys=("alarm", "led_on", "servo"))
    states = []
    for stage in stages:
        seg = _segment(outs, stage, len(outs))
        level = int(seg[-1]["alarm_level"])
        states.append(level)
        if level >= high_level:
            states[-1] = 1
        elif level == 0:
            states[-1] = 0
        else:
            states[-1] = -1
    expected = args.get("expected_states")
    if expected and states != list(expected):
        problems.append(f"迟滞状态序列应为 {expected}，实际 {states}（1=报警,0=解除,-1=中间值）")
    elif any(s == -1 for s in states):
        problems.append(f"迟滞状态序列出现非法中间告警等级：{states}")
    return _collect(problems, "双阈值迟滞行为正确（上升触发、回差保持、回落解除）")


def _o_alarm_ladder(args, outs, ins):
    """三级分级：按 Safe→Warning→Danger→降级 的有序告警等级阶梯。"""
    stages = args.get("stages")
    if not stages or len(stages) < 3:
        raise OracleError("alarm_ladder 需要至少 3 个阶段")
    problems = _engine(args, outs, ins, keys=("alarm", "servo", "led_on"))
    levels = []
    for stage in stages:
        seg = _segment(outs, stage, len(outs))
        levels.append(int(seg[-1]["alarm_level"]))
    expect_sequence = args.get("levels")
    if expect_sequence:
        wrong = [(i, levels[i], int(expect_sequence[i])) for i in range(min(len(levels), len(expect_sequence))) if levels[i] != int(expect_sequence[i])]
        if wrong:
            problems.append(f"分级告警序列应为 {expect_sequence}，实际 {levels}（首个不符：阶段{wrong[0][0]} 期望{wrong[0][2]} 实际{wrong[0][1]}）")
    return _collect(problems, "三级分级监护状态机逐级升级/降级正确")


def _o_led_mask_windows(args, outs, ins):
    """LED 常亮掩码窗口判据（应点亮/应熄灭/精确相等）。"""
    if not args.get("led_on"):
        raise OracleError("led_mask_windows 需要 args.led_on")
    problems = _engine(args, outs, ins, keys=("led_on", "alarm", "servo"))
    return _collect(problems, "LED 常亮掩码在复合条件窗口内正确")


def _o_led_blink_windows(args, outs, ins):
    """LED 闪烁掩码窗口判据。"""
    if not args.get("led_blink"):
        raise OracleError("led_blink_windows 需要 args.led_blink")
    problems = _engine(args, outs, ins, keys=("led_blink", "alarm", "servo", "led_on"))
    return _collect(problems, "LED 闪烁掩码符合期望")


def _o_event_in_window(args, outs, ins):
    """事件码在时间窗内出现次数判据。"""
    if not args.get("event"):
        raise OracleError("event_in_window 需要 args.event")
    problems = _engine(args, outs, ins, keys=("event", "led_on", "servo", "alarm"))
    return _collect(problems, "事件码在指定时间窗内按期望次数发出")


def _o_event_rising_edge(args, outs, ins):
    """上升沿单次事件：条件持续期间只发一次（受内核 500ms 冷却约束）。"""
    problems = _engine(args, outs, ins, keys=("event", "led_on"))
    edge = args.get("edge")
    if edge:
        seg = _segment(outs, edge, len(outs))
        code = int(edge.get("code", args.get("code", 1)))
        count = sum(1 for frame in seg if int(frame["event_code"]) == code)
        if count != 1:
            problems.append(f"窗口 {edge['win']} 内事件码 {code} 应恰好发送 1 次（上升沿），实际 {count} 次")
    return _collect(problems, "事件按上升沿单次发送")


def _o_param_write_value(args, outs, ins):
    """主程序通过 set_tilt_warn 写入的阈值参数判据。"""
    if not args.get("param"):
        raise OracleError("param_write_value 需要 args.param")
    problems = _engine(args, outs, ins, keys=("param", "led_on", "event", "servo"))
    return _collect(problems, "阈值参数写入值正确（param_id=1）")


def _o_proportional_track(args, outs, ins):
    """比例回正跟踪：按俯仰角偏差逐帧核对舵机输出（死区+增益+限幅）。"""
    if not args.get("proportional"):
        raise OracleError("proportional_track 需要 args.proportional")
    problems = _engine(args, outs, ins, keys=("proportional", "min_move", "alarm"))
    return _collect(problems, "比例姿态回正输出与期望公式逐帧一致")


def _o_ramp_monotonic(args, outs, ins):
    """斜坡扫描：单调方向、单帧步长上限与累计行程。"""
    if not args.get("monotonic"):
        raise OracleError("ramp_monotonic 需要 args.monotonic")
    problems = _engine(args, outs, ins, keys=("monotonic", "servo", "min_move"))
    return _collect(problems, "斜坡扫描单调性与步长符合期望")


def _o_slew_and_motion(args, outs, ins):
    """安全限速包络 + 确实产生动作（不允许空逻辑蒙混过关）。"""
    problems = _engine(args, outs, ins, keys=("servo", "min_move", "const_hold"))
    slew = args.get("slew") or {}
    max_step = int(slew.get("max_step_cdeg", 750))
    for key in ("servo1_cdeg", "servo2_cdeg"):
        vals = [int(o[key]) for o in outs]
        for i in range(len(vals) - 1):
            if abs(vals[i + 1] - vals[i]) > max_step + 20:
                problems.append(f"{key} 第 {i}->{i+1} 帧跳变 {abs(vals[i + 1] - vals[i])} 超过 Safety slew 上限 {max_step}")
                break
    return _collect(problems, "输出满足安全限速且产生了预期动作")


def _o_permit_windows(args, outs, ins):
    """多条件安全许可：许可窗输出设定姿态，拒绝窗回安全中位并告警。"""
    problems = _engine(args, outs, ins, keys=("servo", "servo_pair", "alarm", "led_blink", "led_on"))
    if not args.get("servo") and not args.get("servo_pair"):
        raise OracleError("permit_windows 需要 servo 或 servo_pair 断言")
    return _collect(problems, "许可条件满足时输出设定姿态、不满足时回安全中位")


def _o_mode_toggle_windows(args, outs, ins):
    """按键模式切换：各阶段应稳定在不同预设上，且预设互不相同。"""
    plateaus = args.get("plateaus")
    if not plateaus or len(plateaus) < 2:
        raise OracleError("mode_toggle_windows 需要至少 2 个阶段")
    problems: list[str] = []
    targets = []
    for item in plateaus:
        item = dict(item)
        item.setdefault("mode", "last")
        problems += _check_servo(outs, item, len(outs))
        targets.append(int(item["target_cdeg"]))
    if len(set(targets)) < 2:
        problems.append("两个模式的目标角度必须不同")
    problems += _engine(args, outs, ins, keys=("alarm", "led_on", "led_blink", "const_hold"))
    return _collect(problems, "按键切换后各模式姿态与指示灯正确")


def _o_lux_ladder_windows(args, outs, ins):
    """光照分档：不同环境光区间使用不同 LED 掩码。"""
    if not args.get("led_on"):
        raise OracleError("lux_ladder_windows 需要 args.led_on")
    problems = _engine(args, outs, ins, keys=("led_on", "alarm", "servo"))
    return _collect(problems, "光照分档照明与告警符合期望")


def _o_shock_response(args, outs, ins):
    """冲击/振动响应：冲击窗回安全姿态并最高级告警，平稳窗回到工作姿态。"""
    problems = _engine(args, outs, ins, keys=("servo", "servo_pair", "alarm", "led_on", "min_move"))
    if not args.get("servo") and not args.get("servo_pair"):
        raise OracleError("shock_response 需要 servo/servo_pair 断言")
    return _collect(problems, "冲击时保护动作与平稳时工作姿态均正确")


def _o_safe_hold_after_stop(args, outs, ins):
    """单次执行：动作序列完成后 stop，输出应保持最终姿态不变。"""
    tail = args.get("tail")
    if not tail:
        raise OracleError("safe_hold_after_stop 需要 args.tail")
    problems = _engine(args, outs, ins, keys=("servo", "alarm", "led_on", "const_hold", "steps"))
    for item in tail:
        item = dict(item)
        item.setdefault("key", "servo1_cdeg")
        item.setdefault("tol", 0)
        problems += _check_const(outs, item, len(outs))
    return _collect(problems, "单次动作完成后输出保持稳定（stop 语义正确）")


def _o_servo_step_direction(args, outs, ins):
    """顺序/保持动作：每个阶段在正确方向上产生真实位移，并在保持段稳定。

    同时兼容两种合法实现风格：
      * 每拍持续输出目标角度（servo 逐步逼近并停在目标）；
      * 输出一次目标后 ``wait`` 保持（VM 休眠期间输出冻结在上一步的安全值）。
    因此既不会产生假阴性，又要求真实动作（空逻辑必然失败）。
    """
    if not args.get("steps"):
        raise OracleError("servo_step_direction 需要 args.steps")
    problems = _engine(
        args,
        outs,
        ins,
        keys=("steps", "servo", "alarm", "led_on", "led_blink", "const_hold", "event", "min_move"),
    )
    return _collect(problems, "顺序动作各阶段的动作方向、位移与保持稳定均正确")


ORACLES: dict[str, OracleFn] = {
    "servo_track_windows": _o_servo_track_windows,
    "servo_plateau_sequence": _o_servo_plateau_sequence,
    "servo_home_recovery": _o_servo_home_recovery,
    "alarm_window": _o_alarm_window,
    "alarm_hysteresis": _o_alarm_hysteresis,
    "alarm_ladder": _o_alarm_ladder,
    "led_mask_windows": _o_led_mask_windows,
    "led_blink_windows": _o_led_blink_windows,
    "event_in_window": _o_event_in_window,
    "event_rising_edge": _o_event_rising_edge,
    "param_write_value": _o_param_write_value,
    "proportional_track": _o_proportional_track,
    "ramp_monotonic": _o_ramp_monotonic,
    "slew_and_motion": _o_slew_and_motion,
    "permit_windows": _o_permit_windows,
    "mode_toggle_windows": _o_mode_toggle_windows,
    "lux_ladder_windows": _o_lux_ladder_windows,
    "shock_response": _o_shock_response,
    "safe_hold_after_stop": _o_safe_hold_after_stop,
    "servo_step_direction": _o_servo_step_direction,
    # 20th: composite of the generic window engine for bespoke families
    "custom_windows": lambda args, outs, ins: _collect(
        _engine(
            args,
            outs,
            ins,
            keys=(
                "servo", "servo_pair", "alarm", "led_on", "led_blink", "event",
                "param", "const_hold", "monotonic", "proportional", "min_move",
            ),
        ),
        "自定义窗口断言全部通过",
    ),
}
ORACLE_IDS: list[str] = sorted(ORACLES)


def evaluate_trace_oracle(
    task: dict,
    safe_outs: list[dict],
    input_frames: list[dict],
) -> tuple[bool, str]:
    """Deterministic behavioural verdict for one trace (True, reason) / (False, reason)."""
    try:
        oracle = task.get("oracle") or {}
        oid = oracle.get("id")
        fn = ORACLES.get(str(oid))
        if fn is None:
            return False, f"未知 oracle_id={oid!r}（有效值：{ORACLE_IDS}）"
        if not isinstance(safe_outs, list) or not isinstance(input_frames, list):
            return False, "safe_outs / input_frames 必须是列表"
        if len(safe_outs) != len(input_frames):
            return False, f"帧数不一致：safe_outs={len(safe_outs)} input_frames={len(input_frames)}"
        if not safe_outs:
            return False, "空 trace，无法判定"
        required = ("servo1_cdeg", "servo2_cdeg", "led_on_mask", "led_blink_mask", "alarm_level")
        missing = [k for k in required if k not in safe_outs[0]]
        if missing:
            return False, f"safe_outs 缺少字段 {missing}"
        ok, msg = fn(oracle.get("args") or {}, safe_outs, input_frames)
        return bool(ok), msg
    except OracleError as exc:
        return False, f"oracle 参数/窗口非法：{exc}"
    except (KeyError, TypeError, ValueError) as exc:
        return False, f"oracle 求值异常：{type(exc).__name__}: {exc}"


def oracle_signature(task: dict) -> str:
    """Stable human-readable description of what the oracle checks (audit aid)."""
    oracle = task.get("oracle") or {}
    return f"{oracle.get('id')}::{sorted((oracle.get('args') or {}).keys())}"


__all__ = [
    "make_stimulus",
    "evaluate_trace_oracle",
    "task_to_prompt_view",
    "oracle_signature",
    "ORACLES",
    "ORACLE_IDS",
    "OracleError",
]

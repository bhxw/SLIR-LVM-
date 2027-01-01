"""Expert scenario template catalogue (17 templates built from SLIR primitives).

Each template is a *program family* parameterised by a small JSON-Schema object:

    id, name, title_zh, description_zh, schema, tags, build(params) -> SLIR text

Parameters are validated strictly (type / minimum / maximum / enum / items /
required / additionalProperties) before rendering; out-of-range values raise
``SlirCompileError(code="PARAM_RANGE" / "PARAM_MISSING")``.

Angle parameters are expressed in **degrees** (float) and rendered into SLIR
decimal literals with exactly one decimal digit (``f"{v:.1f}"``), so the
cdeg fixed-point convention of the VM is never violated (`15.0` -> 1500 cdeg).
"""
from __future__ import annotations

from typing import Any, Callable

from compiler.errors import SlirCompileError, make_error

# ---------------------------------------------------------------------------
# parameter validation (dependency-free strict JSON-Schema subset)
# ---------------------------------------------------------------------------
_TYPE_OK = {
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def _param_error(msg: str, code: str = "PARAM_RANGE", field: str = "") -> SlirCompileError:
    where = f"参数 '{field}'：" if field else ""
    return SlirCompileError([make_error(code, where + msg)])


def validate_params(schema: dict, params: dict | None, *, template_title: str = "") -> dict:
    """Validate + fill defaults; returns a new dict (never mutates the input)."""
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise _param_error("模板参数必须是 JSON 对象", "PARAM_RANGE")
    props: dict[str, dict] = schema.get("properties", {})
    required = set(schema.get("required", []))
    unknown = set(params) - set(props)
    if unknown and schema.get("additionalProperties", False) is False:
        raise _param_error(f"未知字段 {sorted(unknown)}（该模板只接受 {sorted(props)}）", "PARAM_RANGE")
    out: dict[str, Any] = {}
    for key, spec in props.items():
        if key not in params or params[key] is None:
            if "default" in spec:
                out[key] = spec["default"]
                continue
            if key in required:
                raise _param_error("缺少必需参数", "PARAM_MISSING", key)
            continue
        value = params[key]
        _validate_value(spec, value, key)
        out[key] = value
    return out


def _validate_value(spec: dict, value: Any, field: str) -> None:
    ptype = spec.get("type")
    if ptype == "array":
        if not isinstance(value, list):
            raise _param_error(f"应为数组，实际 {type(value).__name__}", "PARAM_RANGE", field)
        min_items = spec.get("minItems")
        max_items = spec.get("maxItems")
        if min_items is not None and len(value) < min_items:
            raise _param_error(f"数组长度 {len(value)} 小于 {min_items}", "PARAM_RANGE", field)
        if max_items is not None and len(value) > max_items:
            raise _param_error(f"数组长度 {len(value)} 大于 {max_items}", "PARAM_RANGE", field)
        item_spec = spec.get("items")
        if isinstance(item_spec, dict):
            for idx, item in enumerate(value):
                _validate_value(item_spec, item, f"{field}[{idx}]")
        return
    if ptype == "object":
        if not isinstance(value, dict):
            raise _param_error(f"应为对象，实际 {type(value).__name__}", "PARAM_RANGE", field)
        props = spec.get("properties", {})
        for req in spec.get("required", []):
            if req not in value:
                raise _param_error(f"缺少必需子字段 '{req}'", "PARAM_MISSING", field)
        if spec.get("additionalProperties", False) is False:
            extra = set(value) - set(props)
            if extra:
                raise _param_error(f"包含多余子字段 {sorted(extra)}", "PARAM_RANGE", field)
        for sub_key, sub_spec in props.items():
            if sub_key in value:
                _validate_value(sub_spec, value[sub_key], f"{field}.{sub_key}")
        return
    checker = _TYPE_OK.get(str(ptype))
    if checker is None:
        raise _param_error(f"schema 类型非法 {ptype!r}", "INTERNAL", field)
    # integers are accepted for number fields (e.g. 90 for 90.0 degrees)
    if ptype == "number" and isinstance(value, int) and not isinstance(value, bool):
        pass
    elif not checker(value):
        raise _param_error(f"类型应为 {ptype}，实际 {type(value).__name__}", "PARAM_RANGE", field)
    if "enum" in spec and value not in spec["enum"]:
        raise _param_error(f"取值 {value!r} 不在允许集合 {spec['enum']} 内", "PARAM_RANGE", field)
    if "minimum" in spec and float(value) < float(spec["minimum"]):
        raise _param_error(f"取值 {value} 小于下限 {spec['minimum']}", "PARAM_RANGE", field)
    if "maximum" in spec and float(value) > float(spec["maximum"]):
        raise _param_error(f"取值 {value} 大于上限 {spec['maximum']}", "PARAM_RANGE", field)


# ---------------------------------------------------------------------------
# SLIR literal renderers
# ---------------------------------------------------------------------------
def deg(value: Any) -> str:
    """Degrees -> SLIR decimal literal with 1 decimal digit (15 -> '15.0')."""
    return f"{round(float(value), 1):.1f}"


def cdeg(value: Any) -> int:
    """Degrees -> integer cdeg literal (15 -> 1500) for var initialisers."""
    return int(round(float(value) * 100))


def iv(value: Any) -> str:
    return str(int(value))


def _p(schema: dict) -> dict:
    return schema


# ---------------------------------------------------------------------------
# builders
# ---------------------------------------------------------------------------
def _b_tilt_interlock(p: dict) -> str:
    return f"""task tilt_interlock
period 50 ms
var cnt = 0
if pitch() > {deg(p['warn_deg'])} then
  if cnt < {iv(p['confirm_frames'] + 8)} then
    set cnt = cnt + 1
  end
else
  set cnt = 0
end
if cnt >= {iv(p['confirm_frames'])} then
  write servo1 ( {deg(p['danger_deg'])} )
  write alarm ( {iv(p['alarm_level'])} )
  write led_on ( {iv(p['led_mask'])} )
else
  write servo1 ( {deg(p['safe_deg'])} )
  write alarm ( 0 )
  write led_on ( 0 )
end
"""


def _b_hysteresis_alarm(p: dict) -> str:
    return f"""task hysteresis_alarm
period 50 ms
var hot = 0
if hot == 0 then
  if pitch() > {deg(p['hi_deg'])} then
    set hot = 1
  end
else
  if pitch() < {deg(p['lo_deg'])} then
    set hot = 0
  end
end
if hot == 1 then
  write alarm ( {iv(p['alarm_level'])} )
  write led_on ( {iv(p['led_mask'])} )
else
  write alarm ( 0 )
  write led_on ( 0 )
end
"""


def _b_pose_sequence(p: dict) -> str:
    channel = p["channel"]
    lines = ["task pose_sequence", "period 50 ms"]
    for frame in p["keyframes"]:
        lines.append(f"write {channel} ( {deg(frame['angle_deg'])} )")
        lines.append(f"wait {int(frame['hold_ms'])} ms")
    if p.get("single_shot"):
        lines.append("stop")
    return "\n".join(lines) + "\n"


def _b_gesture_action(p: dict) -> str:
    btn = p.get("gate_button", "btn0")
    return f"""task gesture_action
period 50 ms
var st = 0
if st == 0 then
  if roll() > {deg(p['roll_deg'])} and {btn}() == 0 then
    set st = 1
  end
end
if st == 1 then
  write servo1 ( {deg(p['action_a_deg'])} )
  write led_on ( {iv(p['led_mask'])} )
  wait {int(p['action_hold_ms'])} ms
  write servo1 ( {deg(p['action_b_deg'])} )
  write led_on ( 0 )
  wait {int(p['action_hold_ms'])} ms
  set st = 2
end
if st == 2 then
  wait {int(p['cooldown_ms'])} ms
  set st = 0
end
"""


def _b_proportional_level(p: dict) -> str:
    channel = p["channel"]
    return f"""task proportional_level
period 50 ms
var p = 0
set p = pitch()
if p > {deg(p['clamp_deg'])} then
  set p = {deg(p['clamp_deg'])}
end
if p < -{deg(p['clamp_deg'])} then
  set p = -{deg(p['clamp_deg'])}
end
if p > {deg(p['deadband_deg'])} then
  write {channel} ( 90.0 - (p * {iv(p['gain_pct'])}) / 100 )
else
  if p < -{deg(p['deadband_deg'])} then
    write {channel} ( 90.0 - (p * {iv(p['gain_pct'])}) / 100 )
  else
    write {channel} ( 90.0 )
  end
end
"""


def _b_lux_tilt_combo(p: dict) -> str:
    return f"""task lux_tilt_combo
period 50 ms
if lux() < {iv(p['lux_threshold'])} and pitch() > {deg(p['pitch_deg'])} then
  write led_on ( {iv(p['led_combo_mask'])} )
  write alarm ( {iv(p['alarm_level'])} )
else
  write led_on ( {iv(p['led_idle_mask'])} )
  write alarm ( 0 )
end
"""


def _b_three_level_monitor(p: dict) -> str:
    return f"""task three_level_monitor
period 50 ms
var lvl = 0
var cnt = 0
if lvl == 0 then
  if pitch() > {deg(p['warn_deg'])} then
    set cnt = cnt + 1
    if cnt >= {iv(p['confirm_frames'])} then
      set lvl = 1
      set cnt = 0
    end
  else
    set cnt = 0
  end
end
if lvl == 1 then
  if pitch() > {deg(p['danger_deg'])} then
    set cnt = cnt + 1
    if cnt >= {iv(p['confirm_frames'])} then
      set lvl = 2
      set cnt = 0
    end
  else
    if pitch() < {deg(p['warn_release_deg'])} then
      set lvl = 0
      set cnt = 0
    end
  end
end
if lvl == 2 then
  if pitch() < {deg(p['danger_release_deg'])} then
    set lvl = 1
    set cnt = 0
  end
end
if lvl == 0 then
  write alarm ( 0 )
  write servo1 ( {deg(p['safe_servo_deg'])} )
end
if lvl == 1 then
  write alarm ( 1 )
  write servo1 ( {deg(p['warn_servo_deg'])} )
end
if lvl == 2 then
  write alarm ( 3 )
  write servo1 ( {deg(p['danger_servo_deg'])} )
end
"""


def _b_param_adjust(p: dict) -> str:
    btn = p.get("button", "btn0")
    lines = [
        "task param_adjust",
        "period 50 ms",
        f"if {btn}() == 1 then",
        f"  set_tilt_warn ( {deg(p['new_warn_deg'])} )",
        f"  write led_on ( {iv(p['feedback_led_mask'])} )",
    ]
    if int(p.get("event_code", 0)) > 0:
        lines.append(f"  emit {iv(p['event_code'])}")
    lines += ["else", "  write led_on ( 0 )", "end"]
    return "\n".join(lines) + "\n"


def _b_mode_toggle(p: dict) -> str:
    btn = p.get("button", "btn0")
    return f"""task mode_toggle
period 50 ms
var m = 0
var prev = 0
if {btn}() == 1 and prev == 0 then
  if m == 0 then
    set m = 1
  else
    set m = 0
  end
end
set prev = {btn}()
if m == 0 then
  write servo1 ( {deg(p['preset_a_deg'])} )
  write led_on ( {iv(p['led_a_mask'])} )
else
  write servo1 ( {deg(p['preset_b_deg'])} )
  write led_on ( {iv(p['led_b_mask'])} )
end
"""


def _b_reciprocate_patrol(p: dict) -> str:
    lines = ["task reciprocate_patrol", "period 50 ms"]
    inner = [
        f"write servo1 ( {deg(p['pose_a_deg'])} )",
        f"wait {int(p['hold_ms'])} ms",
        f"write servo1 ( {deg(p['pose_b_deg'])} )",
        f"wait {int(p['hold_ms'])} ms",
    ]
    cycles = int(p["cycles"])
    if cycles == 1:
        lines += inner
    else:
        lines.append(f"repeat {cycles} times")
        lines += ["  " + ln for ln in inner]
        lines.append("end")
    if p.get("single_shot"):
        lines.append("stop")
    return "\n".join(lines) + "\n"


def _b_safety_permit(p: dict) -> str:
    return f"""task safety_permit
period 50 ms
if mpu_ok() == 1 and btn1() == 0 and roll() < {deg(p['roll_tol_deg'])} and roll() > -{deg(p['roll_tol_deg'])} then
  write servo1 ( {deg(p['permit_servo1_deg'])} )
  write servo2 ( {deg(p['permit_servo2_deg'])} )
  write alarm ( 0 )
else
  write servo1 ( {deg(p['home_deg'])} )
  write servo2 ( {deg(p['home_deg'])} )
  write alarm ( {iv(p['deny_alarm_level'])} )
end
"""


def _b_emit_event_sync(p: dict) -> str:
    return f"""task emit_event_sync
period 50 ms
var hot = 0
if pitch() > {deg(p['trigger_deg'])} then
  if hot == 0 then
    emit {iv(p['event_code'])}
    set hot = 1
  end
else
  set hot = 0
end
if hot == 1 then
  write led_on ( {iv(p['led_mask'])} )
else
  write led_on ( 0 )
end
"""


def _b_estop_response(p: dict) -> str:
    return f"""task estop_response
period 50 ms
if btn1() == 1 then
  write alarm ( 3 )
  write led_on ( 15 )
  write servo1 ( {deg(p['home_deg'])} )
  write servo2 ( {deg(p['home_deg'])} )
else
  if mpu_ok() == 1 then
    write servo1 ( {deg(p['work_servo1_deg'])} )
    write servo2 ( {deg(p['work_servo2_deg'])} )
    write alarm ( 0 )
    write led_on ( 0 )
  else
    write servo1 ( {deg(p['home_deg'])} )
    write servo2 ( {deg(p['home_deg'])} )
    write alarm ( 2 )
  end
end
"""


def _b_ramp_sweep(p: dict) -> str:
    low_c = cdeg(p["low_deg"])
    high_c = cdeg(p["high_deg"])
    step_c = cdeg(p["step_deg"])
    channel = p["channel"]
    return f"""task ramp_sweep
period 50 ms
var pos = {low_c}
if pos < {high_c} then
  set pos = pos + {step_c}
else
  set pos = {low_c}
end
write {channel} ( pos )
"""


def _b_dual_channel_pose(p: dict) -> str:
    return f"""task dual_channel_pose
period 50 ms
if pitch() > {deg(p['pitch_deg'])} then
  write servo1 ( {deg(p['forward_servo1_deg'])} )
  write servo2 ( {deg(p['forward_servo2_deg'])} )
else
  if pitch() < -{deg(p['pitch_deg'])} then
    write servo1 ( {deg(p['backward_servo1_deg'])} )
    write servo2 ( {deg(p['backward_servo2_deg'])} )
  else
    write servo1 ( {deg(p['home_deg'])} )
    write servo2 ( {deg(p['home_deg'])} )
  end
end
"""


def _b_lux_ladder(p: dict) -> str:
    return f"""task lux_ladder
period 50 ms
if lux() < {iv(p['dark_lux'])} then
  write led_on ( {iv(p['dark_mask'])} )
  write alarm ( {iv(p['dark_alarm_level'])} )
else
  if lux() < {iv(p['dim_lux'])} then
    write led_on ( {iv(p['dim_mask'])} )
    write alarm ( 0 )
  else
    write led_on ( 0 )
    write alarm ( 0 )
  end
end
"""


def _b_shock_guard(p: dict) -> str:
    return f"""task shock_guard
period 50 ms
if acc() > {iv(p['acc_threshold_mg'])} or gyro() > {iv(p['gyro_threshold_dps10'])} then
  write servo1 ( {deg(p['home_deg'])} )
  write alarm ( 3 )
  write led_on ( 15 )
else
  write servo1 ( {deg(p['work_deg'])} )
  write alarm ( 0 )
  write led_on ( 0 )
end
"""


# ---------------------------------------------------------------------------
# catalogue
# ---------------------------------------------------------------------------
_SERVO_DEG = {"type": "number", "minimum": 0, "maximum": 180}

_TEMPLATES: list[dict] = [
    {
        "id": 1,
        "name": "tilt_interlock",
        "title_zh": "倾角保护联锁",
        "description_zh": "俯仰角超过阈值并持续若干拍后，舵机1转到安全姿态并亮告警灯、抬告警等级；倾角回落则回到中位并清告警。适用于倾倒/过倾保护联锁。",
        "tags": ["倾角", "俯仰角", "联锁", "保护", "舵机", "告警", "阈值", "持续确认", "安全动作", "回中"],
        "schema": _p(
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["warn_deg", "danger_deg"],
                "properties": {
                    "warn_deg": {"type": "number", "minimum": 3, "maximum": 60, "default": 15},
                    "danger_deg": dict(_SERVO_DEG, default=30),
                    "safe_deg": dict(_SERVO_DEG, default=90),
                    "confirm_frames": {"type": "integer", "minimum": 1, "maximum": 50, "default": 4},
                    "alarm_level": {"type": "integer", "minimum": 1, "maximum": 3, "default": 2},
                    "led_mask": {"type": "integer", "minimum": 0, "maximum": 15, "default": 1},
                },
            }
        ),
        "build": _b_tilt_interlock,
    },
    {
        "id": 2,
        "name": "hysteresis_alarm",
        "title_zh": "双阈值迟滞报警",
        "description_zh": "倾角超过高阈值上升沿报警，低于低阈值才解除，中间回差区间保持原状态，避免在阈值附近抖动；可配告警灯掩码。",
        "tags": ["迟滞", "回差", "双阈值", "报警", "解除", "抖动", "告警灯", "倾角"],
        "schema": _p(
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["hi_deg", "lo_deg"],
                "properties": {
                    "hi_deg": {"type": "number", "minimum": 3, "maximum": 60, "default": 20},
                    "lo_deg": {"type": "number", "minimum": 0, "maximum": 59, "default": 8},
                    "alarm_level": {"type": "integer", "minimum": 1, "maximum": 3, "default": 2},
                    "led_mask": {"type": "integer", "minimum": 0, "maximum": 15, "default": 1},
                },
            }
        ),
        "build": _b_hysteresis_alarm,
    },
    {
        "id": 3,
        "name": "pose_sequence",
        "title_zh": "顺序姿态动作编排",
        "description_zh": "按关键帧列表（角度 + 保持毫秒）依次驱动舵机，形成 2-6 步的顺序姿态动作；可选单次执行（末尾 stop）或循环播放。",
        "tags": ["顺序", "动作序列", "关键帧", "编排", "舵机角度", "保持时间", "单次执行", "循环"],
        "schema": _p(
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["keyframes"],
                "properties": {
                    "keyframes": {
                        "type": "array",
                        "minItems": 2,
                        "maxItems": 6,
                        "default": [
                            {"angle_deg": 30, "hold_ms": 600},
                            {"angle_deg": 90, "hold_ms": 800},
                            {"angle_deg": 150, "hold_ms": 600},
                        ],
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["angle_deg", "hold_ms"],
                            "properties": {
                                "angle_deg": dict(_SERVO_DEG),
                                "hold_ms": {"type": "integer", "minimum": 20, "maximum": 5000},
                            },
                        },
                    },
                    "channel": {"type": "string", "enum": ["servo1", "servo2"], "default": "servo1"},
                    "single_shot": {"type": "boolean", "default": True},
                },
            }
        ),
        "build": _b_pose_sequence,
    },
    {
        "id": 4,
        "name": "gesture_action",
        "title_zh": "手势触发联动",
        "description_zh": "检测到右倾超过阈值且按键未按下时触发一段两拍的动作序列（舵机+LED），动作结束后进入冷却期再回到待触发状态，防止连续误触发。",
        "tags": ["手势", "触发", "右倾", "横滚角", "按键", "冷却", "联动", "动作序列", "状态机"],
        "schema": _p(
            {
                "type": "object",
                "additionalProperties": False,
                "required": [],
                "properties": {
                    "roll_deg": {"type": "number", "minimum": 3, "maximum": 60, "default": 20},
                    "action_a_deg": dict(_SERVO_DEG, default=45),
                    "action_b_deg": dict(_SERVO_DEG, default=135),
                    "action_hold_ms": {"type": "integer", "minimum": 100, "maximum": 5000, "default": 600},
                    "cooldown_ms": {"type": "integer", "minimum": 100, "maximum": 5000, "default": 1000},
                    "led_mask": {"type": "integer", "minimum": 0, "maximum": 15, "default": 1},
                    "gate_button": {"type": "string", "enum": ["btn0", "btn1"], "default": "btn0"},
                },
            }
        ),
        "build": _b_gesture_action,
    },
    {
        "id": 5,
        "name": "proportional_level",
        "title_zh": "简化比例姿态回正控制",
        "description_zh": "读取俯仰角偏差，经死区与限幅后按比例增益输出舵机修正角，偏差越大修正越多（有界输出），死区内保持中位——简化的 P 控制回正策略。",
        "tags": ["比例", "P控制", "回正", "偏差", "死区", "增益", "限幅", "舵机", "俯仰角", "姿态"],
        "schema": _p(
            {
                "type": "object",
                "additionalProperties": False,
                "required": [],
                "properties": {
                    "deadband_deg": {"type": "number", "minimum": 0, "maximum": 10, "default": 1},
                    "clamp_deg": {"type": "number", "minimum": 2, "maximum": 45, "default": 30},
                    "gain_pct": {"type": "integer", "minimum": 5, "maximum": 100, "default": 40},
                    "channel": {"type": "string", "enum": ["servo1", "servo2"], "default": "servo1"},
                },
            }
        ),
        "build": _b_proportional_level,
    },
    {
        "id": 6,
        "name": "lux_tilt_combo",
        "title_zh": "环境光照+倾角复合联动",
        "description_zh": "环境光低于阈值且俯仰角超过阈值时，同时点亮特定 LED 组合并抬告警等级；否则回到低亮待机照明。适合夜间+倾角双重条件联动。",
        "tags": ["光照", "亮度", "复合条件", "联动", "LED", "倾角", "告警", "夜间"],
        "schema": _p(
            {
                "type": "object",
                "additionalProperties": False,
                "required": [],
                "properties": {
                    "lux_threshold": {"type": "integer", "minimum": 1, "maximum": 65535, "default": 300},
                    "pitch_deg": {"type": "number", "minimum": 1, "maximum": 60, "default": 10},
                    "led_combo_mask": {"type": "integer", "minimum": 0, "maximum": 15, "default": 5},
                    "led_idle_mask": {"type": "integer", "minimum": 0, "maximum": 15, "default": 1},
                    "alarm_level": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
                },
            }
        ),
        "build": _b_lux_tilt_combo,
    },
    {
        "id": 7,
        "name": "three_level_monitor",
        "title_zh": "三级分级监护状态机",
        "description_zh": "借鉴防溺水手环的 Safe/Warning/Danger 三级监护：超过预警阈值并持续确认后进入 Warning，进一步超过危险阈值进入 Danger；回落带迟滞逐级降级，用变量保存当前等级。",
        "tags": ["三级", "分级", "状态机", "监护", "安全", "预警", "危险", "迟滞", "持续确认", "分级告警"],
        "schema": _p(
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["warn_deg", "danger_deg"],
                "properties": {
                    "warn_deg": {"type": "number", "minimum": 3, "maximum": 45, "default": 8},
                    "danger_deg": {"type": "number", "minimum": 5, "maximum": 60, "default": 18},
                    "warn_release_deg": {"type": "number", "minimum": 0, "maximum": 44, "default": 4},
                    "danger_release_deg": {"type": "number", "minimum": 0, "maximum": 59, "default": 10},
                    "confirm_frames": {"type": "integer", "minimum": 1, "maximum": 30, "default": 3},
                    "safe_servo_deg": dict(_SERVO_DEG, default=90),
                    "warn_servo_deg": dict(_SERVO_DEG, default=60),
                    "danger_servo_deg": dict(_SERVO_DEG, default=30),
                },
            }
        ),
        "build": _b_three_level_monitor,
    },
    {
        "id": 8,
        "name": "param_adjust",
        "title_zh": "主程序阈值参数安全调整",
        "description_zh": "按键按下时通过 set_tilt_warn 把主程序倾角告警阈值写为新值（内核会夹紧到 5.0-45.0 度），并用 LED 与事件码回执反馈，是唯一允许脚本修改的安全参数。",
        "tags": ["参数", "调整", "阈值", "set_tilt_warn", "安全参数", "按键", "回执", "反馈", "事件码"],
        "schema": _p(
            {
                "type": "object",
                "additionalProperties": False,
                "required": [],
                "properties": {
                    "new_warn_deg": {"type": "number", "minimum": 5, "maximum": 45, "default": 25},
                    "feedback_led_mask": {"type": "integer", "minimum": 0, "maximum": 15, "default": 4},
                    "event_code": {"type": "integer", "minimum": 0, "maximum": 63, "default": 7},
                    "button": {"type": "string", "enum": ["btn0", "btn1"], "default": "btn0"},
                },
            }
        ),
        "build": _b_param_adjust,
    },
    {
        "id": 9,
        "name": "mode_toggle",
        "title_zh": "按键控制模式切换",
        "description_zh": "按键上升沿在两种工作模式之间切换（带边沿检测变量 prev），每种模式对应一组舵机角度与 LED 指示，适合手动/自动或姿势预设切换。",
        "tags": ["按键", "模式", "切换", "边沿检测", "状态", "预设", "LED指示", "舵机"],
        "schema": _p(
            {
                "type": "object",
                "additionalProperties": False,
                "required": [],
                "properties": {
                    "preset_a_deg": dict(_SERVO_DEG, default=45),
                    "preset_b_deg": dict(_SERVO_DEG, default=135),
                    "led_a_mask": {"type": "integer", "minimum": 0, "maximum": 15, "default": 1},
                    "led_b_mask": {"type": "integer", "minimum": 0, "maximum": 15, "default": 2},
                    "button": {"type": "string", "enum": ["btn0", "btn1"], "default": "btn0"},
                },
            }
        ),
        "build": _b_mode_toggle,
    },
    {
        "id": 10,
        "name": "reciprocate_patrol",
        "title_zh": "定时往复动作巡检",
        "description_zh": "在姿态 A 与姿态 B 之间按节拍往复巡检（repeat 静态展开指定轮次），可选单次执行后 stop 锁定终点，用于定时摆动/巡检类动作。",
        "tags": ["往复", "巡检", "定时", "节拍", "循环", "轮次", "摆动", "舵机", "stop"],
        "schema": _p(
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["pose_a_deg", "pose_b_deg"],
                "properties": {
                    "pose_a_deg": dict(_SERVO_DEG, default=60),
                    "pose_b_deg": dict(_SERVO_DEG, default=120),
                    "hold_ms": {"type": "integer", "minimum": 100, "maximum": 5000, "default": 600},
                    "cycles": {"type": "integer", "minimum": 1, "maximum": 12, "default": 2},
                    "single_shot": {"type": "boolean", "default": False},
                },
            }
        ),
        "build": _b_reciprocate_patrol,
    },
    {
        "id": 11,
        "name": "safety_permit",
        "title_zh": "多条件安全许可输出",
        "description_zh": "只有 MPU 数据正常、无急停按下、横滚角处于安全窗口内三个条件同时满足才执行设定姿态，否则双舵机回安全中位并抬告警等级——多重安全许可（interlock permit）逻辑。",
        "tags": ["许可", "多条件", "安全", "互锁", "急停", "MPU", "横滚角", "安全窗口", "舵机", "回中"],
        "schema": _p(
            {
                "type": "object",
                "additionalProperties": False,
                "required": [],
                "properties": {
                    "roll_tol_deg": {"type": "number", "minimum": 1, "maximum": 60, "default": 10},
                    "permit_servo1_deg": dict(_SERVO_DEG, default=120),
                    "permit_servo2_deg": dict(_SERVO_DEG, default=60),
                    "home_deg": dict(_SERVO_DEG, default=90),
                    "deny_alarm_level": {"type": "integer", "minimum": 1, "maximum": 3, "default": 2},
                },
            }
        ),
        "build": _b_safety_permit,
    },
    {
        "id": 12,
        "name": "emit_event_sync",
        "title_zh": "双节点事件协同",
        "description_zh": "姿态条件满足的上升沿通过 emit 发预定义事件码给另一节点或主状态机（内核有 500ms 事件冷却），同时点亮 LED 作为本地状态指示，实现双节点协同联动。",
        "tags": ["事件", "emit", "协同", "双节点", "联动", "上升沿", "事件码", "冷却", "LED"],
        "schema": _p(
            {
                "type": "object",
                "additionalProperties": False,
                "required": [],
                "properties": {
                    "trigger_deg": {"type": "number", "minimum": 1, "maximum": 60, "default": 15},
                    "event_code": {"type": "integer", "minimum": 1, "maximum": 63, "default": 3},
                    "led_mask": {"type": "integer", "minimum": 0, "maximum": 15, "default": 1},
                },
            }
        ),
        "build": _b_emit_event_sync,
    },
    {
        "id": 13,
        "name": "estop_response",
        "title_zh": "急停响应与安全姿态",
        "description_zh": "急停按键按下时立即双舵机回中、告警抬到最高级并全灯闪烁（Safety Kernel 会强制同一结果）；非急停且 MPU 正常时保持工作姿态，MPU 异常则回中告警。",
        "tags": ["急停", "estop", "安全", "回中", "告警", "MPU", "工作姿态", "应急"],
        "schema": _p(
            {
                "type": "object",
                "additionalProperties": False,
                "required": [],
                "properties": {
                    "work_servo1_deg": dict(_SERVO_DEG, default=120),
                    "work_servo2_deg": dict(_SERVO_DEG, default=60),
                    "home_deg": dict(_SERVO_DEG, default=90),
                },
            }
        ),
        "build": _b_estop_response,
    },
    {
        "id": 14,
        "name": "ramp_sweep",
        "title_zh": "舵机斜坡缓慢扫描",
        "description_zh": "用变量保存当前舵机位置，每拍按固定步长递增（斜坡/缓慢扫描），到上限后回到下限循环，避免阶跃冲击；适合演示平滑角度变化。",
        "tags": ["斜坡", "扫描", "渐变", "步长", "变量", "平滑", "舵机", "循环"],
        "schema": _p(
            {
                "type": "object",
                "additionalProperties": False,
                "required": [],
                "properties": {
                    "low_deg": dict(_SERVO_DEG, default=30),
                    "high_deg": dict(_SERVO_DEG, default=120),
                    "step_deg": {"type": "number", "minimum": 0.1, "maximum": 30, "default": 5},
                    "channel": {"type": "string", "enum": ["servo1", "servo2"], "default": "servo1"},
                },
            }
        ),
        "build": _b_ramp_sweep,
    },
    {
        "id": 15,
        "name": "dual_channel_pose",
        "title_zh": "双通道姿态联动",
        "description_zh": "根据俯仰角的符号与大小选择三档姿态：前倾超过阈值用一组双舵机角度、后倾超过阈值用另一组、居中则回中位，实现双通道协同姿态。",
        "tags": ["双通道", "协同", "姿态", "前倾", "后倾", "双舵机", "回中", "分档"],
        "schema": _p(
            {
                "type": "object",
                "additionalProperties": False,
                "required": [],
                "properties": {
                    "pitch_deg": {"type": "number", "minimum": 1, "maximum": 60, "default": 12},
                    "forward_servo1_deg": dict(_SERVO_DEG, default=120),
                    "forward_servo2_deg": dict(_SERVO_DEG, default=60),
                    "backward_servo1_deg": dict(_SERVO_DEG, default=60),
                    "backward_servo2_deg": dict(_SERVO_DEG, default=120),
                    "home_deg": dict(_SERVO_DEG, default=90),
                },
            }
        ),
        "build": _b_dual_channel_pose,
    },
    {
        "id": 16,
        "name": "lux_ladder",
        "title_zh": "光照分级照明控制",
        "description_zh": "按环境光照强度分级控制照明：暗环境用高亮 LED 组合并提示、弱光用低亮组合、亮环境全关，形成三档可读的照明梯度。",
        "tags": ["光照", "分级", "照明", "亮度", "LED", "环境光", "梯度", "三档"],
        "schema": _p(
            {
                "type": "object",
                "additionalProperties": False,
                "required": [],
                "properties": {
                    "dark_lux": {"type": "integer", "minimum": 1, "maximum": 65535, "default": 100},
                    "dim_lux": {"type": "integer", "minimum": 2, "maximum": 65535, "default": 600},
                    "dark_mask": {"type": "integer", "minimum": 0, "maximum": 15, "default": 3},
                    "dim_mask": {"type": "integer", "minimum": 0, "maximum": 15, "default": 1},
                    "dark_alarm_level": {"type": "integer", "minimum": 0, "maximum": 3, "default": 1},
                },
            }
        ),
        "build": _b_lux_ladder,
    },
    {
        "id": 17,
        "name": "shock_guard",
        "title_zh": "冲击振动防护",
        "description_zh": "加速度或角速度超过阈值判定为冲击/剧烈振动，立即回安全姿态并全灯告警；平稳时回到工作姿态，保护机构免受冲击损坏。",
        "tags": ["冲击", "振动", "加速度", "角速度", "防护", "安全", "告警", "阈值", "保护"],
        "schema": _p(
            {
                "type": "object",
                "additionalProperties": False,
                "required": [],
                "properties": {
                    "acc_threshold_mg": {"type": "integer", "minimum": 100, "maximum": 16000, "default": 2000},
                    "gyro_threshold_dps10": {"type": "integer", "minimum": 10, "maximum": 5000, "default": 300},
                    "home_deg": dict(_SERVO_DEG, default=90),
                    "work_deg": dict(_SERVO_DEG, default=30),
                },
            }
        ),
        "build": _b_shock_guard,
    },
]


# Parameters that carry a ``default`` are optional for callers (the default is
# filled in), so they must not be listed as JSON-Schema ``required``: keep the
# published schema consistent with the validator behaviour.
for _tpl in _TEMPLATES:
    _props = _tpl["schema"].get("properties", {})
    _tpl["schema"]["required"] = [
        key
        for key in _tpl["schema"].get("required", [])
        if key in _props and "default" not in _props[key]
    ]


# ---------------------------------------------------------------------------
# matching (pure python, deterministic)
# ---------------------------------------------------------------------------
_STOP_CHARS = set(" \t\r\n，。、；：？！,.;:?!()（）[]【】<>《》\"'`~-—_+/|%$#@&*=^&")
_ASCII_WORD_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")


def _tokens(text: str) -> tuple[set[str], set[str]]:
    """Return (chinese bigrams, ascii words) of a Chinese/English query string."""
    bigrams: set[str] = set()
    words: set[str] = set()
    cjk_run: list[str] = []
    word_run: list[str] = []

    def flush_cjk() -> None:
        for i in range(len(cjk_run) - 1):
            bigrams.add(cjk_run[i] + cjk_run[i + 1])
        if len(cjk_run) == 1:
            bigrams.add(cjk_run[0])
        cjk_run.clear()

    def flush_word() -> None:
        if word_run:
            word = "".join(word_run).lower()
            if len(word) >= 2:
                words.add(word)
            word_run.clear()

    for ch in str(text):
        if "\u4e00" <= ch <= "\u9fff":
            flush_word()
            cjk_run.append(ch)
        elif ch in _ASCII_WORD_CHARS:
            flush_cjk()
            word_run.append(ch)
        else:
            flush_cjk()
            flush_word()
    flush_cjk()
    flush_word()
    return bigrams, words


def _template_corpus(tpl: dict) -> tuple[set[str], set[str]]:
    text = " ".join(
        [tpl["name"], tpl["title_zh"], tpl["description_zh"], " ".join(tpl.get("tags", []))]
    )
    return _tokens(text)


_CORPUS_CACHE: dict[int, tuple[set[str], set[str]]] = {}


def _corpus(tpl: dict) -> tuple[set[str], set[str]]:
    cache = _CORPUS_CACHE.get(tpl["id"])
    if cache is None:
        cache = _template_corpus(tpl)
        _CORPUS_CACHE[tpl["id"]] = cache
    return cache


def _extract_numbers(text: str) -> list[float]:
    import re

    return [float(m) for m in re.findall(r"\d+(?:\.\d+)?", str(text))]


def _numeric_ranges(tpl: dict) -> list[tuple[float, float]]:
    ranges: list[tuple[float, float]] = []

    def walk(spec: Any) -> None:
        if not isinstance(spec, dict):
            return
        if spec.get("type") in ("number", "integer") and ("minimum" in spec or "maximum" in spec):
            ranges.append((float(spec.get("minimum", -1e9)), float(spec.get("maximum", 1e9))))
        for key in ("properties", "items"):
            sub = spec.get(key)
            if isinstance(sub, dict):
                if key == "properties":
                    for value in sub.values():
                        walk(value)
                else:
                    walk(sub)

    walk(tpl.get("schema", {}))
    return ranges


def score_template(query_zh: str, tpl: dict) -> float:
    q_bi, q_words = _tokens(query_zh)
    t_bi, t_words = _corpus(tpl)
    score = 0.0
    if q_bi:
        hit = len(q_bi & t_bi)
        score += 3.0 * hit / max(1, len(q_bi))       # query coverage
        score += 1.0 * hit / max(1, len(t_bi))       # template precision
    if q_words:
        hit_w = len(q_words & t_words)
        score += 1.5 * hit_w / max(1, len(q_words))
    tags = set(tpl.get("tags", []))
    tag_hit = len(q_bi & set().union(*[_tokens(t)[0] for t in tags])) if tags else 0
    score += 0.05 * tag_hit
    ranges = _numeric_ranges(tpl)
    if ranges:
        nums = _extract_numbers(query_zh)
        inside = sum(1 for n in nums if any(lo <= n <= hi for lo, hi in ranges))
        score += min(0.3, 0.1 * inside)
    return score


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------
_BY_ID = {tpl["id"]: tpl for tpl in _TEMPLATES}
_BY_NAME = {tpl["name"]: tpl for tpl in _TEMPLATES}


def list_templates() -> list[dict]:
    """All templates as plain dicts (no builder callables)."""
    out = []
    for tpl in _TEMPLATES:
        out.append(
            {
                "id": tpl["id"],
                "name": tpl["name"],
                "title_zh": tpl["title_zh"],
                "description_zh": tpl["description_zh"],
                "schema": tpl["schema"],
                "tags": list(tpl["tags"]),
            }
        )
    return out


def get_template(template_id: int | str) -> dict:
    tpl = _resolve(template_id)
    return {
        "id": tpl["id"],
        "name": tpl["name"],
        "title_zh": tpl["title_zh"],
        "description_zh": tpl["description_zh"],
        "schema": tpl["schema"],
        "tags": list(tpl["tags"]),
    }


def _resolve(template_id: int | str) -> dict:
    if isinstance(template_id, bool):
        raise SlirCompileError([make_error("TEMPLATE_ID", f"非法模板 id：{template_id!r}")])
    if isinstance(template_id, int):
        tpl = _BY_ID.get(template_id)
    elif isinstance(template_id, str):
        tpl = _BY_NAME.get(template_id)
        if tpl is None and template_id.isdigit():
            tpl = _BY_ID.get(int(template_id))
    else:
        tpl = None
    if tpl is None:
        valid = ", ".join(f"{t['id']}:{t['name']}" for t in _TEMPLATES)
        raise SlirCompileError(
            [make_error("TEMPLATE_ID", f"模板不存在：{template_id!r}（有效模板：{valid}）")]
        )
    return tpl


def match_templates(query_zh: str, top_k: int = 3) -> list[dict]:
    """Rank templates by pure-Python Chinese bigram/keyword/entity relevance."""
    if not isinstance(query_zh, str):
        raise SlirCompileError([make_error("PARAM_RANGE", "query_zh 必须是字符串")])
    k = int(top_k) if isinstance(top_k, (int, float)) and not isinstance(top_k, bool) else 3
    k = max(1, min(k, len(_TEMPLATES)))
    scored = []
    for tpl in _TEMPLATES:
        scored.append((score_template(query_zh, tpl), -tpl["id"], tpl))
    scored.sort(key=lambda item: (-round(item[0], 9), item[1]))
    return [
        {
            "id": tpl["id"],
            "name": tpl["name"],
            "title_zh": tpl["title_zh"],
            "description_zh": tpl["description_zh"],
            "schema": tpl["schema"],
            "tags": list(tpl["tags"]),
        }
        for _score, _negid, tpl in scored[:k]
    ]


def build_template_slir(template_id: int | str, params: dict) -> str:
    """Validate parameters then render the template as text SLIR."""
    tpl = _resolve(template_id)
    try:
        clean = validate_params(tpl["schema"], params, template_title=tpl["title_zh"])
        text = tpl["build"](clean)
    except SlirCompileError as exc:
        for e in exc.errors:
            e["message"] = f"模板 {tpl['id']}:{tpl['name']}（{tpl['title_zh']}）{e['message']}"
        raise
    if not isinstance(text, str) or "task " not in text:
        raise SlirCompileError([make_error("INTERNAL", f"模板 {tpl['id']} 渲染失败")])
    return text


def template_to_ast(template_id: int | str, params: dict) -> dict:
    """Render + parse a template into the canonical AST dict."""
    from compiler.api import parse_slir

    return parse_slir(build_template_slir(template_id, params))


__all__ = [
    "list_templates",
    "get_template",
    "match_templates",
    "build_template_slir",
    "template_to_ast",
    "validate_params",
    "score_template",
    "deg",
    "cdeg",
]

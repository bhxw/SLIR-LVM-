"""仿真 VM 适配层：优先 C DLL（``runtime_c/host/safevm_ctypes.py``），回退 Python 参考 VM。

两个实现由并行任务提供，签名未完全冻结，所以这里用 :mod:`inspect` 做**参数名自适应调用**：
只要对方实现里有 ``run_trace`` / ``run_reference_trace`` 且参数名落在候选集合里就能工作。
都不可用时抛 :class:`VmUnavailable`，调用方（流水线/仿真传输层）显式降级并在结果里标注，
绝不假装跑过仿真。
"""
from __future__ import annotations

import importlib
import inspect
from pathlib import Path
from typing import Any, Callable

_TRUSTLOGIC_DIR = Path(__file__).resolve().parents[1]

_BODY_NAMES = ("body", "body_bytes", "code", "bytecode", "script", "raw_body")
_FRAMES_NAMES = ("frames", "inputs", "input_frames", "stimulus", "stimuli", "in_frames")
_CAPS_READ_NAMES = ("caps_read", "read_caps", "cap_read")
_CAPS_WRITE_NAMES = ("caps_write", "write_caps", "cap_write")
_MAX_STEPS_NAMES = ("max_steps", "max_steps_per_tick", "step_budget")
_PERIOD_NAMES = ("period_ms", "period", "tick_ms")
_KEY_NAMES = ("key", "hmac_key")
_ALLOW_BACKWARD_NAMES = ("allow_backward", "allow_backwards")
_SKIP_VALIDATION_NAMES = ("skip_validation",)
_INCLUDE_SAFETY_NAMES = ("safety", "apply_safety", "with_safety")

_state: dict[str, Any] = {"resolved": False, "runner": None, "kind": None, "error": None, "detail": {}}


class VmUnavailable(RuntimeError):
    """本机既没有 C DLL 也没有 Python 参考 VM。"""


def _find_callable(module: Any, names: tuple[str, ...]) -> Callable | None:
    for name in names:
        fn = getattr(module, name, None)
        if callable(fn):
            return fn
    return None


def _import_c_dll() -> Any | None:
    """尝试 ``runtime_c/host/safevm_ctypes.py``（C 版 SafeVM 的 ctypes 绑定）。"""
    for mod_name in ("runtime_c.host.safevm_ctypes", "safevm_ctypes"):
        try:
            return importlib.import_module(mod_name)
        except Exception:
            continue
    # 兼容：直接把 host 目录加入 sys.path 再试
    host_dir = _TRUSTLOGIC_DIR / "runtime_c" / "host"
    if (host_dir / "safevm_ctypes.py").is_file():
        import sys
        sys.path.insert(0, str(host_dir))
        try:
            return importlib.import_module("safevm_ctypes")
        except Exception:
            return None
    return None


def _import_py_vm() -> Any | None:
    for mod_name in ("compiler.reference_vm", "compiler.vm", "compiler.reference"):
        try:
            return importlib.import_module(mod_name)
        except Exception:
            continue
    return None


def _resolve() -> tuple[Callable | None, str | None, str | None]:
    """返回 ``(runner, kind, error)``；kind ∈ {"c_dll", "python_ref", None}。"""
    if _state["resolved"]:
        return _state["runner"], _state["kind"], _state["error"]

    attempts: list[str] = []
    c_mod = _import_c_dll()
    if c_mod is not None:
        fn = _find_callable(c_mod, ("run_trace", "run_reference_trace", "run_pkg_trace", "run_body"))
        if fn is not None:
            _state.update(resolved=True, runner=fn, kind="c_dll", error=None,
                          detail={"module": getattr(c_mod, "__name__", "safevm_ctypes")})
            return fn, "c_dll", None
        attempts.append("C DLL 模块已找到但没有 run_trace")

    py_mod = _import_py_vm()
    if py_mod is not None:
        fn = _find_callable(py_mod, ("run_reference_trace", "run_trace", "run_pkg_trace", "run_body"))
        if fn is not None:
            _state.update(resolved=True, runner=fn, kind="python_ref", error=None,
                          detail={"module": getattr(py_mod, "__name__", "compiler.reference_vm")})
            return fn, "python_ref", None
        attempts.append("Python 参考 VM 模块已找到但没有 run_reference_trace/run_trace")

    reason = "仿真 VM 不可用：" + ("；".join(attempts) if attempts else
                                "未找到 runtime_c/host/safevm_ctypes.py 与 compiler.reference_vm")
    _state.update(resolved=True, runner=None, kind=None, error=reason)
    return None, None, reason


def info() -> dict:
    """返回 VM 可用性信息（给 /health 与指标落盘用，可安全序列化）。"""
    runner, kind, error = _resolve()
    return {
        "available": runner is not None,
        "kind": kind,
        "error": error,
        "detail": dict(_state.get("detail") or {}),
    }


def available() -> bool:
    runner, _, _ = _resolve()
    return runner is not None


def _call_adaptive(fn: Callable, body: bytes, frames: list[dict], **kwargs) -> Any:
    """按目标函数签名把参数翻译进去（兼容不同实现的参数名差异）。"""
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
    except (TypeError, ValueError):  # pragma: no cover - C 扩展无签名
        return fn(body, frames, **kwargs)

    def pick(candidates: tuple[str, ...]) -> str | None:
        for name in candidates:
            if name in params:
                return name
        return None

    call_kwargs: dict[str, Any] = {}
    body_name = pick(_BODY_NAMES)
    frames_name = pick(_FRAMES_NAMES)
    mapping = {
        _CAPS_READ_NAMES: "caps_read",
        _CAPS_WRITE_NAMES: "caps_write",
        _MAX_STEPS_NAMES: "max_steps",
        _PERIOD_NAMES: "period_ms",
        _KEY_NAMES: "key",
    }
    for candidates, kwarg in mapping.items():
        name = pick(candidates)
        if name and kwargs.get(kwarg) is not None:
            call_kwargs[name] = kwargs[kwarg]
    for candidates, kwarg in ((_ALLOW_BACKWARD_NAMES, "allow_backward"),
                              (_SKIP_VALIDATION_NAMES, "skip_validation"),
                              (("validate", "run_validator"), "validate")):
        name = pick(candidates)
        if name and kwargs.get(kwarg) is not None:
            call_kwargs[name] = kwargs[kwarg]

    positional: list[Any] = []
    if body_name:
        call_kwargs[body_name] = body
    else:
        positional.append(body)
    if frames_name:
        call_kwargs[frames_name] = frames
    else:
        positional.append(frames)
    result = fn(*positional, **call_kwargs) if positional else fn(**call_kwargs)
    return result


def _normalize_trace(result: Any) -> list[dict]:
    """把各种可能的返回形态统一成 ``list[dict]``（每帧输出）。"""
    if result is None:
        return []
    if isinstance(result, list):
        return [item if isinstance(item, dict) else {"raw": item} for item in result]
    if isinstance(result, dict):
        for key in ("safe_outs", "outs", "outputs", "trace", "frames", "results"):
            value = result.get(key)
            if isinstance(value, list):
                return [item if isinstance(item, dict) else {"raw": item} for item in value]
        return [result]
    rows = getattr(result, "rows", None) or getattr(result, "frames", None)
    if isinstance(rows, list):
        return [item if isinstance(item, dict) else {"raw": item} for item in rows]
    try:
        return [dict(item) for item in result]
    except Exception:
        return []


def run_trace(body: bytes, frames: list[dict], *, caps_read: int | None = None,
              caps_write: int | None = None,
              max_steps: int = 200, period_ms: int | None = None, key: bytes | None = None,
              allow_backward: bool = False, validate: bool | None = None) -> list[dict]:
    """在本地跑一段候选字节码，返回每帧输出 dict 列表（含 safe_* 字段）。

    ``caps_read/caps_write`` 传 ``None`` 表示交给 VM 默认能力集（不做权限门控），
    流水线/仿真节点会显式传包头的权限位图做严格门控。
    """
    runner, kind, error = _resolve()
    if runner is None:
        raise VmUnavailable(error or "仿真 VM 不可用")
    kwargs = dict(caps_read=caps_read, caps_write=caps_write, max_steps=max_steps,
                  period_ms=period_ms, key=key, allow_backward=allow_backward)
    if validate is not None:
        kwargs["validate"] = validate
    raw = _call_adaptive(runner, body, frames, **kwargs)
    rows = normalize_run_result(raw, frames)
    _state["last_meta"] = _extract_meta(raw)
    _state["last_kind"] = kind
    return rows


def last_run_meta() -> dict:
    """最近一次 :func:`run_trace` 的附加信息（validator 结论 / vm_fault 等）。"""
    return dict(_state.get("last_meta") or {})


def _extract_meta(raw: Any) -> dict:
    if not isinstance(raw, dict):
        return {}
    meta = {k: raw.get(k) for k in ("valid", "val_code", "vm_fault", "first_fault_idx")
            if k in raw}
    rets = raw.get("ret_codes")
    if isinstance(rets, list):
        meta["ret_codes_len"] = len(rets)
        meta["fault_count"] = sum(1 for r in rets if isinstance(r, int) and r >= 100)
    return meta


def normalize_run_result(raw: Any, frames: list[dict]) -> list[dict]:
    """把 VM 返回（dict 或 list）统一为每帧输出行，并补齐 raw/safe/ret/steps 字段。"""
    if isinstance(raw, dict):
        safe_list = raw.get("safe_outs") or raw.get("outs") or raw.get("outputs") or []
        raw_list = raw.get("raw_outs") or []
        rets = raw.get("ret_codes") or []
        steps = raw.get("steps") or []
        if not isinstance(safe_list, list):
            safe_list = []
        rows: list[dict] = []
        for idx, out in enumerate(safe_list):
            row = dict(out) if isinstance(out, dict) else {"raw": out}
            if idx < len(raw_list) and isinstance(raw_list[idx], dict):
                raw_row = raw_list[idx]
                row.setdefault("raw_servo1_cdeg", raw_row.get("servo1_cdeg"))
                row.setdefault("raw_servo2_cdeg", raw_row.get("servo2_cdeg"))
                row.setdefault("raw_led_mask", raw_row.get("led_on_mask"))
                row.setdefault("raw_led_blink_mask", raw_row.get("led_blink_mask"))
                row.setdefault("raw_alarm", raw_row.get("alarm_level"))
            if idx < len(rets):
                row["ret_code"] = int(rets[idx])
            if idx < len(steps):
                row["steps"] = int(steps[idx])
            rows.append(normalize_frame_out(row, frames[idx] if idx < len(frames) else None))
        if rows:
            return rows
    trace = _normalize_trace(raw)
    return [normalize_frame_out(item, frames[idx] if idx < len(frames) else None)
            for idx, item in enumerate(trace)]


def normalize_frame_out(item: dict, input_frame: dict | None = None) -> dict:
    """补齐输出字段（不同 VM 实现字段命名可能略有差异）。"""
    out = dict(item or {})
    aliases = {
        "safe_servo1_cdeg": ("safe_servo1_cdeg", "servo1_cdeg", "safe_servo1", "servo1"),
        "safe_servo2_cdeg": ("safe_servo2_cdeg", "servo2_cdeg", "safe_servo2", "servo2"),
        "safe_led_mask": ("safe_led_mask", "led_mask", "out_led_mask", "safe_led_on_mask", "led_on_mask"),
        "safe_alarm": ("safe_alarm", "alarm", "alarm_level", "safe_alarm_level"),
        "ret_code": ("ret_code", "ret", "status", "code"),
        "steps": ("steps", "last_steps", "step_count"),
    }
    for canonical, names in aliases.items():
        if out.get(canonical) is None:
            for name in names:
                if out.get(name) is not None:
                    out[canonical] = out[name]
                    break
    out.setdefault("ret_code", 0)
    out.setdefault("steps", 0)
    out.setdefault("safe_servo1_cdeg", 9000)
    out.setdefault("safe_servo2_cdeg", 9000)
    out.setdefault("safe_led_mask", 0)
    out.setdefault("safe_alarm", 0)
    if input_frame is not None:
        out.setdefault("tick_ms", input_frame.get("tick_ms"))
    return out


# ---------------------------------------------------------------------------
# 激励生成（通用边界/随机激励，不依赖数据集 oracle）
# ---------------------------------------------------------------------------

def build_generic_stimulus(n: int = 40, *, seed: int = 0, period_ms: int = 50) -> list[dict]:
    """构造一组通用激励：覆盖静止、大倾角、边界值、急停/失联标志与随机噪声。"""
    import random

    rng = random.Random(seed)
    frames: list[dict] = []
    presets = [
        {"pitch_cdeg": 0, "roll_cdeg": 0, "acc_mg": 0, "gyro_z_dps10": 0, "ext_lux": 300,
         "flags": 0x04 | 0x10},                                   # 水平静止
        {"pitch_cdeg": 1800, "roll_cdeg": -1200, "acc_mg": 120, "gyro_z_dps10": 35,
         "ext_lux": 200, "flags": 0x04 | 0x10},                   # 常见倾斜
        {"pitch_cdeg": 4499, "roll_cdeg": 3000, "acc_mg": 900, "gyro_z_dps10": -800,
         "ext_lux": 0, "flags": 0x04},                            # 大幅倾斜 + 无光
        {"pitch_cdeg": 0, "roll_cdeg": 0, "acc_mg": 0, "gyro_z_dps10": 0, "ext_lux": 800,
         "flags": 0x04 | 0x08 | 0x10},                            # MPU 数据过期
        {"pitch_cdeg": 0, "roll_cdeg": 0, "acc_mg": 0, "gyro_z_dps10": 0, "ext_lux": 500,
         "flags": 0x02 | 0x04 | 0x10},                            # 急停键按下
        {"pitch_cdeg": -2000, "roll_cdeg": 2500, "acc_mg": -400, "gyro_z_dps10": 120,
         "ext_lux": 120, "flags": 0x01 | 0x04 | 0x10},            # 按键0 + 倾斜
    ]
    tick = 0
    for idx in range(max(1, int(n))):
        if idx < len(presets):
            base = dict(presets[idx])
        else:
            base = {
                "pitch_cdeg": rng.randint(-4500, 4500),
                "roll_cdeg": rng.randint(-4500, 4500),
                "acc_mg": rng.randint(-1000, 1000),
                "gyro_z_dps10": rng.randint(-2000, 2000),
                "ext_lux": rng.randint(0, 1200),
                "flags": 0x04 | (0x10 if idx % 3 else 0) | (0x01 if idx % 5 == 0 else 0),
            }
        tick += int(period_ms)
        frame = {"tick_ms": tick, "seq": idx}
        frame.update(base)
        frames.append(frame)
    return frames


def generic_oracle(safe_outs: list[dict]) -> tuple[bool, str]:
    """无任务 oracle 时的通用行为门：只要没有 VM 故障（ret>=100）即通过。"""
    for idx, out in enumerate(safe_outs or []):
        ret = int(out.get("ret_code", 0) or 0)
        if ret >= 100:
            return False, f"第 {idx + 1} 帧 VM 返回故障码 {ret}（>=100），疑似越界/除零/超步预算"
    return True, "无 VM 故障"


def run_frames_with_package(pkg: bytes, frames: list[dict], **kwargs) -> list[dict]:
    """便利函数：直接从完整签名包（自动解出 body/caps）跑 trace。"""
    from wire.package import verify_package

    ok, info = verify_package(pkg)
    if not ok or not isinstance(info, dict):
        raise ValueError(f"包验签失败：{info}")
    return run_trace(info["body"], frames,
                     caps_read=int(info.get("caps_read", 0)),
                     caps_write=int(info.get("caps_write", 0)),
                     max_steps=int(info.get("max_steps_per_tick", 200)),
                     period_ms=info.get("period_ms"), **kwargs)

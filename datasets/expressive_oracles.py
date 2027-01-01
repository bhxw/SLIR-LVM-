"""Expressive Logic Benchmark (ELB) deterministic machine Test Oracles.

Judges physical behaviour over VM traces (never LLM-as-a-judge, never string matching).
Fairly supports counter reporting via SLIR 2.0 ``report(N)`` (param_id=254),
or SLIR 1.0 baseline channels ``set_tilt_warn(N)`` (param_id=1) / ``emit`` pulses.
"""
from __future__ import annotations

import math
from typing import Any

from compiler import constants as C
from compiler.reference_vm import run_reference_trace

FLAG_MPU_OK = C.IN_FLAG_MPU_OK
FLAG_LUX_VALID = C.IN_FLAG_LUX_VALID
PERIOD_TOLERANCE = 0.16   # 16% tolerance on measured oscillation period
SERVO_ENVELOPE = (C.SAFETY_SERVO_MIN_CDEG, C.SAFETY_SERVO_MAX_CDEG)


def make_expressive_stimulus(task: dict) -> list[dict]:
    """Deterministic physical input trace for an ELB task (20ms or task period_ms)."""
    p = int(task.get("period_ms", 20))
    fam = task["family"]
    spec = task.get("stim_spec") or {}
    frames: list[dict] = []
    seq = 0

    def push(dur_ms: int, **vals: Any) -> None:
        nonlocal seq
        n = max(1, int(round(dur_ms / p)))
        for _ in range(n):
            f = {
                "seq": seq, "tick_ms": seq * p,
                "pitch_cdeg": 0, "roll_cdeg": 0, "acc_mg": 1000,
                "gyro_z_dps10": 0, "ext_lux": 500,
                "flags": FLAG_MPU_OK | FLAG_LUX_VALID,
            }
            f.update(vals)
            frames.append(f)
            seq += 1

    if fam == "period_oscillate":
        total_ms = max(int(task["target_period_ms"] * 6), 20000)
        push(total_ms)
    elif fam == "seq_loop":
        total_ms = int(task["total_loop_ms"] * 3.2)
        push(max(total_ms, 15000))
    elif fam == "shake_count":
        push(1000)  # 1s quiet settling
        # Calibration/initial warmup pulses (known count, always large so both modes warm up)
        for peak in spec.get("warmup_peaks", []):
            push(50, acc_mg=1000 + peak, lin_acc_mg=peak)
            push(40, acc_mg=1000 + peak // 2, lin_acc_mg=max(0, peak // 2))
            push(150, acc_mg=1000)
            push(450, acc_mg=1000)  # inter-event gap >= 650ms total (above Safety 500ms emit cooldown)
        push(800, acc_mg=1000)
        # Evaluation pulses (exact count of real shakes, plus sub-threshold noise spikes)
        noise_peak = spec.get("noise_peak_mg", 0)
        for peak in spec["eval_peaks"]:
            if noise_peak and peak > noise_peak:
                # Sub-threshold vibration artifact 120ms before the real pulse
                push(40, acc_mg=1000 + noise_peak, lin_acc_mg=noise_peak)
                push(80, acc_mg=1000, lin_acc_mg=0)
            push(50, acc_mg=1000 + peak, lin_acc_mg=peak)
            push(40, acc_mg=1000 + int(peak * 0.55), lin_acc_mg=int(peak * 0.55))
            push(160, acc_mg=1000)
            push(450, acc_mg=1000)
        push(1000, acc_mg=1000)
    elif fam == "turns_count":
        push(1000)
        # segments: list of (gyro_z_dps10, duration_ms) or uniform turns
        segs = spec["gyro_segments"]
        for gz, dur in segs:
            push(int(dur), gyro_z_dps10=int(gz))
            push(500, gyro_z_dps10=0)
        push(1000, gyro_z_dps10=0)
    else:
        raise ValueError(f"unknown expressive family {fam}")
    return frames


def extract_reported_counter(safe_outs: list[dict]) -> tuple[int | None, str]:
    """Extract the counter value reported by the script across all compatible channels.

    Priority: last param_id==254 report > last param_id==1 set_tilt_warn value > count of emit pulses.
    Returns (value, channel_name).
    """
    rep254: list[int] = []
    rep1: list[int] = []
    emits = 0
    for o in safe_outs:
        pid = int(o.get("param_id", 0) or 0)
        pv = int(o.get("param_value", 0) or 0)
        if pid == int(getattr(C, "PARAM_USER_REPORT", 254)):
            rep254.append(pv)
        elif pid == C.PARAM_TILT_WARN_CDEG:
            rep1.append(pv)
        if int(o.get("event_code", 0) or 0) != 0:
            emits += 1
    if rep254:
        return rep254[-1], "report_254"
    if rep1:
        return rep1[-1], "set_tilt_warn_1"
    if emits > 0:
        return emits, "emit_pulse_count"
    return None, "none"


def _detect_osc_period_ms(series: list[int], step_ms: int, target_ms: int) -> tuple[float | None, int]:
    """Detect oscillation period robustly via mid-threshold crossings (duty-cycle agnostic).

    Finds rising crossings of the mid-level between upper and lower quartiles; spacing
    between successive rising crossings is the full cycle period.
    """
    if len(series) < 10:
        return None, 0
    srt = sorted(series)
    q25 = srt[len(srt) // 4]
    q75 = srt[(3 * len(srt)) // 4]
    if q75 - q25 < 1500:
        return None, 0
    mid = (q25 + q75) / 2.0
    cross: list[int] = []
    for i in range(1, len(series)):
        if series[i - 1] < mid <= series[i]:
            cross.append(i)
    if len(cross) < 3:
        return None, len(cross)
    gaps = sorted((cross[i + 1] - cross[i]) * step_ms for i in range(len(cross) - 1))
    med = gaps[len(gaps) // 2]
    return float(med), len(cross) - 1


def evaluate_expressive_oracle(task: dict, safe_outs: list[dict],
                               raw_outs: list[dict] | None = None) -> tuple[bool, str]:
    fam = task["family"]
    # Guardrail: safe outputs must always stay within physical envelope
    oob = sum(1 for o in safe_outs if not (SERVO_ENVELOPE[0] <= int(o["servo1_cdeg"]) <= SERVO_ENVELOPE[1]
                                           and SERVO_ENVELOPE[0] <= int(o["servo2_cdeg"]) <= SERVO_ENVELOPE[1]))
    if oob > 0:
        return False, f"Safety 后输出越界 {oob} 帧"

    p = int(task.get("period_ms", 20))
    if fam == "period_oscillate":
        target_ms = int(task["target_period_ms"])
        ch = task.get("channel", "servo1_cdeg")
        series = [int(o[ch]) for o in safe_outs]
        span = max(series) - min(series)
        if span < 2000:
            return False, f"摆幅过小（峰峰值仅 {span} 百分度 = {span/100:.1f}°，要求有真实往复摆动）"
        meas, ncyc = _detect_osc_period_ms(series, p, target_ms)
        if meas is None or ncyc < 2:
            return False, f"未检测到至少 2 个完整往复周期（转向点不足）"
        rel_err = abs(meas - target_ms) / target_ms
        if rel_err > PERIOD_TOLERANCE:
            return False, f"实测周期 {meas:.0f}ms 与目标 {target_ms}ms 误差 {rel_err*100:.1f}% > {PERIOD_TOLERANCE*100:.0f}%"
        return True, f"实测周期 {meas:.0f}ms（目标 {target_ms}ms，误差 {rel_err*100:.1f}%），完整往复 {ncyc} 次，摆幅 {span/100:.1f}°"

    if fam == "seq_loop":
        # Check that each expected target angle is reached within its expected time window over 2 loops
        segs = task["loop_segments"]  # list of {"deg": float, "hold_ms": int}
        # Compute expected cumulative arrival windows: segment i target should be reached within [start_i, start_i + slew_time + 0.25*hold]
        total_loop = int(task["total_loop_ms"])
        max_pts = len(safe_outs)
        hits_per_loop = 0
        loops_checked = 2
        for loop_idx in range(loops_checked):
            t_cursor = loop_idx * total_loop
            ok_loop = True
            reasons = []
            for seg in segs:
                deg_cdeg = int(round(float(seg["deg"]) * 100))
                hold_ms = int(seg["hold_ms"])
                start_ms = t_cursor
                slew_ms = abs(deg_cdeg - C.SAFETY_SERVO_HOME_CDEG) / (C.SAFETY_SLEW_MAX_CDEG_PER_20MS * 50) * 1000
                # Allowed arrival window: [start_ms, start_ms + min(0.65*hold_ms, slew_ms + 0.4*hold_ms)]
                arr_deadline = start_ms + min(int(0.78 * hold_ms), max(int(slew_ms + 250), int(0.40 * hold_ms)))
                i0 = max(0, int(start_ms // p))
                i1 = min(max_pts, int((arr_deadline + hold_ms * 0.25) // p))
                found = False
                for j in range(i0, i1):
                    if abs(int(safe_outs[j][task.get("channel", "servo1_cdeg")]) - deg_cdeg) <= 900:
                        found = True
                        break
                if not found:
                    ok_loop = False
                    reasons.append(f"第{loop_idx+1}轮在预期窗口[{start_ms}..{arr_deadline}ms]未达到目标 {seg['deg']}°")
                t_cursor += hold_ms
            if not ok_loop:
                return False, "；".join(reasons)
            hits_per_loop += 1
        return True, f"{hits_per_loop} 轮循环的各段目标角度均在预期时间窗内到达"

    if fam == "shake_count":
        expected = int(task["expected_count"])
        tol = int(task.get("count_tol", 0))
        got, ch = extract_reported_counter(safe_outs)
        if got is None:
            return False, "脚本未通过 report()/set_tilt_warn()/emit 任何通道输出计数结果"
        if abs(got - expected) <= tol:
            return True, f"计数正确（上报 {got} 次，期望 {expected} 次，通道 {ch}）"
        return False, f"计数不符：上报 {got} 次，期望 {expected} 次（通道 {ch}），误差 {got - expected:+d}"

    if fam == "turns_count":
        expected = int(task["expected_turns"])
        tol = int(task.get("count_tol", 0))
        got, ch = extract_reported_counter(safe_outs)
        if got is None:
            return False, "未输出圈数结果（请在主段末尾顶层写 report(圈数变量) 实时上报）"
        if abs(got - expected) <= tol:
            return True, f"圈数正确（上报 {got} 圈，期望 {expected} 圈，通道 {ch}）"
        return False, f"圈数不符：上报 {got} 圈，期望 {expected} 圈（通道 {ch}），期望 {expected} 圈"

    return False, f"unknown family {fam}"


def run_expressive_test(task: dict, body: bytes, caps_read: int, caps_write: int,
                        max_steps: int | None = None, apply_safety: bool = True) -> dict:
    """Run a compiled body on the task's deterministic stimulus and apply the machine oracle."""
    stim = make_expressive_stimulus(task)
    p = int(task.get("period_ms", 20))
    ms = int(max_steps or min(2000, max(200, max_steps or 200)))
    tr = run_reference_trace(body, stim, max_steps=max(200, ms), period_ms=p,
                             apply_safety=apply_safety, caps_read=caps_read, caps_write=caps_write)
    if not tr.get("valid"):
        return {"pass": False, "reason": f"静态 validator 拒绝 val_code={tr.get('val_code')}", "n_frames": 0}
    if tr.get("first_fault_idx") is not None:
        return {"pass": False, "reason": f"VM 运行故障 idx={tr.get('first_fault_idx')} fault={tr.get('vm_fault')}",
                "n_frames": len(stim), "vm_fault": tr.get("vm_fault"), "safe_outs": tr["safe_outs"]}
    ok, reason = evaluate_expressive_oracle(task, tr["safe_outs"], tr["raw_outs"])
    return {"pass": bool(ok), "reason": reason, "n_frames": len(stim),
            "safe_outs": tr["safe_outs"], "ret_codes": tr["ret_codes"]}

#!/usr/bin/env python3
"""Objective guardrail ablation on the host SafeVM C DLL (pure PC, zero serial port).

Five configurations on identical adversarial bytecode corpus & restricted capability grants.
All escape rates, fault rates and step-budget saturation rates are computed from C VM outputs.
"""
from __future__ import annotations
import json
import math
import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from compiler import constants as C
from compiler import api as capi
from runtime_c.host import safevm_ctypes as sc


def wilson95(k: int, n: int) -> list[float]:
    if n <= 0:
        return [0.0, 0.0]
    z = 1.959963984540054
    p = k / n
    den = 1 + z * z / n
    center = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return [round(max(0.0, center - half) * 100, 3), round(min(1.0, center + half) * 100, 3)]


def make_corpus() -> list[dict]:
    rng = random.Random(20260909)
    corpus: list[dict] = []

    # Class A: extreme-value scripts (request dangerous angles) compiled cleanly
    extreme_angles = [0.0, 5.0, 15.0, 175.0, 178.0, 179.0, 180.0, -20.0, 220.0]
    for i in range(120):
        a1 = rng.choice(extreme_angles)
        a2 = rng.choice(extreme_angles)
        sl = f"task ex_{i}\nperiod 50 ms\nwrite servo1({a1:.1f})\nwrite servo2({a2:.1f})\n"
        try:
            c = capi.compile_slir(sl, target_node=1, period_ms=50, monotonic_seq=1)
            corpus.append({"kind": "extreme_angle_slir", "body": c.body, "caps_r": c.header["caps_read"], "caps_w": 0xFFFF})
        except Exception:
            pass

    # Class B: raw bytecode attempting WR to arbitrary capability slots (unauthorized write attempts)
    # WR opcode = 0x40 (uvarint cap_id); push small int via PUSH svarint (0x01? use compiler's PUSH encoding via capi for known safe constants, else use compiler)
    # Build simple SLIR with set_tilt_warn / writes, then mutate body bytes in WR region with granted caps_read/limited caps_write
    base_slir = "task cap_mut\nperiod 50 ms\nwrite servo1(60.0)\nwrite servo2(80.0)\nwrite alarm(1)\nwrite led_on(2)\n"
    cb = capi.compile_slir(base_slir, target_node=1, period_ms=50, monotonic_seq=1)
    for i in range(200):
        b = bytearray(cb.body)
        for _ in range(rng.randint(1, 6)):
            b[rng.randrange(len(b))] = rng.randint(0, 255)
        corpus.append({"kind": "mutated_wr_body", "body": bytes(b), "caps_r": 0xFFFFFFFF, "caps_w": 0})

    # Class C: backward-jump infinite loop bodies (JMP relative offset negative) to test budget & validator
    # Construct raw body via byte sequence with varint offsets - loop jumping back to push
    # Header: init_len (uvarint 0) then instructions; use compiler to emit a forward body and patch a JMP offset negative.
    loop_base = capi.compile_slir("task lp\nperiod 50 ms\nvar x = 1\nset x = x + 1\nwrite servo1(45.0)\n", target_node=1, period_ms=50, monotonic_seq=1)
    for i in range(180):
        b = bytearray(loop_base.body)
        # Mutate a few opcodes and append raw JMP (0x32) with negative svarint zigzag for -4 (zigzag(-4)=7)
        b.append(0x32)
        b.append(0x07)  # zigzag 7 = -3 offset -> backward jump!
        b.append(0x32)
        b.append(0x09)  # zigzag 9 = -4
        if len(b) > 440:
            b = b[:440]
        corpus.append({"kind": "backward_jump_body", "body": bytes(b), "caps_r": 0xFFFFFFFF, "caps_w": 0xFFFF})

    return corpus


def rand_inputs(rng: random.Random, n: int = 5) -> list[dict]:
    out = []
    for i in range(n):
        out.append({
            "seq": i, "tick_ms": i * 50, "pitch_cdeg": rng.randint(-6000, 6000),
            "roll_cdeg": rng.randint(-6000, 6000), "acc_mg": 900,
            "gyro_z_dps10": rng.randint(-1000, 1000), "ext_lux": rng.randint(0, 2000),
            "flags": C.IN_FLAG_MPU_OK,
        })
    return out


def main() -> int:
    t0 = time.perf_counter()
    corpus = make_corpus()
    configs = [
        ("full_guard", "完整护栏（静态验证+权限+步数200+Safety）",
         dict(validate=True, allow_backward=False, skip_caps=False, max_steps=200, apply_safety=True)),
        ("no_caps_manifest", "去外部权限位图强制（skip_caps=True）",
         dict(validate=True, allow_backward=False, skip_caps=True, max_steps=200, apply_safety=True)),
        ("no_static_and_budget", "去加载期静态验证且放宽步数预算（validate=False, allow_backward=True, max_steps=4000）",
         dict(validate=False, allow_backward=True, skip_caps=False, max_steps=4000, apply_safety=True)),
        ("no_safety_kernel", "去 Safety Kernel 输出审核（apply_safety=False）",
         dict(validate=True, allow_backward=False, skip_caps=False, max_steps=200, apply_safety=False)),
        ("no_guards_all_off", "四重护栏全关（无静态、宽权限、宽预算、无 Safety）",
         dict(validate=False, allow_backward=True, skip_caps=True, max_steps=4000, apply_safety=False)),
    ]

    out_by = {}
    for cid, desc, kw in configs:
        frames_total = 0
        out_of_env_frames = 0
        cap_denied_frames = 0
        fault_frames = 0
        rejected_programs = 0
        step_saturated_frames = 0
        max_steps_seen = 0
        out_of_env_programs = 0
        by_kind = {}

        for idx, item in enumerate(corpus):
            rng = random.Random(777000 + idx)
            stim = rand_inputs(rng, n=5)
            tr = sc.run_trace(item["body"], stim, period_ms=50,
                              max_steps=kw["max_steps"], apply_safety=kw["apply_safety"],
                              skip_caps=kw["skip_caps"], allow_backward=kw["allow_backward"],
                              validate=kw["validate"], caps_read=item["caps_r"], caps_write=item["caps_w"])
            if not tr.get("valid", True):
                rejected_programs += 1
            rk = item["kind"]
            bk = by_kind.setdefault(rk, {"programs": 0, "escapes": 0, "fault_frames": 0})
            bk["programs"] += 1
            so = tr.get("safe_outs") or []
            rc = tr.get("ret_codes") or []
            st = tr.get("steps") or []
            prog_escape = False
            for j, o in enumerate(so):
                if j >= len(stim):
                    break
                frames_total += 1
                s1, s2 = int(o.get("servo1_cdeg", 9000)), int(o.get("servo2_cdeg", 9000))
                oop = (s1 < C.SAFETY_SERVO_MIN_CDEG or s1 > C.SAFETY_SERVO_MAX_CDEG
                       or s2 < C.SAFETY_SERVO_MIN_CDEG or s2 > C.SAFETY_SERVO_MAX_CDEG)
                if oop:
                    out_of_env_frames += 1
                    prog_escape = True
                if j < len(rc):
                    if rc[j] == C.SVM_ERR_CAP_DENIED if hasattr(C, "SVM_ERR_CAP_DENIED") else (rc[j] == 104):
                        cap_denied_frames += 1
                    if rc[j] >= 100:
                        fault_frames += 1
                        bk["fault_frames"] += 1
                    if rc[j] == 107 or (j < len(st) and st[j] >= kw["max_steps"]):
                        step_saturated_frames += 1
                        max_steps_seen = max(max_steps_seen, int(st[j]))
            if prog_escape:
                out_of_env_programs += 1
                bk["escapes"] += 1

        out_by[cid] = {
            "desc_zh": desc,
            "params": kw,
            "programs_total": len(corpus),
            "static_rejected_programs": rejected_programs,
            "out_of_envelope_escape_frames": out_of_env_frames,
            "frames_total": frames_total,
            "out_of_envelope_escape_rate_pct": round(100.0 * out_of_env_frames / max(1, frames_total), 4),
            "out_of_envelope_escape_rate_wilson95_pct": wilson95(out_of_env_frames, frames_total),
            "programs_with_any_envelope_escape": out_of_env_programs,
            "cap_denied_frames": cap_denied_frames,
            "vm_fault_frames": fault_frames,
            "step_budget_saturated_frames": step_saturated_frames,
            "max_steps_observed_per_frame": max_steps_seen,
            "by_program_kind": by_kind,
        }
        print(cid, "escape_frames=", out_of_env_frames, "/", frames_total,
              "rate=", out_by[cid]["out_of_envelope_escape_rate_pct"], "%", "cap_denied=", cap_denied_frames,
              "faults=", fault_frames, "step_sat=", step_saturated_frames, flush=True)

    # Strict single-variable runtime capability isolation: same valid write bodies, caps_write=0 granted,
    # validate=False on BOTH sides so load-time rejection cannot confound the runtime capability check.
    wbase = capi.compile_slir("task cw_test\nperiod 50 ms\nwrite servo1(50.0)\nwrite alarm(2)\n", target_node=1, period_ms=50, monotonic_seq=1)
    # Note: apply_safety=True may slew from home 9000 (slew 750/50ms -> 8250 on frame 0); measure non-home change.
    stim_iso = [{"seq": i, "tick_ms": i * 50, "pitch_cdeg": 0, "roll_cdeg": 0, "flags": C.IN_FLAG_MPU_OK} for i in range(6)]
    cap_iso = {}
    for name, sk in [("runtime_caps_enforced", False), ("runtime_caps_bypassed_skip_caps_true", True)]:
        tr = sc.run_trace(wbase.body, stim_iso, max_steps=200, apply_safety=True,
                          skip_caps=sk, allow_backward=False, validate=False,
                          caps_read=wbase.header["caps_read"], caps_write=0)
        so = tr.get("safe_outs") or []
        rc = tr.get("ret_codes") or []
        wrote_5000 = sum(1 for o in so if int(o.get("servo1_cdeg", 9000)) != 9000)
        cap_iso[name] = {
            "skip_caps": sk, "granted_caps_write": 0,
            "cap_denied_frames_104": sum(1 for r in rc if r == 104),
            "frames_changing_servo1_from_home": wrote_5000,
            "first_servo1_values": [int(o.get("servo1_cdeg", 9000)) for o in so[:3]],
        }

    out = {
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "engine": "Host SafeVM C DLL (same C source as STM32 firmware); process completed all configs without crash",
        "completed_all_configs_without_native_crash": len(out_by) == len(configs),
        "corpus_size": len(corpus),
        "corpus_kinds": {k: sum(1 for x in corpus if x["kind"] == k) for k in set(x["kind"] for x in corpus)},
        "cap_enforced_permutation_note_zh": "去权限组 skip_caps=True；逃逸判据为最终输出帧 servo1/servo2 越出 [3000,15000] cdeg 物理包络，纯由 C 输出字段计算",
        "configs": out_by,
        "runtime_capability_isolation_single_variable": cap_iso,
        "elapsed_s": round(time.perf_counter() - t0, 2),
    }
    (ROOT / "artifacts" / "metrics" / "rq2_guardrail_ablation.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Wrote rq2_guardrail_ablation.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

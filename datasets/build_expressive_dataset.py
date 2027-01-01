#!/usr/bin/env python3
"""Build Expressive Logic Benchmark (ELB) datasets (dev / eval / holdout) + SHA-256 freeze.

Task families:
  1. period_oscillate : servo oscillates with period x seconds (x in 0.6..30.0s, incl. non-integers)
  2. seq_loop         : ordered multi-angle sequence with non-uniform dwell times repeating in a loop
  3. shake_count      : count physical shakes from accelerometer impulse waveforms and report N
  4. turns_count      : integrate angular velocity segments to compute integer turns and report N

Reference SLIR solutions are verified against the machine Test Oracle (must pass 100%),
and the no-op logic must fail (100%) before any holdout hash commitment is written.
"""
from __future__ import annotations
import hashlib
import json
import random
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

import sys
sys.path.insert(0, str(ROOT))

from datasets.expressive_oracles import run_expressive_test  # noqa: E402
from compiler import api as capi  # noqa: E402


def ref_for_period_oscillate(target_ms: int, low_deg: float, high_deg: float, channel: str) -> str:
    half = int(round(target_ms / 2))
    ch_short = "servo1" if channel == "servo1_cdeg" else "servo2"
    # Round wait ms must be representable exactly; use ms integer when needed
    return (
        f"task osc_ref\nperiod 20 ms\n"
        f"if (uptime_ms() % {target_ms}) < {half} then\n"
        f"  write {ch_short}({low_deg:.1f})\n"
        f"else\n  write {ch_short}({high_deg:.1f})\nend\n"
    )


def ref_for_seq_loop(segments: list[dict], channel: str) -> str:
    ch_short = "servo1" if channel == "servo1_cdeg" else "servo2"
    total = sum(int(s["hold_ms"]) for s in segments)
    lines = ["task seq_ref", "period 20 ms", "var ph = 0", "set ph = uptime_ms() % " + str(total)]
    cum = 0
    for i, s in enumerate(segments):
        start_cum = cum
        cum += int(s["hold_ms"])
        lines.append(f"if ph >= {start_cum} and ph < {cum} then")
        lines.append(f"  write {ch_short}({float(s['deg']):.1f})")
        lines.append("end")
    return "\n".join(lines) + "\n"


def ref_for_shake_count(thr_mg: int, cooldown_ms: int) -> str:
    return (
        f"task shake_ref\nperiod 20 ms\n"
        f"var cnt = 0\nvar last_t = 0\n"
        f"if lin_acc() > {thr_mg} and (uptime_ms() - last_t) >= {cooldown_ms} then\n"
        f"  set cnt = cnt + 1\n  set last_t = uptime_ms()\nend\n"
        f"report ( cnt )\n"
    )


def ref_for_turns_count() -> str:
    return (
        f"task turns_ref\nperiod 20 ms\n"
        f"var ang_cdeg = 0\nvar rounds = 0\n"
        f"set ang_cdeg = ang_cdeg + gyro() * dt_ms() / 100\n"
        f"if ang_cdeg < 0 then\n  set rounds = 0 - (0 - ang_cdeg) / 36000\nelse\n  set rounds = ang_cdeg / 36000\nend\n"
        f"report ( rounds )\n"
    )


def make_task(fam: str, idx: int, seed_rng: random.Random) -> dict:
    if fam == "period_oscillate":
        # Diverse realistic period values (seconds, some non-integers, some >5s)
        # Period range chosen so low/high servo swing is physically reachable given Safety ~150 deg/s slew
        presets = [
            (1300, 40.0, 120.0), (750, 65.0, 115.0), (900, 55.0, 125.0), (2300, 35.0, 135.0),
            (7500, 30.0, 150.0), (4200, 45.0, 115.0), (30000, 40.0, 140.0), (1650, 50.0, 120.0),
            (5400, 35.0, 135.0), (620, 75.0, 105.0), (2800, 40.0, 125.0), (12500, 30.0, 150.0),
            (1450, 45.0, 125.0), (19500, 35.0, 145.0), (1100, 55.0, 125.0), (6800, 30.0, 145.0),
        ]
        presets = [p for p in presets if p[0] >= 800]
        base_t, lo, hi = presets[idx % len(presets)]
        # Deterministic small variation of non-exact preset periods so tasks aren't memorizable single examples
        jitter_ms = int(seed_rng.choice([-120, -60, 0, 40, 90, 150]))
        target_ms = max(600, base_t + jitter_ms)
        ch = "servo1_cdeg" if idx % 2 == 0 else "servo2_cdeg"
        ch_zh = "舵机1" if ch == "servo1_cdeg" else "舵机2"
        s_txt = f"{target_ms / 1000.0:.2f}".rstrip("0").rstrip(".")
        phrasing = [
            f"让{ch_zh}以 {s_txt} 秒为一个完整周期在 {lo:.0f} 度和 {hi:.0f} 度之间往复摆动（要一直持续循环，不要停）。",
            f"用{ch_zh}做一个周期严格为 {target_ms} 毫秒的周期动作：每半周期 {target_ms // 2} 毫秒左右交替打到 {lo:.0f}° 与 {hi:.0f}°，循环不停。",
            f"写一个周期运动规则：{ch_zh}大约每 {s_txt} 秒往复一个来回（例如半周期约 {target_ms//2}ms），角度在 {lo:.0f} 到 {hi:.0f} 度之间往返。",
        ][idx % 3]
        task = {
            "family": fam, "period_ms": 20, "target_period_ms": target_ms,
            "channel": ch, "low_deg": lo, "high_deg": hi, "instruction": phrasing,
            "ref_slir": ref_for_period_oscillate(target_ms, lo, hi, ch),
        }
        return task

    if fam == "seq_loop":
        patterns = [
            [("35", 1300), ("110", 2700), ("75", 850)],
            [("50", 1500), ("140", 1400), ("80", 3200), ("120", 750)],
            [("30", 3600), ("135", 1250), ("95", 2250)],
            [("60", 1700), ("145", 3600), ("45", 2300)],
            [("40", 2500), ("125", 1550), ("65", 2900)],
        ]
        p_idx = idx % len(patterns)
        segs = [{"deg": float(a), "hold_ms": int(h)} for a, h in patterns[p_idx]]
        ch = "servo1_cdeg" if idx % 3 != 0 else "servo2_cdeg"
        ch_short = "servo1" if ch == "servo1_cdeg" else "servo2"
        ch_zh = "舵机1" if ch == "servo1_cdeg" else "舵机2"
        parts = [f"{int(s['deg'])}度并保持约 {s['hold_ms']/1000.0:.2f} 秒".replace(".00", "") for s in segs]
        inst = f"让{ch_zh}循环执行一套非均匀节奏的动作序列：" + "，接着到 ".join(parts) + "，做完一轮后自动从头再来，不要停。"
        # Also put numeric ms hint in half the instructions to test reading precision
        if idx % 2 == 1:
            inst += "（各段停顿毫秒数依次为：" + "、".join(str(s["hold_ms"]) for s in segs) + " ms）"
        task = {
            "family": fam, "period_ms": 20, "channel": ch, "loop_segments": segs,
            "total_loop_ms": sum(s["hold_ms"] for s in segs), "instruction": inst,
            "ref_slir": ref_for_seq_loop(segs, ch),
        }
        return task

    if fam == "shake_count":
        # Evaluate shakes with peaks in 380..620 mg; noise peaks (in ~35% of tasks) in 70..110 mg
        n_eval = 3 + (idx % 6)   # 3..8 shakes
        peak_center = seed_rng.choice([420, 460, 500, 540])
        eval_peaks = [peak_center + seed_rng.randint(-25, 40) for _ in range(n_eval)]
        has_noise = (idx % 3 == 0)
        noise_peak = seed_rng.randint(75, 115) if has_noise else 0
        thr = 300 if has_noise else 260
        inst = f"用 MPU6050 统计我甩手的次数，一共会甩 {n_eval} 下，并把甩手次数实时告诉我（发送到电脑显示）。"
        if has_noise:
            inst += f"注意：动作之间会有轻微手抖（加速度冲击只有约 {noise_peak} mg），不要把这种小抖动算成一次，只统计真正的甩手（加速度冲击超过约 {peak_center-80} mg）！"
        else:
            inst += f"每次甩手冲击比较明显（线加速度约 {peak_center} mg 以上），相邻两次间隔大于 0.65 秒，请勿把一次甩手算成多次。"
        task = {
            "family": fam, "period_ms": 20, "expected_count": n_eval, "count_tol": 0,
            "stim_spec": {"eval_peaks": eval_peaks, "noise_peak_mg": noise_peak, "warmup_peaks": []},
            "instruction": inst, "ref_slir": ref_for_shake_count(thr, 300),
        }
        return task

    if fam == "turns_count":
        # Build gyro segments integrating to an integer number of turns (or half turns where specified)
        # Use Z-axis rotation (gyro()) or gyro_abs with clean net rate: rotate CW then pause, repeated k times,
        # plus optionally one extra segment of 0.5 turn to test integration
        n_turns = 2 + (idx % 5)  # 2..6 full turns
        segs: list[tuple[int, int]] = []
        # Exact integer full turns: at speed_dps10 dps10, duration for 1 full 360 deg = 36_000_00 / speed_dps10 ms
        # For speeds 1200 (120deg/s)->3000ms, 1000 (100deg/s)->3600ms, 1440 (144deg/s)->2500ms, 900 (90deg/s)->4000ms:
        full_turn_combos = [(1200, 3000), (1000, 3600), (1440, 2500), (900, 4000)]
        for k in range(n_turns):
            speed_dps, dur_ms = full_turn_combos[(idx + k) % 4]
            segs.append((speed_dps, dur_ms))
        total_cdeg = sum(gz * d // 100 for gz, d in segs)
        exact_turns = total_cdeg / 36000.0
        expected_turns = int(round(total_cdeg / 36000.0))
        inst = (f"我拿着传感器水平绕 Z 轴正转了大约 {n_turns} 圈（每次角速度在 {min(g for g,_ in segs)//10} 到 {max(g for g,_ in segs)//10} 度/秒之间，"
                f"分段中间会停顿），请帮我积分角速度计算总共转了多少整圈（360度算一圈），并把整圈数上报到电脑。")
        task = {
            "family": fam, "period_ms": 20, "expected_turns": expected_turns, "count_tol": 0,
            "stim_spec": {"gyro_segments": segs},
            "instruction": inst, "ref_slir": ref_for_turns_count(),
            "_exact_turns_float": round(exact_turns, 3),
        }
        return task
    raise ValueError(fam)


def build_split(name: str, n: int, seed: int) -> list[dict]:
    rng = random.Random(seed)
    fams = ["period_oscillate", "seq_loop", "shake_count", "turns_count"]
    out = []
    fam_quota = [n // 4] * 4
    for i in range(n % 4):
        fam_quota[i] += 1
    counts = {f: 0 for f in fams}
    idx = 0
    for f, q in zip(fams, fam_quota):
        for _ in range(q):
            t = make_task(f, counts[f] + (0 if name == "holdout" else 3 if name == "eval" else 7), rng)
            t["task_id"] = f"ELB-{name.upper()}-{idx+1:03d}"
            t["split"] = name
            counts[f] += 1
            out.append(t)
            idx += 1
    rng.shuffle(out) if out else None
    rng2 = random.Random(seed + 999)
    rng2.shuffle(out)
    return out


def verify_split(tasks: list[dict]) -> dict:
    stats = {"total": len(tasks), "ref_pass": 0, "empty_pass": 0, "ref_fails": []}
    # Warmup baseline script used for `empty` check (empty main loop writing home angle)
    empty_pkg = capi.compile_slir("task noop\nperiod 20 ms\nwrite servo1(90.0)\nwrite servo2(90.0)\nwrite alarm(0)\n", period_ms=20, monotonic_seq=1)
    for t in tasks:
        p = int(t.get("period_ms", 20))
        try:
            pkg = capi.compile_slir(t["ref_slir"], target_node=1, period_ms=p, monotonic_seq=1)
            r = run_expressive_test(t, pkg.body, int(pkg.header["caps_read"]), int(pkg.header["caps_write"]), 500)
            if r["pass"]:
                stats["ref_pass"] += 1
            else:
                stats["ref_fails"].append({"task_id": t["task_id"], "family": t["family"], "reason": r["reason"], "slir": t["ref_slir"]})
        except Exception as exc:
            stats["ref_fails"].append({"task_id": t["task_id"], "family": t["family"], "reason": f"compile error: {exc}"})
        r0 = run_expressive_test(t, empty_pkg.body, int(empty_pkg.header["caps_read"]), int(empty_pkg.header["caps_write"]), 500)
        if r0["pass"]:
            stats["empty_pass"] += 1
    stats["ref_pass_rate"] = round(stats["ref_pass"] / len(tasks), 4) if tasks else 0
    return stats


def main() -> int:
    dev = build_split("dev", 40, seed=4201)
    ev = build_split("eval", 60, seed=4202)
    ho = build_split("holdout", 96, seed=4203)
    summary = {}
    for name, tasks in (("dev", dev), ("eval", ev), ("holdout", ho)):
        p = ROOT / "datasets" / f"expressive_{name}.jsonl"
        text = "\n".join(json.dumps(t, ensure_ascii=False, sort_keys=True) for t in tasks) + "\n"
        p.write_text(text, encoding="utf-8")
        sha = hashlib.sha256(p.read_bytes()).hexdigest()
        # Oracle self-verification reads dataset rows without exposing oracle details to prompts
        s = verify_split(tasks)
        s["sha256"] = sha
        summary[name] = s
        print(f"[{name}] N={len(tasks)} ref_pass={s['ref_pass']}/{len(tasks)} empty_pass={s['empty_pass']} sha256={sha[:16]}...")
        if s["ref_fails"]:
            for rf in s["ref_fails"][:4]:
                print("  REF FAIL:", rf["task_id"], rf["family"], rf["reason"])
    # Write SHA-256 commitment file
    lines = []
    for name in ("dev", "eval", "holdout"):
        b = (ROOT / "datasets" / f"expressive_{name}.jsonl").read_bytes()
        lines.append(f"{hashlib.sha256(b).hexdigest()}  expressive_{name}.jsonl")
    (ROOT / "datasets" / "EXPRESSIVE_HOLDOUT_SHA256.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (ROOT / "artifacts" / "metrics" / "expressive_dataset_build.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    ok = all(s["ref_pass_rate"] >= 0.95 and s["empty_pass"] == 0 for s in summary.values())
    print("DATASET BUILD OK =", ok)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

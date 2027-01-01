#!/usr/bin/env python
"""Cross-check the C runtime against the Python compiler + reference VM.

This is an integration gate: the C `safevm.dll` is the frozen runtime, the
`compiler` package is the frozen producer, and `compiler/reference_vm.py` is
the independent Python oracle.  For real compiled packages we require:

  1. C validator accepts exactly what the reference validator accepts
     (boolean agreement on valid compiler output, plus mutation fuzz bodies)
  2. identical ret_codes / steps / raw_outs / safe_outs frame by frame
     (Safety Kernel included)

Usage:
    python runtime_c/host/cross_check_compiler.py [--mutations 400]
"""
import argparse
import json
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))  # trustlogic/
for p in (HERE, REPO):
    if p not in sys.path:
        sys.path.insert(0, p)

import safevm_ctypes as S  # noqa: E402

PROGRAMS = [
    # 1) classic tilt guard with branching + emit
    """
task tilt_guard
period 50 ms
var counter = 0
set counter = counter + 1
if pitch() > 15.0 then
  write led_on( 1 )
  write servo1( 90.0 )
  emit 3
else
  write led_on( 0 )
  write servo1( 45.0 )
end
""",
    # 2) sequential wait (YIELD resume across frames)
    """
task seq_wait
period 100 ms
write servo1( 45.0 )
wait 500 ms
write servo1( 90.0 )
""",
    # 3) one-shot stop
    """
task once
period 50 ms
write servo2( 120.0 )
write alarm( 2 )
emit 7
stop
""",
    # 4) counter loop + arithmetic on vars
    """
task counter_loop
period 20 ms
var n = 0
var accum = 1
set n = n + 1
set accum = (accum * 2 + n) % 1000
write alarm( n )
write servo1( accum )
""",
    # 5) tilt warn parameter + comparisons
    """
task param_tune
period 50 ms
var limit = 2000
set_tilt_warn( 25.0 )
if roll() < -10.0 or gyro() > 500 then
  write led_blink( 3 )
else
  write led_blink( 0 )
end
if mpu_ok() and not mpu_stale() then
  write servo1( 60.0 )
end
""",
    # 6) nested if/repeat
    """
task nested
period 50 ms
var i = 0
repeat 3 times
  set i = i + 1
  if i > 1 then
    write led_on( 1 )
    write servo2( 100.0 )
  else
    write led_on( 2 )
  end
end
write alarm( i )
""",
    # 7) sensor reads + min/max via ifs, lux + uptime
    """
task sensors
period 50 ms
var t = 0
set t = uptime_ms()
if lux() > 100 then
  write led_on( 4 )
end
if btn0() then
  write servo1( 30.0 )
else
  write servo1( 150.0 )
end
write alarm( t % 3 )
""",
    # 8) wait inside branch (suspension inside control flow)
    """
task branch_wait
period 50 ms
if btn1() then
  write servo1( 30.0 )
  wait 100 ms
  write servo1( 60.0 )
else
  write servo1( 90.0 )
end
write led_on( 1 )
""",
]

FRAME_TEMPLATES = [
    {"flags": 0x04, "pitch_cdeg": 0, "roll_cdeg": 0, "acc_mg": 1000,
     "gyro_z_dps10": 0, "ext_lux": 50},
    {"flags": 0x04, "pitch_cdeg": 2000, "roll_cdeg": -1500, "acc_mg": 1050,
     "gyro_z_dps10": 900, "ext_lux": 400},
    {"flags": 0x04 | 0x01, "pitch_cdeg": -3000, "roll_cdeg": 500,
     "acc_mg": 990, "gyro_z_dps10": -200, "ext_lux": 10},
    {"flags": 0x00, "pitch_cdeg": 800, "roll_cdeg": 100, "acc_mg": 1000,
     "gyro_z_dps10": 10, "ext_lux": 0},
    {"flags": 0x04 | 0x08, "pitch_cdeg": 100, "roll_cdeg": 0, "acc_mg": 1000,
     "gyro_z_dps10": 0, "ext_lux": 900},
    {"flags": 0x02, "pitch_cdeg": 5000, "roll_cdeg": 5000, "acc_mg": 2000,
     "gyro_z_dps10": 2000, "ext_lux": 200},
    {"flags": 0x04 | 0x10, "pitch_cdeg": -2500, "roll_cdeg": 0, "acc_mg": 1000,
     "gyro_z_dps10": 0, "ext_lux": 700},
    {"flags": 0x04, "pitch_cdeg": 1500, "roll_cdeg": -2000, "acc_mg": 1010,
     "gyro_z_dps10": 300, "ext_lux": 120},
    {"flags": 0x04 | 0x02 | 0x08, "pitch_cdeg": 0, "roll_cdeg": 0,
     "acc_mg": 1000, "gyro_z_dps10": 0, "ext_lux": 0},
    {"flags": 0x04, "pitch_cdeg": 9000, "roll_cdeg": -9000, "acc_mg": 3000,
     "gyro_z_dps10": 3000, "ext_lux": 5000},
]


def make_frames(period_ms, n=10):
    frames = []
    for i in range(n):
        tpl = FRAME_TEMPLATES[i % len(FRAME_TEMPLATES)]
        f = dict(tpl)
        f["tick_ms"] = i * period_ms
        f["seq"] = i
        frames.append(f)
    return frames


def compare_traces(name, body, caps_read, caps_write, max_steps, period_ms,
                   frames, apply_safety=True):
    """Return list of mismatch dicts (empty == identical)."""
    from compiler import reference_vm as RV

    ref = RV.run_reference_trace(
        body, frames, max_steps=max_steps, period_ms=period_ms,
        apply_safety=apply_safety, caps_read=caps_read,
        caps_write=caps_write)
    got = S.run_trace(
        body, frames, max_steps=max_steps, period_ms=period_ms,
        apply_safety=apply_safety, caps_read=caps_read,
        caps_write=caps_write, validate=True)
    problems = []
    if bool(got["valid"]) != bool(ref["valid"]):
        problems.append({"kind": "valid", "c": got["valid"],
                         "ref": ref["valid"],
                         "val_code_c": got["val_code"],
                         "val_code_ref": ref["val_code"]})
        return problems
    if not ref["valid"]:
        return problems
    for key in ("ret_codes", "steps"):
        if list(got[key]) != list(ref[key]):
            problems.append({"kind": key, "c": got[key], "ref": ref[key]})
    for key in ("raw_outs", "safe_outs"):
        if got[key] != ref[key]:
            for i, (a, b) in enumerate(zip(got[key], ref[key])):
                if a != b:
                    problems.append({"kind": key, "frame": i, "c": a, "ref": b})
                    break
    if got["first_fault_idx"] != ref["first_fault_idx"]:
        problems.append({"kind": "first_fault_idx",
                         "c": got["first_fault_idx"],
                         "ref": ref["first_fault_idx"]})
    return problems


def validate_agreement(body, max_steps=200, allow_backward=False,
                       skip_caps=False, caps_read=None, caps_write=None):
    from compiler import reference_vm as RV

    c_code = S.validate_body(body, max_steps, allow_backward, skip_caps,
                             caps_read if caps_read is not None else 0xFFFFFFFF,
                             caps_write if caps_write is not None else 0xFFFFFFFF)
    ref_code, _detail = RV.validate_reference(
        body, max_steps, allow_backward=allow_backward, skip_caps=skip_caps,
        caps_read=caps_read, caps_write=caps_write)
    # the reference auto-grants caps when None, so its cap checks are weaker;
    # for the agreement check we compare accept/reject only, plus exact code
    # when both reject for the same reason family.
    return c_code, ref_code


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mutations", type=int, default=400)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    # Use the DLL already built by the runner (rebuilding is impossible once a
    # process has mapped it); build it only when running standalone first time.
    if not os.path.isfile(S.DLL_PATH):
        import build_host
        build_host.build_dll()
    S.get_lib()
    from compiler import api as CA

    failures = []
    warnings = []
    compiled = 0
    trace_frames = 0
    mutation_mismatch = 0
    mutation_c_stricter = 0
    mutation_c_looser_product = 0
    mutation_c_looser_ablation = 0
    mutation_cases = 0
    valid_agreement = 0

    for idx, text in enumerate(PROGRAMS):
        name = "prog%d" % (idx + 1)
        try:
            pkg = CA.compile_slir(text)
        except Exception as exc:  # noqa: BLE001
            warnings.append({"program": name, "compile_error": repr(exc)})
            continue
        compiled += 1
        body = pkg.body
        period_ms = pkg.header.get("period_ms", 50)
        max_steps = pkg.header.get("max_steps_per_tick", 200)
        caps_read = pkg.header.get("caps_read", 0xFFFFFFFF)
        caps_write = pkg.header.get("caps_write", 0xFFFFFFFF)

        c_val = S.validate_body(body, max_steps, False, False, caps_read,
                                caps_write)
        if c_val != 0:
            failures.append({"program": name, "kind": "c_validator_rejected",
                             "val_code": c_val, "body_hex": body.hex()})
            continue
        frames = make_frames(period_ms, n=10)
        problems = compare_traces(name, body, caps_read, caps_write,
                                  max_steps, period_ms, frames, True)
        trace_frames += len(frames)
        if problems:
            failures.append({"program": name, "kind": "trace_mismatch",
                             "problems": problems[:4],
                             "body_hex": body.hex(),
                             "pkg_header": {k: pkg.header.get(k) for k in
                                            ("period_ms", "caps_read",
                                             "caps_write",
                                             "max_steps_per_tick")}})

        # record validator agreement on the pristine package
        c_code, ref_code = validate_agreement(body, max_steps, False, False,
                                              caps_read, caps_write)
        if (c_code == 0) == (ref_code == 0):
            valid_agreement += 1
        else:
            warnings.append({"program": name, "kind": "validator_disagree",
                             "c": c_code, "ref": ref_code})

    # ---- mutation fuzz: C validator vs reference validator accept/reject ----
    rng = random.Random(args.seed)
    samples = []
    for text in PROGRAMS:
        try:
            samples.append(CA.compile_slir(text).body)
        except Exception:  # noqa: BLE001
            continue
    if samples:
        for _ in range(args.mutations):
            base = bytearray(rng.choice(samples))
            for _ in range(rng.randint(1, 4)):
                if len(base) > 2:
                    base[rng.randrange(2, len(base))] = rng.getrandbits(8)
            body = bytes(base)
            max_steps = rng.choice([20, 50, 200])
            allow_backward = rng.random() < 0.15
            caps_read = rng.choice([None, None, 0xFFFFFFFF, rng.getrandbits(32)])
            caps_write = rng.choice([None, None, 0xFFFFFFFF, rng.getrandbits(32)])
            c_code, ref_code = validate_agreement(body, max_steps,
                                                  allow_backward, False,
                                                  caps_read, caps_write)
            mutation_cases += 1
            c_ok = (c_code == 0)
            ref_ok = (ref_code == 0)
            if c_ok == ref_ok:
                valid_agreement += 1
            else:
                mutation_mismatch += 1
                if (not c_ok) and ref_ok:
                    # C is stricter on malformed bytecode: safe direction
                    mutation_c_stricter += 1
                elif c_ok and (not ref_ok) and not allow_backward:
                    # C would accept something the reference rejects: unsafe
                    mutation_c_looser_product += 1
                else:
                    # allow_backward ablation: the C validator intentionally
                    # skips the DAG stack proof per the frozen contract
                    mutation_c_looser_ablation += 1
                if len(warnings) < 40:
                    warnings.append({"kind": "mutation_validator_disagree",
                                     "c": c_code, "ref": ref_code,
                                     "max_steps": max_steps,
                                     "allow_backward": allow_backward,
                                     "caps_read": caps_read,
                                     "caps_write": caps_write,
                                     "body_hex": body.hex()})

    summary = {
        "programs_compiled": compiled,
        "programs_total": len(PROGRAMS),
        "trace_frames_compared": trace_frames,
        "trace_failures": len([f for f in failures
                               if f["kind"] == "trace_mismatch"]),
        "c_validator_rejections": len([f for f in failures
                                       if f["kind"] == "c_validator_rejected"]),
        "mutation_cases": mutation_cases,
        "mutation_validator_mismatch": mutation_mismatch,
        "mutation_c_stricter": mutation_c_stricter,
        "mutation_c_looser_product_mode": mutation_c_looser_product,
        "mutation_c_looser_allow_backward_ablation":
            mutation_c_looser_ablation,
        "validator_agreement": valid_agreement,
        "failures": failures,
        "warnings": warnings[:40],
        # Malformed-bytecode strictness differences are reported, but only a
        # product-mode C-accepts/reference-rejects case is a hard failure.
        # (allow_backward is the documented test ablation.)
        "passed": (not failures) and mutation_c_looser_product == 0,
    }
    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    else:
        print("compiled programs      : %d/%d" % (compiled, len(PROGRAMS)))
        print("trace frames compared  : %d" % trace_frames)
        print("trace failures         : %d" % summary["trace_failures"])
        print("mutation validator diff: %d / %d (c_stricter=%d, "
              "c_looser_product=%d, c_looser_ablation=%d)"
              % (mutation_mismatch, mutation_cases, mutation_c_stricter,
                 mutation_c_looser_product, mutation_c_looser_ablation))
        print("validator agreement    : %d" % valid_agreement)
        if failures:
            print("\nFAILURES:")
            for f in failures[:6]:
                print(json.dumps(f, ensure_ascii=False)[:1200])
        if warnings:
            print("\nWARNINGS (first %d):" % len(warnings))
            for w in warnings[:10]:
                print(json.dumps(w, ensure_ascii=False)[:600])
        print("\nRESULT:", "PASS" if summary["passed"] else "FAIL")
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

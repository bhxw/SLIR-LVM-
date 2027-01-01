#!/usr/bin/env python
"""Random / mutation fuzzer for the SafeVM C runtime (`safevm.dll`).

Runs >= 200,000 random bytecode bodies through the exact host path
(`safevm_ctypes.run_trace`: load + init_vars + run_tick + safety_apply) and
asserts that the process never crashes.

Crash isolation: the work is split into independent batches, each executed in
its own child process.  A child that dies (segfault / access violation / abort)
is counted as a crash; the parent then bisects the batch (re-running halves
from the recorded body index) so the exact offending body can be reproduced
with `--worker --seed S --start K --count 1`.

Usage:
    python runtime_c/host/fuzz_host.py                    # 200000 cases
    python runtime_c/host/fuzz_host.py --n 20000 --jobs 4
    python runtime_c/host/fuzz_host.py --worker --seed 7 --count 1000
"""
import argparse
import json
import os
import random
import struct
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

OPCODE = {
    "NOP": 0x00, "PUSH": 0x01, "LD": 0x02, "ST": 0x03, "LD_IN": 0x04,
    "LD_FLAG": 0x05, "ADD": 0x10, "SUB": 0x11, "MUL": 0x12, "DIV": 0x13,
    "MOD": 0x14, "ABS": 0x15, "MIN": 0x16, "MAX": 0x17, "CLAMP": 0x18,
    "LT": 0x19, "GT": 0x1A, "LE": 0x1B, "GE": 0x1C, "EQ": 0x1D, "NE": 0x1E,
    "AND": 0x1F, "OR": 0x20, "NOT": 0x21, "JZ": 0x30, "JNZ": 0x31,
    "JMP": 0x32, "YIELD": 0x33, "STOP": 0x3E, "HALT": 0x3F, "WR": 0x40,
    "EMIT": 0x41,
}
UVAR_OPS = ("LD", "ST", "LD_IN", "LD_FLAG", "WR", "EMIT", "YIELD")
SVAR_OPS = ("PUSH", "JZ", "JNZ", "JMP")
ALL_OPS = list(OPCODE)

def enc_uvarint(v):
    v = int(v) & 0xFFFFFFFF
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def enc_svarint(v):
    v = int(v)
    zz = ((v << 1) ^ (v >> 31)) & 0xFFFFFFFF
    return enc_uvarint(zz)


def _hdr(init):
    return struct.pack("<H", len(init)) + init


# Bodies that look like compiler output (hand-assembled tilt-guard style
# programs) used as mutation seeds.
SAMPLES = [
    # PUSH 1 ; WR 4 (alarm) ; HALT
    _hdr(b"") + bytes([0x01]) + enc_svarint(1) + bytes([0x40, 0x04, 0x3F]),
    # init: PUSH 0 ; ST 0   main: LD 0 ; PUSH 1 ; ADD ; ST 0 ; HALT
    _hdr(bytes([0x01]) + enc_svarint(0) + bytes([0x03, 0x00]))
    + bytes([0x02, 0x00, 0x01]) + enc_svarint(1)
    + bytes([0x10, 0x03, 0x00, 0x3F]),
    # PUSH 4500 ; WR 0 ; YIELD 500 ; PUSH 9000 ; WR 0 ; HALT
    _hdr(b"") + bytes([0x01]) + enc_svarint(4500)
    + bytes([0x40, 0x00, 0x33]) + enc_uvarint(500)
    + bytes([0x01]) + enc_svarint(9000) + bytes([0x40, 0x00, 0x3F]),
    # LD_IN 0 ; PUSH 1500 ; GT ; JZ +2 ; PUSH 1 ; WR 2 ; HALT
    _hdr(b"") + bytes([0x04, 0x00, 0x01]) + enc_svarint(1500)
    + bytes([0x17, 0x30]) + enc_svarint(2)
    + bytes([0x01]) + enc_svarint(1) + bytes([0x40, 0x02, 0x3F]),
]


def gen_body(rng):
    """Generate one fuzz body (pure random, structured, opcode-random, mutated)."""
    kind = rng.random()
    if kind < 0.25:
        # pure random bytes with a random 2-byte "init_len" header
        n = rng.randrange(1, 120)
        return bytes(rng.getrandbits(8) for _ in range(n))
    if kind < 0.50:
        # valid header + fully random payload (most bodies fail load/validate)
        init_len = rng.choice([0, 0, 0, 1, 2, 4, rng.randrange(0, 24)])
        init = bytes(rng.getrandbits(8) for _ in range(init_len))
        main = bytes(rng.getrandbits(8) for _ in range(rng.randrange(1, 96)))
        return struct.pack("<H", len(init)) + init + main
    if kind < 0.72:
        # structured: random opcodes with bounded/mutated operands
        main = bytearray()
        for _ in range(rng.randrange(1, 48)):
            name = rng.choice(ALL_OPS)
            main.append(OPCODE[name])
            if name in UVAR_OPS:
                main += enc_uvarint(rng.choice(
                    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 15, 63, 64, 100, 255,
                     500, 1000, 60000, 70000, 0xFFFFFFFF]))
            elif name in SVAR_OPS:
                main += enc_svarint(rng.choice(
                    [0, 1, -1, 2, -2, 3, -3, 7, -7, 10, -10, 100, -100,
                     1000, -1000, 65535, -65536]))
            if rng.random() < 0.03:
                # deliberately truncate an operand
                main = main[:-1]
        init_len = rng.choice([0, 0, 0, rng.randrange(0, 12)])
        init = bytes(rng.getrandbits(8) for _ in range(init_len))
        return struct.pack("<H", len(init)) + init + bytes(main)
    if kind < 0.90:
        # a body with an over-long init_len header (load-time rejection path)
        body = bytearray(struct.pack("<H", rng.randrange(0, 65536)))
        body += bytes(rng.getrandbits(8) for _ in range(rng.randrange(0, 80)))
        return bytes(body)
    # mutate a compiled sample by 1..4 byte flips
    base = bytearray(rng.choice(SAMPLES))
    for _ in range(rng.randint(1, 4)):
        if len(base) > 2:
            idx = rng.randrange(2, len(base))
            base[idx] = rng.getrandbits(8)
    return bytes(base)


def gen_frames(rng, period_ms):
    n = rng.randint(4, 8)
    frames = []
    for i in range(n):
        frames.append({
            "tick_ms": i * period_ms + rng.choice([0, 0, 0, 1, 20, -1]),
            "pitch_cdeg": rng.choice([0, rng.randrange(-9000, 9000),
                                      rng.randrange(-2 ** 31, 2 ** 31)]),
            "roll_cdeg": rng.choice([0, rng.randrange(-9000, 9000)]),
            "acc_mg": rng.choice([1000, rng.randrange(-3000, 3000)]),
            "gyro_z_dps10": rng.choice([0, rng.randrange(-30000, 30000)]),
            "ext_lux": rng.choice([0, rng.randrange(0, 65536)]),
            "flags": rng.randrange(0, 32),
        })
    return frames


def run_batch(seed, count, start=0, verbose=False):
    """Run `count` fuzz cases starting at index `start`; returns a stats dict."""
    import safevm_ctypes as S

    stats = {
        "ran": 0,
        "load_rejected": 0,
        "val_rejected": 0,
        "runtime_faults": 0,
        "frames": 0,
        "seed": seed,
        "start": start,
        "count": count,
        "bodies": 0,
    }
    for k in range(start, start + count):
        rng = random.Random(seed * 1000003 + k)
        body = gen_body(rng)
        period_ms = rng.choice([20, 50, 100, 200, 1000])
        frames = gen_frames(rng, period_ms)
        max_steps = rng.choice([1, 5, 20, 60, 200, 600, 2000])
        validate = rng.random() < 0.5
        stats["bodies"] += 1
        res = S.run_trace(
            body, frames, max_steps=max_steps, period_ms=period_ms,
            apply_safety=rng.random() < 0.6,
            skip_caps=rng.random() < 0.3,
            allow_backward=rng.random() < 0.2,
            validate=validate,
            caps_read=rng.choice([0xFFFFFFFF, 0xFFFFFFFF, 0x00000000,
                                  rng.getrandbits(32)]),
            caps_write=rng.choice([0xFFFFFFFF, 0xFFFFFFFF, 0x00000000,
                                   rng.getrandbits(32)]),
        )
        stats["ran"] += 1
        stats["frames"] += len(frames)
        if validate and res["val_code"] != 0:
            stats["val_rejected"] += 1
            continue
        if not res["valid"]:
            stats["load_rejected"] += 1
            continue
        if res["vm_fault"] >= 100:
            stats["runtime_faults"] += 1
        # touch every produced field so a corrupted struct would surface here
        for out in res["raw_outs"]:
            if len(out) != 8:
                raise RuntimeError("bad raw_out shape")
        if verbose and k % 10000 == 0:
            sys.stderr.write("batch seed=%d k=%d\n" % (seed, k))
    return stats


def _run_worker(seed, count, start):
    stats = run_batch(seed, count, start)
    sys.stdout.write("FUZZ_RESULT " + json.dumps(stats) + "\n")
    sys.stdout.flush()
    return 0


def _parse_batch_output(stdout_text):
    for line in reversed(stdout_text.splitlines()):
        if line.startswith("FUZZ_RESULT "):
            return json.loads(line[len("FUZZ_RESULT "):])
    return None


def _spawn_batch(seed, count, start=0):
    return subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--worker",
         "--seed", str(seed), "--count", str(count), "--start", str(start)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _bisect_crash(seed, count, start, depth=0, found=None):
    """Find the smallest failing sub-batch and record the offending body."""
    if found is not None:
        return found
    if count <= 1:
        rng = random.Random(seed * 1000003 + start)
        body = gen_body(rng)
        return {"seed": seed, "index": start, "body_hex": body.hex(),
                "path": "single-case"}
    half = count // 2
    for (s, c) in ((start, half), (start + half, count - half)):
        proc = _spawn_batch(seed, c, s)
        out, err = proc.communicate()
        if proc.returncode != 0:
            found = _bisect_crash(seed, c, s, depth + 1, found)
            break
    return found


def run_fuzz(total=200000, jobs=6, batch=10000, seed=20240101,
             verbose=True):
    import build_host
    build_host.build_dll()  # always fuzz the freshly built runtime

    started = time.time()
    batches = []
    remaining = total
    idx = 0
    while remaining > 0:
        n = min(batch, remaining)
        batches.append((seed, n, idx * batch))
        remaining -= n
        idx += 1

    agg = {"fuzz_ran": 0, "fuzz_crashes": 0, "frames": 0,
           "load_rejected": 0, "val_rejected": 0, "runtime_faults": 0,
           "batches": 0, "crashes_detail": []}

    pending = list(batches)
    running = []
    while pending or running:
        while pending and len(running) < jobs:
            s, n, st = pending.pop(0)
            running.append((s, n, st, _spawn_batch(s, n, st)))
        s, n, st, proc = running.pop(0)
        out, err = proc.communicate()
        text = out.decode("utf-8", "replace")
        if proc.returncode != 0:
            agg["fuzz_crashes"] += 1
            detail = {"seed": s, "count": n, "start": st,
                      "returncode": proc.returncode,
                      "stderr": err.decode("utf-8", "replace")[-800:]}
            found = _bisect_crash(s, n, st)
            detail["crash_case"] = found
            agg["crashes_detail"].append(detail)
            if verbose:
                sys.stderr.write("CRASH in batch seed=%d start=%d rc=%d\n"
                                 % (s, st, proc.returncode))
            continue
        stats = _parse_batch_output(text)
        if stats is None:
            agg["fuzz_crashes"] += 1
            agg["crashes_detail"].append(
                {"seed": s, "count": n, "start": st,
                 "error": "no FUZZ_RESULT line",
                 "stdout_tail": text[-500:]})
            continue
        agg["batches"] += 1
        agg["fuzz_ran"] += stats["ran"]
        agg["frames"] += stats["frames"]
        agg["load_rejected"] += stats["load_rejected"]
        agg["val_rejected"] += stats["val_rejected"]
        agg["runtime_faults"] += stats["runtime_faults"]
        if verbose:
            sys.stderr.write("batch %d/%d ok (ran=%d)\n"
                             % (agg["batches"], len(batches), stats["ran"]))
            sys.stderr.flush()

    agg["elapsed_s"] = round(time.time() - started, 2)
    agg["seed"] = seed
    agg["jobs"] = jobs
    agg["batch_size"] = batch
    return agg


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--n", type=int, default=200000, help="total bodies")
    ap.add_argument("--jobs", type=int, default=6, help="parallel workers")
    ap.add_argument("--batch", type=int, default=10000, help="bodies per worker")
    ap.add_argument("--seed", type=int, default=20240101)
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--count", type=int, default=None)
    ap.add_argument("--worker", action="store_true")
    ap.add_argument("--json-out", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    if args.worker:
        count = args.count if args.count is not None else args.batch
        return _run_worker(args.seed, count, args.start)

    agg = run_fuzz(total=args.n, jobs=args.jobs, batch=args.batch,
                   seed=args.seed, verbose=not args.quiet)
    text = json.dumps(agg, ensure_ascii=False, indent=2)
    print(text)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    return 0 if agg["fuzz_crashes"] == 0 else 2


if __name__ == "__main__":
    sys.exit(main())

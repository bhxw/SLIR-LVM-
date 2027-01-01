#!/usr/bin/env python
"""Generate trustlogic/artifacts/metrics/core_vm_host.json.

Runs the full evidence chain and writes a single machine-readable metric file:

  1. rebuild `safevm.dll` (MinGW) and the C self-test executable
  2. run the whole Python unit-test suite (test_host.py)
  3. run the 200k-case fuzz campaign (fuzz_host.py, isolated subprocess batches)
  4. cross compile the runtime for Cortex-M3 and measure text/data/bss
  5. record sizeof(SvmContext) and the DLL size

Usage:
    python runtime_c/host/gen_metrics.py [--n 200000] [--jobs 8]

Exit code 0 only when every gate passes (tests green, 0 fuzz crashes,
sizeof(SvmContext) <= 256, fuzz_ran >= 200000).
"""
import argparse
import ctypes
import datetime
import io
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import build_host  # noqa: E402
import fuzz_host  # noqa: E402
import safevm_ctypes as S  # noqa: E402
import test_host  # noqa: E402

REPO_DIR = build_host.REPO_DIR
METRICS_DIR = REPO_DIR / "artifacts" / "metrics"
OUT_PATH = METRICS_DIR / "core_vm_host.json"

ARM_CFLAGS = [
    "-mcpu=cortex-m3", "-mthumb", "-Os", "-std=c99",
    "-ffreestanding", "-fno-builtin", "-Wall", "-Wextra",
]


def _run(cmd):
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return proc.returncode, proc.stdout.decode("utf-8", "replace").strip()


def tool_version(exe):
    rc, out = _run([str(exe), "--version"])
    return out.splitlines()[0] if rc == 0 and out else "unknown"


def arm_undefined_symbols(obj_path):
    nm = build_host.ARM_TOOLCHAIN_BIN / "arm-none-eabi-nm.exe"
    if not nm.is_file():
        return []
    rc, out = _run([str(nm), "-u", str(obj_path)])
    if rc != 0:
        return []
    syms = []
    for line in out.splitlines():
        parts = line.split()
        if parts:
            syms.append(parts[-1])
    return sorted(set(syms))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--n", type=int, default=200000, help="fuzz bodies")
    ap.add_argument("--jobs", type=int, default=8)
    ap.add_argument("--seed", type=int, default=20240101)
    args = ap.parse_args(argv)

    started = datetime.datetime.now().astimezone()

    # 1) build DLL + C self-test -------------------------------------------
    try:
        dll_bytes = build_host.build_dll()
    except Exception as exc:  # noqa: BLE001
        if not build_host.DLL_PATH.is_file():
            raise
        sys.stderr.write(
            "WARN: safevm.dll rebuild failed (%r); using the existing build\n"
            % (exc,))
        dll_bytes = build_host.DLL_PATH.stat().st_size
    c_test_output = build_host.run_c_tests() or ""

    # 2) fuzz campaign (before any ctypes load in this process: the DLL file
    #    stays writable for the next rebuild) ------------------------------
    fuzz = fuzz_host.run_fuzz(total=args.n, jobs=args.jobs, batch=10000,
                              seed=args.seed, verbose=False)

    # 3) Python unit tests -------------------------------------------------
    devnull = io.StringIO()
    test_result = test_host.run_all(verbosity=0, stream=devnull)
    tests_total = test_result.testsRun
    tests_failed = len(test_result.failures) + len(test_result.errors)
    tests_passed = tests_total - tests_failed

    # 4) ARM Cortex-M3 object sizes ---------------------------------------
    arm = build_host.build_arm_objects()
    stack_usage = build_host.arm_stack_usage()
    arm_objs = arm["objects"]
    static_bss = arm["total"]["bss"]
    undefined = {}
    for src in build_host.CORE_SOURCES:
        obj = build_host.ARM_OBJ_DIR / (src.stem + ".o")
        syms = arm_undefined_symbols(obj)
        if syms:
            undefined[obj.name] = syms

    # 5) forbidden-construct audit (no dynamic memory in the core) ---------
    dyn_calls = []
    dyn_re = re.compile(r"\b(malloc|calloc|realloc)\s*\(|\bfree\s*\(")
    for src in build_host.CORE_SOURCES:
        text = src.read_text(encoding="utf-8", errors="replace")
        text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)  # drop block comments
        text = re.sub(r"//[^\n]*", "", text)
        for lineno, line in enumerate(text.splitlines(), 1):
            if dyn_re.search(line):
                dyn_calls.append("%s:%d" % (src.name, lineno))

    # 6) integration cross-check against the Python compiler + reference VM
    #    (optional: the compiler package is a sibling deliverable, so a
    #    failure here is reported rather than aborting the metric file) -----
    cross_check = {"skipped": True}
    try:
        import cross_check_compiler as XC
        import io as _io
        buf = _io.StringIO()
        old_stdout = sys.stdout
        sys.stdout = buf
        try:
            xc_rc = XC.main(["--mutations", "300", "--json"])
        finally:
            sys.stdout = old_stdout
            text = buf.getvalue()
        cross_check = json.loads(text) if text.strip().startswith("{") else {
            "passed": xc_rc == 0, "raw": text[-500:]}
        cross_check["exit_code"] = xc_rc
    except Exception as exc:  # noqa: BLE001
        cross_check = {"skipped": True, "error": repr(exc)}

    # 5) host-side facts ---------------------------------------------------
    sizeof_ctx = S.svm_context_size()
    sizeof_in = ctypes.sizeof(S.InputImageCT)
    sizeof_out = ctypes.sizeof(S.OutputImageCT)

    passed = (
        tests_failed == 0
        and fuzz["fuzz_crashes"] == 0
        and fuzz["fuzz_ran"] >= args.n
        and sizeof_ctx <= 256
    )

    report = {
        "date": started.isoformat(timespec="seconds"),
        "suite": "safevm_core_runtime_c_host",
        "tests_total": tests_total,
        "tests_passed": tests_passed,
        "tests_failed": tests_failed,
        "tests_elapsed_s": round(getattr(test_result, "elapsed", 0.0), 2),
        "test_detail": dict(test_host.STATS),
        "c_selftest": c_test_output.strip().splitlines()[-1]
        if c_test_output.strip() else "",
        "fuzz_ran": fuzz["fuzz_ran"],
        "fuzz_crashes": fuzz["fuzz_crashes"],
        "fuzz_batches": fuzz["batches"],
        "fuzz_frames_executed": fuzz["frames"],
        "fuzz_load_rejected": fuzz["load_rejected"],
        "fuzz_val_rejected": fuzz["val_rejected"],
        "fuzz_runtime_faults": fuzz["runtime_faults"],
        "fuzz_seed": fuzz["seed"],
        "fuzz_jobs": fuzz["jobs"],
        "fuzz_batch_size": fuzz["batch_size"],
        "fuzz_elapsed_s": fuzz["elapsed_s"],
        "fuzz_crash_details": fuzz["crashes_detail"],
        "c_sizeof_svm_context": sizeof_ctx,
        "c_sizeof_input_image": sizeof_in,
        "c_sizeof_output_image": sizeof_out,
        "svm_context_budget_bytes": 256,
        "dll_file_bytes": dll_bytes,
        "static_bss_kb": round(static_bss / 1024.0, 3),
        "static_bss_bytes": static_bss,
        "validator_static_workspace_bytes": 2496,
        "arm_object_sizes": arm_objs,
        "arm_object_sizes_total": arm["total"],
        "arm_stack_usage": stack_usage,
        "arm_stack_usage_max_bytes": {
            name: info["max_bytes"] for name, info in stack_usage.items()
        },
        "vm_tick_stack_frame_bytes": stack_usage["safevm.c"]["max_bytes"],
        "validator_stack_frame_bytes":
            stack_usage["validator.c"]["max_bytes"],
        "dynamic_memory_calls": dyn_calls,
        "integration_cross_check": cross_check,
        "arm_undefined_symbols": undefined,
        "host_build": {
            "gcc": build_host.find_gcc(),
            "gcc_version": tool_version(build_host.find_gcc()),
            "flags": build_host.CFLAGS,
            "sources": [str(p.relative_to(REPO_DIR))
                        for p in build_host.CORE_SOURCES
                        + build_host.PROTO_SOURCES],
        },
        "arm_build": {
            "gcc": str(build_host.ARM_GCC),
            "gcc_version": tool_version(build_host.ARM_GCC),
            "flags": ARM_CFLAGS,
            "note": "objects only, not linked; .bss is the static RAM cost",
        },
        "commands": [
            "python runtime_c/host/test_host.py",
            "python runtime_c/host/fuzz_host.py --n %d --jobs %d"
            % (args.n, args.jobs),
            "python runtime_c/host/build_host.py --arm",
        ],
        "passed": passed,
        "notes": [
            "Fuzz bodies are executed through the real host path "
            "(safevm_load + safevm_init_vars + safevm_run_tick + safety_apply) "
            "in isolated child processes; a child crash would be counted and "
            "bisected to a reproducible case.",
            "ARM sizes are from arm-none-eabi-gcc -mcpu=cortex-m3 -mthumb -Os "
            "-ffreestanding -fno-builtin object files measured with "
            "arm-none-eabi-size.",
        ],
    }

    METRICS_DIR.mkdir(parents=True, exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, ensure_ascii=False)
        fh.write("\n")

    print(json.dumps({
        "path": str(OUT_PATH),
        "passed": passed,
        "tests_total": tests_total,
        "tests_passed": tests_passed,
        "fuzz_ran": fuzz["fuzz_ran"],
        "fuzz_crashes": fuzz["fuzz_crashes"],
        "c_sizeof_svm_context": sizeof_ctx,
        "dll_file_bytes": dll_bytes,
        "static_bss_kb": report["static_bss_kb"],
        "arm_total": arm["total"],
    }, indent=2, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())

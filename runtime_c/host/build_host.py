#!/usr/bin/env python
"""Build script for the SafeVM pure-C runtime host artifacts.

Runs with the *system* python (standard library only) and MinGW gcc:

  1. `runtime_c/host/safevm.dll` — shared library exporting the whole frozen
     `safevm.h` / `crypto_mini.h` API (fixed path, consumed by the ctypes
     wrapper `safevm_ctypes.py` used by every other module).
  2. `runtime_c/host/safevm_tests.exe` — optional C self-test (only if
     `host/test_main.c` exists).
  3. Optional ARM Cortex-M3 objects (`--arm`) cross compiled with
     `arm-none-eabi-gcc -mcpu=cortex-m3 -mthumb -Os -ffreestanding -fno-builtin`
     and measured with `arm-none-eabi-size` to prove the flash/RAM budget.

Usage:
    python runtime_c/host/build_host.py            # DLL (+ C tests if present)
    python runtime_c/host/build_host.py --arm      # + ARM object size report
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HOST_DIR = Path(__file__).resolve().parent
RUNTIME_DIR = HOST_DIR.parent
REPO_DIR = RUNTIME_DIR.parent
INCLUDE_DIR = RUNTIME_DIR / "include"
PROTO_DIR = RUNTIME_DIR / "proto"
SRC_DIR = RUNTIME_DIR / "src"

DLL_PATH = HOST_DIR / "safevm.dll"
TEST_EXE = HOST_DIR / "safevm_tests.exe"
ARM_OBJ_DIR = HOST_DIR / "arm_objs"
ARM_SU_DIR = HOST_DIR / "arm_stack_usage"

GCC_CANDIDATES = [
    r"C:\mingw64\bin\gcc.exe",
    r"C:\Program Files\mingw64\bin\gcc.exe",
    r"C:\msys64\mingw64\bin\gcc.exe",
    "gcc",
]

ARM_TOOLCHAIN_BIN = Path(
    r"E:\tools\arm-gnu\xpack-arm-none-eabi-gcc-13.3.1-1.1\bin"
)
ARM_GCC = ARM_TOOLCHAIN_BIN / "arm-none-eabi-gcc.exe"
ARM_SIZE = ARM_TOOLCHAIN_BIN / "arm-none-eabi-size.exe"

CORE_SOURCES = [
    SRC_DIR / "safevm.c",
    SRC_DIR / "validator.c",
    SRC_DIR / "safety.c",
    SRC_DIR / "crypto_mini.c",
]
PROTO_SOURCES = [
    PROTO_DIR / "cobs.c",
    PROTO_DIR / "crc16.c",
]

CFLAGS = ["-std=c99", "-O2", "-Wall", "-Wextra"]


def find_gcc():
    for cand in GCC_CANDIDATES:
        if os.path.sep in cand or ":" in cand:
            if Path(cand).is_file():
                return str(cand)
        else:
            found = shutil.which(cand)
            if found:
                return found
    raise RuntimeError(
        "MinGW gcc not found; expected C:\\mingw64\\bin\\gcc.exe")


def _run(cmd, cwd=None):
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    out = proc.stdout.decode("utf-8", "replace")
    if proc.returncode != 0:
        raise RuntimeError(
            "command failed (%d): %s\n%s" % (proc.returncode, " ".join(cmd), out))
    return out


def build_dll(gcc=None, out_path=None):
    """Compile safevm.dll (fixed path by default) and return its size in bytes."""
    gcc = gcc or find_gcc()
    out = Path(out_path) if out_path else DLL_PATH
    cmd = [gcc] + CFLAGS + [
        "-shared",
        "-Wl,--export-all-symbols",
        "-o", str(out),
        "-I", str(INCLUDE_DIR),
        "-I", str(PROTO_DIR),
    ] + [str(p) for p in CORE_SOURCES + PROTO_SOURCES]
    # The DLL may be mapped by another host process (ctypes).  Retry briefly
    # before giving up: Windows refuses to overwrite a mapped image.
    last_err = None
    for attempt in range(6):
        try:
            _run(cmd)
            last_err = None
            break
        except RuntimeError as exc:
            last_err = exc
            time.sleep(0.5 * (attempt + 1))
    if last_err is not None:
        raise last_err
    return out.stat().st_size


def build_c_tests(gcc=None):
    """Compile host/test_main.c into safevm_tests.exe when it exists."""
    if not (HOST_DIR / "test_main.c").is_file():
        return None
    gcc = gcc or find_gcc()
    cmd = [gcc] + CFLAGS + [
        "-o", str(TEST_EXE),
        "-I", str(INCLUDE_DIR),
        "-I", str(PROTO_DIR),
        str(HOST_DIR / "test_main.c"),
    ] + [str(p) for p in CORE_SOURCES + PROTO_SOURCES]
    _run(cmd)
    return TEST_EXE


def run_c_tests():
    exe = build_c_tests()
    if exe is None:
        return None
    out = _run([str(exe)])
    return out


def build_arm_objects(arm_gcc=None, obj_dir=None):
    """Cross compile the C runtime for Cortex-M3 and report object sizes."""
    arm_gcc = Path(arm_gcc) if arm_gcc else ARM_GCC
    if not arm_gcc.is_file():
        raise RuntimeError("ARM toolchain not found at %s" % arm_gcc)
    size_tool = arm_gcc.parent / "arm-none-eabi-size.exe"
    if not size_tool.is_file():
        size_tool = ARM_SIZE
    if not Path(size_tool).is_file():
        raise RuntimeError("arm-none-eabi-size not found next to %s" % arm_gcc)

    obj_dir = Path(obj_dir) if obj_dir else ARM_OBJ_DIR
    obj_dir.mkdir(parents=True, exist_ok=True)

    arm_cflags = [
        "-mcpu=cortex-m3", "-mthumb", "-Os", "-std=c99",
        "-ffreestanding", "-fno-builtin", "-Wall", "-Wextra",
        "-I", str(INCLUDE_DIR),
        "-I", str(PROTO_DIR),
    ]
    objs = []
    for src in CORE_SOURCES:
        obj = obj_dir / (src.stem + ".o")
        _run([str(arm_gcc)] + arm_cflags + ["-c", str(src), "-o", str(obj)])
        objs.append(obj)

    # `arm-none-eabi-size` prints: text  data  bss  dec  hex  filename
    out = _run([str(size_tool)] + [str(o) for o in objs])
    sizes = {}
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 6:
            continue
        text, data, bss, dec, hexv, name = parts[0], parts[1], parts[2], parts[3], parts[4], parts[5]
        sizes[Path(name).name] = {
            "text": int(text),
            "data": int(data),
            "bss": int(bss),
            "dec": int(dec),
            "hex": hexv,
        }
    total = {
        "text": sum(v["text"] for v in sizes.values()),
        "data": sum(v["data"] for v in sizes.values()),
        "bss": sum(v["bss"] for v in sizes.values()),
    }
    return {"objects": sizes, "total": total, "raw_size_output": out}


def arm_stack_usage(arm_gcc=None):
    """Per-function static stack usage of the ARM build (-fstack-usage).

    Proves the load-time validator keeps a tiny stack frame (< 200 B) because
    its scratch data lives in .bss, and documents the worst case of the VM
    tick function.
    """
    arm_gcc = Path(arm_gcc) if arm_gcc else ARM_GCC
    if not arm_gcc.is_file():
        raise RuntimeError("ARM toolchain not found at %s" % arm_gcc)
    out_dir = ARM_SU_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    flags = [
        "-mcpu=cortex-m3", "-mthumb", "-Os", "-std=c99",
        "-ffreestanding", "-fno-builtin", "-fstack-usage",
        "-I", str(INCLUDE_DIR), "-I", str(PROTO_DIR),
    ]
    usage = {}
    for src in CORE_SOURCES:
        obj = out_dir / (src.stem + ".o")
        _run([str(arm_gcc)] + flags + ["-c", str(src), "-o", str(obj)])
        su = out_dir / (src.stem + ".su")
        funcs = {}
        if su.is_file():
            for line in su.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                loc = parts[0]
                func = loc.split(":")[-1] if ":" in loc else loc
                try:
                    funcs[func] = int(parts[1])
                except ValueError:
                    continue
        usage[src.name] = {
            "functions": funcs,
            "max_bytes": max(funcs.values()) if funcs else 0,
        }
    return usage


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--arm", action="store_true",
                    help="cross compile ARM Cortex-M3 objects and report sizes")
    ap.add_argument("--arm-json", default=None,
                    help="write ARM size report as JSON to this path")
    ap.add_argument("--no-c-tests", action="store_true",
                    help="skip the optional C self-test executable")
    ap.add_argument("--json", action="store_true", help="print a JSON summary")
    args = ap.parse_args(argv)

    summary = {}
    n = build_dll()
    summary["dll_bytes"] = n

    if not args.no_c_tests:
        out = run_c_tests()
        if out is not None:
            summary["c_tests_output"] = out.strip().splitlines()[-3:]

    if args.arm:
        arm = build_arm_objects()
        summary["arm"] = arm
        if args.arm_json:
            Path(args.arm_json).write_text(
                json.dumps(arm, indent=2, ensure_ascii=False), encoding="utf-8")

    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    else:
        print("built %s (%d bytes)" % (DLL_PATH, n))
        if ARM_OBJ_DIR.exists() and args.arm:
            print(json.dumps(summary.get("arm", {}).get("objects", {}), indent=2))
    return summary


if __name__ == "__main__":
    main()

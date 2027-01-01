#!/usr/bin/env python3
"""Build + run the host (MinGW) power-loss / rotation tests for script_store.

Usage:
    python trustlogic/stm32/tests_host/run_host_tests.py [--verbose]

The exact same script_store.c + flash_port.h that is cross-compiled into the
STM32 firmware is compiled here for the PC against a 64 KiB mock flash array,
so the crash-safety logic is exercised without touching hardware.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
STM32 = HERE.parent
APP = STM32 / "app"
RUNTIME_INC = STM32.parent / "runtime_c" / "include"
BUILD = STM32 / "build_host"

GCC_CANDIDATES = [
    r"C:\mingw64\bin\gcc.exe",
    "gcc",
]


def find_gcc() -> str:
    for cand in GCC_CANDIDATES:
        if os.path.sep in cand:
            if Path(cand).is_file():
                return cand
        else:
            try:
                subprocess.run([cand, "--version"], capture_output=True, check=True)
                return cand
            except (OSError, subprocess.CalledProcessError):
                continue
    raise SystemExit("error: no host gcc found (tried %s)" % ", ".join(GCC_CANDIDATES))


def main() -> int:
    verbose = "--verbose" in sys.argv
    gcc = find_gcc()
    BUILD.mkdir(parents=True, exist_ok=True)
    exe = BUILD / "test_script_store.exe"

    sources = [
        APP / "script_store.c",
        HERE / "mock_flash.c",
        HERE / "test_script_store.c",
    ]
    cmd = [
        gcc,
        "-std=gnu11",
        "-O1",
        "-g",
        "-Wall",
        "-Wextra",
        "-Wno-unused-parameter",
        f"-I{APP}",
        f"-I{RUNTIME_INC}",
        f"-I{HERE}",
        *[str(s) for s in sources],
        "-o",
        str(exe),
    ]
    if verbose:
        print("+ " + " ".join(cmd))
    print(f"[host] compiling script_store tests with {gcc}")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.stdout.strip():
        print(proc.stdout)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        return proc.returncode
    if proc.stderr.strip():
        # warnings are shown but do not fail the build
        print(proc.stderr)
        if "-Werror" in cmd:
            return 1

    print(f"[host] running {exe.name}")
    run = subprocess.run([str(exe)], capture_output=True, text=True)
    sys.stdout.write(run.stdout)
    if run.stderr.strip():
        sys.stderr.write(run.stderr)

    summary = ""
    for line in run.stdout.splitlines():
        if line.startswith("TESTS:"):
            summary = line
    if run.returncode == 0 and summary:
        print(f"[host] OK - {summary}")
    else:
        print("[host] FAILED")
    return run.returncode


if __name__ == "__main__":
    raise SystemExit(main())

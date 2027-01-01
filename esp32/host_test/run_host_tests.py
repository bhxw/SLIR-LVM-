#!/usr/bin/env python3
"""Host cross-check: ESP32 bridge frame codec (C) vs frozen Python reference.

Compiles the REAL `bridge_proto.c` (plus the shared `runtime_c/proto/cobs.c` and
`crc16.c`) for the PC with MinGW gcc and a tiny shim for the two FreeRTOS/UART
symbols it needs.  For each test case the C program prints the COBS+delimiter
wire bytes it produced; this script regenerates the same frame with
`trustlogic/wire/frame.py` and requires a byte-for-byte match.

Nothing here touches hardware, a COM port or esptool.
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Importing the project reference (wire.frame -> compiler.constants) must not
# litter __pycache__ into directories owned by other agents.
sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
ESP32 = HERE.parent
TRUSTLOGIC = ESP32.parent
FW_MAIN = ESP32 / "bridge_fw" / "main"
PROTO = TRUSTLOGIC / "runtime_c" / "proto"
RUNTIME_INC = TRUSTLOGIC / "runtime_c" / "include"

GCC_CANDIDATES = [
    r"C:\mingw64\bin\gcc.exe",
    "gcc",
]

C_SOURCES = [
    HERE / "test_frame_codec.c",
    FW_MAIN / "bridge_proto.c",
    PROTO / "cobs.c",
    PROTO / "crc16.c",
]


def find_gcc() -> str:
    for cand in GCC_CANDIDATES:
        path = cand if Path(cand).exists() else shutil.which(cand)
        if path:
            return path
    raise SystemExit("no host gcc found (tried C:\\mingw64\\bin\\gcc.exe and PATH)")


def build(exe: Path) -> None:
    cmd = [
        find_gcc(), "-O1", "-Wall", "-Wextra", "-Werror", "-std=c99",
        f"-I{HERE / 'shim'}", f"-I{FW_MAIN}", f"-I{PROTO}", f"-I{RUNTIME_INC}",
        *[str(s) for s in C_SOURCES],
        "-o", str(exe),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise SystemExit("host compile failed:\n" + proc.stdout + proc.stderr)


def import_reference():
    """Import the frozen Python frame codec from trustlogic/."""
    sys.path.insert(0, str(TRUSTLOGIC))
    from wire.frame import encode_frame  # noqa: PLC0415

    return encode_frame


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)
    log = (lambda *a: None) if args.quiet else print

    encode_frame = import_reference()
    with tempfile.TemporaryDirectory(prefix="tl_hosttest_") as tmp:
        exe = Path(tmp) / "test_frame_codec.exe"
        build(exe)
        proc = subprocess.run([str(exe)], capture_output=True, text=True)
        out = proc.stdout
        if proc.returncode not in (0, 1):
            print("host test crashed:", proc.returncode, proc.stderr)
            return 2

    cases: dict[int, dict] = {}
    for m in re.finditer(r"^CASE (\d+) (\d+) (\d+) (\d+) (\d+) ([0-9a-f]*)$", out, re.M):
        idx = int(m.group(1))
        cases[idx] = {
            "src": int(m.group(2)),
            "dst": int(m.group(3)),
            "type": int(m.group(4)),
            "seq": int(m.group(5)),
            "payload": bytes.fromhex(m.group(6)),
        }
    wires: dict[int, bytes] = {}
    for m in re.finditer(r"^WIRE (\d+) ([0-9a-f]+)$", out, re.M):
        wires[int(m.group(1))] = bytes.fromhex(m.group(2))

    # Extra assertions printed by the C program.
    flags = {}
    for name in ("ACK_LAYOUT", "BAD_CRC_REJECTED"):
        m = re.search(rf"^{name} (ok|FAIL)$", out, re.M)
        flags[name] = bool(m and m.group(1) == "ok")
    roundtrips = {}
    for m in re.finditer(r"^ROUNDTRIP (\d+) (ok|FAIL)$", out, re.M):
        roundtrips[int(m.group(1))] = m.group(2) == "ok"

    problems: list[str] = []
    compared = 0
    for idx, case in sorted(cases.items()):
        if idx not in wires:
            problems.append(f"case {idx}: C produced no wire bytes")
            continue
        try:
            expect = encode_frame(case["src"], case["dst"], case["type"], case["seq"],
                                  case["payload"])
        except Exception as exc:  # pragma: no cover - reference must work
            problems.append(f"case {idx}: python reference failed: {exc}")
            continue
        if wires[idx] != expect:
            problems.append(
                f"case {idx}: wire mismatch (c={wires[idx].hex()[:64]}... "
                f"py={expect.hex()[:64]}...)")
        else:
            compared += 1
        if not roundtrips.get(idx, False):
            problems.append(f"case {idx}: C round-trip failed")

    for name, ok in flags.items():
        if not ok:
            problems.append(f"{name} failed in C test")

    log(f"[host] C sources: bridge_proto.c + runtime_c/proto/{{cobs,crc16}}.c")
    log(f"[host] cases={len(cases)} wire_compared={compared} "
        f"roundtrip={sum(roundtrips.values())}/{len(roundtrips)} "
        f"ack_layout={flags.get('ACK_LAYOUT')} bad_crc_rejected={flags.get('BAD_CRC_REJECTED')}")

    if problems:
        for p in problems:
            print("FAIL:", p)
        return 1
    print(f"PASS: {compared}/{len(cases)} frames byte-identical to the Python reference "
          f"(+ACK layout +CRC rejection)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Flash ESP32-S3 bridge firmware over the single PC Type-C COM port.

Runs idf.py flash inside a .bat wrapper (same pattern as verified AirSentry build_step.bat).
Only root lead should run this while no BridgeClient holds the COM port open.
"""
from __future__ import annotations

import argparse
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def find_ch343_port() -> str:
    import serial.tools.list_ports as lp
    ports = list(lp.comports())
    for p in ports:
        d = (p.description or "").upper()
        if "CH343" in d:
            return p.device
    for p in ports:
        d = (p.description or "").upper()
        if "CH340" in d or "USB-SERIAL" in d or "USB SERIAL" in d:
            return p.device
    if ports:
        return ports[0].device
    raise RuntimeError("No COM port found for ESP32-S3")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default=None, help="ESP32 COM port (default auto-detect CH343)")
    ap.add_argument("--project-dir", default=str(ROOT / "esp32" / "bridge_fw"))
    ap.add_argument("--baud", default="460800", help="esptool flash baud")
    args = ap.parse_args()

    port = args.port or find_ch343_port()
    proj = Path(args.project_dir).resolve()
    logs_dir = ROOT / "artifacts" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    log_path = logs_dir / f"esp32_flash_{ts}.log"
    bat_path = ROOT / "artifacts" / f"run_flash_{ts}.bat"

    bat_content = "\r\n".join([
        "@echo off",
        'call "C:\\Espressif\\v6.0.3\\esp-idf\\export.bat" >nul 2>&1',
        "if errorlevel 1 exit /b 1",
        "set CCACHE_DISABLE=1",
        "set IDF_CCACHE_ENABLE=0",
        f'cd /d "{proj}"',
        f"idf.py -p {port} -b {args.baud} flash",
    ]) + "\r\n"
    bat_path.write_text(bat_content, encoding="ascii")

    t0 = time.time()
    with log_path.open("w", encoding="utf-8", errors="replace") as lf:
        proc = subprocess.Popen(["cmd", "/c", str(bat_path)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        assert proc.stdout is not None
        for line in proc.stdout:
            lf.write(line)
            lf.flush()
        rc = proc.wait()
    dt = time.time() - t0
    try:
        bat_path.unlink()
    except OSError:
        pass
    text = log_path.read_text(encoding="utf-8", errors="replace")
    ok = (rc == 0) and ("Hash of data verified" in text or "Hard resetting via RTS pin" in text or "Done" in text)
    print(f"ESP32 flash port={port} rc={rc} ok={ok} elapsed={dt:.1f}s log={log_path}")
    print("Last lines:")
    for line in text.strip().splitlines()[-15:]:
        print("  ", line)
    return 0 if rc == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

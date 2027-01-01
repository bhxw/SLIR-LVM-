#!/usr/bin/env python3
"""Phase 0 hardware bring-up verification via the single PC->ESP32 Type-C bridge.

Requires:
  1) ESP32 bridge firmware already flashed and connected on USB Type-C.
  2) STM32-A/B USART and BOOT0/NRST control wires to ESP32 connected, common GND.
  3) BOOT0 jumper caps removed (middle pin wired to ESP32 BOOT0 GPIO).

Runs unattended AN3155 flashes of STM32-A and STM32-B, verifies APP_HELLO/PING,
checks MPU6050 telemetry on node A, and writes artifacts/metrics/phase0_bringup.json.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from compiler import constants as C  # noqa: E402
from tools.esp_bridge import BridgeClient, BridgeError  # noqa: E402


def save_metrics(obj: dict, skip_flash: bool = False) -> None:
    # Never overwrite the full flash-bringup evidence (20/20) with a --skip-flash smoke run!
    name = "hw_smoke_latest.json" if skip_flash else "phase0_bringup.json"
    p = ROOT / "artifacts" / "metrics" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def parse_pong(payload: bytes) -> dict:
    import struct
    if len(payload) < 16:
        return {"raw_hex": payload.hex()}
    node_id, proto, abi, uptime_ms, build_id, rcc_csr = struct.unpack("<BBHIII", payload[:16])
    return {"node_pkg_id": node_id, "proto": proto, "abi": abi,
            "uptime_ms": uptime_ms, "build_id": build_id, "reset_cause": rcc_csr}


def collect_telemetry_samples(bc: BridgeClient, node, duration_s: float = 3.0) -> list[dict]:
    _pkg_id, waddr = (C.NODE_A_PKG, C.ADDR_STM32_A) if node in (1, "A", "a") else (C.NODE_B_PKG, C.ADDR_STM32_B)
    samples = []
    t_end = time.time() + duration_s
    # Request info or ping to stimulate traffic; telemetry is periodic on firmware
    while time.time() < t_end:
        time.sleep(0.05)
        # Drain any queued frames manually via telemetry_cache timestamp updates
        if waddr in bc.telemetry_cache:
            ts, d = bc.telemetry_cache[waddr]
            if not samples or samples[-1]["uptime_ms"] != d.get("uptime_ms"):
                samples.append(dict(d))
    return samples


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default=None)
    ap.add_argument("--confirmed-pins", action="store_true",
                    help="Required safety confirmation: ESP32 GPIO pins & BOOT0 wiring verified")
    ap.add_argument("--flash-reps", type=int, default=1, help="Repeat flash cycles per node for reliability test")
    ap.add_argument("--skip-flash", action="store_true", help="Only ping/query already flashed STM32s")
    args = ap.parse_args()

    if not args.confirmed_pins and not args.skip_flash:
        print("Refusing hardware flash without --confirmed-pins (verify pin map & BOOT0 wiring first; pass --skip-flash for read-only ping/telemetry check).")
        return 2

    out = {
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "passed": False,
        "steps": {},
    }
    bc = BridgeClient(port=args.port, auto_fast_baud=True)
    try:
        info = bc.connect()
        out["steps"]["bridge_connect"] = info
        print("Bridge connected:", info)

        nodeA_bin = ROOT / "stm32" / "out" / "app_nodeA.bin"
        nodeB_bin = ROOT / "stm32" / "out" / "app_nodeB.bin"
        for p in (nodeA_bin, nodeB_bin):
            if not p.exists() and not args.skip_flash:
                raise FileNotFoundError(f"Missing firmware binary {p}")

        out["steps"]["flash_runs"] = []
        if not args.skip_flash:
            for rep in range(args.flash_reps):
                for node_num, path in ((1, nodeA_bin), (2, nodeB_bin)):
                    name = f"rep{rep+1}_node{node_num}"
                    print(f"Flashing {name} from {path.name} ({path.stat().st_size} B) ...")
                    t0 = time.time()
                    try:
                        res = bc.flash_stm32(node_num, path, opts=0x02, timeout_s=180.0)
                    except Exception as exc:
                        res = {"exception": str(exc), "status": -1}
                    res["label"] = name
                    res["wall_s"] = round(time.time() - t0, 2)
                    out["steps"]["flash_runs"].append(res)
                    print(f"  -> status={res.get('status')} sync={res.get('sync_ms')}ms erase={res.get('erase_ms')}ms "
                          f"write={res.get('write_ms')}ms boot={res.get('boot_check_ms')}ms "
                          f"rollback={res.get('rollback_done')} wall={res['wall_s']}s")
                    save_metrics(out, skip_flash=args.skip_flash)

        # Ping both nodes
        for node_num in (1, 2):
            pkg_id, waddr = (C.NODE_A_PKG, C.ADDR_STM32_A) if node_num == 1 else (C.NODE_B_PKG, C.ADDR_STM32_B)
            pong_list = []
            for _ in range(3):
                fr = bc.request(waddr, C.MSG_PING, b"", expected_types={C.MSG_PONG},
                                timeout_s=2.0, match_src=waddr, strict_seq=False)
                if fr is not None:
                    pong_list.append(parse_pong(fr.payload))
                time.sleep(0.1)
            ok_p, info_pl = bc.send_to_node(node_num, C.MSG_PKG_INFO_REQ, b"", timeout_s=3.0)
            out["steps"][f"node{node_num}_pong"] = pong_list
            out["steps"][f"node{node_num}_pkg_info_ok"] = bool(ok_p)
            out["steps"][f"node{node_num}_pkg_info_hex"] = info_pl.hex()
            print(f"Node {node_num} PONG count={len(pong_list)} sample={pong_list[0] if pong_list else None} pkg_info_ok={ok_p}")

        # MPU6050 telemetry check on A
        samples = collect_telemetry_samples(bc, 1, duration_s=3.0)
        pitches = [s.get("mpu_pitch_cdeg") for s in samples if s.get("mpu_pitch_cdeg") is not None]
        fresh_bit = getattr(C, "TELEM_FLAG_PEER_FRESH", 32)
        mpu_fresh_cnt = sum(1 for s in samples if (s.get("flags", 0) & fresh_bit) != 0)
        out["steps"]["telemetry_A_count"] = len(samples)
        out["steps"]["telemetry_A_mpu_fresh_count"] = mpu_fresh_cnt
        out["steps"]["mpu_pitch_min_max"] = [min(pitches), max(pitches)] if pitches else None
        out["steps"]["telemetry_A_sample"] = samples[-1] if samples else None
        print(f"Telemetry A samples={len(samples)} mpu_fresh={mpu_fresh_cnt} pitch range={out['steps']['mpu_pitch_min_max']}")

        runs = out["steps"]["flash_runs"]
        ok_runs = [r for r in runs if r.get("status") == 0]
        walls = [r["wall_s"] for r in ok_runs if "wall_s" in r]
        out["flash_stats"] = {
            "attempts": len(runs),
            "successes": len(ok_runs),
            "success_rate": (len(ok_runs) / len(runs)) if runs else None,
            "wall_s_mean": round(sum(walls) / len(walls), 2) if walls else None,
            "wall_s_min": min(walls) if walls else None,
            "wall_s_max": max(walls) if walls else None,
        }
        print("Flash stats:", out["flash_stats"])

        # Strict criteria: both nodes reply with their own node_pkg_id, package info works,
        # MPU6050 telemetry is fresh on A, and all flash cycles succeeded.
        pong_a_ok = any(p.get("node_pkg_id") == C.NODE_A_PKG for p in out["steps"].get("node1_pong", []))
        pong_b_ok = any(p.get("node_pkg_id") == C.NODE_B_PKG for p in out["steps"].get("node2_pong", []))
        pkg_info_ok = bool(out["steps"].get("node1_pkg_info_ok")) and bool(out["steps"].get("node2_pkg_info_ok"))
        mpu_ok = mpu_fresh_cnt >= 1 and len(samples) >= 3
        flash_ok = True
        if not args.skip_flash:
            flash_ok = bool(runs) and all(r.get("status") == 0 for r in runs)
        out["passed"] = pong_a_ok and pong_b_ok and pkg_info_ok and mpu_ok and flash_ok
        save_metrics(out, skip_flash=args.skip_flash)
        print("PHASE0 BRINGUP PASSED =", out["passed"])
        return 0 if out["passed"] else 1
    except Exception as exc:
        out["error"] = str(exc)
        save_metrics(out, skip_flash=args.skip_flash)
        print("Bring-up failed with exception:", exc)
        return 1
    finally:
        bc.close()


if __name__ == "__main__":
    raise SystemExit(main())

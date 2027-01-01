#!/usr/bin/env python3
"""Run all 4 Web API security demo buttons on real STM32-A and write attack_demo_real_hw.json."""
import json
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from compiler import api as capi
from compiler import constants as C
from tools.esp_bridge import BridgeClient
from cloud.deploy import DeploymentManager, SerialBridgeTransport, BoardAwareSeqAllocator, run_attack_demo
from cloud.registry import VersionRegistry

bc = BridgeClient(port="COM7")
bc.connect()
bc.request(C.ADDR_ESP32, C.BR_SET_APP_BAUD, struct.pack("<I", 115200), expected_types={C.MSG_ACK}, timeout_s=2.0)
reg = VersionRegistry(db_path=str(ROOT / "artifacts" / "tmp" / f"atk_real_reg_{int(time.time())}.db"))
transport = SerialBridgeTransport(bc)
mgr = DeploymentManager(registry=reg, transport=transport, poll_interval_s=0.06)
alloc = BoardAwareSeqAllocator(reg, transport, 1)
alloc.query_board_max_seq()

# Deploy 8 distinct increasing-seq scripts via manager so Flash 4 slots hold the newest 4
# and the oldest version in registry (used by replay demo) is evicted from the 4 slots.
for k in range(8):
    seq = alloc.next()
    slir = f"task atk_ev_{k}\nperiod 50 ms\nwrite servo1({50 + k}.0)\nwrite alarm(0)\n"
    c = capi.compile_slir(slir, target_node=1, period_ms=50, monotonic_seq=seq)
    vid = reg.add_version(node=1, monotonic_seq=seq, level="L3", body=c.body, package=c.pkg,
                          slir_text=slir, caps_read=c.header["caps_read"], caps_write=c.header["caps_write"],
                          period_ms=50, status="draft")
    if k == 0:
        d0 = mgr.deploy_package(1, c.pkg, {"version_id": vid}, mode="auto_trial", trial_window_s=0.8)
        print("baseline deploy ok:", d0.get("ok"), "stage:", d0.get("stage"))
    else:
        up = bc.upload_script_package(c.pkg, 1)
        assert up.get("ok"), f"store {seq} failed: {up}"

# Ensure board is currently running its confirmed baseline (activate confirmed slot)
pi = bc.query_pkg_info(1)
conf_seqs = [s["seq"] for s in pi["slots"] if s.get("committed") and (s.get("flags", 0) & 2)]
# Use current confirmed_seq from telemetry
tel = bc.query_telemetry(1, timeout_s=1.5)
if tel and tel.get("confirmed_seq"):
    bc.send_to_node(1, C.MSG_PKG_ACTIVATE, struct.pack("<I", int(tel["confirmed_seq"])), timeout_s=2.0)
    time.sleep(0.3)

results = {}
for kind in ("tamper", "replay", "malicious_loop", "stale_sensor"):
    r = run_attack_demo(kind, registry=reg, transport=transport, node=1, hmac_key=mgr.hmac_key)
    results[kind] = r
    print(f"[{kind}] blocked={r.get('blocked')} stage={r.get('stage')} simulated={r.get('simulated')} reason={r.get('reason_zh')}")

bc.send_to_node(1, C.MSG_TEST_MODE, bytes([0]), timeout_s=2.0)
# Reactivate confirmed baseline cleanly after test_mode
tel_end = bc.query_telemetry(1, timeout_s=1.5)
if tel_end and tel_end.get("confirmed_seq"):
    bc.send_to_node(1, C.MSG_PKG_ACTIVATE, struct.pack("<I", int(tel_end["confirmed_seq"])), timeout_s=2.0)
bc.close()

out = {
    "date": time.strftime("%Y-%m-%d %H:%M:%S"),
    "simulated_hardware": False,
    "transport": "real STM32-A via single Type-C bridge (run_attack_demo real-hardware branches)",
    "results": results,
    "pass": all(bool(v.get("blocked")) and v.get("simulated") is False for v in results.values()),
}
(ROOT / "artifacts" / "metrics" / "attack_demo_real_hw.json").write_text(
    json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
print("REAL ATTACK_DEMO PASS =", out["pass"])
sys.exit(0 if out["pass"] else 1)

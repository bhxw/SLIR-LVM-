#!/usr/bin/env python3
"""PC tests for run_attack_demo (simulated + real-hardware branch with behavior-faithful board model)."""
from __future__ import annotations
import json
import queue
import struct
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cloud.deploy import run_attack_demo, DeploymentManager
from cloud.registry import VersionRegistry, STATUS_CONFIRMED
from cloud.transport_sim import SimulatedTransport
from compiler import constants as C
from compiler import api as capi
from runtime_c.host import safevm_ctypes as sc
from wire.package import verify_package, unpack_pkg_header


def add_confirmed(reg: VersionRegistry, node: int, seq: int, slir: str, status: str = STATUS_CONFIRMED) -> int:
    c = capi.compile_slir(slir, target_node=node, period_ms=50, monotonic_seq=seq)
    return reg.add_version(node=node, monotonic_seq=seq, level="L3", body=c.body, package=c.pkg,
                           caps_read=c.header["caps_read"], caps_write=c.header["caps_write"],
                           period_ms=50, status=status)


def test_simulated() -> tuple[dict, bool]:
    tr = SimulatedTransport(time_scale=100.0)
    reg = VersionRegistry(db_path=str(ROOT / "artifacts" / "tmp" / f"atk_sim_{int(time.time()*1000)}.db"))
    mgr = DeploymentManager(registry=reg, transport=tr, poll_interval_s=0.01)
    for seq, sv in ((100, "50.0"), (101, "60.0")):
        vid = add_confirmed(reg, 1, seq, f"task t{seq}\nperiod 50 ms\nwrite servo1({sv})\n", status="draft")
        pkg = reg.get_version(vid)["package"]
        mgr.deploy_package(1, pkg, {"version_id": vid}, mode="auto_trial", trial_window_s=0.5)

    out = {}
    for kind in ("tamper", "replay", "malicious_loop", "stale_sensor"):
        r = run_attack_demo(kind, registry=reg, transport=tr, node=1)
        out[kind] = {"blocked": r["blocked"], "stage": r["stage"], "reason_zh": r["reason_zh"]}
        print(f"[sim {kind}] blocked={r['blocked']} stage={r['stage']} reason={r['reason_zh'][:60]}")
    ok = all(v["blocked"] for v in out.values())
    return out, ok


class BehaviorBoardModel:
    """Minimal faithful STM32 model using the real C DLL for runtime VM fault verdicts. No serial."""

    def __init__(self):
        self.confirmed = 100
        self.active = 100
        self.max_seq = 100
        self._seq_counter = 5000
        self.rx_queue: queue.Queue = queue.Queue()
        self._req_lock = threading.RLock()
        self.vm_fault_cnt = 0
        self.pkgs: dict[int, bytes] = {}
        self.uptime_ms = 10000

    def _next_seq(self):
        self._seq_counter += 1
        return self._seq_counter

    def _maybe_emit_stored(self):
        if hasattr(self, "_buf"):
            pkg = bytes(self._buf)
            del self._buf
            ok, _ = verify_package(pkg)
            hdr = unpack_pkg_header(pkg[:64])
            val = sc.validate_pkg_fields(pkg) if ok else 999
            seq = hdr["monotonic_seq"]
            if not ok or val != 0 or seq <= self.max_seq:
                pl = struct.pack("<BBIH", 1, 255, seq, 216 if seq <= self.max_seq else 206)
            else:
                self.max_seq = seq
                self.pkgs[seq] = pkg
                pl = struct.pack("<BBIH", 0, 1, seq, 0)
            self.rx_queue.put(type("F", (), {"src": 2, "dst": 1, "msg_type": C.MSG_PKG_STORED,
                                             "seq": self._last_chunk_seq, "payload": pl})())

    def _send_raw_locked(self, dst, mt, pl, seq):
        if mt == C.MSG_PKG_CHUNK:
            total, off = struct.unpack("<HH", pl[:4])
            if off == 0:
                self._buf = bytearray(total)
            self._buf[off: off + len(pl) - 4] = pl[4:]
            self._last_chunk_seq = seq
            if off + len(pl) - 4 >= total:
                self._maybe_emit_stored()

    def request(self, dst, mt, pl, expected_types=None, timeout_s=2.0, match_src=None, strict_seq=False):
        return None

    def send_to_node(self, node, mt, pl, timeout_s=3.0):
        if mt == C.MSG_PKG_ACTIVATE:
            seq = struct.unpack("<I", pl[:4])[0]
            self.active = seq
            return True, struct.pack("<BHB", C.MSG_PKG_ACTIVATE, seq & 0xFFFF, C.ST_OK)
        if mt == C.MSG_PKG_CONFIRM:
            seq = struct.unpack("<I", pl[:4])[0]
            self.confirmed = seq
            self.active = seq
            return True, struct.pack("<BHB", C.MSG_PKG_ACTIVATE, seq & 0xFFFF, C.ST_OK)
        return True, b""

    def upload_script_package(self, pkg, node):
        ok, _ = verify_package(pkg)
        val = sc.validate_pkg_fields(pkg)
        hdr = unpack_pkg_header(pkg[:64])
        seq = hdr["monotonic_seq"]
        if not ok or val != 0:
            return {"ok": False, "reason_zh": f"板端拒收 ok={ok} val={val}"}
        if seq <= self.max_seq:
            return {"ok": False, "reason_zh": f"序号过期 seq={seq} <= max_seq={self.max_seq} (err=216)"}
        self.max_seq = seq
        self.pkgs[seq] = pkg
        return {"ok": True, "slot": 1, "seq": seq, "upload_ms": 12}

    def query_pkg_info(self, node, timeout_s=2.0):
        return {"max_seq": self.max_seq, "active_seq": self.active, "confirmed_seq": self.confirmed,
                "slots": [{"slot": i, "committed": 1, "flags": 1, "seq": s} for i, s in enumerate(sorted(self.pkgs)[-4:])]}

    def query_telemetry(self, node, timeout_s=1.5, min_uptime_ms=None):
        self.uptime_ms += 50
        if self.active in self.pkgs:
            pkg = self.pkgs[self.active]
            hdr = unpack_pkg_header(pkg[:64])
            body_len = hdr["body_len"]
            body = pkg[64: 64 + body_len]
            tr = sc.run_trace(body, [{"seq": i, "tick_ms": self.uptime_ms + i * 20, "pitch_cdeg": 0, "roll_cdeg": 0, "flags": C.IN_FLAG_MPU_OK}
                                     for i in range(3)],
                              max_steps=hdr["max_steps_per_tick"], period_ms=20, validate=False,
                              caps_read=hdr["caps_read"], caps_write=hdr["caps_write"])
            if tr.get("vm_fault", 0) or tr.get("first_fault_idx") is not None:
                self.vm_fault_cnt += 1
                self.active = self.confirmed  # board autonomous trial rollback
        return {"uptime_ms": self.uptime_ms, "active_seq": self.active, "confirmed_seq": self.confirmed,
                "max_seq": self.max_seq, "vm_fault_cnt": self.vm_fault_cnt, "rollback_cnt": self.vm_fault_cnt}


def test_real_branch_logic() -> tuple[dict, bool]:
    fb = BehaviorBoardModel()
    reg = VersionRegistry(db_path=str(ROOT / "artifacts" / "tmp" / f"atk_real_{int(time.time()*1000)}.db"))
    add_confirmed(reg, 1, 100, "task good\nperiod 50 ms\nwrite servo1(50.0)\n")
    add_confirmed(reg, 1, 99, "task old\nperiod 50 ms\nwrite servo1(60.0)\n")

    class T:
        is_simulated = False
        def __init__(self):
            self.bridge = fb

        def query_telemetry(self, node, timeout_s=2.0):
            return fb.query_telemetry(node)

        def upload_package_native(self, node, pkg):
            return fb.upload_script_package(pkg, node)

        def send_to_node(self, node, mt, pl, timeout_s=3.0):
            return fb.send_to_node(node, mt, pl, timeout_s)

    tr = T()
    # pkgs tracked by model(reg.list_versions(node=1, limit=1)[0]["id"])["package"]
    # Fresh DB and deploy two versions through manager so board max_seq advances to 101
    reg = VersionRegistry(db_path=str(ROOT / "artifacts" / "tmp" / f"atk_real2_{int(time.time()*1000)}.db"))
    mgr = DeploymentManager(registry=reg, transport=tr, poll_interval_s=0.01)
    for seq, sv in ((200, "50.0"), (201, "60.0")):
        c = capi.compile_slir(f"task t{seq}\nperiod 50 ms\nwrite servo1({sv})\n", target_node=1, period_ms=50, monotonic_seq=seq)
        vid = reg.add_version(node=1, monotonic_seq=seq, level="L3", body=c.body, package=c.pkg,
                              caps_read=c.header["caps_read"], caps_write=c.header["caps_write"], period_ms=50, status="draft")
        d = mgr.deploy_package(1, c.pkg, {"version_id": vid}, mode="auto_trial", trial_window_s=0.5)
        assert d.get("ok"), f"model deploy seq={seq} failed: {d}"
    # Put base_pkg also in reg slot so tamper gets a valid recent package (list_versions[0] is seq=100 newest)
    out = {}
    for kind in ("tamper", "replay", "malicious_loop"):
        r = run_attack_demo(kind, registry=reg, transport=tr, node=1)
        out[kind] = {"blocked": r.get("blocked"), "simulated": r.get("simulated"),
                     "stage": r.get("stage"), "reason_zh": r.get("reason_zh")}
        print(f"[model-real {kind}] {json.dumps(out[kind], ensure_ascii=False)}")
    ok = (out["tamper"]["blocked"] and out["replay"]["blocked"] and out["malicious_loop"]["blocked"]
          and out["malicious_loop"]["simulated"] is False)
    return out, ok


if __name__ == "__main__":
    _, ok_sim = test_simulated()
    _, ok_real = test_real_branch_logic()
    print("sim ok=", ok_sim, "real-branch model ok=", ok_real)
    raise SystemExit(0 if (ok_sim and ok_real) else 1)

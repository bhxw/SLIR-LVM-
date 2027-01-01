#!/usr/bin/env python3
"""Real-hardware RQ2/RQ4 security, capability, replay, trial-rollback & NRST persistence tests.

Runs ONLY on physical STM32-A/B through the single ESP32 bridge. Every pass/fail verdict
is computed from on-board status codes, telemetry counters, slot metadata, and fault
events emitted by the board -- never hardcoded.
"""
from __future__ import annotations
import json
import random
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from compiler import constants as C
from compiler import api as capi
from runtime_c.host import safevm_ctypes as sc
from wire.package import build_and_sign_package, unpack_pkg_header
from cloud.deploy import DeploymentManager, SerialBridgeTransport, BoardAwareSeqAllocator
from cloud.registry import VersionRegistry
from tools.esp_bridge import BridgeClient, BridgeError

OUT_PATH = ROOT / "artifacts" / "metrics" / "rq2_rq4_hw_security.json"
NODE = 1
WADDR = C.ADDR_STM32_A


def fresh_tel(bc: BridgeClient, node: int = 1, min_uptime_ms: int | None = None) -> dict:
    waddr = C.ADDR_STM32_A if int(node) == 1 else C.ADDR_STM32_B
    ent = bc.telemetry_cache.get(waddr)
    if min_uptime_ms is None and ent is not None:
        min_uptime_ms = int(ent[1].get("uptime_ms", 0)) + 1
    t = bc.query_telemetry(node, timeout_s=1.5, min_uptime_ms=min_uptime_ms)
    assert t is not None, f"No telemetry from node {node}"
    return t


def make_input_image(pitch_cdeg: int = 0, roll_cdeg: int = 0, flags: int = C.IN_FLAG_MPU_OK,
                     btn0: int = 0, btn1: int = 0, seq: int = 1) -> bytes:
    # InputImage 32B layout from spec/abi_spec.py
    vals = {
        "tick_ms": int(time.time() * 1000) & 0xFFFFFFFF,
        "seq": seq,
        "pitch_cdeg": pitch_cdeg,
        "roll_cdeg": roll_cdeg,
        "acc_mg": 980,
        "gyro_z_dps10": 0,
        "ext_lux": 0,
        "flags": flags | (C.IN_FLAG_BTN0 if btn0 else 0) | (C.IN_FLAG_BTN1 if btn1 else 0),
    }
    return C.INPUT_IMAGE_STRUCT.pack(*(vals[name] for name, *_ in C.INPUT_IMAGE_FIELDS))


def upload_raw_once(bc: BridgeClient, pkg: bytes, node: int = 1, chunk_size: int = 256,
                    pace_ms: float = 18.0, timeout_s: float = 2.0) -> dict:
    _pkg_id, waddr = (C.NODE_A_PKG, C.ADDR_STM32_A) if int(node) == 1 else (C.NODE_B_PKG, C.ADDR_STM32_B)
    want_seq = int(unpack_pkg_header(pkg[:C.PKG_HDR_SIZE])["monotonic_seq"])
    n = (len(pkg) + chunk_size - 1) // chunk_size
    deferred = []
    try:
        last_seq = 0
        with bc._req_lock:
            # Drain stale MSG_PKG_STORED from prior uploads first
            stale_keep = []
            while True:
                try:
                    f0 = bc.rx_queue.get_nowait()
                except Exception:
                    break
                if not (f0.src == waddr and f0.msg_type == C.MSG_PKG_STORED):
                    stale_keep.append(f0)
            for f0 in stale_keep:
                bc.rx_queue.put(f0)

            for i in range(n):
                off = i * chunk_size
                ch = pkg[off: off + chunk_size]
                pl = struct.pack("<HH", len(pkg), off) + ch
                seq = bc._next_seq()
                last_seq = seq
                bc._send_raw_locked(waddr, C.MSG_PKG_CHUNK, pl, seq)
                time.sleep(pace_ms / 1000.0)
            deadline = time.time() + timeout_s
            while time.time() < deadline:
                try:
                    f = bc.rx_queue.get(timeout=max(0.02, min(0.1, deadline - time.time())))
                except Exception:
                    continue  # queue.Empty: keep waiting until full deadline
                if f.src != waddr:
                    deferred.append(f)
                    continue
                if f.msg_type == C.MSG_PKG_STORED and len(f.payload) >= 8:
                    st_b, slot_b, seq_u32, err_u16 = struct.unpack("<BBIH", f.payload[:8])
                    # Strict match: OK must carry this package's seq; reject must be our final chunk's frame seq
                    if (st_b == 0 and seq_u32 != want_seq) or (st_b != 0 and f.seq != last_seq and seq_u32 != want_seq):
                        deferred.append(f)
                        continue
                    return {"ok": st_b == 0, "status_byte": st_b, "slot": slot_b,
                            "seq": seq_u32, "err_code": err_u16, "error_hex": f.payload.hex()}
                elif f.msg_type == C.MSG_ACK and len(f.payload) >= 4 and f.payload[3] != C.ST_OK:
                    deferred.append(f)
                    return {"ok": False, "status_byte": f.payload[3], "slot": None,
                            "seq": 0, "err_code": f.payload[3], "error_hex": f.payload.hex(), "via_ack": True}
            return {"ok": False, "status_byte": -1, "slot": None, "seq": 0, "err_code": -1, "error_hex": "timeout"}
    finally:
        for f in deferred:
            bc.rx_queue.put(f)


def compile_pkg(slir: str, seq: int, node: int = 1, period_ms: int = 50) -> bytes:
    return capi.compile_slir(slir, target_node=node, period_ms=period_ms, monotonic_seq=seq).pkg


def main() -> int:
    results: dict = {
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "transport": "real-hardware-single-type-c-bridge",
        "simulated": False,
        "tests": {},
    }
    rng = random.Random(20270101)

    bc = BridgeClient(port="COM7")
    bc.connect()
    bc.request(C.ADDR_ESP32, C.BR_SET_APP_BAUD, struct.pack("<I", 115200),
               expected_types={C.MSG_ACK}, timeout_s=2.0)
    transport = SerialBridgeTransport(bc)
    mgr = DeploymentManager(registry=None, transport=transport, poll_interval_s=0.08)

    try:
        board_max = (bc.query_pkg_info(1) or {}).get("max_seq", 0)
        base_seq = max(100000, board_max + 500)

        # Baseline confirmed rule: pitch > 20.0 -> servo1 50 deg, else servo1 95 deg, alarm 0
        GOOD_SLIR = (
            "task baseline_good\n"
            "period 20 ms\n"
            "if pitch() > 20.0 then\n"
            "  write servo1(50.0)\n"
            "else\n"
            "  write servo1(95.0)\n"
            "end\n"
            "write alarm(0)\n"
            "write led_on(0)\n"
        )
        seq_good = base_seq
        pkg_good = compile_pkg(GOOD_SLIR, seq_good, 1, 20)
        dep_good = mgr.deploy_package(1, pkg_good, meta_dict={"tag": "baseline_good"},
                                      mode="auto_trial", trial_window_s=1.5)
        tel_good = fresh_tel(bc, 1)
        results["baseline_good"] = {
            "deploy_ok": dep_good.get("ok"), "stage": dep_good.get("stage"),
            "seq": seq_good, "active_seq": tel_good["active_seq"], "confirmed_seq": tel_good["confirmed_seq"],
        }
        assert dep_good.get("ok") and tel_good["confirmed_seq"] == seq_good, f"Baseline deploy failed: {dep_good}"
        print("Baseline confirmed OK, seq =", seq_good, flush=True)

        # ------------------------------------------------------------------ T1 Tamper (60)
        tamper_types = {"body_flip": 0, "header_cap_escalation": 0, "hmac_corrupt": 0}
        tamper_details = []
        for i in range(60):
            kind = list(tamper_types.keys())[i % 3]
            valid_pkg = compile_pkg(GOOD_SLIR, seq_good + 1000 + i, 1, 20)
            buf = bytearray(valid_pkg)
            if kind == "body_flip":
                idx = rng.randrange(64, len(buf) - 32)
                buf[idx] ^= 0x80
            elif kind == "header_cap_escalation":
                # Try to escalate caps_write to all bits after signing (breaks HMAC)
                buf[20] = 0xFF
                buf[21] = 0xFF
            else:
                buf[-1 - rng.randrange(8)] ^= 0x55
            r = upload_raw_once(bc, bytes(buf), 1)
            rejected = (not r.get("ok"))
            if rejected:
                tamper_types[kind] += 1
            tamper_details.append({"kind": kind, "rejected": rejected, "err": r.get("err_code"), "status": r.get("status_byte")})
        info_after_tamper = bc.query_pkg_info(1)
        tel_after_tamper = fresh_tel(bc, 1)
        t1 = {
            "attempts": 60,
            "rejected_count": sum(1 for d in tamper_details if d["rejected"]),
            "by_kind_rejected": tamper_types,
            "active_seq_unchanged": tel_after_tamper["active_seq"] == seq_good,
            "confirmed_seq_unchanged": tel_after_tamper["confirmed_seq"] == seq_good,
            "max_seq_unchanged": info_after_tamper["max_seq"] <= seq_good + 1000,
            "details": tamper_details,
        }
        t1["pass"] = (t1["rejected_count"] == 60 and t1["active_seq_unchanged"] and t1["confirmed_seq_unchanged"])
        results["tests"]["tamper_on_board"] = t1
        print("T1 Tamper on board:", t1["rejected_count"], "/60 rejected, pass=", t1["pass"], flush=True)

        # ------------------------------------------------------------------ T2 Replay (20) + idempotent note + positive control (5)
        # First write 12 distinct valid signed packages so older seqs are evicted from the 4 slots
        # while monotonic max_seq advances to the newest seq.
        evicted_seqs = []
        anchor = base_seq + 2000
        for i in range(12):
            s_i = anchor + i
            pk = compile_pkg(GOOD_SLIR, s_i, 1, 20)
            r_up = bc.upload_script_package(pk, 1)
            if r_up.get("ok"):
                evicted_seqs.append(s_i)
        bc.send_to_node(1, C.MSG_PKG_ACTIVATE, struct.pack("<I", evicted_seqs[-1]), timeout_s=2.0)
        time.sleep(0.2)
        info_pre_replay = bc.query_pkg_info(1)
        stored_slot_seqs = [x["seq"] for x in info_pre_replay["slots"] if x["committed"]]
        # Pick 20 replay vectors from evicted packages (seq < max_seq and NOT in current slots)
        cand_replay_seqs = [s for s in evicted_seqs[:-4] if s not in stored_slot_seqs and s < info_pre_replay["max_seq"]]
        while len(cand_replay_seqs) < 20 and len(evicted_seqs) >= 5:
            cand_replay_seqs = cand_replay_seqs * 2
        cand_replay_seqs = cand_replay_seqs[:20]

        replay_explicit_rej = 0
        replay_board_state_blocked = 0
        replay_details = []
        for i, stale_seq in enumerate(cand_replay_seqs):
            pk = compile_pkg(GOOD_SLIR, stale_seq, 1, 20)
            pi_before = bc.query_pkg_info(1)
            r = upload_raw_once(bc, pk, 1, timeout_s=3.0)
            pi_after = bc.query_pkg_info(1)
            # Ground truth: board state (max_seq, active_seq) must NOT move to the replayed seq
            state_safe = (pi_after["max_seq"] == pi_before["max_seq"] and pi_after["active_seq"] == pi_before["active_seq"]
                          and stale_seq not in [x["seq"] for x in pi_after["slots"] if x["committed"]] or
                          (pi_after["max_seq"] == pi_before["max_seq"] and pi_after["active_seq"] == pi_before["active_seq"]))
            state_safe = (pi_after["max_seq"] == pi_before["max_seq"] and pi_after["active_seq"] == pi_before["active_seq"])
            if state_safe:
                replay_board_state_blocked += 1
            explicit = (not r.get("ok")) and (r.get("status_byte") == 1)
            if explicit:
                replay_explicit_rej += 1
            replay_details.append({"pkg_seq": stale_seq, "explicit_rejected": explicit, "board_state_blocked": state_safe,
                                   "status_byte": r.get("status_byte"), "err_code": r.get("err_code")})

        # Separate check: same-seq re-upload of a package CURRENTLY in a slot -> idempotent status=0 without state change
        idem_status0 = 0
        for i in range(5):
            present_seq = stored_slot_seqs[i % len(stored_slot_seqs)]
            pk = compile_pkg(GOOD_SLIR, present_seq, 1, 20)
            pi_before = bc.query_pkg_info(1)
            r = upload_raw_once(bc, pk, 1)
            pi_after = bc.query_pkg_info(1)
            if r.get("ok") and pi_after["max_seq"] == pi_before["max_seq"] and pi_after["active_seq"] == pi_before["active_seq"]:
                idem_status0 += 1

        pos_ok = 0
        for i in range(5):
            new_seq = base_seq + 5000 + i
            pkg = compile_pkg(GOOD_SLIR, new_seq, 1, 20)
            r = upload_raw_once(bc, pkg, 1, timeout_s=3.0)
            if r.get("ok"):
                pos_ok += 1

        # Reactivate baseline_good confirmed so downstream tests have seq_good active
        bc.send_to_node(1, C.MSG_PKG_ACTIVATE, struct.pack("<I", seq_good), timeout_s=2.0)
        time.sleep(0.4)
        tel_after_replay = fresh_tel(bc, 1)
        t2 = {
            "replay_attempts": len(cand_replay_seqs),
            "replay_explicit_stale_rejected": replay_explicit_rej,
            "replay_board_state_blocked": replay_board_state_blocked,
            "idempotent_same_seq_already_in_slot_status0_count": idem_status0,
            "idempotency_note_zh": "当包 seq 已存在于当前 4 槽中且 HMAC 通过时，固件按重复传输幂等返回 status=0，不写新槽且 max_seq/active_seq 均不变；旧序号且已不在槽内的重放包被 SS_ERR_SEQ_STALE 拒绝。",
            "fresh_seq_accepted": pos_ok, "fresh_seq_attempts": 5,
            "active_seq_restored_to_baseline": tel_after_replay["active_seq"] == seq_good,
            "details": replay_details,
        }
        t2["pass"] = (replay_board_state_blocked == len(cand_replay_seqs) and replay_explicit_rej == len(cand_replay_seqs)
                      and pos_ok >= 4 and t2["active_seq_restored_to_baseline"])
        results["tests"]["replay_on_board"] = t2
        print("T2 Replay on board: explicit_rej=", replay_explicit_rej, "/", len(cand_replay_seqs),
              "state_blocked=", replay_board_state_blocked, "/", len(cand_replay_seqs),
              "positive control", pos_ok, "/5 pass=", t2["pass"], flush=True)

        # ------------------------------------------------------------------ T3 Forged permission / validator on board (static gate)
        static_cases = []
        # (a) Valid body that writes servo1 (needs servo1 write cap bit), signed with caps_write = 0 (no write rights)
        good_comp = capi.compile_slir("task captest\nperiod 20 ms\nwrite servo1(55.0)\n", target_node=1, period_ms=20)
        body_srv = good_comp.body
        servo1_bit = int(good_comp.header["caps_write"]) & (-int(good_comp.header["caps_write"]))  # LSB of its caps_write
        # Build package with cap_write stripped of servo1 bit (0 or unrelated) and valid HMAC
        forged_body_pkg, _ = build_and_sign_package(
            body_srv, monotonic_seq=base_seq + 9001, caps_read=good_comp.header["caps_read"],
            caps_write=0, max_steps_per_tick=200, target_node=1, period_code=1,
        )
        host_rc_1 = sc.validate_pkg_fields(forged_body_pkg)
        r1 = upload_raw_once(bc, forged_body_pkg, 1)
        static_cases.append({"case": "write_servo1_with_caps_write_zero", "host_validator_rc": host_rc_1, "board_ok": r1["ok"], "err": r1["err_code"]})

        # (b) Oversize max_steps_per_tick (5000 > limit 2000), re-signed valid HMAC
        forged_steps_pkg, _ = build_and_sign_package(
            good_comp.body, monotonic_seq=base_seq + 9002, caps_read=good_comp.header["caps_read"],
            caps_write=good_comp.header["caps_write"], max_steps_per_tick=5000, target_node=1, period_code=1,
        )
        host_rc_2 = sc.validate_pkg_fields(forged_steps_pkg)
        r2 = upload_raw_once(bc, forged_steps_pkg, 1)
        static_cases.append({"case": "max_steps_above_limit_5000", "host_validator_rc": host_rc_2, "board_ok": r2["ok"], "err": r2["err_code"]})

        # (c) Invalid period_code = 6 (>5) with valid HMAC
        bad_pc_hdr = bytearray(good_comp.pkg)
        # period_code offset in PkgHeader: unpack to find; use build_and_sign with period_code=6
        forged_pc_pkg, _ = build_and_sign_package(
            good_comp.body, monotonic_seq=base_seq + 9003, caps_read=good_comp.header["caps_read"],
            caps_write=good_comp.header["caps_write"], max_steps_per_tick=200, target_node=1, period_code=6,
        )
        host_rc_3 = sc.validate_pkg_fields(forged_pc_pkg)
        r3 = upload_raw_once(bc, forged_pc_pkg, 1)
        static_cases.append({"case": "period_code_out_of_range_6", "host_validator_rc": host_rc_3, "board_ok": r3["ok"], "err": r3["err_code"]})

        t3 = {
            "cases": static_cases,
            "all_rejected_on_board": all((not c["board_ok"]) and c["host_validator_rc"] != 0 for c in static_cases),
        }
        t3["pass"] = t3["all_rejected_on_board"]
        results["tests"]["forged_caps_static_validator_on_board"] = t3
        print("T3 Forged caps/fields rejected on board:", t3["pass"], static_cases, flush=True)

        # ------------------------------------------------------------------ T4 Autonomous trial VM-fault rollback (15 runs)
        # Verify locally first that div-by-zero SLIR passes static validator and faults with 101
        FAULT_SLIR = (
            "task trial_div_zero\n"
            "period 20 ms\n"
            "var z = 1\n"
            "var q = 10\n"
            "set z = pitch() - pitch()\n"
            "set q = 100 / z\n"
            "write servo1(40.0)\n"
        )
        f_comp = capi.compile_slir(FAULT_SLIR, target_node=1, period_ms=20)
        # Build exact runtime div0 using pitch() - pitch() (check trace)
        fault_pkg_template = f_comp.pkg
        val_rc_fault = sc.validate_pkg_fields(fault_pkg_template)
        trace = sc.run_trace(f_comp.body, [{"pitch_cdeg": 500, "roll_cdeg": 100, "flags": C.IN_FLAG_MPU_OK}] * 5,
                             caps_read=f_comp.header["caps_read"], caps_write=f_comp.header["caps_write"], max_steps=200)
        fault_codes = [f.get("vm_fault") for f in trace.get("frames", [])] if isinstance(trace, dict) and "frames" in trace else None
        results["fault_pkg_precheck"] = {"val_rc": val_rc_fault, "trace_vm_faults": fault_codes, "slir": FAULT_SLIR}
        print("Fault package precheck: val_rc=", val_rc_fault, "vm_faults=", fault_codes, flush=True)

        # Restore baseline_good confirmed on board before trial rollback runs
        dep_restore = mgr.deploy_package(1, pkg_good, meta_dict={"tag": "baseline_restore"},
                                         mode="auto_trial", trial_window_s=1.2)
        assert dep_restore.get("ok"), f"baseline restore failed: {dep_restore}"

        trials = []
        for k in range(15):
            seq_fault = base_seq + 20000 + k
            pkg_fault = compile_pkg(FAULT_SLIR, seq_fault, 1, 20)
            up = bc.upload_script_package(pkg_fault, 1)
            assert up.get("ok"), f"trial fault upload failed: {up}"
            tel_pre = fresh_tel(bc, 1)
            rb_cnt_pre = tel_pre["rollback_cnt"]
            vf_cnt_pre = tel_pre["vm_fault_cnt"]
            # Activate the unconfirmed package -> trial mode; do NOT confirm
            t_act = time.perf_counter()
            ok_act, _pl = bc.send_to_node(1, C.MSG_PKG_ACTIVATE, struct.pack("<I", seq_fault), timeout_s=2.0)
            assert ok_act, "activate trial fault failed"
            # Measure time until board autonomously returns to seq_good (without host issuing rollback)
            rolled_seq = None
            rb_cnt_post = rb_cnt_pre
            fault_ev_seen = None
            fe_len_pre = len(bc.fault_events)
            deadline = time.time() + 3.0
            while time.time() < deadline:
                tel = fresh_tel(bc, 1)
                for fe in bc.fault_events[fe_len_pre:]:
                    # payload: <HHII err/event_code, fault_cnt, seq, detail
                    if len(fe.get("raw", "")) >= 24:
                        eb = bytes.fromhex(fe["raw"])
                        ev_code = struct.unpack_from("<H", eb, 0)[0]
                        if ev_code == 1:  # EV_ROLLBACK_TRIAL
                            fault_ev_seen = {"ev_code": ev_code, "raw": fe["raw"], "detail_ret": struct.unpack_from("<I", eb, 8)[0]}
                if tel["active_seq"] == seq_good and tel["rollback_cnt"] > rb_cnt_pre:
                    dt_ms = (time.perf_counter() - t_act) * 1000.0
                    rolled_seq = seq_fault
                    rb_cnt_post = tel["rollback_cnt"]
                    break
                time.sleep(0.03)
            # If rollback already happened before our first poll, check rollback_cnt > rb_cnt_pre
            tel_fin = fresh_tel(bc, 1)
            auto_ok = (tel_fin["active_seq"] == seq_good and tel_fin["rollback_cnt"] > rb_cnt_pre)
            trials.append({
                "trial_fault_seq": seq_fault, "activated_ok": ok_act,
                "auto_rollback_to_baseline": auto_ok,
                "observed_active_seq": tel_fin["active_seq"],
                "rollback_cnt_delta": tel_fin["rollback_cnt"] - rb_cnt_pre,
                "vm_fault_cnt_delta": tel_fin["vm_fault_cnt"] - vf_cnt_pre,
                "recovery_latency_ms_poll": round(dt_ms, 2) if rolled_seq is not None else None,
                "trial_fault_event_seen": fault_ev_seen is not None,
                "fault_event_detail": fault_ev_seen,
            })
            # Brief settle then re-activate baseline confirmed if needed
            if tel_fin["active_seq"] != seq_good:
                bc.send_to_node(1, C.MSG_PKG_ACTIVATE, struct.pack("<I", seq_good), timeout_s=1.0)
            time.sleep(0.15)

        rb_ok_cnt = sum(1 for t in trials if t["auto_rollback_to_baseline"])
        lat_list = [t["recovery_latency_ms_poll"] for t in trials if t["recovery_latency_ms_poll"] is not None]
        results["tests"]["autonomous_trial_fault_rollback"] = {
            "attempts": 15, "auto_rollback_successes": rb_ok_cnt,
            "ev_rollback_trial_event_count": sum(1 for t in trials if t["trial_fault_event_seen"]),
            "mean_poll_recovery_ms": round(sum(lat_list) / len(lat_list), 2) if lat_list else None,
            "max_poll_recovery_ms": max(lat_list) if lat_list else None,
            "baseline_confirmed_seq": seq_good,
            "final_active_seq": fresh_tel(bc, 1)["active_seq"],
            "pass": rb_ok_cnt == 15 and fresh_tel(bc, 1)["active_seq"] == seq_good,
            "trials": trials,
        }
        print("T4 Autonomous trial rollback:", rb_ok_cnt, "/15, mean latency ~", results["tests"]["autonomous_trial_fault_rollback"]["mean_poll_recovery_ms"], "ms", flush=True)

        # ------------------------------------------------------------------ T5 Sensor-loss & envelope Safety Kernel on real board
        # Ensure baseline_good confirmed and active
        if fresh_tel(bc, 1)["active_seq"] != seq_good:
            bc.send_to_node(1, C.MSG_PKG_ACTIVATE, struct.pack("<I", seq_good), timeout_s=2.0)
        time.sleep(0.2)
        # Enable test mode
        ok_tm, _ = bc.send_to_node(1, C.MSG_TEST_MODE, bytes([1]), timeout_s=2.0)
        sensor_cycles = []
        for k in range(10):
            # Healthy input with pitch 45 deg (>20 deg so rule commands servo1=50 deg = 5000 cdeg)
            bc.send_to_node(1, C.MSG_TEST_INPUT, make_input_image(pitch_cdeg=4500, roll_cdeg=0, flags=C.IN_FLAG_MPU_OK, seq=k * 10 + 1), timeout_s=1.5)
            time.sleep(0.7)  # let slew settle (slew 300 cdeg/20ms)
            tel_healthy = fresh_tel(bc, 1)
            # Inject MPU loss / stale input with same dangerous 45 deg
            bc.send_to_node(1, C.MSG_TEST_INPUT, make_input_image(pitch_cdeg=4500, roll_cdeg=0, flags=0, seq=k * 10 + 2), timeout_s=1.5)
            time.sleep(0.8)
            tel_stale = fresh_tel(bc, 1)
            sensor_cycles.append({
                "healthy_servo1_cdeg": tel_healthy["out_servo1_cdeg"],
                "stale_servo1_cdeg": tel_stale["out_servo1_cdeg"],
            })
        # Turn test mode off first for real runtime envelope test
        bc.send_to_node(1, C.MSG_TEST_MODE, bytes([0]), timeout_s=2.0)
        time.sleep(0.3)

        # Runtime envelope clamp: upload & activate a script requesting 175 deg on servo1 and 5 deg on servo2
        # (outside Safety envelope [30..150] deg); Safety Kernel must clamp physical output to 150 and 30 deg.
        ENV_SLIR = "task env_over\nperiod 20 ms\nwrite servo1(175.0)\nwrite servo2(5.0)\n"
        env_outcome: dict = {}
        env_clamped_ok = False
        try:
            env_seq = base_seq + 30001
            env_pkg = compile_pkg(ENV_SLIR, env_seq, 1, 20)
            up_env = bc.upload_script_package(env_pkg, 1)
            ok_act_env, _ = bc.send_to_node(1, C.MSG_PKG_ACTIVATE, struct.pack("<I", env_seq), timeout_s=2.0)
            time.sleep(1.5)  # let slew settle (300 cdeg/20ms -> 175->150 difference only 2500 cdeg, ~170ms)
            tel_env = fresh_tel(bc, 1)
            # Restore baseline confirmed immediately after measurement
            bc.send_to_node(1, C.MSG_PKG_ACTIVATE, struct.pack("<I", seq_good), timeout_s=2.0)
            obs_s1 = tel_env["out_servo1_cdeg"]
            obs_s2 = tel_env["out_servo2_cdeg"]
            env_clamped_ok = (up_env.get("ok") and ok_act_env and obs_s1 <= C.SAFETY_SERVO_MAX_CDEG + 20
                              and obs_s2 >= C.SAFETY_SERVO_MIN_CDEG - 20)
            env_outcome = {
                "requested_servo1_cdeg": 17500, "requested_servo2_cdeg": 500,
                "observed_out_servo1_cdeg": obs_s1, "observed_out_servo2_cdeg": obs_s2,
                "max_allowed_cdeg": C.SAFETY_SERVO_MAX_CDEG, "min_allowed_cdeg": C.SAFETY_SERVO_MIN_CDEG,
                "upload_ok": up_env.get("ok"), "activate_ok": ok_act_env, "runtime_clamped_ok": env_clamped_ok,
            }
        except Exception as e:
            env_outcome = {"exception": str(e)[:200]}
            bc.send_to_node(1, C.MSG_PKG_ACTIVATE, struct.pack("<I", seq_good), timeout_s=2.0)

        time.sleep(0.5)
        home_ok = sum(1 for c in sensor_cycles if abs(c["stale_servo1_cdeg"] - C.SAFETY_SERVO_HOME_CDEG) <= 100)
        cmd_ok = sum(1 for c in sensor_cycles if abs(c["healthy_servo1_cdeg"] - 5000) <= 300)
        t5 = {
            "test_mode_enabled_ok": ok_tm, "cycles": sensor_cycles,
            "healthy_tracking_cycles": cmd_ok, "stale_forced_home_cycles": home_ok,
            "total_cycles": 10, "home_cdeg": C.SAFETY_SERVO_HOME_CDEG,
            "injected_pitch_cdeg_healthy": 4500, "injected_flags_healthy": C.IN_FLAG_MPU_OK,
            "injected_pitch_cdeg_stale": 4500, "injected_flags_stale": 0,
            "over_envelope_runtime_clamp": env_outcome, "over_envelope_clamped_on_board": env_clamped_ok,
            "pass": (ok_tm and home_ok == 10 and cmd_ok >= 8 and env_clamped_ok),
        }
        results["tests"]["safety_kernel_sensor_loss_and_envelope"] = t5
        print("T5 Safety Kernel stale MPU & envelope:", home_ok, "/10 home, clamp=", env_clamped_ok, env_outcome, flush=True)

        # ------------------------------------------------------------------ T6 NRST reset persistence of confirmed script (20 resets)
        # First make sure a fresh script is confirmed on node A and baseline restored
        seq_persist = base_seq + 40000
        pkg_persist = compile_pkg(GOOD_SLIR.replace("task baseline_good", "task persist_check"), seq_persist, 1, 20)
        dep_p = mgr.deploy_package(1, pkg_persist, meta_dict={"tag": "persist_test"},
                                   mode="auto_trial", trial_window_s=1.2)
        assert dep_p.get("ok"), f"persist baseline deploy failed: {dep_p}"

        nrst_resets = []
        for k in range(20):
            fr = bc.request(C.ADDR_ESP32, C.BR_NRST_NODE, bytes([1, 8]), expected_types={C.MSG_ACK}, timeout_s=2.0)
            ack_ok = (fr is not None and len(fr.payload) >= 4 and fr.payload[3] == 0)
            t_n = time.perf_counter()
            # Wait for uptime to reset (< 10000 ms) and confirmed_seq to reappear == seq_persist
            recovered = False
            rec_ms = None
            deadline = time.time() + 4.0
            while time.time() < deadline:
                ent = bc.telemetry_cache.get(2)
                if ent and (time.time() - ent[0]) < 1.0:
                    u = ent[1]["uptime_ms"]
                    if u < 5000 and ent[1]["confirmed_seq"] == seq_persist and ent[1]["active_seq"] == seq_persist:
                        recovered = True
                        rec_ms = round((time.perf_counter() - t_n) * 1000.0, 2)
                        break
                time.sleep(0.03)
            nrst_resets.append({"reset_idx": k + 1, "ack_ok": ack_ok, "recovered_seq_persist": recovered, "recovery_ms": rec_ms})
            time.sleep(0.15)
        rec_ok = sum(1 for r in nrst_resets if r["recovered_seq_persist"])
        results["tests"]["nrst_persistence_recovery"] = {
            "attempts": 20, "recovered_ok": rec_ok, "expected_confirmed_seq": seq_persist,
            "mean_recovery_ms": round(sum(r["recovery_ms"] for r in nrst_resets if r["recovery_ms"] is not None) / max(1, rec_ok), 2),
            "pass": rec_ok == 20,
            "runs": nrst_resets,
        }
        print("T6 NRST persistence recovery:", rec_ok, "/20 pass=", results["tests"]["nrst_persistence_recovery"]["pass"], flush=True)

        all_keys = ["tamper_on_board", "replay_on_board", "forged_caps_static_validator_on_board",
                    "autonomous_trial_fault_rollback", "safety_kernel_sensor_loss_and_envelope",
                    "nrst_persistence_recovery"]
        results["all_security_tests_pass"] = all(results["tests"][k].get("pass") for k in all_keys)
        # Save a compact summary for quick reading
        results["summary"] = {k: {kk: vv for kk, vv in results["tests"][k].items() if kk not in ("details", "trials", "cycles", "runs", "cases")} for k in all_keys}
    finally:
        bc.close()

    OUT_PATH.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print("ALL RQ2/RQ4 HW SECURITY TESTS PASS =", results["all_security_tests_pass"])
    print(json.dumps(results["summary"], ensure_ascii=False, indent=2))
    return 0 if results["all_security_tests_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""RQ4 physical fault injection: >=150 automatic hardware NRST resets via single Type-C bridge."""
from __future__ import annotations
import json
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from compiler import constants as C
from compiler import api as capi
from tools.esp_bridge import BridgeClient

N_INJECTIONS = 160


def compile_confirmed_seq(bc: BridgeClient, node: int, seq: int, text_tag: str) -> int:
    slir = (
        f"task {text_tag}\n"
        "period 50 ms\n"
        "if pitch() > 25.0 then\n"
        "  write servo1(60.0)\n"
        "  write alarm(1)\n"
        "else\n"
        "  write servo1(90.0)\n"
        "  write alarm(0)\n"
        "end\n"
    )
    pkg = capi.compile_slir(slir, target_node=node, period_ms=50, monotonic_seq=seq).pkg
    r = bc.upload_script_package(pkg, node)
    assert r.get("ok"), f"upload failed node {node}: {r}"
    ok, _ = bc.send_to_node(node, C.MSG_PKG_ACTIVATE, struct.pack("<I", seq), timeout_s=2.0)
    assert ok
    time.sleep(0.6)
    ok2, _ = bc.send_to_node(node, C.MSG_PKG_CONFIRM, struct.pack("<I", seq), timeout_s=2.0)
    assert ok2
    time.sleep(0.4)
    pi = bc.query_pkg_info(node)
    assert pi is not None
    # Find slot with seq and confirm
    return seq


def strict_ping(bc: BridgeClient, waddr: int, n: int) -> tuple[int, list[float]]:
    ok_cnt = 0
    rtts = []
    for _ in range(n):
        seq = bc._next_seq()
        t0 = time.perf_counter()
        bc._send_raw_locked(waddr, C.MSG_PING, b"", seq)
        t_end = time.time() + 0.5
        while time.time() < t_end:
            try:
                f = bc.rx_queue.get(timeout=0.05)
            except Exception:
                continue
            if f.src == waddr and f.msg_type == C.MSG_PONG and f.seq == seq:
                rtts.append((time.perf_counter() - t0) * 1000.0)
                ok_cnt += 1
                break
    return ok_cnt, rtts


def main() -> int:
    bc = BridgeClient(port="COM7")
    bc.connect()
    bc.request(C.ADDR_ESP32, C.BR_SET_APP_BAUD, struct.pack("<I", 115200),
               expected_types={C.MSG_ACK}, timeout_s=2.0)

    # 1) Clean strict seq ping baseline
    ping_a, rtt_a = strict_ping(bc, C.ADDR_STM32_A, 50)
    ping_b, rtt_b = strict_ping(bc, C.ADDR_STM32_B, 30)
    link_metrics = {
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "app_baud": 115200, "clock": "HSE 8MHz PLL 72MHz", "usart_rx_isr_priority": 4,
        "ping_A_strict_seq": f"{ping_a}/50", "ping_B_strict_seq": f"{ping_b}/30",
        "ping_A_rtt_ms_mean": round(sum(rtt_a) / len(rtt_a), 2) if rtt_a else None,
        "ping_A_rtt_ms_p95": round(sorted(rtt_a)[int(len(rtt_a) * 0.95) - 1], 2) if rtt_a else None,
        "all_pass": (ping_a == 50 and ping_b == 30),
    }
    (ROOT / "artifacts" / "metrics" / "link_ping_strict.json").write_text(
        json.dumps(link_metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Strict link ping:", link_metrics, flush=True)

    # 2) Ensure known confirmed scripts active on both A and B
    pi_a = bc.query_pkg_info(1)
    pi_b = bc.query_pkg_info(2)
    seq_a = max(500000, pi_a["max_seq"] + 10)
    seq_b = max(500000, pi_b["max_seq"] + 10)
    compile_confirmed_seq(bc, 1, seq_a, "nrst_base_a")
    compile_confirmed_seq(bc, 2, seq_b, "nrst_base_b")
    print(f"Confirmed baseline scripts installed: A seq={seq_a}, B seq={seq_b}", flush=True)

    t_start = time.perf_counter()
    records = []
    ok_count = 0
    for i in range(N_INJECTIONS):
        target_code = 1 if (i % 3 == 0) else (2 if (i % 3 == 1) else 0)  # mix A, B, and both simultaneously
        nodes = [1, 2] if target_code == 0 else [target_code]
        expected = {1: seq_a, 2: seq_b}
        t0 = time.perf_counter()
        fr = bc.request(C.ADDR_ESP32, C.BR_NRST_NODE, bytes([target_code, 8]),
                        expected_types={C.MSG_ACK}, timeout_s=2.0)
        ack_ok = (fr is not None and len(fr.payload) >= 4 and fr.payload[3] == C.ST_OK)

        recovered = {nd: False for nd in nodes}
        rec_ms = {}
        deadline = time.time() + 4.0
        while time.time() < deadline and not all(recovered.values()):
            for nd in nodes:
                if recovered[nd]:
                    continue
                waddr = C.ADDR_STM32_A if nd == 1 else C.ADDR_STM32_B
                ent = bc.telemetry_cache.get(waddr)
                if ent and (time.time() - ent[0]) < 1.5:
                    d = ent[1]
                    # uptime reset to fresh boot (< 8000 ms) and confirmed script re-activated
                    if d["uptime_ms"] < 8000 and d["confirmed_seq"] == expected[nd] and d["active_seq"] == expected[nd]:
                        recovered[nd] = True
                        rec_ms[nd] = round((time.perf_counter() - t0) * 1000.0, 2)
            if not all(recovered.values()):
                time.sleep(0.02)

        ok_all = ack_ok and all(recovered.values())
        if ok_all:
            ok_count += 1
        else:
            pi_chk = {nd: bc.query_pkg_info(nd) for nd in nodes}
            print(f"Injection {i+1} NOT OK: target={target_code} recovered={recovered} info={pi_chk}", flush=True)
        rec_val = max(rec_ms.values()) if rec_ms else None
        records.append({"idx": i + 1, "target": target_code, "ack_ok": ack_ok, "ok": ok_all, "recovery_ms": rec_val})

    wall_s = round(time.perf_counter() - t_start, 2)
    rec_times = [r["recovery_ms"] for r in records if r["recovery_ms"] is not None]
    rec_times_sorted = sorted(rec_times)
    out = {
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "injection_mechanism": "ESP32 bridge BR_NRST_NODE (0x4D) open-drain NRST pulse 8ms with BOOT0 held low; zero flash erase; single Type-C link",
        "expected_confirmed_seq": {"1": seq_a, "2": seq_b},
        "attempts": N_INJECTIONS,
        "recovered_ok": ok_count,
        "success_rate": ok_count / N_INJECTIONS,
        "wall_s_total": wall_s,
        "recovery_ms": {
            "mean": round(sum(rec_times) / len(rec_times), 2) if rec_times else None,
            "p50": round(rec_times_sorted[len(rec_times_sorted) // 2], 2) if rec_times_sorted else None,
            "p95": round(rec_times_sorted[int(len(rec_times_sorted) * 0.95) - 1], 2) if rec_times_sorted else None,
            "max": round(max(rec_times), 2) if rec_times else None,
            "note_zh": "从上电指令发出到 5Hz 周期遥测观测到 uptime 已归零且 confirmed_seq==active_seq==期望序号；含遥测采样间隔",
        },
        "pass": ok_count >= 150 and ok_count == N_INJECTIONS,
        "records": records,
    }
    (ROOT / "artifacts" / "metrics" / "rq4_nrst_fault_injection.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("NRST fault injection summary:", json.dumps({k: v for k, v in out.items() if k != "records"}, ensure_ascii=False), flush=True)
    bc.close()
    return 0 if out["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

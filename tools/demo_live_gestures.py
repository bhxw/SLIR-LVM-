#!/usr/bin/env python3
"""Live interactive demo of SLIR 2.0 custom rule generation & real-time gesture counting.

Modes:
  # Interactive hardware demo (connects to COM7, STM32-A + MPU6050):
  python tools/demo_live_gestures.py --port COM7 --preset shake

  # Non-interactive self-test (no serial port opened; runs on host C SafeVM with synthetic waveforms):
  python tools/demo_live_gestures.py --selftest

In interactive mode:
  - Default preset compiles and hot-deploys a rule (shake counter / turn counter).
  - Live loop prints board-reported values from MSG_USER_REPORT(0x28) (`BridgeClient.user_reports`).
  - Typing a Chinese sentence (e.g. "轻一点的甩手也算一次" or "改成统计正转减去反转的净圈数")
    calls the cloud LLM once (deepseek-v4.1-flash-1214, <=2 compile/semantic repairs), compiles to
    signed SLIR 2.0 bytecode and hot-deploys to STM32-A in <3 seconds without rebooting the MCU.
"""
from __future__ import annotations
import argparse
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from compiler import constants as C
from compiler import api as capi
from datasets.expressive_oracles import run_expressive_test

DEFAULT_PRESETS = {
    "shake": "用 MPU6050 帮我数我甩了几次手，把次数实时发到电脑显示。轻手抖不算，只算明显甩手。",
    "turns": "用 MPU6050 帮我算绕 Z 轴转了多少圈（一圈 360 度），把整圈数实时上报到电脑显示。",
    "net_turns": "计算绕 Z 轴正转减去反转后的净转圈数（正转为正圈数，反转为负圈数），把净圈数实时上报到电脑显示。",
}


def compile_rule(instruction: str, prev_slir: str | None = None, period_ms: int = 20) -> dict:
    """Compile via cloud LLM with SLIR 2.0 grammar and <=2 repair feedback iterations."""
    from cloud.pipeline import generate_scene
    extra = None
    if prev_slir:
        extra = ("用户现在在修改一条已经能跑的计数规则。请优先在上一版逻辑的基础上做最小修改，满足用户的新要求：\n```slir\n"
                 + prev_slir + "\n```")
    scene = generate_scene(
        instruction,
        target_node=1,
        level="L3",
        strategy="S2",
        period_ms=period_ms,
        max_repairs=2,
        simulate_check=False,   # demo applies any compilable valid rule immediately; user tries it live
        safety_filter=True,
        temperature=0.2,
        enable_thinking=False,
        grammar_version="v2",
        extra_prompt_context=extra,
    )
    slir = None
    for a in reversed(scene.get("attempts") or []):
        if a.get("schema_ok") and a.get("slir_text"):
            slir = a["slir_text"]
            break
    if not slir:
        raise RuntimeError(f"未能生成可编译规则：{scene.get('reason_zh') or scene.get('attempts', [{}])[-1].get('errors')}")
    comp = capi.compile_slir(slir, target_node=1, period_ms=period_ms, monotonic_seq=1)
    return {"scene": scene, "slir": comp.slir_text, "comp": comp, "cost_cny": scene.get("cost_cny", 0.0)}


def run_selftest() -> int:
    """Verify offline pipeline: compile two reference rules and simulate shake/turn traces on host C VM."""
    from runtime_c.host import safevm_ctypes as sc
    results = {}
    shake_slir = (
        "task demo_shake\nperiod 20 ms\nvar cnt = 0\nvar last_t = -1000\n"
        "if lin_acc() > 250 and (uptime_ms() - last_t) > 250 then\nset cnt = cnt + 1\nset last_t = uptime_ms()\nend\nreport(cnt)\n"
    )
    c1 = capi.compile_slir(shake_slir, period_ms=20, monotonic_seq=1)
    stim = []
    for _ in range(6):
        stim += [{"tick_ms": len(stim)*20, "acc_mg": 1000, "flags": 4} for _ in range(5)]
        stim += [{"tick_ms": len(stim)*20, "acc_mg": 1450, "flags": 4} for _ in range(3)]
        stim += [{"tick_ms": len(stim)*20, "acc_mg": 1000, "flags": 4} for _ in range(24)]
    r1 = sc.run_trace(c1.body, stim, max_steps=300, period_ms=20, validate=True, caps_read=c1.header["caps_read"], caps_write=c1.header["caps_write"])
    cnt = r1["safe_outs"][-1]["param_value"]
    results["shake_6_pulses_host_vm"] = {"expected": 6, "got": cnt, "pass": cnt == 6}

    turn_slir = (
        "task demo_turn\nperiod 20 ms\nvar cdeg = 0\nvar rounds = 0\n"
        "set cdeg = cdeg + gyro() * dt_ms() / 100\n"
        "set rounds = cdeg / 36000\nreport(rounds)\n"
    )
    c2 = capi.compile_slir(turn_slir, period_ms=20, monotonic_seq=2)
    # 2.5 turns CW (+) then 1 turn CCW (-) -> net 1.5 turns -> integer 1 turn
    stim2 = []
    for _ in range(50):
        stim2.append({"tick_ms": len(stim2)*20, "acc_mg": 1000, "gyro_z_dps10": 1800, "flags": 4})  # 180deg/s * 1s? 50*20ms=1s -> 0.5 turn
    # Exact 2.5 turns: 180 deg/s * 5s = 900 deg = 2.5 turns (250 ticks of 20ms at 1800 dps10)
    stim2 = [{"tick_ms": i*20, "acc_mg": 1000, "gyro_z_dps10": 1800, "flags": 4} for i in range(250)]
    # minus 1 full turn (-1800 dps10 for 2s = 100 ticks)
    stim2 += [{"tick_ms": (250 + i)*20, "acc_mg": 1000, "gyro_z_dps10": -1800, "flags": 4} for i in range(100)]
    r2 = sc.run_trace(c2.body, stim2, max_steps=300, period_ms=20, validate=True, caps_read=c2.header["caps_read"], caps_write=c2.header["caps_write"])
    net_rounds = r2["safe_outs"][-1]["param_value"]
    results["net_turns_2p5_minus_1_host_vm"] = {"expected": 1, "got": net_rounds, "pass": net_rounds == 1}
    results["all_pass"] = all(v["pass"] for v in results.values() if isinstance(v, dict))
    import json
    (ROOT / "artifacts" / "metrics" / "demo_live_gestures_selftest.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if results["all_pass"] else 1


def run_hardware(port: str, preset: str) -> int:
    from tools.esp_bridge import BridgeClient
    from cloud.deploy import DeploymentManager, SerialBridgeTransport, BoardAwareSeqAllocator
    from cloud.registry import VersionRegistry

    print("=== TrustLogic SLIR 2.0 现场实时计数演示 ===", flush=True)
    print("正在连接串口桥...", flush=True)
    bc = BridgeClient(port=port, auto_fast_baud=True)
    bc.connect()
    bc.request(C.ADDR_ESP32, C.BR_SET_APP_BAUD, struct.pack("<I", 115200), expected_types={C.MSG_ACK}, timeout_s=2.0)

    reg = VersionRegistry(db_path=str(ROOT / "artifacts" / "tmp" / f"demo_reg_{int(time.time())}.db"))
    transport = SerialBridgeTransport(bc)
    mgr = DeploymentManager(registry=reg, transport=transport, poll_interval_s=0.05)
    alloc = BoardAwareSeqAllocator(reg, transport, 1)
    alloc.query_board_max_seq()

    cur_instr = DEFAULT_PRESETS.get(preset, DEFAULT_PRESETS["shake"])
    cur_slir = None
    period_ms = 20
    total_cost = 0.0

    def deploy_current(instr: str, prev: str | None) -> str | None:
        nonlocal total_cost
        print(f"\n[LLM 生成中] 规则：{instr}", flush=True)
        r = compile_rule(instr, prev_slir=prev, period_ms=period_ms)
        total_cost += float(r["cost_cny"] or 0.0)
        comp = capi.compile_slir(r["slir"], target_node=1, period_ms=period_ms, monotonic_seq=alloc.next())
        d = mgr.deploy_package(1, comp.pkg, {"tag": "live_demo"}, mode="auto_trial", trial_window_s=1.0)
        if not d.get("ok"):
            print("[下发失败]", d.get("reason_zh"), flush=True)
            return None
        bc.user_reports.pop(1, None)
        print(f"[已激活] 热下发成功（耗时 {d.get('elapsed_ms', '?')} ms，本次 API 约 ¥{r['cost_cny']:.4f}，累计约 ¥{total_cost:.4f}）", flush=True)
        print("[SLIR 代码]\n" + r["slir"], flush=True)
        return r["slir"]

    try:
        cur_slir = deploy_current(cur_instr, None)
        last_seen_val = None
        last_print = 0.0
        print("\n>> 现在可以拿起接在 STM32-A 上的 MPU6050 板子真实甩手或转圈！")
        print(">> 终端实时显示板子上报值。直接输入一句中文修改规则并回车即可热切换（例如：轻一点也算一次 / 改成只统计正圈数 / 切换转圈计数）；输入 q 退出。\n", flush=True)
        # Use non-blocking stdin polling via msvcrt on Windows so board reports print continuously
        import msvcrt
        buf = ""
        while True:
            ur = bc.get_user_report(1)
            now = time.time()
            if ur is not None and (ur["value"] != last_seen_val or now - last_print > 1.0):
                last_seen_val = ur["value"]
                last_print = now
                print(f"\r[板上实时上报] 当前结果 = {ur['value']}   (板端 tick={ur['tick_ms']}ms, seq={ur['active_seq']})    ", flush=True)
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\r", "\n"):
                    text = buf.strip()
                    buf = ""
                    print("", flush=True)
                    if text.lower() in ("q", "quit", "exit"):
                        break
                    if text:
                        # Special fast preset switches for convenience
                        if text in ("切换转圈计数", "转圈"):
                            new_instr = DEFAULT_PRESETS["turns"]
                        elif text in ("切换甩手计数", "甩手"):
                            new_instr = DEFAULT_PRESETS["shake"]
                        else:
                            new_instr = text
                        try:
                            new_slir = deploy_current(new_instr, cur_slir)
                            if new_slir:
                                cur_slir = new_slir
                                cur_instr = new_instr
                        except Exception as exc:
                            print("[修改失败，保持上一版运行]", exc, flush=True)
                elif ch == "\x08":
                    buf = buf[:-1]
                else:
                    buf += ch
            time.sleep(0.05)
    except KeyboardInterrupt:
        pass
    finally:
        bc.close()
    print(f"\n演示结束，累计云端 API 费用约 ¥{total_cost:.4f}。", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--preset", choices=list(DEFAULT_PRESETS.keys()), default="shake")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return run_selftest()
    return run_hardware(args.port, args.preset)


if __name__ == "__main__":
    raise SystemExit(main())

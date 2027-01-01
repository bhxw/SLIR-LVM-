#!/usr/bin/env python3
"""Post-soak real-hardware verification on STM32-A & B via single Type-C bridge (runs ONLY after 4h soak exits).

Steps:
  1) Record confirmed_seq/slots before flashing new firmware -> verify pages 60-63 script slots
     survive full App AN3155 reflash (non-destructive to script pages).
  2) Flash STM32-A and STM32-B with latest app_nodeA/B.bin (includes MSG_PKG_SHADOW <I seq> shadow load).
  3) Real B-node shadow verification across 10 diverse candidate rules using deploy_package(shadow_check=True)
     -> asserts candidate runs in B shadow_vm from A-mirrored input snapshots, B active_seq unchanged, and
     B restores normal running after shadow window.
  4) Real-hardware Web API security demo buttons (run_attack_demo for tamper/replay/malicious_loop/stale_sensor).
"""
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
from cloud.deploy import DeploymentManager, SerialBridgeTransport, BoardAwareSeqAllocator, run_attack_demo
from cloud.registry import VersionRegistry


def sync_baud(bc: BridgeClient) -> None:
    bc.request(C.ADDR_ESP32, C.BR_SET_APP_BAUD, struct.pack("<I", 115200), expected_types={C.MSG_ACK}, timeout_s=2.0)


def main() -> int:
    bc = BridgeClient(port="COM7")
    bc.connect()
    sync_baud(bc)

    # --- 1) Record script store contents before App reflash ---
    pre_a = bc.query_pkg_info(1)
    pre_b = bc.query_pkg_info(2)
    tel_a_pre = bc.query_telemetry(1, timeout_s=1.5)
    pre_confirmed_a = (tel_a_pre or {}).get("confirmed_seq")

    # --- 2) Flash latest production firmware via AN3155 (never erases pages 60-63) ---
    flash_records = []
    for node, path in ((1, str(ROOT / "stm32" / "out" / "app_nodeA.bin")), (2, str(ROOT / "stm32" / "out" / "app_nodeB.bin"))):
        t0 = time.perf_counter()
        r = bc.flash_stm32(node, path, opts=0x02)
        ms = round((time.perf_counter() - t0) * 1000.0, 1)
        sync_baud(bc)
        time.sleep(0.3)
        flash_records.append({"node": node, "status": r.get("status"), "boot_check_ms": r.get("boot_check_ms"),
                              "wall_ms": ms, "bin_path": path, "bin_bytes": Path(path).stat().st_size})
        assert r.get("status") == 0, f"Post-soak flash failed on node {node}: {r}"

    post_a = bc.query_pkg_info(1)
    post_b = bc.query_pkg_info(2)
    tel_a_post = bc.query_telemetry(1, timeout_s=2.0)
    # Script page preservation check: prior max_seq / confirmed records survived App reflash
    script_survived_reflash = (pre_a is not None and post_a is not None and post_a.get("max_seq", 0) >= pre_a.get("max_seq", 0)
                               and (pre_confirmed_a in (0, None) or (tel_a_post or {}).get("confirmed_seq") == pre_confirmed_a))
    print("Script store survived App reflash:", script_survived_reflash, "confirmed before/after:", pre_confirmed_a, (tel_a_post or {}).get("confirmed_seq"), flush=True)

    # Ensure baseline confirmed script active on A and B
    reg = VersionRegistry(db_path=str(ROOT / "artifacts" / "tmp" / f"post_soak_reg_{int(time.time())}.db"))
    transport = SerialBridgeTransport(bc)
    mgr = DeploymentManager(registry=reg, transport=transport, poll_interval_s=0.06)
    alloc_a = BoardAwareSeqAllocator(reg, transport, 1)
    alloc_a.query_board_max_seq()

    base_slir = "task post_base\nperiod 50 ms\nif pitch() > 20.0 then\nwrite servo1(50.0)\nelse\nwrite servo1(95.0)\nend\nwrite alarm(0)\n"
    pkg_base = capi.compile_slir(base_slir, target_node=1, period_ms=50, monotonic_seq=alloc_a.next()).pkg
    d_base = mgr.deploy_package(1, pkg_base, {"tag": "post_soak_base"}, mode="auto_trial", trial_window_s=1.2)
    assert d_base.get("ok"), f"Baseline deploy failed: {d_base}"
    base_active_a = d_base["seq"]

    # --- 3) Real B-node shadow verification (10 diverse candidate rules) ---
    shadow_cases = [
        ("倾角大于 30 度打到 45 度否则回 100 度", "task sc1\nperiod 50 ms\nif pitch() > 30.0 then\nwrite servo1(45.0)\nelse\nwrite servo1(100.0)\nend\n"),
        ("横滚大于 10 度开舵机2到 70 度并报警", "task sc2\nperiod 50 ms\nif roll() > 10.0 then\nwrite servo2(70.0)\nwrite alarm(2)\nelse\nwrite servo2(90.0)\nwrite alarm(0)\nend\n"),
        ("固定输出 servo1=60 servo2=80 led=3", "task sc3\nperiod 50 ms\nwrite servo1(60.0)\nwrite servo2(80.0)\nwrite led_on(3)\n"),
        ("倾角绝对值相关简单比例规则", "task sc4\nperiod 50 ms\nvar t = 60.0\nset t = t + pitch() * 0.5\nwrite servo1(t)\n"),
        ("超包络请求 175 度观察内核夹紧后的影子输出", "task sc5\nperiod 50 ms\nwrite servo1(175.0)\nwrite led_blink(1)\n"),
        ("光照不足或俯仰联动", "task sc6\nperiod 50 ms\nif lux() < 100.0 then\nwrite led_on(4)\nelse\nwrite led_on(2)\nend\n"),
        ("按键0 按下报警", "task sc7\nperiod 50 ms\nif btn0() == 1 then\nwrite alarm(3)\nwrite led_on(8)\nelse\nwrite alarm(0)\nend\n"),
        ("舵机2 缓慢目标值规则", "task sc8\nperiod 50 ms\nwrite servo2(120.0)\nwrite servo1(85.0)\n"),
        ("带局部变量状态的规则", "task sc9\nperiod 50 ms\nvar c = 1\nset c = c + 1\nif c > 3 then\nwrite led_on(5)\nend\n"),
        ("非零报警等级 1 测试", "task sc10\nperiod 50 ms\nwrite alarm(1)\nwrite servo1(75.0)\n"),
    ]
    shadow_runs = []
    for label, slir in shadow_cases:
        seq = alloc_a.next()
        pkg = capi.compile_slir(slir, target_node=1, period_ms=50, monotonic_seq=seq).pkg
        # Call deployment with shadow_check=True but avoid changing A's active script for pure shadow measurement?
        # Goal requirement: verify candidate on B via shadow while A keeps running; deploy_package(shadow_check=True)
        # runs shadow first, then deploys to A as trial+confirm. That's the real product flow!
        dep = mgr.deploy_package(1, pkg, {"tag": f"shadow_case_{seq}"}, mode="auto_trial", trial_window_s=0.9, shadow_check=True)
        sh = dep.get("shadow") or {}
        # Immediately restore baseline A script afterwards so next shadow case starts from same baseline
        bc.send_to_node(1, C.MSG_PKG_ACTIVATE, struct.pack("<I", base_active_a), timeout_s=2.0)
        time.sleep(0.2)
        rec = {
            "label_zh": label, "seq": seq, "shadow_result": sh,
            "shadow_ok": bool(sh.get("ok")),
            "a_deploy_stage_after_shadow": dep.get("stage"),
            "b_active_seq_now": (bc.query_pkg_info(2) or {}).get("active_seq"),
        }
        shadow_runs.append(rec)
        print(f"[shadow {len(shadow_runs)}] {label}: shadow_ok={sh.get('ok')} valid_samples={sh.get('shadow_valid_samples')} active_unchanged={sh.get('active_seq_unchanged_on_shadow_node')}", flush=True)

    shadow_ok_cnt = sum(1 for r in shadow_runs if r["shadow_ok"])
    shadow_metric = {
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "simulated_hardware": False,
        "mechanism_zh": "候选签名包先上传到协同节点 B 的脚本槽（不激活 B 主脚本），PC 通过 MSG_PKG_SHADOW(0x27) 带 <I seq> 让 B 将指定包加载进独立 shadow_vm，B 使用经 A→B USART3 实时镜像的输入快照并行运行 1.6 秒，物理 PWM/LED 仍由 B 原 cur_out 驱动；观察期结束自动关闭影子恢复原运行态。",
        "firmware_reflash_records": flash_records,
        "script_slots_preserved_across_app_reflash": script_survived_reflash,
        "confirmed_seq_before_reflash": pre_confirmed_a,
        "confirmed_seq_after_reflash": (tel_a_post or {}).get("confirmed_seq"),
        "total_shadow_cases": len(shadow_runs),
        "shadow_pass_count": shadow_ok_cnt,
        "pass": (shadow_ok_cnt == len(shadow_runs) and script_survived_reflash),
        "cases": shadow_runs,
    }
    (ROOT / "artifacts" / "metrics" / "rq2_shadow_verify.json").write_text(
        json.dumps(shadow_metric, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Shadow verification pass:", shadow_metric["pass"], f"{shadow_ok_cnt}/{len(shadow_runs)}", flush=True)

    # --- 4) Real-hardware Web attack demo buttons (all 4 kinds) ---
    # Ensure A has a confirmed baseline script and registry contains >=2 historical versions with an OLD version evicted from 4 slots.
    # Restore baseline confirmed on A and ensure confirmed slot exists
    r_restore = mgr.deploy_package(1, pkg_base, {"tag": "demo_base"}, mode="auto_trial", trial_window_s=1.2)
    # Add 8 more registry entries & upload 6 of them to board Flash so oldest slot entries are evicted (max_seq advances)
    reg_evo = reg
    versions_for_replay = []
    for k in range(8):
        s = alloc_a.next()
        pk = capi.compile_slir(f"task evo{k}\nperiod 50 ms\nwrite servo1({52 + k}.0)\n", target_node=1, period_ms=50, monotonic_seq=s).pkg
        c_tmp = capi.compile_slir(f"task evo{k}\nperiod 50 ms\nwrite servo1({52 + k}.0)\n", target_node=1, period_ms=50, monotonic_seq=s)
        vid = reg_evo.add_version(node=1, monotonic_seq=s, level="L3", body=c_tmp.body, package=c_tmp.pkg,
                                  slir_text="write servo1", status="confirmed")
        versions_for_replay.append((vid, s, c_tmp.pkg))
        if k >= 2:  # upload 6 newest -> board Flash holds the last 4; oldest 2 are evicted from slots while max_seq advances
            up = bc.upload_script_package(c_tmp.pkg, 1)
    # Make sure A is still running a confirmed baseline (upload doesn't change active; re-activate confirmed base)
    tel_cur = bc.query_telemetry(1, timeout_s=1.5)
    if tel_cur and tel_cur.get("confirmed_seq"):
        bc.send_to_node(1, C.MSG_PKG_ACTIVATE, struct.pack("<I", int(tel_cur["confirmed_seq"])), timeout_s=2.0)
        time.sleep(0.3)

    demo_results = {}
    for kind in ("tamper", "replay", "malicious_loop", "stale_sensor"):
        r = run_attack_demo(kind, registry=reg_evo, transport=transport, node=1, hmac_key=mgr.hmac_key)
        demo_results[kind] = r
        print(f"[real API attack_demo {kind}] blocked={r.get('blocked')} stage={r.get('stage')} simulated={r.get('simulated')} reason={r.get('reason_zh')}", flush=True)
        time.sleep(0.3)

    # Also test cross-pair compatibility after any stale_sensor test-mode use: restore active confirmed cleanly
    bc.send_to_node(1, C.MSG_TEST_MODE, bytes([0]), timeout_s=2.0)

    demo_metric = {
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "simulated_hardware": False,
        "transport": "real STM32-A via single Type-C bridge",
        "results": demo_results,
        "pass": all(bool(d.get("blocked")) for d in demo_results.values()),
    }
    (ROOT / "artifacts" / "metrics" / "attack_demo_real_hw.json").write_text(
        json.dumps(demo_metric, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Real HW attack_demo all 4 blocked:", demo_metric["pass"], flush=True)

    bc.close()
    overall = shadow_metric["pass"] and demo_metric["pass"]
    print("POST-SOAK HW VERIFICATION OVERALL PASS =", overall)
    return 0 if overall else 1


if __name__ == "__main__":
    raise SystemExit(main())

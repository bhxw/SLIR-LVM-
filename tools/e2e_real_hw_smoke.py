#!/usr/bin/env python3
"""Real end-to-end closed loop: DashScope LLM -> SLIR compiler/oracle -> real STM32-A deploy/trial/confirm."""
import base64
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from compiler import constants as C
from datasets.oracles import task_to_prompt_view
from cloud.pipeline import generate_scene
from cloud.registry import VersionRegistry
from cloud.deploy import DeploymentManager, SerialBridgeTransport, BoardAwareSeqAllocator
from tools.esp_bridge import BridgeClient

out = {"date": time.strftime("%Y-%m-%d %H:%M:%S")}
# Pick a medium-free dev task from tasks_dev.jsonl (holdout never touched here!)
tasks = [json.loads(line) for line in (ROOT / "datasets" / "tasks_dev.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
task = tasks[0]
view = task_to_prompt_view(task)
out["task_id"] = task.get("task_id")
out["instruction"] = view["instruction"]
out["period_ms"] = view.get("period_ms", 50)
print("Dev task:", out["task_id"], view["instruction"], flush=True)

import struct
bc = BridgeClient(port="COM7")
bc.connect()
# Ensure bridge STM32-link baud matches current STM32 app firmware (115200).
bc.request(C.ADDR_ESP32, C.BR_SET_APP_BAUD, struct.pack("<I", 115200),
           expected_types={C.MSG_ACK}, timeout_s=2.0)
try:
    transport = SerialBridgeTransport(bc)
    reg = VersionRegistry(db_path=str(ROOT / "artifacts" / "tmp" / "e2e_smoke_versions.db"))
    mgr = DeploymentManager(registry=reg, transport=transport, poll_interval_s=0.1)
    print("DeployManager transport simulated flag:", mgr.transport.is_simulated, flush=True)

    t0 = time.perf_counter()
    seq_alloc = BoardAwareSeqAllocator(reg, transport, 1)
    print("Board current max_seq =", seq_alloc.query_board_max_seq(), flush=True)
    scene = generate_scene(
        view["instruction"],
        target_node=1,
        level="L3",
        strategy="S2",
        period_ms=int(view.get("period_ms", 50)),
        registry=reg,
        seq_allocator=seq_alloc.next,
        task=task,
        max_repairs=2,
    )
    out["llm_gen"] = {
        "success_compile": scene.get("success_compile"),
        "first_pass_compile": scene.get("first_pass_compile"),
        "first_pass_semantic": scene.get("first_pass_semantic"),
        "attempts_count": len(scene.get("attempts", [])),
        "model": scene.get("model"),
        "cost_cny": scene.get("cost_cny", scene.get("total_cost_cny")),
        "summary_zh": scene.get("summary_zh"),
        "slir_text": scene.get("slir_text"),
        "gen_wall_s": round(time.perf_counter() - t0, 2),
    }
    print("LLM gen summary:", json.dumps({k: v for k, v in out["llm_gen"].items() if k != "slir_text"}, ensure_ascii=False), flush=True)
    print("SLIR:\n", scene.get("slir_text"), flush=True)

    if not scene.get("package_b64"):
        out["deploy"] = {"ok": False, "reason_zh": "no package produced"}
    else:
        pkg = base64.b64decode(scene["package_b64"])
        out["pkg_size_bytes"] = len(pkg)
        t1 = time.perf_counter()
        dep = mgr.deploy_package(
            node=1, pkg_bytes=pkg,
            meta_dict={"version_id": scene.get("version_id"), "level": "L3", "instruction": view["instruction"][:200]},
            mode="auto_trial",
            trial_window_s=2.5,
        )
        out["deploy"] = {
            "ok": dep.get("ok"),
            "stage": dep.get("stage"),
            "seq": dep.get("seq"),
            "reason_zh": dep.get("reason_zh"),
            "elapsed_ms": round((time.perf_counter() - t1) * 1000, 2),
            "trial": dep.get("trial"),
            "upload": dep.get("upload"),
        }
        print("Real deploy result:", json.dumps({k: dep.get(k) for k in ("ok", "stage", "seq", "reason_zh")}, ensure_ascii=False), flush=True)
        time.sleep(0.5)
        tel_after = bc.query_telemetry(1, timeout_s=2.0)
        info_ok, info_pl = bc.send_to_node(1, C.MSG_PKG_INFO_REQ, b"", timeout_s=3.0)
        out["post_telemetry"] = tel_after
        out["pkg_info_ok"] = info_ok
        out["pkg_info_hex"] = info_pl.hex()
        print("Post-deploy telemetry:", json.dumps(tel_after, ensure_ascii=False), flush=True)
finally:
    bc.close()

out["e2e_pass"] = bool(out.get("deploy", {}).get("ok")) and out.get("post_telemetry", {}).get("active_seq") == out.get("deploy", {}).get("seq")
(ROOT / "artifacts" / "metrics" / "real_hw_e2e_smoke.json").write_text(json.dumps(out, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
print("REAL LLM->STM32 E2E SMOKE PASS =", out["e2e_pass"], flush=True)
sys.exit(0 if out["e2e_pass"] else 1)

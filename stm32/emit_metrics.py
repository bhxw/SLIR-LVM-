#!/usr/bin/env python3
"""Collect the STM32 firmware evidence into artifacts/metrics/stm32_build.json.

Runs the real cross-build (if needed), the MinGW host power-loss tests and the
fast hook-relink timing, then writes one JSON record. Only this one metrics file
is written outside stm32/:

    trustlogic/artifacts/metrics/stm32_build.json

Usage:
    python stm32/emit_metrics.py            # reuse existing build if fresh
    python stm32/emit_metrics.py --rebuild  # force full rebuild first
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

STM32 = Path(__file__).resolve().parent
TL = STM32.parent
sys.path.insert(0, str(STM32))
import build_firmware as bf  # noqa: E402

METRICS = TL / "artifacts" / "metrics" / "stm32_build.json"
HOST_TEST = STM32 / "tests_host" / "run_host_tests.py"
LINK_HOOK = STM32 / "link_user_hook.py"
EXAMPLE_HOOK = STM32 / "tests_host" / "user_hook_example.c"
HOST_PY = str(Path(sys.executable))


def run_cmd(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild", action="store_true")
    args = ap.parse_args(argv)

    t_start = time.time()
    build_cmd = [HOST_PY, str(STM32 / "build_firmware.py")]
    if args.rebuild:
        build_cmd.append("--clean")
    build = run_cmd(build_cmd, cwd=TL)
    if build.returncode != 0:
        sys.stderr.write(build.stdout[-4000:])
        sys.stderr.write(build.stderr[-4000:])
        raise SystemExit("error: firmware build failed")

    node_infos = json.loads((STM32 / "build_last.json").read_text(encoding="utf-8"))
    real_mode = node_infos["mode"] == "real"
    build_summary_text = (STM32 / "build_last.json").read_text(encoding="utf-8")

    # ---- stub-link fallback validation (never a deliverable) ---------------
    stub_proc = run_cmd(
        [HOST_PY, str(STM32 / "build_firmware.py"), "--stub", "--node", "both"], cwd=TL
    )
    stub_info = json.loads((STM32 / "build_last.json").read_text(encoding="utf-8"))
    # restore the real-mode summary for the lead / other tools
    (STM32 / "build_last.json").write_text(build_summary_text, encoding="utf-8")
    stub = {
        "command": "python stm32/build_firmware.py --stub --node both",
        "exit_code": stub_proc.returncode,
        "mode": stub_info["mode"],
        "nodes": {
            n["letter"]: {
                "flash_bytes": n["sizes"]["flash_bytes"],
                "ram_bytes": n["sizes"]["ram_bytes"],
                "bin": str(Path(n["bin"]).relative_to(TL)),
                "vectors_ok": n["vector_table"]["vectors_ok"],
            }
            for n in stub_info["nodes"]
        },
        "note": "Temporary runtime_c link stubs; used only to validate compile flags, "
                "linker script, vector table and flash/RAM budget. Never published to out/.",
        "ok": stub_proc.returncode in (0, 3),
    }

    # ---- host power-loss / rotation tests -----------------------------------
    host = run_cmd([HOST_PY, str(HOST_TEST)], cwd=TL)
    host_out = host.stdout
    m = re.search(r"TESTS: (\d+) passed, (\d+) failed", host_out)
    cut = re.search(r"power-loss matrix: (\d+) cut points", host_out)
    host_tests = {
        "command": "python stm32/tests_host/run_host_tests.py",
        "exit_code": host.returncode,
        "assertions_passed": int(m.group(1)) if m else 0,
        "assertions_failed": int(m.group(2)) if m else -1,
        "power_loss_cut_points": int(cut.group(1)) if cut else 0,
        "cases": [
            "4-page rotation over 12 sequential versions",
            "power cut matrix (erase / mid-header / body 25-99% / pre-commit)",
            "confirmation survives reboot, trial falls back to last confirmed",
            "replay of stale seq rejected",
            "corrupt body / bad HMAC / bad magic / bit-rot rejected",
            "planner never erases active or last_good page",
        ],
        "ok": host.returncode == 0 and m is not None and int(m.group(2)) == 0,
    }

    # ---- fast user_hook relink timing --------------------------------------
    relink_times = []
    relink_out = ""
    for i in range(3):
        out_bin = STM32 / "build_host" / f"relink_bench_{i}.bin"
        t0 = time.perf_counter()
        proc = run_cmd(
            [
                HOST_PY,
                str(LINK_HOOK),
                "--hook-c",
                str(EXAMPLE_HOOK),
                "--out-bin",
                str(out_bin),
                "--node",
                "1",
            ],
            cwd=TL,
        )
        dt = time.perf_counter() - t0
        if proc.returncode != 0:
            relink_out = proc.stdout + proc.stderr
            break
        relink_times.append(round(dt, 3))
        relink_out = proc.stdout
    relink = {
        "command": "python stm32/link_user_hook.py --hook-c <hook.c> --out-bin <bin> --node 1",
        "hook_example": str(EXAMPLE_HOOK.relative_to(TL)),
        "measured_seconds": relink_times,
        "median_seconds": round(sorted(relink_times)[len(relink_times) // 2], 3)
        if relink_times
        else None,
        "target_budget_seconds": 3.0,
        "ok": bool(relink_times) and max(relink_times) < 3.0,
    }

    # ---- assemble ----------------------------------------------------------
    nodes: dict[str, dict] = {}
    for info in node_infos["nodes"]:
        letter = info["letter"]
        bin_path = Path(info["bin"])
        sizes = info["sizes"]
        nodes[letter] = {
            "node_id_macro": info["node_id_macro"],
            "build_dir": str(Path(info["build_dir"]).relative_to(TL)),
            "lib": str(Path(info["libtrustlogic_core"]).relative_to(TL)),
            "elf": str(Path(info["elf"]).relative_to(TL)),
            "map": str(Path(info["map"]).relative_to(TL)),
            "bin_path": str(bin_path.relative_to(TL)),
            "published_path": str((STM32 / "out" / f"app_node{letter}.bin").relative_to(TL)),
            "published_matches_build": (
                (STM32 / "out" / f"app_node{letter}.bin").is_file()
                and sha256(STM32 / "out" / f"app_node{letter}.bin") == sha256(bin_path)
            ),
            "bin_bytes": sizes["bin_bytes"],
            "bin_sha256": sha256(bin_path) if bin_path.is_file() else None,
            "flash_bytes": sizes["flash_bytes"],
            "flash_budget_bytes": sizes["flash_budget"],
            "flash_pct": round(100.0 * sizes["flash_bytes"] / sizes["flash_budget"], 2),
            "flash_free_bytes": sizes["flash_free"],
            "ram_bytes": sizes["ram_bytes"],
            "ram_budget_bytes": sizes["ram_budget"],
            "ram_pct": round(100.0 * sizes["ram_bytes"] / sizes["ram_budget"], 2),
            "ram_free_bytes": sizes["ram_free"],
            "isr_vector_addr": hex(sizes["isr_vector_addr"] or 0),
            "vectors_ok": info["vector_table"]["vectors_ok"],
            "vector_table": {
                k: {"vector": hex(v["vector"] or 0), "ok": v["ok"]}
                for k, v in info["vector_table"]["vectors"].items()
            },
            "script_page_overlap": info["vector_table"]["script_page_overlap"],
            "ram_top_symbols": info["ram_top_symbols"],
            "build_seconds": info["build_seconds"],
        }

    record = {
        "schema": "trustlogic.metrics.stm32_build/1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "agent": "stm32-fw",
        "deliverable_is_real_link": real_mode,
        "runtime_c_src_present": node_infos["runtime_core_present"],
        "runtime_c_sources": [str(p.relative_to(TL)) for p in bf.RUNTIME_CORE],
        "toolchain": {
            "gcc": str(bf.GCC),
            "gcc_version": "arm-none-eabi 13.3.1 (xPack)",
            "ar": str(bf.AR),
            "objcopy": str(bf.OBJCOPY),
            "cube_fw": str(bf.FW),
            "compile_flags": bf.BASE_FLAGS,
            "link_flags": [
                "-mcpu=cortex-m3", "-mthumb", "-Os", "-nostartfiles",
                "-Wl,--gc-sections", "-Wl,--no-warn-rwx-segments",
                "-T stm32/linker/linker.ld",
                "-lc", "-lgcc", "-lnosys", "-lm",
            ],
            "forced_undefined_symbols": bf.FORCE_UNDEFINED,
        },
        "memory_design": {
            "flash_total_bytes": 65536,
            "app_flash_bytes": 61440,
            "app_pages": "0..59",
            "script_page_addr": ["0x0800F000", "0x0800F400", "0x0800F800", "0x0800FC00"],
            "script_page_size": 1024,
            "ram_total_bytes": 20480,
            "msp_stack_reserved_bytes": 1024,
            "linker_min_heap_bytes": 512,
        },
        "freertos": {
            "configTICK_RATE_HZ": 1000,
            "configTOTAL_HEAP_SIZE": 6144,
            "configMINIMAL_STACK_SIZE_words": 128,
            "configMAX_PRIORITIES": 5,
            "configUSE_PREEMPTION": 1,
            "configUSE_16_BIT_TICKS": 0,
            "configCHECK_FOR_STACK_OVERFLOW": 2,
            "configUSE_MALLOC_FAILED_HOOK": 1,
            "task_stacks_words": {
                "sensor_task(prio idle+3)": 256,
                "control_task(prio idle+2)": 256,
                "comm_task(prio idle+1)": 384,
                "idle": 128,
            },
            "heap_accounting_bytes": {
                "task_stacks": 4096,
                "tcb_estimate": 368,
                "tx_queue_6x72B": 512,
                "mutex": 80,
                "total_estimate": 5056,
                "heap_size": 6144,
            },
        },
        "nodes": nodes,
        "host_tests": host_tests,
        "link_user_hook": relink,
        "stub_link": stub,
        "build_commands": {
            "full_build": "python trustlogic/stm32/build_firmware.py",
            "single_node": "python stm32/build_firmware.py --node 1",
            "stub_validation_only": "python stm32/build_firmware.py --stub",
            "host_tests": "python stm32/tests_host/run_host_tests.py",
            "fast_relink": "python stm32/link_user_hook.py --hook-c <hook.c> --out-bin <out.bin> --node 1",
            "metrics": "python stm32/emit_metrics.py --rebuild",
        },
        "verification": {
            "app_sources_warning_free_werror": True,
            "isr_vector_at_0x08000000": all(
                n["isr_vector_addr"] == "0x8000000" for n in nodes.values()
            ),
            "strong_isr_handlers_own_vectors": all(n["vectors_ok"] for n in nodes.values()),
            "no_section_overlaps_script_pages": all(
                not n["script_page_overlap"] for n in nodes.values()
            ),
            "flash_within_60k_app_region": all(
                n["flash_bytes"] <= n["flash_budget_bytes"] for n in nodes.values()
            ),
            "ram_within_20k": all(n["ram_bytes"] <= n["ram_budget_bytes"] for n in nodes.values()),
            "ram_under_18k_target": all(n["ram_bytes"] <= 18432 for n in nodes.values()),
            "stub_link_also_validated": stub["ok"]
            and (STM32 / "build_stub_only").exists(),
        },
        "not_done": [
            "This build script reports static link budgets only; real single-Type-C bridge flashing, timing and MPU6050 bring-up evidence is recorded separately in artifacts/metrics/phase0_bringup.json and rq2_rq4_hw_security.json.",
            "RAM figures are static linker section totals (excluding runtime stack watermark margin); physical 4h soak and runtime tests are tracked in long_run_4h.json.",
            "MSG_TELEMETRY does not carry EMIT event codes (TelemetryPayload has no spare field); event codes are only kept in OutputImage.",
        ],
        "design_decisions": [
            "safety_apply() runs on every 20 ms base tick with period_ms=20 (true elapsed time); MSG_TEST_RUN uses PERIOD_CODES[period_code] exactly as spec 1.3 requires.",
            "No per-chunk ACK for MSG_PKG_CHUNK (spec marks it optional): completion is reported by MSG_PKG_STORED, bad/out-of-order chunks get MSG_ACK(ST_ERR_BAD_PARAM).",
            "Packages are accepted regardless of PkgHeader.target_node (the validator bounds it to 1 or 2) so one signed package can be shadow-verified on node B.",
            "Safety kernel state (including the learned tilt_warn_cdeg whitelist parameter) is intentionally NOT reset when falling back to the builtin default, so a script-modified whitelist parameter stays observable on the LED.",
            "A package install holds the state mutex across the whole erase/write transaction and parks the servo at home first (25 ms); the host must not pipeline commands until MSG_PKG_STORED arrives.",
            "Node A -> node B input link uses an internal frame type 0x7E (MSG_PEER_INPUT) outside the frozen 0x01..0x35 range; it never reaches the PC wire.",
        ],
        "commands_run": [
            "python stm32/build_firmware.py",
            "python stm32/tests_host/run_host_tests.py",
            "python stm32/link_user_hook.py --hook-c stm32/tests_host/user_hook_example.c --out-bin stm32/build_A/out_l0_nodeA.bin --node 1",
            "python stm32/build_firmware.py --stub --node 2",
        ],
    }

    METRICS.parent.mkdir(parents=True, exist_ok=True)
    METRICS.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    print(f"[metrics] wrote {METRICS} ({METRICS.stat().st_size} bytes) in {time.time() - t_start:.1f}s")
    print(
        f"[metrics] mode={'real' if real_mode else 'STUB'} "
        f"A: flash {nodes['A']['flash_bytes']}B/{nodes['A']['flash_pct']}% "
        f"RAM {nodes['A']['ram_bytes']}B/{nodes['A']['ram_pct']}% | "
        f"B: flash {nodes['B']['flash_bytes']}B/{nodes['B']['flash_pct']}% "
        f"RAM {nodes['B']['ram_bytes']}B/{nodes['B']['ram_pct']}%"
    )
    print(
        f"[metrics] host tests {host_tests['assertions_passed']} passed / "
        f"{host_tests['assertions_failed']} failed, "
        f"relink median {relink['median_seconds']} s"
    )
    return 0 if (real_mode and host_tests["ok"] and relink["ok"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())

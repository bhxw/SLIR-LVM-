#!/usr/bin/env python3
"""Resume deferred hardware acceptance items once hardware is connected.

Behavior when hardware is NOT connected:
  Prints exact missing conditions and wiring checklist, exits with code 0 gracefully
  (deferred items do not crash the build or block the active goal).

Usage:
  python trustlogic/tools/resume_deferred.py --list
  python trustlogic/tools/resume_deferred.py --item voice_i2s_front [--check-only]
"""
from __future__ import annotations

import argparse
import json
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CFG_PATH = ROOT / "config" / "deferred_items.json"
METRICS_PATH = ROOT / "artifacts" / "metrics" / "deferred_resume_last.json"


def load_cfg() -> dict:
    return json.loads(CFG_PATH.read_text(encoding="utf-8"))


def check_i2s_audio_presence_hint() -> tuple[bool, str]:
    """Cannot electrically sense an INMP441 over bridge without user confirmation.

    For I2S, report bridge presence via COM handshake helper if pyserial is installed,
    and ask user to run interactive confirmation before writing mic config.
    """
    try:
        from esp_bridge import BridgeClient  # noqa: F401
        return True, "esp_bridge client available; user wiring confirmation required"
    except Exception as exc:  # pragma: no cover
        return False, f"bridge client unavailable: {exc}"


def check_imx6ull_network(host: str, port: int = 22, timeout: float = 2.0) -> tuple[bool, str]:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, f"{host}:{port} reachable"
    except OSError as exc:
        return False, f"{host}:{port} not reachable: {exc}"


def write_report(payload: dict) -> None:
    METRICS_PATH.parent.mkdir(parents=True, exist_ok=True)
    METRICS_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--item", type=str, default="")
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--imx-host", type=str, default="192.168.137.2")
    parser.add_argument("--confirm-wired", action="store_true",
                        help="User confirms physical wiring is done (required before powering tests)")
    args = parser.parse_args()

    cfg = load_cfg()
    items = {it["id"]: it for it in cfg["items"]}

    if args.list or not args.item:
        print("Deferred hardware items:")
        for k, it in items.items():
            print(f"  - {k}: {it['title']} [{it['status']}]")
        return 0

    if args.item not in items:
        print(f"Unknown item: {args.item}. Use --list to see valid IDs.")
        return 2

    it = items[args.item]
    report = {
        "item": args.item,
        "title": it["title"],
        "physical_setup": it["physical_setup"],
        "resumed_now": False,
        "reason": "",
    }

    print(f"== Deferred item: {it['id']} — {it['title']} ==")
    if not args.confirm_wired:
        print("当前仍处于备案状态（未收到 --confirm-wired 实物接线确认）。")
        print("未接入原因：", it["missing_condition"])
        print("已完成替代验证：")
        for line in it["completed_now"]:
            print("  -", line)
        print("后续恢复前请完成以下物理接线/供电：")
        for line in it["physical_setup"]:
            print("  [ ]", line)
        report["reason"] = "awaiting physical wiring; user must pass --confirm-wired after checklist"
        write_report(report)
        return 0

    # User confirmed wiring — run non-destructive presence checks first.
    if args.item == "imx6ull_hmi":
        ok, msg = check_imx6ull_network(args.imx_host)
        report["reason"] = msg
        print("SSH 连通性检查：", msg)
        if not ok:
            report["reason"] += " (still deferred; check cable/IP/power)"
            write_report(report)
            return 0
        print("i.MX6ULL SSH 端口可达。请使用 tools/deploy_edge.py 上传已交叉编译的 Go 二进制并做屏幕/触摸验证。")
        # Deployment is executed by deploy_edge.py after ssh credentials supplied.
        report["resumed_now"] = False
        report["reason"] = "network reachable; run paramiko deployment with credentials"
    elif args.item == "voice_i2s_front":
        print("已收到接线确认。将通过 ESP32 bridge 发送 BR_AUDIO_CTRL cmd=1 做短时采麦电平与帧率检测（由 root/硬件联调脚本执行）。")
        report["resumed_now"] = False
        report["reason"] = "ready for bridge audio capture test (execute via hardware session with COM lock)"
    elif args.item == "sg90_actuator":
        print("已收到接线确认。请先确认 SG90 使用独立 5V 供电且共地，随后启用舵机小角度往复测试。")
        report["resumed_now"] = False
        report["reason"] = "ready for bounded servo actuation test via bridge"
    else:
        report["reason"] = "P2 optional item requires explicit scheduling"

    write_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

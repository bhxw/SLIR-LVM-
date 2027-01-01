#!/usr/bin/env python3
"""Generate bridge_fw/main/board_pins_gen.h from trustlogic/config/board_pins.json.

board_pins.json is the ONLY source of truth for pin numbers (frozen by the project
plan).  If the user changes a GPIO in that file, re-run this script:

    python trustlogic/esp32/gen_pins_header.py

The script never modifies board_pins.json (it is read-only for this module).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
TRUSTLOGIC = HERE.parent
CONFIG_JSON = TRUSTLOGIC / "config" / "board_pins.json"
OUT_HEADER = HERE / "bridge_fw" / "main" / "board_pins_gen.h"

# (json key inside "esp32", C macro suffix)
PIN_KEYS = [
    ("bridge_uart_num", "BRIDGE_UART_NUM"),
    ("bridge_tx_gpio", "BRIDGE_UART_TX_GPIO"),
    ("bridge_rx_gpio", "BRIDGE_UART_RX_GPIO"),
    ("uart_a_num", "UART_A_NUM"),
    ("uart_a_tx_gpio", "UART_A_TX_GPIO"),
    ("uart_a_rx_gpio", "UART_A_RX_GPIO"),
    ("boot0_a_gpio", "BOOT0_A_GPIO"),
    ("nrst_a_gpio", "NRST_A_GPIO"),
    ("uart_b_num", "UART_B_NUM"),
    ("uart_b_tx_gpio", "UART_B_TX_GPIO"),
    ("uart_b_rx_gpio", "UART_B_RX_GPIO"),
    ("boot0_b_gpio", "BOOT0_B_GPIO"),
    ("nrst_b_gpio", "NRST_B_GPIO"),
    ("i2s_mic_ws", "I2S_MIC_WS_GPIO"),
    ("i2s_mic_sck", "I2S_MIC_SCK_GPIO"),
    ("i2s_mic_din", "I2S_MIC_DIN_GPIO"),
    ("i2s_spk_dout", "I2S_SPK_DOUT_GPIO"),
    ("i2s_spk_bclk", "I2S_SPK_BCLK_GPIO"),
    ("i2s_spk_lrck", "I2S_SPK_LRCK_GPIO"),
    ("ptt_button_gpio", "PTT_BUTTON_GPIO"),
]

BAUD_KEYS = [
    ("bridge_boot_baud", "BAUD_BRIDGE_BOOT"),
    ("bridge_fast_baud", "BAUD_BRIDGE_FAST"),
    ("app_uart_baud", "BAUD_APP_UART"),
    ("an3155_baud", "BAUD_AN3155"),
]


def generate(cfg: dict, src_label: str) -> str:
    esp = cfg["esp32"]
    baud = cfg["baud"]
    missing = [k for k, _ in PIN_KEYS if k not in esp] + [k for k, _ in BAUD_KEYS if k not in baud]
    if missing:
        raise SystemExit(f"board_pins.json missing keys: {missing}")

    lines = [
        "/* AUTO-GENERATED FILE - DO NOT EDIT MANUALLY.",
        f" * Source of truth : {src_label}",
        " * Regenerate with : python trustlogic/esp32/gen_pins_header.py",
        " */",
        "#ifndef BOARD_PINS_GEN_H",
        "#define BOARD_PINS_GEN_H",
        "",
        "/* Bridge UART (UART0, CH343 Type-C to PC) */",
    ]
    for key, macro in PIN_KEYS:
        val = int(esp[key])
        lines.append(f"#define BOARD_{macro} {val}")
        if key.endswith("_gpio"):
            lines.append(f"#define BOARD_{macro}_VALID 1")
    lines.append("")
    lines.append("/* UART baud rates (frozen plan) */")
    for key, macro in BAUD_KEYS:
        lines.append(f"#define BOARD_{macro} {int(baud[key])}u")
    lines += [
        "",
        "#endif /* BOARD_PINS_GEN_H */",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true",
                    help="do not write; exit 1 if the header is missing or out of date")
    ap.add_argument("--config", default=str(CONFIG_JSON))
    ap.add_argument("--out", default=str(OUT_HEADER))
    args = ap.parse_args(argv)

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        raise SystemExit(f"config not found: {cfg_path}")
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    text = generate(cfg, cfg_path.name)

    out = Path(args.out)
    if args.check:
        if not out.exists():
            print(f"FAIL: {out} missing")
            return 1
        if out.read_text(encoding="utf-8") != text:
            print(f"FAIL: {out} is stale, re-run gen_pins_header.py")
            return 1
        print(f"OK: {out} up to date")
        return 0

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(f"wrote {out} ({len(text)} bytes) from {cfg_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

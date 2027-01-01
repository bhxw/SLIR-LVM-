#!/usr/bin/env python3
"""Static, hardware-free self check for the TrustLogic ESP32-S3 bridge firmware.

This script never opens a serial port and never calls esptool/idf.py flash: it
only reads source files and the build output.  It is the automated half of the
"trusted delivery" audit:

  * AN3155 command whitelist is the only command emitter
  * no protection/unlock opcodes anywhere in the programmer source
  * erase range is hard-clamped to APP_LAST_PAGE (never pages 60..63)
  * shared COBS/CRC16 sources are compiled in place (not copied/forked)
  * partition table covers exactly 16 MB and the app slot is 4 MB
  * the freshly built .bin exists, looks like an ESP-IDF app and fits the slot
  * no script in this directory can flash or open a COM port

Usage:
    python trustlogic/esp32/selfcheck_static.py
    python trustlogic/esp32/selfcheck_static.py --write-metrics \
        --metrics trustlogic/artifacts/metrics/esp32_bridge_build.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
TRUSTLOGIC = HERE.parent
FW = HERE / "bridge_fw"
MAIN = FW / "main"

AN3155_C = MAIN / "an3155.c"
AN3155_H = MAIN / "an3155.h"
BRIDGE_PROTO_C = MAIN / "bridge_proto.c"
BRIDGE_PROTO_H = MAIN / "bridge_proto.h"
BRIDGE_CORE_C = MAIN / "bridge_core.c"
SHA_C = MAIN / "sha256_mini.c"
MAIN_CMAKE = MAIN / "CMakeLists.txt"
PARTITIONS = FW / "partitions.csv"
SDKCONFIG_DEFAULTS = FW / "sdkconfig.defaults"
PINS_HEADER = MAIN / "board_pins_gen.h"
PINS_SCRIPT = HERE / "gen_pins_header.py"
BIN_NAME = "trustlogic_bridge.bin"
BUILD_DIR = FW / "build"
APP_PARTITION_SIZE = 0x400000  # 4194304, ota_0/ota_1 slot size
FLASH_TOTAL = 0x1000000        # 16 MB
APP_LAST_PAGE = 59

# Protection / unlock / mass-erase style opcodes that must never appear in the
# programmer source.  Any occurrence is a hard failure.
FORBIDDEN_OPCODES = ["0x82", "0x83", "0x92", "0x93", "0x63", "0x64", "0x73", "0x74"]

# Commands the AN3155 module is allowed to know about (must be in the switch).
REQUIRED_WHITELIST = ["0x00", "0x01", "0x02", "0x11", "0x21", "0x31", "0x43", "0x44"]

# Patterns that would mean some script in this tree can touch hardware.
HARDWARE_DANGER_PATTERNS = [
    r"idf\.py\s+flash",
    r"esptool(\.py)?\s+(write_flash|erase_flash|run|write_mem)",
    r"openocd",
    r"serial\.Serial\s*\(",
    r"ser\.open\s*\(",
    r"\bCOM\d+",
    r"miniterm",
]


@dataclass
class Result:
    name: str
    ok: bool
    detail: str = ""

    def as_dict(self) -> dict:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


@dataclass
class Checker:
    results: list[Result] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.results.append(Result(name, bool(ok), detail))
        return ok

    @property
    def passed(self) -> bool:
        return all(r.ok for r in self.results)


def read(path: Path) -> str:
    """Read a text file tolerating UTF-8 (with/without BOM) and UTF-16 logs."""
    raw = path.read_bytes()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    return raw.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------

def check_pins_header(c: Checker) -> None:
    if not PINS_HEADER.exists():
        c.check("pins_header_generated", False, f"{PINS_HEADER} missing")
        return
    try:
        proc = subprocess.run(
            [sys.executable, str(PINS_SCRIPT), "--check"],
            capture_output=True, text=True, timeout=120,
        )
        c.check("pins_header_in_sync_with_board_pins_json", proc.returncode == 0,
                (proc.stdout + proc.stderr).strip()[:300])
    except Exception as exc:  # pragma: no cover - defensive
        c.check("pins_header_in_sync_with_board_pins_json", False, repr(exc))

    text = read(PINS_HEADER)
    need = ["BOARD_BRIDGE_UART_TX_GPIO", "BOARD_UART_A_TX_GPIO", "BOARD_BOOT0_A_GPIO",
            "BOARD_NRST_B_GPIO", "BOARD_I2S_MIC_WS_GPIO", "BOARD_I2S_SPK_DOUT_GPIO",
            "BOARD_BAUD_APP_UART", "BOARD_BAUD_AN3155"]
    missing = [n for n in need if n not in text]
    c.check("pins_header_has_required_macros", not missing, f"missing={missing}")


def check_partitions(c: Checker) -> None:
    if not PARTITIONS.exists():
        c.check("partition_layout_16mb", False, "partitions.csv missing")
        return
    rows = []
    for line in read(PARTITIONS).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        try:
            rows.append((parts[0], parts[1], parts[2], int(parts[3], 0), int(parts[4], 0)))
        except ValueError:
            c.check("partition_layout_16mb", False, f"bad row: {line}")
            return
    problems = []
    if len(rows) != 6:
        problems.append(f"expected 6 partitions, got {len(rows)}")
    expected = {
        "nvs": (0x9000, 0x6000),
        "phy_init": (0xF000, 0x1000),
        "ota_data": (0x10000, 0x2000),
        "ota_0": (0x20000, APP_PARTITION_SIZE),
        "ota_1": (0x420000, APP_PARTITION_SIZE),
        "storage": (0x820000, 0x7E0000),
    }
    for name, typ, sub, off, size in rows:
        if name not in expected:
            problems.append(f"unexpected partition {name}")
            continue
        eo, es = expected[name]
        if off != eo or size != es:
            problems.append(f"{name}: offset/size {off:#x}/{size:#x} != {eo:#x}/{es:#x}")
        if off % 0x1000:
            problems.append(f"{name}: offset {off:#x} not 4K aligned")
        if off + size > FLASH_TOTAL:
            problems.append(f"{name}: overflows 16MB flash")
    for name, typ, sub, off, size in rows:
        if name in ("ota_0", "ota_1") and size != APP_PARTITION_SIZE:
            problems.append(f"{name} app slot must be {APP_PARTITION_SIZE}")
    end = max((off + size for _, _, _, off, size in rows), default=0)
    if end != FLASH_TOTAL:
        problems.append(f"partition table ends at {end:#x}, expected {FLASH_TOTAL:#x}")
    c.check("partition_layout_16mb", not problems,
            "; ".join(problems) if problems else "6 partitions, ends at 0x1000000")


def check_sdkconfig(c: Checker) -> None:
    text = read(SDKCONFIG_DEFAULTS) if SDKCONFIG_DEFAULTS.exists() else ""
    problems = []
    if "CONFIG_ESPTOOLPY_FLASHSIZE_16MB=y" not in text:
        problems.append("16MB flash size not selected")
    if "CONFIG_SPIRAM=n" not in text:
        problems.append("PSRAM must stay disabled")
    if "CONFIG_PARTITION_TABLE_CUSTOM_FILENAME" not in text:
        problems.append("custom partition table not configured")
    c.check("sdkconfig_16mb_no_psram", not problems, "; ".join(problems))


def check_shared_proto(c: Checker) -> None:
    cmake = read(MAIN_CMAKE) if MAIN_CMAKE.exists() else ""
    problems = []
    if "runtime_c/proto/cobs.c" not in cmake:
        problems.append("runtime_c/proto/cobs.c not compiled in place")
    if "runtime_c/proto/crc16.c" not in cmake:
        problems.append("runtime_c/proto/crc16.c not compiled in place")
    for stray in ("cobs.c", "crc16.c"):
        if (MAIN / stray).exists():
            problems.append(f"local fork present: main/{stray}")
    for name in ("cobs.c", "crc16.c", "proto.h"):
        if not (TRUSTLOGIC / "runtime_c" / "proto" / name).exists():
            problems.append(f"missing shared source {name}")
    c.check("shared_cobs_crc16_compiled_in_place", not problems, "; ".join(problems))


def _function_body(text: str, signature_re: str) -> str:
    m = re.search(signature_re, text)
    if not m:
        return ""
    start = m.start()
    depth = 0
    i = text.find("{", start)
    if i < 0:
        return ""
    body_start = i
    for j in range(i, len(text)):
        if text[j] == "{":
            depth += 1
        elif text[j] == "}":
            depth -= 1
            if depth == 0:
                return text[body_start:j + 1]
    return ""


def check_an3155_whitelist(c: Checker) -> None:
    if not AN3155_C.exists():
        c.check("an3155_command_whitelist", False, "an3155.c missing")
        return
    text = read(AN3155_C)
    body = _function_body(text, r"static\s+int\s+an3155_send_cmd\s*\(")
    problems = []
    if not body:
        problems.append("an3155_send_cmd() not found")
    else:
        if "switch (cmd)" not in body:
            problems.append("no switch(cmd) whitelist")
        for lit in REQUIRED_WHITELIST:
            if f"case {lit}" not in body:
                problems.append(f"missing case {lit}")
        if "default:" not in body:
            problems.append("no default branch")
        if "AN_ERR_FORBIDDEN" not in body:
            problems.append("default branch does not reject with AN_ERR_FORBIDDEN")
        cases = re.findall(r"case\s+(0x[0-9A-Fa-f]{2})", body)
        extra = [x for x in cases if x.lower() not in [y.lower() for y in REQUIRED_WHITELIST]]
        if extra:
            problems.append(f"unexpected command cases: {extra}")
    c.check("an3155_command_whitelist", not problems, "; ".join(problems))


def check_an3155_forbidden(c: Checker) -> None:
    problems = []
    for path in (AN3155_C, AN3155_H):
        if not path.exists():
            problems.append(f"{path.name} missing")
            continue
        text = read(path).lower()
        for op in FORBIDDEN_OPCODES:
            if op in text:
                problems.append(f"{path.name} contains forbidden opcode {op}")
    # RDP/AF references: the module must document the policy, not implement it.
    text = read(AN3155_C) if AN3155_C.exists() else ""
    if "permanently forbidden" not in text:
        problems.append("safety policy comment missing")
    c.check("an3155_no_protection_opcodes", not problems, "; ".join(problems))


def check_an3155_single_emitter(c: Checker) -> None:
    problems = []
    text = read(AN3155_C) if AN3155_C.exists() else ""
    n_write = text.count("uart_write_bytes")
    if n_write != 1:
        problems.append(f"expected exactly 1 uart_write_bytes (in an_write), found {n_write}")
    # The only raw byte emitter must be an_write(), used by an3155_send_cmd().
    if not re.search(r"static\s+int\s+an_write\s*\(", text):
        problems.append("an_write() helper missing")
    # AN3155 protocol frames a command as the 2-byte pair [CMD, CMD^0xFF] via an_write();
    # accept either the 2-byte pair array form or a single-byte wrapper, both inside an3155_send_cmd().
    m_send = re.search(r"static\s+int\s+an3155_send_cmd\s*\([^)]*\)\s*\{(.*?)\n\}", text, re.S)
    body_send = m_send.group(1) if m_send else ""
    if not re.search(r"return\s+an_write\s*\(\s*p\s*,\s*pair\s*,\s*sizeof\s*\(\s*pair\s*\)\s*\)", body_send) \
            and "return an_write(p, &b, 1);" not in body_send:
        problems.append("an3155_send_cmd does not route through an_write()")
    c.check("an3155_single_command_emitter", not problems, "; ".join(problems))


def check_an3155_erase_clamp(c: Checker) -> None:
    text = read(AN3155_C) if AN3155_C.exists() else ""
    problems = []
    if "APP_LAST_PAGE" not in text:
        problems.append("APP_LAST_PAGE not referenced")
    clamp_re = r"if\s*\(\s*last_page\s*>\s*\(uint32_t\)\s*APP_LAST_PAGE\s*\)"
    if not re.search(clamp_re, text):
        problems.append("explicit last_page clamp to APP_LAST_PAGE missing")
    if not re.search(r"last_page\s*=\s*\(uint32_t\)\s*APP_LAST_PAGE\s*;", text):
        problems.append("clamp assignment to APP_LAST_PAGE missing")
    # Guard inside the erase command itself.
    body = _function_body(text, r"static\s+int\s+an_cmd_erase\s*\(")
    if "APP_LAST_PAGE" not in body:
        problems.append("an_cmd_erase() does not re-check APP_LAST_PAGE")
    if "AN_ERR_FORBIDDEN" not in body:
        problems.append("an_cmd_erase() has no forbidden-range rejection")
    # No hard-coded script-slot page (60..63) anywhere.
    for page in (60, 61, 62, 63):
        if re.search(rf"page\s*=\s*{page}\b", text):
            problems.append(f"hard-coded page {page} found")
    if "APP_MAX_BYTES" not in text:
        problems.append("APP_MAX_BYTES size guard missing")
    c.check("an3155_erase_clamped_to_app_pages", not problems, "; ".join(problems))


def check_an3155_timing(c: Checker) -> None:
    text = read(AN3155_C) if AN3155_C.exists() else ""
    problems = []
    if "#define AN_RETRY_SYNC 5" not in text:
        problems.append("sync retry count != 5")
    if "AN_TIMEOUT_SYNC_MS 500u" not in text:
        problems.append("sync ack timeout != 500 ms")
    if "AN_TIMEOUT_ERASE_MS 15000u" not in text:
        problems.append("erase timeout != 15 s")
    if "AN_TIMEOUT_WRITE_MS 2000u" not in text:
        problems.append("write block timeout != 2 s")
    m = re.search(r"#define\s+AN_ERASE_BATCH\s+(\d+)u", text)
    if not m:
        problems.append("AN_ERASE_BATCH not defined")
    elif int(m.group(1)) > 32:
        problems.append(f"erase batch {m.group(1)} > 32 pages")
    m = re.search(r"#define\s+AN_BOOT_CHECK_MS\s+(\d+)u", text)
    if not m or int(m.group(1)) > 10000:
        problems.append("boot check timeout missing or > 10 s")
    for needed in ("UART_PARITY_EVEN", "UART_PARITY_DISABLE", "0x7F", "0x79", "0x1F", "0x76"):
        if needed not in text:
            problems.append(f"missing {needed}")
    if "0x0410" not in text:
        problems.append("expected STM32 PID 0x0410 check missing")
    c.check("an3155_protocol_timing_and_pid", not problems, "; ".join(problems))


def check_an3155_restore(c: Checker) -> None:
    text = read(AN3155_C) if AN3155_C.exists() else ""
    problems = []
    if text.count("an3155_restore_app_mode(p);") < 2:
        problems.append("flash paths do not restore application mode")
    if "uart_set_parity((uart_port_t)p->uart_num, UART_PARITY_DISABLE)" not in text:
        problems.append("8N1 restore missing")
    if "uart_set_baudrate((uart_port_t)p->uart_num, p->app_baud)" not in text:
        problems.append("application baud restore missing")
    c.check("an3155_restores_app_uart", not problems, "; ".join(problems))


def check_frame_codec(c: Checker) -> None:
    problems = []
    h = read(BRIDGE_PROTO_H) if BRIDGE_PROTO_H.exists() else ""
    c_text = read(BRIDGE_PROTO_C) if BRIDGE_PROTO_C.exists() else ""
    if "TL_FRAME_BYTE0 0x54u" not in h or "TL_FRAME_BYTE1 0x4Cu" not in h:
        problems.append("inner frame magic 'TL' missing")
    if "TL_MAX_PAYLOAD 512u" not in h:
        problems.append("inner payload limit != 512")
    for fn in ("tl_parser_push", "tl_build_wire", "tl_rewire_inner", "tl_tx_ack",
               "tl_tx_forward_inner"):
        if fn not in c_text:
            problems.append(f"{fn} missing")
    if "crc16_ccitt_false" not in c_text:
        problems.append("shared crc16 not used")
    if "cobs_encode" not in c_text or "cobs_decode" not in c_text:
        problems.append("shared cobs not used")
    # ACK payload layout [ack_type, seq lo, seq hi, status]
    if "p[0] = msg_type;" not in c_text or "p[3] = status;" not in c_text:
        problems.append("frozen MSG_ACK 4-byte layout missing")
    c.check("inner_frame_codec_matches_frozen_spec", not problems, "; ".join(problems))


def check_result_struct(c: Checker) -> None:
    core = read(BRIDGE_CORE_C) if BRIDGE_CORE_C.exists() else ""
    abi = TRUSTLOGIC / "runtime_c" / "include" / "safevm_abi.h"
    problems = []
    if "BrFlashResult" not in core:
        problems.append("BrFlashResult not used")
    for fname in ("sync_ms", "erase_ms", "write_ms", "verify_ms", "boot_check_ms",
                  "total_ms", "rollback_done", "stage_done"):
        if fname not in core:
            problems.append(f"BrFlashResult.{fname} not filled")
    if "BR_FLASH_PROGRESS" not in core or "BR_FLASH_RESULT" not in core:
        problems.append("progress/result frames missing")
    if "rollback" not in core.lower():
        problems.append("no rollback path")
    if abi.exists():
        atext = read(abi)
        if "SVM_STATIC_ASSERT(sizeof(BrFlashResult) == 32" not in atext:
            problems.append("ABI no longer asserts BrFlashResult == 32 B")
    c.check("flash_result_32b_and_rollback", not problems, "; ".join(problems))


def check_no_hardware_access(c: Checker) -> None:
    problems = []
    self_path = Path(__file__).resolve()
    for path in sorted(HERE.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in (".py", ".bat", ".cmd", ".ps1", ".sh"):
            continue
        if path.resolve() == self_path:
            continue  # this audit script lists the patterns it forbids
        text = read(path)
        for pat in HARDWARE_DANGER_PATTERNS:
            for m in re.finditer(pat, text, flags=re.IGNORECASE):
                problems.append(f"{path.relative_to(HERE)}: '{m.group(0)}'")
    c.check("no_flash_or_serial_access_in_scripts", not problems, "; ".join(problems[:6]))


def check_binary(c: Checker) -> dict:
    bin_path = BUILD_DIR / BIN_NAME
    info: dict = {"bin_path": str(bin_path), "bin_exists": bin_path.exists()}
    if not bin_path.exists():
        c.check("firmware_bin_built", False, f"{bin_path} missing")
        return info
    data = bin_path.read_bytes()
    info["bin_size"] = len(data)
    info["bin_sha256"] = hashlib.sha256(data).hexdigest()
    problems = []
    if len(data) == 0:
        problems.append("empty binary")
    if len(data) > APP_PARTITION_SIZE:
        problems.append(f"{len(data)} B does not fit the 4 MB app slot")
    if data[0] != 0xE9:
        problems.append(f"bad ESP image magic {data[0]:#x} (want 0xE9)")
    # ESP-IDF app descriptor magic 0xABCD5432 (LE) lives in the first segment's
    # rodata; the segment start varies with the number of segments, so search a
    # generous window instead of a fixed offset.
    if data.find(b"\x32\x54\xcd\xab", 0, 2048) < 0:
        problems.append("ESP-IDF app descriptor magic 0xABCD5432 not found")
    c.check("firmware_bin_built", not problems, "; ".join(problems) if problems
            else f"{len(data)} B (< {APP_PARTITION_SIZE} B app slot)")
    return info


def check_build_log(c: Checker) -> dict:
    log_path = HERE / "build_log.txt"
    info: dict = {}
    if not log_path.exists():
        return info
    text = read(log_path)
    tail = text[-4000:]
    info["build_log_tail"] = tail
    ok = ("Project build complete" in text) or ("Build complete" in text)
    c.check("build_log_reports_success", ok,
            "build log tail has no completion marker" if not ok else "build complete")
    return info


def check_sha256(c: Checker) -> None:
    problems = []
    if not SHA_C.exists():
        c.check("sha256_self_contained", False, "sha256_mini.c missing")
        return
    text = read(SHA_C)
    for vec in ("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
                "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"):
        if vec not in text:
            problems.append("NIST vector missing")
    if "sha256_self_test" not in text:
        problems.append("no runtime self test")
    for hdr in ("mbedtls/sha256.h", "esp_sha"):
        for f in (SHA_C, BRIDGE_CORE_C):
            if f.exists() and hdr in read(f):
                problems.append(f"{f.name} depends on {hdr}")
    c.check("sha256_self_contained", not problems, "; ".join(problems))


def check_effective_sdkconfig(c: Checker) -> None:
    """The *generated* sdkconfig must match the defaults we asked for."""
    path = FW / "sdkconfig"
    if not path.exists():
        c.check("effective_sdkconfig_applied", False, "sdkconfig not generated yet")
        return
    text = read(path)
    problems = []
    if 'CONFIG_ESPTOOLPY_FLASHSIZE="16MB"' not in text:
        problems.append("effective flash size is not 16MB")
    if re.search(r"^CONFIG_SPIRAM=y", text, re.M):
        problems.append("PSRAM got enabled (must stay off)")
    if "CONFIG_PARTITION_TABLE_CUSTOM=y" not in text:
        problems.append("custom partition table not active")
    m = re.search(r"^CONFIG_PARTITION_TABLE_CUSTOM_FILENAME=\"(.+)\"", text, re.M)
    if not m or m.group(1) != "partitions.csv":
        problems.append("custom partition csv filename not applied")
    c.check("effective_sdkconfig_applied", not problems, "; ".join(problems))


def check_host_codec(c: Checker) -> None:
    """Compile the real codec on the host and diff it against the Python oracle."""
    runner = HERE / "host_test" / "run_host_tests.py"
    if not runner.exists():
        c.check("host_codec_matches_python_reference", False, "host_test runner missing")
        return
    try:
        proc = subprocess.run([sys.executable, str(runner), "--quiet"],
                              capture_output=True, text=True, timeout=300,
                              cwd=str(TRUSTLOGIC),
                              env={**__import__("os").environ,
                                   "PYTHONDONTWRITEBYTECODE": "1"})
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        c.check("host_codec_matches_python_reference", proc.returncode == 0,
                (out or err)[:400] or f"exit {proc.returncode}")
    except Exception as exc:  # pragma: no cover - defensive
        c.check("host_codec_matches_python_reference", False, repr(exc))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run_checks() -> tuple[Checker, dict]:
    c = Checker()
    info: dict = {}
    check_pins_header(c)
    check_partitions(c)
    check_sdkconfig(c)
    check_shared_proto(c)
    check_an3155_whitelist(c)
    check_an3155_forbidden(c)
    check_an3155_single_emitter(c)
    check_an3155_erase_clamp(c)
    check_an3155_timing(c)
    check_an3155_restore(c)
    check_frame_codec(c)
    check_result_struct(c)
    check_sha256(c)
    check_no_hardware_access(c)
    check_effective_sdkconfig(c)
    check_host_codec(c)
    info.update(check_binary(c))
    info.update(check_build_log(c))
    return c, info


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--write-metrics", action="store_true")
    ap.add_argument("--metrics", default=str(
        TRUSTLOGIC / "artifacts" / "metrics" / "esp32_bridge_build.json"))
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    checker, info = run_checks()
    if not args.quiet:
        for r in checker.results:
            mark = "PASS" if r.ok else "FAIL"
            print(f"[{mark}] {r.name}" + (f"  ({r.detail})" if r.detail and not r.ok else ""))
        print(f"\n{sum(1 for r in checker.results if r.ok)}/{len(checker.results)} checks passed")

    if args.write_metrics:
        metrics_path = Path(args.metrics)
        metrics_path.parent.mkdir(parents=True, exist_ok=True)
        by_name = {r.name: r.ok for r in checker.results}
        build_ok = bool(by_name.get("firmware_bin_built", False) and
                        by_name.get("build_log_reports_success", False))
        payload = {
            "build_ok": build_ok,
            "bin_path": info.get("bin_path", str(BUILD_DIR / BIN_NAME)).replace("\\", "/"),
            "bin_size": info.get("bin_size", 0),
            "bin_sha256": info.get("bin_sha256", ""),
            "app_partition_size": APP_PARTITION_SIZE,
            "flash_total_bytes": FLASH_TOTAL,
            "target": "esp32s3",
            "idf_version": "6.0.3",
            "static_checks_passed": checker.passed,
            "host_codec_test_passed": by_name.get(
                "host_codec_matches_python_reference", False),
            "host_codec_test_detail": next(
                (r.detail for r in checker.results
                 if r.name == "host_codec_matches_python_reference"), ""),
            "static_checks": [r.as_dict() for r in checker.results],
            "build_log_tail": info.get("build_log_tail", ""),
        }
        metrics_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                                encoding="utf-8")
        if not args.quiet:
            print(f"metrics written: {metrics_path}")

    return 0 if checker.passed else 1


if __name__ == "__main__":
    sys.exit(main())

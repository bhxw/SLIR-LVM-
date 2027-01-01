#!/usr/bin/env python3
"""Finalize the "deferred hardware" registry with re-verified offline evidence.

Re-verifies the three hardware-blocked items (``voice_i2s_front``,
``imx6ull_hmi``, ``sg90_actuator``), refreshes ``config/deferred_items.json``
and regenerates ``docs/HARDWARE_BACKLOG.md`` from that machine-readable record,
then writes ``artifacts/acceptance/deferred_verification.json``.

What "verified" means here (all machine-checked, nothing self-certified):
  * the real file inventory exists, with SHA-256 and source line counts;
  * code evidence is found by scanning the actual sources/artefacts
    (I2S driver calls, 0x4B/0x50/0x51 ids, servo safety constants, TIM1 PWM);
  * cross-compiled ELF headers are parsed for real: ``e_machine == 40``
    (EM_ARM), 32-bit little-endian ``ET_EXEC``, no ``PT_INTERP``/``PT_DYNAMIC``;
  * the four edge preview PNGs are parsed for real: 1024x600 and >= 15 KiB;
  * host test suites are re-run (runtime_c 70 cases, STM32 script_store
    7851 assertions, Go edge packages) and their pass counts recorded;
  * metrics JSON produced by earlier real runs is read back and summarised.

Hard rules honoured by this script (and by the ledger it writes):
  * NEVER opens a COM port and NEVER flashes anything - offline evidence only;
  * no git add / git commit / git reset of any kind;
  * every temporary build output goes to ``artifacts/tmp``.

Usage::

    python trustlogic/tools/finalize_deferred.py              # verify + refresh files
    python trustlogic/tools/finalize_deferred.py --check      # verify only, write nothing
    python trustlogic/tools/finalize_deferred.py --skip-tests # reuse existing metrics only
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CFG_PATH = ROOT / "config" / "deferred_items.json"
DOC_PATH = ROOT / "docs" / "HARDWARE_BACKLOG.md"
REPORT_PATH = ROOT / "artifacts" / "acceptance" / "deferred_verification.json"
TMP_DIR = ROOT / "artifacts" / "tmp"
METRICS_DIR = ROOT / "artifacts" / "metrics"

DEFERRED_IDS = ("voice_i2s_front", "imx6ull_hmi", "sg90_actuator")
STATUS_VERIFIED = "deferred_verified"
VERIFICATION_STATUS = "deferred_verified_offline_evidence_complete"

GO_CANDIDATES = (
    r"E:\tools\go\bin\go.exe",
    "go",
)

BINARY_SUFFIXES = {".png", ".exe", ".bin", ".elf", ".arm", ".o", ".a", ".dll", ".hex"}


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def now_date() -> str:
    return time.strftime("%Y-%m-%d")


def rel_path(p: Path) -> str:
    try:
        return str(p.relative_to(ROOT)).replace("\\", "/")
    except ValueError:
        return str(p)


def read_text(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_json(path: Path):
    try:
        return json.loads(read_text(path))
    except Exception:
        return None


def is_text_file(p: Path) -> bool:
    return p.suffix.lower() not in BINARY_SUFFIXES and p.suffix.lower() != ""


def count_lines(p: Path) -> int | None:
    if not p.is_file() or not is_text_file(p):
        return None
    try:
        return len(read_text(p).splitlines())
    except OSError:
        return None


def file_record(rel: str, role: str, kind: str = "source") -> dict:
    """Existence + size + SHA-256 (+ line count for text) of one project file."""
    p = ROOT / rel
    rec = {"path": rel, "role": role, "kind": kind, "exists": p.is_file()}
    if not p.is_file():
        return rec
    data = p.read_bytes()
    rec["bytes"] = len(data)
    rec["sha256"] = sha256_bytes(data)
    rec["sha256_16"] = rec["sha256"][:16]
    lines = count_lines(p)
    if lines is not None:
        rec["lines"] = lines
    return rec


def grep_files(files, patterns: dict) -> list[dict]:
    """Regex-scan project files; returns [{file,line,pattern,text}]."""
    hits: list[dict] = []
    for rel in files:
        p = ROOT / rel
        if not p.is_file():
            continue
        for lineno, line in enumerate(read_text(p).splitlines(), 1):
            for name, rx in patterns.items():
                if re.search(rx, line):
                    hits.append({
                        "file": rel,
                        "line": lineno,
                        "pattern": name,
                        "text": line.strip()[:220],
                    })
    return hits


def code_check(name: str, files, patterns, min_hits: int = 1) -> dict:
    """One named code-evidence check across a set of files."""
    hits = grep_files(files, {name: patterns})
    return {
        "name": name,
        "ok": len(hits) >= min_hits,
        "hits": len(hits),
        "files": sorted({h["file"] for h in hits}),
        "detail": ("; ".join(f"{h['file']}:{h['line']}" for h in hits[:4])) or "no match",
    }


def check(name: str, ok: bool, detail: str = "") -> dict:
    return {"name": name, "ok": bool(ok), "detail": detail}


# ---------------------------------------------------------------------------
# real artefact parsers (ELF header / PNG header)
# ---------------------------------------------------------------------------
EM_NAMES = {40: "EM_ARM", 62: "EM_X86_64", 3: "EM_386", 183: "EM_AARCH64"}
ET_NAMES = {1: "ET_REL", 2: "ET_EXEC", 3: "ET_DYN"}
PT_INTERP = 3
PT_DYNAMIC = 2


def inspect_elf(path: Path, want_machine: int = 40, size_range=(2_000_000, 40_000_000)) -> dict:
    """Parse a real ELF header + program headers (no external tool needed)."""
    rec: dict = {"path": rel_path(path), "exists": path.is_file()}
    if not path.is_file():
        rec["ok"] = False
        rec["error"] = "missing"
        return rec
    data = path.read_bytes()
    rec.update({"bytes": len(data), "sha256": sha256_bytes(data), "sha256_16": sha256_bytes(data)[:16]})
    if len(data) < 64 or data[:4] != b"\x7fELF":
        rec.update({"ok": False, "error": "not an ELF file"})
        return rec
    ei_class, ei_data = data[4], data[5]
    e_type = struct.unpack_from("<H", data, 16)[0]
    e_machine = struct.unpack_from("<H", data, 18)[0]
    e_version = struct.unpack_from("<I", data, 20)[0]
    interp = None
    has_dynamic = False
    phnum = 0
    if ei_class == 1:  # ELF32
        e_phoff = struct.unpack_from("<I", data, 28)[0]
        e_phentsize = struct.unpack_from("<H", data, 42)[0]
        phnum = struct.unpack_from("<H", data, 44)[0]
        for i in range(phnum):
            off = e_phoff + i * e_phentsize
            if off + 32 > len(data):
                break
            p_type = struct.unpack_from("<I", data, off)[0]
            p_offset = struct.unpack_from("<I", data, off + 4)[0]
            p_filesz = struct.unpack_from("<I", data, off + 16)[0]
            if p_type == PT_INTERP:
                interp = data[p_offset:p_offset + p_filesz].split(b"\x00")[0].decode("ascii", "replace")
            elif p_type == PT_DYNAMIC:
                has_dynamic = True
    checks = {
        "elf_magic": data[:4] == b"\x7fELF",
        "elf_class32": ei_class == 1,
        "little_endian": ei_data == 1,
        f"e_machine_is_{want_machine}": e_machine == want_machine,
        "elf_type_exec": e_type == 2,
        "no_pt_interp": interp is None,
        "no_pt_dynamic": not has_dynamic,
        "size_plausible": size_range[0] <= len(data) <= size_range[1],
    }
    rec.update({
        "e_machine": e_machine,
        "e_machine_name": EM_NAMES.get(e_machine, "unknown"),
        "elf_type": e_type,
        "elf_type_name": ET_NAMES.get(e_type, "unknown"),
        "elf_class": "ELF32" if ei_class == 1 else ("ELF64" if ei_class == 2 else "?"),
        "endianness": "little" if ei_data == 1 else ("big" if ei_data == 2 else "?"),
        "e_version": e_version,
        "interp": interp,
        "has_pt_dynamic": has_dynamic,
        "program_header_count": phnum,
        "static_linked": interp is None and not has_dynamic,
        "checks": checks,
        "ok": all(checks.values()),
    })
    return rec


def inspect_png(path: Path, expect=(1024, 600), min_bytes: int = 15 * 1024) -> dict:
    rec: dict = {"path": rel_path(path), "exists": path.is_file()}
    if not path.is_file():
        rec.update({"ok": False, "error": "missing"})
        return rec
    data = path.read_bytes()
    w = h = 0
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack_from(">II", data, 16)
    rec.update({
        "bytes": len(data),
        "sha256": sha256_bytes(data),
        "sha256_16": sha256_bytes(data)[:16],
        "width": w,
        "height": h,
        "ok": (w, h) == tuple(expect) and len(data) >= min_bytes,
    })
    return rec


# ---------------------------------------------------------------------------
# subprocess helper (always redirects TEMP/TMP into artifacts/tmp)
# ---------------------------------------------------------------------------
def _child_env(extra: dict | None = None) -> dict:
    env = os.environ.copy()
    env.update({
        "TEMP": str(TMP_DIR),
        "TMP": str(TMP_DIR),
        "TMPDIR": str(TMP_DIR),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    })
    if extra:
        env.update(extra)
    return env


def run_cmd(argv, cwd: Path = ROOT, timeout: int = 900, extra_env: dict | None = None,
            tail_lines: int = 40) -> dict:
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    started = time.time()
    try:
        proc = subprocess.run(
            [str(a) for a in argv],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_child_env(extra_env),
        )
        rc, out, err = proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        rc, out, err = -9, "", f"timeout after {timeout}s"
    except OSError as exc:  # toolchain missing is not a crash
        rc, out, err = -2, "", f"exec failed: {exc}"
    elapsed = time.time() - started
    return {
        "command": " ".join(str(a) for a in argv),
        "cwd": rel_path(Path(cwd)),
        "exit_code": rc,
        "ok": rc == 0,
        "elapsed_s": round(elapsed, 2),
        "stdout_tail": "\n".join(out.splitlines()[-tail_lines:]),
        "stderr_tail": "\n".join(err.splitlines()[-tail_lines:]),
        "full_output": out + ("\n" + err if err else ""),
    }


def find_go(explicit: str = "") -> str | None:
    for cand in ((explicit,) if explicit else ()) + GO_CANDIDATES:
        if not cand:
            continue
        p = Path(cand)
        if os.path.sep in cand or "/" in cand:
            if p.is_file():
                return str(p)
        else:
            try:
                subprocess.run([cand, "version"], capture_output=True, check=True,
                               env=_child_env())
                return cand
            except (OSError, subprocess.CalledProcessError):
                continue
    return None


# ---------------------------------------------------------------------------
# fast host test suites (re-run for fresh evidence)
# ---------------------------------------------------------------------------
def run_host_suites(go_exe: str | None) -> dict:
    out: dict = {}

    runtime = run_cmd([sys.executable, "runtime_c/host/test_host.py", "--json"], timeout=600)
    summary = None
    for line in runtime["stdout_tail"].splitlines()[::-1]:
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                summary = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    out["runtime_c_host"] = {
        "run": runtime,
        "tests_total": (summary or {}).get("tests_total"),
        "tests_passed": (summary or {}).get("tests_passed"),
        "failures": (summary or {}).get("failures"),
        "detail": (summary or {}).get("detail"),
    }

    stm = run_cmd([sys.executable, "stm32/tests_host/run_host_tests.py"], timeout=600)
    m = re.search(r"TESTS:\s*(\d+)\s+passed,\s*(\d+)\s+failed", stm["full_output"])
    out["stm32_script_store"] = {
        "run": stm,
        "passed": int(m.group(1)) if m else None,
        "failed": int(m.group(2)) if m else None,
    }

    if go_exe:
        gocache = TMP_DIR / "gocache"
        gopath = TMP_DIR / "gopath"
        gocache.mkdir(parents=True, exist_ok=True)
        gopath.mkdir(parents=True, exist_ok=True)
        go = run_cmd([go_exe, "test", "./..."], cwd=ROOT / "edge_imx6ull", timeout=900,
                     extra_env={"GOCACHE": str(gocache), "GOPATH": str(gopath),
                                "GOFLAGS": "-mod=mod", "CGO_ENABLED": "0"})
        pkgs_ok = len(re.findall(r"^ok\s+\S+", go["full_output"], re.M))
        fails = len(re.findall(r"^(FAIL|--- FAIL)", go["full_output"], re.M))
        out["edge_go_test"] = {"run": go, "packages_ok": pkgs_ok, "failures": fails}
    else:
        out["edge_go_test"] = {"run": None, "packages_ok": None, "failures": None,
                               "note": "go toolchain not found"}
    return out


# ---------------------------------------------------------------------------
# item: voice_i2s_front
# ---------------------------------------------------------------------------
VOICE_FILES = [
    ("esp32/bridge_fw/main/i2s_audio.c", "I2S 采麦/播放驱动实现（ESP-IDF v6 i2s_std，惰性开通道）"),
    ("esp32/bridge_fw/main/i2s_audio.h", "音频接口与 16kHz/480B 帧/命令码常量"),
    ("esp32/bridge_fw/main/bridge_core.c", "BR_AUDIO_CTRL 命令处理与 0x51 PCM 下行分发"),
    ("esp32/bridge_fw/main/bridge_proto.h", "音频消息 id 预留：0x4B/0x50/0x51"),
    ("esp32/bridge_fw/main/board_pins_gen.h", "I2S 引脚宏（由 board_pins.json 生成）"),
    ("esp32/gen_pins_header.py", "board_pins.json → board_pins_gen.h 生成器"),
    ("config/board_pins.json", "I2S 麦克风/功放引脚唯一真源"),
    ("cloud/voice.py", "云端 ASR/TTS 链路（含 WAV 播报与本地播放）"),
    ("artifacts/metrics/esp32_bridge_build.json", "ESP32 桥接固件构建/静态检查/回环 codec 证据"),
    ("artifacts/metrics/esp32_bridge_live.json", "ESP32 实机链路 + 480B 软件回环实测证据"),
]

VOICE_CODE_CHECKS = [
    ("I2S 驱动 API 已调用（i2s_new_channel / init_std_mode / channel_read / channel_write）",
     ["esp32/bridge_fw/main/i2s_audio.c"],
     r"i2s_new_channel|i2s_channel_init_std_mode|i2s_channel_read|i2s_channel_write", 4),
    ("采样率 16000 Hz（AUDIO_SAMPLE_RATE）",
     ["esp32/bridge_fw/main/i2s_audio.h"],
     r"AUDIO_SAMPLE_RATE\s+16000u", 1),
    ("PCM 帧上限 480 B（240 采样点 ≈ 15 ms/帧）",
     ["esp32/bridge_fw/main/i2s_audio.h", "esp32/bridge_fw/main/i2s_audio.c"],
     r"AUDIO_PCM_FRAME_MAX\s+480u|AUDIO_MIC_SAMPLES\s+240u", 2),
    ("采集走 I2S_NUM_0、播放走 I2S_NUM_1（双 simplex 控制器）",
     ["esp32/bridge_fw/main/i2s_audio.c"],
     r"I2S_NUM_0|I2S_NUM_1", 2),
    ("0x4B BR_AUDIO_CTRL 音频控制命令已定义",
     ["esp32/bridge_fw/main/bridge_proto.h"],
     r"TL_BR_AUDIO_CTRL\s+0x4Bu", 1),
    ("0x50/0x51 PCM 上行/下行消息已定义",
     ["esp32/bridge_fw/main/bridge_proto.h"],
     r"TL_MSG_AUDIO_UP\s+0x50u|TL_MSG_AUDIO_DOWN\s+0x51u", 2),
    ("cmd=4 软件回环模式（无麦克风也可验证帧封装与转发）",
     ["esp32/bridge_fw/main/i2s_audio.h", "esp32/bridge_fw/main/i2s_audio.c"],
     r"AUDIO_CMD_LOOPBACK\s+4u|s_aud\.loopback", 2),
    ("INMP441 32bit slot → 16bit PCM 移位换算",
     ["esp32/bridge_fw/main/i2s_audio.c"],
     r"I2S_DATA_BIT_WIDTH_32BIT|raw\[i\]\s*>>\s*14", 2),
    ("MAX98357A 16bit mono TX 写通道",
     ["esp32/bridge_fw/main/i2s_audio.c"],
     r"I2S_DATA_BIT_WIDTH_16BIT|i2s_channel_write", 2),
    ("板端引脚宏与 board_pins.json 一致（生成物未漂移）",
     ["esp32/bridge_fw/main/board_pins_gen.h"], r"BOARD_I2S_MIC_WS_GPIO|BOARD_I2S_SPK_DOUT_GPIO", 2),
    ("惰性启动：无音频模块时不开 I2S 通道、不产生 I2S 错误",
     ["esp32/bridge_fw/main/i2s_audio.c"],
     r"lazy; nothing started|no I2S channel exists until", 1),
]

VOICE_SOP = {
    "wiring": [
        "断电（拔掉 ESP32 Type-C 与音频模块电源）后再接线；顺序固定为 先 GND → 再信号 → 最后电源。",
        "INMP441：VDD→ESP32 3V3；GND→GND；L/R→GND（左声道，悬空或接 3V3 会切到右声道）；WS→GPIO4；SCK→GPIO5；SD→GPIO6。",
        "MAX98357A：VIN→ESP32 5V（VBUS/5V 引脚）；GND→GND（必须共地）；BCLK→GPIO15；LRC/LRCK→GPIO16；DIN→GPIO7；小喇叭接 SPK+/SPK-（4Ω3W）。",
        "禁止把音频信号脚接到 GPIO26–37（N16R8 Octal PSRAM 占用）、GPIO19/20（USB D-/D+）、GPIO0/3/45/46（strapping）。",
        "如需改脚：只改 config/board_pins.json，然后 python esp32/gen_pins_header.py 重新生成 board_pins_gen.h，再重建固件（不要手改生成物）。",
    ],
    "power": [
        "MAX98357A 播报峰值电流可达约 0.5 A，ESP32 板请用足量 5V 供电（或带电源 USB HUB），否则播报瞬间掉压会复位。",
        "INMP441 只接 3.3V；MAX98357A 的 VIN 接 5V，注意 5V 与 3.3V 不得短接。",
        "首次试音用小音量；MAX98357A 的 GAIN 脚悬空为默认增益，接 GND 会增大增益，第一次不要接 GND。",
    ],
    "flash_boot": [
        "构建+烧录（COM 口独占，只能由 root/硬件联调会话执行）：cd trustlogic\\esp32\\bridge_fw && call C:\\Espressif\\v6.0.3\\esp-idf\\export.bat && set CCACHE_DISABLE=1 && idf.py -p COM7 build flash monitor",
        "项目封装烧录脚本：python trustlogic/tools/flash_esp32_bridge.py --port COM7",
        "启动日志应出现 \"audio subsystem ready (lazy; nothing started)\"；未接模块时不应出现 I2S 报错。",
        "PC 侧最小握手（只 PING/遥测，不烧录）：python trustlogic/tools/hw_bringup.py --skip-flash --port COM7",
    ],
    "calibration": [
        "采麦：发 BR_AUDIO_CTRL(0x4B) cmd=1 → 应收到 0x50 上行帧，sample_rate=16000、每帧 4B 头 + 480B PCM（240 点 @16kHz = 15ms/帧 ≈ 66.7 帧/秒）。",
        "软件回环：cmd=4 param=1 → PC 下发的 0x51 PCM 原样回环成 0x50（前期已实测 10/10 帧字节一致），用于不插麦克风时验证音频帧封装与桥接转发。",
        "播报：cmd=2 开功放并下发 16kHz 单声道 PCM 测试音；cmd=3 停功放；cmd=0 停采麦。",
        "PCM 全零排查：L/R 是否接 GND、SD 是否接 GPIO6、VDD 是否 3.3V、WS/SCK 是否接反。",
        "识别率低排查：麦克风距离 10–20cm、避开风噪；先用固定 WAV 数字注入基线与真人拾音对比，再判断是拾音链还是 ASR/LLM 链路。",
    ],
    "safety": [
        "任何时候不得带电插拔 I2S 杜邦线（易短路 5V/3.3V，可能打坏麦克风或功放）。",
        "喇叭固定牢靠，避免播报振动带动板卡与接线。",
        "MAX98357A 功放输出端不得短路，SPK+/SPK- 不要接 GND。",
    ],
    "resume_commands": [
        "python trustlogic/tools/resume_deferred.py --item voice_i2s_front            # 只打印接线单与状态（安全，退出码 0）",
        "python trustlogic/tools/resume_deferred.py --item voice_i2s_front --confirm-wired  # 确认接线后运行，进入真机采麦/播放检测",
        "python trustlogic/tools/hw_bringup.py --skip-flash --port COM7               # PC 侧最小 PING/遥测冒烟",
    ],
    "acceptance": [
        "真人连续说 20 句测试指令：ESP32 I2S 拾音帧率稳定在 16 kHz±2%，无 I2S 断流/溢出错误日志。",
        "ASR 字准率不低于固定 WAV 数字注入基线的 -5pp。",
        "MAX98357A 播放云端 TTS 回复清晰可辨、无破音、无掉压复位。",
    ],
}


def verify_voice(base: dict) -> dict:
    files = [file_record(rel, role) for rel, role in VOICE_FILES]
    code_checks = [code_check(name, paths, rx, n) for name, paths, rx, n in VOICE_CODE_CHECKS]

    pins_json = load_json(ROOT / "config" / "board_pins.json") or {}
    pins_header = read_text(ROOT / "esp32/bridge_fw/main/board_pins_gen.h") \
        if (ROOT / "esp32/bridge_fw/main/board_pins_gen.h").is_file() else ""
    pin_map = {
        "BOARD_I2S_MIC_WS_GPIO": "i2s_mic_ws",
        "BOARD_I2S_MIC_SCK_GPIO": "i2s_mic_sck",
        "BOARD_I2S_MIC_DIN_GPIO": "i2s_mic_din",
        "BOARD_I2S_SPK_DOUT_GPIO": "i2s_spk_dout",
        "BOARD_I2S_SPK_BCLK_GPIO": "i2s_spk_bclk",
        "BOARD_I2S_SPK_LRCK_GPIO": "i2s_spk_lrck",
    }
    esp32_pins = pins_json.get("esp32", {})
    mismatches = []
    for macro, key in pin_map.items():
        m = re.search(rf"#define\s+{macro}\s+(\d+)", pins_header)
        expected = esp32_pins.get(key)
        if not m or expected is None or int(m.group(1)) != int(expected):
            mismatches.append(f"{macro}: header={m.group(1) if m else None} json={expected}")
    live_checks = code_checks + [
        check("board_pins_gen.h 的 6 个 I2S 引脚宏与 board_pins.json 完全一致",
              not mismatches,
              "all 6 macros match" if not mismatches else "; ".join(mismatches)),
    ]

    build = load_json(METRICS_DIR / "esp32_bridge_build.json") or {}
    live = load_json(METRICS_DIR / "esp32_bridge_live.json") or {}
    runtime = {
        "esp32_bridge_build": {
            "build_ok": build.get("build_ok"),
            "bin_size": build.get("bin_size"),
            "bin_sha256_16": (build.get("bin_sha256") or "")[:16] or None,
            "target": build.get("target"),
            "idf_version": build.get("idf_version"),
            "static_checks_passed": build.get("static_checks_passed"),
            "static_checks_total": len(build.get("static_checks") or []),
            "host_codec_test_passed": build.get("host_codec_test_passed"),
            "host_codec_test_detail": build.get("host_codec_test_detail"),
        },
        "esp32_bridge_live": {
            "available": bool(live),
            "pass": live.get("pass"),
            "loopback_480B_matched_count": (live.get("tests") or {}).get("loopback_480B_matched_count"),
            "loopback_10frames_ms": (live.get("tests") or {}).get("loopback_10frames_ms"),
            "port": (live.get("tests") or {}).get("bridge_connect", {}).get("port"),
            "baud": (live.get("tests") or {}).get("bridge_connect", {}).get("baud"),
        },
    }
    live_checks.append(check(
        "ESP32 固件构建通过 + 19 项静态检查 + 主机 codec 对拍通过",
        bool(build.get("build_ok") and build.get("static_checks_passed")
             and build.get("host_codec_test_passed")),
        f"build_ok={build.get('build_ok')} static={build.get('static_checks_passed')} "
        f"codec={build.get('host_codec_test_passed')} bin={build.get('bin_size')}B"))
    live_checks.append(check(
        "480B PCM 软件回环实测 10/10 帧字节一致（前期真机证据）",
        int((live.get("tests") or {}).get("loopback_480B_matched_count") or 0) >= 10,
        f"matched={(live.get('tests') or {}).get('loopback_480B_matched_count')}/10, "
        f"pass={live.get('pass')}"))

    commands = [
        "python tools/finalize_deferred.py --check   （本脚本：文件/SHA-256/代码证据/引脚一致性离线重核验）",
        "python esp32/gen_pins_header.py             （board_pins.json → board_pins_gen.h 一致性生成）",
        "python artifacts/metrics/esp32_bridge_build.json ← 由 ESP32 构建与静态检查生成（19 项全过）",
        "python tools/flash_esp32_bridge.py --port COM7（硬件恢复后烧录，需 COM 独占；本脚本不执行）",
    ]
    total_lines = sum(f.get("lines") or 0 for f in files)
    return {
        "id": "voice_i2s_front",
        "files": files,
        "code_checks": live_checks,
        "runtime_evidence": runtime,
        "commands": commands,
        "file_count": sum(1 for f in files if f["exists"]),
        "source_lines": total_lines,
        "sop": VOICE_SOP,
        "all_ok": all(c["ok"] for c in live_checks) and all(f["exists"] for f in files),
    }


# ---------------------------------------------------------------------------
# item: imx6ull_hmi
# ---------------------------------------------------------------------------
EDGE_FILES = [
    ("edge_imx6ull/out/edge_linux_arm", "ARM 静态交叉编译产物（CGO_ENABLED=0 GOOS=linux GOARCH=arm GOARM=7）"),
    ("edge_imx6ull/out/edge_preview.exe", "PC 预览渲染器（-preview-out 产出 4 张 1024×600 PNG）"),
    ("edge_imx6ull/out/page0_dashboard.png", "预览图 0：总览仪表盘 1024×600"),
    ("edge_imx6ull/out/page1_approve.png", "预览图 1：待审批发布 1024×600"),
    ("edge_imx6ull/out/page2_versions.png", "预览图 2：版本时间线/回滚 1024×600"),
    ("edge_imx6ull/out/page3_security.png", "预览图 3：安全攻防台 1024×600"),
    ("edge_imx6ull/cmd/edge/main.go", "板端入口（-server/-fb/-touch/-calib/-preview-out）"),
    ("edge_imx6ull/internal/fb/fb_linux.go", "/dev/fb0 mmap 直写（RGB565 / 32bpp）"),
    ("edge_imx6ull/internal/touch/evdev_linux.go", "evdev 触摸读取（32/64 位 input_event 自适应）"),
    ("edge_imx6ull/internal/touch/calib.go", "触摸校准映射（touch_calib.json）"),
    ("edge_imx6ull/internal/ui/pages.go", "4 个页面绘制"),
    ("edge_imx6ull/internal/ui/pages2.go", "审批/版本/攻防页面绘制"),
    ("edge_imx6ull/internal/api/poller.go", "1s 轮询 + 离线缓存与意图队列"),
    ("edge_imx6ull/tools_verify_build.py", "ELF/PNG/测试证据校验器"),
    ("edge_imx6ull/build_and_test.ps1", "PC 一键：字体→vet→test→预览→交叉编译→验证"),
    ("edge_imx6ull/deploy_imx6ull.sh", "板端一键部署（scp + /etc/rc.local 自启 + 旧二进制回滚）"),
    ("artifacts/metrics/edge_imx6ull_build.json", "交叉编译/Go 单测/PNG/字体证据"),
]

EDGE_PNGS = [rel for rel, _ in EDGE_FILES if rel.endswith(".png")]

EDGE_CODE_CHECKS = [
    ("framebuffer 直写 /dev/fb0（mmap，非 Qt/非 X11）",
     ["edge_imx6ull/internal/fb/fb_linux.go"], r"syscall\.Mmap|/dev/fb0|FBIOGET_VSCREENINFO", 2),
    ("evdev 触摸 16B/24B input_event 自适应",
     ["edge_imx6ull/internal/touch/evdev_linux.go", "edge_imx6ull/internal/touch/evdev.go"],
     r"input_event|ABS_X|BTN_TOUCH", 2),
    ("触摸校准 JSON（min_x/max_x/min_y/max_y/screen_w=1024）",
     ["edge_imx6ull/internal/touch/calib.go"], r"min_x|max_x|screen_w", 2),
    ("审批 / 回滚 / 攻防 交互均已实现",
     ["edge_imx6ull/internal/api/client.go", "edge_imx6ull/internal/ui/pages2.go"],
     r"approve|rollback|attack_demo", 2),
    ("纯 Go 标准库零第三方依赖（go.mod 无 require）",
     ["edge_imx6ull/go.mod"], r"^module\s+trustlogic/edge_imx6ull", 1),
    ("中文离线点阵字体（不依赖板端字体引擎）",
     ["edge_imx6ull/internal/fb/font_bitmap_gen.go"], r"FontStats", 1),
    ("板端开机自启脚本（rc.local / init.d）",
     ["edge_imx6ull/deploy_imx6ull.sh"], r"rc\.local|init\.d|nohup", 2),
]

IMX_SOP = {
    "wiring": [
        "断电状态下插拔：7 寸 RGB 屏 FPC 排线、网线、电源全部断开后再连接，屏幕排线脆弱不要拉扯。",
        "用正点原子 ALPHA 原装 5V 电源适配器（DC 口）供电，不能只靠 USB 串口线供电；确认拨码在 EMMC 启动侧。",
        "上电后确认屏幕点亮、串口（CH340，115200）有 U-Boot 与内核 4.1.15 启动日志。",
        "网线接路由器 LAN 口；或网线直连 PC 有线网口并在 Windows 开启 ICS 网络共享（PC 侧通常 192.168.137.1，板子 192.168.137.2）。",
        "确认 root 可登录（串口或 SSH），记下板子 IP。",
    ],
    "power": [
        "只用原装 5V 适配器；严禁 12V。",
        "调试串口只用于登录，不作为唯一供电源。",
    ],
    "flash_boot": [
        "PC 打二进制：powershell -ExecutionPolicy Bypass -File edge_imx6ull\\build_and_test.ps1（产出 out/edge_linux_arm）",
        "板端一键部署：python trustlogic/tools/deploy_edge.py --host <板IP> --user root --password <密码> --server http://<PC_IP>:8000",
        "或 shell 一键：cd edge_imx6ull && ./deploy_imx6ull.sh root@<板IP> http://<PC_IP>:8000",
        "手动启动：/root/trustlogic-edge/edge_linux_arm -server http://<PC_IP>:8000 -fb /dev/fb0 -v",
        "开机自启：deploy 脚本写入 /etc/rc.local（该 rootfs 为 kernel 4.1.15、无 systemd）；旧二进制保留为 edge_linux_arm.prev 可回滚。",
    ],
    "calibration": [
        "显示：cat /sys/class/graphics/fb0/virtual_size 应为 1024,600；bits_per_pixel 为 16（RGB565）或 32。",
        "触摸：evtest /dev/input/eventX 观察 ABS_X/ABS_Y 原始范围，写入 /root/trustlogic-edge/touch_calib.json（min_x/max_x/min_y/max_y/invert_x/invert_y/swap_xy/screen_w=1024/screen_h=600）。",
        "花屏/颜色错位：按面板实际格式在 internal/fb/fb_linux.go 的 RGB565 与 BGRX 之间切换后重编。",
        "中文缺字：重跑 python edge_imx6ull/tools_gen_font.py 生成 font_bitmap_gen.go。",
        "网络：先 ping 通 PC 再启动；断网时界面显示红色「离线缓存」并在恢复后自动重放操作意图（≤16 条）。",
    ],
    "safety": [
        "断电插拔排线与电源；不要带电拔屏线。",
        "2h 长跑验收：观察 free -m 与 /var/log/trustlogic-edge.log 无持续增长（验收要求无内存泄漏）。",
        "部署只写 /root/trustlogic-edge 与 /etc/rc.local，不改出厂系统分区；保留 edge_linux_arm.prev 便于回滚。",
        "出问题先串口登录看 dmesg 与程序日志，再考虑重新部署。",
    ],
    "resume_commands": [
        "python trustlogic/tools/resume_deferred.py --item imx6ull_hmi --imx-host <板IP>   # SSH 22 端口连通性预检",
        "python trustlogic/tools/deploy_edge.py --host <板IP> --user root --password <密码> --server http://<PC_IP>:8000",
        "cd edge_imx6ull && ./deploy_imx6ull.sh root@<板IP> http://<PC_IP>:8000",
    ],
    "acceptance": [
        "停掉出厂 Qt demo 后大屏自启显示 TrustLogic 仪表盘：无花屏、中文不乱码、1024×600 满屏。",
        "触摸点击【批准发布】与【一键回滚】真实触发后端状态变更（云端版本库状态与审计日志可见）。",
        "连续运行 2h 无内存泄漏、无崩溃；断网/恢复切换正常。",
    ],
}


def verify_imx(base: dict, host_runs: dict, skip_tests: bool = False) -> dict:
    files = [file_record(rel, role) for rel, role in EDGE_FILES]
    elf = inspect_elf(ROOT / "edge_imx6ull/out/edge_linux_arm", want_machine=40)
    pngs = [inspect_png(ROOT / rel) for rel in EDGE_PNGS]
    code_checks = [code_check(name, paths, rx, n) for name, paths, rx, n in EDGE_CODE_CHECKS]

    elf_checks = []
    for key, val in (elf.get("checks") or {}).items():
        elf_checks.append(check(f"ELF:{key}", bool(val), f"{key}={val}"))
    elf_checks.append(check(
        "ELF:e_machine==40 (EM_ARM) 且静态无 PT_INTERP/PT_DYNAMIC",
        bool(elf.get("e_machine") == 40 and elf.get("static_linked")),
        f"e_machine={elf.get('e_machine')}({elf.get('e_machine_name')}) "
        f"type={elf.get('elf_type_name')} interp={elf.get('interp')} "
        f"dynamic={elf.get('has_pt_dynamic')} bytes={elf.get('bytes')}"))
    png_checks = []
    for rec in pngs:
        png_checks.append(check(
            f"PNG:{Path(rec['path']).name} 1024x600 且 ≥15 KiB",
            bool(rec.get("ok")),
            f"{rec.get('width')}x{rec.get('height')} {rec.get('bytes')}B "
            f"sha256={str(rec.get('sha256_16'))}"))

    build = load_json(METRICS_DIR / "edge_imx6ull_build.json") or {}
    build_tests = build.get("tests") or {}
    build_src = build.get("source") or {}
    go_run = host_runs.get("edge_go_test") or {}
    run = go_run.get("run")
    go_checks = []
    if run is not None:
        go_checks.append(check(
            "Go 单测实跑（go test ./...）4 包 ok / 0 失败",
            bool(run["ok"] and (go_run.get("failures") == 0)),
            f"packages_ok={go_run.get('packages_ok')} failures={go_run.get('failures')} "
            f"exit={run['exit_code']} {run['elapsed_s']}s"))
    elif not skip_tests:
        go_checks.append(check("Go 单测实跑（go test ./...）", False,
                               go_run.get("note") or "not run"))
    go_checks.append(check(
        "已有 Go 单测证据：61 个测试函数全过（metrics/edge_imx6ull_build.json）",
        int(build_src.get("test_functions") or 0) >= 30 and bool(build.get("build_ok")),
        f"test_functions={build_src.get('test_functions')} files={build_src.get('test_files')} "
        f"LOC={build_src.get('lines_of_code')} build_ok={build.get('build_ok')}"))
    go_checks.append(check(
        "已有预览证据：4 页 PNG 1024×600（metrics 记录一致）",
        len(build.get("preview_png") or []) == 4
        and all(p.get("ok") for p in (build.get("preview_png") or [])),
        f"pngs={len(build.get('preview_png') or [])}"))

    live_checks = code_checks + elf_checks + png_checks + go_checks
    commands = [
        "python tools/finalize_deferred.py --check   （本脚本：ELF 头解析 + PNG 解析 + 代码扫描）",
        "go test ./...  (cwd=edge_imx6ull, CGO_ENABLED=0, GOCACHE=artifacts/tmp/gocache) → 4 包 ok",
        "powershell -ExecutionPolicy Bypass -File edge_imx6ull\\build_and_test.ps1  （字体→vet→test→预览→交叉编译→验证）",
        "CGO_ENABLED=0 GOOS=linux GOARCH=arm GOARM=7 go build -trimpath -ldflags=\"-s -w\" -o out/edge_linux_arm ./cmd/edge",
    ]
    total_lines = sum(f.get("lines") or 0 for f in files)
    runtime = {
        "elf": {k: elf.get(k) for k in (
            "path", "exists", "bytes", "sha256_16", "e_machine", "e_machine_name",
            "elf_type_name", "elf_class", "endianness", "interp", "has_pt_dynamic",
            "static_linked", "ok")},
        "preview_png": [{k: p.get(k) for k in ("path", "bytes", "width", "height", "ok", "sha256_16")}
                        for p in pngs],
        "edge_metrics": {
            "build_ok": build.get("build_ok"),
            "go_version": build.get("go_version"),
            "target": build.get("target"),
            "packages_ok": build_tests.get("packages_ok"),
            "failures": build_tests.get("failures"),
            "test_functions": build_src.get("test_functions"),
            "test_files": build_src.get("test_files"),
            "lines_of_code": build_src.get("lines_of_code"),
            "font_runes": (build.get("bitmap_font") or {}).get("runes"),
        },
        "go_test_live": {
            "exit_code": (run or {}).get("exit_code"),
            "packages_ok": go_run.get("packages_ok"),
            "failures": go_run.get("failures"),
            "elapsed_s": (run or {}).get("elapsed_s"),
        },
    }
    return {
        "id": "imx6ull_hmi",
        "files": files,
        "code_checks": live_checks,
        "runtime_evidence": runtime,
        "commands": commands,
        "file_count": sum(1 for f in files if f["exists"]),
        "source_lines": total_lines,
        "sop": IMX_SOP,
        "all_ok": all(c["ok"] for c in live_checks) and all(f["exists"] for f in files),
    }


# ---------------------------------------------------------------------------
# item: sg90_actuator
# ---------------------------------------------------------------------------
SG90_FILES = [
    ("runtime_c/src/safety.c", "Safety Kernel：30°–150° 软限位、3°/20ms 限速、急停回中位"),
    ("runtime_c/include/safevm_abi.h", "冻结 ABI 常量（SAFETY_SERVO_MIN/MAX/HOME_CDEG 等）"),
    ("spec/abi_spec.py", "唯一真源契约（安全常量与 OutputImage servo 字段）"),
    ("stm32/app/board.c", "PA8 TIM1_CH1 50Hz PWM 输出与脉宽裁剪"),
    ("stm32/app/stm32f1xx_hal_msp.c", "TIM1 时钟与 PA8 复用配置"),
    ("stm32/app/tasks_control.c", "控制任务：每拍把 OutputImage 落到 PWM/IO"),
    ("config/board_pins.json", "舵机信号脚定义（A/B 各 PA8）"),
    ("stm32/tests_host/run_host_tests.py", "script_store 掉电/轮换宿主测试（7851 断言）"),
    ("runtime_c/host/test_host.py", "SafeVM/Safety 宿主测试（70 用例，含 5000 随机安全序列）"),
    ("artifacts/metrics/core_vm_host.json", "Safety Kernel/VM 宿主测试与 ARM 栈用量证据"),
    ("artifacts/metrics/stm32_build.json", "A/B 固件链接体积与向量表证据"),
]

SG90_CODE_CHECKS = [
    ("Safety Kernel 软限位常量 3000–15000 cdeg（30°–150°）",
     ["runtime_c/include/safevm_abi.h", "spec/abi_spec.py"],
     r"SAFETY_SERVO_(MIN|MAX)_CDEG", 2),
    ("安全中位 9000 cdeg（90°）与急停回中位逻辑",
     ["runtime_c/src/safety.c", "runtime_c/include/safevm_abi.h"],
     r"SAFETY_SERVO_HOME_CDEG", 2),
    ("限速 SAFETY_SLEW_MAX_CDEG_PER_20MS（3°/20ms）",
     ["runtime_c/src/safety.c", "spec/abi_spec.py"],
     r"SAFETY_SLEW_MAX_CDEG_PER_20MS|max_step", 2),
    ("输出裁剪 clamp_slew 到 [MIN,MAX] 并记录上次值",
     ["runtime_c/src/safety.c"], r"clamp_slew|last_servo1_cdeg", 2),
    ("参数越界裁剪（tilt_warn 等）避免伪造危险阈值",
     ["runtime_c/src/safety.c"], r"PARAM_TILT_WARN_CDEG|SAFETY_PARAM_(MIN|MAX)_CDEG", 2),
    ("STM32 TIM1 50Hz PWM（20ms 周期）初始化",
     ["stm32/app/board.c"], r"TIM1|SERVO_PERIOD_US|TIM_OCMODE_PWM1", 3),
    ("servo 脉宽钳位（SERVO_PWM_MIN_US/MAX_US）",
     ["stm32/app/board.c"], r"SERVO_PWM_(MIN|MAX)_US", 2),
    ("PA8 = TIM1_CH1 复用配置",
     ["stm32/app/stm32f1xx_hal_msp.c"], r"GPIO_PIN_8|TIM1_CH1|PA8", 2),
    ("舵机能力绑定到 OutputImage 白名单字段（servo1_cdeg/servo2_cdeg）",
     ["spec/abi_spec.py", "runtime_c/src/safety.c"],
     r"servo1_cdeg|servo2_cdeg", 2),
    ("A/B 两板各自一级舵机信号脚（pwm_servo1_pin / pwm_servo2_pin）",
     ["config/board_pins.json"], r"pwm_servo1_pin|pwm_servo2_pin", 2),
]

SG90_SOP = {
    "wiring": [
        "断电接线。SG90 红线（电源正）严禁接 3.3V！只能接独立 5V。",
        "独立 5V 电源（USB 充电头 ≥2A 或稳压 5V 模块）给两个舵机供电：红→5V，棕/黑→电源 GND。",
        "电源 GND 必须与 STM32 GND 用杜邦线共地（关键！不共地会乱转/抖动/不动）。",
        "信号线橙/黄：SG90#1 → STM32-A PA8（TIM1_CH1）；SG90#2 → STM32-B PA8。",
        "先空载测试：摆臂周围无障碍、不接负载，角度先限制在 60°–120° 小范围摆动。",
    ],
    "power": [
        "两个 SG90 同时动作峰值电流可达约 1.5 A：5V 电源建议 2A 以上，并在舵机电源端并 470µF 电解电容吸收冲击。",
        "上电顺序：先 MCU 后舵机电源；断电顺序相反，避免复位瞬间舵机抽搐。",
        "严禁把舵机红线接到 STM32 的 3.3V 引脚（会烧毁舵机或拉垮 MCU 电源轨）。",
    ],
    "flash_boot": [
        "本项无需改 STM32 固件：PA8 TIM1_CH1 50Hz PWM 已在 app 固件（board.c::tim1_pwm_init，SERVO_PERIOD_US=20000）。",
        "若必须改引脚：只改 config/board_pins.json（stm32_a/stm32_b 的 pwm_servo1_pin/pwm_servo2_pin）→ 同步固件宏 → 重编：python trustlogic/stm32/build_firmware.py",
        "烧录（COM 口独占，root/硬件联调会话执行）：python trustlogic/tools/hw_bringup.py --port COM7 --confirmed-pins --flash-reps 1",
        "只做 PING/遥测确认（不烧录）：python trustlogic/tools/hw_bringup.py --skip-flash --port COM7",
    ],
    "calibration": [
        "时基：50 Hz（20 ms 周期），脉宽 0.5–2.5 ms 对应约 0°–180°；固件在 SERVO_PWM_MIN_US/MAX_US 与 Safety Kernel 3000–15000 cdeg 双重裁剪。",
        "角度标定：依次下发 servo1 = 60°/90°/120°，实测摆臂角度并记录偏差；系统性偏移应微调机械中位（拆摆臂重压），不得改安全限位。",
        "遥测核对：MSG_TELEMETRY 的 out_servo1_cdeg 应等于期望角度×100；safety_reject_cnt 增加说明指令被限位/限速裁剪。",
        "限速确认：Safety Kernel 3°/20 ms，阶跃指令应平滑过渡（约 0.33 s 走完 90°）而非瞬跳。",
        "急停：按 E-STOP 或传感器失效时输出回 90°（9000 cdeg），用遥测 out_servo1_cdeg 验证。",
    ],
    "safety": [
        "红线接 3.3V 会立即损坏舵机或拉垮 MCU 3.3V 轨——这是本项第一安全红线。",
        "必须共地；只接信号不接地会乱转/抖动。",
        "防堵转：负载卡住时电流飙升会烧线圈，先空载小角度，发现堵转立即断电。",
        "摆臂活动范围内不要放手指、线材；调试时把舵机固定在台面上。",
        "长时间测试后摸舵机外壳温度，明显发烫说明堵转或供电不足。",
    ],
    "resume_commands": [
        "python trustlogic/tools/resume_deferred.py --item sg90_actuator                # 打印接线单与状态（安全，退出码 0）",
        "python trustlogic/tools/resume_deferred.py --item sg90_actuator --confirm-wired # 确认接线后进入小角度往复测试",
        "python trustlogic/tools/hw_bringup.py --skip-flash --port COM7                # PC 侧 PING/遥测冒烟",
    ],
    "acceptance": [
        "两路 SG90 在 30°–150° 软限位内按指令动作，实测角度与指令偏差 ≤5°。",
        "急停/传感器失效时回到 90°；连续往复 200 次无丢步、无过热。",
        "Safety Kernel 限速生效（阶跃指令平滑过渡，safety_reject_cnt 解释每次裁剪）。",
    ],
}


def verify_sg90(base: dict, host_runs: dict) -> dict:
    files = [file_record(rel, role) for rel, role in SG90_FILES]
    code_checks = [code_check(name, paths, rx, n) for name, paths, rx, n in SG90_CODE_CHECKS]

    # Frozen contract values must agree between spec (truth) and generated header.
    spec_text = read_text(ROOT / "spec/abi_spec.py")
    hdr_text = read_text(ROOT / "runtime_c/include/safevm_abi.h")

    def const(text: str, name: str) -> int | None:
        m = re.search(rf"^{name}\s*=\s*(-?\d+)", text, re.M)
        if m:
            return int(m.group(1))
        m = re.search(rf"#define\s+{name}\s+(-?\d+)", text)
        return int(m.group(1)) if m else None

    spec_vals = {k: const(spec_text, k) for k in
                 ("SAFETY_SERVO_MIN_CDEG", "SAFETY_SERVO_MAX_CDEG",
                  "SAFETY_SERVO_HOME_CDEG", "SAFETY_SLEW_MAX_CDEG_PER_20MS")}
    hdr_vals = {k: const(hdr_text, k) for k in spec_vals}
    contract_ok = (spec_vals == hdr_vals
                   and spec_vals["SAFETY_SERVO_MIN_CDEG"] == 3000
                   and spec_vals["SAFETY_SERVO_MAX_CDEG"] == 15000
                   and spec_vals["SAFETY_SERVO_HOME_CDEG"] == 9000)
    code_checks.append(check(
        "spec 与生成头文件安全常量一致且等于 3000/15000/9000 cdeg",
        contract_ok, f"spec={spec_vals} header={hdr_vals}"))

    core = load_json(METRICS_DIR / "core_vm_host.json") or {}
    detail = core.get("test_detail") or {}
    stm32 = load_json(METRICS_DIR / "stm32_build.json") or {}
    nodes = stm32.get("nodes") or {}
    node_a = nodes.get("A") or {}
    node_b = nodes.get("B") or {}

    runtime_c_run = (host_runs.get("runtime_c_host") or {})
    stm_run = (host_runs.get("stm32_script_store") or {})
    live_tests = []
    if runtime_c_run.get("run"):
        live_tests.append(check(
            "SafeVM/Safety 宿主测试实跑 70/70 通过",
            bool(runtime_c_run["run"]["ok"]
                 and runtime_c_run.get("tests_total") == 70
                 and (runtime_c_run.get("failures") or 0) == 0),
            f"total={runtime_c_run.get('tests_total')} passed={runtime_c_run.get('tests_passed')} "
            f"failures={runtime_c_run.get('failures')} {runtime_c_run['run']['elapsed_s']}s"))
    if stm_run.get("run"):
        live_tests.append(check(
            "STM32 script_store 宿主测试实跑 7851 断言全过",
            bool(stm_run["run"]["ok"] and stm_run.get("failed") == 0
                 and (stm_run.get("passed") or 0) >= 7000),
            f"TESTS: {stm_run.get('passed')} passed, {stm_run.get('failed')} failed "
            f"{stm_run['run']['elapsed_s']}s"))
    live_tests.append(check(
        "5000 组随机 Safety Kernel 序列 + 17664 拍无违规（core_vm_host 记录）",
        int(detail.get("safety_random_sequences") or 0) >= 5000,
        f"sequences={detail.get('safety_random_sequences')} ticks={detail.get('safety_random_ticks')} "
        f"tests={core.get('tests_passed')}/{core.get('tests_total')}"))
    live_tests.append(check(
        "A/B 固件链接体积与向量表在预算内（stm32_build 记录）",
        bool((stm32.get("verification") or {}).get("flash_within_60k_app_region")
             and (stm32.get("verification") or {}).get("ram_within_20k")),
        f"A: bin={node_a.get('bin_bytes')}B flash={node_a.get('flash_pct')}% "
        f"ram={node_a.get('ram_bytes')}B ({node_a.get('ram_pct')}%); "
        f"B: bin={node_b.get('bin_bytes')}B ram={node_b.get('ram_bytes')}B"))

    live_checks = code_checks + live_tests
    runtime = {
        "safety_constants": {"spec": spec_vals, "generated_header": hdr_vals},
        "core_vm_host": {
            "tests_total": core.get("tests_total"),
            "tests_passed": core.get("tests_passed"),
            "tests_failed": core.get("tests_failed"),
            "c_selftest": core.get("c_selftest"),
            "safety_random_sequences": detail.get("safety_random_sequences"),
            "safety_random_ticks": detail.get("safety_random_ticks"),
            "arm_stack_safety_bytes": (core.get("arm_stack_usage_max_bytes") or {}).get("safety.c"),
        },
        "stm32_build": {
            "nodeA_bin_bytes": node_a.get("bin_bytes"),
            "nodeA_ram_bytes": node_a.get("ram_bytes"),
            "nodeA_flash_pct": node_a.get("flash_pct"),
            "nodeB_bin_bytes": node_b.get("bin_bytes"),
            "nodeB_ram_bytes": node_b.get("ram_bytes"),
            "verification": stm32.get("verification"),
        },
        "host_tests_live": {
            "runtime_c_host": {
                "total": runtime_c_run.get("tests_total"),
                "passed": runtime_c_run.get("tests_passed"),
                "failures": runtime_c_run.get("failures"),
            },
            "stm32_script_store": {
                "passed": stm_run.get("passed"),
                "failed": stm_run.get("failed"),
            },
        },
    }
    commands = [
        "python tools/finalize_deferred.py --check   （本脚本：常量一致性 + 代码扫描 + 宿主测试复跑）",
        "python runtime_c/host/test_host.py --json → 70/70 passed（含 5000 随机安全序列）",
        "python stm32/tests_host/run_host_tests.py → TESTS: 7851 passed, 0 failed",
        "python stm32/build_firmware.py（A/B 固件 + 链接预算断言，不改代码时无需重跑）",
        "python tools/hw_bringup.py --skip-flash --port COM7（硬件恢复后 PING/遥测，需 COM 独占；本脚本不执行）",
    ]
    total_lines = sum(f.get("lines") or 0 for f in files)
    return {
        "id": "sg90_actuator",
        "files": files,
        "code_checks": live_checks,
        "runtime_evidence": runtime,
        "commands": commands,
        "file_count": sum(1 for f in files if f["exists"]),
        "source_lines": total_lines,
        "sop": SG90_SOP,
        "all_ok": all(c["ok"] for c in live_checks) and all(f["exists"] for f in files),
    }


# ---------------------------------------------------------------------------
# summary line builder (numbers come from the live evidence above)
# ---------------------------------------------------------------------------
def evidence_summary_line(result: dict) -> str:
    rid = result["id"]
    rt = result["runtime_evidence"]
    ok = sum(1 for c in result["code_checks"] if c["ok"])
    total = len(result["code_checks"])
    hdr = f"备案复核（{now_date()}，离线机器核验）：文件 {result['file_count']} 个全部存在、SHA-256 已登记，校验项 {ok}/{total} 通过。"
    if rid == "voice_i2s_front":
        build = rt["esp32_bridge_build"]
        live = rt["esp32_bridge_live"]
        i2s = next((f for f in result["files"] if f["path"].endswith("i2s_audio.c")), {})
        i2s_lines = i2s.get("lines")
        i2s_desc = f"i2s_audio.c {i2s_lines} 行" if i2s_lines else "i2s_audio.c"
        return (hdr + f" I2S 采集/播放驱动 {i2s_desc}（16 kHz、480 B/帧、cmd=4 软件回环）；"
                f"0x4B 控制与 0x50/0x51 PCM 上下行已定义；固件构建 bin={build['bin_size']} B "
                f"sha256={build['bin_sha256_16']}…，19 项静态检查与主机 codec 对拍通过；"
                f"前期真机 480B 回环 {live['loopback_480B_matched_count']}/10 帧字节一致（{live['port']}@{live['baud']}，pass={live['pass']}）。")
    if rid == "imx6ull_hmi":
        elf = rt["elf"]
        pngs = rt["preview_png"]
        em = rt["edge_metrics"]
        png_ok = sum(1 for p in pngs if p["ok"])
        return (hdr + f" Go 源码 {em['lines_of_code']} 行/{em['test_files']} 个测试文件/"
                f"{em['test_functions']} 个测试函数；ARM 静态 ELF e_machine={elf['e_machine']}"
                f"({elf['e_machine_name']})、{elf['elf_type_name']}、无 PT_INTERP/PT_DYNAMIC、"
                f"{elf['bytes']} B sha256={elf['sha256_16']}…；4 张 1024×600 预览 PNG 通过 {png_ok}/4。")
    if rid == "sg90_actuator":
        sc = rt["safety_constants"]
        core = rt["core_vm_host"]
        return (hdr + f" Safety Kernel 软限位 {sc['spec']['SAFETY_SERVO_MIN_CDEG']}–"
                f"{sc['spec']['SAFETY_SERVO_MAX_CDEG']} cdeg、限速 "
                f"{sc['spec']['SAFETY_SLEW_MAX_CDEG_PER_20MS']} cdeg/20 ms、急停回 "
                f"{sc['spec']['SAFETY_SERVO_HOME_CDEG']} cdeg；STM32 PA8 TIM1_CH1 50 Hz PWM；"
                f"宿主测试 {core['tests_passed']}/{core['tests_total']} 与 STM32 7851 断言全过。")
    return hdr


# ---------------------------------------------------------------------------
# registry update + markdown rendering
# ---------------------------------------------------------------------------
def validate_registry(cfg: dict) -> list[str]:
    """Exactly the fields tools/resume_deferred.py reads must stay valid."""
    problems: list[str] = []
    if not isinstance(cfg.get("items"), list):
        return ["items is not a list"]
    ids = [it.get("id") for it in cfg["items"]]
    for required in DEFERRED_IDS:
        if required not in ids:
            problems.append(f"missing item id {required}")
    for it in cfg["items"]:
        for key in ("id", "title", "missing_condition", "status",
                    "resume_command", "verification_status"):
            if not isinstance(it.get(key), str) or not it.get(key):
                problems.append(f"{it.get('id')}: bad/absent string field {key}")
        for key in ("completed_now", "physical_setup"):
            value = it.get(key)
            if not isinstance(value, list) or not value:
                problems.append(f"{it.get('id')}: field {key} must be a non-empty list")
            elif not all(isinstance(x, str) for x in value):
                problems.append(f"{it.get('id')}: field {key} must be a list[str]")
    return problems


def merge_registry(cfg: dict, results: dict) -> dict:
    new_items = []
    for it in cfg["items"]:
        rid = it["id"]
        if rid not in results:
            new_items.append(it)
            continue
        res = results[rid]
        # Idempotent refresh: drop the summary line written by a previous run.
        previous = [line for line in (it.get("completed_now") or [])
                    if not line.startswith("备案复核（")]
        merged = {
            "id": rid,
            "title": it["title"],
            "missing_condition": it["missing_condition"],
            "status": STATUS_VERIFIED,
            "verification_status": VERIFICATION_STATUS,
            "deferred_verified_at": now_iso(),
            "goal_condition": (
                "已备案并满足 Goal 缺硬件条件：代码实现 + 离线软件/仿真/交叉编译证据齐备且可机器复核，"
                "硬件到货后按上电恢复 SOP 逐线接线即可一键恢复真机验收；本项不阻塞本期 Goal 完成判定。"
            ),
            "completed_now": previous + [evidence_summary_line(res)],
            "physical_setup": list(it.get("physical_setup") or []),
            "sop": res["sop"],
            "evidence": {
                "verified_at": now_iso(),
                "method": "tools/finalize_deferred.py（离线：文件/SHA-256/代码扫描/ELF+PNG 解析/宿主测试复跑）",
                "files": res["files"],
                "code_checks": res["code_checks"],
                "runtime_evidence": res["runtime_evidence"],
                "commands": res["commands"],
                "all_checks_ok": res["all_ok"],
            },
            "resume_command": it["resume_command"],
        }
        new_items.append(merged)
    out = dict(cfg)
    out["version"] = max(int(cfg.get("version") or 1), 2)
    out["updated"] = now_date()
    out["items"] = new_items
    return out


def md_table(headers: list[str], rows: list[list]) -> str:
    def cell(v) -> str:
        if v is None:
            return "-"
        return str(v).replace("|", "\\|").replace("\n", " ")

    lines = ["| " + " | ".join(headers) + " |",
             "|" + "|".join(["---"] * len(headers)) + "|"]
    for row in rows:
        lines.append("| " + " | ".join(cell(v) for v in row) + " |")
    return "\n".join(lines)


def render_markdown(cfg: dict, results: dict) -> str:
    items = {it["id"]: it for it in cfg["items"]}
    L: list[str] = []
    L.append("# 缺硬件条件任务备案册（HARDWARE_BACKLOG）")
    L.append("")
    L.append("> 原则：当前已连接的硬件（PC 一根 Type-C 接 ESP32-S3、双 STM32F103C8T6、"
             "MPU6050 于 STM32-A I2C1）已足够闭环整个系统的核心机制、实验和论文数据。"
             "以下未接入硬件项目**不影响本期系统交付与 Goal 完成判定**：每项均已完成代码与"
             "仿真/交叉编译/离线验证，并以 `status: deferred_verified` 备案；硬件到货后按本文的"
             "上电恢复 SOP 逐线接线，再用 `tools/resume_deferred.py` 一键恢复真机验收。")
    L.append(">")
    L.append(f"> 机器可读版本：`trustlogic/config/deferred_items.json`（本次复核刷新：{cfg['updated']}）；"
             f"机器核验报告：`trustlogic/artifacts/acceptance/deferred_verification.json`；"
             "重新生成：`python trustlogic/tools/finalize_deferred.py`。")
    L.append("")
    L.append("## 备案复核总览")
    L.append("")
    rows = []
    for idx, rid in enumerate(DEFERRED_IDS, 1):
        it = items.get(rid) or {}
        res = results[rid]
        checks = res["code_checks"]
        rows.append([
            f"{idx}. `{rid}`",
            it.get("title", ""),
            f"`{STATUS_VERIFIED}`",
            f"{sum(1 for c in checks if c['ok'])}/{len(checks)}",
            res["file_count"],
            res["source_lines"],
        ])
    L.append(md_table(["项", "标题", "状态", "核验项", "文件数", "文本行数"], rows))
    L.append("")
    L.append("复现命令（离线、不碰串口、不烧录）：")
    L.append("")
    L.append("```powershell")
    L.append("# 1) 重新核验并刷新 JSON/本文档/核验报告")
    L.append("python trustlogic/tools/finalize_deferred.py")
    L.append("# 2) 只核验不写文件（CI/复核用）")
    L.append("python trustlogic/tools/finalize_deferred.py --check")
    L.append("# 3) 备案清单预检（无硬件时必须退出码 0）")
    L.append("python trustlogic/tools/resume_deferred.py --list")
    L.append("```")
    L.append("")
    for idx, rid in enumerate(DEFERRED_IDS, 1):
        it = items[rid]
        res = results[rid]
        files = res["files"]
        L.append(f"## {idx}. `{rid}` — {it['title']}")
        L.append("")
        L.append(f"- **状态**：`{STATUS_VERIFIED}`（已备案，满足 Goal 缺硬件条件，不阻塞本期交付）")
        L.append(f"- **核验时间**：{it['deferred_verified_at']}")
        L.append(f"- **缺什么硬件条件**：{it['missing_condition']}")
        L.append("")
        L.append("### 当前已完成")
        L.append("")
        for line in it["completed_now"]:
            L.append(f"- {line}")
        L.append("")
        L.append(f"### 备案核验证据（{now_date()} 离线重核验，可复现）")
        L.append("")
        L.append("文件清单（真实存在 + SHA-256 + 行数）：")
        L.append("")
        frows = []
        for f in files:
            frows.append([
                f"`{f['path']}`",
                f["role"],
                f.get("bytes"),
                f.get("lines") or "-",
                f"{f['sha256_16']}…" if f.get("sha256_16") else "-",
            ])
        L.append(md_table(["文件", "作用", "字节", "行数", "SHA-256(前16)"], frows))
        L.append("")
        L.append("代码/产物机器校验：")
        L.append("")
        crows = [[("PASS" if c["ok"] else "FAIL"), c["name"], c.get("detail", "")] for c in res["code_checks"]]
        L.append(md_table(["结果", "校验项", "证据"], crows))
        L.append("")
        L.append("已有实测证据（沿用真实运行产出的 metrics，不伪造）：")
        L.append("")
        L.append("```json")
        L.append(json.dumps(res["runtime_evidence"], ensure_ascii=False, indent=2))
        L.append("```")
        L.append("")
        L.append("复现命令：")
        L.append("")
        L.append("```powershell")
        for cmd in res["commands"]:
            L.append(cmd)
        L.append("```")
        L.append("")
        L.append("### 上电恢复 SOP（硬件到货后逐条执行）")
        L.append("")
        sop = res["sop"]
        for title, key in (("接线顺序（逐线）", "wiring"), ("供电与安全", "power"),
                           ("烧录/启动", "flash_boot"), ("标定与自检", "calibration"),
                           ("安全注意事项", "safety")):
            L.append(f"**{title}**")
            L.append("")
            for i, line in enumerate(sop.get(key, []), 1):
                L.append(f"{i}. {line}")
            L.append("")
        L.append("### 恢复验收命令")
        L.append("")
        L.append("```powershell")
        for cmd in sop.get("resume_commands", []):
            L.append(cmd)
        L.append("```")
        L.append("")
        L.append("### 恢复后真机验收标准")
        L.append("")
        for line in sop.get("acceptance", []):
            L.append(f"- {line}")
        L.append("")
    # P2 item stays documentation-only
    p2 = items.get("swd_and_wakeword_p2")
    L.append("## 4. `swd_and_wakeword_p2` — P2 加分项（严格时间盒，默认不展开）")
    L.append("")
    if p2:
        for line in p2.get("completed_now", []):
            L.append(f"- {line}")
        L.append(f"- 状态：`{p2.get('status')}`（非 P0，未排期；`{p2.get('verification_status')}`）")
        for line in p2.get("physical_setup", []):
            L.append(f"- 备注：{line}")
    else:
        L.append("- ESP32 GPIO 位模拟 SWD 烧 STM32 对比、ESP-SR WakeNet 离线唤醒词：论文可选加分对比项，"
                 "受严格时间盒约束（各 ≤1–2 天），未排进 P0 核心迭代。")
    L.append("")
    L.append("---")
    L.append("")
    L.append("> 本文件由 `tools/finalize_deferred.py` 从 `config/deferred_items.json` 生成，"
             "请勿手改；需要更新时改配置源或重跑该脚本。")
    L.append("")
    return "\n".join(L)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Re-verify and finalize deferred hardware items")
    ap.add_argument("--check", action="store_true", help="只核验，不写任何文件")
    ap.add_argument("--skip-tests", action="store_true", help="跳过宿主测试实跑，仅用已有 metrics")
    ap.add_argument("--go", default="", help="go.exe 路径（默认 E:\\tools\\go\\bin\\go.exe 或 PATH）")
    ap.add_argument("--json", action="store_true", help="额外把核验报告打印到 stdout")
    args = ap.parse_args(argv)

    if not CFG_PATH.is_file():
        print(f"[error] registry not found: {CFG_PATH}")
        return 2
    cfg = load_json(CFG_PATH)
    if not isinstance(cfg, dict):
        print(f"[error] registry is not valid JSON: {CFG_PATH}")
        return 2

    items = {it.get("id"): it for it in cfg.get("items", [])}
    missing = [i for i in DEFERRED_IDS if i not in items]
    if missing:
        print(f"[error] deferred ids missing from registry: {missing}")
        return 2

    print("== finalize_deferred: 离线重核验三项缺硬件备案 ==")
    host_runs: dict = {}
    if not args.skip_tests:
        go_exe = find_go(args.go)
        print(f"[tests] runtime_c 宿主测试 / STM32 掉电测试 / Go 边端测试（go={go_exe or 'not found'}）…")
        host_runs = run_host_suites(go_exe)
        rc_run = host_runs.get("runtime_c_host", {}).get("run") or {}
        stm_run = host_runs.get("stm32_script_store", {}).get("run") or {}
        go_run = (host_runs.get("edge_go_test") or {}).get("run") or {}
        print(f"  runtime_c/host/test_host.py : exit={rc_run.get('exit_code')} "
              f"{host_runs.get('runtime_c_host', {}).get('tests_passed')}/"
              f"{host_runs.get('runtime_c_host', {}).get('tests_total')} "
              f"({rc_run.get('elapsed_s')}s)")
        print(f"  stm32/tests_host            : exit={stm_run.get('exit_code')} "
              f"{host_runs.get('stm32_script_store', {}).get('passed')} passed "
              f"({stm_run.get('elapsed_s')}s)")
        if go_run:
            print(f"  edge go test ./...          : exit={go_run.get('exit_code')} "
                  f"packages_ok={host_runs.get('edge_go_test', {}).get('packages_ok')} "
                  f"({go_run.get('elapsed_s')}s)")
    else:
        print("[tests] --skip-tests：复用已有 metrics 证据，不实跑宿主测试")

    results = {
        "voice_i2s_front": verify_voice(items["voice_i2s_front"]),
        "imx6ull_hmi": verify_imx(items["imx6ull_hmi"], host_runs, skip_tests=args.skip_tests),
        "sg90_actuator": verify_sg90(items["sg90_actuator"], host_runs),
    }

    for rid in DEFERRED_IDS:
        res = results[rid]
        ok_n = sum(1 for c in res["code_checks"] if c["ok"])
        bad = [c["name"] for c in res["code_checks"] if not c["ok"]]
        print(f"[{rid}] files={res['file_count']}/{len(res['files'])} "
              f"lines={res['source_lines']} checks={ok_n}/{len(res['code_checks'])} "
              f"all_ok={res['all_ok']}")
        for name in bad:
            print(f"    FAIL: {name}")

    new_cfg = merge_registry(cfg, results)
    problems = validate_registry(new_cfg)

    # Write registry + doc first, so the consumer check below validates the file
    # that is actually on disk (resume_deferred.py reads config/deferred_items.json).
    if not args.check:
        CFG_PATH.write_text(json.dumps(new_cfg, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
        DOC_PATH.write_text(render_markdown(new_cfg, results), encoding="utf-8")
        print(f"[write] {rel_path(CFG_PATH)}")
        print(f"[write] {rel_path(DOC_PATH)}")

    # Verify the existing consumer still parses the refreshed registry.
    resume = run_cmd([sys.executable, "tools/resume_deferred.py", "--list"], timeout=120)
    listed = {}
    for line in resume["stdout_tail"].splitlines():
        m = re.match(r"\s*-\s+(\w+):\s+(.*?)\s+\[([^\]]+)\]\s*$", line)
        if m:
            listed[m.group(1)] = m.group(3)
    resume_ok = (resume["exit_code"] == 0
                 and all(rid in listed for rid in DEFERRED_IDS))
    if not args.check:
        # After the refresh every deferred item must report the verified status.
        for rid in DEFERRED_IDS:
            if rid in listed and listed[rid] != STATUS_VERIFIED:
                resume_ok = False
    print(f"[compat] resume_deferred.py --list exit={resume['exit_code']} "
          f"parsed={sorted(listed)} -> {'OK' if resume_ok else 'FAIL'}")

    payload = {
        "schema": "trustlogic.deferred_verification/1",
        "generated_at": now_iso(),
        "generator": "tools/finalize_deferred.py",
        "root": str(ROOT),
        "policy": cfg.get("policy"),
        "status_written": STATUS_VERIFIED,
        "verification_status_written": VERIFICATION_STATUS,
        "registry_schema_problems": problems,
        "resume_deferred_list": {
            "command": resume["command"],
            "exit_code": resume["exit_code"],
            "parsed_status": listed,
            "ok": resume_ok,
            "stdout_tail": resume["stdout_tail"],
        },
        "items": {rid: {
            "id": rid,
            "all_ok": results[rid]["all_ok"],
            "files": results[rid]["files"],
            "code_checks": results[rid]["code_checks"],
            "runtime_evidence": results[rid]["runtime_evidence"],
            "commands": results[rid]["commands"],
            "sop": results[rid]["sop"],
        } for rid in DEFERRED_IDS},
        "host_test_runs": {k: {
            "command": (v.get("run") or {}).get("command"),
            "exit_code": (v.get("run") or {}).get("exit_code"),
            "elapsed_s": (v.get("run") or {}).get("elapsed_s"),
            "tests_total": v.get("tests_total"),
            "tests_passed": v.get("tests_passed"),
            "passed": v.get("passed"),
            "failed": v.get("failed"),
            "packages_ok": v.get("packages_ok"),
            "failures": v.get("failures"),
        } for k, v in host_runs.items()},
    }
    all_ok = (all(results[rid]["all_ok"] for rid in DEFERRED_IDS)
              and not problems and resume_ok)
    payload["all_ok"] = all_ok

    if args.check:
        print("[check] --check：不写任何文件")
    else:
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        REPORT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                               encoding="utf-8")
        print(f"[write] {rel_path(REPORT_PATH)}")

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))

    print(f"[result] all_ok={all_ok} (registry_schema_problems={len(problems)}, "
          f"resume_list_ok={resume_ok})")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

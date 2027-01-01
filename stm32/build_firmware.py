#!/usr/bin/env python3
"""One-shot cross-build driver for the TrustLogic STM32F103C8T6 node firmware.

Why a Python driver instead of CMake: the ARM toolchain, the STM32Cube F1
repository and the MinGW host tools all live at fixed absolute Windows paths.
A ~500 line Python "make" keeps every flag, include path and object name under
explicit control, builds the two node variants in lock-step and can rebuild the
core static library only when a core source actually changed (which is what
makes link_user_hook.py a ~1 s operation).

Output per node:
    stm32/build_A/  (NODE_ID=1)  or  stm32/build_B/  (NODE_ID=2)
        obj/*.o
        generated/hmac_key.h
        libtrustlogic_core.a          <- every core object except user_hook/startup
        app.elf / app.map
        app_nodeA.bin / app_nodeB.bin
    stm32/out/app_nodeA.bin, app_nodeB.bin   <- real runtime_c/src link only

If trustlogic/runtime_c/src/{safevm,validator,safety,crypto_mini}.c are not all
present yet, the driver builds the firmware into stm32/build_stub_only/ with
clearly named *temporary* link stubs so the object files, the linker script and
the flash/RAM budget can still be validated. Stub images are NEVER copied to
stm32/out/ and are never called a deliverable.

Usage:
    python stm32/build_firmware.py                 # both nodes, real link
    python stm32/build_firmware.py --node 1
    python stm32/build_firmware.py --stub          # forced stub link validation
    python stm32/build_firmware.py --clean
    python stm32/build_firmware.py --hmac-key-hex 0102..20 --build-id 0x10807
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

STM32 = Path(__file__).resolve().parent
TL = STM32.parent
RUNTIME = TL / "runtime_c"
APP = STM32 / "app"
LINKER = STM32 / "linker" / "linker.ld"
OUT = STM32 / "out"

TOOL_BIN = Path("E:/tools/arm-gnu/xpack-arm-none-eabi-gcc-13.3.1-1.1/bin")
GCC = TOOL_BIN / "arm-none-eabi-gcc.exe"
AR = TOOL_BIN / "arm-none-eabi-ar.exe"
OBJCOPY = TOOL_BIN / "arm-none-eabi-objcopy.exe"
SIZE = TOOL_BIN / "arm-none-eabi-size.exe"
OBJDUMP = TOOL_BIN / "arm-none-eabi-objdump.exe"
NM = TOOL_BIN / "arm-none-eabi-nm.exe"

FW = Path(
    os.environ.get(
        "F1_FW_PATH",
        r"C:\Users\dead_fish__\STM32Cube\Repository\STM32Cube_FW_F1_V1.8.7",
    )
)

RUNTIME_CORE = [
    RUNTIME / "src" / "safevm.c",
    RUNTIME / "src" / "validator.c",
    RUNTIME / "src" / "safety.c",
    RUNTIME / "src" / "crypto_mini.c",
]
RUNTIME_PROTO = [RUNTIME / "proto" / "cobs.c", RUNTIME / "proto" / "crc16.c"]

APP_SRCS = [
    APP / "main.c",
    APP / "board.c",
    APP / "fault.c",
    APP / "stm32_it.c",
    APP / "stm32f1xx_hal_msp.c",
    APP / "script_store.c",
    APP / "flash_port_stm32.c",
    APP / "tasks_sensor.c",
    APP / "tasks_control.c",
    APP / "tasks_comm.c",
    APP / "proto_link.c",
    APP / "pkg_ops.c",
    APP / "vmtest.c",
]
DEFAULT_HOOK = APP / "user_hook_default.c"

# CMSIS device system file (SystemInit / SystemCoreClock / prescaler tables).
CMSIS_SRC_DIR = FW / "Drivers" / "CMSIS" / "Device" / "ST" / "STM32F1xx" / "Source" / "Templates"
CMSIS_SRCS = [CMSIS_SRC_DIR / "system_stm32f1xx.c"]

HAL_SRCS = [
    "stm32f1xx_hal.c",
    "stm32f1xx_hal_cortex.c",
    "stm32f1xx_hal_rcc.c",
    "stm32f1xx_hal_rcc_ex.c",
    "stm32f1xx_hal_gpio.c",
    "stm32f1xx_hal_uart.c",
    "stm32f1xx_hal_i2c.c",
    "stm32f1xx_hal_tim.c",
    "stm32f1xx_hal_tim_ex.c",
    "stm32f1xx_hal_flash.c",
    "stm32f1xx_hal_flash_ex.c",
    "stm32f1xx_hal_dma.c",
    "stm32f1xx_hal_pwr.c",
]

HAL_SRC_DIR = FW / "Drivers" / "STM32F1xx_HAL_Driver" / "Src"
HAL_INC = FW / "Drivers" / "STM32F1xx_HAL_Driver" / "Inc"
CMSIS_DEV_INC = FW / "Drivers" / "CMSIS" / "Device" / "ST" / "STM32F1xx" / "Include"
CMSIS_INC = FW / "Drivers" / "CMSIS" / "Include"
RTOS = FW / "Middlewares" / "Third_Party" / "FreeRTOS" / "Source"
RTOS_INC = RTOS / "include"
RTOS_PORT = RTOS / "portable" / "GCC" / "ARM_CM3"
STARTUP = (
    FW
    / "Drivers"
    / "CMSIS"
    / "Device"
    / "ST"
    / "STM32F1xx"
    / "Source"
    / "Templates"
    / "gcc"
    / "startup_stm32f103xb.s"
)
RTOS_SRCS = [
    RTOS / "tasks.c",
    RTOS / "queue.c",
    RTOS / "list.c",
    RTOS_PORT / "port.c",
    RTOS / "portable" / "MemMang" / "heap_4.c",
]

DEFAULT_HMAC_KEY_HEX = "0102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f20"
DEFAULT_BUILD_ID = "0x00010807"

FLASH_BUDGET = 61440
RAM_BUDGET = 20480

BASE_FLAGS = [
    "-mcpu=cortex-m3",
    "-mthumb",
    "-Os",
    "-ffunction-sections",
    "-fdata-sections",
    "-fno-common",
    "-Wall",
    "-Wextra",
    "-Wno-unused-parameter",
    "-std=gnu11",
    "-DSTM32F103xB",
    "-DUSE_HAL_DRIVER",
]


# --------------------------------------------------------------------- config


@dataclass
class NodeCfg:
    node: int
    build_dir: Path
    stub: bool

    @property
    def letter(self) -> str:
        return "A" if self.node == 1 else "B"

    @property
    def obj_dir(self) -> Path:
        return self.build_dir / "obj"

    @property
    def gen_dir(self) -> Path:
        return self.build_dir / "generated"

    @property
    def lib(self) -> Path:
        return self.build_dir / "libtrustlogic_core.a"

    @property
    def elf(self) -> Path:
        return self.build_dir / f"app_node{self.letter}.elf"

    @property
    def bin(self) -> Path:
        return self.build_dir / f"app_node{self.letter}.bin"

    @property
    def map_file(self) -> Path:
        return self.build_dir / f"app_node{self.letter}.map"


def node_cfg(node: int, stub: bool) -> NodeCfg:
    if stub:
        return NodeCfg(node, STM32 / "build_stub_only" / f"node{node}", True)
    return NodeCfg(node, STM32 / f"build_{'A' if node == 1 else 'B'}", False)


def include_dirs(cfg: NodeCfg) -> list[str]:
    return [
        str(APP),
        str(RUNTIME / "include"),
        str(RUNTIME / "proto"),
        str(HAL_INC),
        str(CMSIS_DEV_INC),
        str(CMSIS_INC),
        str(RTOS_INC),
        str(RTOS_PORT),
        str(cfg.gen_dir),
    ]


def defs(cfg: NodeCfg, build_id: str) -> list[str]:
    return [
        f"-DTRUSTLOGIC_NODE_ID={cfg.node}",
        f"-DTRUSTLOGIC_BUILD_ID={build_id}",
    ]


# ------------------------------------------------------------------- helpers


def run(cmd: list[str], verbose: bool = False, check: bool = True) -> subprocess.CompletedProcess:
    if verbose:
        print("+ " + " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if check and proc.returncode != 0:
        sys.stderr.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        raise SystemExit(f"error: command failed ({proc.returncode}): {cmd[0]}")
    return proc


def require_tools() -> None:
    missing = [str(p) for p in (GCC, AR, OBJCOPY, SIZE, OBJDUMP) if not p.is_file()]
    if missing:
        raise SystemExit("error: missing ARM toolchain binaries:\n  " + "\n  ".join(missing))
    for p in (LINKER, STARTUP):
        if not p.is_file():
            raise SystemExit(f"error: missing required file: {p}")


def obj_path(cfg: NodeCfg, group: str, src: Path) -> Path:
    return cfg.obj_dir / f"{group}_{src.stem}.o"


def write_hmac_header(cfg: NodeCfg, key_hex: str) -> None:
    cfg.gen_dir.mkdir(parents=True, exist_ok=True)
    key = bytes.fromhex(key_hex)
    if len(key) != 32:
        raise SystemExit(f"error: HMAC key must be 32 bytes, got {len(key)}")
    body = ", ".join(f"0x{b:02X}" for b in key)
    text = (
        "/* AUTO-GENERATED by stm32/build_firmware.py - do not edit. */\n"
        "#ifndef TRUSTLOGIC_HMAC_KEY_H\n"
        "#define TRUSTLOGIC_HMAC_KEY_H\n"
        f"#define TRUSTLOGIC_HMAC_KEY {{ {body} }}\n"
        "#endif\n"
    )
    path = cfg.gen_dir / "hmac_key.h"
    if not path.exists() or path.read_text(encoding="utf-8") != text:
        path.write_text(text, encoding="utf-8")


STUB_SOURCE = r"""/* TEMPORARY LINK STUB - NOT PART OF THE DELIVERABLE.
 * Generated by stm32/build_firmware.py only when the runtime_c source files are
 * absent. It exists solely to validate compile flags, the linker script, the
 * vector table and the flash/RAM budget of the firmware application layer.
 */
#include <string.h>
#include "safevm.h"
#include "crypto_mini.h"
#include "safevm_abi.h"

int safevm_load(SvmContext *vm, const uint8_t *body, size_t body_len,
                uint16_t max_steps_per_tick, uint8_t allow_backward,
                uint8_t skip_caps, uint32_t caps_read, uint32_t caps_write) {
    memset(vm, 0, sizeof(*vm));
    if (body == 0 || body_len < 2) return SVM_ERR_CORRUPT_BODY;
    vm->init_len = (uint16_t)(body[0] | ((uint16_t)body[1] << 8));
    vm->main_code = body;
    vm->main_len = (uint16_t)(body_len - 2u);
    vm->max_steps = max_steps_per_tick;
    vm->allow_backward = allow_backward;
    vm->skip_caps = skip_caps;
    vm->caps_read = caps_read;
    vm->caps_write = caps_write;
    return SVM_RET_OK;
}
void safevm_reset_state(SvmContext *vm) {
    vm->sp = 0; vm->pc = 0; vm->stopped = 0; vm->wake_ms = 0; vm->last_steps = 0;
}
int safevm_validate_body(const uint8_t *body, size_t body_len, uint16_t max_steps,
                         uint8_t allow_backward, uint8_t skip_caps,
                         uint32_t caps_read, uint32_t caps_write) {
    (void)body; (void)max_steps; (void)allow_backward; (void)skip_caps;
    (void)caps_read; (void)caps_write;
    return (body != 0 && body_len >= 2) ? SVM_VAL_OK : SVM_VAL_BAD_BODY_LEN;
}
int safevm_validate_pkg_fields(const PkgHeader *hdr, const uint8_t *body,
                               uint32_t granted_caps_read, uint32_t granted_caps_write) {
    (void)hdr; (void)body; (void)granted_caps_read; (void)granted_caps_write;
    return SVM_VAL_OK;
}
int safevm_init_vars(SvmContext *vm, uint32_t now_ms) {
    (void)now_ms;
    vm->initialized = 1;
    return SVM_RET_OK;
}
int safevm_run_tick(SvmContext *vm, const InputImage *in, OutputImage *out, uint32_t now_ms) {
    (void)in;
    vm->last_steps = 1;
    vm->total_steps++;
    if (out->servo1_cdeg == 0) out->servo1_cdeg = SAFETY_SERVO_HOME_CDEG;
    return ((int32_t)(now_ms - vm->wake_ms) >= 0) ? SVM_RET_OK : SVM_RET_WAITING;
}
void safety_init_state(SafetyState *st) {
    memset(st, 0, sizeof(*st));
    st->last_servo1_cdeg = SAFETY_SERVO_HOME_CDEG;
    st->last_servo2_cdeg = SAFETY_SERVO_HOME_CDEG;
    st->tilt_warn_cdeg = 2000u;
    st->last_event_ms = 0xFFFFFFFFu - 1000000u;
}
void safety_apply(const InputImage *in, OutputImage *out, uint32_t now_ms,
                  uint32_t period_ms, SafetyState *st, uint8_t *safety_modified) {
    (void)in; (void)now_ms; (void)period_ms;
    if (out->servo1_cdeg < SAFETY_SERVO_MIN_CDEG) out->servo1_cdeg = SAFETY_SERVO_MIN_CDEG;
    if (out->servo1_cdeg > SAFETY_SERVO_MAX_CDEG) out->servo1_cdeg = SAFETY_SERVO_MAX_CDEG;
    st->last_servo1_cdeg = out->servo1_cdeg;
    *safety_modified = 0;
}
uint32_t crc32_ieee(const uint8_t *data, size_t len) {
    uint32_t c = 0xFFFFFFFFu;
    for (size_t i = 0; i < len; i++) {
        c ^= data[i];
        for (int b = 0; b < 8; b++) c = (c >> 1) ^ (0xEDB88320u & (uint32_t)(-(int32_t)(c & 1u)));
    }
    return ~c;
}
void sha256_digest(const uint8_t *data, size_t len, uint8_t out32[32]) {
    (void)data; (void)len; memset(out32, 0, 32);
}
void hmac_sha256(const uint8_t *key, size_t key_len, const uint8_t *msg,
                 size_t msg_len, uint8_t out32[32]) {
    (void)key; (void)key_len; (void)msg; (void)msg_len; memset(out32, 0xAA, 32);
}
int const_time_eq(const uint8_t *a, const uint8_t *b, size_t n) {
    uint8_t r = 0;
    for (size_t i = 0; i < n; i++) r |= (uint8_t)(a[i] ^ b[i]);
    return r == 0;
}
"""


def ensure_stub_sources(cfg: NodeCfg) -> list[Path]:
    stub_dir = cfg.build_dir / "stubs"
    stub_dir.mkdir(parents=True, exist_ok=True)
    path = stub_dir / "runtime_core_stub.c"
    if not path.exists() or path.read_text(encoding="utf-8") != STUB_SOURCE:
        path.write_text(STUB_SOURCE, encoding="utf-8")
    return [path]


# ------------------------------------------------------------------- compile


def core_items(cfg: NodeCfg) -> list[tuple[str, Path]]:
    """Every core source (everything except the user_hook implementation)."""
    items: list[tuple[str, Path]] = [("app", s) for s in APP_SRCS]
    items += [("cmsis", s) for s in CMSIS_SRCS]
    items += [("hal", HAL_SRC_DIR / s) for s in HAL_SRCS]
    items += [("rtos", s) for s in RTOS_SRCS]
    items += [("rt", s) for s in RUNTIME_PROTO]
    if cfg.stub:
        items += [("stub", s) for s in ensure_stub_sources(cfg)]
    else:
        items += [("rt", s) for s in RUNTIME_CORE]
    return items


def compile_objects(
    cfg: NodeCfg,
    build_id: str,
    items: list[tuple[str, Path]],
    verbose: bool,
    jobs: int,
) -> list[Path]:
    """Compile (in parallel) a list of (group, source) pairs into .o files.

    Application sources are compiled with -Werror so the firmware stays
    warning-free; vendor/FreeRTOS/runtime sources are only reported.
    """
    cfg.obj_dir.mkdir(parents=True, exist_ok=True)
    base = [str(GCC)] + BASE_FLAGS + defs(cfg, build_id) + [
        f"-I{d}" for d in include_dirs(cfg)
    ]
    jobs_list = [(g, s, obj_path(cfg, g, s)) for g, s in items]

    def one(job: tuple[str, Path, Path]) -> tuple[str, str]:
        group, src, obj = job
        if not src.is_file():
            return (str(src), f"missing source file: {src}")
        cmd = base + ["-c", str(src), "-o", str(obj)]
        if group == "app" and not cfg.stub:
            cmd.append("-Werror")
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            return (str(src), (proc.stdout or "") + (proc.stderr or ""))
        if proc.stderr.strip():
            return (str(src), "WARNING: " + proc.stderr.strip())
        return ("", "")

    errors: list[str] = []
    warnings: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        for src_name, msg in pool.map(one, jobs_list):
            if not msg:
                continue
            if msg.startswith("WARNING: "):
                warnings.append(f"{src_name}: {msg[9:]}")
            else:
                errors.append(f"{src_name}:\n{msg}")
    for w in warnings:
        print(f"[warn] {w}")
    if errors:
        for e in errors:
            sys.stderr.write(e + "\n")
        raise SystemExit(f"error: {len(errors)} compilation failure(s)")
    return [obj_path(cfg, g, s) for g, s in items]


def startup_object(cfg: NodeCfg) -> Path:
    obj = cfg.obj_dir / "startup_stm32f103xb.o"
    run([str(GCC)] + BASE_FLAGS[:2] + ["-c", str(STARTUP), "-o", str(obj)], False)
    return obj


def compile_core(cfg: NodeCfg, build_id: str, verbose: bool, jobs: int) -> list[Path]:
    """Build libtrustlogic_core.a from all non-user_hook objects."""
    write_hmac_header(cfg, CFG_HMAC_KEY)
    objs = compile_objects(cfg, build_id, core_items(cfg), verbose, jobs)
    write_archive(cfg, objs, verbose)
    return objs


def compile_hook(
    cfg: NodeCfg, build_id: str, hook_src: Path, verbose: bool, obj_name: str = "user_hook.o"
) -> Path:
    cfg.obj_dir.mkdir(parents=True, exist_ok=True)
    obj = cfg.obj_dir / obj_name
    cmd = [str(GCC)] + BASE_FLAGS + defs(cfg, build_id) + [
        f"-I{d}" for d in include_dirs(cfg)
    ]
    if not cfg.stub:
        cmd.append("-Werror")
    cmd += ["-c", str(hook_src), "-o", str(obj)]
    proc = run(cmd, verbose, check=False)
    if proc.returncode != 0:
        sys.stderr.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        raise SystemExit(f"error: failed to compile user hook {hook_src}")
    if proc.stderr.strip():
        print(f"[warn] {hook_src}: {proc.stderr.strip()}")
    return obj


def core_is_fresh(cfg: NodeCfg) -> bool:
    """True when libtrustlogic_core.a and the startup object are up to date."""
    startup = cfg.obj_dir / "startup_stm32f103xb.o"
    if not cfg.lib.is_file() or not startup.is_file():
        return False
    newest_src = 0.0
    for _, src in core_items(cfg):
        if src.is_file():
            newest_src = max(newest_src, src.stat().st_mtime)
    for extra in (LINKER, STARTUP, *[p for p in [DEFAULT_HOOK]]):
        if extra.is_file():
            newest_src = max(newest_src, extra.stat().st_mtime)
    return cfg.lib.stat().st_mtime >= newest_src and startup.stat().st_mtime >= newest_src


def compile_all(
    cfg: NodeCfg,
    build_id: str,
    hook_src: Path,
    verbose: bool,
    jobs: int,
) -> tuple[list[Path], Path, Path]:
    """Compile every source. Returns (core_objects, startup_object, hook_object)."""
    core_objs = compile_core(cfg, build_id, verbose, jobs)
    startup_obj = startup_object(cfg)
    hook_obj = compile_hook(cfg, build_id, hook_src, verbose)
    return (core_objs, startup_obj, hook_obj)


CFG_HMAC_KEY = DEFAULT_HMAC_KEY_HEX


def write_archive(cfg: NodeCfg, core_objs: Iterable[Path], verbose: bool) -> None:
    if cfg.lib.exists():
        cfg.lib.unlink()
    run([str(AR), "rcs", str(cfg.lib), *[str(o) for o in core_objs]], verbose)


# ---------------------------------------------------------------------- link


LAST_MEMORY_USAGE: dict[str, int] = {}

# The CMSIS startup file defines every vector as `.weak X / .thumb_set X,
# Default_Handler`. The linker therefore does NOT consider those symbols
# undefined, and a strong definition living inside libtrustlogic_core.a would
# never be extracted (the firmware would silently run Default_Handler loops).
# These -u options force the archive member that holds the real handlers (and
# the newlib _init hook) into the image. Verified after every link by checking
# the vector table and symbol addresses.
FORCE_UNDEFINED = [
    "SysTick_Handler",
    "USART1_IRQHandler",
    "USART3_IRQHandler",
    "HardFault_Handler",
    "MemManage_Handler",
    "BusFault_Handler",
    "UsageFault_Handler",
    "_init",
    "_fini",
    # HAL peripheral *_MspInit callbacks also ship as weak empty stubs inside the
    # HAL driver objects in libtrustlogic_core.a; without forcing them undefined
    # the linker resolves them to weak no-ops (no USART/I2C/TIM clocks or pins!).
    "HAL_MspInit",
    "HAL_UART_MspInit",
    "HAL_I2C_MspInit",
    "HAL_TIM_PWM_MspInit",
]

# Symbols that MUST end up as strong global text symbols ('T') in the linked ELF.
STRONG_TEXT_REQUIRED = (
    "HAL_MspInit",
    "HAL_UART_MspInit",
    "HAL_I2C_MspInit",
    "HAL_TIM_PWM_MspInit",
    "SysTick_Handler",
    "USART1_IRQHandler",
    "HardFault_Handler",
)


def assert_strong_symbols(elf: Path) -> None:
    proc = run([str(NM), str(elf)])
    types: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            types[parts[2]] = parts[1]
    bad = [s for s in STRONG_TEXT_REQUIRED if types.get(s) != "T"]
    if bad:
        detail = ", ".join(f"{s}(type={types.get(s)!r})" for s in bad)
        raise SystemExit(
            f"error: required strong symbols linked as weak/missing in {elf}: {detail}. "
            "Check FORCE_UNDEFINED in build_firmware.py."
        )


def link_artifacts(
    cfg: NodeCfg,
    hook_obj: Path,
    startup_obj: Path,
    elf: Path,
    bin_path: Path,
    map_file: Path,
    verbose: bool,
) -> None:
    """Link startup.o (+ user_hook.o) + libtrustlogic_core.a + newlib."""
    cmd = [
        str(GCC),
        "-mcpu=cortex-m3",
        "-mthumb",
        "-Os",
        # Our own vector table + Reset_Handler own the startup path; without this
        # the toolchain's crt0.o gets linked and drags in newlib stdio/atexit
        # (~2.6 KiB of .bss) that a bare-metal firmware never needs.
        "-nostartfiles",
        "-Wl,--gc-sections",
        "-Wl,--no-warn-rwx-segments",
        f"-Wl,-Map={map_file}",
        "-Wl,--print-memory-usage",
        "-T",
        str(LINKER),
        "-o",
        str(elf),
        *[f"-Wl,-u,{sym}" for sym in FORCE_UNDEFINED],
        str(startup_obj),
        str(hook_obj),
        str(cfg.lib),
        "-lc",
        "-lgcc",
        "-lnosys",
        "-lm",
    ]
    if verbose:
        print("+ " + " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        sys.stderr.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        raise SystemExit("error: link failed")
    assert_strong_symbols(elf)
    out = proc.stdout
    # Authoritative flash/RAM usage reported by the linker itself.
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0] == "FLASH:":
            LAST_MEMORY_USAGE["flash"] = int(parts[1])
        elif len(parts) >= 4 and parts[0] == "RAM:":
            LAST_MEMORY_USAGE["ram"] = int(parts[1])
    if verbose and out.strip():
        print(out.strip())
    if proc.stderr.strip():
        # newlib may emit linker notes; keep them visible but non-fatal
        if verbose:
            print(proc.stderr.strip())

    run([str(OBJCOPY), "-O", "binary", str(elf), str(bin_path)], verbose)


def link_app(cfg: NodeCfg, hook_obj: Path, startup_obj: Path, verbose: bool) -> None:
    link_artifacts(
        cfg, hook_obj, startup_obj, cfg.elf, cfg.bin, cfg.map_file, verbose
    )


def size_summary(elf: Path, bin_path: Path) -> dict:
    """Flash/RAM bytes + isr_vector placement for one linked image."""
    proc = run([str(SIZE), str(elf)])
    lines = [l for l in proc.stdout.splitlines() if l.strip()]
    if len(lines) < 2:
        raise SystemExit("error: could not parse `size` output")
    parts = lines[1].split()
    text, data, bss = int(parts[0]), int(parts[1]), int(parts[2])

    vec = {"addr": None, "size": 0}
    od = run([str(OBJDUMP), "-h", str(elf)])
    for line in od.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[1] == ".isr_vector":
            vec = {"addr": int(fields[3], 16), "size": int(fields[2], 16)}

    linker_flash = LAST_MEMORY_USAGE.get("flash")
    linker_ram = LAST_MEMORY_USAGE.get("ram")
    flash_bytes = linker_flash if linker_flash is not None else text + data
    ram_bytes = linker_ram if linker_ram is not None else data + bss
    return {
        "text": text,
        "data": data,
        "bss": bss,
        "flash_bytes": flash_bytes,
        "ram_bytes": ram_bytes,
        "flash_budget": FLASH_BUDGET,
        "ram_budget": RAM_BUDGET,
        "flash_free": FLASH_BUDGET - flash_bytes,
        "ram_free": RAM_BUDGET - ram_bytes,
        "isr_vector_addr": vec["addr"],
        "isr_vector_size": vec["size"],
        "bin_bytes": bin_path.stat().st_size if bin_path.exists() else 0,
    }


def section_sizes(cfg: NodeCfg) -> dict:
    return size_summary(cfg.elf, cfg.bin)


def check_budget(cfg: NodeCfg, sizes: dict) -> None:
    if sizes["isr_vector_addr"] != 0x08000000:
        raise SystemExit(
            f"error: .isr_vector is at {sizes['isr_vector_addr']:#x}, expected 0x08000000"
        )
    if sizes["flash_bytes"] > FLASH_BUDGET:
        raise SystemExit(
            f"error: flash usage {sizes['flash_bytes']} > {FLASH_BUDGET} bytes"
        )
    if sizes["ram_bytes"] > RAM_BUDGET:
        raise SystemExit(f"error: RAM usage {sizes['ram_bytes']} > {RAM_BUDGET} bytes")


# IRQ numbers on STM32F103C8 (RM0008 table 63); vector index = 16 + IRQn.
VECTOR_PROBES = {
    "HardFault_Handler": 3,   # exception 3
    "SysTick_Handler": 15,    # exception 15
    "USART1_IRQHandler": 16 + 37,
    "USART3_IRQHandler": 16 + 39,
}


def verify_image(cfg: NodeCfg) -> dict:
    """Assert the strong ISR handlers -- not Default_Handler -- own the vectors,
    and that no code/data section reaches the script pages at 0x0800F000."""
    nm_out = run([str(NM), "--radix=x", str(cfg.elf)]).stdout
    symbols: dict[str, int] = {}
    for line in nm_out.splitlines():
        parts = line.split()
        if len(parts) == 3:
            symbols[parts[2]] = int(parts[0], 16)

    od_out = run([str(OBJDUMP), "-s", "-j", ".isr_vector", str(cfg.elf)]).stdout
    words: list[int] = []
    for line in od_out.splitlines():
        parts = line.split()
        if len(parts) < 2 or not parts[0].lower().startswith("80"):
            continue
        for w in parts[1:]:
            if len(w) != 8 or any(c not in "0123456789abcdefABCDEF" for c in w):
                break
            # objdump prints bytes in memory order for a little-endian target.
            words.append(int.from_bytes(bytes.fromhex(w), "little"))

    default_handler = symbols.get("Default_Handler")
    vectors: dict[str, dict] = {}
    for name, idx in VECTOR_PROBES.items():
        want = symbols.get(name)
        got = words[idx] if idx < len(words) else None
        # The vector word carries the Thumb bit (|1); nm may print the raw even
        # st_value, so compare ignoring bit 0 and reject Default_Handler targets.
        ok = (
            want is not None
            and got is not None
            and (want & ~1) == (got & ~1)
            and (default_handler is None or (got & ~1) != (default_handler & ~1))
        )
        vectors[name] = {"vector_index": idx, "symbol": want, "vector": got, "ok": ok}
    bad = [n for n, v in vectors.items() if not v["ok"]]

    # No allocated section may overlap the script slots (0x0800F000..0x0800FFFF).
    od_h = run([str(OBJDUMP), "-h", str(cfg.elf)]).stdout
    overlaps = []
    for line in od_h.splitlines():
        fields = line.split()
        if len(fields) >= 7 and fields[1].startswith("."):
            try:
                size = int(fields[2], 16)
                addr = int(fields[3], 16)
            except ValueError:
                continue
            in_flash = 0x08000000 <= addr < 0x0800F000
            if size and in_flash and addr + size > 0x0800F000:
                overlaps.append((fields[1], addr, size))

    return {
        "vectors": vectors,
        "default_handler": default_handler,
        "vectors_ok": not bad,
        "script_page_overlap": overlaps,
    }


# ------------------------------------------------------------------- driver


def ram_breakdown(cfg: NodeCfg, top: int = 14) -> list[dict]:
    """Largest .data/.bss/.noinit objects, for the RAM budget report."""
    out = run([str(NM), "--print-size", "--size-sort", "--radix=d", str(cfg.elf)]).stdout
    rows: list[dict] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 4 or parts[2] not in ("b", "B", "d", "D"):
            continue
        rows.append({"name": parts[3], "bytes": int(parts[1]), "kind": parts[2]})
    rows.reverse()
    return rows[:top]


def build_node(node: int, args, verbose: bool = False) -> dict:
    stub = args.stub or not all(p.is_file() for p in RUNTIME_CORE)
    cfg = node_cfg(node, stub)
    t0 = time.time()
    cfg.build_dir.mkdir(parents=True, exist_ok=True)
    hook_src = Path(args.hook_c).resolve() if args.hook_c else DEFAULT_HOOK

    core_objs, startup_obj, hook_obj = compile_all(
        cfg, args.build_id, hook_src, verbose, args.jobs
    )
    write_archive(cfg, core_objs, verbose)
    link_app(cfg, hook_obj, startup_obj, verbose)
    sizes = section_sizes(cfg)
    check_budget(cfg, sizes)
    verified = verify_image(cfg)
    if not verified["vectors_ok"]:
        raise SystemExit(
            "error: vector table does not point at the strong firmware handlers: "
            + ", ".join(n for n, v in verified["vectors"].items() if not v["ok"])
        )
    if verified["script_page_overlap"]:
        raise SystemExit(
            f"error: flash image overlaps script pages: {verified['script_page_overlap']}"
        )
    elapsed = time.time() - t0

    info = {
        "node": node,
        "letter": cfg.letter,
        "node_id_macro": f"TRUSTLOGIC_NODE_ID={node}",
        "stub_link": stub,
        "build_dir": str(cfg.build_dir),
        "hook_source": str(hook_src),
        "elf": str(cfg.elf),
        "bin": str(cfg.bin),
        "libtrustlogic_core": str(cfg.lib),
        "map": str(cfg.map_file),
        "sizes": sizes,
        "vector_table": verified,
        "ram_top_symbols": ram_breakdown(cfg),
        "build_seconds": round(elapsed, 2),
        "core_objects": [o.name for o in core_objs],
    }
    (cfg.build_dir / "build_info.json").write_text(
        json.dumps(info, indent=2), encoding="utf-8"
    )
    print(
        f"[node {cfg.letter}] flash {sizes['flash_bytes']}/{FLASH_BUDGET} B "
        f"({100.0 * sizes['flash_bytes'] / FLASH_BUDGET:.1f}%), "
        f"RAM {sizes['ram_bytes']}/{RAM_BUDGET} B "
        f"({100.0 * sizes['ram_bytes'] / RAM_BUDGET:.1f}%), "
        f"bin {sizes['bin_bytes']} B, {elapsed:.1f} s"
    )
    print(
        f"[node {cfg.letter}] free: flash {sizes['flash_free']} B, "
        f"RAM {sizes['ram_free']} B, .isr_vector @ {sizes['isr_vector_addr']:#010x}"
    )
    return info


def publish(info: dict) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    dst = OUT / f"app_node{info['letter']}.bin"
    shutil.copyfile(info["bin"], dst)
    print(f"[out]  {dst}  ({dst.stat().st_size} bytes)")


def clean() -> None:
    for d in ("build_A", "build_B", "build_stub_only", "build_host", "out"):
        path = STM32 / d
        if path.exists():
            shutil.rmtree(path)
            print(f"[clean] removed {path}")


def check_env() -> None:
    require_tools()
    for p in (APP, RUNTIME / "include", RUNTIME / "proto", FW):
        if not p.exists():
            raise SystemExit(f"error: required directory missing: {p}")


def main(argv: list[str] | None = None) -> int:
    global CFG_HMAC_KEY
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--node", choices=["1", "2", "both"], default="both")
    ap.add_argument("--stub", action="store_true", help="force stub-only link validation")
    ap.add_argument("--hook-c", default=None, help="user_hook implementation source")
    ap.add_argument("--hmac-key-hex", default=None, help="32-byte HMAC key as hex")
    ap.add_argument("--build-id", default=None, help="fw_build_id reported in MSG_PONG")
    ap.add_argument("--clean", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--jobs", type=int, default=max(1, min(8, (os.cpu_count() or 4))))
    args = ap.parse_args(argv)

    if args.clean:
        clean()
        if not args.node:
            return 0

    check_env()
    CFG_HMAC_KEY = (
        args.hmac_key_hex
        or os.environ.get("TRUSTLOGIC_HMAC_KEY_HEX")
        or DEFAULT_HMAC_KEY_HEX
    ).strip()
    if len(bytes.fromhex(CFG_HMAC_KEY)) != 32:
        raise SystemExit("error: --hmac-key-hex must be 64 hex chars (32 bytes)")
    args.build_id = args.build_id or DEFAULT_BUILD_ID

    missing = [str(p) for p in RUNTIME_CORE if not p.is_file()]
    real_possible = not missing
    if missing and not args.stub:
        print("[warn] runtime_c/src is incomplete, falling back to STUB-ONLY link "
              "validation (NOT a deliverable):")
        for m in missing:
            print(f"       missing: {m}")

    nodes = [1, 2] if args.node == "both" else [int(args.node)]
    infos = [build_node(n, args, args.verbose) for n in nodes]

    if real_possible and not args.stub:
        for info in infos:
            publish(info)
    else:
        print("[warn] stub build: binaries stay in build_stub_only/ and are NOT "
              "published to stm32/out/")
        for info in infos:
            print(f"[stub] {info['bin']}")

    summary = {
        "mode": "real" if (real_possible and not args.stub) else "stub_only",
        "runtime_core_present": real_possible,
        "nodes": infos,
        "flash_budget": FLASH_BUDGET,
        "ram_budget": RAM_BUDGET,
        "hmac_key_hex": CFG_HMAC_KEY,
    }
    (STM32 / "build_last.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return 0 if (real_possible and not args.stub) else 3


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Fast L0/L1 relink: reuse stm32/build_<A|B>/libtrustlogic_core.a and startup.o,
compile only the new user_hook C file and link a fresh .bin at 0x08000000.

    python stm32/link_user_hook.py --hook-c my_hook.c --out-bin out_l0.bin --node 1

Link line (same linker script / flags / library order as build_firmware.py):
    arm-none-eabi-gcc -mcpu=cortex-m3 -mthumb -Os -Wl,--gc-sections
        -T stm32/linker/linker.ld
        startup_stm32f103xb.o  user_hook.o  libtrustlogic_core.a
        -lc -lgcc -lnosys -lm
startup.o is passed *explicitly* (not from the archive) so the vector table is
always pulled in and lands at 0x08000000; the archive holds every C core object
including main.c, so only the hook implementation changes.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

STM32 = Path(__file__).resolve().parent
sys.path.insert(0, str(STM32))
import build_firmware as bf  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="relink STM32 firmware with a new user_hook")
    ap.add_argument("--hook-c", required=True, help="user_hook implementation .c")
    ap.add_argument("--out-bin", required=True, help="output .bin path")
    ap.add_argument("--node", default="1", choices=["1", "2"])
    ap.add_argument("--build-id", default=bf.DEFAULT_BUILD_ID)
    ap.add_argument("--force-rebuild", action="store_true",
                    help="recompile the whole core library first")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)

    node = int(args.node)
    hook_src = Path(args.hook_c).resolve()
    if not hook_src.is_file():
        raise SystemExit(f"error: hook source not found: {hook_src}")
    bf.require_tools()

    stub = not all(p.is_file() for p in bf.RUNTIME_CORE)
    cfg = bf.node_cfg(node, stub)
    out_bin = Path(args.out_bin).resolve()
    out_bin.parent.mkdir(parents=True, exist_ok=True)
    cfg.build_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.perf_counter()
    core_rebuilt = False
    if args.force_rebuild or not bf.core_is_fresh(cfg):
        print("[link_user_hook] core library stale/missing -> full core build")
        bf.compile_core(cfg, args.build_id, args.verbose, jobs=8)
        startup_obj = bf.startup_object(cfg)
        core_rebuilt = True
    else:
        startup_obj = cfg.obj_dir / "startup_stm32f103xb.o"
    t_core = time.perf_counter()

    hook_obj = bf.compile_hook(
        cfg, args.build_id, hook_src, args.verbose, obj_name="user_hook_link.o"
    )
    elf = cfg.build_dir / "link_user_hook.elf"
    map_file = cfg.build_dir / "link_user_hook.map"
    bf.link_artifacts(cfg, hook_obj, startup_obj, elf, out_bin, map_file, args.verbose)
    t_end = time.perf_counter()

    sizes = bf.size_summary(elf, out_bin)
    bf.check_budget(cfg, sizes)
    print(
        f"[link_user_hook] node {'A' if node == 1 else 'B'} -> {out_bin} "
        f"({sizes['bin_bytes']} B)"
    )
    print(
        f"[link_user_hook] flash {sizes['flash_bytes']}/{sizes['flash_budget']} B, "
        f"RAM {sizes['ram_bytes']}/{sizes['ram_budget']} B, "
        f".isr_vector @ {sizes['isr_vector_addr']:#010x}"
    )
    print(
        f"[link_user_hook] relink {t_end - t0:.2f} s "
        f"(core {'rebuilt ' + format(t_core - t0, '.2f') if core_rebuilt else 'reused 0.00'}"
        f" s + hook compile & link {t_end - t_core:.2f} s)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

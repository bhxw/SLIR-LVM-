#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Verify the edge terminal build artefacts and write the metrics record.

Checks (all machine-verified, no self-certification):
  * the ARM cross-compiled binary is a 32-bit little-endian ELF for EM_ARM (40),
    statically linked (no PT_INTERP / PT_DYNAMIC), and non-trivially sized;
  * the four preview PNGs exist, are 1024x600 and carry enough visual content
    (> 15 KiB each);
  * the Go test log reports only passing packages;
  * the generated bitmap font contains the expected glyph counts.

Writes trustlogic/artifacts/metrics/edge_imx6ull_build.json.

Usage:
    python tools_verify_build.py --bin out/edge_linux_arm --png-dir out \
        --metrics ../artifacts/metrics/edge_imx6ull_build.json \
        --test-log out/build/test.log --go-version "go version ..." \
        [--vet-log out/build/vet.log] [--preview-log out/build/preview.log]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import struct
import sys
import time
from pathlib import Path

EM_NAMES = {40: "EM_ARM", 62: "EM_X86_64", 183: "EM_AARCH64", 3: "EM_386"}
ET_NAMES = {2: "ET_EXEC", 3: "ET_DYN", 1: "ET_REL"}
PT_INTERP = 3
PT_DYNAMIC = 2

PNG_MIN_BYTES = 15 * 1024
PNG_EXPECTED = ["page0_dashboard.png", "page1_approve.png", "page2_versions.png", "page3_security.png"]
REQUIRED = ["magic", "class32", "little_endian", "machine_arm", "elf_type_exec",
            "no_pt_interp", "no_pt_dynamic", "size_plausible"]


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_log(path: Path) -> str:
    """Read a build log, tolerating a UTF-8 BOM written by Windows PowerShell."""
    return path.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff")


def elf_checks(path: Path) -> dict:
    data = path.read_bytes()
    out: dict = {"path": str(path), "bytes": len(data), "sha256": sha256_of(path)}
    checks = {k: False for k in REQUIRED}
    detail = {}
    if len(data) < 64 or data[:4] != b"\x7fELF":
        out["error"] = "not an ELF file"
        out["checks"] = checks
        return out
    ei_class, ei_data = data[4], data[5]
    e_type = struct.unpack_from("<H", data, 16)[0]
    e_machine = struct.unpack_from("<H", data, 18)[0]
    e_version = struct.unpack_from("<I", data, 20)[0]
    checks["magic"] = data[:4] == b"\x7fELF"
    checks["class32"] = ei_class == 1
    checks["little_endian"] = ei_data == 1
    checks["machine_arm"] = e_machine == 40
    checks["elf_type_exec"] = e_type == 2
    checks["size_plausible"] = 2_000_000 <= len(data) <= 40_000_000

    program_headers = []
    interp = None
    dynamic = False
    if ei_class == 1:
        e_phoff = struct.unpack_from("<I", data, 28)[0]
        e_phentsize = struct.unpack_from("<H", data, 42)[0]
        e_phnum = struct.unpack_from("<H", data, 44)[0]
        for i in range(e_phnum):
            off = e_phoff + i * e_phentsize
            if off + 32 > len(data):
                break
            p_type = struct.unpack_from("<I", data, off)[0]
            p_offset = struct.unpack_from("<I", data, off + 4)[0]
            p_vaddr = struct.unpack_from("<I", data, off + 8)[0]
            p_filesz = struct.unpack_from("<I", data, off + 16)[0]
            program_headers.append({"type": p_type, "offset": p_offset,
                                    "vaddr": p_vaddr, "filesz": p_filesz})
            if p_type == PT_INTERP:
                interp = data[p_offset:p_offset + p_filesz].split(b"\x00")[0].decode("ascii", "replace")
            if p_type == PT_DYNAMIC:
                dynamic = True
    checks["no_pt_interp"] = interp is None
    checks["no_pt_dynamic"] = not dynamic

    out.update({
        "e_machine": e_machine,
        "e_machine_name": EM_NAMES.get(e_machine, "unknown"),
        "elf_type": e_type,
        "elf_type_name": ET_NAMES.get(e_type, "unknown"),
        "elf_class": "ELF32" if ei_class == 1 else "ELF64",
        "endianness": "little" if ei_data == 1 else "big",
        "e_version": e_version,
        "interp": interp,
        "has_pt_dynamic": dynamic,
        "program_header_count": len(program_headers),
        "static_linked": interp is None and not dynamic,
        "checks": checks,
        "checks_all_ok": all(checks.values()),
    })
    return out


def png_checks(png_dir: Path) -> list[dict]:
    out = []
    for name in PNG_EXPECTED:
        path = png_dir / name
        rec: dict = {"name": name, "path": str(path), "exists": path.is_file()}
        if not path.is_file():
            rec.update({"bytes": 0, "ok": False})
            out.append(rec)
            continue
        data = path.read_bytes()
        rec["bytes"] = len(data)
        rec["sha256"] = sha256_of(path)
        w = h = 0
        if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
            w, h = struct.unpack_from(">II", data, 16)
        rec["width"], rec["height"] = w, h
        rec["sha256_prefix"] = rec["sha256"][:16]
        rec["ok"] = w == 1024 and h == 600 and len(data) >= PNG_MIN_BYTES
        out.append(rec)
    return out


def parse_test_log(path: Path | None) -> dict:
    info = {"available": False, "packages_ok": 0, "failures": 0,
            "package_list": [], "log_tail": ""}
    if not path or not path.is_file():
        return info
    text = read_log(path)
    info["available"] = True
    for line in text.splitlines():
        if line.startswith("ok  "):
            info["packages_ok"] += 1
            info["package_list"].append(line.strip())
        elif line.startswith("FAIL") or line.startswith("--- FAIL"):
            info["failures"] += 1
    info["log_tail"] = "\n".join(text.splitlines()[-40:])
    return info


def font_stats(root: Path) -> dict:
    path = root / "internal" / "fb" / "font_bitmap_gen.go"
    rec = {"path": str(path), "exists": path.is_file()}
    if not path.is_file():
        return rec
    text = path.read_text(encoding="utf-8", errors="replace")
    m = re.search(
        r"FontStats = struct \{.*?\}\{Runes: (\d+), SmallGlyphs: (\d+), LargeGlyphs: (\d+)\}",
        text, re.S)
    rec["bytes"] = path.stat().st_size
    if m:
        rec["runes"] = int(m.group(1))
        rec["glyphs_small"] = int(m.group(2))
        rec["glyphs_large"] = int(m.group(3))
    m2 = re.search(r"pre-rendered on the PC from ([^\n]+)", text)
    if m2:
        rec["source_font"] = m2.group(1).strip()
    rec["ok"] = rec.get("runes", 0) > 200 and rec.get("glyphs_small", 0) == rec.get("runes")
    return rec


def source_stats(root: Path) -> dict:
    """Count Go sources, lines of code and unit test functions."""
    go_files = []
    test_files = []
    loc = 0
    tests = 0
    for path in sorted(root.rglob("*.go")):
        if path.name.endswith("_gen.go"):
            continue
        rel = str(path.relative_to(root)).replace("\\", "/")
        text = read_log(path)
        go_files.append(rel)
        loc += len(text.splitlines())
        if path.name.endswith("_test.go"):
            test_files.append(rel)
            tests += len(re.findall(r"^func (Test\w+)\(", text, re.M))
    vendor = [f for f in go_files if "/vendor/" in f]
    return {
        "go_files": len(go_files),
        "test_files": len(test_files),
        "lines_of_code": loc,
        "test_functions": tests,
        "vendored_files": len(vendor),
        "ok": tests >= 30 and len(vendor) == 0,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", required=True)
    ap.add_argument("--png-dir", required=True)
    ap.add_argument("--metrics", required=True)
    ap.add_argument("--test-log", default=None)
    ap.add_argument("--vet-log", default=None)
    ap.add_argument("--preview-log", default=None)
    ap.add_argument("--go-version", default="unknown")
    ap.add_argument("--target", default="linux/arm GOARM=7 CGO_ENABLED=0")
    args = ap.parse_args(argv)

    root = Path(__file__).resolve().parent
    binary = Path(args.bin)
    png_dir = Path(args.png_dir)
    metrics_path = Path(args.metrics)

    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    # ---- ELF ----
    if binary.is_file():
        elf = elf_checks(binary)
        for k in REQUIRED:
            add(f"elf_{k}", elf["checks"].get(k, False), f"{k}={elf['checks'].get(k)}")
        add("elf_static_linked", elf.get("static_linked", False),
            f"PT_INTERP={elf.get('interp')} PT_DYNAMIC={elf.get('has_pt_dynamic')}")
        add("elf_machine_is_em_arm_40", elf.get("e_machine") == 40,
            f"e_machine={elf.get('e_machine')} ({elf.get('e_machine_name')}) at ELF offset 18")
    else:
        elf = {"path": str(binary), "exists": False, "checks": {}}
        add("elf_binary_exists", False, f"missing {binary}")

    # ---- PNGs ----
    pngs = png_checks(png_dir)
    for rec in pngs:
        add(f"png_{rec['name']}_ok", rec.get("ok", False),
            f"{rec.get('bytes', 0)} B, {rec.get('width')}x{rec.get('height')}"
            + (f", >= {PNG_MIN_BYTES} B required" if not rec.get("ok") else ""))

    # ---- tests ----
    tests = parse_test_log(Path(args.test_log) if args.test_log else None)
    add("go_tests_available", tests["available"], "go test ./... log captured")
    add("go_tests_no_failures", tests["available"] and tests["failures"] == 0,
        f"packages_ok={tests['packages_ok']} failures={tests['failures']}")
    add("go_tests_all_packages_ran", tests["packages_ok"] >= 4,
        f"ok packages={tests['packages_ok']}")

    # ---- vet ----
    vet_ok = False
    vet_detail = "vet log missing"
    if args.vet_log and Path(args.vet_log).is_file():
        vt = read_log(Path(args.vet_log)).strip()
        vet_ok = vt == ""
        vet_detail = "clean" if vet_ok else vt[:500]
    add("go_vet_clean", vet_ok, vet_detail)

    # ---- preview run ----
    preview_ok = False
    preview_detail = "preview log missing"
    if args.preview_log and Path(args.preview_log).is_file():
        pt = read_log(Path(args.preview_log))
        preview_ok = "preview mode: 4 pages" in pt
        preview_detail = pt.strip().splitlines()[0] if pt.strip() else ""
    add("preview_mode_rendered_4_pages", preview_ok, preview_detail)

    # ---- font ----
    font = font_stats(root)
    add("bitmap_font_generated", font.get("ok", False),
        f"runes={font.get('runes')} small={font.get('glyphs_small')} large={font.get('glyphs_large')}")

    # ---- source/tests inventory ----
    src = source_stats(root)
    add("unit_test_functions_present", src["ok"],
        f"{src['test_functions']} test funcs in {src['test_files']} files, {src['lines_of_code']} LOC, "
        f"vendored={src['vendored_files']}")

    all_ok = all(c["ok"] for c in checks)
    metrics = {
        "component": "edge_imx6ull",
        "description": "i.MX6ULL (ATK ALPHA, kernel 4.1.15, 512MB) pure-Go static edge HMI terminal",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "build_ok": all_ok,
        "go_version": args.go_version.strip(),
        "target": args.target,
        "module": "trustlogic/edge_imx6ull",
        "third_party_deps": [],
        "cgo_enabled": False,
        "vet_ok": vet_ok,
        "tests": tests,
        "bitmap_font": font,
        "source": src,
        "preview_png": pngs,
        "cross_binary": elf,
        "checks": checks,
        "hardware": {
            "board": "正点原子 ALPHA i.MX6ULL (1024x600 7寸屏)",
            "status": "deferred_hardware_absent",
            "detail": "本期在 PC 完成单测、PNG 渲染验收与 ARM 交叉编译验证；板端上屏需硬件恢复后执行 deploy_imx6ull.sh",
            "deploy_helper": "edge_imx6ull/deploy_imx6ull.sh",
        },
        "reproduce": {
            "build_and_test": "powershell -ExecutionPolicy Bypass -File edge_imx6ull/build_and_test.ps1",
            "preview": "out/edge_preview.exe -preview-out out",
            "cross": "CGO_ENABLED=0 GOOS=linux GOARCH=arm GOARM=7 go build -trimpath -ldflags=\"-s -w\" -o out/edge_linux_arm ./cmd/edge",
        },
    }
    metrics_path.parent.mkdir(parents=True, exist_ok=True)
    metrics_path.write_text(json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("[verify] metrics -> %s" % metrics_path)
    for c in checks:
        mark = "OK  " if c["ok"] else "FAIL"
        print("  %s %-34s %s" % (mark, c["name"], c["detail"]))
    print("[verify] build_ok=%s checks=%d/%d" % (all_ok, sum(1 for c in checks if c["ok"]), len(checks)))
    if elf.get("e_machine") is not None:
        print("[verify] ELF: %s e_machine=%s(%s) static=%s size=%d sha256=%s" % (
            elf.get("elf_type_name"), elf.get("e_machine"), elf.get("e_machine_name"),
            elf.get("static_linked"), elf.get("bytes", 0), elf.get("sha256", "")[:16]))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

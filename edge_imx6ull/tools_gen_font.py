#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Offline 1-bit bitmap font generator for the i.MX6ULL edge HMI.

Why a pre-generated bitmap font:
  * The board rootfs is a 2016-vintage Python 3.5 / no-systemd image with no
    usable font stack and no network.  Shipping a TrueType file plus a rasteriser
    is impossible with "pure Go stdlib, CGO off".
  * So we rasterise *all* glyphs used by the UI on the PC, at build time, into
    compact 1-bit dot matrices emitted as pure Go source.  The board then only
    does fast blits.  See internal/fb/font_bitmap_gen.go.

Glyphs: SimHei at 16 px -> 16x16 CJK cells, Consolas at 14 px -> 8x16 ASCII cells;
        SimHei at 24 px -> 24x24 CJK cells, Consolas at 21 px -> 12x24 ASCII cells.
SimHei renders crisply in the 16..24 px range (thick even strokes, readable on a
panel seen at arm's length); Consolas provides the fixed-pitch ASCII half.
License note: the generated dot matrices are derived from a Windows system font
and are used only to render this HMI's own interface text on the lab prototype.
No font file is redistributed -- only 1-bit integer coverage masks.

Usage:
    python tools_gen_font.py [--root DIR] [--check]

    --check  prints a few glyphs as ASCII art (quality gate) and exits.
"""
from __future__ import annotations

import argparse
import base64
import io
import os
import sys
from pathlib import Path

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # pragma: no cover
    sys.stderr.write("Pillow is required. Use trustlogic/.venv/Scripts/python.exe\n")
    raise SystemExit(2)

FONT_CANDIDATES = [
    (r"C:\Windows\Fonts\simhei.ttf", 0),    # SimHei -- crispest at 16/24 px
    (r"C:\Windows\Fonts\msyh.ttc", 0),      # Microsoft YaHei
    (r"C:\Windows\Fonts\msyh.ttf", 0),
    (r"C:\Windows\Fonts\simsun.ttc", 0),    # SimSun
    (r"C:\Windows\Fonts\Deng.ttf", 0),
]
BOLD_CANDIDATES = [
    (r"C:\Windows\Fonts\simhei.ttf", 0),    # same face at 24 px -> consistent headings
    (r"C:\Windows\Fonts\msyhbd.ttc", 0),    # Microsoft YaHei Bold fallback
]
# Monospace font for the ASCII half of the matrix.  Microsoft YaHei's Latin
# advances (~0.63em) do not fit an 8 px cell at 16 px, so ASCII is rendered from
# a monospace face whose advance maps onto the cell width.
MONO_CANDIDATES = [
    (r"C:\Windows\Fonts\consola.ttf", 0),   # Consolas
    (r"C:\Windows\Fonts\lucon.ttf", 0),     # Lucida Console
    (r"C:\Windows\Fonts\cour.ttf", 0),      # Courier New
]

# Fallback set: guarantees the generated table can render diagnostics even if a
# string is added without regenerating.  The real set is collected from sources.
BASE_EXTRA = (
    "0123456789"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "abcdefghijklmnopqrstuvwxyz"
    ",.;:!?()[]{}<>+-*/=%#@&|~^_\"'`\\$"
    "：；，。！？（）【】《》、…—·“”‘’"
    "℃°▶◀▲▼●○◆◇■□★☆✓✗→←↑↓"
    "节点在线离线批准拒绝回滚版本指令规则摘要权限包大小毫秒当前状态安全内核传感器倾角舵机报警"
    "总览仪表盘审批中心版本与回滚安全演示篡改重放死循环失联保护边缘终端林"
)

SMALL = dict(name="Small", cjk_px=16, mono_px=14, box_h=16, cjk_box=16, ascii_box=8,
             cjk_threshold=128, mono_threshold=110)
LARGE = dict(name="Large", cjk_px=24, mono_px=21, box_h=24, cjk_box=24, ascii_box=12,
             cjk_threshold=128, mono_threshold=110)


def pick(candidates: list[tuple[str, int]]):
    for path, idx in candidates:
        if os.path.isfile(path):
            return path, idx
    return None, 0


def is_cjk(ch: str) -> bool:
    o = ord(ch)
    return (
        0x2E80 <= o <= 0x9FFF
        or 0xF900 <= o <= 0xFAFF
        or 0xFE30 <= o <= 0xFE4F
        or 0xFF00 <= o <= 0xFFEF
        or 0x3000 <= o <= 0x303F
        or o in (0x2103, 0x00B0, 0x2026, 0x2014, 0x00B7, 0x201C, 0x201D, 0x2018, 0x2019)
    )


def collect_runes(root: Path) -> set[str]:
    runes: set[str] = set(BASE_EXTRA)
    for p in sorted(root.rglob("*.go")):
        if p.name.endswith("_gen.go"):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for ch in text:
            if ch.isprintable() and (ord(ch) >= 0x80 or 0x20 <= ord(ch) <= 0x7E):
                runes.add(ch)
    # ASCII printable always available
    for o in range(0x20, 0x7F):
        runes.add(chr(o))
    return runes


def make_font(path: str, idx: int, px: int, bold: bool = False):
    try:
        return ImageFont.truetype(path, px, index=idx, layout_engine=ImageFont.Layout.BASIC)
    except Exception:
        return ImageFont.truetype(path, px, index=idx)


def baseline_offsets(cjk_font, mono_font, box_h: int) -> tuple[float, float]:
    """Return (y_off_cjk, y_off_mono) so both faces share one baseline inside the cell.

    PIL draws TrueType text with the ascender line at the given y, so a glyph's
    ink box from font.getbbox() is relative to that line.  We vertically centre
    the reference ideograph, then shift the mono face so its ink bottom (the
    baseline for 'H') lands on the same row.
    """
    cjk_ref = cjk_font.getbbox("国")
    y_off_cjk = (box_h - (cjk_ref[3] - cjk_ref[1])) / 2.0 - cjk_ref[1]
    cjk_baseline = y_off_cjk + cjk_ref[3]
    mono_ref = mono_font.getbbox("H")
    # Lift the mono baseline by 2 px so descenders (g j p q y _ ,) stay inside the
    # cell; a 16 px cell otherwise clips them below the ideograph baseline.
    y_off_mono = cjk_baseline - mono_ref[3] - 2
    return y_off_cjk, y_off_mono


def render_glyph(font, y_off: float, ch: str, box_w: int, box_h: int,
                 threshold: int = 96) -> tuple[int, int, bytes, int]:
    """Rasterise one rune into a box_w x box_h 1-bit mask, MSB-first, stride=(w+7)//8."""
    pad = 10
    img = Image.new("L", (box_w + pad * 2, box_h + pad * 2), 0)
    draw = ImageDraw.Draw(img)
    adv = font.getlength(ch)
    x = pad + (box_w - adv) / 2.0
    draw.text((x, pad + y_off), ch, font=font, fill=255)

    # Anti-aliased rendering is thresholded to keep the classic dot-matrix look
    # while staying crisp at 1024x600 (no grey fringes on a 16bpp panel).
    small = img.crop((pad, pad, pad + box_w, pad + box_h))
    px = small.load()
    stride = (box_w + 7) // 8
    out = bytearray(stride * box_h)
    ink = 0
    for yy in range(box_h):
        for xx in range(box_w):
            if px[xx, yy] >= threshold:
                out[yy * stride + (xx >> 3)] |= 0x80 >> (xx & 7)
                ink += 1
    return box_w, box_h, bytes(out), ink


def build_bucket(runes: set[str], cjk_path: str, cjk_idx: int, mono_path: str,
                 mono_idx: int, spec: dict, bold: bool):
    cjk_font = make_font(cjk_path, cjk_idx, spec["cjk_px"], bold)
    mono_font = make_font(mono_path, mono_idx, spec["mono_px"], bold)
    y_cjk, y_mono = baseline_offsets(cjk_font, mono_font, spec["box_h"])
    data = bytearray()
    index: list[tuple[str, int, int, int]] = []
    missing = []
    ascii_w = spec["ascii_box"]
    cjk_w = spec["cjk_box"]
    h = spec["box_h"]
    for ch in sorted(runes, key=ord):
        if is_cjk(ch):
            w, font, y_off = cjk_w, cjk_font, y_cjk
            th = spec["cjk_threshold"]
        else:
            w, font, y_off = ascii_w, mono_font, y_mono
            th = spec["mono_threshold"]
        bw, bh, mask, ink = render_glyph(font, y_off, ch, w, h, th)
        if ink == 0 and ch.strip():
            missing.append(ch)
        off = len(data)
        data.extend(mask)
        index.append((ch, off, bw, bh))
    return bytes(data), index, missing


def emit_go(buckets, out_path: Path, font_desc: str, rune_count: int) -> None:
    lines: list[str] = []
    lines.append("// Code generated by tools_gen_font.py; DO NOT EDIT.")
    lines.append("//")
    lines.append("// 1-bit dot-matrix glyphs pre-rendered on the PC from %s" % font_desc)
    lines.append("// so the board needs no font engine, no CGO and no font files at runtime.")
    lines.append("// Coverage masks only; the source font is not redistributed.")
    lines.append("//")
    lines.append("// Regenerate with:  python tools_gen_font.py")
    lines.append("")
    lines.append("package fb")
    lines.append("")
    lines.append("// GlyphRef locates one 1-bit glyph inside its bucket blob.")
    lines.append("// Rows are MSB-first, stride = (W+7)/8, H rows, no padding between rows.")
    lines.append("type GlyphRef struct {")
    lines.append("\tOff uint32")
    lines.append("\tW   uint8")
    lines.append("\tH   uint8")
    lines.append("}")
    lines.append("")
    for b in buckets:
        name = b["spec"]["name"]
        blob = base64.b64encode(b["data"]).decode("ascii")
        lines.append("// font%sData is the base64-encoded bitmap blob (%d bytes, %d glyphs)."
                     % (name, len(b["data"]), len(b["index"])))
        lines.append("const font%sData = \"\" +" % name)
        for i in range(0, len(blob), 100):
            lines.append("\t\"" + blob[i:i + 100] + "\" +")
        lines.append("\t\"\"")
        lines.append("")
        lines.append("var font%sIndex = map[rune]GlyphRef{" % name)
        chunk: list[str] = []
        for ch, off, w, h in b["index"]:
            lit = "0x%X" % ord(ch) if ord(ch) < 0x10000 else "0x%X" % ord(ch)
            chunk.append("\t%s: {Off: %d, W: %d, H: %d}," % (lit, off, w, h))
            if len(chunk) >= 6:
                lines.extend(chunk)
                chunk = []
        lines.extend(chunk)
        lines.append("}")
        lines.append("")
    lines.append("// FontStats is a build-time sanity record used by the build script.")
    lines.append("var FontStats = struct {")
    lines.append("\tRunes int")
    lines.append("\tSmallGlyphs int")
    lines.append("\tLargeGlyphs int")
    lines.append("}{Runes: %d, SmallGlyphs: %d, LargeGlyphs: %d}"
                 % (rune_count, len(buckets[0]["index"]), len(buckets[1]["index"])))
    lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")
    total = len("\n".join(lines).encode("utf-8"))
    print("[font] wrote %s (%d bytes source, %d runes)" % (out_path, total, rune_count))


def art(mask: bytes, w: int, h: int) -> str:
    stride = (w + 7) // 8
    rows = []
    for y in range(h):
        row = ""
        for x in range(w):
            bit = mask[y * stride + (x >> 3)] & (0x80 >> (x & 7))
            row += "##" if bit else ".."
        rows.append(row)
    return "\n".join(rows)


def check(font_path: str, idx: int, mono_path: str, mono_idx: int) -> int:
    print("[font] cjk source:", font_path, "index", idx)
    print("[font] mono source:", mono_path, "index", mono_idx)
    ok = True
    for spec in (SMALL, LARGE):
        cjk_font = make_font(font_path, idx, spec["cjk_px"])
        mono_font = make_font(mono_path, mono_idx, spec["mono_px"])
        y_cjk, y_mono = baseline_offsets(cjk_font, mono_font, spec["box_h"])
        print("\n===== bucket %s (%dpx cell) =====" % (spec["name"], spec["box_h"]))
        for ch in "Ag8针":
            if is_cjk(ch):
                w, font, y_off = spec["cjk_box"], cjk_font, y_cjk
            else:
                w, font, y_off = spec["ascii_box"], mono_font, y_mono
            bw, bh, mask, ink = render_glyph(font, y_off, ch, w, spec["box_h"])
            print("\n--- %r  box=%dx%d ink=%d ---" % (ch, bw, bh, ink))
            print(art(mask, bw, bh))
            if ink == 0:
                ok = False
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent))
    ap.add_argument("--out", default=None)
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)

    root = Path(args.root)
    font_path, idx = pick(FONT_CANDIDATES)
    if font_path is None:
        sys.stderr.write("no usable CJK font found\n")
        return 2
    bold_path, bidx = pick(BOLD_CANDIDATES)
    if bold_path is None:
        bold_path, bidx = font_path, idx
    mono_path, midx = pick(MONO_CANDIDATES)
    if mono_path is None:
        mono_path, midx = font_path, idx

    if args.check:
        return check(font_path, idx, mono_path, midx)

    runes = collect_runes(root)
    print("[font] collected %d runes from %s" % (len(runes), root))
    small = build_bucket(runes, font_path, idx, mono_path, midx, SMALL, False)
    large = build_bucket(runes, bold_path, bidx, mono_path, midx, LARGE, True)
    for b in (small, large):
        if b[2]:
            print("[font] WARN blank glyphs: %r" % ("".join(b[2])[:60],))
    buckets = [
        {"spec": SMALL, "data": small[0], "index": small[1]},
        {"spec": LARGE, "data": large[0], "index": large[1]},
    ]
    out = Path(args.out) if args.out else root / "internal" / "fb" / "font_bitmap_gen.go"
    out.parent.mkdir(parents=True, exist_ok=True)
    desc = "%s 16px/24px" % os.path.basename(font_path)
    emit_go(buckets, out, desc, len(runes))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

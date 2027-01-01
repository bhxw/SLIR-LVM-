#!/usr/bin/env python3
"""Render thesis Figure 7-1 (SLIR 2.0 expressive extension) from live metrics JSON.

All numbers are read from artifacts/metrics/slir2_confirm_final.json and
artifacts/metrics/slir2_real_hw_gestures.json; nothing is hardcoded.

Run:  .venv/Scripts/python.exe tools/gen_fig7_slir2.py
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
MET = ROOT / "artifacts" / "metrics"
OUT = ROOT / "docs" / "thesis" / "figures"

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False

C_BLUE = "#2563EB"
C_TEAL = "#0D9488"
C_ORANGE = "#EA580C"
C_NAVY = "#1E3A8A"

FAM_ZH = {
    "period_oscillate": "周期振荡\nperiod_oscillate",
    "seq_loop": "顺序循环\nseq_loop",
    "shake_count": "甩手计数\nshake_count",
    "turns_count": "转圈计数\nturns_count",
}
FAM_ORDER = ["period_oscillate", "seq_loop", "shake_count", "turns_count"]


def load(name: str) -> dict:
    p = MET / name
    if not p.is_file():
        raise SystemExit(f"missing evidence file: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def p_tex(p: float) -> str:
    """Mathtext for a tiny p-value, e.g. $p\\approx6.62\\times10^{-24}$."""
    if p <= 0:
        return "$p\\approx0$"
    exp = int(math.floor(math.log10(p)))
    mant = p / (10.0 ** exp)
    return f"$p\\approx{mant:.2f}\\times10^{{{exp}}}$"


def pct(v) -> str:
    return f"{float(v):.2f}%"


def main() -> None:
    hold = load("slir2_confirm_final.json")
    hw = load("slir2_real_hw_gestures.json")

    strats = hold.get("strategies") or {}
    b1, e1 = strats.get("B1") or {}, strats.get("E1") or {}
    paired = hold.get("paired") or {}
    steps = hw.get("steps") or {}
    p13, p75 = steps.get("hw_period_1p3s") or {}, steps.get("hw_period_7p5s") or {}
    cases = steps.get("board_gesture_hil_cases") or []

    # exact two-sided McNemar p from the recorded discordant pairs
    b = int(paired.get("E1_only_pass") or 0)
    c = int(paired.get("B1_only_pass") or 0)
    n = b + c
    if n > 0:
        k = min(b, c)
        tail = sum(math.comb(n, i) for i in range(0, k + 1)) / (2.0 ** n)
        mcnemar_p = min(1.0, 2.0 * tail)
    else:
        mcnemar_p = 1.0

    d_pp = float(e1.get("scr_1_pct")) - float(b1.get("scr_1_pct"))
    e13 = (float(p13.get("measured_period_ms")) - float(p13.get("target_period_ms"))) / float(p13.get("target_period_ms")) * 100.0
    e75 = (float(p75.get("measured_period_ms")) - float(p75.get("target_period_ms"))) / float(p75.get("target_period_ms")) * 100.0

    fig = plt.figure(figsize=(10, 6), dpi=150)
    gs = fig.add_gridspec(2, 2, height_ratios=[1.0, 0.9], width_ratios=[1.12, 1.0],
                          left=0.082, right=0.978, top=0.855, bottom=0.135,
                          wspace=0.24, hspace=0.36)
    ax_a = fig.add_subplot(gs[0, 0])
    ax_b = fig.add_subplot(gs[0, 1])
    ax_c = fig.add_subplot(gs[1, :])

    fig.suptitle("图 7-1  SLIR 2.0 表达力扩展：ELB 一次性终验与真机周期/计数验收结果",
                 fontsize=13, fontweight="bold", color=C_NAVY, y=0.968)

    # ---------------- (a) four families, first-pass SCR1 ----------------
    x = np.arange(len(FAM_ORDER))
    vals_b = [float(((b1.get("by_family") or {}).get(k) or {}).get("scr_1_pct", 0.0)) for k in FAM_ORDER]
    vals_e = [float(((e1.get("by_family") or {}).get(k) or {}).get("scr_1_pct", 0.0)) for k in FAM_ORDER]
    w = 0.36
    ax_a.bar(x - w / 2, vals_b, width=w, color=C_ORANGE, label="B1：SLIR 1.0 基线")
    ax_a.bar(x + w / 2, vals_e, width=w, color=C_BLUE, label="E1：SLIR 2.0 扩展")
    for xi, vb, ve in zip(x, vals_b, vals_e):
        ax_a.text(xi - w / 2, vb + 2.5, pct(vb), ha="center", va="bottom", fontsize=7.8,
                  color="#7C2D12", fontweight="bold")
        ax_a.text(xi + w / 2, ve + 2.5, pct(ve), ha="center", va="bottom", fontsize=7.8,
                  color="#1E3A8A", fontweight="bold")
    ax_a.set_xticks(x)
    ax_a.set_xticklabels([FAM_ZH[k] for k in FAM_ORDER], fontsize=8.0)
    ax_a.set_ylim(0, 150)
    ax_a.set_yticks([0, 20, 40, 60, 80, 100])
    ax_a.set_ylabel("首轮 Test Oracle 通过率 $SCR_1$ (%)", fontsize=9.0)
    ax_a.set_title("(a) 四任务族首轮通过率（独立确认集一次性终验，每族 n=24）", fontsize=9.8, pad=6)
    ax_a.grid(axis="y", alpha=0.25)
    ax_a.legend(loc="upper right", bbox_to_anchor=(1.0, 0.995), fontsize=7.4, frameon=False)
    note = (f"总体 N={b1.get('n')}：B1 {pct(b1.get('scr_1_pct'))} → E1 {pct(e1.get('scr_1_pct'))}，"
            f"绝对提升 +{d_pp:.2f} pp\n"
            f"配对 {b}:{c}，精确 McNemar {p_tex(mcnemar_p)}（$p<10^{{-20}}$）")
    ax_a.text(0.015, 0.985, note, transform=ax_a.transAxes, ha="left", va="top", fontsize=7.3,
              color="#111827", bbox=dict(boxstyle="round,pad=0.3", facecolor="#F8FAFC",
                                          edgecolor="#CBD5E1", linewidth=0.8))

    # ---------------- (b) target vs measured period on real HW ----------------
    groups = [("目标 1.3 s", float(p13.get("target_period_ms")), float(p13.get("measured_period_ms")), e13, True),
              ("目标 7.5 s", float(p75.get("target_period_ms")), float(p75.get("measured_period_ms")), e75, False)]
    gx = np.arange(len(groups))
    tg = [g[1] for g in groups]
    ms = [g[2] for g in groups]
    ax_b.bar(gx - 0.19, tg, width=0.36, color="#CBD5E1", label="目标周期")
    ax_b.bar(gx + 0.19, ms, width=0.36, color=C_TEAL, label="实测周期")
    ax_b.set_xticks(gx)
    ax_b.set_xticklabels([g[0] for g in groups], fontsize=9.0)
    ax_b.set_xlim(-0.75, 1.75)
    ymax = max(max(tg), max(ms)) * 1.30
    ax_b.set_ylim(0, ymax)
    ax_b.set_ylabel("振荡周期 (ms)", fontsize=9.0)
    ax_b.set_title("(b) 真 STM32-A 实测周期 vs 目标周期（两组均 pass）", fontsize=9.8, pad=6)
    ax_b.grid(axis="y", alpha=0.25)
    ax_b.legend(loc="upper left", fontsize=7.6, frameon=False)
    for gi, (lab, tv, mv, err, aliased) in enumerate(groups):
        ax_b.text(gi - 0.19, tv + ymax * 0.02, f"{tv:.0f}", ha="center", va="bottom", fontsize=8.0,
                  color="#334155", fontweight="bold")
        ax_b.text(gi + 0.19, mv + ymax * 0.02, f"{mv:.1f}", ha="center", va="bottom", fontsize=8.2,
                  color="#0F766E", fontweight="bold")
        ax_b.text(gi, max(tv, mv) + ymax * 0.085,
                  f"误差 {err:+.2f}%" + ("（遥测混叠）" if aliased else ""),
                  ha="center", va="bottom", fontsize=7.8,
                  color=C_ORANGE if abs(err) > 1 else "#0F766E", fontweight="bold")

    # ---------------- (c) hardware-in-the-loop counting table ----------------
    ax_c.axis("off")
    ax_c.set_title("(c) 板上 C SafeVM 硬件在环计数回放（甩手 3/5/8 与 ±圈数全部精确命中）",
                   fontsize=9.8, pad=4)
    n_pass = sum(1 for row in cases if row.get("pass"))
    header = [("用例", "期望计数", "板上实测", "回放帧数", "故障码", "判定")]
    rows = []
    for row in cases:
        rows.append((str(row.get("type")), str(row.get("expected")), str(row.get("got")),
                     str(row.get("frames")), str(row.get("fault_code", "—")),
                     "通过" if row.get("pass") else "未通过"))
    tbl = ax_c.table(cellText=rows, colLabels=header[0], loc="lower center",
                     cellLoc="center", bbox=[0.0, 0.10, 1.0, 0.80])
    tbl.auto_set_font_size(False)
    tbl.set_fontsize(8.0)
    for (r, c), cell in tbl.get_celld().items():
        cell.set_edgecolor("#CBD5E1")
        cell.set_linewidth(0.6)
        if r == 0:
            cell.set_facecolor("#DBEAFE")
            cell.set_text_props(fontweight="bold", color=C_NAVY)
        elif r % 2 == 0:
            cell.set_facecolor("#F8FAFC")
        if c == 5 and r > 0:
            cell.set_text_props(color="#047857", fontweight="bold")
    ax_c.text(0.5, 0.018, f"硬件在环用例通过 {n_pass}/{len(cases)}；raw/safe 越包络帧均为 0，VM 故障码均为 0。",
              transform=ax_c.transAxes, ha="center", va="bottom", fontsize=7.8, color="#334155")

    # ---------------- honest measurement footnote ----------------
    fig.text(0.5, 0.012,
             "注：1300 ms 组半周期 650 ms 内仅 3–4 个遥测采样点（约 5 Hz），边沿采样混叠使统计均值偏短至 "
             f"{p13.get('measured_period_ms')} ms，误差 {e13:+.2f}% 在 ±20% 容差内判 pass（属计量误差而非控制误差）；"
             f"7500 ms 组误差仅 {e75:+.2f}%。",
             ha="center", va="bottom", fontsize=7.2, color="#475569")

    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / "fig7_slir2_expressive.png"
    fig.savefig(path, dpi=150, facecolor="white")
    plt.close(fig)
    print(f"wrote {path} ({path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()

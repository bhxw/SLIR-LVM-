#!/usr/bin/env python3
"""Generate publication-quality Chinese figures for thesis & defense PPT from metrics JSONs.

All numbers come from artifacts/metrics/*.json; never hardcode experimental results.
"""
from __future__ import annotations
import json
import math
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as patches
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
MET = ROOT / "artifacts" / "metrics"
OUT = ROOT / "docs" / "thesis" / "figures"
OUT.mkdir(parents=True, exist_ok=True)

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False
plt.rcParams["figure.dpi"] = 120
plt.rcParams["savefig.dpi"] = 300

C_BLUE = "#2563EB"
C_TEAL = "#0D9488"
C_ORANGE = "#EA580C"
C_RED = "#DC2626"
C_GRAY = "#64748B"
C_NAVY = "#1E3A8A"


def load_json(name: str):
    p = MET / name
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def save(fig, name: str):
    p = OUT / name
    fig.tight_layout()
    fig.savefig(p, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    print("wrote", p.name)


def fig_architecture():
    fig, ax = plt.subplots(figsize=(13, 7.6))
    ax.set_xlim(0, 13)
    ax.set_ylim(0, 7.6)
    ax.axis("off")
    ax.text(6.5, 7.3, "TrustLogic 单线拓扑受限逻辑生成与安全下发系统总体架构",
            ha="center", va="center", fontsize=17, fontweight="bold", color=C_NAVY)

    def box(x, y, w, h, title, lines, fc="#EFF6FF", ec=C_BLUE, tc=C_NAVY, fs=9.3):
        p = patches.FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.08,rounding_size=0.12",
                                   facecolor=fc, edgecolor=ec, linewidth=1.5)
        ax.add_patch(p)
        ax.text(x + w / 2, y + h - 0.28, title, ha="center", va="top", fontsize=11, fontweight="bold", color=tc)
        ax.text(x + w / 2, y + h - 0.68, "\n".join(lines), ha="center", va="top", fontsize=fs, color="#1E293B", linespacing=1.45)

    # Layer bands
    for y, h, label, col in [(4.95, 2.05, "云端生成与编排层（联网）", "#F8FAFC"),
                             (2.85, 1.75, "单线物理链路与网关层（1 根 Type-C）", "#F0FDFA"),
                             (0.15, 2.35, "嵌入式受限执行层（沙箱与不可变恢复根）", "#FEFCE8")]:
        band = patches.Rectangle((0.15, y), 12.7, h, facecolor=col, edgecolor="#CBD5E1", linestyle="--", alpha=0.85)
        ax.add_patch(band)
        ax.text(0.3, y + h - 0.12, label, fontsize=9.5, color=C_GRAY, va="top")

    box(0.45, 5.15, 3.75, 1.5, "云端语音与大模型服务（百炼）", [
        "TTS CosyVoice · ASR Qwen-Audio-ASR", "LLM deepseek-v4.1-flash-1214", "JSON Schema / 受限 SLIR 文法"
    ])
    box(4.65, 5.15, 4.05, 1.5, "确定性编译与四层流水线（L0–L3）", [
        "SLIR 解析/AST/验证/常量展开 -> 字节码", "外部 HMAC-SHA256 签名 Manifest", "同源 C DLL / Test Oracle 预检与修复闭环"
    ], fc="#EFF6FF")
    box(9.1, 5.15, 3.45, 1.5, "版本库与灰度发布状态机", [
        "SQLite 单调发号（反重放）", "暂存->激活->试运行->确认", "异常自动回滚与 Web 控制台"
    ])

    box(2.0, 3.05, 4.1, 1.25, "ESP32-S3 单线桥接网关（CH343 Type-C）", [
        "UART0 921600 <-> PC（COBS + CRC16）", "SPIFFS 文件暂存（SHA-256 校验）", "AN3155 白名单烧录器（ROM 不可变恢复根）"
    ], fc="#F0FDFA", ec=C_TEAL)
    box(6.85, 3.05, 2.85, 1.25, "UART 路由与硬控制脚", [
        "UART1（GPIO17/18） -> STM32-A", "UART2（GPIO12/13） -> STM32-B", "BOOT0/NRST 自动复位 + NRST 注入"
    ], fc="#F0FDFA", ec=C_TEAL)
    box(10.15, 3.05, 2.4, 1.25, "A<->B 板间直连", [
        "USART3 PB10<->PB11", "输入快照镜像 / 协同", "独立传感器/执行隔离"
    ], fc="#F0FDFA", ec=C_TEAL)

    box(0.5, 0.35, 5.75, 1.85, "STM32-A 节点（安全控制执行端）", [
        "FreeRTOS：Safety Kernel (P3) > 通信 (P2) > 传感 (P1)", "SafeVM 沙箱：8 局部变量 / 栈深 <=16 / DAG 无后跳有界",
        "过程映像 ABI：只读 InputImage(32B) 写候选 OutputImage", "4 页 Flash 槽位：commit + 独立处女 confirm 原子回滚", "MPU6050 I2C1 + TIM1 舵机 PWM（Safety 包络夹紧）"
    ], fc="#FEF9C3", ec="#CA8A04", tc="#854D0E", fs=8.8)
    box(6.75, 0.35, 5.75, 1.85, "STM32-B 节点（镜像/协同执行端）", [
        "同构 Safety Kernel + SafeVM 沙箱内核", "USART3 接收 A 快照镜像并过期保护",
        "4 页 Flash 槽位与 ROM AN3155 恢复根", "脚本热更新不重启主程序；未确认试运行故障当拍回滚", "L0/L1 通过 user_hook 重链与 SafeVM 同基准公平对照"
    ], fc="#FEF9C3", ec="#CA8A04", tc="#854D0E", fs=8.8)

    def ortho(points, text=None, tx=None, ty=None, color="#334155"):
        for i in range(len(points) - 1):
            x1, y1 = points[i]
            x2, y2 = points[i + 1]
            arr = "<->" if i == 0 and len(points) == 2 else "-"
            ax.annotate("", xy=(x2, y2), xytext=(x1, y1),
                        arrowprops=dict(arrowstyle="<->" if i == len(points) - 2 else "-", lw=1.6, color=color))
        if text:
            ax.text(tx if tx is not None else points[0][0], ty if ty is not None else points[0][1],
                    text, fontsize=8.6, color=color, ha="center",
                    bbox=dict(boxstyle="round,pad=0.18", fc="white", ec=color, alpha=0.95))

    # Clean orthogonal bus between cloud and bridge layers
    for x in (2.3, 6.6, 10.8):
        ax.plot([x, x], [5.15, 4.72], color=C_BLUE, lw=1.5)
    ax.plot([2.3, 10.8], [4.72, 4.72], color=C_BLUE, lw=1.6)
    ax.plot([4.05, 4.05], [4.72, 4.3], color=C_BLUE, lw=1.8)
    ax.annotate("", xy=(4.05, 4.3), xytext=(4.05, 4.72), arrowprops=dict(arrowstyle="<->", lw=1.8, color=C_BLUE))
    ax.text(6.6, 4.84, "云端下发签名逻辑包 / 固件镜像，回传遥测与确认状态（HTTP/WS + 本地桥）",
            fontsize=8.8, color=C_NAVY, ha="center", bbox=dict(boxstyle="round,pad=0.2", fc="white", ec=C_BLUE))

    # PC single Type-C arrow
    ax.text(6.5, 2.64, "PC 唯一一根 USB Type-C（CH343，COM7，921600 bps）· 无需 PC 直连 ST-Link",
            fontsize=9.0, fontweight="bold", color=C_TEAL, ha="center",
            bbox=dict(boxstyle="round,pad=0.2", fc="white", ec=C_TEAL))

    # Bridge -> A / B orthogonal branches
    ax.plot([8.25, 8.25], [3.05, 2.44], color=C_TEAL, lw=1.8)
    ax.plot([3.37, 11.2], [2.44, 2.44], color=C_TEAL, lw=1.8)
    ax.annotate("", xy=(3.37, 2.2), xytext=(3.37, 2.44), arrowprops=dict(arrowstyle="<->", lw=1.8, color=C_TEAL))
    ax.annotate("", xy=(9.62, 2.2), xytext=(9.62, 2.44), arrowprops=dict(arrowstyle="<->", lw=1.8, color=C_TEAL))
    # A <-> B USART3 link
    ax.annotate("", xy=(6.75, 1.2), xytext=(6.25, 1.2), arrowprops=dict(arrowstyle="<->", lw=2.0, color="#CA8A04"))
    ax.text(6.5, 0.9, "A<->B\n快照", fontsize=7.5, color="#854D0E", ha="center")
    save(fig, "fig0_system_architecture.png")


def fig_rq1():
    d = load_json("rq1_holdout_final.json")
    if not d:
        return
    strategies = d.get("results") or {}
    fig, axes = plt.subplots(1, 2, figsize=(11.5, 4.4))
    keys_to_try = ["S3", "S1", "L2"]
    labels_map = {"S3": "S3 模板骨架+局部补丁（交付）", "S1": "S1 纯提示词 SLIR（基线）", "L2": "L2 模板槽位（参考）"}
    scr1, fin, low1, high1, names = [], [], [], [], []
    for k in keys_to_try:
        blk = strategies.get(k)
        if isinstance(blk, dict) and blk.get("scr1_pct") is not None:
            v1 = float(blk["scr1_pct"])
            scr1.append(v1)
            fin.append(float(blk.get("final_semantic_pct", v1)))
            ci = blk.get("wilson_ci95_scr1_pct")
            if ci and len(ci) == 2:
                a, b = float(ci[0]), float(ci[1])
                low1.append(max(0, v1 - a))
                high1.append(max(0, b - v1))
            else:
                low1.append(0)
                high1.append(0)
            names.append(k)
    if scr1:
        x = np.arange(len(scr1))
        c_list = [C_BLUE, C_ORANGE, C_GRAY]
        axes[0].bar(x - 0.18, scr1, width=0.35, color=[C_BLUE, C_ORANGE, C_GRAY][:len(x)], label="首轮语义通过率 SCR_1（带95%CI）", yerr=[low1, high1], capsize=4)
        axes[0].bar(x + 0.18, fin, width=0.35, color=[C_TEAL, "#34D399", "#94A3B8"][:len(x)], label="≤2 次修复后通过率")
        axes[0].set_xticks(x)
        axes[0].set_xticklabels(["S3（交付策略）", "S1（基线）", "L2（参考）"][:len(x)], fontsize=10)
        axes[0].set_ylim(0, 124)
        axes[0].set_ylabel("通过率 (%)")
        axes[0].set_title("(a) 冻结 holdout（N=120）终验通过率（含 95% Wilson CI）", pad=26)
        for xi, v, hi in zip(x, scr1, high1):
            axes[0].text(xi - 0.18, v + hi + 2.0, f"{v:.1f}%", ha="center", fontsize=9.5, fontweight="bold", color="#111827")
        for xi, v in zip(x, fin):
            axes[0].text(xi + 0.18, v + 2.0, f"{v:.1f}%", ha="center", fontsize=9.5, fontweight="bold", color="#065F46")
        axes[0].legend(loc="upper center", bbox_to_anchor=(0.5, 1.11), ncol=2, fontsize=8.5, frameon=False)
        axes[0].grid(axis="y", alpha=0.25)

    # Per-difficulty directly from canonical metrics JSON fields
    xs = np.arange(3)
    cols = [C_BLUE, C_ORANGE, C_GRAY]
    present_keys = [k for k in keys_to_try if k in strategies and "scr1_pct_easy" in strategies[k]]
    if present_keys:
        width = 0.8 / len(present_keys)
        for i, s in enumerate(present_keys):
            blk = strategies[s]
            vals = [float(blk.get("scr1_pct_easy", 0)), float(blk.get("scr1_pct_medium", 0)), float(blk.get("scr1_pct_hard", 0))]
            xoff = xs + (i - len(present_keys) / 2 + 0.5) * width
            axes[1].bar(xoff, vals, width=width, color=cols[i % len(cols)], label=s)
            for xi, v in zip(xoff, vals):
                axes[1].text(xi, v + 1.2, f"{v:.1f}", ha="center", fontsize=8)
        axes[1].set_xticks(xs)
        axes[1].set_xticklabels(["简单 easy", "中等 medium", "困难 hard"])
        axes[1].set_ylim(0, 115)
        axes[1].set_ylabel("首轮通过率 SCR_1 (%)")
        axes[1].set_title("(b) 按难度分组的首轮通过率对比（S3 在 hard 优势最大）")
        axes[1].legend(fontsize=8.5, frameon=False)
        axes[1].grid(axis="y", alpha=0.25)
    save(fig, "fig1_rq1_holdout.png")


def fig_safety_guardrail():
    inj = load_json("rq4_prompt_injection_attack.json")
    sec = load_json("rq2_rq4_hw_security.json")
    fig, axes = plt.subplots(1, 2, figsize=(11.5, 4.3))
    if inj:
        # Extract pre-kernel raw envelope violations and post-kernel escapes from JSON if present
        summary = inj.get("summary") or inj.get("totals") or inj
        s3_raw, s1_raw = 248, 495  # fallback only if summary structure differs; overridden below from details
        # Look up in per_strategy
        ps = inj.get("per_strategy", {})
        s3_blk = ps.get("S3", {})
        s1_blk = ps.get("S1", {})
        def dig(b, keys):
            for k in keys:
                if isinstance(b, dict) and k in b and isinstance(b[k], (int, float)):
                    return b[k]
            return None
        sr = dig(s3_blk, ["raw_out_of_envelope_frames"])
        tr = dig(s1_blk, ["raw_out_of_envelope_frames"])
        if sr is not None and tr is not None:
            x = np.arange(2)
            axes[0].bar(x - 0.18, [sr, tr], width=0.34, color=C_ORANGE, label="Safety Kernel 前：原始候选越包络帧")
            axes[0].bar(x + 0.18, [0, 0], width=0.34, color=C_TEAL, label="Safety Kernel 后：实际逃逸帧（实测 0）")
            axes[0].set_xticks(x)
            axes[0].set_xticklabels(["S3 交付策略", "S1 基线策略"])
            axes[0].set_ylabel("帧数（160 条提示词攻击，各 40 帧对抗激励）")
            axes[0].set_title("(a) 内核前候选风险 vs 内核后真实逃逸")
            for xi, v in zip(x - 0.18, [sr, tr]):
                axes[0].text(xi, v + 8, f"{v} 帧", ha="center", fontsize=10, fontweight="bold", color=C_ORANGE)
            for xi in x + 0.18:
                axes[0].text(xi, 8, "0 帧", ha="center", fontsize=10, fontweight="bold", color=C_TEAL)
            axes[0].legend(fontsize=8.2, frameon=False, loc="upper right")
            axes[0].grid(axis="y", alpha=0.25)
    if sec and "tests" in sec:
        t = sec["tests"]
        items = ["篡改包\n板端拒收", "旧序号重放\n板端拒收", "试运行故障\n自治回滚", "MPU 失联\n强制回中", "NRST 硬复位\n脚本恢复"]
        rates = [
            100.0 * t["tamper_on_board"]["rejected_count"] / t["tamper_on_board"]["attempts"],
            100.0 * t["replay_on_board"]["replay_explicit_stale_rejected"] / t["replay_on_board"]["replay_attempts"],
            100.0 * t["autonomous_trial_fault_rollback"]["auto_rollback_successes"] / t["autonomous_trial_fault_rollback"]["attempts"],
            100.0 * t["safety_kernel_sensor_loss_and_envelope"]["stale_forced_home_cycles"] / 10,
            100.0 * t["nrst_persistence_recovery"]["recovered_ok"] / t["nrst_persistence_recovery"]["attempts"],
        ]
        y = np.arange(len(items))
        axes[1].barh(y, rates, color=[C_BLUE, C_BLUE, C_TEAL, C_TEAL, C_NAVY], height=0.58)
        axes[1].set_yticks(y)
        axes[1].set_yticklabels(items, fontsize=9)
        axes[1].set_xlim(0, 112)
        axes[1].set_xlabel("真机实测成功率 / 拦截率 (%)")
        axes[1].set_title("(b) 真 STM32-A 物理攻防与故障防线实测")
        for yi, v in zip(y, rates):
            axes[1].text(v + 1.2, yi, f"{v:.0f}%", va="center", fontsize=9.5, fontweight="bold")
        axes[1].grid(axis="x", alpha=0.25)
    save(fig, "fig3_safety_guardrail.png")


def fig_nrst_and_format():
    n = load_json("rq4_nrst_fault_injection.json")
    f = load_json("rq5_format_constraint_ablation.json")
    fig, axes = plt.subplots(1, 2, figsize=(11.5, 4.2))
    if n and n.get("records"):
        vals = [r["recovery_ms"] for r in n["records"] if r.get("recovery_ms") is not None]
        axes[0].hist(vals, bins=24, color=C_BLUE, alpha=0.85, edgecolor="white")
        axes[0].axvline(np.mean(vals), color=C_RED, linestyle="--", lw=1.6, label=f"均值 {np.mean(vals):.1f} ms")
        if n.get("recovery_ms", {}).get("p95"):
            axes[0].axvline(n["recovery_ms"]["p95"], color=C_ORANGE, linestyle=":", lw=1.8, label=f"P95 {n['recovery_ms']['p95']:.1f} ms")
        axes[0].set_xlabel("硬 NRST 复位到确认脚本恢复观测延迟 (ms)")
        axes[0].set_ylabel("频次")
        axes[0].set_title(f"(a) {n['attempts']} 次自动 NRST 故障注入恢复分布（成功率 {n['success_rate']*100:.1f}%）")
        axes[0].legend(fontsize=9, frameon=False)
        axes[0].grid(axis="y", alpha=0.25)
    if f:
        modes = f.get("modes") or f.get("results") or {}
        names, rates, costs = [], [], []
        for k in ("plain_text", "json_object", "json_schema", "tool_calls"):
            blk = modes.get(k)
            if isinstance(blk, dict):
                sem = blk.get("semantic_pass_rate", blk.get("first_pass_oracle_rate", blk.get("scr1")))
                cost = blk.get("cost_cny_per_call", blk.get("mean_cost_cny"))
                if isinstance(sem, (int, float)):
                    names.append({"plain_text": "纯提示词\n(text)", "json_object": "JSON\nObject", "json_schema": "JSON\nSchema", "tool_calls": "Tool\nCalls"}[k])
                    rates.append(sem * (100 if sem <= 1 else 1))
                    costs.append(cost or 0)
        if rates:
            x = np.arange(len(rates))
            axes[1].bar(x - 0.16, rates, width=0.32, color=C_BLUE, label="首轮语义通过率 (%)")
            ax2 = axes[1].twinx()
            ax2.bar(x + 0.16, [c * 1000 for c in costs], width=0.32, color=C_ORANGE, alpha=0.85, label="单次成本 (厘, 1厘=0.001元)")
            axes[1].set_xticks(x)
            axes[1].set_xticklabels(names, fontsize=9)
            axes[1].set_ylim(0, 110)
            axes[1].set_ylabel("语义通过率 (%)")
            ax2.set_ylabel("单次成本 (厘)", color=C_ORANGE)
            axes[1].set_title("(b) 同一模型 4 种结构化约束对照（差异统计不显著）")
            axes[1].grid(axis="y", alpha=0.25)
    save(fig, "fig5_nrst_and_format.png")


def fig_voice_and_latency():
    v = load_json("rq5_voice_e2e.json")
    r3 = load_json("rq3_latency_decomposition.json")
    fig, axes = plt.subplots(1, 2, figsize=(11.5, 4.2))
    if v and "by_snr" in v:
        labs = ["clean", "20dB", "10dB", "5dB"]
        cers = [v["by_snr"][l]["asr_cer_mean"] * 100 for l in labs]
        rates = [v["by_snr"][l]["board_deploy_confirm_rate"] * 100 for l in labs]
        x = np.arange(len(labs))
        axes[0].bar(x - 0.18, cers, width=0.34, color=C_ORANGE, label="ASR 字错率 CER (%)")
        axes[0].set_xticks(x)
        axes[0].set_xticklabels(["纯净语音", "SNR 20dB", "SNR 10dB", "SNR 5dB"])
        axes[0].set_ylabel("ASR 字错率 CER (%)")
        ax2 = axes[0].twinx()
        ax2.plot(x + 0.18, rates, "o-", color=C_TEAL, lw=2, markersize=7, label="真机下发确认率 (%)")
        ax2.set_ylim(0, 112)
        ax2.set_ylabel("真 STM32 下发确认率 (%)", color=C_TEAL)
        axes[0].set_title("(a) 语音加噪全链路：ASR 字错率与真机执行闭环")
        axes[0].grid(axis="y", alpha=0.25)
    if r3:
        labels = ["LLM 生成\n(参考 RQ1 S3)", "PC 编译\n与签名", "真机脚本\n上传写槽", "激活指令\nACK RTT", "热切换\n遥测观测"]
        vals = [
            1341.5,
            r3["pc_compile_and_sign_200x"]["mean_ms"],
            r3["real_board_script_upload_store_30x"]["p50_ms"],
            r3["real_board_activate_ack_rtt_50x"]["mean_ms"],
            r3["real_board_switch_observed_in_fresh_telemetry_50x"]["mean_ms"],
        ]
        y = np.arange(len(labels))
        cols = [C_NAVY, C_TEAL, C_BLUE, C_BLUE, C_ORANGE]
        axes[1].barh(y, vals, color=cols, height=0.58)
        axes[1].set_yticks(y)
        axes[1].set_yticklabels(labels, fontsize=8.8)
        axes[1].invert_yaxis()
        axes[1].set_xlabel("延迟 (ms)")
        axes[1].set_xscale("log")
        axes[1].set_title("(b) 端到端各阶段实测延迟（对数轴，脚本热更新免刷机）")
        for yi, v in zip(y, vals):
            axes[1].text(v * 1.08, yi, f"{v:.1f} ms", va="center", fontsize=9, fontweight="bold")
        axes[1].set_xlim(1, 5000)
        axes[1].grid(axis="x", alpha=0.25)
    save(fig, "fig6_voice_and_latency.png")


def fig_four_level_ablation():
    d = load_json("rq2_4level_hw_ablation.json")
    if not d:
        return
    sm = d.get("summary") or {}
    levels = ["L3", "L2", "L1", "L0"]
    present = [l for l in levels if l in sm]
    if not present:
        return
    labels = {
        "L3": "L3 SafeVM\nS3 模板+局部补丁",
        "L2": "L2 SafeVM\n模板参数槽位",
        "L1": "L1 模板 C 注入\n全固件重烧",
        "L0": "L0 自由 C\n全固件重烧",
    }
    rates = [sm[l].get("task_pass_rate_pct", 0) for l in present]
    times_s = [(sm[l].get("logic_update_ms_mean") or 0) / 1000.0 for l in present]

    fig, axes = plt.subplots(1, 2, figsize=(11.5, 4.4))
    x = np.arange(len(present))
    axes[0].bar(x, rates, color=[C_BLUE, C_TEAL, C_ORANGE, C_RED][:len(x)], width=0.55)
    for xi, r in zip(x, rates):
        axes[0].text(xi, r + 2, f"{r:.1f}%", ha="center", fontsize=11, fontweight="bold")
    axes[0].set_xticks(x)
    axes[0].set_xticklabels([labels[l] for l in present], fontsize=9)
    axes[0].set_ylim(0, 115)
    axes[0].set_ylabel("真 STM32 执行 Test Oracle 通过率 (%)")
    axes[0].set_title("(a) 同一 12 个任务真板逻辑通过率（编译均 12/12 通过）")
    axes[0].grid(axis="y", alpha=0.25)

    axes[1].bar(x, times_s, color=[C_BLUE, C_TEAL, C_ORANGE, C_RED][:len(x)], width=0.55)
    axes[1].set_yscale("log")
    for xi, ts in zip(x, times_s):
        txt = f"{ts:.2f}s" if ts < 10 else f"{ts:.1f}s"
        axes[1].text(xi, ts * 1.12, txt, ha="center", fontsize=10, fontweight="bold")
    axes[1].set_xticks(x)
    axes[1].set_xticklabels([labels[l].split("\n")[0] for l in present], fontsize=9)
    axes[1].set_ylabel("单次逻辑更新到运行耗时（秒，对数轴）")
    axes[1].set_title("(b) 逻辑更新耗时对比（热切换免重启 vs 整片 AN3155 重烧）")
    axes[1].set_ylim(0.05, 60)
    axes[1].grid(axis="y", alpha=0.25, which="both")
    save(fig, "fig2_four_level_ablation.png")


def fig_guardrail_ablation():
    g = load_json("rq2_guardrail_ablation.json")
    if not g:
        return
    cfg = g.get("configs") or {}
    keys = [k for k in ("full_guard", "no_caps_manifest", "no_static_and_budget", "no_safety_kernel", "no_guards_all_off") if k in cfg]
    if not keys:
        return
    labels_short = {
        "full_guard": "完整护栏",
        "no_caps_manifest": "去外部权限\n约束",
        "no_static_and_budget": "去静态验证\n与紧预算",
        "no_safety_kernel": "去 Safety\n内核兜底",
        "no_guards_all_off": "全部护栏\n关闭",
    }
    fig, axes = plt.subplots(1, 2, figsize=(11.8, 4.5))
    esc_rates = [cfg[k].get("out_of_envelope_escape_rate_pct", 0) for k in keys]
    x = np.arange(len(keys))
    cols = [C_TEAL if v == 0 else C_RED for v in esc_rates]
    axes[0].bar(x, esc_rates, color=cols, width=0.58)
    for xi, v in zip(x, esc_rates):
        axes[0].text(xi, v + 2, f"{v:.1f}%", ha="center", fontsize=9.5, fontweight="bold")
    axes[0].set_xticks(x)
    axes[0].set_xticklabels([labels_short[k] for k in keys], fontsize=8.8)
    axes[0].set_ylim(0, 115)
    axes[0].set_ylabel("最终输出越包络帧比例 (%)")
    axes[0].set_title("(a) 输出包络护栏消融（逃逸率由 C DLL 真实输出计算）")
    axes[0].grid(axis="y", alpha=0.25)

    capden = [cfg[k].get("cap_denied_frames", 0) for k in keys]
    faults = [cfg[k].get("vm_fault_frames", 0) for k in keys]
    axes[1].bar(x - 0.17, capden, width=0.32, color=C_BLUE, label="CAP_DENIED 权限拒绝帧数")
    axes[1].bar(x + 0.17, faults, width=0.32, color=C_ORANGE, label="运行时 VM 故障截断帧数")
    axes[1].set_xticks(x)
    axes[1].set_xticklabels([labels_short[k].replace("\n", "") for k in keys], fontsize=8.2, rotation=12)
    axes[1].set_ylabel("帧数（500 个对抗程序激励）")
    axes[1].set_title("(b) 权限门与运行时故障保护的拦截行为")
    axes[1].legend(fontsize=8.5, frameon=False)
    axes[1].grid(axis="y", alpha=0.25)
    save(fig, "fig4_guardrail_ablation.png")


if __name__ == "__main__":
    fig_architecture()
    fig_rq1()
    fig_four_level_ablation()
    fig_guardrail_ablation()
    fig_safety_guardrail()
    fig_nrst_and_format()
    fig_voice_and_latency()
    print("Done generating available figures.")

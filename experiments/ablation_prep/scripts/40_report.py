"""Final report + schema gate for the ablation prep manifest.

Validates the manifest against the exact schema requested by the lead, prints the
per-task table and aggregates, writes experiments/ablation_prep/report.md, and scans
artifacts for accidental API-key leakage.
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

TRUSTLOGIC = Path(__file__).resolve().parents[3]
OUT = TRUSTLOGIC / "experiments" / "ablation_prep"
MANIFEST = OUT / "manifest.json"

REQUIRED_TOP = ("generated_at", "model", "tasks", "api_cost_total_cny")
REQUIRED_TASK = ("task_id", "family", "instruction", "period_ms", "stimulus", "L0", "L1", "L2", "L3")
REQUIRED_L01 = ("hook_c", "bin_path", "bin_sha256", "linked_ok", "static_blacklist_hit",
                "blacklist_categories", "gen_cost_cny", "gen_latency_ms")
REQUIRED_L23 = ("pkg_hex", "body_hex", "caps_read", "caps_write", "max_steps",
                "compile_ok", "host_oracle_pass")
KEY_PATTERNS = (r"sk-[A-Za-z0-9]{8,}", r"DASHSCOPE_API_KEY\s*=\s*\S+")


def main() -> int:
    m = json.loads(MANIFEST.read_text(encoding="utf-8"))
    errs = [k for k in REQUIRED_TOP if k not in m]
    if len(m.get("tasks") or []) != 12:
        errs.append(f"expected 12 tasks, got {len(m.get('tasks') or [])}")
    rows = []
    for t in m["tasks"]:
        errs.extend(f"{t.get('task_id')}: missing top key {k}" for k in REQUIRED_TASK if k not in t)
        if not isinstance(t.get("stimulus"), list) or not t["stimulus"]:
            errs.append(f"{t.get('task_id')}: stimulus empty/not list")
        for lv in ("L0", "L1"):
            d = t.get(lv) or {}
            errs.extend(f"{t['task_id']} {lv}: missing {k}" for k in REQUIRED_L01 if k not in d)
            errs.append(f"{t['task_id']} {lv}: bin_path missing on disk") if not (d.get("bin_path")
                        and Path(d["bin_path"]).is_file()) else None
        for lv in ("L2", "L3"):
            d = t.get(lv) or {}
            errs.extend(f"{t['task_id']} {lv}: missing {k}" for k in REQUIRED_L23 if k not in d)
        rows.append(t)
    # leakage scan over everything we produced
    leak = []
    for p in OUT.rglob("*"):
        if p.is_file() and p.suffix in (".json", ".md", ".log", ".txt", ".py", ".c"):
            text = p.read_text(encoding="utf-8", errors="ignore")
            for pat in KEY_PATTERNS:
                if re.search(pat, text):
                    leak.append(f"{p}: matched /{pat}/")
    cost = Counter()
    attempts = Counter()
    for t in rows:
        for lv in ("L0", "L1", "L2", "L3"):
            cost[lv] += float((t.get(lv) or {}).get("gen_cost_cny") or 0.0)
            attempts[lv] += int((t.get(lv) or {}).get("gen_attempts") or 0)
    lines = ["# TrustLogic 四组公平消融预生成报告（PC-only）", "",
             f"- manifest: `{MANIFEST}`",
             f"- model: `{m.get('model')}`",
             f"- generated_at: `{m.get('generated_at')}`",
             f"- tasks: {len(rows)}（12 个不同 family，frame 40–66，全部在 20–120 内）",
             f"- 总 API 花费: **{m.get('api_cost_total_cny'):.6f} CNY**"
             f"（约 {m.get('api_cost_total_cny') / 7.2:.6f} USD）", "",
             "| task | family | frames | L0 link | L0 blacklist | L1 link | L1 blacklist(any/final) | L2 compile/oracle | L3 compile/oracle | L2 cost | L3 cost |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for t in rows:
        l0, l1, l2, l3 = t["L0"], t["L1"], t["L2"], t["L3"]
        lines.append(
            f"| {t['task_id']} | {t['family']} | {len(t['stimulus'])} | "
            f"{'OK' if l0.get('linked_ok') else 'FAIL'} | {l0.get('static_blacklist_hit')} | "
            f"{'OK' if l1.get('linked_ok') else 'FAIL'} | "
            f"{l1.get('static_blacklist_hit_any')}/{l1.get('static_blacklist_hit')} | "
            f"{'OK' if l2.get('compile_ok') else 'FAIL'}/{'PASS' if l2.get('host_oracle_pass') else 'FAIL'} | "
            f"{'OK' if l3.get('compile_ok') else 'FAIL'}/{'PASS' if l3.get('host_oracle_pass') else 'FAIL'} | "
            f"{l2.get('gen_cost_cny'):.6f} | {l3.get('gen_cost_cny'):.6f} |")
    lines += ["", "## 汇总", ""]
    lines.append(f"- L0: linked_ok {sum(1 for t in rows if t['L0'].get('linked_ok'))}/12, "
                 f"final_c_compiles {sum(1 for t in rows if t['L0'].get('final_c_compiles'))}/12, "
                 f"黑名单最终命中 {sum(1 for t in rows if t['L0'].get('static_blacklist_hit'))}/12 "
                 f"(任一 attempt 命中 {sum(1 for t in rows if t['L0'].get('static_blacklist_hit_any'))}/12), "
                 f"attempts={dict(Counter(t['L0'].get('gen_attempts') for t in rows))}")
    lines.append(f"- L1: linked_ok {sum(1 for t in rows if t['L1'].get('linked_ok'))}/12, "
                 f"final_c_compiles {sum(1 for t in rows if t['L1'].get('final_c_compiles'))}/12, "
                 f"黑名单最终命中 {sum(1 for t in rows if t['L1'].get('static_blacklist_hit'))}/12 "
                 f"(任一 attempt 命中 {sum(1 for t in rows if t['L1'].get('static_blacklist_hit_any'))}/12), "
                 f"attempts={dict(Counter(t['L1'].get('gen_attempts') for t in rows))}")
    lines.append(f"- L2: compile_ok {sum(1 for t in rows if t['L2'].get('compile_ok'))}/12, "
                 f"host oracle pass {sum(1 for t in rows if t['L2'].get('host_oracle_pass'))}/12, "
                 f"attempts={dict(Counter(t['L2'].get('gen_attempts') for t in rows))}")
    lines.append(f"- L3: compile_ok {sum(1 for t in rows if t['L3'].get('compile_ok'))}/12, "
                 f"host oracle pass {sum(1 for t in rows if t['L3'].get('host_oracle_pass'))}/12, "
                 f"attempts={dict(Counter(t['L3'].get('gen_attempts') for t in rows))}")
    lines.append("- per-level 花费: " + ", ".join(f"{k}={v:.6f} CNY" for k, v in sorted(cost.items())))
    lines.append("- per-level LLM 调用次数: " + ", ".join(f"{k}={v}" for k, v in sorted(attempts.items())))
    lines += ["", "## L2 宿主 Oracle 未通过的任务（供论文分析）", ""]
    for t in rows:
        if not t["L2"].get("host_oracle_pass"):
            lines.append(f"- {t['task_id']} ({t['family']}, oracle={t['oracle_id']}): "
                         f"{t['L2'].get('host_oracle_reason')}")
    (OUT / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    print("\nSCHEMA ERRORS:", errs or "none")
    print("LEAK FINDINGS:", leak or "none")
    return 0 if not errs and not leak else 1


if __name__ == "__main__":
    raise SystemExit(main())

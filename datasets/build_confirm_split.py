#!/usr/bin/env python3
"""Build a brand-new, never-before-touched confirm split (N=96) with distinct seed.

Purpose: absolute elimination of any ambiguity about prior exploratory runs on
`expressive_holdout.jsonl`. This dataset is generated with a fresh random seed
after all SLIR 2.0 code, grammar, prompts, and Safety Kernel are already frozen,
gets a SHA-256 commitment written BEFORE the single evaluation run, and is
evaluated exactly once by `strategy_gate.py --split confirm --final`.
"""
from __future__ import annotations
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from datasets.build_expressive_dataset import make_task, verify_split  # noqa: E402
import random  # noqa: E402


def main() -> int:
    rng = random.Random(987654321)  # brand-new seed never used in dev/eval/holdout construction
    fams = ["period_oscillate", "seq_loop", "shake_count", "turns_count"]
    tasks: list[dict] = []
    counts = {f: 0 for f in fams}
    for i in range(96):
        fam = fams[i % 4]
        # Offset local preset index by +11 so parameter combinations differ from dev/eval/holdout items
        t = make_task(fam, counts[fam] + 11, rng)
        t["task_id"] = f"ELB-CONFIRM-{i + 1:03d}"
        t["split"] = "confirm"
        counts[fam] += 1
        tasks.append(t)
    p = ROOT / "datasets" / "expressive_confirm.jsonl"
    text = "\n".join(json.dumps(t, ensure_ascii=False, sort_keys=True) for t in tasks) + "\n"
    p.write_bytes(text.encode("utf-8"))  # write_bytes avoids CRLF translation
    sha = hashlib.sha256(p.read_bytes()).hexdigest()
    # Self-verify reference SLIR calibration on confirm tasks without touching oracle logic
    s = verify_split(tasks)
    s["sha256"] = sha
    (ROOT / "artifacts" / "metrics" / "expressive_confirm_build.json").write_text(
        json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
    with (ROOT / "datasets" / "EXPRESSIVE_HOLDOUT_SHA256.txt").open("a", encoding="utf-8") as fp:
        fp.write(f"{sha}  expressive_confirm.jsonl\n")
    print(f"confirm N={len(tasks)} ref_pass={s['ref_pass']}/96 sha256={sha}")
    return 0 if s["ref_pass"] >= 92 else 1


if __name__ == "__main__":
    raise SystemExit(main())

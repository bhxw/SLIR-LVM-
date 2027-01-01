"""Anti-leak audit (no LLM calls): build every S1/S2/S3 prompt offline and check it.

For each task of the given splits this rebuilds the exact messages the pipeline
would send (``cloud.pipeline._build_messages``) and runs
``cloud.prompts.check_prompt_no_leak``.

It reports three classes of hits:
  * ``public_grammar``  - the token is a public capability name that the prompt
    is required to document (false positive of the frozen assertion; filtered by
    experiments/rq1/leak_patch.py);
  * ``real``            - anything else: would be a genuine answer leak and the
    run must stop;
  * plus a structural check that no ``oracle`` / ``params`` / ``reference_slir``
    JSON blob is embedded verbatim.

Usage:
    .venv/Scripts/python.exe experiments/rq1/01_leak_audit.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import leak_patch  # noqa: E402
import rq1_common as C  # noqa: E402

from cloud import prompts  # noqa: E402
from cloud.pipeline import _build_messages, match_templates_safe  # noqa: E402


def audit_task(task: dict) -> dict:
    public = leak_patch.public_text()
    matched = match_templates_safe(task["instruction"], top_k=3)
    out = {"task_id": task["task_id"], "strategies": {}, "structural": {}}
    for strategy in ("S1", "S2", "S3"):
        for output_format in ("text",):
            msgs = _build_messages(level="L3", strategy=strategy, instruction=task["instruction"],
                                   matched=matched, period_ms=int(task["period_ms"]),
                                   repair_feedback=None, output_format=output_format)
            text = prompts.messages_text(msgs)
            hits = prompts.check_prompt_no_leak(text, task)
            out["strategies"][strategy] = {
                "prompt_chars": len(text),
                "hits": sorted(hits),
                "public_grammar_hits": sorted(h for h in hits if h in public),
                "real_hits": sorted(h for h in hits if h not in public),
            }
            for key in C.LEAK_KEYS:
                value = task.get(key)
                if value is None:
                    continue
                blob = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False,
                                                                        sort_keys=True)
                out["structural"][f"{strategy}:{key}"] = blob in text
    return out


def main() -> int:
    report = {"note": "offline prompt audit; public_grammar hits are false positives of the "
                      "frozen leak assertion and are filtered by leak_patch.py",
              "splits": {}}
    for split in ("strategy_eval", "holdout", "dev"):
        tasks = C.load_tasks(split)
        rows = [audit_task(t) for t in tasks]
        flagged = [r for r in rows if any(v["real_hits"] for v in r["strategies"].values())]
        public = [r for r in rows if any(v["public_grammar_hits"] for v in r["strategies"].values())]
        structural_bad = [r["task_id"] for r in rows
                          if any(r["structural"].values())]
        hit_tokens = sorted({h for r in rows for v in r["strategies"].values()
                             for h in v["public_grammar_hits"]})
        report["splits"][split] = {
            "tasks": len(tasks),
            "true_leak_tasks": [r["task_id"] for r in flagged],
            "structural_leak_tasks": structural_bad,
            "false_positive_tasks": [r["task_id"] for r in public],
            "false_positive_tokens": hit_tokens,
            "per_task": rows,
        }
        print(f"[{split}] tasks={len(tasks)} true_leak={len(flagged)} "
              f"structural_leak={len(structural_bad)} false_positive_tasks={len(public)} "
              f"tokens={hit_tokens}", flush=True)
    C.METRICS.mkdir(parents=True, exist_ok=True)
    out = C.METRICS / "rq1_leak_audit.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[done] {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

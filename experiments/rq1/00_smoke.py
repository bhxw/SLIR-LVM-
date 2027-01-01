"""RQ1 smoke test: one real generation per strategy (S1/S2/S3) on one task.

Purpose: verify API connectivity, model id, enable_thinking=False, seed support,
token/cost accounting and end-to-end latency before the full strategy round.
Writes nothing to stdout except ASCII summary; the full scene is saved as JSON.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from cloud.pipeline import generate_scene  # noqa: E402

OUT = Path(__file__).resolve().parent / "smoke"
OUT.mkdir(parents=True, exist_ok=True)
MODEL = "deepseek-v4.1-flash-1214"
SEED = 42


def main() -> int:
    tasks = [json.loads(l) for l in (REPO / "datasets" / "strategy_eval_set.jsonl").open(encoding="utf-8")]
    task = tasks[0]
    summary = {"task_id": task["task_id"], "model": MODEL, "seed": SEED, "strategies": {}}
    for strategy in ("S1", "S2", "S3"):
        t0 = time.perf_counter()
        scene = generate_scene(
            task["instruction"],
            level="L3",
            strategy=strategy,
            provider="dashscope",
            model=MODEL,
            period_ms=int(task["period_ms"]),
            task=task,                  # semantic Test Oracle
            max_repairs=2,
            simulate_check=True,
            safety_filter=True,
            temperature=0.2,
            enable_thinking=False,
            seed=SEED,
            timeout_s=60.0,
        )
        wall = round((time.perf_counter() - t0) * 1000.0, 1)
        (OUT / f"smoke_{strategy}.json").write_text(
            json.dumps(scene, ensure_ascii=False, indent=1), encoding="utf-8")
        row = {
            "wall_ms": wall,
            "attempts": scene["total_attempts"],
            "first_pass_compile": scene["first_pass_compile"],
            "first_pass_semantic": scene["first_pass_semantic"],
            "final_semantic_ok": scene["final_semantic_ok"],
            "tokens_in": scene["total_tokens_in"],
            "tokens_out": scene["total_tokens_out"],
            "cost_cny": scene["cost_cny"],
            "latency_ms_total": scene["latency_ms_total"],
            "n_templates": len(scene["templates"]),
            "prompt_leak_checked": scene.get("prompt_leak_checked"),
            "finish_reasons": [a.get("finish_reason") for a in scene["attempts"]],
            "errors": [[e.get("code") for e in a.get("errors", [])] for a in scene["attempts"]],
            "reason_zh_head": str(scene.get("reason_zh", ""))[:120],
        }
        summary["strategies"][strategy] = row
        print(json.dumps({"strategy": strategy, **row}, ensure_ascii=True), flush=True)
    (OUT / "smoke_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                                           encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

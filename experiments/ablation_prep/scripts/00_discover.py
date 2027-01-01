"""Discovery for the 4-level fair ablation (L0/L1/L2/L3).

Read-only: inspects tasks_dev.jsonl, dataset oracles, compiler templates and the
host SafeVM bridge.  Writes a small JSON record under experiments/ablation_prep/.
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

TRUSTLOGIC = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(TRUSTLOGIC))

from cloud import pipeline, vm_bridge  # noqa: E402
from datasets import oracles  # noqa: E402

OUT = TRUSTLOGIC / "experiments" / "ablation_prep"
OUT.mkdir(parents=True, exist_ok=True)


def main() -> int:
    tasks = [json.loads(line) for line in
             (TRUSTLOGIC / "datasets" / "tasks_dev.jsonl").read_text(encoding="utf-8").splitlines()
             if line.strip()]
    rows = []
    for t in tasks:
        try:
            frames = oracles.make_stimulus(t)
            n_frames = len(frames)
            err = None
        except Exception as exc:  # noqa: BLE001
            n_frames = -1
            err = f"{type(exc).__name__}: {exc}"
        rows.append({"task_id": t["task_id"], "family": t.get("family"),
                     "period_ms": t.get("period_ms"), "n_frames": n_frames,
                     "difficulty": t.get("difficulty"),
                     "oracle_id": (t.get("oracle") or {}).get("id"),
                     "stimulus_err": err})
    fam = Counter(r["family"] for r in rows)
    deps = pipeline.dependencies_status()
    templates_meta = {}
    try:
        from compiler import templates as T
        all_t = T.list_templates()
        templates_meta = {"count": len(all_t),
                          "ids": [x.get("id") for x in all_t][:40]}
    except Exception as exc:  # noqa: BLE001
        templates_meta = {"error": f"{type(exc).__name__}: {exc}"}
    match_demo = {}
    for r in rows[:6]:
        t = next(x for x in tasks if x["task_id"] == r["task_id"])
        matched = pipeline.match_templates_safe(t["instruction"], top_k=3)
        match_demo[r["task_id"]] = [m.get("id") for m in matched]
    record = {
        "total_tasks": len(rows),
        "family_counts": dict(sorted(fam.items())),
        "families_total": len(fam),
        "rows": rows,
        "dependencies": deps,
        "vm_available": vm_bridge.available(),
        "vm_info": vm_bridge.info(),
        "templates": templates_meta,
        "match_demo": match_demo,
    }
    (OUT / "records" / "discover.json").parent.mkdir(parents=True, exist_ok=True)
    (OUT / "records" / "discover.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in record.items() if k != "rows"},
                     ensure_ascii=False, indent=2))
    print("--- rows ---")
    for r in rows:
        print(json.dumps(r, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

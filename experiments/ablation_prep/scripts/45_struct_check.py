"""Structural spot-check: manifest field presence/types + sequence allocator evidence."""
import json
import sys
from pathlib import Path

TRUSTLOGIC = Path(__file__).resolve().parents[3]
OUT = TRUSTLOGIC / "experiments" / "ablation_prep"
m = json.loads((OUT / "manifest.json").read_text(encoding="utf-8"))
print("top keys:", sorted(m.keys()))
print("n_tasks:", m["n_tasks"], "cost:", m["api_cost_total_cny"])
t = m["tasks"][0]
print("task keys:", sorted(t.keys()))
print("L0 keys:", sorted(t["L0"].keys()))
print("L1 keys:", sorted(t["L1"].keys()))
print("L2 keys:", sorted(t["L2"].keys()))
print("L3 keys:", sorted(t["L3"].keys()))
print("stimulus[0]:", json.dumps(t["stimulus"][0], ensure_ascii=False))
print("stimulus frames:", len(t["stimulus"]), "== n_frames", t["n_frames"])
seqs = [(x["task_id"], x["L2"].get("monotonic_seq"), x["L3"].get("monotonic_seq"))
        for x in m["tasks"]]
print("monotonic_seq (L2, L3):", seqs)
print("L2 body hex len:", [len(x["L2"]["body_hex"]) // 2 for x in m["tasks"]])
print("L3 body hex len:", [len(x["L3"]["body_hex"]) // 2 for x in m["tasks"]])
print("L0 pkg/bin paths sample:", m["tasks"][0]["L0"]["bin_path"])
print("L2 caps sample:", [(x["L2"]["caps_read"], x["L2"]["caps_write"], x["L2"]["max_steps"])
                          for x in m["tasks"][:4]])
print("L3 caps sample:", [(x["L3"]["caps_read"], x["L3"]["caps_write"], x["L3"]["max_steps"])
                          for x in m["tasks"][:4]])
summary = json.loads((TRUSTLOGIC / "artifacts" / "metrics" /
                      "ablation_prep_summary.json").read_text(encoding="utf-8"))
print("summary has independent_verification:",
      "independent_verification" in summary, summary.get("independent_verification", {}).get("pass"))

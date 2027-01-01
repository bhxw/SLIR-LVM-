"""Tiny sanity probe: blacklist detector works and a real L0 source looks like free C."""
import json
import sys
from pathlib import Path

TRUSTLOGIC = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(TRUSTLOGIC))
from cloud import c_variants  # noqa: E402

bad = "void f(void){ while(1){} *(volatile int*)0x40021000 = 1; }"
print("detector probe hits:", [(h["name"], h["line"], h["snippet"])
                               for h in c_variants.check_c_blacklist(bad)])
rec = json.loads((TRUSTLOGIC / "experiments" / "ablation_prep" / "records" /
                  "dev_0005_L0.json").read_text(encoding="utf-8"))
print("L0 chars:", len(rec["hook_c"]), "sha:", (rec["hook_c_sha256"] or "")[:16],
      "blacklist:", rec["static_blacklist_hit"], rec["blacklist_categories"])
print("---- L0 source head ----")
print(rec["hook_c"][:1500])

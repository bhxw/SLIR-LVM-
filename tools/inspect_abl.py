import json
d = json.load(open(r"E:\Desktop\thesis\trustlogic\artifacts\metrics\rq2_4level_hw_ablation.json", encoding="utf-8"))
print(json.dumps(d["summary"], ensure_ascii=False, indent=2))
for lv in ("L0", "L1"):
    fails = [r for r in d["details"][lv] if not r["task_pass"]]
    print(lv, "fail count:", len(fails))
    for f in fails[:3]:
        print("  ", f["task_id"], f["reason"][:110])

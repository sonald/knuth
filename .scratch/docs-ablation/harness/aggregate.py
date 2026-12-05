#!/usr/bin/env python3
"""汇总 18 个 replicate:composite、median、裁决规则 R1/R2、泄漏审计矩阵。"""
import json
import statistics
from pathlib import Path

import importlib.util

S = Path("/private/tmp/claude-501/s/305622206848/scratchpad/eval")
spec = importlib.util.spec_from_file_location("audit", S / "audit.py")
audit_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit_mod)

mapping = json.loads((S / "mapping.json").read_text())
rows = []
for w, cond in sorted(mapping.items(), key=lambda kv: kv[1]):
    if not cond.startswith("t") or cond.endswith("P0"):
        continue
    score = json.loads((S / "results" / f"{w}.score.json").read_text())
    judge = json.loads((S / "results" / f"{w}.judge.json").read_text())
    a = audit_mod.audit(w)
    composite = round(score["partial_score"] + 0.2 * (judge["judge"] or 0), 2)
    rows.append({
        "cond": cond, "worker": w,
        "probe_frac": score["probe_frac"], "regression": score["regression"],
        "judge": judge["judge"], "composite": composite,
        "doc_opens": a["doc_opens"], "cost": a["cost_usd"], "turns": a["turns"],
    })

by = {}
for r in rows:
    by.setdefault(r["cond"][:3], []).append(r["composite"])  # t1A / t1B / ...

med = {k: statistics.median(v) for k, v in sorted(by.items())}
print(json.dumps({"rows": rows, "medians": med}, ensure_ascii=False, indent=1))

# 裁决
for task in ("t1", "t2"):
    a, b, c = med[f"{task}A"], med[f"{task}B"], med[f"{task}C"]
    print(f"{task}: A={a} B={b} C={c}  | B-C={round(b-c,2)}  A-B={round(a-b,2)}")
r1 = statistics.mean([med["t1B"] - med["t1C"], med["t2B"] - med["t2C"]])
r2 = statistics.mean([med["t1A"] - med["t1B"], med["t2A"] - med["t2B"]])
print(f"R1 (domain 层, B−C 两任务均值): {round(r1,2)}  -> {'保留' if r1 >= 2 else '删除'}")
print(f"R2 (meta 层, A−B 两任务均值): {round(r2,2)}  -> {'保留' if r2 >= 2 else '除名/删除'}")

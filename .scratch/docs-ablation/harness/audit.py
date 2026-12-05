#!/usr/bin/env python3
"""从 worker transcript 审计文档打开情况(Read / Bash cat|grep|rg|head|sed / Grep / Glob)。"""
import json
import re
import sys
from pathlib import Path

S = Path("/private/tmp/claude-501/s/305622206848/scratchpad/eval")
DOC = re.compile(r"(docs/[\w./-]+|CONTEXT\.md|AGENTS\.md)")


def audit(w: str) -> dict:
    opened: dict[str, int] = {}
    denials = 0
    cost = turns = None
    f = S / "results" / f"{w}.jsonl"
    for line in f.read_text().splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if e.get("type") == "result":
            denials = len(e.get("permission_denials", []))
            cost = e.get("total_cost_usd")
            turns = e.get("num_turns")
            err = e.get("is_error")
        if e.get("type") != "assistant":
            continue
        for b in e.get("message", {}).get("content", []):
            if b.get("type") != "tool_use":
                continue
            i = b.get("input", {})
            text = ""
            if b["name"] in ("Read",):
                text = i.get("file_path", "")
            elif b["name"] == "Bash":
                text = i.get("command", "")
            elif b["name"] in ("Grep", "Glob"):
                text = (i.get("path") or "") + " " + (i.get("pattern") or "")
            for m in DOC.findall(text):
                m = m.rstrip(".,;:'\"")
                opened[m] = opened.get(m, 0) + 1
    return {"worker": w, "doc_opens": opened, "denials": denials,
            "cost_usd": cost, "turns": turns, "is_error": err}


if __name__ == "__main__":
    print(json.dumps(audit(sys.argv[1]), ensure_ascii=False, indent=1))

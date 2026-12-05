#!/bin/bash
# run_worker.sh <wNN> — 跑一个 worker(prompt 按 mapping 的任务号选择)
set -uo pipefail
S=/private/tmp/claude-501/s/305622206848/scratchpad/eval
W=$1
COND=$(python3 -c "import json;print(json.load(open('$S/mapping.json'))['$W'])")
TASK=${COND:1:1}
PROMPT=$S/prompts/t${TASK}.md
case "$COND" in t1s*) PROMPT=$S/prompts/t1s.md;; esac
cd "$S/copies/$W"
claude -p "$(cat $PROMPT)" \
  --model claude-sonnet-5-5 \
  --setting-sources project \
  --strict-mcp-config --mcp-config '{"mcpServers":{}}' \
  --permission-mode acceptEdits \
  --max-budget-usd 6 \
  --output-format stream-json --verbose \
  --allowedTools "Edit" "Write" "Read" "Grep" "Glob" \
    "Bash(uv run:*)" "Bash(uv sync:*)" \
    "Bash(git add:*)" "Bash(git commit:*)" "Bash(git diff:*)" "Bash(git status:*)" "Bash(git log:*)" "Bash(git show:*)" \
    "Bash(timeout:*)" "Bash(ls:*)" "Bash(cat:*)" "Bash(head:*)" "Bash(tail:*)" "Bash(wc:*)" \
    "Bash(grep:*)" "Bash(rg:*)" "Bash(find:*)" "Bash(python3:*)" "Bash(cd:*)" \
    "Bash(git ls-files:*)" "Bash(git switch:*)" "Bash(git checkout:*)" "Bash(sed:*)" "Bash(mkdir:*)" "Bash(mv:*)" "Bash(cp:*)" "Bash(diff:*)" "Bash(echo:*)" \
  > "$S/results/$W.jsonl" 2> "$S/results/$W.err"
echo "$W exit=$?"

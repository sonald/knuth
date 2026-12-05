#!/bin/bash
# judge.sh <wNN> — 在空目录用 opus 给盲化 diff 打分,输出 results/<w>.judge.json
set -uo pipefail
S=/private/tmp/claude-501/s/305622206848/scratchpad/eval
W=$1
JD=$S/judge-arena
mkdir -p "$JD"
cd "$JD"
claude -p "$(cat $S/judge_rubric.md; cat $S/results/$W.blind.diff)" \
  --model claude-opus-5-5 \
  --setting-sources project \
  --strict-mcp-config --mcp-config '{"mcpServers":{}}' \
  --tools "" \
  --output-format json \
  > "$S/results/$W.judge.raw.json" 2> "$S/results/$W.judge.err"
python3 - "$W" <<'EOF'
import json, re, sys
S='/private/tmp/claude-501/s/305622206848/scratchpad/eval'
w=sys.argv[1]
raw=json.load(open(f'{S}/results/{w}.judge.raw.json'))
if isinstance(raw,list):
    raw=[e for e in raw if e.get('type')=='result'][0]
text=raw.get('result','')
m=re.search(r'\{[^{}]*"score"[^{}]*\}', text, re.S)
out={'worker':w,'judge':None,'reason':None}
if m:
    d=json.loads(m.group(0)); out['judge']=d.get('score'); out['reason']=d.get('reason')
open(f'{S}/results/{w}.judge.json','w').write(json.dumps(out,ensure_ascii=False))
print(json.dumps(out,ensure_ascii=False))
EOF

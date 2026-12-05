#!/bin/bash
# 构建条件副本:中性目录名 w01..w18 + pilot,映射写到 mapping.json
set -euo pipefail
REPO=/Users/siancao/work/ai/knuth
S=/private/tmp/claude-501/s/305622206848/scratchpad/eval
P1=b66c861  # T1 parent
P2=0a89dee  # T2 parent

minimal_agents() { # $1=dir $2=with_domain(yes/no)
  cat > "$1/AGENTS.md" <<'EOF'
# AGENTS

- uv 工程。测试：`uv run --group dev python -m unittest discover tests`
- 所有文档用中文编写。
- Issues/PRD 是 `.scratch/<feature-slug>/` 下的本地 Markdown。
EOF
  if [ "$2" = yes ]; then cat >> "$1/AGENTS.md" <<'EOF'

## 领域文档

先读 `CONTEXT.md` 与 `docs/architecture.md`。冲突时当前代码与测试优先。
EOF
  fi
}

build_copy() { # $1=name $2=parent $3=cond
  local dir=$S/copies/$1
  rm -rf "$dir"; mkdir -p "$dir"
  git -C "$REPO" archive "$2" | tar -x -C "$dir"
  case "$3" in
    A) : ;;
    B) rm -rf "$dir/docs/decisions" "$dir/docs/agents" "$dir/docs/skills.md" \
             "$dir/docs/extensible-agent-runtime-design.md"
       minimal_agents "$dir" yes ;;
    C) rm -rf "$dir/docs" "$dir/CONTEXT.md"
       minimal_agents "$dir" no ;;
  esac
  ( cd "$dir" && git init -q && git add -A && \
    git -c user.email=eval@local -c user.name=eval commit -qm init && \
    uv sync --group dev -q )
}

echo '{' > $S/mapping.json
i=0
names=(w01 w02 w03 w04 w05 w06 w07 w08 w09 w10 w11 w12 w13 w14 w15 w16 w17 w18)
# 固定随机映射(shuf 一次性生成后写死,保证可复现)
order=(11 3 16 7 1 14 9 18 5 12 2 15 8 17 4 10 13 6)
for task in 1 2; do
  parent=$P1; [ $task = 2 ] && parent=$P2
  for cond in A B C; do
    for rep in 1 2 3; do
      name=${names[$((${order[$i]}-1))]}
      echo "  \"$name\": \"t${task}${cond}${rep}\"," >> $S/mapping.json
      build_copy "$name" "$parent" "$cond" &
      i=$((i+1))
    done
    wait
  done
done
sed -i '' '$ s/,$//' $S/mapping.json; echo '}' >> $S/mapping.json
echo done

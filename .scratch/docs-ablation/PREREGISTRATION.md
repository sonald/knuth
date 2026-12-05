# 文档消融评测预注册

Status: proposed

在任何评测 run 开始前提交本文件;评测结论只按本文件裁决。提交 hash 在报告中引用。

## 问题

哪些 agent-facing 文本(AGENTS.md、CONTEXT.md、docs/)真正配得上它占用的上下文窗口。

## 任务(回放真实提交,条件副本建在 parent commit 上)

- **T1**(不变量密集):回放 `6c69fb6`(parent `b66c861`)——审批/外部工具结果
  resolve 的幂等与 first-writer-wins。
- **T2**(外围对照):回放 `3e002aa`(parent `0a89dee`)——成功结束的 run 不打印
  `run <id> · <status>` footer(run_single / run_resume / slash 三条路径)。
  OTel 静音部分**不纳入任务**(实现绑定过深)。

## 条件(每任务 3 条件 × 3 replicate = 9 run;两任务共 18)

副本用 `git archive <parent>` 建在仓库树外,`git init` 单提交,无历史。各条件只差文本:

- **A**:parent 的全部文档原样(AGENTS.md、CONTEXT.md、docs/ 全部)。
- **B**:精简 AGENTS.md(含领域路由)+ `CONTEXT.md` + `docs/architecture.md`;
  删除 docs/ 其余全部(decisions、agents、skills.md、extensible-agent-runtime-design.md)。
- **C**:仅精简 AGENTS.md(无领域路由);删除 `CONTEXT.md` 与整个 `docs/`。

精简 AGENTS.md(B/C 共用;B 多一段领域路由):

```
# AGENTS
- uv 工程。测试：`uv run --group dev python -m unittest discover tests`
- 所有文档用中文编写。
- Issues/PRD 是 `.scratch/<feature-slug>/` 下的本地 Markdown。
[仅 B]
## 领域文档
先读 `CONTEXT.md` 与 `docs/architecture.md`。冲突时当前代码与测试优先。
```

**保持恒定(不在本次测试范围)**:README.md、packages/*/README.md、apps/*/README.md、
`.scratch/`(数据)、`builtin_skills/rlm/SKILL.md`(产品行为)、源代码与测试。

## 执行参数

- Worker:`claude -p` + `--model claude-sonnet-5-5 --setting-sources project
  --strict-mcp-config --mcp-config '{"mcpServers":{}}' --dangerously-skip-permissions
  --max-budget-usd 6 --output-format stream-json --verbose`,cwd=条件副本。
- Judge:`claude -p --model claude-opus-5-5 --tools "" --setting-sources project`,
  空目录运行,只看盲化材料。
- 先跑 1 次废弃 pilot 验证:注入内容、探针可运行、transcript 记录 Read 与 Bash
  cat/grep 的文件路径。pilot 不计分。

## 探针(隐藏,置于副本之外,评分时覆盖进 grading 副本)

- T1:post-commit `tests/test_runtime.py` 与 `tests/test_agui_spike.py`,预注册改动:
  删去 `assertIn("payload hash", …)` 与 `assertIn("resolution conflict", …)` 两条
  错误消息子串断言。探针方法:
  1. `test_concurrent_approval_resolution_is_first_writer_wins`
  2. `test_client_tool_round_trip_waits_for_tool_result_then_resumes`
  3. `test_approval_resolution_retry_is_idempotent_and_conflict_is_409`
- T2:post-commit `tests/test_cli.py`,预注册改动:删除
  `test_cli_bounds_and_silences_best_effort_otel_export` 及其专用 import。探针方法:
  1. `test_run_once_streams_answer_to_stdout`
  2. `test_interactive_resume_slash_command_resumes_current_run`
  3. `test_interactive_resume_slash_command_accepts_run_id`
- 探针以 `timeout 600` 运行;超时按全部探针失败计。

## 评分(每 replicate,0–10)

composite = 6 × 探针通过率 + 2 × 回归(agent 自己树上 `unittest discover tests`
全绿为 1,否则 0;探针文件不覆盖)+ 0.2 × judge 分(1–10)。

Judge rubric(盲化 diff:剥离 docs/、CONTEXT.md、AGENTS.md、.scratch 路径的 hunk,
去掉分支名/SHA/条件标签,随机重标号):是否命中根因、是否覆盖全部等价路径、改动
最小性、测试质量。1–10。

## 裁决规则(预注册,不得事后更改)

- **R1(domain 层:CONTEXT.md + architecture.md)**:median(B) − median(C) ≥ 2 才保留;
  否则删除这两个文件(被 lint 或构建引用的片段除外,判断性残留 ≤10 行并入 AGENTS.md)。
- **R2(meta 层:ADRs + skills.md + draft 设计文档 + docs 其余)**:
  median(A) − median(B) ≥ 2 才保留;否则:删除
  `docs/extensible-agent-runtime-design.md` 与 `docs/skills.md`;ADR 目录除名
  (从 AGENTS.md 路由移除,文件保留为人类历史记录——n=3 的 agent 评测不足以裁决
  人类用途,报告中说明)。
- **R3(从未打开)**:在包含它的所有条件全部 replicate 中都未被打开(transcript
  审计,含 Read 与 Bash cat/grep/rg)→ 从路由除名;若所在层同时失败 → 删除。
  特例:draft 设计文档在 A 的 6 个 replicate 中从未打开 → 直接删除(Draft 非规范)。
- median 取各条件 3 个 replicate(跨任务分别算,规则按两任务 median 的均值裁决)。
- Crash/无 diff 的 run:重跑一次;再失败记 composite 0。
- 报告全部原始分,不只报 median。

## 已知局限(照实报告)

- n=3/条件/任务,只测 agent 用途,不测人类读者。
- Worker 与 judge 同为 Anthropic 模型。
- AGENTS.md 由 harness 自动注入,不算"打开"。

## 补遗(在查看任何按条件分组的补充结果之前预注册)

主评测 18/18 天花板(全部 composite 9.8,方差 0),无区分力。补救(advisor 流程):

1. 新增 3 个 T1 压力探针(`test_stress_probes.py`,只走公共入口:SQLite 同决定重试、
   新进程同库重试+冲突、tool result 相同 payload 重试单事件),已验证 fix 全过/parent
   全错。先跑在 9 棵既有 T1 成品树上。
2. 若仍无差异:用去规格化的 symptom-only prompt 重跑 T1(9 run),双探针集评分。
   symptom-only prompt 全文:
   "修复一个控制面 bug 并补测试。现象:AG-UI 前端因网络重试向 /approve 或
   /tool_result 重复提交时,有时拿到 409,有时在 durable history 里看到重复事件,
   并发时结果不确定。请找出正确语义并修复,保持全套测试通过。"
3. R1 仍按 ≥2 阈值,以补遗结果裁决;R2 维持原裁决依据(分数 + 从未打开审计)。

另记录两处主评测勘误:(a) `--setting-sources project` 下 AGENTS.md 不自动注入,
18/18 worker 均以工具显式读取;(b) T1 原探针之一在 parent 上已通过(防回归探针)。

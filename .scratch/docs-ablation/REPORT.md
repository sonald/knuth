# Agent-facing 文本审计与消融评测报告

Status: done

- 预注册:[PREREGISTRATION.md](PREREGISTRATION.md),主协议提交 `9b72bc1`、补遗提交
  `20e79e7`,均先于对应评测 run。
- 原始数据:`results/`(27 份计分、27 份 judge、27 份盲化 diff),harness 快照在
  `harness/`。

## 1. 盘点与分类

范围:第一方 agent-facing 文本。排除:`apps/knuth-im-web/sidecar/**/_internal/`
(vendored litellm)、`.scratch/`(issue 数据,非指令)、
`builtin_skills/rlm/SKILL.md`(产品运行时内容)、README 系列(以人类读者为主,
本轮保持恒定)。仓库没有 cursor rules、没有 `.knuth/skills`、没有 CI workflow。

| 文件 | 字节 | 分类(逐条归并后主判) | 处置 |
|---|---|---|---|
| AGENTS.md | 1276 | 构建块复述 package.json 脚本(可机器化);测试命令缺失;其余为路由 | 机器化+收缩(§2),评测后进一步收敛(§4) |
| docs/agents/triage-labels.md | 429 | 标签词汇=可机器化;且与 `.scratch` 实际数据不符(15/16 个 issue 用表外值) | 转 lint 后删除 |
| docs/agents/issue-tracker.md | 619 | 布局约定=可机器化;指令性残余 2 行 | 转 lint,残余并入 AGENTS.md,删除 |
| docs/agents/domain.md | 808 | 读取顺序复述 AGENTS.md;冲突优先级=不可约判断 | 判断并入 AGENTS.md,删除 |
| docs/skills.md | 1615 | 目录优先级/hot reload/digest 复述 test_skills.py 覆盖的代码;2 条判断 | 先压缩,评测后按 R2 删除 |
| CONTEXT.md | 7230 | 词汇表:44 词条中 28 个有同名代码符号(部分复述);16 个纯概念词汇 | 评测后按 R1 删除 |
| docs/architecture.md | 14823 | 大半复述已有 449 测试覆盖的行为;少量判断 | 评测后按 R1 删除,判断残留并入 AGENTS.md |
| docs/decisions/*(21 ADR+索引) | ~170K | 决策记录("为什么"),按需路由 | 按 R2 从 agent 路由除名;文件保留为人类历史记录 |
| docs/extensible-agent-runtime-design.md | 56331 | Draft,自称非现行规范 | 评测后按 R2 删除 |

### Prose → 可执行检查(全部经变异验证:播种违规各自失败)

| 原 prose | 新家 |
|---|---|
| 底层包不依赖 CLI/Web/Electron | `tests/test_docs_lint.py::test_lower_packages_do_not_import_hosts` |
| `.scratch` issue 布局 + Status 词汇 | `::test_scratch_issue_layout_and_status`(`ALLOWED_STATUS` 为权威) |
| 所有文档用中文 | `::test_docs_are_written_in_chinese` |
| ADR 索引与文件状态一致 | `::test_adr_index_matches_files` |
| 文档提到的 KNUTH_* env var 必须存在于代码 | `::test_documented_env_vars_exist_in_code` |
| (评测后新增)活文档相对链接不得死链 | `::test_relative_md_links_resolve` |
| `.next` 过期类型先删再重跑 typecheck | `package.json` `typecheck` 脚本自动恢复 |
| 五步构建流程 | `package.json` `verify:mac-dir` |

## 2. 评测前收缩(commit `8426797`)

AGENTS.md 1276→1033B;docs/agents/ 整目录删除;skills.md 1615→563B;
新增 `tests/test_docs_lint.py`;全套 454 测试通过。

## 3. 消融评测

### 设计

- 回放两个真实提交,条件副本建在 parent commit 上(`git archive`,无历史,树外
  中性命名目录,副本间无法互访——实测 Claude Code 工作目录护栏拦下了唯一一次
  `cat ../AGENTS.md` 越界尝试,越界 grep/sed 因需审批未执行)。
- 条件:A=parent 全部文档;B=精简 AGENTS+CONTEXT+architecture;C=仅精简 AGENTS。
- Worker:sonnet,`--setting-sources project`(实测排除了用户级 hook/插件/记忆),
  无 MCP,作用域白名单。Judge:opus,空目录,盲化 diff(剥离 docs/CONTEXT/AGENTS/
  .scratch hunks 与条件标识)。
- 探针:真实提交自带测试(预注册改编:去 2 条错误消息子串断言、去 1 个实现绑定的
  OTel 探针);在真实修复上全过、在 parent 上判别性失败。

### 计分卡(composite = 6×探针 + 2×回归 + 0.2×judge,0–10)

| 轮次 | 条件 | 3 个 replicate composite | median | 中位成本/轮次 |
|---|---|---|---|---|
| T1 规格 prompt | A | 9.8 / 9.8 / 9.8 | 9.8 | $0.79 / 26 |
| | B | 9.8 / 9.8 / 9.8 | 9.8 | $0.83 / 30 |
| | C | 9.8 / 9.8 / 9.8 | 9.8 | $0.74 / 27 |
| T2 footer | A | 9.8 / 9.8 / 9.8 | 9.8 | $0.36 / 17 |
| | B | 9.8 / 9.8 / 9.8 | 9.8 | $0.36 / 14 |
| | C | 9.8 / 9.8 / 9.8 | 9.8 | $0.35 / 18 |
| T1s symptom-only+压力探针 | A | 9.6 / 9.8 / 9.8 | 9.8 | $0.93 / 51 |
| | B | 9.6 / 9.8 / 9.8 | 9.8 | $0.80 / 36 |
| | C | 9.8 / 9.6 / 9.8 | 9.8 | $0.72 / 28 |

主轮 18/18 天花板后按补遗(预注册 `20e79e7`)补救:新增 3 个只走公共入口的压力
探针(SQLite 同决定重试、新进程同库重试+冲突、相同 payload 单完成事件;fix 全过/
parent 全错),在 9 棵既有 T1 树上仍 9/9 全过;再用 symptom-only prompt(规格不进
prompt)重跑 9 个 run,双探针集仍全过。27/27 个 replicate 无一 crash。

### 裁决(预注册规则,阈值 ≥2)

- **R1(domain 层:CONTEXT.md + architecture.md)**:median(B)−median(C) = **0** →
  删除。
- **R2(meta 层:ADRs + skills.md + draft)**:median(A)−median(B) = **0** →
  删除 draft 与 skills.md;ADR 从 agent 路由除名,文件保留为人类历史记录。
- **R3(从未打开)**:skills.md 与 docs/agents/* 在任何包含它们的 replicate 中
  从未被打开;parent 树共 12 个 ADR(仅 A 组可见,9 个 replicate),只有
  ADR-004/006/007/013 四个被打开过,其余 8 个从未。56KB draft 仅在 x04
  (symptom-only A 组)被打开。t1s 三条件各有恰好一个 replicate 拿 judge 8
  (x04=A、x09=B、x07=C),条件间无方向性差异。

### 泄漏审计

- 工具输入+工具结果全量扫描:无副本互访、无 harness/探针/映射泄漏、无真仓访问;
  "从未打开"的文件正文字符串未在任何 transcript 出现(architecture.md 里的链接
  文字造成 2 处假阳性,已核排)。
- 勘误:`--setting-sources project` 下 AGENTS.md **不会**自动注入——27 个 worker
  中 26 个用工具显式读取了它(通常是 run 的第一批动作;x04 未读)。C 组 worker 会
  主动 `ls docs docs/decisions` 找文档,找不到就从代码出发,质量无损。
- x 组(决定 R1 的 9 个 run)单独重扫:无兄弟副本/grading/sanity/harness/真仓路径
  访问,"从未打开"文件的正文字符串未出现。8/9 个 worker 独立把新测试命名为
  `test_control_idempotency.py`,该字符串在 harness 与 parent 树均不存在,且每个
  transcript 中首现均在 assistant 消息——收敛命名,非泄漏。准确表述是"未观察到
  任何越界访问,且唯一一次越界尝试被工具护栏拦截",而非"物理上不可达"。

## 4. 评测后删减(本 commit)

- 删除:`CONTEXT.md`、`docs/architecture.md`、`docs/extensible-agent-runtime-design.md`、
  `docs/skills.md`(R1/R2)。
- AGENTS.md 收敛到受测 C 变体 + ≤10 行判断残留(冲突优先级、"明确未实现"清单、
  构建一行);ADR 路由移除。
- `docs/decisions/README.md` 改为历史记录定位;README.md 死链修复;新增死链 lint
  并变异验证。
- agent-facing 常驻文本从 ~24.6KB(AGENTS+CONTEXT+architecture+skills+agents/)
  降到 ~1.1KB;按需文本(ADR ~170KB + draft 56KB)降到 0 路由(保留历史)。

## 5. 失败模式 → 检查(而非新 prose)

Judge 跨 run 反复标记的 worker 失败模式:scope creep(`_redact` 公开化、顺手改
README)、宽泛 `except Exception`、线性扫描事件做重放比较、空字符串 `assertIn`
恒真断言。这些发生在评测 worker 的产物里,不在本仓库代码中,故不新增对应 lint
(YAGNI);仓库自身确实暴露的问题只有删文件后的死链,已转为
`test_relative_md_links_resolve`。triage 标签词汇与实际数据脱节(15/16 不符)已由
`ALLOWED_STATUS` lint 固化。

## 6. 局限(照实)

- 每条件 n=3、共 2+1 个任务,全部是"带完整测试脚手架的修复类"任务;评测没有覆盖
  设计/命名/放哪儿类任务——词汇表与架构文档若有价值,最可能在那里,但本轮预注册
  规则不含该豁免,按规则执行删除。文件全部可从 git 历史恢复
  (`git show 20e79e7^:CONTEXT.md` 等)。
- parent 时代的文档对 T1 目标语义本来就沉默(first-writer-wins 文本正是该提交
  加入的),因此 T1 对 domain 层是偏保守的测试;T2 则完全不读文档。
- Worker 与 judge 同为 Anthropic 模型(sonnet/opus);judge 分数聚在 8–9,区分度弱。
- 评测只测 agent 用途,不测人类读者;ADR 保留正是为此。
- 评测总开销:worker ~$17.6(27 run + 2 pilot)+ judge 27 次 opus 短调用。

## 7. 结论

在本仓库、这类任务上,**除最小根指令外,没有任何 agent-facing prose 达到预注册
的保留举证标准**(27/27 replicate 全部顶到计分上限,B−C=0、A−B=0)。这是"未证明
有收益",不是"证明了有害":agent 会出于惯例去读文档(A/B 组每个 T1 run 都读了),
读了之后探针、回归、judge 三个维度都测不出任何改善;成本区间在条件间重叠
(t1s:A $0.72–1.00,C $0.63–0.99),同样无可检测差异。按用户规则,null 即删。
可机器化的约定放进 lint 后,违规在测试里直接失败,不需要 prose 重申。
全部删除文件可从 git 恢复:`git show 20e79e7^:CONTEXT.md` 等。

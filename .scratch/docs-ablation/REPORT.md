# Agent-facing 文本审计与消融评测报告

Status: in-progress

预注册:`.scratch/docs-ablation/PREREGISTRATION.md`,提交 `9b72bc1`(先于任何评测 run)。

## 1. 盘点与分类

范围:第一方 agent-facing 文本。排除:`apps/knuth-im-web/sidecar/**/_internal/`
(vendored litellm)、`.scratch/`(issue 数据,非指令)、
`builtin_skills/rlm/SKILL.md`(产品运行时内容)、README 系列(以人类读者为主,
本轮保持恒定)。仓库没有 cursor rules、没有 `.knuth/skills`、没有 CI workflow。

| 文件 | 字节 | 分类(逐条归并后主判) | 处置 |
|---|---|---|---|
| AGENTS.md | 1276 | 构建块复述 package.json 脚本(可机器化);测试命令缺失;其余为路由 | 机器化+收缩至 1033B(见 §2) |
| docs/agents/triage-labels.md | 429 | 标签词汇=可机器化;且与 `.scratch` 实际数据不符(15/16 个 issue 用表外值) | 转 lint 后删除 |
| docs/agents/issue-tracker.md | 619 | 布局约定=可机器化;指令性残余 2 行 | 转 lint,残余并入 AGENTS.md,删除 |
| docs/agents/domain.md | 808 | 读取顺序复述 AGENTS.md;冲突优先级=不可约判断 | 判断并入 AGENTS.md,删除 |
| docs/skills.md | 1615 | 目录优先级/hot reload/digest 复述 test_skills.py 覆盖的代码;2 条判断 | 压缩至 ~560B |
| CONTEXT.md | 7230 | 词汇表:44 词条中 28 个有同名代码符号(部分复述);16 个为纯概念词汇(不可约) | 交消融评测(domain 层) |
| docs/architecture.md | 14823 | 大半复述已有 449 测试覆盖的行为;事实优先级/明确未实现为判断 | 交消融评测(domain 层) |
| docs/decisions/*(21 ADR + 索引) | ~170K | 决策记录("为什么"),按需路由 | 交消融评测(meta 层);索引一致性已转 lint |
| docs/extensible-agent-runtime-design.md | 56331 | Draft,自称非现行规范 | 交消融评测;预注册特例:A 组从未打开即删 |

### 转换为可执行检查的规则(全部经变异验证)

| 原 prose | 新家 |
|---|---|
| 底层包不依赖 CLI/Web/Electron | `tests/test_docs_lint.py::test_lower_packages_do_not_import_hosts` |
| `.scratch` issue 布局 + Status 词汇 | `::test_scratch_issue_layout_and_status`(`ALLOWED_STATUS` 为权威) |
| 所有文档用中文 | `::test_docs_are_written_in_chinese` |
| ADR 索引与文件状态一致 | `::test_adr_index_matches_files` |
| 文档提到的 KNUTH_* env var 必须存在于代码 | `::test_documented_env_vars_exist_in_code` |
| `.next` 过期类型先删再重跑 typecheck | `package.json` `typecheck` 脚本自动恢复 |
| 五步构建流程 | `package.json` `verify:mac-dir` |

## 2. 收缩结果(评测前已落地,commit `8426797`)

- AGENTS.md:1276B → 1033B,只剩判断与路由(测试命令、中文约定指针、领域路由、
  issue tracker 指针、一行构建命令)。
- docs/agents/ 整目录删除(-1856B);docs/skills.md 1615B → ~560B。
- 新增 tests/test_docs_lint.py(5 个检查,全部变异验证:播种违规各自失败)。
- 全套 454 测试通过。

## 3. 消融评测

(待填:执行、泄漏审计、评分、裁决)

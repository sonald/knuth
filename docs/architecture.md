# Knuth 当前架构

本文只描述当前代码已经实现的架构。历史选择与替代方案见
[ADR 索引](decisions/README.md)；命令和配置见根目录 [README](../README.md)。

## 事实优先级

发生冲突时按以下顺序判断：

1. 当前代码与测试；
2. 状态为 Accepted 的 ADR；
3. 本文与 `CONTEXT.md`；
4. README 和包级说明。

非 ADR 的旧设计、实现计划和评审记录不作为现行规范。

## 包边界

| 包 | 职责 |
|---|---|
| `knuth-core` | 消息、事件、run、审批、工具调用、artifact、skill 等共享模型。 |
| `knuth-llmd` | 模型请求、provider 适配与 `InferenceEvent`。 |
| `knuth-toold` | 工具 provider、registry、broker、内置工具与 skill 加载。 |
| `knuth-runtime` | agent loop、ledger、投影、审批、恢复、middleware 与 runtime control。 |
| `knuth-cli` | CLI 配置、系统提示、交互命令、异步 workbench 和本地工具。 |
| `knuth-agui` | 把已有 `AgentRuntime` 适配成 HTTP/SSE/AG-UI；不构造 runtime。 |
| `knuth-im` | IM host，负责配置、工具、策略、ledger 与 runtime 装配。 |
| `apps/knuth-im-web` | Next.js/Electron UI 与本地 sidecar 生命周期。 |

依赖方向保持向内：host 组合 runtime，runtime 组合 llmd/toold/core；底层包不依赖
CLI、Web 或 Electron。

## 运行与控制

`AgentRuntime` 是控制门面：

- `start` 新建 run；
- `continue_run` 追加用户输入；
- `resume` 从已有等待点继续；
- `resolve_approval(approval_id, decision, actor)` 解决审批并记录首个决定主体；
- `approve` / `deny` 是兼容便捷入口；
- active invocation 由其所有者通过 `RunSession.interrupt` 停止；
- active invocation 通过 `RunSession.request_pause` 在下一安全点进入可恢复暂停；
- `cancel` 当前只终止 `WAITING_APPROVAL`，并原子关闭审批与工具批次。

`RunSession` 只代表一次进程内 invocation。持久 run、状态和历史属于 ledger，不属于
session。`RuntimeEventListener` 只观察，不返回控制决策。

## 事件、ledger 与投影

`InferenceEvent` 表达模型边界的流式事实；`RuntimeEvent` 表达运行时语义。durable
runtime events 通过 `RunLedger.apply` / `apply_many` 写入，状态和查询视图由事件同步
投影得到。

`run.created + user.message`、terminal continue 的 `user.message + run.resumed`，以及
`model.completed/failed/aborted` 与其唯一状态后继都使用一次 `apply_many`，恢复时不会看到
半套语义。工具返回 UNKNOWN 时，active invocation 的 UNKNOWN、剩余 invocation 的 abandon
observation 与 `run.paused` 也在同一事务；显式 crash recovery 同样把全部 settlement 与
`run.paused` 一次提交。

审批与 external client-tool result 使用 first-writer-wins：相同决定或相同 canonical payload
重试直接返回已有投影，不重复追加事件；不同决定或 payload 返回 conflict。
Web、CLI 与 runtime 取消分别写入 `web:user`、`cli:user`、`runtime:cancel`，同一决定的后续
重试不会覆盖首个 `resolved_by`。

`RunLedger` 是持久状态的唯一写入口。工具批次、中断收口等多事件语义必须使用单事务
写入，避免恢复时看到半套事实。

公共 durable feed 使用 `EventPage(events, last_seq, has_more, through_seq)`。第一次查询捕获
run 当前 `last_seq` 作为固定 watermark，后续分页只读取该 watermark 内的事件，因此活跃
run 持续 append 时历史读取仍有界结束。产品流与 debug 流都先 attach live subscriber，再按
该 cursor replay，最后去重并 tail；不承诺 transient token/reasoning delta replay。

模型消息由 durable events 重建为 `MessageTape`。`MessageProjectionCheckpoint` 是读取
缓存，不改变语义；损坏或缺失时回退到完整 fold。

## 模型上下文

`ContextBuilder` 只负责投影：

1. 从 ledger 加载当前 model-visible conversation；
2. 聚合 `SystemSectionProvider`，生成每轮重算的 system preamble；
3. 从 `ToolBroker` 取得本模型轮次不可变的 tool catalog snapshot；
4. 生成 `ContextSnapshot` 后冻结本次请求输入。

catalog snapshot 同时给出模型可见 spec 与每个工具的 binding digest。模型产生 tool call 后，
digest 随 `tool.batch_planned` 持久化并进入 invocation 投影；proposal、external-result routing
和本地执行都必须重新解析到同一 digest。binding 缺失或 revision/schema/provider identity
变化时，run 在产生外部效果前进入 `PAUSED`，不会按同名工具回退到新实现。

`MessageMiddleware` 不原地修改历史。它在明确 checkpoint 上生成 insert/replace patch，
由 runner 编译成 append-only projection events。稳定前缀走 `SystemSectionProvider`；
结构化消息变化走 middleware。

skill watcher 属于 host lifespan，不属于 `RunSession`。AG-UI 和 CLI 在各自进程生命周期内
只启动一个 watcher；watcher 只把 `SkillManager` 标记为 dirty，实际 catalog refresh 仍在
下一次模型请求的安全点完成。因此空闲期间也能发现 skill 变化，并发 run 不会重复扫描目录。

## 工具、审批与 artifact

`ToolProvider` 拥有工具集合，`ToolRegistry` 注册 provider 并构造内部
`ToolCatalogSnapshot/ToolBinding`，`ToolBroker` 负责 binding 校验、提案与执行。provider 可提供
稳定 `binding_revision`；未提供者使用进程内 volatile revision，因此进程内可以执行，跨进程
恢复会 fail closed。内置、CLI、skill 与 AG-UI provider 提供稳定 revision，其中 skill digest
包含实际正文。
manifest 可为确有需要的工具声明 `max_arguments_bytes`；broker 在 JSON Schema 前按冻结
manifest 检查 canonical args，超限产生 model-visible `payload_too_large`，不会进入 provider。
当前唯一消费者是 `present_ui` 的 64 KiB 总 payload 上限。

工具描述、执行 binding 与权限事实互相分离。provider manifest 的 `effect/risk` 不是默认授权
输入；宿主 `PolicyEngine` 以精确 `provider_identity + tool_name` 规则输出可信 decision、
`effect/risk`、reason 与 policy digest。unknown/untrusted binding 默认 ASK，并以
`DANGEROUS/HIGH` 保守冻结。`tool.proposed` 同时持久化 decision source、reason、policy digest
与 binding digest。执行前重查 binding 和 hard deny；新 hard deny 以
`tool.invocation_completed(outcome=denied, tool_status=policy_changed)` 收口，policy 不可读取则
暂停，不产生副作用。

Auto Mode 是构造 `PolicyEngine` 时由用户级或 managed host 配置开启的权限模式，只对明确
`auto_eligible` 的 trusted rule 调用 classifier；超时、异常和不确定均回退人工。hard deny、
explicit ask 与 unknown binding 不能被 Auto Mode 绕过。IM 的用户级设置或 CLI 显式
`--permission-mode auto` 可开启 Auto Mode；当前 classifier 只自动允许 workspace 内的
`write_file/edit_file`。IM 使用已配置 workspace，CLI 使用当前工作目录；workspace 外写入和
`shell/python/workflow` 仍进入人工审批。CLI 不提供 `always`。动态 hard-deny adapter 同时
返回当前规则 digest，classifier 接收组合后的 policy digest；proposal 与 execution-time
denial 因而都能审计实际策略版本。详见 ADR-015。

Electron 原生审批是同一 durable Approval 的 host adapter。主进程按 `thread_id` 查询 pending
approval，显示 ledger 已脱敏且有界的 preview，并通过同一 `/approve` 控制入口记录
`native:user`；该 actor 由不暴露给 renderer 的 host capability token 认证，不能由 request
body 自报。Web 默认记录 `web:user`。主进程不自动 resume，renderer 只有在当前会话仍 active
且全部 pending approval 已解决后才显式重开 run stream。Web/原生同时决定时仍由
first-writer-wins 处理，原生 adapter 对同一 approval 只展示一个系统对话框。

工具 observation 是必填的模型可见文本。大原始输出由工具写入独立
`FilesystemArtifactStore`，observation 只保留摘要和可查询路径；artifact 不从 ledger
复水回上下文。secret 在事件 append 和 artifact 写入前脱敏。

RLM 不增加新 runtime。内置 `rlm` skill 让 parent 用 `rlm_capture` 把当前 run 最近一条真实
`user.message` 保存为最多 4 MiB 的 run-scoped artifact，再用 `rlm_query` 做有界 byte slice
或 literal search；完整 query observation 不超过 12 KiB。query 只接受当前 run 内已提交、
kind 正确且 bytes/SHA-256 完整匹配的 RLM artifact。parent 只把聚焦问题和小片段交给前台
`delegate`，child 不直接读取 parent artifact；最终答案仍由 parent 汇总。详见 ADR-019。

工具缓存只对 host 冻结为 `PURE`、manifest 明确参与且 trusted provider 能生成完整依赖
fingerprint 的调用生效。第一版唯一消费者是 `rlm_query`；key 包含 binding digest、canonical
args、run scope、实际 artifact SHA-256 和 durable policy digest。memory runtime 使用有界
LRU，SQLite runtime 使用同库独立 cache table。命中仍写普通
`tool.invocation_completed(tool_status=cache_hit)`；cache 缺失、损坏或删除统一按 miss，不是
replay 输入，也不用于外部写幂等。详见 ADR-020。

前台 subagent 复用普通 child `Run` 与 external-result 工具协议。root 调用
`delegate(prompt)` 后进入 `WAITING_TOOL_RESULT`；Knuth IM 宿主按
`(parent_run_id, parent_tool_call_id)` 派生唯一 child id，通过既有 live manager 驱动 child，
再从 child terminal event 重建确定性 observation 并提交到原 parent tool call。child
`run.created` 持久化 parent provenance、实际 `max_turns`、agent definition digest 与 policy
cap digest，refold 后不丢失。宿主沿 durable parent 链重建深度和 root 配额：非叶子 child
catalog 只包含 `read_file/glob/grep/skill/delegate`，叶子移除 `delegate`，所有层都不包含
client tool 或写/执行工具。配置漂移时既有 child catalog 变为空集合，不会被热更新扩大权限。
宿主只递归驱动前台 child，不提供 background spawn/read/wait；最外层 parent 仍由 renderer
在 result 已落库后显式重开。`/threads` 返回嵌套 child tree，停止等待中的 parent 会路由到
当前最深 active child。无本地 live session 的 `RUNNING` child 不自动接管。详见 ADR-017、
ADR-018。

脚本 Workflow 是 Knuth IM 宿主拥有的独立执行模型，不进入 `run_agent_loop`。模型调用
`workflow(script,args)` 后必须显式审批；批准后的 durable tool invocation 就是本次 script
snapshot。宿主在独立 QuickJS-NG 子进程中执行 function body，脚本只得到
`agent(call_key,prompt,options)`、`pipeline(items,mapper)` 和纯 JSON 计算，没有 filesystem、
shell、network、environment、module loader 或 approval API。子进程使用 heap/stack/输入输出
上限和 wall-clock deadline，停止时可直接终止。

每个 `agent()` 都是普通 child `Run`。`Run` provenance 的可选 `child_key` 表示同一个 parent
tool call 下的多个 child；Workflow 使用稳定 `call_key` 派生确定性 id，delegate 继续使用
`child_key=None`，旧 id 不变。child 创建时冻结 prompt/input hash、实际 `max_turns`、agent
definition digest 和 policy cap digest；重放复用 terminal child，同 key 输入变化则 conflict。
Workflow Agent 看不到 `workflow` 自身，其他能力仍走正常 tool policy/approval。pause 只停止
新 child 调度并请求 active child 安全暂停；再次 resolve 恢复。当前没有 WorkflowRun/journal、
独立 workflow 查询或多进程接管。详见 ADR-021。

## CLI 与 IM

TTY CLI 默认使用 `AsyncCLIWorkbench`。active invocation 期间的普通输入保存在 host
侧 pending 队列；只读或控制命令可立即执行。pending 不是 runtime event，也不在真正
`continue_run` 前进入 durable history。

AG-UI 的 `threadId` 等于 `run_id`。`knuth-agui` 的 SSE 只是订阅；断开连接不会暂停或
中断 live invocation。live manager 由 host/transport 持有，UI `/stop` 显式中断 active
work，`/pause` 保留可恢复暂停语义。请求级 client tools 按 run 完整 replace；active attach
不修改 catalog，不同 run 互不共享。open batch 可继续解析模型轮次的 retained binding，run
terminal 后释放。详见 ADR-013。
AG-UI 的 invoke 与 attach 是显式不同意图。attach 只观察，不 resume、不替换 client tools；
`RUNNING` 但本进程无 live session 时返回冲突，不自动接管。每个 UI subscriber 使用 bounded
queue 和非阻塞投递；溢出只关闭该订阅，并携带最后 durable cursor 让前端重连。invocation
结束时只关闭 producer，让 SSE 排空已缓冲的 approval/control event，再由连接所有者关闭
receive 端。history 响应携带与消息快照一致的 `lastSeq`，IM 切回 RUNNING thread 后自动从该
cursor reattach。详见 ADR-016。
模型流中的 `model.tool_call.*` transient event 会被翻译为 AG-UI 的
`TOOL_CALL_START/ARGS/END`，IM 在 JSON 尚未闭合时直接显示原始参数片段；durable
`tool.batch_planned` 仍是丢失 transient delta 或历史 replay 时的 canonical fallback。工具
只有在完整 JSON 严格解析、schema/policy/approval 通过后才会执行。
AG-UI host 固定提供 `present_ui` client tool。v1 参数只接受有界的声明式组件列表，并要求
至少一个 form/action；它不会执行模型生成的 HTML/JavaScript，也不能直接声明
filesystem/network/shell 副作用。调用进入普通 `WAITING_TOOL_RESULT`，刷新或切回会话后从
open batch 恢复；用户 action/form submit 作为原 `tool_call_id` 的结构化 external result
提交，再显式 resume。
pending `delegate` 也从同一 `/tool-requests` 投影恢复，但 renderer 不执行 child、更不能提交
伪造结果；它只调用 `/delegate`，由宿主重新读取 durable parent invocation 并驱动 child。
pending `workflow` 同理只调用 `/workflow`；runner 由应用 lifespan task group 持有，HTTP
断开不停止脚本。完成结果由宿主落库后，renderer 再显式 resume parent。

## 明确未实现

- 通用 `BlockingHook` / `HookPoint` 执行框架；
- daemon/worker lease 与跨进程 live-session 接管；
- workflow IR、rollback/compensation；
- 多用户、多租户与远程 artifact backend。

这些内容不是当前公共契约；出现真实需求时再单独设计。

上述扩展能力的目标态讨论见
[可扩展 Agent Runtime 详细方案](extensible-agent-runtime-design.md)。该文档是 Draft，不是
当前实现说明或 Accepted ADR。

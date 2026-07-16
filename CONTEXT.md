# Knuth 领域词汇

Knuth 是本地优先的 agent runtime。当前架构见 [docs/architecture.md](docs/architecture.md)，
决策状态见 [ADR 索引](docs/decisions/README.md)。本文件只统一现行词汇，不重复规格。

## 模型与事件

**InferenceEvent**：模型边界的流式事实，如文本、reasoning、tool-call delta、完成、错误和
abort。它不是 durable runtime history。

**RuntimeEvent**：run 编排、恢复、审计和观察使用的强类型事件语言。durable event 进入
ledger；transient event 只用于 live observation。

**LiveRuntimeObservation**：把当前 invocation 的 `RuntimeEvent` 尽力投递给 UI、日志或
调试器。它不是消息队列，也不拥有工作生命周期。

**RuntimeEventListener**：只读观察者。它可以声明事件兴趣，但不能暂停、审批、终止或
修改 run。

## Run 与控制

**Run**：durable conversation history 与当前编排状态。`SUCCEEDED` 表示最近一次
invocation 成功，仍可通过 `continue_run` 继续。

**ChildRun**：由 parent tool invocation 启动的普通 Run。`parent_run_id` 与
`parent_tool_call_id` 表示 provenance；可选 `child_key` 让一个编排工具拥有多个稳定 child，
不引入 AgentGraph。

**RunInvocation**：推进一个 run 的单次 live 尝试，例如 start、continue 或 resume。

**RunSession**：一个 `RunInvocation` 的进程内 async handle，拥有 task、live observation、
interrupt 和 cooperative pause request。它不是 durable session。

**RuntimeControl**：显式状态操作边界。start、continue、resume、approve、deny、cancel 由
`AgentRuntime` 暴露；active invocation 的 pause/interrupt 由其 `RunSession` 接收。观察者
不能代替控制面。

**InteractiveReentry**：host 重新进入 run 时先恢复当前 actionable state，而不是默认创建
新 turn。approval、external tool wait、pause 与 live RUNNING 各走自己的恢复路径。

## 中断状态

**Interrupt**：停止当前 active work 并放弃本次尝试。它不是 pause。

**InterruptSignal**：把 interrupt 传过 runtime、model、tool 与 UI 的 live 协作信号；本身
不写入 durable history。

**InterruptSafePoint**：唯一允许把 live interrupt 收口为 durable run/tool facts 的边界。
多事件收口必须原子写入。

**RunInterrupted**：当前 invocation 被放弃，但 run 仍可由新的用户输入继续。

**RunPaused**：同一未完成工作可以恢复的状态。pause request 不取消正在运行的模型或工具，
只在下一安全点落账；用户 stop 不产生 pause。

**RunCancelled**：整个 run 被明确终止。当前 `AgentRuntime.cancel` 只处理
`WAITING_APPROVAL`；active work 由 session owner interrupt。

**ForceStop**：优雅 interrupt 无法及时完成时由 driver/supervisor 使用的逃生口。它不伪造
干净的 durable outcome。

## Ledger 与投影

**RunLedger**：durable run state 的唯一写入口。事件 append、校验和派生投影在同一事务
完成；多事件语义使用 `apply_many`。

**DecisionEvent**：为状态重建设计的 durable runtime fact，不是日志文本。

**Projection**：由事件 fold 得到、可删除重建的 read model，不是权威状态。

**MessageTape**：durable conversation 与 projection events 的中间表示，保存稳定 message
identity，并产出 model-visible messages。

**MessageProjectionCheckpoint**：某个 `through_seq` 之前的 message projection 读取缓存。
它不是 runtime snapshot，也不改变模型可见语义。

**ProjectionCheckpointWriter**：在安全 closed-turn boundary 写 projection checkpoint 的
runtime 维护组件，不是 middleware。

**ContextSnapshot**：一次模型请求所见 messages、tools、preamble 和 model config 的
hash/count 证明，不保存完整 prompt。

## Context

**SystemPreamble**：每次请求重新装配的 leading system message，不写入 ledger。

**SystemSectionProvider**：只贡献稳定 preamble fragment 的 additive seam，不能改写
conversation 或 tools。

**MessageMiddleware**：在生命周期 checkpoint 上生成结构化 insert/replace patch，由
runner 持久化为 append-only projection events。

**ContextBuilder**：只读取 projection、system sections 和 tools，生成 provider-valid 模型
输入；没有隐藏写路径。

**ModelVisibleNotice**：仅在下一次模型调用确实需要知道 runtime outcome 时写入的 synthetic
conversation fact。它不是用户消息或 system preamble。

## 工具与 artifact

**ToolProvider**：拥有一组工具，负责列出 manifest 和执行自己拥有的工具。

**ToolRegistry**：注册 provider 并按全局 tool name 建索引；同名冲突 fail fast。

**ToolBroker**：runtime 面向工具 workflow 的门面，封装 registry、policy、approval 与
execution。

**ToolInvocation**：按 `tool_call_id` 标识的工具调用状态投影，是审批、执行和恢复单位。

**ToolBatch**：一个 assistant turn 产生的工具调用集合。全部 invocation 有模型可见
observation 后才能关闭。

**WaitingApproval**：工具执行前等待人类决定；普通文本不能绕过该控制点。

**WaitingToolResult**：已批准的 external/client tool 正常等待进程外结果，不等于 crash 后
的 unknown outcome。

**UnknownOutcome**：外部写工具在 crash 后结果不确定，必须人工裁决，不能自动重试。

**Observation**：完成工具调用后必填、可直接发送给模型的文本。它不是原始输出预览。

**ObservationCondensation**：为节省上下文缩短 observation，不承担 secret 清理。

**Redaction**：在事件 append 或 artifact 写入前不可逆地遮蔽 secret。

**Artifact**：工具完整输出的不可变存档，可物化为本地路径供 shell 查询，不复水进模型
上下文。

**ArtifactStore**：独立于 ledger 的 artifact bytes 存储；当前实现是文件系统后端，并以
`(run_id, artifact_id)` 解析本地路径。

## Host 与交互

**InteractiveCommand**：host 在用户文本进入模型前处理的命令语义。当前公共实现保持为
`CommandSpec`、`CommandCatalog` 与 `CommandInvocation`，不承诺通用 capability framework。

**QueuedFollowUp**：active invocation 期间积累的 host-side 用户输入；真正发送前不进入
durable history。

**ImmediateCommand**：active invocation 期间可以立即执行、且不增加模型输入的命令。

**AsyncCLIWorkbench**：TTY 下同时保持输出渲染和可编辑输入的 Textual UI。

**AGUITransport**：把已构造的 runtime 适配成 AG-UI/HTTP/SSE。SSE 只是订阅，live
invocation 由 host/transport manager 持有。

**ScriptWorkflow**：宿主在能力受限 JavaScript 子进程中执行的上层编排。脚本只持有
`agent/pipeline` 与纯数据控制流；真实能力仍由 child Run 的普通 tools、policy 和 approval
获得。它不是 Agent loop、skill 或 Workflow DAG。

## 保留但未实现

**BlockingHook / HookPoint**：未来可能的 awaited control seam。当前代码没有通用 hook
执行框架，不应把它当成可用 API 或扩展点。

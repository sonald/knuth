# 可扩展 Agent Runtime 详细方案

## 文档状态

- 状态：Draft / 目标态提案
- 日期：2026-07-16
- 范围：Knuth runtime、tool、skills、AG-UI/IM host，以及未来 workflow、subagent、
  RLM、tool cache 和原生审批能力
- 事实优先级：当前代码与测试 > Accepted ADR >
  [当前架构](architecture.md) > 本文

本文不是当前实现说明，也不是 Accepted ADR。它回答的是：在不推倒现有内核、不过早引入
通用框架的前提下，Knuth 应如何演进，才能支持以下能力：

- Claude Code 风格的 Dynamic Workflows；
- 流式工具输入；
- 动态 skills；
- subagents 与 RLM；
- 可缓存工具调用；
- 可持久化、可暂停恢复的 Agent 事件流；
- 生成式 UI；
- 系统原生工具审批；
- 类似 Claude Code 的 Auto Mode。

实施过程中，只有已经确认、昂贵且难逆的决策才拆成 ADR。尚未实现的内容不写入
`docs/architecture.md` 或 `CONTEXT.md`，避免把路线图误写成现行契约。

## 1. 设计结论

现有 `AgentRuntime + RunSession + RunLedger + ToolBroker` 主干继续保留。目标不是建立一个
统一的 Plugin/Effect/CommandBus，而是把现有 seam 做深，并为真正不同的执行模型建立独立
边界。

推荐架构由三部分组成：

1. **深化 Agent 执行内核**：集中 start/continue/resume、模型轮次、工具批次和原子提交
   语义，但不扩大公共 API。
2. **Host 拥有动态环境**：live session 路由、permission mode、policy 配置、原生审批和
   UI renderer 都属于 host。
3. **Workflow 是上层执行模型**：脚本 workflow 通过 child `Run` 复用 Agent runtime，
   不把 WorkflowNode、DAG 或脚本状态塞进 `run_agent_loop`。

当前不新增以下核心实体：

- `SubagentSession`；
- `RLMRun`；
- `UIComponent`；
- `PluginManager`；
- `CommandBus`；
- `WorkflowNode` / 通用 DAG；
- durable `RunSession`。

只有两个概念在对应阶段可能具有独立职责：

- **Tool catalog snapshot**：内部不可变值，用来绑定模型所见工具与实际执行工具；第一阶段
  不需要成为公开领域类型。
- **Workflow run**：只有 workflow 自身需要独立查询、后台运行、暂停和跨进程恢复时，才
  形成独立 durable aggregate；在此之前只是 host-side runner。

## 2. 当前基础与缺口

### 2.1 应继续保留的基础

| 现有能力 | 判断 |
|---|---|
| 强类型 `InferenceEvent` 与 `RuntimeEvent` | 保留模型流与 runtime 语义的分层 |
| `RunLedger.apply/apply_many` | 保留为 durable state 唯一写入口 |
| `AgentRuntime` 显式控制方法 | 保留 start、continue、resume 等意图明确的入口 |
| `RunSession` | 保留为单次进程内 invocation handle，不持久化 |
| `RuntimeEventListener` | 保留为只读 observation seam |
| `ToolBroker` | 保留为 binding/schema/policy/cache/execute 的深模块；不拥有 durable approval state |
| `WAITING_APPROVAL` / `WAITING_TOOL_RESULT` | 保留为明确的 durable 控制点 |
| `MessageMiddleware` | 保留模型可见 synthetic context 的 durable 写入口 |
| `SystemSectionProvider` | 保留每轮重算的 system preamble seam |
| `ArtifactStore` | 保留为独立于 ledger 的大对象存储 |
| `SkillManager` / skill tool | 动态 skills 主体已经存在，不重建插件系统 |

### 2.2 设计启动时的主要问题

下表是方案立项时的基线；Phase 1～5 已解决的条目以对应 Accepted ADR 和当前实现为准，
不是仍然存在的缺陷清单。

| 优先级 | 问题 | 当前位置 | 后果 |
|---|---|---|---|
| P0 | start、continue、model outcome 分多次提交 | `session.py`、`loop.py` | crash 后可能留下半套事实 |
| P0 | `AgentRuntime.pause()` 直接写 `PAUSED` | `agent.py` | live model/tool 仍继续，后续 append 违反 reducer invariant |
| P0 | tool registry 全局可变，`run_id` 未形成作用域 | `broker.py`、`registry.py` | 模型所见 schema 与执行 binding 可能漂移 |
| P0 | AG-UI client tools 进程级累积 | `client_tools.py` | 一个 thread 扩大其他 run 的工具集合 |
| P0 | policy 信任 provider 自报 `effect/risk` | `policy.py` | 动态/外部 provider 可以低报风险 |
| P0 | IM 的 auto approve 在 UI 端逐个批准 | `KnuthIMApp.tsx` | 不是 policy，无法审计，也不能执行 hard deny |
| P0 | 普通 live subscriber 可以阻塞发布 | `observation.py`、`live.py` | 慢浏览器能够反压 agent loop |
| P0 | 产品流缺少 race-free history + live tail | `knuth-agui`、IM | thread 切换或重连可能漏 durable event |
| P1 | skill watcher 每个 `RunSession` 启动 | `session.py` | 并发 session 重复扫描，无 session 时不工作 |
| P1 | 非法 tool JSON 静默退化成 `{}` | `knuth-llmd/client.py` | 可能执行错误工具参数 |
| P1 | `cacheable`、`parallelable` 等字段没有消费者 | `knuth-toold/base.py` | 形成虚假契约 |
| P1 | 执行语义散落在 session、agent、loop、middleware | 多个 runtime 模块 | 新能力需要跨文件重复维护不变量 |
| P2 | append validation 部分路径随历史长度增长 | `ledger.py` | workflow/subagent 长历史会放大成本 |

## 3. 设计原则与不变量

### 3.1 最小领域模型

只有出现新的身份、生命周期、恢复点或一致性约束时，才新增实体。未来能力优先按以下顺序
复用：

1. 现有 `Run`；
2. 现有 tool invocation；
3. 现有 approval / external tool result；
4. 现有 ArtifactStore；
5. 现有 durable event 与 projection；
6. 确实无法表达时才增加新 aggregate。

### 3.2 控制、持久事实和观察分离

- **控制**：由 `AgentRuntime`、live `RunSession` 或未来 supervisor 显式执行。
- **durable fact**：只有恢复、审计和下一轮模型输入需要的 canonical 事实进入 ledger。
- **live observation**：token、reasoning、tool argument delta 等尽力投递，不参与控制。
- **projection**：可以删除重建，不是权威状态。

`RuntimeEventListener` 永远不能通过返回值审批、暂停、终止或修改 run。

### 3.3 关键执行不变量

1. durable append 成功后才能发布对应 live event。
2. 一个语义转换包含多个事实时，必须一次事务提交。
3. partial tool JSON 只可观察，不可 propose 或执行。
4. 工具执行顺序固定为：catalog binding → parse/schema → policy → approval → cache →
   execute。
5. 同一个 tool batch 必须执行模型请求时冻结的 tool binding。
6. pause 只在安全点落账；interrupt 不伪装成 pause。
7. 外部写入结果不确定时进入 UNKNOWN，不能自动重试。
8. cache 是可删除优化，不是 durable replay 的依赖。
9. child run 的权限不能宽于 parent/root policy。
10. transient event 丢失只影响动画，不能破坏 canonical UI state。

## 4. 目标架构

```text
CLI / AG-UI / Electron / Native Approval
                    │
        Host configuration and policy
                    │
        ┌───────────┴───────────┐
        │                       │
 LiveRunSupervisor       WorkflowSupervisor
        │                 QuickJS sandbox + keyed child replay
        │                       │ agent()/pipeline()
        │                       ▼
        └──────────────> AgentRuntime
                    explicit control
                           │
                       RunSession
               live observation / interrupt /
                     cooperative pause
                           │
               Agent execution kernel（内部）
                 ┌─────────┴─────────┐
          Model turn driver     Tool batch driver
                 │                   │
          InferenceClient      ToolBroker
                              catalog / schema /
                              policy / cache / execute
                 └─────────┬─────────┘
                      RunLedger
                    ArtifactStore
```

逻辑边界不等于立即新建 package。第一阶段可以在 `knuth-runtime` 内收拢执行语义；只有
workflow 引入独立脚本依赖、独立 host 或独立发布需求时，才考虑拆出 package。

## 5. Agent 执行内核

### 5.1 公共控制面保持显式

继续保留：

- `start(prompt, ...) -> RunSession`；
- `continue_run(run_id, prompt, ...) -> RunSession`；
- `resume(run_id, ...) -> RunSession`；
- `resolve_approval(approval_id, decision, actor)`，以及要求 actor 的 `approve/deny` 便捷入口；
- `submit_tool_result`；
- 显式 crash recovery。

不引入 `execute(RunCommand)`，也不把三种入口压成参数重载的统一 `run()`。

### 5.2 内部责任收拢

实现上增加一个内部深模块即可，名称可以是 `ExecutionKernel`，但不作为公共协议。它集中
以下行为：

- 原子准备 start/continue/resume；
- 模型请求前 middleware、context 与 tool snapshot；
- 模型流转 canonical completion；
- tool batch proposal、approval、cache 与执行；
- tool observation、artifact 与 turn-close 后置动作；
- open batch crash recovery；
- durable commit 后的 live publish。

`RunSession` 只负责：

- listener/task group 生命周期；
- invocation-scoped interrupt 和 pause request；
- 启动执行内核；
- 缓存本次 invocation 结果。

`RuntimeInvocation` 只携带 live invocation 状态，不继续携带一整袋可任意访问的
`RuntimeServices`。

其中 `ToolBatchDriver` 编排 durable proposal、approval、external wait、batch close；
`ToolBroker` 只解析冻结 binding、校验 schema、调用 policy/cache/provider，并返回窄结果。
Approval 的创建、状态和 resolution 始终由 runtime + ledger 所有，不能下沉到 Broker 的
provider registry。

### 5.3 原子提交组

以下语义必须使用一次 ledger 事务：

| 场景 | 原子事实 |
|---|---|
| 新 run | `run.created + user.message` |
| terminal/interrupted run 的新用户输入 | `user.message + run.resumed` |
| 模型生成工具调用 | `model.completed + tool.batch_planned` |
| 模型生成最终答案 | `model.completed + run.succeeded` |
| 模型生成空答案 | `model.completed + verification.failed` |
| 不可恢复模型失败 | `model.failed + run.failed` |
| 可恢复的非用户 model abort | `model.aborted + run.paused` |
| 用户停止 active model | `model.aborted + 必要 notice + run.interrupted` |
| active tool outcome 不确定 | `tool.marked_unknown + remaining abandoned observations + run.paused` |
| interrupt 收口 | tool observations/batch close/notice/`run.interrupted` 的完整集合 |

UNKNOWN 调用没有 completion/observation，因此对应 batch 必须保持 open；人工 resolve UNKNOWN
并补齐 observation 后才能关闭 batch。上表的 interrupt 收口只适用于所有 invocation 都已有
确定 observation 的 clean interrupt，不能套用到 UNKNOWN 路径。

图片等 artifact 使用预分配 `run_id` 先写 ArtifactStore，再提交新 run 事务，优先保证不会
产生“durable event 已引用、artifact 却不存在”的反向悬挂。这里不能宣称两个存储原子：
当前 `put_bytes` 会直接写成 committed，进程若在 ledger 事务前崩溃，会留下未被 run 引用的
committed orphan；ADR-009 的自动 GC 只处理 pending，不会删除它。正常异常路径可以按预分配
`run_id` 显式 `reclaim_run`，但这只适用于尚未建立历史的新 run；continue 向已有 run 上传
图片时不能回收整个 run。continue 失败和真正的进程崩溃残留，只能等 run 归档，或由未来
显式 repair/ledger-aware orphan 扫描清理。若要自动收口，必须单独修订 ADR-009 的跨存储
提交与 GC 协议，不能在本阶段假装已经获得原子性。

### 5.4 控制操作幂等

网络控制面必须把“不确定响应”当成正常情况：

- 同一 approval、同一 resolution：返回已有结果；
- 同一 approval、冲突 resolution：返回 conflict；
- 同一 external result、相同 payload hash：返回已有结果；
- 同一 external result、不同 payload：返回 conflict；

第一阶段不对 start/continue 暴露一个只有名字的通用 idempotency key。未知响应后，host 先按
run history 查询再决定是否重发；自动重试不能默认安全。只有 ledger 能在同一事务中持久化
`scope + key + canonical payload_hash + run_id/event range`，并以唯一约束实现“同 hash 返回
原结果、异 hash conflict”后，才公开这一能力。该记录属于 control request dedup，不是新的
runtime event。

幂等不等于 tool cache。前者保证相同操作不重复产生副作用，后者只是性能优化。

## 6. Pause、interrupt、reconnect 与 crash recovery

### 6.1 四种不同语义

| 操作 | 语义 | durable 结果 |
|---|---|---|
| pause | 当前外部效果完成后，在下一效果前停止调度 | `run.paused` |
| interrupt | 放弃当前 live attempt | `run.interrupted` 或工具 UNKNOWN/abandoned 收口 |
| reconnect | UI 重新读取历史并订阅 live tail | 不改变 run |
| crash recovery | 在已确认 live owner 消失后，按最后一个 durable 阶段收口 | `run.paused`，必要时先写工具失败或 UNKNOWN；见 6.3 |

`INTERRUPTED` 不通过 `resume` 继续旧 attempt；用户追加新输入时走 `continue_run`。`PAUSED`
才表示未完成 durable work 可以从安全点继续。

### 6.2 第一阶段 pause 语义

删除“直接按 run_id 把 RUNNING 改为 PAUSED”的行为。新流程：

1. host 的 live manager 根据 `run_id` 找到当前 `RunSession`；
2. 调用 `request_pause()`；
3. session 记录 invocation-scoped pause request；
4. loop 在安全点原子写 `run.paused` 并结束 invocation；
5. 后续由显式 `resume` 建立新的 `RunSession`。

第一阶段安全点：

- 模型请求开始前；
- 模型完成且 canonical outcome 已原子提交后；
- 工具 proposal/approval 完成、执行尚未开始前；
- 一个工具结果已经 durable，下一工具尚未开始时；
- tool batch 已关闭后。

第一阶段 pause 不取消正在运行的模型或工具。需要立即停止使用 interrupt。这样会牺牲
“立即暂停”体验，但避免把 abort/retry 冒充同一工作流的精确恢复。

### 6.3 Crash recovery 按 durable 阶段分支

没有 lease 的第一阶段只允许 host 或操作者显式发起 recovery，并且调用方必须先确认没有
live owner。仅仅看到数据库中的 `RUNNING` 不足以证明进程已经死亡。

恢复不能统一成“把 active tool 结算后暂停”，而要从 ledger 的最后一个 canonical fact 分支：

| 最后 durable 阶段 | recovery 行为 | 禁止行为 |
|---|---|---|
| 模型请求中，尚无 canonical model outcome | 结束旧 live attempt，写 `run.paused`；resume 后从既有 durable context 发起新模型请求 | 把未落盘的 token/delta 当作可恢复结果 |
| tool 已计划，但尚未开始执行 | 保留未完成计划作为恢复点并写 `run.paused` | 把未开始的调用标成 UNKNOWN，或静默换新 binding |
| tool 已开始，且可确定没有外部副作用 | 写明确的 worker-lost/tool-failed observation，再写 `run.paused` | 假造成功结果 |
| tool 已开始，外部写入结果无法确定 | 写工具 UNKNOWN/人工处理事实，再写 `run.paused` | 自动重试或继续后续工具 |
| tool completion 已 durable、batch 尚未关闭 | 按已有结果完成 reducer/batch 收口，再写 `run.paused` | 重复执行已完成工具 |
| 正在等待 approval 或 external client result | 保持原等待事实；重建查询/提交入口，不把等待状态改成 crash | 因 server 重启自动批准、失败或重发副作用 |
| run 已 terminal | 幂等返回现状 | 追加新的 recovery 状态 |

“可确定没有外部副作用”必须来自受信 tool binding/policy，而不是 provider 自报。即使工具可重
试，第一阶段 recovery 也不自动重试；只有已有幂等键和明确 provider 合约时，后续才可增加
受控重试策略。

### 6.4 跨进程 owner

没有 lease 时，ledger 无法证明某个 RUNNING run 是否仍被另一个进程驱动，因此不能自动
接管。

只有出现 daemon、后台 subagent 或 workflow 跨进程执行的真实需求后，才增加 operational
lease：

- `owner_id`；
- 到期时间；
- 单调 fencing token；
- heartbeat；
- durable control inbox。

ledger commit 必须校验 fencing token，防止旧 worker 在 lease 转移后继续写。lease、
heartbeat 和 pause request 不属于 runtime decision history，不建成普通 `RuntimeEvent`。

## 7. Durable event feed 与 live observation

### 7.1 事件分类

以下内容 durable：

- run、step、model canonical completion；
- tool batch/invocation/approval；
- model-visible middleware patch；
- artifact reference；
- pause/interrupted/failed/succeeded 等恢复事实。

以下内容 transient：

- token delta；
- reasoning delta；
- tool name/arguments delta；
- invocation started/ended 等当前连接体验信息。

不承诺 token 级 replay，也不持久化 `RunSession` 或 SSE 连接。

### 7.2 Cursor API

公共查询补齐底层已有能力：

```text
events(
  run_id,
  after_seq = 0,
  through_seq = null,
  limit = 200
) -> EventPage(events, last_seq, has_more, through_seq)
```

`seq` 是 run 内 cursor。第一次请求未传 `through_seq` 时，ledger 捕获当时已经提交的最大
`seq` 作为固定 watermark，并随页面返回。后续分页必须回传同一个 `through_seq`，只读取
`after_seq < seq <= through_seq`，稳定按 `seq` 升序。`last_seq` 是本页最后事件的 seq（空页
则等于 `after_seq`）；`has_more` 只表示该 watermark 内仍有后续页。这样活跃 run 不会让
history replay 追逐不断增长的尾部。

### 7.3 Race-free replay + tail

产品流和 debug 流复用同一深模块，固定算法：

1. 先 attach live subscriber；
2. 第一次 `events(..., through_seq=null)` 捕获 watermark；
3. 固定该 `through_seq` 分页 replay `after_seq < seq <= watermark`，直到 `has_more=false`；
4. 丢弃 live queue 中 `seq <= watermark` 的重复 durable event；
5. 继续 tail；
6. transient event 没有 `seq`，只在当前连接尽力投递。

SSE 断开只移除订阅，不 pause、不 interrupt live run。

### 7.4 Backpressure

普通 UI subscriber 使用 bounded queue 和非阻塞发送：

- 队列满时关闭该 subscriber；
- durable event 由 cursor 重连恢复；
- transient delta 可以丢弃；
- 断开原因通过 transport control frame 或 HTTP 状态表达，不写 runtime event。

required audit sink 若确需阻塞，应使用独立的可靠写入路径；普通浏览器 listener 不属于
required sink。

这会修订 ADR-004 当前“listener 默认 BLOCK”的决策，实施前必须新增或修订 ADR，不能在
代码中静默改变语义。

### 7.5 Closed durable vocabulary

核心 durable event union 继续 closed：

- 未知状态/决策事件在恢复时 fail closed；
- 扩展不能直接 append 任意 event；
- 扩展输出必须先由 runtime 校验，再映射为已有 canonical fact；
- UI custom event 留在 AG-UI/transient 层。

只有出现真实第三方 durable observation 需求后，才考虑 reducer no-op 的受限 envelope；
它不能改变 run、context、tool 或 approval 状态。

## 8. 工具目录与 binding 一致性

### 8.1 当前问题

`ToolBroker.list_visible_tools(run_id)` 当前刷新全局 registry；proposal 和 execute 又会重新
解析 provider。动态工具、skills、client tools 或进程重启后，模型看到的工具与真正执行
的实现可能不同。

### 8.2 每模型轮次冻结 snapshot

每次 `BEFORE_MODEL_REQUEST` 解析一次内部不可变 snapshot。它至少包含：

| 数据 | 用途 |
|---|---|
| 模型可见 name/description/schema | 构造 inference request |
| provider identity | 精确路由执行实现 |
| provider/implementation revision | 检测重启或热更新漂移；动态 skill 必须包含正文 hash |
| trusted policy identity | 防止同名工具改变权限语义 |
| binding digest | durable 恢复校验 |

同一 snapshot 同时供模型请求、tool call 解析和当前 batch 使用。动态更新只影响下一次模型
请求。

第一阶段 snapshot 是 ToolBroker 内部不可变结构，不加入 `knuth-core`。只有
`PlannedToolCall` 持久化真正需要的 `binding_digest`。恢复时：

- digest 匹配：继续；
- binding 缺失或变化：产生明确失败/人工处理，不执行新实现；
- 不允许按同名工具静默回退。

### 8.3 Run-scoped client tools

固定 client capability 在 host 构造时注册一次。真正的请求级工具必须：

- catalog 和 binding 按 run 隔离，连接只承担投递，不作为能力所有者；
- 每次请求以完整集合 replace，而不是增量累积；
- 当前 model request、open tool batch 或等待 external result 仍引用的 binding 必须保留；
- transport 断开只移除 subscriber/delivery route，不删除上述 binding，也不改变 run；
- run terminal，或 binding 已被新完整集合替换且不再被任何 open batch 引用后，才允许释放；
- 不允许一个 run 修改其他 run 的 catalog；
- client tool 默认进入不可信 policy 路径。

已绑定的 client call 在断线后继续保持等待；同一授权主体重连后恢复投递或提交结果。下一次
模型请求若 client 未重新声明完整 capability 集合，则不得沿用已过期能力。这样既避免共享
provider 污染，也不把普通 SSE 断线误判成工具撤销。

这会修订 ADR-013 当前共享 `AGUIClientToolProvider` 的具体实现，需单独记录。

## 9. 流式工具输入

### 9.1 第一阶段目标

流式工具输入首先表示 UI 可以看到正在生成的参数，不表示工具可以提前产生副作用。

当前已有 `InferenceToolCallStarted/Delta/Completed` 和对应 transient runtime event。第一阶段
只需：

1. llmd provider 启用相应模型能力；
2. AG-UI translator 按 call index/id 转发 name/arguments delta；
3. frontend 增量显示；
4. block close 后严格解析完整 JSON；
5. parse/schema/policy/approval 完成后才执行。

这里需要区分两类失败：

- block close 后仍是截断或语法非法 JSON：不存在合法 `ToolCall`，llmd 产生明确的
  `InferenceFailed(code=invalid_tool_arguments_json)`（或等价的现有 provider protocol
  error），runtime 走既有 `model.failed + run.failed` 原子失败路径；不创建 ToolIntent、
  ToolInvocation 或工具 observation；
- JSON 是对象但不满足 tool schema：可以形成合法 call identity，但在 proposal/validation
  阶段生成 model-visible 的 invalid tool input，provider executor 不得收到该调用。

两者都不能退化为 `{}`。非法 JSON 的原文默认只进入受限、脱敏且有长度上限的诊断信息，
durable failure 至少记录 call id/name、错误码和输入摘要，避免把可能含敏感数据的半成品参数
直接持久化。只有出现模型自修复非法 JSON 的真实需求后，才增加显式 malformed-call 协议；
第一阶段不伪造一个不存在的工具调用。

### 9.2 暂不增加 StreamingToolProvider

只有出现第一个真正消费未完成输入的工具后，才设计 execution-side streaming。届时协议
至少需要：

- `open`：建立无副作用临时状态；
- `feed`：接收 chunk，仍不得产生外部副作用；
- `commit`：完整校验和 approval 后执行；
- `abort`：清理临时状态；
- 重放、取消和重复 chunk 语义。

没有真实工具前不增加这些类型。

## 10. Policy、Approval 与 Auto Mode

### 10.1 信任边界

provider 负责描述和执行工具，不负责给自己授予权限。目标上分离：

- **模型可见 spec**：name、description、parameters；
- **执行 binding**：provider identity、executor、revision；
- **trusted policy data**：由 host/受信配置提供，而不是 provider 自报。

第一阶段不必增加 `ToolClassification` 公共实体。可以在 host 注册精确 tool binding 时附带
policy rule，unknown/untrusted binding 默认 ASK。

`effect/risk` 若继续保留，应成为 policy 输出和 durable audit fact，不能继续作为 provider
自报的安全输入。这是对当前信任模型的安全升级，需要新 ADR 明确与 ADR-005 及现有实现的
关系。

### 10.2 Policy 决策顺序

```text
protected paths / hard deny
        ↓
explicit deny / explicit ask
        ↓
trusted deterministic allow
        ↓
optional auto classifier
        ↓
manual approval fallback
```

hard deny 和 explicit ask 不能被 hook、skill、workflow、subagent 或 classifier 绕过。

每次 durable proposal 至少记录：

- 最终 decision；
- decision source；
- reason；
- 来自 trusted binding/policy 的 frozen `effect/risk`（或等价副作用分类）；
- policy digest/version；
- tool binding digest。

该副作用分类供 interrupt/crash recovery 保守判断 UNKNOWN，恢复时不得再向 provider 查询或
按新 catalog 重算。已冻结的 proposal 用于 crash recovery；真正执行前仍需重查不可绕过的
hard deny 和 binding 一致性：

- 新 hard deny 命中：不执行，durable 写 `tool.completed(outcome=denied,
  reason=policy_changed)` 及 model-visible observation，再按正常 batch 规则收口；
- hard-rule 状态无法读取，或 binding digest 不一致：不执行，写明确控制/诊断事实并进入
  `PAUSED` 等待人工处理；
- 不允许把旧 ALLOW 静默换成新实现，也不允许因重算失败继续执行。

当前 reducer 若不能把已 ALLOW 的 proposal 转为 execution-time denied，Phase 2 必须补一个
窄的 canonical transition/event 并在同一事务中完成 denied observation；不能跳过状态机直接
伪造 completion，也不为此引入通用 policy-event envelope。

### 10.3 Auto Mode

Auto Mode 是 host-owned permission mode，不是新的 RunStatus，也不是 UI 自动点击批准。

要求：

- 只能由用户级或 managed 配置开启；项目内文件不能自行开启；
- classifier 输入包含用户目标、trusted environment、tool binding、args 和当前 hard rules；
- classifier 超时、失败或不确定时转为人工 approval；
- deny/ask rule 先于 classifier；
- decision source 与理由可审计；
- child run/workflow 只能继承或收窄权限，不能扩大。

### 10.4 系统原生审批

原生审批只是同一 durable Approval 的 host adapter：

1. 订阅 `approval.requested` 或查询 pending approvals；
2. 显示经过脱敏的 preview；
3. 用户决定后调用 `resolve_approval(approval_id, decision, actor)`；
4. approval resolution 与 run resume 保持两个显式操作。

Web、CLI 和原生 UI 可能同时提交决定，依靠幂等 resolution 解决竞态。`resolved_by` 记录
`web:user`、`cli:user`、`native:user` 等 actor；Auto Mode 若直接允许，不伪装成人类
approval。

## 11. 动态 Skills 与外部上下文

### 11.1 继续复用现有 skill 实现

现有 `SkillManager`、hot reload、skill tool、system section 和 durable reminder 已覆盖主要
能力。需要修复的是生命周期：

- watcher 移到 runtime/host lifespan；
- 一个进程只启动一个 watcher；
- watcher 只负责使 catalog dirty；
- 真正 refresh 在模型请求安全点发生；
- skill 修改只影响下一次 context build。

不新增 `ActiveSkill`、skill session 或 PluginManager。

“只影响下一次”必须同时适用于模型可见说明和真正执行的 skill 正文。当前执行路径中的
`get_skill()` 会再次刷新文件，而 catalog digest 又不包含正文，实施时必须收口：

- refresh 产出的 skill binding revision 包含 frontmatter、正文和实际执行语义的内容 hash；
- live 进程内的 tool snapshot 持有该轮冻结的已解析 skill，旧 batch 不再按路径重新读取；
- crash/resume 后若磁盘上的 skill hash 仍匹配，才允许恢复执行；
- 旧 bytes 已不可得或 hash 不匹配时 fail closed/暂停，不以同名新正文替换旧调用；
- 新正文只进入下一个 `BEFORE_MODEL_REQUEST` snapshot。

第一阶段不需要把 skill 全文持久化；`binding_digest` 足以检测恢复漂移。只有确实要求跨修改
继续执行旧 skill 时，才设计受信 snapshot store。

### 11.2 `allowed-tools`

当前只解析和展示，不形成权限边界。保持现状或删除字段都比“看起来已生效”更安全。

只有定义以下语义后才实现：

- 哪些 skill source 可信；
- workspace trust 如何确认；
- 权限生效和失效边界；
- 是否只放宽 ask rule，还是限制可见工具；
- 与 parent/subagent policy 如何取交集。

项目 skill 永远不能绕过 hard deny。

### 11.3 模型可见外部上下文

ADR-004 当前把 `BlockingHook` 限制为 control-only，禁止直接修改 context。第一阶段不新增
`run.before_turn` mutation hook，而是复用已有
`MessageMiddleware@BEFORE_MODEL_REQUEST`：

1. 具体 middleware 读取外部状态；
2. 生成结构化 patch；
3. runtime 在 `step.started` 前 durable 写入；
4. `ContextSnapshot.messages_hash` 基于写入后的消息计算。

工具执行前的额外 gate 可以作为 PolicyEngine 中的窄 adapter；只有出现第二种真实实现后，
再讨论独立 `tool.before_execute` protocol。不要先建设 HookManager。

skill 中类似 ``!`command` `` 的动态 shell context 不能在 parser 中直接执行；它必须走正常
tool/policy/approval 路径，或不支持该语法。

## 12. Subagents

### 12.1 领域建模

subagent 是 child `Run`，不是新 Agent runtime。第一阶段通过普通 `delegate` tool 启动：

1. parent 产生 delegate tool invocation；
2. invocation 进入 `WAITING_TOOL_RESULT`；
3. host/supervisor 以 `(parent_run_id, parent_tool_call_id)` 派生确定性 child run id，并创建或
   读取同一个 child run；
4. child 独立执行并写自己的 ledger history；
5. child terminal result 提交为 parent tool result；
6. parent 显式 resume。

child run 只增加真正需要的 provenance：

- `parent_run_id`；
- `parent_tool_call_id`；
- 可选 `child_key`：只有一个 parent tool call 需要拥有多个 child 时使用；delegate 保持
  `None`，script workflow 使用稳定 `call_key`。

这些字段服务于幂等创建、UI run tree、深度限制、stop 路由和恢复。不增加
`SubagentSession` 或 AgentGraph。

确定性 id 可以使用 UUIDv5/等价稳定散列；ledger 对 `run_id` 的既有唯一约束就是并发闸门。
重复 delegate 读取已有 child，并核对 parent provenance、冻结的 agent definition digest 和
policy cap digest；不一致则 conflict，不能再创建第二个 child。child 创建事实必须持久化实际
权限上限的 digest，恢复后仍取“冻结上限 ∩ 当前 hard deny”，不能因配置热更新扩大权限。

### 12.2 第一阶段限制

先做 foreground delegate，不做 background spawn/read/wait。第一阶段必须具备：

- parent tool call 对应唯一 child run；
- child tool catalog 是 parent catalog 的子集；
- child policy 是 parent/root policy 的收窄；
- 最大递归深度；
- 每个 root run 最大 child 数；
- child failed/cancelled/interrupted 到 parent observation 的明确映射；
- waiting parent 与 active child 的 stop 规则。

第一阶段 parent 已处于 `WAITING_TOOL_RESULT`，没有 active `RunSession`，因此不能声称把
`interrupt` 直接传播给 parent：

1. “停止 delegate”路由到 active child 的 `RunSession.interrupt()`；
2. child 到达 succeeded/failed/interrupted/cancelled 后，supervisor 用原
   `parent_tool_call_id` 提交普通 external result；
3. parent 保持可恢复等待，随后由 host 显式 resume，让模型看到 child outcome。

普通断线仍只退出订阅。第一阶段不提供“直接取消整棵树”；若真实需求要求 parent 在 child
未返回时放弃等待，必须新增显式 abandon-external-wait 控制，补齐 model-visible tool
observation 和 batch close，并修订 ADR-007，不能借用现有 active-work interrupt。

root 级 token/cost budget 也不在第一阶段承诺。当前先使用深度、child 数量和每个 child 的
`max_turns` 硬上限；只有 provider usage 已规范化为可去重的 durable fact 后，才定义跨 run
tree 的 accounting fold 和硬预算，否则 process-local 计数不能作为恢复后的安全边界。

background subagent 只有出现真实“parent 继续前进、稍后再 wait”需求后才增加。那时
`spawn_agent/read_agent/wait_agent` 是不同工具语义，不复用 foreground delegate 的隐式行为。

### 12.3 Agent definition

命名 agent definition 属于 host 配置，不进入 `knuth-core`。动态修改只影响新 child run。
为保证 resume 不漂移，创建 child 时绑定实际使用的 definition snapshot/digest；没有命名
profile 时，delegate args 本身已经 durable。

## 13. Dynamic Workflows

### 13.1 两类 workflow

需要区分：

1. **soft workflow**：skills 提供步骤和知识，LLM 每轮决定下一步；现有 Agent loop 已能
   表达。
2. **script workflow**：脚本持有循环、分支、中间结果和大量 child calls；这是独立执行
   模型。

本文所说 Claude Code 风格 Dynamic Workflows 指第二类。第一阶段宿主 runner、QuickJS
能力沙箱、keyed child Run、显式启动审批、pause/stop 和从头重放已经实现；独立
WorkflowRun/journal 仍未引入。

### 13.2 第一阶段：Host-side workflow runner

在 child run primitive 稳定后，增加一个独立于 `run_agent_loop` 的 host-side runner。它只
能调用：

- `agent(call_key, prompt, options)`；
- `pipeline(items, function)`；
- 有界、确定性的纯数据计算；
- `return` 最终结构化结果。

脚本不能直接访问：

- 文件系统；
- shell；
- 网络；
- environment secrets；
- ledger；
- approval API。

这些能力只能由 child run 的正常 tools/policy 获得。普通 Node subprocess 或 `vm` 不是充分
的安全边界。当前实现使用独立 QuickJS-NG 子进程：不安装 module loader 或 I/O capability，
只暴露内部 agent RPC，并设置 heap、stack、payload 和 wall-clock 上限；停止或超时时由
parent 终止进程。

### 13.3 Script snapshot

保存的 workflow 文件只是定义来源。每次启动时：

1. 读取脚本和输入 args；
2. 计算 script/args hash；
3. 在本次 runner 生命周期内冻结精确脚本 bytes；
4. 本次执行永远使用该 snapshot；
5. 文件热更新只影响新 workflow。

第一阶段不增加数据库 `WorkflowDefinition` 实体，也不复用当前 run-scoped ArtifactStore
伪造 workflow owner。只有进入 durable workflow 阶段后，才由 workflow store/journal 保存
精确脚本 bytes 或 workflow-owned 文件引用。若未来要让 ArtifactStore 支持非 Run owner，
必须单独修订其 `(run_id, artifact_id)` 契约，不能把 workflow id 冒充 run id。

### 13.4 Durable replay，而不是序列化脚本堆

当前 runner 不持久化 JavaScript heap。精确 script/args 已存在于 durable parent tool
invocation；`child_key=call_key`、input digest 与确定性 child id 让进程重启后的新 runner
可以从头重放，并复用已经落库的 child。只有需要独立查询、长时间 durable pause、严格跨
重启总配额或多个 owner 时，才引入 durable workflow run/journal。

恢复模型采用从头重放脚本：

1. 每个 `agent()` 调用必须有稳定 `call_key`；
2. 当前由 parent provenance、`child_key`、definition digest 和确定性 id 绑定
   `call_key + input_hash + child_run_id`；
3. 重放遇到已绑定 call 时读取 child run；
4. 已完成 child 直接返回 durable result；
5. waiting child 继续等待或显式 resume；
6. 未完成 active attempt 按 child crash recovery 语义处理；
7. 同一 `call_key` 的 input hash 变化时 fail closed；
8. 纯脚本变量通过重新执行恢复，不序列化 JavaScript heap/continuation。

只有进入独立 durable workflow 阶段，`WorkflowRun` 才成为必要 aggregate，最小状态包括：

- workflow run id；
- script snapshot reference/hash；
- args hash；
- status；
- call bindings；
- last sequence/cursor；
- resource usage。

workflow journal 与 Agent `RunLedger` 分开，避免把脚本状态混入 agent event union；两者可
共享 SQLite 连接、序列化和 projection 工具，但不提前抽象通用 EventStore。

### 13.5 Pause、resume 与资源限制

workflow pause 表示不再调度新的 child call。当前进程内 runner 保留 QuickJS heap，active
child 走普通 pause；再次 resolve 同一 pending tool call 即恢复。deadline 在 pause 期间继续
计算：

- 已完成 child 保留结果；
- waiting child 保持 durable waiting；
- active child 按普通 Agent pause/interrupt 规则处理；
- resume 重放脚本，仅重新执行未完成调用。

必须设置：

- 最大并发 child 数；
- 单次 workflow 最大 child 总数；
- 最大嵌套深度；
- wall-clock deadline；
- 异常增长告警；
- explicit launch approval。

token/cost 硬预算与 root subagent budget 共用同一个后续前提：provider usage 必须是可去重的
durable fact，journal 再按 `(child_run_id, model_step_id)` fold。usage 缺失时不能用进程内估算
冒充硬限制；第一阶段依靠 child 数、深度、per-child `max_turns`、单请求输出上限和 deadline。

### 13.6 暂不引入 Workflow IR

JavaScript 脚本本身已经持有动态控制流。只有出现以下需求后才增加 IR：

- UI 可视化并编辑执行图；
- 运行前静态验证完整计划；
- 多种脚本语言共享执行模型；
- join/retry/compensation 必须成为稳定可审计节点；
- 非脚本 host 也需要提交同一 workflow definition。

在此之前不增加 Node、Edge、DAG、表达式语言或 rollback DSL。

## 14. RLM

RLM 复用 ArtifactStore、sandbox 和 child runs，不增加第二套 runtime：

1. 超长输入作为 artifact/environment 保存；
2. RLM profile 获得受限的 search/read/slice 能力；
3. recursive model call 创建 child run；
4. 中间大结果写 artifact；
5. 最终结果作为普通 tool observation 返回 parent。

第一阶段可实现为一个 skill + 一个递归 delegate tool。若需要模型生成程序来探索长上下文，
该程序必须运行在与 workflow 同等级的真实 sandbox，不能直接调用普通 shell。

必须限制：

- recursion depth；
- subcall 数量；
- 每个 child 的 `max_turns` 与单请求输出上限；
- artifact 读取范围；
- 单次子结果大小。

总 token/cost 在 durable usage tree fold 落地后再成为硬限制；在此之前只作为 telemetry，不得
在重启后声称预算仍被精确执行。

不增加 `RLMRun`；RLM 的 durable 身份仍由 parent/child `Run` 表达。

## 15. Tool cache

### 15.1 删除虚假契约

基线中的 `cacheable: bool` 没有运行语义，且被标记的 `read_file`、glob、search 会随
workspace 变化。实现已删除这些 `cacheable=True`，不再承诺 args-only cache。

`parallelable` 也已删除；没有并发 scheduler 消费时不作为公共保证。

### 15.2 第一版 cache

只选择一个满足以下条件的工具：

- pure、deterministic；
- 所有输入可形成稳定 fingerprint；
- 无外部写入；
- 若输入是 run-scoped artifact，scope、实际内容 fingerprint 与完整性必须可验证；
- 成功结果较小。

trusted provider 提供可选 cache key；无法生成可靠 key 就返回 miss/disabled。key 至少包含：

- tool binding revision；
- canonical args；
- workspace/user/tenant scope；
- 真实依赖 fingerprint；
- 与结果可见性有关的 policy scope。

### 15.3 顺序与 durable 语义

```text
schema validation
    ↓
policy / access check
    ↓
approval（若需要）
    ↓
cache lookup
    ↓ miss
provider execute
```

cache hit 仍写普通 `tool.invocation_completed`，使用 `tool_status="cache_hit"`。不要增加
`CacheHit` runtime event。历史 replay 只依赖该 completion，不依赖 cache entry 仍存在。

cache 损坏、过期或删除统一视为 miss，不使 run failed。外部写工具不缓存；其重复执行风险
由 durable `tool_call_id`、binding 明确提供的幂等合约以及 UNKNOWN/人工恢复共同处理，不能
借 cache 假装获得 exactly-once。

第一版不缓存 artifact-heavy 结果。后续若需要，必须把 bytes 复制或内容寻址到当前 run，
不能跨 run 复用当前 `(run_id, artifact_id)` 引用。

只有存在 memory 测试实现和 persistent 生产实现时，才抽出 `ToolResultCache` protocol。

## 16. 生成式 UI

### 16.1 第一版使用声明式 client tool

增加一个 external/client tool `present_ui`，版本放在参数中的 `schema_version: 1`，避免
`@` 等字符违反不同 provider 的 tool-name 约束。payload 只允许 host 支持的安全组件：

- markdown/text；
- card；
- table；
- form；
- action/button；
- artifact reference。

第一版对整份 args、树深、组件数和单字段长度设置硬上限，并把通过校验的 payload 原样内联
到 canonical tool args；不在 `model.completed` 前后自动改写为新 ArtifactStore 引用。这样
tool args 的 durable 提交仍只有一个来源，不需要跨存储 commit 协议。`artifact reference` 只
能引用当前 run 中已经存在且授权 renderer 读取的 artifact，不能借 UI 调用创建新的大对象。
若真实 payload 超过上限，model-visible 返回 `payload_too_large`，由模型改用普通
message/已有 artifact 或拆分 UI。

### 16.2 交互闭环

1. model 调用 `present_ui`；
2. run 进入 `WAITING_TOOL_RESULT`；
3. Web/Electron renderer 根据 schema 渲染；
4. 用户提交 form/action；
5. client 以原 tool_call_id 提交 external result；
6. runtime durable 写入结果；
7. host 显式 resume。

refresh 或 thread switch 后，前端从 open batch 恢复待交互 UI，不依赖 transient custom event。

### 16.3 安全边界

- 不接受模型生成的 HTML、JavaScript、React 代码或任意组件 import；
- 不允许 payload 直接声明 shell/network side effect；
- action 只能产生结构化 external result 或普通用户输入；
- renderer 做 schema validation、长度限制、URL allowlist 和安全 markdown 渲染；
- preview 与日志继续经过 redaction。

非交互展示优先使用普通 assistant message/artifact。只有 UI surface 需要脱离 tool 生命周期
独立更新时，才考虑独立 UI aggregate。

## 17. 模块与公共 API

### 17.1 内部代码 locality

按行为收拢，而不是按每个 phase 创建 interface：

- Agent entry/drive 语义由一个内部 kernel 负责；
- model turn 与 tool batch 可以分成两个局部模块；
- crash recovery 复用同一 tool batch driver；
- ledger reducer、memory adapter、SQLite adapter 可以分文件，但继续共享一个 `RunLedger`
  public seam；
- message projection 优化留在 ledger/projection 内部。

### 17.2 公共导出

`knuth_runtime` 根包最终只承诺：

- `AgentRuntime`；
- `RunSession` / `RunResult`；
- listener/event observation 协议；
- 必要 builder；
- 明确的外部 control DTO。

ledger 实现、middleware patch、projection writer、interrupt controller 等通过专用模块导入，
不全部从根包重导出。

### 17.3 合法 adapter seam

继续保留已有多实现/外部边界：

- `RunLedger`；
- `InferenceClient`；
- `ToolProvider`；
- ArtifactStore；
- PolicyEngine；
- RuntimeEventListener。

已经有两个真实实现，因此当前存在最小 `ToolResultCache` adapter seam。未来仍只在真实实现
阶段增加：

- workflow sandbox runner；
- workflow journal/store；
- run lease store。

不为单一内部算法创建 factory 或 protocol。

## 18. 与现有 ADR 的关系

| ADR | 关系 | 说明 |
|---|---|---|
| ADR-002 强类型事件 | 保持 | core durable vocabulary 继续 closed，transient/durable 分离 |
| ADR-003 SystemPreamble | 保持 | preamble 每轮重算，只承诺 semantic resume |
| ADR-004 RuntimeControl | 已由 ADR-016 细化 | 保持显式 control 和 observation-only；普通 UI delivery 使用非阻塞 fan-out |
| ADR-005 工具路径策略 | 安全边界拟升级 | host/trusted policy 不再信任 provider 自报风险 |
| ADR-007 interrupt/reentry | 保持并细化 | pause safe point、crash recovery 与未来 lease 明确分开 |
| ADR-008 observation condensation | 保持 | cache/workflow 不改变 tool-owned observation 责任 |
| ADR-009 ArtifactStore | 保持 | RLM 复用 run-scoped artifact；UI v1 只引用既有 artifact；workflow 暂不伪造 run owner |
| ADR-010 Middleware | 保持 | 外部模型可见上下文继续通过 durable patch 写入 |
| ADR-011 Projection checkpoint | 保持 | checkpoint 仍只是读取缓存，不是 run snapshot |
| ADR-012 Async CLI | 基本无关 | CLI 作为 host 使用新的 control/feed API |
| ADR-013 AG-UI lifecycle | 已由 ADR-014、ADR-016 细化 | 保持 SSE 只订阅；client tools run-scoped；产品流已有 replay+tail |
| ADR-014 工具 binding 冻结 | 保持 | model request、planned call、proposal 与执行使用同一 binding digest |
| ADR-015 宿主工具策略 | 保持 | trusted policy、Auto Mode、hard-deny recheck 与 approval actor 已落地 |
| ADR-016 Durable event feed | 保持 | 固定 watermark、非阻塞 subscriber、显式 attach 与 cursor reconnect 已落地 |
| ADR-017 前台 delegate | 保持 | child Run provenance、确定性 id、只读 catalog cap 与 host supervisor 已落地 |
| ADR-018 有界递归 delegate | 保持 | 深度、数量、cap digest、child tree 与 stop 路由已落地 |
| ADR-019 RLM artifact query | 保持 | built-in skill、capture/query 与 bounded child excerpt 已落地 |
| ADR-020 Pure tool cache | 保持 | provider fingerprint、memory/SQLite adapter 与 durable cache_hit 已落地 |

实施以下变化前应分别新增或修订 ADR：

1. background supervisor；
2. durable script workflow/journal；
3. lease/fencing。

## 19. 分阶段实施

### Phase 1：运行正确性

当前状态：已实现。

范围：

- 原子化 start/continue/model outcome；
- cooperative pause safe point；
- strict tool JSON；
- approval/external result 幂等；
- 集中 durable commit + live publish。

不做：tool cache、subagent、workflow、lease。

完成条件：任意 fault injection 点都不能留下 reducer 无法恢复的半套状态。

### Phase 2：工具与权限边界

当前状态：已实现（ADR-014、ADR-015）。

范围：

- per-model-turn tool snapshot；
- planned call binding digest；
- run-scoped client tools；
- builder 注入 host policy；
- unknown/untrusted tool 默认 ASK；
- 真正 Auto Mode policy；
- `resolved_by` 与 decision audit。

不做：通用 plugin ABI、CapabilityProfile、第三方 event。

完成条件：动态更新或同名 provider 不能改变已计划 batch 的执行实现或权限。

### Phase 3：观察与重连

当前状态：已实现（ADR-016）。

范围：

- `events(after_seq, limit)`；
- attach-first replay+tail；
- 产品流与 debug 流复用；
- UI subscriber 非阻塞；
- RUNNING thread 重新 attach；
- IM thread-switch/reconnect 验证。

不做：transient replay、跨进程 message bus。

完成条件：慢 UI 不反压 agent，任意 cursor 重连不漏 durable event。

### Phase 4：复用现有机制的功能扩展

范围：

- skill watcher host 化（已实现）；
- AG-UI tool argument delta（已实现）；
- `present_ui`（args 内 `schema_version: 1`，已实现）；
- native approval adapter（已实现）；
- foreground delegate child run（初始一层只读版本，已实现）。

不做：background subagent、WorkflowRun、StreamingToolProvider。

### Phase 5：组合能力

范围：

- subagent 深度/数量、per-child `max_turns`、definition/policy cap digest 与 child tree
  （已实现）；
- RLM built-in skill、run-scoped capture/query 与 bounded delegate（已实现）；
- `rlm_query` pure tool cache（memory + SQLite，已实现）；

只有真实需求出现后，再增加 background spawn/read/wait。

### Phase 6：后台与脚本工作流（已实现第一阶段）

前置条件：child run、幂等、cursor feed、policy 和 crash recovery 已稳定。

范围：

- host-side script workflow runner（已实现）；
- QuickJS capability sandbox（已实现）；
- keyed child Run、call key 与 input binding（已实现）；
- 资源限制、pause/stop 与 launch approval（已实现）；
- 需要跨进程恢复时才增加 WorkflowRun/journal 和 lease/fencing。

不做：Workflow IR、图编辑器、补偿事务。

### Phase 7：按测量优化

只有指标证明需要时再做：

- cursor/event query index；
- cache 容量与 eviction；
- workflow/subagent 调度吞吐；
- remote ArtifactStore；
- 多租户隔离。

本阶段不删除 canonical ledger events，也不引入独立 message projection 物化表。若测量结果
要求 checkpoint lookup 索引、projection 物化或任何 retention，必须先修订 ADR-011，并分别
解决 append/upsert 一致性、raw-fold 校验和历史可审计性；不能把 feed 优化等同于删历史。

### 每阶段统一交付约束

每个 phase 开始前必须在对应 issue/ADR 中补齐：

| 项目 | 要求 |
|---|---|
| 数据变化 | 列出新增 event 字段、projection/table、唯一约束和 refold 影响 |
| 兼容性 | 当前未发布阶段默认允许 breaking schema；若发布状态改变，先设计 migration/upcast |
| 回滚 | 说明回滚代码后旧 ledger 是否仍可读；不能读时明确开发数据重建步骤 |
| 安全 | 标出新的 trust boundary、默认 deny/ask 行为和 secret/redaction 路径 |
| 故障语义 | 列出每个外部 await 前后 crash、timeout、duplicate request 的结果 |
| 验收 | 至少留下一个能在回归时失败的 runnable check |
| 文档 | 实现完成后更新 `docs/architecture.md`，昂贵决策写 Accepted ADR |

当前阶段不为未来兼容性提前加入 event version、upcaster、双写或通用 migration framework；
只有发布后确实需要读取旧 ledger 时再增加。

## 20. 验收与故障注入

### 20.1 Runtime/ledger

- 在每个原子事件组中间注入 crash，refold 后 invariant 成立；
- start 失败不留下无 user message 的活跃 run；
- terminal continue 的 `user.message + run.resumed` 要么同时存在，要么都不存在；
- model completion 后必有且只有一个合法后继；
- 在 `model.aborted/run.paused` 与 UNKNOWN collapse 的每个写入点注入 crash，均不暴露半套状态；
- active model/tool 期间请求 pause，不出现 `PAUSED` 后继续 append 的错误；
- force-stop 外部写工具后进入 UNKNOWN，不自动重试。

### 20.2 Tool/policy

- 两个并发 run 的 client tools 不串线；
- 模型计划后更换 provider/schema，旧 batch fail closed；
- 模型计划后修改 skill 正文，旧 batch 使用冻结正文或因 hash 不匹配 fail closed；
- 非法/截断 tool JSON 永不调用 provider；
- unknown dynamic tool 默认请求 approval；
- Auto Mode 不能越过 hard deny/explicit ask；
- cache 删除或损坏只产生 miss；
- 相同 approval/result 重试幂等，冲突 payload 返回 conflict。

### 20.3 Event feed/UI

- 慢 SSE consumer 不降低 agent loop 吞吐；
- 任意 `after_seq` 重连无 durable event 丢失或重复投影；
- 活跃 run 持续 append 时，history pagination 仍在初始 `through_seq` 有界结束；
- transient delta 丢失后，canonical completion 能收敛 UI；
- `waiting approval → 切换会话 → 切回` 仍能恢复 approval；
- RUNNING thread 切回后自动 attach；
- native 与 Web 同时 resolve approval，只有一个最终结果；
- `present_ui` refresh 后从 open batch 恢复。

### 20.4 Subagent/workflow

- parent tool call 重试不会创建第二个 child run；
- child 权限不能宽于 parent；
- depth/child count/per-child `max_turns` 无法绕过；
- child failed/cancelled/interrupted 均有模型可见 parent observation；
- workflow 重放复用已完成 child，只处理未完成 call；
- 相同 call key、不同 input hash 时 workflow fail closed；
- workflow pause 后不再调度新 child；
- sandbox 脚本无法直接访问 filesystem/network/secrets。

所有仓库命令继续通过 `uv` 运行。涉及浏览器或 Electron 的能力必须做真实 IM 工作流验证，
不能只依赖 mocked transport 测试。

## 21. 明确拒绝或延后的方案

### 通用 RuntimeExtension / PluginManager

拒绝。它会把 context mutation、tool execution、policy、observation 和 durable event 混成一个
巨大浅接口。外部能力应分别适配到 ToolProvider、middleware、policy 或 listener。

### 统一 Command Bus

拒绝。`start/continue/resume/approve/result` 是不同领域意图；统一命令只会把复杂度移到
command payload 和 dispatcher。

### Workflow IR/DAG 先行

延后。动态脚本已经表达循环和分支；没有图编辑、静态验证、跨语言或补偿需求时，IR 是
重复模型。

### Subagent/RLM 独立 runtime

拒绝。两者都能由 child `Run`、tool result 和 ArtifactStore 表达。

### 持久化 token/tool delta

拒绝。成本高且不参与恢复；canonical completion 足以重建语义。

### Args-only filesystem tool cache

拒绝。workspace 可变，会返回过期内容。

### 任意 HTML/JS 生成式 UI

拒绝。它把模型输出升级成代码执行边界，声明式 schema 已能覆盖第一阶段需求。

### 无 lease 的跨进程自动接管

拒绝。无法防止两个 owner 同时写同一个 run。

### 精确模型流恢复和 exactly-once 外部副作用

不承诺。Knuth 第一阶段只保证 semantic resume；外部写入结果不确定时由 UNKNOWN + 人工
裁决处理。

## 22. 决策触发条件

只有满足右侧条件时才增加相应概念：

| 概念 | 引入条件 |
|---|---|
| `WorkflowRun` | workflow 需要独立查询、durable pause、严格跨重启配额或多 owner |
| Workflow IR | 图编辑、静态验证、跨语言或稳定 node 语义出现 |
| `StreamingToolProvider` | 第一个真实工具需要消费未完成输入 |
| Tool cache protocol | 一个 pure tool 已实现 memory + persistent cache |
| Run lease/fencing | 两个进程可能驱动同一 RUNNING run |
| background subagent API | parent 确实需要继续执行后再 wait/read child |
| root token/cost budget | provider usage 已成为可去重 durable fact，并定义跨 run tree accounting fold |
| UI aggregate | UI surface 需要脱离 tool invocation 独立更新 |
| extension durable envelope | 第三方 observation 必须跨重启保留 |
| remote ArtifactStore | 本地路径不再是主要工具消费面 |

## 23. 外部参考

- [Claude Code Dynamic Workflows](https://code.claude.com/docs/en/workflows)
- [Claude Code Subagents](https://code.claude.com/docs/en/sub-agents)
- [Claude Code Skills](https://code.claude.com/docs/en/skills)
- [Claude Code Permission Modes](https://code.claude.com/docs/en/permission-modes)
- [Claude Code Auto Mode Configuration](https://code.claude.com/docs/en/auto-mode-config)
- [Anthropic Fine-grained Tool Streaming](https://platform.claude.com/docs/en/agents-and-tools/tool-use/fine-grained-tool-streaming)
- [Recursive Language Models](https://arxiv.org/abs/2512.24601)

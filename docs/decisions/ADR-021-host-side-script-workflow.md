# ADR-021：宿主脚本 Workflow、能力沙箱与 keyed child Run

## 状态

Accepted

## 日期

2026-07-16

## 背景

soft workflow 可以由 skill 指导现有 agent loop 逐轮执行，但 Claude Code 风格 Dynamic
Workflow 的控制流由脚本持有：循环、分支、并发、局部变量和中间结果不能再依赖一个 LLM
上下文反复记忆。

直接把 JavaScript 塞进 `run_agent_loop` 会混合两套执行模型；让脚本直接调用 shell、文件、
网络或审批 API，又会绕过现有 ToolBroker、PolicyEngine、durable Approval 和 UNKNOWN
恢复语义。普通 Node `vm` 仍处于拥有完整宿主能力的进程内，也不是可接受的安全边界。

Workflow 还有一个具体的一对多身份问题：`delegate` 的一个 parent tool call 只拥有一个
child，而一个 Workflow tool call 会按多个稳定 `call_key` 产生多个 Agent Run。把这些 Agent
伪装成顶层 Run 会污染会话列表，也会丢失树、停止路由和 parent provenance。

## 决策

### 1. Workflow 是宿主拥有的 external-result 工具

Knuth IM 安装 `workflow` 工具。模型提交：

- 可选 `name`；
- JavaScript function body `script`；
- JSON `args`。

该调用无论 permission mode 是否为 Auto，都必须经过显式人工审批；规则不标记
`auto_eligible`。审批通过并 resume parent 后，调用进入普通 `WAITING_TOOL_RESULT`。renderer
只能把 `(run_id, tool_call_id)` 交给 `/workflow`，不能提交脚本、child id 或最终结果替换
ledger 中的 durable invocation。

精确 script bytes 与 args 已包含在 durable tool intent/batch 中，因此当前直接把它作为启动
snapshot；执行时重新读取并计算 `script_hash`、`args_hash`。不增加
`WorkflowDefinition`、`WorkflowRun` 或 workflow-owned Artifact。

### 2. Runner 不进入 Agent loop

`WorkflowSupervisor` 属于 Knuth IM host，由 AG-UI lifespan task group 持有。HTTP/SSE 断开只
取消等待该结果的请求，不取消 runner。runner 完成后通过普通 `submit_tool_result()` 写回原
tool call，parent 仍由 renderer 显式 resume。

脚本只得到三个局部值：

```js
args
agent(callKey, prompt, options)
pipeline(items, mapper)
```

`pipeline` 使用 JavaScript Promise 并发；实际 Agent 并发仍由宿主 semaphore 限制。脚本
`return` 值必须可序列化为有界 JSON。

### 3. QuickJS 子进程是能力边界

每次执行启动一个独立 QuickJS-NG 子进程：

- JavaScript global 中没有 Node、Deno、filesystem、network、shell、environment 或 module
  loader；
- Python host 只注册一个内部 agent-request callable，bootstrap 捕获后立即从
  `globalThis` 删除；
- 用户 source 作为 `AsyncFunction` body 编译，只能拿到 `args/agent/pipeline`；
- 子进程启动后清空 environment，并在空临时目录运行；
- QuickJS 设置 heap 与 stack 上限；
- parent 设置 wall-clock deadline，超时、停止或协议失败时直接 terminate/kill 子进程；
- request/result、script、args、prompt、options 和最终 JSON 都有 byte 上限。

这是一个“无 I/O capability 的语言进程”边界，不宣称等价于 VM/microVM。若未来要执行带
原生扩展、Wasm host imports 或任意第三方模块的脚本，必须另行增加 OS sandbox；不能扩大
当前 QuickJS bridge。

### 4. `child_key` 表达一个 tool call 的多个 child

`Run` provenance 增加一个可选 `child_key`：

- `parent_run_id` 与 `parent_tool_call_id` 仍必须成对出现；
- `child_key` 只能在 parent provenance 存在时出现，且必须非空；
- `child_run_id_for(parent_run_id, parent_tool_call_id, child_key)` 生成 keyed child id；
- `child_key=None` 保持原 delegate id 完全兼容。

Workflow 的 `child_key` 就是脚本传入的稳定 `call_key`。因此多个 Agent 共享同一个 parent
Workflow tool call，但各自拥有确定性 child Run；`/threads` 继续只列 root，并按既有
`parent_run_id` 返回树，不增加 AgentGraph。

前台 delegate 的深度和数量只统计 definition digest 匹配的 delegate 节点。Workflow child
不会错误消耗 delegate 配额；Workflow Agent 内部再调用 delegate 时，delegate 深度从该分支
实际 delegate 层数开始计算。

### 5. Agent call 冻结与重放

每个 `agent()` request 只接受：

- 非空、最多 256 bytes 的 `call_key`；
- 有界非空 `prompt`；
- 可选 `label`；
- `1..host max_agent_turns` 的 `maxTurns`。

宿主以 canonical JSON 计算 `input_hash`，并把以下事实冻结进 child：

- `query=prompt`；
- 实际 `max_turns`；
- 覆盖 `input_hash` 的 `agent_definition_digest`；
- host-owned `policy_cap_digest`；
- parent provenance 与 `child_key`。

同一执行内相同 key/相同 input 共享同一结果；相同 key/不同 input 立即 fail closed。重放脚本
时，确定性 id 命中已存在 child：

- terminal child 直接从 durable terminal event 重建结果；
- paused/waiting child 继续按普通 Agent 控制语义推进；
- `RUNNING/CREATED` 但本进程无 live session 时要求显式 crash recovery，不猜测接管；
- provenance、prompt、turn limit 或 digest 任一不匹配均 conflict。

Workflow Agent 是普通 child Run，使用完整宿主工具策略；`WorkflowToolProvider` 按
`policy_cap_digest` 对这些 run 隐藏 `workflow` 自身，禁止脚本通过 child 再递归启动 Workflow。
其他工具仍经过正常 schema、policy、approval 和 hard deny。

### 6. Pause、stop 与配额

当前默认硬限制：

- 最大并发 Agent：8；
- 单次执行最多 64 个唯一 `call_key`；
- 每个 Agent 最多 8 turns；
- script/args/result/prompt/options 独立 byte 上限；
- QuickJS heap 64 MiB、stack 512 KiB；
- wall-clock deadline 300 秒。

Workflow pause 是 process-local control：

1. 不再放行新的 Agent call；
2. 对当前 active child 发普通 pause request；
3. 保留 QuickJS heap 与已完成 Promise 结果；
4. 再次 resolve 同一 pending workflow 时恢复调度。

deadline 在 pause 期间仍继续计算。stop 会终止 sandbox、interrupt 已启动且仍 live 的 child，
并以 `workflow_interrupted` 失败 observation 完成原 tool call，让 parent 模型可见地处理。

配额目前只保证单 host execution；进程重启后脚本从 durable snapshot 重放，已创建 child 仍
因确定性 id 不会重复，但 unique-call 总数没有独立 durable journal。只有需要独立 workflow
查询、长时间后台暂停、严格跨重启总配额或多进程 owner 时，才增加 WorkflowRun/journal 和
lease/fencing。

## 后果

- Dynamic Workflow 与 Agent loop 分离，脚本控制流不会进入 runtime event union。
- 脚本没有直接副作用能力；所有真实操作仍走普通 Agent tools、policy 与审批。
- 多个 Workflow Agent 正确进入 parent run tree，且不需要 WorkflowNode/DAG。
- completed child 可重放，输入漂移失败关闭；JavaScript heap 不序列化。
- 当前 Workflow 没有独立列表、状态页、跨进程 live owner 或持久化 pause aggregate。
- Workflow Agent 需要人工审批时，可作为 child thread 打开和处理；runner 检测到审批已解决后
  显式 resume child。

## 验收

- Auto Mode 不能跳过 workflow launch approval；
- renderer 伪造 script/args/result 不影响 durable snapshot；
- sandbox 中 `process/require/Deno/fetch/WebSocket` 均不可见；
- 无限循环在 deadline 内被终止；
- `pipeline` 真正并发，但不超过 host semaphore；
- 一个 parent workflow tool call 可拥有多个不同 `child_key` 的 child，Memory/SQLite refold
  后保持；
- 相同 `call_key`/相同 input 复用结果，不同 input fail closed；
- completed child 重放不新增第二个 run；
- workflow Agent 看不到 `workflow` 工具；
- pause 后不调度下一个 child，resume 后继续；
- stop 终止 CPU-bound script 并写 `workflow_interrupted`；
- `/threads` 按 parent provenance 返回 keyed child tree；
- HTTP 断开不拥有 workflow 生命周期。

## 被拒绝的方案

### 把 Workflow 塞进 `run_agent_loop`

拒绝。脚本 continuation 与 Agent turn 是不同执行模型，会让 pause/replay/tool ownership
全部混在同一循环。

### Node subprocess 或 `vm`

拒绝。默认拥有宿主 module 和 I/O surface；只限制全局变量不是能力边界。

### 用顶层 Run 表示 workflow Agent

拒绝。会污染 root thread、丢失 parent tree，并让 stop、审批和权限继承变成进程内猜测。

### 现在增加 WorkflowRun、journal 或 DAG

拒绝。当前 snapshot、keyed child 和从头重放已满足已实现需求；没有独立查询、多 owner 或
严格跨重启配额前，新 aggregate 没有必要。

### 让脚本直接调用工具或审批 API

拒绝。会绕过 Agent Run、ToolBroker、PolicyEngine、durable Approval 和模型可见 observation。

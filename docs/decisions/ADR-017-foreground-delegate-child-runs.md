# ADR-017：前台 delegate 与 child Run

## 状态

Accepted

## 日期

2026-07-16

## 背景

Knuth 已经具备 durable Run、冻结工具 binding、`WAITING_TOOL_RESULT`、显式 external result
提交和显式 resume。前台 subagent 不需要另一套 agent loop 或 session 模型；真正缺少的是：

- parent tool call 与 child run 的稳定一一对应；
- child provenance 与权限收窄；
- host 对 child 生命周期、重复请求和 terminal outcome 的确定处理；
- parent 等待、child 执行与用户停止之间不含糊的控制边界。

若把 subagent 直接实现在工具 provider 内，parent invocation 会保持 `RUNNING`，进程断开后也
无法从 ledger 判断 child；若新增 `SubagentSession`、AgentGraph 或后台任务 aggregate，则会在
尚无后台需求时复制现有 Run、RunSession 和 event feed。

## 决策

### 1. subagent 是 child Run

第一版提供普通工具 `delegate(prompt)`。模型调用后，parent invocation 按既有 external tool
协议进入 `WAITING_TOOL_RESULT`，provider 本身不执行 child。

child 仍是普通 `AgentRun`，只增加两个 provenance 字段：

- `parent_run_id`；
- `parent_tool_call_id`。

root run 两者都为空，child run 两者必须同时存在。child id 由
`(parent_run_id, parent_tool_call_id)` 确定性派生；ledger reducer 校验 provenance 与派生 id
一致。既有 run id 唯一约束因此同时是并发创建闸门，不新增 child mapping table。

ADR-021 后，通用 child Run 支持可选 `child_key`，用于一个 orchestration tool call 拥有多个
child；本 ADR 的 delegate 始终使用 `child_key=None`，原 id 与一对一语义不变。

`run.created` 同时持久化实际 `max_turns`。旧事件缺少该字段时按既有默认值 `32` 读取；前台
delegate 首版使用更小的宿主固定上限。

### 2. host supervisor 只编排既有控制原语

宿主安装 `ForegroundDelegateSupervisor`，处理一个 pending `delegate` invocation：

1. 读取 parent open batch，校验 tool call、工具名、参数和等待状态；
2. 派生 child id；
3. child 不存在时以 provenance 创建；已存在时核对 provenance、prompt 和 `max_turns`；
4. 通过普通 `RunSession` 驱动 child；
5. child terminal 后，把确定性的结构化摘要作为原 `parent_tool_call_id` 的 external result；
6. supervisor 不隐式 resume parent；调用它的 host/renderer 另行打开 parent resume
   invocation。

同一进程内的 child session 由现有 host live manager 持有，因此 HTTP 请求断开只取消等待
请求，不取消 child。重复 supervisor 请求读取或附着同一个 child；重复 external result 复用
既有 first-writer-wins 语义。

child `SUCCEEDED` 映射为 parent tool `succeeded`。child `FAILED`、`CANCELLED`、
`INTERRUPTED` 映射为 parent tool `failed`，observation 中保留 child id、terminal status 和
可用的 answer/error/reason。child 停在 approval、external-result wait 或 pause 时不伪造
terminal result，supervisor 返回 blocked 状态，parent 继续等待。

### 3. 第一版权限固定收窄

第一版不接受模型提供 agent profile、system prompt、工具名单或权限模式。child 只看见宿主
固定的只读工具子集：

- `read_file`；
- `glob`；
- `grep`；
- `skill`。

catalog 在模型请求、proposal 与 execute 三个阶段都通过同一 run-scoped filter 收窄，因此
隐藏工具即使被模型猜中也会按 unknown binding fail closed。`delegate`、`present_ui`、shell、
Python 和写工具不进入 child catalog。该集合是 root 默认 catalog 的子集，child 不能扩大
权限，也不会再次递归 delegate。

命名 agent definition、可配置工具 cap、递归深度和 root child 数量进入后续阶段；在它们
落地前不接受相应参数，避免持久化尚未执行的配置承诺。

### 4. 控制和恢复语义

parent 处于 `WAITING_TOOL_RESULT` 时没有 active parent `RunSession`。停止前台 delegate 必须
路由到 active child session；不能声称中断 parent active work。

child 到达 terminal 后，supervisor提交 parent external result；parent 仍需 host 显式 resume，
让模型看到 child observation。普通订阅断开不停止任何 run。

若进程重启后 child durable 状态仍为 `RUNNING`，没有 lease/fencing 时 supervisor 不自动接管，
返回 recovery-required。操作者先走既有显式 crash recovery；child 进入 `PAUSED` 后再显式
resume。该限制与 ADR-007、ADR-016 对无 lease RUNNING run 的规则一致。

### 5. 数据、兼容与回滚

数据变化：

- `run.created` 增加可选 parent provenance 和带默认值的 `max_turns`；
- `AgentRun` projection 增加相同 provenance；
- 不增加 event type、table 或唯一索引；SQLite `data_json` 与 refold 重建这些字段。

当前仓库尚未发布 ledger schema。旧事件可按默认字段继续读取；回滚到不认识新字段的代码时，
Pydantic 的默认 extra-ignore 行为会忽略 provenance，但将失去 child tree 与幂等核对能力，
因此开发环境回滚后应重建含 child run 的 ledger，而不是继续执行这些等待态。

### 6. 安全与故障语义

- `delegate` 的 prompt 经过既有 event redaction，child 工具 observation 仍遵守 ArtifactStore
  与 condensation 规则；
- renderer 只能提交 parent/tool-call id，supervisor重新读取 durable invocation，不信任客户端
  提供 prompt、child id 或 terminal result；
- crash 发生在 child 创建前：重试创建同一 id；
- crash 发生在 child terminal 前：保留 child durable 状态，不伪造 parent result；
- crash 发生在 child terminal 后、parent result 前：重试从 child terminal event 重建同一
  canonical result；
- crash 发生在 parent result 后、HTTP 响应前：external result 幂等返回既有结果；
- parent resume 始终是单独控制动作。

## 后果

- 前台 subagent 复用现有 Run、ledger、tool-result、event feed 和 interrupt 语义。
- child history 可独立审计，parent history 只保存一条确定的 delegate observation。
- 第一版有意只支持一层、只读 child；它解决真实委派需求，同时不给后台执行、递归预算或
  workflow 预埋实体。
- 后续若加入递归或命名 definition，必须持久化实际 definition/cap digest，并在创建同一 child
  时核对；不能只读取热更新后的当前配置。

## 验收

- 同一 parent tool call 的并发/重复请求只创建一个 child run；
- child `run.created` refold 后仍保留正确 provenance 和 `max_turns`；
- child catalog 不包含 `delegate`、client tools 或写/执行工具；
- child success/failure 都提交可重复的 parent external result，且不自动 resume parent；
- HTTP 请求中断不会取消由 host live manager 持有的 child session；
- 无本地 live session 的 durable `RUNNING` child 不被自动接管。

## 被拒绝的方案

### 在 delegate provider 内同步执行 child

拒绝。parent 会保持 active tool 状态，无法表达独立 child history、断线恢复和停止路由。

### 新增 SubagentSession 或 AgentGraph

拒绝。Run 与 RunSession 已覆盖 durable identity 和 live invocation；第一版没有图调度需求。

### 让 renderer 提交 child 结果

拒绝。renderer 不应成为 child outcome 的可信来源。它只触发 host supervisor，结果由宿主从
child ledger 重建。

### 第一版直接支持后台 spawn/read/wait

拒绝。后台语义需要 parent 继续执行、稍后 join、资源所有权和可能的 lease/fencing；当前真实
需求只是前台 delegate。

# ADR-018：有界递归 delegate、child tree 与能力冻结

## 状态

Accepted

## 日期

2026-07-16

## 背景

ADR-017 已证明前台 subagent 可以复用普通 child `Run`、external-result 工具协议和宿主
supervisor，不需要 `SubagentSession` 或第二套 agent loop。但它有意只允许一层只读 child，
尚不能支持以下已进入实现范围的能力：

- child 再次委派一个更小的前台 child；
- root 级 child 数量和每个 child 的 turn 上限；
- 进程重启后按 durable 事实重建 child 的实际工具上限；
- UI 展示完整 child run tree；
- 用户停止等待中的 parent 时，把控制路由到当前 active child。

递归若只依赖进程内计数和当前热配置，重启后会丢失深度与权限事实；若给 `AgentRun` 增加
`depth`、`root_run_id`、`children` 等派生字段，则会复制 parent provenance 已能表达的信息。
若把 agent profile 或工具名单交给模型，又会把宿主安全边界变成不可信输入。

## 决策

### 1. 仍只使用 Run 谱系

delegate child 的 durable 身份仍由 ADR-017 的 provenance pair 表达：

- `parent_run_id`；
- `parent_tool_call_id`。

深度、root id 和 child tree 都沿 parent 链计算，不增加 `Subagent`、`AgentGraph`、
`root_run_id` 或 `depth` 字段。ledger 提供最小的 `list_root_runs` 和
`list_child_runs(parent_run_id)` 查询；Memory 与 SQLite 实现返回同样顺序。当前每个 root 的
child 硬上限很小，SQLite 先从已有 `runs.data_json` 投影过滤，不增加尚无规模证据支持的
索引或 mapping table。

ADR-021 后，通用 child provenance 还允许可选 `child_key`，用于一个 orchestration tool call
拥有多个 child。delegate 始终保持 `child_key=None`，原确定性 id 不变。

`GET /threads` 只返回 root runs，并递归嵌入 `children`。child 仍可用自己的 run id 查询历史、
事件、artifact 和控制状态。

### 2. 宿主配置定义硬上限

Knuth IM 使用一个不可由模型或 renderer 修改的 `ForegroundDelegateConfig`，只包含已经具有
运行语义的三个限制：

- `max_depth`；
- `max_children_per_root`；
- `max_turns`。

创建 child 前，supervisor 从 durable parent 链计算目标 delegate 深度，并统计同一 root
definition digest 匹配的 delegate descendants。Workflow 等其他 keyed child 不消耗 delegate
配额，也不增加 delegate 深度。超过深度或数量立即拒绝，不创建第二个替代 child。计数与创建
由进程内锁串行化，
因此当前保证只覆盖一个 host 进程；在没有 lease/fencing 前，不声称多个进程共享同一 SQLite
ledger 时仍能严格执行配额。

总 token/cost 暂不作为硬限制。只有 provider usage 成为可去重的 durable fact，并能沿 run
tree fold 后，才增加跨重启仍成立的预算。

### 3. 创建时冻结 definition 与 policy cap

child `run.created` 增加一对可选 digest：

- `agent_definition_digest`；
- `policy_cap_digest`。

两者必须同时出现或同时缺失。当前前台 child 的 definition digest 覆盖宿主 profile 版本和
实际 `max_turns`；policy cap digest 覆盖深度、最大深度和该层可见工具集合。旧 root/旧 child
事件仍可读取，但当前 supervisor 不会把缺少或不匹配 digest 的 child 当成同一冻结请求继续
执行。

run-scoped catalog filter 可以异步读取 ledger。对 root 返回默认 catalog；对 child 则：

1. 从 parent 链重建深度；
2. 计算当前配置下同深度的 cap；
3. 只有 stored definition/cap digest 都完全匹配时返回该工具集合；
4. 不匹配时返回空集合，fail closed。

因此热更新只影响新 child。既有 child 不会因为代码或配置变更突然获得更多工具；恢复者必须
显式迁移或重新发起新的 parent tool call，不能偷偷重写历史冻结事实。

### 4. 有界前台递归

depth 小于 `max_depth` 的 child catalog 为：

- `read_file`；
- `glob`；
- `grep`；
- `skill`；
- `delegate`。

叶子层移除 `delegate`。所有 child 都不包含 client tools、shell、Python 或写工具。当前
definition 不接受模型指定 profile、system prompt、工具名单、深度或配额。

supervisor 驱动 child 到以下边界之一：

- terminal；
- 非 `delegate` 的 approval/external-result wait；
- pause；
- 无本地 live session 的 crash-recovery 边界。

若 child 只等待 nested `delegate`，同一个 supervisor 递归创建/附着 nested child，取得
terminal observation 后提交给 child，并显式 resume child。最外层 parent 仍不会被 supervisor
隐式 resume；host/renderer 只有在 parent tool result 已 durable 落库后才重新打开 parent。

不增加 background `spawn/read/wait` API。递归仍是严格的前台调用栈：parent 等 child，
child 等 nested child。

### 5. 停止与故障语义

supervisor 只在当前进程内记录 active parent-to-child 控制链。对一个
`WAITING_TOOL_RESULT` parent 执行 `/stop` 时：

1. live manager 先尝试中断该 run 的 active session；
2. parent 没有 active session 时，delegate supervisor 沿 active 控制链找到最深 child；
3. 调用该 child 的普通 `RunSession.interrupt()`；
4. child terminal outcome 沿 delegate observation 逐层提交；
5. 每一层 parent 都保持等待，直到对应 host 显式 resume。

普通 SSE/HTTP 断开仍不停止 child。重启后 active 控制链不存在，且 durable `RUNNING` child
没有 lease/fencing，因此继续要求显式 crash recovery，不猜测接管。

重复 resolve 继续使用确定性 child id 和 first-writer-wins external result。若另一个请求已
提交 nested result，但 child 仍处于等待投影，supervisor读取 open batch；没有剩余 waiting
invocation 时显式 resume，而不是伪报 blocked。

## 后果

- 递归、树展示、深度和数量限制都复用 Run provenance，没有新增并行聚合根。
- 权限上限成为 child 创建时的 durable 事实，热配置不能扩大既有 child。
- UI 可观察完整树；Workflow keyed child 的额外语义由 ADR-021 定义。
- 当前 SQLite child 查询是小配额下的最小实现；只有真实规模数据表明扫描成为瓶颈时再增加
  可重建索引。
- 当前配额只保证单 host 进程。多 worker 执行必须先引入 lease/fencing 或数据库级原子配额。

## 验收

- 两层递归时中间 child 可见 `delegate`，叶子 child 不可见；
- child 的 definition/cap digest 经 refold 后保持不变，配置漂移时 catalog fail closed；
- 超过 `max_depth` 或 root child 数量时不创建新 child；
- `/threads` 只列 root，并按 provenance 返回嵌套 children；
- 停止等待中的 root 会中断当前最深 active child，并把失败 observation 提交到原 tool call；
- HTTP/SSE 断开不取消 host-owned child；
- 无本地 live session 的 durable `RUNNING` child 不自动接管。

## 被拒绝的方案

### 在 AgentRun 持久化 depth、root id 和 children

拒绝。这些都是 parent provenance 的可重建投影，会增加漂移与迁移面。

### 让 delegate args 携带 profile、工具名单和配额

拒绝。这些是宿主安全边界，不可信模型输入只能请求任务，不能扩大自身能力。

### 使用进程内 token/cost 计数作为硬预算

拒绝。重启后无法准确恢复，也不能对 provider 重试去重；当前只把它作为 telemetry。

### 同时加入 background spawn/read/wait

拒绝。前台递归没有“parent 继续执行、稍后 join”的所有权语义，不能据此推导后台 API。

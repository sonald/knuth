# ADR-010: MessageMiddleware 生成 append-only projection events

## 状态
Accepted

## 日期
2026-06-22

## 背景

Knuth 的 durable conversation 由 append-only ledger 重建。旧 middleware 设计同时包含
临时注入、durable rewrite、skill change notice 和 AGENTS.md 读取，导致同一条模型可见
消息可能走多条生命周期不同的路径，也让 `ContextBuilder` 兼任读投影和写 rewrite。

需要一个满足 replay、审计和 provider message 合法性的最小结构化改写机制。

## 决策

`MessageMiddleware` 是 append-only ledger 上的 projection event producer：

- middleware 读取当前 model-visible `tuple[TapeMessage, ...]`；
- middleware 返回 `InsertPatch` 或 `ReplacePatch`；
- runner 校验 patch，并用 `RunLedger.apply_many` 编译、提交 begin anchor、synthetic message
  和 end anchor；
- `MessageTape` 根据这些事件产生逻辑 insert、replace 或 append；
- 原始 ledger events 永不修改或删除；
- `ContextBuilder` 只读取 projection，不运行会写 ledger 的 middleware。

## Patch 语义

### InsertPatch

- `position=None` 表示追加到当前 projection 尾部；
- `InsertPosition(before/after, target_id)` 相对当前可见 message 定位；
- target 必须存在于事务开始时的当前 projection，已经被 suppress 的历史 id 不可用。

### ReplacePatch

- target 非空、无重复、当前可见；
- 同批 patches 的 target 不得重叠；
- replacement 非空；
- target 可以不连续；
- replacement block 固定放在最早 target 的逻辑位置，其余 target 被 suppress。

middleware 不提供纯删除，不允许自定义 rewrite/message id。identity 由 ledger 按事件顺序
生成，避免调用方伪造或冲突。

## 生命周期 checkpoint

- `AFTER_USER_MESSAGE_COMMITTED`：turn-level reminder 等需要锚定本轮用户消息的改写；
- `AFTER_TOOL_RESULT_COMMITTED`：observation condensation 的优先维护点；
- `AFTER_TURN_CLOSED`：context compaction 的优先维护点；
- `BEFORE_MODEL_REQUEST`：模型请求前的安全兜底。

`run_checkpoint(...)` 不返回供 `ContextBuilder` 消费的临时 delta。任何模型可见 synthetic
message 都必须先成为 durable projection event。

## Ownership

- `SystemSectionProvider`：稳定、additive 的 system preamble fragment；
- `MessageMiddleware`：conversation 的结构化 insert/replace；
- `ContextBuilder`：只组装 system preamble、durable conversation 和 tools；
- host：读取 AGENTS.md 等项目指令并通过 system sections 注入；
- runtime：不拥有 AGENTS.md 文件策略。

动态 skill catalog reminder 使用 `AFTER_USER_MESSAGE_COMMITTED`，插入当前 turn 前，并只与
最新 reminder digest 比较。旧 `SkillChangeNoticeMiddleware` 与 runtime
`AgentsMDMiddleware` 已删除。

## Metadata 与校验

semantic metadata 写在 synthetic message event 上，不写在 anchor 上。patch 应用后必须
保持 provider-valid message sequence；ledger 写入校验继续从原始事件 fold，不依赖
projection checkpoint。

## 后果

- 所有模型可见结构变化都可 replay、审计和恢复；
- middleware 不需要理解 ledger 物理顺序或自己计算完整 projection；
- `ContextBuilder` 没有隐藏写路径；
- SQLite projection shape 变化仍需显式 schema guard。

## 被拒绝的方案

### 原地修改 messages

拒绝。无法解释 replay、恢复和审计时模型为何看到不同内容。

### 保留 durable/ephemeral 两条 patch 路径

拒绝。同一种模型可见语义走两条生命周期会造成重放差异。

### 把 AGENTS.md 文件读取放进 runtime middleware

拒绝。路径、workspace 和 hot reload 属于 host 策略，runtime 只接收显式 section。

### 为未来插件设计完整 patch algebra

拒绝。当前 insert/replace 已覆盖实际需求；纯删除、冲突合并和第三方 ABI 出现真实需求时
再设计。

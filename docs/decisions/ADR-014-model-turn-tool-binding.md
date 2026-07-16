# ADR-014：模型轮次工具 binding 冻结

## 状态

Accepted

## 日期

2026-07-16

## 背景

模型请求、工具 proposal 与真正执行原先都会刷新进程级 `ToolRegistry`，并按工具名重新查找
provider。动态 skill、AG-UI client tool 或 provider 更新可能发生在这些步骤之间，导致模型
依据旧 schema 生成的调用被同名新实现执行。approval 只冻结了参数 hash 和 effect/risk，不能
证明批准的是哪一个执行实现。

单纯把 manifest 拷贝进事件也不够：它不能路由 provider，且把完整 catalog 持久化会扩大
core/event schema。真正需要跨恢复保存的是一个可重新验证的 binding identity。

## 决策

### 1. 每个模型请求构造内部 catalog snapshot

`ToolRegistry.snapshot(run_id)` 在 `BEFORE_MODEL_REQUEST` 后、context freeze 前构造不可变的
`ToolCatalogSnapshot`。每个 `ToolBinding` 包含：

- 模型可见 `ToolManifest`；
- provider object 与稳定 identity；
- provider revision；
- 上述内容的 canonical SHA-256 digest。

这些类型属于 `knuth-toold` 内部执行模型，不进入 `knuth-core` 公共领域语言。

### 2. 只持久化 binding digest

`PlannedToolCall.binding_digest` 是模型本轮所见 binding 的 durable identity；ledger 将它复制到
`ToolInvocation` 投影。模型调用了本轮 catalog 不存在的名字时 digest 为 `None`，proposal 只能
按未知工具拒绝，不能因为该名字随后出现而执行。

proposal、client-tool routing 与本地 execute 都必须解析当前 binding，并与 invocation digest
相等。执行路径先取得 validated `ToolBinding`，再写 `tool.invocation_started`，因此 mismatch
不会留下伪造的 RUNNING invocation。

### 3. mismatch 在外部效果前 fail closed

provider 缺失、digest 缺失或 provider/schema/revision 变化时，loop 写入带明确原因的
`run.paused`，保留 open batch 和原 invocation。恢复原 binding 后可以 `resume`；无法恢复时由
操作者决定取消或迁移。禁止按同名新工具静默回退，也不把尚未发生的执行伪造成 UNKNOWN。

### 4. provider revision 的稳定性由 provider 声明

仓库内 provider 提供稳定 `binding_revision(run_id, tool_name)`：

- builtin/CLI 使用显式实现版本，manifest 本身也进入 digest；
- skill 使用包含 frontmatter、正文和渲染相关数据的 catalog digest；
- AG-UI client tool 使用 canonical manifest fingerprint。

第三方 provider 若未声明 revision，registry 为该 provider instance 分配 volatile revision。
它在同一进程内稳定，但进程重启后必然变化，使旧 batch fail closed。这比猜测第三方实现兼容
更安全；需要 crash-resume 的 provider 必须显式提供稳定 revision 合约。

只有 provider 明确声明 `retains_historical_bindings` 时，registry 才会按 run/digest 保留旧
binding。当前只有 external-result-only 的 AG-UI client provider 使用它；普通可执行 provider
仍必须让当前 revision 与 planned digest 一致，不能借历史 cache 绕过实现变化检测。

## 后果

- 模型所见 schema、proposal 校验和实际 executor 由同一 digest 绑定。
- provider 或 skill 在 approval 等待期间变化时，不会执行新实现；恢复旧 revision 后才继续。
- 旧事件没有 `binding_digest`，恢复执行时会暂停而不是静默升级。
- snapshot 不保存旧 provider bytes；对于可变 provider，当前实现选择 hash mismatch 后暂停。
  若未来必须在更新后继续执行旧实现，应由具体 provider 提供受信 snapshot store，不把它扩展
  成通用 plugin ABI。
- digest 是执行一致性 identity，不是 tool cache key，也不授予权限。

## 考虑过的替代方案

### 只按工具名查找最新 provider

拒绝。名字不是实现 identity，approval 和 crash recovery 都会发生 TOCTOU。

### 持久化完整 manifest/provider snapshot

拒绝。provider object 不可序列化，完整 manifest 复制到每个调用会扩大 durable schema；digest
已经足以在恢复时验证当前实现是否相同。

### 第三方 provider 没有 revision 时使用 class name

拒绝。同一 class 可由不同配置、凭据或代码版本构造。volatile revision 会牺牲无声明 provider
的跨进程恢复，但不会错误执行不确定的新实现。

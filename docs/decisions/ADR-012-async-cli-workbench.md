# ADR-011: TTY CLI 使用 AsyncCLIWorkbench，而不是阻塞 REPL

## 状态
Proposed

## 日期
2026-06-26

Knuth 的 TTY CLI 交互从阻塞 REPL 迁移到 Textual 实现的 `AsyncCLIWorkbench`：运行输出持续渲染，输入栏始终可编辑，active invocation 期间的普通输入先成为 host-side `QueuedFollowUp`，待 run 到达允许新用户输入的安全状态后自动作为一次 `continue_run` 发送。`/usage`、`/status`、`/pending`、`/interrupt` 等不产生模型可见输入的命令作为 `ImmediateCommand` 立即执行；skill command 等模型可见命令则编译后并入 pending。这个决定刻意保持单 live run，不把 pending 输入写入 runtime durable history，也不引入后台多 run，因为第一版要解决日常异步输入和实时 usage，而不是实现 daemon/session manager。

## 后果

- TTY 下旧阻塞 REPL 不再是主产品路径；非 TTY / 管道输入仍保留顺序兼容路径。
- CLI host 需要拥有一个明确的 workbench controller，管理 live session、pending follow-up、usage snapshot 和 command routing。
- runtime 契约保持不变：pending input 是 `WorkbenchInputEvent` / host state，不是 `RuntimeEvent`、不是 durable conversation fact。
- 多 live run、detach、force exit、pending 持久化都留到后续设计。

## 考虑过的替代方案

### 继续阻塞 REPL，只在后台收集输入

拒绝。它不能提供 Claude Code / pi-mono 式的常驻输入体验，输出流也容易和正在输入的行互相覆盖。

### prompt-toolkit 增量改造

拒绝。它能复用现有输入层，但主需求已经从单 prompt 编辑变成聊天流、状态栏、pending 摘要和 approval mode 的终端应用。Textual 更符合这个 UI 形态，也避免把主界面做成一组脆弱的手写 redraw 规则。

### 允许多个 live run 并行

拒绝。多个 live run 需要 run selector、per-run pending queue、输出复用、`/usage` 默认目标、detach/re-attach 和跨进程 lease 语义。第一版先把一个 CLI 会话约束为单 live invocation，避免把异步输入问题扩大成 daemon 调度问题。

### 把 pending input 写入 runtime ledger

拒绝。pending follow-up 还不是模型已接收的 user message，也不是 runtime orchestration fact；写入 ledger 会制造 replay、clear、send、crash recovery 和可见性语义。首版只在真正 `continue_run` 时写入普通 user message。

# ADR-012: TTY CLI 使用 AsyncCLIWorkbench

## 状态
Accepted

## 日期
2026-06-26

## 背景

阻塞 REPL 无法在模型生成和工具执行期间保持可编辑输入，也容易让输出刷新、pending 输入、
审批和 Ctrl+C 各自形成一套控制路径。

## 决策

TTY CLI 默认使用 Textual `AsyncCLIWorkbench`：

- 输出持续渲染，输入栏保持可编辑；
- 同一 CLI 会话最多一个 live invocation；
- active invocation 期间的普通输入合并为 host-side `QueuedFollowUp`；
- pending 只在 run 到达允许新用户输入的状态后，作为一次普通 `continue_run` 发送；
- pending 不写 runtime ledger，不是 `RuntimeEvent`；
- `WAITING_APPROVAL` / `WAITING_TOOL_RESULT` 时保留 pending，但不绕过当前控制点；
- 非 TTY、管道和 `--once` 保留顺序执行路径。

## 交互命令

CLI 使用当前 `CommandSpec` / `CommandCatalog` / `CommandInvocation` 模型，不引入通用 host
capability framework。

- `/usage`、`/status`、`/pending`、`/interrupt` 等不产生模型输入的命令可立即执行；
- skill command 等模型可见命令与普通文本一样进入 pending；
- command catalog 由 builtin specs 与当前 skill catalog 按需构建；
- slash syntax 是 CLI 输入规则，不是 durable runtime protocol。

## Ctrl+C

active work 的停止通过 `RunSession.interrupt`；approval prompt 或外部工具等待中的本地退出
不改变 durable waiting 状态。workbench 不把终端取消原语直接写成 runtime fact。

## 后果

- TTY 主产品路径不再使用阻塞 prompt；
- runtime 无需新增 pending、UI state 或 command event；
- `/usage` 只展示 provider 已报告的 token，不做本地估算；
- 多 live run、detach、pending 持久化和 daemon 调度不在本决策范围内。

## 被拒绝的方案

### 继续扩展阻塞 REPL

拒绝。常驻输入、状态栏、审批模式和输出流已经是终端应用问题，不是单 prompt 编辑问题。

### 允许多个 live run

拒绝。需要 run selector、per-run pending、输出复用和跨进程 lease，没有当前需求。

### 把 pending 写入 ledger

拒绝。pending 尚未成为模型已接收的用户消息；持久化会额外引入 clear、send、crash
recovery 和可见性语义。

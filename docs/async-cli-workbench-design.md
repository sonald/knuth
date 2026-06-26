# Async CLI Workbench Design

状态：Proposed
日期：2026-06-26
依据：[CONTEXT.md](../CONTEXT.md)、[Interactive Commands 设计说明](interactive-commands-design.md)、[Interrupt 需求与设计](interrupt-requirements-and-design.md)、[ADR-004](decisions/ADR-004-runtime-control-and-agent-loop-boundaries.md)、[ADR-007](decisions/ADR-007-interrupt-signal-and-reentry.md)

本文固定 knuth-cli 从阻塞 REPL 迁移到异步交互界面的第一版行为。核心目标是让用户在模型生成和工具执行期间仍可输入、查询 `/usage`、处理局部控制，而不把 host 输入队列、UI 状态或 slash command 误建模成 runtime durable history。

## 目标

- TTY 交互默认进入 `AsyncCLIWorkbench`：聊天流持续渲染，输入栏始终可编辑，状态栏展示当前 run、usage、pending 状态。
- 当前 `RunInvocation` 运行中，普通输入不会丢失，也不会注入正在进行的模型请求；它成为一个 host-side `QueuedFollowUp`。
- 运行中可立即执行只读/控制类 slash command，尤其 `/usage` 能显示当前 live run 的已确认用量和未结算状态。
- 保持 runtime 边界：CLI 只调用 `start` / `continue_run` / `resume` / `approve` / `deny` / `RunSession.interrupt` 等现有 control surface，不新增 durable pending input 契约。
- 非 TTY / 管道输入保留顺序兼容路径，避免破坏脚本和自动化。

## 非目标

- 不支持多个 live `RunInvocation` 同时竞争同一个 CLI 输入栏。
- 不把 pending follow-up 持久化到 runtime ledger、conversation history 或 CLI user state。
- 不把主 CLI 变成 runtime event debugger；事件 timeline/detail/inspector 仍属于 `runtime_event_tui`。
- 不做 token 估算、账单预测或 provider stream 的 CLI 直连解析。
- 不新增通用 daemon、live-run lease、跨进程 attach/recovery 机制。
- 不重新设计 `InteractiveCommand` catalog 或 skill execution path。

## 术语

本文使用 `CONTEXT.md` 中的术语：

- `AsyncCLIWorkbench`：TTY 下的主交互界面。
- `QueuedFollowUp`：active invocation 期间收集的下一轮模型可见输入。
- `ImmediateCommand`：active invocation 期间可立即执行的 host/runtime 控制或查询命令。
- `UsageSnapshot`：只由已观察到的 provider/runtime usage facts 构成的用量视图。
- `WorkbenchInputEvent`：CLI 内部 UI/input 事件，不是 `RuntimeEvent`。

## 用户体验模型

TTY 下，`knuth run` 不再进入旧式阻塞 prompt，而进入 Textual 实现的 `AsyncCLIWorkbench`。

首版界面只包含三块：

```text
┌──────────────────────────────────────┐
│ Chat stream                           │
│ - assistant text                      │
│ - reasoning/tool/approval summaries   │
│ - command feedback                    │
├──────────────────────────────────────┤
│ Input bar                             │
├──────────────────────────────────────┤
│ Status: run id · state · usage · pending │
└──────────────────────────────────────┘
```

主界面是产品化聊天界面，不展示 runtime event timeline、完整 JSON detail 或 debug inspector。

退出 Textual 后，CLI 应保留 transcript 到终端 scrollback，方便复制和回看。非 TTY、stdin 管道或无法启动 Textual 的环境走顺序兼容路径。

## Run 模型

一个 CLI workbench 同一时间只 attach 一个 live `RunInvocation`。

- 没有 current run 时提交普通文本：`runtime.start(prompt, listeners=[...])`。
- current run 可继续时提交普通文本：`runtime.continue_run(run_id, prompt, listeners=[...])`。
- current run 处于 waiting 状态时：先处理 waiting 状态；普通文本不能绕过 waiting gate。
- current invocation 正在运行时：普通文本进入 `QueuedFollowUp`。

`/new`、`/clear`、`/resume` 这类会切换或重塑会话的命令，在 active invocation 期间不隐式 detach、不中断、不排队执行；CLI 应提示用户先等待完成、interrupt 当前 invocation，或清理 pending 状态后再执行。

## QueuedFollowUp

运行中提交的普通文本被追加到单个 `QueuedFollowUp`。多次提交按提交顺序用一个空行连接，形成下一轮的单个 user message。

运行中提交的模型可见 command（例如 skill command）先按现有 command 规则编译成 model-visible user turn 文本，再用同样的空行规则追加到 `QueuedFollowUp`。host-only command 不进入 `QueuedFollowUp`。

当 active invocation 到达允许新用户输入的状态时，CLI 自动把 `QueuedFollowUp` 作为一次 `continue_run` 发送，并清空 pending。允许自动发送的典型状态是当前 invocation 成功完成且 run 可继续。

如果当前 invocation 进入 `WAITING_APPROVAL` 或 `WAITING_TOOL_RESULT`，`QueuedFollowUp` 保留但不发送。waiting 状态必须先被解决；pending 文本不能作为审批说明、不能替代 approve/deny，也不能强行发送给模型。

`QueuedFollowUp` 不持久化。退出或崩溃会丢失 pending 文本；如果用户尝试退出且存在 pending，CLI 应拦截并提示先清空、等待发送或中断。

## Pending 命令

新增 host-only `/pending` command，用来查看和清理 `QueuedFollowUp`。

首版语义：

```text
/pending
  显示当前 pending follow-up 摘要或全文预览。

/pending clear
  清空当前 pending follow-up。
```

`/pending` 是 `ImmediateCommand`，运行中可执行，不产生 model-visible input，不进入 durable history。

状态栏应显示 pending 摘要，例如：

```text
pending: 1 follow-up · 238 chars
```

这样用户能确认运行中输入已被接收，而不会把 pending 文本误认为 assistant/tool 输出。

## Slash command 分类

运行中 slash command 分为三类。

### 立即执行

这些命令不新增模型可见输入，运行中可立即执行：

```text
/help
/tools
/status
/usage [run_id]
/pending [clear]
/interrupt
```

`/interrupt` 是 Ctrl+C 之外的显式 stop 控制；它调用当前 `RunSession.interrupt("user_stop")`，语义与 active-turn Ctrl+C 的 run interrupt 一致。

### 拒绝或要求等待

这些命令会切换当前 run、重置会话或退出 workbench。active invocation 或 pending 存在时，首版应拒绝立即执行并给出下一步提示：

```text
/new
/clear
/resume
/exit
/quit
```

`/exit` 和 `/quit` 不应在 active invocation 或 pending 存在时直接退出；否则会制造未观察完的 live work 或丢 pending follow-up。首版不引入 force exit。以后若需要，可设计 `/exit --force`，但那是单独决策。

### 排队为模型可见输入

这些命令会产生模型可见 user turn，因此 active invocation 期间进入 `QueuedFollowUp`：

```text
/skill:<name> <raw_args>
/<skill-alias> <raw_args>
/skill <name> <raw_args>
```

它们继续使用 `SkillCommand` 的既有编译路径，不直接执行 skill tool，不读取 `SKILL.md`，不伪造 tool result。

未知 slash token 仍按现有 parser 语义：解析不到 command 时走普通 prompt path；如果当前 invocation 正在运行，就作为普通文本追加到 `QueuedFollowUp`。

## `/usage` 语义

运行中 `/usage` 不带参数时，默认目标是当前 live run；没有 live run 时回退到 current session run。带 `run_id` 时查询指定 run。

`UsageSnapshot` 只展示已确认 usage：

- 已完成 `model.completed` 事件中的 input/output/total tokens 和 cost。
- 如果当前模型请求仍在 streaming 且还没有 final usage，则明确显示 active request unfinalized。
- 不用输出字符数、本地 tokenizer 或上下文估算伪造实时 total。

第一版数据来源由 CLI live controller 维护：

1. 启动或继续 run 时注册 listener。
2. listener 观察 `model.completed`，更新 in-memory `UsageSnapshot`。
3. `/usage` 同时可读取 `runtime.events(run_id)` 聚合 durable 已完成 step，避免漏掉进入 workbench 前的历史 usage。
4. active request 的未结算状态来自 live invocation 状态，而不是估算 token。

不要求 runtime 新增 public `usage(run_id)` API；后续如果多个 host 都需要相同聚合，再把它提升为 runtime read API。

## Ctrl+C 与 interrupt

Textual 输入栏采用“清输入优先，再中断”的语义：

- 输入栏有未提交草稿时，Ctrl+C 清空草稿，不影响 active run。
- 输入栏为空且当前有 active invocation 时，Ctrl+C 发送 `RunSession.interrupt("user_stop")`。
- 再次 Ctrl+C 或 interrupt 超时后的 force-stop 行为沿用现有 active-turn interrupt 设计。
- waiting approval prompt 不把 Ctrl+C 解释成 run interrupt；它只退出或取消当前本地审批交互，run 保持 `WAITING_APPROVAL`。

这一点延续 `Interrupt` 的领域定义：用户 stop 是取消当前 in-flight work，不是 pause，也不是把 pending 文本注入当前请求。

## Approval 与 WaitingToolResult

当 run 进入 `WAITING_APPROVAL`，输入栏切到 approval mode。审批优先于普通 prompt：

- approve / deny / cancel 等 approval action 先被处理。
- 普通文本不发送给模型。
- 已有 `QueuedFollowUp` 保留，状态栏继续显示。
- approval resolution 和 resume 保持两步：CLI 先调用 `approve` / `deny`，再显式创建 resume session 并挂好 listeners。

当 run 进入 `WAITING_TOOL_RESULT`，workbench 展示等待状态并保留 pending；普通文本不能绕过外部工具结果等待。未来若要支持 abandon-wait，需要单独设计能产生模型可见 tool observation 的控制路径。

## 内部架构

建议在 `packages/knuth-cli/src/knuth_cli/async_workbench/` 下新增 Textual 实现：

```text
async_workbench/
  app.py          # Textual App、布局、key bindings
  controller.py   # run lifecycle、pending follow-up、command routing
  input_events.py # WorkbenchInputEvent 类型
  usage.py        # UsageSnapshot 聚合
  views.py        # chat/status/pending/usage 格式化
```

`AsyncCLIWorkbenchController` 负责唯一 live run 的状态机：

```text
idle
running(run_id, session)
waiting_approval(run_id)
waiting_tool_result(run_id)
settled(run_id)
```

控制器接收 `WorkbenchInputEvent`，而不是让 Textual widget 直接调用 runtime。它拥有：

- current run id
- active `RunSession | None`
- pending follow-up buffer
- usage snapshot
- command catalog view
- renderer/listener instances

runtime event 渲染继续通过 `RuntimeEventListener`。现有 `EventRenderer` 可以被拆出 terminal-agnostic formatting 层，Textual 版本把 assistant/tool/approval output 写入 chat stream widget，而不是直接操作 Rich console live rendering。

## 与现有阻塞 REPL 的关系

TTY 交互默认替换为 Textual `AsyncCLIWorkbench`。旧阻塞 REPL 不再作为 TTY 的产品路径保留。

但非 TTY / 管道输入保留顺序兼容路径：

- `echo "hello" | knuth run` 等脚本行为不要求 Textual。
- 现有 `StreamInput` 相关测试可继续覆盖非交互路径。
- Textual workbench 需要自己的 unit tests 和 Textual `run_test` 测试。

如果 Textual 初始化失败，CLI 应明确报错并提示非 TTY 兼容路径，而不是静默回退到旧 TTY REPL；静默回退会让用户以为异步输入可用但实际不可用。

## 测试计划

Core/command tests：

- `/pending` 出现在 builtin catalog、help 和 completion 中。
- skill command 在 active invocation 期间编译后进入 pending，而不是立即执行。
- unknown slash 在 active invocation 期间作为普通 pending 文本。

Controller tests：

- running 状态提交多段普通文本，pending 用空行合并。
- active invocation 成功结束后自动 `continue_run` 一次并清空 pending。
- active invocation 进入 `WAITING_APPROVAL` / `WAITING_TOOL_RESULT` 时 pending 保留不发送。
- `/pending` 和 `/pending clear` 是 immediate host command。
- `/new`、`/clear`、`/resume`、`/exit` 在 active/pending 状态被拦截。
- Ctrl+C：输入栏有草稿时只清草稿；无草稿且 running 时 interrupt session。

Usage tests：

- `/usage` 默认 current live run。
- 已完成 `model.completed` usage 被聚合。
- active streaming 但 final usage 未到时显示 unfinalized，不估算 token。
- 指定 run id 时仍可从 durable events 聚合历史 usage。

Textual tests：

- app mount 后存在 chat stream、input bar、status bar。
- 运行中提交输入不会破坏正在渲染的 assistant/tool 输出。
- pending 摘要出现在状态栏。
- approval mode 下普通文本不进入模型 path。
- 退出时 transcript 被保留到终端输出路径（可用 adapter/formatter 测试）。

Compatibility tests：

- 非 TTY `StreamInput` 顺序路径仍可运行。
- 现有 PTY Ctrl+C interrupt 语义迁移到 Textual driver 后仍成立。
- `/usage` 旧行为在无 live run 时保持兼容。

## 开放问题

- 是否需要 `/exit --force` 或 `/detach` 来主动离开 live run？首版不做。
- 是否要把 usage 聚合提升到 runtime read API？首版先由 CLI live controller 聚合。
- 是否要支持多个后台 live run？首版单 live run；多 live run 需要 live-run lease、run selector、per-run pending queue 和输出复用设计。

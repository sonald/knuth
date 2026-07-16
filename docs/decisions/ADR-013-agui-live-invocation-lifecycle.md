# ADR-013: AG-UI live invocation 与 SSE 生命周期解耦

## 状态
Accepted

取代 ADR-006。

## 日期
2026-07-13

## 背景

ADR-006 选择“一条 SSE 连接驱动一个 run”，因此断线会取消 invocation，UI 停止也被映射
成可恢复的 `/pause`。实际桌面应用需要在切换会话、刷新或短暂断线后继续观察同一个 live
invocation；ADR-007 也已经明确 passive disconnect 不是 interrupt，用户 stop 不是 pause。

同时，Electron/Next.js app 已使用本地 `knuth-im` sidecar，host 可以拥有进程内 live
session 管理，而不把 HTTP/SSE 语义泄漏进 runtime。

## 决策

- `knuth-agui` 仍是 transport：接收已构造的 `AgentRuntime`，不决定模型、server tools、
  prompt 或 policy。
- AG-UI `threadId` 仍等于 durable `run_id`，入口继续校验 canonical id。
- host/transport live manager 持有 active `RunSession`；`AgentRuntime` 不维护全局 live-session
  registry。
- SSE response 只是 listener 订阅。客户端断开时移除订阅，不退出或取消 `RunSession`。
- 再次打开同一 run 时，优先附着到 live invocation；没有 live invocation 时按 durable 状态
  恢复 approval、external tool wait、pause 或普通对话。
- client-tool 等待请求通过 `GET /threads/{thread_id}/tool-requests` 从 ledger 投影恢复；live
  `knuth.tool_result_required` 只是低延迟通知，不是恢复依据。
- `POST /stop` 表示用户停止 active work：live manager 调用 `RunSession.interrupt`，runtime
  在 safe point 写入 `INTERRUPTED` 语义。
- `POST /pause` 由 live manager 调用 `RunSession.request_pause`，立即返回
  `pause_requested`；真正的 `run.paused` 只在 loop 安全点写入。没有 live invocation 时不按
  `run_id` 直接改 ledger（已经 `PAUSED` 可幂等返回，其余状态返回 409）。
- approval 和 client-tool result 仍先落库解决控制点，再由前端打开/附着 `/agent` 流继续。
- client-tool result 提交响应不确定时，前端先重查 pending request：仍存在则重试同一结果，
  已消失则直接继续 `/agent`，不能把传输失败伪造成工具失败。
- AG-UI client tools 继续由 host 注册同一个 `AGUIClientToolProvider` 到 runtime registry；
  transport 只登记请求中的 tool schema。

## 后果

- 切换会话、刷新和短暂网络断开不会误停正在运行的 agent。
- live session 仍是进程内能力；进程重启后的 RUNNING recovery 依赖 durable recovery，而不是
  假装重新附着。
- `/stop`、`/pause`、SSE disconnect 三种行为具有不同且可测试的领域语义。
- approval card 与 client-tool request 都能在切换会话或 sidecar 重启后从 durable state 恢复。
- 不引入 daemon、跨进程 session manager 或新 durable session 实体；出现真实需求时再设计。

## 被拒绝的方案

### 继续让 SSE 拥有 invocation

拒绝。UI 切换或网络抖动会变成运行时控制，无法区分订阅生命周期和工作生命周期。

### 把 live session registry 放进 AgentRuntime

拒绝。active session 路由是 host/transport 责任，放进 runtime 会让所有 host 背上 Web/桌面
应用才需要的进程内管理语义。

### 用 `/pause` 实现停止按钮

拒绝。pause 意味着恢复同一未完成工作，stop 意味着放弃本次 active work；二者不可互换。

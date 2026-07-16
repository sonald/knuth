# knuth-agui

把已经构造好的 Knuth `AgentRuntime` 适配成 AG-UI/HTTP/SSE。该包不构造 runtime，
不选择工具、prompt 或 policy；这些由 `knuth-im` 等 host 决定。

## 数据流

```text
AgentRuntime
  -> RuntimeEventListener
  -> 非阻塞 live fan-out
  -> durable cursor replay + live tail
  -> AGUITranslator / canonical snapshot
  -> ag-ui-protocol EventEncoder
  -> FastAPI StreamingResponse
```

## 端点

- `POST /agent`：AG-UI SSE；`threadId == run_id`。`forwardedProps.knuthMode` 为
  `invoke` 或 `attach`，`afterSeq` 是已投影的 durable cursor
- `GET /threads`：列出 runs
- `GET /threads/{threadId}/history`：从固定 durable watermark 重建消息快照，并返回 `lastSeq`
- `GET /threads/{threadId}/messages`：history 别名
- `GET /threads/{threadId}/approvals`：待审批项
- `GET /threads/{threadId}/tool-requests`：从 ledger 恢复待完成的 client-tool 请求
- `POST /stop`：中断 live active work
- `POST /pause`：请求 live invocation 在下一安全点进入可恢复暂停
- `POST /approve`：幂等解决审批；冲突决定返回 409，调用方随后打开/附着 `/agent`
- `POST /tool_result`：幂等记录 client-tool result；冲突 payload 返回 409，调用方随后继续 `/agent`
- `GET /threads/{threadId}/events`：分页读取 raw durable events，返回 `hasMore/throughSeq`
- `GET /threads/{threadId}/events/stream`：attach-first raw replay + live tail

SSE 断开只取消订阅，不终止 live invocation。生命周期语义见
[ADR-013](../../docs/decisions/ADR-013-agui-live-invocation-lifecycle.md)；cursor、反压与 attach
语义见 [ADR-016](../../docs/decisions/ADR-016-durable-event-feed-and-live-reattach.md)。
FastAPI lifespan 同时持有 `AgentRuntime.host_lifespan()`，因此 skill watcher 是进程级服务，
不会随每个 SSE invocation 重复启动。

普通浏览器订阅不会反压 agent。subscriber 队列满时只关闭该连接，产品流发送
`knuth.subscription_overflow {afterSeq}`，前端按 cursor 自动 attach；durable event 不丢，
transient delta 仍是 best effort。`RUNNING` 且本进程没有 live session 时 attach 返回 409，
不会在缺少 lease/fencing 时自动恢复。
live 连接会把 transient `model.tool_call.*` 增量转成 AG-UI tool call 参数流；如果 provider
不提供增量、连接中途丢失或正在 replay，则由 durable `tool.batch_planned` 输出完整调用，
同一连接不会重复投影两份工具卡片。

`threadId` / `runId` 进入 durable state 前必须匹配 `run_[A-Za-z0-9_-]{1,80}`。
AG-UI client tools 通过 host 注册的 `AGUIClientToolProvider` 按 run 隔离；每次新 invocation
用请求中的完整 `tools` 集合替换该 run 当前 catalog，附着 live stream 不修改 catalog。实时
`knuth.tool_result_required` 只负责唤醒前端；刷新、切换会话或进程重启后以前述只读端点为准。
client tool 默认属于 unknown/untrusted binding，先产生 durable approval；批准并显式继续
`/agent` 后才进入 `WAITING_TOOL_RESULT`。Web resolution 固定记录 actor `web:user`。
固定能力 `present_ui` 是例外：host policy 只允许其经过 schema 验证的声明式 v1 payload，
不需要先显示审批卡，但仍等待真实用户交互结果。

`POST /approve` 普通请求固定记录 `web:user`。Electron sidecar 另用不暴露给 renderer 的
`X-Knuth-Native-Approval-Token` 认证 `native:user`；request body 不能选择 actor。两者都只
解决 durable approval，不隐式打开 `/agent`；相同决定重试返回首个结果，冲突决定返回 409。

若 host 安装 foreground delegate supervisor，pending `delegate` 仍出现在
`GET /threads/{threadId}/tool-requests`。客户端用 parent `runId + toolCallId` 调用
`POST /delegate`；服务端忽略客户端提供的 prompt/child/result 字段，重新读取 ledger 后创建
或附着唯一 child Run。响应 `resolved` 只表示 parent tool result 已落库，客户端仍需显式
调用 `/agent` resume；`blocked` 表示 child 停在需要另行处理的 durable 控制点。
`GET /threads` 只返回 root runs，并按 parent provenance 递归嵌入 `children`。对等待中的
parent 调用 `/stop` 时，若它没有 active session，host 会把停止路由到当前最深 active child；
普通连接断开仍不停止任何 child。

## `present_ui` v1

参数固定为：

```json
{
  "schema_version": 1,
  "title": "Choose a path",
  "components": [
    {"type": "markdown", "markdown": "Review the options."},
    {"type": "action", "action_id": "continue", "label": "Continue"}
  ]
}
```

`components` 为 1～24 个扁平组件，支持 `text`、`markdown`、`card`、`table`、`form`、
`action` 和当前 run 的 `artifact` 引用；必须至少有一个 `form` 或 `action`。schema 对字段
长度、表格行列、表单字段和 identifier 都有上限，完整 canonical args 另有 64 KiB 限制，
renderer 再做同等验证。v1 不接受任意 HTML/JS、组件 import 或外部副作用声明。

交互结果只有两种：

```json
{"kind": "action", "action_id": "continue"}
{"kind": "form_submit", "form_id": "settings", "values": {"mode": "safe"}}
```

pending UI 与其他 client tool 一样从 `/threads/{threadId}/tool-requests` 恢复，不依赖
transient CUSTOM event。

## 测试

```bash
uv run python -m unittest tests.test_agui_client_tools tests.test_agui_spike tests.test_agui_live
```

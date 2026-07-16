# knuth-agui

把已经构造好的 Knuth `AgentRuntime` 适配成 AG-UI/HTTP/SSE。该包不构造 runtime，
不选择工具、prompt 或 policy；这些由 `knuth-im` 等 host 决定。

## 数据流

```text
AgentRuntime
  -> RuntimeEventListener
  -> AGUITranslator
  -> ag-ui-protocol EventEncoder
  -> FastAPI StreamingResponse
```

## 端点

- `POST /agent`：AG-UI SSE；`threadId == run_id`
- `GET /threads`：列出 runs
- `GET /threads/{threadId}/history`：从 ledger 重建消息快照
- `GET /threads/{threadId}/messages`：history 别名
- `GET /threads/{threadId}/approvals`：待审批项
- `GET /threads/{threadId}/tool-requests`：从 ledger 恢复待完成的 client-tool 请求
- `POST /stop`：中断 live active work
- `POST /pause`：请求 live invocation 在下一安全点进入可恢复暂停
- `POST /approve`：幂等解决审批；冲突决定返回 409，调用方随后打开/附着 `/agent`
- `POST /tool_result`：幂等记录 client-tool result；冲突 payload 返回 409，调用方随后继续 `/agent`

SSE 断开只取消订阅，不终止 live invocation。生命周期语义见
[ADR-013](../../docs/decisions/ADR-013-agui-live-invocation-lifecycle.md)。

`threadId` / `runId` 进入 durable state 前必须匹配 `run_[A-Za-z0-9_-]{1,80}`。
AG-UI client tools 通过 host 注册的 `AGUIClientToolProvider` 按 run 隔离；每次新 invocation
用请求中的完整 `tools` 集合替换该 run 当前 catalog，附着 live stream 不修改 catalog。实时
`knuth.tool_result_required` 只负责唤醒前端；刷新、切换会话或进程重启后以前述只读端点为准。
client tool 默认属于 unknown/untrusted binding，先产生 durable approval；批准并显式继续
`/agent` 后才进入 `WAITING_TOOL_RESULT`。Web resolution 固定记录 actor `web:user`。

## 测试

```bash
uv run python -m unittest tests.test_agui_client_tools tests.test_agui_spike tests.test_agui_live
```

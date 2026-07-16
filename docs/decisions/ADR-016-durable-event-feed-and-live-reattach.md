# ADR-016：Durable 事件游标、非阻塞订阅与 live reattach

## 状态

Accepted

## 日期

2026-07-16

## 背景

ADR-004 建立了 observation-only listener，ADR-013 又把 SSE 连接与 live invocation 生命周期
解耦，但两者仍未解决两个产品级问题：

1. history 与 live tail 分别读取时存在竞态，切换会话或断线重连可能漏掉 durable event；
2. AG-UI fan-out 对每个浏览器使用 awaited send，慢客户端最终能够反压 agent loop。

同时，活跃 run 会持续追加事件。若分页查询每页都追逐最新尾部，历史读取可能永远无法结束。
token、reasoning 和 tool-argument delta 又是 transient，不能假装通过 durable replay 精确恢复。

## 决策

### 1. 公共 durable 查询使用固定 watermark

`AgentRuntime.events` 返回 `EventPage`：

```text
events(
  run_id,
  after_seq = 0,
  through_seq = null,
  limit = 200,
) -> EventPage(events, last_seq, has_more, through_seq)
```

第一次未传 `through_seq` 时，以当时 run 的 `last_seq` 作为 watermark。后续分页必须回传同一
watermark，只读取 `after_seq < seq <= through_seq`。实现用 `limit + 1` 判断 `has_more`，单页
上限为 1000。未来 cursor、负数 cursor、`after_seq > through_seq` 都 fail fast。

`EventPage` 暂时保留 sequence 行为，方便现有只读 CLI 逐步迁移；需要完整历史的新代码必须
显式分页，不能依赖默认 200 条恰好够用。

### 2. 产品流和 debug 流共用 attach-first feed

`knuth-agui` 只保留一套 `stream_event_feed` 算法：

1. host 先为 live run 增加 subscriber；
2. cursor 查询捕获固定 watermark，并分页 replay；
3. replay 完成后丢弃 live queue 中 `seq <= watermark` 的 durable 重复项；
4. 继续投递 `seq > watermark` 的 durable event 与当前连接可见的 transient event；
5. 断开时只移除 subscriber，不 pause、不 interrupt run。

raw debug SSE 和产品 AG-UI SSE 都建立在该 feed 上，不再各自实现 history/live 拼接。
`replay_complete`、`subscription_overflow`、`live_complete` 是 transport control frame，不写入
runtime event log。

### 3. 浏览器 subscriber 必须非阻塞

每个 subscriber 使用 bounded queue，fan-out 通过 `send_nowait` 投递：

- 队列满时只关闭该 subscriber，原因记为进程内 `overflow`；
- run、其他 subscriber 和 runtime listener 继续工作；
- 已经入队的事件先排空，再发送最后已交付 durable cursor；
- 产品流用 `knuth.subscription_overflow {afterSeq}` 通知前端立即按 cursor reattach；
- debug viewer 使用相同 cursor 自动重连。

ADR-004 的通用 listener 默认 `BLOCK` 仍可用于调用方明确选择的本地 renderer 或可靠 sink，
但它不再代表浏览器 delivery policy。AG-UI fan-out 和遗留 `SSEBridgeListener` 必须选择非阻塞
策略。普通 UI 不是 required audit sink。

### 4. attach 是观察意图，不是 resume

`POST /agent` 通过 AG-UI `forwardedProps` 区分：

- `knuthMode=invoke`：按 durable 状态执行 start、continue 或 resume；
- `knuthMode=attach`：只观察现有 run，不创建 `RunSession`，不替换 client-tool catalog；
- `afterSeq`：调用方已经稳定投影的 durable cursor。

invoke 未显式传 cursor 时，以 invocation 建立前的当前 `last_seq` 为起点，避免 continuation
重复 replay 旧 turn。attach 到当前进程的 live run 时执行 replay+tail；terminal/waiting run
执行 replay 后关闭。若 durable 状态是 `RUNNING` 但当前进程没有 live session，返回 409，
不得在没有 lease/fencing 的情况下自动 recovery 或启动第二个 invocation。

### 5. canonical completion 负责 UI 收敛

`GET /threads/{id}/history` 返回与消息快照一致的 `lastSeq`。IM 先加载该快照，再用同一 cursor
attach，因此两步之间新增的 durable event 会进入 replay。

subscriber 为每个已入队 delivery 分配仅限进程内的递增 ordinal。产品 attach 在 replay 期间
排队的 transient delta 可以丢弃，durable event 仍按 `seq` 补齐；ordinal 不持久化、不进入
领域模型，也不承诺跨进程含义。`model.completed` 能在 provider 没有发送 content delta 时
合成完整文本；reattach 还会在 replay watermark 和后续 canonical completion 上发送消息
快照，使丢失 partial delta 的 UI 最终收敛到 durable conversation。

### 6. 前端只允许当前订阅更新状态

IM 为 SSE 使用单调 generation。切换 thread、新建会话或 stop 会使旧 generation 失效；旧
请求迟到的 event、catch 或 finally 不得清空新连接的 `running`、`abortRef` 或 timeline。
thread history 加载同样使用 selection generation，后完成的旧请求不能覆盖当前会话。

## 后果

- 慢浏览器不会降低 agent loop 吞吐；容量不足只使自己的订阅重连。
- 任意 durable cursor 都能无缝 replay；活跃 run 的历史分页在初始 watermark 有界结束。
- RUNNING thread 切回后自动附着当前 live invocation，不会误 resume 或改变工具集合。
- transient delta 仍是 best effort；正确性依赖 durable canonical completion，而不是 token replay。
- live registry、delivery ordinal 和 SSE queue 仍是进程内资源；本 ADR 不提供跨进程接管。

## 被拒绝的方案

### 让每个 SSE listener 使用 BLOCK

拒绝。浏览器或网络速度会成为 agent 执行速度的一部分，一个无人读取的连接即可阻塞 run。

### 先读 history，再 attach live

拒绝。两步之间提交的 durable event 没有任何来源负责投递，会形成永久缺口。

### 持久化 token delta 以实现精确续流

拒绝。它显著放大 ledger、恢复和兼容成本，而产品正确性只需要 canonical completion 收敛。

### 把 attach 继续复用成 `messages=[]` 的隐式 resume

拒绝。观察与控制意图混在一个参数组合中，会让切换会话意外推进 run 或替换 client tools。

### RUNNING 且无本地 live session 时自动恢复

拒绝。没有 lease/fencing 无法证明另一个进程未在执行，自动恢复可能产生重复外部副作用。

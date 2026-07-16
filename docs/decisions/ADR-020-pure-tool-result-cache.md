# ADR-020：Pure tool result cache 与 durable 命中语义

## 状态

Accepted

## 日期

2026-07-16

## 背景

早期 `ToolManifest.cacheable` 只是没有消费者的布尔字段，且 `read_file`、glob、grep 被错误
标记为可缓存。这些工具会随 workspace 内容、mtime、ignore 配置和外部进程变化，args-only
key 会返回过期结果。`parallelable` 同样没有 scheduler 消费，却形成了公共并发保证。

RLM 的 `rlm_query` 提供了第一个真实候选：

- 无副作用；
- 当前 run 的 artifact 是 immutable-by-contract 的已提交输入；
- provider 能验证实际 bytes 与 SHA-256；
- 完整结果不超过 12 KiB；
- 不返回 artifact 引用。

缓存只能是性能优化。历史 replay 必须只依赖 durable tool completion；缓存删除、损坏或不可用
不能改变 run 的正确性，也不能被用来伪装外部写的 exactly-once。

## 决策

### 1. 先删除虚假声明

删除 `read_file`、glob、grep 的 `cacheable=True`。删除整个 `parallelable` manifest 字段，直到
真实 scheduler 和并发语义存在。

保留 `cacheable`，但它现在只表示 provider 愿意参与缓存；它不是充分条件，也不是权限事实。
第一版唯一设置 `cacheable=True` 的生产工具是 `rlm_query`。

### 2. Broker 是唯一缓存顺序边界

正常顺序保持为：

```text
schema validation
    ↓
host policy / approval
    ↓
execution-time hard deny
    ↓
cache lookup
    ↓ miss
provider execute
    ↓
successful small result cache put
```

`ToolBroker.execute()` 只在以下条件全部满足时计算 cache key：

- host 冻结到 invocation 的 effect 是 `PURE`；
- frozen manifest effect 也是 `PURE`；
- frozen manifest `cacheable=True`；
- invocation 有 proposal 时 durable 冻结的 policy digest；
- trusted provider 实现 `cache_descriptor()`；
- host 安装了 result cache。

unknown/untrusted binding 的 host effect 不会是 `PURE`，因此不能靠 manifest 自报进入缓存。
approval 与 hard deny 在 broker cache 之前完成；hard deny 变化可以阻止任何 cache hit。

### 3. key 由 Broker 与 provider 共同形成

provider 只返回 Broker 无法推导的两个事实：

- `scope`；
- `dependency_fingerprint`。

Broker 生成 SHA-256 key，输入固定包含：

- key schema version；
- frozen tool binding digest；
- canonical JSON args；
- provider scope；
- provider dependency fingerprint；
- durable policy digest。

`rlm_query` 的 scope 是当前 run，dependency fingerprint 是经过实际 bytes 重新计算并与 manifest
核对后的 artifact SHA-256。这样不同 run、不同 policy、不同工具 revision、不同参数或不同
artifact 内容都不会共享结果；artifact 被外部篡改时 descriptor 返回 disabled/miss，随后
provider 正常执行并返回完整性错误，而不是返回旧 cache entry。

provider descriptor 异常、cache get/put 异常统一按 miss 处理。无法可靠生成 key 就不缓存，
不能降级为 args-only key。

### 4. 只缓存小型成功值

cache entry 只保存普通 `ToolResult`，并必须满足：

- status 为 success；
- 没有 artifact ids；
- 序列化后不超过 64 KiB。

failed、denied、approval、unknown、interrupted、external-result wait 和 artifact-heavy result
都不缓存。缓存不复制或复用 `(run_id, artifact_id)` 引用。

cache hit 返回同一 canonical `ToolResult`，runtime 仍按正常路径写：

- `tool.invocation_started`；
- `tool.invocation_completed`；
- `outcome="succeeded"`；
- `tool_status="cache_hit"`；
- 普通 batch close 与后续 model turn。

不增加 `CacheHit` event。replay 只依赖 completion 中的 observation；即使 cache table 已删除，
历史仍完整。

### 5. Memory 与 SQLite adapter

已有两个真实实现，因此抽出最小 `ToolResultCache` protocol：

- `MemoryToolResultCache`：默认最多 256 项的进程内 LRU，读写 deep copy；
- `SQLiteToolResultCache`：默认最多 2048 项，与 runtime ledger 使用同一个 SQLite 文件但独立
  `tool_result_cache` 表，按 last access 淘汰。

SQLite cache table 不是 ledger aggregate、runtime event 或 refold 输入。整表删除是安全回滚；
JSON 损坏或 schema 不可解析时删除该行并返回 miss。cache 写入不与 tool completion 做跨表原子
事务，因为 miss 后重新执行 pure tool 仍然正确。

Memory runtime 默认安装 memory cache；SQLite runtime 默认安装 persistent cache。显式传入
自定义 `ToolBroker` 时，只在它没有 cache adapter 的情况下补 memory cache，不覆盖 host 选择。

### 6. Durable policy scope

`ToolInvocation` projection 增加可选 `policy_digest`，由既有 `tool.proposed` event refold 得到。
这不是新 event 或授权来源，只让执行时 cache key 能使用当时冻结的 proposal policy scope。
旧 invocation 没有该字段时直接禁用缓存。

## 后果

- 第一个缓存消费者是有真实内容 fingerprint 的 pure tool，而不是 mutable workspace 读取。
- cache 命中仍是完整可审计的 durable tool result，不依赖 cache entry 存续。
- 删除 cache、进程重启、SQLite 行损坏只影响性能。
- cache 不解决 external write 幂等，也不改变 UNKNOWN/crash recovery。
- 若未来增加第二个工具，provider 必须证明完整依赖、scope 和结果可见性；不能只打开 manifest
  布尔值。

## 验收

- 同一 run、binding、args、policy 和 artifact 内容的第二次 `rlm_query` 写
  `tool_status=cache_hit`；
- canonical args 的对象字段顺序不影响 key；
- policy digest、binding revision、run scope或 artifact SHA 改变时 miss；
- artifact 损坏时不返回旧 entry；
- failed/artifact-heavy/大结果不写 cache；
- Memory cache 有界且返回独立副本；
- SQLite cache 可跨 runtime 重启命中，损坏行自动删除并 miss；
- 删除整个 cache table/row 不影响 durable replay。

## 被拒绝的方案

### args-only cache

拒绝。无法覆盖 workspace、artifact、tenant、policy 和 provider revision。

### 缓存 read_file/glob/grep

拒绝。当前没有稳定、廉价且完整的 workspace fingerprint。

### 新增 CacheHit runtime event

拒绝。普通 completion 已能表达命中，新增 event 会让 replay 错误依赖易失 cache。

### 用 cache 保护外部写重试

拒绝。cache 不是幂等协议；外部写继续依赖 tool-call identity、显式 provider 幂等合约和
UNKNOWN 人工恢复。

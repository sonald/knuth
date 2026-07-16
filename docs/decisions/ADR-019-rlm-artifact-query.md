# ADR-019：RLM 长上下文 artifact、查询与前台递归

## 状态

Accepted

## 日期

2026-07-16

## 背景

Knuth 已有 run-scoped ArtifactStore、动态 skills 和 ADR-018 的有界前台 child Run。实现
RLM 时不需要再造 `RLMRun`、第二套模型 loop 或跨 Run 共享上下文仓库；真正缺少的是一个安全
闭环：

- 把很长的真实用户输入转成可恢复 artifact，而不是让模型把全文再复制进工具参数；
- 只向模型返回有界 slice/search 结果；
- 把小片段交给 bounded child Run 做聚焦分析；
- 在 parent 汇总结果；
- 对输入大小、读取范围、子调用与单次结果实施硬上限。

直接让 child 按 parent run id 读取 artifact 会引入跨 Run ACL、引用生命周期和缓存可见性问题。
让模型生成 Python/shell 探索上下文则会绕过普通 policy/approval，也没有 workflow 级 sandbox。

## 决策

### 1. RLM 仍由普通 Run 表达

RLM 是一个内置 skill 加两个普通工具：

- `rlm_capture`；
- `rlm_query`。

递归推理复用 `delegate` 创建的 child Runs。parent、child、工具调用、artifact 引用和最终回答
继续写入既有 ledger/event model；不增加 `RLMRun`、RLM session 或递归调用表。

内置 `rlm` skill 作为最低优先级的 `SkillSource.BUILTIN` root 安装。project/user/host root
仍按既有优先级覆盖同名 skill；它们只能改变指导文本，不能改变工具 policy、artifact ACL 或
delegate 配额。内置 skill 文件随 `knuth-runtime` wheel 打包，并进入同一个 catalog digest
与当前轮 skill reminder。

### 2. capture 只读取最新 durable 用户消息

`rlm_capture` 不接受正文参数。它读取当前 run 最新的 `user.message` durable event，因此不会
误捕获由 skill reminder/middleware 插入的 model-facing user message，也不要求模型重复长
文本。

capture：

- 最大接受 4 MiB UTF-8 文本；
- 通过既有 artifact sink 写入 `kind=rlm_context` 的 `.txt` artifact；
- 写入前沿用 ArtifactStore secret redaction；
- 返回 `artifact_id`、SHA-256、字节数和源 event seq；
- 把 artifact id 放入普通 tool completion 的 `raw_artifacts`，由既有
  pending-to-committed 顺序保证 crash 安全。

它只写 run 内部 artifact，不写 workspace 或外部系统。宿主 policy 以精确 provider identity
允许这项低风险本地写；manifest 自身仍不是授权事实。

### 3. query 只读当前 Run 的已提交 RLM artifact

`rlm_query` 必须同时满足：

- artifact 属于当前 run；
- manifest state 已 committed；
- kind 为 `rlm_context`；
- 大小不超过 capture 上限；
- 实际 bytes、长度和 SHA-256 与 manifest 一致；
- 内容是 UTF-8。

第一版只提供两个操作：

- `slice`：按 byte offset 读取，单次完整 observation 不超过 12 KiB；
- `search`：大小写可选的 literal search，query 最长 256 字符，最多返回 20 个匹配，每行和
  完整 observation 都有上限。

不提供 regex、任意代码、shell、Python 或整份 artifact 回填上下文。literal search 可以扫描
最多 4 MiB 的内部文本，但只返回有界 evidence。artifact 缺失、pending、损坏或类型不符都
返回普通失败 observation，不扩大读取范围。

### 4. 递归只传有界片段

内置 skill 指导 parent：

1. capture 最新用户消息；
2. search/slice 定位 evidence；
3. `delegate` 可用时，只把聚焦问题和有界 excerpt 放入 child prompt；
4. child 通过 ADR-018 的深度、总数、`max_turns` 和只读 catalog 执行；
5. parent 汇总 child observation。

child 不直接读取 parent artifact，也不获得 source run id 参数。这样第一版不需要跨 Run
artifact ACL、复制协议或 shared artifact owner。若 host 没有安装 delegate，当前 Run 仍可
直接分析 bounded excerpts。

中间 child 的大工具输出继续使用普通 ArtifactStore/condensation；RLM 不建立自己的存储层。

### 5. 明确限制

当前硬限制覆盖：

- capture bytes；
- query 参数、范围和 observation；
- delegate recursion depth；
- root child 数；
- per-child `max_turns`。

当前不把总 token/cost 声称为硬预算，因为 provider usage 尚未形成跨 Run、可去重的 durable
tree fold。它只能作为 telemetry。

当前不运行模型生成的探索程序。只有 workflow runner 具备真实 sandbox、资源限制和 crash
语义后，才能讨论 code-driven RLM。

## 后果

- 长文本从第二轮开始可由 artifact 查询代替整段复制和盲目递归。
- 每个 child prompt 保持有界，child 不获得跨 Run 存储能力。
- `rlm_query` 是 pure cache 的合适首个消费者：其依赖可由 binding、canonical args、run
  scope 和 artifact SHA-256 完整 fingerprint；缓存语义另由独立 ADR 定义。
- 第一轮模型仍会看到原始用户输入。若未来需要在模型请求前自动 offload，必须单独设计
  user-message artifact 引用与 model projection，不能偷偷改写 durable user history。

## 验收

- 默认 runtime 能列出 built-in `rlm` skill 与两个 RLM tools；
- capture 获取最后一个真实 `user.message`，不捕获 skill reminder；
- capture artifact 在 completion 前被标记 committed，重启后仍可查询；
- query 拒绝非本 run、非 RLM、pending、损坏和非 UTF-8 artifact；
- slice/search 的完整 observation 不超过 12 KiB；
- RLM 端到端能把命中片段交给 bounded child，并由 parent 完成最终汇总；
- wheel 包含内置 `SKILL.md`。

## 被拒绝的方案

### 新增 RLMRun 或 RLM runtime

拒绝。Run、tool call、ArtifactStore 和 child provenance 已覆盖 durable identity 与恢复。

### 让 child 直接读取 parent artifact

拒绝。第一版会无必要地引入跨 Run ACL、owner 和引用生命周期。

### 把全文作为 rlm_capture 参数

拒绝。会让模型重复生成长输入，增加 token、provider payload 和参数持久化成本。

### 让模型生成 Python/shell 搜索程序

拒绝。当前没有 workflow 级 sandbox，普通执行工具也不能绕过 policy/approval。

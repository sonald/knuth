# ADR-015：宿主拥有工具策略、Auto Mode 与审批 actor

## 状态

Accepted

## 日期

2026-07-16

## 背景

ADR-005 已确定访问控制属于 `PolicyEngine`，ADR-014 又把模型轮次所见工具绑定到不可变
`ToolBinding`。但原实现仍把 provider manifest 的 `effect/risk` 当作安全事实：provider 同时
描述工具、执行工具，还能通过自报低风险获得放行。动态 provider、client tool、skill 和未来
subagent 因而可以把描述权变成授权权。

另一个问题是 CLI 与 IM 的“always/approve all”由界面记住工具名，随后逐个调用人工审批
接口。该行为既没有可信策略输入，也会越过 explicit-ask 规则；它不是 Auto Mode，只是 UI
自动点击。

审批还可能由 Web、CLI 和系统原生界面并发处理。旧 API 虽有 first-writer-wins 幂等语义，
但生产 adapter 没有写入 `resolved_by`，无法审计最终决定来自哪个主体。

## 决策

### 1. 三类事实分离

- 模型可见 spec 只包含名称、说明与参数 schema；
- `ToolBinding` 冻结 provider identity、revision、executor 与完整 manifest digest；
- 权限事实由宿主安装的精确 policy rule 提供。

可信 rule 以 `provider_identity + tool_name` 精确匹配。`tool_provider_identity(provider)` 是
registry 与宿主共同使用的唯一 identity 生成函数。provider manifest 中的 `effect/risk` 仍可
作为工具元数据保留，但不再是默认 `PolicyEngine` 的授权输入。

没有可信 rule 的 binding 默认 `REQUIRES_APPROVAL`，并以 `DANGEROUS/HIGH` 做保守冻结。
`ToolBroker` 在未注入 policy 时也使用该 ASK 默认值；`AllowAllPolicy` 只保留为宿主明确选择的
测试或不受限场景，不再是隐式默认。

### 2. proposal 持久化完整决策审计

每个 `tool.proposed` 持久化：

- 最终 decision；
- `decision_source` 与 `decision_reason`；
- 宿主策略输出的冻结 `effect/risk`；
- `policy_digest`；
- 本次模型轮次的 `binding_digest`。

reducer 校验 proposal 的 binding digest 与 planned invocation 一致。crash/interrupt recovery 只
使用这些冻结事实，不重新询问 provider。broker 在工具中断异常时判断 `UNKNOWN` 也读取
invocation 中冻结的 trusted effect，而不是退回 manifest 自报 effect。

### 3. 执行前只重查不可绕过的拒绝

已经 ALLOW 或经人工批准的 invocation 在产生副作用前仍要：

1. 解析到原 binding digest；
2. 重查当前 hard deny。

新 hard deny 命中时，不写 `tool.invocation_started`，直接以现有
`tool.invocation_completed(outcome=denied, tool_status=policy_changed)` 完成一个窄的合法状态
迁移，并附带当前 policy source/reason/digest 与模型可见 observation。hard-rule 状态不可读取
时 fail closed，run 进入 `PAUSED`。不新增通用 policy event envelope。

动态 `hard_deny_checker` 每次返回 `(reason | None, hard_rules_digest)`；即使当前未命中拒绝，
也必须给出非空 digest。runtime 将它与静态 policy digest 组合，因此 proposal 与执行时重查
都能标识实际读取到的 hard-rule 版本，而不是只记录 Python callback 是否存在。

### 4. Auto Mode 是宿主权限模式

`PolicyEngine(permission_mode="auto", auto_classifier=...)` 是 Auto Mode 的唯一入口。决策顺序
固定为：

```text
hard deny
  → explicit deny / explicit ask
  → trusted deterministic allow
  → 仅对 auto_eligible rule 调用 classifier
  → manual approval fallback
```

classifier 接收 `run_id`、冻结 binding、args 与当前组合 policy digest；宿主可按 `run_id`
补充用户目标和 trusted environment。classifier 超时、异常、拒绝或不确定都回退人工审批。
unknown binding 和 explicit ask 不进入 classifier。Auto Mode 不新增 `RunStatus`，也不产生伪造的人工 `approval.resolved`。项目 skill、
workflow 或 UI 不能自行开启；宿主必须从用户级或 managed 配置构造并注入 policy。

原 IM “Approve all”与 CLI `always` 自动点击路径删除。IM 的用户级设置或 CLI 显式
`--permission-mode auto` 可以开启真正的 Auto Mode；IM 使用已配置 workspace，CLI 使用当前
工作目录。当前 classifier 只自动允许 workspace 内明确标记为 `auto_eligible` 的文件修改，
其余调用仍提供逐次人工批准与拒绝。CLI 默认保持手动模式，且不从项目 `.env` 开启权限模式。

### 5. 审批 actor

`AgentRuntime.resolve_approval(approval_id, decision, actor=...)` 是带 actor 的公共控制入口；
`approve/deny` 保留为兼容便捷方法。生产 adapter 使用：

- Web：`web:user`；
- CLI：`cli:user`；
- 系统原生审批：预留 `native:user`；
- runtime 取消：`runtime:cancel`。

并发 resolution 继续 first-writer-wins。相同决定重试返回第一次结果，`resolved_by` 不被后续
调用覆盖；冲突决定返回 conflict。

### 6. Builder 注入

`build_sqlite_runtime` 与 `build_memory_runtime` 接受 `policy_engine`。若调用方已经提供完整
`tool_broker`，不得同时再传 `policy_engine`，避免同一个权限边界出现两个所有者。

## 后果

- 动态工具不能通过伪造 LOW/READ 自行获权；unknown client tool 首次调用会出现 durable
  approval。
- 同一 planned batch 的执行实现和权限分类均被冻结；provider/schema 更新不能静默扩大旧
  batch 权限。
- Auto Mode 的判断可审计，失败默认回到人工，而不是默认允许。
- 宿主新增受信 provider 时必须显式增加 `ToolPolicyRule` 并维护 `policy_version`；动态
  hard-rule adapter 还必须返回当前状态 digest。
- `AllowAllPolicy` 会明确表示宿主选择信任 provider manifest 的副作用分类，因此只适合测试或
  已知不受限环境。

## 未选择的方案

### 继续信任 manifest 的 effect/risk

拒绝。描述者可以给自己授权，动态工具边界形同虚设。

### 给每种工具新增 CapabilityProfile / ToolClassification 公共实体

拒绝。当前唯一需要持久化的是 proposal 的窄审计事实；增加通用能力模型没有第二个真实消费
者，违反 YAGNI。

### 新增 execution-time policy event

拒绝。现有 completion event 加上严格 reducer 条件即可表达“已批准但被新 hard deny 阻止”，
没有必要扩张 closed event vocabulary。

### 保留 UI 自动批准并标记为 Auto Mode

拒绝。它无法保证 hard deny/explicit ask 优先，也会把机器决定伪装成人工 actor。

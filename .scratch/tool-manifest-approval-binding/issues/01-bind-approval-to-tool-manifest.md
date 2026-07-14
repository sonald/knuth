# 审批是否需要绑定 ToolManifest 指纹

Status: needs-triage

## 问题

当前审批通过 `tool_call_id`、`args_hash`、`effect`、`risk` 和 execution mode 冻结工具调用，
但没有记录提案时 `ToolManifest` / provider 的版本或指纹。若工具实现跨进程或重启后发生
变化，审批与实际执行可能不是同一份 manifest。

## 当前边界

- builtin provider 漂移风险低；
- `AGUIClientToolProvider` 在同一进程中拒绝同名但不同 schema 的重复注册；
- 该保护不等于 durable approval binding，跨重启仍可能变化；
- 当前没有已知事故或发布兼容要求，不应预先增加 manifest version 实体。

## 触发实现的条件

出现可跨重启更新的第三方 provider，或审计要求必须证明“批准的 manifest 与执行的
manifest 相同”时，再设计最小的 stable fingerprint，并在 propose 时写入、execute 前校验。

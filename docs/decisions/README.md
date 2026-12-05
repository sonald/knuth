# 架构决策索引

本目录是历史决策记录（"为什么"），不是现行规范；现行行为以当前代码与测试为准。
Superseded ADR 只用于追溯原因。ADR 正文冻结不改，其中指向已删除文件的旧链接属于
历史内容。

| ADR | 状态 | 主题 | 当前替代关系 |
|---|---|---|---|
| ADR-002 | Accepted | 强类型事件语言 | 当前有效 |
| ADR-003 | Accepted | SystemPreamble 与 SystemSectionProvider | middleware 部分以 ADR-010 为准 |
| ADR-004 | Accepted | RuntimeControl、RunSession、观察与控制边界 | approval actor 以 ADR-015 为准；UI delivery 以 ADR-016 为准；hook 未实现 |
| ADR-005 | Accepted | 内置工具零路径策略 | policy 信任边界以 ADR-015 为准 |
| ADR-006 | Superseded | 早期 knuth-im / AG-UI transport | 由 ADR-013 取代 |
| ADR-007 | Accepted | interrupt、pause、cancel 与交互重入 | 当前有效 |
| ADR-008 | Accepted | 工具自有 observation condensation | 当前有效 |
| ADR-009 | Accepted | 独立文件系统 ArtifactStore | 当前有效 |
| ADR-010 | Accepted | MessageMiddleware projection events | 当前有效 |
| ADR-011 | Accepted | MessageProjectionCheckpoint | 当前有效 |
| ADR-012 | Accepted | AsyncCLIWorkbench 与交互命令 | 当前有效 |
| ADR-013 | Accepted | AG-UI live invocation 与 SSE 生命周期 | cursor replay、attach 与反压以 ADR-016 为准 |
| ADR-014 | Accepted | 模型轮次工具 binding 冻结 | 当前有效 |
| ADR-015 | Accepted | 宿主工具策略、Auto Mode 与审批 actor | 当前有效 |
| ADR-016 | Accepted | Durable 事件游标、非阻塞订阅与 live reattach | 当前有效 |
| ADR-017 | Accepted | 前台 delegate 与 child Run | 递归、配额与能力冻结以 ADR-018 为准 |
| ADR-018 | Accepted | 有界递归 delegate、child tree 与能力冻结 | 当前有效 |
| ADR-019 | Accepted | RLM 长上下文 artifact、查询与前台递归 | 当前有效 |
| ADR-020 | Accepted | Pure tool result cache 与 durable 命中语义 | 当前有效 |
| ADR-021 | Accepted | 宿主脚本 Workflow、能力沙箱与 keyed child Run | 当前有效 |

ADR-001 未在仓库历史中出现，不补占位文件。

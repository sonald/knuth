# 领域文档读取规则

这是一个 single-context repo。

## 默认入口

1. 读取根目录 `CONTEXT.md`，使用项目已有领域词汇；
2. 读取 `docs/architecture.md`，了解当前代码边界；
3. 读取 `docs/decisions/README.md`，只选择与改动领域相关的 Accepted ADR；
4. Superseded ADR 仅在需要追溯历史原因时读取。

如果这些文件不存在，继续工作，不要为了补形式先创建文档。

## 冲突处理

当前代码与测试高于描述性文档；Accepted ADR 记录“为什么”。如果代码、架构总览和 ADR
冲突，应明确指出，不要静默选择一份，也不要从旧设计文档推导现行契约。

输出领域概念时使用 `CONTEXT.md` 中的名称。缺少词汇时先指出缺口，不要顺手增加新实体。

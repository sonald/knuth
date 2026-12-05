# AGENTS

- uv 工程。测试：`uv run --group dev python -m unittest discover tests`
- 所有文档用中文编写（由 `tests/test_docs_lint.py` 检查，仓库约定的权威版本在该文件）。

## 领域文档

Single-context repo：先读 `CONTEXT.md` 与 `docs/architecture.md`，再按
`docs/decisions/README.md` 只挑与改动相关的 Accepted ADR，不要遍历全部 ADR。
冲突时：当前代码与测试 > Accepted ADR > 描述性文档；发现冲突要指出，不要静默取舍。
输出领域概念用 `CONTEXT.md` 的名称；缺词先指出缺口，不要顺手造新实体。

## Issue tracker

Issues/PRD 是本地 Markdown：`.scratch/<feature-slug>/PRD.md` 与
`.scratch/<feature-slug>/issues/<NN>-<slug>.md`（`Status:` 行必填，允许值见
`tests/test_docs_lint.py` 的 `ALLOWED_STATUS`）。讨论追加在文件末尾 `## Comments` 下。

## IM desktop app 构建

```sh
cd apps/knuth-im-web && npm run verify:mac-dir
```

输出：`apps/knuth-im-web/dist-electron/mac-arm64/Knuth IM.app`

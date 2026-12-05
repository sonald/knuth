# AGENTS

- uv 工程。测试：`uv run --group dev python -m unittest discover tests`
- 所有文档用中文编写；仓库机器约定（文档语言、issue 布局、包边界、死链、ADR 索引
  一致性）以 `tests/test_docs_lint.py` 为权威。
- Issues/PRD 是 `.scratch/<feature-slug>/` 下的本地 Markdown（`Status:` 允许值见 lint
  的 `ALLOWED_STATUS`；讨论追加在文件末尾 `## Comments` 下）。

## 领域判断（自动检查覆盖不了的）

- 冲突时以当前代码与测试为准；`docs/decisions/` 是历史决策记录（"为什么"），不是
  现行规范。
- 以下未实现，不要当作可用 API：通用 BlockingHook/HookPoint 框架、daemon/worker
  lease 与跨进程 live-session 接管、workflow IR/rollback、多租户与远程 artifact backend。

## IM desktop app 构建

```sh
cd apps/knuth-im-web && npm run verify:mac-dir
```

输出：`apps/knuth-im-web/dist-electron/mac-arm64/Knuth IM.app`

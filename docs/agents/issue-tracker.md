# 本地 Markdown Issue Tracker

本仓库的 issue 与 PRD 存放在 `.scratch/`。

## 约定

- 每个 feature 一个目录：`.scratch/<feature-slug>/`
- PRD：`.scratch/<feature-slug>/PRD.md`
- 实现 issue：`.scratch/<feature-slug>/issues/<NN>-<slug>.md`，从 `01` 编号
- 每个 issue 顶部使用 `Status:` 记录 triage 状态，取值见 `triage-labels.md`
- 评论和讨论追加在文件末尾的 `## Comments` 下

技能要求“发布到 issue tracker”时，在对应 feature 目录创建文件。要求“读取 ticket”时，
读取用户给出的路径或编号，不额外建立同步系统。

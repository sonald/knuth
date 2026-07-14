# Skills

Knuth 内置支持 [Agent Skills 规范](https://agentskills.io/specification)形式的
`SKILL.md`。本文件只记录当前实现与仓库约定。

## 目录与优先级

默认搜索：

1. `<project>/.knuth/skills`
2. `~/.agents/skills`

可通过 `KNUTH_SKILL_ROOTS` 或 host 配置覆盖。多个 root 中的同名 skill 由更高优先级
root 覆盖；skill 目录名必须与 frontmatter 中的名称一致。

## 分层

- `knuth-core`：skill metadata 类型；
- `knuth-toold`：扫描、解析、去重、hot reload 和 `skill` 工具；
- `knuth-runtime`：`SkillRuntimeConfig`、静态协议 section、durable reminder；
- host：决定 roots、hot reload 参数和环境变量来源。

Skill 不是 CLI 私有能力。CLI 与 IM 使用同一套 runtime/tool 实现。

## 模型可见语义

稳定的 skill 使用协议通过 `SkillSystemSectionProvider` 进入 system preamble。可用 skill
目录变化由 `SkillReminderMiddleware` 在用户消息提交后判断；需要提醒时，它在当前
turn 前写入 durable projection message，并按最新 catalog digest 去重。

调用 skill 仍走普通 `skill` 工具。slash command 只把用户意图编译成普通模型可见输入，
不在 host 侧直接读取或执行 skill。

## Hot reload

`SkillHotReloadService` 只负责使 catalog 失效；实际刷新发生在安全点。相关配置：

- `KNUTH_SKILL_HOT_RELOAD`
- `KNUTH_SKILL_HOT_RELOAD_DEBOUNCE_MS`

`allowed-tools` 当前只解析和展示，不强制形成 active-skill 权限边界。没有具体需求前不新增
skill scope 或专用权限状态机。

# Skills

Knuth 支持 [Agent Skills 规范](https://agentskills.io/specification)的 `SKILL.md`。
目录优先级、hot reload、catalog digest 等行为以 `tests/test_skills.py` 为准；入口配置是
`KNUTH_SKILL_ROOTS`、`KNUTH_SKILL_HOT_RELOAD`、`KNUTH_SKILL_HOT_RELOAD_DEBOUNCE_MS`。

仓库判断（代码测不出来的）：

- Skill 不是 CLI 私有能力：CLI 与 IM 必须共用同一套 runtime/tool 实现，不在 host 侧
  直接读取或执行 skill。
- `allowed-tools` 当前只解析和展示，不构成权限边界；没有具体需求前不新增 skill scope
  或专用权限状态机。

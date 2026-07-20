# knuth-im

Knuth IM 的 host/runtime 装配层。它负责环境、模型配置、SQLite ledger、system prompt、
server tools、AG-UI client-tool provider 和进程入口，再把构造好的 `AgentRuntime` 交给
`knuth-agui.create_app(...)`。

默认 server tools 与 CLI 一致；危险工具继续经过 runtime policy/approval。请求级 client
tool 没有宿主可信规则时也默认先审批，不能通过 manifest 自报低风险获权。

宿主还安装有界前台 `delegate(prompt)`：parent 先进入 `WAITING_TOOL_RESULT`，宿主按 parent
run/tool call 派生唯一 child Run。非叶子 child 只暴露 `read_file`、`glob`、`grep`、`skill`
和 `delegate`，叶子再移除 `delegate`；深度、root child 数和每个 child 的 `max_turns` 都由
宿主配置限制。child 创建时持久化 definition/policy cap digest，配置变化不会扩大既有 child
权限。child terminal 后宿主提交普通 external result，调用方仍显式 resume parent。重复请求
复用同一个 child；进程重启后遗留的 `RUNNING` child 必须先显式 recovery，不能自动接管。

runtime 默认还提供内置 `rlm` skill、`rlm_capture` 和 `rlm_query`。长用户消息先成为当前
run 的受限 artifact，parent 只把 query 得到的小片段交给前台 child；child 不直接读取 parent
artifact，也不会因此获得跨 run 存储权限。

## 运行

在环境或根目录 `.env` 设置模型配置后：

```bash
uv run knuth-im
```

常用参数：

```bash
uv run knuth-im \
  --host 127.0.0.1 \
  --port 8000 \
  --db-path ~/.knuth/knuth-im.db \
  --workspace /path/to/workspace \
  --permission-mode manual \
  --auth-token "$KNUTH_IM_AUTH_TOKEN"
```

`--permission-mode auto` 只自动允许 `--workspace` 内标记为 `auto_eligible` 的文件修改；
workspace 外写入与 `shell`、`python`、`workflow` 仍需人工审批。该参数只能由宿主启动参数
开启，项目 `.env` 不能开启 Auto Mode。

对应环境变量为 `KNUTH_IM_HOST`、`KNUTH_IM_PORT`、`KNUTH_IM_DB_PATH`、
`KNUTH_IM_WORKSPACE`、`KNUTH_IM_AUTH_TOKEN` 和 `KNUTH_IM_ENV_FILE`。

设置 auth token 后，`/healthz` 仍公开用于启动探测，其余 AG-UI 端点要求 bearer token
或 `X-Knuth-Auth-Token`。

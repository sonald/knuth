# knuth-im

Knuth IM 的 host/runtime 装配层。它负责环境、模型配置、SQLite ledger、system prompt、
server tools、AG-UI client-tool provider 和进程入口，再把构造好的 `AgentRuntime` 交给
`knuth-agui.create_app(...)`。

默认 server tools 与 CLI 一致；危险工具继续经过 runtime policy/approval。请求级 client
tool 没有宿主可信规则时也默认先审批，不能通过 manifest 自报低风险获权。

宿主还安装一层前台 `delegate(prompt)`：parent 先进入 `WAITING_TOOL_RESULT`，宿主按 parent
run/tool call 派生唯一 child Run，并只向 child 暴露 `read_file`、`glob`、`grep`、`skill`。
child terminal 后宿主提交普通 external result，调用方仍显式 resume parent。重复请求复用
同一个 child；进程重启后遗留的 `RUNNING` child 必须先显式 recovery，不能自动接管。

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
  --auth-token "$KNUTH_IM_AUTH_TOKEN"
```

对应环境变量为 `KNUTH_IM_HOST`、`KNUTH_IM_PORT`、`KNUTH_IM_DB_PATH`、
`KNUTH_IM_WORKSPACE`、`KNUTH_IM_AUTH_TOKEN` 和 `KNUTH_IM_ENV_FILE`。

设置 auth token 后，`/healthz` 仍公开用于启动探测，其余 AG-UI 端点要求 bearer token
或 `X-Knuth-Auth-Token`。

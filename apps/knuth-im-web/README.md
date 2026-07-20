# knuth-im-web

Knuth IM 的 Next.js timeline UI 与 Electron 桌面壳。前端通过 `@ag-ui/client` 直连
`knuth-agui`，展示 durable history、审批、工具状态和内置 `browser_context` client tool。
未知 client tool 先显示逐次审批卡；前端不提供“Approve all”自动点击。桌面用户设置可以
开启宿主 Auto Mode，自动允许 workspace 内的 `write_file/edit_file`，workspace 外写入与
`shell/python/workflow` 仍逐次审批。
切回 `WAITING_TOOL_RESULT` 会话时，前端从 ledger 投影恢复 client-tool request，提交结果后
显式恢复同一个 run；SSE 通知丢失不会把会话永久留在等待态。
内置 `present_ui` renderer 只渲染 v1 声明式 text/markdown/card/table/form/action/artifact
组件。刷新或切换会话后从 open batch 恢复；表单和按钮只提交结构化 tool result，不执行
模型提供的 HTML、JavaScript、网络或文件操作。
Electron 中的 pending approval 会同时进入系统原生对话框。主进程重新查询服务端脱敏
preview 后以主进程私有 capability 证明 `native:user`，renderer 不能伪造 actor。关闭对话框
不改变状态，解决审批与 resume 仍是两步，Web 卡片可并发处理同一个请求。
pending `delegate` 由前端调用宿主 `/delegate`，不会在浏览器执行，也不会由浏览器提交 child
结果。宿主从 child ledger 解决 parent tool result 后，前端才显式 resume parent；刷新或切换
会话后同样从 `/tool-requests` 重试这个幂等流程。会话侧栏按 `/threads` 的嵌套 `children`
展示 durable child run tree，child history 仍可独立选择和查看。
切回 `RUNNING` 会话时，前端先加载带 `lastSeq` 的 canonical history，再以 observation-only
attach 补齐 cursor gap 并继续 live tail。慢连接溢出后自动用服务端返回的最后 durable cursor
重连；旧 thread 的迟到 SSE/finally 由 generation 隔离，不能覆盖当前会话状态。

## 开发

```bash
# 仓库根目录启动后端
uv run knuth-im

# 当前目录启动前端
npm install
npm run dev
```

默认后端为 `http://127.0.0.1:8000`，可用 `NEXT_PUBLIC_KNUTH_AGUI_URL` 覆盖。

## Electron

Electron main 管理本地 `knuth-im` sidecar。开发环境通过 `uv run knuth-im` 启动 workspace
包；打包前 `sidecar:build` 使用 PyInstaller 生成 `onedir`，再由 Electron Builder 通过
`extraResources` 收入应用。

renderer 从 preload bridge 获取 sidecar endpoint 和每次启动生成的 bearer token。模型的
非 secret 配置保存在 app user-data；API key 保存在权限为 `0600` 的本地 `secrets.json`，
不会返回 renderer。保存设置会重启 sidecar。

```bash
npm run electron:dev
npm run electron:dir
npm run electron:build
```

本地 macOS 构建默认 ad-hoc sign；Developer ID signing/notarization 留给发布流水线。

## 验证

```bash
npm run sidecar:build
npm run smoke:sidecar
npm run smoke:sidecar-binary
npm run smoke:sidecar-real-env
```

`sidecar:build` 使用 `onedir`，并收集 LiteLLM 数据文件与 `tiktoken_ext` namespace plugins，
避免每次启动解包整个 Python 应用。

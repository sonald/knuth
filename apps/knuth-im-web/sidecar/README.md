# Knuth IM Sidecar

桌面打包期望这里存在 PyInstaller `onedir` 后端：

- macOS/Linux：`sidecar/knuth-im/knuth-im`
- Windows：`sidecar/knuth-im/knuth-im.exe`

开发构建使用 `uv run knuth-im`；发布打包前由 `npm run sidecar:build` 用当前平台产物替换
该占位目录。

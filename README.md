# Gemini Bridge

Gemini Bridge 通过标准 MCP over Streamable HTTP 和 OAuth 将 Gemini 自定义连接器接入本机。它只访问你在本机手动登记的项目：读取文件、查看目录树、搜索文本和查看图片；写入仅支持内联 UTF-8 文本和补丁；默认每次都要在本机审阅完整文本 Diff 后决定是否允许一次，机主也可对特定连接与目录设为允许写入，直接落盘。

## 安装

需要 Python 3.11 或更高版本；从源码构建扩展还需要 Node.js 18 或更高版本。旧版用户请先看下方的[升级步骤](#从旧版升级)。安装器只初始化本地状态，不创建或登记项目，也不启动桥接或公网隧道。

- **Windows**：双击 [一键安装（首次运行）.bat](<scripts/windows/一键安装（首次运行）.bat>)，或在仓库根目录运行 `.\scripts\install.ps1`。需要独立桌面审批界面时，运行 `.\scripts\install.ps1 -Desktop`；可同时加 `-Shortcut` 创建仅打开审批界面的快捷方式。
- **Linux / macOS**：在仓库根目录运行 `bash scripts/install.sh`。

构建和加载扩展：

```sh
node extension/build.mjs
```

- **Chromium（Chrome、Edge 等）**：在浏览器的扩展管理页启用开发者模式，加载已解压的 `dist/chromium`。记下该扩展的 ID，运行 `gemini-bridge install-host --chrome-id EXTENSION_ID` 注册本机宿主（多个 ID 可重复传入此选项）。从工具栏的扩展图标打开 Chromium 侧栏（`sidePanel`）。
- **Firefox**：开发调试时在 `about:debugging#/runtime/this-firefox` 加载 `dist/firefox/manifest.json`，临时扩展在浏览器重启后需重新加载；长期使用需要对应的签名扩展。安装器已按固定 ID 注册 Firefox 宿主；如需重登记，运行 `gemini-bridge install-host`。从浏览器的侧栏菜单选择 Gemini Bridge（`sidebar_action`）。

侧栏和可选桌面界面只提供本机白名单和审批，不修改聊天页面或自动点击网页。若终端找不到 `gemini-bridge`，请使用安装器输出的完整路径；Windows 可重新打开终端读取更新后的 `PATH`。

## 登记、连接和审批

1. **登记项目**：运行 `gemini-bridge add PROJECT_PATH`，用 `gemini-bridge projects` 查看登记结果。`gemini-bridge remove PROJECT_ID` 仅撤销登记，不删除项目文件。通过命令行增删登记前，先停止桥接服务。新安装没有登记项；登记本身不授予读取权限。
2. **显式启动**：`gemini-bridge serve` 只监听本机（默认 `127.0.0.1:47645`）；Windows 也可使用仓库里的 [启动 Gemini Bridge.bat](<scripts/windows/启动 Gemini Bridge.bat>)。云端连接器需要能访问的 HTTPS 地址：可为本机服务配置自有 HTTPS 反代，或另行安装 `cloudflared` 后显式运行 `gemini-bridge tunnel`。入口配置和可选桌面模式见[后端说明](backend/README.md)。
3. **OAuth 配对**：在 [Gemini 连接器](https://gemini.google.com/apps)添加自定义连接器，填入服务输出、以 `/mcp` 结尾的 HTTPS 地址。打开授权页后，在本机运行 `gemini-bridge approve CODE`，再返回网页继续授权。OAuth 只建立连接，不授予项目访问权限。
4. **本机授权和审批**：在侧栏或桌面界面选定连接与项目。读取可设为允许、逐次审批或拒绝；写入默认逐次审批，也可明确允许或拒绝。允许写入只跳过本机二次审批，边界校验与 Gemini 网页端确认仍然生效。正式应用补丁还需读取权限。批准写入前请核对目标路径与完整 Diff，单次批准不会放开后续请求。连接器只能查询自己的审批或取消自己仍待审的请求；实际工具清单以后端返回为准。

## 从旧版升级

1. 退出旧版桥接终端和桌面托盘进程，停止只为该桥接配置的旧隧道或转发；移除旧快捷方式、自启动项或后台服务（如有），并在 Gemini 中移除旧连接器。确认旧进程不再监听桥接端口；新启动器不会替你结束旧进程或打开公网入口。
2. 在所有使用过的浏览器配置中移除旧 Gemini Bridge 扩展，再加载新产物并重启浏览器。用新安装的 CLI 重新执行 `install-host`，Chromium 使用新扩展的当前 ID。若不再使用 Chromium，移除旧 `com.geminibridge.host` 用户级注册项；单独登记 Firefox 不会撤销旧 Chromium 注册。
3. 用全新的安装目录和状态目录重新安装，保留旧目录作为离线备份，不复用旧虚拟环境、扩展产物、项目登记、权限、授权和桌面偏好。若通过 `GEMINI_BRIDGE_INSTALL_DIR`、`GEMINI_BRIDGE_STATE_DIR` 指定新目录，安装、启动和审批时均使用相同值。用 `Get-Command gemini-bridge`（Windows）或 `command -v gemini-bridge` 确认命令来自新安装；若仍指向旧目录，改用安装器输出的完整路径。检查 `gemini-bridge projects` 为空后，只重新登记确实需要的项目并重新 OAuth 配对。

请只登记愿意交给连接器读取的目录。不使用时可关闭桥接服务及它的公网入口。不要分享 OAuth 授权码或隧道凭据。

## 开发与许可

- [后端说明](backend/README.md) · [协议与安全边界](docs/PROTOCOL.md)
- 在已具备后端依赖和 Node.js 的环境运行 `python scripts/check.py`；仅验证扩展可用 `python scripts/check.py --extensions-only`。
- 基于 [Sword-New-New/Gemini-Bridge](https://github.com/Sword-New-New/Gemini-Bridge)，依 [MIT License](LICENSE) 开源。本项目非 Google 或 Gemini 官方产品。

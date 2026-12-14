# 本机后端

安装与浏览器扩展加载见[项目首页](../README.md)。安装器运行 `init`，仅在没有登记文件时创建空白名单；再通过 `install-host` 注册当前用户的 Native Messaging 宿主。不会登记项目或启动服务。

## 本机 CLI

- `gemini-bridge init`：初始化本机状态；不会覆盖已有项目登记。
- `gemini-bridge add PROJECT_PATH`、`gemini-bridge projects`、`gemini-bridge remove PROJECT_ID`：手动增删或列出白名单。通过 CLI 增删时先停止服务；启动后也可通过本机侧栏管理。
- `gemini-bridge install-host`：按 Firefox 固定 ID 登记本机宿主。附加 `--chrome-id EXTENSION_ID` 可登记 Chromium；多个 ID 要在同一次调用中重复给出。
- `gemini-bridge approve CODE`：批准当前服务的 OAuth 连接；返回连接器的授权页继续。这不是文件写审批。

## 启动方式

| 入口 | 用途 |
| --- | --- |
| `gemini-bridge serve` | 仅启动回环 MCP；如已有自己的 HTTPS 反代，用 `gemini-bridge serve --origin https://bridge.example.com`，由反代转发到 `127.0.0.1:47645`。外部看到的 HTTPS 源必须与配置一致。 |
| `gemini-bridge tunnel` | 显式启动桥接及它自己的 `cloudflared` 隧道，依赖另外安装的官方可执行文件。Quick Tunnel 的地址会变化，变化后重新添加连接器。固定域名可用已配置的 Cloudflare Named Tunnel，为本次进程设置 `GEMINI_BRIDGE_TUNNEL_TOKEN` 并提供匹配的 `--origin`。 |
| `gemini-bridge desktop` | 打开可选桌面伴侣，只操作本机白名单和审批；桥接需另行启动。 |
| `gemini-bridge app --mode serve` | 用可选桌面伴侣管理回环 MCP。若只想打开界面而不自动启动服务，附加 `--no-autostart`；如需公网隧道，显式选择 `--mode tunnel`。 |

`serve` 和 `tunnel` 可用 `--port` 指定回环端口；默认 `47645`。若端口已被占用，先确认监听者并正常退出自己的旧桥接，或换一个空闲端口并同步更新代理配置。退出前台可按 `Ctrl+C`；桥接只处理它自己启动的隧道进程，不会清理其他进程。

对外配对地址是服务输出的 `https://…/mcp`。远程访问统一走 MCP Streamable HTTP 与 OAuth；读取仅限当前连接获许的已登记项目。写入只能是文本，审批卡提供目标和完整文本 Diff，批准仅作用于当前请求，不改变项目策略；机主把某连接与目录设为允许写入时直接落盘，同样受目标路径与体积校验约束。

## 验证

在仓库根目录运行 `python scripts/check.py`：用当前 Python 运行后端测试，再运行前端测试、构建并校验两个扩展包。只验证前端和打包可用 `python scripts/check.py --extensions-only`。两者都不安装后端或注册宿主。

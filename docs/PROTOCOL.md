# Gemini Bridge 协议与安全边界

## 远程数据面：MCP over Streamable HTTP

- MCP 入口为 `/mcp`，使用标准 Streamable HTTP 和 OAuth。服务默认只监听 `127.0.0.1:47645`；云端连接器通过用户显式配置的 HTTPS 入口访问，OAuth 发布地址必须与外部访问的源一致。
- OAuth 授权页展示配对码，机主在本机运行 `gemini-bridge approve CODE` 后回到网页完成配对。连接凭证不替代项目授权，也不允许客户端修改本机白名单或自行批准写入。
- 公开工具仅覆盖已登记项目的文件读取、目录树、文本搜索、图片读取，内联 UTF-8 文本写入及补丁，以及审批的状态查询和取消。工具标识和参数以服务的 MCP `tools/list` 为准。
- 读取须由机主为当前连接和对应项目启用。路径解析后必须仍在允许的项目内，不能通过相对路径或链接越界。新连接没有默认读取权限；安装时不登记项目。

## 本机控制面：Native Messaging v1

Chromium `sidePanel` 和 Firefox `sidebar_action` 共用本机宿主 `com.geminibridge.host`。Firefox 使用固定扩展 ID `gemini-bridge@geminibridge.local`，Chromium 只允许机主通过 `install-host` 登记的扩展 ID。可选桌面伴侣使用本机控制面；公网 MCP 认证不授予这些操作。

请求格式：`{"v":1,"op":"<op>",...}`。成功：`{"v":1,"ok":true,"data":...}`；失败：`{"v":1,"ok":false,"error":{"code":"<code>","message":"<message>"}}`。

| 操作 | 用途 |
| --- | --- |
| `dashboard.get` | 获取服务状态、已登记项目、OAuth 连接与权限策略。 |
| `projects.add` / `projects.remove` | 在本机用 `path` 登记项目，或用 `projectId` 撤销登记；撤销不删除磁盘文件。 |
| `policy.save` | 按 `projectId` 和 `revision` 保存当前连接的权限。策略形如 `{"connectionId":"conn_example","read":"allow","write":"ask"}`；读取与写入都可设为允许、逐次审批或禁用。写入设为允许时跳过本机二次审批直接落盘，仍受 Gemini 网页端确认与本机路径、体积、覆盖校验约束。 |
| `approvals.list` | 读取审批卡列表，可带 `cursor`。卡片包含审批 `id`、项目、目标路径、状态及完整文本 `diff`，供机主核对。 |
| `approvals.decide` | 对指定审批 `id` 以 `allow_once` 批准一次，或以 `deny_once` 拒绝。权限策略不因此改变。 |

## 单次写审批

1. 后端先在项目边界内预检文本变更，生成涵盖全部目标文件与变更片段的 Diff。请求不能提供可完整预览的 Diff 时应被拒绝，而不是展示截断预览供批准。
2. 机主通过浏览器侧栏或桌面伴侣核对项目、目标和 Diff，再批准一次或拒绝。待审请求不修改磁盘；远程发起方只能查询或取消自己的审批，不能代替机主批准。
3. 执行前再次核验变更目标与审批时的内容。审批过期、撤回、权限修改或文件变化后，旧批准不得用于新的内容；需要时提交新请求并重新审阅。

本机界面不注入聊天页面、不替用户发送消息或点击网页授权按钮。升级时请先退出旧进程、移除旧扩展，再加载和登记新版本；详见[升级步骤](../README.md#从旧版升级)。

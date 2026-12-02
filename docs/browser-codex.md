# 网页 MCP 独立试用

`browser-demo tunnel` 通过 OpenAI Secure MCP Tunnel 启动一个只读 stdio MCP 进程。服务在临时目录生成虚构项目，已有的 Hub 数据保持独立。网页版可用性以目标 ChatGPT 或 Codex 工作区实际显示的工具为准。真实项目接入见 [Cloudflare Access 适配器](01-interfaces-and-protocols.md#cloudflare-access-适配器)。

## 1. 在 Windows 启动试用

前提：已安装 Python 3.11+；有权限添加私有 MCP 连接的 ChatGPT 工作区，以及 [OpenAI Platform 隧道](https://platform.openai.com/settings/organization/tunnels) 中已关联这个工作区的试用隧道。需要一个权限仅够使用该隧道的 runtime key。不要用管理员密钥。Windows 客户端从 [官方发布入口](https://github.com/openai/tunnel-client/releases) 或隧道设置页取得；按官方说明选择对应架构。

在仓库目录用 PowerShell 执行：

```powershell
py -3 -m venv .venv
if ($LASTEXITCODE -ne 0) { throw "虚拟环境创建失败" }
$python = (Resolve-Path -LiteralPath .\.venv\Scripts\python.exe).Path
& $python -m pip install .
if ($LASTEXITCODE -ne 0) { throw "Hub 安装失败" }
$tunnelClient = (Resolve-Path -LiteralPath (Read-Host "官方 tunnel-client.exe 完整路径")).Path
$tunnelId = Read-Host "试用 tunnel_id"
& $python -I -m personal_ai_hub browser-demo tunnel --tunnel-client $tunnelClient --tunnel-id $tunnelId
```

在出现隐藏输入提示时，**只在本机终端输入 runtime key**。如果进程环境已经设置 `CONTROL_PLANE_API_KEY`，启动器使用该值。密钥不写进配置、仓库或命令参数。保留这个终端，不要让电脑进入睡眠；看到 `expected fact ID` 后在本机记下该 ID。每次重启演示服务会生成新的 ID，用当前那一次的值。健康状态只代表连接状态，不能证明网页调用成功。一个试用隧道只运行一个客户端。

## 2. 分别验证 ChatGPT 网页与 Codex 网页

1. 在 [ChatGPT 私有 MCP 配置](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt) 中以 **Tunnel** 连接试用隧道。保持测试私有，不发布到工作区目录，不开放给其他人。核对只发现 `search_context`。
2. 在普通 ChatGPT 网页新对话选择这个测试插件，发下面的验证提示。
3. 在**你平常使用的 Codex 网页**单独新建一条任务，查看任务是否提供同一个插件，然后发同一句。不要将 ChatGPT 网页成功当成 Codex 网页成功。若插件不在 Codex 的可用工具中，记下是哪个界面与工作区；不要尝试把 Windows 数据库复制上去，也不要放宽公网权限。

> 请实际调用 Personal AI Hub 的 `search_context` 搜索 `COBALTSIGNAL733`，返回工具给出的事实 ID 和正文。再分别搜索 `SABLEVAULT482`、`AMBERFENCE619`，告诉我各自命中几条。如果没有这个工具，请直接说不可用，不要猜测或改读文件。

每个入口通过的条件：工具调用记录可见，共享结果 ID 与终端一致，另外两次查询均 0 条。测试结果匹配后，可按 Ctrl+C 停止试用，并从工作区移除测试插件、停用测试隧道或撤销专用 runtime key。停止后就不能实时查询。这个演示只包含编造的数据；上线自己的项目之前，单独决定共享范围和连接授权。已经返回给网页模型的内容无法由 Hub 收回。

参考：[OpenAI Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) · [官方客户端配置](https://github.com/openai/tunnel-client/blob/master/docs/configuration.md#command-stdio-transport)

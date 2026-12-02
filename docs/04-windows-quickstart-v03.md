# Windows 接入手册

从 [README 的快速开始](../README.md#1-windows-快速开始powershell) 安装 Hub、创建虚构笔记并验证发布。以下命令在 PowerShell 中执行，沿用 README 的 `$python` 和 `$homeDir`。正式使用时，将两者设为安装时的解释器和所用的仓库外数据目录。

## 1. 接入桌面客户端

同一台电脑上的 Codex、Claude Code 可按 [README](../README.md#2-给-codex-和-claude-code-共享一个项目) 注册项目级 stdio MCP。其他支持 stdio 的客户端可填写相同的可执行文件和参数。使用个人助理工具时，另外注册 `serve-assistant`。

## 2. 启动 HTTP 服务

在独立的 PowerShell 窗口，使用上文选择的解释器和数据目录启动服务。

```powershell
& $python -m personal_ai_hub --home $homeDir daemon run
```

在另一个窗口检查健康接口，应返回 `status: ok`。

```powershell
Invoke-RestMethod http://127.0.0.1:18765/api/v1/health
```

如果客户端支持 Streamable HTTP，在保留 `$python` 和 `$homeDir` 的终端签发令牌。

```powershell
& $python -m personal_ai_hub --home $homeDir token issue --client desktop --projects rag-demo
```

在支持 `serverUrl` 和 `headers` 的客户端 MCP 配置中填入下例，将占位符替换为 `token` 字段。验证客户端能发现 `search_context` 和 `get_session_brief`。

```json
{
  "mcpServers": {
    "personal-ai-hub-rag": {
      "serverUrl": "http://127.0.0.1:18765/mcp/rag-demo",
      "headers": {
        "Authorization": "Bearer <TOKEN>"
      }
    }
  }
}
```

## 3. 配对 Telegram 私聊

准备好 Telegram Bot 令牌。用 Ctrl+C 停止现有前台服务，在同一 PowerShell 终端启用 Telegram 并重新启动。示例中的隐藏输入需要 PowerShell 7.2 或更新版本。需要代理时，在 `config telegram --enable` 命令加上 `--proxy` 和本机代理 URL。

```powershell
$env:PAH_TELEGRAM_BOT_TOKEN = Read-Host "Telegram Bot 令牌" -MaskInput
& $python -m personal_ai_hub --home $homeDir config telegram --enable
& $python -m personal_ai_hub --home $homeDir daemon run
```

在另一个终端使用相同的 `$python` 和 `$homeDir` 执行：

```powershell
& $python -m personal_ai_hub --home $homeDir telegram pair-open
```

三分钟内在 Bot **私聊**发送 `/pair <终端显示的六位码>`。配对后先发 `/projects`，再发 `/brief rag-demo` 验证能看到虚构项目。用 `telegram owners` 可在本机确认绑定。

仓库分析需另配项目策略，按 [Telegram 与仓库委派](02-telegram-and-delegation.md) 从 `repo-read` 开始。需在登录后自动运行时，见 [Windows 后台运行](03-chrome-and-windows-ops.md#windows-后台运行)。使用环境变量提供 Bot 令牌时，启动 daemon 的进程也需要收到该变量。

## 4. 验证

在仓库根目录运行 `& $python -m unittest discover -s tests -v`。需要端到端验证仓库委派时，可单独运行 `& $python tests/e2e_claude.py`，它使用临时 Git 仓库并会调用真实 Claude 供应商。网页 MCP 的验收另见 [网页试用](browser-codex.md)。

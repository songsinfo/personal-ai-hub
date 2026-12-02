# Telegram 与仓库委派

Telegram 通过 HTTPS 长轮询连接 Bot API，可配置本机代理。需保持运行 Hub 的电脑在线。安装、启动和配对命令见 [Windows 接入手册](04-windows-quickstart-v03.md#3-配对-telegram-私聊)。

## 私聊配对与可用命令

服务仅处理私聊。用本机 CLI 的 `telegram pair-open` 开启一次性配对窗口，六位码有效期为三分钟，输错三次后作废。已存在绑定时，显式加 `--allow-additional` 可配对另一个账号。

| 私聊命令 | 用途 |
| --- | --- |
| `/status`、`/projects` | 查看服务状态、项目和外发策略 |
| `/brief PROJECT [关键词]` | 查看项目简报，可包含待审标题 |
| `/search PROJECT或all 关键词` | 查已发布的共享笔记 |
| `/diff PROJECT` | 查看策略关联仓库的 Git 状态和变更统计 |
| `/note PROJECT 标题 \| 正文` | 写入本机待审箱 |
| `/ask PROJECT 问题` | 按项目策略做只读分析，策略为 `repo-write` 时返回待批准方案 |
| `/route 问题` | 调用个人助手路由，可使用 `@codex` 等指定首选执行器 |
| `/cancel PROJECT` | 尝试中止运行中的仓库委派并作废该项目的待批方案 |
| `/remind [天数]` | 扫描已登记的 Obsidian 近期到期事项 |

启用 Telegram 且已有配对时，后台会检查 Obsidian 到期事项并向配对账号推送，使用本机数据库去重。可用 `remind check --dry-run` 在本机预览会匹配哪些事项。

## 授权一个仓库

`repo-delegate analyze` 和 Telegram 的 `/ask` 读取同一份项目策略。

| `--scope` | 允许的范围 |
| --- | --- |
| `none` | 默认值，禁止通过此入口委派 |
| `shared-only` | 发送问题和可选的最多三条已发布事实，分析进程在临时目录运行 |
| `repo-read` | 允许执行器在绑定仓库中使用只读工具分析 |
| `repo-write` | 在只读分析之后可生成待批准的修改计划 |

真实仓库委派使用支持 `--restricted` 的原生 Claude Code，离线演示可用 `demo`。先在专用测试仓库用 `repo-read` 验证。下例沿用 README 中的 `$python` 和 `$homeDir`。

```powershell
$repoPath = (Resolve-Path -LiteralPath (Read-Host "目标 Git 仓库路径")).Path
$claudeExe = (Get-Command claude.exe -ErrorAction Stop).Source
& $python -m personal_ai_hub --home $homeDir policy set --project my-app --scope repo-read `
    --repo $repoPath --agent claude-code --binary $claudeExe --endpoint "https://api.anthropic.com"

& $python -m personal_ai_hub --home $homeDir policy show --project my-app
& $python -m personal_ai_hub --home $homeDir repo-delegate analyze --project my-app --body-file .\examples\delegate-task.txt
```

使用 CC Switch 的 Claude 供应商时，可用 `--from-cc-switch` 从用户的 Claude 设置中登记当前地址和模型，也可显式指定 `--endpoint` 和可选的 `--model`。认证来自 `ANTHROPIC_API_KEY`、`ANTHROPIC_AUTH_TOKEN` 或地址匹配的 Claude 设置。可执行文件的校验值和 HTTPS 目标会绑定到策略。CLI 更新或供应商地址变化后需重新登记。

第一阶段为 Claude 子进程准备独立的临时配置目录和空的 MCP 配置。允许读仓库时，内建工具限于 `Read`、`Glob`、`Grep`。Git 摘要由 Hub 生成并放进任务包。CLI 的工具限制由执行器实施，操作系统层的隔离需要单独配置。

## 审批后执行修改

切到 `repo-write` 后，重新运行分析。输出的 `plans.edit_only` 包含方案 ID、`approval_sha256`、接收方和冻结输入 `stdin`。核对方案后，用返回的 ID 和校验值执行：

```powershell
& $python -m personal_ai_hub --home $homeDir repo-delegate run $plan.id --approve $plan.approval_sha256
```

这里的 `$plan` 是从分析结果 `plans.edit_only` 取得的 PowerShell 对象。Telegram 的批准按钮关联同一份冻结计划，并校验私聊身份和消息绑定。

1. 计划有效期为 10 分钟。同一项目有新一轮分析时，旧待批计划会作废。
2. 派发前检查校验值、策略、二进制、共享上下文和仓库工作区摘要。任一相关内容变化都需要重新分析。
3. 事务中领取计划并清除数据库里的待发送包。批准触发的进程接收冻结方案全文。普通 CLI 配置生成的是 `edit_only`，编辑工具按执行器权限运行。
4. 结果包含执行文本与 Git 变更统计。失败或超时后状态可能为 `unknown`，先查看工作区实际变化，再决定是否重新分析。

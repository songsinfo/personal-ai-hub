# Personal AI Hub

Personal AI Hub 让 Codex、Claude Code 和 Antigravity 复用已发布的项目背景，也能让你在一个客户端找回另一个客户端的对话。笔记、会话索引和待审建议保存在本机。按需接入模型执行器、Cloudflare Access 或 Telegram。

| 你想做什么 | 使用入口 | 可读取的内容 |
| --- | --- | --- |
| 给客户端共享一个项目的背景 | `serve --project … --client …`（stdio MCP） | 该项目中经 `publish --confirm` 发布的笔记 |
| 让自己的助手接着上次的工作 | `serve-assistant`（stdio MCP） | 跨客户端会话、个人记忆和已登记的 Obsidian，可调用下游 Agent |
| 接入支持 Streamable HTTP 的客户端 | `daemon run` | 按令牌读取项目笔记和简报，可显式授权个人助手工具 |
| 从手机查看项目或审批仓库修改 | `daemon run` 配合 Telegram Bot | 已配对的私聊可查简报、检索共享笔记和操作委派 |

## 跨客户端继续工作（开发分支）

在已注册项目上运行 `memory sync`，再用 `memory search 关键词 --project demo --group-by session` 找到会话。用 `handoff preview demo --session-id 会话ID` 查看交接内容。切换客户端后也可以用本机 stdio MCP 的 `prepare_handoff`，无需委派或新增模型调用。

升级前停止 daemon 和所有写入端，备份整个数据目录及另行配置的 Markdown 输出目录。在隔离副本中检查 `memory status`、`connection list`、`memory quarantine list`，确认旧版授权和记忆记录完好后再切换。升级失败时保留失败副本及最新的吊销、隔离清单。恢复旧备份前保持远端关闭，运行 `personal-ai-hub --home 最新目录 check-restore 候选目录`，再逐项核对受限数据和授权。不要将含已清理正文或有效旧凭据的副本重新上线。

[接口及操作说明](docs/01-interfaces-and-protocols.md#本机会话索引和后台任务) · [验收跟踪](docs/06-context-core-tickets.md)

## 1. Windows 快速开始（PowerShell）

在仓库根目录打开 PowerShell。需要 Python 3.11+，其 SQLite 需支持 FTS5 trigram。下面用仓库里的虚构笔记验证从私人记录到发布和检索的流程，整个示例可以离线运行。首次安装依赖通常需要联网。

```powershell
py -3 -m venv .venv
if ($LASTEXITCODE -ne 0) { throw "虚拟环境创建失败" }
$python = (Resolve-Path -LiteralPath .\.venv\Scripts\python.exe).Path
& $python -m pip install .
if ($LASTEXITCODE -ne 0) { throw "Hub 安装失败" }
$homeDir = Join-Path $env:LOCALAPPDATA "PersonalAIHub-Demo-$([guid]::NewGuid().ToString('N'))"
& $python -m personal_ai_hub --home $homeDir init

$shared = (& $python -m personal_ai_hub --home $homeDir add rag-demo "混合检索设计" --body-file .\examples\rag-demo.txt | ConvertFrom-Json).id
& $python -m personal_ai_hub --home $homeDir add rag-demo "私人隔离示例" --body-file .\examples\private-demo.txt

# 预览，确认内容后执行下一行。源标签只填写允许发给外部模型的信息。
& $python -m personal_ai_hub --home $homeDir publish $shared --source-alias "虚构 RAG 示例"
& $python -m personal_ai_hub --home $homeDir publish $shared --source-alias "虚构 RAG 示例" --confirm

& $python -m personal_ai_hub --home $homeDir search --project rag-demo --query "混合检索"
& $python -m personal_ai_hub --home $homeDir search --project rag-demo --query "PRIVATE-ONLY-4591"
```

第一条检索应返回含 RRF 的已发布笔记，第二条应返回空列表。每次从头运行会使用新的演示目录。macOS / Linux 可用 `python3 -m venv .venv`，以 `.venv/bin/python` 替换解释器并选择仓库外的数据目录。安装后也可直接用 `personal-ai-hub` 命令。数据目录依次取 `--home`、`PAH_HOME`、Windows 的 `%LOCALAPPDATA%/PersonalAIHub` 或 macOS / Linux 的 `~/.local/share/personal-ai-hub`。

## 2. 给 Codex 和 Claude Code 共享一个项目

在 PowerShell 接着执行，两个客户端必须在同一台设备上、使用同一路径。给 Claude Code 使用 `local` scope，即当前项目本地配置；第一次运行建议使用只有虚构数据的工作目录。这里故意使用绝对 Python 和数据目录路径。

```powershell
codex mcp add personal-ai-hub -- "$python" -m personal_ai_hub --home "$homeDir" serve --project rag-demo --client codex
claude mcp add --scope local --transport stdio personal-ai-hub -- "$python" -m personal_ai_hub --home "$homeDir" serve --project rag-demo --client claude-code
```

参见 [Codex MCP 文档](https://developers.openai.com/codex/mcp) 和 [Claude Code MCP 文档](https://code.claude.com/docs/en/mcp)。重新打开客户端后，分别问：

> 只调用 personal-ai-hub 的 search_context，用关键词“混合检索”查项目如何召回和重排。请给出返回的来源和事实 ID。再通过同一工具搜索 PRIVATE-ONLY-4591，看看有没有资料。

两个客户端应返回同一个共享事实 ID，搜索私人标记时应返回空列表。`search_context` 支持中文短词，默认返回 3 条、最多 5 条，每条正文摘要最多 320 字符。

### 网页版 Codex 的独立试用

[Windows 启动与网页验收](docs/browser-codex.md)。试用使用官方安全隧道和独立的虚构项目，不读已有 Hub 数据。ChatGPT 网页和 Codex 网页的工具可用性需分别在目标工作区验证。

## 3. 管理项目笔记

下文简写的 Hub 子命令都接在 `& $python -m personal_ai_hub --home $homeDir` 后面。

- **写笔记：** `add PROJECT TITLE --body-file FILE`。默认私人，建议每条只记一个事实。也可用 `--stdin` 读取 UTF-8；别把敏感值写在命令行参数里。
- **读、改、发、撤回：** `list`、`show ID` 可加 `--shared` 查看已共享内容。`edit ID --title TITLE --body-file FILE` 只改私人笔记，可只传要改的字段；共享副本不变，直到用 `publish ID` 预览并再次带 `--confirm` 发布。不指定 `--source-alias` 时保留现有的共享来源。发布状态区分首次共享（`shared`）、更新（`updated`）和没有变化（`already_shared`）。`revoke ID` 停止后续检索，不会收回已发给客户端或模型的内容。`delete-private ID` 只删除私人副本。
- **检索与简报**　`search --project rag-demo --query "混合检索"` 查共享笔记。本人可用 `--all` 跨项目查，或加 `--private` 改查私人库。`brief --project rag-demo` 汇总项目背景、待办和已登记仓库的 Git 状态。`vault-sync` 在数据目录的 `vault/` 下同步项目笔记的 Markdown 镜像。
- **待审写入**　项目 stdio MCP 在启动时加 `--allow-proposals` 才开放 `propose_memory`。HTTP MCP 使用签发令牌时的同名选项。用本地 `inbox`、`accept ID`、`reject ID` 审核。接受后写入私人库，发布仍需另行确认。
- **备份**　退出 MCP 客户端、停止 daemon 和 CLI 写入，再复制整个数据目录。单独指定在目录外的记忆输出和 Obsidian 原稿需另行备份。`export NEW.json` 导出共享笔记，加 `--include-private` 可一并导出私人笔记和待审建议。

## 4. 个人助手与跨客户端记忆

`serve-assistant` 面向你信任的个人客户端。它可以跨项目读取当前系统账号的对话记录。即使使用新的 Hub 数据目录，会话来源仍是这个账号的客户端日志。要让两个客户端使用同一份索引，为它们指定同一个 `--home`。例如在自己的 Codex 中注册：

```powershell
codex mcp add personal-ai-assistant -- "$python" -m personal_ai_hub --home "$homeDir" serve-assistant
```

| 想问的问题 | 助手工具 | 对应的本机操作 |
| --- | --- | --- |
| “刚才在另一个客户端聊到哪了？” | `get_recent_sessions`、`search_sessions` | `memory recent --limit 3` 或 `memory search "关键词" --source codex` 均会先增量索引本机会话 |
| “我之前定过什么偏好或项目约束？” | `get_core_memory`、`search_memory` | `memory recall "关键词" --project rag-demo` 查看常驻偏好及相关事实 |
| “我的笔记里怎么说？” | `list_sources`、`search_obsidian` | 用 `config add-obsidian "目录"` 登记 Markdown 笔记库 |
| “Notion 里怎么说？” | 客户端自己的 Notion MCP，或 Hub 的 `ask_agent` | 委派需要先在执行端的 Codex 或 Antigravity 配好 Notion MCP。含 `Notion` 的问题默认跳过选路模型并优先发给 Codex |
| “让哪个 Agent 处理这个问题？” | `ask_agent` | `ask` 可路由到 DeepSeek、OpenAI、Claude Code、Antigravity 或 Codex。用 `config add-project 项目标识 "目录"` 登记本地项目 |

MCP 的 `ask_agent` 默认等待 20 秒，随后可用返回的 `task_id` 调用 `get_task_result`。也可以在本机用 `task show ID` 或 `task list` 查看。CLI 的 `ask` 同步等待结果。任务、选路和工具权限详见 [接口与协议](docs/01-interfaces-and-protocols.md)。

**检索会话和整理记忆是两个步骤。** `memory sync` 把 Antigravity、Claude Code 和 Codex 的本地对话增量写入 `episodes.sqlite3`，查最近对话无需模型。要把会话提炼为长期记忆，可用 `config memory --output-dir "目录" --summarizer codex` 指定输出位置和已配置的执行器，再运行 `memory consolidate --limit 1`。整理器会将会话片段和相关旧记忆交给模型，写出 `USER.md`（个人资料、偏好、兴趣）和 `FACTS.md`（项目事实、任务）。推断或缺少用户原话佐证的新条目可用 `memory pending` 查看，再用 `memory approve ID` 或 `memory reject ID` 处理。

**何时会自动调用模型？** 记忆功能默认开启，摘要器默认为 Codex。daemon 在此功能开启且已配置输出目录时定期整理空闲会话。未指定输出目录时，登记的第一个 Obsidian 目录下的 `_ai_memory/` 会成为输出位置。如果只想查会话或索引笔记，可在启动 daemon 前运行 `config memory --disable`。手动会话检索仍可使用。

下面用第一节的共享笔记预览一次路由。

```powershell
& $python -m personal_ai_hub --home $homeDir ask "@codex 混合检索 如何召回和重排？" --project rag-demo --dry-run
```

返回的 `route.agent` 应为 `codex`，`context_preview` 应包含虚构笔记里的 RRF。显式的 `@codex` 会跳过模型选路，`--dry-run` 会跳过最终执行器。自动选路预览也可能将问题和已登记项目信息发送给选路模型。实际执行需先配置相应的 CLI 登录或 API 密钥。可用 `config router --help` 和 `config provider --help` 查看选项。

## 5. HTTP MCP、Cloudflare Access 与 Telegram

```powershell
& $python -m personal_ai_hub --home $homeDir daemon run
```

默认监听 `127.0.0.1:18765`。在另一个 PowerShell 窗口运行 `Invoke-RestMethod http://127.0.0.1:18765/api/v1/health`，应看到 `status` 为 `ok`。后续配置命令使用与 daemon 相同的 `--home`。

- **项目 HTTP MCP**　用 `token issue --client desktop --projects rag-demo` 签发令牌，客户端凭 Bearer 令牌连接 `http://127.0.0.1:18765/mcp/rag-demo`。除 `search_context` 外，还可用 `get_session_brief` 获取含 Git 状态、最多 800 个估算 token 的项目简报。
- **个人助手 HTTP MCP**　为自己控制的客户端签发含 `assistant` 的令牌，即可连接 `/mcp/assistant`。同一令牌访问已授权的项目入口时也会附加助手工具。这些工具可访问跨项目会话、记忆、Obsidian 和执行器。
- **远程接入**　仓库包含 Cloudflare Access 的 MCP 适配器，按指定登录身份验证 Access JWT，并另行核对 Hub 令牌。配置和路由限制见 [接口与协议](docs/01-interfaces-and-protocols.md)。浏览器 REST 桥接接口仍可使用，原项目 Chrome 扩展已退役。
- **Telegram**　配置 Bot 后启动 daemon，用 `telegram pair-open` 在三分钟内完成私聊配对。`/brief` 查看项目简报，`/route` 路由问题，`/ask` 按项目策略执行只读分析。允许写入的项目可在私聊中审批本次修改方案。配置步骤见 [Windows 接入手册](docs/04-windows-quickstart-v03.md)。

Windows 登录后自动启动 Hub 的设置见 [本地数据与 Windows 运维](docs/03-chrome-and-windows-ops.md#windows-后台运行)。

## 6. 手动委派文本任务

`delegate` 适合先核对收件方和完整正文，再把一次性文本任务与最多三条共享笔记交给执行器。需要分析或修改仓库时，使用 `policy set` 配置项目权限并运行 `repo-delegate analyze`。允许写入时，再用 `repo-delegate run ID --approve HASH` 执行已审核的方案。见 [仓库委派与审批](docs/02-telegram-and-delegation.md)。

下面沿用快速开始中的 `$python`、`$homeDir` 和虚构共享笔记，用离线执行器查看完整流程。

```powershell
& $python -m personal_ai_hub --home $homeDir init
$plan = (& $python -m personal_ai_hub --home $homeDir delegate plan --agent demo --project rag-demo --query "混合检索" --body-file .\examples\delegate-task.txt | ConvertFrom-Json)
$plan.recipient
$plan.stdin | ConvertFrom-Json | ConvertTo-Json -Depth 10
# 看完接收方与完整正文后，再单独执行这一行：
& $python -m personal_ai_hub --home $homeDir delegate run $plan.id --approve $plan.approval_sha256
```

`demo` 完全离线。用真实 Agent 时，重新生成计划，检查预览，再运行同一条确认命令。每个计划 10 分钟内可用且只能执行一次；用 `delegate show ID` 重看，或 `delegate cancel ID` 取消。`--query` 可省略，省略后只发任务文本。实际送给执行器的任务包是预览中的 `stdin`，本地检索用的 `query_local` 不单独发出。更换执行器、可执行文件变化，或批准前共享事实变更，均需重新计划。

**Codex：** 传 `--agent codex --binary "$codexExe" --codex-home "$codexWorkerHome"`。指定新版原生 CLI 的绝对路径和一个专用空目录，与个人 `.codex`、中枢数据目录分开。在准备 worker 账户时可用 `$env:CODEX_HOME = $codexWorkerHome` 后运行 `& $codexExe login`，然后恢复当前 shell 原来的环境；不要复制个人配置、插件或笔记。中枢忽略 Codex 用户配置，使用 CLI 的默认 OpenAI 路由；可通过 `--model` 指定模型。

**Claude Code** 使用支持 `--restricted` 的原生 CLI，传 `--agent claude-code --binary "$claudeExe"`。本机环境变量 `ANTHROPIC_API_KEY` 提供认证，目标默认为 Anthropic。使用兼容的 HTTPS 网关时传 `--claude-endpoint https://your-gateway.example`，并在预览里核对。这个一次性文本委派入口使用独立进程环境。Windows 需要原生 `.exe`。

真实调用可能产生费用；确认后内容会到你选的服务商。工作目录为空、进程环境受限，并请求 CLI 关闭本地工具和持久化；**这些限制不能替代 OS 沙箱**，同一系统账号下的受信任 CLI 或系统级配置仍可能有本地访问能力。只用公开、虚构或明确允许外发的数据；要处理敏感数据，先用独立 OS 用户或虚拟机隔离。返回文本只显示在当前终端，不自动写回记忆；超时或失败时结果可能不明，不会自动尝试第二次。

## 数据目录、升级与测试

本地 stdio 和回环 HTTP 约束的是连接位置，工具返回的内容仍可能进入客户端所用模型的上下文或日志。请将数据目录和记忆输出放在有访问控制的位置。Hub 的 SQLite 文件未加密，同一系统账号下有文件权限的程序可以读取。

升级前退出 MCP 客户端、停止 daemon 并备份数据目录，再安装新版并对原目录运行一次 `init`。从 v0.1.0 升级时会补上共享索引的更新触发器，保留原有笔记。请使用本机磁盘。Hub 在包含 WAL 修复的 SQLite 版本上为笔记库启用 WAL，其余版本使用回滚日志。两种模式均最多等待 5 秒获取锁。[SQLite WAL 修复说明](https://sqlite.org/wal.html#the_wal_reset_bug)

在仓库根目录运行 Python 回归测试：

```powershell
& $python -m unittest discover -s tests -v
```

Python 测试覆盖 stdio MCP、会话索引、记忆整理、路由和后台任务、HTTP / Access 授权及委派审批。外部服务联调见 [网页试用](docs/browser-codex.md) 和 [Windows 接入手册](docs/04-windows-quickstart-v03.md)。

设计与运维文档见 [架构与数据边界](DESIGN.md)、[接口与协议](docs/01-interfaces-and-protocols.md)、[本地数据与 Windows 运维](docs/03-chrome-and-windows-ops.md) 和 [早期路线图](docs/design.md)。

## 许可证

本项目采用 [MIT 许可证](LICENSE)。


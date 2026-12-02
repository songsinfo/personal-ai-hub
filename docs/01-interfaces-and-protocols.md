# MCP 与 HTTP 接口

先按 [README](../README.md) 安装并初始化数据目录。以下的 `$python` 和 `$homeDir` 沿用该示例。需要 HTTP 时，在独立终端运行 `daemon run`，默认监听 `127.0.0.1:18765`。

## 项目 MCP

| 入口 | 项目如何确定 | 工具 |
| --- | --- | --- |
| `serve --project PROJECT --client CLIENT` | 启动时固定。客户端名是待审记录的来源标签 | `search_context`，可用 `--allow-proposals` 开启 `propose_memory` |
| `/mcp/<project>` | URL 指定项目，Hub 检查 Bearer 令牌的项目列表 | `search_context`、`get_session_brief`，由令牌控制 `propose_memory` |

- `search_context(query, limit=3)` 检索当前项目已发布的笔记。查询最多 180 字符，结果最多 5 条，每条摘要最多 320 字符。支持中文短词。
- `get_session_brief(focus_query="")` 汇总当前项目的已发布笔记、待办和已登记仓库的 Git 状态。整份简报最多 800 个估算 token，最多展开 3 条待办。HTTP 令牌还授权了 `global` 时，简报可带已发布的全局偏好。
- `propose_memory(title, body)` 写入本地待审箱，标题最多 96 字符，正文最多 1,500 字符。HTTP 版本会先脱敏，记忆功能开启时还会立即记录为可由助手检索的 `web` 会话。项目笔记仍需本人用 `accept` 转入私人库，再用 `publish --confirm` 发布。

```powershell
& $python -m personal_ai_hub --home $homeDir token issue --client desktop --projects rag-demo
```

将输出的 `token` 用作 `Authorization: Bearer <token>`，客户端连接 `http://127.0.0.1:18765/mcp/rag-demo`，传输类型选 Streamable HTTP。Hub 仅存令牌摘要。用 `token list` 查 ID，`token revoke ID` 吊销。签发时用逗号列举项目，`all` 和 `*` 均不受支持。

## 个人助手 MCP

本机入口为 `serve-assistant`。HTTP 入口为 `/mcp/assistant`，需要令牌包含 `assistant`。签发 `--projects rag-demo,assistant` 后，**两个入口都能使用助手工具**。在项目入口，`search_context` 和 `get_session_brief` 仍由 URL 限定，附加的助手工具拥有自己的数据访问范围。

| 工具 | 行为 |
| --- | --- |
| `list_sources()` | 列出已登记项目、Obsidian 目录数量及路由器信息 |
| `search_obsidian(query, limit=3)` | 从登记的 Markdown 目录检索标题、章节和正文片段 |
| `get_core_memory()`、`search_memory(query, limit=5)` | 读取常驻记忆，或检索结构化的个人记忆和项目事实 |
| `get_recent_sessions(source?, limit=3)`、`search_sessions(query, source?, limit=5)` | 增量索引并查询本机跨端会话。来源可用 `agy`、`claude`、`codex`、`web`、`hub` |
| `ask_agent(question, project?, dry_run=false, wait_sec=20)` | 选路并调用执行器。显式预览返回选路和上下文。真实调用超过等待时间后返回 `task_id` |
| `get_task_result(task_id)` | 读取后台任务状态和脱敏后的结果 |

`wait_sec` 限定在 0 至 45 秒。收到 `running` 后用原 `task_id` 查询，避免重复提交。任务在提供 MCP 服务的进程内运行，查询记录保存在 `tasks.sqlite3`。进程退出可中断执行，重启不会接续未完成的任务。也可在本机用 `task show ID` 或 `task list` 查看。

`ask_agent` 和 CLI 的 `ask` 可能把问题、召回的上下文交给外部执行器。执行失败时，路由器最多尝试两个能力相符的备用执行器。Notion 问题默认首选 Codex，备用范围为 Codex 和 Antigravity，执行端需自行配置 Notion MCP。仓库相关查询的备用范围为 Codex、Claude Code 和 Antigravity。识别为敏感的问题，自动选路和失败回退受已配置的敏感执行器名单约束。显式 `@agent` 会指定首选执行器，即使它不在名单内。写入模式不会切换执行器。

项目令牌适合共享发布内容。个人助手入口能读取跨项目会话、记忆和 Obsidian，还能调用本机或云端执行器。请仅向自己信任的客户端发放 `assistant` 令牌。

## Cloudflare Access 适配器

`python -m personal_ai_hub.access_mcp` 启动独立的回环适配器，直接加载指定的 Hub 数据目录。先初始化该目录，再把 Cloudflare Access 保护的入口指向适配器的回环端口。适配器校验单个 `Cf-Access-Jwt-Assertion` 应用 JWT 的签名、有效期、颁发者、受众及与 `--email` 一致的身份。请填写自己的 Access 参数，并把 Hub 令牌放入启动进程的环境变量。[Cloudflare Access JWT 文档](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/)

```powershell
# 先签发仅覆盖 rag-demo 的令牌，将 token 字段通过隐藏输入交给适配器
& $python -m personal_ai_hub --home $homeDir token issue --client access-project --projects rag-demo
$env:PAH_ACCESS_HUB_TOKEN = Read-Host "Hub 项目令牌" -MaskInput
& $python -m personal_ai_hub.access_mcp --home $homeDir --project rag-demo `
    --issuer "https://your-team.cloudflareaccess.com" --audience "YOUR_ACCESS_AUDIENCE" `
    --email "owner@example.com" --port 18766
```

此示例使用 PowerShell 7.2 或更新版本的 `Read-Host -MaskInput`。停止适配器后可用 `Remove-Item -LiteralPath Env:PAH_ACCESS_HUB_TOKEN` 清除当前终端的令牌。

- 默认只挂载 `/mcp/<project>`，接受仅授权该项目且未开启待审写入的 Hub 令牌。
- 项目端点开放 `propose_memory` 需要适配器和令牌都使用 `--allow-proposals`。
- 要另外挂载 `/mcp/assistant`，设置 `PAH_ACCESS_ASSISTANT_TOKEN` 为仅授权 `assistant` 且无提案权限的令牌。
- 要在项目端点附加助手工具，启动时加 `--include-assistant` 并使用同时且仅授权该项目和 `assistant` 的令牌。原有的单项目令牌仍只能使用项目工具。
- 若请求明确携带以 `pah_` 开头的 Bearer 令牌，适配器会以它替换对应端点的环境变量令牌，依然校验 Access 身份和 Hub 令牌权限。

## 本机 REST API

除 `GET /api/v1/health` 和预检请求外，均需 Hub Bearer 令牌。请求带 `Origin` 时，daemon 仅允许通过 `config allow-origin` 登记的 Chrome 扩展 Origin。以下接口可以用本机 HTTP 客户端调用。

| 路由 | 输入与输出 |
| --- | --- |
| `GET /api/v1/health` | 返回 `status` 和 `version` |
| `GET /api/v1/projects` | 返回令牌的 `client`、`allow_proposals` 及其授权项目的 `slug` 和 `shared_count` |
| `POST /api/v1/brief-pack` | JSON 字段 `project`、可选 `focus_query`。返回 `project`、`prompt_block`、`estimated_tokens`、`shown_pending_count`、`truncated_pending_count` |
| `POST /api/v1/handoff` | 需要提案权限。JSON 字段 `project`、可选 `title`、`raw_text`。脱敏并截取最多 1,500 字符入箱，返回 `ok`、`proposal_id`、`project` 和 `status: "pending_review"` |

POST 请求使用单项目令牌时可省略 `project`。使用多项目令牌时必须填写。鉴权失败或跨项目访问返回 403，输入错误返回 400。

`brief-pack` 是网页格式的简报。启用记忆且已解析出记忆输出目录时，它还可能附带个人记忆、与查询相关的 Obsidian 片段和最近跨端对话。此时也会把 `handoff` 归档记录为 `web` 会话。若接入方只能读取项目内已发布内容，使用项目 HTTP MCP 工具。

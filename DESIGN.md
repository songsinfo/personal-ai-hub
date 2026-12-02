# Personal AI Hub 架构与数据边界

Personal AI Hub 把项目发布、个人记忆和 Agent 调用放在同一台机器上。项目入口面向需要共享背景的客户端，个人助手入口面向能访问本机资料的受信任客户端。运行时依赖、安装和示例见 [README](README.md)。

## 入口与数据

| 入口 | 数据范围 | 可能产生的操作 |
| --- | --- | --- |
| 项目 stdio MCP | 启动参数指定项目的已发布副本 | 可选投递待审建议 |
| 项目 HTTP MCP | 令牌授权且 URL 指定项目的已发布副本和 Git 简报 | 可选投递待审建议。令牌含 `assistant` 时还开放个人助手工具 |
| 个人助手 MCP | 已配置的 Obsidian、个人记忆和跨项目会话 | 本机增量索引、提交路由任务、调用执行器 |
| 本机 CLI | 当前系统账号的 Hub 数据 | 管理笔记、记忆、令牌、外发策略和委派审批 |
| 已配对的 Telegram 私聊 | Shared 项目、策略关联的 Git 状态、简报和到期提醒 | 聊天回复经 Telegram 传输，可提交待审建议、触发分析或审批冻结方案 |

项目接口和授权规则见 [MCP 与 HTTP 接口](docs/01-interfaces-and-protocols.md)。Cloudflare Access 适配器只挂载已配置的 MCP 路径，并在 Hub 令牌校验前验证 Access 身份。

## 笔记与会话的不同流转

```mermaid
flowchart LR
    Suggest["客户端建议"] --> Inbox["待审箱"]
    Inbox -->|"accept"| Private["私人笔记"]
    Private -->|"publish --confirm"| Shared["已发布副本"]
    Shared --> Project["项目检索与简报"]
    Logs["本机客户端会话"] --> Index["会话索引"]
    Suggest -->|"启用记忆的 HTTP MCP"| Index
    Routed["完成的路由问答"] -->|"可记录为 hub 会话"| Index
    Index --> Assistant["个人助手检索"]
    Index -->|"可选模型整理"| Memory["个人偏好、事实与待审推断"]
    Memory --> Assistant
    Obsidian["已登记的 Obsidian"] --> Assistant
```

- **发布与撤回。** `publish --confirm` 把私人笔记复制到共享库，私人来源替换为显式填写的来源标签。编辑私人笔记后可重新发布。`revoke` 停止后续共享检索，已返回给客户端的内容仍在那里。运行 `vault-sync` 更新本地 Markdown 镜像。
- **待审与发布是两个步骤。** `accept` 把建议转为私人笔记。HTTP MCP 回流的 `web` 会话在项目笔记被接受前，就可能出现在个人助手的会话检索中。`reject` 操作待审库，已记录的会话单独存储。
- **索引与整理是两个步骤。** Hub 从当前系统账号的 Antigravity、Claude Code、Codex 日志增量索引会话。Obsidian 按标题章节索引，前置元数据中的 `private: true` 或 `agent_access: hidden` 可排除该笔记。会话索引和 Obsidian 检索在本机完成。模型整理可将会话片段和相关旧记忆交给所选摘要器，并产出 `USER.md`、`FACTS.md` 和待审推断。数据文件位置见 [本地数据与 Windows 运维](docs/03-chrome-and-windows-ops.md)。

## 检索与简报

项目共享检索使用 SQLite FTS5 trigram 和项目内的短词子串匹配。结果包含条目 ID、标题、正文片段、来源和创建时间。简报汇总已发布背景、Git 状态、待办与查询相关的事实，最终限制为最多 800 个估算 token。HTTP MCP 简报可按令牌附带已发布的全局偏好。REST 的网页简报还可使用个人记忆和最近跨端会话，具体条件见 [REST API](docs/01-interfaces-and-protocols.md#本机-rest-api)。

## 路由与委派

| 入口 | 内容如何到达执行器 |
| --- | --- |
| `ask`、`ask_agent`、Telegram `/route` | 选路后按需组装共享事实、记忆、Obsidian 及 Git 状态。配置的选路模型也可能收到问题和项目清单。执行失败时可尝试能力匹配的备用执行器 |
| `delegate plan`、`delegate run` | 先预览选定接收方与一次性文本任务包，再凭校验值派发 |
| `repo-delegate`、Telegram `/ask` | 依据项目外发策略分析。允许 `repo-write` 时生成一次性修改计划，由本人确认后执行 |

项目外发策略约束按该策略执行的仓库委派。普通路由问答可按自身配置调用已登记的本机 CLI 和云端 API。路由进入允许写入的仓库流程时，先生成冻结计划。CLI 工具限制、临时配置目录和文本脱敏都属于应用层控制。部署时需要独立评估操作系统权限、用户配置和执行器的网络访问。详见 [Telegram 与仓库委派](docs/02-telegram-and-delegation.md)。

## 数据存储

Hub 在仓库外分库存放私人笔记、已发布副本、待审建议、委派、鉴权、会话和索引。数据库文件使用当前系统账号的文件权限。SQLite 的日志模式取决于当前版本是否包含所需的 WAL 修复。升级前先停止写入并备份数据目录。

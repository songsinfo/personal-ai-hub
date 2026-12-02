# 本地数据与 Windows 运维

## 数据存在哪里

Windows 默认使用 `%LOCALAPPDATA%\PersonalAIHub`，macOS 和 Linux 默认使用 `~/.local/share/personal-ai-hub`。用 `--home` 或 `PAH_HOME` 可以指定目录。请将数据目录放在 Git 仓库之外，并控制该目录的文件访问权限。

| 文件或目录 | 内容 |
| --- | --- |
| `private.sqlite3`、`shared.sqlite3`、`inbox.sqlite3` | 私人笔记、已发布副本、待审建议 |
| `dispatch.sqlite3`、`auth.sqlite3` | 委派计划、项目策略、客户端令牌摘要和 Telegram 配对 |
| `episodes.sqlite3`、`obsidian_index.sqlite3` | 跨客户端会话与结构化记忆、Obsidian 检索索引 |
| `tasks.sqlite3`、`reminders.sqlite3` | 路由任务记录、到期提醒去重记录 |
| `config.toml`、`logs/`、`vault/` | 运行配置、日志和可选的 Markdown 镜像 |

部分文件只在使用相应功能后创建。SQLite 数据库未加密。修改配置可用 `config` 子命令或编辑数据目录下的 `config.toml`。仓库的 [config.example.toml](../config.example.toml) 提供可选设置的示例，`config show` 会掩盖密钥字段。`config log-dir` 可更改日志位置，`logs --tail 25` 查看近期记录。

`vault-sync` 把笔记和待审建议同步到数据目录下的 `vault/private/`、`vault/shared/` 和 `vault/inbox/`。私人 Markdown 镜像支持导回，`--no-import-private` 可跳过。数据库和镜像都改了同一条笔记时，同步会报告冲突并保留两版。可用 `show ID` 查看库中版本，合并后用 `edit` 保存并重新同步。

备份前退出 MCP 客户端并停止 daemon 和 CLI 写入，再复制整个数据目录。Obsidian 原稿、单独设在数据目录外的记忆输出及日志需要分别备份。

## Windows 后台运行

先按 [Windows 接入手册](04-windows-quickstart-v03.md) 前台运行并检查健康状态。

需要登录自启时，在 Windows 任务计划程序中为当前用户创建「登录时」触发的任务。程序填写已安装 Hub 的 Python 环境中 `pythonw.exe` 的绝对路径。参数填写 `-m personal_ai_hub --home "<已初始化的数据目录>" daemon run`，并将尖括号占位符替换为实际路径。先停止前台 daemon，避免占用同一个端口。

通过 Telegram 或远程 MCP 访问时，运行 Hub 的电脑需要保持在线。守护进程默认日志为数据目录下的 `logs/daemon.log`。

## 网页接入

项目早期的 Chrome 扩展已退役。已有客户端仍可使用 [本机 REST API](01-interfaces-and-protocols.md#本机-rest-api)。要验证支持 MCP 的网页客户端，可以走 [独立的虚构数据试用](browser-codex.md)。需要接入真实项目时，可使用 [Cloudflare Access 适配器](01-interfaces-and-protocols.md#cloudflare-access-适配器) 并单独授权。

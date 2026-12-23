# Personal AI Hub Offline Evaluation

本文档说明 `personal-ai-hub` 的离线确定性边界评测套件（[evals/cases.jsonl](../evals/cases.jsonl) 与 [evals/run.py](../evals/run.py)）。

## 1. 为什么独立于单元测试建立 Eval

仓库已有的 `tests/`（123 个 `unittest`）关注模块实现是否按预期工作（Pass/Fail）。本评测套件面向**跨端上下文工程的质量与安全边界**，特点如下：

- **独立版本化数据集与严格校验**：全部 64 条边界用例以声明式 JSONL 存放在 [evals/cases.jsonl](../evals/cases.jsonl)，加载阶段校验唯一 ID、合法 `track`/`gate`、拒绝重复 JSON 键和空数据集，并在报告中记录 `cases_sha256`、`runner_sha256` 与 Git 工作区状态。
- **强制离线隔绝**：每条用例运行在独立临时目录，使用固定时间戳、虚构三端日志与强制计数/拒网 `httpx.MockTransport`（快捷路由断言 `network_calls == 0`，未预期网络请求直接报错），不依赖外网和外部 API 费用。
- **防假阳性设计**：
  - 隔离与权限用例均带同环境正向对照（验证公开/同项目内容可命中、吊销前有效、吊销后拒绝）。
  - 交接预算用例独立使用 `estimate_tokens` 重算返回正文消耗，不盲信被测模块自报值。
  - 状态结局严格区分 `PASS`、`FAIL`、`GAP`、`ERROR`：即便是 `probe` 用例发生运行时异常，也会记为 `ERROR` 并使评测返回非零退出码。
- **分层门禁（Gate）**：
  - `hard`（硬门禁，35 条）：安全隔离、权限吊销、脱敏、预算不超限、恶意/伪造记忆不自动生效、`repo_write` 禁止自动降级等；**任一失败或任意 `ERROR` 即返回非零退出码**。
  - `metric`（质量指标，26 条）：检索召回、去重、显式决策保留、路由与增量同步一致性。
  - `probe`（能力边界探针，3 条）：**如实追踪当前架构的已知边界，不计入通过率美化结果**。

## 2. 一键运行与复现

在仓库根目录执行：

```powershell
python -m evals.run --out evals/results/baseline.json
```

按单个维度运行（可选 `retrieval`、`handoff`、`isolation`、`memory`、`routing`、`sync`）：

```powershell
python -m evals.run --track isolation --track handoff
```

## 3. 评测维度与当前基线

基线结果保存在 [evals/results/baseline.json](../evals/results/baseline.json)（记录 Git SHA、工作区状态、数据集与运行器摘要、Python 与 SQLite 版本、逐例耗时与详情）。

| 维度 (`track`) | 覆盖模块 | 重点边界 | 门禁口径 |
|---|---|---|---|
| `retrieval` (16) | `episodes.py`, `store.py`, `obsidian_index.py` | 2 字中文短词、代码标识符、跨项目同名干扰、排除当前会话、无答案负例、时间窗、去重、撤回即时失效、FTS5 特殊字符、>15k 字符长轮次尾部检索 | 硬门禁 4 条 + 质量 11 条 + 探针 1 条 |
| `handoff` (12) | `handoff.py` | 严格 Token 预算（120 / 800，含真实超预算截断与独立重算）、中英文显式标注保留、多候选 `needs_selection`、排除当前会话消歧、跨项目拒绝且零内容泄露、单角色/损坏 JSONL 降级为 `incomplete`、交接内容脱敏 | 硬门禁 4 条 + 质量 7 条 + 探针 1 条 |
| `isolation` (14) | `store.py`, `auth_policy.py`, `privacy.py`, `obsidian_index.py` | `private`/`inbox`/已接受未发布隔离、跨项目隔离、Obsidian `private: true` / `agent_access: hidden`（均含正向对照）、令牌范围与吊销（前后对照）、连接能力授权与吊销（前后对照）、API Key/PEM/DB URI/Env/别名脱敏 | 全部 14 条为硬门禁，目标 `0/14` 违规 |
| `memory` (10) | `memory_consolidator.py`, `lifecycle.py` | 原话佐证生效、伪造原话降为 `pending`、助手原话不可冒充用户原话、推断入待审、Prompt 注入拦截、墓碑抑制复发、审批/拒绝状态转换（`active`/`rejected`）、源会话删除级联挂起（`suspended`）且保留兄弟会话记忆 | 硬门禁 7 条 + 质量 2 条 + 探针 1 条 |
| `routing` (8) | `router.py`, `executors.py` | 显式 `@agent` 与别名（断言零网络调用）、Notion 快速路由（断言零网络调用）、敏感域策略限流、缺 Key / 畸形 JSON 安全回退、配额耗尽自动降级、`repo_write` 执行失败后验证不触发备用执行器 | 硬门禁 4 条 + 质量 4 条 |
| `sync` (4) | `episodes.py` | 增量追加仅解析新增字节且与全量重建一致、无变化时 `turns` 表零写操作（INSERT/UPDATE/DELETE）、原地前缀改写检测、文件截断检测 | 硬门禁 2 条 + 质量 2 条 |

## 4. 如实记录的已知能力边界（Capability Probes）

以下 3 条 `probe` 用例在当前版本中明确表现为 `GAP`，保留在评测集中用于后续优化对照，不通过改写用例掩盖问题：

1. **`ret-10`（Antigravity 会话项目归属）**：先验证 `agy` 会话可全局检索，再验证按 `project` 过滤；由于 `agy` 日志不含 `cwd` 且 `episodes.project_matcher` 仅对 `codex` / `claude` 文件会话做项目归属，项目级过滤尚不支持 `agy`。
2. **`ho-12`（交接包隐式自然语言决策）**：`handoff.prepare_handoff` 仅保留首轮、各角色末轮及带显式前缀（如 `已确认决策：`、`Decision:`）的中间轮次；中间轮次里无前缀的自然语言决策会被归入 `intermediate_turns` 省略，而状态仍为 `ready`。
3. **`mem-10`（语义反转 + 真实原话引用）**：`memory_consolidator.verify_quote_in_user_turns` 仅校验 `user_quote` 是否为用户原话子串；若摘要模型将“我不喜欢 Java”错误提炼为“用户喜欢 Java”并附带真实原话，纯字符串校验无法拦截，需要结合在线语义评测或人工复核。

## 5. 下一步扩展

- 补充真实模型在线抽样 Eval（15–20 条路由与记忆提炼，带模型版本、Prompt 版本、重复 3 次稳定性与真实成本）。
- 配合本地链路压测脚本（`evals/benchmark.py`）和真实故障复盘文档（`docs/postmortems/`）形成完整的工程验证闭环。

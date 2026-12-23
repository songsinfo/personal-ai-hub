# 长轮次静默截断复盘｜尾部决策为何搜不到

**结论**　旧版在写入 SQLite 之前就丢掉了单轮脱敏正文第 8,000 个字符之后的内容。若决策或代码变更只在末尾出现，全文索引和跨端读取拿到的都是同一份残缺正文。调大检索条数或交接预算都找不回它。

**证据边界**　依据 `git show 7aef2b0`（父提交 `34e3be2`）和当前源码做确定性复现。以下 Trace 全为虚构、脱敏数据，未使用线上告警、用户日志或真实密钥，无法据此估算发生频率或影响人数。交接降级来自后续提交 `80917ce`。

## 离线复现与故障 Trace

在仓库根目录运行，需 Python 3.11+，SQLite 支持 FTS5 trigram 和 `DROP COLUMN`。

```powershell
python -m evals.repro_long_turn_truncation
```

[脚本](../../evals/repro_long_turn_truncation.py)在临时目录生成一问一答。回复为 15,000 个填充字符加唯一尾标记 `TAIL_DECISION_MARKER_7AEF`。脚本复刻旧切片并移除长度列，保留完整源文件，再执行当前迁移和普通同步。仅用临时配置和数据库入口隔离第三方依赖，不运行历史二进制，不读取本机会话。断言失败时退出码非零。

| 阶段 | 入库字符 | raw_chars → original_chars | storage_truncated | 尾标记命中¹ | 页数 | 交接状态 |
|---|---:|---|---|---:|---:|---|
| 旧版切片模拟 | 8,000 | 无此列 | 无此标记 | 正文中不存在 | — | — |
| 仅升级库表 | 8,000 | -1 → null | true | 0 / 0 | 1 | incomplete |
| 从同一文件重建 | 15,025 | 15,025 → 15,025 | false | 1 / 1 | 2 | ready |
| 换成 250,025 字符的回复 | 250,000 | 250,025 → 250,025 | true | 0 / 0 | 21 | incomplete |

¹ 分别实测 FTS5 精确短语匹配和项目内 `search_sessions`。后者也有子串匹配路径，单看搜索命中无法证明 FTS5 已更新。

## 定位与修复

1. **写入。** 旧版 `parse_claude_session → _clean_dialog_text → sanitized[:8000]`，随后 `sync_episodes` 写入 `turns.content`，触发器 `turns_add` 只把该前缀送入 `turns_fts`。`7aef2b0` 将单轮上限提高至 250,000，并让三端解析器通过 [`_clean_dialog_message`](../../personal_ai_hub/episodes.py#L181) 同时返回正文和长度。
2. **迁移。** [`_upgrade_episodes_db`](../../personal_ai_hub/episodes.py#L130) 给缺列旧库补 `raw_chars`。短记录取现存长度，≥8,000 的记录置 `-1`，因为恰好写满与被裁剪无法区分。读取时保守返回 `original_chars=null` 和 `storage_truncated=true`。新写的恰好 8,000 字符有已知长度，标记为 `false`。解析器版本变化使普通同步重新解析未变文件。**迁移只能标出疑似截断，恢复正文依赖完整源文件。**
3. **读取。** 调用 [`get_session_turns`](../../personal_ai_hub/episodes.py#L1263) 时固定 `session_id` 和 `turn_index`，将 `next_offset` 传回 `char_offset`。默认每页 12,000 字符，重建样本两页拼接为 12,000 + 3,025。超限样本最后一页 `has_more=false` 只表示已读完库中正文，调用方仍需检查 `storage_truncated` 才能发现缺尾。
4. **交接。** [`prepare_handoff`](../../personal_ai_hub/handoff.py#L66) 直接查库，对候选轮次调用同一 `_resolve_storage_meta`。三组均因预算出现 `shortened`，仅重建组保留尾标记并返回 `ready`。另外两组在 `omitted` 追加 `storage_truncated`，状态降为 `incomplete`。未入选的中间轮次不在这项检查内。

## 取舍、回归与剩余风险

- **脱敏边界。** 普通输入的 `raw_chars` 取脱敏后长度。清洗后已超限时记录裁剪前的清洗长度，最多取前 250,000 + 16,384 字符先脱敏再裁剪。[`PrivacyGatekeeper`](../../personal_ai_hub/privacy.py#L80) 将窗口内未闭合的 PEM 私钥从起始标记遮到窗口末尾。规则匹配仍可能漏掉未知格式。
- **容量边界。** 250,000 容纳本例长回复，同时限制单轮正文、脱敏扫描和 trigram 索引增量。该值没有最优性压测依据。超限尾部仍需回源核对。后续应按轮次长度测量 `episodes.sqlite3` 与 FTS5 占用、重建耗时和查询延迟，再决定是否分块存储。
- **回归分工。** [采集测试](../../tests/test_memory_harvester.py#L393)覆盖分页拼接、解析器升级重建和超限标记，[边界测试](../../tests/test_memory_harvester.py#L618)覆盖跨窗口 PEM 和新旧 8,000 字符语义。[`ret-16`](../../evals/cases.jsonl#L16) 是[检索质量指标](../evaluation.md)，[运行器](../../evals/run.py#L310)只检查尾词能否召回目标会话。上述脚本另验索引、逐页原文和交接降级。

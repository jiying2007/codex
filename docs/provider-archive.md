# Provider 自动候选归档

非平凡任务启动时，Agent 自动按 [Execution Policy 自动 intake](execution-policy.md) 执行 `execution-policy ensure`，绑定真实请求临时文件、准确当前线程、实际任务模式与验收项，回读后实施；无需重复请求授权。归档操作在产生有证据的耐久结论后执行，不代替 intake 或项目验收。

日常低风险、脱敏、可复用结论已获得本地 candidate-only 登记授权，Agent 自动执行，无需逐条人工确认：

```bash
rtk bash ~/codex/scripts/knowledge-provider.sh archive \
  --require-workspace --cwd "$PWD" \
  --subject project:knowledge-hub --source /tmp/reusable-conclusion.md \
  --kind validation --sanitized --apply
```

上例从 Knowledge Hub 仓库根目录执行。常规项目会话先用实际仓库根目录调用 `context --cwd <项目仓库绝对根目录> --task-type archive`，核对执行主体和归档资格。归档使用同一目录、显式 `--subject` 和 `--require-workspace`。临时源码或构建目录里的查询不改变归档主体。跨项目检索可用 `--retrieval-project`。正文只保存脱敏的结论和证据，Provider 仍会扫描秘密和原始材料。

接入新工作区时使用 `register --connect --project <项目 ID> --name <显示名称> --cwd <项目仓库绝对根目录> --declaration-file <真实请求文件>`。先 dry-run，随后用明确授权执行 `--apply`。按 `CONNECTED` 和 `persisted=true` 确认接入。对于 `DECLARATION_UNATTESTED`，核对当前线程真实请求和声明凭据。已登记项目重跑可以省略 `--name`。需要登记版本库身份时同时传入 `--repository-id` 和 `--remote-url`。

`context --help` 返回只读结构化帮助；`status` 的 context capability 给出合法 `task_types`，普通分析使用 `general`。任务类型不接受 `analysis` 或其他自行命名的别名。参数错误保持 `BLOCKED/SCHEMA_INVALID`。路由诊断可以包含期望项目、解析出的项目及目录摘要。回执不回显原始路径或凭据。

会话结论分别报告查询成功与否、`authority_lanes` 的权威/候选内容、归档操作及回执。`context` 不写入长期知识；未执行 `archive` 时无需持久化回执。查询成功但只有 reviewing 内容时，应说明“查询成功，命中待复核候选，未取得已发布权威事实”；不得因此报告工具不可用。只有 archive/reconcile 的明确成功与 `persisted=true` 才支持候选归档成功声明。

不传 `--apply` 或传 `--dry-run` 时只规划，返回 operation 和预测内容 hash；受治理执行器用 `--expected-content-sha256` 冻结计划。Provider 按 candidate-only 策略核对类型、主体与 registered owner；正文、registry、追加操作账本及派生索引在同一事务写入。当前回执为 `knowledge-provider.operation-receipt/v4`，公开 `reconcile` 使用调用方批准的内容 hash 验证持久化。

- `PLANNED`：未持久化，不可声明归档成功。
- `ARCHIVED` 且 `persisted=true`：已写入 reviewing 候选，回执绑定 item、operation、source/content hash。
- `ALREADY_ARCHIVED` 且 `persisted=true`：相同输入已存在并通过回读，重复执行不写入。
- `BLOCKED`、退出码 2：提交前阻断；`UNKNOWN` 表示调用后持久化状态未确定，禁止盲目重试。`CONFLICT` 表示正文或治理账本漂移，需要审查。对账没有批准的 hash 时只返回 `PRESENT_UNVERIFIED`。

允许 validation、debug-record、runbook、audit、codex-session、project-archive 和 external-source-note；decision、standard、专利和授权记录继续人工审查。候选保持 reviewing、AI 标记和待复核状态，不自动 active，不产生人工或 owner 签名。

原 proposal-route 策略仍为 disabled/shadow/report-only。新 archive 操作有独立 candidate-only 权限，不靠打开 shadow 开关获取写入能力。活动采集不替代知识归档回执。关闭 Hub policy 的 `enabled` 可暂停自动归档；已写入事务提供 before 备份与恢复日志，不能回退无关用户改动。

`knowledge-provider.sh status` 返回逐操作 capability。入口存在不授予写权限，失败使用脱敏 `reason_codes`。Native 在调用前后核验发布锁绑定的完整执行文件清单；漂移在提交前返回 `BLOCKED`，写调用后无法确定则返回 `UNKNOWN`。Hub 使用独立 `local/provider-principal.json`，不依赖日报开关，不从 Git、目录或聊天身份推断主体。

没有 Git、没有 commit 或没有 remote 的目录可使用显式主体、逻辑 workspace 或经授权的本地绑定。源文件观测由 `capture-source` 的显式 allowlist 完成；observed hash 不认证历史验证。跨项目归档和主体转移必须有精确 grant；assign 必须给出 `--from-subject` 和批准的非空内容 hash。历史操作不可改写，metadata 工作流在同一事务追加新的验证记录。当前运行时不保留旧版本分发、旧归档接口或迁移工具。

自动化是 Agent 任务执行约定，未安装后台定时任务。个人主体不从 owner、Git、路径或聊天身份推断。

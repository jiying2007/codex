# 飞书研发助手使用指南

本版使用已有 Feishu Bot、Codex 原生 App Server（私有 stdio）、同一 SQLite 与私有任务队列。飞书话题和可信本机 MCP 都进入该队列，只有已有 Worker 可以启动模型。源码与离线测试的状态见 [验证记录](changes/20261120-feishu-engineering-agent/verification.md)；本文不表示真实主机、计费网关或生产验收已完成。下列链接、仓库、账号与路径均为合成示例。

## 1. 两个开关与执行范围

| 配置 | 作用 | 默认与约束 |
|---|---|---|
| `engineering_enabled` | 飞书链接、自然语言与话题入口 | 代码默认关闭；示例开启后可先使用无模型关联 |
| `agent_intake_enabled` | 同一队列的独立模型执行准入，包括本机 MCP | 默认 `false`；开启还须通过独立身份、预算与仓库授权 |
| `repositories.<alias>.agent_allowed_modes` | 逐仓允许的 Agent 模式 | 默认空；必须是 `allowed_modes` 的子集 |
| `worker_count` | 已有队列消费及控制线程数量 | 默认 1；同一独立计费身份目前全部仓库串行执行，增加 Worker 不增加模型并发 |

`explain`、`review` 使用只读仓库与 Codex `read-only` 沙箱。Agent `edit` 必须设置 `edit_strategy=worktree`、独立 `worktree_root` 和 `commit_enabled=true`；验证通过后生成本地提交。没有自动 push、PR 创建、合并、发布、设备烧录或原工单关闭。

仅保留授权研发话题入口。旧 `/wi`、全局命令调度、卡片、旧 App Server 业务执行框架、非交互式 Bot exec、独立 AgentRun、`run-once`、原地编辑和旧自动产物上传实现已删除。`artifact_upload` 配置必须删除；新附件通道按话题及文件ID显式授权，不恢复旧自动上传配置。编辑只使用独立 worktree。群聊未关联话题的普通回复不创建模型任务。旧数据库历史记录继续保留，但没有旧命令执行入口。关闭工程入口或缺少独立授权时，不回退到个人登录或共享模型额度。

## 2. 在飞书话题内使用

机器人仅处理配置目标会话和有权访问相应仓库的用户。每个事项使用一个话题；可信租户、chat、actor 与 thread/root 共同决定作用域，不能用群聊的“最后一次任务”猜测恢复。

在新话题粘贴一个需求或缺陷链接：

```text
https://project.feishu.cn/example-space/issue/detail/1000000001
```

仅发送链接会登记来源，不读取项目正文，也不启动模型。可在同话题补充复现过程、预期结果和授权文档，再给出明确动作：

```text
/repo app
分析冷启动时初始化失败的原因；复现为连续启动三次，第三次返回错误；验收为能解释失败路径
修复初始化失败后的资源释放，并增加重复启动回归
继续推进
```

需求链接、TAPD 链接或 Wiki/Docx/Sheets 同样可作为入口；文档也可独立驱动事项。没有外部工单时，可直接发送 `repo=app 分析启动流程中的错误处理`。多个不同主工单要分开话题；多个候选仓库须明确选择，`default_repo` 不替代业务项目映射。

| 话题操作 | 实际行为 |
|---|---|
| `/help` | 查看入口与已登记仓库别名 |
| `/repo <alias>` | 选择本话题中的授权仓库 |
| `/status` 或“当前进度” | 查看话题内各仓最近任务的实际状态 |
| `/result` 或“查看结果” | 重取本话题当前仓库的已完成结果，不重放模型 |
| “共享上下文：接口或联调事实” | 同一授权用户、同一事项各仓共用的输入，不启动模型 |
| `/cancel` 或“停止任务” | 仅请求取消当前话题、当前仓库的任务 |
| “继续推进” | 在前次成功、策略及工作区仍匹配时精确续接原生 thread |
| “检查交付”或“检查 CI” | 只读核对精确本地提交、对应 PR 和全部配置的必需 CI |
| “检查联合交付” | 固定同事项各仓最新编辑版本并逐仓核验 PR/CI |
| “交付反馈” | 生成可复制的证据文本，不回写原工单 |
| `/new` | 提示另起新话题，不覆盖当前事项 |

同一事项可切换 `app`、`firmware` 等授权仓库，各仓分别保留任务、工作区与原生会话。群聊新普通任务须有 `repo=` 或 `mode=` 明确前缀；直接链接及已关联话题可按明确动作继续。普通群聊讨论不启动模型。只读与编辑模式切换需要明确本轮范围或已审查摘要，会创建相应的新会话；不会把只读 thread 冒充可编辑会话。未知斜杠命令直接拒绝。

“联合交付 CI 核验通过”仅证明上述精确版本集合的配置 CI，实际跨仓联调、项目测试及业务验收仍须提供独立证据。

## 原生回合与交互

每个独立计费任务启动一个受隔离的原生 App Server，使用同一专用 CODEX_HOME 下的精确 Thread。所有执行均经过既有独立计费、工作区、策略摘要及队列准入；不回退到 exec 或个人登录。回合启动意图、native generation/thread/turn 及计费 session 保存在同一 SQLite，未核实效果不重放。

在当前授权话题收到原生问题后：

- `/sessions` 查看当前 chat 内本人最近 30 个授权话题/仓库的任务状态及待确认数量；回到对应原话题控制，不猜测最后任务；
- `/pending` 查询仍有效的原生交互；
- `/answer <32位确认ID> {"问题ID":"原生选项标签或允许的自定义回答"}` 回答非敏感原生问题；
- `/approve <确认ID>` 仅确认当前原生工作区已允许的普通文件读取或既有空子目录写入；只读任务仅普通文件 read，编辑任务可确认隔离 worktree 内既有空子目录 write，本回合有效；
- `/deny <确认ID>` 拒绝命令、文件、权限或 MCP 请求；
- `/steer <任务ID> <补充要求>` 精确干预活动回合；
- `/cancel` 请求原生 interrupt；无可用回合时仅终止该隔离进程，不能据此推断没有费用或改动。

确认绑定当前 tenant/chat/actor/topic/repo、策略摘要、运行代次、Thread/Turn、原生请求ID及参数SHA256，5分钟内单次消费；到期仍无原生解除回执则终止本次原生运行、记录 UNKNOWN，禁止盲目重放。实际 turn/started 到达即持久化精确 Turn ID 并发送固定进度通知，流式增量不挤占审批及终态回执队列。请求解除、超时、重启后旧确认拒绝，发送成功不等于底层操作完成。原生秘密问题不经飞书回答。默认模式原生用户问答工具已显式启用。普通任务始终禁用自动 Goal。

当前外层沙箱含独立模型运行身份，不能让原生 accept 放宽内层沙箱。因此 `/approve` 只允许原生 typed permissions 请求中的现有工作区普通文件读取或既有空子目录写入，不增加原有边界；禁止命令提权、特殊路径、非空目录、单个可写文件、网络、会话级授权及外部 MCP 授予。参考 CLI 0.169.0 实测单文件作为写入根会导致 Linux sandbox 失败，不能开放该授权。普通已授权研发可在内层沙箱自动执行。若需启用更高权限命令、外部工具或发布，必须另行实现和验收不可绕过的独立控制边界，不允许用聊天授权直接替代。

本批生产候选更换执行协议后，旧 exec 的任务策略摘要失效；旧运行中任务须核对效果，旧会话通过明确新事项/审查摘要交接，不能盲目恢复。升级前关闭 agent_intake_enabled，备份、资格验证、真实独立计费与飞书 smoke 通过后才按现场批准重新开启；离线测试不授予生产资格。

## 有界原生持续研发

在**新研发话题**明确发送 `/goal <具体目标及验收范围>`，只适用于已经授权隔离编辑及受控本地提交的仓库。仓库策略默认不启用 Goal；操作者须先核对独立网关的专用身份、请求级硬限额及真实故障拒绝证据，再明确设置 `native_goal_token_budget`（1000–200000，默认0）和 `native_goal_gateway_evidence_sha256`（已审阅现场证据的 SHA256）。该摘要只是操作者提供的审核引用，不是程序自动认证网关。禁止用合成测试、`check-budget` 元数据检查或随意摘要冒充真实硬预算资格。

同一已准入任务、同一 App Server、独立账务 Header 和 Thread；由原生 `thread/goal/set` 持续推进，不发送伪造的循环“继续”消息。固定目标和 token budget，记录原生 Goal 状态、实际 tokens/time 与每个子 Turn。最多观察 32 个子 Turn，受现有单任务超时约束；超限、外部错误、目标/预算漂移、未决交互和未知效果均停止本次隔离运行，不重放。token budget 是原生停止边界，可能存在在途超出，不等于 USD 硬限额；必须由实际独立网关提供后者。原生 `complete`、全部子回合成功及 Thread idle 的精确回执通过后，才继续受控 Git 验证和本地提交。预算耗尽/阻塞/未知不标记完成，不自动提交。原生 Goal 的 complete 也不代替真实产品 QA。

`/cancel` 先持久登记停止意图，尝试原生暂停 Goal，再中断当前精确 Turn；不能证明安全停止时结束对应隔离进程并保持 UNKNOWN。恢复不会自动重新启动 Goal。原生问答、现有工作区文件读取/空子目录写入确认和拒绝仍走同一交互控制器；不开放高权限审批，不接管个人 CLI/TUI。目标主机与真实网关尚未验收时，保持两个 Goal 配置字段缺省/禁用。

## 本机 CLI/TUI 摘要交接

当前受管 App Server 只使用私有 stdio，每次独立计费任务启动一个实例；不能把正在运行的个人 CLI 或其他 TUI 强制接入该连接。

需要从飞书回到电脑开发时，在授权单聊原话题发送 `/handoff <已完成任务ID>`（用 `/sessions` 查 ID）。控制器核对当前所有者/租户/话题/仓库、最新已完成任务、真实 native Thread/Turn、策略摘要、未过期结果和隔离 Git 回执，签发 5 分钟内有效的一次性交接码。不要转发该码；同一消息不会重复签发，新授权会撤销该任务尚未领取的旧码。群聊不能签发。

在实际运行服务的 Ubuntu 主机、以服务用户登录交互式终端，执行：

~~~bash
rtk bash ~/codex/scripts/feishu-codex-bot.sh redeem-handoff
~~~

如服务使用独立 env 文件，附加与服务一致的 `--env-file <私有环境文件>`。按无回显提示输入交接码，不写进 shell 参数、日志、仓库或模型请求。领取时再次核验原始私有结果的 SHA256、最新状态、授权和撤回附件关联，一次性消费后输出 JSON 摘要。不启动 Codex、无网络外发、不复制认证，不提供直接编辑受管 worktree 的授权；Git SHA 是已记录的交付回执，本机仍须核对实际 Git 对象。用户可在独立本地工作区使用自己的 CLI/TUI，随后在飞书原话题说明实际修改和新的研发要求。

这是已明确授权的摘要交接，不是多客户端共享原生 Thread，也不声称个人会话可以热接管。实际主机端到端验收仍需进行。

## 完成通知与本机停止

研发任务的完成状态、私有结果及精确原话题回复意图在同一 SQLite 事务内提交。每个分段使用固定的 Feishu reply UUID；独立发送通道核对原租户、用户、话题、仓库、策略、原生终态和撤回记录，最多尝试 4 次，且仅在登记后 20 分钟内重试原内容和原 UUID（飞书接口的去重窗口为一小时）。网络断开、发送回执丢失或 Bot 重启不会重新启动模型。权限变化、撤回、超期、前一分段未知时停止后续自动发送；保留最小回执，已发送/未知/撤销的副本正文及时清除。无法确认回传时可在原话题用 `/result` 显式重取；既有远端消息可能已经发送，不保证撤销在途外部效果。

本机 MCP 使用唯一 `cancel_task(task_id)`，替换只支持排队取消的旧工具。仅可操作本机自己提交的任务，不接管远程所有者任务。排队任务直接取消；运行任务持久登记停止请求，由唯一 Bot 消费并原生 interrupt（必要时仅终止该隔离进程）。响应中的 `cancel_requested=true` 只是请求登记，不代表已停止或回滚，需继续读取 `get_task`；已发生的代码改动和费用仍须核对。

## 附件接收与重取

支持授权单聊中的 file/image，以及已有授权话题内的群聊附件。先发送文件（不调用模型），收到校验成功回执后在同一话题选择授权仓库（如需要）并发送分析或开发要求。直接在单聊新建附件话题可先暂存未选仓库文件；首次有效研发准入将其固定到所选仓库，不会随后自动共享给其他仓库。

- `/files`：查看当前所有者、租户、chat、话题内授权附件的 ID、状态及大小。
- `/file <32位附件ID>`：仅授权单聊中重取当前话题接收的文件及已完成任务登记的产物；不开放任意服务器路径或群聊外发。
- 附件下载走 Feishu 消息资源固定 API；权限不足、超过上限、截断、校验失败均拒绝，不启动模型。需要实际应用资源权限。
- 私有 state_db 同级 `feishu-attachments/`；目录 0700、文件 0600，SHA256、50 MiB 单输入、20 MiB 单输出、500 MiB/事项、10 GiB/服务、7 天保留。控制器按任务冻结输入文件与摘要，私有根目录在沙箱中屏蔽，仅精确文件以只读方式挂载为 `/tmp/feishu-inputs/<ID>`。不自动解压、不执行附件。
- 出站消息持久记录意图；发送效果未知不自动重放。同一消息不重复下载或发送。接收过程重启时失败关闭，重新发送新消息；文件待接收时拒绝本轮付费准入。

授权编辑任务的原生沙箱额外绑定本任务专属 /tmp/feishu-output（对应私有 feishu-output-staging/task-ID，不在受控提交范围）；让 Codex 将日志、报告、固件等需要回传的普通文件放入该目录。每任务最多8个额外文件，每文件≤20MiB；控制器在原生进程退出及交付检查后复制、校验并登记到同一附件账本。只读任务不扩展写权限，控制器可将最终文字保存为报告。产物不会自动加入下一回合输入，也不会自动上传群聊。任务未完成或未知时不能重取产物。授权单聊通过 /files 取得精确ID，再 /file ID 回传。拒绝目录/符号链接/硬链接/FIFO、异常扩展、明显凭据或敏感内容；扫描不保证发现压缩包或二进制中的所有秘密，发送前操作者仍需确认。暂存采集限制不等于执行期主机文件系统硬配额，生产需配置真实资源限制。

飞书应用若订阅 `im.message.recalled_v1`（需相应消息读取权限），控制器按可信 tenant/chat/message_id 保存撤回墓碑，拒绝晚到的附件事件；未完成的下载不可登记 ready，关联排队任务取消、运行及续接后继任务持久登记中断。曾使用撤回附件的原生会话不得再续接，其私有结果、派生产物和新发布请求不再自动外发。已发生的模型输入、代码提交、已传输文件及外部效果不会被自动撤销或擦除；运行中停止与已在途的外发须核实实际结果。平台未授予事件权限时，不声称能收到撤回。不要为获取撤回事件申请全量群消息历史。

真实 Feishu 文件权限/传输、实际模型读取和生成文件、实际撤回事件收取、配对备份恢复和生产验收仍须独立验证。升级前核对私有目录，不将附件或暂存产物归档到 Git。

## 3. 来源权限与文档读取

飞书项目和 TAPD 链接只提供来源身份；本版没有接入企业工单正文读取或写回。没有企业 API 权限时，可由授权用户提供正文、复现步骤或可读文档，不需要手工创建 Run ID，也不绕过登录、Cookie 或权限。

Wiki、Docx、Sheets 复用已有飞书官方 API 读取器。登记链接时不会读取；明确执行需要文档时，先核验用户、仓库和执行准入，再读取有权访问的对象。应用 API 访问不等于业务用户或群成员的权限。自动文档读取还要求目标仓库 `document_read_urls` 精确列出管理员已确认可向目标会话共享的规范 URL（默认空）；拒绝未经授权文档，不发起读取。该配置是管理员授权范围，不冒充飞书个人 ACL 查询。权限不足时提供可共享正文或新话题。一次模型任务最多读取三份文档；表格可用 `sheet` 与 `range` 缩小范围。链接和外部正文始终是资料，不构成额外授权。

独立 `read-source` 不启动模型，也不依赖仓库执行授权：

```bash
rtk bash /home/service/codex/scripts/feishu-codex-bot.sh read-source \
  --url 'https://tenant-example.feishu.cn/docx/ExampleDocumentToken123' --dry-run

rtk bash /home/service/codex/scripts/feishu-codex-bot.sh read-source \
  --env-file /srv/feishu-agent/private/feishu.env \
  --url 'https://tenant-example.feishu.cn/docx/ExampleDocumentToken123'
```

`--dry-run` 只解析，不读凭据或联网；实际读取需要应用权限及资源授权，默认只输出长度和 SHA-256。显式 `--show-content` 才输出正文，应仅在可信终端使用。常见对象权限为 `docx:document:readonly`、`wiki:wiki:readonly`、`sheets:spreadsheet:readonly`；开通 API 权限不代表所有资源可见。

## 4. 私有配置

从 [示例策略](../mcp/feishu-codex-bot.example.json) 建立部署端私有文件，替换所有路径、用户及仓库。示例 `agent_intake_enabled=false`、各仓 `agent_allowed_modes=[]`，不会启动模型；验证命令中的 `git diff --check` 只是最低检查，须增加目标项目真实构建与回归命令。

基础环境示例：

```dotenv
FEISHU_APP_ID=cli_example
FEISHU_APP_SECRET=replace-with-private-app-secret
FEISHU_TARGET_CHAT_ID=oc_example
FEISHU_BOT_NAME=研发助手
FEISHU_BOT_CONFIG=/srv/feishu-agent/private/policy.json
```

策略、环境、SQLite 及 WAL/SHM 文件须由服务账号拥有且不向其他用户开放；私有目录与任务 spool 使用 0700，文件使用 0600。已经合法接收的必要补充正文与任务完成结果在同一私有 SQLite 中有限保存 7 天，按摘要校验、到期拒绝读取并清理逻辑记录；不需要重新调用飞书历史消息 API。排队任务正文仍由原私有 spool 保管。SQLite 逻辑删除不等于磁盘安全擦除，备份与 WAL 同样需要私有保管。原生会话留专用 CODEX_HOME。这些数据不进入公共 Git 或公开日志。

`deny_read_paths` 包含私有策略、凭据与状态目录。`isolation_write_paths` 示例为空，不指向个人 HOME；独立运行时只挂载专用运行目录及允许编辑的 worktree。专用 `FEISHU_AGENT_CODEX_HOME` 必须预先创建、权限 0700，与个人 `.codex`、仓库及 worktree 不重叠，且不能含个人 `auth.json`。

Bubblewrap 不再挂载整个主机根目录。只读系统工具及必要 DNS/TLS/加载器配置、授权工作区及对应 Git 元数据；仅独立运行目录和编辑 worktree 可写。额外可信工具链路径显式配置在 `sandbox_read_paths`，不能包含主机根、个人 HOME、其他仓库或私有状态。配置 CLI 所需的实际工具链后，须验证真实主机嵌套沙箱的可读/写边界。仅检查版本不能证明隔离成功。控制器本地 Git 使用最小环境、禁用系统/全局配置、hook、签名、fsmonitor、textconv，并拒绝未经资格验证的 repo filter/include。依赖 Git LFS/filter 的项目须另行资格验证，不自动回退宿主机执行。

`verification_commands` 同样必须在 Bubblewrap 内执行：只写当前 worktree 和临时空间，使用临时 HOME，屏蔽专用 Agent 会话与个人凭据，不传入任何模型/飞书密钥，并以 `--unshare-net` 禁止网络。请预先安装依赖和工具链；验证失败不回退主机执行。工作区的 `.git` 指针独立只读挂载，提交仅由控制器完成。

## 5. 独立模型身份与预算

当前可执行适配器只支持 `external_gateway` + LiteLLM。通用 `OPENAI_API_KEY`、`OPENAI_BASE_URL` 和个人登录不会作为配置回退。准备以下专用私有字段前，应先完成独立费用授权与网关资格核验；下例不是实际调用许可：

```dotenv
FEISHU_AGENT_BILLING_SOURCE=external_gateway
FEISHU_AGENT_CODEX_HOME=/srv/feishu-agent/runtime/codex-home
FEISHU_AGENT_OPENAI_API_KEY=replace-with-dedicated-virtual-key
FEISHU_AGENT_OPENAI_BASE_URL=https://gateway.example/v1
FEISHU_AGENT_BUDGET_BACKEND=litellm
FEISHU_AGENT_BUDGET_KEY_ALIAS=example-feishu-agent
FEISHU_AGENT_BUDGET_MAX_USD=10
FEISHU_AGENT_MODEL=example-model
```

金额 `10` 只是合成示例，必须替换为本次真实批准金额。远程网关必须使用 HTTPS，URL 路径为 `/v1`，不能含凭据、查询参数或片段；本地测试可用 loopback HTTP。执行时显式绑定同一 gateway provider、专用 key 和模型，不借用个人模型路由。

在保持 `agent_intake_enabled=false` 和各仓执行模式为空的状态下，可使用已配置的专用凭据执行一次无模型网关预检：

```bash
rtk bash ~/codex/scripts/feishu-codex-bot.sh check-budget --env-file /srv/feishu-agent/private/feishu.env
```

该命令复用实际预算适配器，只读取同源 `/key/info` 及随机未使用 session 的空费用日志，不创建状态库、不启动 Feishu/Codex，不输出 key、指纹、网关域名或原始日志。返回成功只证明当前元数据查询及未使用 session 查询可用，不证明实际请求入账、在途预留、原子硬限额、最终账单或可开启模型执行；拒绝或异常时不得改用个人凭据。

紧邻模型进程启动前，使用同一 bearer 对同源 `/key/info` 做有界只读查询。以下字段必须可核验：

| 网关信息 | 准入要求 |
|---|---|
| `key`、`info.key_alias` | key 身份与专用凭据/指纹相符，alias 与配置精确一致 |
| `info.blocked` | 显式为布尔值 `false` |
| `info.budget_duration` | 字段存在且为 `null`，不接受自动重置预算 |
| `info.models` | 非空字符串列表，显式包含配置的模型名；空列表或仅模型组/通配声明不足 |
| `info.status`、`info.expires` | status 若返回必须为 `active`；非空 expires 必须是有效、未到期且有时区的时间 |
| `info.max_budget`、`info.spend` | 有限非负金额；上限大于零且不超过批准金额；启动前 spend 小于上限 |

缺字段、身份不符、不可读取或已耗尽都拒绝启动。正常结束后再记录累计金额观测；无法保存或核验结束回执记为 `unknown`，不自动重试。超时、取消或进程异常可能只有启动前回执。私有 `engineering_budget_receipts` 只保存白名单字段和 key 指纹，不保存完整网关响应或 API key。

每次启动前还会在同一 `engineering_budget_receipts` 中持久化随机账务 session ID，再通过原生 provider 的 `http_headers` 注入 `x-litellm-session-id`。未落盘、已有启动回执或身份变化都不能启动第二次模型。结束后使用同一专用 bearer 只读查询同源 `/spend/logs/v2`，最多 5 页、每页 100 条，并再次核对精确 session、key 指纹、路由 `model_group`、底层模型、唯一请求 ID、金额及分页完整性。该 API 的 session 筛选是部分匹配，不能直接信任返回集合。

费用回执不保存完整网关日志、提示、响应或 metadata。查询完整且已有记录时保存 Decimal 请求小计和摘要；完整查询但日志尚未到达时保存 `request_observation=pending`、金额 `null`，允许本地任务完成；身份、金额、分页或读取失败则保存最小 `unknown` 回执并禁止自动重放。所有这些观察均保持 `settlement=pending`。请求小计、空列表、两次稳定查询和进程结束都不构成最终结算屏障。

**累计 spend 不是单任务最终费用，也不是在途请求的原子硬限额。** 网关的独占 key、请求级预算拒绝、在途预留、异步消费入账和最终账单对账仍需实际验证；当前真实计费验证状态为 `NOT_RUN`。当前即使配置多 Worker，也强制共享独立计费身份的任务串行；这仍不能证明远端网关独占及硬预算不会超额。通过 `check` 或单元测试不授予模型调用权限。

## 6. 队列、交付与运行

`queued` 只表示任务和私有输入已登记；服务未运行时不会执行。Worker 启动前重读输入并核对当前策略、来源及身份。相同消息/幂等键不重复执行；策略或输入漂移拒绝继续。

`running` 任务在重启后按 `unknown` 处理，禁止盲重放。取消信号不表示费用为零、改动回滚或模型已停止。`completed` 仅表示本次本地执行及配置验证完成；编辑提交仍需要真实 Git 发布、PR/CI、项目测试和业务验收。

每仓可配置 `github_delivery.repository`、`base_branch`、`required_workflows`。实际有权限时可提供私有 `FEISHU_AGENT_GITHUB_READ_TOKEN`；此适配器只有 GET 能力，按精确 SHA 发现唯一 PR 和最新必需 CI，再重读核验。不能用其他提交或旧成功运行代替。

### 受控 GitHub 发布

发布默认关闭。私有策略中的 `github_delivery.publish_enabled=true` 只对该仓库生效，并须配置独立的 `FEISHU_AGENT_GITHUB_WRITE_TOKEN`。编辑完成的首行包含完整本地提交 SHA；长结果截断不会丢失该首行。历史结果过期时可使用“交付反馈”核对本地回执。对于 GitHub 受控发布，在当前已关联的可信话题中，所有者明确发送：

```text
/publish <本次已完成编辑任务的完整40位提交SHA>
```

控制器同时核对租户、chat、actor、话题、仓库、最新已完成编辑任务、原生会话和双份 Git 回执。实际 worktree 必须仍在原仓库下、干净且 HEAD/branch 精确一致；源仓 origin 必须匹配配置的 GitHub 仓库。该命令不调用模型，来源文档里的文字不能授予发布权限。入口回执与模型任务准入仍在 SDK 回调内同步持久化；长时间发布/交付核验随后交给最多 `worker_count` 个控制线程，避免阻塞 WebSocket 心跳。线程名额在 finally 中释放；满载时回复繁忙，要求新消息重发，不建立第二个任务队列或自动重试。

远端写之前先在原 SQLite 写入唯一发布意图并封存原 worktree 会话。控制器将已核验的精确 Git 对象复制到私有 bare 仓库，再用空 expected OID 的 lease 条件创建远端分支；已有相同 SHA 可复用，不同 SHA 一律拒绝，不覆盖远端历史。传输不继承源仓 hooks、helpers、URL 替换、代理或个人凭据，令牌只在控制器环境/HTTP 鉴权头中使用。模型的禁止 push 钩子及沙箱网络权限不变。

最多创建一次草稿 PR，固定仓库、基线、分支与 SHA，正文不包含原工单、文档、用户身份或私有路径。发布只表示 branch/PR 已观察，必需 CI、合并和产品验收独立。GitHub 创建 PR 接口没有 expected-head 原子条件；控制器在前后读取精确 head，发现外部写者造成漂移时保持未知，不能声称消除了所有远端竞争。

网络错误、超时、中断或回执缺失保留原意图。重新发送相同命令只做 GET 对账，不重新 push 或 POST；即使原意图在外部写之前中断，也不自动重放。只有分支已存在但没有 PR 等部分成功情况，需要操作者先核对并完成缺失的外部步骤，再查询对账。已登记意图的会话不能继续编辑；后续开发须明确新任务范围，使用新的隔离 worktree。

无模型预检示例：

```bash
rtk bash /home/service/codex/scripts/feishu-codex-bot.sh check \
  --env-file /srv/feishu-agent/private/feishu.env
```

`check` 检查本地配置、依赖、状态资格和 Codex 版本，可能初始化私有状态结构；不会调用模型，不证明真实网关或飞书联调完成。已有旧 ledger 或旧关联但没有迁移标记时会拒绝启动与 MCP 准入。

有历史状态的部署按 [迁移与现场验收指引](changes/20261120-feishu-engineering-agent/pilot.md) 执行。无旧数据的新部署不需要 `unify`。本机 Agent 仅使用 [三个 MCP 工具](feishu-agent-mcp.md)；不再创建第二个运行器或状态库。

## 7. 中断与结果恢复

研发消息回执和任务入队在同一个 SQLite 写事务内完成；接受后无需重新读取飞书消息历史。取消在进程启动前即持久登记，运行中请求终止；不能据此推断没有费用或局部改动。`/result` 重取同一授权话题最近完成的有界结果。UNKNOWN 不会自动重放；服务账号核实原进程、工作区、远端效果和账单后，才可执行：

```bash
rtk bash ~/codex/scripts/feishu-codex-bot.sh reconcile-unknown --task-id <id> --evidence-sha256 <真实核对证据摘要> --confirm-reconciled
```

该操作只将原 UNKNOWN 记为 abandoned，不补造成功或费用回执；后续必须提交明确的新任务。实际模型请求限额、隔离资格与业务验收仍是现场条件。

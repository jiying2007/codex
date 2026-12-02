# 终态验证记录

## 状态口径

源码候选、离线 CI、实际主机、实际模型/账单、业务 QA 分别记账。未观察的现场项保持 `NOT_RUN`；不把模型 mock、帮助探针或 CI 成功当作生产验收。当前证据按以下 2026-12-02 主线记录；历史旧执行链证据不继承为原生 App Server 生产资格。

## 2026-12-02 原生执行主线核验证据

| PR | 合并 SHA | 精确候选回归 | 独立证据 |
|---|---|---|---|
| #105 | c6b7a3f5d9730d848e5baf334e21fea544a08259 | 10/10，三 Python 各881项，零失败/错误/跳过 | [全量](https://github.com/jiying2007/codex/actions/runs/46824440952)、[真实原生命令和附件](https://github.com/jiying2007/codex/actions/runs/46824440915) |
| #106 | c6654d8cb69a88c8e3c38885a67ca4eb73211c11 | 9/9，三 Python 各885项，零失败/错误/跳过 | [全量](https://github.com/jiying2007/codex/actions/runs/46825331883) |
| #107 | ad17bc2ae7e3bce2d094b28852880c02c406b115 | 10/10，三 Python 各886项，零失败/错误/跳过 | [全量](https://github.com/jiying2007/codex/actions/runs/46827254821)、[实际原生回合/问答/拒绝](https://github.com/jiying2007/codex/actions/runs/46827254817) |
| #108 | 609b8502119714fa6cab08bd1e548bcbf5eb3b7a | 9/9，三 Python 各887项，零失败/错误/跳过 | [全量](https://github.com/jiying2007/codex/actions/runs/46828189608) |
| #109 | e633ff1e58cdd043c5c01732a743a766df9cecb6 | 10/10，三 Python 各890项，零失败/错误/跳过 | [全量](https://github.com/jiying2007/codex/actions/runs/46828895303)、[原生参考](https://github.com/jiying2007/codex/actions/runs/46828895194) |

#107 精确 head c9ecc8f922939aeeecafc984ccfb7954a360dfe1，受测 merge preview 73095c48b82e71b001d6ea3b37945fc238a825f8 与候选无文件差异。官方 Codex 0.169.0 原生进程实际完成三次合成 Turn，5 次本地 scripted Responses 请求，跨进程 Thread 续接、历史和独立账务 Header 核对成功；默认模式原生用户问答与结构化答案确实抵达原生工具，原生命令审批拒绝及实际未执行标记核验通过。真实模型调用 0。不是生产飞书、网关、硬限额或模型质量验收。#107 首次全量 fixture 路径选择错误已修复，原失败记录 [46826222204](https://github.com/jiying2007/codex/actions/runs/46826222204) 保留。

已合并 #108 一次性本机摘要交接（不接管 Thread）和 #109 目标主机预检扩展。#110 为完成通知原子 outbox 与本机停止候选，精确 CI 需独立核验；首次回归旧 queued-only 测试调用失败见 [46830842758](https://github.com/jiying2007/codex/actions/runs/46830842758)，未保留兼容入口。真实主机部署、真实飞书及独立付费、权限扩大、持续 Goal、CLI/TUI 多端控制、真实跨仓及设备交付均 NOT_RUN。没有调用共享额度、修改生产服务或伪造现场回执。

## 已核对的历史基线

- #88 精确候选 `6a7b86ceb81946c859403bbaf8012f507522fc0e`：
  [Full Regression](https://github.com/jiying2007/codex/actions/runs/45593769578)、
  [Runtime Binding Contract](https://github.com/jiying2007/codex/actions/runs/45593769477)、
  [Profile Context Contract](https://github.com/jiying2007/codex/actions/runs/45593769489)
  在 Python 3.8/3.11/3.12 全部成功。独立源码审查核对原子取消/完成、输出回滚和迟到通知失败边界。
  合并为 `002ac9d160149a6fb8b9be408ec7aee022bfd4ed`，合并后的同九项检查也成功。
  这些结果不继承给本批后续源码。

- #81 合并 `a72071fb674c5126226e4732a30ed061ce95673f`；#82 合并 `76305a78fc3483cc23054c2387b274f4b238a4bf`。
- #82 候选 `19c14f23b851875a7b4ff1f15c6ae8009100673a`：Full Regression 45319808217、Runtime Binding Contract 45319808143、Profile Context Contract 45319808287 成功。历史现场 no-new-privileges 嵌套沙箱探针成功，不等于新版服务部署。
- 本轮启动时已核对上一候选 `d89ae769992967d541b6ed64d62319c1d816bac4` 的 [Full Regression](https://github.com/jiying2007/codex/actions/runs/45325338003)、[Profile Context Contract](https://github.com/jiying2007/codex/actions/runs/45325338015)、[Runtime Binding Contract](https://github.com/jiying2007/codex/actions/runs/45325338020) 全部成功。此结果不继承给后续提交。

## 本批修复及验证范围

| 范围 | 验证的实际行为 | 未覆盖的现场事实 |
|---|---|---|
| 入口与授权 | 旧 /wi、卡片、普通共享执行与 run-once 不调用模型；链接去重、话题恢复和权限拒绝；MCP 仅 submit/get/cancel queued | 飞书租户实际权限与生产消息 |
| 队列与执行 | 本机/远程请求和策略摘要复核；凭据/预算/输入漂移拒绝；精确 native UUID、多仓独立工作区；中断与完成回执缺失保持 UNKNOWN | 真实模型产出及主机隔离资格 |
| 验证隔离 | 验证命令强制 Bubblewrap、无网络和模型/服务凭据、临时 HOME、`.git` 指针只读；失败不在主机重试；Git/worktree/commit 使用实际合成仓库验证 | 历史验证环境的真实 bwrap 探针曾被 `NETLINK_ROUTE socket: Operation not permitted` 拒绝；目标主机越界写测试仍需执行 |
| 预算 | 本地 HTTP fixture 核验 self key info、身份/模型/金额；禁止重定向和环境代理；本地准备失败不占 before 回执；执行后存储失败和 CLI 非零退出为 UNKNOWN；同一任务不重复启动 | 实际独占 key、网关预留、故障拒绝、定价和最终账单 |
| 交付 | 固定本地提交、PR/branch/base、所有必需工作流的最新实际结果；禁止旧绿回退；联合版本集合；事务阻止续接修改已封存版本 | 真实多仓联调、项目 QA、原工单关闭 |
| 迁移 | 原始历史 SQLite fixture；配对备份、恢复演练、一次归档、去重保留；拒绝错锁、持有锁、环境漂移、宽松 WAL/SHM 权限和未决发布；无完整迁移标记不能启动旧状态 | 真实 writers 冻结、实际 DB 备份/恢复/切换 |
| 精简 | 13 个旧模块删除；旧模块专用测试删除，有效断言迁入现役测试；无旧模块运行依赖 | 生产已安装源码版本 |

历史验证环境曾执行无模型 CLI 版本/帮助探针：`codex-cli 0.172.0-alpha.2` 的 `--version`、`exec --help`、`exec resume --help` 可用，`qualified_for_model_calls=false`。这只描述当时的验证环境，不证明本候选当前执行环境或目标主机 0.171.0 的运行资格。

最终完整回归和精确提交结果随 PR 更新；任何失败必须修复后重新核对相应候选。测试使用合成数据，不读取真实业务正文、生产凭据或计费网关。

## 外部阻塞

当前没有目标主机操作通道，也没有批准的真实模型/网关调用。本轮不停止或重启生产服务。实际迁移、部署、费用和业务验收均为 `NOT_RUN`。

本地 Knowledge Provider 查询返回 `SOURCE_DRIFT`，Execution Policy `ensure` 返回 `Codex state database is unavailable`；未改写配置、伪造线程状态或补造成功回执。因此没有声称完成 Knowledge Provider 归档或本地 Runtime conformance；Git/CI 代码证据另行核验。

## 2026-11-25 深审整改验证范围

本批新增断言覆盖：同一事务中断后原消息可再次登记、已接受上下文不依赖历史消息 API、摘要不符拒绝、文档 URL 显式授权、精确取消启动窗口、结果重取与 UNKNOWN 人工终止、跨仓共享上下文、宿主 Git 外部程序拒绝及沙箱正向挂载。候选执行结果以对应 GitHub PR/CI 实际回执为准。真实目标主机嵌套沙箱、网关费用、授权 Git 远端写入及真实项目验收仍为 NOT_RUN。

## 2026-11-25 发布与费用观察候选

环境断开前，历史写入口清理六模块 93 项、execution-policy 83 项、预算/MCP/Bot
83 项定向测试曾分别通过；这些集合有交叉，不能相加作为全量测试数。FIFO 的有界子进程
回归和旧库保留另经独立复核。发布新模块与后续集成是在执行环境不可用后通过精确 Git blob
保全并整合，不能继承此前的本地通过结论。最终以对应 PR 精确 SHA 的既有全量回归及
Runtime/Profile 合同 CI 为准。

受控发布新增回归针对真实合成 Git 仓库的条件创建、远端竞争失败、隔离对象快照，
以及显式命令/权限/来源/脏工作区/错误仓库拒绝、唯一发布意图、丢失响应后的只读对账。
HTTP 和模型均为 fixture；没有对真实业务仓库执行 Bot 发布。

请求费用观察依据已核验的上游契约：
[Codex provider headers](https://github.com/openai/codex/blob/cec14d27b5aa1a79e9de2e21a6281d308ae1fac3/codex-rs/model-provider-info/src/lib.rs)、
[LiteLLM session header](https://github.com/BerriAI/litellm/blob/9add785f1a9c13d8ae60980610868253c86cc0df/litellm/proxy/litellm_pre_call_utils.py)、
[LiteLLM spend API](https://github.com/BerriAI/litellm/blob/9add785f1a9c13d8ae60980610868253c86cc0df/litellm/proxy/spend_tracking/spend_management_endpoints.py)。
这证明适配器的源码依据，不证明目标主机安装版本。真实网关是否具备
[请求预留与故障拒绝](https://docs.litellm.ai/docs/proxy/users#budget-reservation)、
实际模型估价和最终账单仍需现场核验；所有请求小计保持 `settlement=pending`。

## PR #89 已执行的候选验证

源码候选 `8e7190bafe562c915f009f34cddd8c874dcec405` 的检查全部成功：

| 工作流 | Python 3.8 / 3.11 / 3.12 的实际结果 |
|---|---|
| [Full Regression](https://github.com/jiying2007/codex/actions/runs/45604663762) | 各 809 项，0 failure / 0 error / 0 skip / 0 expected failure；全部成功 |
| [Runtime Binding Contract](https://github.com/jiying2007/codex/actions/runs/45604663317) | 三项成功 |
| [Profile Context Contract](https://github.com/jiying2007/codex/actions/runs/45604663285) | 三项成功 |

三份 Full Regression 日志确认实际 checkout 为合并预览
`2a9711f8535c6e870413af135e767ec8efc4e909`，父提交是上述候选和
`002ac9d160149a6fb8b9be408ec7aee022bfd4ed`。其 tree 与候选均为
`344221ca4d6a6368b659719693ecd968c27e5d8a`，因此受测源码没有偏离候选。
三个环境均完成源码 pre-apply gate、真实隔离 apply / post-apply check / no-op / rollback；
所有命令退出码为 0，no-op 内容变更为 0、原文件与链接集合恢复、保护文件不变。
这是 disposable HOME 生命周期，`live_member_installation=false`、`real_feishu_connection=false`。

首个候选 `85cd5609fb8e414fe0192c3e9b4d74969aefbc2d` 的全量回归失败，已实际修正：
发布 fixture 的 worktree 路径隔离、owner discovery 完整 JSON 断言，以及 Git replace 被
更早资格检查拒绝的异常断言。最后一项继续断言无发布意图、无远端读写，生产门禁未放宽。
独立审查发现的 SDK 同步回调阻塞和 PR 对账竞态也已修正，加入有界控制线程、失败释放
及 PR 身份漂移的回归断言。

本节记录的是上述精确候选。后续即使只改文档，也以 PR 当前 head 的新检查为合并门禁，
合并后再次核对主线工作流。主机服务切换、真实网关预算/账单与业务验收仍保持 `NOT_RUN`。


## 2026-11-26 主线与现场预检验收

### PR #90：迁移备份/恢复完整性

- 候选 868991e1172c044a4542593e157d2d8c71e47c38，合并 fa23fe77783c3521f30146bab804d226ae2c1536。
- Full Regression：Python 3.8/3.11/3.12 各 813 项，0 failure/error/skip/expected failure；隔离 apply、post-apply check、no-op、rollback 均成功。
- Runtime Binding Contract 及 Profile Context Contract：共 6 项成功。

### PR #91：无模型计费预检与完整提交 SHA

- 候选 a33f16351749dad5640063ae66c32d35c4e778ea，合并 dc0a903e6d8d2908d7047262073410cf0aa26149。
- Full Regression：Python 3.8/3.11/3.12 各 815 项，0 failure/error/skip/expected failure；隔离安装和回滚均成功。
- Runtime Binding Contract 及 Profile Context Contract：共 6 项成功。
- 合并后 main dc0a903e6d8d2908d7047262073410cf0aa26149 独立 Push CI：Full Regression、Runtime Binding Contract、Profile Context Contract 共 9/9 成功；Python 三环境各 815 项、零失败/错误/跳过，隔离生命周期回滚成功。

### PR #92：版本化只读主机预检（已合并）

- 代码提交 b4ad78e69e3058164bb0360d498d2d9b6c7ff710；合并预览 checkout ee410765bf888ce596051f00f4c222e8c3d46dfd，候选与合并预览 tree 均为 fb7abdf430263c0187e9554b486b10465414d69d。PR 最新 head 因现场文档同步而更新，最终 head 与检查以 GitHub PR #92 为准。
- [Full Regression](https://github.com/jiying2007/codex/actions/runs/45731637561)：Python 3.8/3.11/3.12 各 823 项，0 failure/error/skip/expected failure；隔离 apply、post-apply check、no-op、rollback 全部成功。
- [Runtime Binding Contract](https://github.com/jiying2007/codex/actions/runs/45731637552) 与 [Profile Context Contract](https://github.com/jiying2007/codex/actions/runs/45731637568)：6/6 成功；三个工作流共 9/9 成功。CI 日志确认 live_member_installation=false、real_feishu_connection=false。
- 新增 scripts/feishu-cutover-preflight.py 与 tests/test_feishu_cutover_preflight.py。覆盖精确 SHA、脱敏、符号链接/FIFO、私有配置、state/lock 显式匹配、脏子模块检测；不打开数据库、不读任务正文、不调用模型、不修改服务。
- 脚本仅检查 systemd 主服务进程树，不扫描主机所有进程，因此不能证明没有其他消费者；writers freeze 仍须人工核验。
- 实际 vstrong100 预检、状态迁移、恢复演练、服务切换、真实网关请求预算/最终结算及业务验收仍为 NOT_RUN。CI live_member_installation=false、real_feishu_connection=false。



### PR #93：迁移状态路径父目录安全（已合并）

- 候选 7d9ba402b6c38af8fc549ff8a3138d239e05e082，合并提交 f861728222e5ebc6d13900f9c06aacec5483b847。
- [Full Regression](https://github.com/jiying2007/codex/actions/runs/45735587911)：Python 3.8/3.11/3.12 各 827 项，0 failure/error/skip/expected failure；隔离 apply/post-apply check/no-op/rollback 成功。
- [Runtime Binding Contract](https://github.com/jiying2007/codex/actions/runs/45735587910) 与 [Profile Context Contract](https://github.com/jiying2007/codex/actions/runs/45735587902)：6/6 成功，总计 9/9。
- 合并后 main [Full Regression](https://github.com/jiying2007/codex/actions/runs/45826223819)、[Runtime Binding Contract](https://github.com/jiying2007/codex/actions/runs/45826223694)、[Profile Context Contract](https://github.com/jiying2007/codex/actions/runs/45826223735) 再次 9/9；Python 三环境各 827 项，零失败/错误/跳过；隔离生命周期回滚成功。
- CI 明确 live_member_installation=false、real_feishu_connection=false，不代表真实主机部署。

### PR #94：systemd 安全属性主机预检（已合并）

候选 e64f8dd00588975a3ea3cb1df89efd2a2fb6bb1e，合并提交 dc1aefa9d2524110bc540b99e2ee87ebb7388a20；Python 3.8/3.11/3.12 各 828 项、零失败/错误/跳过，9/9 CI 成功；合并后 main Push CI 再次 9/9。



### PR #95：私有策略契约预检（进行中）

PR #95 的最终候选、head、合并预览 tree 与九项 CI 回执以 GitHub PR #95 最终验收记录为准；新增 schema/repository/allowed_modes/edit_strategy/worktree_root/agent intake/旧字段检查。


## 2026-11-24 vstrong100 历史现场事实（已按时间顺序校正；非当前验收）

历史用户回执不是单一快照：03:08:50 UTC 部署前为 checkout febefc920b17010153d83ac55907e7a288969853、MainPID 1480533、UMask=0002；03:20:12 UTC 部署后为 checkout 19a697c81b45666b8794171182c968e256725771、MainPID 1235836、UMask=0077、NoNewPrivileges=yes、PrivateTmp=yes；03:30:36 UTC 后续嵌套 sandbox probe returncode=0、nested_shell_ok=true。完整用户事实及时间顺序见 pilot.md。

部署后最后一份 DB/业务预检仍显示 DB 0644、spool 0700、task_counts completed=1、billing_source=unapproved、专用 API key 与 Agent CODEX_HOME 缺失；历史 policy 的 edit_strategy=in_place 与当前仅支持 worktree 的 BotConfig 不兼容。没有检索到配对备份/恢复演练、migration_cli backup/rehearse/unify、DB 权限修正或真实飞书/网关/业务验收回执。不能将历史服务 active 或 nested_shell_ok 当作数据库迁移/计费/业务验收。

当前 versioned preflight 脚本及策略契约检查均为后续仓库实现；截至本记录没有真实 vstrong100 当前 SHA 的预检 JSON。历史 SHA 19a697c8 不作为当前部署基线。

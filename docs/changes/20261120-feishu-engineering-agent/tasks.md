# 终态实施任务

## 2026-12-02 原生交互重构（当前实施基线）

以 [design.md](design.md) 和 [requirements.md](requirements.md) 为目标；以下历史状态只证明旧 exec 候选，不继承为原生 App Server 的完成证据。

| 阶段 | 实施目标 | 当前状态 |
|---|---|---|
| G0 | 版本化 schema、隔离握手和空 thread/list；真实主机审批/连接/沙箱/计费资格 | 探针和离线 fixture 已提交；真实主机 NOT_RUN，CI 待核验 |
| G1 | 原生执行、审批、输入、steer、interrupt、单写权 | NOT_RUN |
| G2 | 飞书双向文件与资料 | NOT_RUN |
| G3 | Goal、费用、长任务、通知和恢复 | NOT_RUN；复用既有合格基础 |
| G4 | 真实多仓交付与 Review/CI | NOT_RUN；复用既有 Git/CI 安全机制 |
| G5 | CLI/TUI 交接、多主机、真实设备 | NOT_RUN |
| G6 | 移除被替代 exec、真实迁移/部署与生产验收 | NOT_RUN |

### G0 无模型现场探针

在目标 Ubuntu 主机使用可信、明确的原生 ELF Codex 二进制（不是 npm 的 JavaScript 包装器；不要为探针改动现有安装）。

~~~bash
python3 -B scripts/feishu-native-probe.py --codex-bin /实际/原生/codex --timeout 30
~~~

只在临时 HOME/CODEX_HOME、无凭据且网络隔离的 Bubblewrap 内调用 --version、生成 schema、启动 stdio 握手并查询空 thread/list。没有 bwrap 或不支持隔离则失败关闭；不改服务、不读取真实会话、不调用 turn/start、不消耗共享额度。只输出版本、方法存在/缺失、schema SHA256 和布尔握手结果；输出不含私有路径、原始响应、secret。PASS 仅表示该探针通过，production_qualified 永远为 false。审批路由、交接、真实网关、服务安全、业务结果仍需现场独立验证。

源代码及 CI 与真实主机证据分开。不能以 fixture 或单纯 schema 检测作为 G0 完成。旧部署不在本批自动停服或切换；不新增第二生产入口。

---

## 历史基线（2026-11-26 及以前）

状态截至 2026-11-26。当前实施批次为 [PR #95](https://github.com/jiying2007/codex/pull/95)；源码、CI 和真实主机验收分别记录，精确候选及工作流回执见 [verification.md](verification.md)。

| 阶段 | 已落代码 | 剩余验收 |
|---|---|---|
| G0 | #81/#82 已合并，保留双层沙箱私有 procfs | 真实服务部署 SHA 尚需现场确认 |
| G1 | 项目/TAPD/文档引用解析、无 API 明确语义、可信话题和用户绑定、去重及仓库选择 | 真实飞书消息与文档权限 smoke |
| G2 | 单队列及私有输入、远程/MCP 请求和策略绑定、专用身份、预算观察、精确 CLI session/worktree、多仓、取消与 UNKNOWN 恢复 | 实际网关独占身份/请求预算/最终账单，以及真实模型使用授权 |
| G3 | PR #90–#94 已合并：迁移备份/恢复、无模型预算预检、版本化主机预检、路径父链与 systemd 安全属性 | PR #95 完成私有策略契约预检；随后需在真实主机重新观察、冻结 writers、配对备份/恢复并执行单服务切换 |
| G4 | 操作步骤已收敛在 pilot 和使用指南 | 真实需求、缺陷、文档、多仓研发与 QA；生产部署及验收 |

本轮不启动真实模型、不消耗共享额度、不修改运行中的生产服务。新示例默认关闭模型入口。G1–G3 的源码验证可在合成 fixture 与 GitHub CI 中完成；源码合并不能关闭 G4。

后续按三个动作执行：

1. 冻结本批代码，核对全量测试、精确提交的三个 CI 工作流和独立源码复核，处理实际失败。
2. 按 GitHub 的真实权限与检查结果完成代码交付，保留生产未验收状态。
3. 在明确生产操作和模型权限、实际网关与主机通道可用后，按 pilot 执行现场闭环；缺失条件记录为 NOT_RUN。

## 2026-11-25 独立深审后的实质整改

本批实施统一事务准入、私有补充与结果恢复、持久取消及 UNKNOWN 人工终止、明确文档授权、正向文件系统挂载、宿主 Git 外部程序拒绝、跨仓共享上下文及模式切换交接。源码及测试须经精确 PR/CI 验证；目标主机工具链适配、真实隔离探针、网关请求级预算及账单、授权 Push/PR、真实跨仓联调与业务 QA 不视为已完成。旧执行链的剩余不可达辅助函数和测试须以可达依赖核验后删除。


## 2026-11-25 第二批候选

单一飞书事件入口、未关联群聊回复拒绝付费准入、旧 MessageGate/命令解析/产物回传/原地编辑实现硬切，本机 MCP 任务查询与取消限定本机消息标识，不再广播至飞书群。旧任务历史数据库不删除，现行配置必须只用 worktree 并删除 artifact_upload；此为源码候选，实际结果以精确 CI 与主线回执为准。仍需真实主机、独立计费、授权 Git 远端交付和项目验收。

## 2026-11-25 持续落地批次

用户再次授权全面推进和必要重构。当前基线为 [PR #88](https://github.com/jiying2007/codex/pull/88)
合并提交 `002ac9d160149a6fb8b9be408ec7aee022bfd4ed`，该提交三个既有工作流的
Python 3.8/3.11/3.12 共九项检查均成功。该批修复取消与完成事务竞态、通知失败降级终态。

本批验收范围保持同一 Bot、Worker、SQLite 与原生 Codex CLI：

- 删除四个仅供旧 fixture 使用的生产写 API；新库不再创建三个退役表，旧表与历史去重保留。
- 删除隐含单仓环境回退及白名单环境覆盖，统一使用显式私有策略。
- 当前路由只使用一个无编号版本的契约；历史 journal 原样保留，旧来源按保守门禁解释。
- 私有队列拒绝 FIFO 等异常文件时不能阻塞 Worker 或恢复。
- 在已有预算回执中关联实际模型请求并观察最小费用证据；累计消费与请求小计均不能冒充最终账单。
- 显式完整提交 SHA、仓库预授权与独立写凭据共同控制 GitHub 分支条件创建和草稿 PR；先持久化意图，结果不明只读对账，发布后封存原 worktree 会话。
- 长 Git/HTTP 控制在同步持久化准入后交给有界线程；异常及线程启动失败释放名额，避免阻塞飞书收消息。发布对账在写事务中核对并保存 PR 身份。
- 候选 `8e7190bafe562c915f009f34cddd8c874dcec405` 的三个工作流、三种 Python 共九项 CI 已通过，每种 Python 全量 809 项且无失败、错误或跳过；详见验证记录。最终合并仍核对 PR 当前 head 的检查与独立源码审查。

实际主机的服务切换、真实网关硬预算与最终账单、真实业务 Push/PR、跨仓联调及 QA
仍需各自的现场证据。当前环境的 Knowledge Provider 返回 `SOURCE_DRIFT`，原生
Execution Policy 状态库不可用，未伪造状态或宣称归档/Runtime gate 成功。
本地执行环境在整合时不可用，已有修改按精确基线和补丁通过 GitHub 保全；
重建候选必须重新接受完整 CI，本地先前通过结果不能自动继承。


## 2026-11-26 主线验收与现场预检

- PR #90 已合并为 fa23fe77783c3521f30146bab804d226ae2c1536：迁移备份/恢复完整性修复；Python 3.8/3.11/3.12 各 813 项全量回归通过，9/9 检查成功。
- PR #91 已合并为 dc0a903e6d8d2908d7047262073410cf0aa26149：关闭模型入口时的只读 check-budget 与完整提交 SHA 首行回执；各 Python 环境 815 项通过，9/9 检查成功。合并后 main 独立 Push CI 也为 9/9，各环境 815 项。
- PR #92 已合并为 fee8cb59f7f128fd46961861fd6ffed01313b057：版本化只读主机预检；显式 --expected-sha、符号链接/FIFO 拒绝、子模块 dirty 检查、独立计费字段存在性与 state/lock 路径一致性；最终精确 head 9/9 CI 成功。
- PR #93 已合并为 f861728222e5ebc6d13900f9c06aacec5483b847：迁移源、私有配置、spool、备份与锁路径父目录拒绝符号链接和非 sticky group/world-writable 祖先；Python 三环境各 827 项，9/9 CI 成功，合并后 main Push CI 再次 9/9。
- PR #94 已合并为 dc1aefa9d2524110bc540b99e2ee87ebb7388a20：systemd UMask/NoNewPrivileges/PrivateTmp/WorkingDirectory 纳入显式预检；Python 三环境各 828 项，9/9 CI 成功，合并后 main Push CI 再次 9/9。
- PR #95 正在增加私有策略契约预检，明确拒绝历史 edit_strategy=in_place、缺失 worktree_root、模型入口/旧环境字段残留；同步修正 2026-11-24 vstrong100 历史现场时间线。
- 预检脚本不打开 SQLite、不读取任务正文、不调用模型、不改动服务；输出默认脱敏。它只观察服务进程树，不证明主机不存在其他消费者，也不是迁移准入或 cutover gate。
- 真实 vstrong100 服务状态、状态库/历史 ledger、迁移/恢复、实际网关硬预算与最终账单、飞书/跨仓业务 QA 仍为 NOT_RUN。已知人工接入路径是 Windows SSH ssh -tt leiwenjun@vstrong100，目标仓库 ~/codex；当前 ChatGPT 执行环境不能接管该 Windows SSH TTY。

下一阶段停止无依据的代码扩张，先通过目标主机只读预检，再按本文件的 writers freeze、配对备份、restore rehearsal、unify（仅旧 ledger 部署）、配置转换、单服务切换和真实验收顺序执行。

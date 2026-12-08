# AGENTS.md — xxproject-v2 项目级 Agent 权威规则入口

## 1. 项目身份与适用范围

- **唯一权威代码仓库**：`https://github.com/x18055868223-png/xxproject-v2`（局部市场动力学观测站 + Deribit BTC 币本位次日 `08:00 UTC` 垂直信用价差条件承保系统）。V1 `xxproject` 仅作只读历史归档，`signal-audit-deploy` 仅作静态镜像。
- **唯一项目级规则入口**：根目录 `AGENTS.md` 是本项目面向所有 Agent、模型、子 Agent 与工作树（含新克隆/新 worktree）的**唯一项目级权威工作规则入口**。
- **外部与薄指针分工**：通用编码克制与代码评审遵循外部全局 `Ponytail 5`（不复制全文入仓）；`.agents/rules/core_style.md`（Antigravity `always_on`）与 `CLAUDE.md`（Claude Code 原生入口）仅为指向本文件的薄指针，严禁演变为平行规则。

## 2. 强制开工前阅读

### A. 所有任务必读
1. 根目录 [AGENTS.md](AGENTS.md)（本文件）。
2. 外部全局 `Ponytail 5`（默认 `full`，若当前 Harness 可用则按全局规则或 skill 加载；不可用时直接按本文件第 4–5 节执行，不得假装已自动加载）。
3. [ASTRA_MODEL_STYLE.md](ASTRA_MODEL_STYLE.md)（v1.6，Astra 模型工作风格、AI 牌手初始承保规范与交付前自审）。
4. 当前 Git 状态（`git status`、当前 Commit/分支及本地未提交改动），确认无其他 Agent 正在修改相关文件，并保护本地未提交的研究原型（例如独立工作区中的 FHS 原型）。

### B. 按任务范围读取专业权威文档
禁止无差别通读全部文档，按实际影响面确定阅读深度：

| 任务类型 | 必读专业文档与代码入口 |
| :--- | :--- |
| **金融制度 / 认知模型** | [RULEBOOK.md](RULEBOOK.md)、[PROJECT_BASELINE.md](PROJECT_BASELINE.md)、[RESEARCH_INDEX.md](RESEARCH_INDEX.md)、[ASTRA_MODEL_STYLE.md](ASTRA_MODEL_STYLE.md)，以及当前生效的 Plan（`deploy/player_dossier/plan.daily_r16.v8_financial_instruction.json`）、Prompt（`deploy/player_dossier/initial_prompt.json`）与 `CognitivePlugin`（`deploy/cognitive/active.json`、`tools/cognitive/`） |
| **工程架构 / 代码修改** | [ARCHITECTURE.md](ARCHITECTURE.md)、[RULEBOOK.md](RULEBOOK.md)、[VALIDATION.md](VALIDATION.md)，以及实际涉及的模块与测试 |
| **生产 / 部署 / 运维** | [ARCHITECTURE.md](ARCHITECTURE.md)、[RULEBOOK.md](RULEBOOK.md)、[PRODUCTION_BASELINE.md](PRODUCTION_BASELINE.md)、[VALIDATION.md](VALIDATION.md)，以及当前实际运行包与主机状态 |
| **研究 / 历史数据** | [PROJECT_BASELINE.md](PROJECT_BASELINE.md)、[RESEARCH_INDEX.md](RESEARCH_INDEX.md) 及对应数据规范（如 `deploy/research_archive/DATA_DICTIONARY.md`） |
| **Workbench V3 前端** | 本文件第 9 节前端安全门禁、[deploy/astra_workbench_v3/README.md](deploy/astra_workbench_v3/README.md)，以及相关只读 API 与 `astra-workbench` 零执行控制权边界 |

### C. 文档与事实冲突处理
领域权威优先序：
1. 平台安全规则最高优先。
2. 用户最新明确任务授权决定当前工作范围。
3. 金融语义以 [RULEBOOK.md](RULEBOOK.md) 及用户明确批准的变更为准。
4. 现行运行架构以 [ARCHITECTURE.md](ARCHITECTURE.md) 为准。
5. 真实生产状态以最新可核实的主机事实与部署记录（及 [PRODUCTION_BASELINE.md](PRODUCTION_BASELINE.md) 核实记录）为准。
6. 验收与回归要求以 [VALIDATION.md](VALIDATION.md) 为准。
7. Agent 工作流程与工程治理原则以本文件 [AGENTS.md](AGENTS.md) 为准。
8. Astra 专属工作风格与 AI 牌手表达规范以 [ASTRA_MODEL_STYLE.md](ASTRA_MODEL_STYLE.md) 为准。

> **冲突处理铁律**：专业文档与实际代码或生产状态冲突时，**不得静默选择其中一方**；必须识别差异、核实事实并修订过时文档。历史设计稿、旧 Agent 回执及未被接受的方案不具有现行架构权威。

## 3. 文档权威地图

| 文档 / 规则 | 权威职责边界 |
| :--- | :--- |
| [AGENTS.md](AGENTS.md) | 唯一项目级 Agent 规则入口：开工读序、权威关系、工程原则、复杂度与多 Agent 协作、安全门禁与停止规则 |
| `Ponytail 5`（外部全局） | 通用编码克制、YAGNI、最小充分改动与代码评审（外部规则，不复制进仓库） |
| [ASTRA_MODEL_STYLE.md](ASTRA_MODEL_STYLE.md) | Astra 模型输出风格、AI 牌手初始承保规范与三句自审定义 |
| [ARCHITECTURE.md](ARCHITECTURE.md) | 现行运行架构、模块边界、调用关系、Single Source of Truth 与 Linux 多 UID 权限边界 |
| [RULEBOOK.md](RULEBOOK.md) | 用户批准的金融制度、逆向期权数学、AI 牌手准入/持有规则与确定性执行不变量 |
| [PROJECT_BASELINE.md](PROJECT_BASELINE.md) | 项目使命、第一性原理、`State → Decision → Path → Outcome` 与三角色边界 |
| [RESEARCH_INDEX.md](RESEARCH_INDEX.md) | 已验证科学结论、已证伪路径（禁止重引）与未验证前瞻假设边界 |
| [PRODUCTION_BASELINE.md](PRODUCTION_BASELINE.md) | `xx-eu` 已核实主机事实、运行包、systemd 拓扑、权限、静默窗口切流与回滚协议 |
| [VALIDATION.md](VALIDATION.md) | 正式业务验收、永久事故反例、架构 Harness、压测工具与自然周期观察标准 |
| [README.md](README.md) | 项目简介、文档索引与常用验证命令（不重复完整规则） |
| `.agents/rules/core_style.md` / `CLAUDE.md` | Harness 原生薄指针，仅引导读取本文件，不承载独立规则 |

## 4. 核心工程原则

**总纲：全局理解，因果定界，最小充分实施，业务闭环验收。**

**工程通用四原则（项目级权威定义）：**
1. **以完整流程可用为先**：从用户目标倒推必要步骤。每道硬门槛必须说清防止的具体错误；仅影响格式、展示或辅助判断的问题记录诊断并放行有效主流程。
2. **同一事实只维护一处，同一规则只设一个负责入口**：各层复用权威结果。发现多处维护同一事实、重做同一判断或重复恢复路径时，优先合并和删除。
3. **局部故障就地处理**：保留已经取得的有效结果，明确受影响环节与可继续步骤；恢复时从已有结果接续，禁止重做已成功步骤。
4. **用真实入口和实际边界验收**：走真实 CLI / HTTP / 进程与权限边界（可隔离测试产物），诚实说明实际走到哪一步及尚需线上实证之处。

**根因治理**：修复缺陷时必须追踪所有共享同一假设的调用方与消费方，在共同源头一次收束，不得只打补丁应付单个失败用例。

**外部 `Ponytail 5` 协同**：涉及代码编写、修复、重构或评审时，如当前 Harness 提供全局 `Ponytail 5`（如 Antigravity 全局规则或 Codex `ponytail` skill），按默认 `full` 执行；若与本项目规则或用户最新明确指令冲突，以本文件、专业权威文档和用户明确指令为准。

## 5. 架构必要性与复杂度治理

所有代码与配置变更必须守护以下 7 项架构不变量（由 `pytest -q tests/test_architecture_invariants.py` 强制校验，完整结构见 [ARCHITECTURE.md](ARCHITECTURE.md)）：
1. **执行闭包零 Workbench / `LockedCandidateStore` / 旧 Dossier 耦合**：执行层只消费经 `astra_decision_seal_v1.py` 验签的 `decision.json`。
2. **M1 常驻 Coordinator 进程内且非阻塞**：有界超时异步拉取，不依赖慢 HTTP / LLM 或外部定时器，不阻塞 TP / M1 / `NAKED_SHORT_BREACH`。
3. **仅类型化 Tool-Call 初始裁决（P5 盘中复核已退役）**：AI 牌手仅负责初始承保裁决（`financial-instruction@2` `deliver_verdict`，经 `astra_llm_transport_v1.py`）；`hold-instruction@1`、`astra_hold_reviewer_v1.py`、`astra-hold-reviewer.{service,timer}` 及 `AI_REVOKE` 生产退出授权已于 V2.3.1 彻底退役（建仓后零 LLM 复核请求；历史复核、退出事件与真实消耗保留只读审计能力）。禁止新增自由文本解析器或平行仲裁器。
4. **Deribit 前后台冷却隔离**：后台采集一律使用 `lane="background"`，正式发牌/报价/结算使用 `lane="foreground"`。
5. **认知自由与市场准入边界**：FHS 先验、贝叶斯更新、EV 模型与 Prompt 变更仅在 `tools/cognitive/` 与 `deploy/cognitive/` 内实现 `CognitivePlugin`，不得侵入传输/封签/执行层；`p0_strict@1` 与 `MARKET_SINGLE_SIDE_ONLY` 证据封装于 `tools/astra_market_snapshot_v1.py`。
6. **运行时故障域隔离（V2.3.1）**：正式发牌与官方结算路径严禁通过 HTTP、环境变量或隐式顶层导入依赖 Workbench（`/api/workbench`、`ASTRA_WORKBENCH_*`）、KPF、GEX 或研究归档 sidecar；核心业务通过直采通道、`astra_deribit_public_v1`、`astra_deribit_cooldown_v1` 前台独占通道、`astra-map-data` 冷却避让与 Pool B `get_index_price`、避开 `16:00–16:30 UTC` 的错峰 `astra-research-archive.timer` 以及分级 systemd/deploy/health 机制与展示层并行隔离。
7. **M1 终结裁决边界、网格证据归档与 Deribit 三池配额预算（V2.3.1）**：`astra_exec_store_v1` 与 `ExecutionCoordinator` 采用 `120s` 分钟终结缓冲与 `180s` 精确沿用值（carry-forward）宽限，`provisional_ts` **严禁**进入机械裁决或推进 `m1_last_checked_at_ms`；逐网格结果写入 `m1_grid_log` 并导出 `0o644` `m1_history/<ep>.json`（由 `astra-dossier-maintenance` 在 `bitnami:research` 权限边界内归档至 `hands/<id>/tracking/{m1_grid_checks.json,objective_evidence.jsonl}`，空头义务解除后停止轮询与采样但保留历史）；跨进程 `.deribit_cooldown.json.pacer` 统一管理重叠限额 Pool A1（未鉴权 `/public/{ticker,get_order_book*}`，`cap=4.0`、`0.80 req/s`、`2.0` 前台永久保留，前台严格校验令牌并通过 `tokens=2` 原子预留双腿报价，**且每次 A1 同步扣减 B 池**）与 Pool B（`general`，`cap=80.0`、`16.0 req/s`、`20.0` 前台保留），等待超限抛出 `DeribitBudgetYieldError`（与真实 HTTP 429 严格区分），锁失败回退保守进程内令牌桶；Coordinator 鉴权盘口使用独立子账户 Pool A2（`cap=4.0`、`0.80 req/s` + 同 tick `1.2s` / 稳态 `15s` 复用）；`deploy_release.py preflight` 强制校验 `/etc/signal-audit/llm.env` 的 `ASTRA_PLAYER_MODEL` 迁移（阻断 `PLAYER_MODEL_MIGRATION_REQUIRED`）。

**V2.3.1 架构隔离六项必答审查问题**：
1. 正式业务路径是否仍存在任何到 Workbench/KPF/GEX/研究归档的 HTTP、环境或模块依赖？
2. 新增或修改的 Deribit 调用是否严格区分 `lane="foreground"` 与 `lane="background"`（含 `astra-map-data` 冷却避让）？
3. 展示或观察计算失败/超时时，是否仅降级观察面而不阻断发牌、裁决、持仓、执行与结算？
4. systemd unit、deploy 检查与健康门禁是否保持 `core` 与 `observation` 独立分级？
5. 结算与恢复路径是否支持在研究归档/KPF/Workbench 缺失（如 `archive=None`）时继续完成？
6. 删除共用 `workbench-v20.env` 后，目标主机 `/etc/signal-audit/llm.env` 是否显式覆盖了模型与凭据环境变量？

**复杂度收束纪律**：删除优于新增，复用优于重写；严禁引入未被要求的抽象层、平行规则文档或重复 SSOT；不得破坏历史不可变对象（`daily_r16@2`、`daily_r16@3` 等）与已验证的主链路行为。

## 6. 多 Agent 协作规则

- **主 Agent 所有权**：主 Agent 负责需求定界、总体计划、共享接口、冲突裁决、最终集成与最终答复。
- **子 Agent 强制规则透传**：并非所有 Harness 的子 Agent / Worker 都会自动继承父会话上下文或全局规则；启动任何子 Agent 或 Worker 时，父 Agent **必须在委派说明中明确要求**其先读取根目录 `AGENTS.md` 与任务对应的专业文档，并写明目标、文件所有权、禁止触碰范围与验收条件。
- **互不重叠与防打断**：仅在文件所有权完全不重叠时允许并行修改；严禁两个 Agent 同时修改同一文件；已有主交易链或发布治理任务在运行时不得打断或并行修改其文件；严禁覆盖其他工作区或本地未提交研究原型。
- **独立核验**：主 Agent 必须检查子 Agent 返回的真实证据与 diff，不得盲信自检结论。

## 7. 金融与工程责任边界

- **表达自由，语义确定，一次冻结，执行严格**：认知 Prompt 内容与版本独立于执行协议；仅在裁决边界准入最小无歧义金融语义并原样保留请求与原始回执；封签提交后下游只验签并消费已存语义，禁止对已接受回执重跑现行语义解析器。
- **工程不得擅改金融语义**：未经用户明确批准，任何工程改动不得修改 [RULEBOOK.md](RULEBOOK.md) 定义的金融边界（`180s` TTL、`max_qty_btc = 0.1 BTC`、`max_active_episodes = 1`、`85%` TP、`EP` 先于 `ES`、严格价外准入、M1 机械规则、`NAKED_SHORT_BREACH` 等；P5 AI 盘中主动退出授权已按项目负责人最终制度在 V2.3.1 正式退役）。新增执行权能或机械规则必须走独立批准的金融接口与制度变更。
- **研究与生产防火墙（`Stage A → Stage B`）**：严格遵守 [PROJECT_BASELINE.md](PROJECT_BASELINE.md) 与 [RESEARCH_INDEX.md](RESEARCH_INDEX.md)。历史 A–D 系列开发研究已结案为 `NO_DEMONSTRATED_INCREMENT`；未经明确授权与冻结后前瞻性样本外验证，**严禁**将未验证统计假设、风险压力比或 Prompt 补丁注入生产执行或 AI 牌手规则。

## 8. Harness 与反证要求

- **独立反证**：复杂改动与核心链路收束需通过基于反例的独立 diff / 运行态审查，不只依赖实现者自检。
- **永久回归资产**：真实生产事故与关键反例必须沉淀为脱敏夹具（`tests/fixtures/`）与不放松断言的自动化测试（`tests/`），严禁只留在临时日志中。
- **验证诚实原则**：按 [VALIDATION.md](VALIDATION.md) 运行最小充分验证；未执行、因环境跳过（如 Windows 上跳过 Linux POSIX ACL 测试）或本机未安装而未实测的 Harness 必须明确声明，不得宣称通过。

## 9. 发布与生产安全边界

- **信号核心只读门禁**：`demo/最新交付物/neutral_regulation_demo_fmz.py` 必须保持 `"read_only_demo": True`，且 `demo_version` 与发布清单保持一致。
- **Workbench V3 前端视觉门禁**：`deploy/astra_workbench_v3/` 任何 UI 修改在本地浏览器视觉检查完成且获用户明确确认 **`当前本地页面可推送`** 前，禁止提交发布分支、推送、打 Tag 或部署；严格保持 `astra-workbench` 只读与零执行控制权边界。
- **切流窗口与持仓安全**：生产切流仅允许在静默窗口（`08:35 UTC – 15:50 UTC`，避开 `07:50–08:35 UTC` 结算与 `15:50–16:35 UTC` 发牌窗口）且 `exec_store.sqlite` 无持仓、无未完结订单、无待处理指令时通过单一发布器执行（详见 [PRODUCTION_BASELINE.md](PRODUCTION_BASELINE.md)）。
- **零凭据入仓**：严禁将密钥、`.env` 凭据、运行态数据库、个人绝对路径或主机私钥提交进 Git。

## 10. 交付前自审及停止规则

- **交付前必答三句**（定义归属 [ASTRA_MODEL_STYLE.md](ASTRA_MODEL_STYLE.md)）：
  1. 删掉这道限制会出什么具体错误？
  2. 这一处失败会不会抹掉前面已经有效的结果？
  3. 使用者现在能走到哪一步？
- **最小全局对齐**：检查改动能否接入直接上下游，补齐授权范围内必要缺口，尚未接通处如实标注。
- **停止规则**：当任务授权范围内的目标已达成、最小充分验证已通过、修改范围干净且完成交付前自审时，**立即停止**，不再自行扩展治理体系、额外抽象或未授权重构。遇到未授权的金融规则变更、安全门禁未满足或事实冲突无法单方裁定时，立即停下并明确报告阻塞点。

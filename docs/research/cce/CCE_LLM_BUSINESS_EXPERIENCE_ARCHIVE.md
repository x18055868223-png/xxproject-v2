# CCE LLM 业务经验长期归档（CCE-R1 / CCE-R2 科研资产沉淀）

> **归档性质**：本文件将 `CCE-R1`、`CCE-R2` 累积的 `10` 张 LLM 业务经验卡（`EXP-A01..E01`）、四条方法论原则、三项竞争性解释（`S1–S3`）、消费状态与历史版本身份正式纳入主仓长期研究资产。原始科研归档与历史数据维持**只读不可变**；`REAL_20261121` 事后结算价与 `P3` 封存库保持严格封存。后续新自然对局产生的验证结论须以增量追加方式记录，不得覆盖历史条目。

---

## 1. 核心方法论（长期保留纪律）

1. **理解事实 ≠ 有效利用事实**：模型在 CoT 推理链中读取并引用某项证据（如 `EXP-B01` 中的 `OBSERVED_UNALIGNED` 或 `EXP-B03` 盘口价差），并不等价于最终裁决正确遵循该边界，也不等于将该信息写入下游可消费字段。
2. **同样的选边 ≠ 同样的金融责任**：在相同 `Accept / put` 选边下，`new_entry` 与 `entry_not_returned`、完整独立 `C1..C4` 与坍缩 `{'C1'}`、或前置可证伪条件与越界后才成立的条件，对应完全不同的真实持仓监控与退出边界。
3. **更长推理、更昂贵模型、更复杂 Prompt 均不自动产生更高认知价值**：`deepseek-v4-pro` vs `deepseek-flash`、`A0` vs `P1 r2` 均已证明：长度、费用与文本压缩本身不能保证选边或风险承担质量提升；程序确定性事实应优先交由程序建立。
4. **局部实验改善 ≠ 真实经济增量**：历史已消费 Dev 样本与小样本机制对照（`n=6`）只用于暴露机械耦合缺陷与认知失败机制，在获得严格盲态前瞻自然对局之前，均保持 `REAL_ECONOMIC_VALUE = UNIDENTIFIED` 与 `CONFIRMATION_ELIGIBLE = false`。

---

## 2. 原始不可变科研归档索引与实验基线总账

| 归档产物 | 字节数 | Manifest 文件数 (压缩条目) | SHA-256 | 消费说明 |
| :--- | ---: | :---: | :--- | :--- |
| `CCE-R1_Stage-0_Deliverables_20261207.zip` | `347,787` | `41/41` (`42`) | `E64B81DE901B6228C103B2B10A1ADE261FBE7CEF6B2E004A880581D06BDC8C0C` | 零 API 基线盘点、10 类损耗与 `R0` 方案 |
| `CCE-R1_Stage-1_Deliverables_20261207.zip` | `2,069,151` | `95/95` (`96`) | `0116004AD5BB0BC57A40051DAB7F809CA2E5D08FF1C06A0A7BE37E316B81F450` | `stage1a_base_6`（Pro vs Flash，`6` 调 `¥0.9862`） |
| `CCE-R2_Stage-0_PreAuth_Deliverables_20261207.zip` | `259,552` | `30/30` (`31`) | `21D7CC6C75485C03E69CEAAB2EEB0ECB2CC8D5FEBE86B43D3F4B33BA98C95810` | `43` 调定量审计与 `P1 r2` 红队冻结 |
| `CCE-R2_Stage-1_Deliverables_20261207.zip` | `2,004,428` | `91/91` (`92`) | `D58FBF58D2514309F0B8931CC5A150FBC0E61E36B8A7FC814CA4CC3F21BD6863` | `batch1_quality_6`（`A0` vs `P1 r2`，`6` 调 `¥2.8962`） |
| `CCE_Research_Handoff_MainProject_20261207.zip` | `180,505` | `20/20` (`21`) | `54ECD713A8E53A468196C43EB5EEDF7C9D43711ED0F964EF85406DC1A5E1642D` | 移交汇总包（全部核心报告、脚本、43 调审计 JSON） |

- **历史累计口径**：CCE 付费 `12` 调总估算费用 **`¥3.8824`**（`0` 重试、`0` 环回；`R1 ord04` 严格拒收非法未转义引号 JSON），联合历史 `V2/V3`（`37` 调，含 `3` 笔 `IncompleteRead`）共 `49` 次 DeepSeek 调用、**`45` 个合法结果（`45/45 = 100% Accept`）**；另加 `2026-12-07` 实盘 `hand_d52ba0e399c0cbe9391a4bd5`（`Accept / put`）。
- **历史配置与版本身份追溯**：
  - `V2.2.7` 生产基线：`a4e7012` / `9ee38b7`，`player_initial_system@1.6-underwriting` + 旧版渲染，`cfg_9461512168ada0af70e51784`
  - `V2.2.8-rc2/r3`（`CCE-R1` 客观证据恢复 + 回固）：`f71278a` / `e890ef4`，`player_input_p0_strict@1.1`，`cfg_78fdccd4094006c1d7adc3cd`
  - `V2.2.8-r4` 候选生产（本轮 Part 1+2）：`player_input_p0_strict@1.2` + `A0`（`deploy/cognitive/active.json` `v2.2.8-cce-r2`），`cfg_910ca3215bfe82cec6fa6584`
  - 隔离候选 `A0+`（不进生产）：`player_initial_system@1.6.1-a0-plus-candidate` + `player_input_p0_strict@1.2`，`cfg_3a4a55e4a1ee21a51f81c8b2`
  - 已明确否定替换生产的配置：`P1 r2`（`player_initial_system@2.0-cce-r2-consolidated`）
- **三大竞争性解释（Steelman Hypotheses，未来评估须显式排除）**：
  - `S1`（`Pro` 同输入随机方差）：同输入下输出 Token 中位极差比 `1.795×`、选边一致率仅 `50%`（`p_two=0.25`）。
  - `S2`（输出压缩导致遗漏）：规则精简削减总输出 Token `-36.9%`、可见 Token `-38.7%`，但可能同时删失关键复核约束。
  - `S3`（近邻提醒移除混淆）：`P1 r2` 的改动与“移除末尾近邻提醒 + 五向括号消解”完全共线。

---

## 3. 十张 LLM 业务经验卡总账（`EXP-A01..E01`）

| 卡号 | 真实观察与失败机制 | 证据强度 | 竞争性解释 | 适用业务范围 | 本轮消费状态 | 待完成验证 / 版本记录 |
| :--- | :--- | :---: | :--- | :--- | :--- | :--- |
| **`EXP-A01`** | `@1.6` 末尾近邻提醒 + 格式显著性显著优于顶部 `3k` 字符大规则块；`A0` `3/3` 保留 P5/85% TP 认知提醒，`P1 r2` `0/3` | **中** | `S1`, `S2`, `S3` | 初始承保 `system_prompt` 布局 | **保留**（不机械删减 `A0` 近邻规则）；**不予消费**（不采纳 `P1 r2` 整体替换） | 若后续试测 `A0+`，须单独核验近邻提醒未稀释 |
| **`EXP-A02`** | `m1=new_entry` 下未显式锁定“容忍保持短腿外侧”时，模型常自相矛盾允许浅穿后返回；单一清晰约束下 V3+R2 相关风险组 **`0/6`**（`@1.6` `3/9`，含 `2026-12-04 ord06`） | **中-高** | `S1` (`p_two=0.2286`) | `deliver_verdict` 中 `m1` 与 `C1` 语义对齐 | **仅作为待验证候选**（已写入隔离 `A0+` 候选第一处微调，不进生产） | 需在 `render-1.2` + `6–10` 未消费自然牌面检验 |
| **`EXP-A03`** | `@1.6` `(3)` 窄枚举诱导模型将正常跨源盘口/图表观测误标为 `OBSERVED_UNALIGNED`（`A0 2/3` vs `P1 0/3`） | **中** | `S1`, `S3` | `C3` 不确定性描述与分源独立观测区分 | **仅作为待验证候选**（已写入隔离 `A0+` 候选第二处微调） + **本轮辅助澄清**（`render-1.2` 明确无符号差幅口径） | 待前瞻验证是否减少误贴同时不漏报真 `OBSERVED_UNALIGNED` |
| **`EXP-A04`** | `V2.2.8-rc2` (`render-1.1`) 单一复合 `exit_review_note` 使 `A0 2/3`（`ord03`/`ord05`）将机械 `M1` 与 `P5` 用 `AND` 混淆串联 | **中** | `S1` | `p0_strict@1` `## 读完后另写` 退出通道说明 | **本轮实现（B 类）**：`render-1.2` 将 `exit_review_note` 拆分为并列清晰的 `(1) 机械M1通道` 与 `(2) 独立持仓复核P5通道` | 渲染精确性已确定性验证；模型端错连是否消除待前瞻观测 |
| **`EXP-B01`** | 口头合规但推理仍借用冲突数据：`1121` `ord06` CoT 提及 `OBSERVED_UNALIGNED` `12×`（宽 `28×`），仍将 `-1,314.6 BTC` 当顺风锚点 | **中** | `S1` | 未对齐现货流证据的使用边界 | **保留为后续科研资产**（**CCE-R3 证据折迭对比实验**）；当前生产严禁隐藏 `OBSERVED_UNALIGNED` 原始数值 | 待未来独立立项开展折迭对照 |
| **`EXP-B02`** | 严禁让 LLM 口算 UTC 时间差：`V2 ord05` `6.4h→9+h`、`R1 ord01` `38m→62m`、`R2 1121` 双方均遗漏 `15:43 UTC` 返回仅距末点 `16 分钟`（并曾把跨度 `~23.7h` 混为连续停留） | **高** | 无（确定性算术错误反复复现） | `short_path_text` 完整 24h 路径关键事件相对时长 | **本轮实现（B 类）**：`render-1.2` 确定性预计算最近接近/进入/返回/全窗极值相对图表末点与读取时点时长，并显式声明“仅端点间隔、不推断中间连续路径或停留” | 数学与 `as-of` 已全量验证；模型利用效果待前瞻 |
| **`EXP-B03`** | 读取 ≠ 写入主字段：CoT 读取盘口 `4/6` 仅 `1/6` 写入最终 JSON；`1204` `182 USD` 跨源价差被忽略；`cognitive_notes` 分流关键事实 | **中** | `S1`, `S2` | 跨源原生盘口与图表末点对照、主裁决字段约束 | **本轮部分实现（B 类）**：`render-1.2` 预计算无符号 `|OB - chart|`；**待验证候选（C 类）**：`A0+` 增加“关键事实须写入主裁决字段”提醒 | 无符号差幅已验证；主字段写入率提升待前瞻 |
| **`EXP-C01`** | 长 CoT 自压缩歪曲合约尾端事实：`R2 ord04 (1130 P1)` 将 `1/S_T` 误总结为 `"Put 于 57k 最大约 3.5% BTC"` | **中** | `S1`, `S2` | 期权逆向赔付几何辅助 | **保留为后续科研资产**（不采用 Prompt 长篇解释，留待未来结构化预计算锚点实验） | 未来若开启 R3，直接用确定性表征替代口述公式 |
| **`EXP-D01`** | 删除冗余规则减少输出 `-36.9%`、耗时 `-37.4%`、费用 `-34.2%`，并避开 `A0 ord01` `551.9s` 贴近 `600s` 超时线（`p_two=0.25`），但不改善选边（`1130 P1 ord04` 将未测试的 `60,500` [`472.2 USD` 外] 误称为“已被当期证明成立的阻挡”） | **中** | `S1`, `S2`, `S3` | 全量规则删减与结构重构 | **不予消费**（拒绝用 `P1 r2` 替代 `A0`；去重提效机理仅归档供未来配合近邻自核卡对照考察） | 无进一步生产推广计划 |
| **`EXP-E01`** | 确定性解析契约绝不能依赖模型格式自觉：`Pro @1.6` 在 `extract_frozen_c_ids()` 上 **`0/14`（`14/14` 坍缩为 `{'C1'}`）**；`R1 ord04` 非法引号 JSON 严格拒收；`45/45 Accept` 为 `RULEBOOK`/MEBO 边界所致 | **极高** | 无（代码与真实指令实证） | `seal.parse_frozen_c_clauses` / `extract_frozen_c_ids`、持仓复核与 `build_entry_decision_basis`；JSON 严格拒收边界 | **本轮实现（A 类）** + **已在最新基线实现**（`R1 ord04` 严格拒收、同源客观证据采集） | `46/46` 真实调用 + 历史/敌对反例均已确定性验证通过 |

---

## 4. CCE 科研增量总消费清单（五类归属）

| 消费分类 | 项目 / 内容 | 对应依据与代码/文档位置 |
| :--- | :--- | :--- |
| **1. 已在最新基线实现** | (1) 同源客观证据全链路采集、双 `as-of`、ARD 防前瞻与无缝降级修复（`CCE-R1` 根因治理）；<br>(2) `M1` 因果成熟与持久化、`UNKNOWN` 10 字段绑定（Round 3）；<br>(3) 非法 JSON（如 `R1 ord04`）严格拒收不自动修补；<br>(4) `600s` 重模型超时下限、`max_tokens=32768`。 | `tools/astra_deal_runner_v1.py`, `tools/astra_execution_coordinator_v1.py`, `tools/astra_decision_seal_v1.py`, `tools/astra_financial_instruction.py`, `tools/astra_llm_transport_v1.py` |
| **2. 本轮应当实现（`A` + `B`）** | **A 类（确定性业务完整性）**：重构单入口 `parse_frozen_c_clauses` + `extract_frozen_c_ids`，打通持仓复核 ID/映射注入与 `build_entry_decision_basis` 同源消费，保留 `C1` 与 `condition_plan.json` 历史兼容。<br>**B 类（确定性认知辅助 `p0_strict@1.2`）**：预计算 24h 完整路径关键事件相对时长（`EXP-B02`）；输出**无符号**跨源盘口/图表差幅 `|OB - chart|`（`EXP-B03`）；拆清双通道并列 `exit_review_note`（`EXP-A04`）。 | `tools/astra_decision_seal_v1.py`, `tools/astra_hold_reviewer_v1.py`, `tools/astra_player_review_v1.py`, `tools/astra_player_input_v1.py` (`RENDER_VERSION='player_input_p0_strict@1.2'`), `tools/cognitive/default_v1.py`, `deploy/cognitive/active.json` |
| **3. 仅作为待验证候选（`C`）** | 极简 **`A0+`** 候选 Prompt（仅微调 3 句：`m1=new_entry↔C1` 锁定、正常跨源观测勿误贴 `OBSERVED_UNALIGNED`、关键事实入主字段）及 `6–10` 副未消费自然牌面预算申请（上限 `16–20` 调 / 谷时 `¥8.00` / 峰时 `¥14.00`）。 | `docs/research/cce/candidate_a0_plus_prompt.json`, `docs/research/cce/A0_PLUS_CANDIDATE_AND_BUDGET.md`（**严格隔离，未接入生产**） |
| **4. 不予消费** | (1) **`P1 r2` 整体替换 `A0`**（丢失近邻提醒且 `1130` 质量回退）；<br>(2) **`EXP-D01`** 为减字数/降延时重排删除末尾规则；<br>(3) 切换 `deepseek-flash` 上线替代 `Pro`（`n=3` 且出现算术错误）；<br>(4) 放宽/自动正则修补非法金融 JSON；<br>(5) 将 `45/45 Accept` 归因于指令故障或改为激进 `Reject` 规则。 | `RESEARCH_INDEX.md §2–4`, `A0_PLUS_CANDIDATE_AND_BUDGET.md` |
| **5. 保留为后续科研资产** | (1) **`EXP-B01`**：`OBSERVED_UNALIGNED` 数值折迭前瞻对照实验（待立项）；<br>(2) **`EXP-C01`**：期权逆向赔付 `1/S_T` 确定性表格预计算辅助；<br>(3) `4` 份原始上游 zip 归档、`REAL_20261121` 事后结果封存与盲态基线包。 | `CCE-R1/R2` 原始压缩归档（只读保留于 `scratch/`，待新自然牌局沉淀后按需立项） |

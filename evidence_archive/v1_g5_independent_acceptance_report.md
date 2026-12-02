# xxproject G5 — 独立综合业务链路验收报告（Reviewer: Carbon）

> [!CAUTION]
> **最终发布裁决：`BLOCKED_BY_CONFIRMED_DEFECTS`**  
> 候选提交 `codex/business-convergence @ 9f3ba89e45d1805549fa920c1982b26538baa6c7` 在 `G1–G4` 显著改善了实时扫描隔离、中文子项与多槽并发、实盘/研究分离、ledger memo 及 10009 退避；但在**继承真实生产历史数据、自然日程发牌与连续多周期运行**下，仍存在 **4 项经过源码与实操反证确认的发布阻断缺陷（`BLOCKER-1` ~ `BLOCKER-4`）**，不得直接发布至生产环境。

---

## 1. 基线、候选 SHA、累计 Diff 与验收环境

| 项目 | 核查事实 |
| --- | --- |
| **正式生产基线** | `9d634d10e86f0d164d0aceabc5af9680492cf07c`（直接前驱提交 `338280ac1e36f765b94791cfe3fe4c4f95a28ce5`） |
| **G5 最终候选** | `codex/business-convergence` @ **`9f3ba89e45d1805549fa920c1982b26538baa6c7`** |
| **提交祖先链（严格线性）** | `9d634d10` (Baseline) → `f4b0ee8427cd8b101e926302624b625c12574ab4` (G1) → `074d3bae91126454dbc9da4d0b9bb1c717ce7362` (G2) → `7f10fa342d0dcb21cca1d90c047fb90812a077ba` (G3) → `155f6d2f1929486207e2263023f82de2f6ca298c` (G4-A) → `9f3ba89e45d1805549fa920c1982b26538baa6c7` (G4-B) |
| **累计 Diff 规模** | `23 files changed, 4243 insertions(+), 1569 deletions(-)`（含退场 `tools/astra_exec_testnet_verify_v1.py` `-909` 行） |
| **原实施工作树状态** | [`.worktrees/business-convergence`](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence) 全程未改、工作区 clean、`HEAD == 9f3ba89e45d1805549fa920c1982b26538baa6c7`（G5 使用独立只读 worktree 并已清理） |
| **运行与测试环境** | Windows 11 + Python 3.12（`PYTHONDONTWRITEBYTECODE=1`）；Linux/systemd 实机隔离标为 `UNVERIFIED (UV-1)`；实盘 Deribit RPC / 外部 LLM 标为 `UNVERIFIED (UV-2)` |
| **顶层认知文档同步** | 已同步 2026-12-01 决策因子与两阶段蒸馏总纲至 [PROJECT_BASELINE.md](file:///C:<USER_HOME>/Documents/中性回路整合工程/PROJECT_BASELINE.md)（`§0`）与 [PROJECT_MEMORY.md](file:///C:<USER_HOME>/Documents/中性回路整合工程/PROJECT_MEMORY.md) |

---

## 2. 冻结发布阻断项（`BLOCKER-1` ~ `BLOCKER-4`）

### `BLOCKER-1`：2026-12-02 生产自然 `auto_deal` 阻断——`daily_r16@3` 计划身份冲突与全链上游盲区

- **触发条件**：生产 `shadow_dossiers/plans/daily_r16@3.json`（及 `11/29–12/01` 真实 `expected.json["plan"]`）已按 `338280ac~1` 固化 `prompt_version="player_initial_system@1.2-p5-candidate"`；升级至包含 `338280ac` 的 `9d634d10` 或候选 `9f3ba89e` 后，进入下一自然 `16:00Z` 窗口（`16:02..16:32Z` / 北京时间 `00:02..00:32`）。
- **因果链**：
  1. `338280ac` 将 [plan.daily_r16.v3_p5.json](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence/deploy/player_dossier/plan.daily_r16.v3_p5.json) 从 `@1.2-p5-candidate` 原地修改为 `player_initial_system@1.3-p5-native-types`，但未更换 `plan_id="daily_r16@3"`（`effective_at_ms=1795536000000` 也未后移），且候选 `9f3ba89e` 对该文件与 `9d634d10` **零差异**。
  2. `astra-player-deal.service` 经 `auto-deal` → `_auto_deal()` → `Dossiers.tick()` → `write(root/'plans'/'daily_r16@3.json', encode(plan))`（[astra_player_dossier_v1.py](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence/tools/astra_player_dossier_v1.py#L135-L140), [L821](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence/tools/astra_player_dossier_v1.py#L816-L825)）在调用 `expect()` 创建当期手牌之前直接抛出 `ValueError: immutable object conflict: daily_r16@3.json`；`_auto_deal()` 捕获并返回 `DEAL_BLOCKED / reason="ValueError" / hand_id=None`，CLI 退出码 `2`。
  3. **上游完全失明**：
     - [xxproject_server_health_v1.py](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence/tools/xxproject_server_health_v1.py#L528-L539) `_check_player_plan()` 仅校验 JSON 可读且 `mode=="SHADOW_ONLY"` 与 `execution_allowed is False`。
     - [astra_player_tracking_v13.py](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence/tools/astra_player_tracking_v13.py#L8500-L8530) `prewarm` 与 [astra-player-prewarm.service](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence/deploy/xxproject_server/systemd_units_unified/astra-player-prewarm.service#L16) **未传入 `--root`**，不比对 `plans/<plan_id>.json`。
     - [build_release.py](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence/deploy/xxproject_server/build_release.py#L287-L294)、[deploy_release.py](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence/deploy/xxproject_server/deploy_release.py#L408-L413)、`astra-player-prewarm.service`、[astra-player-deal.service](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence/deploy/xxproject_server/systemd_units_unified/astra-player-deal.service#L16)、`xxproject_server_health_v1.py:798` 均硬编码 `plan.daily_r16.v3_p5.json`。
     - `tests/test_astra_p5_candidate.py:1665-1777` 使用全新空白 `tmp_path / "dossiers"`，无法检出旧 `plans/daily_r16@3.json` 冲突。
- **G5 实证复现（`repro_1_dec02_natural_autodeal_outage` @ [g5_natural_upgrade_results.json](file:///<V1_SCRATCH>/g5_natural_upgrade_results.json)）**：
  - 使用含真实 `11/29–12/01` 卷宗及历史 `daily_r16@3` 的隔离目录、不预创建 `Deribit_BTC_20261202T080000Z`：`_check_player_plan` 返回 `ok: true`、`prewarm` 进入 `PREWARM`；随后全部 7 个正式窗口节拍（`16:02..16:32Z`）与真实 wall-clock CLI `auto-deal` 子进程全部返回 `DEAL_BLOCKED / reason="ValueError"`（退出码 `2`），`Dossiers.tick()` 直报 `ValueError: immutable object conflict: daily_r16@3.json`，`Deribit_BTC_20261202T080000Z` 未创建、`llm_calls_under_conflict: 0`。
- **计划身份全仓盘点与最小修复方向**：
  - `daily_r16@2`（[plan.daily_r16.v2.json](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence/deploy/player_dossier/plan.daily_r16.v2.json)，Formal A `@1.0`）、`daily_r16@3`（线上已固化 `@1.2-p5-candidate`）、`daily_r16@4`（[plan.daily_r16.v4_rollback_formal_a.json](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence/deploy/player_dossier/plan.daily_r16.v4_rollback_formal_a.json)，Formal A 单步回滚专用）均已占用。
  - **最小修复**（已在 `repro_1` 隔离实测闭环 `VALID → Accept/Put → TP_MANAGED` 且未补发错过的 12/01 16:00Z）：
    1. 将 `plan.daily_r16.v3_p5.json` 字节级恢复为 `338280ac~1`（保留 `daily_r16@3` + `@1.2-p5-candidate` 不动）。
    2. 新增独立计划 `deploy/player_dossier/plan.daily_r16.v5_p5_native_types.json`：`plan_id="daily_r16@5"`、`version="5.0.0"`、`supersedes="daily_r16@3"`、`prompt_version="player_initial_system@1.3-p5-native-types"`、`effective_at_ms` 设在发版静默窗之后的**下一未来 `16:00:00Z` 锚点**（例如 `2026-12-02T16:00:00Z` = `1796227200000`，绝不设回 `<= 1796140800000`）。
    3. 同步切换 `prewarm.service`、`deal.service`、`build_release.py`、`deploy_release.py`、`xxproject_server_health_v1.py` 消费新计划路径，并为 `prewarm`、`deploy_release` verify 与健康检查增加对 `shadow_dossiers/plans/<key(plan_id)>.json` 字节一致性的确定性预检。

### `BLOCKER-2`：`LockedCandidateStore` 跨冷归档计数与导出预算截断风险

- **触发条件**：生产 `.env` 模板 `ASTRA_LOCKED_MAX_SAMPLES=1440`（[workbench-v20.env.example](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence/deploy/signal_audit/workbench-v20.env.example#L43)）或代码默认 `3000`，持续运行保留 `3d` dense + `30d` sparse + `60d` drop。
- **因果链**：
  - [astra_locked_candidate_store_v1.py](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence/tools/astra_locked_candidate_store_v1.py#L415-L416)、[L1370](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence/tools/astra_locked_candidate_store_v1.py#L1368-L1392) 的 `_point_count(state)` 统计了所有未设 `thinned=True` 的历史点（包括 `cold_archived_at_ms` 已密封历史局）。
  - G5 90 天连续压测（[g5_scale_results.json](file:///<V1_SCRATCH>/g5_scale_results.json)）实测：`run_b0`（16h 生产 DTE, `max_samples=1440`）在第 **25** 天、`run_b1`（24h, `1440`）在第 **12** 天、`run_b2`（36h, `3000`）在第 **23** 天均触发 `PAUSED / sample_budget_exhausted`（而一旦某次未先被稀疏化回落至阈值下且处于满额状态，`lock()` 第 `415` 行直接抛 `sample_budget_exhausted` → `LOCK_BLOCKED` 阻断新局入场）。
  - 附加：`astra_workbench_v20.py:6376`（`shadow_tracking("export")`）仅传 `max_points=max(2, self.config.locked_max_samples)`，`repro_2` 实测当某局总点数 `15 > locked_max_samples=10` 时，`export` 返回 `thinned: true, points: 10`，将导致轨迹密封 `complete_native_series=False`。
- **最小修复方向**：`_point_count` / 采样预算只计未 `cold_archived_at_ms` 的热态局（历史字节受 `max_bytes` 与 60d 稀疏/清理独立约束）；`export` 参考 `compact_locked` 第 `4195` 行使用 `max(2, int(summary.get("point_count") or 0) + 10, self.config.locked_max_samples)`。

### `BLOCKER-3`：`compact_locked()` 竞态将已成交并自然到期结算的实盘局永久篡改为 `UNENTERED_EXPIRED_OFFICIAL`

- **触发条件**：
  - **路径 A（正常 08:00–08:10 UTC 周期时序）**：实盘开仓局自然到期并完成资金交割（`cashflow_settled=True`），`astra-player-settle.timer`（`08:06Z`）写入 `OFFICIAL outcome.json` 后、`astra-player-sync`（5 分钟级）尚未调用 `archive_settled_live_executions` 写入 `live_settlement.json` 之前，`compact_locked()` 触发执行。
  - **路径 B（Coordinator 状态不可读）**：`public_status.json` 缺失或损坏时，`_read_public_exec_status` 返回带 `last_error` 的字典而不抛异常，`compact_locked()`（[astra_workbench_v20.py](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence/tools/astra_workbench_v20.py#L4163-L4194)）仍置 `live_index_ok = True`。
- **因果链 & G5 复现（`repro_2_compact_locked_settled_live_expiry_race`）**：
  - `compact_locked()` 仅以 `cashflow_settled is not True` 构造 `unsettled_live`，忽略 `mainnet_filled_by_hand`；实盘已结算（`True`）反而被判定“非未结清”，错贴 `UNENTERED_EXPIRED_OFFICIAL` 轨迹封签并写入 `cold_archived_at_ms=1795766765000`。
  - 随后 `archive_settled_live_executions` 补写 `live_settlement.json` 时见 `trajectory_archive.json` 已存在便跳过；此后 `ensure_terminal_archive()`（`astra_player_tracking_v13.py:540-547`）因“封签为 `unentered_expired_official` 但磁盘已有 `live_settlement.json`”而在两条分支全部返回 **`False`**，永久破坏实盘轨迹归因且锁死 60 天清理。
- **最小修复方向**：`compact_locked()` 必须同时把 `by_hand_id`（`mainnet_filled_by_hand`）排除在 `UNENTERED_EXPIRED_OFFICIAL` 之外（与 `all_live_by_hand` 未结清合并）；`live_index_ok` 必须校验证实 `status` 非缺损/非 `last_error`。

### `BLOCKER-4`：超过 128 笔未入场拒因后长期研究端永久盲区

- **因果链 & G5 实测（`probe_2_settled_220_and_rejects_150` @ [g5_scale_results.json](file:///<V1_SCRATCH>/g5_scale_results.json)）**：
  - 全量 `hand_admission_rejects` 仅保存在 `0o600` 属主 `astra-exec` 的 `exec_store.sqlite`（`astra_exec_store_v1.py:583-605`）；[public_status.json](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence/tools/astra_execution_coordinator_v1.py#L3820-L3824) 仅截断输出最新 `[:128]` 条；`settled_ledger.json` 不含未入场拒因；`tracking` 也未向原手牌目录或 `audit_record()` 落盘 `admission_reject`。
  - 实测 `150` 条拒因下：`sqlite_rejects_total=150`、`public_status_rejects_count=128`、`earliest_hand_in_public_status=false`、`workbench_earliest_has_admission_reject=false`、`audit_record_earliest_has_admission_reject=false`、`audit_record_newest_has_admission_reject=false`（与 2026-12-01 顶层总纲 §0.4 禁止因丢失未入场拒因造成幸存者偏差直接冲突）。
- **最小修复方向**：Coordinator 同步写可读（`0o644`）持久化快照（如 `admission_rejects_ledger.json` 或 append-only `settled_ledger` 同目录附属件），由 `tracking` 幂等归档至对应 `hand/tracking/admission_reject.json` 并接入 `audit_record()`。

---

## 3. 非阻断缺陷（`NON_BLOCKING`）、Opus 前端适配清单与未验证边界

- **`NON_BLOCKING` 后端与契约**：
  - `NB-1`：`astra_workbench_v20.py:4163-4171` `compact_locked()` 对 `_read_public_exec_status()` 返回 `last_error` 仍置 `live_index_ok=True`（建议与 `BLOCKER-3` 同轮两行补齐）。
  - `NB-2 (Dossiers.summary link)`：已锁定但因未入场到期的手牌（`UNENTERED_EXPIRED_OFFICIAL`），`summary()` 仍保留 `/#lock-lce_...` 链接（不影响账本）。
  - `NB-3 (Col-0 Chinese continuation)`：实测 `说明：`、`1. Put：`、`2. Call：` 无缩进延续/裸列表可诱发假冲突触发 `CONTRACT_FAILED`（保守拒单不越权）。
  - `NB-4 / NB-5 / NB-6`：`exec_contracts._reconcile_commands` 陈旧 3 元组注解；`entry_armed=False` 时逐手拒因静默不记 telemetry（设计或轻微可观测差）；Coordinator 冷启动 ~1–2s `public_status.json` 短暂缺失窗导致外部部署脚本探针偶发误判（见 `g5_release_results.json`）。
- **Opus 前端最小适配清单（5 项后端已产出但 `deploy/astra_workbench_v3/` 尚未消费的契约，独立于本次阻断发版）**：
  1. [locks.js](file:///C:<USER_HOME>/Documents/中性回路整合工程/.worktrees/business-convergence/deploy/astra_workbench_v3/locks.js#L129-L143)：`latch` 优先于 `NATURAL_EXPIRY_SETTLED`，导致 `AI_REVOKE` 后 `RX=0` 自然到期仍显示撤销锁存文案。
  2. `player-audit.js`：尚未渲染 `audit_record()` 返回的 `live_execution_archive`。
  3. `current-hand.js:4-37`：缺少 `LIVE_EXECUTION_ARCHIVED` 状态标签，且 `ARCHIVED` 在 `archive_basis === "LIVE_EXECUTION_SETTLED"` 时仍误写“仅作影子参考”。
  4. `execution.js:508-513, 625-641, 681-691`：`reason_text` 原样透出枚举码、`renderMore` 漏掉拒因、`renderIdle` 未读 `actual_exit_reason`。
  5. `app.js:1409-1437`：`overlayLiveExecution` 遗漏透传 `actual_exit_reason`、`terminal_outcome`、`exit_latch_reason`、`entry_closure_reason`。
- **`UNVERIFIED` 边界**：
  - **`UV-1`**：真实 Linux/systemd 主机切流、`systemctl` 启动竞争与 `astra-exec` / `astra-workbench` / `bitnami` 多 UID 文件权限隔离（Windows 上仅可执行 `--no-systemd` 隔离预演）。
  - **`UV-2`**：实盘 Deribit 主网 REST 速率与真实外部交易大模型在 `16:00Z / 08:00Z` 自然窗口的响应抖动。
- **`NOT_A_DEFECT`**：`180s TTL` 严卡、首牌严禁 float/模糊数字强转、尾部附加 JSON 拒单、资本/净信用不足/行情过期拒单、M1 先于 P5 机械撤回、`AI_REVOKE` 无成交时按 `NATURAL_EXPIRY_SETTLED` 归因、冷归档保留 60 天后清理且 `audit_record()` 仍可读 `trajectory_archive.json`。

---

## 4. G1–G4 独立源码审阅与全链/长历史实证摘要

| 验证面 | 核心核查结论与实测数据（全部来自独立构造脚本与未放松断言回归） |
| --- | --- |
| **G1 实时消费与恢复** | `scan_p5_dossier_root` 仅扫描活跃未过窗手牌；200 / 400 / 2000 历史事件（后者叠加 60 个历史卷宗、180 手牌）单 tick 分别仅 **4.96ms / 4.97ms / 7.00ms**（`check_condition_calls=0`）；控制面 `POST` 与 `/health-fresh` 互不污染。（见 [g5_scale_results.json](file:///<V1_SCRATCH>/g5_scale_results.json)） |
| **G2 合法决策交接** | 429 暂态下合法 ready 槽保留并在 6s 后过期清理；双锁并发仅 1 次行情刷新 + 1 次 lock；中文 `## Accept / Put`（`3` 处标量正交转换）通过，重复段落/尾部追加/`300000.0` float 均拒收。（见 [g5_matrix_results.json](file:///<V1_SCRATCH>/g5_matrix_results.json)） |
| **G3 生命周期与研究完整性** | 正常提前止盈平仓 `TP_FILLED_EARLY_EXIT / EARLY_FLAT_SETTLED`（`+0.00081 BTC`）、`Reject/Unknown` 正常 `outcome_graded=true`；真实 `11/29`（`live_settlement.json` SHA-256 `498d4c79...`）、`11/30`、`12/01` 卷宗在 `dos_root/dossiers` 标准布局下完成 3 日 `settle_due` 且实盘账本零漂移。但受 `BLOCKER-2/3/4` 阻断。（见 [g5_natural_upgrade_results.json](file:///<V1_SCRATCH>/g5_natural_upgrade_results.json)） |
| **G4 运行时与历史债务** | 220 笔实盘已结清库下冷启动 tick `160.49ms`、memo 命中 tick **`8.69ms` / 0 次重写**；`SAVEPOINT/ROLLBACK` 保留 PnL `-0.00132000`，跨连接修改后通过 `PRAGMA data_version` 自动失效果实更新为 `-0.00152000`；TP 10009 退避窗内不阻断 `AI_REVOKE` 紧急平仓（1 次 RX 指令）；`_need_tx_logs()` 扣留场景持续未结清并能感知晚到流水完成两阶段结算。（[g5_scale_results.json](file:///<V1_SCRATCH>/g5_scale_results.json)） |
| **Release 构建与升级演练** | `release_id=xxproject-server-9f3ba89e45d1-484839a3d19d`（245 文件，核心 `signal_core=2.0.7`）；Testnet 脚本与旧 unit 已移出，M1 `check.service`、`settle.timer` 与 `90-live-production.conf` 全保留，SQLite/资本授权/历史卷宗安装→升级→回滚全程通过（[g5_release_results.json](file:///<V1_SCRATCH>/g5_release_results.json)）；但因 `BLOCKER-1` 对新旧 `player-plan` 缺少身份预检而未封口。 |
| **原 Pytest 回归纪律** | 全量 `263/263` 通过（Batch 1 `94 passed` + Batch 2 `155 passed` + Joint 无夹具 `9 passed, 5 skipped` + 挂载真实 12/01 `Deribit_BTC_20261201T080000Z` 夹具复验 `5 passed`，合计 **`14 passed, 0 skipped`**）；无删减/放松原有效断言。（已揭露 `test_p5_plan_promotion_cutover_and_formal_a_rollback` 空白 `tmp_path` 导致漏检 `BLOCKER-1`）。 |

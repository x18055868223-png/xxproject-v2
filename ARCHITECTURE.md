# ARCHITECTURE — Production Pipeline, Authorities & Module Boundaries

## 1. End-to-End Business Chain

1. **Observation & Market Archive (`astra_signal_producer_v1.py`, `astra_kpf_light_v1.py`, `astra_map_data_server_v24.py`, `astra_research_archive_v1.py`)**:
   - Consumes read-only FMZ signal snapshots (`neutral_regulation_demo_fmz.py` v2.0.7, `read_only_demo=True`), Deribit books/index/options chain, KPF light metrics, and MAP levels into `/var/lib/xxproject/research_archive`.
2. **Prewarm & Scheduled Deal (`astra_player_tracking_v13.py` `prewarm` / `auto-deal`, `astra_player_dossier_v1.py`)**:
   - Daily schedule follows active plan `daily_r16@7` (`deploy/player_dossier/plan.daily_r16.v7_financial_interface.json`, effective `2026-12-04T16:00:00Z`).
   - `15:50Z`: `prewarm` validates archive readability, compatibility of `plan.daily_r16.v7_financial_interface.json` against `shadow_dossiers/plans/`, and readiness.
   - `16:02Z–16:17Z`: `auto-deal` builds frozen `evidence/{input.md, source.json, identity.json}`, requests the AI player under strict `p0_strict@1` / `p2_strict@1` contracts, and binds the structured financial verdict to the frozen contract and canonical M1 condition.
   - Historical missed slots (`> deal_grace_ms`) are never backfilled automatically.
3. **Quote-Lock Handoff & Tracking (`astra_player_tracking_v13.py`, `astra_workbench_v20.py`, `astra_locked_candidate_store_v1.py`)**:
   - First valid `Accept` writes `tracking/request.json` and calls Workbench HTTP `POST /api/workbench/shadow-tracking` (`lock`) within the `60m` retry handoff window (`HANDOFF_MS`).
   - Workbench locks an `lce_*` episode (`max_active=4`, `max_episodes=64` hot limit, `max_samples=3000`, `RETENTION_DEFAULTS` 2h/3d/7d/30d/60d) and saves immutable `tracking/t0/point.json` and `tracking/link.json`.
4. **Live Execution Coordinator (`astra_execution_coordinator_v1.py`, `astra_exec_policy_v1.py`, `astra_exec_store_v1.py`, `astra_exec_contracts_v1.py`)**:
   - Single-writer daemon running under `astra-exec` UID (`exec_store.sqlite`, `0o600`), scanning eligible dossier hands via `ReadOnlyPaths`.
   - Enforces continuous execution authorization (`entry_armed`, `max_qty_btc = 0.1 BTC`, `max_active_episodes = 1`, real account funds / PM-or-SM margin / liquidation buffer — with retired `budget_cap_btc`/`effective_budget_btc` hard budget throttling removed in V2.0.2 and residual zero-cap initialization checks cleaned in V2.0.3 while preserving historical settled PnL and `-30%` stress loss as observation), `180s` decision TTL (`max_decision_age_ms`), `entry_revalidated_at_ms` + `30s` grace, fresh two-leg book checks, protective-leg-first entry (`EP` then `ES`), `85%` TP limit (`TP_MANAGED`), phase-aligned independent `M1` mechanical invalidation (`M1_MECHANICAL_EXIT`, `astra-player-check.timer` `*:*:05` + local due-tick gating + foreground index fetch + `0.25s` active coordinator watcher), touch-and-evidence-gated `P5` subjective revoke (`AI_REVOKE`), and independent naked-short emergency guard (`NAKED_SHORT_BREACH_EXIT`).
   - Publishes atomic projections (`public_status.json`, `settled_ledger.json`, `hand_admission_rejects.json`), records non-blocking critical-event orderbook/account/RPC evidence (`execution/evidence/exec_evidence-YYYY-MM.jsonl`, exempt from routine log retention), keeps `TERMINAL` hand admission rejects write-once immutable against post-TTL shadow events, and reconciles late `TX_LOG` events (2h IDLE poll + 48h persistent `post_settle_tx_reconciled_ms` catchup across restarts and overlapping active episodes).
5. **Hold Review, Official Settlement & Archival (`astra-player-sync`, `astra-player-check`, `astra-player-settle`, `astra_workbench_v20.py`)**:
   - `astra-player-sync`: runs Phase 0 idempotent archival under `bitnami` write ownership:
     - `archive_settled_live_executions()`: freezes `tracking/live_settlement.json`, appends ordered `live_settlement_revisions/rev_*.json` revisions on late `TX_LOG` changes, writes `LIVE_EXECUTION_ARCHIVED` / `LIVE_EXECUTION_REVISED` events, and upgrades prior trajectories (`LIVE_EXECUTION_SETTLED`).
     - `archive_hand_admission_rejects()`: archives `TERMINAL` and expired `TRANSIENT` rejects from unbounded `hand_admission_rejects.json` into `hand/tracking/admission_reject.json` and atomically removes stale rejects if the hand later enters execution.
     - `archive_unentered_expired_trajectories()`: runs **only in `LIVE` mode** (`_is_live_production_mode`) and **fail-closed** (`is_healthy_live_exec_status`) after official expiry outcome lands, sealing `UNENTERED_EXPIRED_OFFICIAL` without overwriting `terminal.json`.
   - `astra-player-settle`: settles daily expiry at `08:00Z+` (`outcomes/outcome_*/outcome.json`).
   - Workbench `compact_locked()` (`astra-workbench` UID, read-only toward `shadow_dossiers`): calls `ensure_terminal_archive()` (checking native series completeness, `terminal.json`, `_valid_live_settlement()`, or `UNENTERED_EXPIRED_OFFICIAL` once sealed by `bitnami`), stamps `cold_archived_at_ms` to free the 64-episode hot budget, and skips `PermissionError` gracefully if `bitnami` has not yet sealed an unentered hand.
6. **Read-Only Cockpit UI (`deploy/astra_workbench_v3/`)**:
   - Served read-only via session-authenticated Workbench API (`astra_workbench_session_v1.py`, cookie + bearer enforcement, loopback HTTP-only shadow service). Separates `live_execution_archive` from counterfactual `outcome` scoring, derives hot vs. cold storage counts from `cold_archived_at_ms`, hides expired rounds from `#current-hand`, isolates V1 historical records behind 1-click toggles while keeping full ledger/evidence queryability, and renders runtime release identity + true `deployed_at_ms` from `RELEASE_MANIFEST.json` / `release_pointers.json` (`deployments.jsonl` fallback).
   - Shared cross-process Deribit two-lane slot pacing (`astra_deribit_cooldown_v1.reserve_slot`, offset `astra-research-archive.timer` `*:03/10`) separates foreground formal deal/quote/lock requests (`priority="foreground"`, zero queueing behind background loops, yielding background callers via `fg_until_ms`) from background samplers (`astra-signal-producer`, `astra-research-archive`, background discovery/expiry_gamma); Workbench uses incremental review-only ledger indexing (`UnderwritingLedger.review_index()`), stat-cached fact/chain-audit/locked summaries, live tracker status injection on `/player-audit/current`, and primary `last_transient_reason` surfacing on `#current-hand`.

## 2. Single Sources of Truth (SSOT)

| Concern | Authoritative Source / Entrypoint | Secondary Consumers (Read-Only) |
| :--- | :--- | :--- |
| Active Schedule & Prompt Identity | `ACTIVE_PLAYER_PLAN_FILENAME` in `tools/astra_player_dossier_v1.py` (`plan.daily_r16.v7_financial_interface.json`, `daily_r16@7`) | `build_release.py`, `deploy_release.py`, `xxproject_server_health_v1.py`, systemd `prewarm`/`deal` |
| Live Execution State & Capital Auth | `exec_store.sqlite` (`astra_execution_coordinator_v1.py`) | `public_status.json`, `settled_ledger.json`, `hand_admission_rejects.json`, Workbench v20/v3 |
| Live Exec Health & LIVE Mode Gate | `is_healthy_live_exec_status()` & `resolve_runtime_exec_mode()` (`tools/astra_exec_contracts_v1.py`) | `astra_player_tracking_v13.py`, `astra_workbench_v20.py` |
| Live Settlement Revisions | `valid_live_settlement_revisions()` (`tools/astra_player_dossier_v1.py`) | `archive_settled_live_executions()`, `audit_record()`, `episode_management_summary()`, `summary()` |
| Real-Fill Protection Boundary | `_has_real_live_fill()` (`astra_workbench_v20.py` / `astra_player_tracking_v13.py`) | `compact_locked()`, `_active_or_filled_live_hand_keys_checked()` |
| Locked Hot/Cold Capacity | `_point_count(..., include_cold=False)` (`tools/astra_locked_candidate_store_v1.py`) | `compact()`, `shadow_tracking("readiness" / "export")` |

## 3. Linux Multi-UID Permission Boundary (`xx-eu`)

- `astra-exec` (uid 995): Owns `/var/lib/xxproject/execution` (`exec_store.sqlite` `0o600`; projections `0o644`). Mounts `shadow_dossiers` `ReadOnlyPaths`.
- `bitnami` (uid 999, group `research`): Owns `/var/lib/xxproject/workbench/shadow_dossiers` (`2750` dirs, `g+r` files) and writes `outcomes/`, `live_settlement.json`, `admission_reject.json`, and `trajectory_archive.json`.
- `astra-workbench` (uid 994, supplementary groups `bitnami research`): Owns `/var/lib/xxproject/workbench/locked_candidates` (`2750`) and `/var/lib/xxproject/llm` (`2770`). Holds `ReadOnlyPaths=/var/lib/xxproject/execution` and zero execution-control privileges (`60-exec-control.conf`).

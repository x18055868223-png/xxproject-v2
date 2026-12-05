# ARCHITECTURE — Production Pipeline, Authorities & Module Boundaries

## V2.2.0 Governed Architecture (Root Causes R1–R5 Resolved)

V2.2.0 consolidates formal business execution onto a Workbench-free, non-blocking, single-authority critical path while preserving all financial rules and read-only sidecars (`signal-producer`, `gexmonitorapi`, `signal-audit-materialize`, Workbench v3 UI):

1. **Direct Sealed Admission (`tools/astra_decision_seal_v1.py`, `tools/astra_execution_coordinator_v1.py`)**: Coordinator consumes sealed `financial-verdict-frozen@1` decisions directly from `hands/<hand_id>/decision.json` (`attempt.json`, `request.json`, `response.raw`, `condition_plan.json`) using pure-stdlib verification + mtime/size-keyed `_SEAL_CACHE` without importing `astra_player_dossier_v1` or consulting Workbench / `LockedCandidateStore` / `tracking/link.json`. Legacy `tracking/link.json` V2.1 hands remain readable through the same admission boundary (`DIRECT_SEALED` vs `LINKED`), with `SPOT_NOT_STRICTLY_OUTSIDE_SHORT` enforced at both ADMIT and EP.
2. **Non-Blocking In-Process M1 (`tools/astra_player_condition_v1.py`, `tools/astra_path_math_v1.py`, `ExecutionCoordinator._run_in_process_m1_check`)**: Mechanical invalidation runs directly inside Coordinator (`m1_*` SQLite columns + idempotent `ALTER TABLE` migration, `M1_CHECK` critical evidence, `active_episode.m1_status` in `public_status.json`). Index bars fetch on a bounded daemon thread (`3.0s` join, short-timeout `DeribitRestAdapter.get_index_chart_data`, `15s` failure cooldown) so slow HTTP/LLM/P5 never blocks TP, M1, or `NAKED_SHORT_BREACH` exits.
3. **Isolated Deal Runner, Shared Transport & Cooldown Lanes (`astra_deal_runner_v1.py`, `astra_llm_transport_v1.py`, `astra_market_snapshot_v1.py`, `astra_deribit_public_v1.py`, `astra_deribit_cooldown_v1.py`)**:
   - `astra_llm_transport_v1` provides single-authority SSE streaming (`300s` idle timeout, TCP `SO_KEEPALIVE`) and SNTP clock check (`<=5_000ms` skew) for both deal issuance and P5 review.
   - `astra_deal_runner_v1` enforces per-hand non-blocking locks (`_acquire_hand_lock`), `<300s` retry budget, `DELIVERY_UNKNOWN` / in-flight `DISPATCHED` idempotency fences, and safe `PARSE_FAILED` replay handling.
   - `astra_deribit_cooldown_v1` isolates `lane="foreground"` from background 429s across all producers, archive samplers, and Workbench expiry-gamma workers.
4. **Isolated P5 Hold Reviewer & Maintenance (`tools/astra_hold_reviewer_v1.py`, `tools/astra_dossier_maintenance_v1.py`)**:
   - `astra-hold-reviewer.service` (`User=bitnami`) reads Coordinator's `0o644` `public_status.json` (`_episode_from_public_status`) instead of `0o600` `exec_store.sqlite`, verifies `decision.json`, and enforces strict dual-proof `AI_REVOKE` (`POST_ES_POSITION` + `CONFIRMED_TOUCHED`) before writing `hands/<hand_id>/events/`.
   - `astra-dossier-maintenance.service` archives `hand_admission_rejects` passively without affecting critical execution paths.
5. **Cognitive Freedom Boundary (`tools/cognitive/`, `deploy/cognitive/active.json`)**: `CognitivePlugin` separates evidence rendering, FHS/Bayesian/EV modeling, prompts, and optional `cognitive_notes` from sealing, transport, and execution infrastructure.

## V2.1 candidate delivery path

The packaged deal and prewarm units select immutable Plan `daily_r16@8`. The request builder loads the cognitive Prompt from `deploy/player_dossier/initial_prompt.json`. The initial market packet, model, attempt, clocks and candidate contracts are bound to the request. `tools/astra_financial_instruction.py` supplies one named Responses function, `deliver_verdict`. It offers only the candidates frozen for that hand. A hand with no candidates offers Reject and Unknown.

The transport records the complete provider event and verifies its model, response identity, finalized arguments and output inventory against observed stream events. The dispatcher also archives the exact provider request body. Only completed calls of the named function carry financial authority. Dossier admission validates every call against the same request-scoped schema. It collapses equivalent instructions, combines distinct audit reasons deterministically for the same responsibility, and withholds admission if any authoritative call is invalid or responsibilities conflict. C and ARD compare byte-for-byte after trimming outer whitespace. The original reply and a deterministic representative preserve the source wording. Differently worded responsibilities require separate evidence of equivalence that this interface does not infer.

`Dossiers.respond` seals the first valid attempt and its condition plan. `decision.json` projects that attempt. Workbench, Tracking and Coordinator operate on the seal and the existing quote, time, capital and order checks. Recovery verifies the seal without rerunning the instruction reducer. Earlier Plan versions retain their own interpretation for old receipts. Neither an unsuccessful tool call nor analysis prose invokes that interpretation for Plan 8.

| Observed delivery | Local result |
| --- | --- |
| All completed calls agree on the same valid responsibility | Seal one immutable attempt. Accept proceeds to quote lock. Reject or Unknown completes the hand without an entry request. |
| A completed call is malformed, its candidate was never offered, or a second call changes the responsibility | Preserve the response and record a delivery error. No entry request or automatic reinterpretation. |
| The provider confirms an output-token limit before complete financial delivery | Use the existing bounded recovery policy if the reply window and budget permit. |
| Explicit 429 or 503/529 overload before any receipt | Use the existing cooldown and bounded recovery policy. |
| Missing terminal event or local timeout | Preserve available evidence as ambiguous. No automatic resend. |
| Committed decision with a missing projection or lock | Recover the projection from the seal and continue from the existing decision. |

## 1. End-to-End Business Chain

1. **Observation & Market Archive (`astra_signal_producer_v1.py`, `astra_kpf_light_v1.py`, `astra_map_data_server_v24.py`, `astra_research_archive_v1.py`)**:
   - Consumes read-only FMZ signal snapshots (`neutral_regulation_demo_fmz.py` v2.0.7, `read_only_demo=True`), Deribit books/index/options chain, KPF light metrics, and MAP levels into `/var/lib/xxproject/research_archive`.
2. **Prewarm & Scheduled Deal (`astra_player_tracking_v13.py` `prewarm` / `auto-deal`, `astra_player_dossier_v1.py`)**:
   - Deployed V2.0.5 uses `daily_r16@7`. The V2.1 package selects `daily_r16@8` without overwriting historical plans.
   - At 15:50 UTC `prewarm` validates archive readability, the configured Plan against `shadow_dossiers/plans/`, and readiness.
   - `16:02Z–16:17Z`: `auto-deal` builds frozen `evidence/{input.md, source.json, identity.json}`, requests the AI player under strict `p0_strict@1` / `p2_strict@1` contracts, and sends the exact request under `financial-verdict@1`. Dossier admission binds the reply to the frozen candidates and generates the canonical M1 condition.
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
| Active Schedule & Financial Interface | `ACTIVE_PLAYER_PLAN_FILENAME` in `tools/astra_player_dossier_v1.py` (`plan.daily_r16.v7_financial_interface.json`, `daily_r16@7`) | `build_release.py`, `deploy_release.py`, `xxproject_server_health_v1.py`, systemd `prewarm`/`deal` |
| Initial Financial Verdict | `Dossiers.respond` atomically publishes the immutable attempt bundle. `decision.json` projects the first valid attempt | Workbench, Tracking and Coordinator |
| Cognitive Prompt | `deploy/player_dossier/initial_prompt.json` and the exact sent text and hashes in each `request.json` | Initial request builder and audit |
| Live Execution State & Capital Auth | `exec_store.sqlite` (`astra_execution_coordinator_v1.py`) | `public_status.json`, `settled_ledger.json`, `hand_admission_rejects.json`, Workbench v20/v3 |
| Live Exec Health & LIVE Mode Gate | `is_healthy_live_exec_status()` & `resolve_runtime_exec_mode()` (`tools/astra_exec_contracts_v1.py`) | `astra_player_tracking_v13.py`, `astra_workbench_v20.py` |
| Live Settlement Revisions | `valid_live_settlement_revisions()` (`tools/astra_player_dossier_v1.py`) | `archive_settled_live_executions()`, `audit_record()`, `episode_management_summary()`, `summary()` |
| Real-Fill Protection Boundary | `_has_real_live_fill()` (`astra_workbench_v20.py` / `astra_player_tracking_v13.py`) | `compact_locked()`, `_active_or_filled_live_hand_keys_checked()` |
| Locked Hot/Cold Capacity | `_point_count(..., include_cold=False)` (`tools/astra_locked_candidate_store_v1.py`) | `compact()`, `shadow_tracking("readiness" / "export")` |

## 3. Initial Verdict Admission and Consumption

V2.0.4 separated the cognitive Prompt from `financial-verdict@1`. V2.0.5 makes `Dossiers.respond` the single production admission point. Review capture retains the raw provider receipt, and the Dossier verifies the dispatched request, reply, hand and candidates before deterministic normalization. The same normalization accepts explicit equivalent representations within the JSON verdict and its condition plan. Entry choices cannot be inferred from analysis prose.

- A valid admission publishes `attempt.json`, `request.json`, `response.raw`, and for Accept, `condition_plan.json` together via the existing atomic directory publication. The `financial-verdict-frozen@1` record binds the verdict to the hand and frozen evidence, exact request and response hashes, and the condition-plan bytes. `decision.json` is the immutable first-valid projection. Recovery can rebuild this projection from a committed attempt.
- Workbench and Tracking verify the frozen record, select the original candidate, and carry the sealed condition plan into quote lock and T0. Coordinator consumes the existing dossier, lock, and execution evidence under current financial and venue constraints. These steps use the stored semantics even if the cognitive Prompt or normalization code changes. Post-freeze market, time, funding, order and fill checks remain at their existing boundaries.
- Existing structured verdicts are read through their stored judgment and conditions. Older records with no stored condition proof retain the historical verification path. A new marked record with missing integrity evidence fails closed. No historical records are rewritten.
- Before commit a saved provider reply can be recovered using its original receipt. Once committed the same hand cannot dispatch another initial decision. A provider `finish_reason=length` is eligible for bounded retry when the verdict envelope is incomplete. A complete verdict that contains a conflict still fails admission. Cases where an incomplete envelope cannot be established receive a nonretryable contract error. The existing provider-overload policy still applies. Unknown delivery stays terminal for automated resend, and a complete Reject or Unknown closes the initial decision.

## 4. Linux Multi-UID Permission Boundary (`xx-eu`)

- `astra-exec` (uid 995): Owns `/var/lib/xxproject/execution` (`exec_store.sqlite` `0o600`; projections `0o644`). Mounts `shadow_dossiers` `ReadOnlyPaths`.
- `bitnami` (uid 999, group `research`): Owns `/var/lib/xxproject/workbench/shadow_dossiers` (`2750` dirs, `g+r` files) and writes `outcomes/`, `live_settlement.json`, `admission_reject.json`, and `trajectory_archive.json`.
- `astra-workbench` (uid 994, supplementary groups `bitnami research`): Owns `/var/lib/xxproject/workbench/locked_candidates` (`2750`) and `/var/lib/xxproject/llm` (`2770`). Holds `ReadOnlyPaths=/var/lib/xxproject/execution` and zero execution-control privileges (`60-exec-control.conf`).

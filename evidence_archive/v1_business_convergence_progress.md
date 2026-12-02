# xxproject · Business Convergence Implementation Progress

- **Master Goal**: `XXPROJECT_BUSINESS_CONVERGENCE_GOAL.md` (v1.0 / 2026-12-01)
- **Production Baseline**: `9d634d10e86f0d164d0aceabc5af9680492cf07c` (`xxproject/codex/p5-exec-unified`)
- **Live Host (`xx-eu`) Release**: `xxproject-server-9d634d10e86f-2bf0a4fa12a1` (previous `xxproject-server-338280ac1e36-9f77063fdd8d`)
- **Isolated Worktree**: `<V1_WORKTREE>`
- **Branch**: `codex/business-convergence` (parent `9d634d10e86f0d164d0aceabc5af9680492cf07c`, clean)
- **Original `.worktrees/p5-exec-unified`**: Untouched (`9d634d10e86f0d164d0aceabc5af9680492cf07c`, pre-existing `M docs/live_execution/LIVE_EXECUTION_ACCESS_PLAN.md`)

## Phase Status

| Phase | Scope | Status | Commit SHA |
| :--- | :--- | :--- | :--- |
| **Phase 0** | Baseline confirmation, isolated worktree, counterexample/benchmark baselines, F2 read-only math, scope freeze | **DONE** (2026-12-01) | `9d634d10e86f0d164d0aceabc5af9680492cf07c` (no code edits) |
| **Phase 1** | F1 live scan scope/perf + F2 code-side `last_reject_reason` pollution | **DONE** (2026-12-01) | `f4b0ee8427cd8b101e926302624b625c12574ab4` |
| **Phase 2** | F4 quote/lock race & delayed lock + F5 regex/input alignment + F7 main `p0_strict@1` parity | **DONE** (2026-12-01) | `074d3bae91126454dbc9da4d0b9bb1c717ce7362` |
| **Phase 3** | Official 08:00Z research settle + F3 64-cap LIVE archival cleanup + F6/F7 attribution/audit/recovery | **DONE** (2026-12-01) | `7f10fa342d0dcb21cca1d90c047fb90812a077ba` |
| **Phase 4** | Scoped technical debt Batch A (`155f6d2f`) + Batch B (`9f3ba89e`) | **DONE** (2026-12-01) | `9f3ba89e45d1805549fa920c1982b26538baa6c7` |
| **Phase 5** | Carbon Independent G5 (`BLOCKED_BY_CONFIRMED_DEFECTS`) -> G5 Closure fixes (`BLOCKER-1..4`, Section `6.1..6.4`) + full revalidation | **READY_FOR_REVALIDATION** (2026-12-02) | `7829d93f7ce97c98c6945fd11f1512652893a033` |

## Phase 0 Key Baseline Measurements

- **Live `xx-eu` read-only (`2026-12-01T08:58Z–09:31Z`)**:
  - IDLE tick `16,852–19,442 ms` (RPC RTT `28–40 ms`); `public_status.json` write interval `55,371 ms` (`age_ms` observed `45,434 / 50,435 / 46,269 ms > 45,000 ms` STALE limit); `/health-fresh` `BrokenPipeError` at `2026-12-01T04:14:59+01:00`.
  - Events: `1,726` total, `183/183` `CONDITION_TRIGGERED` lack inline `mechanical_condition`.
  - `locked_candidates`: `20/64` (AI 6, human 14, active 0).
  - LIVE dossiers `20261129`, `20261130`, `20261201`: `outcomes=0`, `terminal=0`.
- **Offline deterministic baselines (`9d634d10`, `2026-12-01`)**:
  - `scan_p5_dossier_root` simplified legacy fixture (5 runs): `N=200` P50 `72.0 ms`/max `74.8 ms` (`check_condition` 200x/scan); `N=400` P50 `143.4 ms`/max `150.7 ms` (400x/scan). Note: Phase 1 must include full-match fixture exercising `mechanical_condition_binding` + `request_proof`.
  - Probe 2 (F3): `max_episodes=2`, 2 LIVE stopped hands (`live_settlement.json`, no `terminal.json`), +90d `compact()` dropped `[]`, 3rd `lock()` raised `LockedCandidateError('episode_budget_exhausted')`.
  - Probe 6 (F4): `decided_at_ms=t0`, `link_recorded_at_ms=t0+300s`, at `t0+305s` `ADMIT` rejected with `DECISION_TIMESTAMP_OUT_OF_WINDOW`.
  - Probe 4 A/B (F5): `3. 口径：...` raised `ContractValidationError: condition_plan.confirmation_excerpt failed due to conflicting_prose_sections`; `3. 说明：...` passed prose/contract validation.
  - Probe 5 (F7): `AI_REVOKE` + `EXPIRY_SETTLED` + `RX=0` returned `AI_REVOKE_EXIT` (vs `M1_MECHANICAL` -> `NATURAL_EXPIRY_SETTLED`).
- **F2 Live Capital Snapshot (`2026-12-01T09:31:04Z`)**:
  - Account: `balance=equity=available_funds=0.00604875 BTC`, `segregated_pm`; `auth_epoch=7`, `entry_armed=true`, `budget_cap=0.004`, `pnl_settled=-0.00050125`, `b_eff=0.00349875`, `max_qty=0.1`.
  - Put `60000-P/58000-P` (`spot=60814.66`, `short_bid=0.005`, `long_ask=0.0012`): `stress=0.00469812`, `unpaid=0.00013500`, `demand=0.00483312 > 0.00349875` (`RISK_DEMAND_EXCEEDS_EFFECTIVE_BUDGET`), `margin_req=0.00604140` (headroom `0.00000735` vs `available_funds`).
  - Call `62000-C/64000-C` (`spot=60817.83`, `short_bid=0.0034`, `long_ask=0.00079`): `stress=0.00312500`, `unpaid=0.00008888`, `demand=0.00321388 <= 0.00349875`, `margin_req=0.00401735` -> `ADMIT_OK=True`.

## Phase 1 Completion & Verification (`f4b0ee8427cd8b101e926302624b625c12574ab4`)

- **Modified / Added Files (worktree only)**:
  - `tools/astra_execution_coordinator_v1.py` (+171/-32)
  - `tests/test_phase1_coordinator_scope_and_perf.py` (new, 6 tests)
- **A/B Benchmark (`scratch/bench_phase1.py`, full `check_condition` + `mechanical_condition_binding` -> `request_proof`)**:
  - `N=1`: IDLE `run_tick` P50 `61.08ms` -> `4.95ms`; `should_poll_now` P50 `58.13ms` -> `0.08ms` (`1->0` auth calls in real-time; unfiltered `61.4ms`, `1/1`).
  - `N=200`: IDLE `run_tick` P50 `11,342.6ms` (max `11,579.75ms`) -> `5.08ms` (max `5.25ms`); `should_poll_now` P50 `11,742.7ms` -> `0.04ms` (max `1.2ms`); `200/200` -> `0/0` real-time auth calls; unfiltered scan `11,847.96ms` (`200/200`) -> `145.41ms` (`200` `check_condition`, `1` `mechanical_condition_binding`); concurrent `/health-fresh` P50 `12,211.19ms` (max `13,520.81ms`) -> `1.45ms` (max `1.63ms`), `/capital-policy` P50 `12,539.72ms` -> `113.38ms`, `loop_errors=[]`.
  - `N=400`: IDLE `run_tick` P50 `22,498.78ms` -> `4.96ms` (max `5.95ms`); `should_poll_now` P50 `21,861.3ms` -> `0.04ms` (max `1.46ms`); unfiltered `22,066.46ms` (`400/400`) -> `238.22ms` (`400/1`).
  - `N=2000`: IDLE `run_tick` `112,641.51ms` -> `4.06ms` (max `4.96ms`); `should_poll_now` `124,935.09ms` -> `0.04ms` (max `1.18ms`); unfiltered AFTER `937.51ms` (`2000/1`).
- **Targeted Pytest Suites (after final edit)**:
  - `tests/test_phase1_coordinator_scope_and_perf.py`: `6 passed in 14.28s`
  - `tests/test_astra_exec_p1_kernel.py`: `12 passed in 2.23s`
  - `tests/test_astra_exec_p2_integration.py`: `37 passed in 31.20s`
  - `tests/test_p5_exec_unified_joint.py`: `9 passed, 5 skipped in 60.26s`
  - `tests/test_p5_live_revoke_gate_v1.py`: `33 passed in 70.61s`
  - `tests/test_xxproject_server_release.py`: `12 passed in 93.37s`

## Phase 2 (G2) Completion & Verification (`074d3bae91126454dbc9da4d0b9bb1c717ce7362`)

- **Modified / Added Files (worktree only)**:
  - `tools/astra_player_dossier_v1.py` (+91/-... via `writer()` NT `PermissionError->BlockingIOError`, `_SECTION_LABELS`/`extract_labeled_section_occurrences()`, `collect()` `p0_strict@1`, `Dossiers._resolve_plan_input_profile()` + CLI `tick`)
  - `tools/astra_player_input_v1.py` (`p0_strict@1`-gated unilateral M1 & UTC 1m/5m wording; `legacy_v1` unchanged)
  - `tools/astra_player_tracking_v13.py` (per-hand `_link_with_fresh_quote` lock, `sync_open` Phase 2 `wait_lock_s=0.0` + `(BlockingIOError, PermissionError)` skip, `_auto_deal` primary `collect(..., input_profile=input_profile)`, `_check_source_bundle_readiness` L3/L4 parity)
  - `tools/astra_research_archive_v1.py` (`backfill_slot_cases` `p0_strict@1` existing-disk qualification)
  - `tools/astra_workbench_v20.py` (`_shadow_slot_lock(key)`, `_slot_ready_and_fresh` guard in `_record_unavailable`, `snapshot_id`-matched pop, `allow_refresh=False` gamma in `_build_shadow_lock_point`/`lock_candidate` `_shadow`, synchronous `refresh_expiry_gamma` removed from `shadow_tracking("refresh_quote")`)
  - `tests/test_phase2_handoff_prose_and_parity.py` (new, 13 tests)
- **A/B Benchmark (`scratch/bench_phase2.py`, BEFORE `f4b0ee84` vs AFTER `074d3bae`)**:
  - `f4_concurrency`: `refresh_quote` `2 -> 1`, `lock` `2 -> 1`, `quote_capture` `2 -> 1`, `sync_phase2_entries` `1 -> 0`, `IMMEDIATE_LOCK`, `locked_episodes=1`, `elapsed_ms` `894.87 -> 773.94`.
  - `f4_ready_slot_clobber`: failed `refresh_quote` (429) `lock_state` `LINK_UNVERIFIED -> SHADOW_LOCK_CREATED` (`lock_reason` `DERIBIT_HTTP_429 -> null`).
  - `f4_sync_gamma_stall`: `gamma_calls_during_refresh_quote` `4 -> 0`, simulated stall `12000ms -> 0ms`, `refresh_quote_state` `QUOTE_UNAVAILABLE (tracking_quote_stale_or_unsynced) -> QUOTE_REFRESHED`.
  - `f5_prose`: `subitem_koujing` / `subitem_biaozhun` `conflicting_prose_sections -> PASS(put_occ=1)`; `subitem_put` `put_occ 2 -> 1`.
  - `f7_parity_and_input_wording`: `mature_prepare_deal_calls=0`, `bad_l4_prepare_deal_calls` `0 -> 1`, `p0_collect_blocked_bad_l4` `false -> true`, `rv_degraded_in_input_md` `true -> false`, `input_has_unilateral_note` `false -> true`, `input_has_ambiguous_utc_anchor_prompt` `true -> false`.
- **Targeted Pytest Suites (14/14 passed, 321 passed, 5 baseline skips, 0 failed)**:
  - `tests/test_phase2_handoff_prose_and_parity.py`: `13 passed in 15.30s`
  - `tests/test_phase1_coordinator_scope_and_perf.py`: `6 passed in 14.08s` (G1 preservation)
  - `tests/test_astra_player_tracking_v13.py`: `57 passed in 88.56s`
  - `tests/test_astra_player_dossier_v1.py`: `19 passed in 1.64s`
  - `tests/test_astra_player_input_v1.py` (`Python312 + jsonschema 4.26.0`): `49 passed in 1.41s`
  - `tests/test_astra_player_review_v1.py`: `27 passed in 4.92s`
  - `tests/test_astra_p5_candidate.py`: `65 passed in 14.83s`
  - `tests/test_player_deal_simplification_matrix.py`: `10 passed in 105.86s`
  - `tests/test_player_e2e_robustness_matrix.py`: `6 passed in 25.58s`
  - `tests/test_deribit_discovery_reliability.py`: `19 passed in 29.31s`
  - `tests/test_p5_pin_rv_chain.py`: `7 passed in 0.61s`
  - `tests/test_p5_exec_unified_joint.py`: `9 passed, 5 skipped in 60.04s`
  - `tests/test_astra_research_archive_v1.py`: `24 passed in 1.78s`
  - `tests/test_astra_audit_minimal_fixes.py`: `11 passed in 0.42s`

## Accepted / Pending Rulings for Coordinator / Capital Owner
- **R1 (F2 Capital — Accepted)**: Keep `budget_cap_btc=0.004`.
- **R2 (180s TTL — Accepted)**: Keep 180s TTL and existing authorization semantics untouched.
- **R3 (Phase 1 Early Deploy — Accepted)**: Hold G1 (`f4b0ee84`), unify after Phase 3 / Phase 5 verification (noting final Phase 5 matrix will add multi-dossier/multi-hand growth stress test).
- **R4 (Phase 2 Ruling — Closed in Phase 3)**: Keep 180s decision TTL and out-of-window `DELAYED_LOCK` rejection untouched; NO auto-`revalidate_entry`, NO new flags/auth/LLM calls.

## Phase 3 (G3) Completion & Verification (`7f10fa342d0dcb21cca1d90c047fb90812a077ba`)

- **Modified / Added Files (worktree only, 9 files, +1017/-116)**:
  - `deploy/xxproject_server/deploy_release.py`, `tools/xxproject_server_health_v1.py`, `tests/test_xxproject_server_release.py` (restore `astra-player-settle.timer` in LIVE mode while keeping `ASTRA_SHADOW_SETTLEMENT_ENABLED=0`)
  - `tools/astra_player_tracking_v13.py` (`publish_non_shadow_trajectory_archive`, `terminal_trajectory` & `ensure_terminal_archive` supporting shadow settled / LIVE settled / unentered expired with official outcome without forging `terminal.json`; per-artifact idempotent `archive_settled_live_executions` guarded by `need_traj`; `audit_record` separation of `live_execution_archive` vs `outcome`)
  - `tools/astra_locked_candidate_store_v1.py` (`cold_archived_at_ms` stamped in `compact()` when series + verified archive complete; `lock()` enforces `max_episodes=64` on hot episodes only while preserving 60d `drop_after_ms` & active caps)
  - `tools/astra_workbench_v20.py` (`compact_locked` archives eligible LIVE-settled & unentered-expired hands while protecting unsettled active LIVE hands; `shadow_tracking("readiness")` adds `hot_episodes` / `cold_archived_episodes`; `_locked_unfilled_hands` reads per-hand `hand_admission_rejects` without global `last_reject_reason` smear)
  - `tools/astra_exec_store_v1.py` & `tools/astra_execution_coordinator_v1.py` (persisted `hand_admission_rejects` in SQLite `meta` bounded 128, `TRANSIENT -> TERMINAL` preservation of `last_transient_reason`, `_clear_hand_reject` on admission, `derive_actual_exit_reason` `LONG_ONLY_ABORT` priority + `rx_qty > 0` checks for `AI_REVOKE` / `M1_MECHANICAL` / `NAKED_SHORT_BREACH` / `OPERATOR_EXIT_ALL`)
  - `tests/test_phase3_lifecycle_capacity_and_audit.py` (new, 4 comprehensive Phase 3 suites)
- **Isolated Production Dossier Recovery (`11/29`, `11/30`, `12/01` read-only copies)**:
  - `Dossiers(tmp).settle_due()` settled all 3 (`errs=[]`) to `OFFICIAL` (`2026-11-29`: `59434.78`, `2026-11-30`: `59602.66`, `2026-12-01` `PARSE_FAILED`: `60567.95` with `None` counterfactuals); 2nd `settle_due()` returned `[]`; `tracking/live_settlement.json` SHA-256 identical before/after.
- **A/B Benchmark (`scratch/bench_phase3.py`, BEFORE vs AFTER `7f10fa34`)**:
  - `f3_probe2`: `dropped_count` `0 -> 2`, `third_lock_ok` `false -> true` (`episode_budget_exhausted -> null`), `first_hand_tracking_state_post_compact` `TRACKER_UNAVAILABLE -> ARCHIVED`, `first_hand_has_live_archive_field` `false -> true`.
  - `f3_64cap_90d` (180 locks / 90d, `max_episodes=64`, `drop_after_ms=60d`): `locked_ok` `64 -> 180`, `budget_exhausted_errors` `116 -> 0`, `first_fail_day` `32 -> null`, `peak_hot` `64 -> 0`, `peak_total` `64 -> 121`.
  - `f6_partial_and_exit`: `partial_recovered_rows` `0 -> 1`, `partial_event_recovered` `false -> true`, `ai_revoke_zero_rx_actual_exit_reason` `AI_REVOKE_EXIT -> NATURAL_EXPIRY_SETTLED`.
- **Post-Final-Edit Pytest Regression Matrix (14/14 suites, 270 passed, 5 baseline skips, 0 failed)**:
  - `tests/test_p5_exec_unified_joint.py` + `tests/test_phase3_lifecycle_capacity_and_audit.py`: `13 passed, 5 skipped in 101.17s`
  - `tests/test_astra_player_tracking_v13.py` + `tests/test_astra_workbench_v20.py` + `tests/test_p5_live_revoke_gate_v1.py`: `116 passed in 172.25s`
  - `tests/test_astra_exec_p2_integration.py` + `tests/test_astra_workbench_v3_locks.py` + `tests/test_astra_locked_retention.py` + `tests/test_astra_locked_followup.py` + `tests/test_astra_player_dossier_v1.py` + `tests/test_phase1_coordinator_scope_and_perf.py` + `tests/test_phase2_handoff_prose_and_parity.py` + `tests/test_xxproject_server_release.py` + `tests/test_astra_schedule_r16_archive.py`: `141 passed in 192.51s`
- **Opus Frontend Handoff Note (out of Phase 3 scope)**:
  - `deploy/astra_workbench_v3/locks.js:129-143` (`liveSettledLabel`): checks `latch === "AI_REVOKE"` / `OPERATOR_EXIT_ALL` / `NAKED_SHORT_BREACH` ahead of `NATURAL_EXPIRY_SETTLED` (`exit === "NATURAL_EXPIRY_SETTLED"` should take precedence over latched flags when settled).
  - `deploy/astra_workbench_v3/player-audit.js:1039-1091`: renders counterfactual `d.outcome`; add a separate card/section for `d.live_execution_archive` without conflating live P&L with research counterfactual grading.

## Phase 4 (G4) Completion & Verification (Batch A `155f6d2f` + Batch B `9f3ba89e`)

- **Commit 1 — Batch A (`155f6d2f1929486207e2263023f82de2f6ca298c`)**:
  - Diff split: prod (`tools/`, `deploy/`) `8 files, +444/-198`; tests (`tests/`) `2 files, +644`.
  - **A1** (`astra_exec_contracts_v1.py`, `astra_exec_store_v1.py`, `astra_execution_coordinator_v1.py`): Settled ledger memo in `ExecStore` keyed by `(settled_episodes, episode_txs, last_store_write_seq, sqlite PRAGMA data_version)` with invalidation before writes & across external DB commits; `settled_ledger.json` persisted unbounded (`public_status` still capped at 200); late TX delta preserved.
  - **A2** (`astra_execution_coordinator_v1.py`): `_need_tx_logs()` scopes private TX log queries strictly to non-settled episodes (`WAIT_TP_FILL`, `TP_EXITING`, residual holds without verified open/settlement, or missing settled fee/entry fills).
  - **A3** (`astra_exec_policy_v1.py`, `astra_exec_contracts_v1.py`, `astra_execution_coordinator_v1.py`): `TP` `10009` same-tick RX-only scoping (`rx_only`) + `min_retry_interval` backoff without dropping RX reconciliation or emergency exits.
  - **A4** (`astra_player_tracking_v13.py`, `astra_workbench_v20.py`, `xxproject_server_health_v1.py`, `deploy/xxproject_server/deploy_release.py`, `tests/test_xxproject_server_release.py`): LIVE mode & status freshness convergence + `deploy_release.py` fail-closed `else: pub_stale = True`.
  - **G3-Preservation** (`astra_exec_store_v1.py`): Lossless SQLite `hand_admission_rejects` retention (`public_status` summary view remains bounded at 128).
  - **A/B (`scratch/bench_phase4_batch_a.py`, BEFORE `7f10fa34` vs AFTER)**: `idle_10ticks_rebuild_calls` `6200 (1478.14ms) -> 0 (94.72ms)`, `should_poll_20calls_rebuild_calls` `4410 (864.17ms) -> 0 (1.28ms)`, `settled_ledger_json_count` `200 (ep0=false) -> 210 (ep0=true)`, `late_tx_pnl_delta_btc` `-0.00001000 -> -0.00001000`, `tp_managed_20ticks_tx_calls` `20 -> 0`, `tp_fill_tx_calls` `2 -> 1`, `residual_hold_20ticks_tx_calls` `20 -> 0`, `tp_10009_single_tick_submits` `2 -> 1`, `tp_10009_total_after_12ticks_60s` `50 -> 3`, `sqlite_reject_count` `128 -> 135` (`public_status` `128`).
  - **Post-Batch-A Regressions (11 suites)**: `223 passed, 5 skipped (baseline test_p5_exec_unified_joint.py), 0 failed`.
- **Commit 2 — Batch B (`9f3ba89e`)**:
  - Diff split: prod (`tools/`, `deploy/`) `8 files, +62/-997` (net `-935` prod lines); tests (`tests/`) `4 files, +437/-26`.
  - **REMOVED / CONSOLIDATED**:
    - **B1a/b/c/d** (`build_release.py`, `deploy_release.py`, `astra-research-archive.service`): Excluded 19 legacy `.service`/`.timer`/`.conf` units outside `systemd_units_{unified,execution}`, `production_manifest.json`, `gexmonitorapi.service`, standalone `astra_map_data`/`kpf_light` installers, and `astra_exec_testnet_verify_v1` from release tarball + added `LEGACY_UNIT_PACKAGED` & `LEGACY_SERVICE_PATH_OR_ENV` build guards; removed `ASTRA_PLAYER_ENABLED=1` & `ASTRA_AI_SHADOW_DOSSIER_ROOT` from `astra-research-archive.service` (kept `ASTRA_AI_SHADOW_EXPERIMENT=1`); preserved `astra-player-check.service.d/90-live-production.conf` on upgrade.
    - **B2c** (`astra_exec_contracts_v1.py`, `astra_exec_policy_v1.py`): Removed dead `ActionType.NONE`, `ActionType.RECONCILE_ORDER`, and `reconcile_actions`; `_reconcile_commands()` returns `(resolved, resolutions)`.
    - **B3** (`astra_player_tracking_v13.py`, `astra_player_dossier_v1.py`): Call-scoped `_proof_cache` / `_proof` / `_verified_request_proof` deduplicates in-process `dossier.parse()` across `_link_with_fresh_quote -> link -> save_link -> d.episode` (`4 -> 1` first attempt, `5 -> 1` retry; HTTP boundaries unchanged).
    - **B4** (`tools/astra_exec_testnet_verify_v1.py` removed via `git rm`; `tests/test_astra_exec_p2_integration.py` migrated cleanly to `_run_sim_exec_scenario` & `_T5PostSubmitUnknownAdapter`).
    - Option A fixture fix (`tests/test_astra_player_e2e_v13.py` `_seed_r16_archive`): Recomputed `content_sha256` + seeded aligned `L4.expiry_vol.realized_vol` so `test_scenario6` satisfies G2 `p0_strict@1` archival checks cleanly.
  - **RETAINED / DEFERRED**:
    - **B2a RETAINED**: `prewarm_window_ms`, `debounce_ms`, `cooldown_ms` in `plan.daily_r16.*.json` (enforced by `Dossiers.expect()` byte-equality).
    - **B2b RETAINED**: `execution_allowed=False` / `exit_intent_only` fail-closed boundaries in `astra_player_tracking_v13.py`.
    - **B1b RETAINED in git**: `deploy/player_dossier/production_manifest.json` (excluded from release tarball; still asserted by `test_astra_audit_minimal_fixes.py` / `test_astra_p5_candidate.py`).
    - **B4 auxiliary FMZ scripts DEFERRED**: `tools/server_self_check_signal_stack.sh`, `tools/signal_llm_review_canary_release.sh`.
    - **Optional dossier `admission_reject.json` mirror DEFERRED**: Crosses `astra-exec` `ReadOnlyPaths` & dossier schema; lossless `exec_store.sqlite` retention covers coordinator recovery.
  - **A/B (`scratch/bench_phase4_batch_b.py`, BEFORE `155f6d2f` vs AFTER)**: `legacy_units_outside_unified_count` `19 -> 0`, `services_with_opt_signal_audit_tools_count` `7 -> 0`, `production_manifest_in_tarball` `true -> false`, `testnet_verify_in_tarball` `true -> false`, `research_archive_has_player_enabled` `true -> false`, `player_check_dropin_preserved_on_upgrade` `false -> true`, `first_attempt_in_process_parses` `4 -> 1`, `retry_in_process_parses` `5 -> 1`.
  - **Post-Final-Edit Verifications (after last edit)**:
    - `test_phase4_batch_a_runtime_debt.py` + `test_phase4_batch_b_engineering_debt.py`: `10 passed`
    - `test_astra_p5_shadow_exit.py` + `test_astra_player_e2e_v13.py`: `11 passed`
    - `test_astra_player_dossier_v1.py` + `test_astra_player_review_v1.py` + `test_xxproject_server_release.py` + `test_p5_exec_unified_joint.py` + `test_p5_live_revoke_gate_v1.py`: `100 passed, 5 skipped (baseline)`
    - `test_astra_player_tracking_v13.py`: `57 passed`
    - `test_astra_player_input_v1.py` (Python 3.12): `49 passed`
    - Plus post-production-edit Batch 1/4 & Batch 2/4 (`test_astra_exec_p1_kernel`, `test_astra_exec_p2_integration`, `test_phase1..3`, `test_astra_schedule/audit/p5_cand`, `test_astra_locked_followup/retention/workbench`): `214 passed, 0 failed` (not affected by test-only `test_astra_player_e2e_v13.py` edit).
- **Phase 5 / G5 Closure Completion (`7829d93f7ce97c98c6945fd11f1512652893a033`, parent `9f3ba89e45d1805549fa920c1982b26538baa6c7`, linear on `9d634d10`)**:
  - **Closure Diff Split (`9f3ba89e..7829d93f`, 20 files, `+1929/-139`)**: Prod (`tools/`, `deploy/`) `15 files, +1102/-126`; Tests (`tests/`) `5 files, +827/-13` (`deploy/astra_workbench_v3/` untouched). Cumulative (`9d634d10..7829d93f`): Prod `21 files, +2657/-1613`; Tests `10 files, +3470/-50`.
  - **BLOCKER-1 (Plan Identity & Contract Convergence)**: Restored `plan.daily_r16.v3_p5.json` byte-identical (LF SHA-256 `7aebdfe5de1c169c2821bf02ebedbd038dbce1c47b9788b9998e1a98a64b6dca`) to `338280ac~1`; added forward `plan.daily_r16.v5_p5_native_types.json` (`daily_r16@5`, `effective_at_ms=1796227200000` / `2026-12-02T16:00:00Z`, Prompt `1.3-p5-native-types`, `SHADOW_ONLY`, `execution_allowed=false`); kept `v2`/`v4` untouched; converged `production_manifest.json`, `systemd_units_unified/astra-player-{prewarm,deal}.service` (`prewarm` + `--root`), `astra_player_manual_trial_v1.py`, `build_release.py`, `deploy_release.py`, `xxproject_server_health_v1.py`, and `astra_player_tracking_v13.prewarm()` on `resolve_active_player_plan_name()` + `check_plan_compatibility()` (allowing omitted `execution_allowed` default `False` while blocking explicit non-`False`).
  - **BLOCKER-2 (90d Resource & Export Closure)**: `LockedCandidateStore._point_count(state, *, include_cold=False)` exempts `cold_archived_at_ms`-sealed episodes from `max_samples` while keeping hot `max_samples`, `256 MB` `max_bytes`, `64`-episode cap, and `3d/30d/60d` retention intact; `shadow_tracking("export")` passes `max_points >= point_count + 10` (`thinned=False`).
  - **BLOCKER-3 + 6.2 (Terminal Attribution, Revisions & Late TX)**: `compact_locked()` fails closed (`live_index_ok=False`) on `exec_status_path=None`, corrupt/unreadable `settled_ledger.json`, or error/stale status, and protects all non-`ABORTED_ZERO_FILL` fills (including protection-only `ep_filled > 0`) via `_has_real_live_fill()` + `all_live_by_hand`; `publish_non_shadow_trajectory_archive()` upgrades misclassified `UNENTERED_EXPIRED_OFFICIAL` non-destructively (`supersedes_export_id`); `archive_settled_live_executions()` preserves `live_settlement.json` SHA-256 and appends `live_settlement_revisions/rev_*.json` + `LIVE_EXECUTION_REVISED`; IDLE coordinator polls bounded account-only late `TX_LOG` (`2h` window / `15m` cadence, 0 book polls).
  - **BLOCKER-4 (Lossless Per-Hand Rejects)**: Unbounded `0o644` `hand_admission_rejects.json` (version-gated, 0 idle rewrites) backed by `exec_store.sqlite` (`0o600` raw authority); `sync_open` Phase 0 archives `TERMINAL` + TTL-expired `TRANSIENT` (never in-window `TRANSIENT`, never overriding `live_settlement.json`) to `hand/tracking/admission_reject.json`; `audit_record()`, `audit_index()`, `current_scheduled()`, and Workbench `_locked_unfilled_hands()` read consistently.
  - **Section 6 (`6.1..6.4`)**: `6.1` (`NB-3`) col-0 continuation labels (`说明：`/`备注：`/etc.) & top-level `1. Put：` / `2. Call：` while preserving conflict guards; `6.3` (`NB-6`) `SHADOW_ONLY` `startup_init` immediate `public_status.json` + `deploy_release._restart_managed_daemons` 5s settle retry; `6.4` `Dossiers.summary()` archive/revision links (`NB-2`) + `policy._reconcile_commands` 2-tuple annotation (`NB-4`).
  - **Post-Final-Edit Pytest Verification (`433 passed, 0 failed, 0 skipped` across 26 files)**: `test_p5_exec_unified_joint.py` (`14 passed, 0 skipped` with real 12/01 fixture `scratch/dec01_incident_fixture`), `test_player_e2e_robustness_matrix.py + test_player_deal_simplification_matrix.py + test_astra_exec_p2_integration.py + test_g5_closure_robustness.py` (`57 passed, 0 skipped`), 17 remaining G1-G4/locked/release suites (`319 passed, 0 skipped`), 4 caller/recovery suites (`43 passed, 0 skipped`).
  - **Carbon 4 Closure Repro Runs (`bc4b7c3e-.../scratch/g5_closure_*.json`, frozen `g5_*.json` untouched)**: `g5_closure_natural_upgrade_results.json` (`all_passed: true`), `g5_closure_matrix_results.json` (`S1..S12` `all_passed: true`, `nb5_col0_continuation_status: "PASSED"`), `g5_closure_release_results.json` (`passed: true`, `release_id: xxproject-server-7829d93f7ce9-8e5cb2e69e84`, `worktree_state: "clean"`, `manifest_player_plan: "daily_r16@5"`), `g5_closure_scale_results.json` (`probe_2`: `220` settled / `150/150` rejects lossless; all four 90d/180-ep runs `run_a`, `run_b0` 16h/1440, `run_b1` 24h/1440, `run_b2` 36h/3000 achieved `180/180` locks, `0` budget exhaustion, final disk `3.45 MB – 24.84 MB < 256 MB`).
  - **Independent Read-Only Diff Review (`44494208-...`, `research`)**: `PASS` (`0` defects, `0` weakened invariants/tests, `deploy/astra_workbench_v3/` untouched).
  - **Opus Frontend Handoff Deltas**: Prior 5 items + new `audit_record().admission_reject`, `live_execution_archive.{revision_count,revision_id,revision_seq,revised_at_ms,original_live_settlement_sha256,latest_revision_path}`, `hand_admission_rejects.json`, `trajectory_archive.supersedes_*`, `LIVE_EXECUTION_REVISED`.
  - **Final Verdict**: `READY_FOR_INDEPENDENT_REVALIDATION` (`UV-1` Linux/systemd/UID, `UV-2` live Deribit/LLM remain post-deploy server checks).

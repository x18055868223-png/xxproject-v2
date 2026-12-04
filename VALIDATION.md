# VALIDATION — Acceptance Criteria, Incident Regressions & Stress Suite

## V2.1.0 feasibility decision, 2026-12-04

Release qualification stopped at the provider capability gate. Production uses V2.0.5 commit `8afb0986aa383d8ed41aabb27f87848cdce64d7b`. Ten isolated HTTPS requests exercised the actual high-reasoning `deepseek-v4-pro` and streamed raw responses. The full-schema Responses request on the December 1 board delivered a valid Accept/Call in 180.37 s. An invalid schema received HTTP 400. A 32-token bound ended with `response.incomplete` and `max_output_tokens`. These observations establish support for schema submission and for explicit transport finality.

The following controls falsified the stronger generation guarantees required by V2.1. These are transport probes on an archived board. No probe authorized execution.

| Request | Observed final output |
| --- | --- |
| Responses object schema requiring `{"witness":"V21_SCHEMA_91d021"}`, with conflicting plain-text instructions | Completed message contained the unquoted scalar `V21_SCHEMA_91d021`. Adding `strict: true` to the format yielded plain text `ALPHA`. Both violate the object schema. |
| Beta Chat, one strict named function, named tool choice, parallel calls disabled | A financial control delivered one valid call. A cardinality control ended with `stop`, plain text `ALPHA` and zero tool calls. |
| Responses, a single named function, named tool choice, `max_tool_calls=1` and `parallel_tool_calls=false` | Response `a4abf01d-2cda-4873-8c21-b9da88344845` completed two distinct `function_call` items. Both had valid arguments. |

The [four archived protocol counterexamples](evidence_archive/baselines/v21-provider-capability-20261204.json) include request controls, original event identifiers, final public output, and hashes of the exact request and raw stream. The Responses cases match completed items against the terminal event. The Beta case reconstructs the public content and counts tool deltas over the entire stream through `[DONE]`. The compact record omits the frozen market packet and private reasoning. These are historical observations of the tested endpoints. For a future provider revision, compare new outputs against the requested schema and single-item requirement.

The next prospective acceptance requires one high-reasoning generation whose decoding or serving protocol enforces both the typed object and its cardinality. Re-run the adversarial probes before implementing admission. The G1–G8 qualification, prospective cognitive comparison, held-out end-to-end calls, migration and rollback remain open. The route evidence archive SHA-256 is `522a1450c94e4483b716556d8c25789d932e3435bddb4c7b438412accafa6b03`.

## 1. Release Verification Philosophy

- **Causal End-to-End Closure Over Proxy Metrics**: Passing unit checks or idle `/health` probes is insufficient if real historical records, cross-UID Linux permissions, projection caps, or crash recovery break the live chain.
- **No Regressive Relaxation**: Every defect discovered during V1 convergence (`BLOCKER-1..4`, `Final Closure Areas 1–5`, `D-1`, `D-2`, `12/01` parser bug, frontend compat) leaves a permanent regression test inside `tests/` with sanitized fixtures and zero silent skips.

## 2. Permanent Regression Suites (`tests/`)

| Suite | Scope Verified |
| :--- | :--- |
| `tests/test_v2_portable_acceptance.py` | Self-contained 17-test contract covering Areas 1–5 (48h late TX catchup, overlapping ACTIVE episodes, 4-way overlap capacity & unpatched `append()` latency, revision crash-recovery, `.tar.gz` isolated preflight, RO Workbench -> `bitnami` `sync_open` handoff) + **D-1 (`C3a`)** `SHADOW_ONLY` guard & **D-2 (`C3b`)** fail-closed status guard |
| `tests/test_g5_closure_robustness.py` | Real `daily_r16@3` -> `daily_r16@5` forward flow, hot/cold 64-cap exemption & unthinned export, real-fill cold-archive protection (all permutations + `ep_filled > 0` protection), unbounded `hand_admission_rejects.json` -> `60d` recovery |
| `tests/test_p5_exec_unified_joint.py` | End-to-end P5 deal -> execution coordinator -> settle joint harness + **real 2026-12-01 parser incident fixture** (`tests/fixtures/dec01_incident_fixture/`, SHA-256 `39b26db4...`) |
| `tests/test_xxproject_server_release.py` | Reproducible tarball determinism, secret/fixture exclusion, `daily_r16@7` unit pinning, install/upgrade/rollback across pre-exec & post-exec releases, permission preservation, `xxproject_server_health_v1.py` |
| `tests/test_phase1..4b_*.py` | Coordinator scan throttling & wakeup (`Phase 1`), quote-lock & prose parsing parity (`Phase 2`), lifecycle & 90d capacity (`Phase 3`), Batch A/B runtime & engineering debt closure (`Phase 4A/4B`) |
| `tests/test_astra_workbench_v3_*.py` (10 suites) | Read-only UI security checks, session cookie/CORS isolation, decision/map/locks/audit rendering, plus full V1–V2 contract compat + historical `11/29–12/01` dossier fixture regression (`tests/fixtures/historical_dossiers_20261129_1201/`) |
| `tests/test_v201_runtime_and_ux.py` | V2.0.1–V2.0.2 runtime, Dec 3 incident replay & UX regressions: two-lane foreground/background Deribit `reserve_slot` pacing + 429 cooldown closures + `*:03/10` timer offset, stat-cached `latest_from_jsonl` & `ChainAuditLog.index()`, slim `UnderwritingLedger.review_index()`, live `active_ids` on `current_scheduled`, `#current-hand` primary `last_transient_reason` display, V2.0.2 budget-gate retirement & PM margin alignment (Dec 3 Put `0.00604875 BTC` admission replay + underfunded/liquidation/disarmed/TTL rejections + cleaned `execution.js` header), expired `current_scheduled` exclusion + V1/V2 era classification, and true `runtime_release_info()` deploy timestamp resolution |
| `tests/test_v203_exit_and_defects.py` | V2.0.3 exit-regime convergence & defect closure regressions: all-phase `0..59` M1 scheduling latency (`*:*:05` + `AccuracySec=1s` + local due-tick gating with 0 non-due Deribit calls + foreground index fetch + fast coordinator consumption separating engineering/quote-guard/cancel/exchange delays), non-blocking critical-event evidence retention (`exec_evidence-YYYY-MM.jsonl` covering entry/M1/P5/TP/RX/LX/`10009`/restart & IO-failure isolation), write-once immutable `TERMINAL` admission rejects & post-TTL M1 attribution preservation (zero re-activation), fresh-DB/zero-cap authorization (`cannot_arm_with_zero_budget_cap` removed), and `week`/`month` next-08:00-UTC contract underwriting/fee/review/close/shadow/TX_LOG closure |
| `tests/test_astra_{exec_p1_kernel,exec_p2_integration,player_tracking_v13,p5_candidate,player_dossier_v1,workbench_v20,locked_*,player_*}.py` | Core kernel/integration math, dossier/tracking invariants, locked candidate retention, and deal simplification |

## 3. Long-Running Stress & Upgrade Tools (`tests/stress/`)

Executable standalone checks with zero personal paths or scratch dependencies:
- `python tests/stress/overlap_capacity_sim.py`: 4-way overlapping hot-episode peaks (`1440` & `3000` sample budgets), unpatched `append()` latency above 1,500 hot points, consumer outage preservation, and post-recovery cold archival.
- `python tests/stress/scale_90d_sim.py`: Full 90-day / 180-episode simulations (`1pt`, `1440/16h`, `1440/24h`, `3000/36h`), 2,000-event scaling + 60 dossiers, 220 settled ledger episodes + memo invalidation, and 150 lossless admission rejects.
- `python tests/stress/release_upgrade_rollback_check.py [--baseline-dir <path>]`: Clean tarball build, isolated install/upgrade/rollback, conflicting `daily_r16@5` pre-switch block, capital auth + `90-live-production.conf` + `daily_r16@3` SHA-256 preservation.

The V2.0.5 joint suite replays the two original and two later DeepSeek receipts under `tests/fixtures/financial_verdict_incidents/`. The four original request/reply pairs are byte-checked. Tests vary representation, scope, explicit ARD, and optional audit content, and reject missing C or selected-side counterevidence and mismatched side, request, candidate, or M1.

At admission the joint test counts normalizer calls. It changes the cognitive Prompt and replaces the parser with a failing substitute after the attempt is sealed, rebuilds the consumer, and exercises real Workbench HTTP quote-lock and Tracking into simulated Coordinator two-leg fills at 0.1 BTC and `TP_MANAGED`. It also corrupts the saved reply, request, verdict projection and conditions, checks restart before and after atomic commit, and repeats consumption to exercise idempotency. Separate loopback SSE cases cover provider-confirmed truncation, complete invalid replies, Reject/Unknown, overload and uncertain delivery. In the delivery regression, all four archived replies preserved their side, ARD dependence, M1, and underwriting evidence through simulated fills. In a post-lock test the altered conditions were rejected at Coordinator admission. The additional V2.0.5 DeepSeek call returned Accept/Call with explicit ARD dependence. Its original reply declares `new_entry` in `condition_plan.M1_invalidation.mode`. The preserved `v205_` receipt replays from admission through the ARD condition freeze and simulated `TP_MANAGED`. This replay used the same original reply, and the provider call placed no orders.

The legacy scheduler matrix case 5b in `test_cli_scheduler_fault_injection_spine_and_same_hand_contrasts` returns exit code 2 on both the published V2.0.4 baseline and V2.0.5. The V2.0.5 structured recovery path and the earlier persisted truncation case 3b were exercised separately.

## 4. Natural-Cycle Post-Deploy Production Verification (`xx-eu`)

After `deploy_release.py install` and root `xxproject_server_health_v1.py` pass:
1. **Daemon & Projection Health**: `current` symlink points to new V2 release ID; `astra-execution-coordinator`, `astra-workbench-v20`, and `astra-player-settle.timer` are `active`; `hand_admission_rejects.json` (`0o644`) exists; Workbench v3 loads cleanly over HTTPS with zero console errors.
2. **Prewarm (`15:50Z–15:58Z`)**: `astra-player-prewarm.service` (`--root`, `plan.daily_r16.v7_financial_interface.json`) exits `0` (`READY_FOR_DEAL`).
3. **Deal & Admission (`16:02Z+`)**: `astra-player-deal.service` freezes next dossier (`Deribit_BTC_<YYYYMMDD>T080000Z`) with zero `daily_r16@3` conflict; historical `plans/daily_r16@3.json` SHA-256 remains unchanged; coordinator either admits cleanly or persists explicit per-hand rejects (`hand_admission_rejects.json`).
4. **Execution & Settlement (`08:00Z+`)**: Filled trades manage TP/M1/P5 normally; `astra-player-settle.service` publishes `OFFICIAL outcome.json` (backfilling any unsettled historical `11/29–12/01` dossiers); `bitnami` `sync_open` archives `LIVE_EXECUTION_SETTLED` or `UNENTERED_EXPIRED_OFFICIAL`; RO Workbench `compact_locked` stamps `cold_archived_at_ms` and frees hot capacity for the next cycle.

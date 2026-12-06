# VALIDATION — Acceptance Criteria, Incident Regressions & Stress Suite

## V2.2.3 Release Closure & Architecture Verification

V2.2.3 closes the final freeze-immutability and P5 evidence-qualification gates on top of V2.2.2 across 17 active local simulated/loopback suites (`204 passed, 1 skipped, 0 failed in 321.43s`; only the Windows POSIX ACL skip), isolated Linux `systemd-analyze verify` (`systemd 252`), and strictly read-only `xx-eu` baseline inspection (zero live `xx-eu` writes or orders; live Linux `systemctl` host deploy/upgrade/rollback drill remains pending a clean disposable Debian 12 staging VM):

| Suite | Scope Verified |
| :--- | :--- |
| `tests/test_architecture_invariants.py` | Six structural checks: (1) Exec/Deal/Hold closures (including `astra_evidence_qual_v1` in `astra_hold_reviewer_v1`) free of Workbench/`LockedCandidateStore`/`astra_player_dossier_v1`/`astra_player_input_v1` and form DAGs; (2) M1 poller contains zero main-loop `.join()` / `.wait()` calls; (3) Typed `deliver_verdict` / `deliver_hold_verdict` protocols (`financial-instruction@2`, `hold-instruction@1`); (4) Cooldown `lane="foreground"` isolated from background 429s; (5) Zero `input_profile` branching across formal V2.2 exec/deal/hold/seal/transport modules; (6) Retired V2.1 units stripped from active topology, legacy deal/M1/P5 paths hard-blocked (`_LEGACY_V21_EXECUTION_ALLOWED=False`), shared `seal.hand_exclusive_lock` (`.writer.lock`) verified across subprocesses. |
| `tests/test_v222_migration_integrity.py` | Formal Deal Runner CLI (`--plan plan.daily_r16.v8_financial_instruction.json`) enforcing `p0_strict@1` L4 RV24 alignment (parity with V2.1 `qualify_deal_case_pair`), proven `MARKET_SINGLE_SIDE_ONLY` via read-only `/api/workbench?view=full` (archive absent) vs unexplained/errored/stale/wrong-expiry blocking; 3-state crash-consistent freeze (`UNCOMMITTED` / `COMMITTED_VALID` / `COMMITTED_CORRUPT` fail-closed preserving exact committed bytes with 0 POSTs) + in-window recovery + expired non-recreation + real 2-subprocess OS race (`1 POST`, `1 decision`); P5 pre-POST freshness/episode-switch/exit-latch recheck (`0 LLM calls`), `evidence_qual@1` post-ES qualification of Workbench `volume_price`/`expiry_gamma`/`realized_vol`, raw unverified text rejection, frozen C-clause ID + `c_basis` ref-ID binding, plus full single-chain CLI Official Plan -> `deal_runner.main()` -> Coordinator -> EP/ES -> `hold_reviewer.main()` CLI -> RX/LX -> Settlement. |
| `tests/test_v22_direct_admission.py` | Direct `decision.json` crypto/digest sealing & verification, strict outside-short (`SPOT_NOT_STRICTLY_OUTSIDE_SHORT`) rejection at ADMIT/EP, original `decided_at_ms` 180s TTL preservation across restarts, tamper fail-closed, Coordinator simulation reaching `TP_MANAGED`. |
| `tests/test_v22_inprocess_m1.py` | Exact 1m UTC phase alignment & `5s` publish buffer, exact-touch non-trigger, `new_entry` vs `entry_not_returned`, production `3.0s` timeout + zero main-loop wait, max 1 in-flight fetch thread per episode under sustained slow requests, late-arrival recovery across pending checkpoints without false exits or stalling TP/`NAKED_SHORT_BREACH`. |
| `tests/test_v22_e2e_pipeline.py` | Scheduled `deal_runner.main()` archive -> freeze -> decision, single-POST concurrency across `deal_runner` vs retired legacy path and slot-claim `.writer.lock`, legacy unfinished `dispatch.json` fencing & reply recovery, P5 `AI_HOLD` vs unverified `REVOKE` vs dual-proof `CONFIRMED_TOUCHED` `AI_REVOKE`, `public_status.json` `45s` boundary freshness & empty-data `HOLD_REVIEW_FAILED` isolation (0 LLM calls). |
| `tests/test_v22_cognitive_freedom.py` | Custom `BayesianFhsEvPlugin` (`FHS` prior + Bayesian touch posterior + EV notes) swapped via `CognitivePlugin` executes end-to-end into `TP_MANAGED` with zero changes to sealing, transport, or Coordinator code. |
| `tests/test_v22_upgrade_migration.py` | Clean tarball build + `deploy_release` install -> V2.2 upgrade -> SQLite `m1_*` migration -> cross-gen rollback guard blocking active `ARMED`/`IN_POSITION`/`TP_MANAGED` episodes & corrupt/unreadable SQLite (unless `--force-active-rollback`) -> clean V2.1 unit restoration & `V22_ONLY_UNITS` removal against BOTH `v2.1.0-e708d98` and `v2.1.1-ec70314`. |
| `tests/test_xxproject_server_release.py` | Deterministic tarball packaging, retired V2.1 unit exclusion guard, mocked `systemctl` unit/timer switch lifecycle, generation-aware `xxproject_server_health_v1.py`, and `test_cross_platform_posix_permission_bit_matrix` (`0o600`/`0o644`/`0o755`/`UMask=0077`; note Linux ACL integration test skips on Windows and requires a Linux host). |

**Independent Read-Only Falsification Review & Pre-Cutover Closure**: Closed 6 findings from the V2.2.0 falsification review plus P0/P1/P2 pre-cutover hardening: retired V2.1 timer stripping & single deal authority (`astra_deal_runner_v1`), unified `seal.hand_exclusive_lock` (`.writer.lock`), zero-wait M1 polling with max-1 thread cap, Coordinator `TP_MANAGED`/`M1` synchronous `public_status.json` flush + 45s P5 freshness & incomplete-evidence gating, fail-closed cross-gen rollback guard, LF-fallback SHA verification on CRLF historical checkouts, and generation-aware health checks. Live Linux `systemctl` / `systemd-analyze` / `xx-eu` operations remain unexecuted until authorized cutover on a Linux host.

## V2.1.1 business continuation

The December 5 audit reproductions start at the V2.1.0 release commit. The isolation checks exercise the formal deal, receipt recovery and sync entrypoints, the Workbench HTTP handoff, and the simulated Coordinator.

- A qualified current case pair reaches the frozen hand even when the old archive has two valid case files for the same side. The quote lock preserves the verified native books and collection clocks without consulting review display or rebuilding a research cache. A bounded store reserve covers a scheduled financial handoff and its observations when regular observation capacity is full.
- A fresh quote can resume the same sealed Accept through deal and sync within the original admission clock, including the 100-second outage and timer phase from the audit. A late shadow lock produces no venue orders.
- An archived typed reply uses its bound local arrival timestamp. Recovery can proceed after the reply cutoff when the original admission time remains valid. Unfinished model delivery can be retried with the frozen request only when local evidence shows no finalized instruction. Conflicting delivery or missing terminal confirmation after a finalized instruction leaves the original evidence intact.
- P5 reduces explicit management instructions independently of discussion and block order. Equivalent duplicate authorizations produce a single simulated RX/LX. Conflicts and insufficient evidence cannot cancel TP or authorize an exit.

These checks use recorded fixtures and local model/venue simulations. They report no new production deployment or real order activity.

## V2.1.0 feasibility decision, 2026-12-04

On December 4 the original route was withheld pending an evaluation of provider-side guarantees. Production uses V2.0.5 commit `8afb0986aa383d8ed41aabb27f87848cdce64d7b`. Ten isolated HTTPS requests exercised the actual high-reasoning `deepseek-v4-pro` and streamed raw responses. The full-schema Responses request on the December 1 board delivered a valid Accept/Call in 180.37 s. An invalid schema received HTTP 400. A 32-token bound ended with `response.incomplete` and `max_output_tokens`. These observations establish support for schema submission and for explicit transport finality.

The following controls falsified the stronger provider-side generation guarantee originally proposed. These are transport probes on an archived board. No probe authorized execution.

| Request | Observed final output |
| --- | --- |
| Responses object schema requiring `{"witness":"V21_SCHEMA_91d021"}`, with conflicting plain-text instructions | Completed message contained the unquoted scalar `V21_SCHEMA_91d021`. Adding `strict: true` to the format yielded plain text `ALPHA`. Both violate the object schema. |
| Beta Chat, one strict named function, named tool choice, parallel calls disabled | A financial control delivered one valid call. A cardinality control ended with `stop`, plain text `ALPHA` and zero tool calls. |
| Responses, a single named function, named tool choice, `max_tool_calls=1` and `parallel_tool_calls=false` | Response `a4abf01d-2cda-4873-8c21-b9da88344845` completed two distinct `function_call` items. Both had valid arguments. |

The [four archived protocol counterexamples](evidence_archive/baselines/v21-provider-capability-20261204.json) include request controls, original event identifiers, final public output, and hashes of the exact request and raw stream. The Responses cases match completed items against the terminal event. The Beta case reconstructs the public content and counts tool deltas over the entire stream through `[DONE]`. The compact record omits the frozen market packet and private reasoning. These are historical observations of the tested endpoints. For a future provider revision, compare new outputs against the requested schema and single-item requirement.

On December 5 the acceptance criterion was revised to local financial uniqueness. Multiple completed instructions can authorize one decision only when all are individually valid and agree on all financial responsibilities. The experiment archive SHA-256 is `522a1450c94e4483b716556d8c25789d932e3435bddb4c7b438412accafa6b03`.

## V2.1 candidate qualification

The independent loopback suite exercises the formal request builder, actual HTTP streaming client, Dossier, Workbench HTTP and simulated Coordinator. Both candidate sides reached TP_MANAGED with two 0.1 BTC simulated fills. The suite covers equivalent duplicates, conflicting terms, missing or mismatched stream items, malformed input, provider-confirmed truncation, HTTP 429/503 cooldown, ambiguous EOF and local timeout. Injected crashes before bundle publication and before decision projection recovered from the archived reply without a second POST. Disabling the parser after the freeze preserved execution. These tests cover transport and execution behavior under controlled faults. They do not measure model cognition.

The qualifying evidence below distinguishes controlled fault injection, real model responses, simulated fills, Linux package rehearsal and read-only production observations.

### Real DeepSeek comparison on two archived boards

The December 3 and 4 boards used identical frozen evidence across arms, one official `deepseek-v4-pro` call per arm and board at high effort and a 32768 output-token cap. Both V2.0.5 replies expressed Accept/Put. Admission failed with `missing selected counterevidence` and `missing or invalid M1 selection`, respectively. Both initial V2.1 replies froze and reached `TP_MANAGED` in the simulated venue. The blind review found market evidence and meaningful counterevidence across all four replies and identified inconsistent treatment of temporary boundary crossings in the initial V2.1 terms for `new_entry`.

The follow-up kept the same financial rules and gave the tool schema the full existing semantics of each M1 choice and the relationship between C and M1. Two new V2.1 replies on those same boards chose `entry_not_returned` and reached simulated `TP_MANAGED`. The earlier temporary-crossing conflict did not recur. Independent review still flagged a reversed description of short-leg clearance and an overly narrow description of P5 exit authority on December 3, and an imprecise distance attribution and weak ARD dependence justification on December 4. The execution records retain the actual M1 and P5 rules. These repeated boards provide local comparison evidence and are excluded from prospective acceptance. The comparison archive SHA-256 is `3055bcf6621a4077e7010a553e62247aca3f876e99f4cc4ebd30078f4127f33e`. The follow-up archive SHA-256 is `d8b4eecd9dbd05793ea999292c1187ce17a49d5c139811f691d1ce085274edf8`. A production projection check for the comparison found zero matches across 2,590 dossier and candidate files and four production application views.

The POSIX ownership and ACL test passed on Linux in a separate mount and network namespace. It exercises the production unit-file installer with the `systemctl` call stubbed.

### Prospective verification of the frozen candidate

Commit `0a395cd8c012eadc3f0d3de7198dd3e4c9024e15` was frozen before opening the three boards. The package SHA-256 was `90f9b4bdb720591b9761471daf6382d392af4181f0c268219ecbaf83250f225b`. The packaged request builder emitted the exact two request bodies used in the real-model follow-up. The December 5 incident board was excluded from prospective selection.

| Board expiry UTC | Provider elapsed | Decision | Mechanical rule | Simulated outcome |
| --- | ---: | --- | --- | --- |
| 2026-11-28 08:00 | 147.847 s | Accept Call | `entry_not_returned` | Two 0.1 BTC legs, `TP_MANAGED` |
| 2026-11-25 08:00 | 97.447 s | Accept Put | `new_entry` | Two 0.1 BTC legs, `TP_MANAGED` |
| 2026-11-18 08:00 | 219.028 s | Accept Put | `new_entry` | Two 0.1 BTC legs, `TP_MANAGED` |

The first two inputs are the original frozen P0 packets. The November 18 P0 packet was generated using the formal board builder, original archived market facts with an identical source digest, and the original scheduled hand identity and clock. The three POSTs reached the official DeepSeek endpoint. All three produced one completed function item and one sealed decision. Redispatch with the reducers unavailable reused the freeze. Model Reject and Unknown are covered by independent controlled tests. The natural sample produced no Reject or Unknown. The recorded provider times include reasoning and delivery. At simulated Coordinator admission the decisions were 0.754, 0.852 and 0.763 seconds old, respectively. The arm ran under a 600-second provider timeout and an 810-second application budget, consistent with the packaged deal service's 900-second systemd timeout. The account returned token usage and did not return a billed amount.

The worker ran without trading credentials and with only loopback network interfaces. A separate restricted relay forwarded only the three approved model requests. Zero isolated fingerprints appeared across 2,652 production files and four production application views. The production version pointers, service identities and PIDs, configuration permissions, historical records, execution guard and ledger were preserved. The evidence archive SHA-256 is `34d3209ccbbc01c173576209b0c8a63fbeeff8621e432a8078baa63a2fa3e67d`.

Independent review found no material regression in safety or underwriting cognition within the registered sample. Both `new_entry` decisions confined ordinary tolerance to the strict outside region. The `entry_not_returned` decision preserved the fixed checkpoint and strict return semantics. All three supported their ARD independence with the offered candidate's path. The reviewer recorded residual weaknesses in the chronology of a November 28 market observation and in November 18 wording about unobserved intervals and available exits. The latter omitted an explicit reference to independently authorized P5 REVOKE. Existing P5 authority remains independent of initial C wording. The sample does not estimate future participation, long-run response quality, or live hold-review behavior.

### Frozen-package Linux migration rehearsal

Using the official V2.0.5 package and the frozen V2.1 package, the standard deployer installed Plan 7, upgraded to Plan 8 and restored Plan 7 under a disposable Linux root. Fifteen state files remained byte-identical. A conflicting Plan ID, missing inventory fields and each of four outstanding exposure or responsibility conditions blocked upgrade. A pending command blocked rollback. This rehearsal used a loopback health endpoint and did not activate production systemd.

The frozen Plan 8 compatibility check also passed against the actual production dossier root in read-only mode. On December 5 production `current` still pointed to `xxproject-server-8afb0986aa38-4c1ec33a0b2c` and `previous` to `xxproject-server-2fd7cadedca2-cb8feb14de91`.

### Qualification record

| Gate | Evidence on the frozen runtime |
| --- | --- |
| G1 and G2 | The new deal path accepts the named function only. Independent tests catch duplicate keys, candidate injection, conflicting responsibility, mixed event identities and contradictory terminal arguments. Equivalent instructions yield one stable result. |
| G3 and G4 | Put and Call reach both simulated fills. Reject, Unknown, missing authority and conflicting responsibility yield no entry. A changed frozen T0 condition fails even when its own file digest is recomputed. |
| G5 | Independent comparison and three prospective calls support qualification for the tested scope. A Prompt revision through the normal request builder changes the recorded Prompt without disturbing the financial interface. |
| G6 | Plan 8 has one model delivery protocol and one Dossier admission owner. The former reply normalizer remains available for historical formats. Downstream delivery works with old and new reducers unavailable. |
| G7 | Confirmed 429, 503 and token-limit recovery is bounded. Local timeout and ambiguous delivery do not resend. Interrupted freeze and projection recover idempotently. The three prospective calls completed without observed application timeouts, duplicate HTTP posts or frozen-decision drift. |
| G8 | Isolated Linux upgrade, rollback and ACL tests and read-only production checks passed within their stated scope. No test-origin writes or projections were observed in production. |

### December 5 delayed lock

For `Deribit_BTC_20261205T080000Z`, the production Plan 7 model returned Accept/Put at 00:05:18.283 Beijing time and Dossier recorded `VALID` with contract audit `PASSED`. Two deal invocations recorded four `tracking_quote_stale_or_unsynced` lock failures through 00:07:21.067. The first successful shadow lock at 00:10:09.658 was 291.375 seconds after the decision. The Coordinator's `DECISION_TIMESTAMP_OUT_OF_WINDOW` at 00:10:22.858 correctly enforced the 180-second execution limit. The old receipts do not identify which specific freshness or leg synchrony comparison failed.

The V2.1 scheduled deal path can retry the public quote twice for the same sealed decision after delays of 15 and 30 seconds. It stops these extra attempts when the original execution window or service budget is too short, on success, or when the error changes. The limits and Coordinator eligibility rules remain in force. A controlled stale-quote injection verifies recovery before the original deadline and absence of extra retries when insufficient time remains. It does not establish that a fresh quote was available during the historical interval.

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

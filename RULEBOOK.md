# RULEBOOK — Financial Contract, AI Player & Execution Invariants

## V2.2.0 Verdict & Hold Protocol (`financial-instruction@2`, `hold-instruction@1`)

V2.2.0 standardizes both initial entry verdicts (`deliver_verdict` under `financial-instruction@2`, adding optional non-authoritative `cognitive_notes`) and P5 hold reviews (`deliver_hold_verdict` under `hold-instruction@1`: `HOLD` / `REVOKE` / `UNKNOWN`) over the single `astra_llm_transport_v1` Responses transport while keeping **every financial boundary verbatim unchanged**:

- `180s` decision TTL anchored strictly to original frozen `decided_at_ms` (never reset on recovery or retry);
- `max_qty_btc = 0.1 BTC`, `max_active_episodes = 1`, `tp_profit_capture_ratio = 0.85`, `EP`-before-`ES`, `min_net_credit_per_btc = 0.0008 BTC`, `max_zero_rec_ep_unit_btc = 0.0060 BTC`;
- Strict outside-short entry guard (`SPOT_NOT_STRICTLY_OUTSIDE_SHORT`) enforced at both `ADMIT` and `EP`;
- In-process M1 retains exact `(m1_entry_at_ms // 60_000 + 1) * 60_000` UTC phase, `5m` interval + `5s` publish buffer, exact-touch non-trigger, and non-blocking failure isolation;
- P5 `AI_REVOKE` requires both `POST_ES_POSITION` + `CONFIRMED_TOUCHED` (`touch_witness` at/after ES fill) and valid `C`-clause invalidation (`UNKNOWN` stays conservative, never cancels TP);
- Independent `NAKED_SHORT_BREACH` guard, `SO_PEERCRED` control auth, `DCOD` startup confirmation, 2-stage expiry settlement, and `neutral_regulation_demo_fmz.py` `read_only_demo=True` remain intact.

## Initial financial instruction in candidate Plan 8

Accept identifies one offered frozen candidate, a mechanical M1 choice, continuous underwriting conditions, the strongest adverse evidence, and the reason for participation. ARD dependence requires both its responsibility and the basis for review. Reject records the reason participation is declined. Unknown records the facts preventing judgment. Neither branch authorizes entry. Textual reasoning can take any form within these responsibilities.

The program derives instrument legs, candidate facts, M1 monitoring cadence and mechanical confirmation from the frozen market evidence and selected rule. The sealed responsibility is subject to the existing capital authorization, margin, timing, quote, two-leg protection, TP and M1/P5 checks. Financial validity is distinct from delivery success. A missing or conflicting instruction produces a delivery record and carries no authority.

## 1. Active Schedule & Contract Identity (`daily_r16@7`)

- **Plan File**: `deploy/player_dossier/plan.daily_r16.v7_financial_interface.json` (`plan_id: "daily_r16@7"`, `version: "7.0.0"`, `supersedes: "daily_r16@6"`)
- **Effective Time**: `2026-12-04T16:00:00Z` (`1796400000000`)
- **Interface / Input / Contract**: `financial-verdict@1`, `p0_strict@1`, `p2_strict@1`. The active cognitive prompt is maintained in `deploy/player_dossier/initial_prompt.json`. Exact sent content, version and hashes are preserved with each request.
- **Anchor & Expiry**: Daily scheduled deal anchored around `16:00 UTC` (`prewarm` `15:50Z`, `deal` `16:02Z–16:17Z`, `30m` deal/reply grace), targeting the next `08:00 UTC` expiry (`expiry_offset_ms = 57_600_000`, ~16h DTE).
- **Historical Immutability**: `daily_r16@2` and `daily_r16@3` (locked to `player_initial_system@1.2-p5-candidate`, canonical SHA-256 `bdd2a0eb8a45a754f8f34e11c51f9ee89b703a04b42d6fbcaad0bfb800d3aed9`) are permanently frozen historical contracts and must never be overwritten or reused for new prompt/contract versions.

## 2. Underlying & Inverse Liability Math (`astra_commercial_math_v17.py` / `astra_exec_contracts_v1.py`)

- **Instruments**: Deribit BTC-settled European options expiring at the next `08:00 UTC` (`settlement_period` in `day`, `week`, or `month` — including Friday weekly and month-end expiries that are Deribit's sole next-`08:00 UTC` listings), OTM short leg (`|Δ| ≈ 0.35`, `|Δ| ≤ 0.50`, fresh within 5m) paired with protective long wing `2,000 USD` further OTM (`Put: K_l < K_s < S`, `Call: S < K_s < K_l`). Contracts meeting the next-`08:00 UTC` expiry window are never blocked solely for `week`/`month` tags.
- **Native Inverse Payoff (for executed quantity $q$ BTC and official 30m TWAP delivery $S_T > 0$)**:
  - **Put**: $L_P = q \cdot \min(W, \max(0, K_s - S_T)) / S_T$
  - **Call**: $L_C = q \cdot \min(W, \max(0, S_T - K_s)) / S_T$
- **Entry Fees vs. Conditional Expiry Delivery Fees**:
  - **Entry / Exit Fees (Known at $t_0$)**: Per leg `min(0.0003 BTC, 0.125 × price) × q` (used for `entry_fee_btc` and `net_credit_after_entry_fee_btc` across `day`/`week`/`month`).
  - **Expiry Delivery Fee**: `0` for `day` options (`delivery_fee_status = "exempt_daily_option"`). For `week`/`month` options (`delivery_fee_status = "conditional_itm"`), Deribit charges `min(0.00015 BTC, 0.125 × unit_payoff) × q` **only on legs that expire ITM** (`0` when OTM); because future ITM payoff is unknown at $t_0$, `delivery_fee_btc` and all-in `amount_btc` remain `null` before expiry (never hardcoded as certain delivery fee and never disguised as `0`), computed deterministically only for concrete scenario prices or official post-expiry settlement. Live financial truth always remains actual fills and `TX_LOG`.
- **Two Economics Views Kept Strictly Separate**:
  - **Research Counterfactual (`HOLD_TO_EXPIRY_SHADOW`)**: $t_0$ shadow net credit minus official expiry payout (`1 BTC` reference or hand contract size).
  - **Live Execution Accounting (`LIVE_EXECUTION_SETTLED`)**: Actual Deribit fills, fees, TP/early exits, and settled `TX_LOG` cashflows at live lot size (`max_qty_btc`), including post-expiry `TX_LOG` revisions.

## 3. AI Player Selection & Hold Review Discipline

Grounded in `ASTRA_MODEL_STYLE.md` (v1.4) and `tools/astra_player_input_v1.py`:
- **Symmetry & Non-Predictive Stance**: Compare Put and Call paths using identical criteria (position, required pre-entry structural stations, 24h crossing/recovery, 4h no-lookahead ARD, 4h/12h aligned spot orderflow counter-evidence). Do not forecast BTC direction or re-price implied volatility.
- **Affirmative Participation Rule**: If at least one side has acceptable holding conditions, output `Accept / <Put|Call>`; output `Reject` only when both sides have concrete invalidating evidence, or `Unknown` only when a missing critical fact actually blocks judgment on both sides. Do not default-abstain or cite non-identifiable items (`dealer_gamma` sign, etc.) as independent reject reasons.
- **Initial verdict**. One JSON object supplies the action and, for Accept, an available side, selected counterevidence, ongoing conditions C, explicit ARD dependence and an M1 choice. Comparison and AI historical facts are optional audit context. If absent, the historical record contains the program’s frozen candidate facts. ARD-dependent choices supply the responsibility and review basis. The program binds the frozen candidate and generates the canonical confirmation, five-minute clock and T0 guard. The exact request and original response are retained. Accept, Reject and Unknown remain the outcome vocabulary. An explicit M1 selection may appear at the root or under the selected condition plan. Conflicting entry choices fail admission. Pre-entry analysis can discuss other choices without changing the final decision. Once admitted, the immutable verdict supplies the same judgment, C, ARD and M1 for every downstream consumer.
- **Two-Stage Same-Standard (`M1` Mechanical Check + `P5` AI Hold Review)**: Held positions freeze `accepted_conditions` (`C`) and the mechanical invalidation rule (`M1`: `new_entry` or `entry_not_returned` on strict 1-minute `btc_usd` short-leg boundaries, exact touch excluded). Fixed 5m mechanical checks (`astra-player-check`, `M1`) run independently without LLM replies, while AI Hold Review (`P5`, `player_hold_system@1.1-live-underwriting`) evaluates only post-entry path changes relative to frozen `C` (`HOLD / REVOKE / UNKNOWN`).

## 4. Deterministic Execution Invariants (`ExecConfig` / `exec-config@3.0.0`)

These boundaries execute in deterministic Python (`astra_exec_policy_v1.py`, `astra_execution_coordinator_v1.py`) and never defer to LLM judgment:

1. **Authorization & Exposure (`CapitalAuthorization`)**:
   - Coordinator starts `SHADOW_ONLY` by default; `LIVE` mode requires explicit systemd override (`90-live-mainnet.conf`) and `entry_armed=True`.
   - Exposure is governed by `entry_armed`, fixed lot size `max_qty_btc` (`0.1 BTC`), single active slot (`max_active_episodes = 1`), spread leg width, and real exchange account funds & margin constraints (`AVAILABLE_FUNDS_BELOW_INITIAL_MARGIN_REQ`, `BALANCE_BELOW_CANDIDATE_MIN_CASH`, `MARGIN_BUFFER_BELOW_MINIMUM`, plus live Deribit PM/SM margin enforcement).
   - Independent `budget_cap_btc` / `effective_budget_btc` hard admission caps and cumulative realized-loss throttling were retired in **V2.0.2** (and residual zero-cap arming checks removed in **V2.0.3**, allowing clean fresh-DB authorization without `budget_cap_btc`); historical settled PnL (`pnl_settled_btc`) and nonlinear `-30%` Put/Call `spread_stress_loss_btc` are preserved strictly for ledger accounting, risk observation, and research. Under Portfolio Margin (`PM`), internal initial margin pre-check uses the defined-risk spread `-15%` Put / `long_strike` Call scenario plus protection-leg outlay (decoupled from the retired `-30% × 1.25` budget stress formula).
   - Overlapping or denied admissions are recorded per hand (`hand_admission_rejects.json` / `tracking/admission_reject.json`); `TERMINAL` admission rejects are write-once immutable so subsequent post-TTL shadow events (`CONDITION_TRIGGERED` / `AI_REVOKE`) never overwrite primary entry denial or TTL attribution and never re-activate expired decisions.
2. **Freshness & Entry Admission**:
   - `max_decision_age_ms = 180_000` (with `entry_revalidated_at_ms` + `30s` grace); `min_entry_dte_ms = 1_800_000` (30m); `max_book_fetch_age_ms = 3_000`, `max_leg_fetch_skew_ms = 1_500`.
   - `min_net_credit_per_btc = 0.0008 BTC`; `max_zero_rec_ep_unit_btc = 0.0060 BTC`.
   - Protective wing (`EP`) buys first within `entry_window_ms = 60_000`; short wing (`ES`) only sells against covered `EP` inventory (aborting long-only fills safely as `LONG_ONLY_ABORT_EXIT` if `ES` cannot fill; zero-fill aborts cleanly as `ABORTED_ZERO_FILL`).
3. **Position Management (`TP`, `M1`, `P5`, Naked Short Guard)**:
   - **Take Profit (`TP`)**: Automatically rests a single GTC buy-to-close order on the short leg capturing `tp_profit_capture_ratio = 0.85` of net credit (`min_residual_bid_btc = 0.0002 BTC`); TP order rejections (`10009`) apply exponential backoff (`15s..300s`) without blocking `M1`, authorized `P5`, or emergency exits.
   - **Mechanical Invalidation (`M1` / `M1_MECHANICAL_EXIT`)**: Deterministic 5-minute fixed-grid check (`astra-player-check`, scheduled on every UTC minute `:05` with local due-tick gating so all entry-minute phases `0..59` run within ~5–6s of 1-minute bar maturity with zero extra Deribit calls, independent of LLM replies) verifying the frozen `condition.json` (`new_entry` / `entry_not_returned` on strict 1-minute `btc_usd` short-leg boundaries; `new_entry` is the preferred research protection benchmark while live contract/prompt/plan selection semantics remain unchanged). Coordinator consumes verified native checker receipts directly (`_mechanical_check_receipt` → `mechanical_condition_active`) and latches `M1_MECHANICAL` irreversibly whenever own short liability remains (no LLM or executor exemption, deferral, or re-judgment).
   - **Subjective AI Hold-Review Revoke (`P5` / `AI_REVOKE`)**: Driven by `player_hold_system@1.1-live-underwriting` (`astra-player-sync`) and independently verified by coordinator (`classify_p5_revoke_for_episode`). Post-ES discretionary `REVOKE` (`REVOKE_DISCRETIONARY` / `POST_ES_POSITION`) is authorized to cancel `TP` and trigger real `RX` exit **only** when BOTH (a) qualified post-ES short-leg touch evidence is confirmed (`touch_status == "CONFIRMED_TOUCHED"` with valid `touch_witness` at `timestamp_ms >= first_es_fill_at_ms`), AND (b) frozen underwriting conditions (`c_ids`) are substantively invalidated with manifest-qualified `new_refs` and `counter_refs` bound to the active `exec_episode_id` and `condition_sha256`. Untouched positions (`NOT_OBSERVED_SUFFICIENT_COVERAGE`) or unverified/insufficient evidence (`UNKNOWN` / `REVOKE_UNVERIFIED_ATTRIBUTION`) are denied and must never trigger real exit or cancel resting `TP`. Pre-ES revokes (`REVOKE_PRE_ES_ENTRY`) may only halt new entry (`HALT_ENTRY_ONLY`), never exit an active position. If an authorized `AI_REVOKE` initiates `RX` while spreads fail `rx_stage1` liquidity bounds until expiry (`RX=0`), coordinator reconciles settlement honestly as `NATURAL_EXPIRY_SETTLED` (never mislabeling `RX=0` as `AI_REVOKE_EXIT`).
   - **Naked Short Emergency Guard (`NAKED_SHORT_BREACH`)**: Independent deterministic venue invariant (`prot_pos < short_qty` on complete positions with no API error); immediately latches `NAKED_SHORT_BREACH` (`NAKED_SHORT_BREACH_EXIT`) to clear uncovered short exposure without waiting for `M1` or `P5`.
4. **Signal Core Read-Only Boundary**:
   - `demo/最新交付物/neutral_regulation_demo_fmz.py` (`demo_version = "2.0.7"`) must retain `"read_only_demo": True` in production release builds (`build_release.py` rejects otherwise).

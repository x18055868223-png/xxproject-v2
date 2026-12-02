# RULEBOOK — Financial Contract, AI Player & Execution Invariants

## 1. Active Schedule & Contract Identity (`daily_r16@5`)

- **Plan File**: `deploy/player_dossier/plan.daily_r16.v5_p5_native_types.json` (`plan_id: "daily_r16@5"`, `version: "5.0.0"`, `supersedes: "daily_r16@3"`)
- **Effective Time**: `2026-12-02T16:00:00Z` (`1796227200000`)
- **Prompt / Input / Contract**: `player_initial_system@1.3-p5-native-types`, `p0_strict@1`, `p2_strict@1`
- **Anchor & Expiry**: Daily scheduled deal anchored around `16:00 UTC` (`prewarm` `15:50Z`, `deal` `16:02Z–16:17Z`, `30m` deal/reply grace), targeting the next `08:00 UTC` expiry (`expiry_offset_ms = 57_600_000`, ~16h DTE).
- **Historical Immutability**: `daily_r16@2` and `daily_r16@3` (locked to `player_initial_system@1.2-p5-candidate`, canonical SHA-256 `bdd2a0eb8a45a754f8f34e11c51f9ee89b703a04b42d6fbcaad0bfb800d3aed9`) are permanently frozen historical contracts and must never be overwritten or reused for new prompt/contract versions.

## 2. Underlying & Inverse Liability Math (`astra_commercial_math_v17.py` / `astra_exec_contracts_v1.py`)

- **Instruments**: Deribit BTC-settled daily European options, OTM short leg (`|Δ| ≈ 0.35`, `|Δ| ≤ 0.50`, fresh within 5m) paired with protective long wing `2,000 USD` further OTM (`Put: K_l < K_s < S`, `Call: S < K_s < K_l`). Weekly/monthly non-daily options without zero delivery fee are ineligible.
- **Native Inverse Payoff (for executed quantity $q$ BTC and official 30m TWAP delivery $S_T > 0$)**:
  - **Put**: $L_P = q \cdot \min(W, \max(0, K_s - S_T)) / S_T$
  - **Call**: $L_C = q \cdot \min(W, \max(0, S_T - K_s)) / S_T$
- **Entry / Exit Fees**: Per leg `min(0.0003 BTC, 0.125 × price) × q`; daily expiry delivery fee is `0`.
- **Two Economics Views Kept Strictly Separate**:
  - **Research Counterfactual (`HOLD_TO_EXPIRY_SHADOW`)**: $t_0$ shadow net credit minus official expiry payout (`1 BTC` reference or hand contract size).
  - **Live Execution Accounting (`LIVE_EXECUTION_SETTLED`)**: Actual Deribit fills, fees, TP/early exits, and settled `TX_LOG` cashflows at live lot size (`max_qty_btc`), including post-expiry `TX_LOG` revisions.

## 3. AI Player Selection & Hold Review Discipline

Grounded in `ASTRA_MODEL_STYLE.md` (v1.4) and `tools/astra_player_input_v1.py`:
- **Symmetry & Non-Predictive Stance**: Compare Put and Call paths using identical criteria (position, required pre-entry structural stations, 24h crossing/recovery, 4h no-lookahead ARD, 4h/12h aligned spot orderflow counter-evidence). Do not forecast BTC direction or re-price implied volatility.
- **Affirmative Participation Rule**: If at least one side has acceptable holding conditions, output `Accept / <Put|Call>`; output `Reject` only when both sides have concrete invalidating evidence, or `Unknown` only when a missing critical fact actually blocks judgment on both sides. Do not default-abstain or cite non-identifiable items (`dealer_gamma` sign, etc.) as independent reject reasons.
- **Strict Parser Contract (`parse()` in `astra_player_dossier_v1.py`)**:
  - Requires a unique standalone scalar verdict line (`Accept / Put`, `Accept / Call`, `Reject`, or `Unknown`) and verbatim matches for all 5 `excerpts` (`put`, `put_counter`, `call`, `call_counter`, `comparison`) + 3 `condition` excerpts (`historical_facts`, `accepted_conditions`, `confirmation_excerpt`).
  - Trailing JSON blocks appended after markdown sections, conflicting verdict lines/tags, or malformed/missing condition parameters fail closed (`PARSE_FAILED`), preserving safety without skipping valid prose sections.
- **Hold Review (`M1` / Two-Stage Same-Standard)**: Held positions freeze `accepted_conditions` and invalidation criterion (`new_entry` or `entry_not_returned` on strict 1-minute `btc_usd` boundaries, exact touch excluded). Fixed UTC 5m checks and AI `Hold / Revoke` evaluate only post-entry path changes relative to frozen acceptance conditions.

## 4. Deterministic Execution Invariants (`ExecConfig` / `exec-config@3.0.0`)

These boundaries execute in deterministic Python (`astra_exec_policy_v1.py`, `astra_execution_coordinator_v1.py`) and never defer to LLM judgment:

1. **Authorization & Exposure (`CapitalAuthorization`)**:
   - Coordinator starts `SHADOW_ONLY` by default; `LIVE` mode requires explicit systemd override (`90-live-mainnet.conf`) and `entry_armed=True`.
   - `budget_cap_btc` (production currently `0.004 BTC`) and `max_qty_btc` (`0.1 BTC`) cap risk; `effective_budget_btc = budget_cap_btc + (pnl_settled_btc - grant_baseline_pnl_btc)`.
   - Single active slot (`max_active_episodes = 1`); overlapping admissions are rejected per hand (`hand_admission_rejects.json`).
2. **Freshness & Entry Admission**:
   - `max_decision_age_ms = 180_000` (with `entry_revalidated_at_ms` + `30s` grace); `min_entry_dte_ms = 1_800_000` (30m); `max_book_fetch_age_ms = 3_000`, `max_leg_fetch_skew_ms = 1_500`.
   - `min_net_credit_per_btc = 0.0008 BTC`; `max_zero_rec_ep_unit_btc = 0.0060 BTC`.
   - Protective wing (`EP`) buys first within `entry_window_ms = 60_000`; short wing (`ES`) only sells against covered `EP` inventory (aborting long-only fills safely as `LONG_ONLY_ABORT_EXIT` if `ES` cannot fill; zero-fill aborts cleanly as `ABORTED_ZERO_FILL`).
3. **Position Management (`TP`, `M1`, `P5`)**:
   - **Take Profit (`TP`)**: Automatically quotes cover of short leg capturing `tp_profit_capture_ratio = 0.85` of net credit (`min_residual_bid_btc = 0.0002 BTC`); TP order rejections (`10009`) apply exponential backoff (`15s..300s`) without blocking emergency or AI revokes.
   - **AI Revoke (`M1`)**: Independent of `P5` mechanical breach; latches exit once triggered. If `AI_REVOKE` initiates recovery (`RX`) while spreads fail `rx_stage1` liquidity bounds until expiry (`RX=0`), coordinator reconciles settlement honestly as `NATURAL_EXPIRY_SETTLED` (never mislabeling `RX=0` as `AI_REVOKE_EXIT`).
   - **Protective Breach / Naked Short Guard (`P5`)**: Immediate emergency close (`NAKED_SHORT_BREACH_EXIT`) on uncovered short exposure or breach invariants.
4. **Signal Core Read-Only Boundary**:
   - `demo/最新交付物/neutral_regulation_demo_fmz.py` (`demo_version = "2.0.7"`) must retain `"read_only_demo": True` in production release builds (`build_release.py` rejects otherwise).

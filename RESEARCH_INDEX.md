# RESEARCH_INDEX — Validated Findings, Negative Verdicts & Boundaries

This index separates empirically verified production/research facts from disproven hypotheses and open questions across V1 engineering (Stages I–V) and quantitative research (`A / B / B2-X / B-CLOSE / C / D-GOAL`).

**Current Scientific Status**: Historical Dev research (Series A–D) is formally closed with verdict **`D_RESEARCH_FINAL_CLOSEOUT_READY` / `NO_DEMONSTRATED_INCREMENT`** over the historical V1/V2.0 baseline (`A_BASE` + `S2_BASE` / `daily_r16@5`). The `Stage A → Stage B` firewall remains active for current V2.2 production (`daily_r16@8`): no unverified research hypothesis is promoted to a live trading or prompting rule.

## 1. Established & Verified Assets (Retained)

| Area | Verified Result / Asset | Where Used / Boundary |
| :--- | :--- | :--- |
| **Native Inverse BTC Math** | Exact Deribit coin-margined spread payout $q \cdot \min(W, \max(0, |K_s - S_T|)) / S_T$ and leg fees; Put BTC risk grows unbounded as $S_T \to 0$, Call peaks at $K_l$. | Production (`astra_commercial_math_v17.py`, `astra_exec_contracts_v1.py`). |
| **Non-Lookahead ARD (`t-4h`, `≤40m`)** | Anchor-relative structural dynamics join strictly past-observable Pin snapshots; serves strictly as context / `REVIEW_REQUIRED` hint, not mechanical reject. | Production (`astra_anchor_relative_v1.py`, `astra_player_input_v1.py`). |
| **Structural Crossing & 4h Flow** | 24h boundary crossings/recoveries + aligned 4h/12h spot active flow remain core structural inputs (`16:00Z` schedule). | Production (`astra_level_behaviour_v1.py`, `astra_player_input_v1.py`). |
| **Direct Exact FHS Reference** | Vectorized exact $1/S_T$ inverse payoff over causal 14d-purged FHS residuals (`MCLR-v1`) executes in `103.48 µs/cycle` (`57.95 ms` / 560 cycles) with zero discretization error. | Offline research reference (`dgoal_minimal_risk_core@1.1`); **not** injected into live player prompts. |
| **Full Eligible Observability (`eligible_shadow_record@1.1`)** | Lossless archival of accepted, AI-rejected (`decision.json`), admission-rejected (`hand_admission_rejects.json` / per-hand `tracking/admission_reject.json`), and unentered expired hands (`UNENTERED_EXPIRED_OFFICIAL`). | Live dossier & Workbench v3; closes survivorship bias for future prospective OOS evaluation. |

## 2. Disproven Approaches (Do Not Re-Introduce)

| Disproven Concept | Evidence | Ruling |
| :--- | :--- | :--- |
| **Unconditional / Legacy Indicator Filtering (`R14–R17`, `SpaceGate` hard gate)** | Put prediction edge (`0.0643`) swallowed 81.36% by payout underestimation (`0.0524`); hard flip-radius / gamma / inversion filters blocked winning trades (`83%` win vs `67%` unfiltered). | Retired (`SpaceGate` downgraded to position description only). |
| **Rulebook Fixed Scoring (`-2..+2`, `v1.0`/`v1.1` presets)** | Models collapsed to 100% Reject (`v1.0`: 11/11) or 100% Accept (`v1.1`: 11/11, DeepSeek 16/16, Opus 8/8) and ignored active hold risk. | Permanently forbidden (`A_BASE` / `v1.3` zero-score structural choice). |
| **Risk-Neutral Implied Probability / $\mu_{\text{ref}}$ Acceptance** | Risk-neutral implied touch probabilities or negative $\mu_{\text{ref}}$ drift cannot justify accepting spread risk on their own. | Forbidden as `Accept` rationale. |
| **Stress-Level Ratios (`min_side_stress15_el`, `ΔR`, minimax)** | `B1_NormalRisk` explains `min_s15` with $R^2 = 0.9422$; stratification vanishes within normal $R(1.0)$ terciles (`0.000147` vs `0.000147`); **0/13** nested OOF improvements; `1.5x` stress side-flips increased realized loss (`0.000240` vs `0.000135`). | `NO_DEMONSTRATED_INCREMENT`; do not add to production prompts. |
| **VolSpike Recalibration (`MCLR-v2-RMS` & variants)** | Hansen SPA on 560 Dev cycles yields `p=0.1898` (Put) / `0.3457` (Call) vs purged `MCLR-v1`; worsens VolSpike Put Brier (`0.1430 → 0.1474`) and ECE5 (`0.0203 → 0.0404`). | `SYNTHETIC_MECHANISM_SUPPORTED` only; disqualified from production. |
| **Epistemic Uncertainty → Auto-Reject Gating** | Improves **0/5** tail-miss/error-ranking tasks controlling for normal risk (`p_ewc = 0.069..0.844`); calm `rv_mismatch` produces `14.8%` silent misses (`SYN_4`). | Prohibited; uncertainty alone does not authorize `Reject`. |
| **LLM Prompt Enrichment / Shallow Side Gating (`C1–C4`)** | Side-gate trees/logreg passed **0/15** Holm tests; C4 enriched prompt (`C3_NO_CRED_FULL`) underperformed preserved `A_BASE` (`+1433 µBTC` excess liability over 30 cycles, driven by tail case `B2_VAL_10`). | Failed C4 enhancements permanently excluded from production. |
| **Unbounded Student-t Log-Return EL / Component-Avg Mixture CVaR** | Unbounded t-log leads to infinite inverse Put expectation (`1/S_T`); averaging component CVaRs does not score mixture ES accurately. | Corrected in D-GOAL scientific ledger; prohibited in math utilities. |

## 3. Unverified Hypotheses & Prospective Confirmation Gate

- **D4 Cognitive Failure-Mechanism Hypothesis (`EMPIRICAL_HYPOTHESIS`, not causal proof)**: Paired forensics on C4 `HARMFUL_FLIP` hands (`B2_VAL_10`, `D1_VAL_03`, `D1_VAL_09`) suggest adding static collinear risk numbers caused the enriched prompt to anchor on numbers and override `A_BASE`'s 4h orderflow counter-evidence.
- **Outcome-Oriented Baseline Questions (Open for Prospective Data Only)**: Real `xx-eu` live participation vs. abstention quality (`E[Π_net | Accept]` vs `E[Π_net | Eligible]`), `M1`/`P5` early-exit vs. expiry counterfactuals, and cold-start TP behavior remain **`CONFIRMATION_ELIGIBLE = false` / `REAL_ECONOMIC_VALUE = UNIDENTIFIED`** until frozen prospective out-of-sample live + eligible shadow dossiers accumulate cleanly under V2.
- **Historical Data Boundaries**: `P3 (2020-11..2022-10)` sealed; `Stage A Confirm/Holdout` & `560 Dev + 30 C4 VAL` are consumed in-sample archives and must never be re-labeled as blind out-of-sample tests. Future validation requires strictly post-freeze `xx-eu` natural cycles.

## 4. CCE-R1 / CCE-R2 Cognitive Conversion Series (Preserved Assets & Consumption)

- **Long-Term Experience Archive (`10` Cards `EXP-A01..E01`)**: [CCE_LLM_BUSINESS_EXPERIENCE_ARCHIVE.md](docs/research/cce/CCE_LLM_BUSINESS_EXPERIENCE_ARCHIVE.md) records the verified `12`-call CCE experiment ledger (`R1` 6 + `R2` 6, `¥3.8824`, combined with historical V2/V3 into `49` DeepSeek calls / `45` valid `100% Accept`), Steelman competing hypotheses (`S1–S3`), methodology maxims, immutable upstream SHA-256 pointers (`257/257` files), and the 5-bucket consumption checklist (`已实现` / `本轮实现` / `待验证候选` / `不予消费` / `保留为后续科研资产`). `REAL_20261121` post-hoc settlement remains strictly sealed.
- **Deterministic Production Conversions (`V2.2.8` Round 4)**:
  - **A-Category (Contractual Identity)**: Single-source `seal.parse_frozen_c_clauses()` / `extract_frozen_c_ids()` fixes `P5` `C`-clause index collapse (`46/46` real calls recovered without loosening JSON strictness or altering frozen history), paired with `astra_hold_reviewer_v1` numeric/mapping presentation and `astra_player_review_v1.build_entry_decision_basis()` delegation.
  - **B-Category (Evidence Expression `player_input_p0_strict@1.2`)**: `astra_player_input_v1` precomputes strict non-lookahead endpoint relative durations (`EXP-B02`), **unsigned** cross-source `|OB - chart|` spreads (`EXP-B03`), and split two-channel `M1` vs `P5` `exit_review_note` wording (`EXP-A04`) while preserving `legacy_v1` byte parity.
- **Isolated `A0+` Research Candidate (Not Activated)**: [candidate_a0_plus_prompt.json](docs/research/cce/candidate_a0_plus_prompt.json) and [A0_PLUS_CANDIDATE_AND_BUDGET.md](docs/research/cce/A0_PLUS_CANDIDATE_AND_BUDGET.md) keep active `A0` (`player_initial_system@1.6-underwriting`) unchanged and define the prospective `6–10` unconsumed-hand verification budget; `P1 r2` (`player_initial_system@2.0-cce-r2-consolidated`), rule-dedup deletion (`EXP-D01`), and `EXP-B01` unaligned hiding remain excluded from production.

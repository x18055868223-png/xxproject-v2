# PROJECT_BASELINE — First-Principles Mission & Cognitive Baseline

## Historical Milestone: V2.1.0 Qualification Status

*(Historical note — superseded as active architecture by V2.3 `daily_r16@8` / `financial-instruction@2` direct sealed admission with mechanical `M1` + `TP85` hold management; `hold-instruction@1` active AI hold review retired in V2.3.1. See [ARCHITECTURE.md](ARCHITECTURE.md), [RULEBOOK.md](RULEBOOK.md), and [PRODUCTION_BASELINE.md](PRODUCTION_BASELINE.md).)*

At the V2.1.0 qualification boundary, prior production V2.0.5 used `daily_r16@7`, while V2.1 introduced `daily_r16@8`, `financial-instruction@2`, and `player_initial_system@1.6-underwriting`, moving initial financial selection out of free-text JSON extraction into one request-bound typed tool and deterministic local admission. [VALIDATION.md](VALIDATION.md) retains the independently reviewed comparison, prospective real calls, and isolated migration record. Host pointers and deployment receipts always establish actual cutover.

> **The market sets the price, the workbench observes local state, the AI player makes conditional underwriting choices under explicit rules and quantitative guards, the execution coordinator enforces mechanical boundaries, the capital owner bounds exposure, and the venue settles final cashflows.**

## 1. System Identity

`xxproject` is NOT a general BTC price forecaster and NOT an actuarial pricer attempting to out-compute Deribit option implied volatility. It is the integration of:

1. **Local Market Dynamics Observatory**: Synchronously captures structural levels, intraday price paths, spot orderflow, and executable two-leg option books at frozen timestamps without look-ahead.
2. **Conditional Underwriting Selection System**: Evaluates finite-horizon vertical credit spreads (short ~16-hour next-08:00-UTC BTC options—covering Deribit `day`, Friday `week`, and month-end `month` listings—hedged by a fixed USD-width protective wing) and participates selectively only when structural conditions support holding short-strike risk.

*(Historical V2.0.4–V2.0.5 note: V2.0.4 established `daily_r16@7` and `financial-verdict@1`, and V2.0.5 added atomic verdict admission before V2.1/V2.2 moved to `daily_r16@8` and typed tool-call instructions `financial-instruction@2` / `hold-instruction@1`.)* See [ARCHITECTURE.md](ARCHITECTURE.md) and [PRODUCTION_BASELINE.md](PRODUCTION_BASELINE.md) for active V2.2 paths and host verification.

## 2. Paradigm: State-Conditioned Decision Factors (`State → Decision → Path → Outcome`)

- **Rejection of Standalone Alpha Worship**: We do not rank standalone price indicators by IC, Sharpe, or unconditional payout MSE. Features exist only to characterize coupled local boundary risk $P(\text{Path / Breach / Payout} \mid X_t)$ around concrete short and long strikes.
- **Structural Facts Over Composite Black-Box Scores**: Space, realized 24h boundary crossings/recoveries, active spot flow, and relative anchor dynamics remain explicit first-order facts for contextual synthesis rather than collapsed into `-2..+2` synthetic scores.
- **Two-Stage Cognitive Distillation (`Stage A → Stage B`)**:
  - **Stage A (Market Science)**: Research workspaces evaluate full-coverage distributions, counterfactuals, and error decomposition offline.
  - **Stage B (Decision Science)**: Only hypotheses validated under out-of-sample decision-utility criteria are distilled into minimal, deterministic facts or explicit rules for production. Unvalidated research signals never inject directly into production prompts or modify live capital exposure.

Future FHS and Bayesian updates belong in the research-to-cognition path. Evaluate each proposal offline under Stage A and qualify it prospectively under Stage B before admitting it as a timestamped market input or as Prompt/plugin reasoning. In active V2.2, cognitive plugins and prompts live strictly under `tools/cognitive/` and `deploy/cognitive/active.json` (`deploy/player_dossier/initial_prompt.json`), preserving exact request receipts and `financial-instruction@2` / `hold-instruction@1` semantics. Changes confined to cognition require no changes to sealing, transport, or Coordinator execution modules. A proposal that changes trading authority or mechanical obligations requires a separate approved financial contract change in [RULEBOOK.md](RULEBOOK.md).

## 3. Three Structural Asymmetries & Objective Criteria

1. **Objective Function Asymmetry**: Market makers supply two-sided liquidity under inventory constraints; underwriters crossing executable spreads pay explicit entry friction (`spread + fees`) up front.
2. **Participation Optionality (`Reject` as First-Class Action)**: Unlike market makers bound by continuous quoting obligations, the system resets daily, chooses Put vs. Call symmetrically, can abstain (`Reject`), or exit early mechanically (`M1` stop-loss / `TP85` take-profit / `NAKED_SHORT_BREACH`). Abstaining (`Reject`) is an active economic choice, not missing data. *(Historical `AI_REVOKE` early exits prior to V2.3.1 remain auditable read-only.)*
3. **Capacity & Inverse Geometry Asymmetry**: Small-lot vertical spreads avoid market impact, while protective wings cap **USD** loss. Because Deribit settles in **BTC** ($q \times W / S_T$), Put liability grows nonlinearly as $S_T \to 0$ whereas Call BTC liability peaks at the long strike $K_l$.

Empirical evaluation of any decision-layer intervention must satisfy asymmetric economic utility under real friction and capital constraints:
$$\Delta V_f = E[U(\pi_f)] - E[U(\pi_0)] > 0, \qquad E_P[\Pi_{\text{net}} \mid \text{Accept}] > E_P[\Pi_{\text{net}} \mid \text{Eligible}] > 0$$

## 4. Three Roles & Behavioral Bias Isolation

| Role | Subject | Core Responsibility | Hard Prohibition |
| :--- | :--- | :--- | :--- |
| **Game Designer / Capital Owner** | Human Operator | Defines game rules, lot size (`max_qty_btc`), account funding, and live authorization (`entry_armed`) | Must not override individual trades via ad-hoc PnL reactions |
| **Game Environment** | Workbench, Dossier Store & Execution Coordinator | Captures frozen observations, computes exact inverse BTC economics, enforces `180s` decision TTL, `85%` TP, independent `M1` mechanical invalidation (`120s` finalization), and naked-short emergency exits, archives objective grid/evidence records, and settles ledgers | Must not fabricate missing data, inject conclusions into phenomena, or bypass capital/safety gates |
| **AI Player** | Frozen Production LLM (`A_BASE` / active `daily_r16@8`; historical `daily_r16@7`) | Synthesizes heterogeneous structural evidence on Put vs. Call symmetrically for **initial underwriting only**, outputs `Accept / Reject / Unknown`, and freezes underwriting conditions `C` for objective comparison & attribution (zero intraday LLM hold reviews in V2.3.1) | Must not predict direction, invent pricing models, emit numeric scores, abstain defensively, or assert active exit authority |

Deterministic code—never LLM text—owns lot sizing, real funds/margin enforcement, TTL expiry, TP calculation, independent `M1` mechanical invalidation, and naked-short emergency protection (`NAKED_SHORT_BREACH`).

## 5. Three-Layer Experience Base

To eliminate survivorship bias:
1. **Real Market History**: Cross-regime price paths and official Deribit deliveries (`ARCHIVE_ROOT`).
2. **Controlled Synthetic Stress**: Used strictly for concurrency, recovery, and capacity boundary testing—never claimed as live edge.
3. **Full Eligible Dossier Record**: Persists frozen inputs, AI responses, execution trades, settled cashflows/revisions, **AI `Reject` hands**, **execution-admission rejects** (`hand_admission_rejects.json` / `tracking/admission_reject.json`), and **unentered official outcomes** (`UNENTERED_EXPIRED_OFFICIAL`).

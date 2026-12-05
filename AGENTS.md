# AGENTS.md — xxproject V2 Agent Operating Doctrine

## V2.2.0 Architectural Governance Invariants (Mandatory Harness)

Future changes must preserve these five V2.2.0 structural invariants enforced by `pytest -q tests/test_architecture_invariants.py`:
1. **No Workbench / LockedCandidateStore / Legacy Dossier Coupling in Execution**: Execution Coordinator (`astra_execution_coordinator_v1.py`), policy, store, and contracts consume sealed `decision.json` via `astra_decision_seal_v1.py` only; never reintroduce `astra_player_dossier_v1`, `astra_player_input_v1`, `astra_workbench_v20`, or `astra_locked_candidate_store_v1` into execution closure.
2. **M1 Remains In-Process & Non-Blocking**: Mechanical checks execute inside Coordinator on bounded-timeout non-blocking index fetches; never depend on slow HTTP/LLM or P5 timers inside M1 exit logic.
3. **Typed Tool-Call Instructions Only**: Initial deal (`financial-instruction@2` `deliver_verdict`) and P5 hold review (`hold-instruction@1` `deliver_hold_verdict`) share `astra_llm_transport_v1.py` (300s idle timeout, keepalive, SNTP `<=5s`); never add free-text prose parsers or new runtime contracts/arbiters.
4. **Foreground / Background Cooldown Isolation**: All Deribit background callers (`signal_producer`, `research_archive`, `expiry_gamma`, `gex`) must use `lane="background"`; formal deal/hold/quote callers use `lane="foreground"`.
5. **Cognitive Freedom & Market Qualification Boundary**: FHS priors, Bayesian updates, EV models, and prompt changes live exclusively under `tools/cognitive/` and `deploy/cognitive/` implementing `CognitivePlugin` without editing transport, sealing, or execution modules; authoritative Plan `p0_strict@1` (L4 RV24) and verified `MARKET_SINGLE_SIDE_ONLY` proofs stay encapsulated in `tools/astra_market_snapshot_v1.py`.

## Financial authority for the V2.1 candidate

Keep cognitive expression free, financial meaning definite, freezing single and execution strict. Treat the original response as evidence. Give financial authority only to the request-bound instruction admitted by Dossier. Preserve all conflicting instructions as evidence without granting entry. Downstream code consumes the sealed choice and condition bytes.

FHS, Bayesian updates, new historical observations and revised underwriting guidance enter through the cognitive Prompt or the frozen evidence producer. As long as the same financial choices and responsibilities are offered, those changes require no modification to instruction reduction, Tracking, Workbench locking or Coordinator. A new execution power or mechanical rule requires an explicit change to the financial interface and institutional rules.

## 1. Mandatory Entry Style & Pre-Delivery Self-Check

Before starting any task in `xxproject-v2`, read and follow [ASTRA_MODEL_STYLE.md](ASTRA_MODEL_STYLE.md) (v1.4) and global `Ponytail 5` (`full`). Workspace rules and explicit user constraints override defaults.

**Engineering Four Principles ([ASTRA_MODEL_STYLE.md](ASTRA_MODEL_STYLE.md))**:
1. **End-to-End Flow First**: Work backward from the usable user workflow; every hard gate must name the exact failure it prevents, while display/formatting issues log diagnostics without halting valid steps.
2. **Single Source of Truth, Single Entrypoint**: Merge duplicate validators and recovery paths so all layers consume the authoritative state.
3. **Localized Fault Handling**: Preserve already-valid results on partial failure and resume from existing state without re-running succeeded steps.
4. **Verify via Real Entrypoints and Boundaries**: Exercise actual CLI/HTTP/process boundaries with isolated test outputs, stating honestly how far execution reached and what still requires live production confirmation.

**Mandatory 3-Sentence Pre-Delivery Check**:
1. What specific failure occurs if this restriction is deleted?
2. Does a failure here erase previously valid results?
3. How far can the user/downstream system proceed right now?

## 2. Core V2 Engineering Doctrine

**全局理解，因果定界，最小充分实施，业务闭环验收。**

**表达自由，语义确定，一次冻结，执行严格。** Keep cognitive Prompt content and version independent of the execution protocol. Admit only the minimum unambiguous financial semantics at the verdict boundary and preserve the exact request and original reply. No format gate without a concrete financial or integrity purpose. After an immutable verdict is committed, downstream consumers verify identity, integrity and execution eligibility using the stored semantics. They must never run the current semantic parser over an accepted reply. See [ARCHITECTURE.md](ARCHITECTURE.md) for the authoritative path.
*(Global Understanding · Causal Bounding · Minimal Sufficient Implementation · End-to-End Business Closure)*

- **Independent Multi-Model Falsification**: Complex changes require independent diff/runtime review constructed from counterexamples rather than trusting implementer self-checks.
- **Same-Root-Cause Closure**: When fixing a defect (e.g., `D-1/D-2`, plan identity, real-fill protection), trace and close every caller and consumer sharing the same assumption—not just the single failing test case.
- **Preserve Working Flows**: Never break historical immutable objects (`daily_r16@2`, `daily_r16@3`), active financial boundaries (`entry_armed`, `max_qty_btc`, real funds & margin checks, `180s` TTL, `85%` TP, M1/P5 independence), or read-only Workbench invariants when fixing adjacent bugs.
- **Permanent Regression Assets**: Real production incidents and counterexamples are distilled into sanitized fixtures (`tests/fixtures/`) and non-relaxed automated tests (`tests/`), never left solely in ephemeral scratch logs.

## 3. Research vs. Production Boundary

- Maintain the `Stage A (Market Science) → Stage B (Decision Science)` firewall recorded in [PROJECT_BASELINE.md](PROJECT_BASELINE.md) and [RESEARCH_INDEX.md](RESEARCH_INDEX.md).
- Series A–D historical Dev research closed as `NO_DEMONSTRATED_INCREMENT`; **never** promote unverified statistical hypotheses, risk-pressure ratios, or prompt patches into live execution or AI player rules without explicit authorization and prospective post-freeze out-of-sample validation.

## 4. Release & Frontend Safety Gates

- **Authoritative Repository**: Use this clean V2 repository (`https://github.com/x18055868223-png/xxproject-v2`, founding/production release `8cce39fbeaa772a11b1a77a4722813eea8e18e3a`, tag `v2.0.0-8cce39fb`) as the sole official code, baseline documentation, and Release source. V1 (`https://github.com/x18055868223-png/xxproject`) remains a read-only historical archive (never used as an active release source); `signal-audit-deploy` is a static mirror only.
- **Signal Core Read-Only Gate**: `demo/最新交付物/neutral_regulation_demo_fmz.py` must maintain `"read_only_demo": True` and coherent `demo_version` across git release tag, FMZ artifact, and packaged `RELEASE_MANIFEST.json`.
- **Frontend Visual Gate**: For any `deploy/astra_workbench_v3/` UI change, do not commit to release branches, push, tag, or deploy until the local Workbench page is visually inspected in the browser AND the user explicitly confirms `当前本地页面可推送`.
- **Execution Safety**: Never deploy during `15:50 UTC – 08:05 UTC` active deal/settlement windows or while `exec_store.sqlite` holds open positions, orders, or active commands. Never check secrets, `.env` runtime credentials, databases, or host keys into git.

# xxproject V2

**Local Market Dynamics Observatory + Conditional Underwriting Selection System (Deribit BTC Inverse Next-08:00-UTC Credit Spreads).**

V2 is the clean, authoritative repository baseline distilled from V1 (`xxproject` @ V1 Final Frozen SHA `16c50238df32a87e4e356a12aed2c19275a4b756`), consolidating runtime code, release packaging, permanent regression fixtures, and eight authoritative root documents without inheriting retired scripts or historical worktrees.

## Authoritative Document Index

All Agents and contributors start at [AGENTS.md](AGENTS.md) (sole project-level Agent rules entrypoint; `.agents/rules/core_style.md` and `CLAUDE.md` are thin pointers to it, and `Ponytail 5` is an external global rule).

| Document | Authority Scope |
| :--- | :--- |
| [AGENTS.md](AGENTS.md) | **Sole project-level Agent rules entrypoint**: mandatory pre-reading order, authority map, engineering principles, multi-Agent collaboration, safety gates, and stopping rules |
| [ASTRA_MODEL_STYLE.md](ASTRA_MODEL_STYLE.md) | Astra model work style (v1.6), AI player initial-underwriting norms, and 3-sentence pre-delivery self-check |
| [PROJECT_BASELINE.md](PROJECT_BASELINE.md) | First-principles mission, `State → Decision → Path → Outcome`, `Stage A → Stage B` firewall, asymmetric objective, and three-role contract |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Active V2.3 runtime pipeline (V2.3.0 live / V2.3.1 candidate), module ownership, single sources of truth, cognitive boundary, and Linux multi-UID permission boundaries |
| [RULEBOOK.md](RULEBOOK.md) | User-approved financial contract math, initial-underwriting AI player discipline, active `daily_r16@8` / `p0_strict@1` / `financial-instruction@2` (`hold-instruction@1` retired in V2.3.1), and deterministic execution guards |
| [RESEARCH_INDEX.md](RESEARCH_INDEX.md) | Verified scientific conclusions, disproven approaches (prohibited from re-introduction), and unverified prospective hypotheses |
| [PRODUCTION_BASELINE.md](PRODUCTION_BASELINE.md) | Verified `xx-eu` host facts, active/previous release pointers, systemd units/drop-ins, immutable historical plans, quiet-window cutover, and rollback |
| [VALIDATION.md](VALIDATION.md) | Formal acceptance criteria, V2.2 architecture invariants Harness, permanent incident regressions, stress tools, and natural-cycle post-deploy verification |

## V1 & V2 Release Provenance

- **Authoritative V2 Repository**: `https://github.com/x18055868223-png/xxproject-v2` (`public`, sole active code/docs/release source; release builds must use V2 `main` tags, never V1).
- **Active Live Production Baseline (`xx-eu`)**: **V2.3.1** (`4b1a877001012cbbd218d2fc2dc4a0ca77a74fc1`, tag `v2.3.1-4b1a877`, `release_id: xxproject-server-4b1a87700101-52f2ba57784b`; Workbench O(1) memory fix + `0.240 |Δ|`-priority flexible width `2000 → 2500 → 1500` + default-off TP85 + slot-anchored latched `RV_4h/DVOL >= 1.40` pre-deal gate with minor-gap tolerance + 60m pre-expiry M1 silence; `ASTRA_EXEC_MAX_QTY_BTC=0.2`, `max_zero_rec_ep_unit_btc=0.01`, `daily_r16@8`; rollback `previous`: `xxproject-server-ba0c3f31715b-c5e2e03b91f2`).
- **Pre-Cutover Candidate Branch (`v231-arch-isolation-candidate`)**: **V2.3.1** — runtime fault-domain isolation from Workbench/KPF/observation sidecars, **retired P5 active AI hold review & `AI_REVOKE` live exit authority** (AI initial underwriting only; M1 owns stop-loss, TP85 owns take-profit; historical AI reviews/spend remain read-only auditable), M1 `120s` finalization + `180s` carry-forward grace with strict `provisional_ts` exclusion from adjudication, Deribit overlapping A1/A2/B cross-process budget pacing (`DeribitBudgetYieldError` separated from HTTP 429), M1 grid check + objective evidence archival into `hands/<id>/tracking/`, and Workbench V3 locked-tracking recovery + USDT primary cumulative PnL.
- **Prior Releases (`V2.2.5`–`V2.2.7`)**: Historical provenance retained in [PRODUCTION_BASELINE.md](PRODUCTION_BASELINE.md).
- **V2 Founding Release SHA**: `8cce39fbeaa772a11b1a77a4722813eea8e18e3a` (tag `v2.0.0-8cce39fb`, `release_id: xxproject-server-8cce39fbeaa7-c324b1ea6f58`).
- **V1 Source Repository (Read-Only Historical Archive)**: `https://github.com/x18055868223-png/xxproject` (V1 Final Frozen SHA `16c50238df32a87e4e356a12aed2c19275a4b756`; migration ledger in [evidence_archive/V1_TO_V2_MIGRATION_MANIFEST.json](evidence_archive/V1_TO_V2_MIGRATION_MANIFEST.json)).

## Quick Commands

```bash
# V2.3.1 architectural invariants, runtime fault isolation & reliability/budget regressions
pytest -q tests/test_architecture_invariants.py tests/test_runtime_fault_isolation.py tests/test_v231_reliability_and_budget.py tests/test_v22_direct_admission.py tests/test_v22_inprocess_m1.py tests/test_v22_e2e_pipeline.py tests/test_v22_cognitive_freedom.py tests/test_v22_upgrade_migration.py

# Core acceptance & incident regressions (retired V2.1 test_p5_exec_unified_joint.py excluded)
pytest -q tests/test_v2_portable_acceptance.py tests/test_g5_closure_robustness.py tests/test_mebo_024_migration_and_lifecycle.py

# Workbench v3 frontend & server release verification
pytest -q tests/test_astra_workbench_v3_*.py tests/test_xxproject_server_release.py

# Build deterministic production tarball
python deploy/xxproject_server/build_release.py --root . --output dist/xxproject-server.tar.gz
```

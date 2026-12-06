# xxproject V2

**Local Market Dynamics Observatory + Conditional Underwriting Selection System (Deribit BTC Inverse Next-08:00-UTC Credit Spreads).**

V2 is the clean, authoritative repository baseline distilled from V1 (`xxproject` @ V1 Final Frozen SHA `16c50238df32a87e4e356a12aed2c19275a4b756`), consolidating runtime code, release packaging, permanent regression fixtures, and eight authoritative root documents without inheriting retired scripts or historical worktrees.

## Authoritative Document Index

All Agents and contributors start at [AGENTS.md](AGENTS.md) (sole project-level Agent rules entrypoint; `.agents/rules/core_style.md` and `CLAUDE.md` are thin pointers to it, and `Ponytail 5` is an external global rule).

| Document | Authority Scope |
| :--- | :--- |
| [AGENTS.md](AGENTS.md) | **Sole project-level Agent rules entrypoint**: mandatory pre-reading order, authority map, engineering principles, multi-Agent collaboration, safety gates, and stopping rules |
| [ASTRA_MODEL_STYLE.md](ASTRA_MODEL_STYLE.md) | Astra model work style (v1.5), AI player domain norms, two-stage continuous-hand standard, and 3-sentence pre-delivery self-check |
| [PROJECT_BASELINE.md](PROJECT_BASELINE.md) | First-principles mission, `State → Decision → Path → Outcome`, `Stage A → Stage B` firewall, asymmetric objective, and three-role contract |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Active V2.2 runtime pipeline, module ownership, single sources of truth, cognitive boundary, and Linux multi-UID permission boundaries |
| [RULEBOOK.md](RULEBOOK.md) | User-approved financial contract math, AI player selection/hold discipline, active `daily_r16@8` / `p0_strict@1` / `financial-instruction@2` / `hold-instruction@1`, and deterministic execution guards |
| [RESEARCH_INDEX.md](RESEARCH_INDEX.md) | Verified scientific conclusions, disproven approaches (prohibited from re-introduction), and unverified prospective hypotheses |
| [PRODUCTION_BASELINE.md](PRODUCTION_BASELINE.md) | Verified `xx-eu` host facts, active/previous release pointers, systemd units/drop-ins, immutable historical plans, quiet-window cutover, and rollback |
| [VALIDATION.md](VALIDATION.md) | Formal acceptance criteria, V2.2 architecture invariants Harness, permanent incident regressions, stress tools, and natural-cycle post-deploy verification |

## V1 & V2 Release Provenance

- **Authoritative V2 Repository**: `https://github.com/x18055868223-png/xxproject-v2` (`public`, sole active code/docs/release source; release builds must use V2 `main` tags, never V1).
- **Latest Verified Local Closure Baseline**: **V2.2.5** (`ee8c7c9ace50f67fc64f74702f5f29b99d27d638`, tag `v2.2.5-ee8c7c9`; Stage 1 local verification `291 passed, 1 skipped, 0 failed` across 19 Stage-1/hardening suites + 5 promoted suites + portable Areas 1/3/4). Live `xx-eu` cutover status is governed exclusively by [PRODUCTION_BASELINE.md](PRODUCTION_BASELINE.md).
- **V2 Founding Release SHA**: `8cce39fbeaa772a11b1a77a4722813eea8e18e3a` (tag `v2.0.0-8cce39fb`, `release_id: xxproject-server-8cce39fbeaa7-c324b1ea6f58`).
- **V1 Source Repository (Read-Only Historical Archive)**: `https://github.com/x18055868223-png/xxproject` (V1 Final Frozen SHA `16c50238df32a87e4e356a12aed2c19275a4b756`; migration ledger in [evidence_archive/V1_TO_V2_MIGRATION_MANIFEST.json](evidence_archive/V1_TO_V2_MIGRATION_MANIFEST.json)).

## Quick Commands

```bash
# V2.2 architectural invariants Harness & core E2E / adversarial / hardening / upgrade regressions
pytest -q tests/test_architecture_invariants.py tests/test_v22_direct_admission.py tests/test_v22_inprocess_m1.py tests/test_v22_e2e_pipeline.py tests/test_v22_cognitive_freedom.py tests/test_v22_upgrade_migration.py tests/test_v222_migration_integrity.py tests/test_v224_closure_adversarial.py tests/test_v225_closure_hardening.py

# Core acceptance & incident regressions (0 external dependencies, 0 skips)
pytest -q tests/test_v2_portable_acceptance.py tests/test_g5_closure_robustness.py tests/test_p5_exec_unified_joint.py

# Workbench v3 frontend & server release verification
pytest -q tests/test_astra_workbench_v3_*.py tests/test_xxproject_server_release.py

# Build deterministic production tarball
python deploy/xxproject_server/build_release.py --root . --output dist/xxproject-server.tar.gz
```

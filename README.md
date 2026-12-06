# xxproject V2

**Local Market Dynamics Observatory + Conditional Underwriting Selection System (Deribit BTC Inverse Next-08:00-UTC Credit Spreads).**

V2 establishes a clean, authoritative repository baseline distilled from V1 (`xxproject` @ V1 Final Frozen SHA `16c50238df32a87e4e356a12aed2c19275a4b756`), consolidating runtime code, release packaging, permanent regression fixtures, and eight authoritative documents without inheriting retired scripts or historical worktrees.

## Authoritative Document Index

| Document | Scope |
| :--- | :--- |
| [PROJECT_BASELINE.md](PROJECT_BASELINE.md) | First-principles mission, `State → Decision → Path → Outcome`, `Stage A → Stage B` distillation, asymmetric objective, and three-role contract |
| [ARCHITECTURE.md](ARCHITECTURE.md) | End-to-end runtime pipeline, module ownership, single-source authorities, and Linux multi-UID isolation boundaries |
| [RULEBOOK.md](RULEBOOK.md) | Financial contract math, AI player selection/hold discipline, `daily_r16@5` / `p0_strict@1` / `p2_strict@1`, and deterministic execution guards |
| [RESEARCH_INDEX.md](RESEARCH_INDEX.md) | Verified scientific conclusions vs. unverified hypotheses vs. disproven approaches across Stages I–V and A/B/C/D goals |
| [PRODUCTION_BASELINE.md](PRODUCTION_BASELINE.md) | `xx-eu` filesystem layout, systemd units/drop-ins, immutable historical plans (`daily_r16@3`), cutover window, and rollback |
| [VALIDATION.md](VALIDATION.md) | Acceptance criteria, permanent incident regressions, capacity stress tools, release packaging checks, and post-deploy verification |
| [AGENTS.md](AGENTS.md) | Mandatory agent collaboration rules, engineering style ([ASTRA_MODEL_STYLE.md](ASTRA_MODEL_STYLE.md)), and release/frontend gates |

## V1 & V2 Release Provenance

- **Authoritative V2 Repository**: `https://github.com/x18055868223-png/xxproject-v2` (`public`, sole active code/docs/release source; V2.2.4 Stage 1 closure verified across 18 active suites: `223 passed, 1 skipped, 0 failed`; Stage 2 live `xx-eu` cutover runs after Stage 1 handoff; release builds must use V2 `main` tags, never V1)
- **V2 Founding & Production Release SHA**: `8cce39fbeaa772a11b1a77a4722813eea8e18e3a` (tag `v2.0.0-8cce39fb`, `release_id: xxproject-server-8cce39fbeaa7-c324b1ea6f58`, `package_sha256: bfa9b9c5e79b500f98df2f33387a4f3385810ef8be16c3f24d89e3c92708d26e`)
- **V1 Source Repository (Read-Only Historical Archive)**: `https://github.com/x18055868223-png/xxproject`
- **V1 Legacy Production Baseline**: `9d634d10e86f0d164d0aceabc5af9680492cf07c`
- **Carbon Independent Accepted Backend**: `dcdb65d46fe2e8cef8bc7e7d91abc53e3840e79f` (`APPROVED_FOR_RELEASE`)
- **Frontend Compatibility Increment**: `7103bd9ce598de4da902aae83ca1e30b4b80145c`
- **V1 Final Frozen SHA (incl. D-1/D-2 fix)**: `16c50238df32a87e4e356a12aed2c19275a4b756` (`codex/business-convergence`)
- **Migration Ledger**: [evidence_archive/V1_TO_V2_MIGRATION_MANIFEST.json](evidence_archive/V1_TO_V2_MIGRATION_MANIFEST.json)

## Quick Commands

```bash
# V2.2 architectural invariants Harness & core E2E / adversarial / migration-integrity / upgrade regressions
pytest -q tests/test_architecture_invariants.py tests/test_v22_direct_admission.py tests/test_v22_inprocess_m1.py tests/test_v22_e2e_pipeline.py tests/test_v22_cognitive_freedom.py tests/test_v22_upgrade_migration.py tests/test_v222_migration_integrity.py tests/test_v224_closure_adversarial.py

# Core acceptance & incident regressions (0 external dependencies, 0 skips)
pytest -q tests/test_v2_portable_acceptance.py tests/test_g5_closure_robustness.py tests/test_p5_exec_unified_joint.py

# Workbench v3 frontend & server release verification
pytest -q tests/test_astra_workbench_v3_*.py tests/test_xxproject_server_release.py

# Build deterministic production tarball
python deploy/xxproject_server/build_release.py --root . --output dist/xxproject-server.tar.gz
```

# PRODUCTION_BASELINE — `xx-eu` Host Layout, Inheritance & Cutover Procedure

## V2.2.0 Upgrade, Rollback & Permission Boundary (No Live Cutover Performed)

- **Production Status**: `xx-eu` live production was **not modified or cut over** during the V2.2.0 governance release. Cutover still requires an explicit operator command during the quiet window (`08:05 UTC – 15:50 UTC`).
- **Dual Baseline Migration (`v2.1.0-e708d98` & `v2.1.1-ec70314`)**: `ExecutionStore` applies idempotent `ALTER TABLE episodes` migration adding the 6 `m1_*` columns (`m1_invalidation`, `m1_check_interval_ms`, `m1_entry_at_ms`, `m1_entry_index_usd`, `m1_last_checked_at_ms`, `m1_triggered_at_ms`) while preserving all active/settled episodes, `capital_auth`, `/etc/signal-audit/*.env` secrets, and legacy `tracking/link.json` V2.1 dossiers.
- **V2.2 Unit Lifecycle, Plan Pinning & Fail-Closed Cross-Gen Rollback**: V2.2 retires and removes `V21_RETIRED_UNITS` (`astra-player-{deal,prewarm,sync,check}.{service,timer}`) during forward upgrade, replacing them exclusively with `astra-deal-runner.{service,timer}` (pinned directly to `--plan /opt/xxproject/current/deploy/player_dossier/plan.daily_r16.v8_financial_instruction.json`, verified by `build_release.py`), `astra-hold-reviewer.{service,timer}`, and `astra-dossier-maintenance.{service,timer}` (plus `astra-player-settle.{service,timer}`). `astra-deal-runner` is the sole formal initial deal authority; legacy `astra_player_tracking_v13.py` (`_LEGACY_V21_EXECUTION_ALLOWED = False`) and `astra_workbench_v20.py` hard-block legacy deal/M1/P5 dispatch while all writers share `seal.hand_exclusive_lock` (`.writer.lock`). Before rolling back to `v2.1.0-e708d98` or `v2.1.1-ec70314`, `deploy_release.py rollback` inspects `exec_store.sqlite` read-only and fails closed on unsettled episodes, pending/unknown commands, or unreadable SQLite unless `--force-active-rollback` is explicitly passed; on verified rollback it removes `V22_ONLY_UNITS` and restores `V21_RETIRED_UNITS`, and V2.2 modules (`astra_decision_seal_v1`, `astra_deal_runner_v1`, `astra_hold_reviewer_v1`, `astra_dossier_maintenance_v1`) sit in `OPTIONAL_EXEC_IMPORT_MODULES`.
- **Strict UID Isolation & Pre-POST P5 Guard Preserved**: `astra-hold-reviewer.service` (`User=bitnami`) reads `/var/lib/xxproject/execution/public_status.json` (`0o644`) with `DEFAULT_MAX_STATUS_AGE_MS = 45_000` (matching live `stale_after_ms=45000` / `ExecConfig.status_stale_age_ms`), re-validates status freshness/episode/exit right before LLM POST, never accesses `exec_store.sqlite` (`0o600`, `astra-exec:astra-exec`), and records `HOLD_REVIEW_FAILED` cleanly when status is stale/changed or Deribit/C-clause inputs are incomplete. Coordinator flushes `public_status.json` synchronously on `TP_MANAGED` entry and M1 state transitions.

## Observed production on 2026-12-05T16:35:28Z (Read-Only Check)

Read-only inspection of `xx-eu` (`vmi3648530`, Ubuntu `6.8.0-147-generic`, zero writes): `current` resolved to `xxproject-server-e708d985a634-1296896d41e6` (V2.1.0, commit `e708d985a6345938093b5ab2ee2dd8b0cfc53889`, `daily_r16@8`, `signal_core 2.0.7`, 250 files) and `previous` to `xxproject-server-8afb0986aa38-4c1ec33a0b2c` (V2.0.5). `public_status.json` reported `mode=LIVE`, `health=OK`, `stale=false`, `stale_after_ms=45000`, `writes_enabled=true`, `venue_connected=true`, `portfolio_margining_enabled=true`, `entry_armed=true`, `max_qty_btc=0.1`, `auth_epoch=7`, `pnl_settled_btc=-0.00050125`, `active_episode=null`, and read-only SQLite confirmed `0` unsettled episodes (`2` total) and `0` open/unknown commands (schema awaits V2.2 idempotent `ALTER TABLE` for `m1_*`). Users (`bitnami:999`, `astra-exec:995`, `astra-workbench:994`), `/etc/signal-audit/` (`llm.env` `0600 root:root`, loaded by systemd PID 1), `daily_r16@8.json` (SHA-256 `77ad9d10...`), and live drop-ins (`90-live-mainnet.conf`, `60-exec-control.conf`, `90-live-production.conf`) were verified intact. Any cutover requires fresh preflight inside the next quiet window (`08:35 UTC – 15:50 UTC`).

## Release identity and production status

The last verified baseline before the V2.0.5 delivery was V2.0.4 commit `2fd7cadedca25b2d52550b928ee9de43d4b86cbb`, release `v2.0.4-2fd7cad`, installed as `xxproject-server-2fd7cadedca2-cb8feb14de91` on 2026-12-04 at 09:23:24 UTC. V2.0.5 retains that release as the rollback asset and uses the same immutable `daily_r16@7` Plan. The published GitHub tag, Manifest and asset digest identify the shipped build. The host `release_pointers.json`, `current`/`previous` symlinks and successful deployment receipt establish actual cutover. The [V2.0.5 release notes](https://github.com/x18055868223-png/xxproject-v2/releases) report the observed cutover and post-deploy health separately from publication. After a quiet-window rollback, keep V2.0.5 dossier bytes intact. Use V2.0.5 or later to verify the new sealed verdict format.

## 1. Authoritative Production Topology (`xx-eu`)

`xxproject-v2` replaces application releases under `/opt/xxproject` while **inheriting** all live state, capital authorizations, databases, and historical dossiers under `/var/lib/xxproject` without resetting balances or re-dealing missed cycles.

| Path / Component | Owner / Mode | Responsibility & Preservation Rule |
| :--- | :--- | :--- |
| `/opt/xxproject/{current,previous,releases}` | `root:root` | Release symlinks + extracted release directories (`deploy_release.py`) |
| `/opt/signal-audit/workbench-v3` | `root:root` symlink | Points to `/opt/xxproject/current/deploy/astra_workbench_v3` for Nginx static serving |
| `/var/lib/xxproject/execution/` | `astra-exec:astra-exec` (`0o600` DB, `0o644` projections & evidence) | Single-writer `exec_store.sqlite`, `public_status.json`, `settled_ledger.json`, `hand_admission_rejects.json`, `evidence/exec_evidence-YYYY-MM.jsonl` (**inherit intact; exempt from routine log pruning**) |
| `/var/lib/xxproject/workbench/shadow_dossiers/` | `bitnami:research` (`2750`/`0640`) | Historical dossiers (`11/24..12/01+`), `outcomes/`, and frozen plans (**inherit intact**) |
| `/var/lib/xxproject/workbench/shadow_dossiers/plans/` | `bitnami:research` | Immutable historical records: `daily_r16@2.json`, `daily_r16@3.json` (canonical SHA-256 `bdd2a0eb8a45a754f8f34e11c51f9ee89b703a04b42d6fbcaad0bfb800d3aed9`) |
| `/var/lib/xxproject/workbench/locked_candidates/` | `astra-workbench:research` (`2750`) | Hot & cold-archived candidate trajectory store (**inherit intact**) |
| `/var/lib/xxproject/research_archive/`, `/llm/`, `/signal_audit/` | `bitnami` / `research` | Market snapshots, LLM usage ledgers, signal cards (**inherit intact**) |

## 2. Preserved Capital Policy & Drop-In Overrides

Do NOT edit or remove existing host systemd drop-ins or overwrite capital authorization during deployment:
- **Capital Authorization** (`exec_store.sqlite` `capital_auth`, inherited): `entry_armed=True`, `max_qty_btc=0.1`, `auth_epoch=7`, historical settled ledger preserved (`pnl_settled_btc=-0.00050125`). Since V2.0.2, independent `budget_cap_btc` / `effective_budget_btc` hard budget throttling is disabled (`budget_gate_enabled=false`; V2.0.3 also removes residual `cannot_arm_with_zero_budget_cap` initialization checks so fresh DBs and zero legacy budget values arm cleanly while preserving real funds/margin enforcement and historical attribution).
- **Systemd Drop-Ins Preserved Across Upgrades**:
  - `/etc/systemd/system/astra-execution-coordinator.service.d/90-live-mainnet.conf` (`--mode LIVE --subaccount-id ... --allow-main-account`)
  - `/etc/systemd/system/astra-player-deal.service.d/90-live-production.conf` (`ASTRA_PLAYER_EXECUTION_MODE=LIVE`)
  - `/etc/systemd/system/astra-player-sync.service.d/90-live-production.conf` (`ASTRA_PLAYER_EXECUTION_MODE=LIVE`)
  - `/etc/systemd/system/astra-workbench-v20.service.d/60-exec-control.conf` (`User=astra-workbench`, `ReadOnlyPaths=/var/lib/xxproject/execution`, zero control socket access)
  - `/etc/systemd/system/astra-workbench-v20.service.d/90-live-production.conf` (`ASTRA_SHADOW_SETTLEMENT_ENABLED=0`)
- **Required Active Timers (V2.2)**: Ensure `astra-deal-runner.timer`, `astra-hold-reviewer.timer`, `astra-dossier-maintenance.timer`, `astra-player-settle.timer`, `astra-map-data.timer`, `astra-kpf-light.timer`, `astra-research-archive.timer`, `astra-log-retention.timer`, and `signal-audit-materialize.timer` are `active`, and retired V2.1 timers (`astra-player-{deal,prewarm,sync,check}.timer`) remain removed/inactive (`xxproject_server_health_v1.py` selects V2.2 vs V2.1 timer sets per target release).

## 3. Quiet-Window Deployment & Rollback Protocol

- **Authoritative Release Source**: Build official production artifacts exclusively from `https://github.com/x18055868223-png/xxproject-v2`; never cut new production releases from archived V1 `xxproject`.
- **Allowed Cutover Window**: `08:05 UTC – 15:50 UTC` (Beijing Time `16:05 – 23:50`). The installer also enforces the post-expiry settlement exclusion through 08:35 UTC. Cut over only after the live guard reports no positions, orders, unfinished commands, settlement or reconciliation obligations.
- **Pre-Cutover Liveness Check (Beyond `active_episode=None`)**: Verify `public_status.json` `mode=LIVE`, `active_episode=None`, zero open positions and zero open/untriggered venue orders in `exec_store.sqlite`, and zero pending coordinator commands before switching `/opt/xxproject/current`.
- **Standard Deployment Sequence (as `root`)**:
  1. Build clean release tarball (`allow_dirty=False`): verifies `signal_core` v2.0.7 (`read_only_demo=True`), KPF vendor SHA-256s, and single `daily_r16@7` plan authority.
  2. `python3 deploy/xxproject_server/deploy_release.py preflight --package <tar.gz> --root-prefix /`: extracts package tools into isolated temp dir and verifies `plan.daily_r16.v7_financial_interface.json` compatibility against live `/var/lib/xxproject/workbench/shadow_dossiers/plans/`.
  3. `python3 deploy/xxproject_server/deploy_release.py install --package <tar.gz> --root-prefix / --apply-units --with-execution`: atomically flips `current`/`previous`, links `/opt/signal-audit/workbench-v3`, restarts daemons (`settle_timeout_s=15.0`), preserves all drop-ins, and enables timers (`astra-player-settle.timer`).
  4. `python3 /opt/xxproject/current/tools/xxproject_server_health_v1.py --dossier-root /var/lib/xxproject/workbench/shadow_dossiers --require-execution --expected-exec-mode LIVE` (as `root`, so `/proc/<pid>/cwd` is readable without `daemon_cwd_permission_denied_requires_root`).
- **Rollback**:
  - `deploy_release.py rollback --root-prefix / --apply-units --with-execution` switches `/opt/xxproject/current` back to `/opt/xxproject/previous` within the same quiet window. Note: legacy V1 release `xxproject-server-9d634d10e86f-2bf0a4fa12a1` retains the known `daily_r16@3` `ValueError` auto-deal blocker; rollback recovers host runtime availability only and should be paired with a forward fix before `16:02Z`.

# Unified xxproject Server Release Package (`deploy/xxproject_server`)

Single-commit authoritative release builder, verifier, atomic installer (19 unified `systemd` units in V2.3.1 after retiring `astra-hold-reviewer.{service,timer}`, plus optional `astra-execution-coordinator.service` when `--with-execution` is enabled), and non-FMZ rollback manager for the server-native xxproject production stack. Ad-hoc file hot-patches directly under `/opt/*` on production hosts are prohibited; every production update must ship as a verified `/opt/xxproject/releases/<release_id>` switch.

## V2.3.1 Systemd Units & Lifecycle
- **Unified units (19)**: 3 persistent daemons (`gexmonitorapi.service`, `astra-signal-producer.service`, `astra-workbench-v20.service`) and 8 timer/oneshot pairs (`astra-deal-runner`, `astra-dossier-maintenance`, `astra-player-settle`, `astra-research-archive`, `astra-map-data`, `astra-kpf-light`, `astra-log-retention`, `signal-audit-materialize`).
- **Retired P5 units**: `astra-hold-reviewer.{service,timer}` are retired in V2.3.1 (AI holds initial underwriting only; M1/TP85 own post-entry management) and are automatically stopped, disabled, and unlinked during forward upgrade from V2.3.0 (and restored on rollback to V2.3.0).
- **Execution unit (optional `--with-execution`)**: `astra-execution-coordinator.service` + `astra-workbench-v20.service.d/60-exec-control.conf`.
- **Retired V2.1 units**: `astra-player-{deal,prewarm,sync,check}.{service,timer}` are stopped, disabled, and removed on upgrade.
- **Window & hotfix guards**: live root switches refuse edits inside `07:50–08:35 UTC` and `15:50–16:35 UTC` or while `astra-deal-runner.service`, `astra-hold-reviewer.service` (during upgrade from V2.3.0), `astra-player-deal.service`, or `astra-player-settle.service` is active unless `--allow-window-override` is passed.

## Commands

Build deterministic release tarball from a clean Git commit:
```bash
python3 deploy/xxproject_server/build_release.py \
  --output /tmp/xxproject-server.tar.gz \
  --source-commit "$(git rev-parse HEAD)"
```

Preflight, install, verify, and roll back (add `--root-prefix /tmp/rehearsal --no-systemd` for dry-run isolation):
```bash
python3 deploy/xxproject_server/deploy_release.py preflight --package /tmp/xxproject-server.tar.gz
python3 deploy/xxproject_server/deploy_release.py install --package /tmp/xxproject-server.tar.gz --apply-units
python3 deploy/xxproject_server/deploy_release.py verify --expected-core-version 2.0.7
python3 deploy/xxproject_server/deploy_release.py rollback --apply-units
```

## Layout & Safety Boundaries
- Single-deployer & concurrency mutex: all production `install` and `rollback` operations must run through `deploy/xxproject_server/install_release.sh` (or `deploy_release.py`), which acquires an exclusive non-blocking host lock at `/opt/xxproject/.deploy.lock` and fails fast with `DEPLOY_LOCK_HELD` to block concurrent multi-agent or parallel deployments.
- Code releases live in `/opt/xxproject/releases/<release_id>/`, selected atomically via `/opt/xxproject/current` and `/opt/xxproject/previous` (with legacy `.service.d/*.conf` drop-ins backed up under `/opt/xxproject/unit_backups/`).
- Live root switches refuse edits inside `07:50–08:35 UTC` (settlement) and `15:50–16:35 UTC` (auto-deal) unless explicitly overridden with `--allow-window-override`.
- Runtime state (`/var/lib/xxproject/`, `/var/lib/astra-kpf-light/`, `/opt/astra-map-data/state/`) and host configs/secrets (`/etc/signal-audit/`, `/etc/gexmonitorapi.env`, `/etc/astra-kpf-light.env`) are NEVER bundled and NEVER overwritten by install or rollback.
- `SHADOW_ONLY`, `execution_allowed=false`, and `read_only_demo=true` are enforced at both build and verify gates.

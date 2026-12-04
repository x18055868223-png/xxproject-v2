"""G5 Closure Isolated Release Artifact Build, Upgrade, Rollback, Plan Compatibility & Health Check Verification."""
from __future__ import annotations

from decimal import Decimal
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKTREE = REPO_ROOT
OUT_PATH = REPO_ROOT / ".pytest_cache" / "release_upgrade_rollback_results.json"
LIVE_COPY_ROOT = REPO_ROOT / "tests" / "fixtures" / "historical_dossiers_20261129_1201"

for p in (str(WORKTREE), str(WORKTREE / "tools"), str(WORKTREE / "deploy" / "xxproject_server")):
    if p not in sys.path:
        sys.path.insert(0, p)

import build_release  # noqa: E402
import deploy_release  # noqa: E402
import astra_exec_store_v1 as store_mod  # noqa: E402
import astra_player_dossier_v1 as dossier  # noqa: E402
import xxproject_server_health_v1 as health_mod  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description='Isolated release build, upgrade, rollback, plan compat, and health verification')
    ap.add_argument('--out', type=Path, default=OUT_PATH)
    ap.add_argument('--baseline-dir', type=Path, default=WORKTREE, help='Optional old release source worktree (e.g. 9d634d10 checkout)')
    args = ap.parse_args(argv)
    out_path = args.out
    baseline_dir = args.baseline_dir
    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(WORKTREE), text=True).strip()
    with tempfile.TemporaryDirectory(prefix="g5_clos_rel_", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        pkg_candidate = root / "xxproject-g5-closure.tar.gz"
        pkg_baseline = root / "xxproject-g5-prev.tar.gz"

        rel_summary = build_release.build_release(
            WORKTREE,
            pkg_candidate,
            source_commit=head_sha,
            release_tag="g5-closure",
            allow_dirty=False,
        )
        assert rel_summary["worktree_state"] == "clean", rel_summary

        with tarfile.open(pkg_candidate, "r:gz") as tf:
            names = tf.getnames()
            manifest = json.loads(tf.extractfile("RELEASE_MANIFEST.json").read().decode("utf-8"))
            prewarm_unit = tf.extractfile("deploy/xxproject_server/systemd_units_unified/astra-player-prewarm.service").read().decode("utf-8")
            deal_unit = tf.extractfile("deploy/xxproject_server/systemd_units_unified/astra-player-deal.service").read().decode("utf-8")
            res_unit = tf.extractfile("deploy/xxproject_server/systemd_units_unified/astra-research-archive.service").read().decode("utf-8")

        forbidden_hits = [
            n for n in names
            if "astra_exec_testnet_verify" in n
            or ("/systemd_units" in n and not n.startswith(("deploy/xxproject_server/systemd_units_unified/", "deploy/xxproject_server/systemd_units_execution/")))
        ]
        required_units = [
            "deploy/xxproject_server/systemd_units_unified/astra-player-prewarm.service",
            "deploy/xxproject_server/systemd_units_unified/astra-player-deal.service",
            "deploy/xxproject_server/systemd_units_unified/astra-player-check.service",
            "deploy/xxproject_server/systemd_units_unified/astra-player-check.timer",
            "deploy/xxproject_server/systemd_units_unified/astra-player-settle.service",
            "deploy/xxproject_server/systemd_units_unified/astra-player-settle.timer",
            "deploy/xxproject_server/systemd_units_unified/astra-research-archive.service",
            "deploy/xxproject_server/systemd_units_execution/astra-execution-coordinator.service",
            "deploy/xxproject_server/systemd_units_execution/60-exec-control.conf",
        ]
        missing_units = [u for u in required_units if u not in names]
        check_has_legacy_env = "ASTRA_PLAYER_ENABLED=1" in res_unit or "ASTRA_AI_SHADOW_DOSSIER_ROOT" in res_unit

        build_release.build_release(
            baseline_dir,
            pkg_baseline,
            source_commit=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=baseline_dir, text=True).strip(),
            release_tag="g5-prev",
            allow_dirty=False,
        )

        prefix = root / "prefix"
        exec_dir = prefix / "var" / "lib" / "xxproject" / "execution"
        exec_dir.mkdir(parents=True, exist_ok=True)
        st = store_mod.ExecutionStore(exec_dir / "exec_store.sqlite")
        st.set_capital_policy(entry_armed=True, budget_cap_btc=Decimal("0.50"), max_qty_btc=Decimal("0.2"), reset_grant_baseline=False, operator="g5_test", now_ms=1_796_000_000_000)
        st.close()

        unit_dst = prefix / "etc" / "systemd" / "system"
        for svc_name in ("astra-player-sync.service", "astra-player-deal.service", "astra-player-check.service", "astra-workbench-v20.service"):
            ddir = unit_dst / f"{svc_name}.d"
            ddir.mkdir(parents=True, exist_ok=True)
            (ddir / "90-live-production.conf").write_text("[Service]\nEnvironment=ASTRA_SHADOW_SETTLEMENT_ENABLED=0\n", encoding="utf-8")

        dos_root = prefix / "var" / "lib" / "xxproject" / "workbench" / "shadow_dossiers"
        dos_live = dos_root / "dossiers" / "Deribit_BTC_20261129T080000Z"
        shutil.copytree(LIVE_COPY_ROOT / "Deribit_BTC_20261129T080000Z", dos_live)
        live_settle_file = next((dos_live / "hands").glob("*/tracking/live_settlement.json"))
        dos_sha_before = hashlib.sha256(live_settle_file.read_bytes()).hexdigest()

        # Also seed historical daily_r16@3.json from v3_p5 (restored 1.2)
        v3_plan = json.loads((WORKTREE / "deploy" / "player_dossier" / "plan.daily_r16.v3_p5.json").read_text(encoding="utf-8"))
        dossier.write(dos_root / "plans" / "daily_r16@3.json", dossier.encode(v3_plan))
        v3_sha_before = hashlib.sha256((dos_root / "plans" / "daily_r16@3.json").read_bytes()).hexdigest()

        import http.server, threading
        tok_file = prefix / "etc" / "signal-audit" / "exec-control.token"
        tok_file.parent.mkdir(parents=True, exist_ok=True)
        tok_file.write_text("test-tok", encoding="utf-8")
        ctrl_mode = {"safe": True}

        class _MockCtrl(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if ctrl_mode["safe"]:
                    body = json.dumps({
                        "ok": True, "safe_for_deploy": True, "open_positions_count": 0, "open_orders_count": 0,
                        "active_or_unknown_commands_count": 0, "active_unsettled_episode": False,
                        "health": "OK", "writes_enabled": True, "stale": False, "server_time_ms": 1_800_000_000_000,
                    }).encode("utf-8")
                else:
                    body = json.dumps({
                        "ok": True, "safe_for_deploy": False, "open_positions_count": 1, "open_orders_count": 0,
                        "active_or_unknown_commands_count": 0, "active_unsettled_episode": True,
                        "health": "OK", "writes_enabled": True, "stale": False,
                        "open_or_unknown_commands": [], "server_time_ms": 1_800_000_000_000,
                    }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockCtrl)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        ctrl_url = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            rec_prev = deploy_release.cmd_install(
                pkg_baseline, prefix, apply_units=True, no_systemd=True, with_execution=True,
                exec_control_url=ctrl_url, exec_control_token_file=tok_file,
            )
            rec_up = deploy_release.cmd_install(
                pkg_candidate, prefix, apply_units=True, no_systemd=True, with_execution=True,
                exec_control_url=ctrl_url, exec_control_token_file=tok_file,
            )
            ver_up = deploy_release.cmd_verify(prefix)

            dropins_preserved = {
                svc: (unit_dst / f"{svc}.d" / "90-live-production.conf").is_file()
                for svc in ("astra-player-sync.service", "astra-player-deal.service", "astra-player-check.service", "astra-workbench-v20.service")
            }

            conn = sqlite3.connect(str(exec_dir / "exec_store.sqlite"))
            raw_cap = conn.execute("SELECT value FROM meta WHERE key='capital_auth'").fetchone()
            conn.close()
            cap_obj = json.loads(raw_cap[0]) if raw_cap else {}
            cap_preserved = (
                Decimal(str(cap_obj.get("budget_cap_btc") or "0")) == Decimal("0.50")
                and Decimal(str(cap_obj.get("max_qty_btc") or "0")) == Decimal("0.2")
                and cap_obj.get("entry_armed") is True
            )

            # Negative check: conflicting inherited plans/daily_r16@6.json MUST block cmd_install pre-switch without flipping current!
            cur_before_bad = deploy_release.cmd_verify(prefix)["release_id"]
            active_plan = json.loads((WORKTREE / "deploy" / "player_dossier" / "plan.daily_r16.v6_financial_verdict.json").read_text(encoding="utf-8"))
            dossier.write(dos_root / "plans" / "daily_r16@6.json", dossier.encode({**active_plan, "prompt_version": "player_initial_system@1.0"}))
            conflict_err = None
            try:
                deploy_release.cmd_install(
                    pkg_candidate, prefix, apply_units=True, no_systemd=True, with_execution=True,
                    exec_control_url=ctrl_url, exec_control_token_file=tok_file,
                )
            except RuntimeError as exc:
                conflict_err = str(exc)
            assert conflict_err and "PLAYER_PLAN_INCOMPATIBLE: immutable_plan_conflict" in conflict_err, conflict_err
            cur_manifest_after_bad = json.loads((prefix / "opt" / "xxproject" / "current" / "RELEASE_MANIFEST.json").read_text(encoding="utf-8"))
            assert cur_manifest_after_bad["release_id"] == cur_before_bad
            (dos_root / "plans" / "daily_r16@6.json").unlink()
            assert deploy_release.cmd_verify(prefix)["release_id"] == cur_before_bad

            rec_rb = deploy_release.cmd_rollback(
                prefix, apply_units=True, no_systemd=True, with_execution=True,
                exec_control_url=ctrl_url, exec_control_token_file=tok_file,
            )
            ver_rb = deploy_release.cmd_verify(prefix)
            dos_sha_after = hashlib.sha256(live_settle_file.read_bytes()).hexdigest()
            v3_sha_after = hashlib.sha256((dos_root / "plans" / "daily_r16@3.json").read_bytes()).hexdigest()

            ctrl_mode["safe"] = False
            (exec_dir / "public_status.json").write_text(json.dumps({"generated_at_ms": 1_000, "health": "OK", "writes_enabled": True, "stale": False}), encoding="utf-8")
            safety_res = deploy_release._check_execution_deploy_safety(
                prefix, exec_control_url=ctrl_url, exec_control_token_file=tok_file,
                no_systemd=True, allow_active_episode_hotfix=True,
            )
        finally:
            srv.shutdown()
            srv.server_close()

        rel_dir = prefix / "opt" / "xxproject" / "current"
        manifest_check = health_mod.check_release_manifest(rel_dir)
        health_v5_check = health_mod._check_player_plan(
            WORKTREE / "deploy" / "player_dossier" / "plan.daily_r16.v6_financial_verdict.json",
            dossier_root=dos_root,
        )

        report = {
            "passed": (
                rel_summary["worktree_state"] == "clean"
                and not forbidden_hits
                and not missing_units
                and not check_has_legacy_env
                and (manifest.get("module_versions") or {}).get("player_plan") == "daily_r16@6"
                and rec_up["ok"] and ver_up["ok"]
                and all(dropins_preserved.values())
                and cap_preserved
                and rec_rb["ok"] and ver_rb["ok"] and ver_rb["release_id"] == rec_prev["release_id"]
                and dos_sha_before == dos_sha_after
                and v3_sha_before == v3_sha_after
                and manifest_check["ok"]
                and health_v5_check["ok"]
                and "immutable_plan_conflict" in (conflict_err or "")
                and bool((safety_res or {}).get("active_episode_hotfix_override"))
                and "plan.daily_r16.v6_financial_verdict.json" in prewarm_unit
                and "--root /var/lib/xxproject/workbench/shadow_dossiers" in prewarm_unit
                and "plan.daily_r16.v6_financial_verdict.json" in deal_unit
            ),
            "release_id": rel_summary["release_id"],
            "source_commit": rel_summary["source_commit"],
            "worktree_state": rel_summary["worktree_state"],
            "manifest_player_plan": (manifest.get("module_versions") or {}).get("player_plan"),
            "package_sha256": rel_summary["package_sha256"],
            "file_count": rel_summary["file_count"],
            "forbidden_hits": forbidden_hits,
            "missing_units": missing_units,
            "prewarm_unit_has_active_plan_and_root": ("plan.daily_r16.v6_financial_verdict.json" in prewarm_unit and "--root /var/lib/xxproject/workbench/shadow_dossiers" in prewarm_unit),
            "deal_unit_has_active_plan": ("plan.daily_r16.v6_financial_verdict.json" in deal_unit),
            "install_upgrade_ok": rec_up["ok"] and ver_up["ok"],
            "conflicting_inherited_v5_blocked_pre_switch": conflict_err,
            "dropins_90_live_preserved": dropins_preserved,
            "sqlite_capital_auth_preserved": cap_preserved,
            "rollback_ok": rec_rb["ok"] and ver_rb["ok"] and ver_rb["release_id"] == rec_prev["release_id"],
            "dossier_1129_sha_preserved": dos_sha_before == dos_sha_after,
            "historical_daily_r16_3_preserved": v3_sha_before == v3_sha_after,
            "health_v5_against_prefix_ok": health_v5_check["ok"],
            "health_fresh_hotfix_override_ok": bool((safety_res or {}).get("active_episode_hotfix_override")),
            "manifest_integrity_ok": manifest_check["ok"],
        }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"passed": report["passed"], "release_id": report["release_id"], "source_commit": report["source_commit"], "manifest_player_plan": report["manifest_player_plan"]}, ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

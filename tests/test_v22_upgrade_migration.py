"""Phase 4 Gate: Dual Upgrade & Rollback Rehearsal from V2.1.0-e708d98 and V2.1.1-ec70314 to V2.2.0.

Rehearses real `build_release` + `deploy_release` install -> V2.2.0 upgrade -> SQLite schema migration
& mixed V2.1/V2.2 dossier coexistence -> rollback back to BOTH prior baselines cleanly.
"""
from __future__ import annotations

import importlib.util
import io
import json
import sqlite3
import subprocess
import sys
import tarfile
from decimal import Decimal
from pathlib import Path

import pytest

from tools import astra_exec_contracts_v1 as contracts
from tools import astra_exec_store_v1 as v22_store
from tools import astra_execution_coordinator_v1 as v22_coord
from tests import test_astra_exec_p2_integration as exec_p2
from tests import test_p5_exec_unified_joint as joint
from tests.test_v22_direct_admission import _build_direct_sealed_hand


ROOT = Path(__file__).resolve().parents[1]
D = contracts.D


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _export_git_ref(ref: str, dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    raw = subprocess.check_output(
        [
            "git",
            "-C",
            str(ROOT),
            "archive",
            "--format=tar",
            ref,
            "tools",
            "deploy",
            "demo",
            "05_GEX监控API_数据增强接口",
        ]
    )
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
        tf.extractall(dest, filter="tar")
    subprocess.run(["git", "-C", str(dest), "init", "-q"], check=True)
    return dest


@pytest.mark.parametrize(
    ("baseline_tag", "baseline_commit"),
    [
        ("v2.1.0-e708d98", "e708d98"),
        ("v2.1.1-ec70314", "ec70314"),
    ],
)
def test_upgrade_and_rollback_between_baseline_and_v22(
    tmp_path: Path,
    baseline_tag: str,
    baseline_commit: str,
) -> None:
    """Upgrade & rollback rehearsal against real V2.1.0-e708d98 and V2.1.1-ec70314 baselines."""
    chk_tag = subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "--verify", f"{baseline_tag}^{{commit}}"],
        capture_output=True,
        text=True,
    )
    assert chk_tag.returncode == 0, f"missing git tag {baseline_tag}"
    full_old_sha = chk_tag.stdout.strip()
    assert full_old_sha.startswith(baseline_commit)

    old_tree = _export_git_ref(f"{baseline_tag}^{{commit}}", tmp_path / f"tree_{baseline_tag}")
    old_builder = _load_mod(f"old_builder_{baseline_commit}", old_tree / "deploy" / "xxproject_server" / "build_release.py")
    v22_builder = _load_mod("v22_builder", ROOT / "deploy" / "xxproject_server" / "build_release.py")
    v22_deployer = _load_mod("v22_deployer", ROOT / "deploy" / "xxproject_server" / "deploy_release.py")

    pkg_old = tmp_path / f"pkg_{baseline_tag}.tar.gz"
    pkg_v22 = tmp_path / "pkg_v22.tar.gz"

    rel_old = old_builder.build_release(
        old_tree,
        pkg_old,
        source_commit=full_old_sha,
        release_tag=baseline_tag,
        allow_dirty=True,
    )
    rel_v22 = v22_builder.build_release(
        ROOT,
        pkg_v22,
        source_commit="2" * 40,
        release_tag="v2.2.0-rc1",
        allow_dirty=True,
    )

    prefix = tmp_path / f"host_{baseline_tag}"
    assert v22_deployer.cmd_preflight(pkg_old, prefix)["ok"] is True
    inst_old = v22_deployer.cmd_install(pkg_old, prefix, apply_units=True, no_systemd=True)
    assert inst_old["ok"] is True

    # Seed secrets & pre-M1 SQLite DB created by the baseline release (v2.1.0 / v2.1.1)
    secret_file = prefix / "etc" / "signal-audit" / "llm.env"
    secret_file.write_text("OPENAI_API_KEY=keep-me-across-upgrades\n", encoding="utf-8")

    state_dir = prefix / "var" / "lib" / "xxproject" / "execution"
    state_dir.mkdir(parents=True, exist_ok=True)
    db_path = state_dir / "exec_store.sqlite"
    old_store_mod = _load_mod(
        f"old_store_{baseline_commit}",
        prefix / "opt" / "xxproject" / "current" / "tools" / "astra_exec_store_v1.py",
    )
    # Create legacy schema DB with an already settled historical episode
    sys.path.insert(0, str(prefix / "opt" / "xxproject" / "current" / "tools"))
    try:
        old_st = old_store_mod.ExecutionStore(db_path)
        old_st.set_capital_policy(entry_armed=True, budget_cap_btc=D("0.50"), max_qty_btc=D("0.1"), operator="pre_upgrade", now_ms=1_795_000_000_000)
        old_cols = {r[1] for r in old_st.conn.execute("PRAGMA table_info(episodes)").fetchall()}
        assert "m1_invalidation" not in old_cols
        old_st.close()
    finally:
        if sys.path[0] == str(prefix / "opt" / "xxproject" / "current" / "tools"):
            sys.path.pop(0)

    # Seed BOTH a legacy V2.1 linked hand AND a new V2.2 direct sealed hand in runtime dossier root
    dos_root = prefix / "var" / "lib" / "xxproject" / "workbench" / "shadow_dossiers"
    now_ms = 1_795_000_050_000
    expiry_ms = now_ms + 8 * 3_600_000
    exec_p2._build_p5_dossier(
        dos_root,
        dossier_id="Deribit_BTC_OLD_LINKED",
        hand_id="hand_old_linked",
        ep_id="ep_old_linked",
        decided_at_ms=now_ms - 10_000,
        expiry_ms=expiry_ms,
    )
    _build_direct_sealed_hand(
        dos_root,
        dossier_id="Deribit_BTC_V22_DIRECT",
        hand_id="hand_v22_direct",
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        decided_at_ms=now_ms - 5_000,
        spot_usd=62_000,
    )

    # Upgrade to V2.2.0 with active systemd simulation: verify V2.1 units stopped, disabled & removed
    systemd_dst = prefix / "etc" / "systemd" / "system"
    for retired in v22_deployer.V21_RETIRED_UNITS:
        assert (systemd_dst / retired).is_file(), f"expected {retired} before upgrade"
    fake_systemctl_calls: list[list[str]] = []
    assert v22_deployer.cmd_preflight(pkg_v22, prefix)["ok"] is True
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(v22_deployer, "_is_system_root", lambda _p: True)
        mp.setattr(
            v22_deployer.subprocess,
            "run",
            lambda cmd, **_kw: fake_systemctl_calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, "active\n", ""),
        )
        mp.setattr(v22_deployer, "_validate_systemd_prereqs", lambda *_a, **_kw: None)
        mp.setattr(v22_deployer, "_ensure_materialize_bitnami_writable", lambda *_a, **_kw: None)
        mp.setattr(v22_deployer, "_restart_managed_daemons", lambda *_a, **_kw: ([], {}))
        mp.setattr(v22_deployer, "_check_execution_deploy_safety", lambda *_a, **_kw: {})
        inst_v22 = v22_deployer.cmd_install(
            pkg_v22, prefix, apply_units=True, no_systemd=False, allow_dirty_release=True
        )
    assert inst_v22["ok"] is True
    assert inst_v22["previous_release_id"] == rel_old["release_id"]
    assert secret_file.read_text(encoding="utf-8") == "OPENAI_API_KEY=keep-me-across-upgrades\n"
    assert "astra-deal-runner.service" in inst_v22["installed_units"]
    assert "astra-hold-reviewer.service" not in inst_v22["installed_units"]
    for v22_unit in v22_deployer.V22_ONLY_UNITS:
        if v22_unit in {"astra-hold-reviewer.service", "astra-hold-reviewer.timer"}:
            assert not (systemd_dst / v22_unit).exists(), f"retired P5 {v22_unit} must not be installed"
        else:
            assert (systemd_dst / v22_unit).is_file(), f"missing {v22_unit} after V2.2 install"
    for retired in v22_deployer.V21_RETIRED_UNITS:
        assert not (systemd_dst / retired).exists(), f"retired V2.1 unit still present after upgrade: {retired}"
        assert ["systemctl", "stop", retired] in fake_systemctl_calls
        assert ["systemctl", "disable", retired] in fake_systemctl_calls

    # Verify idempotent SQLite migration + preserved capital auth + mixed V2.1/V2.2 hand recognition
    migrated_st = v22_store.ExecutionStore(db_path)
    try:
        new_cols = {r[1] for r in migrated_st.conn.execute("PRAGMA table_info(episodes)").fetchall()}
        assert {"m1_invalidation", "m1_check_interval_ms", "m1_entry_at_ms", "m1_triggered_at_ms"}.issubset(new_cols)
        auth = migrated_st.get_capital_auth()
        assert auth.entry_armed is True and auth.budget_cap_btc == D("0.50")

        scanned, _ = v22_coord.scan_p5_dossier_root(dos_root, realtime_now_ms=now_ms)
        assert "hand_old_linked" in scanned
        assert "hand_v22_direct" in scanned
        assert scanned["hand_v22_direct"].direct_sealed is True

        # Drive direct sealed hand in V2.2 migrated DB
        venue = joint._new_venue_from_p5_contract(
            {
                "side": "put",
                "short_instrument": "BTC-TEST-58000-P",
                "long_instrument": "BTC-TEST-56000-P",
                "short_strike_usd": 58_000,
                "long_strike_usd": 56_000,
                "expiry_ms": expiry_ms,
            },
            now_ms=now_ms,
            spot_usd=62_000,
        )
        adp = exec_p2.SimExchangeAdapter(venue)
        coord = v22_coord.ExecutionCoordinator(
            mode="TESTNET",
            env_tag="tn",
            subaccount_id="sub-tn-1",
            store=migrated_st,
            adapter=adp,
            status_path=state_dir / "public_status.json",
            dossier_root=dos_root,
            config=contracts.ExecConfig(initial_qty_btc=D("0.1"), max_entry_slice_btc=D("0.1")),
        )
        coord.startup_init(now_ms=now_ms)
        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=4, dt_ms=50)
        ep = migrated_st.get_active_episode()
        assert ep is not None and ep.hand_id == "hand_v22_direct"

        # Cross-gen rollback guard: must BLOCK rollback to V2.1.x while active non-terminal V2.2 episode exists!
        ep_phase = migrated_st.get_active_episode()
        assert ep_phase is not None
        migrated_st.conn.commit()
    finally:
        migrated_st.close()

    for unsafe_phase in ("ARMED", "IN_POSITION", "TP_MANAGED"):
        conn_w = sqlite3.connect(str(db_path))
        conn_w.execute("UPDATE episodes SET phase=?, cashflow_settled=0 WHERE episode_id=?", (unsafe_phase, ep_phase.episode_id))
        conn_w.commit()
        conn_w.close()
        (state_dir / "public_status.json").unlink(missing_ok=True)
        with pytest.raises(RuntimeError, match="UNSAFE_CROSS_GEN_ROLLBACK_ACTIVE_EPISODE"):
            v22_deployer.cmd_rollback(prefix, apply_units=True, no_systemd=True)

    # Settle cleanly at expiry before rollback (respecting deploy window safety guard)
    migrated_st2 = v22_store.ExecutionStore(db_path)
    try:
        conn_r = sqlite3.connect(str(db_path))
        conn_r.execute("UPDATE episodes SET phase='TP_MANAGED', cashflow_settled=0 WHERE episode_id=?", (ep_phase.episode_id,))
        conn_r.commit()
        conn_r.close()
        venue.set_server_time(ep.expiry_ms + 1_000)
        venue.expire_at_settlement(D("62000"))
        coord_settle = v22_coord.ExecutionCoordinator(
            mode="TESTNET",
            env_tag="tn",
            subaccount_id="sub-tn-1",
            store=migrated_st2,
            adapter=adp,
            status_path=state_dir / "public_status.json",
            dossier_root=dos_root,
            config=contracts.ExecConfig(initial_qty_btc=D("0.1"), max_entry_slice_btc=D("0.1")),
        )
        coord_settle.startup_init(now_ms=ep.expiry_ms + 1_000)
        exec_p2._drive(coord_settle, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=4, dt_ms=1_000)
        ep_settled = migrated_st2.get_episode(ep.episode_id)
        assert ep_settled is not None and ep_settled.cashflow_settled is True
    finally:
        migrated_st2.close()

    # Stop coordinator footprint before post-settle rollback check
    (state_dir / "public_status.json").unlink(missing_ok=True)

    # Rollback to baseline V2.1.0 / V2.1.1 -> SQLite DB remains readable by old ExecutionStore!
    rb = v22_deployer.cmd_rollback(prefix, apply_units=True, no_systemd=True)
    assert rb["ok"] is True
    assert rb["release_id"] == rel_old["release_id"]
    assert v22_deployer.cmd_status(prefix)["current"] == rel_old["release_id"]
    for v22_unit in v22_deployer.V22_ONLY_UNITS:
        assert not (systemd_dst / v22_unit).exists(), f"orphaned {v22_unit} survived rollback to {baseline_tag}"
    for retired_u in v22_deployer.V21_RETIRED_UNITS:
        assert (systemd_dst / retired_u).is_file(), f"V2.1 unit {retired_u} not restored on rollback"
    assert secret_file.read_text(encoding="utf-8") == "OPENAI_API_KEY=keep-me-across-upgrades\n"

    # Explicit --force-active-rollback bypasses the cross-gen active-episode guard when operator confirms
    if baseline_commit == "ec70314":
        rb_up = v22_deployer.cmd_install(pkg_v22, prefix, apply_units=True, no_systemd=True)
        assert rb_up["ok"] is True
        conn_f = sqlite3.connect(str(db_path))
        conn_f.execute("UPDATE episodes SET phase='TP_MANAGED', cashflow_settled=0 WHERE episode_id=?", (ep_phase.episode_id,))
        conn_f.commit()
        conn_f.close()
        rb_forced = v22_deployer.cmd_rollback(
            prefix, to_release=rel_old["release_id"], apply_units=True, no_systemd=True, force_active_rollback=True
        )
        assert rb_forced["ok"] is True and rb_forced.get("force_active_rollback") is True
        assert len(rb_forced.get("forced_unsettled_episodes") or []) == 1
        conn_f2 = sqlite3.connect(str(db_path))
        conn_f2.execute("UPDATE episodes SET cashflow_settled=1 WHERE episode_id=?", (ep_phase.episode_id,))
        conn_f2.commit()
        conn_f2.close()

        # Fail-closed check: corrupt/unreadable SQLite also blocks cross-gen rollback unless forced
        rb_up2 = v22_deployer.cmd_install(pkg_v22, prefix, apply_units=True, no_systemd=True)
        assert rb_up2["ok"] is True
        saved_db_bytes = db_path.read_bytes()
        try:
            db_path.write_bytes(b"corrupt-sqlite-header")
            with pytest.raises(RuntimeError, match="UNSAFE_CROSS_GEN_ROLLBACK_DB_UNREADABLE"):
                v22_deployer.cmd_rollback(prefix, apply_units=True, no_systemd=True)
            rb_corrupt_forced = v22_deployer.cmd_rollback(
                prefix, to_release=rel_old["release_id"], apply_units=True, no_systemd=True, force_active_rollback=True
            )
            assert rb_corrupt_forced["ok"] is True and rb_corrupt_forced.get("force_active_rollback") is True
        finally:
            db_path.write_bytes(saved_db_bytes)

    # Old ExecutionStore still opens migrated DB cleanly after rollback
    old_st_after = old_store_mod.ExecutionStore(db_path)
    try:
        ep_back = old_st_after.get_latest_episode()
        assert ep_back is not None and ep_back.hand_id == "hand_v22_direct" and ep_back.cashflow_settled is True
        assert old_st_after.get_capital_auth().entry_armed is True
    finally:
        old_st_after.close()

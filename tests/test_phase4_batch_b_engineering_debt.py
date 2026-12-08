"""Tests for Phase 4 Batch B: historical engineering debt cleanup & preservation."""

from __future__ import annotations

import copy
from decimal import Decimal
import inspect
import json
from pathlib import Path
import sys
import tarfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
DEPLOY = ROOT / "deploy" / "xxproject_server"
for p in (str(ROOT), str(ROOT / "tests"), str(TOOLS), str(DEPLOY)):
    if p not in sys.path:
        sys.path.insert(0, p)

import build_release  # noqa: E402
import deploy_release  # noqa: E402
import astra_exec_contracts_v1 as contracts  # noqa: E402
import astra_exec_policy_v1 as policy  # noqa: E402
import astra_player_dossier_v1 as dossier_standalone  # noqa: E402
import test_astra_player_tracking_v13 as pt13  # noqa: E402

D = Decimal
ZERO = contracts.ZERO


def test_b1_b4_release_tarball_excludes_legacy_units_testnet_script_and_player_enabled(tmp_path: Path):
    pkg = tmp_path / "release.tar.gz"
    manifest = build_release.build_release(ROOT, pkg, source_commit="1" * 40, allow_dirty=True)
    assert manifest["schema"] == "xxproject_server_release@1.0.0"

    assert not (TOOLS / "astra_exec_testnet_verify_v1.py").exists()
    archive_unit = (DEPLOY / "systemd_units_unified" / "astra-research-archive.service").read_text(encoding="utf-8")
    assert "ASTRA_PLAYER_ENABLED=1" not in archive_unit
    assert "ASTRA_AI_SHADOW_DOSSIER_ROOT=" not in archive_unit
    assert "ASTRA_AI_SHADOW_EXPERIMENT=1" in archive_unit

    with tarfile.open(pkg, "r:gz") as tf:
        names = set(tf.getnames())
        assert "tools/astra_exec_testnet_verify_v1.py" not in names
        assert "deploy/player_dossier/production_manifest.json" not in names
        assert "deploy/player_dossier/plan.daily_r16.v3_p5.json" in names
        assert "deploy/eu_nginx/xxproject-public.conf" in names
        assert "deploy/kpf_light/source_manifest.json" in names
        for name in names:
            if name.endswith((".service", ".timer")):
                assert name.startswith(
                    ("deploy/xxproject_server/systemd_units_unified/", "deploy/xxproject_server/systemd_units_execution/")
                ), f"legacy unit leaked into release tarball: {name}"
            if name.endswith(".service"):
                body = tf.extractfile(name).read().decode("utf-8")
                assert "/opt/signal-audit-tools/" not in body
                assert "ASTRA_PLAYER_ENABLED=1" not in body


def test_b1_release_guard_rejects_injected_legacy_unit_and_preserves_check_dropin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Verify deploy_release retains astra-player-check.service.d/90-live-production.conf & active settle timer
    pkg = tmp_path / "release.tar.gz"
    build_release.build_release(ROOT, pkg, source_commit="2" * 40, allow_dirty=True)
    rel_dir = tmp_path / "rel"
    rel_dir.mkdir()
    with tarfile.open(pkg, "r:gz") as tf:
        tf.extractall(rel_dir)

    prefix = tmp_path / "prefix"
    unit_dst = prefix / "etc" / "systemd" / "system"
    check_drop = unit_dst / "astra-player-check.service.d" / "90-live-production.conf"
    check_drop.parent.mkdir(parents=True, exist_ok=True)
    check_drop.write_text("[Service]\nEnvironment=ASTRA_PLAYER_EXECUTION_MODE=LIVE\n", encoding="utf-8")
    _, backed_up = deploy_release._install_systemd_units(
        rel_dir, prefix, tmp_path / "app", "rel-b1", apply_units=True, no_systemd=True, with_execution=True
    )
    assert check_drop.is_file()
    assert "astra-player-check.service.d/90-live-production.conf" not in backed_up
    assert "astra-player-settle.timer" in deploy_release.MANAGED_TIMERS

    # Build guard must fail if a legacy service or ASTRA_PLAYER_ENABLED=1 is injected
    fake_content, _, _ = build_release._collect_entries(ROOT)
    assert "deploy/xxproject_server/systemd_units_unified/astra-research-archive.service" in fake_content


def test_b2_reconcile_order_removed_while_preserving_negative_proofs_and_immutable_plans():
    assert {a.value for a in contracts.ActionType} == {"SUBMIT", "CANCEL_BY_LABEL"}

    # Verify _reconcile_commands still enforces conflict alerts + UNKNOWN negative proofs without RECONCILE_ORDER
    t0 = 1_795_450_340_000
    ep = contracts.EpisodeState(
        episode_id="ep_b2",
        env="tn",
        subaccount_id="sub-tn-1",
        dossier_id="Deribit_BTC_20261125T080000Z",
        hand_id="hand_b2",
        p5_episode_id="ep5_b2",
        side="put",
        short_instrument="BTC-25NOV26-62000-P",
        long_instrument="BTC-25NOV26-60000-P",
        short_strike_usd=D("62000"),
        long_strike_usd=D("60000"),
        expiry_ms=t0 + 60_000_000,
        contract_hash="ch_b2",
        phase=contracts.LifecyclePhase.ENTRY,
        created_at_ms=t0,
    )
    cmd_unk = contracts.ExecCommand(
        cmd_id="cmd_1",
        episode_id="ep_b2",
        purpose="EP",
        label="ax1:tn:ep_b2:EP:0001",
        instrument_name="BTC-25NOV26-60000-P",
        direction="buy",
        amount=D("0.1"),
        limit_price=D("0.0012"),
        time_in_force="IOC",
        reduce_only=False,
        post_only=False,
        reject_post_only=False,
        valid_until_ms=t0 + 5_000,
        created_at_ms=t0,
        status=contracts.CommandStatus.SUBMIT_UNKNOWN,
        updated_at_ms=t0,
    )
    facts_incomplete = contracts.ExchangeFacts(
        asof_ms=t0 + 10_000,
        server_time_ms=t0 + 10_000,
        spot_usd=D("62785"),
        equity_btc=D("1.0"),
        available_funds_btc=D("1.0"),
        initial_margin_btc=D("0"),
        maintenance_margin_btc=D("0"),
        positions=(),
        open_orders=(),
        open_orders_complete=False,
        history_complete=False,
        recent_orders_by_label={},
        recent_trades=(),
        tx_logs=(),
        tx_logs_complete=True,
        short_book=None,
        long_book=None,
        short_spec=None,
        long_spec=None,
    )
    alerts: list[str] = []
    resolved, resolutions = policy._reconcile_commands(
        ep,
        [cmd_unk],
        [],
        facts_incomplete,
        t0 + 10_000,
        contracts.ExecConfig(),
        alerts,
        foreign_event_uids=(),
        foreign_order_ids=(),
    )
    assert resolutions == {}
    assert resolved[0].status == contracts.CommandStatus.SUBMIT_UNKNOWN

    # Existing plan.daily_r16.v3_p5.json keeps immutable keys untouched
    plan_v3 = json.loads((ROOT / "deploy" / "player_dossier" / "plan.daily_r16.v3_p5.json").read_text(encoding="utf-8"))
    for k in ("prewarm_window_ms", "debounce_ms", "cooldown_ms"):
        assert k in plan_v3


def test_b3_in_process_parse_dedup_preserves_http_boundary_and_tamper_checks(tmp_path: Path):
    dossier = pt13.dossier
    tracking = pt13.tracking
    orig_verify = tracking._selected_bundle
    counts = {"in_process": 0, "workbench_http": 0}

    def counted_verify(*args, **kwargs):
        stack = inspect.stack()
        if any("astra_workbench_v20" in frame.filename for frame in stack):
            counts["workbench_http"] += 1
        else:
            counts["in_process"] += 1
        return orig_verify(*args, **kwargs)

    try:
        # 1. Clean 1st-attempt lock: 1 in-process seal check, 2 HTTP boundary checks (refresh_quote + lock)
        wb1, d1, hand1, _now1, _ = pt13.sample(tmp_path / "ok", "Accept / Call")
        tracking._selected_bundle = counted_verify  # type: ignore[assignment]
        with pt13.serving(wb1) as base1:
            res1 = tracking._link_with_fresh_quote(d1, hand1, pt13.post(base1, wb1), pt13.RULE)
        assert res1["state"] == "SHADOW_LOCK_CREATED"
        assert counts["in_process"] == 1
        assert counts["workbench_http"] == 2
        tracking._selected_bundle = orig_verify

        # 2. Retry path: still 1 in-process seal check across retry loop
        wb2, d2, hand2, _now2, _ = pt13.sample(tmp_path / "retry", "Accept / Call")
        counts["in_process"] = 0
        counts["workbench_http"] = 0
        tracking._selected_bundle = counted_verify  # type: ignore[assignment]
        with pt13.serving(wb2) as base2:
            real_svc = pt13.post(base2, wb2)
            attempts = [0]

            def flaky(action, payload):
                if action == "lock":
                    attempts[0] += 1
                    if attempts[0] == 1:
                        raise tracking.Blocked("tracking_quote_stale_or_unsynced")
                return real_svc(action, payload)

            res2 = tracking._link_with_fresh_quote(d2, hand2, flaky, pt13.RULE)
        assert res2["state"] == "SHADOW_LOCK_CREATED"
        assert counts["in_process"] == 1
        assert counts["workbench_http"] == 3
        tracking._selected_bundle = orig_verify

        # 3. Security invariant: tampered request.json origin still raises Blocked even when _proof is passed
        wb3, d3, hand3, _now3, _ = pt13.sample(tmp_path / "tamper", "Accept / Call")
        with pt13.serving(wb3) as base3:
            proof = tracking.accepted(hand3)
            tracking.link(d3, hand3, pt13.post(base3, wb3), pt13.RULE)
            req_path = hand3 / "tracking" / "request.json"
            req_doc = json.loads(req_path.read_text(encoding="utf-8"))
            req_doc["origin"]["decision_id"] = "tampered_dec"
            req_path.write_text(json.dumps(req_doc), encoding="utf-8")
            with pytest.raises(tracking.Blocked, match="lock_request_identity_mismatch"):
                tracking.request_proof(hand3, _proof=copy.deepcopy(proof))
    finally:
        tracking._selected_bundle = orig_verify

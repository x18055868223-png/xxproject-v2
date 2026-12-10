from __future__ import annotations

import datetime as dt
import json
import math
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest

from tools import astra_deal_runner_v1 as deal_runner
from tools import astra_exec_contracts_v1 as contracts
from tools import astra_exec_policy_v1 as policy
from tools import astra_exec_store_v1 as store
from tools import astra_execution_coordinator_v1 as coord_mod
from tools import astra_market_snapshot_v1 as market_snap
from tools import astra_player_condition_v1 as player_condition
from tests import test_astra_exec_p2_integration as p2
from tests import test_p5_exec_unified_joint as joint
from tests import test_runtime_fault_isolation as rfi
from tests import test_v22_inprocess_m1 as m1t
from tests.test_v22_direct_admission import _build_direct_sealed_hand

MINUTE = 60_000
HOUR = 3_600_000


def _make_1m_chart_for_target_rv(
    slot_ms: int,
    *,
    target_rv_pct: float,
    spot_usd: float = 50_000.0,
    drop_indices: set[int] | None = None,
) -> dict[str, Any]:
    """Generate 241 consecutive finalized 1m bars in [slot_ms - 4h, slot_ms] matching exact target_rv_pct."""
    anchor_ms = (slot_ms // MINUTE) * MINUTE
    # 100 * sqrt(240 * r^2 * 365 * 6) = target_rv_pct
    step_r = (target_rv_pct / 100.0) / math.sqrt(240.0 * 365.0 * 6.0)
    first_bar = anchor_ms - 241 * MINUTE
    ticks: list[int] = []
    closes: list[float] = []
    px = float(spot_usd)
    for i in range(241):
        if i > 0:
            px = px * math.exp(step_r if i % 2 == 1 else -step_r)
        if drop_indices and i in drop_indices:
            continue
        ticks.append(first_bar + i * MINUTE)
        closes.append(px)
    return {"status": "ok", "ticks": ticks, "close": closes}


def _make_dvol_payload(slot_ms: int, dvol_pct: float, *, count: int = 10) -> dict[str, Any]:
    anchor_ms = (slot_ms // MINUTE) * MINUTE
    rows = [
        [anchor_ms - (count - i) * MINUTE, dvol_pct, dvol_pct + 0.1, dvol_pct - 0.1, dvol_pct]
        for i in range(count)
    ]
    return {"data": rows, "continuation": None}


def test_tp_disabled_default_entry_cancels_legacy_tp_and_settles_naturally(tmp_path: Path) -> None:
    default_cfg = contracts.ExecConfig()
    assert default_cfg.tp_enabled is False
    assert default_cfg.tp_profit_capture_ratio == D("0.85")
    assert default_cfg.m1_expiry_silence_ms == 3_600_000

    # 1. Default ExecConfig(): entry closes cleanly with TP_DISABLED, zero TP orders, settles naturally at expiry.
    short_i, long_i = "BTC-25NOV26-62000-P", "BTC-25NOV26-60000-P"
    venue = p2._setup_venue()
    db_path = tmp_path / "tp_off.sqlite"
    dos_root = tmp_path / "p5_root"
    dos_root.mkdir(parents=True, exist_ok=True)
    p2._build_p5_dossier(dos_root, decided_at_ms=venue.server_time_ms - 5_000)
    st = store.ExecutionStore(db_path)
    adp = p2.SimExchangeAdapter(venue)
    coord = coord_mod.ExecutionCoordinator(
        mode="TESTNET",
        env_tag="tn",
        subaccount_id="sub-tn-1",
        store=st,
        adapter=adp,
        status_path=tmp_path / "public_status.json",
        dossier_root=dos_root,
        config=contracts.ExecConfig(initial_qty_btc=D("0.1"), max_entry_slice_btc=D("0.1")),
    )
    try:
        coord.startup_init(now_ms=venue.server_time_ms)
        coord.handle_capital_policy(
            {"entry_armed": True, "budget_cap_btc": "0.50", "max_qty_btc": "0.1", "operator": "test"},
            now_ms=venue.server_time_ms,
            run_tick_after=False,
        )
        p2._drive(coord, venue, short_i, long_i, n=4, dt_ms=50)
        ep = st.get_latest_episode()
        assert ep is not None
        assert ep.entry_closed is True
        assert ep.phase == contracts.LifecyclePhase.TP_MANAGED
        assert ep.tp_substate == "TP_DISABLED"
        assert ep.tp_target_capture_ratio is None
        assert not any(c.purpose == "TP" for c in st.get_commands(ep.episode_id))
        assert "TP_UNATTAINABLE_ALERT" not in ep.alerts

        # 2. Legacy in-flight OPEN TP order under tp_enabled=False is actively cancelled with reason="TP_DISABLED".
        now_ms = venue.server_time_ms
        legacy_tp = contracts.ExecCommand(
            cmd_id="cmd_legacy_tp",
            episode_id=ep.episode_id,
            purpose="TP",
            label="legacy_tp_1",
            instrument_name=short_i,
            direction="buy",
            amount=D("0.1"),
            limit_price=D("0.0010"),
            time_in_force="GTC",
            reduce_only=True,
            post_only=False,
            reject_post_only=False,
            valid_until_ms=ep.expiry_ms,
            created_at_ms=now_ms - 5_000,
            status=contracts.CommandStatus.OPEN,
            venue_order_id="ord_legacy_tp",
        )
        facts = coord._last_facts
        assert facts is not None
        step = policy.evaluate_step(
            ep,
            st.get_capital_auth(),
            st.get_commands(ep.episode_id) + [legacy_tp],
            st.get_venue_events(ep.episode_id),
            facts,
            now_ms=now_ms,
            config=coord.config,
            p5_contract=None,
        )
        assert step.episode_patch.tp_substate == "TP_DISABLED"
        assert step.episode_patch.tp_target_capture_ratio is None
        cancel_acts = [a for a in step.actions if a.action_type == contracts.ActionType.CANCEL_BY_LABEL]
        assert len(cancel_acts) == 1 and cancel_acts[0].target_cmd_id == "cmd_legacy_tp" and cancel_acts[0].reason == "TP_DISABLED"
        assert not any(a.purpose == "TP" for a in step.actions)

        # 3. Natural expiry settlement with zero TP fills closes cleanly.
        venue.set_server_time(ep.expiry_ms + 1_000)
        venue.expire_at_settlement(D("65000"))
        p2._drive(coord, venue, short_i, long_i, n=4, dt_ms=100)
        ep_done = st.get_episode(ep.episode_id)
        assert ep_done is not None
        assert ep_done.cashflow_settled is True
        assert ep_done.terminal_outcome == "EXPIRY_SETTLED"
        ledger = st.rebuild_episode_ledger(ep.episode_id)
        assert coord_mod.derive_actual_exit_reason(ep_done, ledger) == "NATURAL_EXPIRY_SETTLED"
    finally:
        st.close()

    # 4. Explicit opt-in tp_enabled=True still submits resting 85% GTC TP order.
    venue_on = p2._setup_venue()
    st_on, _adp_on, coord_on, dos_on = p2._new_coord(tmp_path / "tp_on", venue_on, budget_cap_btc="0.20", max_qty_btc="0.1")
    try:
        p2._build_p5_dossier(dos_on, decided_at_ms=venue_on.server_time_ms - 5_000)
        p2._drive(coord_on, venue_on, short_i, long_i, n=4, dt_ms=50)
        ep_on = st_on.get_latest_episode()
        assert ep_on is not None
        assert any(c.purpose == "TP" and c.status == contracts.CommandStatus.OPEN for c in st_on.get_commands(ep_on.episode_id))
    finally:
        st_on.close()


def test_vol_regime_gate_formula_boundaries_scale_guard_and_missing_evidence() -> None:
    slot_ms = int(dt.datetime(2026, 12, 11, 16, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
    now_ms = slot_ms + 60_000

    # Exact formula check + default 1.149 pass vs 1.150 block (plus explicit threshold=1.40 compat)
    chart_pass = _make_1m_chart_for_target_rv(slot_ms, target_rv_pct=50.0 * 1.149)
    rv_pass, win_pass, err_pass = market_snap.compute_rv_4h_from_1m_chart(chart_pass, slot_ms=slot_ms, now_ms=now_ms)
    assert err_pass is None and rv_pass is not None and win_pass is not None
    assert abs(rv_pass - 57.45) < 0.01
    assert win_pass["returns_count"] == 240 and win_pass["closes_count"] == 241
    assert win_pass["missing_bars"] == 0 and win_pass["annualization_factor"] == 2190.0
    assert win_pass["start_ms"] == slot_ms - 4 * HOUR and win_pass["end_ms"] == slot_ms
    g_pass = market_snap.evaluate_vol_regime_ratio(rv_4h_pct=rv_pass, dvol_pct=50.0, rv_4h_window=win_pass, slot_ms=slot_ms)
    assert g_pass["status"] == "ok" and g_pass["rv_4h_dvol_ratio"] < 1.15

    chart_blk = _make_1m_chart_for_target_rv(slot_ms, target_rv_pct=50.0 * 1.150)
    rv_blk, win_blk, err_blk = market_snap.compute_rv_4h_from_1m_chart(chart_blk, slot_ms=slot_ms, now_ms=now_ms)
    assert err_blk is None and rv_blk is not None
    assert abs(rv_blk - 57.5) < 0.01
    g_blk = market_snap.evaluate_vol_regime_ratio(rv_4h_pct=rv_blk, dvol_pct=50.0, rv_4h_window=win_blk, slot_ms=slot_ms)
    assert g_blk["status"] == "blocked_vol_regime" and g_blk["reason"] == "HAND_NOT_DEALT_VOL_REGIME"
    # Explicit threshold override (1.40) stays backward-compatible
    g_override_ok = market_snap.evaluate_vol_regime_ratio(
        rv_4h_pct=rv_blk, dvol_pct=50.0, rv_4h_window=win_blk, slot_ms=slot_ms, threshold=1.40
    )
    assert g_override_ok["status"] == "ok" and g_override_ok["threshold"] == 1.40

    # 100x dimension / unit anti-mismatch guards (never pass, never mislabel as VOL_REGIME)
    g_dec_dvol = market_snap.evaluate_vol_regime_ratio(rv_4h_pct=75.0, dvol_pct=0.523)
    assert g_dec_dvol["status"] == "transient" and g_dec_dvol["reason"] == "dvol_scale_invalid_expected_pct"
    g_dec_rv = market_snap.evaluate_vol_regime_ratio(rv_4h_pct=0.75, dvol_pct=52.3)
    assert g_dec_rv["status"] == "transient" and g_dec_rv["reason"] == "rv_4h_scale_invalid_expected_pct"
    g_flat_rv = market_snap.evaluate_vol_regime_ratio(rv_4h_pct=0.0, dvol_pct=52.3)
    assert g_flat_rv["status"] == "transient" and g_flat_rv["reason"] == "rv_4h_scale_invalid_expected_pct"
    g_unit = market_snap.evaluate_vol_regime_ratio(rv_4h_pct=75.0, dvol_pct=52.3, rv_4h_unit="decimal")
    assert g_unit["status"] == "transient" and g_unit["reason"] == "vol_unit_mismatch_expected_pct"

    # Minor 1-5 missing 1m bars compute RV_4h & ratio cleanly (no unnecessary DATA_BLOCKED)
    chart_gap1 = _make_1m_chart_for_target_rv(slot_ms, target_rv_pct=40.0, drop_indices={120})
    rv_g1, win_g1, err_g1 = market_snap.compute_rv_4h_from_1m_chart(chart_gap1, slot_ms=slot_ms, now_ms=now_ms)
    assert err_g1 is None and rv_g1 is not None and win_g1 is not None
    assert win_g1["closes_count"] == 240 and win_g1["missing_bars"] == 1
    g_g1 = market_snap.evaluate_vol_regime_ratio(rv_4h_pct=rv_g1, dvol_pct=50.0, rv_4h_window=win_g1, slot_ms=slot_ms)
    assert g_g1["status"] == "ok" and g_g1["rv_4h_dvol_ratio"] is not None

    chart_gap5 = _make_1m_chart_for_target_rv(slot_ms, target_rv_pct=50.0, drop_indices={5, 50, 100, 150, 220})
    rv_g5, win_g5, err_g5 = market_snap.compute_rv_4h_from_1m_chart(chart_gap5, slot_ms=slot_ms, now_ms=now_ms)
    assert err_g5 is None and rv_g5 is not None and win_g5 is not None
    assert win_g5["closes_count"] == 236 and win_g5["missing_bars"] == 5
    g_g5 = market_snap.evaluate_vol_regime_ratio(rv_4h_pct=rv_g5, dvol_pct=50.0, rv_4h_window=win_g5, slot_ms=slot_ms)
    assert g_g5["status"] == "ok" and g_g5["rv_4h_dvol_ratio"] is not None

    # Severe shortage (< 200 bars), empty chart, unfinalized window, or missing DVOL -> transient/DATA_BLOCKED
    chart_severe = _make_1m_chart_for_target_rv(slot_ms, target_rv_pct=40.0, drop_indices=set(range(10, 55)))
    rv_s, _, err_s = market_snap.compute_rv_4h_from_1m_chart(chart_severe, slot_ms=slot_ms, now_ms=now_ms)
    assert rv_s is None and err_s is not None and "insufficient" in err_s
    rv_empty, _, err_empty = market_snap.compute_rv_4h_from_1m_chart({"status": "ok", "ticks": [], "close": []}, slot_ms=slot_ms, now_ms=now_ms)
    assert rv_empty is None and err_empty is not None and "insufficient" in err_empty
    rv_u, _, err_u = market_snap.compute_rv_4h_from_1m_chart(chart_pass, slot_ms=slot_ms, now_ms=slot_ms - 1_000)
    assert rv_u is None and err_u == "rv_4h_window_not_finalized"
    dv_m, _, err_dv = market_snap.extract_dvol_pct_at_slot({"data": []}, slot_ms=slot_ms, now_ms=now_ms)
    assert dv_m is None and err_dv == "dvol_data_empty"


def test_deal_runner_vol_gate_1601_latch_blocks_1606_and_zero_residue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Non-event date: 2026-12-11 16:00 UTC -> expiry 2026-12-12 08:00 UTC
    slot_ms = int(dt.datetime(2026, 12, 11, 16, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
    expiry_ms = slot_ms + 16 * HOUR
    t_1601 = slot_ms + 60_000
    t_1606 = slot_ms + 6 * MINUTE
    fake_now = [t_1601]
    monkeypatch.setattr(deal_runner.time, "time", lambda: fake_now[0] / 1000.0)

    plan_file = rfi._write_plan_for_slot(tmp_path, "plan_vol.json", slot_ms, expiry_offset_ms=expiry_ms - slot_ms)
    fx = rfi._live_deribit_fixture(expiry_ms, t_1601, include_call=True, spot_usd=62_000.0)
    state: dict[str, Any] = {
        **fx,
        "spot_usd": 62_000.0,
        "book_ts_ms": t_1601 - 1_000,
        "tv_chart_1m": _make_1m_chart_for_target_rv(slot_ms, target_rv_pct=77.0, spot_usd=62_000.0),
        "dvol_data": _make_dvol_payload(slot_ms, 50.0),  # ratio = 1.54 >= 1.40
    }

    with rfi._full_deribit_http_server(state) as d_url:
        monkeypatch.setenv("ASTRA_DERIBIT_PUBLIC_URL", d_url)
        dos_root = tmp_path / "dos_vol"
        cd_file = tmp_path / "cd_vol.json"
        with rfi._responses_server(lambda body: rfi._script(body, side="put", rule="new_entry")) as (ep_url, posted):
            monkeypatch.setenv("LLM_API_KEY", "test-key")
            monkeypatch.setenv("LLM_BASE_URL", ep_url)
            monkeypatch.setenv("LLM_MODEL", "gpt-test")

            # 16:01 UTC: ratio 1.54 >= 1.40 -> HAND_NOT_DEALT_VOL_REGIME, latches receipt, zero hand dir, zero LLM call
            rc1 = deal_runner.main([
                "--root", str(dos_root),
                "--archive", str(tmp_path / "no_arch"),
                "--snapshots-jsonl", str(tmp_path / "no_snap.jsonl"),
                "--current-map-path", str(tmp_path / "no_map.json"),
                "--cooldown-file", str(cd_file),
                "--cognitive-spec", str(rfi.OFFICIAL_COG_SPEC),
                "--plan", str(plan_file),
            ])
            assert rc1 == 0
            out1 = json.loads(capsys.readouterr().out.strip())
            assert len(out1["results"]) == 1
            r1 = out1["results"][0]
            assert r1["status"] == "HAND_NOT_DEALT_VOL_REGIME"
            assert r1["latched"] is False
            assert r1["vol_regime_gate"]["rv_4h_dvol_ratio"] >= 1.40
            assert len(posted) == 0
            assert not (dos_root / "dossiers").exists()
            latch_files = list((dos_root / "vol_regime_skips").glob("*.json"))
            assert len(latch_files) == 1

            # 16:06 UTC: even if server now serves low RV (0.60x) OR breaks, latch short-circuits with 0 LLM & 0 hand dir
            fake_now[0] = t_1606
            state["tv_chart_1m"] = _make_1m_chart_for_target_rv(slot_ms, target_rv_pct=30.0, spot_usd=62_000.0)
            state["book_ts_ms"] = t_1606 - 1_000
            rc2 = deal_runner.main([
                "--root", str(dos_root),
                "--archive", str(tmp_path / "no_arch"),
                "--snapshots-jsonl", str(tmp_path / "no_snap.jsonl"),
                "--current-map-path", str(tmp_path / "no_map.json"),
                "--cooldown-file", str(cd_file),
                "--cognitive-spec", str(rfi.OFFICIAL_COG_SPEC),
                "--plan", str(plan_file),
            ])
            assert rc2 == 0
            out2 = json.loads(capsys.readouterr().out.strip())
            r2 = out2["results"][0]
            assert r2["status"] == "HAND_NOT_DEALT_VOL_REGIME"
            assert r2["latched"] is True
            assert len(posted) == 0
            assert not (dos_root / "dossiers").exists()

            # Separate root: missing DVOL -> DATA_BLOCKED (no latch, retryable), then recovery deals & records audit snapshot
            dos_rec = tmp_path / "dos_recover"
            saved_dvol = state.pop("dvol_data")
            rc3 = deal_runner.main([
                "--root", str(dos_rec),
                "--archive", str(tmp_path / "no_arch"),
                "--snapshots-jsonl", str(tmp_path / "no_snap.jsonl"),
                "--current-map-path", str(tmp_path / "no_map.json"),
                "--cooldown-file", str(cd_file),
                "--cognitive-spec", str(rfi.OFFICIAL_COG_SPEC),
                "--plan", str(plan_file),
            ])
            assert rc3 == 0
            out3 = json.loads(capsys.readouterr().out.strip())
            assert out3["results"][0]["status"] == "DATA_BLOCKED"
            assert len(posted) == 0
            assert not (dos_rec / "vol_regime_skips").exists()
            assert not (dos_rec / "dossiers").exists()

            # Restore DVOL (ratio = 30 / 50 = 0.60 < 1.40) -> deals cleanly and persists vol_regime_gate in source.json
            state["dvol_data"] = saved_dvol
            rc4 = deal_runner.main([
                "--root", str(dos_rec),
                "--archive", str(tmp_path / "no_arch"),
                "--snapshots-jsonl", str(tmp_path / "no_snap.jsonl"),
                "--current-map-path", str(tmp_path / "no_map.json"),
                "--cooldown-file", str(cd_file),
                "--cognitive-spec", str(rfi.OFFICIAL_COG_SPEC),
                "--plan", str(plan_file),
            ])
            assert rc4 == 0
            assert len(posted) == 1
            src_files = list((dos_rec / "dossiers").glob("Deribit_BTC_*/hands/hand_*/evidence/source.json"))
            assert len(src_files) == 1
            src_doc = json.loads(src_files[0].read_text(encoding="utf-8"))
            assert src_doc["vol_regime_gate"]["status"] == "ok"
            assert src_doc["vol_regime_gate"]["rv_4h_dvol_ratio"] < 1.40
            assert src_doc["vol_regime_gate"]["rv_4h_window"]["returns_count"] == 240


def test_m1_60m_pre_expiry_silence_vs_0655_trigger_and_naked_short_iron_law(tmp_path: Path) -> None:
    short_i, long_i = "BTC-TEST-58000-P", "BTC-TEST-56000-P"
    expiry_ms = int(dt.datetime(2026, 12, 12, 8, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
    cutoff_ms = expiry_ms - 3_600_000  # 07:00 UTC
    entry_ms = expiry_ms - 72 * MINUTE  # 06:48 UTC -> first_at = 06:49, cps = 06:49, 06:54, 06:59 (< 07:00)
    contract_spec = {
        "side": "put",
        "short_instrument": short_i,
        "long_instrument": long_i,
        "short_strike_usd": 58_000,
        "long_strike_usd": 56_000,
        "expiry_ms": expiry_ms,
    }

    # A) Pre-cutoff breach (06:54 UTC) STILL triggers M1_MECHANICAL
    venue_a = joint._new_venue_from_p5_contract(contract_spec, now_ms=entry_ms, spot_usd=62_000)
    dos_a = tmp_path / "dos_a"
    _build_direct_sealed_hand(
        dos_a,
        dossier_id="Deribit_BTC_M1_PRE",
        hand_id="hand_pre",
        side="put",
        short_inst=short_i,
        long_inst=long_i,
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        decided_at_ms=entry_ms - 5_000,
        spot_usd=62_000,
    )
    st_a, adp_a, coord_a = m1t._new_m1_coord(tmp_path / "exec_a", venue_a, dos_a)
    try:
        p2._drive(coord_a, venue_a, short_i, long_i, n=4, dt_ms=50)
        ep_a = st_a.get_latest_episode()
        assert ep_a is not None and ep_a.m1_entry_at_ms is not None
        first_cp = (ep_a.m1_entry_at_ms // MINUTE + 1) * MINUTE
        cp_pre = first_cp + 5 * MINUTE  # 06:54 UTC < 07:00 UTC
        assert cp_pre < cutoff_ms
        adp_a.chart_points = [
            (ts, D("57500") if ts == cp_pre else D("62000"))
            for ts in range(first_cp, cp_pre + MINUTE, MINUTE)
        ]
        t_check = cp_pre + 130_000  # finalized
        venue_a.server_time_ms = t_check
        p2._refresh_books(venue_a, short_i, long_i)
        m1t._step_m1_sync(coord_a, ep_a.episode_id, t_check)
        ep_after = st_a.get_episode(ep_a.episode_id)
        assert ep_after is not None and ep_after.m1_triggered_at_ms == cp_pre
    finally:
        st_a.close()

    # B) Inside 07:00-08:00 UTC silence window: breach does NOT trigger M1, clears uncheckable, records m1_expiry_silence,
    #    AND NAKED_SHORT_BREACH (RX) still fires immediately!
    venue_b = joint._new_venue_from_p5_contract(contract_spec, now_ms=entry_ms, spot_usd=62_000)
    dos_b = tmp_path / "dos_b"
    _build_direct_sealed_hand(
        dos_b,
        dossier_id="Deribit_BTC_M1_SILENCE",
        hand_id="hand_silence",
        side="put",
        short_inst=short_i,
        long_inst=long_i,
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        decided_at_ms=entry_ms - 5_000,
        spot_usd=62_000,
    )
    (tmp_path / "exec_b").mkdir(parents=True, exist_ok=True)
    st_b = store.ExecutionStore(tmp_path / "exec_b" / "exec.sqlite")
    adp_b = m1t._ChartMockAdapter(venue_b)
    coord_b = coord_mod.ExecutionCoordinator(
        mode="TESTNET",
        env_tag="tn",
        subaccount_id="sub-tn-1",
        store=st_b,
        adapter=adp_b,
        status_path=tmp_path / "exec_b" / "public_status.json",
        dossier_root=dos_b,
        config=contracts.ExecConfig(initial_qty_btc=D("0.1"), max_entry_slice_btc=D("0.1")),  # default tp_enabled=False, m1_expiry_silence_ms=3_600_000
    )
    try:
        coord_b.startup_init(now_ms=venue_b.server_time_ms)
        coord_b.handle_capital_policy(
            {"entry_armed": True, "budget_cap_btc": "0.50", "max_qty_btc": "0.1", "operator": "test"},
            now_ms=venue_b.server_time_ms,
            run_tick_after=False,
        )
        p2._drive(coord_b, venue_b, short_i, long_i, n=4, dt_ms=50)
        ep_b = st_b.get_latest_episode()
        assert ep_b is not None and ep_b.m1_entry_at_ms is not None
        first_cp = (ep_b.m1_entry_at_ms // MINUTE + 1) * MINUTE
        last_pre_cp = first_cp + 10 * MINUTE  # 06:59 UTC < 07:00 UTC
        assert last_pre_cp < cutoff_ms and (last_pre_cp + 5 * MINUTE) >= cutoff_ms

        # Seed safe bars up to 06:59 UTC, then severe breach during 07:00-07:30 UTC
        pts_mix = [
            (ts, D("55000") if ts >= cutoff_ms else D("62000"))
            for ts in range(first_cp, cutoff_ms + 30 * MINUTE, MINUTE)
        ]
        adp_b.chart_points = list(pts_mix)

        # Seed a prior persistent M1_UNCHECKABLE state to prove silence clears it cleanly
        st_b.save_m1_uncheckable_state(ep_b.episode_id, {
            "since_ms": first_cp, "last_at_ms": first_cp + 10_000, "consecutive_failures": 5,
            "persistent": True, "gap_kind": "index_chart_data_unavailable", "reason": "tmp",
            "due_checkpoints": [last_pre_cp],
        })

        # At 07:03 UTC (past cutoff, and 06:59 UTC bar is finalized): 06:59 resolves not_triggered, then enters m1_expiry_silence!
        t_0703 = cutoff_ms + 3 * MINUTE
        venue_b.server_time_ms = t_0703
        p2._refresh_books(venue_b, short_i, long_i)
        m1t._step_m1_sync(coord_b, ep_b.episode_id, t_0703)
        ep_s1 = st_b.get_episode(ep_b.episode_id)
        assert ep_s1 is not None and ep_s1.m1_triggered_at_ms is None
        assert ep_s1.m1_last_checked_at_ms == last_pre_cp
        calls_after_cutoff = adp_b.chart_calls

        # At 07:20 UTC with spot deep ITM (55_000 < 58_000): zero extra chart fetches, zero M1 trigger, status=INACTIVE, stopped_reason=m1_expiry_silence
        t_0720 = cutoff_ms + 20 * MINUTE
        venue_b.server_time_ms = t_0720
        p2._refresh_books(venue_b, short_i, long_i)
        pub = coord_b.run_tick(now_ms=t_0720)
        assert adp_b.chart_calls == calls_after_cutoff
        ep_s2 = st_b.get_episode(ep_b.episode_id)
        assert ep_s2 is not None and ep_s2.m1_triggered_at_ms is None and ep_s2.exit_latched is False
        act_pub = pub["active_episode"]
        assert act_pub["m1_status"]["health"] == "INACTIVE", f"got m1_status={act_pub['m1_status']!r} grid_log={coord_b._get_m1_grid_log(ep_b.episode_id)!r}"
        assert act_pub["m1_status"]["grid_stats"]["stopped_reason"] == "m1_expiry_silence"
        assert act_pub["m1_status"]["grid_stats"]["uncheckable"] == 0
        assert not any(str(a).startswith("M1_DATA_GAP_UNCHECKABLE:") for a in act_pub["alerts"])
        hist_file = tmp_path / "exec_b" / "m1_history" / f"{ep_b.episode_id}.json"
        assert hist_file.is_file()
        assert json.loads(hist_file.read_text(encoding="utf-8"))["grid_stats"]["stopped_reason"] == "m1_expiry_silence"

        # Offline attribution parity: player_condition refuses to trigger in [07:00, 08:00)
        rec_off = {
            "contract": {
                "venue": "Deribit", "underlying": "BTC", "settlement_currency": "BTC", "quantity_btc": "0.1",
                "side": "put", "short_instrument": short_i, "long_instrument": long_i,
                "short_strike_usd": 58_000.0, "long_strike_usd": 56_000.0, "expiry_ms": expiry_ms,
            },
            "entry_at_ms": ep_b.m1_entry_at_ms,
            "entry_index_usd": 62_000.0,
            "historical_facts": "-",
            "accepted_conditions": "-",
            "invalidation": "new_entry",
            "invalidation_meaning": player_condition.RULES["new_entry"],
            "check_clock": {"first_at_ms": first_cp, "interval_ms": 5 * MINUTE},
            "sampling": player_condition.SAMPLING,
        }
        off_res = player_condition.check_condition_record(
            rec_off,
            {"index_name": "btc_usd", "expiry_ms": expiry_ms, "points": [(ts, float(px)) for ts, px in pts_mix]},
            cutoff_ms + 10 * MINUTE,
        )
        assert off_res["status"] == "not_triggered" and off_res.get("stopped_reason") == "m1_expiry_silence"

        # Iron Law: Naked-Short Breach inside 07:00-08:00 UTC STILL latches NAKED_SHORT_BREACH & fires RX immediately!
        venue_b.force_external_position(short_i, D("-0.2"))
        p2._drive(coord_b, venue_b, short_i, long_i, n=2, dt_ms=100)
        ep_naked = st_b.get_episode(ep_b.episode_id)
        assert ep_naked is not None
        assert ep_naked.exit_latched is True
        assert ep_naked.exit_latch_reason == "NAKED_SHORT_BREACH"
        assert any(c.purpose == "RX" for c in st_b.get_commands(ep_b.episode_id))
    finally:
        st_b.close()

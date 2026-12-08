"""Tests for Phase 4 Batch A: runtime debt convergence (A1-A4 + lossless hand rejects)."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
DEPLOY = ROOT / "deploy" / "xxproject_server"
for p in (str(ROOT), str(ROOT / "tests"), str(TOOLS), str(DEPLOY)):
    if p not in sys.path:
        sys.path.insert(0, p)

import deploy_release  # noqa: E402
import astra_exec_contracts_v1 as contracts  # noqa: E402
import astra_exec_store_v1 as store_mod  # noqa: E402
import astra_execution_coordinator_v1 as coord_mod  # noqa: E402
import astra_player_tracking_v13 as tracking_mod  # noqa: E402
import astra_workbench_v20 as wb_mod  # noqa: E402
import xxproject_server_health_v1 as health_mod  # noqa: E402
import test_astra_exec_p2_integration as p2  # noqa: E402

D = Decimal
ZERO = contracts.ZERO


def _seed_settled_episode(
    st: store_mod.ExecutionStore,
    idx: int,
    *,
    base_t0: int,
    omit_ep_tx: bool = False,
) -> str:
    ts = base_t0 - (250 - idx) * 86_400_000
    ep_id = f"ep_p4_{idx:04d}"
    ep = contracts.EpisodeState(
        episode_id=ep_id,
        env="tn",
        subaccount_id="sub-tn-1",
        dossier_id="Deribit_BTC_20260101T080000Z",
        hand_id=f"hand_{idx:024x}",
        p5_episode_id=f"episode_{idx:024x}",
        side="put",
        short_instrument="BTC-25NOV26-62000-P",
        long_instrument="BTC-25NOV26-60000-P",
        short_strike_usd=D("62000"),
        long_strike_usd=D("60000"),
        expiry_ms=ts + 50_000_000,
        contract_hash=f"ch_{idx:04d}",
        phase=contracts.LifecyclePhase.ENTRY,
        created_at_ms=ts,
        decision_id=f"dec_{idx:04d}",
        decision_sha256=f"dsha_{idx:04d}",
        auth_epoch=1,
        target_qty_btc=D("0.1"),
        min_net_credit_per_btc=D("0.0008"),
        max_zero_rec_ep_outlay_btc=D("0.0006"),
        effective_budget_at_entry_btc=D("0.05"),
        margin_model_at_entry="PM",
        decided_at_ms=ts - 10_000,
        link_recorded_at_ms=ts - 5_000,
    )
    st.create_episode(ep)
    st.ingest_order_trades(
        ep,
        [
            contracts.VenueTrade(
                trade_id=f"tr_ep_{idx:04d}",
                order_id=f"ord_ep_{idx:04d}",
                label=contracts.make_order_label("tn", ep_id, "EP", 1),
                instrument_name=ep.long_instrument,
                direction="buy",
                amount=D("0.1"),
                price=D("0.0010"),
                fee=D("0.000003"),
                fee_currency="BTC",
                timestamp_ms=ts + 100,
                liquidity="T",
            ),
            contracts.VenueTrade(
                trade_id=f"tr_lx_{idx:04d}",
                order_id=f"ord_lx_{idx:04d}",
                label=contracts.make_order_label("tn", ep_id, "LX", 2),
                instrument_name=ep.long_instrument,
                direction="sell",
                amount=D("0.1"),
                price=D("0.0010"),
                fee=D("0.000003"),
                fee_currency="BTC",
                timestamp_ms=ts + 150,
                liquidity="T",
            ),
        ],
        subaccount_id="sub-tn-1",
        now_ms=ts + 150,
    )
    tx_rows = [
        contracts.TxLogEntry(
            id=f"tx_lx_{idx:04d}",
            type="trade",
            instrument_name=ep.long_instrument,
            timestamp_ms=ts + 160,
            amount=D("0.1"),
            price=D("0.0010"),
            cashflow=D("0.0001"),
            change=D("0.000097"),
            commission=D("0.000003"),
            currency="BTC",
            trade_id=f"tr_lx_{idx:04d}",
            order_id=f"ord_lx_{idx:04d}",
        )
    ]
    if not omit_ep_tx:
        tx_rows.append(
            contracts.TxLogEntry(
                id=f"tx_ep_{idx:04d}",
                type="trade",
                instrument_name=ep.long_instrument,
                timestamp_ms=ts + 110,
                amount=D("0.1"),
                price=D("0.0010"),
                cashflow=D("-0.0001"),
                change=D("-0.000103"),
                commission=D("0.000003"),
                currency="BTC",
                trade_id=f"tr_ep_{idx:04d}",
                order_id=f"ord_ep_{idx:04d}",
            )
        )
    facts = contracts.ExchangeFacts(
        asof_ms=ts + 200,
        server_time_ms=ts + 200,
        spot_usd=D("62785"),
        equity_btc=D("1.0"),
        available_funds_btc=D("1.0"),
        initial_margin_btc=D("0"),
        maintenance_margin_btc=D("0"),
        positions=(),
        open_orders=(),
        open_orders_complete=True,
        history_complete=True,
        recent_orders_by_label={},
        recent_trades=(),
        tx_logs=tuple(tx_rows),
        short_book=None,
        long_book=None,
        short_spec=None,
        long_spec=None,
        subaccount_id="sub-tn-1",
        trades_complete=True,
        tx_logs_complete=True,
    )
    st.ingest_facts_events(ep, facts, now_ms=ts + 200)
    ep2 = st.get_episode(ep_id)
    assert ep2 is not None
    st.apply_episode_patch(
        ep_id,
        replace(
            ep2,
            phase=contracts.LifecyclePhase.CASHFLOW_SETTLED,
            short_liability_cleared=True,
            inventory_cleared=True,
            cashflow_settled=True,
            terminal_outcome="ABORTED_ZERO_FILL",
        ),
        now_ms=ts + 300,
    )
    return ep_id


def test_a1_settled_ledger_memo_unbounded_and_invalidation_fences(tmp_path: Path):
    venue = p2._setup_venue()
    st, _adp, coord, _dos = p2._new_coord(tmp_path, venue, mode="TESTNET", budget_cap_btc="0.50")
    try:
        t0 = venue.server_time_ms
        ep_ids = [_seed_settled_episode(st, i, base_t0=t0 - 1_000_000, omit_ep_tx=(i == 0)) for i in range(210)]

        rebuilds = [0]
        orig_rebuild = st.rebuild_episode_ledger

        def counted_rebuild(episode_id: str, **kw):
            rebuilds[0] += 1
            return orig_rebuild(episode_id, **kw)

        st.rebuild_episode_ledger = counted_rebuild  # type: ignore[method-assign]

        # Clear initial startup/policy wake event, then first tick warms settled cache and writes settled_ledger.json
        coord._wake_event.clear()
        status = coord.run_tick(now_ms=t0)
        assert len(status["history_episodes"]) == 200
        settled_path = tmp_path / "settled_ledger.json"
        settled_doc = json.loads(settled_path.read_text(encoding="utf-8"))
        assert len(settled_doc["episodes"]) == 210
        assert any(e["episode_id"] == ep_ids[0] for e in settled_doc["episodes"])
        assert Decimal(status["capital_policy"]["pnl_settled_btc"]) == Decimal("-0.00126000")

        # Subsequent IDLE ticks and should_poll_now() calls trigger zero settled ledger rebuilds
        rebuilds[0] = 0
        for _ in range(5):
            venue.advance_time(30_000)
            coord.run_tick(now_ms=venue.server_time_ms)
            for _ in range(4):
                venue.advance_time(500)
                assert coord.should_poll_now(now_ms=venue.server_time_ms) is False
        assert rebuilds[0] == 0

        # Direct SQL mutation on the same connection is caught by conn.total_changes fence
        raw_ev = st.conn.execute(
            "SELECT event_uid, raw_json FROM venue_events WHERE episode_id=? AND event_type='TX_LOG' LIMIT 1",
            (ep_ids[1],),
        ).fetchone()
        assert raw_ev is not None
        decoded = json.loads(str(raw_ev["raw_json"]))
        decoded["commission"] = "0.000013"
        decoded["change"] = "0.000087"
        st.conn.execute(
            "UPDATE venue_events SET raw_json=? WHERE event_uid=?",
            (json.dumps(decoded, sort_keys=True), str(raw_ev["event_uid"])),
        )
        assert Decimal(coord.run_tick(now_ms=venue.server_time_ms + 30_000)["capital_policy"]["pnl_settled_btc"]) == Decimal("-0.00127000")

        # External SQLite connection mutation (PRAGMA data_version fence) also invalidates cleanly
        ext = sqlite3.connect(str(tmp_path / "exec.sqlite3"), isolation_level=None)
        try:
            ext_ev = ext.execute(
                "SELECT event_uid, raw_json FROM venue_events WHERE episode_id=? AND event_type='TX_LOG' LIMIT 1",
                (ep_ids[2],),
            ).fetchone()
            assert ext_ev is not None
            ext_doc = json.loads(str(ext_ev[1]))
            ext_doc["commission"] = "0.000023"
            ext_doc["change"] = "0.000077"
            ext.execute("BEGIN IMMEDIATE;")
            ext.execute("UPDATE venue_events SET raw_json=? WHERE event_uid=?", (json.dumps(ext_doc, sort_keys=True), str(ext_ev[0])))
            ext.execute("COMMIT;")
        finally:
            ext.close()

        # Late TX_LOG arrival via ingest_facts_events on episode 0 (beyond the 200 window!) updates settled_ledger & pnl
        ep0 = st.get_episode(ep_ids[0])
        assert ep0 is not None
        st.ingest_facts_events(
            ep0,
            contracts.ExchangeFacts(
                asof_ms=venue.server_time_ms + 40_000,
                server_time_ms=venue.server_time_ms + 40_000,
                spot_usd=D("62785"),
                equity_btc=D("1.0"),
                available_funds_btc=D("1.0"),
                initial_margin_btc=D("0"),
                maintenance_margin_btc=D("0"),
                positions=(),
                open_orders=(),
                open_orders_complete=True,
                history_complete=True,
                recent_orders_by_label={},
                recent_trades=(),
                tx_logs=(
                    contracts.TxLogEntry(
                        id="tx_ep_0000",
                        type="trade",
                        instrument_name=ep0.long_instrument,
                        timestamp_ms=ep0.created_at_ms + 110,
                        amount=D("0.1"),
                        price=D("0.0010"),
                        cashflow=D("-0.0001"),
                        change=D("-0.000123"),
                        commission=D("0.000023"),
                        currency="BTC",
                        trade_id="tr_ep_0000",
                        order_id="ord_ep_0000",
                    ),
                ),
                short_book=None,
                long_book=None,
                short_spec=None,
                long_spec=None,
                subaccount_id="sub-tn-1",
                trades_complete=True,
                tx_logs_complete=True,
            ),
            now_ms=venue.server_time_ms + 40_000,
        )
        status_final = coord.run_tick(now_ms=venue.server_time_ms + 60_000)
        assert Decimal(status_final["capital_policy"]["pnl_settled_btc"]) == Decimal("-0.00131000")
        settled_doc2 = json.loads(settled_path.read_text(encoding="utf-8"))
        ep0_row = next(e for e in settled_doc2["episodes"] if e["episode_id"] == ep_ids[0])
        assert Decimal(ep0_row["realized_pnl_btc"]) == Decimal("-0.00002600")
    finally:
        st.close()


def test_a2_tx_log_polling_scoped_to_unmatched_unknown_expiry_and_restart(tmp_path: Path):
    venue = p2._setup_venue()
    st, adp, coord, dos_root = p2._new_coord(tmp_path, venue, mode="TESTNET")
    try:
        p2._build_p5_dossier(dos_root, expiry_ms=venue.server_time_ms + 60_000_000)
        tx_calls: list[int] = [0]
        orig_fetch = adp.fetch_facts

        def wrapped_fetch(short_inst: str, long_inst: str, *, need_tx_logs: bool = True):
            if need_tx_logs:
                tx_calls[0] += 1
            return orig_fetch(short_inst, long_inst, need_tx_logs=need_tx_logs)

        adp.fetch_facts = wrapped_fetch  # type: ignore[method-assign]
        p2._drive(coord, venue, "BTC-25NOV26-62000-P", "BTC-25NOV26-60000-P", n=4, dt_ms=1_000)
        ep = st.get_active_episode()
        assert ep is not None and ep.phase == contracts.LifecyclePhase.TP_MANAGED

        # Holding TP_MANAGED with all entry trades matched -> 0 tx_log fetches
        tx_calls[0] = 0
        for _ in range(10):
            venue.advance_time(5_000)
            p2._refresh_books(venue, ep.short_instrument, ep.long_instrument)
            coord.run_tick(now_ms=venue.server_time_ms)
        assert tx_calls[0] == 0

        # Restarted coordinator on same store executes one-shot catch-up then resumes 0 polling
        st.close()
        st2 = store_mod.ExecutionStore(tmp_path / "exec.sqlite3")
        adp2 = p2.SimExchangeAdapter(venue)
        restart_tx = [0]
        orig2 = adp2.fetch_facts

        def wrapped2(short_inst: str, long_inst: str, *, need_tx_logs: bool = True):
            if need_tx_logs:
                restart_tx[0] += 1
            return orig2(short_inst, long_inst, need_tx_logs=need_tx_logs)

        adp2.fetch_facts = wrapped2  # type: ignore[method-assign]
        coord2 = coord_mod.ExecutionCoordinator(
            mode="TESTNET",
            env_tag="tn",
            subaccount_id="sub-tn-1",
            store=st2,
            adapter=adp2,
            status_path=tmp_path / "public_status.json",
            dossier_root=dos_root,
            config=coord.config,
        )
        coord2.startup_init(now_ms=venue.server_time_ms)
        p2._refresh_books(venue, ep.short_instrument, ep.long_instrument)
        coord2.run_tick(now_ms=venue.server_time_ms)
        assert restart_tx[0] == 1  # one-shot catch-up on restart
        restart_tx[0] = 0
        for _ in range(4):
            venue.advance_time(5_000)
            p2._refresh_books(venue, ep.short_instrument, ep.long_instrument)
            coord2.run_tick(now_ms=venue.server_time_ms)
        assert restart_tx[0] == 0

        # Resting TP fill immediately wakes tx_log matching -> transitions to SHORT_LIABILITY_CLEARED (RESIDUAL_HOLD)
        tp_cmd = next(c for c in st2.get_commands(ep.episode_id) if c.purpose == "TP" and c.status == contracts.CommandStatus.OPEN)
        venue.set_book(ep.long_instrument, bid="0.0001", bid_size="5.0", ask="0.0003", ask_size="5.0", mark_price="0.0002", min_price="0.0001", max_price="0.05", match_resting=False)
        venue.fill_resting_order(tp_cmd.label, ep.matched_qty_btc, price=D("0.0002"), liquidity="M")
        p2._drive(coord2, venue, ep.short_instrument, ep.long_instrument, n=2, dt_ms=1_000)
        assert restart_tx[0] >= 1
        ep_res = st2.get_active_episode()
        assert ep_res is not None and ep_res.phase == contracts.LifecyclePhase.SHORT_LIABILITY_CLEARED

        # Holding RESIDUAL_HOLD -> 0 tx_log calls
        restart_tx[0] = 0
        for _ in range(10):
            venue.advance_time(5_000)
            p2._refresh_books(venue, ep.short_instrument, ep.long_instrument)
            coord2.run_tick(now_ms=venue.server_time_ms)
        assert restart_tx[0] == 0

        # Entering expiry window (expiry_ms - 60_000) immediately activates tx_log polling and settles OTM cleanly
        venue.set_server_time(ep.expiry_ms + 2_000)
        venue.expire_at_settlement(D("63000"))
        p2._drive(coord2, venue, ep.short_instrument, ep.long_instrument, n=2, dt_ms=1_000)
        assert restart_tx[0] >= 1
        settled_ep = st2.get_episode(ep.episode_id)
        assert settled_ep is not None and settled_ep.cashflow_settled is True
        st = st2
    finally:
        st.close()


def test_a3_tp_reject_single_attempt_backoff_reset_on_qty_or_price_and_recovery(tmp_path: Path):
    venue = p2._setup_venue()
    st, adp, coord, dos_root = p2._new_coord(tmp_path, venue, mode="TESTNET")
    try:
        p2._build_p5_dossier(dos_root, expiry_ms=venue.server_time_ms + 60_000_000)
        tp_submits = [0]
        fail_tp = [True]
        orig_submit = adp.submit_order

        def wrapped_submit(**kwargs):
            if ":TP:" in str(kwargs.get("label", "")):
                tp_submits[0] += 1
                if fail_tp[0]:
                    raise coord_mod.VenueTransportError("10009", "not_enough_funds")
            return orig_submit(**kwargs)

        adp.submit_order = wrapped_submit  # type: ignore[method-assign]
        # First tick: EP -> ES -> single TP 10009 (NOT 2x/4x in one tick!)
        p2._drive(coord, venue, "BTC-25NOV26-62000-P", "BTC-25NOV26-60000-P", n=1, dt_ms=1_000)
        assert tp_submits[0] == 1
        ep = st.get_active_episode()
        assert ep is not None and ep.tp_substate == "TP_ACTIVE"

        # Within 15s backoff window (+5s, +10s): zero new TP submits, substate kept for frontend
        for _ in (5_000, 5_000):
            venue.advance_time(5_000)
            p2._refresh_books(venue, ep.short_instrument, ep.long_instrument)
            st_res = coord.run_tick(now_ms=venue.server_time_ms)
        assert tp_submits[0] == 1
        assert st_res["active_episode"]["tp"]["substate"] == "TP_ACTIVE"

        # After 15s backoff elapses (+6s), 2nd reject occurs (now 30s backoff)
        venue.advance_time(6_000)
        p2._refresh_books(venue, ep.short_instrument, ep.long_instrument)
        coord.run_tick(now_ms=venue.server_time_ms)
        assert tp_submits[0] == 2

        # Recover venue and advance past 30s backoff -> TP opens cleanly
        fail_tp[0] = False
        venue.advance_time(31_000)
        p2._refresh_books(venue, ep.short_instrument, ep.long_instrument)
        coord.run_tick(now_ms=venue.server_time_ms)
        assert tp_submits[0] == 3
        assert any(c.purpose == "TP" and c.status == contracts.CommandStatus.OPEN for c in st.get_commands(ep.episode_id))
    finally:
        st.close()


def test_a3_tp_backoff_resets_on_max_price_change_and_allows_m1_preemption(tmp_path: Path):
    venue = p2._setup_venue()
    st, adp, coord, dos_root = p2._new_coord(tmp_path, venue, mode="TESTNET")
    try:
        p2._build_p5_dossier(dos_root, expiry_ms=venue.server_time_ms + 60_000_000)
        tp_submits = [0]
        fail_tp = [True]
        orig_submit = adp.submit_order

        def wrapped_submit(**kwargs):
            if ":TP:" in str(kwargs.get("label", "")):
                tp_submits[0] += 1
                if fail_tp[0]:
                    raise coord_mod.VenueTransportError("10009", "not_enough_funds")
            return orig_submit(**kwargs)

        adp.submit_order = wrapped_submit  # type: ignore[method-assign]
        p2._drive(coord, venue, "BTC-25NOV26-62000-P", "BTC-25NOV26-60000-P", n=1, dt_ms=1_000)
        ep = st.get_active_episode()
        assert ep is not None and tp_submits[0] == 1

        # Lower short_book.max_price below computed p_cap -> p_cap changes -> immediate reset without waiting 15s!
        fail_tp[0] = False
        venue.set_book(
            ep.short_instrument,
            bid="0.0044",
            bid_size="5.0",
            ask="0.0046",
            ask_size="5.0",
            mark_price="0.0045",
            min_price="0.0001",
            max_price="0.0001",
            match_resting=False,
        )
        venue.advance_time(1_000)
        coord.run_tick(now_ms=venue.server_time_ms)
        assert tp_submits[0] == 2
        assert any(c.purpose == "TP" and c.status == contracts.CommandStatus.OPEN for c in st.get_commands(ep.episode_id))

        # V2.3.1: Retired AI_REVOKE must NOT preempt; mechanical M1_MECHANICAL DOES preempt during TP_REJECT_BACKOFF_WAIT
        p2._write_p5_event(dos_root, kind="AI_REVOKE", ts_ms=venue.server_time_ms, position=ep)
        venue.set_spot_usd("61900")
        venue.set_book(ep.short_instrument, bid="0.010", bid_size="5.0", ask="0.012", ask_size="5.0", mark_price="0.011", min_price="0.0001", max_price="0.05", match_resting=False)
        coord.run_tick(now_ms=venue.server_time_ms + 250)
        ep_rev_ignored = st.get_episode(ep.episode_id)
        assert ep_rev_ignored is not None and ep_rev_ignored.exit_latched is False

        st.conn.execute(
            "UPDATE episodes SET m1_triggered_at_ms = ? WHERE episode_id = ?",
            (venue.server_time_ms + 300, ep.episode_id),
        )
        st.conn.commit()
        coord.run_tick(now_ms=venue.server_time_ms + 500)
        ep_after = st.get_episode(ep.episode_id)
        assert ep_after is not None and ep_after.exit_latched is True
        assert ep_after.exit_latch_reason == "M1_MECHANICAL"
    finally:
        st.close()


def test_a4_live_mode_and_freshness_consolidation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    now_ms = 1_795_500_000_000
    status_path = tmp_path / "public_status.json"

    # 1. Missing generated_at_ms must fail closed in tracking._is_live_production_mode & deploy_release fallback
    monkeypatch.delenv("ASTRA_PLAYER_EXECUTION_MODE", raising=False)
    monkeypatch.setenv("ASTRA_EXEC_STATUS_PATH", str(status_path))
    status_path.write_text(json.dumps({"mode": "LIVE", "stale": False}), encoding="utf-8")
    assert tracking_mod._is_live_production_mode(status_path, now_ms=now_ms) is False
    prefix = tmp_path / "prefix"
    pub_dir = prefix / "var" / "lib" / "xxproject" / "execution"
    pub_dir.mkdir(parents=True, exist_ok=True)
    (pub_dir / "exec_store.sqlite").write_bytes(b"sqlite-placeholder")
    (pub_dir / "public_status.json").write_text(
        json.dumps({"mode": "LIVE", "health": "OK", "writes_enabled": True, "stale": False}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        deploy_release,
        "_http_get_control_json",
        lambda *_a, **_k: (
            200,
            {
                "ok": True,
                "safe_for_deploy": False,
                "open_positions_count": 0,
                "open_orders_count": 0,
                "active_or_unknown_commands_count": 0,
                "active_unsettled_episode": True,
                "server_time_ms": now_ms,
            },
        ),
    )
    monkeypatch.setattr(deploy_release, "_inspect_sqlite_in_flight_commands", lambda _p: (True, 0))
    with pytest.raises(RuntimeError, match="UNSAFE_EXECUTION_STATE"):
        deploy_release._check_execution_deploy_safety(
            prefix,
            exec_control_url="http://127.0.0.1:9999/health-fresh",
            allow_active_episode_hotfix=True,
        )

    # 2. Explicit ASTRA_PLAYER_EXECUTION_MODE=SHADOW_ONLY must NOT fall through to LIVE disk status in _is_live_gate_enforced
    status_path.write_text(json.dumps({"mode": "LIVE", "generated_at_ms": now_ms, "stale": False}), encoding="utf-8")
    assert tracking_mod._is_live_production_mode(status_path, now_ms=now_ms) is True
    monkeypatch.setenv("ASTRA_PLAYER_EXECUTION_MODE", "SHADOW_ONLY")
    assert tracking_mod._is_live_gate_enforced(False, None, exec_status_path=status_path, now_ms=now_ms) is False

    # 3. Workbench _settle_expired_locks honors ASTRA_PLAYER_EXECUTION_MODE=LIVE even when status file is missing
    wb_clock = [now_ms]
    wb = wb_mod.AstraWorkbench(
        wb_mod.WorkbenchConfig(
            snapshots_jsonl=tmp_path / "snapshots1.jsonl",
            state_dir=tmp_path / "wb_state",
            exec_status_path=tmp_path / "missing_status.json",
        ),
        clock_ms=lambda: wb_clock[0],
    )
    monkeypatch.setenv("ASTRA_SHADOW_SETTLEMENT_ENABLED", "1")
    monkeypatch.setenv("ASTRA_PLAYER_EXECUTION_MODE", "LIVE")
    wb._settlements_path().write_text(json.dumps({"schema": wb.SETTLEMENT_SCHEMA, "episodes": {"old": {"status": "settled"}}}), encoding="utf-8")
    before_bytes = wb._settlements_path().read_bytes()
    wb.delivery_price_fetch = lambda *_: pytest.fail("must not settle shadow locks when ASTRA_PLAYER_EXECUTION_MODE=LIVE")
    wb._settle_expired_locks(now_ms + 10_000)
    assert wb._settlements_path().read_bytes() == before_bytes

    # 4. Workbench _read_public_exec_status respects payload['stale']=True & rejects bool / future timestamps
    monkeypatch.delenv("ASTRA_PLAYER_EXECUTION_MODE", raising=False)
    wb2 = wb_mod.AstraWorkbench(
        wb_mod.WorkbenchConfig(
            snapshots_jsonl=tmp_path / "snapshots2.jsonl",
            state_dir=tmp_path / "wb_state2",
            exec_status_path=status_path,
        ),
        clock_ms=lambda: now_ms,
    )
    status_path.write_text(json.dumps({"mode": "LIVE", "generated_at_ms": now_ms, "stale": True, "health": "OK"}), encoding="utf-8")
    st_marked = wb2._read_public_exec_status(now_ms=now_ms)
    assert st_marked["stale"] is True and st_marked["health"] == "STALE"

    status_path.write_text(json.dumps({"mode": "LIVE", "generated_at_ms": True, "stale": False}), encoding="utf-8")
    assert wb2._read_public_exec_status(now_ms=now_ms)["stale"] is True

    status_path.write_text(json.dumps({"mode": "LIVE", "generated_at_ms": now_ms + 10_000, "stale": False}), encoding="utf-8")
    assert wb2._read_public_exec_status(now_ms=now_ms)["stale"] is True

    # 5. health_v1 catches future facts_asof_ms
    status_path.write_text(
        json.dumps(
            {
                "mode": "SHADOW_ONLY",
                "writes_enabled": False,
                "generated_at_ms": now_ms,
                "facts_asof_ms": now_ms + 10_000,
                "stale": False,
                "health": "OK",
                "active_episode": {"episode_id": "ep1", "cashflow_settled": False},
            }
        ),
        encoding="utf-8",
    )
    hc = health_mod._check_execution_status(status_path, now_ms=now_ms, max_age_ms=120_000, max_facts_age_ms=45_000)
    assert hc["ok"] is False and hc["reason"] == "execution_facts_clock_future"


def test_g3_hand_admission_rejects_lossless_in_sqlite_and_bounded_in_status(tmp_path: Path):
    venue = p2._setup_venue()
    st, _adp, coord, dos_root = p2._new_coord(tmp_path, venue, mode="TESTNET")
    t0 = venue.server_time_ms
    try:
        for i in range(135):
            p5c = contracts.P5DecisionContract(
                dossier_id="Deribit_BTC_20261125T080000Z",
                hand_id=f"hand_{i:024x}",
                episode_id=f"episode_{i:024x}",
                decision_id=f"dec_{i:04d}",
                decision="Accept",
                side="put",
                short_instrument="BTC-25NOV26-62000-P",
                long_instrument="BTC-25NOV26-60000-P",
                short_strike_usd=D("62000"),
                long_strike_usd=D("60000"),
                expiry_ms=t0 + 60_000_000,
                decided_at_ms=t0 - 1_000,
                link_recorded_at_ms=t0 - 500,
                link_state="SHADOW_LOCK_CREATED",
                decision_sha256="a" * 64,
                condition_sha256="b" * 64,
                input_sha256="c" * 64,
                raw_sha256="d" * 64,
                c_decision_ref_btc=D("0.0028"),
            )
            coord._record_hand_reject(p5c, "RISK_DEMAND_EXCEEDS_EFFECTIVE_BUDGET", t0 + i * 10)
        pub = coord.run_tick(now_ms=t0 + 5_000)
        assert len(st.get_hand_admission_rejects()) == 135
        assert len(pub["hand_admission_rejects"]) == 128
        assert f"hand_{0:024x}" not in pub["hand_admission_rejects"]
        assert f"hand_{134:024x}" in pub["hand_admission_rejects"]
        st.close()

        # Verify persistence across coordinator restart
        st2 = store_mod.ExecutionStore(tmp_path / "exec.sqlite3")
        coord2 = coord_mod.ExecutionCoordinator(
            mode="TESTNET",
            env_tag="tn",
            subaccount_id="sub-tn-1",
            store=st2,
            adapter=p2.SimExchangeAdapter(venue),
            status_path=tmp_path / "public_status.json",
            dossier_root=dos_root,
            config=coord.config,
        )
        assert len(coord2._hand_rejects) == 135
        assert f"hand_{0:024x}" in coord2._hand_rejects
        st = st2
    finally:
        st.close()

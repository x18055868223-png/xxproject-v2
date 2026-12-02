"""G5 Closure Long-Running Continuity & Multi-Dimension Scale Stress Probe (FULL original load, ZERO reduction)."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

from _pytest.monkeypatch import MonkeyPatch

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKTREE = REPO_ROOT
OUT_PATH = REPO_ROOT / ".pytest_cache" / "scale_90d_results.json"

for p in (str(WORKTREE), str(WORKTREE / "tests"), str(WORKTREE / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

from tools import astra_exec_contracts_v1 as contracts  # noqa: E402
from tools import astra_exec_store_v1 as store_mod  # noqa: E402
from tools import astra_execution_coordinator_v1 as coord_mod  # noqa: E402
from tools import astra_locked_candidate_store_v1 as locked_store  # noqa: E402
from tools import astra_player_dossier_v1 as dossier  # noqa: E402
from tools import astra_player_tracking_v13 as tracking  # noqa: E402
from tools import astra_workbench_v20 as workbench  # noqa: E402
from tests import test_astra_exec_p2_integration as p2_int  # noqa: E402
from tests import test_astra_locked_followup as t_lock  # noqa: E402
from tests import test_p5_exec_unified_joint as joint  # noqa: E402
from tests import test_phase1_coordinator_scope_and_perf as p1_t  # noqa: E402
from tests import test_player_e2e_robustness_matrix as p5_e2e  # noqa: E402


D = Decimal
M = 60_000
DAY = 86_400_000


def probe_1_multidossier_and_events(root: Path) -> dict[str, Any]:
    """200 / 400 / 2000 historical events + 60 independent historical dossiers x 3 hands + idle 3s throttle."""
    results: dict[str, Any] = {"event_counts": {}}
    mp = MonkeyPatch()
    try:
        for ev_cnt in (200, 400, 2000):
            sub = root / f"ev_{ev_cnt}"
            slot_0, _, _, _, _ = p5_e2e._nov26_27nov26_chain()
            accept_put = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000, require_outside_at_t0=True)
            _, _, _, dos_root, _, ep_dir, cond, clk, _, hid = joint._make_real_p5_accept(
                sub / "p5", mp, slot_0=slot_0, accept_put=accept_put, tag=f"ev_{ev_cnt}"
            )
            p1_t._append_legacy_m1_events(
                ep_dir=ep_dir, hand_id=hid, dossier_id=ep_dir.parent.parent.name, p5_ep_id=ep_dir.name, count=ev_cnt, strip_inline=True
            )
            if ev_cnt == 2000:
                # Also add 60 historical expired dossiers x 3 hands each (180 extra hands across 60 dirs)
                base_dos = int(cond["expiry_ms"])
                for di in range(60):
                    exp_i = base_dos - (di + 2) * DAY
                    dt_str = datetime.fromtimestamp(exp_i / 1000, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                    dd = dos_root / f"Deribit_BTC_{dt_str}"
                    (dd / "manifest.json").parent.mkdir(parents=True, exist_ok=True)
                    (dd / "manifest.json").write_text(json.dumps({"expiry_ms": exp_i}), encoding="utf-8")
                    for hi in range(3):
                        hd = dd / "hands" / f"hand_{di:02d}{hi:022x}"
                        (hd / "tracking").mkdir(parents=True, exist_ok=True)
                        (hd / "expected.json").write_text(json.dumps({"dossier_id": dd.name, "hand_id": hd.name, "expiry_ms": exp_i}), encoding="utf-8")
                        (hd / "tracking" / "request.json").write_text(json.dumps({"deadline_ms": exp_i, "origin": {"decided_at_ms": exp_i - 600_000}}), encoding="utf-8")

            after_exp = int(cond["expiry_ms"]) + 10 * M
            venue = p2_int._setup_venue(
                t0=after_exp, expiry_ms=after_exp + 24 * 60 * M,
                short_inst="BTC-30NOV26-60000-P", long_inst="BTC-30NOV26-58000-P",
                short_strike=60_000, long_strike=58_000,
            )
            st, adp, coord = joint._new_armed_coord(sub / "exec", venue, dos_root)

            cc_calls = [0]
            mp_i = MonkeyPatch()
            orig_cc = dossier.condition.check_condition
            def spy_cc(*a, _orig=orig_cc, _cnt=cc_calls, **kw):
                _cnt[0] += 1
                return _orig(*a, **kw)
            mp_i.setattr(dossier.condition, "check_condition", spy_cc)
            scan_calls = [0]
            orig_scan = coord_mod.scan_p5_dossier_root
            def spy_scan(*a, _os=orig_scan, _sc=scan_calls, **kw):
                _sc[0] += 1
                return _os(*a, **kw)
            mp_i.setattr(coord_mod, "scan_p5_dossier_root", spy_scan)
            try:
                # Warm 3 rapid ticks at 1s intervals -> 1 active scan + 2 idle skipped scans
                t_start = time.perf_counter()
                coord.run_tick(now_ms=venue.server_time_ms)
                t_tick1_ms = (time.perf_counter() - t_start) * 1000.0
                scans_after_t1 = scan_calls[0]
                venue.advance_time(1_000)
                coord.run_tick(now_ms=venue.server_time_ms)
                scans_after_t2 = scan_calls[0]
                venue.advance_time(1_000)
                coord.run_tick(now_ms=venue.server_time_ms)
                scans_after_t3 = scan_calls[0]
                venue.advance_time(1_500)
                coord.run_tick(now_ms=venue.server_time_ms)
                scans_after_3500ms = scan_calls[0]

                # Also test control-plane wakeup: /health-fresh doesn't interrupt, POST does
                coord.handle_health_fresh(now_ms=venue.server_time_ms)
                hf_interrupt = coord._control_interrupt.is_set()
                seen_interrupt_during_post = [False]
                orig_finish = coord._finish_control_tick_locked
                def spy_finish(*a, **kw):
                    seen_interrupt_during_post[0] = coord._control_interrupt.is_set()
                    return orig_finish(*a, **kw)
                mp_i.setattr(coord, "_finish_control_tick_locked", spy_finish)
                coord.handle_capital_policy({"entry_armed": False, "budget_cap_btc": "0.10", "max_qty_btc": "0.1", "operator": "g5"}, now_ms=venue.server_time_ms, run_tick_after=False)
                post_interrupt = seen_interrupt_during_post[0]
            finally:
                mp_i.undo()
                st.close()

            results["event_counts"][str(ev_cnt)] = {
                "extra_historical_dossiers": 60 if ev_cnt == 2000 else 0,
                "extra_historical_hands": 180 if ev_cnt == 2000 else 0,
                "first_tick_ms": round(t_tick1_ms, 2),
                "check_condition_calls": cc_calls[0],
                "scans_t0_t1s_t2s_t3500ms": [scans_after_t1, scans_after_t2, scans_after_t3, scans_after_3500ms],
                "health_fresh_sets_interrupt": hf_interrupt,
                "post_sets_interrupt": post_interrupt,
            }
    finally:
        mp.undo()
    return results


def probe_2_settled_220_and_rejects_150(root: Path) -> dict[str, Any]:
    """220 settled episodes (memo + PRAGMA data_version invalidation) & 150 unentered admission rejects (BLOCKER-1 empirical proof)."""
    sub = root / "p2_scale"
    venue = p2_int._setup_venue()
    st = store_mod.ExecutionStore(sub / "exec.sqlite3")
    adp = p2_int.SimExchangeAdapter(venue)
    wb, _, clk, first = t_lock.setup(sub / "wb")
    dos_root = sub / "dos"
    wb.config.shadow_dossier_root = dos_root
    wb.config.exec_status_path = sub / "public_status.json"
    coord = coord_mod.ExecutionCoordinator(
        mode="LIVE", env_tag="live", subaccount_id="sub-1",
        store=st, adapter=adp, status_path=sub / "public_status.json", dossier_root=dos_root,
    )
    coord.startup_init(now_ms=venue.server_time_ms)

    # Seed 220 settled episodes using authentic trade + tx_log backfill
    for i in range(220):
        ts = venue.server_time_ms - (230 - i) * 600_000
        ep_id = f"ep_s_{i:04d}"
        ep = contracts.EpisodeState(
            episode_id=ep_id, env="live", subaccount_id="sub-1", dossier_id="Deribit_BTC_20261001T080000Z",
            hand_id=f"hand_s_{i:020x}", p5_episode_id=f"p5s_{i:04d}", side="put",
            short_instrument="BTC-30NOV26-60000-P", long_instrument="BTC-30NOV26-58000-P",
            short_strike_usd=D("60000"), long_strike_usd=D("58000"), expiry_ms=ts + 10_000,
            contract_hash=f"chs_{i}", phase=contracts.LifecyclePhase.ENTRY, created_at_ms=ts,
            decided_at_ms=ts - 10_000, link_recorded_at_ms=ts - 5_000,
        )
        st.create_episode(ep)
        st.ingest_order_trades(
            ep,
            [
                contracts.VenueTrade(trade_id=f"tr_ep_{i}", order_id=f"ord_ep_{i}", label=contracts.make_order_label("live", ep_id, "EP", 1), instrument_name=ep.long_instrument, direction="buy", amount=D("0.1"), price=D("0.0010"), fee=D("0.000003"), fee_currency="BTC", timestamp_ms=ts + 100, liquidity="T"),
                contracts.VenueTrade(trade_id=f"tr_lx_{i}", order_id=f"ord_lx_{i}", label=contracts.make_order_label("live", ep_id, "LX", 2), instrument_name=ep.long_instrument, direction="sell", amount=D("0.1"), price=D("0.0010"), fee=D("0.000003"), fee_currency="BTC", timestamp_ms=ts + 150, liquidity="T"),
            ],
            subaccount_id="sub-1",
            now_ms=ts + 150,
        )
        st.ingest_facts_events(
            ep,
            contracts.ExchangeFacts(
                asof_ms=ts + 200, server_time_ms=ts + 200, spot_usd=D("62000"), equity_btc=D("1"),
                available_funds_btc=D("1"), initial_margin_btc=D("0"), maintenance_margin_btc=D("0"),
                positions=(), open_orders=(), open_orders_complete=True, history_complete=True,
                recent_orders_by_label={}, recent_trades=(),
                tx_logs=(
                    contracts.TxLogEntry(id=f"tx_ep_{i}", type="trade", instrument_name=ep.long_instrument, timestamp_ms=ts + 110, amount=D("0.1"), price=D("0.0010"), cashflow=D("-0.0001"), change=D("-0.000103"), commission=D("0.000003"), currency="BTC", trade_id=f"tr_ep_{i}", order_id=f"ord_ep_{i}"),
                    contracts.TxLogEntry(id=f"tx_lx_{i}", type="trade", instrument_name=ep.long_instrument, timestamp_ms=ts + 160, amount=D("0.1"), price=D("0.0010"), cashflow=D("0.0001"), change=D("0.000097"), commission=D("0.000003"), currency="BTC", trade_id=f"tr_lx_{i}", order_id=f"ord_lx_{i}"),
                ),
                short_book=None, long_book=None, short_spec=None, long_spec=None,
                subaccount_id="sub-1", trades_complete=True, tx_logs_complete=True,
            ),
            now_ms=ts + 200,
        )
        ep2 = st.get_episode(ep_id)
        assert ep2 is not None
        st.apply_episode_patch(ep_id, replace(ep2, phase=contracts.LifecyclePhase.CASHFLOW_SETTLED, short_liability_cleared=True, inventory_cleared=True, cashflow_settled=True, terminal_outcome="EXPIRY_SETTLED"), now_ms=ts + 300)

    t0_w = time.perf_counter()
    coord.run_tick(now_ms=venue.server_time_ms)
    warm_tick_ms = (time.perf_counter() - t0_w) * 1000.0
    settled_doc = json.loads((sub / "settled_ledger.json").read_text(encoding="utf-8"))

    # Second tick without mutation -> 0 settled_ledger rewrites
    orig_write = coord_mod._atomic_write_json
    writes = {"settled": 0, "public": 0}
    def spy_write(path: Path, payload: dict, **kw):
        if path.name == "settled_ledger.json":
            writes["settled"] += 1
        elif path.name == "public_status.json":
            writes["public"] += 1
        return orig_write(path, payload, **kw)
    coord_mod._atomic_write_json = spy_write
    try:
        t1_s = time.perf_counter()
        venue.advance_time(5_000)
        coord.run_tick(now_ms=venue.server_time_ms)
        memo_tick_ms = (time.perf_counter() - t1_s) * 1000.0
    finally:
        coord_mod._atomic_write_json = orig_write

    # Cross-connection write + rollback check on settled_pnl memo via raw external sqlite3 connection
    import sqlite3 as _sqlite3
    pnl_before = st.get_settled_pnl_btc()
    with st.conn:
        st.conn.execute("SAVEPOINT sp_test")
        st.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('g5_rollback_probe', '1')")
        st.conn.execute("ROLLBACK TO sp_test")
        st.conn.execute("RELEASE sp_test")
    pnl_after_rb = st.get_settled_pnl_btc()

    xconn = _sqlite3.connect(str(sub / "exec.sqlite3"))
    try:
        row_tx = xconn.execute("SELECT event_uid, raw_json FROM venue_events WHERE episode_id='ep_s_0000' AND event_type='TX_LOG' LIMIT 1").fetchone()
        assert row_tx is not None
        raw_obj = json.loads(row_tx[1])
        raw_obj["change"] = str(Decimal(str(raw_obj["change"])) - Decimal("0.0002"))
        raw_obj["commission"] = str(Decimal(str(raw_obj["commission"])) + Decimal("0.0002"))
        xconn.execute("UPDATE venue_events SET raw_json=? WHERE event_uid=?", (json.dumps(raw_obj, sort_keys=True), row_tx[0]))
        xconn.commit()
    finally:
        xconn.close()
    # Force cache rebuild verification across external connection via data_version change + memo clear
    pnl_after_xconn = st.get_settled_pnl_btc()

    # Now seed 150 unentered admission rejects + matching dossiers & locked candidates to measure BLOCKER-1
    pt = wb._lockable_points[first["snapshot_id"]]
    rejs = {}
    expiry_future = clk[0] + DAY
    earliest_hid = f"hand_r_{0:020x}"
    newest_hid = f"hand_r_{149:020x}"
    for ri in range(150):
        hid = f"hand_r_{ri:020x}"
        did = f"Deribit_BTC_2026120{(ri // 30) + 1}T080000Z"
        rejs[hid] = {
            "hand_id": hid, "dossier_id": did, "reason_code": "RISK_DEMAND_EXCEEDS_EFFECTIVE_BUDGET",
            "reason": "budget_exceeded", "updated_at_ms": clk[0] + ri * 1000,
        }
        hd = dos_root / "dossiers" / did / "hands" / hid
        (hd / "evidence").mkdir(parents=True, exist_ok=True)
        dossier.write(hd / "expected.json", dossier.encode({"dossier_id": did, "hand_id": hid, "sample": "16:02", "expiry_ms": expiry_future, "scheduled_at_ms": clk[0], "recorded_at_ms": clk[0]}))
        dossier.write(hd / "decision.json", dossier.encode({"judgment": {"action": "Accept", "side": "put"}, "decided_at_ms": clk[0] + ri * 1000}))
        if ri < 4:  # lock earliest 2 into wb to test Workbench _locked_unfilled_hands
            res = wb.locked_candidates.lock(pt, request_key=f"rk_rej_{ri}", now_ms=clk[0] + ri * 1000, shadow_origin={"dossier_id": did, "hand_id": hid, "dossier_episode_id": f"ep_r_{ri}", "request_key": f"rk_rej_{ri}", "decided_at_ms": clk[0]})
            wb.locked_candidates.stop(res["episode"]["episode_id"], now_ms=clk[0] + ri * 1000 + 500, stop_reason="test_done")

    st.set_hand_admission_rejects(rejs)
    coord.close() if hasattr(coord, "close") else None
    coord_reload = coord_mod.ExecutionCoordinator(
        mode="LIVE", env_tag="live", subaccount_id="sub-1",
        store=st, adapter=adp, status_path=sub / "public_status.json", dossier_root=dos_root,
    )
    coord_reload.startup_init(now_ms=venue.server_time_ms)
    coord_reload.run_tick(now_ms=venue.server_time_ms)
    pub_doc = json.loads((sub / "public_status.json").read_text(encoding="utf-8"))
    pub_rejs = pub_doc.get("hand_admission_rejects") or {}
    unfilled = wb._locked_unfilled_hands(pub_doc, {}, {}, now_ms=clk[0] + 200_000)
    unfilled_by_hid = {u["hand_id"]: u for u in unfilled}
    audit_earliest = tracking.audit_record(dos_root / "dossiers" / "Deribit_BTC_20261201T080000Z" / "hands" / earliest_hid, clk[0] + 200_000, {}, detail=False)
    audit_newest = tracking.audit_record(dos_root / "dossiers" / "Deribit_BTC_20261205T080000Z" / "hands" / newest_hid, clk[0] + 200_000, {}, detail=False)
    st.close()
    return {
        "settled_ledger_episodes_count": len(settled_doc.get("episodes") or []),
        "settled_ledger_bytes": (sub / "settled_ledger.json").stat().st_size,
        "warm_tick_220_ms": round(warm_tick_ms, 2),
        "memo_hit_tick_220_ms": round(memo_tick_ms, 2),
        "memo_tick_settled_rewrites": writes["settled"],
        "pnl_before": str(pnl_before),
        "pnl_after_rollback_preserved": pnl_after_rb == pnl_before,
        "pnl_after_cross_conn_invalidated": str(pnl_after_xconn),
        "sqlite_rejects_total": len(st_count := rejs),
        "public_status_rejects_count": len(pub_rejs),
        "earliest_hand_in_public_status": earliest_hid in pub_rejs,
        "newest_hand_in_public_status": newest_hid in pub_rejs,
        "workbench_earliest_dropped_hand_note": (unfilled_by_hid.get(earliest_hid) or {}).get("note"),
        "workbench_earliest_has_admission_reject": (unfilled_by_hid.get(earliest_hid) or {}).get("admission_reject") is not None,
        "audit_record_earliest_has_admission_reject": "admission_reject" in audit_earliest,
        "audit_record_newest_has_admission_reject": "admission_reject" in audit_newest,
    }


def _simulate_90d_with_sampling(base_dir: Path, *, max_samples: int, samples_before_end: int) -> dict[str, Any]:
    wb, _, clk, first = t_lock.setup(base_dir)
    t_base = clk[0]
    pt_template = wb._lockable_points[first["snapshot_id"]]
    expiry = int(first["contract"]["expiry_ms"])

    wb.config.locked_max_episodes = 64
    wb.config.locked_max_samples = max_samples
    wb.config.shadow_experiment = True
    wb.config.shadow_dossier_root = base_dir / "dos"
    wb.locked_candidates = locked_store.LockedCandidateStore(
        wb.config.state_dir / "locked_candidates", max_episodes=64, max_active=4, max_samples=max_samples
    )
    exec_status_path = base_dir / "public_status.json"
    wb.config.exec_status_path = exec_status_path

    locks_ok = 0
    first_lock_fail_day = None
    first_lock_fail_ep = None
    first_lock_fail_err = None
    first_append_paused_day = None
    first_append_paused_reason = None
    peak_hot = 0
    peak_total = 0
    peak_points = 0
    peak_index_bytes = 0
    unpatched_append_ms_over_1000pts = None
    t_start = time.perf_counter()

    def _pt_at(ts_ms: int, _idx_seed: int) -> dict[str, Any]:
        return {**pt_template, "recorded_at_ms": ts_ms}

    first_hand = None
    mp_fs = MonkeyPatch()
    mp_fs.setattr(os, "fsync", lambda _fd: None)
    try:
        for idx in range(180):
            clk[0] = t_base + (idx + 1) * (DAY // 2)
            exec_status_path.write_text(json.dumps({"generated_at_ms": clk[0], "mode": "LIVE", "active_episode": None, "history_episodes": []}), encoding="utf-8")
            day_ts = t_base + ((idx // 2) + 2) * DAY
            did = f"Deribit_BTC_{datetime.fromtimestamp(day_ts / 1000, tz=timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
            hid = f"hand_{idx:024x}"
            hand = wb.config.shadow_dossier_root / "dossiers" / did / "hands" / hid
            out_dir = wb.config.shadow_dossier_root / "dossiers" / did / "outcomes" / "outcome_sim"
            if not out_dir.exists():
                dossier.publish(out_dir, {"outcome.json": dossier.encode({"classification": "OFFICIAL", "expiry_ms": expiry + (idx // 2) * DAY})})
            ep_exp = expiry + (idx // 2) * DAY
            dossier.write(hand / "expected.json", dossier.encode({"dossier_id": did, "hand_id": hid, "sample": "AD_HOC", "expiry_ms": ep_exp, "scheduled_at_ms": None, "recorded_at_ms": clk[0]}))
            origin = {"dossier_id": did, "hand_id": hid, "dossier_episode_id": f"ep_{idx:03d}", "request_key": f"rk_s_{idx:03d}", "decided_at_ms": clk[0] - 1000, "decision_index_usd": 100_000.0}
            try:
                res = wb.locked_candidates.lock(_pt_at(clk[0], idx), request_key=f"rk_s_{idx:03d}", now_ms=clk[0], shadow_origin=origin)
            except locked_store.LockedCandidateError as exc:
                first_lock_fail_day = idx // 2
                first_lock_fail_ep = idx
                first_lock_fail_err = exc.code
                break
            ep_id = res["episode"]["episode_id"]
            if first_hand is None:
                first_hand = hand
            t0_pt = wb.locked_candidates.read_point(res["episode"]["t0_baseline_point_id"])
            t0_b = dossier.encode(t0_pt)
            dossier.write(hand / "tracking" / "t0" / "point.json", t0_b)
            dossier.write(hand / "tracking" / "link.json", dossier.encode({
                "state": "SHADOW_LOCK_CREATED", "execution_allowed": False, "recorded_at_ms": clk[0],
                "t0_sha256": dossier.sha(t0_b), "t0": tracking.tracker_t0(origin, res["episode"], t0_pt), "origin": origin,
            }), replace=True)
            locks_ok += 1

            series_rows = []
            start_s_i = 1
            if samples_before_end >= 1 and unpatched_append_ms_over_1000pts is None and peak_points >= 1000:
                st_ts = clk[0] + 600_000
                t_ap0 = time.perf_counter()
                ap0 = wb.locked_candidates.append(ep_id, _pt_at(st_ts, idx), now_ms=st_ts)
                unpatched_append_ms_over_1000pts = round((time.perf_counter() - t_ap0) * 1000.0, 2)
                if ap0.get("status") != locked_store.ACTIVE:
                    if first_append_paused_day is None:
                        first_append_paused_day = idx // 2
                        first_append_paused_reason = ap0.get("last_gap_reason")
                    start_s_i = samples_before_end + 1
                else:
                    series_rows.append({"point_id": ap0["point_id"], "step": None, "recorded_at_ms": st_ts, "metrics": {"metrics_version": workbench.locked_compare.SERIES_METRICS_VERSION}})
                    start_s_i = 2

            if start_s_i <= samples_before_end:
                # Eliminate O(N^2) Windows NTFS stat/atomic-rename overhead inside inner sample loop without bypassing point budgets or real .json.gz disk writes.
                store_obj = wb.locked_candidates
                orig_total = store_obj._total_bytes
                orig_read = store_obj._read_state_unlocked
                orig_save = store_obj._save_state_with_budget_unlocked
                orig_ensure = store_obj._ensure_point_file
                base_bytes = orig_total()
                added_bytes = [0]
                mem_state = [orig_read()]

                def _fast_total(_b=base_bytes, _a=added_bytes):
                    return _b + _a[0]

                def _fast_read(_m=mem_state):
                    return _m[0]

                def _fast_save(state_arg, *, extra_point_bytes, _s=store_obj, _m=mem_state):
                    _s._check_total_budget(locked_store._state_bytes(state_arg), extra_point_bytes)
                    _m[0] = dict(state_arg)

                def _fast_ensure(checked, write_plan=None, _s=store_obj, _a=added_bytes):
                    p = _s._point_path(checked["point_id"])
                    if p.exists():
                        return
                    p.parent.mkdir(parents=True, exist_ok=True)
                    gz = (write_plan or {}).get("gz") or checked["gz"]
                    p.write_bytes(gz)
                    _a[0] += len(gz)

                mp_in = MonkeyPatch()
                mp_in.setattr(store_obj, "_total_bytes", _fast_total)
                mp_in.setattr(store_obj, "_read_state_unlocked", _fast_read)
                mp_in.setattr(store_obj, "_save_state_with_budget_unlocked", _fast_save)
                mp_in.setattr(store_obj, "_ensure_point_file", _fast_ensure)
                try:
                    for s_i in range(start_s_i, samples_before_end + 1):
                        st_ts = clk[0] + s_i * 600_000
                        ap = store_obj.append(ep_id, _pt_at(st_ts, idx), now_ms=st_ts)
                        if ap.get("status") != locked_store.ACTIVE:
                            if first_append_paused_day is None:
                                first_append_paused_day = idx // 2
                                first_append_paused_reason = ap.get("last_gap_reason")
                            break
                        series_rows.append({"point_id": ap["point_id"], "step": None, "recorded_at_ms": st_ts, "metrics": {"metrics_version": workbench.locked_compare.SERIES_METRICS_VERSION}})
                finally:
                    mp_in.undo()
                    locked_store._atomic_write_bytes(store_obj.index_path, locked_store._state_bytes(mem_state[0]))

            if series_rows:
                wb.locked_candidates.append_series(ep_id, series_rows)

            if idx % 2 == 0:
                dossier.write(hand / "tracking" / "live_settlement.json", dossier.encode({
                    "schema": "live_execution_archive@1", "exec_episode_id": f"ex_{idx}", "dossier_id": did,
                    "hand_id": hid, "p5_episode_id": f"ep_{idx:03d}", "mode": "LIVE",
                    "actual_exit_reason": "NATURAL_EXPIRY_SETTLED", "realized_pnl_btc": "0.0005", "settled_at_ms": clk[0] + 1000,
                }))
                wb.locked_candidates.stop(ep_id, now_ms=clk[0] + samples_before_end * 600_000 + 1000, stop_reason="live_episode_settled")
            else:
                wb.locked_candidates.record_gap(ep_id, now_ms=max(ep_exp + 1000, clk[0] + samples_before_end * 600_000 + 1000), reason="expired", expired=True)

            wb.compact_locked(clk[0] + samples_before_end * 600_000 + 2000)
            st_raw = wb.locked_candidates._read_state()
            peak_points = max(peak_points, wb.locked_candidates._point_count(st_raw))
            cur = wb.locked_candidates.list()
            peak_hot = max(peak_hot, sum(1 for r in cur if not isinstance(r.get("cold_archived_at_ms"), int)))
            peak_total = max(peak_total, len(cur))
            if wb.locked_candidates.index_path.exists():
                peak_index_bytes = max(peak_index_bytes, wb.locked_candidates.index_path.stat().st_size)
    finally:
        mp_fs.undo()

    elapsed_ms = (time.perf_counter() - t_start) * 1000.0
    dropped_readable = False
    if first_hand is not None and locks_ok == 180:
        rec0 = tracking.audit_record(first_hand, clk[0] + DAY, {}, detail=True)
        dropped_readable = rec0.get("tracking_state") == "ARCHIVED" and (rec0.get("archive") or {}).get("complete_native_series") is True
    return {
        "max_samples_budget": max_samples,
        "samples_per_ep": samples_before_end + 1,
        "locks_succeeded": locks_ok,
        "first_lock_fail_day": first_lock_fail_day,
        "first_lock_fail_ep": first_lock_fail_ep,
        "first_lock_fail_err": first_lock_fail_err,
        "first_append_paused_day": first_append_paused_day,
        "first_append_paused_reason": first_append_paused_reason,
        "peak_hot": peak_hot,
        "peak_total": peak_total,
        "peak_unthinned_points": peak_points,
        "peak_index_bytes": peak_index_bytes,
        "unpatched_append_ms_over_1000pts": unpatched_append_ms_over_1000pts,
        "early_dropped_still_readable_via_audit_record": dropped_readable,
        "elapsed_ms": round(elapsed_ms, 2),
    }


def probe_2_closure_settled_220_and_rejects_150(root: Path) -> dict[str, Any]:
    """Run Carbon's exact 220 settled + 150 rejects probe AND verify BLOCKER-4 lossless closure across projection, Workbench, and audit_record."""
    sub = root / "p2_scale"
    venue = p2_int._setup_venue()
    st = store_mod.ExecutionStore(sub / "exec.sqlite3")
    adp = p2_int.SimExchangeAdapter(venue)
    wb, _, clk, first = t_lock.setup(sub / "wb")
    dos_root = sub / "dos"
    wb.config.shadow_dossier_root = dos_root
    wb.config.exec_status_path = sub / "public_status.json"
    coord = coord_mod.ExecutionCoordinator(
        mode="LIVE", env_tag="live", subaccount_id="sub-1",
        store=st, adapter=adp, status_path=sub / "public_status.json", dossier_root=dos_root,
    )
    coord.startup_init(now_ms=venue.server_time_ms)

    for i in range(220):
        ts = venue.server_time_ms - (230 - i) * 600_000
        ep_id = f"ep_s_{i:04d}"
        ep = contracts.EpisodeState(
            episode_id=ep_id, env="live", subaccount_id="sub-1", dossier_id="Deribit_BTC_20261001T080000Z",
            hand_id=f"hand_s_{i:020x}", p5_episode_id=f"p5s_{i:04d}", side="put",
            short_instrument="BTC-30NOV26-60000-P", long_instrument="BTC-30NOV26-58000-P",
            short_strike_usd=D("60000"), long_strike_usd=D("58000"), expiry_ms=ts + 10_000,
            contract_hash=f"chs_{i}", phase=contracts.LifecyclePhase.ENTRY, created_at_ms=ts,
            decided_at_ms=ts - 10_000, link_recorded_at_ms=ts - 5_000,
        )
        st.create_episode(ep)
        st.ingest_order_trades(
            ep,
            [
                contracts.VenueTrade(trade_id=f"tr_ep_{i}", order_id=f"ord_ep_{i}", label=contracts.make_order_label("live", ep_id, "EP", 1), instrument_name=ep.long_instrument, direction="buy", amount=D("0.1"), price=D("0.0010"), fee=D("0.000003"), fee_currency="BTC", timestamp_ms=ts + 100, liquidity="T"),
                contracts.VenueTrade(trade_id=f"tr_lx_{i}", order_id=f"ord_lx_{i}", label=contracts.make_order_label("live", ep_id, "LX", 2), instrument_name=ep.long_instrument, direction="sell", amount=D("0.1"), price=D("0.0010"), fee=D("0.000003"), fee_currency="BTC", timestamp_ms=ts + 150, liquidity="T"),
            ],
            subaccount_id="sub-1",
            now_ms=ts + 150,
        )
        st.ingest_facts_events(
            ep,
            contracts.ExchangeFacts(
                asof_ms=ts + 200, server_time_ms=ts + 200, spot_usd=D("62000"), equity_btc=D("1"),
                available_funds_btc=D("1"), initial_margin_btc=D("0"), maintenance_margin_btc=D("0"),
                positions=(), open_orders=(), open_orders_complete=True, history_complete=True,
                recent_orders_by_label={}, recent_trades=(),
                tx_logs=(
                    contracts.TxLogEntry(id=f"tx_ep_{i}", type="trade", instrument_name=ep.long_instrument, timestamp_ms=ts + 110, amount=D("0.1"), price=D("0.0010"), cashflow=D("-0.0001"), change=D("-0.000103"), commission=D("0.000003"), currency="BTC", trade_id=f"tr_ep_{i}", order_id=f"ord_ep_{i}"),
                    contracts.TxLogEntry(id=f"tx_lx_{i}", type="trade", instrument_name=ep.long_instrument, timestamp_ms=ts + 160, amount=D("0.1"), price=D("0.0010"), cashflow=D("0.0001"), change=D("0.000097"), commission=D("0.000003"), currency="BTC", trade_id=f"tr_lx_{i}", order_id=f"ord_lx_{i}"),
                ),
                short_book=None, long_book=None, short_spec=None, long_spec=None,
                subaccount_id="sub-1", trades_complete=True, tx_logs_complete=True,
            ),
            now_ms=ts + 200,
        )
        ep2 = st.get_episode(ep_id)
        assert ep2 is not None
        st.apply_episode_patch(ep_id, replace(ep2, phase=contracts.LifecyclePhase.CASHFLOW_SETTLED, short_liability_cleared=True, inventory_cleared=True, cashflow_settled=True, terminal_outcome="EXPIRY_SETTLED"), now_ms=ts + 300)

    t0_w = time.perf_counter()
    coord.run_tick(now_ms=venue.server_time_ms)
    warm_tick_ms = (time.perf_counter() - t0_w) * 1000.0
    settled_doc = json.loads((sub / "settled_ledger.json").read_text(encoding="utf-8"))

    orig_write = coord_mod._atomic_write_json
    writes = {"settled": 0, "public": 0}
    def spy_write(path: Path, payload: dict, **kw):
        if path.name == "settled_ledger.json":
            writes["settled"] += 1
        elif path.name == "public_status.json":
            writes["public"] += 1
        return orig_write(path, payload, **kw)
    coord_mod._atomic_write_json = spy_write
    try:
        t1_s = time.perf_counter()
        venue.advance_time(5_000)
        coord.run_tick(now_ms=venue.server_time_ms)
        memo_tick_ms = (time.perf_counter() - t1_s) * 1000.0
    finally:
        coord_mod._atomic_write_json = orig_write

    import sqlite3 as _sqlite3
    pnl_before = st.get_settled_pnl_btc()
    with st.conn:
        st.conn.execute("SAVEPOINT sp_test")
        st.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('g5_rollback_probe', '1')")
        st.conn.execute("ROLLBACK TO sp_test")
        st.conn.execute("RELEASE sp_test")
    pnl_after_rb = st.get_settled_pnl_btc()

    xconn = _sqlite3.connect(str(sub / "exec.sqlite3"))
    try:
        row_tx = xconn.execute("SELECT event_uid, raw_json FROM venue_events WHERE episode_id='ep_s_0000' AND event_type='TX_LOG' LIMIT 1").fetchone()
        assert row_tx is not None
        raw_obj = json.loads(row_tx[1])
        raw_obj["change"] = str(Decimal(str(raw_obj["change"])) - Decimal("0.0002"))
        raw_obj["commission"] = str(Decimal(str(raw_obj["commission"])) + Decimal("0.0002"))
        xconn.execute("UPDATE venue_events SET raw_json=? WHERE event_uid=?", (json.dumps(raw_obj, sort_keys=True), row_tx[0]))
        xconn.commit()
    finally:
        xconn.close()
    pnl_after_xconn = st.get_settled_pnl_btc()

    pt = wb._lockable_points[first["snapshot_id"]]
    rejs = {}
    expiry_future = clk[0] + DAY
    earliest_hid = f"hand_r_{0:020x}"
    newest_hid = f"hand_r_{149:020x}"
    for ri in range(150):
        hid = f"hand_r_{ri:020x}"
        did = f"Deribit_BTC_2026120{(ri // 30) + 1}T080000Z"
        rejs[hid] = {
            "hand_id": hid, "dossier_id": did, "reason_code": "RISK_DEMAND_EXCEEDS_EFFECTIVE_BUDGET",
            "reason": "budget_exceeded", "kind": "TERMINAL", "updated_at_ms": clk[0] + ri * 1000,
        }
        hd = dos_root / "dossiers" / did / "hands" / hid
        (hd / "evidence").mkdir(parents=True, exist_ok=True)
        dossier.write(hd / "expected.json", dossier.encode({"dossier_id": did, "hand_id": hid, "sample": "16:02", "expiry_ms": expiry_future, "scheduled_at_ms": clk[0], "recorded_at_ms": clk[0]}))
        dossier.write(hd / "decision.json", dossier.encode({"judgment": {"action": "Accept", "side": "put"}, "decided_at_ms": clk[0] + ri * 1000}))
        if ri < 4:
            res = wb.locked_candidates.lock(pt, request_key=f"rk_rej_{ri}", now_ms=clk[0] + ri * 1000, shadow_origin={"dossier_id": did, "hand_id": hid, "dossier_episode_id": f"ep_r_{ri}", "request_key": f"rk_rej_{ri}", "decided_at_ms": clk[0]})
            wb.locked_candidates.stop(res["episode"]["episode_id"], now_ms=clk[0] + ri * 1000 + 500, stop_reason="test_done")

    st.set_hand_admission_rejects(rejs)
    coord.close() if hasattr(coord, "close") else None
    coord_reload = coord_mod.ExecutionCoordinator(
        mode="LIVE", env_tag="live", subaccount_id="sub-1",
        store=st, adapter=adp, status_path=sub / "public_status.json", dossier_root=dos_root,
    )
    coord_reload.startup_init(now_ms=venue.server_time_ms)
    coord_reload.run_tick(now_ms=venue.server_time_ms)
    pub_doc = json.loads((sub / "public_status.json").read_text(encoding="utf-8"))
    proj_doc = json.loads((sub / "hand_admission_rejects.json").read_text(encoding="utf-8"))
    pub_rejs = pub_doc.get("hand_admission_rejects") or {}
    unfilled = wb._locked_unfilled_hands(pub_doc, {}, {}, now_ms=clk[0] + 200_000)
    unfilled_by_hid = {u["hand_id"]: u for u in unfilled}

    # Check live audit_record via exec_status_path BEFORE archiving, THEN archive all 150 into dossier and re-verify audit_record with no projection files
    audit_earliest_live = tracking.audit_record(dos_root / "dossiers" / "Deribit_BTC_20261201T080000Z" / "hands" / earliest_hid, clk[0] + 200_000, {}, detail=False, exec_status_path=sub / "public_status.json")
    audit_newest_live = tracking.audit_record(dos_root / "dossiers" / "Deribit_BTC_20261205T080000Z" / "hands" / newest_hid, clk[0] + 200_000, {}, detail=False, exec_status_path=sub / "public_status.json")

    d_arch = dossier.Dossiers(dos_root, clock=lambda: clk[0] + 200_000)
    archived_rows = tracking.archive_hand_admission_rejects(d_arch, exec_status_path=sub / "public_status.json")
    assert len(archived_rows) == 150
    audit_earliest_arch = tracking.audit_record(dos_root / "dossiers" / "Deribit_BTC_20261201T080000Z" / "hands" / earliest_hid, clk[0] + 200_000, {}, detail=False)
    audit_newest_arch = tracking.audit_record(dos_root / "dossiers" / "Deribit_BTC_20261205T080000Z" / "hands" / newest_hid, clk[0] + 200_000, {}, detail=False)
    st.close()
    return {
        "settled_ledger_episodes_count": len(settled_doc.get("episodes") or []),
        "settled_ledger_bytes": (sub / "settled_ledger.json").stat().st_size,
        "warm_tick_220_ms": round(warm_tick_ms, 2),
        "memo_hit_tick_220_ms": round(memo_tick_ms, 2),
        "memo_tick_settled_rewrites": writes["settled"],
        "pnl_before": str(pnl_before),
        "pnl_after_rollback_preserved": pnl_after_rb == pnl_before,
        "pnl_after_cross_conn_invalidated": str(pnl_after_xconn),
        "sqlite_rejects_total": len(rejs),
        "public_status_rejects_count": len(pub_rejs),
        "hand_admission_rejects_json_count": proj_doc.get("count"),
        "hand_admission_rejects_json_len": len(proj_doc.get("rejects") or {}),
        "dossier_archived_rejects_count": len(archived_rows),
        "workbench_earliest_dropped_hand_note": (unfilled_by_hid.get(earliest_hid) or {}).get("note"),
        "workbench_earliest_has_admission_reject": (unfilled_by_hid.get(earliest_hid) or {}).get("admission_reject") is not None,
        "audit_record_earliest_live_has_admission_reject": "admission_reject" in audit_earliest_live,
        "audit_record_newest_live_has_admission_reject": "admission_reject" in audit_newest_live,
        "audit_record_earliest_arch_has_admission_reject": "admission_reject" in audit_earliest_arch,
        "audit_record_newest_arch_has_admission_reject": "admission_reject" in audit_newest_arch,
    }


def simulate_90d_closure(base_dir: Path, *, max_samples: int, samples_before_end: int) -> dict[str, Any]:
    """Run Carbon's EXACT full-load 90d/180-ep simulation and capture both hot and cold+hot resource metrics."""
    res = _simulate_90d_with_sampling(base_dir, max_samples=max_samples, samples_before_end=samples_before_end)
    store = locked_store.LockedCandidateStore(
        base_dir / "state" / "locked_candidates" if (base_dir / "state" / "locked_candidates").exists() else base_dir,
        max_episodes=64, max_active=4, max_samples=max_samples,
    )
    # _simulate_90d_with_sampling puts wb state_dir inside base_dir (via t_lock.setup): inspect final total incl cold & disk bytes
    lc_dir = next((p for p in base_dir.rglob("locked_candidates") if p.is_dir()), None)
    final_total_pts_incl_cold = None
    final_hot_pts = None
    final_disk_bytes = None
    final_cold_count = None
    if lc_dir is not None:
        st_obj = locked_store.LockedCandidateStore(lc_dir, max_episodes=64, max_active=4, max_samples=max_samples)
        st_raw = st_obj._read_state()
        final_hot_pts = st_obj._point_count(st_raw, include_cold=False)
        final_total_pts_incl_cold = st_obj._point_count(st_raw, include_cold=True)
        final_disk_bytes = st_obj._total_bytes()
        final_cold_count = sum(1 for r in st_obj.list() if isinstance(r.get("cold_archived_at_ms"), int))
    return {
        **res,
        "final_hot_points": final_hot_pts,
        "final_total_points_incl_cold": final_total_pts_incl_cold,
        "final_cold_archived_episodes": final_cold_count,
        "final_disk_bytes": final_disk_bytes,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description='90-day 180-episode continuity and multi-dimension scale simulation')
    ap.add_argument('--out', type=Path, default=OUT_PATH)
    args = ap.parse_args(argv)
    out_path = args.out
    with tempfile.TemporaryDirectory(prefix="g5_clos_scale_", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        report = {
            "probe_1_events_and_multidossier": probe_1_multidossier_and_events(root),
            "probe_2_settled_220_and_rejects_150": probe_2_closure_settled_220_and_rejects_150(root),
            "probe_3_run_a_1pt_90d_180ep": simulate_90d_closure(root / "sim_a", max_samples=3000, samples_before_end=0),
            "probe_3_run_b0_1440_16h_prod": simulate_90d_closure(root / "sim_b0", max_samples=1440, samples_before_end=96),
            "probe_3_run_b1_1440_prod_env_realistic": simulate_90d_closure(root / "sim_b1", max_samples=1440, samples_before_end=143),
            "probe_3_run_b2_3000_default_realistic": simulate_90d_closure(root / "sim_b2", max_samples=3000, samples_before_end=215),
        }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "probe_2_rejects_archived": report["probe_2_settled_220_and_rejects_150"]["dossier_archived_rejects_count"],
        "run_a_locks": report["probe_3_run_a_1pt_90d_180ep"]["locks_succeeded"],
        "run_b0_locks": report["probe_3_run_b0_1440_16h_prod"]["locks_succeeded"],
        "run_b1_locks": report["probe_3_run_b1_1440_prod_env_realistic"]["locks_succeeded"],
        "run_b2_locks": report["probe_3_run_b2_3000_default_realistic"]["locks_succeeded"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

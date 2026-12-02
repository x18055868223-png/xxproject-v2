"""Phase 1 tests: coordinator real-time scan scoping, call-local legacy dedup, and reject-reason isolation."""
from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import threading
import time
from typing import Any
from urllib.request import Request, urlopen

import pytest

from tools import astra_exec_contracts_v1 as contracts
from tools import astra_exec_store_v1 as store_mod
from tools import astra_execution_coordinator_v1 as coord_mod
from tools import astra_player_condition_v1 as cond_mod
from tools import astra_player_dossier_v1 as dos_mod
from tools import astra_player_tracking_v13 as trk_mod
import test_astra_exec_p2_integration as p2_int
import test_p5_exec_unified_joint as joint
from tests import test_player_e2e_robustness_matrix as p5_e2e

M = 60_000


def _append_legacy_m1_events(
    *,
    ep_dir: Path,
    hand_id: str,
    dossier_id: str,
    p5_ep_id: str,
    count: int,
    strip_inline: bool = True,
) -> None:
    """Create `count` authentic native CONDITION_TRIGGERED events; optionally strip inline binding to exercise legacy path."""
    if strip_inline:
        ep_json = ep_dir / "episode.json"
        ep_meta = json.loads(ep_json.read_text(encoding="utf-8"))
        ep_meta.pop("frozen_condition_sha256", None)
        ep_json.write_text(json.dumps(ep_meta, sort_keys=True), encoding="utf-8")

    frozen = dos_mod.read(ep_dir / "condition.json")
    contract = frozen["contract"]
    first_tick = int(frozen["check_clock"]["first_at_ms"])
    interval = int(frozen["check_clock"]["interval_ms"])
    entry_ms = int(frozen["entry_at_ms"])
    start_pt = ((entry_ms // M) + 1) * M
    price = contract["short_strike_usd"] + (-1 if contract["side"] == "put" else 1)
    max_k = max(1, (int(contract["expiry_ms"]) - first_tick - interval) // interval)

    ev_dir = ep_dir / "events"
    ev_dir.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        k = (i % max_k) % 20
        obs = first_tick + k * interval
        avail = obs + 1_000 + i
        rec = avail + 500
        path_obj = {
            "expiry_ms": contract["expiry_ms"],
            "index_name": "btc_usd",
            "points": [[t, price] for t in range(start_pt, obs + 1, M)],
            "seq": i,
        }
        result = cond_mod.check_condition(ep_dir / "condition.json", path_obj, obs)
        assert result["status"] == "triggered", result
        if strip_inline:
            ev_id = dos_mod.identity("check", obs, path_obj, avail)
            ev_doc = {
                "version": "1.3",
                "event_id": ev_id,
                "kind": "CONDITION_TRIGGERED",
                "dossier_id": dossier_id,
                "episode_id": p5_ep_id,
                "scope": "AFTER_ENTRY_OR_UNCLOCKED",
                "mode": "SHADOW_ONLY",
                "observed_at_ms": obs,
                "available_at_ms": avail,
                "recorded_at_ms": rec,
                "body": {
                    "result": result,
                    "path_used": path_obj,
                    "hand_id": hand_id,
                },
            }
        else:
            binding = dos_mod.mechanical_condition_binding(ep_dir, frozen)
            ev_id = dos_mod.identity("check", obs, path_obj, avail, result, binding)
            ev_doc = {
                "version": "1.3",
                "event_id": ev_id,
                "kind": "CONDITION_TRIGGERED",
                "dossier_id": dossier_id,
                "episode_id": p5_ep_id,
                "scope": "AFTER_ENTRY_OR_UNCLOCKED",
                "mode": "SHADOW_ONLY",
                "observed_at_ms": obs,
                "available_at_ms": avail,
                "recorded_at_ms": rec,
                "body": {
                    "result": result,
                    "path_used": path_obj,
                    "hand_id": hand_id,
                    "mechanical_condition": binding,
                },
            }
        (ev_dir / f"{ev_id}.json").write_text(json.dumps(ev_doc, sort_keys=True), encoding="utf-8")


def _count_files(root: Path) -> int:
    return sum(1 for p in root.rglob("*") if p.is_file())


def test_legacy_m1_perf_o1_realtime_and_full_unfiltered_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real-time idle tick/poll must do zero legacy M1 auth on expired hands, while unfiltered scan retains full checks."""
    monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(tmp_path / "usage.json"))
    slot_0, _exp_ms, _spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
    accept_put = p5_e2e._strict_p5_reply_text(
        "## Accept / Put",
        short_strike=60_000,
        long_strike=58_000,
        require_outside_at_t0=True,
    )
    _, d_obj, _, dos_root, hand_dir, ep_dir, cond, _, _, leg_hand_id = joint._make_real_p5_accept(
        tmp_path / "p5", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="legacy_perf"
    )
    leg_dos_id = ep_dir.parent.parent.name
    _append_legacy_m1_events(
        ep_dir=ep_dir,
        hand_id=leg_hand_id,
        dossier_id=leg_dos_id,
        p5_ep_id=ep_dir.name,
        count=200,
        strip_inline=True,
    )
    before_files = _count_files(dos_root)

    after_exp = int(cond["expiry_ms"]) + 10 * M
    venue = p2_int._setup_venue(
        t0=after_exp,
        expiry_ms=after_exp + 24 * 60 * M,
        short_inst="BTC-30NOV26-60000-P",
        long_inst="BTC-30NOV26-58000-P",
        short_strike=60_000,
        long_strike=58_000,
    )
    st, _, coord = joint._new_armed_coord(tmp_path / "exec", venue, dos_root)
    try:
        counts = {"check_condition": 0, "mech_binding": 0}
        orig_cc = dos_mod.condition.check_condition
        orig_mb = dos_mod.mechanical_condition_binding

        def count_cc(*args: Any, **kwargs: Any) -> Any:
            counts["check_condition"] += 1
            return orig_cc(*args, **kwargs)

        def count_mb(*args: Any, **kwargs: Any) -> Any:
            counts["mech_binding"] += 1
            return orig_mb(*args, **kwargs)

        monkeypatch.setattr(dos_mod.condition, "check_condition", count_cc)
        monkeypatch.setattr(dos_mod, "mechanical_condition_binding", count_mb)

        # 1. Real-time IDLE run_tick: zero legacy M1 auth, well under 500ms, files untouched
        t0 = time.perf_counter()
        status = coord.run_tick(now_ms=after_exp)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert status["lifecycle_view"] == "IDLE"
        assert counts == {"check_condition": 0, "mech_binding": 0}
        assert elapsed_ms < 500.0
        assert _count_files(dos_root) == before_files

        # 2. Real-time 0.5s idle wakeups across 30s: zero legacy M1 auth
        coord._wake_event.clear()
        base_poll = coord._last_venue_poll_ms
        for w in range(1, 20):
            assert coord.should_poll_now(now_ms=base_poll + w * 500) is False
        assert counts == {"check_condition": 0, "mech_binding": 0}

        # 3. Unfiltered scan_p5_dossier_root retains 100% per-event check_condition & call-local binding dedup
        contracts_map, _ = coord_mod.scan_p5_dossier_root(dos_root)
        assert leg_hand_id in contracts_map
        assert len(contracts_map[leg_hand_id].mechanical_checks) == 200
        assert counts == {"check_condition": 200, "mech_binding": 1}

        # 4. Direct read_hand_p5_state retains full check verification
        counts["check_condition"] = 0
        counts["mech_binding"] = 0
        direct = coord_mod.read_hand_p5_state(
            dos_root,
            dossier_id=leg_dos_id,
            hand_id=leg_hand_id,
            p5_episode_id=ep_dir.name,
        )
        assert direct is not None and len(direct.mechanical_checks) == 200
        assert counts == {"check_condition": 200, "mech_binding": 1}
    finally:
        st.close()


def test_fresh_candidate_admission_with_historical_clutter_and_throttle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Expired historical legacy hands never block admitting a fresh hand; 5s idle throttle & clock regression both work."""
    monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(tmp_path / "usage.json"))
    slot_0, _exp_ms, _spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
    accept_put = p5_e2e._strict_p5_reply_text(
        "## Accept / Put",
        short_strike=60_000,
        long_strike=58_000,
        require_outside_at_t0=True,
    )
    _, _, _, dos_root, _, leg_ep_dir, leg_cond, _, _, leg_hand_id = joint._make_real_p5_accept(
        tmp_path / "p5_hist", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="hist"
    )
    leg_dos_id = leg_ep_dir.parent.parent.name
    _append_legacy_m1_events(
        ep_dir=leg_ep_dir,
        hand_id=leg_hand_id,
        dossier_id=leg_dos_id,
        p5_ep_id=leg_ep_dir.name,
        count=40,
        strip_inline=True,
    )

    t_now = int(leg_cond["expiry_ms"]) + 5 * M
    fresh_exp = t_now + 24 * 60 * M
    venue = p2_int._setup_venue(
        t0=t_now,
        expiry_ms=fresh_exp,
        short_inst="BTC-27NOV26-60000-P",
        long_inst="BTC-27NOV26-58000-P",
        short_strike=60_000,
        long_strike=58_000,
    )
    st, _, coord = joint._new_armed_coord(tmp_path / "exec", venue, dos_root)
    try:
        # Initial idle tick sees only expired historical clutter -> stays IDLE and sets _last_idle_fast_scan_ms = t_now
        coord.run_tick(now_ms=t_now)
        assert st.get_active_episode() is None
        coord._wake_event.clear()

        # Drop fresh valid candidate within 180s TTL
        fresh_hand = "hand_fresh_phase1_001"
        p2_int._build_p5_dossier(
            dos_root,
            dossier_id="Deribit_BTC_20261126T120000Z",
            hand_id=fresh_hand,
            ep_id="episode_fresh_001",
            short_inst="BTC-27NOV26-60000-P",
            long_inst="BTC-27NOV26-58000-P",
            short_strike=60_000,
            long_strike=58_000,
            expiry_ms=fresh_exp,
            decided_at_ms=t_now - 10_000,
        )

        # Within 5s window: throttled to False (saves idle scans)
        assert coord.should_poll_now(now_ms=t_now + 1_000) is False
        # At +5s: fast poll picks up the fresh candidate well inside 180s TTL
        assert coord.should_poll_now(now_ms=t_now + 5_000) is True
        # Clock regression below _last_idle_fast_scan_ms still resets cleanly instead of deadlocking fast poll
        coord._last_idle_fast_scan_ms = t_now + 20_000
        assert coord.should_poll_now(now_ms=t_now + 2_000) is True

        # run_tick admits the fresh hand cleanly
        status = coord.run_tick(now_ms=t_now + 6_000)
        ep = st.get_active_episode()
        assert ep is not None and ep.hand_id == fresh_hand
        assert status["active_episode"]["hand_id"] == fresh_hand

        # Restart recovery on same store + dossier_root restores active episode cleanly
        coord_restarted = coord_mod.ExecutionCoordinator(
            mode="TESTNET",
            env_tag="tn",
            subaccount_id="sub-tn-1",
            store=st,
            adapter=p2_int.SimExchangeAdapter(venue),
            status_path=tmp_path / "exec" / "public_status_restarted.json",
            dossier_root=dos_root,
            config=coord.config,
        )
        coord_restarted.startup_init(now_ms=t_now + 6_500)
        assert st.get_active_episode() is not None
        assert st.get_active_episode().hand_id == fresh_hand  # type: ignore[union-attr]
    finally:
        st.close()


def test_last_reject_reason_no_expired_pollution_and_unexpired_m1_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Expired/consumed revoked hands must not pollute _last_reject_reason, while unexpired legacy M1 & shadow terminal still enforce."""
    t_now = 1_795_450_340_000
    cur_exp = t_now + 24 * 60 * M
    venue = p2_int._setup_venue(t0=t_now, expiry_ms=cur_exp)
    st, _, coord, dos_root = p2_int._new_coord(tmp_path, venue)
    try:
        # 1. Expired revoked historical hand -> run_tick clears / does not set _last_reject_reason
        p2_int._build_p5_dossier(
            dos_root,
            dossier_id="Deribit_BTC_20261124T080000Z",
            hand_id="hand_old_expired_revoked",
            ep_id="episode_old_expired_revoked",
            expiry_ms=t_now - M,
            decided_at_ms=t_now - 2 * M,
        )
        p2_int._write_p5_event(
            dos_root,
            kind="AI_REVOKE",
            dossier_id="Deribit_BTC_20261124T080000Z",
            ep_id="episode_old_expired_revoked",
            ts_ms=t_now - 90_000,
        )
        res = coord.run_tick(now_ms=t_now)
        assert res["capital_policy"]["last_reject_reason"] is None

        # 2. Unexpired revoked hand legitimately sets P5_ALREADY_REVOKED, then clears once expired
        unexp_exp = t_now + 2 * M
        p2_int._build_p5_dossier(
            dos_root,
            dossier_id="Deribit_BTC_20261125T080000Z",
            hand_id="hand_unexp_revoked",
            ep_id="episode_unexp_revoked",
            expiry_ms=unexp_exp,
            decided_at_ms=t_now - 10_000,
        )
        p2_int._write_p5_event(
            dos_root,
            kind="AI_REVOKE",
            dossier_id="Deribit_BTC_20261125T080000Z",
            ep_id="episode_unexp_revoked",
            ts_ms=t_now - 5_000,
        )
        res2 = coord.run_tick(now_ms=t_now + 1_000)
        assert res2["capital_policy"]["last_reject_reason"] == "P5_ALREADY_REVOKED"

        # Once its option expiry passes, no live candidate remains -> clears stale reject pollution
        res3 = coord.run_tick(now_ms=unexp_exp + 1_000)
        assert res3["capital_policy"]["last_reject_reason"] is None

        # 3. Unexpired hand with stripped legacy M1 CONDITION_TRIGGERED IS still refused
        monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(tmp_path / "usage_cur.json"))
        slot_0, _exp_ms, _spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
        accept_put = p5_e2e._strict_p5_reply_text(
            "## Accept / Put",
            short_strike=60_000,
            long_strike=58_000,
            require_outside_at_t0=True,
        )
        _, _, _, cur_dos_root, _, cur_ep_dir, cur_cond, cur_clk, _, cur_hand_id = joint._make_real_p5_accept(
            tmp_path / "p5_cur", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="cur_m1"
        )
        _append_legacy_m1_events(
            ep_dir=cur_ep_dir,
            hand_id=cur_hand_id,
            dossier_id=cur_ep_dir.parent.parent.name,
            p5_ep_id=cur_ep_dir.name,
            count=1,
            strip_inline=True,
        )
        cur_now = cur_clk[0]
        cur_venue = p2_int._setup_venue(
            t0=cur_now,
            expiry_ms=int(cur_cond["expiry_ms"]),
            short_inst="BTC-27NOV26-60000-P",
            long_inst="BTC-27NOV26-58000-P",
            short_strike=60_000,
            long_strike=58_000,
        )
        st2, _, coord2 = joint._new_armed_coord(tmp_path / "exec2", cur_venue, cur_dos_root)
        try:
            res_m1 = coord2.run_tick(now_ms=cur_now)
            assert st2.get_active_episode() is None
            assert res_m1["capital_policy"]["last_reject_reason"] == "P5_PRE_ENTRY_CONDITION_TRIGGERED"
        finally:
            st2.close()
    finally:
        st.close()


def test_active_episode_unsettled_expired_and_tp_managed_fast_wake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Active episode (including TP_MANAGED & past-expiry unsettled cashflow_settled=0) still gets 0.5s wakeups & direct M1 read."""
    monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(tmp_path / "usage.json"))
    slot_0, _exp_ms, _spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
    accept_put = p5_e2e._strict_p5_reply_text(
        "## Accept / Put",
        short_strike=60_000,
        long_strike=58_000,
        require_outside_at_t0=True,
    )
    _, _, _, dos_root, _, ep_dir, cond, clk, _, hand_id = joint._make_real_p5_accept(
        tmp_path / "p5_act", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="act"
    )
    t0 = clk[0]
    exp_ms = int(cond["expiry_ms"])
    venue = joint._new_venue_from_p5_contract(cond, now_ms=t0, spot_usd=62785.0)
    st, _, coord = joint._new_armed_coord(tmp_path / "exec", venue, dos_root)
    try:
        # Admit & drive into TP_MANAGED (both EP & ES fill)
        res = p2_int._drive(coord, venue, cond["short_instrument"], cond["long_instrument"], n=6, dt_ms=100)
        ep = st.get_active_episode()
        assert ep is not None and ep.hand_id == hand_id
        assert ep.cashflow_settled is False

        # Advance to after first M1 check grid point and establish a fresh venue poll timestamp
        t_active = t0 + 6 * M
        venue.advance_time(t_active - venue.server_time_ms)
        p2_int._refresh_books(venue, cond["short_instrument"], cond["long_instrument"])
        res = coord.run_tick(now_ms=t_active)
        ep = st.get_active_episode()
        assert ep is not None and ep.hand_id == hand_id and ep.cashflow_settled is False

        # Even inside 30s idle interval, an active episode with a due legacy M1 trigger wakes on 0.5s should_poll_now
        _append_legacy_m1_events(
            ep_dir=ep_dir,
            hand_id=hand_id,
            dossier_id=ep.dossier_id,
            p5_ep_id=ep.p5_episode_id,
            count=1,
            strip_inline=True,
        )
        coord._wake_event.clear()
        t_wake = coord._last_venue_poll_ms + 500
        assert coord.should_poll_now(now_ms=t_wake) is True

        # Past option expiry while unsettled (cashflow_settled=0): still returned by get_active_episode,
        # read_hand_p5_state, coordinator tick, and restart recovery
        after_exp = exp_ms + 10 * M
        venue.advance_time(after_exp - venue.server_time_ms)
        tick_after_exp = coord.run_tick(now_ms=after_exp)
        ep_after = st.get_active_episode()
        assert ep_after is not None and ep_after.hand_id == hand_id and ep_after.cashflow_settled is False
        p5_direct = coord_mod.read_hand_p5_state(
            dos_root,
            dossier_id=ep.dossier_id,
            hand_id=ep.hand_id,
            p5_episode_id=ep.p5_episode_id,
        )
        assert p5_direct is not None and p5_direct.condition_triggered is True
        coord_restarted = coord_mod.ExecutionCoordinator(
            mode="TESTNET",
            env_tag="tn",
            subaccount_id="sub-tn-1",
            store=st,
            adapter=p2_int.SimExchangeAdapter(venue),
            status_path=tmp_path / "exec" / "public_status_after_exp.json",
            dossier_root=dos_root,
            config=coord.config,
        )
        coord_restarted.startup_init(now_ms=after_exp + 500)
        ep_recovered = st.get_active_episode()
        assert ep_recovered is not None and ep_recovered.hand_id == hand_id and ep_recovered.cashflow_settled is False
        assert tick_after_exp["lifecycle_view"] in {"ENTRY", "TP_MANAGED", "RESIDUAL_PROTECTION", "EXIT_LATCHED"}
        assert res["lifecycle_view"] in {"ENTRY", "TP_MANAGED", "RESIDUAL_PROTECTION", "EXIT_LATCHED"}
    finally:
        st.close()


def test_concurrent_daemon_control_server_stays_fresh_under_legacy_clutter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent /health-fresh and /capital-policy stay sub-second and non-STALE under legacy clutter."""
    monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(tmp_path / "usage.json"))
    slot_0, _exp_ms, _spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
    accept_put = p5_e2e._strict_p5_reply_text(
        "## Accept / Put",
        short_strike=60_000,
        long_strike=58_000,
        require_outside_at_t0=True,
    )
    _, _, _, dos_root, _, ep_dir, cond, _, _, leg_hand_id = joint._make_real_p5_accept(
        tmp_path / "p5_ctrl", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="ctrl"
    )
    _append_legacy_m1_events(
        ep_dir=ep_dir,
        hand_id=leg_hand_id,
        dossier_id=ep_dir.parent.parent.name,
        p5_ep_id=ep_dir.name,
        count=200,
        strip_inline=True,
    )
    real_time_fn = time.time
    offset_s = max(0.0, (int(cond["expiry_ms"]) + 10 * M) / 1000.0 - real_time_fn())
    if offset_s > 0.0:
        monkeypatch.setattr(coord_mod.time, "time", lambda: real_time_fn() + offset_s)
    now_wall = int(coord_mod.time.time() * 1000)
    assert now_wall > int(cond["expiry_ms"])
    venue = p2_int._setup_venue(
        t0=now_wall,
        expiry_ms=now_wall + 24 * 60 * M,
        short_inst="BTC-27NOV26-60000-P",
        long_inst="BTC-27NOV26-58000-P",
        short_strike=60_000,
        long_strike=58_000,
    )
    venue.get_server_time = lambda: int(coord_mod.time.time() * 1000)  # type: ignore[method-assign]
    st, _, coord = joint._new_armed_coord(tmp_path / "exec", venue, dos_root)
    coord.run_tick(now_ms=now_wall)
    coord._wake_event.clear()

    # Pending control op causes immediate fast bail in should_poll_now
    coord._pending_control_ops = 1
    try:
        assert coord.should_poll_now(now_ms=now_wall + 60_000) is False
    finally:
        coord._pending_control_ops = 0

    srv, _ = coord_mod.start_control_server(coord, expected_token="phase1_tok", port=0)
    ctrl_url = f"http://127.0.0.1:{srv.server_port}"
    stop_flag = threading.Event()
    loop_errors: list[str] = []

    def _worker() -> None:
        while not stop_flag.is_set():
            try:
                if coord.should_poll_now():
                    coord.run_tick()
            except Exception as exc:
                loop_errors.append(repr(exc))
            coord._wake_event.wait(timeout=0.05)

    th = threading.Thread(target=_worker, daemon=True)
    th.start()
    try:
        for i in range(4):
            t0 = time.perf_counter()
            req = Request(f"{ctrl_url}/health-fresh", headers={"Authorization": "Bearer phase1_tok"})
            with urlopen(req, timeout=5.0) as resp:
                h_doc = json.loads(resp.read().decode("utf-8"))
            lat_ms = (time.perf_counter() - t0) * 1000.0
            assert lat_ms < 500.0
            assert h_doc["health"] != "STALE"

            req2 = Request(
                f"{ctrl_url}/capital-policy",
                data=json.dumps(
                    {"entry_armed": True, "budget_cap_btc": "0.50", "max_qty_btc": "0.2", "operator": f"p1_{i}"}
                ).encode("utf-8"),
                headers={"Authorization": "Bearer phase1_tok", "Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req2, timeout=5.0) as resp2:
                c_doc = json.loads(resp2.read().decode("utf-8"))
            assert c_doc["ok"] is True
        assert loop_errors == []
    finally:
        stop_flag.set()
        coord._wake_event.set()
        th.join(timeout=10.0)
        srv.shutdown()
        srv.server_close()
        st.close()


def test_phase1_invariants_preserved(tmp_path: Path) -> None:
    """Confirm no persistent _cached_contracts attribute and STALE/TTL config constants remain intact."""
    venue = p2_int._setup_venue()
    st, _, coord, _ = p2_int._new_coord(tmp_path, venue)
    try:
        assert not hasattr(coord, "_cached_contracts")
        assert coord.config.max_decision_age_ms == 180_000
        assert coord.config.status_warn_age_ms == 15_000
        assert coord.config.status_stale_age_ms == 45_000
    finally:
        st.close()

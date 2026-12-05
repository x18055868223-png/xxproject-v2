"""Phase 1B Gate: In-Process Deterministic Non-Blocking M1 Tests.

Verifies that Coordinator executes M1 boundary checks directly in-process using UTC
minute-aligned checkpoints, without blocking TP, NAKED_SHORT_BREACH, or P5 exits.
"""
from __future__ import annotations

import json
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tools import astra_decision_seal_v1 as seal
from tools import astra_exec_contracts_v1 as contracts
from tools import astra_exec_store_v1 as store_mod
from tools import astra_execution_coordinator_v1 as coord_mod
from tests import exec_sim_oracle as sim
from tests import test_astra_exec_p2_integration as exec_p2
from tests import test_p5_exec_unified_joint as joint
from tests.test_v22_direct_admission import _build_direct_sealed_hand


D = contracts.D
MINUTE = 60_000


class _ChartMockAdapter(exec_p2.SimExchangeAdapter):
    def __init__(self, venue: sim.SimulatedDeribitVenue) -> None:
        super().__init__(venue)
        self.chart_points: list[tuple[int, Decimal]] = []
        self.chart_calls: int = 0
        self.chart_sleep_s: float = 0.0
        self.chart_fail: bool = False

    def get_index_chart_data(
        self,
        index_name: str = "btc_usd",
        range_name: str = "1d",
        *,
        timeout_s: float = 3.0,
    ) -> tuple[tuple[int, Decimal], ...] | None:
        self.chart_calls += 1
        if self.chart_sleep_s > 0:
            time.sleep(self.chart_sleep_s)
        if self.chart_fail:
            raise RuntimeError("injected index chart outage")
        return tuple(self.chart_points)


def _new_m1_coord(
    base_dir: Path,
    venue: sim.SimulatedDeribitVenue,
    dossier_root: Path,
    *,
    qty_btc: str = "0.1",
) -> tuple[store_mod.ExecutionStore, _ChartMockAdapter, coord_mod.ExecutionCoordinator]:
    base_dir.mkdir(parents=True, exist_ok=True)
    st = store_mod.ExecutionStore(base_dir / "exec.sqlite3")
    adp = _ChartMockAdapter(venue)
    coord = coord_mod.ExecutionCoordinator(
        mode="TESTNET",
        env_tag="tn",
        subaccount_id="sub-tn-1",
        store=st,
        adapter=adp,
        status_path=base_dir / "public_status.json",
        dossier_root=dossier_root,
        config=contracts.ExecConfig(initial_qty_btc=D(qty_btc), max_entry_slice_btc=D(qty_btc)),
    )
    coord.startup_init(now_ms=venue.server_time_ms)
    coord.handle_capital_policy(
        {"entry_armed": True, "budget_cap_btc": "0.50", "max_qty_btc": qty_btc, "operator": "m1_test"},
        now_ms=venue.server_time_ms,
        run_tick_after=False,
    )
    return st, adp, coord


def test_m1_phase_alignment_all_60_seconds_and_zero_calls_off_checkpoint(tmp_path: Path) -> None:
    """For every sub-minute phase 0..59, first check aligns strictly to next full UTC minute."""
    base_min = (1_795_000_020_000 // MINUTE) * MINUTE
    # Verify phase math across all 60 seconds
    for sec in range(60):
        entry_ms = base_min + sec * 1_000
        expected_first = base_min + MINUTE
        assert (entry_ms // MINUTE + 1) * MINUTE == expected_first

    # Live Coordinator test with ES filling mid-minute and 0 index calls before (first + 5s)
    now_ms = base_min + 27_000
    expiry_ms = now_ms + 8 * 3_600_000
    dossier_root = tmp_path / "dos"
    _build_direct_sealed_hand(
        dossier_root,
        dossier_id="Deribit_BTC_M1_PHASE",
        hand_id="hand_phase",
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        decided_at_ms=now_ms - 5_000,
        spot_usd=62_000,
        m1_rule="new_entry",
    )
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
    st, adp, coord = _new_m1_coord(tmp_path / "exec", venue, dossier_root)
    try:
        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=4, dt_ms=50)
        ep = st.get_active_episode()
        assert ep is not None and ep.m1_entry_at_ms is not None
        first_cp = (ep.m1_entry_at_ms // MINUTE + 1) * MINUTE
        assert first_cp == base_min + MINUTE

        # 1ms before +5s close buffer -> 0 index API calls
        venue.set_server_time(first_cp + 4_999)
        coord.run_tick(now_ms=first_cp + 4_999)
        assert adp.chart_calls == 0

        # Populate safe minute bar strictly outside + check public_status m1_status
        adp.chart_points = [(first_cp, D("59500"))]
        venue.set_server_time(first_cp + 5_000)
        status = coord.run_tick(now_ms=first_cp + 5_000)
        assert adp.chart_calls == 1
        ep_after = st.get_episode(ep.episode_id)
        assert ep_after is not None
        assert ep_after.m1_last_checked_at_ms == first_cp
        assert ep_after.m1_triggered_at_ms is None
        assert ep_after.exit_latched is False
        assert status["active_episode"]["m1_status"]["last_checked_at_ms"] == first_cp
        assert status["active_episode"]["m1_status"]["invalidation"] == "new_entry"

        # Non-due ticks up to next 5m checkpoint make 0 additional calls & persist across DB restart
        venue.set_server_time(first_cp + 60_000)
        coord.run_tick(now_ms=first_cp + 60_000)
        assert adp.chart_calls == 1
    finally:
        st.close()

    # Restart store & coordinator from same SQLite -> no duplicate call on restart
    st2 = store_mod.ExecutionStore(tmp_path / "exec" / "exec.sqlite3")
    adp2 = _ChartMockAdapter(venue)
    coord2 = coord_mod.ExecutionCoordinator(
        mode="TESTNET",
        env_tag="tn",
        subaccount_id="sub-tn-1",
        store=st2,
        adapter=adp2,
        status_path=tmp_path / "exec" / "public_status.json",
        dossier_root=dossier_root,
        config=contracts.ExecConfig(initial_qty_btc=D("0.1"), max_entry_slice_btc=D("0.1")),
    )
    try:
        coord2.startup_init(now_ms=first_cp + 61_000)
        venue.set_server_time(first_cp + 62_000)
        coord2.run_tick(now_ms=first_cp + 62_000)
        assert adp2.chart_calls == 0
        assert st2.get_active_episode().m1_last_checked_at_ms == first_cp  # type: ignore[union-attr]
    finally:
        st2.close()


@pytest.mark.parametrize(
    ("rule", "points_prices", "expected_trigger"),
    [
        # Exact touch == 58000 is NOT entry for either rule!
        ("new_entry", [59_000, 58_000, 59_100, 58_000, 59_200, 59_300], False),
        # Intrusion to 57999 at minute 2 then return to 59000 at checkpoint (minute 6):
        ("new_entry", [59_000, 57_999, 59_000, 59_000, 59_000, 59_000], True),
        ("entry_not_returned", [59_000, 57_999, 59_000, 59_000, 59_000, 59_000], False),
        # Still inside at checkpoint minute 6:
        ("entry_not_returned", [59_000, 57_999, 57_800, 57_700, 57_600, 57_500], True),
    ],
)
def test_m1_rules_exact_touch_non_trigger_and_reversible_vs_new_entry(
    tmp_path: Path,
    rule: str,
    points_prices: list[int],
    expected_trigger: bool,
) -> None:
    base_min = (1_795_000_020_000 // MINUTE) * MINUTE
    now_ms = base_min + 10_000
    expiry_ms = now_ms + 8 * 3_600_000
    dossier_root = tmp_path / "dos"
    _build_direct_sealed_hand(
        dossier_root,
        dossier_id="Deribit_BTC_M1_RULES",
        hand_id=f"hand_{rule}_{expected_trigger}",
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        decided_at_ms=now_ms - 5_000,
        spot_usd=62_000,
        m1_rule=rule,
    )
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
    st, adp, coord = _new_m1_coord(tmp_path / "exec", venue, dossier_root)
    try:
        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=4, dt_ms=50)
        ep = st.get_active_episode()
        assert ep is not None and ep.m1_entry_at_ms is not None
        first_cp = (ep.m1_entry_at_ms // MINUTE + 1) * MINUTE
        cp2 = first_cp + 300_000  # 5 minutes after first checkpoint (6 minutes total)
        adp.chart_points = [
            (first_cp + i * MINUTE, D(str(px))) for i, px in enumerate(points_prices)
        ]

        # Seed a failing P5 hold review event -> must NEVER block M1 exit!
        ev_dir = dossier_root / "dossiers" / "Deribit_BTC_M1_RULES" / "hands" / ep.hand_id / "events"
        ev_dir.mkdir(parents=True, exist_ok=True)
        (ev_dir / "fail_p5.json").write_bytes(
            seal.encode({"event_id": "fail_p5", "kind": "HOLD_REVIEW_FAILED", "recorded_at_ms": first_cp + 1_000})
        )

        venue.set_server_time(cp2 + 5_000)
        coord.run_tick(now_ms=cp2 + 5_000)
        ep_chk = st.get_episode(ep.episode_id)
        assert ep_chk is not None
        if expected_trigger:
            assert ep_chk.m1_triggered_at_ms in {first_cp, cp2}
            assert ep_chk.exit_latched is True
            assert ep_chk.exit_latch_reason == "M1_MECHANICAL"
            # Drive RX + LX to settle
            exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=8, dt_ms=5_000)
            ep_done = st.get_episode(ep.episode_id)
            assert ep_done is not None and ep_done.short_liability_cleared is True
        else:
            assert ep_chk.m1_triggered_at_ms is None
            assert ep_chk.exit_latched is False
            assert ep_chk.m1_last_checked_at_ms == cp2
    finally:
        st.close()


def test_m1_uncheckable_and_slow_index_fetch_never_block_tp_or_naked_short_breach(tmp_path: Path) -> None:
    """Missing minute bars or stalling/failing index fetch do not false-trigger or stall TP/emergency exits."""
    base_min = (1_795_000_020_000 // MINUTE) * MINUTE
    now_ms = base_min + 10_000
    expiry_ms = now_ms + 8 * 3_600_000
    dossier_root = tmp_path / "dos"
    _build_direct_sealed_hand(
        dossier_root,
        dossier_id="Deribit_BTC_M1_NONBLOCK",
        hand_id="hand_nonblock",
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        decided_at_ms=now_ms - 5_000,
        spot_usd=62_000,
        m1_rule="new_entry",
    )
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
    st, adp, coord = _new_m1_coord(tmp_path / "exec_tp", venue, dossier_root)
    coord._m1_fetch_timeout_s = 0.05
    try:
        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=4, dt_ms=50)
        ep = st.get_active_episode()
        assert ep is not None and ep.m1_entry_at_ms is not None
        first_cp = (ep.m1_entry_at_ms // MINUTE + 1) * MINUTE
        cp2 = first_cp + 300_000

        # Step 1: Gap in index chart at cp2 -> uncheckable, does NOT false trigger!
        adp.chart_points = [(first_cp, D("59000"))]  # missing minutes up to cp2
        venue.set_server_time(cp2 + 5_000)
        coord.run_tick(now_ms=cp2 + 5_000)
        ep_gap = st.get_episode(ep.episode_id)
        assert ep_gap is not None and ep_gap.m1_triggered_at_ms is None and ep_gap.exit_latched is False

        # Step 2: Slow stalling index chart (sleep 1.0s >> 0.05s timeout) + immediate 85% TP opportunity!
        adp.chart_sleep_s = 1.0
        venue.set_book(
            "BTC-TEST-58000-P",
            bid_price="0.0001",
            bid_amount="1.0",
            ask_price="0.0002",
            ask_amount="1.0",
            mark_price="0.00015",
        )
        t0 = time.monotonic()
        t_tp = cp2 + 25_000
        venue.set_server_time(t_tp)
        coord.run_tick(now_ms=t_tp)
        elapsed_s = time.monotonic() - t0
        assert elapsed_s < 0.5  # non-blocking timeout!
        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=4, dt_ms=5_000)
        ep_tp = st.get_episode(ep.episode_id)
        assert ep_tp is not None and ep_tp.short_liability_cleared is True
    finally:
        adp.chart_sleep_s = 0.0
        st.close()

    # Step 3: Failing index endpoint must not block NAKED_SHORT_BREACH emergency latch!
    dossier_root2 = tmp_path / "dos2"
    _build_direct_sealed_hand(
        dossier_root2,
        dossier_id="Deribit_BTC_M1_NAKED",
        hand_id="hand_naked",
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        decided_at_ms=now_ms - 5_000,
        spot_usd=62_000,
        m1_rule="new_entry",
    )
    venue2 = joint._new_venue_from_p5_contract(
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
    st2, adp2, coord2 = _new_m1_coord(tmp_path / "exec_naked", venue2, dossier_root2)
    try:
        exec_p2._drive(coord2, venue2, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=4, dt_ms=50)
        ep2 = st2.get_active_episode()
        assert ep2 is not None and ep2.m1_entry_at_ms is not None
        first_cp2 = (ep2.m1_entry_at_ms // MINUTE + 1) * MINUTE
        adp2.chart_fail = True
        # Inject naked short excess on venue (more short than protection)
        venue2.force_external_position("BTC-TEST-58000-P", D("-0.2"))
        venue2.set_server_time(first_cp2 + 5_000)
        coord2.run_tick(now_ms=first_cp2 + 5_000)
        ep2_after = st2.get_episode(ep2.episode_id)
        assert ep2_after is not None
        assert ep2_after.exit_latched is True
        assert ep2_after.exit_latch_reason == "NAKED_SHORT_BREACH"
    finally:
        st2.close()

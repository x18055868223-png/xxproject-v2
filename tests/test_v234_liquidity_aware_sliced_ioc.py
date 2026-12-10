"""V2.3.4 tests: 1-tick liquidity-aware adaptive sliced IOC entry (strict EP -> ES)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import sys
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from tools import astra_exec_contracts_v1 as contracts  # noqa: E402
from tools import astra_exec_policy_v1 as policy  # noqa: E402
from tools import astra_exec_store_v1 as store  # noqa: E402
from tools import astra_execution_coordinator_v1 as coord_mod  # noqa: E402
import exec_sim_oracle as sim  # noqa: E402
from tests import test_astra_exec_p2_integration as p2  # noqa: E402

D = contracts.D
ZERO = contracts.ZERO

SHORT_INST = "BTC-25NOV26-62000-P"
LONG_INST = "BTC-25NOV26-60000-P"
BASE_T0 = 1_795_450_340_000
EXPIRY_MS = 1_795_507_200_000


def _stepped_spec(name: str = SHORT_INST) -> contracts.InstrumentSpec:
    return contracts.InstrumentSpec(
        instrument_name=name,
        kind="option",
        settlement_period="day",
        strike_usd=D("62000"),
        option_type="put",
        expiry_ms=EXPIRY_MS,
        tick_size=D("0.0001"),
        min_trade_amount=D("0.1"),
        tick_size_steps=(contracts.TickStep(above_price=D("0.0050"), tick_size=D("0.0005")),),
    )


def _make_book(
    inst: str,
    *,
    bids: tuple[tuple[Decimal, Decimal], ...] = (),
    asks: tuple[tuple[Decimal, Decimal], ...] = (),
    bid_price: Decimal | None = None,
    bid_amount: Decimal = ZERO,
    ask_price: Decimal | None = None,
    ask_amount: Decimal = ZERO,
    status: contracts.BookStatus = contracts.BookStatus.OK,
    now_ms: int = BASE_T0,
) -> contracts.BookQuote:
    eff_bid_px = bid_price if bid_price is not None else (bids[0][0] if bids else None)
    eff_bid_sz = bid_amount if bid_price is not None else (bids[0][1] if bids else ZERO)
    eff_ask_px = ask_price if ask_price is not None else (asks[0][0] if asks else None)
    eff_ask_sz = ask_amount if ask_price is not None else (asks[0][1] if asks else ZERO)
    return contracts.BookQuote(
        instrument_name=inst,
        bid_price=eff_bid_px,
        bid_amount=eff_bid_sz,
        ask_price=eff_ask_px,
        ask_amount=eff_ask_sz,
        mark_price=eff_bid_px or eff_ask_px,
        min_price=D("0.0001"),
        max_price=D("0.5000"),
        timestamp_ms=now_ms,
        fetched_at_ms=now_ms,
        status=status,
        bids=bids,
        asks=asks,
    )


def _setup_v234_coord(
    tmp_path: Path,
    venue: sim.SimulatedDeribitVenue,
    *,
    max_qty_btc: str,
    max_entry_slice_btc: str,
    entry_window_ms: int = 60_000,
    max_decision_age_ms: int = 180_000,
    entry_max_slippage_ticks: int = 1,
    budget_cap_btc: str = "1.00",
) -> tuple[store.ExecutionStore, p2.SimExchangeAdapter, coord_mod.ExecutionCoordinator, Path]:
    db_path = tmp_path / "exec.sqlite3"
    st_path = tmp_path / "public_status.json"
    dos_root = tmp_path / "p5_root"
    dos_root.mkdir(parents=True, exist_ok=True)
    st = store.ExecutionStore(db_path)
    adp = p2.SimExchangeAdapter(venue)
    cfg = contracts.ExecConfig(
        initial_qty_btc=D(max_qty_btc),
        max_entry_slice_btc=D(max_entry_slice_btc),
        entry_max_slippage_ticks=entry_max_slippage_ticks,
        entry_window_ms=entry_window_ms,
        max_decision_age_ms=max_decision_age_ms,
        tp_enabled=False,
    )
    coord = coord_mod.ExecutionCoordinator(
        mode="TESTNET",
        env_tag="tn",
        subaccount_id="sub-tn-1",
        store=st,
        adapter=adp,
        status_path=st_path,
        dossier_root=dos_root,
        config=cfg,
    )
    coord.startup_init(now_ms=venue.server_time_ms)
    coord.handle_capital_policy(
        {"entry_armed": True, "budget_cap_btc": budget_cap_btc, "max_qty_btc": max_qty_btc, "operator": "v234"},
        now_ms=venue.server_time_ms,
        run_tick_after=False,
    )
    return st, adp, coord, dos_root


def _refresh_keep_levels(venue: sim.SimulatedDeribitVenue) -> None:
    """Advance book timestamps without collapsing multi-level bids/asks."""
    for inst in (SHORT_INST, LONG_INST):
        q = venue.get_order_book(inst, depth=10)
        venue.set_book(
            inst,
            bids=q["bids"],
            asks=q["asks"],
            mark_price=q["mark_price"],
            min_price=q["min_price"],
            max_price=q["max_price"],
            timestamp_ms=venue.server_time_ms,
            fetched_at_ms=venue.server_time_ms,
            match_resting=False,
        )


def _step(
    coord: coord_mod.ExecutionCoordinator,
    venue: sim.SimulatedDeribitVenue,
    *,
    n: int = 1,
    dt_ms: int = 100,
) -> dict[str, Any]:
    res: dict[str, Any] = {}
    for _ in range(n):
        _refresh_keep_levels(venue)
        res = coord.run_tick(now_ms=venue.server_time_ms)
        venue.advance_time(dt_ms)
    return res


def _all_cmds(st: store.ExecutionStore, episode_id: str) -> list[contracts.ExecCommand]:
    return st.get_commands(episode_id)


# ---------------------------------------------------------------------------
# 1. Stepped Tick Boundary Precision & 1-Tick Depth Aggregation
# ---------------------------------------------------------------------------


def test_stepped_tick_boundaries_and_available_depth_within_ticks() -> None:
    spec = _stepped_spec()

    # Ask cap across 0.0001 -> 0.0005 boundary at 0.0050
    assert contracts.ask_slippage_cap_price(D("0.0012"), spec, max_ticks=1) == D("0.0013")
    assert contracts.ask_slippage_cap_price(D("0.0049"), spec, max_ticks=1) == D("0.0050")
    assert contracts.ask_slippage_cap_price(D("0.0050"), spec, max_ticks=1) == D("0.0055")
    assert contracts.ask_slippage_cap_price(D("0.0050"), spec, max_ticks=0) == D("0.0050")
    assert contracts.ask_slippage_cap_price(D("0.0049"), spec, max_ticks=2) == D("0.0055")

    # Bid floor across 0.0005 -> 0.0001 boundary at 0.0050
    assert contracts.bid_slippage_floor_price(D("0.0055"), spec, max_ticks=1) == D("0.0050")
    assert contracts.bid_slippage_floor_price(D("0.0050"), spec, max_ticks=1) == D("0.0049")
    assert contracts.bid_slippage_floor_price(D("0.0055"), spec, max_ticks=0) == D("0.0055")
    assert contracts.bid_slippage_floor_price(D("0.0055"), spec, max_ticks=2) == D("0.0049")
    assert contracts.bid_slippage_floor_price(D("0.0001"), spec, max_ticks=1) == D("0.0001")

    # Invalid boundary arguments fail closed
    with pytest.raises(ValueError):
        contracts.ask_slippage_cap_price(ZERO, spec, max_ticks=1)
    with pytest.raises(ValueError):
        contracts.bid_slippage_floor_price(D("-0.001"), spec, max_ticks=1)
    with pytest.raises(ValueError):
        contracts.ask_slippage_cap_price(D("0.0050"), spec, max_ticks=-1)
    with pytest.raises(ValueError):
        contracts.bid_slippage_floor_price(D("0.0050"), spec, max_ticks=True)  # type: ignore[arg-type]

    # Multi-level aggregation across stepped ticks
    ask_book = _make_book(
        LONG_INST,
        asks=((D("0.0050"), D("0.2")), (D("0.0055"), D("0.3")), (D("0.0060"), D("5.0"))),
    )
    assert contracts.available_ask_within_ticks(ask_book, spec, max_ticks=0) == D("0.2")
    assert contracts.available_ask_within_ticks(ask_book, spec, max_ticks=1) == D("0.5")
    assert contracts.available_ask_within_ticks(ask_book, spec, max_ticks=2) == D("5.5")

    bid_book = _make_book(
        SHORT_INST,
        bids=((D("0.0055"), D("0.3")), (D("0.0050"), D("0.1")), (D("0.0049"), D("0.4")), (D("0.0025"), D("5.0"))),
    )
    assert contracts.available_bid_within_ticks(bid_book, spec, max_ticks=0) == D("0.3")
    assert contracts.available_bid_within_ticks(bid_book, spec, max_ticks=1) == D("0.4")
    assert contracts.available_bid_within_ticks(bid_book, spec, max_ticks=2) == D("0.8")

    # Single-level fallback when bids/asks tuples are empty
    legacy_book = _make_book(
        SHORT_INST,
        bid_price=D("0.0050"),
        bid_amount=D("0.7"),
        ask_price=D("0.0055"),
        ask_amount=D("0.9"),
    )
    assert contracts.available_bid_within_ticks(legacy_book, spec, max_ticks=1) == D("0.7")
    assert contracts.available_ask_within_ticks(legacy_book, spec, max_ticks=1) == D("0.9")

    # DATA_GAP / None / negative ticks return ZERO
    gap_book = _make_book(
        SHORT_INST,
        bids=((D("0.0055"), D("1.0")),),
        asks=((D("0.0060"), D("1.0")),),
        status=contracts.BookStatus.DATA_GAP,
    )
    assert contracts.available_bid_within_ticks(gap_book, spec, max_ticks=1) == ZERO
    assert contracts.available_ask_within_ticks(gap_book, spec, max_ticks=1) == ZERO
    assert contracts.available_bid_within_ticks(None, spec, max_ticks=1) == ZERO
    assert contracts.available_ask_within_ticks(None, spec, max_ticks=1) == ZERO
    assert contracts.available_ask_within_ticks(ask_book, spec, max_ticks=-1) == ZERO


# ---------------------------------------------------------------------------
# 2. Small Size (0.2 BTC): Thick L1 Single-Shot vs Thin L1 Auto-Slicing
# ---------------------------------------------------------------------------


def test_small_size_0_2_thick_l1_single_shot_vs_thin_l1_auto_slice(tmp_path: Path) -> None:
    # (A) Thick L1 (1.0 BTC each): 1 round EP(0.2) -> ES(0.2) completes immediately
    venue_a = p2._setup_venue(initial_balance=D("0.50"))
    venue_a.set_book(
        LONG_INST,
        bids=((D("0.0014"), D("1.0")),),
        asks=((D("0.0015"), D("1.0")), (D("0.0020"), D("5.0"))),
        mark_price=D("0.0015"),
        min_price=D("0.0001"),
        max_price=D("0.5000"),
    )
    venue_a.set_book(
        SHORT_INST,
        bids=((D("0.0055"), D("1.0")), (D("0.0050"), D("5.0"))),
        asks=((D("0.0060"), D("1.0")),),
        mark_price=D("0.0055"),
        min_price=D("0.0001"),
        max_price=D("0.5000"),
    )
    st_a, _adp_a, coord_a, dos_a = _setup_v234_coord(
        tmp_path / "thick", venue_a, max_qty_btc="0.2", max_entry_slice_btc="0.2"
    )
    try:
        p2._build_p5_dossier(dos_a, decided_at_ms=venue_a.server_time_ms - 2_000)
        _step(coord_a, venue_a, n=4, dt_ms=100)
        ep_a = st_a.get_latest_episode()
        assert ep_a is not None
        assert ep_a.entry_closed is True
        assert ep_a.entry_closure_reason == "FULL_TARGET_FILLED"
        cmds_a = _all_cmds(st_a, ep_a.episode_id)
        ep_cmds_a = [c for c in cmds_a if c.purpose == "EP"]
        es_cmds_a = [c for c in cmds_a if c.purpose == "ES"]
        assert len(ep_cmds_a) == 1 and ep_cmds_a[0].amount == D("0.2")
        assert len(es_cmds_a) == 1 and es_cmds_a[0].amount == D("0.2")
        assert ep_cmds_a[0].limit_price <= D("0.0016")
        assert es_cmds_a[0].limit_price >= D("0.0050")
    finally:
        coord_a.close_evidence()
        st_a.close()

    # (B) Thin L1 (0.15 BTC at L1 -> quantizes to 0.1, leaving 0.05 dust; L2 jumped +3/-3 ticks with 2.0 BTC):
    # Never sweeps L2; round 1 does EP(0.1)->ES(0.1) then waits; replenishment completes round 2 EP(0.1)->ES(0.1)
    venue_b = p2._setup_venue(initial_balance=D("0.50"))
    venue_b.set_book(
        LONG_INST,
        bids=((D("0.0014"), D("1.0")),),
        asks=((D("0.0015"), D("0.15")), (D("0.0018"), D("2.0"))),  # +3 ticks jump
        mark_price=D("0.0015"),
        min_price=D("0.0001"),
        max_price=D("0.5000"),
    )
    venue_b.set_book(
        SHORT_INST,
        bids=((D("0.0055"), D("0.15")), (D("0.0040"), D("2.0"))),  # -3+ ticks jump
        asks=((D("0.0060"), D("1.0")),),
        mark_price=D("0.0055"),
        min_price=D("0.0001"),
        max_price=D("0.5000"),
    )
    st_b, _adp_b, coord_b, dos_b = _setup_v234_coord(
        tmp_path / "thin", venue_b, max_qty_btc="0.2", max_entry_slice_btc="0.2"
    )
    try:
        p2._build_p5_dossier(dos_b, decided_at_ms=venue_b.server_time_ms - 2_000)
        # Round 1 (single tick executes same-tick EP(0.1) -> ES(0.1)): never touches 0.0018 or 0.0040!
        _step(coord_b, venue_b, n=1, dt_ms=100)
        ep_b = st_b.get_latest_episode()
        assert ep_b is not None
        assert ep_b.entry_closed is False
        cmds_r1 = _all_cmds(st_b, ep_b.episode_id)
        ep_r1 = [c for c in cmds_r1 if c.purpose == "EP"]
        es_r1 = [c for c in cmds_r1 if c.purpose == "ES"]
        assert [c.amount for c in ep_r1] == [D("0.1")]
        assert [c.amount for c in es_r1] == [D("0.1")]
        assert ep_r1[0].limit_price <= D("0.0016")
        assert es_r1[0].limit_price >= D("0.0050")
        assert ep_r1[0].created_at_ms <= es_r1[0].created_at_ms
        # Followup inside the same tick saw remaining 0.05 dust and waited without touching L2
        assert coord_b._last_entry_wait_diag is not None
        assert coord_b._last_entry_wait_diag["reason"] == "EP_WAIT_LIQUIDITY_WITHIN_SLIPPAGE"

        # MM replenishes L1 with 0.1 BTC on both sides
        venue_b.set_book(
            LONG_INST,
            bids=((D("0.0014"), D("1.0")),),
            asks=((D("0.0015"), D("0.1")), (D("0.0018"), D("2.0"))),
            mark_price=D("0.0015"),
            min_price=D("0.0001"),
            max_price=D("0.5000"),
        )
        venue_b.set_book(
            SHORT_INST,
            bids=((D("0.0055"), D("0.1")), (D("0.0040"), D("2.0"))),
            asks=((D("0.0060"), D("1.0")),),
            mark_price=D("0.0055"),
            min_price=D("0.0001"),
            max_price=D("0.5000"),
        )
        _step(coord_b, venue_b, n=2, dt_ms=100)
        ep_b2 = st_b.get_episode(ep_b.episode_id)
        assert ep_b2 is not None
        assert ep_b2.entry_closed is True
        assert ep_b2.entry_closure_reason == "FULL_TARGET_FILLED"

        cmds_all = _all_cmds(st_b, ep_b.episode_id)
        assert [c.purpose for c in cmds_all] == ["EP", "ES", "EP", "ES"]
        assert all(c.amount == D("0.1") and c.time_in_force == "IOC" for c in cmds_all)
        assert len(venue_b._trades) == 4
        for tr in venue_b._trades:
            if tr.instrument_name == LONG_INST:
                assert tr.price <= D("0.0016")
            if tr.instrument_name == SHORT_INST:
                assert tr.price >= D("0.0050")
    finally:
        coord_b.close_evidence()
        st_b.close()


# ---------------------------------------------------------------------------
# 3. Large Size (1.0 BTC): Paired Bottleneck Coordination, L5 Spoof Guard, Partial Shrunk
# ---------------------------------------------------------------------------


def test_large_size_1_0_paired_bottleneck_spoof_ask_guard_and_partial_shrunk(tmp_path: Path) -> None:
    # Tight equity (0.28 BTC) so un-capped L5 spoof ask (0.5000 * 1.0 BTC) would have falsely rejected admission,
    # while capped at max_zero_rec_ep_unit_btc (0.0100) admits cleanly!
    venue = p2._setup_venue(initial_balance=D("0.30"))
    venue.set_book(
        LONG_INST,
        bids=((D("0.0014"), D("5.0")),),
        asks=((D("0.0015"), D("0.6")), (D("0.5000"), D("10.0"))),  # L1=0.6 + far L5 spoof ask 0.5000!
        mark_price=D("0.0015"),
        min_price=D("0.0001"),
        max_price=D("0.5000"),
    )
    # Short leg: L1=0.30 @ 0.0055, L1-1tick=0.15 @ 0.0050 (1-tick depth=0.45 -> quant 0.4, leaving 0.05 dust),
    # L3=5.0 @ 0.0025 (-5+ ticks)
    venue.set_book(
        SHORT_INST,
        bids=((D("0.0055"), D("0.30")), (D("0.0050"), D("0.15")), (D("0.0025"), D("5.0"))),
        asks=((D("0.0060"), D("5.0")),),
        mark_price=D("0.0055"),
        min_price=D("0.0001"),
        max_price=D("0.5000"),
    )
    st, _adp, coord, dos_root = _setup_v234_coord(
        tmp_path,
        venue,
        max_qty_btc="1.0",
        max_entry_slice_btc="1.0",
        entry_window_ms=10_000,
        max_decision_age_ms=180_000,
        budget_cap_btc="1.00",
    )
    try:
        p2._build_p5_dossier(dos_root, decided_at_ms=venue.server_time_ms - 2_000)
        # Round 1: long has 0.6 within 1t, short has 0.4 within 1t -> EP MUST be capped at 0.4 BTC!
        # Single tick executes same-tick EP(0.4) -> ES(0.4) against 0.3@0.0055 + 0.1@0.0050.
        _step(coord, venue, n=1, dt_ms=100)
        ep = st.get_latest_episode()
        assert ep is not None, f"Admission failed under L5 spoof ask: last_reject={coord._last_reject_reason}"
        assert ep.target_qty_btc == D("1.0")
        cmds_r1 = _all_cmds(st, ep.episode_id)
        assert [(c.purpose, c.amount) for c in cmds_r1] == [("EP", D("0.4")), ("ES", D("0.4"))]
        assert cmds_r1[0].limit_price <= D("0.0016")
        assert cmds_r1[1].limit_price == D("0.0050")  # locked to bid_slippage_floor_price(0.0055, 1)

        # Round 2: MM replenishes long L1 (5.0 @ 0.0015) and short L1 (0.3 @ 0.0055) + deep L3 (5.0 @ 0.0025)
        venue.set_book(
            LONG_INST,
            bids=((D("0.0014"), D("5.0")),),
            asks=((D("0.0015"), D("5.0")), (D("0.5000"), D("10.0"))),
            mark_price=D("0.0015"),
            min_price=D("0.0001"),
            max_price=D("0.5000"),
        )
        venue.set_book(
            SHORT_INST,
            bids=((D("0.0055"), D("0.35")), (D("0.0025"), D("5.0"))),
            asks=((D("0.0060"), D("5.0")),),
            mark_price=D("0.0055"),
            min_price=D("0.0001"),
            max_price=D("0.5000"),
        )
        _step(coord, venue, n=1, dt_ms=100)
        cmds_r2 = _all_cmds(st, ep.episode_id)
        assert [(c.purpose, c.amount) for c in cmds_r2] == [
            ("EP", D("0.4")),
            ("ES", D("0.4")),
            ("EP", D("0.3")),
            ("ES", D("0.3")),
        ]

        # Liquidity dries up (< 0.1 BTC at L1) until entry_window_ms expires -> PARTIAL_SHRUNK_ENTRY with 0.7 BTC matched
        venue.set_book(
            SHORT_INST,
            bids=((D("0.0055"), D("0.05")), (D("0.0025"), D("5.0"))),
            asks=((D("0.0060"), D("5.0")),),
            mark_price=D("0.0055"),
            min_price=D("0.0001"),
            max_price=D("0.5000"),
        )
        _step(coord, venue, n=1, dt_ms=100)
        venue.advance_time(11_000)
        _step(coord, venue, n=2, dt_ms=100)

        ep_final = st.get_episode(ep.episode_id)
        assert ep_final is not None
        assert ep_final.entry_closed is True
        assert ep_final.entry_closure_reason is not None and ep_final.entry_closure_reason.startswith(
            "PARTIAL_SHRUNK_ENTRY"
        )
        # Verify zero naked short and zero unmatched protection on venue!
        pos_map = {p.instrument_name: p.size for p in venue.get_positions()}
        assert pos_map[LONG_INST] == D("0.7")
        assert pos_map[SHORT_INST] == D("-0.7")
    finally:
        coord.close_evidence()
        st.close()


# ---------------------------------------------------------------------------
# 4. Thin < 0.1 BTC Liquidity Wait (EP & ES) + Entry Window / Rescue Expiry
# ---------------------------------------------------------------------------


def test_thin_liquidity_below_min_trade_amount_waits_and_expires_cleanly(tmp_path: Path) -> None:
    # (A) EP waits with EP_WAIT_LIQUIDITY_WITHIN_SLIPPAGE when L1 has 0.05 BTC (< 0.1 BTC), then expires cleanly
    venue_ep = p2._setup_venue(initial_balance=D("0.50"))
    venue_ep.set_book(
        LONG_INST,
        bids=((D("0.0014"), D("1.0")),),
        asks=((D("0.0015"), D("0.05")), (D("0.0025"), D("5.0"))),  # 1-tick depth = 0.05 < 0.1
        mark_price=D("0.0015"),
        min_price=D("0.0001"),
        max_price=D("0.5000"),
    )
    venue_ep.set_book(
        SHORT_INST,
        bids=((D("0.0055"), D("1.0")),),
        asks=((D("0.0060"), D("1.0")),),
        mark_price=D("0.0055"),
        min_price=D("0.0001"),
        max_price=D("0.5000"),
    )
    st_ep, _adp_ep, coord_ep, dos_ep = _setup_v234_coord(
        tmp_path / "wait_ep", venue_ep, max_qty_btc="0.2", max_entry_slice_btc="0.2", entry_window_ms=5_000
    )
    try:
        p2._build_p5_dossier(dos_ep, decided_at_ms=venue_ep.server_time_ms - 2_000)
        _step(coord_ep, venue_ep, n=1, dt_ms=100)
        ep = st_ep.get_latest_episode()
        assert ep is not None
        assert _all_cmds(st_ep, ep.episode_id) == []
        diag = coord_ep._last_entry_wait_diag
        assert diag is not None
        assert diag["reason"] == "EP_WAIT_LIQUIDITY_WITHIN_SLIPPAGE"
        assert diag["binding_constraint"] == "liquidity_within_slippage"
        assert diag["market_metric"] == "paired_1tick_depth_btc"
        assert diag["market_value_btc"] == "0.05"
        assert diag["allowed_value_btc"] == "0.1"

        # Empty book still preserves EP_WAIT_TWO_SIDED_BOOK
        venue_ep.set_book(
            LONG_INST,
            bids=((D("0.0014"), D("1.0")),),
            asks=(),
            mark_price=D("0.0015"),
            min_price=D("0.0001"),
            max_price=D("0.5000"),
        )
        _step(coord_ep, venue_ep, n=1, dt_ms=100)
        assert coord_ep._last_entry_wait_diag is not None
        assert coord_ep._last_entry_wait_diag["reason"] == "EP_WAIT_TWO_SIDED_BOOK"

        # Advance past entry_window_ms -> clean ABORTED_ZERO_FILL
        venue_ep.advance_time(6_000)
        _step(coord_ep, venue_ep, n=2, dt_ms=100)
        ep_done = st_ep.get_episode(ep.episode_id)
        assert ep_done is not None
        assert ep_done.entry_closed is True
        assert ep_done.entry_closure_reason == "ABORTED_ZERO_FILL:ENTRY_WINDOW_EXPIRED"
        assert _all_cmds(st_ep, ep.episode_id) == []
    finally:
        coord_ep.close_evidence()
        st_ep.close()

    # (B) ES waits with ES_WAIT_LIQUIDITY_WITHIN_SLIPPAGE when short L1 drops to 0.05 BTC after EP fills
    short_spec = _stepped_spec(SHORT_INST)
    long_spec = _stepped_spec(LONG_INST)
    now_ms = BASE_T0
    ep_state = contracts.EpisodeState(
        episode_id="ep_es_wait",
        env="tn",
        subaccount_id="sub-tn-1",
        dossier_id="D1",
        hand_id="H1",
        p5_episode_id="P5_1",
        side="put",
        short_instrument=SHORT_INST,
        long_instrument=LONG_INST,
        short_strike_usd=D("62000"),
        long_strike_usd=D("60000"),
        expiry_ms=EXPIRY_MS,
        contract_hash="",
        phase=contracts.LifecyclePhase.ENTRY,
        created_at_ms=now_ms - 1_000,
        target_qty_btc=D("0.2"),
    )
    ep_cmd_filled = contracts.ExecCommand(
        cmd_id="cmd_ep1",
        episode_id=ep_state.episode_id,
        purpose="EP",
        label="ep-lbl-1",
        instrument_name=LONG_INST,
        direction="buy",
        amount=D("0.1"),
        limit_price=D("0.0015"),
        time_in_force="IOC",
        reduce_only=False,
        post_only=False,
        reject_post_only=False,
        status=contracts.CommandStatus.FILLED,
        filled_amount=D("0.1"),
        valid_until_ms=now_ms + 5_000,
        created_at_ms=now_ms - 900,
        updated_at_ms=now_ms - 800,
    )
    ep_trade = contracts.VenueTrade(
        trade_id="tr_ep1",
        order_id="oid_ep1",
        label="ep-lbl-1",
        instrument_name=LONG_INST,
        direction="buy",
        amount=D("0.1"),
        price=D("0.0015"),
        fee=D("0.00001875"),
        fee_currency="BTC",
        timestamp_ms=now_ms - 800,
        liquidity="T",
    )
    facts_es_thin = contracts.ExchangeFacts(
        asof_ms=now_ms,
        server_time_ms=now_ms,
        spot_usd=D("64000"),
        equity_btc=D("0.50"),
        available_funds_btc=D("0.45"),
        initial_margin_btc=ZERO,
        maintenance_margin_btc=ZERO,
        positions=(contracts.ExchangePosition(LONG_INST, "option", D("0.1"), D("0.0015"), D("0.0015")),),
        open_orders=(),
        open_orders_complete=True,
        history_complete=True,
        recent_orders_by_label={},
        recent_trades=(ep_trade,),
        tx_logs=(),
        tx_logs_complete=False,
        short_book=_make_book(
            SHORT_INST,
            bids=((D("0.0055"), D("0.05")), (D("0.0025"), D("5.0"))),  # only 0.05 within 1 tick
            asks=((D("0.0060"), D("1.0")),),
            now_ms=now_ms,
        ),
        long_book=_make_book(
            LONG_INST,
            bids=((D("0.0014"), D("1.0")),),
            asks=((D("0.0015"), D("1.0")),),
            now_ms=now_ms,
        ),
        short_spec=short_spec,
        long_spec=long_spec,
        subaccount_id="sub-tn-1",
    )
    auth = contracts.CapitalAuthorization(entry_armed=True, budget_cap_btc=D("0.50"), max_qty_btc=D("0.2"))
    step_res = policy.evaluate_step(
        episode=ep_state,
        commands=(ep_cmd_filled,),
        venue_events=(),
        facts=facts_es_thin,
        capital_auth=auth,
        p5_contract=None,
        now_ms=now_ms,
        config=contracts.ExecConfig(initial_qty_btc=D("0.2"), max_entry_slice_btc=D("0.2")),
        require_p5_facts=False,
        dcod_confirmed=True,
    )
    assert step_res.actions == ()
    assert "ES_WAIT_LIQUIDITY_WITHIN_SLIPPAGE" in step_res.notes
    assert step_res.entry_wait_diag is not None
    assert step_res.entry_wait_diag["reason"] == "ES_WAIT_LIQUIDITY_WITHIN_SLIPPAGE"
    assert step_res.entry_wait_diag["binding_constraint"] == "short_liquidity_within_slippage"
    assert step_res.entry_wait_diag["market_value_btc"] == "0.05"
    assert step_res.entry_wait_diag["allowed_value_btc"] == "0.1"

    # Past es_rescue_window_ms (20_000ms after EP fill): halts entry with ES_RESCUE_WINDOW_EXPIRED
    rescue_now = now_ms + 21_000
    facts_es_rescue = contracts.ExchangeFacts(
        asof_ms=rescue_now,
        server_time_ms=rescue_now,
        spot_usd=D("64000"),
        equity_btc=D("0.50"),
        available_funds_btc=D("0.45"),
        initial_margin_btc=ZERO,
        maintenance_margin_btc=ZERO,
        positions=facts_es_thin.positions,
        open_orders=(),
        open_orders_complete=True,
        history_complete=True,
        recent_orders_by_label={},
        recent_trades=facts_es_thin.recent_trades,
        tx_logs=(),
        tx_logs_complete=False,
        short_book=_make_book(
            SHORT_INST,
            bids=((D("0.0055"), D("0.05")), (D("0.0025"), D("5.0"))),
            asks=((D("0.0060"), D("1.0")),),
            now_ms=rescue_now,
        ),
        long_book=_make_book(
            LONG_INST,
            bids=((D("0.0014"), D("1.0")),),
            asks=((D("0.0015"), D("1.0")),),
            now_ms=rescue_now,
        ),
        short_spec=short_spec,
        long_spec=long_spec,
        subaccount_id="sub-tn-1",
    )
    rescue_res = policy.evaluate_step(
        episode=ep_state,
        commands=(ep_cmd_filled,),
        venue_events=(),
        facts=facts_es_rescue,
        capital_auth=auth,
        p5_contract=None,
        now_ms=rescue_now,
        config=contracts.ExecConfig(initial_qty_btc=D("0.2"), max_entry_slice_btc=D("0.2")),
        require_p5_facts=False,
        dcod_confirmed=True,
    )
    assert rescue_res.episode_patch.entry_halted is True
    assert rescue_res.episode_patch.entry_halt_reason == "ES_RESCUE_WINDOW_EXPIRED"


# ---------------------------------------------------------------------------
# 5. Hard IOC Limit Lock & Strict EP -> ES Ordering Across Stepped Ticks
# ---------------------------------------------------------------------------


def test_ioc_limit_hard_lock_and_strict_ep_before_es_invariant() -> None:
    short_spec = _stepped_spec(SHORT_INST)
    long_spec = _stepped_spec(LONG_INST)
    now_ms = BASE_T0
    auth = contracts.CapitalAuthorization(entry_armed=True, budget_cap_btc=D("1.00"), max_qty_btc=D("0.4"))
    cfg = contracts.ExecConfig(initial_qty_btc=D("0.4"), max_entry_slice_btc=D("0.4"), entry_max_slippage_ticks=1)

    ep_state = contracts.EpisodeState(
        episode_id="ep_lock",
        env="tn",
        subaccount_id="sub-tn-1",
        dossier_id="D1",
        hand_id="H1",
        p5_episode_id="P5_1",
        side="put",
        short_instrument=SHORT_INST,
        long_instrument=LONG_INST,
        short_strike_usd=D("62000"),
        long_strike_usd=D("60000"),
        expiry_ms=EXPIRY_MS,
        contract_hash="",
        phase=contracts.LifecyclePhase.ENTRY,
        created_at_ms=now_ms - 1_000,
        target_qty_btc=D("0.4"),
        max_zero_rec_ep_outlay_btc=D("0.0040"),
    )

    # Step 1 (0 prot filled): MUST submit EP first, NEVER ES, and lock EP limit <= ask_slippage_cap_price(0.0050, 1) = 0.0055
    facts_1 = contracts.ExchangeFacts(
        asof_ms=now_ms,
        server_time_ms=now_ms,
        spot_usd=D("64000"),
        equity_btc=D("1.00"),
        available_funds_btc=D("0.90"),
        initial_margin_btc=ZERO,
        maintenance_margin_btc=ZERO,
        positions=(),
        open_orders=(),
        open_orders_complete=True,
        history_complete=True,
        recent_orders_by_label={},
        recent_trades=(),
        tx_logs=(),
        tx_logs_complete=False,
        short_book=_make_book(
            SHORT_INST,
            bids=((D("0.0110"), D("0.2")), (D("0.0105"), D("0.2")), (D("0.0080"), D("5.0"))),
            asks=((D("0.0115"), D("1.0")),),
            now_ms=now_ms,
        ),
        long_book=_make_book(
            LONG_INST,
            bids=((D("0.0049"), D("1.0")),),
            asks=((D("0.0050"), D("0.1")), (D("0.0055"), D("0.2")), (D("0.0065"), D("5.0"))),
            now_ms=now_ms,
        ),
        short_spec=short_spec,
        long_spec=long_spec,
        subaccount_id="sub-tn-1",
    )
    res1 = policy.evaluate_step(
        episode=ep_state,
        commands=(),
        venue_events=(),
        facts=facts_1,
        capital_auth=auth,
        p5_contract=None,
        now_ms=now_ms,
        config=cfg,
        require_p5_facts=False,
        dcod_confirmed=True,
    )
    assert len(res1.actions) == 1
    act_ep = res1.actions[0]
    assert act_ep.purpose == "EP" and act_ep.direction == "buy" and act_ep.time_in_force == "IOC"
    assert act_ep.amount == D("0.3")  # min(need=0.4, slice=0.4, long_1t=0.3, short_1t=0.4)
    assert act_ep.limit_price == D("0.0055")
    assert act_ep.limit_price <= contracts.ask_slippage_cap_price(D("0.0050"), long_spec, 1)

    # Step 2 (EP 0.3 filled): MUST submit ES <= 0.3, with limit_price >= bid_slippage_floor_price(0.0110, 1) = 0.0105
    ep_cmd_done = contracts.ExecCommand(
        cmd_id="cmd_ep_done",
        episode_id=ep_state.episode_id,
        purpose="EP",
        label="ep-lock-1",
        instrument_name=LONG_INST,
        direction="buy",
        amount=D("0.3"),
        limit_price=D("0.0055"),
        time_in_force="IOC",
        reduce_only=False,
        post_only=False,
        reject_post_only=False,
        status=contracts.CommandStatus.FILLED,
        filled_amount=D("0.3"),
        valid_until_ms=now_ms + 5_000,
        created_at_ms=now_ms - 500,
        updated_at_ms=now_ms - 400,
    )
    ep_tr_done = contracts.VenueTrade(
        trade_id="tr_ep_done",
        order_id="oid_ep_done",
        label="ep-lock-1",
        instrument_name=LONG_INST,
        direction="buy",
        amount=D("0.3"),
        price=D("0.0053"),
        fee=D("0.00009000"),
        fee_currency="BTC",
        timestamp_ms=now_ms - 400,
        liquidity="T",
    )
    facts_2 = contracts.ExchangeFacts(
        asof_ms=now_ms,
        server_time_ms=now_ms,
        spot_usd=D("64000"),
        equity_btc=D("1.00"),
        available_funds_btc=D("0.90"),
        initial_margin_btc=ZERO,
        maintenance_margin_btc=ZERO,
        positions=(contracts.ExchangePosition(LONG_INST, "option", D("0.3"), D("0.0053"), D("0.0053")),),
        open_orders=(),
        open_orders_complete=True,
        history_complete=True,
        recent_orders_by_label={},
        recent_trades=(ep_tr_done,),
        tx_logs=(),
        tx_logs_complete=False,
        short_book=facts_1.short_book,
        long_book=facts_1.long_book,
        short_spec=short_spec,
        long_spec=long_spec,
        subaccount_id="sub-tn-1",
    )
    res2 = policy.evaluate_step(
        episode=ep_state,
        commands=(ep_cmd_done,),
        venue_events=(),
        facts=facts_2,
        capital_auth=auth,
        p5_contract=None,
        now_ms=now_ms,
        config=cfg,
        require_p5_facts=False,
        dcod_confirmed=True,
    )
    assert len(res2.actions) == 1
    act_es = res2.actions[0]
    assert act_es.purpose == "ES" and act_es.direction == "sell" and act_es.time_in_force == "IOC"
    assert act_es.amount == D("0.3")  # never exceeds confirmed protection 0.3
    assert act_es.limit_price is not None
    assert act_es.limit_price >= contracts.bid_slippage_floor_price(D("0.0110"), short_spec, 1)
    assert act_es.limit_price == D("0.0105")  # 0.0110 - 1 tick (0.0005) > p_es_floor (~0.0067)


# ---------------------------------------------------------------------------
# 6. ExecConfig Defaults Backward Compatibility & CLI main() Resolution
# ---------------------------------------------------------------------------


def test_exec_config_defaults_and_cli_main_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Direct ExecConfig() defaults MUST stay untouched for legacy tests
    default_cfg = contracts.ExecConfig()
    assert default_cfg.max_entry_slice_btc == D("0.1")
    assert default_cfg.entry_window_ms == 60_000
    assert default_cfg.max_decision_age_ms == 180_000
    assert default_cfg.entry_max_slippage_ticks == 1

    # Pure helper auto-derivation rules
    cfg_01 = coord_mod._resolve_cli_entry_exec_config(D("0.1"))
    assert cfg_01.max_entry_slice_btc == D("0.1")
    assert cfg_01.entry_window_ms == 60_000
    assert cfg_01.max_decision_age_ms == 180_000
    assert cfg_01.entry_max_slippage_ticks == 1

    cfg_02 = coord_mod._resolve_cli_entry_exec_config(D("0.2"))
    assert cfg_02.max_entry_slice_btc == D("0.2")
    assert cfg_02.entry_window_ms == 60_000
    assert cfg_02.max_decision_age_ms == 180_000

    cfg_10 = coord_mod._resolve_cli_entry_exec_config(D("1.0"))
    assert cfg_10.max_entry_slice_btc == D("1.0")
    assert cfg_10.entry_window_ms == 180_000
    assert cfg_10.max_decision_age_ms == 210_000

    cfg_20 = coord_mod._resolve_cli_entry_exec_config(D("2.0"))
    assert cfg_20.max_entry_slice_btc == D("1.0")
    assert cfg_20.entry_window_ms == 180_000
    assert cfg_20.max_decision_age_ms == 210_000

    cfg_explicit = coord_mod._resolve_cli_entry_exec_config(
        D("1.0"), raw_max_entry_slice_btc="0.3", raw_entry_max_slippage_ticks="0"
    )
    assert cfg_explicit.max_entry_slice_btc == D("0.3")
    assert cfg_explicit.entry_max_slippage_ticks == 0

    # Fail-closed validation on invalid slice / slippage ticks
    for bad_slice in ("0.3", "0.15", "0", "-0.1", "abc", True):
        with pytest.raises(ValueError):
            coord_mod._resolve_cli_entry_exec_config(D("0.2"), raw_max_entry_slice_btc=bad_slice)
    for bad_ticks in ("-1", "6", "1.5", "abc", True, 1.5):
        with pytest.raises(ValueError):
            coord_mod._resolve_cli_entry_exec_config(D("0.2"), raw_entry_max_slippage_ticks=bad_ticks)

    # Real CLI main() wiring via env vars & flags (monkeypatching venue adapter + coordinator run_tick)
    captured_configs: list[contracts.ExecConfig] = []

    class _DummyAdapter:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def close(self) -> None:
            pass

    class _DummyCoordinator:
        def __init__(self, *args: Any, config: contracts.ExecConfig, **kwargs: Any) -> None:
            captured_configs.append(config)

        def startup_init(self, **kwargs: Any) -> None:
            pass

        def run_tick(self) -> dict[str, Any]:
            return {"health": "OK"}

        def close_evidence(self) -> None:
            pass

    monkeypatch.setattr(coord_mod, "DeribitRestAdapter", _DummyAdapter)
    monkeypatch.setattr(coord_mod, "ExecutionCoordinator", _DummyCoordinator)
    monkeypatch.delenv("ASTRA_EXEC_MAX_ENTRY_SLICE_BTC", raising=False)
    monkeypatch.delenv("ASTRA_EXEC_ENTRY_MAX_SLIPPAGE_TICKS", raising=False)

    base_argv = [
        "--mode", "SHADOW_ONLY",
        "--db", str(tmp_path / "cli.sqlite3"),
        "--status-path", str(tmp_path / "cli_status.json"),
        "--once",
    ]

    monkeypatch.setenv("ASTRA_EXEC_MAX_QTY_BTC", "0.2")
    assert coord_mod.main(base_argv) == 0
    assert captured_configs[-1].initial_qty_btc == D("0.2")
    assert captured_configs[-1].max_entry_slice_btc == D("0.2")
    assert captured_configs[-1].entry_window_ms == 60_000
    assert captured_configs[-1].max_decision_age_ms == 180_000
    assert captured_configs[-1].entry_max_slippage_ticks == 1

    monkeypatch.setenv("ASTRA_EXEC_MAX_QTY_BTC", "1.0")
    assert coord_mod.main(base_argv) == 0
    assert captured_configs[-1].initial_qty_btc == D("1.0")
    assert captured_configs[-1].max_entry_slice_btc == D("1.0")
    assert captured_configs[-1].entry_window_ms == 180_000
    assert captured_configs[-1].max_decision_age_ms == 210_000

    # Explicit valid CLI overrides flow cleanly into ExecConfig
    assert coord_mod.main([*base_argv, "--max-qty-btc", "1.0", "--max-entry-slice-btc", "0.3", "--entry-max-slippage-ticks", "0"]) == 0
    assert captured_configs[-1].max_entry_slice_btc == D("0.3")
    assert captured_configs[-1].entry_max_slippage_ticks == 0

    # Explicit invalid CLI flag fails closed
    with pytest.raises(ValueError):
        coord_mod.main([*base_argv, "--max-qty-btc", "0.2", "--max-entry-slice-btc", "0.5"])
    with pytest.raises(ValueError):
        coord_mod.main([*base_argv, "--max-qty-btc", "0.2", "--entry-max-slippage-ticks", "9"])


# ---------------------------------------------------------------------------
# 7. Staircase-Eating Guard: Zero-Dust L1 Wipeout Blocks Deep L2 Sweep Until Replenishment
# ---------------------------------------------------------------------------


def test_staircase_eating_guard_blocks_exposed_l2_after_l1_wipeout_and_resumes_on_replenish(
    tmp_path: Path,
) -> None:
    # Long: mark=0.0012, L1=(0.0013, 0.2), L2=(0.0018, 1.0) (+6 ticks above mark)
    # Short: mark=0.0045, L1=(0.0044, 0.2), L2=(0.0039, 1.0) (-6 ticks below mark)
    # Note: 0.0039 - 0.0018 = 0.0021 > 0.0008 net credit floor, so without the staircase guard
    # followup passes would immediately sweep 0.0018 / 0.0039 right after L1 is wiped to 0!
    venue = p2._setup_venue(initial_balance=D("0.50"))
    venue.set_book(
        LONG_INST,
        bids=((D("0.0011"), D("1.0")),),
        asks=((D("0.0013"), D("0.2")), (D("0.0018"), D("1.0"))),
        mark_price=D("0.0012"),
        min_price=D("0.0001"),
        max_price=D("0.5000"),
    )
    venue.set_book(
        SHORT_INST,
        bids=((D("0.0044"), D("0.2")), (D("0.0039"), D("1.0"))),
        asks=((D("0.0046"), D("1.0")),),
        mark_price=D("0.0045"),
        min_price=D("0.0001"),
        max_price=D("0.5000"),
    )
    st, _adp, coord, dos_root = _setup_v234_coord(
        tmp_path / "staircase", venue, max_qty_btc="0.4", max_entry_slice_btc="0.2"
    )
    try:
        assert coord.config.reentry_mark_band_ticks == 2
        p2._build_p5_dossier(dos_root, decided_at_ms=venue.server_time_ms - 2_000)

        # Tick 1 (with full default max_followups=3): wipes L1 0.2 (EP 0.2 -> ES 0.2), exposing 0.0018 / 0.0039.
        # Followup passes MUST NOT sweep 0.0018 / 0.0039!
        _step(coord, venue, n=1, dt_ms=100)
        ep = st.get_latest_episode()
        assert ep is not None
        assert ep.entry_closed is False
        cmds_t1 = _all_cmds(st, ep.episode_id)
        assert [(c.purpose, c.amount) for c in cmds_t1] == [("EP", D("0.2")), ("ES", D("0.2"))]
        assert coord._last_entry_wait_diag is not None
        assert coord._last_entry_wait_diag["reason"] == "EP_WAIT_LIQUIDITY_WITHIN_SLIPPAGE"
        assert coord._last_entry_wait_diag["binding_constraint"] == "reentry_l1_replenishment_band"

        # Tick 2 (still unreplenished, exposed 0.0018 / 0.0039): still waits, zero new orders!
        _step(coord, venue, n=1, dt_ms=100)
        assert len(_all_cmds(st, ep.episode_id)) == 2
        assert coord._last_entry_wait_diag is not None
        assert coord._last_entry_wait_diag["reason"] == "EP_WAIT_LIQUIDITY_WITHIN_SLIPPAGE"
        assert coord._last_entry_wait_diag["binding_constraint"] == "reentry_l1_replenishment_band"

        # Case A: MM replenishes L1 near mark (0.0013 / 0.0044) -> immediately finishes remaining 0.2 BTC!
        venue.set_book(
            LONG_INST,
            bids=((D("0.0011"), D("1.0")),),
            asks=((D("0.0013"), D("0.2")), (D("0.0018"), D("1.0"))),
            mark_price=D("0.0012"),
            min_price=D("0.0001"),
            max_price=D("0.5000"),
        )
        venue.set_book(
            SHORT_INST,
            bids=((D("0.0044"), D("0.2")), (D("0.0039"), D("1.0"))),
            asks=((D("0.0046"), D("1.0")),),
            mark_price=D("0.0045"),
            min_price=D("0.0001"),
            max_price=D("0.5000"),
        )
        _step(coord, venue, n=2, dt_ms=100)
        ep_done = st.get_episode(ep.episode_id)
        assert ep_done is not None
        assert ep_done.entry_closed is True
        assert ep_done.entry_closure_reason == "FULL_TARGET_FILLED"
        cmds_final = _all_cmds(st, ep.episode_id)
        assert [(c.purpose, c.amount) for c in cmds_final] == [
            ("EP", D("0.2")),
            ("ES", D("0.2")),
            ("EP", D("0.2")),
            ("ES", D("0.2")),
        ]
        assert len(venue._trades) == 4
        for tr in venue._trades:
            if tr.instrument_name == LONG_INST:
                assert tr.price == D("0.0013")
            if tr.instrument_name == SHORT_INST:
                assert tr.price == D("0.0044")
    finally:
        coord.close_evidence()
        st.close()

    # Case B: Mark prices naturally migrate within 2 ticks of exposed L2 (0.0018 / 0.0039) -> resumes cleanly!
    venue_m = p2._setup_venue(initial_balance=D("0.50"))
    venue_m.set_book(
        LONG_INST,
        bids=((D("0.0011"), D("1.0")),),
        asks=((D("0.0013"), D("0.2")), (D("0.0018"), D("1.0"))),
        mark_price=D("0.0012"),
        min_price=D("0.0001"),
        max_price=D("0.5000"),
    )
    venue_m.set_book(
        SHORT_INST,
        bids=((D("0.0044"), D("0.2")), (D("0.0039"), D("1.0"))),
        asks=((D("0.0046"), D("1.0")),),
        mark_price=D("0.0045"),
        min_price=D("0.0001"),
        max_price=D("0.5000"),
    )
    st_m, _adp_m, coord_m, dos_m = _setup_v234_coord(
        tmp_path / "staircase_mark_shift", venue_m, max_qty_btc="0.4", max_entry_slice_btc="0.2"
    )
    try:
        p2._build_p5_dossier(dos_m, decided_at_ms=venue_m.server_time_ms - 2_000)
        _step(coord_m, venue_m, n=1, dt_ms=100)
        ep_m = st_m.get_latest_episode()
        assert ep_m is not None and ep_m.entry_closed is False
        assert len(_all_cmds(st_m, ep_m.episode_id)) == 2

        # Market reprices: mark moves to 0.0017 (cap=0.0019 >= 0.0018) and 0.0040 (floor=0.0038 <= 0.0039)
        venue_m.set_book(
            LONG_INST,
            bids=((D("0.0016"), D("1.0")),),
            asks=((D("0.0018"), D("1.0")),),
            mark_price=D("0.0017"),
            min_price=D("0.0001"),
            max_price=D("0.5000"),
        )
        venue_m.set_book(
            SHORT_INST,
            bids=((D("0.0039"), D("1.0")),),
            asks=((D("0.0041"), D("1.0")),),
            mark_price=D("0.0040"),
            min_price=D("0.0001"),
            max_price=D("0.5000"),
        )
        _step(coord_m, venue_m, n=2, dt_ms=100)
        ep_m_done = st_m.get_episode(ep_m.episode_id)
        assert ep_m_done is not None
        assert ep_m_done.entry_closed is True
        assert ep_m_done.entry_closure_reason == "FULL_TARGET_FILLED"
        assert len(_all_cmds(st_m, ep_m.episode_id)) == 4
    finally:
        coord_m.close_evidence()
        st_m.close()

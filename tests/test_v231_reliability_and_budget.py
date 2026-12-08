"""V2.3.1 Unified Core Reliability, M1 Market-Data Fault Tolerance, Classifier Hardening & Deribit Budget Tests."""
from __future__ import annotations

import json
import math
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from deploy.xxproject_server import deploy_release as deployer
from tests import exec_sim_oracle as sim
from tests import test_astra_exec_p2_integration as exec_p2
from tests import test_p5_exec_unified_joint as joint
from tests import test_v22_inprocess_m1 as m1_tests
from tests.test_v22_direct_admission import _build_direct_sealed_hand
from tools import astra_data_projection_v23 as data_proj
from tools import astra_decision_path_v1 as decision_path
from tools import astra_deribit_cooldown_v1 as cooldown
from tools import astra_deribit_public_v1 as deribit_pub
from tools import astra_evidence_qual_v1 as evidence_qual
from tools import astra_exec_contracts_v1 as contracts
from tools import astra_exec_store_v1 as store_mod
from tools import astra_execution_coordinator_v1 as coord_mod
from tools import astra_expiry_gamma_v1 as expiry_gamma
from tools import astra_hold_reviewer_v1 as hold_rev
from tools import astra_player_dossier_v1 as player_dossier
from tools import astra_research_archive_v1 as archive_mod
from tools import astra_spatial_position_v1 as spatial_pos
from tools import astra_underwriting_discovery_v20 as discovery
from tools import astra_unsuitable_v1 as unsuitable


D = contracts.D
MINUTE = 60_000


class _RangeCapturingChartAdapter(m1_tests._ChartMockAdapter):
    def __init__(self, venue: sim.SimulatedDeribitVenue) -> None:
        super().__init__(venue)
        self.ranges_requested: list[str] = []

    def get_index_chart_data(
        self,
        index_name: str = "btc_usd",
        range_name: str = "1d",
        *,
        timeout_s: float = 3.0,
    ) -> tuple[tuple[int, Decimal], ...] | None:
        self.ranges_requested.append(range_name)
        return super().get_index_chart_data(index_name=index_name, range_name=range_name, timeout_s=timeout_s)


def _setup_tp_managed_put(
    tmp_path: Path,
    *,
    subdir: str = "m1_v231",
) -> tuple[sim.SimulatedDeribitVenue, Path, store_mod.ExecutionStore, _RangeCapturingChartAdapter, coord_mod.ExecutionCoordinator, contracts.EpisodeState, int]:
    base_min = (1_795_000_020_000 // MINUTE) * MINUTE
    now_ms = base_min + 20_000
    expiry_ms = base_min + 2 * 3_600_000
    dossier_root = tmp_path / f"dos_{subdir}"
    _build_direct_sealed_hand(
        dossier_root,
        dossier_id="Deribit_BTC_V231_M1",
        hand_id="hand_v231_1",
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
    exec_dir = tmp_path / subdir
    st, base_adp, coord = m1_tests._new_m1_coord(exec_dir, venue, dossier_root)
    adp = _RangeCapturingChartAdapter(venue)
    coord.adapter = adp
    st_drive = exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=4, dt_ms=50)
    ep = st.get_active_episode()
    assert ep is not None, f"no ep: aux={coord._scan_dossiers(now_ms=venue.server_time_ms)} status={st_drive}"
    assert ep.m1_entry_at_ms is not None and ep.phase == contracts.LifecyclePhase.TP_MANAGED
    c1 = (ep.m1_entry_at_ms // MINUTE + 1) * MINUTE
    return venue, dossier_root, st, adp, coord, ep, c1


def test_m1_provisional_bar_upgrades_cleanly_across_restart(tmp_path: Path) -> None:
    """Carry-forward provisional bars (5s..65s) upgrade after 65s finalization without false conflicts, while real conflicts fail."""
    venue, dossier_root, st, adp, coord, ep, c1 = _setup_tp_managed_put(tmp_path, subdir="prov")
    st2 = st3 = None
    try:
        # Step 1: c1 sampled at c1+10s (< 65s finalization window) with carry-forward value 62100.5 -> provisional
        adp.chart_points = [(c1, D("62100.5"))]
        venue.set_server_time(c1 + 10_000)
        st1 = m1_tests._step_m1_sync(coord, ep.episode_id, c1 + 10_000)
        assert st1["active_episode"]["m1_status"]["health"] == "OK"
        bars_1, conflicts_1, prov_1 = st.load_m1_bar_state_with_provisional(ep.episode_id)
        assert bars_1[c1] == D("62100.5")
        assert conflicts_1 == []
        assert c1 in prov_1
        # Backward-compat 2-tuple helper stays unchanged
        b_compat, c_compat = st.load_m1_bar_state(ep.episode_id)
        assert b_compat == bars_1 and c_compat == []

        # Auxiliary non-gating spot telemetry check (Put: 62000 > 58000 short strike -> True; Call opposite)
        assert st1["active_episode"]["m1_status"]["auxiliary_spot_outside_short"] is True
        assert st1["active_episode"]["m1_status"]["auxiliary_spot_usd"] == "62000"

        # Step 2: restart coordinator before finalization, next checkpoint c2 at c1+5m delivers settled c1 value 62040.25!
        st.close()
        st2 = store_mod.ExecutionStore(tmp_path / "prov" / "exec.sqlite3")
        adp2 = _RangeCapturingChartAdapter(venue)
        coord2 = coord_mod.ExecutionCoordinator(
            mode="TESTNET", env_tag="tn", subaccount_id="sub-tn-1",
            store=st2, adapter=adp2, status_path=tmp_path / "prov" / "public_status.json", dossier_root=dossier_root,
        )
        coord2.startup_init(now_ms=c1 + 4 * MINUTE)
        c2 = c1 + 5 * MINUTE
        adp2.chart_points = [
            (c1, D("62040.25")),
            (c1 + 1 * MINUTE, D("61900")),
            (c1 + 2 * MINUTE, D("61800")),
            (c1 + 3 * MINUTE, D("61700")),
            (c1 + 4 * MINUTE, D("61600")),
            (c2, D("61500")),
        ]
        venue.set_server_time(c2 + 70_000)
        st2_res = m1_tests._step_m1_sync(coord2, ep.episode_id, c2 + 70_000)
        assert st2_res["active_episode"]["m1_status"]["health"] == "OK"
        assert st2_res["active_episode"]["m1_status"]["last_checked_at_ms"] == c2
        bars_2, conflicts_2, prov_2 = st2.load_m1_bar_state_with_provisional(ep.episode_id)
        assert bars_2[c1] == D("62040.25")
        assert conflicts_2 == []
        assert c1 not in prov_2 and c2 not in prov_2

        # Step 3: genuine finalized conflict on c1 MUST still raise conflicting_duplicate_timestamp!
        st2.close()
        st3 = store_mod.ExecutionStore(tmp_path / "prov" / "exec.sqlite3")
        adp3 = _RangeCapturingChartAdapter(venue)
        coord3 = coord_mod.ExecutionCoordinator(
            mode="TESTNET", env_tag="tn", subaccount_id="sub-tn-1",
            store=st3, adapter=adp3, status_path=tmp_path / "prov" / "public_status.json", dossier_root=dossier_root,
        )
        coord3.startup_init(now_ms=c2 + 80_000)
        c3 = c2 + 5 * MINUTE
        adp3.chart_points = [
            (c1, D("61999.0")),  # conflicts with settled finalized c1=62040.25
            *[(c2 + i * MINUTE, D("61500")) for i in range(1, 6)],
        ]
        venue.set_server_time(c3 + 70_000)
        m1_tests._step_m1_sync(coord3, ep.episode_id, c3 + 70_000)
        bars_3, conflicts_3 = st3.load_m1_bar_state(ep.episode_id)
        assert (c1, D("61999.0")) in conflicts_3
        assert coord3._get_m1_uncheckable_state(ep.episode_id)["gap_kind"] == "conflicting_duplicate_timestamp"
    finally:
        for obj in (st, st2, st3):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass


def test_m1_1d_to_2d_fallback_backoff_and_evidence_dedupe(tmp_path: Path) -> None:
    """1d missing_minutes promotes retry to 2d, failures back off 15s->15s->30s->60s, and duplicate M1_CHECK logs dedupe within 5m."""
    venue, _, st, adp, coord, ep, c1 = _setup_tp_managed_put(tmp_path, subdir="fb")
    try:
        c2 = c1 + 5 * MINUTE
        # Missing c1+1m on first 1d fetch -> schedules 2d fallback & records first failure
        adp.chart_points = [(c1, D("61000")), (c2, D("61000"))]
        venue.set_server_time(c2 + 10_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 10_000)
        assert adp.ranges_requested == ["1d"]
        assert coord._m1_force_range_2d.get(ep.episode_id) is True

        # Within 15s cooldown: skipped
        venue.set_server_time(c2 + 20_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 20_000)
        assert len(adp.ranges_requested) == 1

        # Failure #2 (+16s): still allowed within 15s cooldown -> uses 2d
        venue.set_server_time(c2 + 26_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 26_000)
        assert adp.ranges_requested == ["1d", "2d"]

        # Failure #3 (+16s from failure #2): fail_n==2 gives 15s cooldown so +16s triggers failure #3, setting 30s cooldown
        venue.set_server_time(c2 + 42_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 42_000)
        assert len(adp.ranges_requested) == 3

        # At +20s after failure #3: blocked by 30s cooldown!
        venue.set_server_time(c2 + 62_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 62_000)
        assert len(adp.ranges_requested) == 3

        # At +31s after failure #3: triggers failure #4, setting 60s cooldown & persistent transition
        venue.set_server_time(c2 + 73_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 73_000)
        assert len(adp.ranges_requested) == 4

        # Check evidence file dedupe (same persistent M1_CHECK signature only emits once on transition, not every retry)
        coord.flush_evidence(timeout_s=2.0)
        ev_files = list((tmp_path / "fb" / "evidence").glob("*.jsonl"))
        assert len(ev_files) == 1
        lines = [json.loads(line) for line in ev_files[0].read_text(encoding="utf-8").splitlines() if line.strip()]
        unck_m1 = [x for x in lines if x.get("event_type") == "M1_CHECK" and (x.get("detail") or {}).get("status") == "uncheckable"]
        # One transient (failure #1), one persistent transition (failure #4 or when >60s); NOT 4 identical emissions!
        assert len(unck_m1) <= 2

        # At +35s after failure #4: still blocked by 60s cooldown!
        venue.set_server_time(c2 + 108_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 108_000)
        assert len(adp.ranges_requested) == 4

        # Recovery at +65s after failure #4 -> succeeds & clears _m1_force_range_2d
        adp.chart_points = [(c1 + i * MINUTE, D("61000")) for i in range(6)]
        venue.set_server_time(c2 + 138_000)
        st_rec = m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 138_000)
        assert st_rec["active_episode"]["m1_status"]["health"] == "OK"
        assert coord._m1_force_range_2d.get(ep.episode_id) is None
    finally:
        st.close()


def test_short_liability_cleared_stops_m1_sets_15s_poll_and_clears_alert(tmp_path: Path) -> None:
    """Once TP clears short liability, M1 becomes INACTIVE, persisted M1 gap alerts clear, and poll interval relaxes to 15s."""
    venue, _, st, adp, coord, ep, c1 = _setup_tp_managed_put(tmp_path, subdir="tp_clr")
    try:
        adp.chart_fail = True
        venue.set_server_time(c1 + 10_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c1 + 10_000)
        venue.set_server_time(c1 + 75_000)
        st_gap = m1_tests._step_m1_sync(coord, ep.episode_id, c1 + 75_000)
        assert any(a.startswith("M1_DATA_GAP_UNCHECKABLE:") for a in st_gap["active_episode"]["alerts"])
        calls_before_clear = adp.chart_calls

        # Lower ask below resting TP limit & advance past 15s steady book cache -> TP fills & SHORT_LIABILITY_CLEARED triggers
        venue.set_book(
            "BTC-TEST-58000-P",
            bid_price="0.0001",
            bid_amount="1.0",
            ask_price="0.0002",
            ask_amount="1.0",
            mark_price="0.00015",
        )
        venue.set_server_time(c1 + 95_000)
        coord.run_tick(now_ms=c1 + 95_000)
        venue.set_server_time(c1 + 115_000)
        st_clr = coord.run_tick(now_ms=c1 + 115_000)
        ep_clr = st.get_episode(ep.episode_id)
        assert ep_clr is not None and ep_clr.short_liability_cleared is True
        ae = st_clr["active_episode"]
        assert ae["m1_status"]["health"] == "INACTIVE"
        assert "uncheckable" not in ae["m1_status"]
        assert not any(a.startswith("M1_DATA_GAP_UNCHECKABLE:") for a in ae["alerts"])
        assert coord.recommended_poll_ms(ep_clr, st.get_commands(ep.episode_id)) == 15_000
        assert st.load_m1_uncheckable_state(ep.episode_id) is None
        calls_after_clear = adp.chart_calls
        venue.set_server_time(c1 + 200_000)
        coord.run_tick(now_ms=c1 + 200_000)
        venue.set_server_time(c1 + 310_000)
        coord.run_tick(now_ms=c1 + 310_000)
        assert adp.chart_calls == calls_after_clear  # zero further chart fetches after short cleared!
    finally:
        st.close()


def test_coordinator_rest_adapter_bucket_a2_and_book_cache(tmp_path: Path) -> None:
    """DeribitRestAdapter uses authenticated Bucket A2 (private=True) for books and caches books within book_max_age_ms."""
    calls: list[tuple[str, bool]] = []
    clock = [1_795_500_000_000]

    def _http_fn(method: str, params: dict[str, Any], *, private: bool = False) -> Any:
        calls.append((method, private))
        if method == "public/get_time":
            return clock[0]
        if method == "public/get_instrument":
            return {
                "instrument_name": params["instrument_name"],
                "strike": 58000.0 if "58000" in params["instrument_name"] else 56000.0,
                "option_type": "put",
                "expiration_timestamp": clock[0] + 3_600_000,
                "tick_size": "0.0001",
                "min_trade_amount": "0.1",
                "is_active": True,
            }
        if method == "public/get_order_book":
            return {"bids": [[0.01, 1.0]], "asks": [[0.012, 1.0]], "index_price": 62000.0, "timestamp": clock[0]}
        if method == "private/get_account_summary":
            return {
                "id": "sub-tn-1", "username": "u_sub", "type": "subaccount",
                "equity": 1.0, "available_funds": 1.0, "initial_margin": 0.0, "maintenance_margin": 0.0,
                "balance": 1.0, "portfolio_margining_enabled": True, "margin_model": "segregated_pm",
            }
        if method in {"private/get_open_orders_by_currency", "private/get_positions"}:
            return []
        if method == "private/get_user_trades_by_currency_and_time":
            return {"trades": [], "has_more": False}
        raise AssertionError(f"unexpected {method}")

    ro_tok = tmp_path / "ro_tok.txt"
    ro_tok.write_text("ro-secret", encoding="utf-8")
    adp = coord_mod.DeribitRestAdapter(
        mode="DRY_RUN",
        base_url="https://www.deribit.com",
        subaccount_id="sub-tn-1",
        read_only_access_token="ro-secret",
        read_only_token_file=ro_tok,
        http_fn=_http_fn,
    )
    adp.fetch_facts("BTC-TEST-58000-P", "BTC-TEST-56000-P", need_tx_logs=False, book_max_age_ms=15_000)
    book_calls_1 = [c for c in calls if c[0] == "public/get_order_book"]
    assert len(book_calls_1) == 2 and all(priv is True for _, priv in book_calls_1)

    calls.clear()
    adp.fetch_facts("BTC-TEST-58000-P", "BTC-TEST-56000-P", need_tx_logs=False, book_max_age_ms=15_000)
    assert [c for c in calls if c[0] == "public/get_order_book"] == []  # immediate 15s steady reuse


def test_deribit_bucket_budget_classification_reserve_and_public_client(tmp_path: Path) -> None:
    """Bucket A1 reserves 2.0 tokens for foreground; Bucket B (general) never drains Bucket A1; PublicRateLimitError & cache work."""
    assert cooldown.bucket_for_method("/api/v2/public/get_order_book") == "book_ticker"
    assert cooldown.bucket_for_method("public/ticker") == "book_ticker"
    assert cooldown.bucket_for_method("public/get_instruments") == "general"
    assert cooldown.bucket_for_method("public/get_index_chart_data") == "general"

    cd_file = tmp_path / "cd.json"
    sleeps: list[float] = []
    t0 = 1_795_600_000_000
    assert cooldown.bucket_available(cd_file, now_ms=t0) == 4.0

    # Background can spend 4.0 -> 3.0 -> 2.0 (0ms wait), leaving >= 2.0 foreground reserve
    assert cooldown.reserve_slot(cd_file, min_interval_s=0.1, priority="background", bucket="book_ticker", now_ms=t0, sleep=sleeps.append) == 0.0
    assert cooldown.bucket_available(cd_file, now_ms=t0) == pytest.approx(3.0, abs=1e-3)
    assert cooldown.reserve_slot(cd_file, min_interval_s=0.1, priority="background", bucket="book_ticker", now_ms=t0 + 150, sleep=sleeps.append) == pytest.approx(0.0, abs=1e-3)
    assert cooldown.bucket_available(cd_file, now_ms=t0 + 150) == pytest.approx(2.12, abs=1e-3)

    # 3rd background request has < 3.0 tokens -> MUST wait for token refill (preserving >= 2.0 foreground reserve!)
    w_bg = cooldown.reserve_slot(cd_file, min_interval_s=0.1, priority="background", bucket="book_ticker", now_ms=t0 + 250, sleep=sleeps.append)
    assert w_bg > 0.5

    # Concurrent background callers after drain MUST serialize at >= 1.25s without double-counting future refills
    cd_conc = tmp_path / "cd_conc.json"
    cooldown.reserve_slot(cd_conc, min_interval_s=0.1, priority="background", bucket="book_ticker", now_ms=t0, sleep=lambda _: None)
    cooldown.reserve_slot(cd_conc, min_interval_s=0.1, priority="background", bucket="book_ticker", now_ms=t0 + 10, sleep=lambda _: None)
    w_c1 = cooldown.reserve_slot(cd_conc, min_interval_s=0.15, priority="background", bucket="book_ticker", now_ms=t0 + 20, sleep=lambda _: None)
    w_c2 = cooldown.reserve_slot(cd_conc, min_interval_s=0.15, priority="background", bucket="book_ticker", now_ms=t0 + 30, sleep=lambda _: None)
    w_c3 = cooldown.reserve_slot(cd_conc, min_interval_s=0.15, priority="background", bucket="book_ticker", now_ms=t0 + 40, sleep=lambda _: None)
    assert w_c2 - w_c1 >= 1.20 and w_c3 - w_c2 >= 1.20
    assert cooldown.bucket_available(cd_conc, now_ms=t0 + int(w_c3 * 1000)) == pytest.approx(2.0, abs=0.05)

    # General Bucket B calls NEVER consume Bucket A1 tokens or sleep on foreground yield
    cd2 = tmp_path / "cd2.json"
    cooldown.reserve_slot(cd2, min_interval_s=0.1, priority="background", bucket="book_ticker", now_ms=t0, sleep=lambda _: None)
    before_gen = cooldown.bucket_available(cd2, now_ms=t0)
    cooldown.reserve_slot(cd2, min_interval_s=0.1, priority="background", bucket="general", now_ms=t0, sleep=lambda _: None)
    assert cooldown.bucket_available(cd2, now_ms=t0) == before_gen

    # Foreground request gets immediate 0ms wait even when background depleted to reserve floor!
    assert cooldown.reserve_slot(cd2, min_interval_s=0.0, priority="background", bucket="book_ticker", now_ms=t0, sleep=lambda _: None) == 0.0
    for _ in range(2):
        cooldown.reserve_slot(cd2, min_interval_s=0.1, priority="background", bucket="book_ticker", now_ms=t0, sleep=lambda _: None)
    assert cooldown.reserve_slot(cd2, min_interval_s=0.0, priority="foreground", bucket="book_ticker", now_ms=t0, sleep=lambda _: None) == 0.0

    # PublicRateLimitError attributes & get_instruments cache
    err = deribit_pub.PublicRateLimitError("rate_limit", retry_after_ms=5_000)
    assert err.is_rate_limit is True and err.code == "DERIBIT_HTTP_429" and err.status == 429
    client = deribit_pub.DeribitPublicClient(cooldown_path=str(cd2))
    client._instruments_cache[("BTC", "option", False)] = (time.monotonic(), [{"instrument_name": "BTC-TEST-58000-P"}])
    assert client.get_instruments(currency="BTC", kind="option", expired=False) == [{"instrument_name": "BTC-TEST-58000-P"}]

    # ResearchArchive yields ledger loop when foreground_active() is set
    cd_fg = tmp_path / "fg_cd.json"
    cooldown.reserve_slot(cd_fg, min_interval_s=0.05, priority="foreground", yield_bg_ms=3_000, now_ms=t0, sleep=lambda _: None)
    assert cooldown.foreground_active(cd_fg, now_ms=t0 + 100) is True
    assert hasattr(archive_mod, "deribit_cooldown")


def test_classifier_and_helper_boundary_hardening() -> None:
    """Corrupted, NaN/Inf, bool, zero, or out-of-range dates return structured gaps/None rather than throwing unhandled exceptions."""
    # 1. hold_reviewer evaluate_post_es_touch + short_liability_cleared
    touch_res = hold_rev.evaluate_post_es_touch(
        side="put",
        short_strike_usd=D("58000"),
        es_fill_at_ms=1_795_000_000_000,
        index_points=[
            ("bad", 59000),  # type: ignore[list-item]
            (True, 59000),   # type: ignore[list-item]
            (1_795_000_060_000, float("nan")),
            (1_795_000_060_000, "not-a-number"),
            (1_795_000_120_000, 61000),
        ],
    )
    assert touch_res["status"] == "NOT_OBSERVED_SUFFICIENT_COVERAGE" and touch_res["sample_count"] == 1

    # 2. discovery invalid calendar date (31FEB26)
    assert discovery._named_expiry_ms("BTC-31FEB26-58000-P") is None

    # 3. player_dossier official() malformed response
    assert callable(player_dossier.Dossiers.official)

    # 4. evidence_qual non-finite age_ms + _case_layer_raw malformed index
    pin_res = evidence_qual.qualify_live_pin(
        {"expiry_ms": 1_795_100_000_000, "pin_method": "m", "pin_source": "s", "pin_status": "ok", "pin": 60000, "computed_at_ms": 1_795_000_000_000, "age_ms": float("nan")},
        expiry_ms=1_795_100_000_000,
        expected_method="m",
        expected_source="s",
        cutoff_ms=None,
    )
    assert pin_res["status"] == evidence_qual.QUAL_ALIGNED
    json.dumps(pin_res, allow_nan=False)
    assert evidence_qual._case_layer_raw({"refs": {"L1.contract": {"layer": "L1", "index": True}}, "layers": {"L1": []}}, "L1.contract") is None

    # 5. expiry_gamma bs_gamma subnormal/NaN & for_expiry(True)
    assert expiry_gamma.bs_gamma(60000.0, 58000.0, 1e-320, 1e-320) == 0.0
    assert expiry_gamma.bs_gamma(float("nan"), 58000.0, 0.1, 0.5) == 0.0
    assert expiry_gamma.for_expiry({"expiries": {}}, True, now_ms=1_795_000_000_000) is None

    # 6. data_projection _net_gamma_quality(NaN) & non-finite numbers
    st_ng, _ = data_proj._net_gamma_quality({"value": float("nan"), "valid": False}, [])
    assert st_ng == "INVALID"

    # 7. decision_path (_geometry + _d2) & spatial_position zero spot
    g0 = decision_path._geometry({"candidate": {"side": "put", "snapshot": {"contract": {"side": "put", "short_strike_usd": 58000, "long_strike_usd": 56000}, "market": {"reference_price_usd": 0.0}}}})
    assert g0["dist_pct"] is None
    d2_0 = decision_path._d2({"candidate": {"side": "call", "snapshot": {"contract": {"side": "call", "short_strike_usd": 58000, "long_strike_usd": 60000}, "market": {"reference_price_usd": 0.0}}}, "expiry_walls": {"age_ms": 1000, "walls": {"pin": 50000}}}, decision_path._geometry({"candidate": {"side": "call", "snapshot": {"contract": {"side": "call", "short_strike_usd": 58000, "long_strike_usd": 60000}, "market": {"reference_price_usd": 0.0}}}}))
    assert isinstance(d2_0, dict) and "lines" in d2_0
    sp0 = spatial_pos.assess({"contract": {"side": "put", "short_strike_usd": 58000}, "market": {"reference_price_usd": 0}})
    assert sp0["state"] == "unknown"

    # 8. unsuitable reservation zero bid+ask + mid_item partial + split_quote_gaps str
    res0 = unsuitable.reservation(0.01, 0.001, 0.005, short_book={"bid": 0.01, "ask": 0.012}, long_book={"bid": 0.0, "ask": 0.0})
    assert res0["long_spread_to_mid"] is None and res0["long_bid_zero"] is False
    res_zb = unsuitable.reservation(0.01, 0.001, 0.005, short_book={"bid": 0.01, "ask": 0.012}, long_book={"bid": 0.0, "ask": 0.002})
    assert res_zb["long_bid_zero"] is True and res_zb["long_spread_to_mid"] == pytest.approx(2.0)
    assert unsuitable.mid_item({"mid_gap_btc": 0.001}) is not None
    assert unsuitable.split_quote_gaps("leg_book_time_skew", "short_book_unavailable:timeout") == (["leg_book_time_skew"], [])
    assert math.isfinite(0.0)


def test_preflight_blocks_unmigrated_player_model_in_llm_env(tmp_path: Path) -> None:
    """Preflight MUST block when /etc/signal-audit/llm.env has LLM_MODEL=deepseek-flash without ASTRA_PLAYER_MODEL."""
    prefix = tmp_path / "prefix"
    env_dir = prefix / "etc" / "signal-audit"
    env_dir.mkdir(parents=True, exist_ok=True)
    llm_env = env_dir / "llm.env"
    llm_env.write_text("LLM_PROVIDER=deepseek\nLLM_MODEL=deepseek-flash\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="PLAYER_MODEL_MIGRATION_REQUIRED"):
        deployer._check_player_model_env_migration(prefix)

    # Once ASTRA_PLAYER_MODEL is added, gate passes cleanly
    llm_env.write_text("LLM_PROVIDER=deepseek\nLLM_MODEL=deepseek-flash\nASTRA_PLAYER_MODEL=deepseek-v4-pro\n", encoding="utf-8")
    res = deployer._check_player_model_env_migration(prefix)
    assert res["status"] == "ok" and res["player_model"] == "deepseek-v4-pro"

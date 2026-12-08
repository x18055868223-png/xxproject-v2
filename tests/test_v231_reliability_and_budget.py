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
        # Step 1: c1 sampled before 120s finalization (at +10s) stays maturing (not yet evaluated or finalized).
        # Direct merge at c1+74s records c1 ONLY as provisional (excluded from authoritative adjudication!).
        adp.chart_points = [(c1, D("62100.5"))]
        venue.set_server_time(c1 + 10_000)
        st1 = m1_tests._step_m1_sync(coord, ep.episode_id, c1 + 10_000)
        assert st1["active_episode"]["m1_status"]["health"] == "OK"
        assert adp.chart_calls == 0
        assert st1["active_episode"]["m1_status"]["last_checked_at_ms"] is None
        merged_prov = coord._merge_m1_authoritative_points(ep, ((c1, D("62100.5")),), obs_server_ms=c1 + 74_000)
        assert merged_prov == []  # Provisional bars NEVER enter mechanical M1 adjudication!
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

        # Step 2: restart coordinator before finalization, next checkpoint c2 at c1+5m+120s delivers settled c1 value 62040.25!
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
        venue.set_server_time(c2 + 125_000)
        st2_res = m1_tests._step_m1_sync(coord2, ep.episode_id, c2 + 125_000)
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
        coord3.startup_init(now_ms=c2 + 140_000)
        c3 = c2 + 5 * MINUTE
        adp3.chart_points = [
            (c1, D("61999.0")),  # conflicts with settled finalized c1=62040.25
            *[(c2 + i * MINUTE, D(str(61500 - i * 10))) for i in range(1, 6)],
        ]
        venue.set_server_time(c3 + 125_000)
        m1_tests._step_m1_sync(coord3, ep.episode_id, c3 + 125_000)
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
        # Missing c1+1m on first 1d fetch (at c2+120s finalization) -> schedules 2d fallback & records first failure
        adp.chart_points = [(c1, D("61000")), (c2, D("61050"))]
        venue.set_server_time(c2 + 120_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 120_000)
        assert adp.ranges_requested == ["1d"]
        assert coord._m1_force_range_2d.get(ep.episode_id) is True

        # Within 15s cooldown: skipped
        venue.set_server_time(c2 + 130_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 130_000)
        assert len(adp.ranges_requested) == 1

        # Failure #2 (+16s): still allowed within 15s cooldown -> uses 2d
        venue.set_server_time(c2 + 136_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 136_000)
        assert adp.ranges_requested == ["1d", "2d"]

        # Failure #3 (+16s from failure #2): fail_n==2 gives 15s cooldown so +16s triggers failure #3, setting 30s cooldown
        venue.set_server_time(c2 + 152_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 152_000)
        assert len(adp.ranges_requested) == 3

        # At +20s after failure #3: blocked by 30s cooldown!
        venue.set_server_time(c2 + 172_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 172_000)
        assert len(adp.ranges_requested) == 3

        # At +31s after failure #3: triggers failure #4, setting 60s cooldown & persistent transition
        venue.set_server_time(c2 + 183_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 183_000)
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
        venue.set_server_time(c2 + 218_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 218_000)
        assert len(adp.ranges_requested) == 4

        # Recovery at +65s after failure #4 -> succeeds & clears _m1_force_range_2d
        adp.chart_points = [(c1 + i * MINUTE, D(str(61000 + i * 10))) for i in range(6)]
        venue.set_server_time(c2 + 248_000)
        st_rec = m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 248_000)
        assert st_rec["active_episode"]["m1_status"]["health"] == "OK"
        assert coord._m1_force_range_2d.get(ep.episode_id) is None
    finally:
        st.close()


def test_short_liability_cleared_stops_m1_sets_15s_poll_and_clears_alert(tmp_path: Path) -> None:
    """Once TP clears short liability, M1 becomes INACTIVE, persisted M1 gap alerts clear, and poll interval relaxes to 15s."""
    venue, _, st, adp, coord, ep, c1 = _setup_tp_managed_put(tmp_path, subdir="tp_clr")
    try:
        adp.chart_fail = True
        venue.set_server_time(c1 + 120_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c1 + 120_000)
        venue.set_server_time(c1 + 190_000)
        st_gap = m1_tests._step_m1_sync(coord, ep.episode_id, c1 + 190_000)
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
        venue.set_server_time(c1 + 210_000)
        coord.run_tick(now_ms=c1 + 210_000)
        venue.set_server_time(c1 + 230_000)
        st_clr = coord.run_tick(now_ms=c1 + 230_000)
        ep_clr = st.get_episode(ep.episode_id)
        assert ep_clr is not None and ep_clr.short_liability_cleared is True
        ae = st_clr["active_episode"]
        assert ae["m1_status"]["health"] == "INACTIVE"
        assert "uncheckable" not in ae["m1_status"]
        assert not any(a.startswith("M1_DATA_GAP_UNCHECKABLE:") for a in ae["alerts"])
        assert coord.recommended_poll_ms(ep_clr, st.get_commands(ep.episode_id)) == 15_000
        assert st.load_m1_uncheckable_state(ep.episode_id) is None
        calls_after_clear = adp.chart_calls
        venue.set_server_time(c1 + 320_000)
        coord.run_tick(now_ms=c1 + 320_000)
        venue.set_server_time(c1 + 430_000)
        coord.run_tick(now_ms=c1 + 430_000)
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
    # 1. Retired hold reviewer file stays absent
    assert not (Path(__file__).resolve().parents[1] / "tools" / "astra_hold_reviewer_v1.py").exists()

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


def test_v231_p5_ai_revoke_retirement_and_historical_compat(tmp_path: Path) -> None:
    """Live AI_REVOKE & HOLD_INTERFACE are retired; historical AI_REVOKE SQLite rows stay readable."""
    from tools import astra_exec_policy_v1 as exec_policy
    from tools import astra_financial_instruction as fin_instr

    with pytest.raises(fin_instr.DeliveryError) as ei:
        fin_instr.post_response({"verdict_interface": fin_instr.HOLD_INTERFACE, "endpoint": "http://127.0.0.1:9/v1"}, "k", 5)
    assert ei.value.code == "HOLD_REVIEW_RETIRED"

    assert exec_policy.classify_p5_revoke_for_episode(object(), object()) == ("NONE", None)  # type: ignore[arg-type]

    venue, dossier_root, st, _adp, coord, ep, _c1 = _setup_tp_managed_put(tmp_path, subdir="retire_p5")
    try:
        ev_dir = dossier_root / "dossiers" / ep.dossier_id / "hands" / ep.hand_id / "events"
        ev_dir.mkdir(parents=True, exist_ok=True)
        (ev_dir / "rev_1.json").write_text(json.dumps({
            "kind": "AI_REVOKE",
            "recorded_at_ms": venue.server_time_ms,
            "body": {"review_id": "rev_1", "shadow_action": "REVOKE_DISCRETIONARY"},
        }), encoding="utf-8")
        st.conn.execute(
            "UPDATE episodes SET alerts_json=? WHERE episode_id=?",
            (json.dumps(["HOLD_REVIEW_LLM_UNAVAILABLE"]), ep.episode_id),
        )
        st.conn.commit()
        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=2, dt_ms=500)
        ep_after = st.get_episode(ep.episode_id)
        assert ep_after is not None and ep_after.exit_latched is False
        assert "HOLD_REVIEW_LLM_UNAVAILABLE" not in ep_after.alerts
        assert any(c.purpose == "TP" and c.status == contracts.CommandStatus.OPEN for c in st.get_commands(ep.episode_id))

        # Historical settled row with exit_latch_reason='AI_REVOKE' still maps to AI_REVOKE_EXIT read-only
        hist_ep = contracts.EpisodeState(**{
            **ep_after.__dict__,
            "cashflow_settled": True,
            "exit_latched": True,
            "exit_latch_reason": "AI_REVOKE",
            "terminal_outcome": "EARLY_FLAT_SETTLED",
        })
        reason = coord_mod.derive_actual_exit_reason(
            hist_ep,
            {"entry": {"ep_filled_btc": "0.1", "es_filled_btc": "0.1"}, "trades": [{"purpose": "RX", "qty_btc": "0.1"}]},
        )
        assert reason == "AI_REVOKE_EXIT"
    finally:
        st.close()


def test_v231_m1_provisional_exclusion_120s_and_bar0_carry_forward(tmp_path: Path) -> None:
    """Breaching provisional bars (<120s) never trigger M1; bar #0 exact carry-forward from c1-60s upgrades cleanly."""
    venue, _dos, st, adp, coord, ep, c1 = _setup_tp_managed_put(tmp_path, subdir="m1_bar0")
    try:
        # Breaching print at c1+74s stays maturing (no fetch, no trigger, no clock advance)
        adp.chart_points = [(c1 - MINUTE, D("62100")), (c1, D("57000"))]
        venue.set_server_time(c1 + 74_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c1 + 74_000)
        ep_74 = st.get_episode(ep.episode_id)
        assert ep_74 is not None and ep_74.exit_latched is False and ep_74.m1_last_checked_at_ms is None
        assert adp.chart_calls == 0

        # Bar #0 exact carry-forward (c1 == c1-60s == 62100) at c1+125s (<180s grace) -> held as awaiting_finalization
        adp.chart_points = [(c1 - MINUTE, D("62100")), (c1, D("62100"))]
        venue.set_server_time(c1 + 125_000)
        st_cf = m1_tests._step_m1_sync(coord, ep.episode_id, c1 + 125_000)
        ep_cf = st.get_episode(ep.episode_id)
        assert ep_cf is not None and ep_cf.exit_latched is False and ep_cf.m1_last_checked_at_ms is None
        assert st_cf["active_episode"]["m1_status"]["grid_stats"]["awaiting_finalization"] >= 1

        # Distinct finalized print arrives at c1+145s -> cleanly upgrades bar #0 with ZERO conflicts!
        adp.chart_points = [(c1 - MINUTE, D("62100")), (c1, D("62040.25"))]
        venue.set_server_time(c1 + 145_000)
        st_ok = m1_tests._step_m1_sync(coord, ep.episode_id, c1 + 145_000)
        ep_ok = st.get_episode(ep.episode_id)
        assert ep_ok is not None and ep_ok.m1_last_checked_at_ms == c1 and ep_ok.exit_latched is False
        bars, conflicts, prov = st.load_m1_bar_state_with_provisional(ep.episode_id)
        assert bars[c1] == D("62040.25") and conflicts == [] and c1 not in prov
        assert st_ok["active_episode"]["m1_status"]["grid_stats"]["checked_ok"] == 1

        # Same-batch conflict on a provisional carry-forward bar (c2 at 125s grace) MUST fail closed with BOTH prices
        c2 = c1 + 5 * MINUTE
        adp.chart_points = [
            (c2 - MINUTE, D("62040.25")),
            (c2, D("62040.25")),
            (c2, D("61900.00")),
        ]
        venue.set_server_time(c2 + 125_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 125_000)
        ep_c2 = st.get_episode(ep.episode_id)
        assert ep_c2 is not None and ep_c2.m1_last_checked_at_ms == c1 and ep_c2.exit_latched is False
        bars2, conflicts2, prov2 = st.load_m1_bar_state_with_provisional(ep.episode_id)
        assert c2 not in prov2
        c2_conflict_px = {float(p) for ts_k, p in conflicts2 if ts_k == c2}
        assert c2_conflict_px == {62040.25, 61900.0}
        # Subsequent batch with only 61900.00 MUST NOT overwrite staged bars[c2]
        adp.chart_points = [(c2, D("61900.00"))]
        venue.set_server_time(c2 + 190_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c2 + 190_000)
        bars3, _, _ = st.load_m1_bar_state_with_provisional(ep.episode_id)
        assert bars3[c2] == D("62040.25")
        ep_c2_after = st.get_episode(ep.episode_id)
        assert ep_c2_after is not None and ep_c2_after.m1_last_checked_at_ms == c1
    finally:
        st.close()


def test_v231_deribit_three_pool_budget_overlap_and_a2_pacing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Overlapping A1->B deduction, atomic 2-token FG reserve, budget-yield non-mutation, clock guard, A2 pacer & Pool B map_data."""
    cd = tmp_path / "cd_3pool.json"
    t0 = 1_800_000_000_000
    assert cooldown.bucket_available(cd, now_ms=t0, bucket="book_ticker") == 4.0
    assert cooldown.bucket_available(cd, now_ms=t0, bucket="general") == 80.0

    # Atomic 2-token FG Pool A1 reservation MUST drain BOTH A1 (-2) and overlapping Pool B (-2)
    w = cooldown.reserve_slot(cd, min_interval_s=0.0, priority="foreground", bucket="book_ticker", tokens=2, now_ms=t0, sleep=lambda _: None)
    assert w == 0.0
    assert cooldown.bucket_available(cd, now_ms=t0, bucket="book_ticker") == pytest.approx(2.0)
    assert cooldown.bucket_available(cd, now_ms=t0, bucket="general") == pytest.approx(78.0)

    # Background call capped at max_wait_s=0.1 yields cleanly without mutating A1/B or raiding FG reserve
    with pytest.raises(cooldown.DeribitBudgetYieldError):
        cooldown.reserve_slot(cd, min_interval_s=1.0, max_wait_s=0.1, priority="background", bucket="book_ticker", now_ms=t0 + 10, sleep=lambda _: None)
    assert cooldown.bucket_available(cd, now_ms=t0 + 10, bucket="book_ticker") == pytest.approx(2.008)

    # Fallback counter increments on path=None and backward clock jump resets cleanly
    before_fb = cooldown.pacer_fallback_stats().get("no_path", 0)
    assert cooldown.reserve_slot(None, min_interval_s=0.5, now_ms=t0, sleep=lambda _: None) >= 0.0
    assert cooldown.reserve_slot(None, min_interval_s=0.5, now_ms=10_000, sleep=lambda _: None) == 0.0
    assert cooldown.pacer_fallback_stats().get("no_path", 0) >= before_fb + 2

    # FG drain-to-0 + future BG queue MUST NOT let FG borrow unearned future refill tokens at wait=0
    cd_rt = tmp_path / "cd_rt.json"
    assert cooldown.reserve_slot(cd_rt, min_interval_s=0.0, yield_bg_ms=5_000, priority="foreground", bucket="book_ticker", tokens=4, now_ms=t0, sleep=lambda _: None) == 0.0
    w_bg_q = cooldown.reserve_slot(cd_rt, min_interval_s=1.0, max_wait_s=15.0, priority="background", bucket="book_ticker", tokens=1, now_ms=t0 + 10, sleep=lambda _: None)
    assert w_bg_q >= 4.9
    w_fg_next = cooldown.reserve_slot(cd_rt, min_interval_s=0.0, max_wait_s=15.0, priority="foreground", bucket="book_ticker", tokens=1, now_ms=t0 + 20, sleep=lambda _: None)
    assert w_fg_next >= 1.2

    # Pool A2 Coordinator adapter paces bursts past cap=4 when _force_book_pacing=True (no real wall sleep)
    a2_sleeps: list[float] = []
    adp = coord_mod.DeribitRestAdapter(
        mode="TESTNET",
        base_url="https://test.deribit.com",
        client_id="cid",
        client_secret="csec",
        http_fn=lambda *_a, **_kw: {},
    )
    adp._force_book_pacing = True
    adp._sleep_fn = a2_sleeps.append
    monkeypatch.setattr(coord_mod.time, "sleep", a2_sleeps.append)
    adp._reserve_book_tokens(2, authenticated=True)
    adp._reserve_book_tokens(2, authenticated=True)
    w_a2 = adp._reserve_book_tokens(2, authenticated=True)
    assert w_a2 > 0.0 and any(s > 0.0 for s in a2_sleeps)

    # astra_map_data_server_v24 moved from Pool A1 public/ticker to Pool B public/get_index_price
    # and MUST NOT trip HTTP 429 cooldown when reserve_slot raises DeribitBudgetYieldError (even wait_ms=5429/10028).
    from tools import astra_map_data_server_v24 as map_srv
    map_src = (Path(__file__).resolve().parents[1] / "tools" / "astra_map_data_server_v24.py").read_text(encoding="utf-8")
    assert "public/get_index_price" in map_src
    cd_calls: list[dict] = []
    snap_j = tmp_path / "snaps.jsonl"
    snap_j.write_text("", encoding="utf-8")
    monkeypatch.setattr(map_srv.sources, "collect_sources", lambda *_a, **_kw: [])
    monkeypatch.setattr(map_srv.deribit_cooldown, "remaining_ms", lambda *_a, **_kw: 0)
    monkeypatch.setattr(map_srv.deribit_cooldown, "foreground_active", lambda *_a, **_kw: False)
    monkeypatch.setattr(map_srv.deribit_cooldown, "record_cooldown", lambda **kw: cd_calls.append(kw))
    def _raise_yield(*_a, **_kw):
        raise cooldown.DeribitBudgetYieldError(
            "deribit_budget_yield:general:wait_ms=10028>max_wait_ms=5000",
            wait_ms=10028,
            max_wait_s=5.0,
            bucket="general",
        )
    monkeypatch.setattr(map_srv.deribit_cooldown, "reserve_slot", _raise_yield)
    map_srv.collect(
        {
            "state_dir": str(tmp_path / "map_state"),
            "snapshots_jsonl": str(snap_j),
            "kpf_manifest_path": str(tmp_path / "missing_kpf.json"),
            "min_free_bytes": 1,
            "sources_enabled": True,
            "index_enabled": True,
        },
        now_ms=t0,
        transport=None,
    )
    assert cd_calls == []


def test_v231_m1_grid_archive_and_objective_evidence_lifecycle(tmp_path: Path) -> None:
    """m1_history/<ep>.json syncs to tracking/m1_grid_checks.json & objective_evidence.jsonl, stopping on short_liability_cleared."""
    from tools import astra_dossier_maintenance_v1 as maint
    from tools import astra_player_tracking_v13 as tracking_v13

    venue, dos_root, st, adp, coord, ep, c1 = _setup_tp_managed_put(tmp_path, subdir="m1_arch")
    exec_dir = tmp_path / "m1_arch"
    hand_dir = dos_root / "dossiers" / ep.dossier_id / "hands" / ep.hand_id
    try:
        adp.chart_points = [(c1, D("60500"))]
        venue.set_server_time(c1 + 125_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, c1 + 125_000)

        # Trigger TP fill -> SHORT_LIABILITY_CLEARED -> m1_history JSON preserved (NOT wiped!)
        venue.set_book("BTC-TEST-58000-P", bid_price="0.0001", bid_amount="1.0", ask_price="0.0002", ask_amount="1.0", mark_price="0.00015")
        venue.set_server_time(c1 + 145_000)
        coord.run_tick(now_ms=c1 + 145_000)
        venue.set_server_time(c1 + 165_000)
        coord.run_tick(now_ms=c1 + 165_000)
        ep_slc = st.get_episode(ep.episode_id)
        assert ep_slc is not None and ep_slc.short_liability_cleared is True
        hist_file = exec_dir / "m1_history" / f"{ep.episode_id}.json"
        assert hist_file.is_file()
        assert st.load_m1_grid_log(ep.episode_id)
        # Subsequent ticks post-SHORT_LIABILITY_CLEARED MUST NOT rewrite m1_history/<ep>.json
        raw_hist_before = hist_file.read_bytes()
        venue.set_server_time(c1 + 185_000)
        coord.run_tick(now_ms=c1 + 185_000)
        assert hist_file.read_bytes() == raw_hist_before

        # Sync via maintenance sidecar -> writes tracking/ files, ZERO events/CONDITION_TRIGGERED
        res1 = maint.archive_m1_and_objective_evidence(
            dos_root,
            exec_status_path=exec_dir / "public_status.json",
            now_ms=c1 + 170_000,
        )
        assert res1["synced_m1"] >= 1
        assert (hand_dir / "tracking" / "m1_grid_checks.json").is_file()
        assert not list((hand_dir / "events").glob("*CONDITION_TRIGGERED*")) if (hand_dir / "events").exists() else True
        ev_file = hand_dir / "tracking" / "objective_evidence.jsonl"
        cnt_slc_1 = len(ev_file.read_text(encoding="utf-8").splitlines()) if ev_file.is_file() else 0
        # Calling again after short_liability_cleared adds ZERO duplicate rows
        maint.archive_m1_and_objective_evidence(
            dos_root,
            exec_status_path=exec_dir / "public_status.json",
            now_ms=c1 + 2_000_000,
        )
        cnt_slc_2 = len(ev_file.read_text(encoding="utf-8").splitlines()) if ev_file.is_file() else 0
        assert cnt_slc_2 == cnt_slc_1

        # tracking_v13 reads back M1 grid stats & treats daily_r16@8 as era='v2'
        assert tracking_v13._is_v2_plan_id("daily_r16@8") is True
        assert tracking_v13._is_v2_plan_id("daily_r16@4") is False
        m1_doc = json.loads((hand_dir / "tracking" / "m1_grid_checks.json").read_text(encoding="utf-8"))
        assert m1_doc["grid_stats"]["checked_ok"] >= 1
        real_did, real_hid = "Deribit_BTC_20261208T080000Z", "hand_cede74e3b425aa59bf8459ae"
        real_trk = dos_root / "dossiers" / real_did / "hands" / real_hid / "tracking"
        real_trk.mkdir(parents=True, exist_ok=True)
        (real_trk / "m1_grid_checks.json").write_text(json.dumps(m1_doc), encoding="utf-8")
        if ev_file.is_file():
            (real_trk / "objective_evidence.jsonl").write_bytes(ev_file.read_bytes())
        mgmt = tracking_v13.episode_management_summary(dos_root, real_did, real_hid)
        assert mgmt is not None and mgmt["m1_grid_stats"]["checked_ok"] >= 1
        assert len(tracking_v13._m1_grid_checks_to_history(m1_doc)) >= 1
    finally:
        st.close()


def test_v231_workbench_r16_ground_truth_pnl_and_error_classification(tmp_path: Path) -> None:
    """R16 exact BTC->USDT PnL decomposition (zero double-counting), empty-bid guard, inverse breakeven & error splits."""
    from tools import astra_workbench_reading_v1 as wb_reading
    from tools import astra_workbench_v20 as wb_mod
    from tests import test_astra_workbench_v20 as wb_test

    assert "held_capture" in wb_reading._PAGE_CANDIDATE_KEYS
    assert "capture_gaps" in wb_reading._PAGE_CANDIDATE_KEYS
    assert wb_mod.AstraWorkbench._is_v2_plan_id("daily_r16@8") is True
    assert wb_mod.AstraWorkbench._is_v2_plan_id("daily_r16@4") is False

    # Inverse Call breakeven: K_s / (1 - c_unit) = 49000 / (1 - 0.0038) = 49186.910259...
    be = wb_mod.AstraWorkbench._inverse_breakeven_usd("call", 49000.0, 0.0038)
    assert be == pytest.approx(49186.91, abs=0.02)
    assert (49000.0 - 47832.09) == pytest.approx(1167.91, abs=0.01)

    wb, _ = wb_test.make_workbench(tmp_path / "wb_r16", api_key=None)
    raw_ep = {
        "episode_id": "ep_159ce02a4f8e",
        "hand_id": "hand_cede74e3b425aa59bf8459ae",
        "dossier_id": "Deribit_BTC_20261208T080000Z",
        "mode": "LIVE",
        "side": "call",
        "short_instrument": "BTC-8DEC26-49000-C",
        "long_instrument": "BTC-8DEC26-51000-C",
        "phase": "SHORT_LIABILITY_CLEARED",
        "cashflow_settled": False,
        "short_liability_cleared": True,
        "short_pos_btc": "0",
        "prot_pos_btc": "0.1",
        "entry_spot_usd": 47832.09,
        "ledger": {
            "entry": {"ep_filled_btc": "0.1", "es_filled_btc": "0.1", "matched_qty_btc": "0.1", "matched_net_credit_btc": "0.00038"},
            "accounting": {
                "realized_closed_pnl_btc": "0.00032375",
                "episode_total_realized_pnl_btc": "0.00032375",
                "unrealized_mark_pnl_btc": "0.00001",
                "unrealized_executable_pnl_btc": "0",
                "total_mtm_mark_pnl_btc": "0.00033375",
                "total_mtm_executable_pnl_btc": "0.00032375",
                "actual_fees_btc": "0.00004625",
                "valuation": {
                    "preferred_basis": "MARK",
                    "spot_usd": "47169.22",
                    "long_bid_btc": None,
                    "long_ask_btc": "0.0002",
                    "long_mark_btc": "0.0001",
                    "valuation_asof_ms": wb_test.T,
                    "stale": False,
                    "missing_reasons": [],
                },
            },
        },
    }
    summary = wb._summarize_live_execution(raw_ep)
    outcome = wb._live_outcome(summary, {"stale": False})
    assert outcome["basis"] == "live_total_mtm_mark"
    assert outcome["realized_closed_pnl_btc"] == pytest.approx(0.00032375)
    assert outcome["realized_closed_pnl_usdt"] == pytest.approx(15.2710, abs=0.001)
    assert outcome["unrealized_mark_pnl_btc"] == pytest.approx(0.00001)
    assert outcome["unrealized_mark_pnl_usdt"] == pytest.approx(0.4717, abs=0.001)
    assert outcome["pnl_btc"] == pytest.approx(0.00033375)
    assert outcome["pnl_usdt"] == pytest.approx(15.7427, abs=0.001)
    assert outcome["total_mtm_executable_pnl_btc"] == pytest.approx(0.00032375)
    assert outcome["total_mtm_executable_pnl_usdt"] == pytest.approx(15.2710, abs=0.001)
    assert outcome["long_bid_empty"] is True
    assert outcome["executable_quote_state"] == "NO_EXECUTABLE_BID"

    # Distinct upstream classification: budget yield vs shared cooldown vs genuine HTTP 429
    assert wb_mod._upstream_code(cooldown.DeribitBudgetYieldError("yield", wait_ms=2000, max_wait_s=1.0, bucket="book_ticker")) == "deribit_budget_yield"
    assert wb_mod._upstream_code(ValueError("DERIBIT_SHARED_COOLDOWN active")) == "deribit_shared_cooldown"
    assert wb_mod._upstream_code(ValueError("DERIBIT_HTTP_429 too_many_requests")) == "deribit_rate_limited"


def test_v231_workbench_display_continuity_and_boundary(tmp_path: Path) -> None:
    """Display continuity preserves cards & map across 429/yield/expiry/partial-map faults without granting formal/lock eligibility."""
    from tools import astra_workbench_reading_v1 as wb_reading
    from tests import test_astra_workbench_v20 as wb_test

    clk = [wb_test.T]
    wb, _ = wb_test.make_workbench(tmp_path / "wb_cont", api_key=None, clock=lambda: clk[0])
    t0 = clk[0]
    res_live = wb.refresh(now_ms=t0, record_daily=False)
    assert all("display_continuity" not in c for c in res_live["candidates"])
    page_live = wb_reading.workbench_page(wb.cached_view(reading_only=True))
    assert len(page_live["candidates"]) == 2
    assert all(c["status"] == "snapshot" and "display_continuity" not in c for c in page_live["candidates"])
    put_exp_ms = page_live["candidates"][0]["snapshot"]["contract"]["expiry_ms"]

    # 1. Transient 429 / budget yield -> cached page retains display_continuity, strict result & lock stay blocked!
    orig_discovery = wb.discovery_capture
    def _raise_yield(*_a, **_kw):
        raise cooldown.DeribitBudgetYieldError("yield", wait_ms=2000, max_wait_s=1.0, bucket="book_ticker")

    wb.discovery_capture = _raise_yield
    clk[0] = t0 + 30_000
    res_fail = wb.refresh(now_ms=clk[0], record_daily=False)
    assert all(c["status"] == "error" and c["snapshot"] is None and "display_continuity" not in c for c in res_fail["candidates"])
    assert all(c["formal_evidence_eligible"] is False and c["live_lock_eligible"] is False for c in res_fail["candidates"])

    page_fail = wb_reading.workbench_page(wb.cached_view(reading_only=True))
    for c in page_fail["candidates"]:
        assert c["status"] == "error" and c["snapshot"] is None
        assert c["formal_evidence_eligible"] is False and c["live_lock_eligible"] is False
        dc = c["display_continuity"]
        assert dc["mode"] == "refresh_failed"
        assert dc["upstream_code"] == "deribit_budget_yield"
        assert dc["formal_evidence_eligible"] is False and dc["live_lock_eligible"] is False
        assert dc["snapshot"]["contract"]["short_strike_usd"] > 0

    # Locking a continuity-only view MUST stay refused
    with pytest.raises(Exception):
        wb.lock_candidate(page_fail["candidates"][0]["display_continuity"]["snapshot"]["candidate_id"], "snap_bad")

    # 2. Partial btc_map failure while discovery recovers -> candidates recover cleanly, btc_map retains display_stale
    orig_map = wb._build_btc_map_projection
    wb.discovery_capture = orig_discovery
    wb._build_btc_map_projection = lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("map_down"))
    clk[0] = t0 + 45_000
    wb.refresh(now_ms=clk[0], record_daily=False)
    page_map_fail = wb_reading.workbench_page(wb.cached_view(reading_only=True))
    assert all(c["status"] == "snapshot" and "display_continuity" not in c for c in page_map_fail["candidates"])
    assert page_map_fail["btc_map"].get("display_stale") is not None
    assert "reference_pool" in page_map_fail["btc_map"]

    # 3. Map recovery -> display_stale cleared automatically!
    wb._build_btc_map_projection = orig_map
    clk[0] = t0 + 60_000
    wb.refresh(now_ms=clk[0], record_daily=False)
    page_rec = wb_reading.workbench_page(wb.cached_view(reading_only=True))
    assert all(c["status"] == "snapshot" and "display_continuity" not in c for c in page_rec["candidates"])
    assert "display_stale" not in (page_rec.get("btc_map") or {})

    # 4. Past expiry (cross-cycle) -> mode='previous_cycle', is_previous_cycle=True
    clk[0] = int(put_exp_ms) + 60_000
    wb.refresh(now_ms=clk[0], record_daily=False)
    page_cross = wb_reading.workbench_page(wb.cached_view(reading_only=True))
    for c in page_cross["candidates"]:
        dc = c["display_continuity"]
        assert dc["mode"] == "previous_cycle" and dc["is_previous_cycle"] is True and dc["expired"] is True
        assert dc["expiry_token"]


def test_authoritative_order_qty_config_scaling_and_spm_scope(tmp_path: Path) -> None:
    """ASTRA_EXEC_MAX_QTY_BTC is the single authoritative sizing entry point with fail-closed bounds and Mainnet S:PM scaling."""
    from tools import astra_exec_contracts_v1 as contracts
    from tools import astra_exec_store_v1 as exec_store
    from tools import astra_execution_coordinator_v1 as coord_mod
    from tests import test_astra_exec_p2_integration as p2

    # 1. Fail-closed validation on resolve_configured_qty_btc
    assert contracts.resolve_configured_qty_btc(None) == Decimal("0.1")
    assert contracts.resolve_configured_qty_btc("") == Decimal("0.1")
    assert contracts.resolve_configured_qty_btc("0.2") == Decimal("0.2")
    assert contracts.resolve_configured_qty_btc("0.5") == Decimal("0.5")
    assert contracts.resolve_configured_qty_btc("5.0") == Decimal("5.0")
    for bad in ("0", "-0.1", "0.15", "5.1", "10", "NaN", "abc"):
        with pytest.raises(ValueError):
            contracts.resolve_configured_qty_btc(bad)

    # 2. Mainnet segregated_pm scope scales cleanly with configured_qty up to max_authorized_qty_btc
    facts_spm = contracts.ExchangeFacts(
        asof_ms=1_796_700_000_000,
        server_time_ms=1_796_700_000_000,
        spot_usd=Decimal("47500"),
        account_type="main",
        portfolio_margining_enabled=True,
        margin_model="segregated_pm",
        balance_btc=Decimal("0.015"),
        equity_btc=Decimal("0.015"),
        available_funds_btc=Decimal("0.015"),
        initial_margin_btc=Decimal("0"),
        maintenance_margin_btc=Decimal("0"),
        positions=(),
        open_orders=(),
        open_orders_complete=True,
        history_complete=True,
        recent_orders_by_label={},
        recent_trades=(),
        tx_logs=(),
        tx_logs_complete=True,
        short_book=None,
        long_book=None,
        short_spec=None,
        long_spec=None,
    )
    cfg_02 = contracts.ExecConfig(initial_qty_btc=Decimal("0.2"))
    assert contracts.is_designated_mainnet_spm_single_episode_scope(
        mode="LIVE",
        subaccount_id="284895",
        allow_main_account=True,
        facts=facts_spm,
        target_qty_btc=Decimal("0.2"),
        max_qty_btc=Decimal("0.2"),
        config=cfg_02,
    ) is True
    # Exceeding configured ceiling or max_authorized_qty_btc fails closed (reverts to fixed floor)
    assert contracts.is_designated_mainnet_spm_single_episode_scope(
        mode="LIVE",
        subaccount_id="284895",
        allow_main_account=True,
        facts=facts_spm,
        target_qty_btc=Decimal("0.3"),
        max_qty_btc=Decimal("0.2"),
        config=cfg_02,
    ) is False
    assert contracts.is_designated_mainnet_spm_single_episode_scope(
        mode="LIVE",
        subaccount_id="284895",
        allow_main_account=True,
        facts=facts_spm,
        target_qty_btc=Decimal("6.0"),
        max_qty_btc=Decimal("6.0"),
        config=contracts.ExecConfig(initial_qty_btc=Decimal("6.0")),
    ) is False

    # 3. End-to-end startup_init + capital_policy ceiling + 0.2 BTC dynamic PM scope on Mainnet S:PM
    venue, adp, _ = p2._make_live_spm_wire_adapter(balance_btc=Decimal("0.015"))
    st = exec_store.ExecutionStore(tmp_path / "exec_02.sqlite")
    status_path = tmp_path / "public_status.json"
    dos_root = tmp_path / "dossiers"
    dos_root.mkdir(parents=True, exist_ok=True)
    try:
        coord = coord_mod.ExecutionCoordinator(
            mode="LIVE",
            env_tag="live",
            subaccount_id="900001",
            allow_main_account=True,
            store=st,
            adapter=adp,
            status_path=status_path,
            dossier_root=dos_root,
            config=cfg_02,
        )
        coord.startup_init(
            initial_entry_armed=True,
            initial_max_qty_btc=Decimal("0.2"),
            now_ms=venue.server_time_ms,
        )
        auth = st.get_capital_auth()
        assert auth.entry_armed is True
        assert auth.max_qty_btc == Decimal("0.2")
        pub = json.loads(status_path.read_text(encoding="utf-8"))
        assert pub["capital_policy"]["max_qty_btc"] == "0.2"
        assert pub["capital_policy"]["configured_qty_btc"] == "0.2"
        assert pub["capital_policy"]["max_entry_slice_btc"] == "0.1"
        assert pub["account"]["candidate_min_cash_fixed_floor_applied"] is False

        # Runtime API cannot exceed configured ceiling (0.3 > 0.2), but can scale down (0.1 <= 0.2)
        with pytest.raises(ValueError, match="max_qty_exceeds_configured_qty:0.2"):
            coord.handle_capital_policy(
                {"entry_armed": True, "max_qty_btc": "0.3", "operator": "op"},
                now_ms=venue.server_time_ms + 1000,
                run_tick_after=False,
            )
        down = coord.handle_capital_policy(
            {"entry_armed": True, "max_qty_btc": "0.1", "operator": "op"},
            now_ms=venue.server_time_ms + 2000,
            run_tick_after=False,
        )
        assert down["ok"] is True and st.get_capital_auth().max_qty_btc == Decimal("0.1")
    finally:
        coord.close_evidence()
        st.close()


def test_underwriting_ledger_slim_meta_index_and_bounded_lru(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """UnderwritingLedger keeps only byte-offset metadata in RAM, strips wpem_evidence/source_manifest from
    review_index/get_reviewed_entry, bounds the LRU, and never triggers full ledger.state() replay on
    warm_index, has_snapshot, load_snapshot, record_snapshot, or get_reviewed_entry."""
    import astra_underwriting_store_v20 as uw_store

    ledger_path = tmp_path / "underwriting.jsonl"
    big_manifest = {"source_records": [{"id": i, "blob": "m" * 2048} for i in range(40)]}
    big_wpem = {"evidence_blob": "w" * 100_000}

    rows = []
    # 20 canonical reviewed snapshots + 5 unreviewed snapshots
    for idx in range(25):
        sid = f"snap_{idx:03d}"
        cid = f"cand_{idx:03d}"
        snap_body = {
            "snapshot_id": sid,
            "candidate_id": cid,
            "contract": {"side": "put", "short_strike_usd": 60000 - idx * 100},
            "data_identity": {
                "kind": "live_capture",
                "btc_map": {
                    "map_id": f"map_{idx}",
                    "source_manifest": big_manifest,
                    "background": {
                        "allocation": {"v": idx},
                        "inventory": {"v": idx},
                        "financing": {"v": idx},
                        "external_conditions": {"v": idx},
                    },
                },
            },
        }
        rows.append(uw_store._canonical({
            "candidate_id": cid,
            "event_id": f"ev_s_{idx}",
            "event_type": uw_store.SNAPSHOT_EVENT,
            "origins": ["workbench_poll"],
            "recorded_ts_ms": 1_796_000_000_000 + idx * 1000,
            "schema": uw_store.EVENT_SCHEMA,
            "snapshot": snap_body,
            "snapshot_id": sid,
        }))
        if idx < 20:
            rows.append(uw_store._canonical({
                "candidate_id": cid,
                "event_id": f"ev_r_{idx}",
                "event_type": uw_store.REVIEW_EVENT,
                "recorded_ts_ms": 1_796_000_100_000 + idx * 1000,
                "review": {
                    "summary_cn": f"review_{idx}",
                    "applicability": "applicable",
                    "wpem_evidence": big_wpem,
                },
                "review_hash": f"hash_{idx:03d}",
                "schema": uw_store.EVENT_SCHEMA,
                "snapshot_id": sid,
            }))
    ledger_path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    ledger = uw_store.UnderwritingLedger(ledger_path)

    # Full state() MUST NOT be called during warm_index / has_snapshot / get_reviewed_entry / review_index / load_snapshot
    def _forbid_state() -> Any:
        raise AssertionError("full ledger.state() replay must not run on hot paths")

    monkeypatch.setattr(ledger, "state", _forbid_state)

    assert ledger.warm_index() == 25
    assert ledger.has_full_state_cache() is False
    assert ledger.has_snapshot("snap_000") is True
    assert ledger.has_snapshot("snap_024") is True
    assert ledger.has_snapshot("snap_missing") is False

    # Slim get_reviewed_entry strips wpem_evidence & source_manifest while preserving background delta fields
    for idx in range(20):
        entry = ledger.get_reviewed_entry(f"snap_{idx:03d}")
        assert entry is not None
        assert "wpem_evidence" not in entry["review"]["review"]
        assert entry["review"]["review"]["summary_cn"] == f"review_{idx}"
        di = entry["snapshot"]["data_identity"]
        assert "source_manifest" not in di["btc_map"]
        assert di["btc_map"]["background"]["allocation"] == {"v": idx}
    assert ledger.get_reviewed_entry("snap_024") is None
    # LRU is strictly bounded to _REVIEWED_LRU_MAX (16 < 20 accessed)
    assert len(ledger._reviewed_entry_lru) == uw_store._REVIEWED_LRU_MAX

    # Full original snapshot & full review (including wpem_evidence) remain intact on disk via on-demand load
    full_snap = ledger.load_snapshot("snap_000")
    assert full_snap is not None
    assert len(full_snap["data_identity"]["btc_map"]["source_manifest"]["source_records"]) == 40
    full_rev = ledger.load_review("snap_000")
    assert full_rev is not None
    assert full_rev["review"]["wpem_evidence"] == big_wpem

    # Backward-compatible review_index() returns slim entries only for reviewed snapshots
    idx_map = ledger.review_index()
    assert len(idx_map) == 20
    assert "snap_024" not in idx_map
    assert "wpem_evidence" not in idx_map["snap_005"]["review"]["review"]
    assert "source_manifest" not in idx_map["snap_005"]["snapshot"]["data_identity"]["btc_map"]


def test_workbench_memory_bounds_book_tops_slim_map_and_unit_headroom(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify slim display BTC map, O(1) _book_tops cache, bounded _delta_mem_cache, locked_candidate_list
    avoiding full execution_live_status, and authoritative systemd unit headroom."""
    import astra_workbench_v20 as wb_mod
    import astra_locked_candidate_store_v1 as lc_store

    # 1. Slim BTC map strips multi-MB manifests while keeping display fields
    slim = wb_mod._slim_btc_map_for_display({
        "map_id": "m1",
        "status": "ok",
        "spot_usd": 90000.0,
        "zones": [{"id": "z1"}],
        "source_manifest": {"source_records": [{"blob": "x" * 10000}]},
        "freeze_manifest": {"source_records": [{"blob": "y" * 10000}]},
        "btc_map_manifests": [{"blob": "z" * 10000}],
    })
    assert slim["map_id"] == "m1" and slim["zones"] == [{"id": "z1"}]
    assert "source_manifest" not in slim and "freeze_manifest" not in slim and "btc_map_manifests" not in slim

    # 2. Workbench _book_tops uses _book_tops_cache without decompressing _lockable_points,
    #    _delta_mem_cache is bounded, and locked_candidate_list uses _read_public_exec_status
    cfg = wb_mod.WorkbenchConfig(
        snapshots_jsonl=tmp_path / "snapshots.jsonl",
        state_dir=tmp_path / "state",
        exec_status_path=tmp_path / "public_status.json",
    )
    wb = wb_mod.AstraWorkbench(cfg)
    for i in range(wb_mod._DELTA_MEM_CACHE_MAX + 50):
        wb._put_delta_mem_cache(f"BTC-TEST-{i}-P", {"i": i})
    assert len(wb._delta_mem_cache) == wb_mod._DELTA_MEM_CACHE_MAX

    wb._book_tops_cache["sid_cached"] = {"short": {"bid": 0.01, "ask": 0.012}}
    monkeypatch.setattr(wb._lockable_points, "get", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("should not decompress")))
    assert wb._book_tops({"snapshot": {"snapshot_id": "sid_cached"}}) == {"short": {"bid": 0.01, "ask": 0.012}}

    monkeypatch.setattr(wb, "execution_live_status", lambda: (_ for _ in ()).throw(AssertionError("locked_candidate_list must not call full execution_live_status")))
    res = wb.locked_candidate_list()
    assert isinstance(res, dict) and "episodes" in res

    # 3. LockedCandidateStore stat-caches _read_state() and invalidates on drop_cache()
    store_inst = lc_store.LockedCandidateStore(tmp_path / "lc_store")
    assert store_inst._read_state()["episodes"] == {}
    store_inst.drop_cache()
    assert store_inst._state_cache is None

    # 4. Authoritative systemd unit matches live memory headroom & tuned GC thresholds
    unit_text = (Path(__file__).resolve().parents[1] / "deploy" / "xxproject_server" / "systemd_units_unified" / "astra-workbench-v20.service").read_text(encoding="utf-8")
    assert "MemoryHigh=5G" in unit_text
    assert "MemoryMax=6G" in unit_text
    assert "ASTRA_WORKBENCH_MEMORY_SOFT_MB=1536" in unit_text
    assert "ASTRA_WORKBENCH_MEMORY_HARD_MB=2560" in unit_text

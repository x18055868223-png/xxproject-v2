"""V2.3.1 Delta-priority & flexible protection-leg width (2000 -> 2500 -> 1500) verification suite.

Covers:
- Priority order: short |Delta| closest to 0.24 first, then width priority 2000 -> 2500 -> 1500.
- Single-pass option-chain delta eligibility synchronized with flexible widths (no 3x full scans).
- Lazy on-demand protection-leg quote fallback (2500 illiquid -> 1500; short illiquid -> skip same short -> next short).
- Strict separation of contract absence, genuine liquidity/credit disqualifiers, stale/skewed quotes, and 429/API failures.
- Asymmetric Put/Call widths (e.g., Put $2,000 + Call $2,500) end-to-end across Workbench, Deal Runner, Case File, Decision Path, Seal, Margin/Cash Admission, and Execution/Recovery.
- Real 2026-12-08/09 BTC-9DEC26 Deribit option chain offline replay (47500C missing 49500C -> expands to 50000C $2,500).
- Zero live orders, zero paid LLM calls.
"""
from __future__ import annotations

from decimal import Decimal
import io
import json
from pathlib import Path
import urllib.error
from typing import Any

import pytest

from tools import astra_candidate_readings_v1 as candidate_readings
from tools import astra_case_file_v1 as case_file_core
from tools import astra_decision_path_v1 as decision_path
from tools import astra_decision_seal_v1 as seal
from tools import astra_evidence_qual_v1 as evidence_qual
from tools import astra_exec_contracts_v1 as contracts
from tools import astra_exec_store_v1 as store_mod
from tools import astra_execution_coordinator_v1 as coord_mod
from tools import astra_market_snapshot_v1 as market_snap
from tools import astra_underwriting_discovery_v20 as discovery
from tools import astra_underwriting_public_quote_v20 as public_quote
from tools import astra_underwriting_v20 as underwriting_core
from tools import astra_workbench_v20 as workbench
from tests import exec_sim_oracle as sim
from tests import test_astra_exec_p2_integration as exec_p2
from tests import test_deribit_discovery_reliability as disc_rel
from tests.test_astra_workbench_v20 import make_workbench, native_gate, write_fmz
from tests.test_v22_direct_admission import _build_direct_sealed_hand, _make_case_and_card
from tests.test_v228_calibration_and_closure import _mainnet_spm_adapter

D = contracts.D
HOUR = 3_600_000
NOW_MS = 1_796_745_660_000  # 2026-12-08T16:01:00Z
EXPIRY_MS = 1_796_803_200_000  # 2026-12-09T08:00:00Z (BTC-9DEC26)
SPOT_USD = 46_515.79


def _opt(
    strike: float,
    side: str,
    *,
    delta: float | None = None,
    obs_ms: int | None = NOW_MS - 1_000,
    min_trade: float = 0.1,
    expiry: int = EXPIRY_MS,
    label: str = "9DEC26",
    settlement_period: str = "day",
) -> dict[str, Any]:
    row = disc_rel._opt(
        strike,
        side,
        expiry=expiry,
        label=label,
        delta=delta,
        obs_ms=obs_ms,
        min_trade=min_trade,
    )
    row["settlement_period"] = settlement_period
    return row


def _book(
    name: str,
    *,
    ts_ms: int = NOW_MS - 100,
    spot: float = SPOT_USD,
    bid: float = 0.0050,
    ask: float = 0.0054,
    bid_qty: float = 10.0,
    ask_qty: float = 10.0,
    mark: float | None = None,
    delta: float = 0.24,
    state: str = "open",
) -> dict[str, Any]:
    return {
        "instrument_name": name,
        "state": state,
        "timestamp": ts_ms,
        "index_price": spot,
        "mark_price": mark if mark is not None else round((bid + ask) / 2.0, 6),
        "mark_iv": 50.0,
        "greeks": {"delta": delta, "gamma": 0.0001, "vega": 10.0, "theta": -200.0, "rho": -0.2},
        "bids": [[bid, bid_qty]] if bid_qty > 0 else [],
        "asks": [[ask, ask_qty]] if ask_qty > 0 else [],
    }


def _http_429() -> discovery.DeribitPublicError:
    err = urllib.error.HTTPError(
        "https://www.deribit.com/api/v2/public/get_order_book",
        429,
        "Too Many Requests",
        {"Retry-After": "10"},
        io.BytesIO(b'{"error":{"code":10028,"message":"too_many_requests"}}'),
    )
    return discovery.DeribitPublicError.from_http(err, "/public/get_order_book")


# ---------------------------------------------------------------------------
# 1. Core discovery priority: 0.24 Delta first, then 2000 -> 2500 -> 1500
# ---------------------------------------------------------------------------


def test_standard_2000_preferred_when_present_and_mirror_put_call() -> None:
    chain = [
        # Put: 45000 has all three wings (43000=$2k, 42500=$2.5k, 43500=$1.5k) -> MUST pick 43000 ($2k)
        _opt(42500, "put", delta=-0.05),
        _opt(43000, "put", delta=-0.07),
        _opt(43500, "put", delta=-0.10),
        _opt(45000, "put", delta=-0.24),
        # Call: 48000 has all three wings (50000=$2k, 50500=$2.5k, 49500=$1.5k) -> MUST pick 50000 ($2k)
        _opt(48000, "call", delta=0.24),
        _opt(49500, "call", delta=0.10),
        _opt(50000, "call", delta=0.07),
        _opt(50500, "call", delta=0.05),
    ]
    res = discovery.discover(chain, SPOT_USD, NOW_MS)
    put_c = res["candidates"]["put"]
    call_c = res["candidates"]["call"]
    assert put_c["status"] == "candidate"
    assert put_c["candidate"]["short_instrument"] == "BTC-9DEC26-45000-P"
    assert put_c["candidate"]["long_instrument"] == "BTC-9DEC26-43000-P"
    assert put_c["width_usd"] == pytest.approx(2000.0)
    assert put_c["width_policy"]["is_standard_width"] is True
    assert put_c["width_policy"]["width_rank"] == 1
    assert [r["width_usd"] for r in put_c["ranked_candidates"][:3]] == [2000.0, 2500.0, 1500.0]

    assert call_c["status"] == "candidate"
    assert call_c["candidate"]["short_instrument"] == "BTC-9DEC26-48000-C"
    assert call_c["candidate"]["long_instrument"] == "BTC-9DEC26-50000-C"
    assert call_c["width_usd"] == pytest.approx(2000.0)
    assert [r["width_usd"] for r in call_c["ranked_candidates"][:3]] == [2000.0, 2500.0, 1500.0]


def test_missing_2000_expands_to_2500_over_1500_and_preserves_delta_tiebreak() -> None:
    # Put: 45000 (-0.21, dist 0.03) vs 45500 (-0.27, dist 0.03) -> equal distance prefers LOWER |Delta| (45000).
    # 45000 lacks 43000 (-$2k), has BOTH 42500 (-$2.5k) and 43500 (-$1.5k) -> MUST expand to 42500 (-$2.5k).
    # Call: 47500 (+0.25) lacks 49500 (+$2k), has BOTH 50000 (+$2.5k) and 49000 (+$1.5k) -> MUST expand to 50000 (+$2.5k).
    chain = [
        _opt(42500, "put", delta=-0.05),
        _opt(43500, "put", delta=-0.10),
        _opt(45000, "put", delta=-0.21),
        _opt(45500, "put", delta=-0.27),
        _opt(47500, "call", delta=0.25),
        _opt(48000, "call", delta=0.17),
        _opt(49000, "call", delta=0.06),
        _opt(50000, "call", delta=0.03),
    ]
    res = discovery.discover(chain, SPOT_USD, NOW_MS)
    put_c = res["candidates"]["put"]
    call_c = res["candidates"]["call"]
    assert put_c["candidate"]["short_instrument"] == "BTC-9DEC26-45000-P"
    assert put_c["candidate"]["long_instrument"] == "BTC-9DEC26-42500-P"
    assert put_c["width_usd"] == pytest.approx(2500.0)
    assert put_c["width_policy"]["width_rank"] == 2
    assert put_c["width_policy"]["is_standard_width"] is False
    # Ladder order for 45000-P: 2500 first, then 1500, before moving to 45500-P
    assert [(r["short_strike_usd"], r["long_strike_usd"], r["width_usd"]) for r in put_c["ranked_candidates"][:3]] == [
        (45000.0, 42500.0, 2500.0),
        (45000.0, 43500.0, 1500.0),
        (45500.0, 43500.0, 2000.0),
    ]

    assert call_c["candidate"]["short_instrument"] == "BTC-9DEC26-47500-C"
    assert call_c["candidate"]["long_instrument"] == "BTC-9DEC26-50000-C"
    assert call_c["width_usd"] == pytest.approx(2500.0)
    assert [(r["short_strike_usd"], r["long_strike_usd"], r["width_usd"]) for r in call_c["ranked_candidates"][:3]] == [
        (47500.0, 50000.0, 2500.0),
        (47500.0, 49000.0, 1500.0),
        (48000.0, 50000.0, 2000.0),
    ]


def test_nearest_short_without_any_allowed_width_advances_to_next_short_and_single_pass_collection() -> None:
    # 47500-C has delta=0.24 but NO 49500 (+2k), NO 50000 (+2.5k), NO 49000 (+1.5k) -> cannot form any spread.
    # 48000-C (delta=0.17) has 49500? No, give it 50500 (+2.5k). Must advance to 48000-C / 50500-C!
    chain = [
        _opt(45000, "put", delta=-0.24),
        _opt(43000, "put", delta=-0.08),
        _opt(47500, "call", delta=0.24),
        _opt(48000, "call", delta=0.17),
        _opt(50500, "call", delta=0.02),
    ]
    wire_calls: list[str] = []

    def tr(_base: str, path: str, params: dict[str, Any], _timeout: float) -> dict[str, Any]:
        receipt = {"retrieved_at_ms": NOW_MS}
        if path == "/public/get_index_price":
            return {"data_engine_receipt": receipt, "result": {"index_price": SPOT_USD}}
        if path == "/public/get_instruments":
            return {"data_engine_receipt": receipt, "result": [{**r, "greeks": None} for r in chain]}
        if path == "/public/get_order_book":
            nm = params["instrument_name"]
            wire_calls.append(nm)
            row = next(r for r in chain if r["instrument_name"] == nm)
            return {"data_engine_receipt": receipt, "result": _book(nm, delta=row["greeks"]["delta"])}
        raise AssertionError(path)

    res = discovery.capture_public_deribit_discovery(captured_ts_ms=NOW_MS, transport=tr)
    # Single pass only: 47500-C is NOT even fetched because it has zero matching wings in (2000, 2500, 1500)!
    assert "BTC-9DEC26-47500-C" not in wire_calls
    assert wire_calls.count("BTC-9DEC26-48000-C") == 1
    assert res["candidates"]["call"]["candidate"]["short_instrument"] == "BTC-9DEC26-48000-C"
    assert res["candidates"]["call"]["candidate"]["long_instrument"] == "BTC-9DEC26-50500-C"
    assert res["candidates"]["call"]["width_usd"] == pytest.approx(2500.0)


# ---------------------------------------------------------------------------
# 2. Lazy on-demand quote fallback: 2500 illiquid -> 1500; short illiquid -> next short;
#    429 / stale / skew MUST NOT silently downgrade!
# ---------------------------------------------------------------------------


def _build_real_chain_snapshot_fixture() -> list[dict[str, Any]]:
    """Real 2026-12-08/09 BTC-9DEC26 strike grid around spot 46,515.79 (49500-C does NOT exist)."""
    return [
        # Put side: 45000 has exact 43000 ($2,000 standard)
        _opt(42000, "put", delta=-0.04664),
        _opt(43000, "put", delta=-0.07756),
        _opt(43500, "put", delta=-0.10052),
        _opt(44000, "put", delta=-0.13067),
        _opt(44500, "put", delta=-0.17100),
        _opt(45000, "put", delta=-0.22281),
        _opt(45500, "put", delta=-0.29235),
        _opt(46000, "put", delta=-0.37920),
        # Call side: 47500 is closest to 0.24 (delta ~0.264), lacks 49500 ($2k), has 50000 ($2.5k) and 49000 ($1.5k)
        _opt(47000, "call", delta=0.38294),
        _opt(47500, "call", delta=0.26400),
        _opt(48000, "call", delta=0.17154),
        _opt(48500, "call", delta=0.10500),
        _opt(49000, "call", delta=0.06031),
        _opt(50000, "call", delta=0.02818),
        _opt(51000, "call", delta=0.01339),
    ]


def test_real_9dec26_chain_offline_replay_and_2500_to_1500_liquidity_fallback(tmp_path: Path) -> None:
    chain = _build_real_chain_snapshot_fixture()
    metas = {r["instrument_name"]: r for r in chain}

    # A. Compare old fixed-$2,000 vs new Delta-priority flexible width on the exact BTC-9DEC26 chain
    old_fixed = discovery.discover(chain, SPOT_USD, NOW_MS, allowed_widths_usd=(2000.0,))
    new_flex = discovery.discover(chain, SPOT_USD, NOW_MS)
    assert old_fixed["candidates"]["call"]["candidate"]["short_instrument"] == "BTC-9DEC26-48000-C"
    assert old_fixed["candidates"]["call"]["short_abs_delta"] == pytest.approx(0.17154)

    # New regime: Put stays standard $2,000 (45000/43000), Call picks 47500 (+0.264) with expanded $2,500 (50000)!
    assert new_flex["candidates"]["put"]["candidate"]["short_instrument"] == "BTC-9DEC26-45000-P"
    assert new_flex["candidates"]["put"]["candidate"]["long_instrument"] == "BTC-9DEC26-43000-P"
    assert new_flex["candidates"]["put"]["width_usd"] == pytest.approx(2000.0)
    assert new_flex["candidates"]["call"]["candidate"]["short_instrument"] == "BTC-9DEC26-47500-C"
    assert new_flex["candidates"]["call"]["candidate"]["long_instrument"] == "BTC-9DEC26-50000-C"
    assert new_flex["candidates"]["call"]["width_usd"] == pytest.approx(2500.0)
    assert abs(new_flex["candidates"]["call"]["short_abs_delta"] - 0.24) < abs(old_fixed["candidates"]["call"]["short_abs_delta"] - 0.24)

    # B. When 50000-C ($2,500 wing) has insufficient ask depth (< 1.0 BTC), BOTH Workbench and Deal Runner
    #    lazily fall back to 47500-C / 49000-C ($1,500) without re-scanning the chain!
    probed_pairs: list[tuple[str, str]] = []

    def make_quote_map(*, ask_qty_50000: float = 0.2, ask_qty_49000: float = 5.0, bid_qty_47500: float = 5.0) -> dict[str, dict[str, Any]]:
        return {
            "BTC-9DEC26-45000-P": _book("BTC-9DEC26-45000-P", bid=0.0040, ask=0.0044, delta=-0.22281),
            "BTC-9DEC26-43000-P": _book("BTC-9DEC26-43000-P", bid=0.0010, ask=0.0012, delta=-0.07756),
            "BTC-9DEC26-47500-C": _book("BTC-9DEC26-47500-C", bid=0.0045, ask=0.0049, bid_qty=bid_qty_47500, delta=0.264),
            "BTC-9DEC26-50000-C": _book("BTC-9DEC26-50000-C", bid=0.0005, ask=0.0006, ask_qty=ask_qty_50000, delta=0.02818),
            "BTC-9DEC26-49000-C": _book("BTC-9DEC26-49000-C", bid=0.0012, ask=0.0014, ask_qty=ask_qty_49000, delta=0.06031),
            "BTC-9DEC26-48000-C": _book("BTC-9DEC26-48000-C", bid=0.0022, ask=0.0025, delta=0.17154),
            "BTC-9DEC26-51000-C": _book("BTC-9DEC26-51000-C", bid=0.0002, ask=0.0003, delta=0.01339),
        }

    qmap = make_quote_map(ask_qty_50000=0.2, ask_qty_49000=5.0)

    def fake_quote(short_inst: str, long_inst: str, qty: float, *, now_ms: int) -> dict[str, Any]:
        probed_pairs.append((short_inst, long_inst))

        def tr(path: str, params: dict[str, Any]) -> dict[str, Any]:
            nm = params["instrument_name"]
            if path == "public/get_instrument":
                return dict(metas[nm])
            return dict(qmap[nm])

        return public_quote.capture_candidate(short_inst, long_inst, qty, transport=tr, clock_ms=lambda: now_ms)

    wb, snaps = make_workbench(tmp_path / "wb_fb", clock=lambda: NOW_MS)
    wb.discovery_capture = lambda *, now_ms: discovery.discover(chain, SPOT_USD, now_ms)
    wb.quote_capture = fake_quote
    write_fmz(snaps, native_gate(ts=NOW_MS - 1_000), now=NOW_MS)

    view = wb.refresh(now_ms=NOW_MS, record_daily=False)
    put_item = next(c for c in view["candidates"] if c["side"] == "put")
    call_item = next(c for c in view["candidates"] if c["side"] == "call")

    # Put succeeded on probe 1 ($2,000); Call probed 47500/50000 ($2,500, illiquid) -> fell back to 47500/49000 ($1,500)
    assert probed_pairs == [
        ("BTC-9DEC26-45000-P", "BTC-9DEC26-43000-P"),
        ("BTC-9DEC26-47500-C", "BTC-9DEC26-50000-C"),
        ("BTC-9DEC26-47500-C", "BTC-9DEC26-49000-C"),
    ]
    assert put_item["snapshot"]["contract"]["width_usd"] == pytest.approx(2000.0)
    assert call_item["snapshot"]["contract"]["short_instrument"] == "BTC-9DEC26-47500-C"
    assert call_item["snapshot"]["contract"]["long_instrument"] == "BTC-9DEC26-49000-C"
    assert call_item["snapshot"]["contract"]["width_usd"] == pytest.approx(1500.0)
    assert call_item["discovery"]["width_usd"] == pytest.approx(1500.0)
    assert call_item["discovery"]["width_policy"]["fallback_applied"] is True
    assert call_item["discovery"]["width_policy"]["rejected_candidates"][0]["long_instrument"] == "BTC-9DEC26-50000-C"
    assert "long_depth_insufficient" in call_item["discovery"]["width_policy"]["rejected_candidates"][0]["reasons"]
    # view["discovery"] stays synced to actual selected Call pair
    assert view["discovery"]["candidates"]["call"]["candidate"]["long_instrument"] == "BTC-9DEC26-49000-C"

    # C. Verify Formal Deal Runner (capture_foreground_deal_cases) gets the EXACT SAME result!
    class _FakePublicClient:
        def _raw_get(self, path: str, params: dict[str, Any] | None = None, **_kw: Any) -> Any:
            p = path.lstrip("/")
            if p == "public/get_index_price":
                return {"index_price": SPOT_USD}
            if p == "public/get_instruments":
                return [{**r, "greeks": None} for r in chain]
            if p == "public/get_instrument":
                return dict(metas[params["instrument_name"]])
            if p == "public/get_order_book":
                nm = params["instrument_name"]
                if nm in qmap:
                    return dict(qmap[nm])
                row = metas[nm]
                return _book(nm, delta=(row.get("greeks") or {}).get("delta", 0.05))
            if p == "public/get_book_summary_by_currency":
                return []
            if p == "public/get_tradingview_chart_data":
                return {"ticks": [], "close": []}
            raise AssertionError(p)

    fg = market_snap.capture_foreground_deal_cases(
        target_expiry_ms=EXPIRY_MS,
        slot_ms=NOW_MS - 60_000,
        now_ms=NOW_MS,
        public_client=_FakePublicClient(),
        clock=lambda: NOW_MS,
    )
    assert set(fg["cases_by_side"].keys()) == {"put", "call"}
    put_l1 = seal.extract_case_entry(fg["cases_by_side"]["put"], "L1.contract")["values"]
    call_l1 = seal.extract_case_entry(fg["cases_by_side"]["call"], "L1.contract")["values"]
    call_l2_sel = seal.extract_case_entry(fg["cases_by_side"]["call"], "L2.selection")["values"]
    assert put_l1["width_usd"] == pytest.approx(2000.0)
    assert call_l1["short_instrument"] == "BTC-9DEC26-47500-C"
    assert call_l1["long_instrument"] == "BTC-9DEC26-49000-C"
    assert call_l1["width_usd"] == pytest.approx(1500.0)
    assert call_l2_sel["width_usd"] == pytest.approx(1500.0)
    assert fg["diagnostics"]["call_width_fallback"]["selected_width_usd"] == pytest.approx(1500.0)

    # D. Short leg illiquid (47500-C bid_qty=0.1) skips 47500/49000 and jumps directly to 48000-C / 50000-C!
    qmap_short_dry = make_quote_map(ask_qty_50000=5.0, ask_qty_49000=5.0, bid_qty_47500=0.1)
    probed_short_dry: list[tuple[str, str]] = []

    def _probe_short_dry(entry: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
        s, l = entry["short_instrument"], entry["long_instrument"]
        probed_short_dry.append((s, l))

        def tr(path: str, params: dict[str, Any]) -> dict[str, Any]:
            nm = params["instrument_name"]
            return dict(metas[nm]) if path == "public/get_instrument" else dict(qmap_short_dry[nm])

        pl = public_quote.capture_candidate(s, l, entry["quantity_btc"], transport=tr, clock_ms=lambda: NOW_MS)
        pl["origins"] = ["state_refresh"]
        return pl, underwriting_core.evaluate(pl), list(pl.get("capture_gaps") or [])

    sel_short_dry = discovery.select_qualified_candidate(new_flex["candidates"]["call"], evaluate_entry=_probe_short_dry)
    assert sel_short_dry["outcome"] == "qualified"
    # Skipped (47500-C, 49000-C) because 47500-C itself failed short_depth_insufficient!
    assert probed_short_dry == [
        ("BTC-9DEC26-47500-C", "BTC-9DEC26-50000-C"),
        ("BTC-9DEC26-48000-C", "BTC-9DEC26-50000-C"),
    ]
    assert sel_short_dry["discovery"]["candidate"]["short_instrument"] == "BTC-9DEC26-48000-C"
    assert sel_short_dry["discovery"]["width_usd"] == pytest.approx(2000.0)


def test_429_and_stale_skew_never_silently_downgrade_width_or_short_leg() -> None:
    chain = _build_real_chain_snapshot_fixture()
    metas = {r["instrument_name"]: r for r in chain}
    disc = discovery.discover(chain, SPOT_USD, NOW_MS)
    call_info = disc["candidates"]["call"]
    assert call_info["candidate"]["short_instrument"] == "BTC-9DEC26-47500-C"
    assert call_info["candidate"]["long_instrument"] == "BTC-9DEC26-50000-C"

    # 1. HTTP 429 on #1 (47500/50000) MUST propagate immediately — zero fallback probes!
    probed_429: list[tuple[str, str]] = []

    def _eval_429(entry: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
        probed_429.append((entry["short_instrument"], entry["long_instrument"]))
        raise _http_429()

    with pytest.raises(discovery.DeribitPublicError, match="DERIBIT_HTTP_429"):
        discovery.select_qualified_candidate(call_info, evaluate_entry=_eval_429)
    assert probed_429 == [("BTC-9DEC26-47500-C", "BTC-9DEC26-50000-C")]

    # 2. Stale quote (book age > 5s) on #1 (47500/50000) MUST stop as transient — zero fallback probes!
    probed_stale: list[tuple[str, str]] = []

    def _eval_stale(entry: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
        s, l = entry["short_instrument"], entry["long_instrument"]
        probed_stale.append((s, l))

        def tr(path: str, params: dict[str, Any]) -> dict[str, Any]:
            nm = params["instrument_name"]
            if path == "public/get_instrument":
                return dict(metas[nm])
            return _book(nm, ts_ms=NOW_MS - 12_000 if nm == l else NOW_MS - 100, bid=0.0045 if nm == s else 0.0005, ask=0.0049 if nm == s else 0.0006)

        pl = public_quote.capture_candidate(s, l, entry["quantity_btc"], transport=tr, clock_ms=lambda: NOW_MS)
        pl["origins"] = ["state_refresh"]
        return pl, underwriting_core.evaluate(pl), list(pl.get("capture_gaps") or [])

    sel_stale = discovery.select_qualified_candidate(call_info, evaluate_entry=_eval_stale)
    assert sel_stale["outcome"] == "transient"
    assert probed_stale == [("BTC-9DEC26-47500-C", "BTC-9DEC26-50000-C")]
    assert "long_book_stale_or_future" in sel_stale["reasons"]
    assert sel_stale["discovery"]["candidate"]["long_instrument"] == "BTC-9DEC26-50000-C"

    # 3. Probe budget exhaustion is NOT treated as proven market absence
    def _eval_always_illiquid(entry: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
        s, l = entry["short_instrument"], entry["long_instrument"]

        def tr(path: str, params: dict[str, Any]) -> dict[str, Any]:
            nm = params["instrument_name"]
            if path == "public/get_instrument":
                return dict(metas[nm])
            return _book(nm, bid=0.0045 if nm == s else 0.0005, ask=0.0049 if nm == s else 0.0006, ask_qty=0.1 if nm == l else 5.0)

        pl = public_quote.capture_candidate(s, l, entry["quantity_btc"], transport=tr, clock_ms=lambda: NOW_MS)
        pl["origins"] = ["state_refresh"]
        return pl, underwriting_core.evaluate(pl), list(pl.get("capture_gaps") or [])

    sel_cap = discovery.select_qualified_candidate(call_info, evaluate_entry=_eval_always_illiquid, max_probes=2)
    assert sel_cap["outcome"] == "probe_budget_exhausted"
    assert sel_cap["probe_budget_exhausted"] is True
    assert "fallback_probe_budget_exhausted" in sel_cap["reasons"]
    proven = market_snap.extract_proven_absent_sides_from_discovery(
        disc,
        candidate_items=[{
            "side": "call",
            "status": "gap",
            "discovery": sel_cap["discovery"],
            "snapshot": None,
            "capture_gaps": ["fallback_probe_budget_exhausted"],
            "review_gate": {"enabled": False, "reasons": sel_cap["reasons"]},
        }],
        target_expiry_ms=EXPIRY_MS,
        slot_ms=NOW_MS - 60_000,
        now_ms=NOW_MS,
        expected_short_delta_target_abs=0.24,
    )
    assert proven == {}


# ---------------------------------------------------------------------------
# 3. Actual width flows through underwriting, readings, decision_path, margin,
#    real-account cash admission, execution, TP/M1, and SQLite recovery
# ---------------------------------------------------------------------------


def test_actual_width_drives_payoff_readings_decision_path_and_margin_admission(tmp_path: Path) -> None:
    # Compare $2,000 vs $2,500 vs $1,500 on Put & Call
    spot = D("46515.79")
    qty = D("0.2")

    # Put stress loss & PM margin scale linearly with actual width (not fixed 2000!)
    s2000, m2000, _ = contracts.compute_margin_and_cash_requirements(
        side="put", short_strike_usd=D("45000"), long_strike_usd=D("43000"),
        spot_usd=spot, qty_btc=qty, unpaid_prot_cost_btc=D("0.0002"), short_mark_btc=D("0.0040"),
        portfolio_margining_enabled=True, apply_fixed_candidate_min_cash=False,
    )
    s2500, m2500, _ = contracts.compute_margin_and_cash_requirements(
        side="put", short_strike_usd=D("45000"), long_strike_usd=D("42500"),
        spot_usd=spot, qty_btc=qty, unpaid_prot_cost_btc=D("0.0002"), short_mark_btc=D("0.0040"),
        portfolio_margining_enabled=True, apply_fixed_candidate_min_cash=False,
    )
    s1500, m1500, _ = contracts.compute_margin_and_cash_requirements(
        side="put", short_strike_usd=D("45000"), long_strike_usd=D("43500"),
        spot_usd=spot, qty_btc=qty, unpaid_prot_cost_btc=D("0.0002"), short_mark_btc=D("0.0040"),
        portfolio_margining_enabled=True, apply_fixed_candidate_min_cash=False,
    )
    assert s2500 > s2000 > s1500
    assert m2500 > m2000 > m1500
    # Exact +25% on spread loss component (excluding unpaid_prot_cost)
    assert abs(float((m2500 - D("0.0002")) / (m2000 - D("0.0002"))) - 1.25) < 1e-4

    # Call stress loss & PM margin: 47500/50000 ($2,500) vs 48000/50000 ($2,000)
    cs2000, cm2000, _ = contracts.compute_margin_and_cash_requirements(
        side="call", short_strike_usd=D("48000"), long_strike_usd=D("50000"),
        spot_usd=spot, qty_btc=qty, unpaid_prot_cost_btc=D("0.00012"), short_mark_btc=D("0.0022"),
        portfolio_margining_enabled=True, apply_fixed_candidate_min_cash=False,
    )
    cs2500, cm2500, _ = contracts.compute_margin_and_cash_requirements(
        side="call", short_strike_usd=D("47500"), long_strike_usd=D("50000"),
        spot_usd=spot, qty_btc=qty, unpaid_prot_cost_btc=D("0.00012"), short_mark_btc=D("0.0045"),
        portfolio_margining_enabled=True, apply_fixed_candidate_min_cash=False,
    )
    assert cs2000 == D("0.00800000")  # 0.2 * 2000 / 50000
    assert cs2500 == D("0.01000000")  # 0.2 * 2500 / 50000
    assert cm2500 == D("0.01012000")  # exact +0.002 BTC higher IM than $2,000!

    # Decision path _contract_lines: $2,500 / $1,500 are neutral informational (NOT warn); $3,000 IS warn
    d1_stub = {"lines": [{"k": "方向", "v": "Call"}, {"k": "责任区", "v": "47,500–50,000"}, {"k": "最坏形状", "v": "封顶"}, {"k": "剩余", "v": "16h"}]}
    l_2500 = decision_path._contract_lines(d1_stub, {"short": 47500.0, "long": 50000.0})[0]
    assert l_2500["tone"] == ""
    assert "弹性保护腿宽度 2,500 美元（外扩）" in l_2500["v"]
    l_1500 = decision_path._contract_lines(d1_stub, {"short": 47500.0, "long": 49000.0})[0]
    assert l_1500["tone"] == ""
    assert "弹性保护腿宽度 1,500 美元（内缩）" in l_1500["v"]
    l_3000 = decision_path._contract_lines(d1_stub, {"short": 47500.0, "long": 50500.0})[0]
    assert l_3000["tone"] == "warn"

    # Underwriting snapshot + candidate_readings compute actual $2,500 caps
    m_s = _opt(47500, "call", delta=0.264)
    m_l = _opt(50000, "call", delta=0.02818)
    payload = public_quote.capture_candidate(
        "BTC-9DEC26-47500-C",
        "BTC-9DEC26-50000-C",
        1.0,
        transport=lambda path, params: dict(m_s if params["instrument_name"].endswith("47500-C") else m_l)
        if path == "public/get_instrument"
        else _book(
            params["instrument_name"],
            bid=0.0045 if params["instrument_name"].endswith("47500-C") else 0.0005,
            ask=0.0049 if params["instrument_name"].endswith("47500-C") else 0.0006,
        ),
        clock_ms=lambda: NOW_MS,
    )
    snap = underwriting_core.evaluate(payload)
    assert snap["contract"]["width_usd"] == pytest.approx(2500.0)
    assert snap["liability"]["usd_intrinsic_cap"] == pytest.approx(2500.0)
    assert snap["liability"]["btc_contract_cap"] == pytest.approx(2500.0 / 50000.0)
    read = candidate_readings.build(
        {"side": "call", "snapshot": snap, "discovery": {"short_delta": 0.264}},
        now_ms=NOW_MS,
        by_expiry={},
        gex_info={},
        realized_vol={},
        history=(),
    )
    assert read["pricing"]["width_usd"] == pytest.approx(2500.0)
    assert read["pricing"]["loss_at_protection_usd"] > 2000.0


def test_2500_expanded_width_cash_admission_boundary_and_recovery_no_dynamic_leg_swap(tmp_path: Path) -> None:
    """Verify $2,500 Call (47500C/50000C) admission fails when cash only fits $2,000, passes with $2,500 cash,
    executes EP/ES -> TP_MANAGED, recovers across restart with exact frozen strikes, and settles at actual $2,500 width."""
    hand_dir = _build_direct_sealed_hand(
        tmp_path,
        dossier_id="Deribit_BTC_20261209T080000Z",
        hand_id="hand_flex_2500_call",
        side="call",
        short_inst="BTC-9DEC26-47500-C",
        long_inst="BTC-9DEC26-50000-C",
        short_strike=47500,
        long_strike=50000,
        expiry_ms=EXPIRY_MS,
        decided_at_ms=NOW_MS - 500,
        spot_usd=46515,
        action="Accept",
    )
    # 1. Verify seal & contract extraction carry exact 47500 / 50000 ($2,500)
    ver = seal.verify_sealed_hand_decision(hand_dir)
    assert ver["contract"]["short_strike_usd"] == D("47500")
    assert ver["contract"]["long_strike_usd"] == D("50000")

    def _make_venue(avail_btc: Decimal) -> sim.SimulatedDeribitVenue:
        v = sim.SimulatedDeribitVenue(
            initial_time_ms=NOW_MS,
            initial_balance_btc=avail_btc,
            spot_usd=D("46515.79"),
            subaccount_id="284895",
            portfolio_margining_enabled=True,
            margin_model="segregated_pm",
        )
        steps = ((D("0.005"), D("0.0005")),)
        for inst, strike in (("BTC-9DEC26-47500-C", 47500), ("BTC-9DEC26-50000-C", 50000)):
            v.add_option_instrument(
                inst,
                strike_usd=D(strike),
                option_type="call",
                expiry_ms=EXPIRY_MS,
                settlement_period="day",
                tick_size=D("0.0001"),
                tick_size_steps=steps,
                min_trade_amount=D("0.1"),
            )
        v.set_book("BTC-9DEC26-47500-C", bids=[(D("0.0045"), D("20.0"))], asks=[(D("0.0049"), D("20.0"))], mark_price=D("0.0047"), min_price=D("0.0001"), max_price=D("0.05"))
        v.set_book("BTC-9DEC26-50000-C", bids=[(D("0.0005"), D("20.0"))], asks=[(D("0.0006"), D("20.0"))], mark_price=D("0.00055"), min_price=D("0.0001"), max_price=D("0.05"))
        return v

    # 2. Cash = 0.0090 BTC (enough for $2,000 Call PM IM ~0.00812, NOT enough for $2,500 Call PM IM ~0.01012 at 0.2 BTC)
    #    -> MUST reject admission for insufficient available funds!
    v_tight = _make_venue(D("0.0090"))
    st_tight = store_mod.ExecutionStore(tmp_path / "tight.sqlite3")
    try:
        coord_tight = coord_mod.ExecutionCoordinator(
            mode="LIVE",
            env_tag="live",
            subaccount_id="284895",
            allow_main_account=True,
            config=contracts.ExecConfig(initial_qty_btc=D("0.2")),
            store=st_tight,
            adapter=_mainnet_spm_adapter(v_tight),
            status_path=tmp_path / "pub_tight.json",
            dossier_root=tmp_path,
        )
        coord_tight.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.2"), now_ms=v_tight.server_time_ms)
        exec_p2._drive(coord_tight, v_tight, "BTC-9DEC26-47500-C", "BTC-9DEC26-50000-C", n=6, dt_ms=500)
        ep_tight = st_tight.get_latest_episode()
        assert ep_tight is None or ep_tight.phase in {contracts.LifecyclePhase.ABORTED_CLOSED, contracts.LifecyclePhase.REJECTED}
        assert v_tight.export_raw_trades() == []  # zero live fills!
        pub_tight = json.loads((tmp_path / "pub_tight.json").read_text(encoding="utf-8"))
        assert pub_tight.get("hand_admission_rejects")  # explicitly rejected for insufficient available funds
    finally:
        st_tight.close()

    # 3. Cash = 0.0250 BTC (clears both coordinator $2,500 PM gate and SimulatedDeribitVenue 2-slice IM) ->
    #    admits, fills 47500C/50000C (0.2 BTC), enters TP_MANAGED, recovers across restart, settles at $51,000!
    v_ok = _make_venue(D("0.0250"))
    db_path = tmp_path / "ok.sqlite3"
    st_ok = store_mod.ExecutionStore(db_path)
    try:
        coord1 = coord_mod.ExecutionCoordinator(
            mode="LIVE",
            env_tag="live",
            subaccount_id="284895",
            allow_main_account=True,
            config=contracts.ExecConfig(initial_qty_btc=D("0.2")),
            store=st_ok,
            adapter=_mainnet_spm_adapter(v_ok),
            status_path=tmp_path / "pub_ok.json",
            dossier_root=tmp_path,
        )
        coord1.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.2"), now_ms=v_ok.server_time_ms)
        exec_p2._drive(coord1, v_ok, "BTC-9DEC26-47500-C", "BTC-9DEC26-50000-C", n=16, dt_ms=100)
        ep = st_ok.get_latest_episode()
        assert ep is not None
        assert ep.phase == contracts.LifecyclePhase.TP_MANAGED
        assert ep.short_instrument == "BTC-9DEC26-47500-C"
        assert ep.long_instrument == "BTC-9DEC26-50000-C"
        assert ep.short_strike_usd == D("47500")
        assert ep.long_strike_usd == D("50000")
        assert ep.matched_qty_btc == D("0.2")
    finally:
        st_ok.close()

    # Restart coordinator from SQLite -> must recover exact frozen 47500/50000 spread without dynamic leg swap
    st_rec = store_mod.ExecutionStore(db_path)
    try:
        coord2 = coord_mod.ExecutionCoordinator(
            mode="LIVE",
            env_tag="live",
            subaccount_id="284895",
            allow_main_account=True,
            config=contracts.ExecConfig(initial_qty_btc=D("0.2")),
            store=st_rec,
            adapter=_mainnet_spm_adapter(v_ok),
            status_path=tmp_path / "pub_ok2.json",
            dossier_root=tmp_path,
        )
        coord2.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.2"), now_ms=v_ok.server_time_ms)
        coord2.run_tick(now_ms=v_ok.server_time_ms)
        ep_rec = st_rec.get_episode(ep.episode_id)
        assert ep_rec is not None
        assert ep_rec.phase == contracts.LifecyclePhase.TP_MANAGED
        assert ep_rec.short_instrument == "BTC-9DEC26-47500-C"
        assert ep_rec.long_instrument == "BTC-9DEC26-50000-C"

        # Settle at $51,000 (deep beyond 50,000 protection leg) -> ledger & oracle agree on exact $2,500 width payoff!
        v_ok.set_server_time(EXPIRY_MS + 3_000)
        v_ok.expire_at_settlement(D("51000"))
        coord2.run_tick(now_ms=v_ok.server_time_ms)
        done = st_rec.get_episode(ep.episode_id)
        assert done is not None and done.cashflow_settled is True
        ledger = st_rec.rebuild_episode_ledger(ep.episode_id)
        oracle = sim.IndependentSettlementOracle(
            initial_balance_btc=D("0.0250"),
            trades=v_ok.export_raw_trades(),
            settlement_price_usd=D("51000"),
            settlement_period="day",
        )
        assert D(ledger["accounting"]["episode_total_realized_pnl_btc"]) == oracle.expected_episode_realized_pnl_btc
        assert D(v_ok.get_account_summary()["equity"]) == oracle.expected_cash_balance_btc
        # Confirm expiry payoff matches -$2,500 / $51,000 * 0.2 BTC (NOT $2,000!)
        pay_short = contracts.inverse_option_expiry_payoff_btc(
            option_type="call", strike_usd=D("47500"), settlement_price_usd=D("51000"), signed_qty_btc=-D("0.2"),
        )
        pay_long = contracts.inverse_option_expiry_payoff_btc(
            option_type="call", strike_usd=D("50000"), settlement_price_usd=D("51000"), signed_qty_btc=D("0.2"),
        )
        assert abs((pay_short + pay_long) - (-(D("0.2") * D("2500") / D("51000")))) < D("0.00000002")
    finally:
        st_rec.close()


# ---------------------------------------------------------------------------
# 4. Diff-audit closure tests: Workbench disqualified_all / probe_budget_exhausted,
#    source_manifest/snapshot_id coherence on fallback, tracking/financial_quote no-fallback,
#    and full qualification branch coverage
# ---------------------------------------------------------------------------


def test_workbench_disqualified_all_and_probe_budget_exhausted_never_pollute_last_valid(tmp_path: Path) -> None:
    # Small chain (1 Put pair, 2 Call pairs <= max_probes=6) -> all Call pairs fail net_credit <= 0
    small_chain = [
        _opt(45000, "put", delta=-0.24),
        _opt(43000, "put", delta=-0.08),
        _opt(47500, "call", delta=0.25),
        _opt(49000, "call", delta=0.06),
        _opt(50000, "call", delta=0.03),
    ]
    metas = {r["instrument_name"]: r for r in small_chain}

    def quote_net_neg(short_inst: str, long_inst: str, qty: float, *, now_ms: int) -> dict[str, Any]:
        def tr(path: str, params: dict[str, Any]) -> dict[str, Any]:
            nm = params["instrument_name"]
            if path == "public/get_instrument":
                return dict(metas[nm])
            if nm.endswith("-P"):
                return _book(nm, bid=0.0040 if nm == short_inst else 0.0010, ask=0.0044 if nm == short_inst else 0.0012, delta=-0.24)
            # Call: visible credit = 0.0004 - 0.0002 = +0.0002, but taker fee ~0.00005 + 0.000025; make credit=0.00005 <= fee!
            return _book(nm, bid=0.00105 if nm == short_inst else 0.0009, ask=0.0011 if nm == short_inst else 0.0010, delta=0.25)

        return public_quote.capture_candidate(short_inst, long_inst, qty, transport=tr, clock_ms=lambda: now_ms)

    wb, snaps = make_workbench(tmp_path / "wb_disq", clock=lambda: NOW_MS)
    wb.discovery_capture = lambda *, now_ms: discovery.discover(small_chain, SPOT_USD, now_ms)
    wb.quote_capture = quote_net_neg
    write_fmz(snaps, native_gate(ts=NOW_MS - 1_000), now=NOW_MS)

    view = wb.refresh(now_ms=NOW_MS, record_daily=False)
    put_item = next(c for c in view["candidates"] if c["side"] == "put")
    call_item = next(c for c in view["candidates"] if c["side"] == "call")
    assert put_item["status"] == "snapshot" and put_item["formal_evidence_eligible"] is True
    assert call_item["status"] == "gap" and call_item["snapshot"] is None
    assert call_item["formal_evidence_eligible"] is False
    assert call_item["discovery"]["width_policy"]["all_ranked_disqualified"] is True
    assert call_item["discovery"]["width_policy"]["fallback_applied"] is False
    assert "non_positive_net_credit" in call_item["review_gate"]["reasons"]
    # last_valid_candidates MUST NOT contain disqualified Call
    st = wb._read_state_cached()
    assert "call" not in (st.get("last_valid_candidates") or {})
    # extract_proven_absent_sides_from_view recognizes clean all_ranked_disqualified on Call
    proven = market_snap.extract_proven_absent_sides_from_view(
        view, target_expiry_ms=EXPIRY_MS, slot_ms=NOW_MS - 60_000, now_ms=NOW_MS, expected_short_delta_target_abs=0.24,
    )
    assert "call" in proven and "put" not in proven

    # Large chain (>6 ranked Call pairs) all illiquid -> probe_budget_exhausted -> NOT proven absent!
    big_chain = _build_real_chain_snapshot_fixture()
    big_metas = {r["instrument_name"]: r for r in big_chain}

    def quote_all_illiquid(short_inst: str, long_inst: str, qty: float, *, now_ms: int) -> dict[str, Any]:
        def tr(path: str, params: dict[str, Any]) -> dict[str, Any]:
            nm = params["instrument_name"]
            if path == "public/get_instrument":
                return dict(big_metas[nm])
            if nm.endswith("-P"):
                return _book(nm, bid=0.0040 if nm == short_inst else 0.0010, ask=0.0044 if nm == short_inst else 0.0012)
            return _book(nm, bid=0.0040 if nm == short_inst else 0.0005, ask=0.0044 if nm == short_inst else 0.0006, ask_qty=0.1 if nm == long_inst else 5.0)

        return public_quote.capture_candidate(short_inst, long_inst, qty, transport=tr, clock_ms=lambda: now_ms)

    wb2, snaps2 = make_workbench(tmp_path / "wb_cap", clock=lambda: NOW_MS)
    wb2.discovery_capture = lambda *, now_ms: discovery.discover(big_chain, SPOT_USD, now_ms)
    wb2.quote_capture = quote_all_illiquid
    write_fmz(snaps2, native_gate(ts=NOW_MS - 1_000), now=NOW_MS)

    view2 = wb2.refresh(now_ms=NOW_MS, record_daily=False)
    call2 = next(c for c in view2["candidates"] if c["side"] == "call")
    assert call2["status"] == "gap" and call2["snapshot"] is None
    assert "fallback_probe_budget_exhausted" in call2["capture_gaps"]
    assert call2["discovery"]["width_policy"].get("all_ranked_disqualified") is not True
    assert call2["discovery"]["width_policy"]["fallback_applied"] is False
    proven2 = market_snap.extract_proven_absent_sides_from_view(
        view2, target_expiry_ms=EXPIRY_MS, slot_ms=NOW_MS - 60_000, now_ms=NOW_MS, expected_short_delta_target_abs=0.24,
    )
    assert proven2 == {}


def test_workbench_fallback_source_manifest_and_snapshot_id_determinism_and_no_fallback_on_tracking(tmp_path: Path) -> None:
    chain = _build_real_chain_snapshot_fixture()
    metas = {r["instrument_name"]: r for r in chain}
    qmap = {
        "BTC-9DEC26-45000-P": _book("BTC-9DEC26-45000-P", bid=0.0040, ask=0.0044, delta=-0.22281),
        "BTC-9DEC26-43000-P": _book("BTC-9DEC26-43000-P", bid=0.0010, ask=0.0012, delta=-0.07756),
        "BTC-9DEC26-47500-C": _book("BTC-9DEC26-47500-C", bid=0.0045, ask=0.0049, delta=0.264),
        "BTC-9DEC26-50000-C": _book("BTC-9DEC26-50000-C", bid=0.0005, ask=0.0006, ask_qty=0.1, delta=0.02818),
        "BTC-9DEC26-49000-C": _book("BTC-9DEC26-49000-C", bid=0.0012, ask=0.0014, ask_qty=5.0, delta=0.06031),
    }
    probes: list[tuple[str, str]] = []

    def fake_quote(short_inst: str, long_inst: str, qty: float, *, now_ms: int) -> dict[str, Any]:
        probes.append((short_inst, long_inst))

        def tr(path: str, params: dict[str, Any]) -> dict[str, Any]:
            nm = params["instrument_name"]
            return dict(metas[nm]) if path == "public/get_instrument" else dict(qmap[nm])

        return public_quote.capture_candidate(short_inst, long_inst, qty, transport=tr, clock_ms=lambda: now_ms)

    wb, snaps = make_workbench(tmp_path / "wb_det", clock=lambda: NOW_MS)
    wb.discovery_capture = lambda *, now_ms: discovery.discover(chain, SPOT_USD, now_ms)
    wb.quote_capture = fake_quote
    write_fmz(snaps, native_gate(ts=NOW_MS - 1_000), now=NOW_MS)

    view = wb.refresh(now_ms=NOW_MS, record_daily=False)
    call1 = next(c for c in view["candidates"] if c["side"] == "call")
    assert call1["snapshot"]["contract"]["long_instrument"] == "BTC-9DEC26-49000-C"

    # Repeat _capture_candidate using view["discovery"] (as review_candidate does) -> IDENTICAL snapshot_id!
    fact = wb.latest_fact(NOW_MS)
    gate = wb.space_gate_view(fact, NOW_MS)
    call2 = wb._capture_candidate("call", view["discovery"], fact, gate, NOW_MS, btc_map_projection=view.get("btc_map_projection"))
    assert call2["snapshot"]["snapshot_id"] == call1["snapshot"]["snapshot_id"]

    # tracking=True and financial_quote=True NEVER fall back even when #1 (47500/50000) is illiquid!
    raw_disc = discovery.discover(chain, SPOT_USD, NOW_MS)
    probes.clear()
    tr_item = wb._capture_candidate("call", raw_disc, fact, gate, NOW_MS, tracking=True)
    assert probes == [("BTC-9DEC26-47500-C", "BTC-9DEC26-50000-C")]
    assert tr_item["snapshot"]["contract"]["long_instrument"] == "BTC-9DEC26-50000-C"

    probes.clear()
    fq_item = wb._capture_candidate("call", raw_disc, fact, gate, NOW_MS, financial_quote=True)
    assert probes == [("BTC-9DEC26-47500-C", "BTC-9DEC26-50000-C")]
    assert fq_item["snapshot"]["contract"]["long_instrument"] == "BTC-9DEC26-50000-C"


def test_qualification_branches_credit_fee_skew_index_mismatch_capture_gaps_and_closed_instrument() -> None:
    chain = [
        _opt(47500, "call", delta=0.25),
        _opt(49000, "call", delta=0.06),
        _opt(50000, "call", delta=0.03),
    ]
    metas = {r["instrument_name"]: r for r in chain}
    call_info = discovery.discover(chain, SPOT_USD, NOW_MS)["candidates"]["call"]

    def _run_case(override_books, *, override_meta=None, override_fee=None, capture_gaps=()):
        seen = []

        def _eval(entry):
            s, l = entry["short_instrument"], entry["long_instrument"]
            seen.append((s, l))

            def tr(path, params):
                nm = params["instrument_name"]
                if path == "public/get_instrument":
                    m = dict(metas[nm])
                    if override_meta:
                        override_meta(nm, m)
                    return m
                b = _book(nm, bid=0.0045 if nm == s else 0.0005, ask=0.0049 if nm == s else 0.0006)
                override_books(nm, s, l, b)
                return b

            pl = public_quote.capture_candidate(s, l, entry["quantity_btc"], transport=tr, clock_ms=lambda: NOW_MS)
            pl["origins"] = ["state_refresh"]
            if override_fee is not None:
                override_fee(s, l, pl)
            if capture_gaps:
                pl["capture_gaps"] = list(capture_gaps)
            return pl, underwriting_core.evaluate(pl), list(pl.get("capture_gaps") or [])

        return discovery.select_qualified_candidate(call_info, evaluate_entry=_eval), seen

    # 1. credit <= 0 on 50000-C -> falls back to 49000-C
    sel_c, seen_c = _run_case(lambda nm, s, l, b: b.update(asks=[[0.0050, 5.0]]) if nm == "BTC-9DEC26-50000-C" else None)
    assert sel_c["outcome"] == "qualified" and sel_c["discovery"]["candidate"]["long_instrument"] == "BTC-9DEC26-49000-C"
    assert seen_c == [("BTC-9DEC26-47500-C", "BTC-9DEC26-50000-C"), ("BTC-9DEC26-47500-C", "BTC-9DEC26-49000-C")]

    # 2. fee_unknown / missing fee evidence on 50000-C -> MUST be transient (NO silent downgrade to 49000-C,
    #    NO all_ranked_disqualified, NEVER proves market absence!)
    sel_f, seen_f = _run_case(lambda *a: None, override_fee=lambda s, l, pl: pl.update(fee={"basis": "unknown"}) if l == "BTC-9DEC26-50000-C" else None)
    assert sel_f["outcome"] == "transient"
    assert seen_f == [("BTC-9DEC26-47500-C", "BTC-9DEC26-50000-C")]
    assert "fee_unknown" in sel_f["reasons"]
    assert sel_f["discovery"]["candidate"]["long_instrument"] == "BTC-9DEC26-50000-C"
    assert sel_f["discovery"]["width_policy"].get("all_ranked_disqualified") is not True
    assert sel_f["discovery"]["width_policy"]["fallback_applied"] is False

    # 2b. Missing/invalid quote credit or invalid fee components -> transient (NOT economic disqualifier)
    verdict_missing_credit, rsn_mc, _ = discovery.classify_snapshot_qualification(
        {"market": {"quote": {"gap_reasons": [], "credit_btc": None}}, "fee": {"amount_btc": 0.0001}, "economics": {}},
    )
    assert verdict_missing_credit == "transient" and rsn_mc == ["visible_credit_missing_or_invalid"]

    verdict_bad_fee, rsn_bf, _ = discovery.classify_snapshot_qualification(
        {
            "market": {"quote": {"gap_reasons": [], "credit_btc": 0.003}},
            "fee": {"amount_btc": None, "gap_reasons": ["fee_components_invalid"]},
            "economics": {},
        },
    )
    assert verdict_bad_fee == "transient" and rsn_bf == ["fee_components_invalid"]

    # 3. leg_book_time_skew -> transient, zero fallback!
    sel_sk, seen_sk = _run_case(lambda nm, s, l, b: b.update(timestamp=NOW_MS - 3_500) if nm == "BTC-9DEC26-50000-C" else None)
    assert sel_sk["outcome"] == "transient" and "leg_book_time_skew" in sel_sk["reasons"]
    assert seen_sk == [("BTC-9DEC26-47500-C", "BTC-9DEC26-50000-C")]

    # 4. leg_index_mismatch -> transient, zero fallback!
    sel_ix, seen_ix = _run_case(lambda nm, s, l, b: b.update(index_price=SPOT_USD * 1.02) if nm == "BTC-9DEC26-50000-C" else None)
    assert sel_ix["outcome"] == "transient" and "leg_index_mismatch" in sel_ix["reasons"]
    assert seen_ix == [("BTC-9DEC26-47500-C", "BTC-9DEC26-50000-C")]

    # 5. capture_gaps -> transient, zero fallback!
    sel_cg, seen_cg = _run_case(lambda *a: None, capture_gaps=["long_book_unavailable:TimeoutError"])
    assert sel_cg["outcome"] == "transient" and seen_cg == [("BTC-9DEC26-47500-C", "BTC-9DEC26-50000-C")]

    # 6. ValueError("instrument is not open") on 50000-C falls back to 49000-C; when ALL closed (first_result is None)
    #    retains all_ranked_disqualified=True, fallback_applied=False, and rejected_candidates!
    sel_closed1, _ = _run_case(lambda *a: None, override_meta=lambda nm, m: m.update(state="closed") if nm == "BTC-9DEC26-50000-C" else None)
    assert sel_closed1["outcome"] == "qualified" and sel_closed1["discovery"]["candidate"]["long_instrument"] == "BTC-9DEC26-49000-C"

    sel_closed_all, _ = _run_case(lambda *a: None, override_meta=lambda nm, m: m.update(state="closed"))
    assert sel_closed_all["outcome"] == "disqualified_all"
    assert sel_closed_all["payload"] is None
    assert sel_closed_all["discovery"]["width_policy"]["all_ranked_disqualified"] is True
    assert sel_closed_all["discovery"]["width_policy"]["fallback_applied"] is False
    assert len(sel_closed_all["discovery"]["width_policy"]["rejected_candidates"]) == 2


def test_fee_unknown_across_all_candidates_never_proves_market_absence_in_workbench_or_deal_runner(tmp_path: Path) -> None:
    """When every ranked candidate on a side has fee_unknown (missing fee evidence), neither Workbench
    nor formal Deal Runner may mark all_ranked_disqualified=True, silently downgrade width, or prove market absence."""
    chain = [
        _opt(45000, "put", delta=-0.24),
        _opt(43000, "put", delta=-0.08),
        _opt(47500, "call", delta=0.25),
        _opt(49000, "call", delta=0.06),
        _opt(50000, "call", delta=0.03),
    ]
    metas = {r["instrument_name"]: r for r in chain}
    probed_calls: list[tuple[str, str]] = []

    def quote_call_fee_unknown(short_inst: str, long_inst: str, qty: float, *, now_ms: int) -> dict[str, Any]:
        if short_inst.endswith("-C"):
            probed_calls.append((short_inst, long_inst))

        def tr(path: str, params: dict[str, Any]) -> dict[str, Any]:
            nm = params["instrument_name"]
            if path == "public/get_instrument":
                m = dict(metas[nm])
                if nm.endswith("-C"):
                    # Remove taker_commission so configured_fee cannot compute -> fee_unknown
                    m.pop("taker_commission", None)
                return m
            return _book(
                nm,
                bid=0.0045 if nm == short_inst else 0.0005,
                ask=0.0049 if nm == short_inst else 0.0006,
                delta=-0.24 if nm.endswith("-P") else 0.25,
            )

        return public_quote.capture_candidate(short_inst, long_inst, qty, transport=tr, clock_ms=lambda: now_ms)

    # 1. Workbench: stops on #1 (47500/50000), zero silent downgrade to 49000, no all_ranked_disqualified, no proven absence
    wb, snaps = make_workbench(tmp_path / "wb_fee_unk", clock=lambda: NOW_MS)
    wb.discovery_capture = lambda *, now_ms: discovery.discover(chain, SPOT_USD, now_ms)
    wb.quote_capture = quote_call_fee_unknown
    write_fmz(snaps, native_gate(ts=NOW_MS - 1_000), now=NOW_MS)

    view = wb.refresh(now_ms=NOW_MS, record_daily=False)
    call_item = next(c for c in view["candidates"] if c["side"] == "call")
    assert probed_calls == [("BTC-9DEC26-47500-C", "BTC-9DEC26-50000-C")]
    assert call_item["discovery"]["candidate"]["long_instrument"] == "BTC-9DEC26-50000-C"
    assert call_item["discovery"]["width_policy"].get("all_ranked_disqualified") is not True
    assert call_item["discovery"]["width_policy"]["fallback_applied"] is False
    proven_wb = market_snap.extract_proven_absent_sides_from_view(
        view, target_expiry_ms=EXPIRY_MS, slot_ms=NOW_MS - 60_000, now_ms=NOW_MS, expected_short_delta_target_abs=0.24,
    )
    assert "call" not in proven_wb

    # 2. Formal Deal Runner: capture_foreground_deal_cases stops on #1 (47500/50000) and emits empty absent_sides
    deal_probes: list[str] = []

    class _FeeUnknownClient:
        def _raw_get(self, path: str, params: dict[str, Any] | None = None, **_kw: Any) -> Any:
            p = path.lstrip("/")
            if p == "public/get_index_price":
                return {"index_price": SPOT_USD}
            if p == "public/get_instruments":
                return [{**r, "greeks": None} for r in chain]
            if p == "public/get_instrument":
                nm = params["instrument_name"]
                m = dict(metas[nm])
                if nm.endswith("-C"):
                    deal_probes.append(nm)
                    m.pop("taker_commission", None)
                return m
            if p == "public/get_order_book":
                nm = params["instrument_name"]
                row = metas[nm]
                d = (row.get("greeks") or {}).get("delta", 0.05)
                is_short = nm in {"BTC-9DEC26-45000-P", "BTC-9DEC26-47500-C"}
                return _book(nm, bid=0.0045 if is_short else 0.0005, ask=0.0049 if is_short else 0.0006, delta=d)
            if p == "public/get_book_summary_by_currency":
                return []
            if p == "public/get_tradingview_chart_data":
                return {"ticks": [], "close": []}
            raise AssertionError(p)

    fg = market_snap.capture_foreground_deal_cases(
        target_expiry_ms=EXPIRY_MS,
        slot_ms=NOW_MS - 60_000,
        now_ms=NOW_MS,
        public_client=_FeeUnknownClient(),
        clock=lambda: NOW_MS,
    )
    assert deal_probes == ["BTC-9DEC26-47500-C", "BTC-9DEC26-50000-C"]  # never probed 49000-C!
    assert fg["absent_sides"] == {}
    assert fg["discovered"]["candidates"]["call"]["width_policy"].get("all_ranked_disqualified") is not True
    assert fg["discovered"]["candidates"]["call"]["candidate"]["long_instrument"] == "BTC-9DEC26-50000-C"


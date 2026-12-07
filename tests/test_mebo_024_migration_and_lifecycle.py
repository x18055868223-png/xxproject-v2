"""MEBO-OPT 0.350 -> 0.240 regime migration, cache/scope isolation, D2 SSOT, and 7-path real-quote lifecycle tests.

Uses exact real 2026-12-07T12:12:01Z Deribit mainnet quotes & subaccount 284895 segregated_pm state.
All synthetic loopback verdicts are explicitly tagged TEST_SYNTHETIC_NOT_LLM_AUTHORIZATION (0 paid LLM calls, 0 live orders).
"""
from __future__ import annotations

from collections.abc import Mapping
import datetime as dt
from decimal import Decimal
import gzip
import json
import math
from pathlib import Path
from typing import Any

import pytest

from tools import astra_candidate_readings_v1 as candidate_readings
from tools import astra_data_engine_v23 as data_engine
from tools import astra_data_projection_v23 as dp
from tools import astra_deal_runner_v1 as deal_runner
from tools import astra_decision_path_narrative_v1 as decision_narrative
from tools import astra_decision_path_v1 as decision_path
from tools import astra_decision_seal_v1 as seal
from tools import astra_evidence_qual_v1 as evidence_qual
from tools import astra_exec_contracts_v1 as contracts
from tools import astra_exec_store_v1 as store_mod
from tools import astra_execution_coordinator_v1 as coord_mod
from tools import astra_financial_instruction as instruction
from tools import astra_hold_reviewer_v1 as hold_reviewer
from tools import astra_market_snapshot_v1 as market_snap
from tools import astra_player_input_v1 as player_input
from tools import astra_research_archive_v1 as archive_mod
from tools import astra_research_selection_v1 as selection_mod
from tools import astra_underwriting_discovery_v20 as discovery
from tools import astra_unsuitable_v1 as unsuitable
from tools import astra_workbench_reading_v1 as wb_reading
from tools import astra_workbench_v20 as workbench
from tests import exec_sim_oracle as sim
from tests import test_astra_exec_p2_integration as exec_p2
from tests import test_deribit_discovery_reliability as disc_rel
from tests import test_v22_inprocess_m1 as m1_tests
from tests.test_v21_instruction_joint import _done, _response_event, _responses_server
from tests.test_v22_direct_admission import _build_direct_sealed_hand, _make_case_and_card
from tests.test_v222_migration_integrity import OFFICIAL_PLAN_PATH, _make_p0_case
from tests.test_v228_calibration_and_closure import _mainnet_spm_adapter
from tests.test_astra_workbench_v20 import option_meta as wb_option_meta, native_gate, write_fmz


D = contracts.D
MINUTE = 60_000
HOUR = 3_600_000
ROOT = Path(__file__).resolve().parents[1]

# Exact real Deribit 2026-12-07T12:12:01Z snapshot (19.80h DTE, DATA_LIMITED vs exact 16:00Z R16)
LIVE_NOW_MS = 1_796_645_521_359
LIVE_EXPIRY_MS = 1_796_716_800_000
LIVE_SPOT_USD = Decimal("47265.42")
LIVE_ACCT_AVAIL = Decimal("0.00604875")

LIVE_024_QUOTES = {
    "put": {
        "short_inst": "BTC-8DEC26-45500-P",
        "long_inst": "BTC-8DEC26-43500-P",
        "short_strike": 45_500,
        "long_strike": 43_500,
        "short_bid": "0.0080",
        "short_ask": "0.0085",
        "short_mark": "0.0084",
        "long_bid": "0.0029",
        "long_ask": "0.0034",
        "long_mark": "0.0031",
        "short_delta": -0.24362,
        "long_delta": -0.09788,
    },
    "call": {
        "short_inst": "BTC-8DEC26-49000-C",
        "long_inst": "BTC-8DEC26-51000-C",
        "short_strike": 49_000,
        "long_strike": 51_000,
        "short_bid": "0.0060",
        "short_ask": "0.0075",
        "short_mark": "0.0067",
        "long_bid": "0.0009",
        "long_ask": "0.0012",
        "long_mark": "0.0011",
        "short_delta": 0.2382,
        "long_delta": 0.05647,
    },
}


def _attach_l2_selection(case_obj: dict[str, Any], *, short_delta_target_abs: Any, short_delta: float = -0.2436) -> dict[str, Any]:
    asof = int(case_obj["asof_ms"])
    built = int((case_obj.get("build") or {}).get("built_at_ms") or (asof + 1_000))
    idx = len(case_obj["layers"]["L2"])
    case_obj["refs"]["L2.selection"] = {"layer": "L2", "index": idx}
    case_obj["layers"]["L2"].append(
        {
            "ref": "L2.selection",
            "quality": "ok",
            "asof_ms": asof,
            "available_at_ms": built,
            "values": {
                "short_delta_target_abs": short_delta_target_abs,
                "short_delta": short_delta,
            },
        }
    )
    case_obj["build"]["content_sha256"] = evidence_qual.canonical_case_content_sha256(case_obj)
    return case_obj


def _make_p0_regime_case(
    *,
    side: str,
    short_inst: str,
    long_inst: str,
    short_strike: int,
    long_strike: int,
    expiry_ms: int,
    now_ms: int,
    spot_usd: float = 47265.42,
    short_delta_target_abs: Any = 0.24,
    credit_btc: float = 0.0040,
    asof_offset_ms: int = -5_000,
) -> dict[str, Any]:
    case_obj = _make_p0_case(
        side=side,
        short_inst=short_inst,
        long_inst=long_inst,
        short_strike=short_strike,
        long_strike=long_strike,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=int(round(spot_usd)),
        asof_offset_ms=asof_offset_ms,
    )
    case_obj["layers"]["L1"][1]["values"]["net_credit_after_entry_fee_btc"] = credit_btc
    case_obj["layers"]["L1"][1]["values"]["net_credit_after_fee_btc"] = credit_btc
    case_obj["layers"]["L2"][0]["values"]["credit_btc"] = credit_btc
    if short_delta_target_abs is not _OMIT:
        _attach_l2_selection(case_obj, short_delta_target_abs=short_delta_target_abs)
    else:
        case_obj["refs"].pop("L2.selection", None)
        case_obj["layers"]["L2"] = [r for r in case_obj["layers"]["L2"] if r.get("ref") != "L2.selection"]
        case_obj["build"]["content_sha256"] = evidence_qual.canonical_case_content_sha256(case_obj)
    return case_obj


_OMIT = object()


def _setup_real_284895_venue(
    *,
    side: str,
    settlement_period: str = "day",
    now_ms: int = LIVE_NOW_MS,
    expiry_ms: int = LIVE_EXPIRY_MS,
    spot_usd: Decimal = LIVE_SPOT_USD,
    avail_btc: Decimal = LIVE_ACCT_AVAIL,
) -> tuple[sim.SimulatedDeribitVenue, dict[str, Any]]:
    q = LIVE_024_QUOTES[side]
    v = sim.SimulatedDeribitVenue(
        initial_time_ms=now_ms,
        initial_balance_btc=avail_btc,
        spot_usd=spot_usd,
        subaccount_id="284895",
        portfolio_margining_enabled=True,
        margin_model="segregated_pm",
    )
    steps = ((D("0.005"), D("0.0005")),)
    for inst, strike in ((q["short_inst"], q["short_strike"]), (q["long_inst"], q["long_strike"])):
        v.add_option_instrument(
            inst,
            strike_usd=D(strike),
            option_type=side,
            expiry_ms=expiry_ms,
            settlement_period=settlement_period,
            tick_size=D("0.0001"),
            tick_size_steps=steps,
            min_trade_amount=D("0.1"),
        )
    v.set_book(
        q["short_inst"],
        bids=[(D(q["short_bid"]), D("40.0"))],
        asks=[(D(q["short_ask"]), D("40.0"))],
        mark_price=D(q["short_mark"]),
        min_price=D("0.0001"),
        max_price=D("0.057"),
    )
    v.set_book(
        q["long_inst"],
        bids=[(D(q["long_bid"]), D("10.0"))],
        asks=[(D(q["long_ask"]), D("10.0"))],
        mark_price=D(q["long_mark"]),
        min_price=D("0.0001"),
        max_price=D("0.041"),
    )
    return v, q


def _archive_case_doc(
    *,
    case_id: str,
    side: str,
    short_inst: str,
    long_inst: str,
    short_strike: int,
    long_strike: int,
    expiry_ms: int,
    now_ms: int,
    delta_target: Any,
) -> dict[str, Any]:
    return {
        "schema": "case_file@0.1",
        "case_id": case_id,
        "asof_ms": now_ms - 5_000,
        "build": {"built_at_ms": now_ms},
        "refs": {
            "L1.contract": {"layer": "L1", "index": 0},
            "L1.economics": {"layer": "L1", "index": 1},
            "L2.quote": {"layer": "L2", "index": 0},
            "L2.selection": {"layer": "L2", "index": 1},
            "L2.fee": {"layer": "L2", "index": 2},
        },
        "layers": {
            "L1": [
                {
                    "ref": "L1.contract",
                    "values": {
                        "side": side,
                        "short_instrument": short_inst,
                        "long_instrument": long_inst,
                        "short_strike_usd": short_strike,
                        "long_strike_usd": long_strike,
                        "expiry_ms": expiry_ms,
                        "quantity_btc": 0.1,
                    },
                },
                {
                    "ref": "L1.economics",
                    "values": {"net_credit_after_fee_btc": 0.0004, "net_credit_after_entry_fee_btc": 0.0004},
                },
            ],
            "L2": [
                {"ref": "L2.quote", "values": {"valuation_ts_ms": now_ms - 5_000, "index_usd": 47265.42}},
                {"ref": "L2.selection", "values": {"short_delta_target_abs": delta_target}},
                {"ref": "L2.fee", "values": {"delivery_fee_status": "daily_zero"}},
            ],
        },
    }


# ===========================================================================
# Group 1: Core discovery (0.240 default, tie-break, grid, override)
# ===========================================================================


def test_discovery_024_core_tiebreak_monthly_grid_single_side_and_override() -> None:
    assert discovery.DEFAULT_SHORT_DELTA_TARGET_ABS == pytest.approx(0.24)
    exp_day = LIVE_EXPIRY_MS
    exp_month = int(dt.datetime(2026, 12, 25, 8, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)

    # Rich day chain with $500 steps; selects nearest |Delta - 0.24| (tie-break [|Δ-target|, |Δ|, |K-S|, K])
    chain = [
        disc_rel._opt(43500, "put", expiry=exp_day, label="8DEC26", delta=-0.0979, obs_ms=LIVE_NOW_MS),
        disc_rel._opt(44500, "put", expiry=exp_day, label="8DEC26", delta=-0.1563, obs_ms=LIVE_NOW_MS),
        disc_rel._opt(45000, "put", expiry=exp_day, label="8DEC26", delta=-0.1946, obs_ms=LIVE_NOW_MS),
        disc_rel._opt(45500, "put", expiry=exp_day, label="8DEC26", delta=-0.2436, obs_ms=LIVE_NOW_MS),
        disc_rel._opt(46500, "put", expiry=exp_day, label="8DEC26", delta=-0.3709, obs_ms=LIVE_NOW_MS),
        disc_rel._opt(48000, "call", expiry=exp_day, label="8DEC26", delta=0.3904, obs_ms=LIVE_NOW_MS),
        disc_rel._opt(49000, "call", expiry=exp_day, label="8DEC26", delta=0.2382, obs_ms=LIVE_NOW_MS),
        disc_rel._opt(50000, "call", expiry=exp_day, label="8DEC26", delta=0.1292, obs_ms=LIVE_NOW_MS),
        disc_rel._opt(51000, "call", expiry=exp_day, label="8DEC26", delta=0.0565, obs_ms=LIVE_NOW_MS),
    ]
    res = discovery.discover(chain, float(LIVE_SPOT_USD), LIVE_NOW_MS)
    assert res["short_delta_target_abs"] == pytest.approx(0.24)
    assert res["short_delta_max_abs"] == pytest.approx(0.50)
    assert res["candidates"]["put"]["candidate"]["short_instrument"] == "BTC-8DEC26-45500-P"
    assert res["candidates"]["put"]["candidate"]["long_instrument"] == "BTC-8DEC26-43500-P"
    assert res["candidates"]["call"]["candidate"]["short_instrument"] == "BTC-8DEC26-49000-C"
    assert res["candidates"]["call"]["candidate"]["long_instrument"] == "BTC-8DEC26-51000-C"

    # Tie-break on exact equidistance from 0.24 (0.21 -> d=0.03 vs 0.27 -> d=0.03): smaller |Delta| wins!
    tie_chain = [
        disc_rel._opt(43000, "put", expiry=exp_day, label="8DEC26", delta=-0.08, obs_ms=LIVE_NOW_MS),
        disc_rel._opt(43500, "put", expiry=exp_day, label="8DEC26", delta=-0.10, obs_ms=LIVE_NOW_MS),
        disc_rel._opt(45000, "put", expiry=exp_day, label="8DEC26", delta=-0.21, obs_ms=LIVE_NOW_MS),
        disc_rel._opt(45500, "put", expiry=exp_day, label="8DEC26", delta=-0.27, obs_ms=LIVE_NOW_MS),
        disc_rel._opt(49000, "call", expiry=exp_day, label="8DEC26", delta=0.19, obs_ms=LIVE_NOW_MS),  # deviated legally ok
        disc_rel._opt(51000, "call", expiry=exp_day, label="8DEC26", delta=0.05, obs_ms=LIVE_NOW_MS),
    ]
    tie_res = discovery.discover(tie_chain, float(LIVE_SPOT_USD), LIVE_NOW_MS)
    assert tie_res["candidates"]["put"]["candidate"]["short_instrument"] == "BTC-8DEC26-45000-P"
    assert tie_res["candidates"]["call"]["candidate"]["short_instrument"] == "BTC-8DEC26-49000-C"

    # Strict OTM + $1,000 monthly grid skips strike without exact $2,000 wing; week/month accepted
    monthly = [
        {**disc_rel._opt(44000, "put", expiry=exp_month, label="25DEC26", delta=-0.11, obs_ms=LIVE_NOW_MS), "settlement_period": "month"},
        {**disc_rel._opt(46000, "put", expiry=exp_month, label="25DEC26", delta=-0.31, obs_ms=LIVE_NOW_MS), "settlement_period": "month"},
        # 46500 has NO 44500 wing on $1k grid so must skip even though delta=-0.24
        {**disc_rel._opt(46500, "put", expiry=exp_month, label="25DEC26", delta=-0.24, obs_ms=LIVE_NOW_MS), "settlement_period": "month"},
        {**disc_rel._opt(47000, "put", expiry=exp_month, label="25DEC26", delta=-0.42, obs_ms=LIVE_NOW_MS), "settlement_period": "month"},
        # Strict OTM guard: 47500 Put >= spot 47265.42 cannot be short even if paired
        {**disc_rel._opt(47500, "put", expiry=exp_month, label="25DEC26", delta=-0.48, obs_ms=LIVE_NOW_MS), "settlement_period": "month"},
        # Call missing any 2k wing -> proven single-side market absence with full delta pool
        {**disc_rel._opt(49000, "call", expiry=exp_month, label="25DEC26", delta=0.24, obs_ms=LIVE_NOW_MS), "settlement_period": "month"},
    ]
    m_res = discovery.discover(monthly, float(LIVE_SPOT_USD), LIVE_NOW_MS, target_hours=428.0)
    assert m_res["candidates"]["put"]["status"] == "candidate"
    assert m_res["candidates"]["put"]["candidate"]["short_instrument"] == "BTC-25DEC26-46000-P"
    assert m_res["candidates"]["call"]["status"] == "gap"
    assert m_res["candidates"]["call"]["delta_population"]["total_qualified"] == 0
    # Paired wing present but short |delta| > 0.50 -> complete=True, verified_eligible=0 (MARKET_SINGLE_SIDE_ONLY proof)
    m_full2 = discovery.discover(
        [x for x in monthly if x["option_type"] == "put"] + [
            {**disc_rel._opt(48000, "call", expiry=exp_month, label="25DEC26", delta=0.55, obs_ms=LIVE_NOW_MS), "settlement_period": "month"},
            {**disc_rel._opt(50000, "call", expiry=exp_month, label="25DEC26", delta=0.10, obs_ms=LIVE_NOW_MS), "settlement_period": "month"},
        ],
        float(LIVE_SPOT_USD),
        LIVE_NOW_MS,
        target_hours=428.0,
    )
    assert m_full2["candidates"]["call"]["delta_population"]["complete"] is True
    assert m_full2["candidates"]["call"]["delta_population"]["verified_eligible"] == 0
    assert m_full2["candidates"]["call"]["delta_population"]["verified_above_max"] >= 1

    # capture_public_deribit_discovery explicit 0.35 override + invalid non-positive rejection
    def _tr(_base: str, path: str, params: dict[str, Any], _t: float) -> dict[str, Any]:
        receipt = {"retrieved_at_ms": LIVE_NOW_MS}
        if path == "/public/get_index_price":
            return {"data_engine_receipt": receipt, "result": {"index_price": float(LIVE_SPOT_USD)}}
        if path == "/public/get_instruments":
            return {"data_engine_receipt": receipt, "result": [{**c, "greeks": None} for c in chain]}
        if path == "/public/get_order_book":
            nm = params["instrument_name"]
            hit = next(c for c in chain if c["instrument_name"] == nm)
            return {"data_engine_receipt": receipt, "result": {"instrument_name": nm, "state": "open", "timestamp": LIVE_NOW_MS - 10, "index_price": float(LIVE_SPOT_USD), "greeks": hit["greeks"], "bids": [[0.01, 1.0]], "asks": [[0.012, 1.0]]}}
        raise AssertionError(path)

    ovr = discovery.capture_public_deribit_discovery(captured_ts_ms=LIVE_NOW_MS, short_delta_target_abs=0.35, transport=_tr)
    assert ovr["short_delta_target_abs"] == pytest.approx(0.35)
    assert ovr["candidates"]["put"]["candidate"]["short_instrument"] == "BTC-8DEC26-46500-P"
    with pytest.raises(ValueError, match="short_delta_target_abs"):
        discovery.capture_public_deribit_discovery(captured_ts_ms=LIVE_NOW_MS, short_delta_target_abs=0.0, transport=_tr)


# ===========================================================================
# Group 2: All 6 regime isolation boundaries + same-strike dual selection
# ===========================================================================


def test_regime_isolation_workbench_health_projection_last_valid_and_hold_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    expiry = disc_rel.SLOT_16 + 16 * HOUR
    clock = [disc_rel.T]
    wb, _, chain, _ = disc_rel._wire_workbench_market(tmp_path / "wb", monkeypatch, clock=clock, expiry=expiry)

    # Seed stale/fresh 0.35 discovery directly in DataEngine WITHOUT matching active 0.24 scope
    old_scope = {**workbench.DISCOVERY_CAPTURE_SCOPE, "delta_target": 0.35}
    wb.data_engine.ingest(
        dp.DISCOVERY,
        discovery.discover(
            [{**r, "greeks": {"delta": disc_rel._default_delta(r["instrument_name"])}, "delta_observed_at_ms": clock[0]} for r in chain],
            100_000.0,
            clock[0],
            short_delta_target_abs=0.35,
        ),
        observation_end_ms=clock[0],
        retrieved_at_ms=clock[0],
        ingested_at_ms=clock[0],
        scope=old_scope,
    )
    # 1) Active 0.24 scope does NOT hit 0.35 discovery record
    assert wb.data_engine.read(dp.DISCOVERY, now_ms=clock[0], usage="health", scope=workbench.DISCOVERY_CAPTURE_SCOPE)["usage_decision"]["can_use"] is False
    # 2) Health & workbench_page MUST report MISSING + current=[] instead of stale 0.35 OK
    dh = wb._data_health(clock[0])
    assert dh["products"][dp.DISCOVERY]["status"] == "MISSING"
    assert dh["products"][dp.DISCOVERY]["current"] == []
    page = wb_reading.workbench_page({"data_health": dh, "candidates": [], "daily_snapshots": []})
    assert page["data_health"]["products"][dp.DISCOVERY]["status"] == "MISSING"
    assert page["data_health"]["products"][dp.DISCOVERY]["current"] == []

    # Verify delta cache IS reusable when workbench discovery runs 0.24, AND projection stamps 0.24 vs 0.35
    res = wb.refresh()
    assert res["discovery"]["short_delta_target_abs"] == pytest.approx(0.24)
    dh_ok = wb._data_health(clock[0])
    assert dh_ok["products"][dp.DISCOVERY]["status"] == "OK"
    assert dh_ok["products"][dp.DISCOVERY]["current"][0]["scope"]["delta_target"] == pytest.approx(0.24)

    # Raw greeks_oi.v1 delta cache populated by 0.24 refresh is reusable without hitting wire order books
    put_short_inst = res["discovery"]["candidates"]["put"]["candidate"]["short_instrument"]
    cache_rec = wb.data_engine.read(
        workbench._DELTA_CACHE_PRODUCT,
        now_ms=clock[0],
        usage=workbench._DELTA_CACHE_USAGE,
        scope={"instrument_name": put_short_inst, "permission": "public_read_only"},
    )
    assert cache_rec["usage_decision"]["can_use"] is True

    # Historical 0.35 projection preservation vs live 0.24 projection (d_scope omits capture_contract)
    eng = data_engine.DataEngine(tmp_path / "eng")
    put_short_s, put_long_s = "BTC-23NOV26-97000-P", "BTC-23NOV26-95000-P"
    p_payload = {
        "candidate": {"side": "put", "short_instrument": put_short_s, "long_instrument": put_long_s, "width_usd": 2000, "quantity_btc": 1.0, "target_hours": 24, "exit_policy": "hold_to_expiry"},
        "metadata": {
            "short": disc_rel._opt(97000, "put", expiry=expiry, label="23NOV26"),
            "long": disc_rel._opt(95000, "put", expiry=expiry, label="23NOV26"),
        },
        "metadata_received_ts_ms": {"short": clock[0], "long": clock[0]},
        "market": {
            "reference_price_usd": 100000,
            "reference_source": "deribit_index",
            "received_ts_ms": clock[0],
            "leg_received_ts_ms": {"short": clock[0], "long": clock[0]},
            "short_book": {"instrument_name": put_short_s, "bid_price": 0.01, "ask_price": 0.011, "mark_price": 0.0105, "timestamp": clock[0] - 10, "index_price": 100000},
            "long_book": {"instrument_name": put_long_s, "bid_price": 0.004, "ask_price": 0.005, "mark_price": 0.0045, "timestamp": clock[0] - 10, "index_price": 100000},
        },
        "fee": {"basis": "configured_assumption", "assumption_basis": "public_taker_capped_daily_delivery_zero"},
        "risk": {"input_ts_ms": clock[0], "support_verified": True, "input_row_hash": "a" * 64},
    }
    fact = {"snapshot_ts_ms": clock[0] - 1000, "source_hash": "b" * 64, "space_gate": native_gate(ts=clock[0] - 1000), "runtime_facts": {"current_price": 100000, "current_price_observed_ms": clock[0] - 1000}}
    dp.candidate_manifest(eng, p_payload, fact, {"captured_ts_ms": clock[0], "short_delta_target_abs": 0.35, "width_usd": 2000, "quantity_btc": 1.0, "target_hours": 24}, clock[0])
    proj_scope_base = {k: v for k, v in workbench.DISCOVERY_CAPTURE_SCOPE.items() if k != "capture_contract"}
    assert eng.read(dp.DISCOVERY, now_ms=clock[0], usage="health", scope={**proj_scope_base, "delta_target": 0.35})["usage_decision"]["can_use"] is True
    assert eng.read(dp.DISCOVERY, now_ms=clock[0], usage="health", scope=proj_scope_base)["usage_decision"]["can_use"] is False

    # 3) last_valid_candidate does NOT surface unlabelled or 0.35 summary on 0.24 refresh failure
    wb._locked_state_update(
        lambda st: st.setdefault("last_valid_candidates", {}).update(
            {
                "put": {"side": "put", "valid_at_ms": clock[0] - 1000, "short_instrument": "BTC-OLD-P", "short_delta_target_abs": 0.35},
                "call": {"side": "call", "valid_at_ms": clock[0] - 1000, "short_instrument": "BTC-UNLABELED-C"},
            }
        )
    )
    wb.discovery_capture = lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError("injected failure"))  # type: ignore[assignment]
    clock[0] += 61_000
    fail_view = wb.refresh()
    assert all("last_valid_candidate" not in c for c in fail_view["candidates"])

    # 4) _quote_hold_key separates 0.35 vs 0.24 on identical listed contracts
    item_35 = {"side": "put", "discovery": {"short_delta_target_abs": 0.35, "candidate": {"short_instrument": "BTC-8DEC26-45500-P", "long_instrument": "BTC-8DEC26-43500-P", "quantity_btc": 0.1}}}
    item_24 = {"side": "put", "discovery": {"short_delta_target_abs": 0.24, "candidate": {"short_instrument": "BTC-8DEC26-45500-P", "long_instrument": "BTC-8DEC26-43500-P", "quantity_btc": 0.1}}}
    assert wb._quote_hold_key(item_35) != wb._quote_hold_key(item_24)


def test_regime_isolation_evidence_qual_deal_runner_archive_and_same_strike(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now_ms = LIVE_NOW_MS
    slot_ms = (now_ms // HOUR) * HOUR
    exp_ms = LIVE_EXPIRY_MS
    plan_24 = json.loads(OFFICIAL_PLAN_PATH.read_text(encoding="utf-8"))
    assert market_snap.resolve_expected_short_delta_target(plan_24) == pytest.approx(0.24)

    p24 = _make_p0_regime_case(side="put", short_inst="BTC-8DEC26-45500-P", long_inst="BTC-8DEC26-43500-P", short_strike=45500, long_strike=43500, expiry_ms=exp_ms, now_ms=now_ms, short_delta_target_abs=0.24)
    c24 = _make_p0_regime_case(side="call", short_inst="BTC-8DEC26-49000-C", long_inst="BTC-8DEC26-51000-C", short_strike=49000, long_strike=51000, expiry_ms=exp_ms, now_ms=now_ms, short_delta_target_abs=0.24)
    p35 = _make_p0_regime_case(side="put", short_inst="BTC-8DEC26-46500-P", long_inst="BTC-8DEC26-44500-P", short_strike=46500, long_strike=44500, expiry_ms=exp_ms, now_ms=now_ms, short_delta_target_abs=0.35)
    c_bad = _make_p0_regime_case(side="call", short_inst="BTC-8DEC26-49000-C", long_inst="BTC-8DEC26-51000-C", short_strike=49000, long_strike=51000, expiry_ms=exp_ms, now_ms=now_ms, short_delta_target_abs="bad")
    c_miss = _make_p0_regime_case(side="call", short_inst="BTC-8DEC26-49000-C", long_inst="BTC-8DEC26-51000-C", short_strike=49000, long_strike=51000, expiry_ms=exp_ms, now_ms=now_ms, short_delta_target_abs=_OMIT)

    # evidence_qual rejections: mismatch, mixed pair, invalid, missing-when-required
    assert evidence_qual.qualify_deal_case_pair(p35, c24, target_expiry_ms=exp_ms, now_ms=now_ms, slot_ms=slot_ms, expected_short_delta_target_abs=0.24)["reason_codes"] == ["put_short_delta_target_mismatch"]
    assert evidence_qual.qualify_deal_case_pair(p35, c24, target_expiry_ms=exp_ms, now_ms=now_ms, slot_ms=slot_ms)["reason_codes"] == ["pair_short_delta_target_mismatch"]
    assert evidence_qual.qualify_deal_case_pair(p24, c_bad, target_expiry_ms=exp_ms, now_ms=now_ms, slot_ms=slot_ms, expected_short_delta_target_abs=0.24)["reason_codes"] == ["call_invalid_short_delta_target"]
    assert evidence_qual.qualify_deal_case_pair(p24, c_miss, target_expiry_ms=exp_ms, now_ms=now_ms, slot_ms=slot_ms, expected_short_delta_target_abs=0.24, require_short_delta_target=True)["reason_codes"] == ["call_missing_short_delta_target"]

    # Stale 0.35 absence proof rejected; fresh 0.24 archive case accepted
    stale_view = {
        "updated_at_ms": now_ms - 1000,
        "discovery": {"short_delta_target_abs": 0.35, "capture_state": "COMPLETE", "selected_expiry_ms": exp_ms, "candidates": {"call": {"status": "gap", "delta_population": {"complete": True, "verified_eligible": 0}}}},
        "candidates": [{"side": "call", "status": "gap"}],
    }
    assert market_snap.extract_proven_absent_sides_from_view(stale_view, target_expiry_ms=exp_ms, slot_ms=slot_ms, now_ms=now_ms, expected_short_delta_target_abs=0.24) == {}

    # Archive mid-hour regime switch 0.35 -> 0.24 appends without overwriting 0.35, + backfill/selection isolation
    arch_root = tmp_path / "archive"
    arch = archive_mod.Archive(arch_root)
    slot_dt = dt.datetime.fromtimestamp(slot_ms / 1000, dt.timezone.utc)
    case_35 = _make_p0_regime_case(side="put", short_inst="BTC-8DEC26-46500-P", long_inst="BTC-8DEC26-44500-P", short_strike=46500, long_strike=44500, expiry_ms=exp_ms, now_ms=slot_ms + 60_000, short_delta_target_abs=0.35)
    case_24 = _make_p0_regime_case(side="put", short_inst="BTC-8DEC26-45500-P", long_inst="BTC-8DEC26-43500-P", short_strike=45500, long_strike=43500, expiry_ms=exp_ms, now_ms=now_ms, short_delta_target_abs=0.24)
    case_24["case_id"] = "cf_24_put"
    case_24["build"]["content_sha256"] = evidence_qual.canonical_case_content_sha256(case_24)
    legacy_rel = f"cases/{slot_dt:%Y-%m-%d}/{slot_dt:%H}_put_{case_35['case_id']}.json.gz"
    arch.write_new(legacy_rel, gzip.compress(json.dumps(case_35).encode("utf-8")), at_ms=slot_ms + 60_000, kind="case")
    st_init = arch.load_state()
    st_init["cases"][f"{slot_dt:%Y-%m-%dT%H}|put"] = {"case_id": case_35["case_id"], "path": legacy_rel, "contract_key": "put|BTC-8DEC26-46500-P|BTC-8DEC26-44500-P|1"}  # legacy entry missing short_delta_target_abs -> lazy inspect
    arch.save_state(st_init)

    assert archive_mod.observed_versions()["short_delta_target_abs"] == "0.24"
    view_24 = {
        "candidates": [
            {
                "side": "put",
                "discovery": {"short_delta_target_abs": 0.24},
                "snapshot": {
                    "snapshot_id": "snap_24_put",
                    "contract": {"side": "put", "short_instrument": "BTC-8DEC26-45500-P", "long_instrument": "BTC-8DEC26-43500-P", "short_strike_usd": 45500, "long_strike_usd": 43500, "expiry_ms": exp_ms, "quantity_btc": 0.1},
                },
            }
        ]
    }
    class _StubDeribit:
        min_book_interval_s = 0.0
        def index_path(self) -> list:
            return []
        def fetch_funding(self, *_a: Any) -> None:
            return None

    # deal_runner._collect_scheduled_market_cases skips fresh <180s 0.35 archive case and picks fresh 0.24 Workbench case
    collect_arch = tmp_path / "collect_arch"
    slot_dt = dt.datetime.fromtimestamp(slot_ms / 1000, dt.timezone.utc)
    arch_cdir = collect_arch / "cases" / f"{slot_dt:%Y-%m-%d}"
    arch_cdir.mkdir(parents=True, exist_ok=True)
    with gzip.open(arch_cdir / f"{slot_dt:%H}_put_{p35['case_id']}.json.gz", "wt", encoding="utf-8") as gf:
        json.dump(p35, gf)
    wb_view = {
        "updated_at_ms": now_ms,
        "discovery": {"short_delta_target_abs": 0.24, "capture_state": "COMPLETE", "selected_expiry_ms": exp_ms, "candidates": {"put": {"status": "candidate"}, "call": {"status": "candidate"}}},
        "discovery_status": {"capture_state": "COMPLETE", "upstream_code": None},
        "candidates": [
            {"side": "put", "formal_evidence_eligible": True, "discovery": {"short_delta_target_abs": 0.24}, "snapshot": {"snapshot_id": "snap_p24", "contract": {"expiry_ms": exp_ms}}},
            {"side": "call", "formal_evidence_eligible": True, "discovery": {"short_delta_target_abs": 0.24}, "snapshot": {"snapshot_id": "snap_c24", "contract": {"expiry_ms": exp_ms}}},
        ],
    }
    monkeypatch.setattr(
        deal_runner,
        "_http_get_json",
        lambda url, **_kw: wb_view if url.endswith("/api/workbench") else (p24 if "snap_p24" in url else c24),
    )
    collected = deal_runner._collect_scheduled_market_cases(
        slot_ms=slot_ms,
        expiry_ms=exp_ms,
        now_ms=now_ms,
        archive_root=collect_arch,
        workbench_url="http://127.0.0.1:18080",
        plan_doc=plan_24,
    )
    assert collected is not None and collected["readiness_status"] == "SOURCE_READY"
    col_put = next(c for c in collected["cases"] if c["refs"]["L1.contract"] and c["layers"]["L1"][0]["values"]["side"] == "put")
    assert col_put["case_id"] == p24["case_id"]

    t_res = archive_mod.tick(arch, now_ms=slot_ms + 20 * 60_000, view=view_24, fetch_case=lambda _sid: case_24, deribit=_StubDeribit())
    assert t_res["cases"] == 1
    assert (arch_root / legacy_rel).is_file()
    gz_files = sorted((arch_root / "cases" / f"{slot_dt:%Y-%m-%d}").glob(f"{slot_dt:%H}_put_*.json.gz"))
    assert len(gz_files) == 2
    assert selection_mod._slot_case(arch_root, slot_ms, "put", expected_short_delta_target_abs=0.35)["case_id"] == case_35["case_id"]  # type: ignore[index]
    assert selection_mod._slot_case(arch_root, slot_ms, "put", expected_short_delta_target_abs=0.24)["case_id"] == "cf_24_put"  # type: ignore[index]

    # Same-strike dual-selection separation: sparse chain picks identical strikes for 0.35 and 0.24, but identities differ!
    sparse_chain = [
        disc_rel._opt(43500, "put", expiry=exp_ms, label="8DEC26", delta=-0.10, obs_ms=now_ms),
        disc_rel._opt(45500, "put", expiry=exp_ms, label="8DEC26", delta=-0.28, obs_ms=now_ms),
        disc_rel._opt(49000, "call", expiry=exp_ms, label="8DEC26", delta=0.28, obs_ms=now_ms),
        disc_rel._opt(51000, "call", expiry=exp_ms, label="8DEC26", delta=0.10, obs_ms=now_ms),
    ]
    d35 = discovery.discover(sparse_chain, float(LIVE_SPOT_USD), now_ms, short_delta_target_abs=0.35)
    d24 = discovery.discover(sparse_chain, float(LIVE_SPOT_USD), now_ms, short_delta_target_abs=0.24)
    assert d35["candidates"]["put"]["candidate"]["short_instrument"] == d24["candidates"]["put"]["candidate"]["short_instrument"] == "BTC-8DEC26-45500-P"
    assert d35["discovery_id"] != d24["discovery_id"]
    p_same_35 = _make_p0_regime_case(side="put", short_inst="BTC-8DEC26-45500-P", long_inst="BTC-8DEC26-43500-P", short_strike=45500, long_strike=43500, expiry_ms=exp_ms, now_ms=now_ms, short_delta_target_abs=0.35)
    p_same_24 = _make_p0_regime_case(side="put", short_inst="BTC-8DEC26-45500-P", long_inst="BTC-8DEC26-43500-P", short_strike=45500, long_strike=43500, expiry_ms=exp_ms, now_ms=now_ms, short_delta_target_abs=0.24)
    assert seal.sha(seal.encode({"cases": [p_same_35]})) != seal.sha(seal.encode({"cases": [p_same_24]}))
    req_base = {"prompt_version": "v1", "system_sha256": "sys1", "parameters": {"reasoning_effort": "low"}, "metadata": {"render_version": "r", "cognitive_version": "c", "include_cognitive_notes": True}}
    cfg_35 = deal_runner._compute_configuration_id({**req_base, "metadata": {**req_base["metadata"], "short_delta_target_abs": 0.35}}, {}, "v1", "m")
    cfg_24 = deal_runner._compute_configuration_id({**req_base, "metadata": {**req_base["metadata"], "short_delta_target_abs": 0.24}}, {}, "v1", "m")
    assert cfg_35 != cfg_24

    # Backfill accepts active 0.24 pair when disk already holds legacy 0.35 put case
    bf = archive_mod.backfill_slot_cases(arch_root, {"put": p24, "call": c24}, slot_ms=slot_ms, target_expiry_ms=exp_ms, now_ms=now_ms, input_profile="p0_strict@1")
    assert bf["ok"] is True
    bf_35_only = archive_mod.backfill_slot_cases(collect_arch, {"put": p24, "call": c24}, slot_ms=slot_ms, target_expiry_ms=exp_ms, now_ms=now_ms, input_profile="p0_strict@1")
    assert bf_35_only["ok"] is True

    # Mid-hour regime cutover (0.35 + 0.24 in same hour): round_sample selects active 0.24 case by default!
    # r2 hour is expiry - 18h; map round_sample slot cleanly via synthetic slot_r2
    r2_exp = slot_ms + 18 * HOUR
    p35_r2 = _make_p0_regime_case(side="put", short_inst="BTC-8DEC26-46500-P", long_inst="BTC-8DEC26-44500-P", short_strike=46500, long_strike=44500, expiry_ms=r2_exp, now_ms=slot_ms + 30_000, short_delta_target_abs=0.35, asof_offset_ms=-5_000)
    p24_r2 = _make_p0_regime_case(side="put", short_inst="BTC-8DEC26-45500-P", long_inst="BTC-8DEC26-43500-P", short_strike=45500, long_strike=43500, expiry_ms=r2_exp, now_ms=slot_ms + 90_000, short_delta_target_abs=0.24, asof_offset_ms=-5_000)
    p24_r2["case_id"] = "cf_24_r2_put"
    p24_r2["build"]["content_sha256"] = evidence_qual.canonical_case_content_sha256(p24_r2)
    r2_root = tmp_path / "r2_sel"
    r2_arch = archive_mod.Archive(r2_root)
    r2_arch.write_new(f"cases/{slot_dt:%Y-%m-%d}/{slot_dt:%H}_put_{p35_r2['case_id']}.json.gz", gzip.compress(json.dumps(p35_r2).encode("utf-8")), at_ms=slot_ms + 31_000, kind="case")
    r2_arch.write_new(f"cases/{slot_dt:%Y-%m-%d}/{slot_dt:%H}_put_{p24_r2['case_id']}.json.gz", gzip.compress(json.dumps(p24_r2).encode("utf-8")), at_ms=slot_ms + 91_000, kind="case")
    rs_24 = selection_mod.round_sample(r2_root, r2_exp, "put", "r2", {}, {}, {})
    assert rs_24["case_id"] == "cf_24_r2_put"


# ===========================================================================
# Group 3: D2 buffer SSOT + no false rejection of 0.42x EM legal candidate
# ===========================================================================


def test_d2_buffer_ssot_consistency_and_042x_em_admission(tmp_path: Path) -> None:
    assert unsuitable.STANDARD_DELTA_TARGET_ABS == pytest.approx(0.24)
    assert unsuitable.NARROW_MOVES == pytest.approx(0.25)
    assert unsuitable.STANDARD_MOVES == pytest.approx(0.71)
    assert unsuitable.STANDARD_MOVES_MAX == candidate_readings.STANDARD_MOVES_MAX == decision_path.STANDARD_MOVES_MAX == pytest.approx(0.90)

    # Bands & zero legacy 0.35Δ / 0.4x prose leakage
    for ratio in (0.62, 0.71, 0.72, 0.85):
        assert candidate_readings._band(3.0, ratio) == "standard"
        assert unsuitable.buffer_item(3.0, ratio, 4.5, "put") is None
        d2 = decision_path._d2({"candidate": {}}, {"dist_pct": 3.0, "ratio": ratio, "move_pct": 4.5, "iv": 60.0, "iv_basis": "ATM", "spot": 47000.0, "short": 45500.0, "side": "put", "adverse": -1.0})
        assert d2["verdict"]["code"] == "standard" and d2["verdict"]["tone"] == ""
    assert candidate_readings._band(4.5, 0.95) == "wide"
    assert candidate_readings._band(1.0, 0.20) == "narrow"
    assert candidate_readings._band(-0.2, -0.1) == "inside"
    assert "0.24Δ" in unsuitable.B_BUFFER and "0.71" in unsuitable.B_BUFFER and "仅理论参考" in unsuitable.B_BUFFER
    assert "0.35Δ" not in unsuitable.B_BUFFER and "0.4 倍" not in unsuitable.B_BUFFER and "约 0.4" not in unsuitable.B_BUFFER
    from tools import astra_path_stats_v1 as path_stats
    assert "一次大亏约抵四次" not in (ROOT / "tools" / "astra_decision_path_v1.py").read_text(encoding="utf-8")
    assert "历史 0.35Δ" in path_stats.SURVIVAL_NOTE_CN
    rulebook_txt = (ROOT / "tools" / "astra_player_rulebook.md").read_text(encoding="utf-8")
    assert "0.24Δ" in rulebook_txt and "0.71" in rulebook_txt

    # Legal 0.42x EM candidate under 0.24Δ is neither vetoed in D2 nor blocked in execution admission
    d2_042 = decision_path._d2({"candidate": {}}, {"dist_pct": 2.2, "ratio": 0.42, "move_pct": 5.2, "iv": 65.0, "iv_basis": "ATM", "spot": 47265.42, "short": 46200.0, "side": "put", "adverse": -1.0})
    assert d2_042["verdict"]["code"] == "standard" and d2_042["verdict"]["tone"] == ""
    assert unsuitable.buffer_item(2.2, 0.42, 5.2, "put") is None

    v, _ = _setup_real_284895_venue(side="put")
    dos_root = tmp_path / "dos"
    _build_direct_sealed_hand(
        dos_root, dossier_id="D_042", hand_id="hand_042", side="put",
        short_inst="BTC-8DEC26-45500-P", long_inst="BTC-8DEC26-43500-P",
        short_strike=45500, long_strike=43500, expiry_ms=LIVE_EXPIRY_MS,
        decided_at_ms=v.server_time_ms - 500, spot_usd=float(LIVE_SPOT_USD),
    )
    st = store_mod.ExecutionStore(tmp_path / "exec.sqlite3")
    try:
        coord = coord_mod.ExecutionCoordinator(mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True, store=st, adapter=_mainnet_spm_adapter(v), status_path=tmp_path / "pub.json", dossier_root=dos_root)
        coord.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=v.server_time_ms)
        exec_p2._drive(coord, v, "BTC-8DEC26-45500-P", "BTC-8DEC26-43500-P", n=2, dt_ms=50)
        ep = st.get_latest_episode()
        assert ep is not None and ep.entry_spot_usd == LIVE_SPOT_USD
    finally:
        st.close()


# ===========================================================================
# Group 4: AI Player evidence re-anchoring & legacy configuration_id parity
# ===========================================================================


def test_player_evidence_reanchored_024_and_legacy_cfg_hashes() -> None:
    assert player_input.INPUT_PROFILE_P0_STRICT == "p0_strict@1"
    p24 = _make_p0_regime_case(side="put", short_inst="BTC-8DEC26-45500-P", long_inst="BTC-8DEC26-43500-P", short_strike=45500, long_strike=43500, expiry_ms=LIVE_EXPIRY_MS, now_ms=LIVE_NOW_MS, short_delta_target_abs=0.24)
    c24 = _make_p0_regime_case(side="call", short_inst="BTC-8DEC26-49000-C", long_inst="BTC-8DEC26-51000-C", short_strike=49000, long_strike=51000, expiry_ms=LIVE_EXPIRY_MS, now_ms=LIVE_NOW_MS, short_delta_target_abs=0.24)
    _, pcard = _make_case_and_card(side="put", short_inst="BTC-8DEC26-45500-P", long_inst="BTC-8DEC26-43500-P", short_strike=45500, long_strike=43500, expiry_ms=LIVE_EXPIRY_MS, now_ms=LIVE_NOW_MS - 5000, spot_usd=float(LIVE_SPOT_USD))
    _, ccard = _make_case_and_card(side="call", short_inst="BTC-8DEC26-49000-C", long_inst="BTC-8DEC26-51000-C", short_strike=49000, long_strike=51000, expiry_ms=LIVE_EXPIRY_MS, now_ms=LIVE_NOW_MS - 5000, spot_usd=float(LIVE_SPOT_USD))
    pcard["case_id"], ccard["case_id"] = p24["case_id"], c24["case_id"]
    pcard["round"] = ccard["round"] = 1
    pcard["read_at_ms"] = p24["build"]["built_at_ms"]
    ccard["read_at_ms"] = c24["build"]["built_at_ms"]
    pts = {"expiry_ms": LIVE_EXPIRY_MS, "index_name": "btc_usd", "data": [[LIVE_NOW_MS - 3600_000, 47100.0], [LIVE_NOW_MS - 120_000, 47260.0]]}
    md = player_input.build_input(p24, c24, pcard, ccard, index_path=pts, input_profile=player_input.INPUT_PROFILE_P0_STRICT)
    for anchored in ("45,500", "43,500", "49,000", "51,000"):
        assert anchored in md
    for stale_035 in ("46,500", "44,500", "48,000", "50,000"):
        assert stale_035 not in md

    # Legacy cfg_* hashes without short_delta_target_abs match seal.identity("cfg", ...) parity
    assert deal_runner._compute_configuration_id({"prompt_version": "daily_r16@6", "parameters": {}}, {}, "daily_r16@6", "deepseek-chat") == seal.identity("cfg", "daily_r16@6", "deepseek-chat")
    # Adding short_delta_target_abs produces distinct regime-specific configuration_id
    cfg_with_delta = deal_runner._compute_configuration_id(
        {"prompt_version": "p", "system_sha256": "s", "parameters": {"reasoning_effort": "low"}, "metadata": {"render_version": "r", "cognitive_version": "c", "include_cognitive_notes": True, "short_delta_target_abs": 0.24}},
        {}, "p", "m",
    )
    cfg_no_delta = deal_runner._compute_configuration_id(
        {"prompt_version": "p", "system_sha256": "s", "parameters": {"reasoning_effort": "low"}, "metadata": {"render_version": "r", "cognitive_version": "c", "include_cognitive_notes": True}},
        {}, "p", "m",
    )
    assert cfg_with_delta != cfg_no_delta


# ===========================================================================
# Group 5: Full 7-path real-quote 0.24Δ transaction lifecycle
# ===========================================================================


def _freeze_and_run_loopback_deal(
    tmp_path: Path,
    *,
    side: str,
    now_ms: int = LIVE_NOW_MS,
    expiry_ms: int = LIVE_EXPIRY_MS,
) -> tuple[Path, Path]:
    dossier_root = tmp_path / "dossier_root"
    dossier_id = f"Deribit_BTC_MEBO_{side}"
    hand_id = f"hand_mebo_{side}"
    slot_ms = (now_ms // HOUR) * HOUR
    pq, cq = LIVE_024_QUOTES["put"], LIVE_024_QUOTES["call"]
    p24 = _make_p0_regime_case(side="put", short_inst=pq["short_inst"], long_inst=pq["long_inst"], short_strike=pq["short_strike"], long_strike=pq["long_strike"], expiry_ms=expiry_ms, now_ms=now_ms, short_delta_target_abs=0.24)
    c24 = _make_p0_regime_case(side="call", short_inst=cq["short_inst"], long_inst=cq["long_inst"], short_strike=cq["short_strike"], long_strike=cq["long_strike"], expiry_ms=expiry_ms, now_ms=now_ms, short_delta_target_abs=0.24, credit_btc=0.00435)
    _, pcard = _make_case_and_card(side="put", short_inst=pq["short_inst"], long_inst=pq["long_inst"], short_strike=pq["short_strike"], long_strike=pq["long_strike"], expiry_ms=expiry_ms, now_ms=now_ms, spot_usd=int(round(float(LIVE_SPOT_USD))))
    _, ccard = _make_case_and_card(side="call", short_inst=cq["short_inst"], long_inst=cq["long_inst"], short_strike=cq["short_strike"], long_strike=cq["long_strike"], expiry_ms=expiry_ms, now_ms=now_ms, spot_usd=int(round(float(LIVE_SPOT_USD))))
    pcard["case_id"], ccard["case_id"] = p24["case_id"], c24["case_id"]
    pcard["read_at_ms"] = p24["build"]["built_at_ms"]
    ccard["read_at_ms"] = c24["build"]["built_at_ms"]
    class _StubPlugin:
        name = "test_mebo_024"
        def render_evidence(self, _source: Mapping[str, Any], _ctx: Mapping[str, Any]) -> str:
            return "# TEST_SYNTHETIC_NOT_LLM_AUTHORIZATION\n45,500 / 43,500 P | 49,000 / 51,000 C\n"

    hand_dir = deal_runner._frozen_evidence_dir_write(
        dossier_root,
        dossier_id=dossier_id,
        hand_id=hand_id,
        expiry_ms=expiry_ms,
        source={"cases": [p24, c24], "cards": [pcard, ccard]},
        plugin=_StubPlugin(),
        now_ms=now_ms - 1_000,
        slot_ms=slot_ms,
        plan_doc=json.loads(OFFICIAL_PLAN_PATH.read_text(encoding="utf-8")),
    )
    expected = json.loads((hand_dir / "expected.json").read_text(encoding="utf-8"))
    ident = json.loads((hand_dir / "evidence" / "identity.json").read_text(encoding="utf-8"))
    assert expected["short_delta_target_abs"] == pytest.approx(0.24)
    assert ident["short_delta_target_abs"] == pytest.approx(0.24)

    def _sse(body: dict[str, Any]) -> Any:
        created = _response_event("response.created", body)
        acc = next(b for b in body["tools"][0]["parameters"]["properties"]["verdict"]["anyOf"] if b["properties"]["action"]["enum"] == ["Accept"])
        cid = next(v for v in acc["properties"]["candidate"]["enum"] if v.startswith(f"{side}-"))
        item = {
            "type": "function_call",
            "id": "fc_mebo",
            "call_id": "call_mebo",
            "name": instruction.FUNCTION,
            "status": "completed",
            "arguments": json.dumps(
                {
                    "verdict": {
                        "action": "Accept",
                        "candidate": cid,
                        "m1": "new_entry",
                        "ard": {"depends": False},
                        "conditions": "TEST_SYNTHETIC_NOT_LLM_AUTHORIZATION: Hold if OTM buffer intact.",
                        "strongest_counter": "TEST_SYNTHETIC_NOT_LLM_AUTHORIZATION: Spot crosses short strike triggers M1/P5.",
                        "rationale": "TEST_SYNTHETIC_NOT_LLM_AUTHORIZATION: Synthetic fixture verdict.",
                    }
                },
                ensure_ascii=False,
            ),
        }
        return [created, _done(item, 0), _response_event("response.completed", body, [item])]

    with _responses_server(_sse) as (endpoint, posted):
        res = deal_runner.advance_hand(
            hand_dir,
            llm_config={"endpoint": endpoint, "api_key": "test-only", "model": "gpt-test", "timeout_s": 5},
            prompt_spec={"prompt_version": "player_initial_system@1.6-underwriting", "system_prompt": "TEST_SYNTHETIC_NOT_LLM_AUTHORIZATION"},
            clock=lambda: now_ms,
        )
        assert res["status"] == "DECIDED" and res["action"] == "Accept"
        assert len(posted) == 1
        att_dirs = sorted((hand_dir / "responses").iterdir())
        req_doc = json.loads((att_dirs[0] / "request.json").read_text(encoding="utf-8"))
        assert req_doc["metadata"]["short_delta_target_abs"] == pytest.approx(0.24)
    return dossier_root, hand_dir


def test_lifecycle_path1_real_put_ep_before_es_tp_settled_and_lx_vs_residual_hold(tmp_path: Path) -> None:
    dossier_root, _ = _freeze_and_run_loopback_deal(tmp_path, side="put")
    v, q = _setup_real_284895_venue(side="put")
    st = store_mod.ExecutionStore(tmp_path / "exec1.sqlite3")
    try:
        coord = coord_mod.ExecutionCoordinator(mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True, store=st, adapter=_mainnet_spm_adapter(v), status_path=tmp_path / "pub1.json", dossier_root=dossier_root)
        coord.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=v.server_time_ms)
        exec_p2._drive(coord, v, q["short_inst"], q["long_inst"], n=4, dt_ms=50)
        ep = st.get_latest_episode()
        assert ep is not None and ep.matched_qty_btc == D("0.1") and ep.phase == contracts.LifecyclePhase.TP_MANAGED
        cmds = st.get_commands(ep.episode_id)
        assert [c.purpose for c in cmds[:2]] == ["EP", "ES"]  # EP-before-ES ordering
        tp_cmd = next(c for c in cmds if c.purpose == "TP")
        assert tp_cmd.limit_price == D("0.0005")  # 0.00040000 net credit * 15% budget -> 0.0005 limit
        # Fill TP buyback at 0.0005 -> short cleared; long bid 0.0030 >= 0.0002 -> M1 / P5 or TP? TP leaves long until expiry or LX!
        v.set_book(q["short_inst"], bids=[(D("0.0003"), D("5"))], asks=[(D("0.0005"), D("5"))], mark_price=D("0.0004"))
        v.advance_time(500)
        coord.run_tick(now_ms=v.server_time_ms)
        v.set_server_time(LIVE_EXPIRY_MS + 3_000)
        v.expire_at_settlement(D("47500"))
        coord.run_tick(now_ms=v.server_time_ms)
        done = st.get_episode(ep.episode_id)
        assert done is not None and done.cashflow_settled is True
        oracle = sim.IndependentSettlementOracle(initial_balance_btc=LIVE_ACCT_AVAIL, trades=v.export_raw_trades(), settlement_price_usd=D("47500"), settlement_period="day")
        assert D(st.rebuild_episode_ledger(ep.episode_id)["accounting"]["episode_total_realized_pnl_btc"]) == oracle.expected_episode_realized_pnl_btc
        assert D(v.get_account_summary()["equity"]) == oracle.expected_cash_balance_btc
    finally:
        st.close()

    # Verify M1 / P5 exit LX paths: executable (bid >= 0.0002) vs dust (bid < 0.0002 -> RESIDUAL_HOLD)
    for long_bid, expect_residual in (("0.0010", False), ("0.0001", True)):
        from dataclasses import replace as dc_replace
        vx, qx = _setup_real_284895_venue(side="put")
        adpx = m1_tests._ChartMockAdapter(vx)
        orig_fx = adpx.fetch_facts
        adpx.fetch_facts = lambda *a, _f=orig_fx, **kw: dc_replace(_f(*a, **kw), account_type="main")  # type: ignore[method-assign]
        adpx.get_cancel_on_disconnect = lambda: {"scope": "account", "enabled": False}  # type: ignore[attr-defined]
        d_sub = tmp_path / f"dos_lx2_{expect_residual}"
        _build_direct_sealed_hand(d_sub, dossier_id="D_LX2", hand_id="hand_lx2", side="put", short_inst=qx["short_inst"], long_inst=qx["long_inst"], short_strike=45500, long_strike=43500, expiry_ms=LIVE_EXPIRY_MS, decided_at_ms=vx.server_time_ms - 500, spot_usd=float(LIVE_SPOT_USD))
        stx = store_mod.ExecutionStore(tmp_path / f"lx2_{expect_residual}.sqlite3")
        try:
            cx = coord_mod.ExecutionCoordinator(mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True, store=stx, adapter=adpx, status_path=tmp_path / f"pub_{expect_residual}.json", dossier_root=d_sub)
            cx.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=vx.server_time_ms)
            exec_p2._drive(cx, vx, qx["short_inst"], qx["long_inst"], n=4, dt_ms=50)
            epx = stx.get_latest_episode()
            assert epx is not None
            vx.set_book(qx["long_inst"], bids=[(D(long_bid), D("5"))], asks=[(D("0.0034"), D("5"))], mark_price=D(long_bid))
            base_min = ((epx.m1_entry_at_ms or vx.server_time_ms) // MINUTE) * MINUTE + MINUTE
            adpx.chart_points = [(base_min, D("45400"))]  # < short 45500
            vx.set_server_time(base_min + 5_000)
            m1_tests._step_m1_sync(cx, epx.episode_id, vx.server_time_ms)
            exec_p2._drive(cx, vx, qx["short_inst"], qx["long_inst"], n=4, dt_ms=200)
            ep_mid = stx.get_episode(epx.episode_id)
            assert ep_mid is not None and ep_mid.short_liability_cleared is True
            has_lx = any(c.purpose == "LX" for c in stx.get_commands(epx.episode_id))
            assert has_lx is (not expect_residual)
            if expect_residual:
                pub_doc = json.loads((tmp_path / f"pub_{expect_residual}.json").read_text(encoding="utf-8"))
                assert pub_doc["lifecycle_view"] == "SHORT_LIABILITY_CLEARED"
        finally:
            stx.close()


def test_lifecycle_path2_real_call_125_fee_cap_and_inprocess_m1(tmp_path: Path) -> None:
    dossier_root, _ = _freeze_and_run_loopback_deal(tmp_path, side="call")
    v, q = _setup_real_284895_venue(side="call")
    st = store_mod.ExecutionStore(tmp_path / "exec2.sqlite3")
    try:
        adp = m1_tests._ChartMockAdapter(v)
        orig_fetch = adp.fetch_facts
        from dataclasses import replace as dc_replace
        adp.fetch_facts = lambda *a, **kw: dc_replace(orig_fetch(*a, **kw), account_type="main")  # type: ignore[method-assign]
        adp.get_cancel_on_disconnect = lambda: {"scope": "account", "enabled": False}  # type: ignore[attr-defined]
        coord = coord_mod.ExecutionCoordinator(mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True, store=st, adapter=adp, status_path=tmp_path / "pub2.json", dossier_root=dossier_root)
        coord.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=v.server_time_ms)
        exec_p2._drive(coord, v, q["short_inst"], q["long_inst"], n=4, dt_ms=50)
        ep = st.get_latest_episode()
        assert ep is not None and ep.matched_qty_btc == D("0.1")
        # Real Call long ask 0.0012 * 0.1 * 12.5% fee cap = 0.000015 BTC (NOT 0.00003 BTC)!
        ep_fills = [t for t in st.rebuild_episode_ledger(ep.episode_id)["trades"] if t["purpose"] == "EP"]
        assert len(ep_fills) == 1 and D(ep_fills[0]["fee_btc"]) == D("0.000015")
        assert D(st.rebuild_episode_ledger(ep.episode_id)["entry"]["matched_net_credit_btc"]) == D("0.000435")

        # Exact M1 checkpoint & maturity buffer (t0 + 4s too early -> 0 chart calls; t0 + 5s triggers breach)
        t0_min = ((ep.m1_entry_at_ms or v.server_time_ms) // MINUTE) * MINUTE + MINUTE
        adp.chart_points = [(t0_min, D("49050"))]  # Call breach: > short 49000
        v.set_server_time(t0_min + 4_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, v.server_time_ms)
        assert adp.chart_calls == 0
        v.set_server_time(t0_min + 5_000)
        m1_tests._step_m1_sync(coord, ep.episode_id, v.server_time_ms)
        assert adp.chart_calls == 1
        exec_p2._drive(coord, v, q["short_inst"], q["long_inst"], n=5, dt_ms=200)
        done = st.get_episode(ep.episode_id)
        assert done is not None and done.phase == contracts.LifecyclePhase.CASHFLOW_SETTLED
        assert done.exit_latch_reason == "M1_MECHANICAL"
    finally:
        st.close()


def test_lifecycle_path3_p5_dual_proof_revoke_and_path4_expiry_settlement(tmp_path: Path) -> None:
    # Path 3: Real Put 45500/43500-P + P5 dual-proof REVOKE under whole-responsibility {'C1'}
    v, q = _setup_real_284895_venue(side="put")
    dos3 = tmp_path / "dos3"
    hand_dir = _build_direct_sealed_hand(dos3, dossier_id="D_P5", hand_id="hand_p5", side="put", short_inst=q["short_inst"], long_inst=q["long_inst"], short_strike=45500, long_strike=43500, expiry_ms=LIVE_EXPIRY_MS, decided_at_ms=v.server_time_ms - 500, spot_usd=float(LIVE_SPOT_USD))
    st = store_mod.ExecutionStore(tmp_path / "exec3.sqlite3")
    try:
        coord = coord_mod.ExecutionCoordinator(mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True, store=st, adapter=_mainnet_spm_adapter(v), status_path=tmp_path / "pub3.json", dossier_root=dos3)
        coord.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=v.server_time_ms)
        exec_p2._drive(coord, v, q["short_inst"], q["long_inst"], n=4, dt_ms=50)
        ep = st.get_latest_episode()
        assert ep is not None
        es_ts = ep.m1_entry_at_ms or v.server_time_ms

        def _hold_sse(body: dict[str, Any]) -> Any:
            created = _response_event("response.created", body)
            item = {
                "type": "function_call",
                "id": "fc_h3",
                "call_id": "call_h3",
                "name": instruction.HOLD_FUNCTION,
                "status": "completed",
                "arguments": json.dumps(
                    {
                        "verdict": "REVOKE",
                        "affected_conditions": ["C1"],
                        "key_facts": {"min_buffer_usd": "0", "path_summary": "TEST_SYNTHETIC_NOT_LLM_AUTHORIZATION 放量触及45500", "c_basis": "买流转负 [E_FLOW_24]"},
                        "public_reply": "TEST_SYNTHETIC_NOT_LLM_AUTHORIZATION revoke",
                    },
                    ensure_ascii=False,
                ),
            }
            return [created, _done(item, 0), _response_event("response.completed", body, [item])]

        with _responses_server(_hold_sse) as (ep_url, _):
            # Unverified REVOKE without touch or qualified post-ES evidence -> AI_REVOKE_UNVERIFIED
            r_unver = hold_reviewer.review_active_episode(
                episode=ep,
                hand_dir=hand_dir,
                index_points=[(es_ts + 30_000, 46_800.0)],
                llm_config={"endpoint": ep_url, "api_key": "test-only", "model": "gpt-test", "timeout_s": 5},
                spot_usd=D("46800"),
                clock=lambda: es_ts + 35_000,
            )
            assert r_unver["status"] == "AI_REVOKE_UNVERIFIED"
            r = hold_reviewer.review_active_episode(
                episode=ep,
                hand_dir=hand_dir,
                index_points=[(es_ts + 60_000, 45_500.0)],
                llm_config={"endpoint": ep_url, "api_key": "test-only", "model": "gpt-test", "timeout_s": 5},
                spot_usd=D("45500"),
                qualified_evidence=[{"ref_id": "E_FLOW_24", "channel": "spot_flow", "source": "binance_spot_aggtrades", "asof_ms": es_ts + 60_000, "available_at_ms": es_ts + 61_000, "summary": "cvd=-300"}],
                clock=lambda: es_ts + 65_000,
            )
            assert r["status"] == "AI_REVOKE_AUTHORIZED"
        v.set_server_time(es_ts + 66_000)
        exec_p2._drive(coord, v, q["short_inst"], q["long_inst"], n=12, dt_ms=5_000)
        ep_done = st.get_episode(ep.episode_id)
        assert ep_done is not None and ep_done.phase == contracts.LifecyclePhase.CASHFLOW_SETTLED
        assert ep_done.exit_latch_reason == "AI_REVOKE"
    finally:
        st.close()

    # Path 4: Weekly ITM expiry inverse payout q*min(W, K_s - S_T)/S_T + conditional ITM delivery fee min(0.00015, 0.125*unit_payoff)
    vw, qw = _setup_real_284895_venue(side="put", settlement_period="week", avail_btc=D("0.1"))
    dos4 = tmp_path / "dos4"
    _build_direct_sealed_hand(dos4, dossier_id="D_EXP", hand_id="hand_exp", side="put", short_inst=qw["short_inst"], long_inst=qw["long_inst"], short_strike=45500, long_strike=43500, expiry_ms=LIVE_EXPIRY_MS, decided_at_ms=vw.server_time_ms - 500, spot_usd=float(LIVE_SPOT_USD))
    stw = store_mod.ExecutionStore(tmp_path / "exec4.sqlite3")
    try:
        cw = coord_mod.ExecutionCoordinator(mode="TESTNET", env_tag="tn", subaccount_id="284895", store=stw, adapter=exec_p2.SimExchangeAdapter(vw), status_path=tmp_path / "pub4.json", dossier_root=dos4)
        cw.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=vw.server_time_ms)
        exec_p2._drive(cw, vw, qw["short_inst"], qw["long_inst"], n=4, dt_ms=50)
        epw = stw.get_latest_episode()
        assert epw is not None
        vw.set_server_time(LIVE_EXPIRY_MS + 2_000)
        vw.expire_at_settlement(D("44500"))  # ITM short leg only
        exec_p2._drive(cw, vw, qw["short_inst"], qw["long_inst"], n=2, dt_ms=200)
        oracle = sim.IndependentSettlementOracle(initial_balance_btc=D("0.1"), trades=vw.export_raw_trades(), settlement_price_usd=D("44500"), settlement_period="week")
        assert D(stw.rebuild_episode_ledger(epw.episode_id)["accounting"]["episode_total_realized_pnl_btc"]) == oracle.expected_episode_realized_pnl_btc
        assert D(vw.get_account_summary()["equity"]) == oracle.expected_cash_balance_btc
    finally:
        stw.close()


def test_lifecycle_path5_rescue_abort_restart_and_legacy_035_isolation(tmp_path: Path) -> None:
    # A) EP fills then ES bid collapses -> 20s rescue window -> LONG_ONLY_ABORT + LX (0 naked short)
    v, q = _setup_real_284895_venue(side="put")
    dos_a = tmp_path / "dos_a"
    _build_direct_sealed_hand(dos_a, dossier_id="D_ABT", hand_id="hand_abt", side="put", short_inst=q["short_inst"], long_inst=q["long_inst"], short_strike=45500, long_strike=43500, expiry_ms=LIVE_EXPIRY_MS, decided_at_ms=v.server_time_ms - 500, spot_usd=float(LIVE_SPOT_USD))
    st_a = store_mod.ExecutionStore(tmp_path / "exec_a.sqlite3")
    try:
        adp = _mainnet_spm_adapter(v)
        orig_sub = adp.submit_order
        def _collapse_short_bid(*, instrument_name: str, direction: str, **kw: Any) -> Any:
            r = orig_sub(instrument_name=instrument_name, direction=direction, **kw)
            if instrument_name == q["long_inst"] and direction == "buy":
                v.set_book(q["short_inst"], bids=[(D("0.0010"), D("10"))], asks=[(D("0.0015"), D("10"))], mark_price=D("0.0012"))
            return r
        adp.submit_order = _collapse_short_bid  # type: ignore[method-assign]
        ca = coord_mod.ExecutionCoordinator(mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True, store=st_a, adapter=adp, status_path=tmp_path / "pub_a.json", dossier_root=dos_a)
        ca.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=v.server_time_ms)
        exec_p2._drive(ca, v, q["short_inst"], q["long_inst"], n=4, dt_ms=50)
        v.advance_time(25_000)
        exec_p2._drive(ca, v, q["short_inst"], q["long_inst"], n=4, dt_ms=100)
        ep_a = st_a.get_latest_episode()
        assert ep_a is not None and ep_a.entry_closure_reason == "LONG_ONLY_ABORT:ES_RESCUE_WINDOW_EXPIRED"
        assert not any(c.purpose == "ES" for c in st_a.get_commands(ep_a.episode_id))
    finally:
        st_a.close()

    # B) Restart mid-TP_MANAGED preserves episode + M1 cache without duplicate entry; historical 0.35Δ episode stays anchored
    vx, qx = _setup_real_284895_venue(side="put")
    dos_b = tmp_path / "dos_b"
    _build_direct_sealed_hand(dos_b, dossier_id="D_RST", hand_id="hand_rst", side="put", short_inst=qx["short_inst"], long_inst=qx["long_inst"], short_strike=45500, long_strike=43500, expiry_ms=LIVE_EXPIRY_MS, decided_at_ms=vx.server_time_ms - 500, spot_usd=float(LIVE_SPOT_USD))
    db_b = tmp_path / "exec_b.sqlite3"
    st1 = store_mod.ExecutionStore(db_b)
    try:
        from dataclasses import replace as dc_replace
        adp1 = m1_tests._ChartMockAdapter(vx)
        orig_f1 = adp1.fetch_facts
        adp1.fetch_facts = lambda *a, **kw: dc_replace(orig_f1(*a, **kw), account_type="main")  # type: ignore[method-assign]
        adp1.get_cancel_on_disconnect = lambda: {"scope": "account", "enabled": False}  # type: ignore[attr-defined]
        c1 = coord_mod.ExecutionCoordinator(mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True, store=st1, adapter=adp1, status_path=tmp_path / "pub_b.json", dossier_root=dos_b)
        c1.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=vx.server_time_ms)
        exec_p2._drive(c1, vx, qx["short_inst"], qx["long_inst"], n=4, dt_ms=50)
        ep1 = st1.get_latest_episode()
        assert ep1 is not None and ep1.phase == contracts.LifecyclePhase.TP_MANAGED
        min1 = ((ep1.m1_entry_at_ms or vx.server_time_ms) // MINUTE) * MINUTE + MINUTE
        adp1.chart_points = [(min1, D("47100"))]
        vx.set_server_time(min1 + 5_000)
        m1_tests._step_m1_sync(c1, ep1.episode_id, vx.server_time_ms)
    finally:
        st1.close()

    st2 = store_mod.ExecutionStore(db_b)
    try:
        from dataclasses import replace as dc_replace
        adp2 = m1_tests._ChartMockAdapter(vx)
        orig_f2 = adp2.fetch_facts
        adp2.fetch_facts = lambda *a, **kw: dc_replace(orig_f2(*a, **kw), account_type="main")  # type: ignore[method-assign]
        adp2.get_cancel_on_disconnect = lambda: {"scope": "account", "enabled": False}  # type: ignore[attr-defined]
        adp2.chart_points = [(min1, D("47100"))]
        c2 = coord_mod.ExecutionCoordinator(mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True, store=st2, adapter=adp2, status_path=tmp_path / "pub_b.json", dossier_root=dos_b)
        c2.startup_init(now_ms=vx.server_time_ms + 100)
        exec_p2._drive(c2, vx, qx["short_inst"], qx["long_inst"], n=2, dt_ms=50)
        rows = st2.conn.execute("SELECT COUNT(*) FROM episodes").fetchone()
        assert rows is not None and int(rows[0]) == 1
        ep2 = st2.get_episode(ep1.episode_id)
        assert ep2 is not None and ep2.short_instrument == "BTC-8DEC26-45500-P" and ep2.matched_qty_btc == D("0.1")
    finally:
        st2.close()

    # C) Historical frozen 0.35Δ episode stays anchored to its own 46500/44500-P & legacy EP outlay under 0.24 regime
    v_leg = sim.SimulatedDeribitVenue(initial_time_ms=LIVE_NOW_MS, initial_balance_btc=LIVE_ACCT_AVAIL, spot_usd=LIVE_SPOT_USD, subaccount_id="284895", portfolio_margining_enabled=True, margin_model="segregated_pm")
    steps = ((D("0.005"), D("0.0005")),)
    for inst, strike in (("BTC-8DEC26-46500-P", 46500), ("BTC-8DEC26-44500-P", 44500)):
        v_leg.add_option_instrument(inst, strike_usd=D(strike), option_type="put", expiry_ms=LIVE_EXPIRY_MS, tick_size=D("0.0001"), tick_size_steps=steps, min_trade_amount=D("0.1"))
    v_leg.set_book("BTC-8DEC26-46500-P", bids=[(D("0.0135"), D("20"))], asks=[(D("0.0145"), D("20"))], mark_price=D("0.0140"))
    v_leg.set_book("BTC-8DEC26-44500-P", bids=[(D("0.0049"), D("20"))], asks=[(D("0.0055"), D("20"))], mark_price=D("0.0051"))
    dos_leg = tmp_path / "dos_leg"
    _build_direct_sealed_hand(dos_leg, dossier_id="D_LEG35", hand_id="hand_leg35", side="put", short_inst="BTC-8DEC26-46500-P", long_inst="BTC-8DEC26-44500-P", short_strike=46500, long_strike=44500, expiry_ms=LIVE_EXPIRY_MS, decided_at_ms=v_leg.server_time_ms - 500, spot_usd=float(LIVE_SPOT_USD))
    st_leg = store_mod.ExecutionStore(tmp_path / "exec_leg.sqlite3")
    try:
        c_leg = coord_mod.ExecutionCoordinator(mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True, store=st_leg, adapter=_mainnet_spm_adapter(v_leg), status_path=tmp_path / "pub_leg.json", dossier_root=dos_leg)
        c_leg.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=v_leg.server_time_ms)
        exec_p2._drive(c_leg, v_leg, "BTC-8DEC26-46500-P", "BTC-8DEC26-44500-P", n=4, dt_ms=50)
        ep_leg = st_leg.get_latest_episode()
        assert ep_leg is not None and ep_leg.short_instrument == "BTC-8DEC26-46500-P" and ep_leg.matched_qty_btc == D("0.1")
    finally:
        st_leg.close()


def test_lifecycle_path6_safety_rejections_and_path7_low_iv_tick_fee_physics(tmp_path: Path) -> None:
    cfg = contracts.ExecConfig()
    spec_step = contracts.InstrumentSpec.btc_option("BTC-8DEC26-49000-C", strike_usd="49000", option_type="call", expiry_ms=LIVE_EXPIRY_MS)

    # Path 7: Tick step (0.0001 vs 0.0005), 12.5% fee cap crossover (0.0024), exact 0.00075 TP clamp threshold
    assert contracts.round_tick_up(D("0.00491"), spec_step) == D("0.0050")
    assert contracts.round_tick_up(D("0.00501"), spec_step) == D("0.0055")
    assert contracts.option_trade_fee_btc(D("0.0012"), D("0.1"), spec_step) == D("0.000015")
    assert contracts.option_trade_fee_btc(D("0.0034"), D("0.1"), spec_step) == D("0.000030")
    assert contracts.compute_tp_plan(matched_net_credit_btc=D("0.000075"), short_qty_btc=D("0.1"), short_spec=spec_step).substate == "TP_READY"
    tp_low = contracts.compute_tp_plan(matched_net_credit_btc=D("0.000070"), short_qty_btc=D("0.1"), short_spec=spec_step)
    assert tp_low.substate == "TP_CLAMPED_TO_MIN_TICK" and tp_low.limit_price_btc == D("0.0001")

    # Path 6: Admission rejections (low net credit, EP cap, low avail funds, spot inside short, expired TTL, Reject)
    v, q = _setup_real_284895_venue(side="put")
    dos6 = tmp_path / "dos6"
    _build_direct_sealed_hand(dos6, dossier_id="D_REJ", hand_id="hand_rej", side="put", short_inst=q["short_inst"], long_inst=q["long_inst"], short_strike=45500, long_strike=43500, expiry_ms=LIVE_EXPIRY_MS, decided_at_ms=v.server_time_ms - 500, spot_usd=float(LIVE_SPOT_USD))
    st6 = store_mod.ExecutionStore(tmp_path / "exec6.sqlite3")
    try:
        coord = coord_mod.ExecutionCoordinator(mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True, store=st6, adapter=_mainnet_spm_adapter(v), status_path=tmp_path / "pub6.json", dossier_root=dos6)
        coord.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=v.server_time_ms)
        # 1) Low net credit (< 0.0008 BTC/BTC) blocked before entry
        v.set_book(q["short_inst"], bids=[(D("0.0038"), D("10"))], asks=[(D("0.0042"), D("10"))], mark_price=D("0.0040"))
        assert coord.run_tick(now_ms=v.server_time_ms).get("active_episode_id") is None
        # 2) EP cap exceeded (long_ask 0.0105 > 0.0100) blocked
        v.set_book(q["short_inst"], bids=[(D("0.0250"), D("10"))], asks=[(D("0.0260"), D("10"))], mark_price=D("0.0255"))
        v.set_book(q["long_inst"], bids=[(D("0.0100"), D("10"))], asks=[(D("0.0105"), D("10"))], mark_price=D("0.0102"))
        assert coord.run_tick(now_ms=v.server_time_ms).get("active_episode_id") is None
        # 3) SPOT_NOT_STRICTLY_OUTSIDE_SHORT blocks ADMIT
        v.set_book(q["short_inst"], bids=[(D(q["short_bid"]), D("10"))], asks=[(D(q["short_ask"]), D("10"))], mark_price=D(q["short_mark"]))
        v.set_book(q["long_inst"], bids=[(D(q["long_bid"]), D("10"))], asks=[(D(q["long_ask"]), D("10"))], mark_price=D(q["long_mark"]))
        v.set_spot_usd("45500")
        assert coord.run_tick(now_ms=v.server_time_ms).get("active_episode_id") is None
        # 4) Stale decided_at (> 180s TTL) blocked
        v.set_spot_usd(str(LIVE_SPOT_USD))
        v.advance_time(190_000)
        assert coord.run_tick(now_ms=v.server_time_ms).get("active_episode_id") is None
    finally:
        st6.close()

    # 5) Real low balance (0.0040 < 0.00535 internal PM req) blocked at ADMIT
    v_low, q_low = _setup_real_284895_venue(side="put", avail_btc=D("0.0040"))
    dos_low = tmp_path / "dos_low"
    _build_direct_sealed_hand(dos_low, dossier_id="D_LOW", hand_id="hand_low", side="put", short_inst=q_low["short_inst"], long_inst=q_low["long_inst"], short_strike=45500, long_strike=43500, expiry_ms=LIVE_EXPIRY_MS, decided_at_ms=v_low.server_time_ms - 500, spot_usd=float(LIVE_SPOT_USD))
    st_low = store_mod.ExecutionStore(tmp_path / "exec_low.sqlite3")
    try:
        c_low = coord_mod.ExecutionCoordinator(mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True, store=st_low, adapter=_mainnet_spm_adapter(v_low), status_path=tmp_path / "pub_low.json", dossier_root=dos_low)
        c_low.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=v_low.server_time_ms)
        assert c_low.run_tick(now_ms=v_low.server_time_ms).get("active_episode_id") is None
    finally:
        st_low.close()

    # 6) Reject and Unknown verdicts never open an episode
    for bad_action in ("Reject", "Unknown"):
        dos_n = tmp_path / f"dos_{bad_action}"
        _build_direct_sealed_hand(dos_n, dossier_id=f"D_{bad_action}", hand_id=f"hand_{bad_action.lower()}", side="put", short_inst=q["short_inst"], long_inst=q["long_inst"], short_strike=45500, long_strike=43500, expiry_ms=LIVE_EXPIRY_MS, decided_at_ms=LIVE_NOW_MS - 500, spot_usd=float(LIVE_SPOT_USD), action=bad_action)
        vn, _ = _setup_real_284895_venue(side="put")
        stn = store_mod.ExecutionStore(tmp_path / f"exec_{bad_action}.sqlite3")
        try:
            cn = coord_mod.ExecutionCoordinator(mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True, store=stn, adapter=_mainnet_spm_adapter(vn), status_path=tmp_path / f"pub_{bad_action}.json", dossier_root=dos_n)
            cn.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=vn.server_time_ms)
            assert cn.run_tick(now_ms=vn.server_time_ms).get("active_episode_id") is None
        finally:
            stn.close()

    # 7) NAKED_SHORT_BREACH overrides active episode when unhedged extra short appears
    vk, qk = _setup_real_284895_venue(side="put", avail_btc=D("0.5"))
    dos_k = tmp_path / "dos_k"
    _build_direct_sealed_hand(dos_k, dossier_id="D_NAK", hand_id="hand_nak", side="put", short_inst=qk["short_inst"], long_inst=qk["long_inst"], short_strike=45500, long_strike=43500, expiry_ms=LIVE_EXPIRY_MS, decided_at_ms=vk.server_time_ms - 500, spot_usd=float(LIVE_SPOT_USD))
    stk = store_mod.ExecutionStore(tmp_path / "exec_k.sqlite3")
    try:
        ck = coord_mod.ExecutionCoordinator(mode="TESTNET", env_tag="tn", subaccount_id="sub-tn-1", store=stk, adapter=exec_p2.SimExchangeAdapter(vk), status_path=tmp_path / "pub_k.json", dossier_root=dos_k)
        ck.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=vk.server_time_ms)
        exec_p2._drive(ck, vk, qk["short_inst"], qk["long_inst"], n=4, dt_ms=50)
        epk = stk.get_latest_episode()
        assert epk is not None
        vk.force_external_position(qk["short_inst"], D("-0.2"))
        exec_p2._drive(ck, vk, qk["short_inst"], qk["long_inst"], n=10, dt_ms=5_000)
        epk_after = stk.get_episode(epk.episode_id)
        assert epk_after is not None and epk_after.exit_latch_reason == "NAKED_SHORT_BREACH"
    finally:
        stk.close()


def test_v230_formal_deal_strict_target_identity_no_missing_or_035_leakage(tmp_path: Path) -> None:
    """P0-1..P0-6 + P1-3 adversarial tests: formal new-regime dealing rejects missing-target & legacy 0.35 candidates."""
    slot_ms = 1_796_659_200_000  # 2026-12-07T16:00:00Z
    now_ms = slot_ms + 30_000
    exp_ms = slot_ms + 16 * 3_600_000

    p24 = _make_p0_regime_case(side="put", short_inst="BTC-8DEC26-45500-P", long_inst="BTC-8DEC26-43500-P", short_strike=45_500, long_strike=43_500, expiry_ms=exp_ms, now_ms=now_ms, short_delta_target_abs=0.24)
    p24["case_id"] = "cf_strict_p24"
    c24 = _make_p0_regime_case(side="call", short_inst="BTC-8DEC26-49000-C", long_inst="BTC-8DEC26-51000-C", short_strike=49_000, long_strike=51_000, expiry_ms=exp_ms, now_ms=now_ms, short_delta_target_abs=0.24)
    c24["case_id"] = "cf_strict_c24"
    p35 = _make_p0_regime_case(side="put", short_inst="BTC-8DEC26-46500-P", long_inst="BTC-8DEC26-44500-P", short_strike=46_500, long_strike=44_500, expiry_ms=exp_ms, now_ms=now_ms, short_delta_target_abs=0.35)
    p35["case_id"] = "cf_strict_p35"
    c_missing = _make_p0_regime_case(side="call", short_inst="BTC-8DEC26-49000-C", long_inst="BTC-8DEC26-51000-C", short_strike=49_000, long_strike=51_000, expiry_ms=exp_ms, now_ms=now_ms, short_delta_target_abs=_OMIT)
    c_missing["case_id"] = "cf_strict_cmissing"
    p_missing = _make_p0_regime_case(side="put", short_inst="BTC-8DEC26-45500-P", long_inst="BTC-8DEC26-43500-P", short_strike=45_500, long_strike=43_500, expiry_ms=exp_ms, now_ms=now_ms, short_delta_target_abs=_OMIT)
    p_missing["case_id"] = "cf_strict_pmissing"
    for _c in (p24, c24, p35, c_missing, p_missing):
        _c["build"]["content_sha256"] = evidence_qual.canonical_case_content_sha256(_c)

    # P0-1: Formal archive & foreground qualification reject missing L2.selection and mixed pairs
    assert not market_snap.qualify_archive_single_side(p_missing, side="put", target_expiry_ms=exp_ms, slot_ms=slot_ms, now_ms=now_ms)
    assert not market_snap.qualify_archive_single_side(p35, side="put", target_expiry_ms=exp_ms, slot_ms=slot_ms, now_ms=now_ms)
    assert market_snap.qualify_archive_single_side(p24, side="put", target_expiry_ms=exp_ms, slot_ms=slot_ms, now_ms=now_ms)

    q_mixed = market_snap.qualify_foreground_deal_pair(
        {"put": p24, "call": c_missing}, target_expiry_ms=exp_ms, slot_ms=slot_ms, now_ms=now_ms,
    )
    assert q_mixed["ready"] is False and "call_missing_short_delta_target" in q_mixed["reason_codes"]

    # Historical replay (require_short_delta_target=False) still rejects mixed one-sided target!
    q_hist_mixed = evidence_qual.qualify_deal_case_pair(
        p24, c_missing, target_expiry_ms=exp_ms, slot_ms=slot_ms, now_ms=now_ms, require_short_delta_target=False,
    )
    assert q_hist_mixed["ok"] is False and "pair_short_delta_target_incomplete" in q_hist_mixed["reason_codes"]

    # _extract_source_short_delta_target never fabricates from plan_block when cases omit L2.selection or mix regimes
    assert deal_runner._extract_source_short_delta_target({"cases": [p24, c_missing]}, {"short_delta_target_abs": 0.24}) is None
    assert deal_runner._extract_source_short_delta_target({"cases": [p24, p35]}, {"short_delta_target_abs": 0.24}) is None
    assert deal_runner._extract_source_short_delta_target({"cases": [p24, c24]}, {}) == 0.24

    # P0-2: extract_proven_absent_sides_from_view rejects missing short_delta_target_abs on view discovery
    missing_dt_view = {
        "updated_at_ms": now_ms - 2_000,
        "discovery_status": {"capture_state": "COMPLETE", "upstream_code": None},
        "discovery": {
            "capture_state": "COMPLETE",
            "selected_expiry_ms": exp_ms,
            "captured_ts_ms": now_ms - 2_000,
            "candidates": {"put": {"status": "gap", "expiry_ms": exp_ms}},
        },
        "candidates": [{"side": "put", "status": "gap", "discovery": {}}],
    }
    assert market_snap.extract_proven_absent_sides_from_view(
        missing_dt_view, target_expiry_ms=exp_ms, slot_ms=slot_ms, now_ms=now_ms, expected_short_delta_target_abs=0.24,
    ) == {}

    # Real producer discovery.discover() with genuine single-side gap emits short_delta_target_abs=0.24 & passes absence proof!
    put_only_chain = [
        {**disc_rel._opt(45500, "put", expiry=exp_ms, label="8DEC26"), "delta": -0.24, "delta_observed_at_ms": now_ms - 1_000, "delta_source": "deribit_public_order_book"},
        {**disc_rel._opt(43500, "put", expiry=exp_ms, label="8DEC26"), "delta": -0.10, "delta_observed_at_ms": now_ms - 1_000, "delta_source": "deribit_public_order_book"},
    ]
    real_disc_single = discovery.discover(put_only_chain, 47_265.0, now_ms - 1_000)
    assert real_disc_single["short_delta_target_abs"] == pytest.approx(0.24)
    assert real_disc_single["candidates"]["call"]["status"] == "gap"
    assert real_disc_single["candidates"]["call"]["short_delta_target_abs"] == pytest.approx(0.24)
    real_single_view = {
        "updated_at_ms": now_ms - 1_000,
        "discovery_status": {"capture_state": "COMPLETE", "upstream_code": None},
        "discovery": {**real_disc_single, "capture_state": "COMPLETE"},
        "candidates": [
            {"side": "call", "status": "gap", "discovery": real_disc_single["candidates"]["call"]},
        ],
    }
    proven_real = market_snap.extract_proven_absent_sides_from_view(
        real_single_view, target_expiry_ms=exp_ms, slot_ms=slot_ms, now_ms=now_ms, expected_short_delta_target_abs=0.24,
    )
    assert "call" in proven_real

    # P0-3: _slot_case with sole 0.35 or target-missing case returns None when 0.24 is expected (no len>1 bypass)
    arch_p03 = tmp_path / "arch_p03"
    cdir = arch_p03 / "cases" / "2026-12-07"
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / "16_put_cf_strict_p35.json.gz").write_bytes(gzip.compress(json.dumps(p35).encode("utf-8")))
    (cdir / "16_call_cf_strict_cmissing.json.gz").write_bytes(gzip.compress(json.dumps(c_missing).encode("utf-8")))
    assert selection_mod._slot_case(arch_p03, slot_ms, "put", expected_short_delta_target_abs=0.24) is None
    assert selection_mod._slot_case(arch_p03, slot_ms, "call", expected_short_delta_target_abs=0.24) is None
    # Explicit all-regime historical lookup (expected_short_delta_target_abs=None) still reads historical file
    assert selection_mod._slot_case(arch_p03, slot_ms, "put", expected_short_delta_target_abs=None)["case_id"] == "cf_strict_p35"  # type: ignore[index]

    # P0-4: backfill_slot_cases never shadows valid 0.24 with existing target-missing disk case and rejects missing/0.35 incoming
    arch_p04 = tmp_path / "arch_p04"
    cdir4 = arch_p04 / "cases" / "2026-12-07"
    cdir4.mkdir(parents=True, exist_ok=True)
    (cdir4 / "16_put_cf_strict_pmissing.json.gz").write_bytes(gzip.compress(json.dumps(p_missing).encode("utf-8")))
    bf = archive_mod.backfill_slot_cases(
        arch_p04, {"put": p24, "call": c24}, slot_ms=slot_ms, target_expiry_ms=exp_ms, now_ms=now_ms, input_profile="p0_strict@1",
    )
    assert bf["ok"] is True
    assert {c["case_id"] for c in bf["cases"]} == {"cf_strict_p24", "cf_strict_c24"}
    with pytest.raises(ValueError, match="short_delta_target"):
        archive_mod.backfill_slot_cases(
            arch_p04, {"put": p_missing, "call": c24}, slot_ms=slot_ms, target_expiry_ms=exp_ms, now_ms=now_ms, input_profile="p0_strict@1",
        )

    # P0-5: research_archive.tick rejects 0.35 / target-missing / held_capture views, and missing-target state entry never blocks 0.24 freeze
    arch_p05 = tmp_path / "arch_p05"
    arch_obj = archive_mod.Archive(arch_p05)
    st0 = arch_obj.load_state()
    st0.setdefault("cases", {})["2026-12-07T16|put"] = {"path": "cases/2026-12-07/16_put_missing.json.gz"}
    arch_obj.save_state(st0)

    def _mk_view(dt_val: Any, *, held: bool = False, eligible: bool = True) -> dict[str, Any]:
        return {
            "discovery": {"short_delta_target_abs": dt_val, "capture_state": "COMPLETE"},
            "discovery_status": {"capture_state": "COMPLETE"},
            "candidates": [{
                "side": "put",
                "status": "snapshot",
                "held_capture": held,
                "formal_evidence_eligible": eligible,
                "discovery": {"short_delta_target_abs": dt_val} if dt_val is not None else {},
                "snapshot": {
                    "snapshot_id": "snap_p05",
                    "contract": {
                        "side": "put", "short_instrument": "BTC-8DEC26-45500-P", "long_instrument": "BTC-8DEC26-43500-P",
                        "short_strike_usd": 45500, "long_strike_usd": 43500, "expiry_ms": exp_ms,
                    },
                },
            }],
        }

    class _DummyDeribit:
        min_book_interval_s = 0.0
        def index_price(self) -> float:
            return 47_000.0
        def index_path(self) -> list[Any]:
            return []
        def ticker(self, _name: str) -> dict[str, Any]:
            return {"mark_price": 0.005, "best_bid_price": 0.004, "best_ask_price": 0.006, "mark_iv": 100.0}
        def book_summary(self, **_kw: Any) -> list[dict[str, Any]]:
            return []
        def order_book(self, _name: str) -> dict[str, Any]:
            return {}

    fetched_calls: list[str] = []
    # 0.35, missing target, dict-valued held_capture (real Workbench shape), and ineligible must NOT trigger case fetch/freeze
    for bad_view in (_mk_view(0.35), _mk_view(None), {**_mk_view(0.24), "candidates": [{**_mk_view(0.24)["candidates"][0], "held_capture": {"age_ms": 5000}}]}, _mk_view(0.24, eligible=False)):
        archive_mod.tick(
            arch_obj,
            now_ms=slot_ms + 20 * 60_000,
            view=bad_view,
            fetch_case=lambda sid: (fetched_calls.append(sid) or p24),
            deribit=_DummyDeribit(),  # type: ignore[arg-type]
        )
    assert fetched_calls == []
    # Valid 0.24 view DOES freeze even though prior state["cases"] had a target-missing entry
    archive_mod.tick(
        arch_obj,
        now_ms=slot_ms + 20 * 60_000,
        view=_mk_view(0.24),
        fetch_case=lambda sid: (fetched_calls.append(sid) or p24),
        deribit=_DummyDeribit(),  # type: ignore[arg-type]
    )
    assert fetched_calls == ["snap_p05"]

    # P1-3: data_projection_v23 does NOT fabricate delta_target=0.24 when short_delta_target_abs is absent
    import astra_data_projection_v23 as proj_mod
    from astra_data_engine_v23 import DataEngine
    eng = DataEngine(tmp_path / "de_p13")
    p_pay = {
        "candidate": {"side": "put", "short_instrument": "BTC-8DEC26-45500-P", "long_instrument": "BTC-8DEC26-43500-P", "width_usd": 2000, "quantity_btc": 1.0, "target_hours": 24, "exit_policy": "hold_to_expiry"},
        "metadata": {
            "short": disc_rel._opt(45500, "put", expiry=exp_ms, label="8DEC26"),
            "long": disc_rel._opt(43500, "put", expiry=exp_ms, label="8DEC26"),
        },
        "metadata_received_ts_ms": {"short": now_ms, "long": now_ms},
        "market": {"reference_price_usd": 47000, "reference_source": "deribit_index", "received_ts_ms": now_ms, "leg_received_ts_ms": {"short": now_ms, "long": now_ms}, "short_book": {"instrument_name": "BTC-8DEC26-45500-P", "bid_price": 0.008, "ask_price": 0.009, "mark_price": 0.0085, "timestamp": now_ms - 10, "index_price": 47000}, "long_book": {"instrument_name": "BTC-8DEC26-43500-P", "bid_price": 0.003, "ask_price": 0.004, "mark_price": 0.0035, "timestamp": now_ms - 10, "index_price": 47000}},
        "fee": {"basis": "configured_assumption", "assumption_basis": "public_taker_capped_daily_delivery_zero"},
        "risk": {"input_ts_ms": now_ms, "support_verified": True, "input_row_hash": "a" * 64},
    }
    proj_mod.candidate_manifest(eng, p_pay, {}, {"captured_ts_ms": now_ms, "width_usd": 2000, "quantity_btc": 1.0, "target_hours": 24}, now=now_ms)
    # Missing short_delta_target_abs must NOT register under active delta_target=0.24 scope
    assert eng.read(proj_mod.DISCOVERY, now_ms=now_ms, usage="health", scope={"asset": "BTC", "target_hours": 24, "width_usd": 2000, "quantity_btc": 1, "delta_target": 0.24, "delta_max": 0.5})["usage_decision"]["can_use"] is False
    assert eng.read(proj_mod.DISCOVERY, now_ms=now_ms, usage="health", scope={"asset": "BTC", "target_hours": 24, "width_usd": 2000, "quantity_btc": 1, "delta_target": None, "delta_max": 0.5})["usage_decision"]["can_use"] is True

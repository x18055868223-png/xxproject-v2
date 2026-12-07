"""V2.2.8 financial parameter calibration, P0/P1 defect closures, and zero-fill observability tests."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from typing import Any

import pytest

from tools import astra_exec_contracts_v1 as contracts
from tools import astra_exec_policy_v1 as policy
from tools import astra_exec_store_v1 as store_mod
from tools import astra_execution_coordinator_v1 as coord_mod
from tools import astra_hold_reviewer_v1 as hold_reviewer
from tools import astra_player_condition_v1 as player_condition
from tools import astra_workbench_v20 as wb_mod
from tests import exec_sim_oracle as sim
from tests import test_astra_exec_p2_integration as exec_p2
from tests import test_p5_exec_unified_joint as joint
from tests import test_v22_inprocess_m1 as m1_tests
from tests.test_v22_direct_admission import _build_direct_sealed_hand


D = contracts.D
ZERO = contracts.ZERO
MINUTE = 60_000
ROOT = Path(__file__).resolve().parents[1]
EXEC_JS_PATH = ROOT / "deploy" / "astra_workbench_v3" / "execution.js"

# Sanitized real Dec 7 ep_32ca6ccabc34 JSONL evidence excerpt (ADMIT_OK + ENTRY wait + ABORTED_ZERO_FILL)
DEC07_EVIDENCE_RECORDS: list[dict[str, Any]] = [
    {
        "schema": "astra_exec_critical_evidence@1.0.0",
        "event_type": "ADMIT_OK",
        "episode_id": "ep_32ca6ccabc34",
        "hand_id": "hand_d52ba0e399c0cbe9391a4bd5",
        "dossier_id": "Deribit_BTC_20261207T080000Z",
        "env": "live",
        "mode": "LIVE",
        "subaccount_id": "284895",
        "recorded_at_ms": 1796572946573,
        "detail": {
            "c_decision_ref_btc": "0.0069",
            "candidate_min_cash_btc": "0.00570336",
            "decided_at_ms": 1796572945927,
            "entry_spot_usd": "46378.37",
            "long_instrument": "BTC-7DEC26-43500-P",
            "short_instrument": "BTC-7DEC26-45500-P",
            "side": "put",
            "target_qty_btc": "0.1",
        },
        "venue_snapshot": {
            "account": {"available_funds_btc": "0.00604875", "balance_btc": "0.00604875", "spot_usd": "46378.37"},
            "books": {
                "long": {
                    "instrument_name": "BTC-7DEC26-43500-P",
                    "ask_price": "0.006",
                    "ask_amount": "16.5",
                    "asks": [["0.006", "16.5"], ["0.0065", "32"]],
                    "bid_price": "0.005",
                    "bid_amount": "32.5",
                    "bids": [["0.005", "32.5"]],
                    "fetched_at_ms": 1796572946572,
                    "timestamp_ms": 1796572946038,
                    "status": "OK",
                },
                "short": {
                    "instrument_name": "BTC-7DEC26-45500-P",
                    "ask_price": "0.0155",
                    "ask_amount": "15.8",
                    "asks": [["0.0155", "15.8"]],
                    "bid_price": "0.0145",
                    "bid_amount": "20.8",
                    "bids": [["0.0145", "20.8"]],
                    "fetched_at_ms": 1796572946538,
                    "timestamp_ms": 1796572946038,
                    "status": "OK",
                },
            },
        },
    },
    {
        "schema": "astra_exec_critical_evidence@1.0.0",
        "event_type": "EPISODE_MILESTONE",
        "episode_id": "ep_32ca6ccabc34",
        "hand_id": "hand_d52ba0e399c0cbe9391a4bd5",
        "dossier_id": "Deribit_BTC_20261207T080000Z",
        "env": "live",
        "mode": "LIVE",
        "subaccount_id": "284895",
        "recorded_at_ms": 1796572946595,
        "detail": {
            "alerts": [],
            "changes": {"short_liability_cleared": True},
            "phase_after": "ENTRY",
            "phase_before": "ENTRY",
            "step_notes": ["EP_WAIT_PRICE_WITHIN_CAP"],
        },
        "venue_snapshot": {
            "books": {
                "long": {
                    "instrument_name": "BTC-7DEC26-43500-P",
                    "ask_price": "0.006",
                    "ask_amount": "16.5",
                    "asks": [["0.006", "16.5"], ["0.0065", "32"]],
                    "bid_price": "0.005",
                    "bid_amount": "32.5",
                    "bids": [["0.005", "32.5"]],
                    "fetched_at_ms": 1796572946572,
                    "timestamp_ms": 1796572946038,
                    "status": "OK",
                },
                "short": {
                    "instrument_name": "BTC-7DEC26-45500-P",
                    "ask_price": "0.0155",
                    "ask_amount": "15.8",
                    "asks": [["0.0155", "15.8"]],
                    "bid_price": "0.0145",
                    "bid_amount": "20.8",
                    "bids": [["0.0145", "20.8"]],
                    "fetched_at_ms": 1796572946538,
                    "timestamp_ms": 1796572946038,
                    "status": "OK",
                },
            },
        },
    },
    {
        "schema": "astra_exec_critical_evidence@1.0.0",
        "event_type": "EPISODE_MILESTONE",
        "episode_id": "ep_32ca6ccabc34",
        "hand_id": "hand_d52ba0e399c0cbe9391a4bd5",
        "dossier_id": "Deribit_BTC_20261207T080000Z",
        "env": "live",
        "mode": "LIVE",
        "subaccount_id": "284895",
        "recorded_at_ms": 1796573007098,
        "detail": {
            "alerts": [],
            "changes": {
                "cashflow_settled": "ABORTED_ZERO_FILL",
                "entry_closed": "ABORTED_ZERO_FILL:ENTRY_WINDOW_EXPIRED",
                "entry_halted": "ENTRY_WINDOW_EXPIRED",
            },
            "entry_closure_reason": "ABORTED_ZERO_FILL:ENTRY_WINDOW_EXPIRED",
            "entry_halt_reason": "ENTRY_WINDOW_EXPIRED",
            "phase_after": "CASHFLOW_SETTLED",
            "phase_before": "ENTRY",
            "step_notes": [],
            "terminal_outcome": "ABORTED_ZERO_FILL",
        },
        "venue_snapshot": {
            "books": {
                "long": {
                    "instrument_name": "BTC-7DEC26-43500-P",
                    "ask_price": "0.006",
                    "ask_amount": "33.8",
                    "asks": [["0.006", "33.8"]],
                    "bid_price": "0.005",
                    "bid_amount": "22.4",
                    "bids": [["0.005", "22.4"]],
                    "fetched_at_ms": 1796573007097,
                    "timestamp_ms": 1796573005884,
                    "status": "OK",
                },
                "short": {
                    "instrument_name": "BTC-7DEC26-45500-P",
                    "ask_price": "0.015",
                    "ask_amount": "28.7",
                    "asks": [["0.015", "28.7"]],
                    "bid_price": "0.0135",
                    "bid_amount": "27.2",
                    "bids": [["0.0135", "27.2"]],
                    "fetched_at_ms": 1796573007066,
                    "timestamp_ms": 1796573006772,
                    "status": "OK",
                },
            },
        },
    },
]


def _dec07_specs(expiry_ms: int) -> tuple[contracts.InstrumentSpec, contracts.InstrumentSpec]:
    steps = (contracts.TickStep(above_price=D("0.005"), tick_size=D("0.0005")),)
    short_spec = contracts.InstrumentSpec(
        instrument_name="BTC-7DEC26-45500-P",
        kind="option",
        settlement_period="day",
        strike_usd=D("45500"),
        option_type="put",
        expiry_ms=expiry_ms,
        tick_size=D("0.0001"),
        tick_size_steps=steps,
        min_trade_amount=D("0.1"),
        maker_commission=D("0.0003"),
        taker_commission=D("0.0003"),
    )
    long_spec = contracts.InstrumentSpec(
        instrument_name="BTC-7DEC26-43500-P",
        kind="option",
        settlement_period="day",
        strike_usd=D("43500"),
        option_type="put",
        expiry_ms=expiry_ms,
        tick_size=D("0.0001"),
        tick_size_steps=steps,
        min_trade_amount=D("0.1"),
        maker_commission=D("0.0003"),
        taker_commission=D("0.0003"),
    )
    return short_spec, long_spec


def _dec07_facts(
    *,
    t_now: int,
    expiry_ms: int,
    long_ask: str = "0.0060",
    short_bid: str = "0.0145",
    avail_btc: str = "0.00604875",
    balance_btc: str | None = None,
    mm_btc: str = "0",
) -> contracts.ExchangeFacts:
    short_spec, long_spec = _dec07_specs(expiry_ms)
    bal = D(balance_btc if balance_btc is not None else avail_btc)
    return contracts.ExchangeFacts(
        asof_ms=t_now,
        server_time_ms=t_now,
        spot_usd=D("46378.37"),
        equity_btc=bal,
        available_funds_btc=D(avail_btc),
        initial_margin_btc=ZERO,
        maintenance_margin_btc=D(mm_btc),
        positions=(),
        open_orders=(),
        open_orders_complete=True,
        history_complete=True,
        recent_orders_by_label={},
        recent_trades=(),
        tx_logs=(),
        tx_logs_complete=True,
        short_book=contracts.BookQuote(
            instrument_name=short_spec.instrument_name,
            bid_price=D(short_bid),
            bid_amount=D("20.8"),
            ask_price=D("0.0155"),
            ask_amount=D("15.8"),
            mark_price=D("0.0149"),
            min_price=D("0.0001"),
            max_price=D("0.0615"),
            timestamp_ms=t_now,
            status=contracts.BookStatus.OK,
            fetched_at_ms=t_now,
            bids=((D(short_bid), D("20.8")),),
            asks=((D("0.0155"), D("15.8")),),
        ),
        long_book=contracts.BookQuote(
            instrument_name=long_spec.instrument_name,
            bid_price=D("0.0050"),
            bid_amount=D("32.5"),
            ask_price=D(long_ask),
            ask_amount=D("16.5"),
            mark_price=D("0.0057"),
            min_price=D("0.0001"),
            max_price=D("0.0455"),
            timestamp_ms=t_now,
            status=contracts.BookStatus.OK,
            fetched_at_ms=t_now,
            bids=((D("0.0050"), D("32.5")),),
            asks=((D(long_ask), D("16.5")),),
        ),
        short_spec=short_spec,
        long_spec=long_spec,
        portfolio_margining_enabled=True,
        margin_model="segregated_pm",
        balance_btc=bal,
    )


def _mainnet_spm_adapter(v: sim.SimulatedDeribitVenue) -> exec_p2.SimExchangeAdapter:
    adp = exec_p2.SimExchangeAdapter(v)
    orig_fetch = adp.fetch_facts
    adp.fetch_facts = lambda *a, **kw: replace(orig_fetch(*a, **kw), account_type="main")  # type: ignore[method-assign]
    adp.get_cancel_on_disconnect = lambda: {"scope": "account", "enabled": False}  # type: ignore[attr-defined]
    return adp


def _node_eval_js(script: str, payload: dict[str, Any]) -> Any:
    res = subprocess.run(
        ["node", "--input-type=module", "-e", script, EXEC_JS_PATH.as_uri(), json.dumps(payload, ensure_ascii=False)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if res.returncode != 0:
        raise AssertionError(f"node exited {res.returncode}: {res.stderr}\nstdout={res.stdout}")
    return json.loads(res.stdout.strip())


# =====================================================================
# (A) & (B) Parameter calibration (0.0100) + reachability + safety bounds
# =====================================================================
def test_v228_ep_zero_rec_calibration_and_safety_boundaries(tmp_path: Path) -> None:
    cfg = contracts.ExecConfig()
    assert cfg.max_zero_rec_ep_unit_btc == D("0.0100")
    t_now = 1_796_572_946_595
    expiry_ms = t_now + 8 * 3_600_000
    base_ep = contracts.EpisodeState(
        episode_id="ep_dec07",
        env="live",
        subaccount_id="284895",
        dossier_id="Deribit_BTC_20261207T080000Z",
        hand_id="hand_d52ba0e399c0cbe9391a4bd5",
        p5_episode_id="p5_dec07",
        side="put",
        short_instrument="BTC-7DEC26-45500-P",
        long_instrument="BTC-7DEC26-43500-P",
        short_strike_usd=D("45500"),
        long_strike_usd=D("43500"),
        expiry_ms=expiry_ms,
        contract_hash="ch_dec07",
        phase=contracts.LifecyclePhase.ENTRY,
        created_at_ms=t_now - 20,
        decided_at_ms=t_now - 646,
        entry_spot_usd=D("46378.37"),
    )
    assert base_ep.max_zero_rec_ep_outlay_btc == D("0.0010")
    auth = contracts.CapitalAuthorization(
        entry_armed=True, budget_cap_btc=ZERO, max_qty_btc=D("0.1"), auth_epoch=7, updated_at_ms=t_now,
    )
    facts_0060 = _dec07_facts(t_now=t_now, expiry_ms=expiry_ms, long_ask="0.0060", short_bid="0.0145")

    # Legacy frozen episode (0.0006 outlay) remains blocked EVEN under new ExecConfig(0.0100)!
    ep_legacy = replace(base_ep, max_zero_rec_ep_outlay_btc=D("0.0006"))
    res_leg = policy.evaluate_step(
        ep_legacy, auth, (), (), facts_0060, t_now, cfg, apply_fixed_candidate_min_cash=False,
    )
    assert res_leg.actions == ()
    assert "EP_WAIT_PRICE_WITHIN_CAP" in res_leg.notes
    assert res_leg.entry_wait_diag is not None
    assert res_leg.entry_wait_diag["allowed_value_btc"] == "0.0055"
    assert res_leg.entry_wait_diag["market_value_btc"] == "0.006"
    assert res_leg.entry_wait_diag["binding_constraint"] == "zero_rec_ep_cap"

    # New episode (0.0010 outlay) unlocks Dec 7 EP at ask=0.0060
    res_new = policy.evaluate_step(
        base_ep, auth, (), (), facts_0060, t_now, cfg, apply_fixed_candidate_min_cash=False,
    )
    assert len(res_new.actions) == 1
    assert res_new.actions[0].purpose == "EP" and res_new.actions[0].limit_price == D("0.0060")

    # Safety 1: Ask = 0.0100 (0.00103000 incl fee > 0.00100000) is STILL blocked!
    facts_0100 = _dec07_facts(
        t_now=t_now, expiry_ms=expiry_ms, long_ask="0.0100", short_bid="0.0250",
        avail_btc="0.0200", balance_btc="0.0200",
    )
    res_hi = policy.evaluate_step(
        base_ep, auth, (), (), facts_0100, t_now, cfg, apply_fixed_candidate_min_cash=False,
    )
    assert res_hi.actions == () and "EP_WAIT_PRICE_WITHIN_CAP" in res_hi.notes
    assert res_hi.entry_wait_diag is not None and res_hi.entry_wait_diag["allowed_value_btc"] == "0.0095"

    # Safety 2: Low net credit (< 0.0008 BTC/BTC) is STILL blocked with binding_constraint=min_net_credit_floor!
    facts_low_cred = _dec07_facts(t_now=t_now, expiry_ms=expiry_ms, long_ask="0.0060", short_bid="0.0065")
    res_cred = policy.evaluate_step(
        base_ep, auth, (), (), facts_low_cred, t_now, cfg, apply_fixed_candidate_min_cash=False,
    )
    assert res_cred.actions == () and "EP_WAIT_PRICE_WITHIN_CAP" in res_cred.notes
    assert res_cred.entry_wait_diag is not None and res_cred.entry_wait_diag["binding_constraint"] == "min_net_credit_floor"

    # Safety 3: Underfunded & MM<2.5x STILL blocked
    facts_low_funds = _dec07_facts(t_now=t_now, expiry_ms=expiry_ms, avail_btc="0.0020", balance_btc="0.0020")
    res_low_f = policy.evaluate_step(
        base_ep, auth, (), (), facts_low_funds, t_now, cfg, apply_fixed_candidate_min_cash=False,
    )
    assert res_low_f.actions == () and any("AVAILABLE_FUNDS_BELOW" in n or "BALANCE_BELOW" in n for n in res_low_f.notes)

    facts_mm = _dec07_facts(t_now=t_now, expiry_ms=expiry_ms, avail_btc="0.00604875", balance_btc="0.00604875", mm_btc="0.0030")
    res_mm = policy.evaluate_step(
        base_ep, auth, (), (), facts_mm, t_now, cfg, apply_fixed_candidate_min_cash=False,
    )
    assert res_mm.actions == () and "EP_WAIT_MARGIN_BUFFER_BELOW_MINIMUM" in res_mm.notes

    # Safety 4: Historical SQLite row with '0.0006' is never mutated when opened under V2.2.8 store
    db_hist = tmp_path / "hist.sqlite3"
    st = store_mod.ExecutionStore(db_hist)
    try:
        st.create_episode(ep_legacy)
    finally:
        st.close()
    st2 = store_mod.ExecutionStore(db_hist)
    try:
        got = st2.get_episode(ep_legacy.episode_id)
        assert got is not None and got.max_zero_rec_ep_outlay_btc == D("0.0006")
    finally:
        st2.close()


def test_v228_dec07_full_lifecycle_and_ep_only_rescue_abort(tmp_path: Path) -> None:
    # Full simulated lifecycle: Dec 7 Put at 0.0060 fills EP -> ES -> TP -> SETTLED, plus EP-fill/ES-fail -> LX
    t_init = 1_796_572_946_500
    v = sim.SimulatedDeribitVenue(
        initial_time_ms=t_init,
        initial_balance_btc="0.00604875",
        spot_usd="46378.37",
        subaccount_id="284895",
        portfolio_margining_enabled=True,
        margin_model="segregated_pm",
    )
    exp_ms = v.server_time_ms + 8 * 3_600_000
    tick_steps = ((D("0.005"), D("0.0005")),)
    v.add_option_instrument(
        "BTC-7DEC26-45500-P", strike_usd=D("45500"), option_type="put", expiry_ms=exp_ms,
        tick_size=D("0.0001"), tick_size_steps=tick_steps, min_trade_amount=D("0.1"),
    )
    v.add_option_instrument(
        "BTC-7DEC26-43500-P", strike_usd=D("43500"), option_type="put", expiry_ms=exp_ms,
        tick_size=D("0.0001"), tick_size_steps=tick_steps, min_trade_amount=D("0.1"),
    )
    v.set_book("BTC-7DEC26-43500-P", bids=[(D("0.0050"), D("32.5"))], asks=[(D("0.0060"), D("16.5"))], mark_price=D("0.0057"))
    v.set_book("BTC-7DEC26-45500-P", bids=[(D("0.0145"), D("20.8"))], asks=[(D("0.0155"), D("15.8"))], mark_price=D("0.0149"))

    dos_root = tmp_path / "dos"
    _build_direct_sealed_hand(
        dos_root, dossier_id="Deribit_BTC_DEC07", hand_id="hand_dec07", side="put",
        short_inst="BTC-7DEC26-45500-P", long_inst="BTC-7DEC26-43500-P",
        short_strike=45_500, long_strike=43_500, expiry_ms=exp_ms,
        decided_at_ms=v.server_time_ms - 646, spot_usd=46_378.37,
    )
    st = store_mod.ExecutionStore(tmp_path / "exec.sqlite3")
    try:
        adp = _mainnet_spm_adapter(v)
        coord = coord_mod.ExecutionCoordinator(
            mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True,
            store=st, adapter=adp, status_path=tmp_path / "pub.json", dossier_root=dos_root,
        )
        coord.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=v.server_time_ms)
        exec_p2._drive(coord, v, "BTC-7DEC26-45500-P", "BTC-7DEC26-43500-P", n=4, dt_ms=50)
        ep = st.get_latest_episode()
        assert ep is not None and ep.matched_qty_btc == D("0.1") and ep.phase == contracts.LifecyclePhase.TP_MANAGED
        # Fill resting TP buyback
        v.set_book("BTC-7DEC26-45500-P", bids=[(D("0.0005"), D("5"))], asks=[(D("0.0010"), D("5"))], mark_price=D("0.0008"))
        v.advance_time(500)
        coord.run_tick(now_ms=v.server_time_ms)
        v.advance_time(1_000)
        v.set_server_time(exp_ms + 3_000)
        v.expire_at_settlement(D("48000"))
        coord.run_tick(now_ms=v.server_time_ms)
        ep_done = st.get_episode(ep.episode_id)
        assert ep_done is not None and ep_done.cashflow_settled is True
    finally:
        st.close()

    # Safety: EP fills, ES fails past 20s rescue window -> LONG_ONLY_ABORT + LX, zero naked short
    v2 = sim.SimulatedDeribitVenue(
        initial_time_ms=1_796_572_946_500,
        initial_balance_btc="0.00604875",
        spot_usd="46378.37",
        subaccount_id="284895",
        portfolio_margining_enabled=True,
        margin_model="segregated_pm",
    )
    exp2 = v2.server_time_ms + 8 * 3_600_000
    v2.add_option_instrument(
        "BTC-7DEC26-45500-P", strike_usd=D("45500"), option_type="put", expiry_ms=exp2,
        tick_size=D("0.0001"), tick_size_steps=tick_steps, min_trade_amount=D("0.1"),
    )
    v2.add_option_instrument(
        "BTC-7DEC26-43500-P", strike_usd=D("43500"), option_type="put", expiry_ms=exp2,
        tick_size=D("0.0001"), tick_size_steps=tick_steps, min_trade_amount=D("0.1"),
    )
    v2.set_book("BTC-7DEC26-43500-P", bids=[(D("0.0050"), D("10"))], asks=[(D("0.0060"), D("10"))], mark_price=D("0.0057"))
    # Short bid present at admission, then drops below ES floor after EP fills!
    v2.set_book("BTC-7DEC26-45500-P", bids=[(D("0.0145"), D("10"))], asks=[(D("0.0155"), D("10"))], mark_price=D("0.0149"))
    dos2 = tmp_path / "dos2"
    _build_direct_sealed_hand(
        dos2, dossier_id="Deribit_BTC_DEC07B", hand_id="hand_dec07b", side="put",
        short_inst="BTC-7DEC26-45500-P", long_inst="BTC-7DEC26-43500-P",
        short_strike=45_500, long_strike=43_500, expiry_ms=exp2,
        decided_at_ms=v2.server_time_ms - 646, spot_usd=46_378.37,
    )
    st_b = store_mod.ExecutionStore(tmp_path / "exec_b.sqlite3")
    try:
        adp2 = _mainnet_spm_adapter(v2)
        orig_submit = adp2.submit_order

        def _drop_es_before_ep(*, instrument_name: str, direction: str, **kw: Any) -> Any:
            res = orig_submit(instrument_name=instrument_name, direction=direction, **kw)
            if instrument_name == "BTC-7DEC26-43500-P" and direction == "buy":
                v2.set_book("BTC-7DEC26-45500-P", bids=[(D("0.0010"), D("10"))], asks=[(D("0.0020"), D("10"))], mark_price=D("0.0015"))
            return res

        adp2.submit_order = _drop_es_before_ep  # type: ignore[method-assign]
        c2 = coord_mod.ExecutionCoordinator(
            mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True,
            store=st_b, adapter=adp2, status_path=tmp_path / "pub2.json", dossier_root=dos2,
        )
        c2.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=v2.server_time_ms)
        exec_p2._drive(c2, v2, "BTC-7DEC26-45500-P", "BTC-7DEC26-43500-P", n=4, dt_ms=50)
        v2.advance_time(25_000)
        exec_p2._drive(c2, v2, "BTC-7DEC26-45500-P", "BTC-7DEC26-43500-P", n=4, dt_ms=100)
        ep_b = st_b.get_latest_episode()
        assert ep_b is not None
        assert ep_b.entry_closure_reason == "LONG_ONLY_ABORT:ES_RESCUE_WINDOW_EXPIRED"
        assert any(c.purpose == "LX" for c in st_b.get_commands(ep_b.episode_id))
        assert not any(c.purpose == "ES" for c in st_b.get_commands(ep_b.episode_id))
        # Operator disarm still survives restart
        c2.handle_capital_policy({"entry_armed": False, "operator": "op"}, now_ms=v2.server_time_ms + 100, run_tick_after=False)
        c2.startup_init(initial_entry_armed=True, now_ms=v2.server_time_ms + 200)
        assert st_b.get_capital_auth().entry_armed is False
    finally:
        st_b.close()


# =====================================================================
# (C) P0: Retired budget_cap_btc residual gate eliminated
# =====================================================================
def test_v228_retired_budget_cap_never_blocks_or_auto_disarms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    v = sim.SimulatedDeribitVenue(
        initial_time_ms=1_796_572_946_500,
        initial_balance_btc="0.00604875",
        spot_usd="46378.37",
        portfolio_margining_enabled=True,
        margin_model="segregated_pm",
    )
    st = store_mod.ExecutionStore(tmp_path / "cap.sqlite3")
    try:
        st.set_capital_policy(entry_armed=True, budget_cap_btc=D("0.004"), max_qty_btc=D("0.1"), operator="ops", note="legacy", now_ms=v.server_time_ms)
        coord = coord_mod.ExecutionCoordinator(
            mode="TESTNET", env_tag="tn", subaccount_id="sub-tn-1",
            store=st, adapter=exec_p2.SimExchangeAdapter(v), status_path=tmp_path / "pub.json",
        )
        # Startup with budget_cap > avail (0.010 > 0.00604875) does NOT disarm or error or bump epoch
        coord.startup_init(initial_entry_armed=True, initial_budget_cap_btc=D("0.010"), initial_max_qty_btc=D("0.1"), now_ms=v.server_time_ms + 10)
        assert st.get_capital_auth().entry_armed is True and coord._last_error is None

        # Runtime capital policy with budget_cap > avail succeeds (avail > 0)
        res = coord.handle_capital_policy(
            {"entry_armed": True, "budget_cap_btc": "0.008", "max_qty_btc": "0.1", "operator": "op"},
            now_ms=v.server_time_ms + 20, run_tick_after=False,
        )
        assert res["entry_armed"] is True and res["budget_gate_enabled"] is False

        # Empty subaccount STILL fails closed
        v.cash_balance_btc = ZERO
        with pytest.raises(ValueError, match="subaccount_funds_empty"):
            coord.handle_capital_policy(
                {"entry_armed": True, "budget_cap_btc": "0.008", "max_qty_btc": "0.1", "reset_grant_baseline": True, "operator": "op"},
                now_ms=v.server_time_ms + 30, run_tick_after=False,
            )
    finally:
        st.close()

    monkeypatch.setenv("ASTRA_EXEC_BUDGET_CAP_BTC", "0.004")
    monkeypatch.setenv("ASTRA_EXEC_ENTRY_ARMED", "1")
    rc = coord_mod.main([
        "--mode", "SHADOW_ONLY",
        "--db", str(tmp_path / "cli_cap.sqlite3"),
        "--status-path", str(tmp_path / "cli_cap.json"),
        "--once",
    ])
    assert rc == 0


# =====================================================================
# (D) P0: Admin UNKNOWN command resolution requires real venue proof & AND->OR time guard
# =====================================================================
def test_v228_admin_unknown_resolution_requires_venue_proof_and_strict_age(tmp_path: Path) -> None:
    db_path = tmp_path / "unk.sqlite3"
    v_setup = exec_p2._setup_venue()
    t0 = v_setup.server_time_ms
    exp_ms = t0 + 8 * 3_600_000
    st = store_mod.ExecutionStore(db_path)
    try:
        ep = contracts.EpisodeState(
            episode_id="ep_u", env="tn", subaccount_id="sub-tn-1", dossier_id="d_u", hand_id="h_u",
            p5_episode_id="p5_u", side="put", short_instrument="BTC-25NOV26-62000-P", long_instrument="BTC-25NOV26-60000-P",
            short_strike_usd=D("62000"), long_strike_usd=D("60000"), expiry_ms=exp_ms, contract_hash="ch_u",
            phase=contracts.LifecyclePhase.ENTRY, created_at_ms=t0, target_qty_btc=D("0.1"), auth_epoch=1,
        )
        st.create_episode(ep)
        st.create_command_intent(
            contracts.ExecCommand(
                cmd_id="cmd_u", episode_id="ep_u", purpose="EP", label="astra_tn_ep_u_EP_1",
                instrument_name=ep.long_instrument, direction="buy", amount=D("0.1"), limit_price=D("0.0050"),
                time_in_force="IOC", reduce_only=False, post_only=False, reject_post_only=False,
                valid_until_ms=t0 + 10_000, created_at_ms=t0, status=contracts.CommandStatus.PREPARED_UNKNOWN, updated_at_ms=t0,
            ),
            now_ms=t0,
        )

        # 1) Blind store call without venue_proof fails closed
        with pytest.raises(ValueError, match="venue_terminal_proof_required"):
            st.resolve_stale_unknown_command_admin_only(
                "cmd_u", target_status=contracts.CommandStatus.EXPIRED_UNFILLED,
                operator="ops", evidence_note="blind_trust", now_ms=t0 + 2_000_000,
            )

        def _valid_neg_proof(now_ref: int) -> dict[str, Any]:
            return {
                "proof_mode": "NEGATIVE_ABSENCE_PAST_HOT_CACHE",
                "source": "sim_venue",
                "verified_at_ms": now_ref,
                "server_time_ms": now_ref,
                "open_orders_complete": True,
                "open_match_count": 0,
                "inst_history_recent_complete": True,
                "inst_history_archive_complete": True,
                "matched_order_count": 0,
                "trades_complete": True,
                "matched_trade_count": 0,
                "positions_complete": True,
                "position_reconciled": True,
                "tx_logs_complete": True,
                "endpoint_contradiction": False,
                "duplicate_label_conflict": False,
            }

        # 2) Young IOC order (age=20s < 25m even though now > valid_until+5s) MUST FAIL!
        with pytest.raises(ValueError, match="unknown_command_not_stale_enough"):
            st.resolve_stale_unknown_command_admin_only(
                "cmd_u", target_status=contracts.CommandStatus.EXPIRED_UNFILLED,
                operator="ops", evidence_note="too_young", now_ms=t0 + 20_000,
                venue_proof=_valid_neg_proof(t0 + 20_000),
            )

        # 3) min_age_ms < 1_500_000 MUST FAIL!
        with pytest.raises(ValueError, match="min_age_ms_below_hot_cache_limit"):
            st.resolve_stale_unknown_command_admin_only(
                "cmd_u", target_status=contracts.CommandStatus.EXPIRED_UNFILLED,
                operator="ops", evidence_note="short_min_age", now_ms=t0 + 20_000,
                min_age_ms=10_000, venue_proof=_valid_neg_proof(t0 + 20_000),
            )

        # 4) Incomplete archive proof MUST FAIL!
        bad_proof = _valid_neg_proof(t0 + 2_000_000)
        bad_proof["inst_history_archive_complete"] = False
        with pytest.raises(ValueError, match="inst_history_archive_incomplete"):
            st.resolve_stale_unknown_command_admin_only(
                "cmd_u", target_status=contracts.CommandStatus.EXPIRED_UNFILLED,
                operator="ops", evidence_note="partial", now_ms=t0 + 2_000_000, venue_proof=bad_proof,
            )

        # 5) Concurrent second writer store is blocked by .writer.lock
        with pytest.raises(store_mod.WriterLockError):
            store_mod.ExecutionStore(db_path)
    finally:
        st.close()

    # 6) CLI without private credentials fails closed and leaves command UNKNOWN
    with pytest.raises((ValueError, coord_mod.EnvironmentGuardError)):
        coord_mod.main([
            "--db", str(db_path),
            "--status-path", str(tmp_path / "adm_s.json"),
            "--admin-resolve-unknown-cmd", "cmd_u",
            "--operator", "ops",
            "--evidence-note", "no_creds",
        ])

    # 7) Live venue verification via verify_and_resolve_stale_unknown_command: blocks if open on venue, succeeds if absent
    v = exec_p2._setup_venue()
    v.set_server_time(t0 + 2_000_000)
    adp = exec_p2.SimExchangeAdapter(v)
    st_r = store_mod.ExecutionStore(db_path)
    try:
        # Place a conflicting position -> fails closed
        v._positions["BTC-25NOV26-60000-P"] = sim._MutablePosition("BTC-25NOV26-60000-P", "option", D("0.1"), D("0.0050"))
        with pytest.raises(ValueError, match="venue_position_mismatch"):
            coord_mod.verify_and_resolve_stale_unknown_command(
                st_r, adp, "cmd_u", target_status=contracts.CommandStatus.EXPIRED_UNFILLED,
                operator="ops", evidence_note="venue_verified", status_path=tmp_path / "adm_s.json", now_ms=v.server_time_ms,
            )
        assert st_r.get_commands("ep_u")[0].status == contracts.CommandStatus.PREPARED_UNKNOWN

        # Flat clean venue -> succeeds and inserts immutable audit with venue_proof_sha256
        v._positions.pop("BTC-25NOV26-60000-P", None)
        resolved = coord_mod.verify_and_resolve_stale_unknown_command(
            st_r, adp, "cmd_u", target_status=contracts.CommandStatus.EXPIRED_UNFILLED,
            operator="ops", evidence_note="venue_verified", status_path=tmp_path / "adm_s.json", now_ms=v.server_time_ms,
        )
        assert resolved.status == contracts.CommandStatus.EXPIRED_UNFILLED
        meta = st_r.conn.execute("SELECT key, value FROM meta WHERE key LIKE 'admin_cmd_resolution:%'").fetchall()
        assert len(meta) == 1
        audit_doc = json.loads(str(meta[0]["value"]))
        assert len(str(audit_doc.get("venue_proof_sha256") or "")) == 64

        # Immutable audit key cannot be silently overwritten even if retried directly on SQLite meta
        with pytest.raises(sqlite3.IntegrityError):
            st_r.conn.execute("INSERT INTO meta(key, value) VALUES(?, ?)", (meta[0]["key"], "{}"))

        # POSITIVE_TERMINAL_ORDER: explicit cancelled terminal venue proof resolves command with venue_order_id attached
        st_r.create_command_intent(
            contracts.ExecCommand(
                cmd_id="cmd_pos", episode_id="ep_u", purpose="LX", label="astra_tn_ep_u_LX_2",
                instrument_name="BTC-TEST-56000-P", direction="sell", amount=D("0.1"), limit_price=D("0.0040"),
                time_in_force="IOC", reduce_only=True, post_only=False, reject_post_only=False,
                valid_until_ms=t0 + 10_000, created_at_ms=t0, status=contracts.CommandStatus.CANCEL_UNKNOWN, updated_at_ms=t0,
            ),
            now_ms=t0,
        )
        resolved_pos = st_r.resolve_stale_unknown_command_admin_only(
            "cmd_pos",
            target_status=contracts.CommandStatus.CANCELLED,
            operator="ops",
            evidence_note="positive_terminal_verified",
            now_ms=v.server_time_ms + 50,
            venue_proof={
                "proof_mode": "POSITIVE_TERMINAL_ORDER",
                "source": "sim_venue",
                "verified_at_ms": v.server_time_ms + 50,
                "server_time_ms": v.server_time_ms + 50,
                "open_orders_complete": True,
                "trades_complete": True,
                "endpoint_contradiction": False,
                "duplicate_label_conflict": False,
                "venue_order_id": "ord_cancelled_123",
                "order_state": "cancelled",
                "filled_amount": "0",
                "order_absent_from_open": True,
            },
        )
        assert resolved_pos.status == contracts.CommandStatus.CANCELLED and resolved_pos.venue_order_id == "ord_cancelled_123"
    finally:
        st_r.close()


# =====================================================================
# (E) P0: M1 data gap recovery, conflict fail-closed, & persistent gap alert
# =====================================================================
def test_v228_m1_exact_dedup_cache_recovery_and_persistent_alert(tmp_path: Path) -> None:
    # 1) Unit condition check: identical duplicate is deduplicated; conflicting duplicate stays uncheckable
    base_min = (1_795_000_020_000 // MINUTE) * MINUTE
    entry_ms = base_min + 15_000
    c1 = base_min + MINUTE
    exp_ms = base_min + 2 * 3_600_000
    rec = {
        "contract": {
            "venue": "Deribit", "underlying": "BTC", "settlement_currency": "BTC", "quantity_btc": "0.1",
            "side": "put", "short_instrument": "BTC-TEST-58000-P", "long_instrument": "BTC-TEST-56000-P",
            "short_strike_usd": 58000.0, "long_strike_usd": 56000.0, "expiry_ms": exp_ms,
        },
        "entry_at_ms": entry_ms,
        "entry_index_usd": 62000.0,
        "historical_facts": "-",
        "accepted_conditions": "-",
        "invalidation": "new_entry",
        "invalidation_meaning": player_condition.RULES["new_entry"],
        "check_clock": {"first_at_ms": c1, "interval_ms": 300_000},
        "sampling": player_condition.SAMPLING,
    }
    res_dup = player_condition.check_condition_record(
        rec, {"index_name": "btc_usd", "expiry_ms": exp_ms, "points": [(c1, 61900.0), (c1, 61900.0)]}, c1,
    )
    assert res_dup["status"] == "not_triggered"
    res_conflict = player_condition.check_condition_record(
        rec, {"index_name": "btc_usd", "expiry_ms": exp_ms, "points": [(c1, 61900.0), (c1, 61800.0)]}, c1,
    )
    assert res_conflict["status"] == "uncheckable" and res_conflict.get("gap_kind") == "conflicting_duplicate_timestamp"

    # 2) In-process Coordinator: transient missing bar recovers via authoritative cache across restart + persistent gap alerts
    dos = tmp_path / "dos_m1"
    _build_direct_sealed_hand(
        dos, dossier_id="Deribit_BTC_M1_GAP", hand_id="hand_gap", side="put",
        short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
        short_strike=58_000, long_strike=56_000, expiry_ms=exp_ms,
        decided_at_ms=entry_ms - 5_000, spot_usd=62_000,
    )
    v = joint._new_venue_from_p5_contract(
        {
            "side": "put",
            "short_instrument": "BTC-TEST-58000-P",
            "long_instrument": "BTC-TEST-56000-P",
            "short_strike_usd": 58_000,
            "long_strike_usd": 56_000,
            "expiry_ms": exp_ms,
        },
        now_ms=entry_ms,
        spot_usd=62_000,
    )
    st, adp, coord = m1_tests._new_m1_coord(tmp_path / "m1", v, dos)
    try:
        exec_p2._drive(coord, v, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=4, dt_ms=50)
        ep = st.get_active_episode()
        assert ep is not None and ep.matched_qty_btc == D("0.1") and ep.phase == contracts.LifecyclePhase.TP_MANAGED

        # Observe checkpoint 1 safely at c1+6s (bars stored in authoritative meta cache)
        bars_c1 = [(c1 + i * MINUTE, D("62000")) for i in range(0, 2)]
        adp.chart_points = bars_c1
        v.set_server_time(c1 + 6_000)
        st1 = m1_tests._step_m1_sync(coord, ep.episode_id, c1 + 6_000)
        assert st1["active_episode"]["m1_status"]["last_checked_at_ms"] == c1

        # Restart Coordinator cleanly -> cache survives; c2 response omits minute c1+2m AND outage persists!
        st.close()
        st2 = store_mod.ExecutionStore(tmp_path / "m1" / "exec.sqlite3")
        adp2 = m1_tests._ChartMockAdapter(v)
        coord2 = coord_mod.ExecutionCoordinator(
            mode="TESTNET", env_tag="tn", subaccount_id="sub-tn-1",
            store=st2, adapter=adp2, status_path=tmp_path / "m1" / "public_status.json", dossier_root=dos,
        )
        coord2.startup_init(now_ms=c1 + 10_000)

        c2 = c1 + 5 * MINUTE
        adp2.chart_fail = True
        v.set_server_time(c2 + 6_000)
        m1_tests._step_m1_sync(coord2, ep.episode_id, c2 + 6_000)
        # Advance past persistent gap threshold (60s+) with repeated failure -> M1_DATA_GAP_UNCHECKABLE alert & non-blocking TP!
        v.set_server_time(c2 + 75_000)
        st_gap = m1_tests._step_m1_sync(coord2, ep.episode_id, c2 + 75_000)
        ae_gap = st_gap["active_episode"]
        assert any(a.startswith("M1_DATA_GAP_UNCHECKABLE:") for a in ae_gap["alerts"])
        assert ae_gap["m1_status"]["health"] == "UNCHECKABLE_PERSISTENT"
        # Open TP resting command remains active (non-blocking)
        assert ae_gap["tp"]["order_status"] == "OPEN"

        # Now later fetch ONLY returns later bars [c1+2m..c2] WITHOUT earlier c1/c1+1m (rolling window / dropped early point)
        # Cache supplies [c1, c1+1m] and detects a genuine breach at c1+4m (57500 < 58000)!
        adp2.chart_fail = False
        adp2.chart_points = [
            (c1 + 2 * MINUTE, D("62000")),
            (c1 + 3 * MINUTE, D("61500")),
            (c1 + 4 * MINUTE, D("57500")),
            (c2, D("59500")),
        ]
        v.set_server_time(c2 + 95_000)
        st_rec = m1_tests._step_m1_sync(coord2, ep.episode_id, c2 + 95_000)
        ep_trig = st2.get_episode(ep.episode_id)
        assert ep_trig is not None and ep_trig.m1_triggered_at_ms == c2
        assert ep_trig.exit_latched is True and ep_trig.exit_latch_reason == "M1_MECHANICAL"
        assert not any(a.startswith("M1_DATA_GAP_UNCHECKABLE:") for a in st_rec["active_episode"]["alerts"])

        # Restart after confirmed M1 trigger preserves m1_triggered_at_ms without re-fetching index
        st2.close()
        st3 = store_mod.ExecutionStore(tmp_path / "m1" / "exec.sqlite3")
        adp3 = m1_tests._ChartMockAdapter(v)
        adp3.chart_fail = True
        coord3 = coord_mod.ExecutionCoordinator(
            mode="TESTNET", env_tag="tn", subaccount_id="sub-tn-1",
            store=st3, adapter=adp3, status_path=tmp_path / "m1" / "public_status.json", dossier_root=dos,
        )
        coord3.startup_init(now_ms=c2 + 100_000)
        ep_after_re = st3.get_episode(ep.episode_id)
        assert ep_after_re is not None and ep_after_re.m1_triggered_at_ms == c2
    finally:
        for obj_st in (st, locals().get("st2"), locals().get("st3")):
            if obj_st is not None:
                try:
                    obj_st.close()
                except Exception:
                    pass


# =====================================================================
# (F) Three P1 fixes: sweep zero-size L1, hold_reviewer cooldown, execution.js labels
# =====================================================================
def test_v228_p1_sweep_cooldown_and_js_window_labels(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # 7.1 sweep_ask_price / sweep_bid_price zero-size guard & shallow-depth preservation
    empty_ask_l1 = contracts.BookQuote(
        instrument_name="BTC-TEST", bid_price=D("0.0050"), bid_amount=D("0"),
        ask_price=D("0.0060"), ask_amount=ZERO, mark_price=D("0.0055"),
        min_price=D("0.0001"), max_price=D("0.05"), timestamp_ms=1000, status=contracts.BookStatus.OK,
        bids=(), asks=(),
    )
    assert contracts.sweep_ask_price(empty_ask_l1, D("0.1")) is None
    assert contracts.sweep_bid_price(empty_ask_l1, D("0.1")) is None

    zero_l2_stale_l1 = contracts.BookQuote(
        instrument_name="BTC-TEST", bid_price=D("0.0050"), bid_amount=D("1.0"),
        ask_price=D("0.0060"), ask_amount=D("1.0"), mark_price=D("0.0055"),
        min_price=D("0.0001"), max_price=D("0.05"), timestamp_ms=1000, status=contracts.BookStatus.OK,
        bids=((D("0.0050"), ZERO),), asks=((D("0.0060"), ZERO),),
    )
    assert contracts.sweep_ask_price(zero_l2_stale_l1, D("0.1")) is None
    assert contracts.sweep_bid_price(zero_l2_stale_l1, D("0.1")) is None

    shallow_ok = contracts.BookQuote(
        instrument_name="BTC-TEST", bid_price=D("0.0050"), bid_amount=D("0.05"),
        ask_price=D("0.0060"), ask_amount=D("0.05"), mark_price=D("0.0055"),
        min_price=D("0.0001"), max_price=D("0.05"), timestamp_ms=1000, status=contracts.BookStatus.OK,
        bids=((D("0.0050"), D("0.05")),), asks=((D("0.0060"), D("0.05")),),
    )
    assert contracts.sweep_ask_price(shallow_ok, D("0.1")) == D("0.0060")
    assert contracts.sweep_bid_price(shallow_ok, D("0.1")) == D("0.0050")

    # 7.2 hold_reviewer CLI default cooldown_ms == 1_800_000 (overrides cleanly with --cooldown-ms 0 or --force)
    monkeypatch.delenv("ASTRA_HOLD_REVIEW_COOLDOWN_MS", raising=False)
    dos = tmp_path / "dos_hr"
    now_ms = int(time.time() * 1000)
    exp_ms = now_ms + 4 * 3_600_000
    _build_direct_sealed_hand(
        dos, dossier_id="Deribit_BTC_HR", hand_id="hand_hr", side="put",
        short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
        short_strike=58_000, long_strike=56_000, expiry_ms=exp_ms,
        decided_at_ms=now_ms - 5_000, spot_usd=62_000,
    )
    hand_dir = dos / "dossiers" / "Deribit_BTC_HR" / "hands" / "hand_hr"
    rev_recent_dir = hand_dir / "reviews" / "rev_recent"
    rev_recent_dir.mkdir(parents=True, exist_ok=True)
    # Seed a very recent AI_HOLD review evidence.json (5s ago, no new refs/touch) -> CLI default cooldown should SKIPPED_COOLDOWN!
    (rev_recent_dir / "evidence.json").write_text(json.dumps({
        "review_id": "rev_recent",
        "kind": "AI_HOLD",
        "exec_episode_id": "ep_hr",
        "decided_at_ms": now_ms - 5_000,
        "touch_status": "UNTOUCHED",
        "qualified_evidence_refs": [],
    }), encoding="utf-8")
    st_path = tmp_path / "hr_pub.json"
    st_path.write_text(json.dumps({
        "generated_at_ms": now_ms,
        "facts_asof_ms": now_ms,
        "stale_after_ms": 45_000,
        "stale": False,
        "health": "OK",
        "active_episode": {
            "episode_id": "ep_hr",
            "dossier_id": "Deribit_BTC_HR",
            "hand_id": "hand_hr",
            "p5_episode_id": "p5_ep_hr",
            "side": "put",
            "short_instrument": "BTC-TEST-58000-P",
            "long_instrument": "BTC-TEST-56000-P",
            "short_strike_usd": "58000",
            "long_strike_usd": "56000",
            "expiry_ms": exp_ms,
            "phase": "TP_MANAGED",
            "created_at_ms": now_ms - 30_000,
            "matched_qty_btc": "0.1",
            "cashflow_settled": False,
            "exit_latched": False,
            "m1_status": {"invalidation": "new_entry", "entry_at_ms": now_ms - 25_000, "check_interval_ms": 300_000},
        },
    }), encoding="utf-8")
    from tools import astra_deribit_public_v1 as dpub
    monkeypatch.setenv("LLM_API_KEY", "test-k")
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.setattr(dpub.DeribitPublicClient, "get_index_price", lambda *_a, **_kw: D("62000"))
    monkeypatch.setattr(
        dpub.DeribitPublicClient,
        "get_index_chart_data",
        lambda *_a, **_kw: ((now_ms - 30_000, 62000.0), (now_ms - 1_000, 62000.0)),
    )
    rc_hr = hold_reviewer.main(["--exec-status", str(st_path), "--dossier-root", str(dos), "--workbench-url", "off"])
    assert rc_hr == 0
    hr_out = json.loads(capsys.readouterr().out.strip())
    assert hr_out["status"] == "SKIPPED_COOLDOWN" and hr_out["cooldown_ms"] == hold_reviewer.DEFAULT_HOLD_REVIEW_COOLDOWN_MS
    # Explicit --cooldown-ms 0 or --force bypasses cooldown cleanly (no paid LLM; fails closed cleanly on mock port 9)
    rc_hr0 = hold_reviewer.main(["--exec-status", str(st_path), "--dossier-root", str(dos), "--workbench-url", "off", "--cooldown-ms", "0"])
    assert rc_hr0 == 0
    assert json.loads(capsys.readouterr().out.strip())["status"] != "SKIPPED_COOLDOWN"
    monkeypatch.setenv("ASTRA_HOLD_REVIEW_COOLDOWN_MS", "0")
    rc_hre = hold_reviewer.main(["--exec-status", str(st_path), "--dossier-root", str(dos), "--workbench-url", "off"])
    assert rc_hre == 0
    assert json.loads(capsys.readouterr().out.strip())["status"] != "SKIPPED_COOLDOWN"

    # 7.3 execution.js window labels distinguish 180s / 60s / 20s and M1 persistent gap alert
    js_out = _node_eval_js(
        """
        const [modUri, raw] = process.argv.slice(1);
        const m = await import(modUri);
        const p = JSON.parse(raw);
        const idleMod = m.execModel(p.idleStatus, { nowMs: p.idleStatus.generated_at_ms });
        const actMod = m.execModel(p.gapStatus, { nowMs: p.gapStatus.generated_at_ms });
        console.log(JSON.stringify({
          dec180: m.admissionRejectReasonCn("DECISION_TIMESTAMP_OUT_OF_WINDOW"),
          entry60: m.admissionRejectReasonCn("ENTRY_WINDOW_EXPIRED"),
          es20: m.admissionRejectReasonCn("ES_RESCUE_WINDOW_EXPIRED"),
          gapBanner: actMod.banners.find((b) => b.title.includes("M1")),
        }));
        """,
        {
            "idleStatus": {"generated_at_ms": now_ms, "mode": "LIVE", "writes_enabled": True, "history_episodes": []},
            "gapStatus": {
                "generated_at_ms": now_ms,
                "facts_asof_ms": now_ms,
                "stale_after_ms": 45_000,
                "mode": "LIVE",
                "writes_enabled": True,
                "active_episode": {
                    "episode_id": "ep_x", "phase": "TP_MANAGED", "side": "put",
                    "short_pos_btc": "-0.1", "prot_pos_btc": "0.1",
                    "alerts": ["M1_DATA_GAP_UNCHECKABLE:missing_minutes"],
                    "open_or_unknown_commands": [],
                },
            },
        },
    )
    assert "180 秒" in js_out["dec180"]
    assert js_out["entry60"] == "已过 60 秒建仓窗"
    assert js_out["es20"] == "已过 20 秒短腿补齐窗"
    assert js_out["gapBanner"] is not None and js_out["gapBanner"]["tone"] == "bad"


# =====================================================================
# (G) P1: Zero-fill observability (no DB migration + Dec 7 retroactive diag)
# =====================================================================
def test_v228_zero_fill_observability_without_schema_migration(tmp_path: Path) -> None:
    # 1) Retroactive reconstruction from Dec 7 JSONL evidence (ep_32ca6ccabc34)
    ev_dir = tmp_path / "evidence"
    ev_dir.mkdir(parents=True, exist_ok=True)
    ev_file = ev_dir / "exec_evidence-2026-12.jsonl"
    ev_file.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in DEC07_EVIDENCE_RECORDS) + "\n", encoding="utf-8")

    diag = contracts.load_entry_diag_from_evidence(
        evidence_dir=ev_dir,
        episode_id="ep_32ca6ccabc34",
        created_at_ms=1796572946573,
        closed_at_ms=1796573007098,
        side="put",
        short_instrument="BTC-7DEC26-45500-P",
        long_instrument="BTC-7DEC26-43500-P",
        short_strike_usd=D("45500"),
        long_strike_usd=D("43500"),
        expiry_ms=1796601600000,
        target_qty_btc=D("0.1"),
        min_net_credit_per_btc=D("0.0008"),
        max_zero_rec_ep_outlay_btc=D("0.0006"),
        entry_closure_reason="ABORTED_ZERO_FILL:ENTRY_WINDOW_EXPIRED",
        terminal_outcome="ABORTED_ZERO_FILL",
        entry_attempts=0,
        orders_submitted=0,
    )
    assert diag is not None
    assert diag["dominant_reason"] == "EP_WAIT_PRICE_WITHIN_CAP"
    assert diag["binding_constraint"] == "zero_rec_ep_cap"
    assert diag["market_value_btc"] == "0.006"
    assert diag["allowed_value_btc"] == "0.0055"
    assert diag["terminal_reason"] == "ABORTED_ZERO_FILL:ENTRY_WINDOW_EXPIRED"
    assert diag["orders_submitted"] == 0 and diag["has_real_order"] is False
    assert diag["source"] == "evidence_jsonl_reconstructed"

    # 2) Live SQLite column count unchanged + runtime zero-fill episode records entry_diag into public_status & settled_ledger
    v = sim.SimulatedDeribitVenue(
        initial_time_ms=1_796_572_946_500,
        initial_balance_btc="0.0250",
        spot_usd="46378.37",
        subaccount_id="284895",
        portfolio_margining_enabled=True,
        margin_model="segregated_pm",
    )
    exp_ms = v.server_time_ms + 8 * 3_600_000
    tick_steps = ((D("0.005"), D("0.0005")),)
    v.add_option_instrument(
        "BTC-7DEC26-45500-P", strike_usd=D("45500"), option_type="put", expiry_ms=exp_ms,
        tick_size=D("0.0001"), tick_size_steps=tick_steps, min_trade_amount=D("0.1"),
    )
    v.add_option_instrument(
        "BTC-7DEC26-43500-P", strike_usd=D("43500"), option_type="put", expiry_ms=exp_ms,
        tick_size=D("0.0001"), tick_size_steps=tick_steps, min_trade_amount=D("0.1"),
    )
    # Ask=0.0100 (> 0.0095 cap) triggers ABORTED_ZERO_FILL under new 0.0100 rule
    v.set_book("BTC-7DEC26-43500-P", bids=[(D("0.0050"), D("10"))], asks=[(D("0.0100"), D("10"))], mark_price=D("0.0090"))
    v.set_book("BTC-7DEC26-45500-P", bids=[(D("0.0250"), D("10"))], asks=[(D("0.0260"), D("10"))], mark_price=D("0.0255"))

    dos_root = tmp_path / "dos_zf"
    _build_direct_sealed_hand(
        dos_root, dossier_id="Deribit_BTC_ZF", hand_id="hand_zf", side="put",
        short_inst="BTC-7DEC26-45500-P", long_inst="BTC-7DEC26-43500-P",
        short_strike=45_500, long_strike=43_500, expiry_ms=exp_ms,
        decided_at_ms=v.server_time_ms - 646, spot_usd=46_378.37,
    )
    st = store_mod.ExecutionStore(tmp_path / "zf.sqlite3")
    try:
        cols = {str(r["name"]) for r in st.conn.execute("PRAGMA table_info(episodes)").fetchall()}
        assert "entry_diag_json" not in cols
        adp = _mainnet_spm_adapter(v)
        pub_path = tmp_path / "status" / "public_status.json"
        coord = coord_mod.ExecutionCoordinator(
            mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True,
            store=st, adapter=adp, status_path=pub_path, dossier_root=dos_root,
        )
        coord.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=v.server_time_ms)
        st1 = coord.run_tick(now_ms=v.server_time_ms)
        assert st1["active_episode"]["entry_diag"]["market_value_btc"] == "0.01"
        assert st1["active_episode"]["entry_diag"]["allowed_value_btc"] == "0.0095"
        v.advance_time(65_000)
        st2 = coord.run_tick(now_ms=v.server_time_ms)
        hist0 = st2["history_episodes"][0]
        assert hist0["terminal_outcome"] == "ABORTED_ZERO_FILL"
        assert hist0["entry_attempts"] == 0 and hist0["orders_submitted"] == 0 and hist0["has_real_order"] is False
        assert hist0["entry_diag"]["allowed_value_btc"] == "0.0095"
        assert hist0["entry_diag"]["market_value_btc"] == "0.01"
        ledger_doc = json.loads((pub_path.parent / "settled_ledger.json").read_text(encoding="utf-8"))
        assert ledger_doc["episodes"][0]["entry_diag"]["binding_constraint"] == "zero_rec_ep_cap"

        # 3) Workbench projection + execution.js renderIdle displays Dec 7 retroactive diagnosis clearly
        js_idle = _node_eval_js(
            """
            const [modUri, raw] = process.argv.slice(1);
            const m = await import(modUri);
            const p = JSON.parse(raw);
            if (!globalThis.Node) globalThis.Node = class {};
            const el = (tag) => ({ tagName: tag, className: "", classList: { toggle() {} }, addEventListener() {}, children: [], style: {}, textContent: "", setAttribute() {}, append(...xs) {
              for (const x of xs) if (x != null) { this.children.push(x); this.textContent += (typeof x === "string" ? x : x.textContent || ""); }
            }});
            globalThis.document = { createElement: el, createTextNode: (t) => String(t) };
            const box = el("div");
            m.renderExecution(box, { status: {
              generated_at_ms: p.now, mode: "LIVE", writes_enabled: true, active_episode: null,
              history_episodes: [p.histItem],
            }});
            console.log(JSON.stringify({ text: box.textContent }));
            """,
            {"now": 1796573008000, "histItem": {"episode_id": "ep_32ca6ccabc34", "side": "put", "terminal_outcome": "ABORTED_ZERO_FILL", "actual_exit_reason": "ENTRY_ABORTED_ZERO_FILL", "entry_closure_reason": "ABORTED_ZERO_FILL:ENTRY_WINDOW_EXPIRED", "has_real_fill": False, "entry_attempts": 0, "orders_submitted": 0, "has_real_order": False, "updated_at_ms": 1796573007098, "entry_diag": diag}},
        )
        assert "0.006" in js_idle["text"] and "0.0055" in js_idle["text"] and "60 秒建仓窗" in js_idle["text"] and "未提交" in js_idle["text"]
    finally:
        st.close()

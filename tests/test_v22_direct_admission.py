"""Phase 1A Gate: Direct Sealed Admission & Isolation Tests.

Verifies that ExecutionCoordinator directly consumes `decision.json` sealed with
`financial-verdict-frozen@1` without Workbench, LockedCandidateStore, `tracking/link.json`,
or `episodes/` pre-freezing.
"""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tools import astra_decision_seal_v1 as seal
from tools import astra_exec_contracts_v1 as contracts
from tools import astra_exec_store_v1 as store_mod
from tools import astra_execution_coordinator_v1 as coord_mod
from tools import astra_player_condition_v1 as condition
from tests import exec_sim_oracle as sim
from tests import test_astra_exec_p2_integration as exec_p2
from tests import test_p5_exec_unified_joint as joint


D = contracts.D


def _make_case_and_card(
    *,
    side: str,
    short_inst: str,
    long_inst: str,
    short_strike: int,
    long_strike: int,
    expiry_ms: int,
    now_ms: int,
    spot_usd: int,
    net_credit_btc: str = "0.0055",
) -> tuple[dict[str, Any], dict[str, Any]]:
    case_id = f"case_{side}_{short_strike}_{long_strike}"
    c_val = {
        "venue": "Deribit",
        "underlying": "BTC",
        "settlement_currency": "BTC",
        "quantity_btc": "0.1",
        "side": side,
        "short_instrument": short_inst,
        "long_instrument": long_inst,
        "short_strike_usd": short_strike,
        "long_strike_usd": long_strike,
        "expiry_ms": expiry_ms,
    }
    e_val = {"net_credit_after_entry_fee_btc": float(net_credit_btc)}
    case = {
        "schema": "case_file@0.1",
        "case_id": case_id,
        "build": {"built_at_ms": now_ms - 10_000},
        "refs": {
            "L1.contract": {"layer": "L1", "index": 0},
            "L1.economics": {"layer": "L1", "index": 1},
        },
        "layers": {
            "L1": [
                {"ref": "L1.contract", "quality": "ok", "asof_ms": now_ms - 10_000, "values": c_val},
                {"ref": "L1.economics", "quality": "ok", "asof_ms": now_ms - 10_000, "values": e_val},
            ]
        },
    }
    card = {
        "schema": "level_card@0.1",
        "case_id": case_id,
        "read_at_ms": now_ms - 10_000,
        "side": side,
        "expiry_ms": expiry_ms,
        "index_usd": spot_usd,
        "contract_key": f"{short_inst}|{long_inst}",
    }
    return case, card


def _build_direct_sealed_hand(
    root: Path,
    *,
    dossier_id: str,
    hand_id: str,
    side: str,
    short_inst: str,
    long_inst: str,
    short_strike: int,
    long_strike: int,
    expiry_ms: int,
    decided_at_ms: int,
    spot_usd: int,
    m1_rule: str = "new_entry",
    require_outside_at_t0: bool = True,
    action: str = "Accept",
) -> Path:
    hand_dir = root / "dossiers" / dossier_id / "hands" / hand_id
    ev_dir = hand_dir / "evidence"
    attempt_id = f"att_{hand_id}"
    bundle_dir = hand_dir / "responses" / attempt_id
    ev_dir.mkdir(parents=True, exist_ok=True)
    bundle_dir.mkdir(parents=True, exist_ok=True)

    put_case, put_card = _make_case_and_card(
        side="put",
        short_inst=short_inst if side == "put" else "BTC-TEST-55000-P",
        long_inst=long_inst if side == "put" else "BTC-TEST-53000-P",
        short_strike=short_strike if side == "put" else 55_000,
        long_strike=long_strike if side == "put" else 53_000,
        expiry_ms=expiry_ms,
        now_ms=decided_at_ms,
        spot_usd=spot_usd,
    )
    call_case, call_card = _make_case_and_card(
        side="call",
        short_inst=short_inst if side == "call" else "BTC-TEST-70000-C",
        long_inst=long_inst if side == "call" else "BTC-TEST-72000-C",
        short_strike=short_strike if side == "call" else 70_000,
        long_strike=long_strike if side == "call" else 72_000,
        expiry_ms=expiry_ms,
        now_ms=decided_at_ms,
        spot_usd=spot_usd,
    )
    source = {"cases": [put_case, call_case], "cards": [put_card, call_card]}
    source_bytes = seal.encode(source)
    input_bytes = f"# Hand {hand_id}\nSpot {spot_usd}\n".encode("utf-8")
    meta = {
        "input_sha256": seal.sha(input_bytes),
        "source_sha256": seal.sha(source_bytes),
        "hand_frozen_at_ms": decided_at_ms - 5_000,
    }
    (ev_dir / "input.md").write_bytes(input_bytes)
    (ev_dir / "source.json").write_bytes(source_bytes)
    (ev_dir / "identity.json").write_bytes(seal.encode(meta))

    expected = {
        "dossier_id": dossier_id,
        "hand_id": hand_id,
        "expiry_ms": expiry_ms,
        "verdict_seal": seal.VERDICT_SEAL,
        "plan": {
            "plan_id": "v22-direct-test",
            "verdict_interface": seal.VERDICT_INTERFACE,
        },
    }
    (hand_dir / "expected.json").write_bytes(seal.encode(expected))

    raw_bytes = json.dumps({"action": action, "side": side}, sort_keys=True).encode("utf-8")
    req_bytes = seal.encode({"verdict_seal": seal.VERDICT_SEAL, "hand_id": hand_id})
    (bundle_dir / "response.raw").write_bytes(raw_bytes)
    (bundle_dir / "request.json").write_bytes(req_bytes)

    contract = {
        "venue": "Deribit",
        "underlying": "BTC",
        "settlement_currency": "BTC",
        "quantity_btc": "0.1",
        "side": side,
        "short_instrument": short_inst,
        "long_instrument": long_inst,
        "short_strike_usd": short_strike,
        "long_strike_usd": long_strike,
        "expiry_ms": expiry_ms,
    }
    plan_bytes = None
    if action == "Accept":
        plan = {
            "invalidation": m1_rule,
            "check_interval_ms": 300_000,
            "require_outside_at_t0": require_outside_at_t0,
            "historical_facts": "Spot strictly outside short strike at freeze.",
            "accepted_conditions": "Exit mechanically via M1.",
            "confirmation_excerpt": condition.canonical_confirmation_text(contract, m1_rule),
        }
        plan_bytes = seal.encode(plan)
        (bundle_dir / "condition_plan.json").write_bytes(plan_bytes)

    attempt = {
        "attempt_id": attempt_id,
        "hand_id": hand_id,
        "status": "VALID",
        "parser": seal.VERDICT_SEAL,
        "verdict_interface": seal.VERDICT_INTERFACE,
        "judgment": {"action": action, "side": side} if action == "Accept" else {"action": action},
        "raw_sha256": seal.sha(raw_bytes),
        "request_sha256": seal.sha(req_bytes),
        "configuration_id": "cfg_v22_test",
        "decided_at_ms": decided_at_ms,
        "recorded_at_ms": decided_at_ms,
        "channel": "API_AUTO",
        "model": "gpt-test",
    }
    attempt["verdict_sha256"] = seal.verdict_digest(hand_dir, attempt, plan_bytes)
    (bundle_dir / "attempt.json").write_bytes(seal.encode(attempt))
    (hand_dir / "decision.json").write_bytes(seal.encode(seal.decision_projection(attempt)))

    assert not (hand_dir / "tracking").exists()
    assert not (root / "dossiers" / dossier_id / "episodes").exists()
    return hand_dir


@pytest.mark.parametrize(
    ("side", "short_inst", "long_inst", "short_strike", "long_strike", "spot_usd"),
    [
        ("put", "BTC-TEST-58000-P", "BTC-TEST-56000-P", 58_000, 56_000, 62_000),
        ("call", "BTC-TEST-66000-C", "BTC-TEST-68000-C", 66_000, 68_000, 62_000),
    ],
)
def test_direct_sealed_admission_reaches_85pct_tp_without_workbench_or_tracking(
    tmp_path: Path,
    side: str,
    short_inst: str,
    long_inst: str,
    short_strike: int,
    long_strike: int,
    spot_usd: int,
) -> None:
    """Zero tracking/link.json and zero episodes/: fast 2s scan -> EP/ES -> 85% TP -> settled."""
    now_ms = 1_795_000_000_000
    expiry_ms = now_ms + 8 * 3_600_000
    dossier_root = tmp_path / "dossier_root"
    dossier_id = f"Deribit_BTC_DIRECT_{side.upper()}"
    hand_id = f"hand_direct_{side}"

    hand_dir = _build_direct_sealed_hand(
        dossier_root,
        dossier_id=dossier_id,
        hand_id=hand_id,
        side=side,
        short_inst=short_inst,
        long_inst=long_inst,
        short_strike=short_strike,
        long_strike=long_strike,
        expiry_ms=expiry_ms,
        decided_at_ms=now_ms - 5_000,
        spot_usd=spot_usd,
    )

    venue = joint._new_venue_from_p5_contract(
        {
            "side": side,
            "short_instrument": short_inst,
            "long_instrument": long_inst,
            "short_strike_usd": short_strike,
            "long_strike_usd": long_strike,
            "expiry_ms": expiry_ms,
        },
        now_ms=now_ms,
        spot_usd=spot_usd,
    )
    st, _, coord = joint._new_armed_coord(
        tmp_path / f"exec_{side}",
        venue,
        dossier_root,
        qty_btc="0.1",
        slice_btc="0.1",
        budget_btc="0.50",
    )
    try:
        assert coord._idle_fast_scan_interval_ms == 2_000
        # 2s idle fast scan triggers immediate poll on direct sealed Accept
        coord._last_idle_fast_scan_ms = 0
        coord._last_venue_poll_ms = now_ms
        assert coord.should_poll_now(now_ms=now_ms + 2_100) is True

        exec_p2._drive(coord, venue, short_inst, long_inst, n=4, dt_ms=50)
        ep = st.get_active_episode()
        assert ep is not None
        assert ep.hand_id == hand_id
        assert ep.phase == contracts.LifecyclePhase.TP_MANAGED
        assert ep.matched_qty_btc == D("0.1")

        # Drive 85% TP via short buyback compression -> SHORT_LIABILITY_CLEARED -> expiry settle
        venue.set_book(
            short_inst,
            bid_price="0.0001",
            bid_amount="1.0",
            ask_price="0.0002",
            ask_amount="1.0",
            mark_price="0.00015",
        )
        venue.set_book(
            long_inst,
            bid_price="0.0001",
            bid_amount="1.0",
            ask_price="0.0002",
            ask_amount="1.0",
            mark_price="0.00015",
        )
        exec_p2._drive(coord, venue, short_inst, long_inst, n=8, dt_ms=5_000)
        tp_ep = st.get_episode(ep.episode_id)
        assert tp_ep is not None
        assert tp_ep.short_liability_cleared is True
        assert any(c.purpose == "TP" and c.filled_amount == D("0.1") for c in st.get_commands(ep.episode_id))

        # Expire OTM to reach full CASHFLOW_SETTLED
        venue.set_server_time(ep.expiry_ms + 1_000)
        venue.expire_at_settlement(D(str(spot_usd)))
        exec_p2._drive(coord, venue, short_inst, long_inst, n=3, dt_ms=1_000)
        final_ep = st.get_episode(ep.episode_id)
        assert final_ep is not None and final_ep.cashflow_settled is True
        assert not (hand_dir / "tracking").exists()
    finally:
        st.close()


def test_direct_admission_rejects_live_spot_not_strictly_outside_short_and_stale_ttl(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000
    expiry_ms = now_ms + 8 * 3_600_000
    dossier_root = tmp_path / "dossier_root"
    dossier_id = "Deribit_BTC_GUARD"

    # Case A: live spot equals short strike at ADMIT -> rejected SPOT_NOT_STRICTLY_OUTSIDE_SHORT
    _build_direct_sealed_hand(
        dossier_root,
        dossier_id=dossier_id,
        hand_id="hand_at_strike",
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        decided_at_ms=now_ms - 5_000,
        spot_usd=62_000,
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
        spot_usd=58_000,  # touch == not strictly outside!
    )
    st, _, coord = joint._new_armed_coord(
        tmp_path / "exec_at_strike", venue, dossier_root, qty_btc="0.1", slice_btc="0.1"
    )
    try:
        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=2, dt_ms=50)
        assert st.get_latest_episode() is None
        assert coord._last_reject_reason == "SPOT_NOT_STRICTLY_OUTSIDE_SHORT"
        assert not joint._venue_pos_map(venue)
    finally:
        st.close()

    # Case B: decided_at_ms older than 180s -> rejected DECISION_TIMESTAMP_OUT_OF_WINDOW
    stale_root = tmp_path / "stale_root"
    _build_direct_sealed_hand(
        stale_root,
        dossier_id=dossier_id,
        hand_id="hand_stale_ttl",
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        decided_at_ms=now_ms - 190_000,
        spot_usd=62_000,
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
    st2, _, coord2 = joint._new_armed_coord(
        tmp_path / "exec_stale", venue2, stale_root, qty_btc="0.1", slice_btc="0.1"
    )
    try:
        exec_p2._drive(coord2, venue2, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=2, dt_ms=50)
        assert st2.get_latest_episode() is None
        assert coord2._last_reject_reason == "DECISION_TIMESTAMP_OUT_OF_WINDOW"
        assert not joint._venue_pos_map(venue2)
    finally:
        st2.close()


def test_direct_admission_rejects_tampered_seal_and_clears_sticky_hold_alert(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000
    expiry_ms = now_ms + 8 * 3_600_000
    dossier_root = tmp_path / "dossier_root"
    dossier_id = "Deribit_BTC_TAMPER"
    hand_dir = _build_direct_sealed_hand(
        dossier_root,
        dossier_id=dossier_id,
        hand_id="hand_tamper",
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        decided_at_ms=now_ms - 5_000,
        spot_usd=62_000,
    )
    # Tamper condition_plan.json directly -> seal digest fails closed!
    plan_path = hand_dir / "responses" / "att_hand_tamper" / "condition_plan.json"
    orig_plan = json.loads(plan_path.read_text(encoding="utf-8"))
    plan_path.write_bytes(seal.encode(dict(orig_plan, invalidation="entry_not_returned")))

    p5c = coord_mod.read_hand_p5_state(
        dossier_root, dossier_id=dossier_id, hand_id="hand_tamper", p5_episode_id=""
    )
    assert p5c is not None and p5c.facts_readable is False
    assert "direct_seal_invalid" in (p5c.read_error or "")

    # Separate clean hand: verify sticky HOLD_REVIEW_LLM_UNAVAILABLE clears upon AI_HOLD in hands/<hand>/events/
    clean_root = tmp_path / "clean_root"
    hand_ok = _build_direct_sealed_hand(
        clean_root,
        dossier_id="Deribit_BTC_ALERT",
        hand_id="hand_alert",
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        decided_at_ms=now_ms - 5_000,
        spot_usd=62_000,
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
    st, _, coord = joint._new_armed_coord(
        tmp_path / "exec_alert", venue, clean_root, qty_btc="0.1", slice_btc="0.1"
    )
    try:
        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=3, dt_ms=50)
        ep = st.get_active_episode()
        assert ep is not None and ep.phase == contracts.LifecyclePhase.TP_MANAGED

        # V2.3.1: P5 active AI hold review is retired -> HOLD_REVIEW_FAILED never raises sticky alert,
        # and any legacy persisted HOLD_REVIEW_* alert is unconditionally cleared on tick.
        st.conn.execute(
            "UPDATE episodes SET alerts_json = ? WHERE episode_id = ?",
            (json.dumps(["HOLD_REVIEW_LLM_UNAVAILABLE", "HOLD_REVIEW_EVIDENCE_UNAVAILABLE"]), ep.episode_id),
        )
        st.conn.commit()
        ev_dir = hand_ok / "events"
        ev_dir.mkdir(parents=True, exist_ok=True)
        fail_ev = {
            "event_id": "ev_fail_1",
            "kind": "HOLD_REVIEW_FAILED",
            "recorded_at_ms": venue.server_time_ms + 1_000,
        }
        (ev_dir / "ev_fail_1.json").write_bytes(seal.encode(fail_ev))
        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=1, dt_ms=2_000)
        ep_cleared = st.get_episode(ep.episode_id)
        assert ep_cleared is not None
        assert "HOLD_REVIEW_LLM_UNAVAILABLE" not in ep_cleared.alerts
        assert "HOLD_REVIEW_EVIDENCE_UNAVAILABLE" not in ep_cleared.alerts
    finally:
        st.close()

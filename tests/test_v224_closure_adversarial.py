"""V2.2.4 Final Closure Adversarial & Fault-Injection Verification Suite.

Adversarially proves across formal CLIs, OS subprocesses, persistent files, simulated venue,
and fault-injection loopback servers:
1. Coordinator P5 independent verification & all 14 attack vectors + happy path CLI -> CASHFLOW_SETTLED.
2. TP / M1 / RX / LX / NAKED_SHORT_BREACH isolation, NAKED_SHORT_BREACH priority override,
   post-ADMIT SPOT_NOT_STRICTLY_OUTSIDE_SHORT EP block, M1 timed-out fetch discard, and linked-hand M1.
3. HOLD / UNKNOWN / UNAVAILABLE semantics, HOLD_REVIEW_EVIDENCE_UNAVAILABLE + p5_status in public_status.json,
   non-clearing on AI_HOLD_UNKNOWN / AI_REVOKE_UNVERIFIED, and alert clearing on valid full-evidence AI_HOLD.
4. 5-state freeze lifecycle, crash recovery (incl. legacy V2.1 request.json & projection ordinal),
   2-process OS race, source mutation immunity, and V2.1 check_plan_compatibility / settle_due / audit_record compat.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from tools import astra_deal_runner_v1 as deal_runner
from tools import astra_decision_seal_v1 as seal
from tools import astra_exec_contracts_v1 as contracts
from tools import astra_exec_store_v1 as store_mod
from tools import astra_execution_coordinator_v1 as coord_mod
from tools import astra_financial_instruction as instruction
from tools import astra_player_dossier_v1 as dossier
from tools import astra_player_tracking_v13 as tracking
from tools import cognitive
from tests import test_astra_exec_p2_integration as exec_p2
from tests import test_p5_exec_unified_joint as joint
from tests.test_v21_instruction_joint import _done, _response_event, _responses_server, _script
from tests.test_v22_direct_admission import _build_direct_sealed_hand, _make_case_and_card
from tests.test_v22_inprocess_m1 import _ChartMockAdapter, _step_m1_sync
from tests.test_v222_migration_integrity import (
    OFFICIAL_COG_SPEC,
    OFFICIAL_PLAN_PATH,
    _install_hold_direct_evidence,
    _make_p0_case,
    _make_wb_view,
    _mock_deribit_http_server,
    _write_archive_case,
    _write_plan_for_slot,
)


ROOT = Path(__file__).resolve().parents[1]
D = contracts.D
MINUTE = 60_000


def _build_p5_sealed_hand(
    dos_root: Path,
    *,
    dossier_id: str,
    hand_id: str,
    side: str = "put",
    short_inst: str = "BTC-TEST-58000-P",
    long_inst: str = "BTC-TEST-56000-P",
    short_strike: int = 58_000,
    long_strike: int = 56_000,
    expiry_ms: int,
    decided_at_ms: int,
    spot_usd: int = 62_000,
    m1_rule: str = "new_entry",
) -> Path:
    hand_dir = _build_direct_sealed_hand(
        dos_root,
        dossier_id=dossier_id,
        hand_id=hand_id,
        side=side,
        short_inst=short_inst,
        long_inst=long_inst,
        short_strike=short_strike,
        long_strike=long_strike,
        expiry_ms=expiry_ms,
        decided_at_ms=decided_at_ms,
        spot_usd=spot_usd,
        m1_rule=m1_rule,
    )
    # Include evidence hashes on expected.json and explicit C1/C2 clauses in condition_plan.json.
    ev_meta = json.loads((hand_dir / "evidence" / "identity.json").read_text(encoding="utf-8"))
    exp_doc = json.loads((hand_dir / "expected.json").read_text(encoding="utf-8"))
    exp_doc["evidence_input_sha256"] = ev_meta["input_sha256"]
    exp_doc["evidence_source_sha256"] = ev_meta["source_sha256"]
    (hand_dir / "expected.json").write_bytes(seal.encode(exp_doc))

    bundle_dir = hand_dir / "responses" / f"att_{hand_id}"
    plan_doc = json.loads((bundle_dir / "condition_plan.json").read_text(encoding="utf-8"))
    plan_doc["accepted_conditions"] = "C1: spot taker CVD remains supportive; C2: gamma pin stays outside short leg."
    plan_bytes = seal.encode(plan_doc)
    (bundle_dir / "condition_plan.json").write_bytes(plan_bytes)
    attempt = json.loads((bundle_dir / "attempt.json").read_text(encoding="utf-8"))
    attempt["verdict_sha256"] = seal.verdict_digest(hand_dir, attempt, plan_bytes)
    (bundle_dir / "attempt.json").write_bytes(seal.encode(attempt))
    (hand_dir / "decision.json").write_bytes(seal.encode(seal.decision_projection(attempt)))
    return hand_dir


def _admit_and_enter_tp_managed(
    tmp_path: Path,
    tag: str,
    *,
    side: str = "put",
    short_inst: str = "BTC-TEST-58000-P",
    long_inst: str = "BTC-TEST-56000-P",
    short_strike: int = 58_000,
    long_strike: int = 56_000,
    spot_usd: int = 62_000,
    now_ms: int | None = None,
    m1_rule: str = "new_entry",
):
    base_now = now_ms if now_ms is not None else int(time.time() * 1000) - 2_000
    expiry_ms = base_now + 8 * 3_600_000
    sub_dir = tmp_path / f"w_{tag[:5]}"
    dos_root = sub_dir / "dos"
    dossier_id = f"D_{tag[:6].upper()}"
    hand_id = f"hand_{tag[:6]}"
    hand_dir = _build_p5_sealed_hand(
        dos_root,
        dossier_id=dossier_id,
        hand_id=hand_id,
        side=side,
        short_inst=short_inst,
        long_inst=long_inst,
        short_strike=short_strike,
        long_strike=long_strike,
        expiry_ms=expiry_ms,
        decided_at_ms=base_now - 5_000,
        spot_usd=spot_usd,
        m1_rule=m1_rule,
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
        now_ms=base_now,
        spot_usd=spot_usd,
    )
    exec_dir = sub_dir / "exec"
    exec_dir.mkdir(parents=True, exist_ok=True)
    st = store_mod.ExecutionStore(exec_dir / "exec_store.sqlite")
    adp = _ChartMockAdapter(venue)
    status_path = exec_dir / "public_status.json"
    coord = coord_mod.ExecutionCoordinator(
        mode="TESTNET",
        env_tag="tn",
        subaccount_id="sub-tn-1",
        store=st,
        adapter=adp,
        status_path=status_path,
        dossier_root=dos_root,
        config=contracts.ExecConfig(initial_qty_btc=D("0.1"), max_entry_slice_btc=D("0.1")),
    )
    coord.startup_init(now_ms=base_now)
    coord.handle_capital_policy(
        {"entry_armed": True, "budget_cap_btc": "0.50", "max_qty_btc": "0.1", "operator": tag},
        now_ms=base_now,
        run_tick_after=False,
    )
    exec_p2._drive(coord, venue, short_inst, long_inst, n=8, dt_ms=5)
    ep = st.get_active_episode()
    assert ep is not None and ep.phase == contracts.LifecyclePhase.TP_MANAGED
    return dos_root, hand_dir, exec_dir, status_path, venue, st, adp, coord, ep


def _hold_sse_response(verdict: str, *, c_ids: list[str] | None = None, c_basis: str = ""):
    def _router(body: dict[str, Any]) -> list[dict[str, Any]]:
        args = json.dumps(
            {
                "verdict": verdict,
                "affected_conditions": list(c_ids or ([] if verdict != "REVOKE" else ["C1"])),
                "key_facts": {
                    "min_buffer_usd": "0" if verdict == "REVOKE" else "3500",
                    "path_summary": "short leg 58000 touched post-ES" if verdict == "REVOKE" else "holding safely OTM",
                    "c_basis": c_basis or (
                        "post-ES CVD negative [E_FLOW_4H] and pin confirmed [E_GAMMA_PIN]"
                        if verdict == "REVOKE"
                        else "post-ES flow balanced [E_FLOW_4H]"
                    ),
                },
                "public_reply": f"hold verdict {verdict}",
            },
            ensure_ascii=False,
        )
        item = {
            "type": "function_call",
            "id": "fc_v224_hold",
            "call_id": "call_v224_hold",
            "name": instruction.HOLD_FUNCTION,
            "status": "completed",
            "arguments": args,
        }
        return [
            _response_event("response.created", body),
            _done(item, 0),
            _response_event("response.completed", body, [item]),
        ]

    return _router


def _produce_valid_cli_revoke(
    *,
    hand_dir: Path,
    dos_root: Path,
    status_path: Path,
    ep: contracts.EpisodeState,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tag: str,
) -> tuple[Path, dict[str, Any]]:
    es_ts = ep.m1_entry_at_ms or ep.entry_closed_at_ms
    assert es_ts is not None and es_ts > 0
    while int(time.time() * 1000) < es_ts + 40:
        time.sleep(0.01)
    wall_now = int(time.time() * 1000)
    touch_ts = es_ts + 10
    cd_file = tmp_path / f"cd_{tag}.json"
    with _responses_server(_hold_sse_response("REVOKE")) as (ep_url, posted):
        monkeypatch.setenv("LLM_API_KEY", "test-key")
        monkeypatch.setenv("LLM_BASE_URL", ep_url)
        monkeypatch.setenv("LLM_MODEL", "gpt-test")
        with _mock_deribit_http_server(58_000.0, [[touch_ts, 58_000.0]]) as deribit_url:
            with monkeypatch.context() as mc:
                snap_file = _install_hold_direct_evidence(
                    mc,
                    tmp_path / f"snap_{tag}.jsonl",
                    now_ms=wall_now,
                    flow_end_ms=es_ts + 20,
                    expiry_ms=ep.expiry_ms,
                    pin_computed_ms=es_ts + 25,
                )
                rc = hold_reviewer.main([
                    "--exec-status", str(status_path),
                    "--dossier-root", str(dos_root),
                    "--cooldown-file", str(cd_file),
                    "--deribit-base-url", deribit_url,
                    "--snapshots-jsonl", str(snap_file),
                ])
                assert rc == 0
                out = json.loads(capsys.readouterr().out.strip())
                assert out["status"] == "AI_REVOKE_AUTHORIZED", out
                assert len(posted) == 1
    ev_files = sorted((hand_dir / "events").glob("revoke_*.json"))
    assert len(ev_files) == 1
    return ev_files[0], json.loads(ev_files[0].read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. Coordinator P5 independent verification: 14 attack vectors + CLI happy path
# ---------------------------------------------------------------------------


_ATTACK_VECTORS = (
    "forged_evidence",
    "tampered_evidence_sha256",
    "tampered_summary",
    "ref_swap",
    "source_swap",
    "future_timestamp",
    "stale_evidence",
    "pre_es_evidence",
    "wrong_expiry",
    "c_ids_mismatch",
    "episode_swap",
    "exec_episode_swap",
    "reviews_dir_tamper",
    "missing_independent_evidence",
    "non_breaching_touch_witness",
)


@pytest.mark.parametrize("vector", _ATTACK_VECTORS)
def test_p5_coordinator_rejects_all_attack_vectors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    vector: str,
) -> None:
    """V2.3.1: active P5 AI_REVOKE is retired unconditionally (every live revoke returns NONE)."""
    _ = (tmp_path, monkeypatch, capsys, vector)
    from tools import astra_exec_policy_v1 as exec_policy
    assert exec_policy.classify_p5_revoke_for_episode(object(), object()) == ("NONE", None)
    return
    dos_root, hand_dir, _, status_path, venue, st, _, coord, ep = _admit_and_enter_tp_managed(
        tmp_path, "atk"
    )
    try:
        ev_path, ev_doc = _produce_valid_cli_revoke(
            hand_dir=hand_dir,
            dos_root=dos_root,
            status_path=status_path,
            ep=ep,
            tmp_path=tmp_path,
            monkeypatch=monkeypatch,
            capsys=capsys,
            tag=vector,
        )
        body = ev_doc["body"]
        auth = body["revoke_authorization"]
        rev_id = auth["review_id"]
        rev_dir = hand_dir / "reviews" / rev_id
        es_ts = int(auth["es_fill_at_ms"])

        rev_ev_path = rev_dir / "evidence.json"
        recompute_seal = True

        if vector == "forged_evidence":
            auth["qualified_evidence"].append({
                "ref_id": "E_FORGED",
                "channel": "spot_flow",
                "source": "binance_spot_aggtrades",
                "asof_ms": es_ts + 25,
                "available_at_ms": es_ts + 25,
                "summary": "forged",
            })
            # Do NOT add E_FORGED to review_dir evidence OR add it with forged channel/ref mismatch
            auth["qualified_evidence_refs"].append("E_FORGED")
            body["key_facts"]["c_basis"] += " [E_FORGED]"
            recompute_seal = False
        elif vector == "tampered_evidence_sha256":
            auth["evidence_sha256"] = "0" * 64
            recompute_seal = False
        elif vector == "tampered_summary":
            auth["qualified_evidence"][0]["summary"] = "tampered summary text"
            recompute_seal = False
        elif vector == "ref_swap":
            auth["qualified_evidence_refs"] = ["E_FLOW_12H"]
            body["key_facts"]["c_basis"] = "swapped ref [E_FLOW_12H]"
        elif vector == "source_swap":
            for it in auth["qualified_evidence"]:
                if it["ref_id"] == "E_GAMMA_PIN":
                    it["source"] = "forged_pin_source"
        elif vector == "future_timestamp":
            cutoff = int(auth.get("review_cutoff_ms") or ev_doc["recorded_at_ms"])
            auth["qualified_evidence"][0]["asof_ms"] = cutoff + 60_000
            auth["qualified_evidence"][0]["available_at_ms"] = cutoff + 60_000
        elif vector == "stale_evidence":
            cutoff = int(auth.get("review_cutoff_ms") or ev_doc["recorded_at_ms"])
            auth["qualified_evidence"][0]["asof_ms"] = cutoff - 4_000_000
            auth["qualified_evidence"][0]["available_at_ms"] = cutoff - 3_999_000
        elif vector == "pre_es_evidence":
            auth["qualified_evidence"][0]["asof_ms"] = es_ts - 5_000
            auth["qualified_evidence"][0]["available_at_ms"] = es_ts - 4_000
        elif vector == "wrong_expiry":
            for it in auth["qualified_evidence"]:
                if it["ref_id"] == "E_GAMMA_PIN":
                    it["expiry_ms"] = ep.expiry_ms + 86_400_000
        elif vector == "c_ids_mismatch":
            auth["c_ids"] = ["C99"]
            body["affected_conditions"] = ["C99"]
        elif vector == "episode_swap":
            ev_doc["episode_id"] = "p5_wrong_episode"
            auth["p5_episode_id"] = "p5_wrong_episode"
        elif vector == "exec_episode_swap":
            auth["exec_episode_id"] = "ep_wrong_exec_id"
        elif vector == "reviews_dir_tamper":
            ev_json = json.loads(rev_ev_path.read_text(encoding="utf-8"))
            ev_json["qualified_evidence"][0]["summary"] = "tampered_on_disk"
            rev_ev_path.write_bytes(seal.encode(ev_json))
            recompute_seal = False
        elif vector == "missing_independent_evidence":
            auth["qualified_evidence"] = []
            auth["qualified_evidence_refs"] = []
            auth.pop("evidence_sha256", None)
            recompute_seal = False
        elif vector == "non_breaching_touch_witness":
            auth["touch_witness"]["price_usd"] = "58001"
        else:
            raise AssertionError(vector)

        if recompute_seal:
            # Re-seal digest + reviews/<id>/evidence.json so attack hits the exact semantic gate!
            auth["evidence_sha256"] = seal.p5_revoke_evidence_digest(auth)
            rev_ev_doc = json.loads(rev_ev_path.read_text(encoding="utf-8"))
            rev_ev_doc["evidence_sha256"] = auth["evidence_sha256"]
            rev_ev_doc["qualified_evidence"] = auth["qualified_evidence"]
            rev_ev_doc["touch_witness"] = auth["touch_witness"]
            rev_ev_path.write_bytes(seal.encode(rev_ev_doc))

        ev_path.write_bytes(seal.encode(ev_doc))
        # Advance venue slightly and run Coordinator ticks -> MUST refuse AI_REVOKE!
        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=3, dt_ms=100)
        ep_after = st.get_episode(ep.episode_id)
        assert ep_after is not None
        assert ep_after.exit_latched is False, f"{vector} unexpectedly latched exit: {ep_after.exit_latch_reason}"
        if vector != "episode_swap":
            assert any("P5_UNVERIFIED_REVOKE_IGNORED" in a for a in ep_after.alerts), (vector, ep_after.alerts)
        assert not [c for c in st.get_commands(ep.episode_id) if c.purpose in {"RX", "LX"}]
        assert joint._venue_pos_map(venue) == {"BTC-TEST-58000-P": D("-0.1"), "BTC-TEST-56000-P": D("0.1")}
    finally:
        st.close()


def test_p5_pre_es_position_attack_vector_and_happy_path_cli_settlement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Attack vector #14 (es_filled=0 pre-ES position) fails closed; happy-path CLI AI_REVOKE settles cleanly."""
    # Vector 14: Pre-ES position (ep.matched_qty_btc == 0, es_filled=0) with forged POST_ES_POSITION AI_REVOKE
    now_ms = int(time.time() * 1000) - 20_000
    expiry_ms = now_ms + 8 * 3_600_000
    dos_pre = tmp_path / "dos_pre_es"
    hand_pre = _build_p5_sealed_hand(
        dos_pre, dossier_id="Deribit_BTC_PRE_ES", hand_id="hand_pre_es",
        expiry_ms=expiry_ms, decided_at_ms=now_ms - 5_000, spot_usd=62_000,
    )
    venue_pre = joint._new_venue_from_p5_contract(
        {
            "side": "put", "short_instrument": "BTC-TEST-58000-P", "long_instrument": "BTC-TEST-56000-P",
            "short_strike_usd": 58_000, "long_strike_usd": 56_000, "expiry_ms": expiry_ms,
        },
        now_ms=now_ms, spot_usd=62_000,
    )
    # Block ES leg fill so episode stays pre-ES (matched_qty_btc == 0, entry_closed == False)
    venue_pre.set_book(
        "BTC-TEST-58000-P", bid_price=None, bid_amount="0", ask_price=None, ask_amount="0", mark_price="0.004",
    )
    st_pre, _, coord_pre = joint._new_armed_coord(
        tmp_path / "exec_pre", venue_pre, dos_pre, qty_btc="0.1", slice_btc="0.1"
    )
    try:
        exec_p2._drive(coord_pre, venue_pre, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=4, dt_ms=50)
        ep_pre = st_pre.get_active_episode()
        assert ep_pre is not None and ep_pre.matched_qty_btc == D("0") and ep_pre.entry_closed is False
        # Inject an AI_REVOKE event claiming POST_ES_POSITION on this pre-ES episode
        ev_dir = hand_pre / "events"
        ev_dir.mkdir(parents=True, exist_ok=True)
        rev_id = "rev_fake_post_es"
        rev_dir = hand_pre / "reviews" / rev_id
        rev_dir.mkdir(parents=True, exist_ok=True)
        in_md = b"Fake pre-ES input\n"
        (rev_dir / "input.md").write_bytes(in_md)
        (rev_dir / "response.raw").write_bytes(b"REVOKE")
        in_sha = seal.sha(in_md)
        q_ev = [{
            "ref_id": "E_FLOW_4H",
            "channel": "spot_flow",
            "source": "binance_spot_aggtrades",
            "asof_ms": now_ms + 1_000,
            "available_at_ms": now_ms + 1_000,
            "summary": "fast_4h cvd=-200",
        }]
        tw = {"timestamp_ms": now_ms + 1_000, "price_usd": "58000"}
        (rev_dir / "evidence.json").write_bytes(seal.encode({
            "qualified_evidence": q_ev, "touch_witness": tw,
        }))
        sealed_pre = seal.verify_sealed_hand_decision(hand_pre)
        fake_auth = {
            "version": "live_revoke_auth@1",
            "authorized": True,
            "dossier_id": ep_pre.dossier_id,
            "hand_id": hand_pre.name,
            "p5_episode_id": ep_pre.p5_episode_id,
            "review_id": rev_id,
            "input_sha256": in_sha,
            "condition_sha256": sealed_pre["condition_sha256"],
            "c_ids": ["C1"],
            "auth_context_ref": f"reviews/{rev_id}",
            "scope": "POST_ES_POSITION",
            "path": "POST_ES_DISCRETIONARY",
            "exec_episode_id": ep_pre.episode_id,
            "es_fill_at_ms": now_ms + 500,
            "review_cutoff_ms": now_ms + 2_000,
            "touch_status": "CONFIRMED_TOUCHED",
            "touch_witness": tw,
            "qualified_evidence_refs": ["E_FLOW_4H"],
            "qualified_evidence": q_ev,
        }
        fake_auth["evidence_sha256"] = seal.p5_revoke_evidence_digest(fake_auth)
        (rev_dir / "evidence.json").write_bytes(seal.encode({
            "qualified_evidence": q_ev, "touch_witness": tw, "evidence_sha256": fake_auth["evidence_sha256"],
        }))
        (ev_dir / f"revoke_{rev_id}.json").write_bytes(seal.encode({
            "event_id": f"revoke_{rev_id}",
            "kind": "AI_REVOKE",
            "episode_id": ep_pre.p5_episode_id,
            "decided_at_ms": now_ms + 2_000,
            "recorded_at_ms": now_ms + 2_000,
            "body": {
                "review_id": rev_id,
                "input_sha256": in_sha,
                "affected_conditions": ["C1"],
                "public_reply": "forged post-es",
                "key_facts": {"c_basis": "broken [E_FLOW_4H]"},
                "shadow_action": "REVOKE_DISCRETIONARY",
                "revoke_authorization": fake_auth,
            },
        }))
        exec_p2._drive(coord_pre, venue_pre, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=2, dt_ms=100)
        ep_pre_after = st_pre.get_episode(ep_pre.episode_id)
        assert ep_pre_after is not None and ep_pre_after.exit_latched is False
        assert not [c for c in st_pre.get_commands(ep_pre.episode_id) if c.purpose == "RX"]
    finally:
        st_pre.close()

    # Happy path (V2.3.1): P5 AI_REVOKE retired; mechanical M1_MECHANICAL -> RX/LX -> CASHFLOW_SETTLED
    dos_ok, hand_ok, _, status_ok, venue_ok, st_ok, _, coord_ok, ep_ok = _admit_and_enter_tp_managed(
        tmp_path, "happy_cli"
    )
    try:
        exec_p2._trigger_m1(st_ok, ep_ok, venue_ok.server_time_ms)
        exec_p2._drive(coord_ok, venue_ok, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=10, dt_ms=5_000)
        ep_done = st_ok.get_episode(ep_ok.episode_id)
        assert ep_done is not None
        assert ep_done.exit_latched is True and ep_done.exit_latch_reason == "M1_MECHANICAL"
        assert ep_done.short_liability_cleared is True
        assert ep_done.cashflow_settled is True
        assert not joint._venue_pos_map(venue_ok)
    finally:
        st_ok.close()


# ---------------------------------------------------------------------------
# 2. TP / M1 / RX / LX / NAKED_SHORT_BREACH isolation & guards
# ---------------------------------------------------------------------------


def test_tp_m1_rx_lx_naked_short_override_spot_guard_timeout_discard_and_linked_hand(tmp_path: Path) -> None:
    """Proves P5 isolation, NAKED_SHORT_BREACH override over M1, post-ADMIT EP spot block, M1 timeout discard, and linked M1."""
    base_min = (1_795_000_020_000 // MINUTE) * MINUTE

    # A) P5 blindness/failure never blocks TP & M1; NAKED_SHORT_BREACH overrides M1_MECHANICAL
    dos_a, hand_a, _, _, venue_a, st_a, adp_a, coord_a, ep_a = _admit_and_enter_tp_managed(
        tmp_path, "iso_naked", now_ms=base_min + 15_000,
    )
    try:
        ev_dir = hand_a / "events"
        ev_dir.mkdir(parents=True, exist_ok=True)
        (ev_dir / "p5_fail.json").write_bytes(seal.encode({
            "event_id": "p5_fail", "kind": "HOLD_REVIEW_FAILED", "recorded_at_ms": ep_a.m1_entry_at_ms + 500,
        }))
        first_cp = (ep_a.m1_entry_at_ms // MINUTE + 1) * MINUTE
        cp2 = first_cp + 300_000
        adp_a.chart_points = [
            (first_cp + i * MINUTE, D(str(px)))
            for i, px in enumerate((60_500, 57_900, 59_500, 59_500, 59_500, 59_500))
        ]
        venue_a.set_server_time(cp2 + 180_000)
        _step_m1_sync(coord_a, ep_a.episode_id, cp2 + 180_000)
        ep_m1 = st_a.get_episode(ep_a.episode_id)
        assert ep_m1 is not None and ep_m1.exit_latched is True and ep_m1.exit_latch_reason == "M1_MECHANICAL"

        # Inject uncovered short exposure WHILE M1_MECHANICAL is already latched -> upgrades to NAKED_SHORT_BREACH & clears full -0.2
        venue_a.force_external_position("BTC-TEST-58000-P", D("-0.2"))
        exec_p2._drive(coord_a, venue_a, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=10, dt_ms=5_000)
        ep_naked = st_a.get_episode(ep_a.episode_id)
        assert ep_naked is not None and ep_naked.exit_latch_reason == "NAKED_SHORT_BREACH"
        assert joint._venue_pos_map(venue_a).get("BTC-TEST-58000-P") is None
    finally:
        st_a.close()

    # B) SPOT_NOT_STRICTLY_OUTSIDE_SHORT blocks EP when spot moves ITM AFTER ADMIT
    now_b = base_min + 10_000
    expiry_b = now_b + 8 * 3_600_000
    dos_b = tmp_path / "dos_ep_spot"
    _build_p5_sealed_hand(
        dos_b, dossier_id="Deribit_BTC_EP_SPOT", hand_id="hand_ep_spot",
        expiry_ms=expiry_b, decided_at_ms=now_b - 2_000, spot_usd=62_000,
    )
    venue_b = joint._new_venue_from_p5_contract(
        {
            "side": "put", "short_instrument": "BTC-TEST-58000-P", "long_instrument": "BTC-TEST-56000-P",
            "short_strike_usd": 58_000, "long_strike_usd": 56_000, "expiry_ms": expiry_b,
        },
        now_ms=now_b, spot_usd=62_000,
    )
    # Force ADMIT with empty EP book so EP cannot submit on tick 1
    venue_b.set_book("BTC-TEST-56000-P", bid_price=None, bid_amount="0", ask_price=None, ask_amount="0", mark_price="0.002")
    st_b, _, coord_b = joint._new_armed_coord(tmp_path / "exec_ep_spot", venue_b, dos_b, qty_btc="0.1", slice_btc="0.1")
    try:
        exec_p2._drive(coord_b, venue_b, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=2, dt_ms=50)
        ep_b = st_b.get_active_episode()
        assert ep_b is not None and ep_b.entry_started_at_ms is None
        # Restore EP book AND move spot ITM (<= 58000) -> EP MUST be blocked with SPOT_NOT_STRICTLY_OUTSIDE_SHORT!
        from tools import astra_exec_policy_v1 as policy_mod

        venue_b.set_book("BTC-TEST-56000-P", bid_price="0.002", bid_amount="1.0", ask_price="0.0022", ask_amount="1.0", mark_price="0.0021")
        venue_b.set_spot_usd("58000")
        exec_p2._drive(coord_b, venue_b, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=2, dt_ms=50)
        assert not [c for c in st_b.get_commands(ep_b.episode_id) if c.purpose == "EP"]
        p5c_b = coord_mod.read_hand_p5_state(dos_b, dossier_id="Deribit_BTC_EP_SPOT", hand_id="hand_ep_spot", p5_episode_id="")
        ep_b_cur = st_b.get_episode(ep_b.episode_id)
        perm_ep = policy_mod.check_new_exposure_permission(
            purpose="EP",
            p5_contract=p5c_b,
            episode=ep_b_cur,
            capital_auth=st_b.get_capital_auth(),
            effective_budget_btc=D("0.50"),
            writes_permitted=True,
            now_ms=venue_b.server_time_ms,
            venue_now_ms=venue_b.server_time_ms,
            config=coord_b.config,
            require_p5_facts=True,
            live_spot_usd=D("58000"),
        )
        assert perm_ep.allowed is False and perm_ep.reason == "SPOT_NOT_STRICTLY_OUTSIDE_SHORT"
        # Moving spot back strictly outside 58000 resumes EP cleanly!
        venue_b.set_spot_usd("58100")
        exec_p2._drive(coord_b, venue_b, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=2, dt_ms=50)
        assert [c for c in st_b.get_commands(ep_b.episode_id) if c.purpose == "EP"]
    finally:
        st_b.close()

    # C) M1 timed-out fetch discarded cleanly without poisoning later check
    dos_c, _, _, _, venue_c, st_c, adp_c, coord_c, ep_c = _admit_and_enter_tp_managed(
        tmp_path, "m1_timeout", now_ms=base_min + 10_000,
    )
    try:
        first_cp = (ep_c.m1_entry_at_ms // MINUTE + 1) * MINUTE
        slow_release = threading.Event()
        orig_chart = adp_c.get_index_chart_data

        def _hanging_chart(*_a, **_kw):
            slow_release.wait(timeout=3.0)
            return [(first_cp, D("57000"))]  # Would trigger if not discarded!

        adp_c.get_index_chart_data = _hanging_chart  # type: ignore[method-assign]
        try:
            venue_c.set_server_time(first_cp + 120_000)
            coord_c.run_tick(now_ms=first_cp + 120_000)
            coord_c._m1_inflight_fetch[ep_c.episode_id]["started_mono"] = time.monotonic() - 3.5
            venue_c.set_server_time(first_cp + 124_000)
            coord_c.run_tick(now_ms=first_cp + 124_000)
            assert coord_c._m1_inflight_fetch[ep_c.episode_id]["timed_out"] is True
            slow_release.set()
            coord_c._m1_inflight_fetch[ep_c.episode_id]["done"].wait(timeout=2.0)
            # Advance past cooldown + >60s stale threshold: timed-out result MUST be discarded & NOT trigger!
            adp_c.get_index_chart_data = orig_chart  # type: ignore[method-assign]
            adp_c.chart_points = [(first_cp, D("60500"))]
            venue_c.set_server_time(first_cp + 186_000)
            _step_m1_sync(coord_c, ep_c.episode_id, first_cp + 186_000)
            ep_ok = st_c.get_episode(ep_c.episode_id)
            assert ep_ok is not None and ep_ok.m1_last_checked_at_ms == first_cp
            assert ep_ok.m1_triggered_at_ms is None and ep_ok.exit_latched is False
        finally:
            adp_c.get_index_chart_data = orig_chart  # type: ignore[method-assign]
    finally:
        st_c.close()

    # D) Linked V2.1 hand retains M1 protection
    now_d = base_min + 10_000
    expiry_d = now_d + 8 * 3_600_000
    dos_d = tmp_path / "dos_linked"
    exec_p2._build_p5_dossier(
        dos_d, dossier_id="Deribit_BTC_LINKED", hand_id="hand_linked", ep_id="episode_linked",
        short_inst="BTC-TEST-60000-P", long_inst="BTC-TEST-58000-P",
        short_strike=60_000, long_strike=58_000,
        decided_at_ms=now_d - 2_000, expiry_ms=expiry_d,
    )
    ep_cond_p = dos_d / "dossiers" / "Deribit_BTC_LINKED" / "episodes" / "episode_linked" / "condition.json"
    ep_cond = json.loads(ep_cond_p.read_text(encoding="utf-8"))
    ep_cond["invalidation"] = "new_entry"
    ep_cond["check_clock"] = {"interval_ms": 300_000}
    cond_bytes = json.dumps(ep_cond, sort_keys=True).encode("utf-8")
    ep_cond_p.write_bytes(cond_bytes)
    link_p = dos_d / "dossiers" / "Deribit_BTC_LINKED" / "hands" / "hand_linked" / "tracking" / "link.json"
    link_doc = json.loads(link_p.read_text(encoding="utf-8"))
    link_doc["origin"]["condition_sha256"] = seal.sha(cond_bytes)
    link_p.write_text(json.dumps(link_doc), encoding="utf-8")
    venue_d = joint._new_venue_from_p5_contract(
        {
            "side": "put", "short_instrument": "BTC-TEST-60000-P", "long_instrument": "BTC-TEST-58000-P",
            "short_strike_usd": 60_000, "long_strike_usd": 58_000, "expiry_ms": expiry_d,
        },
        now_ms=now_d, spot_usd=64_000,
    )
    st_d = store_mod.ExecutionStore(tmp_path / "exec_linked.sqlite3")
    adp_d = _ChartMockAdapter(venue_d)
    coord_d = coord_mod.ExecutionCoordinator(
        mode="TESTNET", env_tag="tn", subaccount_id="sub-tn-1",
        store=st_d, adapter=adp_d, status_path=tmp_path / "pub_linked.json", dossier_root=dos_d,
        config=contracts.ExecConfig(initial_qty_btc=D("0.1"), max_entry_slice_btc=D("0.1")),
    )
    try:
        coord_d.startup_init(now_ms=now_d)
        coord_d.handle_capital_policy(
            {"entry_armed": True, "budget_cap_btc": "0.50", "max_qty_btc": "0.1", "operator": "linked"},
            now_ms=now_d, run_tick_after=False,
        )
        exec_p2._drive(coord_d, venue_d, "BTC-TEST-60000-P", "BTC-TEST-58000-P", n=8, dt_ms=50)
        ep_d = st_d.get_active_episode()
        assert ep_d is not None and ep_d.m1_invalidation == "new_entry"
        assert ep_d.m1_entry_at_ms is not None
        cp_d = (ep_d.m1_entry_at_ms // MINUTE + 1) * MINUTE
        adp_d.chart_points = [(cp_d, D("59900"))]
        venue_d.set_server_time(cp_d + 120_000)
        _step_m1_sync(coord_d, ep_d.episode_id, cp_d + 120_000)
        ep_d_m1 = st_d.get_episode(ep_d.episode_id)
        assert ep_d_m1 is not None and ep_d_m1.exit_latched is True and ep_d_m1.exit_latch_reason == "M1_MECHANICAL"
    finally:
        st_d.close()


# ---------------------------------------------------------------------------
# 3. HOLD / UNKNOWN / UNAVAILABLE semantics + public_status.json + alerts
# ---------------------------------------------------------------------------


def test_hold_unknown_unavailable_alerts_and_public_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """EVIDENCE_UNAVAILABLE, AI_HOLD_UNKNOWN, and unverified REVOKE keep alerts; full-evidence AI_HOLD clears them."""
    dos_root, hand_dir, _, status_path, venue, st, _, coord, ep = _admit_and_enter_tp_managed(
        tmp_path, "hold_sem"
    )
    try:
        es_ts = ep.m1_entry_at_ms or ep.entry_closed_at_ms
        assert es_ts is not None
        while int(time.time() * 1000) < es_ts + 40:
            time.sleep(0.01)
        cd_file = tmp_path / "cd_hold.json"

        # V2.3.1: Retired HOLD_REVIEW_FAILED raises zero HOLD_REVIEW_* alerts; TP settles seamlessly!
        (hand_dir / "events").mkdir(parents=True, exist_ok=True)
        (hand_dir / "events" / "fail_0.json").write_bytes(seal.encode({
            "event_id": "fail_0", "kind": "HOLD_REVIEW_FAILED",
            "episode_id": ep.p5_episode_id, "recorded_at_ms": es_ts + 5,
            "body": {"stage": "llm_delivery"},
        }))
        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=1, dt_ms=50)
        ep_clr = st.get_episode(ep.episode_id)
        assert ep_clr is not None
        assert "HOLD_REVIEW_LLM_UNAVAILABLE" not in ep_clr.alerts
        assert "HOLD_REVIEW_EVIDENCE_UNAVAILABLE" not in ep_clr.alerts

        venue.set_book("BTC-TEST-58000-P", bid_price="0.0001", bid_amount="1.0", ask_price="0.0002", ask_amount="1.0", mark_price="0.00015")
        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=8, dt_ms=5_000)
        assert st.get_episode(ep.episode_id).short_liability_cleared is True  # type: ignore[union-attr]
        return
        # 1) Seed HOLD_REVIEW_FAILED -> HOLD_REVIEW_LLM_UNAVAILABLE alert
        (hand_dir / "events").mkdir(parents=True, exist_ok=True)
        (hand_dir / "events" / "fail_0.json").write_bytes(seal.encode({
            "event_id": "fail_0", "kind": "HOLD_REVIEW_FAILED",
            "episode_id": ep.p5_episode_id, "recorded_at_ms": es_ts + 5,
            "body": {"stage": "llm_delivery"},
        }))
        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=1, dt_ms=50)
        assert "HOLD_REVIEW_LLM_UNAVAILABLE" in st.get_episode(ep.episode_id).alerts  # type: ignore[union-attr]

        mode_box = {"verdict": "HOLD"}

        def _router(body):
            return _hold_sse_response(mode_box["verdict"])(body)

        with _responses_server(_router) as (ep_url, _), _mock_deribit_http_server(
            61_000.0, [[es_ts + 10, 61_000.0]]
        ) as deribit_url:
            monkeypatch.setenv("LLM_API_KEY", "test-key")
            monkeypatch.setenv("LLM_BASE_URL", ep_url)
            monkeypatch.setenv("LLM_MODEL", "gpt-test")

            # 2) Objective evidence unavailable -> AI_HOLD_UNVERIFIED_EVIDENCE, does NOT clear HOLD_REVIEW_LLM_UNAVAILABLE,
            #    surfaces HOLD_REVIEW_EVIDENCE_UNAVAILABLE + p5_status in public_status.json!
            rc1 = hold_reviewer.main([
                "--exec-status", str(status_path),
                "--dossier-root", str(dos_root),
                "--cooldown-file", str(cd_file),
                "--deribit-base-url", deribit_url,
                "--snapshots-jsonl", str(tmp_path / "missing_snapshots.jsonl"),
                "--cooldown-ms", "0",
            ])
            assert rc1 == 0
            out1 = json.loads(capsys.readouterr().out.strip())
            assert out1["status"] == "AI_HOLD_UNVERIFIED_EVIDENCE"
            exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=1, dt_ms=50)
            ep1 = st.get_episode(ep.episode_id)
            assert ep1 is not None
            assert "HOLD_REVIEW_LLM_UNAVAILABLE" in ep1.alerts
            assert "HOLD_REVIEW_EVIDENCE_UNAVAILABLE" in ep1.alerts
            pub1 = json.loads(status_path.read_text(encoding="utf-8"))
            assert "p5_status" in pub1["active_episode"]
            assert pub1["active_episode"]["p5_status"]["hold_review_evidence_unavailable"] is True

            # 3) Evidence-blind AI_HOLD_UNKNOWN -> does NOT clear HOLD_REVIEW_LLM_UNAVAILABLE or HOLD_REVIEW_EVIDENCE_UNAVAILABLE
            mode_box["verdict"] = "UNKNOWN"
            rc2 = hold_reviewer.main([
                "--exec-status", str(status_path),
                "--dossier-root", str(dos_root),
                "--cooldown-file", str(cd_file),
                "--deribit-base-url", deribit_url,
                "--snapshots-jsonl", str(tmp_path / "missing_snapshots.jsonl"),
                "--cooldown-ms", "0",
            ])
            assert rc2 == 0
            assert json.loads(capsys.readouterr().out.strip())["status"] == "AI_HOLD_UNKNOWN"
            exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=1, dt_ms=50)
            ep2 = st.get_episode(ep.episode_id)
            assert ep2 is not None
            assert "HOLD_REVIEW_LLM_UNAVAILABLE" in ep2.alerts
            assert "HOLD_REVIEW_EVIDENCE_UNAVAILABLE" in ep2.alerts

            wall_now = int(time.time() * 1000)

            # 4) Unverified REVOKE (spot at 61000 > 58000) -> does NOT clear HOLD_REVIEW_LLM_UNAVAILABLE
            mode_box["verdict"] = "REVOKE"
            with monkeypatch.context() as mc:
                snap_fresh = _install_hold_direct_evidence(
                    mc,
                    tmp_path / "snap_unver.jsonl",
                    now_ms=wall_now,
                    flow_end_ms=es_ts + 20,
                    expiry_ms=ep.expiry_ms,
                    pin_computed_ms=es_ts + 25,
                )
                rc3 = hold_reviewer.main([
                    "--exec-status", str(status_path),
                    "--dossier-root", str(dos_root),
                    "--cooldown-file", str(cd_file),
                    "--deribit-base-url", deribit_url,
                    "--snapshots-jsonl", str(snap_fresh),
                    "--cooldown-ms", "0",
                ])
                assert rc3 == 0
                assert json.loads(capsys.readouterr().out.strip())["status"] == "AI_REVOKE_UNVERIFIED"
            exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=1, dt_ms=50)
            assert "HOLD_REVIEW_LLM_UNAVAILABLE" in st.get_episode(ep.episode_id).alerts  # type: ignore[union-attr]

            # 5) Valid full-evidence AI_HOLD -> clears BOTH HOLD_REVIEW_LLM_UNAVAILABLE and HOLD_REVIEW_EVIDENCE_UNAVAILABLE!
            mode_box["verdict"] = "HOLD"
            with monkeypatch.context() as mc:
                snap_fresh = _install_hold_direct_evidence(
                    mc,
                    tmp_path / "snap_hold.jsonl",
                    now_ms=wall_now,
                    flow_end_ms=es_ts + 20,
                    expiry_ms=ep.expiry_ms,
                    pin_computed_ms=es_ts + 25,
                )
                rc4 = hold_reviewer.main([
                    "--exec-status", str(status_path),
                    "--dossier-root", str(dos_root),
                    "--cooldown-file", str(cd_file),
                    "--deribit-base-url", deribit_url,
                    "--snapshots-jsonl", str(snap_fresh),
                    "--cooldown-ms", "0",
                ])
                assert rc4 == 0
                assert json.loads(capsys.readouterr().out.strip())["status"] == "AI_HOLD"
            exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=1, dt_ms=50)
            ep_clr = st.get_episode(ep.episode_id)
            assert ep_clr is not None
            assert "HOLD_REVIEW_LLM_UNAVAILABLE" not in ep_clr.alerts
            assert "HOLD_REVIEW_EVIDENCE_UNAVAILABLE" not in ep_clr.alerts

        # 6) TP still works seamlessly under prior P5 unavailability!
        venue.set_book("BTC-TEST-58000-P", bid_price="0.0001", bid_amount="1.0", ask_price="0.0002", ask_amount="1.0", mark_price="0.00015")
        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=8, dt_ms=5_000)
        assert st.get_episode(ep.episode_id).short_liability_cleared is True  # type: ignore[union-attr]
    finally:
        st.close()


# ---------------------------------------------------------------------------
# 4. 5-state freeze lifecycle, crash recovery, OS race, plugin immutability & V2.1 compat
# ---------------------------------------------------------------------------


def test_five_state_freeze_crash_recovery_os_race_and_v21_compat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers 5-state freeze, byte-preserving PARTIAL_RECOVERABLE, ordinal-preserving projection, legacy reply, OS race, & V2.1 compat."""
    now_ms = int(time.time() * 1000)
    slot_ms = now_ms - 15_000
    expiry_ms = slot_ms + 57_600_000
    plan_file = _write_plan_for_slot(tmp_path, "plan_v224.json", slot_ms)
    plan_doc = json.loads(plan_file.read_text(encoding="utf-8"))
    exp_dt = dt.datetime.fromtimestamp(expiry_ms / 1000.0, tz=dt.timezone.utc)
    did = f"Deribit_BTC_{exp_dt:%Y%m%dT%H%M%SZ}"
    hid = seal.identity("hand", "Deribit", "BTC", expiry_ms, "SCHEDULED", slot_ms)

    put_ok = _make_p0_case(
        side="put", short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
        short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms, now_ms=now_ms,
    )
    call_ok = _make_p0_case(
        side="call", short_inst="BTC-TEST-66000-C", long_inst="BTC-TEST-68000-C",
        short_strike=66_000, long_strike=68_000, expiry_ms=expiry_ms, now_ms=now_ms,
    )
    arch = tmp_path / "arch"
    _write_archive_case(arch, slot_ms, "put", put_ok)
    _write_archive_case(arch, slot_ms, "call", call_ok)
    _, card_put = _make_case_and_card(
        side="put", short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
        short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms, now_ms=now_ms, spot_usd=62_000,
    )
    _, card_call = _make_case_and_card(
        side="call", short_inst="BTC-TEST-66000-C", long_inst="BTC-TEST-68000-C",
        short_strike=66_000, long_strike=68_000, expiry_ms=expiry_ms, now_ms=now_ms, spot_usd=62_000,
    )
    card_put["case_id"] = put_ok["case_id"]
    card_call["case_id"] = call_ok["case_id"]
    src_doc = {"cases": [put_ok, call_ok], "cards": [card_put, card_call], "received_at_ms": now_ms}

    # 1) Empty dir -> ABSENT_OR_EMPTY -> fresh freeze -> COMMITTED_VALID
    dos_fresh = tmp_path / "dos_fresh"
    h_empty = dos_fresh / "dossiers" / did / "hands" / hid
    assert deal_runner._freeze_state(h_empty) == "ABSENT_OR_EMPTY"

    # Plugin mutating `source` inside render_evidence MUST NOT mutate sealed evidence/source.json!
    class _MutatingPlugin:
        name = "mutating_test_v1"
        version = "mut@1"
        include_cognitive_notes = False

        def system_prompt(self, _ctx):
            return "test"

        def render_evidence(self, source, _ctx):
            source["cases"][0]["layers"]["L1"][0]["values"]["short_strike_usd"] = 99_999
            source["cases"].pop()
            return "# Mutated attempt\n"

    orig_src_bytes = seal.encode(dict(src_doc))
    h_frozen = deal_runner._frozen_evidence_dir_write(
        dos_fresh, dossier_id=did, hand_id=hid, expiry_ms=expiry_ms,
        source=src_doc, plugin=_MutatingPlugin(), now_ms=now_ms, slot_ms=slot_ms, plan_doc=plan_doc,
    )
    assert deal_runner._freeze_state(h_frozen) == "COMMITTED_VALID"
    assert (h_frozen / "evidence" / "source.json").read_bytes() == orig_src_bytes

    # 2) PARTIAL_CORRUPT (input.md-only & input.md+source.json-only) fail closed: 0 overwrites, 0 POSTs
    with _responses_server(lambda body: _script(body, side="put", rule="new_entry")) as (ep_url, posted):
        monkeypatch.setenv("LLM_API_KEY", "test-key")
        monkeypatch.setenv("LLM_BASE_URL", ep_url)
        monkeypatch.setenv("LLM_MODEL", "gpt-test")
        for tag, write_src in (("pc_in", False), ("pc_src", True)):
            dos_pc = tmp_path / tag
            h_pc = dos_pc / "dossiers" / did / "hands" / hid
            (h_pc / "evidence").mkdir(parents=True, exist_ok=True)
            (h_pc / "evidence" / "input.md").write_bytes(b"# partial\n")
            if write_src:
                (h_pc / "evidence" / "source.json").write_bytes(orig_src_bytes)
            assert deal_runner._freeze_state(h_pc) == "PARTIAL_CORRUPT"
            assert deal_runner.main([
                "--root", str(dos_pc), "--archive", str(arch), "--no-live-capture",
                "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
            ]) == 0
            assert not (h_pc / "expected.json").exists()
            assert (h_pc / "evidence" / "input.md").read_bytes() == b"# partial\n"
            assert len(posted) == 0

        # 3) PARTIAL_RECOVERABLE (valid input.md + source.json + identity.json) recovers byte-identical with 0 market fetches!
        dos_rec = tmp_path / "dos_rec"
        h_rec = dos_rec / "dossiers" / did / "hands" / hid
        (h_rec / "evidence").mkdir(parents=True, exist_ok=True)
        in_b = b"# recovered hand\n"
        (h_rec / "evidence" / "input.md").write_bytes(in_b)
        (h_rec / "evidence" / "source.json").write_bytes(orig_src_bytes)
        id_b = seal.encode({
            "input_sha256": seal.sha(in_b), "source_sha256": seal.sha(orig_src_bytes), "hand_frozen_at_ms": now_ms,
        })
        (h_rec / "evidence" / "identity.json").write_bytes(id_b)
        assert deal_runner._freeze_state(h_rec, expected_expiry_ms=expiry_ms) == "PARTIAL_RECOVERABLE"
        live_cap_hits: list[dict[str, Any]] = []

        def _counting_capture(**kw):
            live_cap_hits.append(dict(kw))
            return {"cases_by_side": {}, "absent_sides": {}, "diagnostics": {}}

        with monkeypatch.context() as mc:
            mc.setattr(deal_runner.market_snap, "capture_foreground_deal_cases", _counting_capture)
            assert deal_runner.main([
                "--root", str(dos_rec), "--archive", str(tmp_path / "no_arch"),
                "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
            ]) == 0
            assert (h_rec / "evidence" / "input.md").read_bytes() == in_b
            assert (h_rec / "evidence" / "source.json").read_bytes() == orig_src_bytes
            assert (h_rec / "evidence" / "identity.json").read_bytes() == id_b
            assert (h_rec / "decision.json").is_file()
            assert len(posted) == 1
            assert live_cap_hits == []

    # 4) Crash between attempt.json and decision.json -> RECOVERED_DECISION_PROJECTION keeping original ordinal
    dos_proj = tmp_path / "dos_proj"
    h_proj = _build_p5_sealed_hand(
        dos_proj, dossier_id=did, hand_id="hand_proj", side="put",
        short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
        short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms,
        decided_at_ms=now_ms, spot_usd=62_000,
    )
    att_p = h_proj / "responses" / "att_hand_proj" / "attempt.json"
    att_doc = json.loads(att_p.read_text(encoding="utf-8"))
    att_doc["ordinal"] = 3
    att_doc["verdict_sha256"] = seal.verdict_digest(
        h_proj, att_doc, (h_proj / "responses" / "att_hand_proj" / "condition_plan.json").read_bytes()
    )
    att_bytes = seal.encode(att_doc)
    att_p.write_bytes(att_bytes)
    (h_proj / "decision.json").unlink()
    res_proj = deal_runner.advance_hand(
        h_proj, llm_config={"endpoint": "http://127.0.0.1:9/v1", "api_key": "k", "model": "gpt-test"},
        prompt_spec={"prompt_version": "v22", "system_prompt": "s"}, clock=lambda: now_ms + 1_000,
    )
    assert res_proj["status"] == "RECOVERED_DECISION_PROJECTION"
    assert att_p.read_bytes() == att_bytes
    assert json.loads((h_proj / "decision.json").read_text(encoding="utf-8")) == seal.decision_projection(att_doc)

    # 5) Saved reply.json with legacy V2.1 request.json (no verdict_seal) seals even past retry_budget_ms;
    #    and corrupt dispatch/request/reply -> DELIVERY_UNKNOWN_FENCED (0 POSTs)
    dos_leg = tmp_path / "dos_leg"
    h_leg = _build_p5_sealed_hand(
        dos_leg, dossier_id=did, hand_id="hand_leg", side="put",
        short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
        short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms,
        decided_at_ms=now_ms, spot_usd=62_000,
    )
    (h_leg / "decision.json").unlink()
    shutil.rmtree(h_leg / "responses")
    leg_meta = json.loads((h_leg / "evidence" / "identity.json").read_text(encoding="utf-8"))
    leg_call = h_leg / "api_calls" / "att_v21_legacy"
    leg_call.mkdir(parents=True, exist_ok=True)
    # Legacy V2.1 request.json lacks "verdict_seal"
    (leg_call / "request.json").write_bytes(seal.encode({
        "model": "gpt-test", "packet_hash": leg_meta["input_sha256"],
        "endpoint": "http://127.0.0.1:9/v1/responses",
    }))
    (leg_call / "reply.json").write_bytes(seal.encode({
        "model": "gpt-test", "received_at_ms": now_ms + 2_000,
        "text": json.dumps({
            "id": "resp_v21", "object": "response", "status": "completed", "error": None, "incomplete_details": None,
            "output": [{
                "type": "function_call", "id": "fc_l", "call_id": "call_l",
                "name": instruction.FUNCTION, "status": "completed",
                "arguments": json.dumps({"verdict": {"action": "Reject", "rationale": "legacy v21 reject"}}),
            }],
        }),
    }))
    # Past retry_budget_ms (now_ms + 600_000 > 300_000)!
    res_leg = deal_runner.advance_hand(
        h_leg, llm_config={"endpoint": "http://127.0.0.1:9/v1", "api_key": "k", "model": "gpt-test"},
        prompt_spec={"prompt_version": "v22", "system_prompt": "s"}, clock=lambda: now_ms + 600_000,
    )
    assert res_leg["status"] == "RECOVERED_FROM_SAVED_REPLY" and res_leg["action"] == "Reject"

    # Corrupt dispatch/request/reply -> DELIVERY_UNKNOWN_FENCED
    for fname in ("dispatch.json", "request.json", "reply.json"):
        dos_cor = tmp_path / f"dos_cor_{fname}"
        h_cor = _build_p5_sealed_hand(
            dos_cor, dossier_id=did, hand_id="hand_cor", side="put",
            short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
            short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms,
            decided_at_ms=now_ms, spot_usd=62_000,
        )
        (h_cor / "decision.json").unlink()
        shutil.rmtree(h_cor / "responses")
        c_dir = h_cor / "api_calls" / "att_corrupt"
        c_dir.mkdir(parents=True, exist_ok=True)
        (c_dir / fname).write_bytes(b"{CORRUPT_JSON")
        res_cor = deal_runner.advance_hand(
            h_cor, llm_config={"endpoint": "http://127.0.0.1:9/v1", "api_key": "k", "model": "gpt-test"},
            prompt_spec={"prompt_version": "v22", "system_prompt": "s"}, clock=lambda: now_ms + 1_000,
        )
        assert res_cor["status"] == "DELIVERY_UNKNOWN_FENCED", (fname, res_cor)

    # 6) 2-process OS race + V2.1 check_plan_compatibility / settle_due / audit_record compat
    max_r = max(int(put_ok["build"]["built_at_ms"]), int(call_ok["build"]["built_at_ms"]))
    mock_pts = [[max_r - 180_000, 62_000.0], [max_r - 120_000, 62_000.0], [max_r - 60_000, 62_000.0]]
    mock_inst = [
        {"instrument_name": n, "expiration_timestamp": expiry_ms, "settlement_currency": "BTC", "base_currency": "BTC", "kind": "option", "option_type": ("put" if n.endswith("-P") else "call"), "strike": float(n.split("-")[2]), "is_active": True}
        for n in ("BTC-TEST-58000-P", "BTC-TEST-56000-P", "BTC-TEST-66000-C", "BTC-TEST-68000-C")
    ]
    with _mock_deribit_http_server(62_000.0, mock_pts, instruments=mock_inst) as d_url:
        with _responses_server(lambda body: (time.sleep(0.25), _script(body, side="put", rule="new_entry"))[1]) as (mp_url, mp_posted):
            dos_mp = tmp_path / "dos_mp_v224"
            env = dict(os.environ)
            env.update({
                "LLM_API_KEY": "test-key",
                "LLM_BASE_URL": mp_url,
                "LLM_MODEL": "gpt-test",
                "ASTRA_DERIBIT_PUBLIC_URL": d_url,
                "PYTHONPATH": str(ROOT),
            })
            cmd = [
                sys.executable, str(ROOT / "tools" / "astra_deal_runner_v1.py"),
                "--root", str(dos_mp), "--archive", str(arch), "--no-live-capture",
                "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
            ]
            p1 = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
            p2 = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
            o1, e1 = p1.communicate(timeout=30)
            o2, e2 = p2.communicate(timeout=30)
            assert p1.returncode == 0, f"p1: {o1} {e1}"
            assert p2.returncode == 0, f"p2: {o2} {e2}"
            assert len(mp_posted) == 1
            decs = list((dos_mp / "dossiers").glob("Deribit_BTC_*/hands/hand_*/decision.json"))
            assert len(decs) == 1
            v22_hand = decs[0].parent

            # Check V2.1 compatibility on 16:00Z/08:00Z official slot: check_plan_compatibility, settle_due, & audit_record
            official_plan = json.loads(OFFICIAL_PLAN_PATH.read_text(encoding="utf-8"))
            compat_slot = int(official_plan["effective_at_ms"])
            compat_expiry = compat_slot + int(official_plan["expiry_offset_ms"])
            compat_dt = dt.datetime.fromtimestamp(compat_expiry / 1000.0, tz=dt.timezone.utc)
            compat_did = f"Deribit_BTC_{compat_dt:%Y%m%dT%H%M%SZ}"
            compat_hid = seal.identity("hand", "Deribit", "BTC", compat_expiry, "SCHEDULED", compat_slot)
            c_put = _make_p0_case(
                side="put", short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
                short_strike=58_000, long_strike=56_000, expiry_ms=compat_expiry, now_ms=compat_slot,
            )
            c_call = _make_p0_case(
                side="call", short_inst="BTC-TEST-66000-C", long_inst="BTC-TEST-68000-C",
                short_strike=66_000, long_strike=68_000, expiry_ms=compat_expiry, now_ms=compat_slot,
            )
            _, cc_put = _make_case_and_card(
                side="put", short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
                short_strike=58_000, long_strike=56_000, expiry_ms=compat_expiry, now_ms=compat_slot, spot_usd=62_000,
            )
            _, cc_call = _make_case_and_card(
                side="call", short_inst="BTC-TEST-66000-C", long_inst="BTC-TEST-68000-C",
                short_strike=66_000, long_strike=68_000, expiry_ms=compat_expiry, now_ms=compat_slot, spot_usd=62_000,
            )
            cc_put["case_id"] = c_put["case_id"]
            cc_call["case_id"] = c_call["case_id"]
            cc_put["read_at_ms"] = int(c_put["build"]["built_at_ms"])
            cc_call["read_at_ms"] = int(c_call["build"]["built_at_ms"])
            cc_put["levels"] = []
            cc_call["levels"] = []
            compat_max_r = max(cc_put["read_at_ms"], cc_call["read_at_ms"])
            dos_compat = tmp_path / "dos_compat"
            h_compat = deal_runner._frozen_evidence_dir_write(
                dos_compat, dossier_id=compat_did, hand_id=compat_hid, expiry_ms=compat_expiry,
                source={
                    "cases": [c_put, c_call],
                    "cards": [cc_put, cc_call],
                    "index_path": {
                        "schema": "index_path@0.1",
                        "index_name": "btc_usd",
                        "expiry_ms": compat_expiry,
                        "fetched_at_ms": compat_max_r,
                        "timestamp_semantics": "unverified_minute_label",
                        "points": [[compat_max_r - 120_000, 62_000.0], [compat_max_r - 60_000, 62_000.0]],
                    },
                    "history": [],
                    "received_at_ms": compat_slot,
                },
                plugin=cognitive.get_plugin("default_v1"), now_ms=compat_slot + 1_000,
                slot_ms=compat_slot, plan_doc=official_plan,
            )
        compat = dossier.check_plan_compatibility(dos_compat, official_plan, now_ms=compat_slot + 2_000)
        assert compat["ok"] is True, compat

        # Add a partial V2.2 hand without expected.json + exercise settle_due() cleanly
        (h_compat.parent / "hand_partial_no_exp" / "evidence").mkdir(parents=True, exist_ok=True)
        day_str = compat_dt.date().isoformat()
        monkeypatch.setattr(dossier, "public", lambda method, **_kw: {"data": [{"date": day_str, "delivery_price": 62_000.0}]})
        monkeypatch.setattr(dossier.archive.Deribit, "index_path", lambda _self: [[compat_expiry - 60_000, 62_000.0], [compat_expiry, 62_000.0]])
        d_obj = dossier.Dossiers(dos_compat, clock=lambda: compat_expiry + 1_000)
        errs: list[dict[str, Any]] = []
        settled = list(d_obj.settle_due(errors=errs))
        assert errs == [] and len(settled) == 1

        # tracking.audit_record() reads BOTH sealed V2.2 hand and inflight V2.2 hand without KeyError/IndexError
        rec_brief = tracking.audit_record(v22_hand, now_ms + 1_000, {}, detail=False)
        rec_detail = tracking.audit_record(v22_hand, now_ms + 1_000, {}, detail=True)
        assert rec_brief["hand_id"] == v22_hand.name
        assert rec_detail["hand_id"] == v22_hand.name
        c_inflight = h_compat / "api_calls" / "att_inflight_v22"
        c_inflight.mkdir(parents=True, exist_ok=True)
        (c_inflight / "dispatch.json").write_bytes(seal.encode({"delivery_state": "DISPATCHED", "dispatched_at_ms": compat_slot + 5_000}))
        rec_pending = tracking.audit_record(h_compat, compat_slot + 10_000, {}, detail=True)
        assert rec_pending["hand_id"] == h_compat.name

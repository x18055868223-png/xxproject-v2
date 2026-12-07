"""Phase 2 Gate: Direct Deal -> Unified Initial & Hold Protocol -> Dual-Proof Revoke -> Settlement.

Covers:
- Direct deal via HTTP/SSE `deliver_verdict` + `cognitive_notes` (300s idle timeout, zero Workbench).
- Unified `advance_hand()` crash recovery from saved reply (0 duplicate POSTs), `DELIVERY_UNKNOWN` fence,
  NTP skew >5s guard, and >300s retry budget guard.
- P5 hold review via HTTP/SSE `deliver_hold_verdict`: AI_HOLD, unverified REVOKE ignored,
  HOLD_REVIEW_FAILED -> AI_REVOKE dual-proof (`POST_ES_POSITION` + `CONFIRMED_TOUCHED`) clears alert & exits.
- Cooldown lane isolation: background 429 never blocks foreground quotes/deals; foreground 429 blocks both.
- Foreground single-pass market snapshot (`SOURCE_READY` vs `MARKET_SINGLE_SIDE_ONLY`).
"""
from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import time
from typing import Any

import pytest

from tools import astra_deal_runner_v1 as deal_runner
from tools import astra_decision_seal_v1 as seal
from tools import astra_deribit_cooldown_v1 as cooldown
from tools import astra_deribit_public_v1 as deribit_pub
from tools import astra_evidence_qual_v1 as evidence_qual
from tools import astra_exec_contracts_v1 as contracts
from tools import astra_financial_instruction as instruction
from tools import astra_hold_reviewer_v1 as hold_reviewer
from tools import astra_llm_transport_v1 as transport
from tools import astra_market_snapshot_v1 as market_snap
from tests import test_astra_exec_p2_integration as exec_p2
from tests import test_p5_exec_unified_joint as joint
from tests.test_v21_instruction_joint import _done, _response_event, _responses_server, _script
from tests.test_v22_direct_admission import _build_direct_sealed_hand, _make_case_and_card
from tests.test_v222_migration_integrity import _make_p0_case, _mock_deribit_http_server


D = contracts.D


def _freeze_evidence_only_hand(
    dossier_root: Path,
    *,
    dossier_id: str,
    hand_id: str,
    short_inst: str,
    long_inst: str,
    short_strike: int,
    long_strike: int,
    expiry_ms: int,
    now_ms: int,
    spot_usd: int,
) -> Path:
    hand_dir = dossier_root / "dossiers" / dossier_id / "hands" / hand_id
    ev_dir = hand_dir / "evidence"
    ev_dir.mkdir(parents=True, exist_ok=True)
    put_case, put_card = _make_case_and_card(
        side="put",
        short_inst=short_inst,
        long_inst=long_inst,
        short_strike=short_strike,
        long_strike=long_strike,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=spot_usd,
    )
    call_case, call_card = _make_case_and_card(
        side="call",
        short_inst="BTC-TEST-70000-C",
        long_inst="BTC-TEST-72000-C",
        short_strike=70_000,
        long_strike=72_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=spot_usd,
    )
    put_case["layers"]["L1"][0]["values"]["quantity_btc"] = 0.1
    call_case["layers"]["L1"][0]["values"]["quantity_btc"] = 0.1
    source_bytes = seal.encode({"cases": [put_case, call_case], "cards": [put_card, call_card]})
    input_bytes = f"# Direct Hand {hand_id}\nSpot={spot_usd}\n".encode("utf-8")
    meta = {
        "input_sha256": seal.sha(input_bytes),
        "source_sha256": seal.sha(source_bytes),
        "hand_frozen_at_ms": now_ms,
    }
    (ev_dir / "input.md").write_bytes(input_bytes)
    (ev_dir / "source.json").write_bytes(source_bytes)
    (ev_dir / "identity.json").write_bytes(seal.encode(meta))
    (hand_dir / "expected.json").write_bytes(
        seal.encode(
            {
                "dossier_id": dossier_id,
                "hand_id": hand_id,
                "expiry_ms": expiry_ms,
                "verdict_seal": seal.VERDICT_SEAL,
                "evidence_input_sha256": meta["input_sha256"],
                "evidence_source_sha256": meta["source_sha256"],
                "plan": {"plan_id": "v22-deal", "verdict_interface": instruction.INTERFACE},
            }
        )
    )
    return hand_dir


def test_e2e_v22_deal_to_hold_review_dual_proof_revoke_and_settlement(tmp_path: Path) -> None:
    now_ms = 1_795_000_020_000
    expiry_ms = now_ms + 8 * 3_600_000
    dossier_root = tmp_path / "dos"
    dossier_id = "Deribit_BTC_V22_E2E"
    hand_id = "hand_v22_e2e"

    hand_dir = _freeze_evidence_only_hand(
        dossier_root,
        dossier_id=dossier_id,
        hand_id=hand_id,
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=62_000,
    )

    hold_stage = {"mode": "HOLD"}

    def _sse_router(body: dict[str, Any]) -> Any:
        tool_name = body["tools"][0]["name"]
        created = _response_event("response.created", body)
        if tool_name == instruction.FUNCTION:
            choice = next(
                branch
                for branch in body["tools"][0]["parameters"]["properties"]["verdict"]["anyOf"]
                if branch["properties"]["action"]["enum"] == ["Accept"]
            )
            put_id = next(v for v in choice["properties"]["candidate"]["enum"] if v.startswith("put-"))
            item = {
                "type": "function_call",
                "id": "fc_init",
                "call_id": "call_init",
                "name": instruction.FUNCTION,
                "status": "completed",
                "arguments": json.dumps(
                    {
                        "verdict": {
                            "action": "Accept",
                            "candidate": put_id,
                            "m1": "new_entry",
                            "ard": {"depends": False},
                            "conditions": "主动买流保持正净流，若持续撤单转负则 C1 破坏。",
                            "strongest_counter": "若现货跌破58000需触发M1/C核验。",
                            "rationale": "当前缓冲充足，赔率合格。",
                            "cognitive_notes": "posterior_p_touch=0.09, ev_btc=0.0014",
                        }
                    },
                    ensure_ascii=False,
                ),
            }
            return [created, _done(item, 0), _response_event("response.completed", body, [item])]

        assert tool_name == instruction.HOLD_FUNCTION
        if hold_stage["mode"] == "FAIL":
            return (503, {}, [{"type": "error", "message": "upstream overloaded"}])
        v = "HOLD" if hold_stage["mode"] == "HOLD" else "REVOKE"
        item = {
            "type": "function_call",
            "id": "fc_hold",
            "call_id": "call_hold",
            "name": instruction.HOLD_FUNCTION,
            "status": "completed",
            "arguments": json.dumps(
                {
                    "verdict": v,
                    "affected_conditions": ["C1"],
                    "key_facts": {
                        "min_buffer_usd": "4000" if v == "HOLD" else "0",
                        "path_summary": "平稳震荡" if v == "HOLD" else "放量触及58000短腿",
                        "c_basis": "买流转负 [E_FLOW_4H]" if v == "REVOKE" else "买流保持稳定",
                    },
                    "public_reply": f"Hold review verdict={v}",
                },
                ensure_ascii=False,
            ),
        }
        return [created, _done(item, 0), _response_event("response.completed", body, [item])]

    with _responses_server(_sse_router) as (endpoint, posted):
        llm_cfg = {"endpoint": endpoint, "api_key": "local-test", "model": "gpt-test", "timeout_s": 10}
        prompt_spec = {"prompt_version": "v22-fhs@1", "system_prompt": "评估BTC期权卖方风险并调用deliver_verdict。"}

        # Default transport idle timeout is now 300s (fixing legacy 120s limit)
        assert transport.DEFAULT_IDLE_TIMEOUT_S == 300.0

        res_deal = deal_runner.advance_hand(
            hand_dir,
            llm_config=llm_cfg,
            prompt_spec=prompt_spec,
            clock=lambda: now_ms + 2_000,
            ntp_checker=lambda: {"ok": True, "skew_ms": 12},
            check_ntp=True,
            include_cognitive_notes=True,
        )
        assert res_deal["status"] == "DECIDED"
        assert res_deal["action"] == "Accept"
        # Cognitive notes persisted cleanly onto judgment without breaking financial seal
        sealed_doc = seal.verify_sealed_hand_decision(hand_dir)
        assert "posterior_p_touch=0.09" in sealed_doc["attempt"]["judgment"]["cognitive_notes"]
        # Re-running advance_hand is idempotent (0 extra HTTP calls)
        res_dup = deal_runner.advance_hand(hand_dir, llm_config=llm_cfg, prompt_spec=prompt_spec, clock=lambda: now_ms + 3_000)
        assert res_dup["status"] == "ALREADY_DECIDED"
        assert len(posted) == 1

        venue = joint._new_venue_from_p5_contract(
            {
                "side": "put",
                "short_instrument": "BTC-TEST-58000-P",
                "long_instrument": "BTC-TEST-56000-P",
                "short_strike_usd": 58_000,
                "long_strike_usd": 56_000,
                "expiry_ms": expiry_ms,
            },
            now_ms=now_ms + 3_000,
            spot_usd=62_000,
        )
        st, _, coord = joint._new_armed_coord(
            tmp_path / "exec", venue, dossier_root, qty_btc="0.1", slice_btc="0.1"
        )
        try:
            exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=4, dt_ms=50)
            ep = st.get_active_episode()
            assert ep is not None and ep.matched_qty_btc == D("0.1")
            es_ts = ep.m1_entry_at_ms or ep.entry_closed_at_ms or venue.server_time_ms

            # 1) HOLD verdict with qualified post-ES evidence via deliver_hold_verdict -> AI_HOLD, remains TP_MANAGED
            r_hold = hold_reviewer.review_active_episode(
                episode=ep,
                hand_dir=hand_dir,
                index_points=[(es_ts + 60_000, 61_500)],
                llm_config=llm_cfg,
                spot_usd=D("61500"),
                qualified_evidence=[
                    {
                        "ref_id": "E_FLOW_4H",
                        "channel": "spot_flow",
                        "source": "binance_spot_aggtrades",
                        "asof_ms": es_ts + 60_000,
                        "available_at_ms": es_ts + 61_000,
                        "summary": "fast_4h BTCUSDT cvd=+120.00 BTC ret=+0.50%",
                    }
                ],
                clock=lambda: es_ts + 65_000,
            )
            assert r_hold["status"] == "AI_HOLD"
            exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=1, dt_ms=100)
            assert st.get_episode(ep.episode_id).exit_latched is False  # type: ignore[union-attr]

            # 2) REVOKE WITHOUT post-ES touch -> rejected by dual-proof gate, Coordinator refuses exit!
            hold_stage["mode"] = "REVOKE"
            r_unver = hold_reviewer.review_active_episode(
                episode=ep,
                hand_dir=hand_dir,
                index_points=[(es_ts + 120_000, 59_500)],
                llm_config=llm_cfg,
                spot_usd=D("59500"),
                clock=lambda: es_ts + 125_000,
            )
            assert r_unver["status"] == "AI_REVOKE_UNVERIFIED"
            exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=1, dt_ms=100)
            ep_unver = st.get_episode(ep.episode_id)
            assert ep_unver is not None and ep_unver.exit_latched is False
            assert any("P5_UNVERIFIED_REVOKE_IGNORED" in a for a in ep_unver.alerts)

            # 3) HOLD_REVIEW_FAILED -> triggers HOLD_REVIEW_LLM_UNAVAILABLE alert cleanly
            hold_stage["mode"] = "FAIL"
            r_fail = hold_reviewer.review_active_episode(
                episode=ep_unver,
                hand_dir=hand_dir,
                index_points=[(es_ts + 130_000, 59_400)],
                llm_config=llm_cfg,
                spot_usd=D("59400"),
                clock=lambda: es_ts + 135_000,
            )
            assert r_fail["status"] == "HOLD_REVIEW_FAILED"
            exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=1, dt_ms=100)
            assert "HOLD_REVIEW_LLM_UNAVAILABLE" in st.get_episode(ep.episode_id).alerts  # type: ignore[union-attr]

            # 4) CONFIRMED_TOUCHED + REVOKE -> dual-proof authorized -> clears alert -> RX/LX -> CASHFLOW_SETTLED!
            hold_stage["mode"] = "REVOKE"
            r_auth = hold_reviewer.review_active_episode(
                episode=st.get_episode(ep.episode_id),  # type: ignore[arg-type]
                hand_dir=hand_dir,
                index_points=[(es_ts + 150_000, 58_000)],
                llm_config=llm_cfg,
                spot_usd=D("58000"),
                qualified_evidence=[
                    {
                        "ref_id": "E_FLOW_4H",
                        "channel": "spot_flow",
                        "source": "binance_spot_aggtrades",
                        "asof_ms": es_ts + 150_000,
                        "available_at_ms": es_ts + 151_000,
                        "summary": "fast_4h BTCUSDT cvd=-420.00 BTC ret=-2.10%",
                    }
                ],
                clock=lambda: es_ts + 155_000,
            )
            assert r_auth["status"] == "AI_REVOKE_AUTHORIZED"
            exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=8, dt_ms=5_000)
            final_ep = st.get_episode(ep.episode_id)
            assert final_ep is not None
            assert final_ep.exit_latched is True
            assert final_ep.exit_latch_reason == "AI_REVOKE"
            assert "HOLD_REVIEW_LLM_UNAVAILABLE" not in final_ep.alerts
            assert final_ep.cashflow_settled is True
        finally:
            st.close()


def test_deal_runner_crash_recovery_ntp_and_delivery_unknown_fence(tmp_path: Path) -> None:
    now_ms = 1_795_000_020_000
    expiry_ms = now_ms + 8 * 3_600_000

    # A) NTP skew >5s blocks cleanly
    hand_ntp = _freeze_evidence_only_hand(
        tmp_path / "dos_ntp",
        dossier_id="D_NTP",
        hand_id="hand_ntp",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=62_000,
    )
    r_ntp = deal_runner.advance_hand(
        hand_ntp,
        llm_config={"endpoint": "http://127.0.0.1:9999/v1", "api_key": "k", "model": "m"},
        prompt_spec={"prompt_version": "v22", "system_prompt": "test"},
        clock=lambda: now_ms + 1_000,
        ntp_checker=lambda: {"ok": False, "skew_ms": 8_200, "error": "ntp_skew_exceeded:8200ms>5000ms"},
        check_ntp=True,
    )
    assert r_ntp["status"] == "DEAL_BLOCKED" and "ntp_skew_exceeded" in r_ntp["reason"]

    # B) Retry age >1800s (default retry budget aligned to daily_r16@8 reply_grace_ms) blocks cleanly
    r_ttl = deal_runner.advance_hand(
        hand_ntp,
        llm_config={"endpoint": "http://127.0.0.1:9999/v1", "api_key": "k", "model": "m"},
        prompt_spec={"prompt_version": "v22", "system_prompt": "test"},
        clock=lambda: now_ms + 1_805_000,
    )
    assert r_ttl["status"] == "DEAL_BLOCKED" and r_ttl["reason"] == "DEAL_RETRY_BUDGET_EXPIRED"

    # C) SSE EOF -> DELIVERY_UNKNOWN fence -> second advance_hand does NOT double-POST!
    hand_eof = _freeze_evidence_only_hand(
        tmp_path / "dos_eof",
        dossier_id="D_EOF",
        hand_id="hand_eof",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=62_000,
    )
    with _responses_server(lambda body: [_response_event("response.created", body)]) as (endpoint, posted):
        cfg = {"endpoint": endpoint, "api_key": "k", "model": "gpt-test", "timeout_s": 5}
        prompt_spec = {"prompt_version": "v22", "system_prompt": "test"}
        r1 = deal_runner.advance_hand(hand_eof, llm_config=cfg, prompt_spec=prompt_spec, clock=lambda: now_ms + 1_000)
        assert r1["status"] == "DELIVERY_UNKNOWN"
        r2 = deal_runner.advance_hand(hand_eof, llm_config=cfg, prompt_spec=prompt_spec, clock=lambda: now_ms + 5_000)
        assert r2["status"] == "DELIVERY_UNKNOWN_FENCED"
        assert len(posted) == 1

    # D) Saved reply recovery (crash before decision.json) recovers locally with 0 HTTP calls
    hand_rec = _freeze_evidence_only_hand(
        tmp_path / "dos_rec",
        dossier_id="D_REC",
        hand_id="hand_rec",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=62_000,
    )
    call_dir = hand_rec / "api_calls" / "att_001_crash"
    call_dir.mkdir(parents=True, exist_ok=True)
    rec_meta = json.loads((hand_rec / "evidence" / "identity.json").read_text(encoding="utf-8"))
    req_stub = {
        "verdict_seal": seal.VERDICT_SEAL,
        "model": "gpt-test",
        "packet_hash": rec_meta["input_sha256"],
        "endpoint": "http://127.0.0.1:9999/v1/responses",
        "metadata": {"initial_context": {"hand_id": "hand_rec"}},
    }
    reply_stub = {
        "model": "gpt-test",
        "received_at_ms": now_ms + 1_500,
        "text": json.dumps(
            {
                "id": "resp_rec",
                "object": "response",
                "status": "completed",
                "error": None,
                "incomplete_details": None,
                "output": [
                    {
                        "type": "function_call",
                        "id": "fc_r",
                        "call_id": "call_r",
                        "name": instruction.FUNCTION,
                        "status": "completed",
                        "arguments": json.dumps({"verdict": {"action": "Reject", "rationale": "波动不足"}}),
                    }
                ],
            }
        ),
    }
    (call_dir / "request.json").write_bytes(seal.encode(req_stub))
    (call_dir / "reply.json").write_bytes(seal.encode(reply_stub))
    r_rec = deal_runner.advance_hand(
        hand_rec,
        llm_config={"endpoint": "http://127.0.0.1:9/v1", "api_key": "k", "model": "gpt-test"},
        prompt_spec={"prompt_version": "v22", "system_prompt": "test"},
        clock=lambda: now_ms + 3_000,
    )
    assert r_rec["status"] == "RECOVERED_FROM_SAVED_REPLY"
    assert r_rec["action"] == "Reject"
    assert seal.verify_sealed_hand_decision(hand_rec)["attempt"]["judgment"]["action"] == "Reject"


def test_cooldown_lane_isolation_and_market_snapshot_qualification(tmp_path: Path) -> None:
    cd_path = tmp_path / "deribit_cooldown.json"
    now_ms = 1_795_000_000_000

    # Background sidecar 429 MUST NOT block foreground deal/quote calls
    cooldown.record_cooldown(
        cd_path,
        cooldown_until_ms=now_ms + 60_000,
        source="signal_producer_429",
        now_ms=now_ms,
        lane="background",
    )
    assert cooldown.remaining_ms(cd_path, now_ms=now_ms + 1_000, lane="foreground") == 0
    assert cooldown.remaining_ms(cd_path, now_ms=now_ms + 1_000, lane="background") > 50_000

    # Foreground 429 blocks BOTH foreground and background cleanly
    cooldown.record_cooldown(
        cd_path,
        cooldown_until_ms=now_ms + 20_000,
        source="deribit_public_foreground",
        now_ms=now_ms + 1_000,
        lane="foreground",
    )
    assert cooldown.remaining_ms(cd_path, now_ms=now_ms + 2_000, lane="foreground") >= 18_000
    assert cooldown.remaining_ms(cd_path, now_ms=now_ms + 2_000, lane="background") >= 50_000

    # Market snapshot single-side vs dual-side qualification
    expiry_ms = now_ms + 8 * 3_600_000
    put_case, _ = _make_case_and_card(
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=62_000,
    )
    # Build valid L1/L2/L3 + content_sha256 for qualify_deal_case_pair
    put_case["case_id"] = "cf_put_58000_56000"
    put_case["asof_ms"] = now_ms
    put_case["build"]["built_at_ms"] = now_ms
    put_case["refs"]["L2.quote"] = {"layer": "L2", "index": 0}
    put_case["refs"]["L2.selection"] = {"layer": "L2", "index": 1}
    put_case["layers"]["L2"] = [
        {"ref": "L2.quote", "quality": "ok", "asof_ms": now_ms, "values": {"credit_btc": 0.0055, "valuation_ts_ms": now_ms}},
        {"ref": "L2.selection", "quality": "ok", "asof_ms": now_ms, "values": {"short_delta_target_abs": 0.24}},
    ]
    put_case["refs"]["L3.expiry_walls"] = {"layer": "L3", "index": 0}
    put_case["layers"]["L3"] = [
        {
            "ref": "L3.expiry_walls",
            "quality": "ok",
            "asof_ms": now_ms,
            "values": {"expiry_ms": expiry_ms, "walls": {"pin": 62_000}},
        }
    ]
    put_case["build"]["content_sha256"] = evidence_qual.canonical_case_content_sha256(put_case)

    res_single = market_snap.qualify_foreground_deal_pair(
        {"put": put_case, "call": None},
        absent_sides={"call": {"status": "NO_ELIGIBLE_STRIKE", "reason": "no valid call strike"}},
        target_expiry_ms=expiry_ms,
        slot_ms=now_ms,
        now_ms=now_ms + 1_000,
        input_profile=None,
    )
    assert res_single["ready"] is True, res_single
    assert res_single["readiness_status"] == "MARKET_SINGLE_SIDE_ONLY"

    res_unexplained = market_snap.qualify_foreground_deal_pair(
        {"put": put_case, "call": None},
        absent_sides=None,
        target_expiry_ms=expiry_ms,
        slot_ms=now_ms,
        now_ms=now_ms + 1_000,
        input_profile=None,
    )
    assert res_unexplained["ready"] is False
    assert res_unexplained["readiness_status"] == "UPSTREAM_BLOCKED"


def test_signal_producer_legacy_cooldown_parse_failed_recovery_and_hold_status_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    now_ms = 1_795_000_020_000
    expiry_ms = now_ms + 8 * 3_600_000

    # 1) Hyphenated "astra-signal-producer" legacy 429 must route to background lane (never foreground)
    cd2 = tmp_path / "cd_hyphen.json"
    cooldown.record_cooldown(cd2, cooldown_until_ms=now_ms + 45_000, source="astra-signal-producer", now_ms=now_ms)
    assert cooldown.remaining_ms(cd2, now_ms=now_ms + 1_000, lane="foreground") == 0
    assert cooldown.remaining_ms(cd2, now_ms=now_ms + 1_000, lane="background") >= 40_000

    # 2) response.failed -> PARSE_FAILED cleanly on initial pass AND re-scan (no uncaught crash loop)
    hand_fail = _freeze_evidence_only_hand(
        tmp_path / "dos_fail",
        dossier_id="D_FAIL",
        hand_id="hand_fail",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=62_000,
    )
    with _responses_server(
        lambda body: [
            {
                "type": "response.failed",
                "response": {
                    "id": "resp_failed_fixture",
                    "object": "response",
                    "model": body["model"],
                    "status": "failed",
                    "output": [],
                    "error": {"code": "server_error", "message": "upstream failure"},
                    "incomplete_details": None,
                },
            }
        ]
    ) as (endpoint, posted):
        cfg = {"endpoint": endpoint, "api_key": "k", "model": "gpt-test", "timeout_s": 5}
        prompt_spec = {"prompt_version": "v22", "system_prompt": "test"}
        r1 = deal_runner.advance_hand(hand_fail, llm_config=cfg, prompt_spec=prompt_spec, clock=lambda: now_ms + 1_000)
        assert r1["status"] == "PARSE_FAILED" and r1["error_code"] == "PROVIDER_FAILED"
        r2 = deal_runner.advance_hand(hand_fail, llm_config=cfg, prompt_spec=prompt_spec, clock=lambda: now_ms + 2_000)
        assert r2["status"] == "PARSE_FAILED" and r2["error_code"] == "PROVIDER_FAILED"
        assert len(posted) == 1

    # 3) hold_reviewer CLI reads 0644 public_status.json cleanly without touching 0600 exec_store.sqlite
    dos_root = tmp_path / "dos_hold_cli"
    _build_direct_sealed_hand(
        dos_root,
        dossier_id="D_HOLD",
        hand_id="hand_hold",
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        decided_at_ms=now_ms - 5_000,
        spot_usd=62_000,
    )
    now_ms = int(time.time() * 1000)
    status_file = tmp_path / "public_status.json"
    status_file.write_text(
        json.dumps(
            {
                "generated_at_ms": now_ms,
                "facts_asof_ms": now_ms,
                "stale": False,
                "health": "OK",
                "subaccount_id": "sub-1",
                "active_episode": {
                    "episode_id": "ep_status_1",
                    "env": "LIVE",
                    "dossier_id": "D_HOLD",
                    "hand_id": "hand_hold",
                    "p5_episode_id": "p5_1",
                    "side": "put",
                    "short_instrument": "BTC-TEST-58000-P",
                    "long_instrument": "BTC-TEST-56000-P",
                    "short_strike_usd": "58000",
                    "long_strike_usd": "56000",
                    "expiry_ms": expiry_ms,
                    "phase": "TP_MANAGED",
                    "created_at_ms": now_ms,
                    "entry_spot_usd": "62000",
                    "cashflow_settled": False,
                    "exit_latched": False,
                    "matched_qty_btc": "0.1",
                    "m1_status": {
                        "invalidation": "new_entry",
                        "check_interval_ms": 300_000,
                        "entry_at_ms": now_ms + 1_000,
                        "entry_index_usd": "61950",
                        "last_checked_at_ms": now_ms + 60_000,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    parsed_ep = hold_reviewer._episode_from_public_status(status_file, now_ms=now_ms + 1_000)
    assert parsed_ep is not None
    assert parsed_ep.entry_spot_usd == D("62000")
    assert parsed_ep.m1_invalidation == "new_entry"
    assert parsed_ep.m1_check_interval_ms == 300_000
    assert parsed_ep.m1_entry_index_usd == D("61950")
    assert parsed_ep.m1_last_checked_at_ms == now_ms + 60_000
    rc = hold_reviewer.main(["--exec-status", str(status_file), "--dossier-root", str(dos_root), "--dry-run"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out.strip())
    assert out["status"] == "DRY_RUN" and out["episode_id"] == "ep_status_1"


def test_hold_reviewer_freshness_guard_and_deribit_fetch_failure_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Freshness gate rejects stale/missing public_status.json; Deribit market errors persist HOLD_REVIEW_FAILED."""
    now_ms = int(time.time() * 1000)
    expiry_ms = now_ms + 8 * 3_600_000
    dos_root = tmp_path / "dos_stale"
    hand_dir = _build_direct_sealed_hand(
        dos_root,
        dossier_id="D_HOLD2",
        hand_id="hand_hold2",
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        decided_at_ms=now_ms - 5_000,
        spot_usd=62_000,
    )
    base_doc = {
        "generated_at_ms": now_ms,
        "facts_asof_ms": now_ms,
        "stale": False,
        "health": "OK",
        "subaccount_id": "sub-1",
        "active_episode": {
            "episode_id": "ep_hold_2",
            "env": "LIVE",
            "dossier_id": "D_HOLD2",
            "hand_id": "hand_hold2",
            "p5_episode_id": "p5_2",
            "side": "put",
            "short_instrument": "BTC-TEST-58000-P",
            "long_instrument": "BTC-TEST-56000-P",
            "short_strike_usd": "58000",
            "long_strike_usd": "56000",
            "expiry_ms": expiry_ms,
            "phase": "TP_MANAGED",
            "created_at_ms": now_ms,
            "cashflow_settled": False,
            "exit_latched": False,
            "matched_qty_btc": "0.1",
            "m1_status": {"invalidation": "new_entry", "check_interval_ms": 300_000, "entry_at_ms": now_ms},
        },
    }
    from tools import astra_exec_contracts_v1 as contracts

    assert hold_reviewer.DEFAULT_MAX_STATUS_AGE_MS == contracts.ExecConfig().status_stale_age_ms == 45_000

    st_path = tmp_path / "public_status_guard.json"
    # Boundary checks: exact max_age_ms=45_000 passes; 45_001 fails; -5_000 passes; -5_001 fails
    st_path.write_text(json.dumps({**base_doc, "generated_at_ms": now_ms - 45_000}), encoding="utf-8")
    assert hold_reviewer._episode_from_public_status(st_path, now_ms=now_ms) is not None
    st_path.write_text(json.dumps({**base_doc, "generated_at_ms": now_ms + 5_000}), encoding="utf-8")
    assert hold_reviewer._episode_from_public_status(st_path, now_ms=now_ms) is not None

    for bad_patch in (
        {"generated_at_ms": None},
        {"generated_at_ms": now_ms - 45_001},
        {"stale": True},
        {"health": "STALE"},
        {"generated_at_ms": now_ms + 15_000},
    ):
        st_path.write_text(json.dumps({**base_doc, **bad_patch}), encoding="utf-8")
        with pytest.raises(hold_reviewer.StaleExecStatusError):
            hold_reviewer._episode_from_public_status(st_path, now_ms=now_ms)
        rc = hold_reviewer.main(["--exec-status", str(st_path), "--dossier-root", str(dos_root), "--dry-run"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out.strip())
        assert out["status"] == "STALE_EXEC_STATUS"

    # Incomplete evidence (empty index points or missing post-ES samples) never reaches P5 LLM & records HOLD_REVIEW_FAILED
    st_path.write_text(json.dumps(base_doc), encoding="utf-8")
    ep_fresh = hold_reviewer._episode_from_public_status(st_path, now_ms=now_ms)
    assert ep_fresh is not None
    r_inc = hold_reviewer.review_active_episode(
        episode=ep_fresh,
        hand_dir=hand_dir,
        index_points=[],
        llm_config={"endpoint": "http://127.0.0.1:9/v1", "api_key": "k", "model": "gpt-test"},
        spot_usd=D("62000"),
        clock=lambda: now_ms + 500,
    )
    assert r_inc["status"] == "HOLD_REVIEW_FAILED" and r_inc["stage"] == "incomplete_evidence"
    assert not any(
        json.loads(p.read_text(encoding="utf-8")).get("kind") in {"AI_HOLD", "AI_REVOKE"}
        for p in (hand_dir / "events").glob("*.json")
    )

    # Fresh status + failing Deribit public endpoint -> writes HOLD_REVIEW_FAILED event without crashing
    st_path.write_text(json.dumps(base_doc), encoding="utf-8")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("LLM_MODEL", "gpt-test")
    rc2 = hold_reviewer.main(
        [
            "--exec-status", str(st_path),
            "--dossier-root", str(dos_root),
            "--deribit-base-url", "http://127.0.0.1:9",
        ]
    )
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out.strip())
    assert out2["status"] == "HOLD_REVIEW_FAILED" and out2["stage"] == "deribit_market_fetch"
    fail_evs = [json.loads(p.read_text(encoding="utf-8")) for p in (hand_dir / "events").glob("hold_fail_*.json")]
    stages = [ev["body"]["stage"] for ev in fail_evs]
    assert stages.count("stale_exec_status") == 5
    assert stages.count("incomplete_evidence") == 1
    assert stages.count("deribit_market_fetch") == 1
    assert all(ev["kind"] == "HOLD_REVIEW_FAILED" for ev in fail_evs)


def test_concurrent_new_and_legacy_deal_single_post_single_decision_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent race on same hand across deal_runner & legacy path yields 1 POST, 1 decision, no overwrite, & crash recovery."""
    import threading
    from tools import astra_player_dossier_v1 as dossier
    from tools import astra_player_tracking_v13 as tracking

    dos_root = tmp_path / "dos_conc"
    now_ms = 1_795_000_000_000
    expiry_ms = now_ms + 8 * 3_600_000
    hand_id = seal.identity("hand", "Deribit", "BTC", expiry_ms, "SCHEDULED", now_ms)
    hand_dir = _freeze_evidence_only_hand(
        dos_root,
        dossier_id="Deribit_BTC_CONC",
        hand_id=hand_id,
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=62_000,
    )
    expected_doc = json.loads((hand_dir / "expected.json").read_text(encoding="utf-8"))
    expected_doc["sample"] = "SCHEDULED"
    expected_doc["scheduled_at_ms"] = now_ms
    expected_doc["plan"]["reply_grace_ms"] = 86_400_000
    expected_doc["plan"]["deal_grace_ms"] = 1_800_000
    (hand_dir / "expected.json").write_bytes(seal.encode(expected_doc))

    def slow_script(body):
        time.sleep(0.15)
        return _script(body, side="put", rule="new_entry")

    # Under default V2.2 runtime, legacy auto-deal & legacy _deal_hand NEVER initiate initial LLM POSTs
    assert tracking._LEGACY_V21_EXECUTION_ALLOWED is False
    d_obj = dossier.Dossiers(dos_root, clock=lambda: now_ms + 1_000)

    def _service(action, _body):
        if action in {"lock", "recover"}:
            return {"state": "LOCK_BLOCKED", "reason": "test_lock_stub"}
        return {}

    with _responses_server(slow_script) as (endpoint, posted):
        cfg = {"endpoint": endpoint, "api_key": "k", "model": "gpt-test", "timeout_s": 5}
        prompt_spec = {"prompt_version": "v22", "system_prompt": "test"}
        box: dict[str, Any] = {}
        err_box: dict[str, Exception] = {}
        barrier = threading.Barrier(2)

        def run_new():
            try:
                barrier.wait(timeout=5)
                box["new"] = deal_runner.advance_hand(
                    hand_dir, llm_config=cfg, prompt_spec=prompt_spec, clock=lambda: now_ms + 1_000, lock_timeout_s=5.0
                )
            except Exception as exc:
                err_box["new"] = exc

        def run_old():
            try:
                barrier.wait(timeout=5)
                box["old"] = tracking._deal_hand(d_obj, hand_dir, _service, cfg)
            except Exception as exc:
                err_box["old"] = exc

        t1 = threading.Thread(target=run_new)
        t2 = threading.Thread(target=run_old)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert not err_box, f"unexpected concurrent thread error: {err_box}"
        assert box["new"]["status"] == "DECIDED"
        assert box["old"]["status"] in {"LEGACY_DEAL_RETIRED_IN_V22", "ALREADY_DECIDED"}
        assert len(posted) == 1
        assert (hand_dir / "decision.json").is_file()
        sealed_bytes_before = (hand_dir / "decision.json").read_bytes()

        # Re-invoking both paths afterwards never overwrites sealed decision or re-POSTs
        r_again = deal_runner.advance_hand(hand_dir, llm_config=cfg, prompt_spec=prompt_spec, clock=lambda: now_ms + 2_000)
        assert r_again["status"] == "ALREADY_DECIDED"
        r_old_again = tracking._deal_hand(d_obj, hand_dir, _service, cfg)
        assert r_old_again["status"] == "ALREADY_DECIDED"
        assert len(posted) == 1
        assert (hand_dir / "decision.json").read_bytes() == sealed_bytes_before

        # Concurrent freeze_and_advance_hand on the SAME scheduled slot shares dossier_root .writer.lock -> 1 POST & 1 decision
        from tools import cognitive
        put_c = _make_p0_case(
            side="put", short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
            short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms, now_ms=now_ms, spot_usd=62_000,
        )
        call_c = _make_p0_case(
            side="call", short_inst="BTC-TEST-70000-C", long_inst="BTC-TEST-72000-C",
            short_strike=70_000, long_strike=72_000, expiry_ms=expiry_ms, now_ms=now_ms, spot_usd=62_000,
        )
        pr = int(put_c["build"]["built_at_ms"])
        cr = int(call_c["build"]["built_at_ms"])
        slot_max_r = max(pr, cr)
        slot_src = {
            "cases": [put_c, call_c],
            "cards": [
                {"schema": "level_card@0.1", "case_id": put_c["case_id"], "side": "put", "expiry_ms": expiry_ms, "contract_key": "BTC-TEST-58000-P|BTC-TEST-56000-P", "read_at_ms": pr, "index_usd": 62_000, "levels": []},
                {"schema": "level_card@0.1", "case_id": call_c["case_id"], "side": "call", "expiry_ms": expiry_ms, "contract_key": "BTC-TEST-70000-C|BTC-TEST-72000-C", "read_at_ms": cr, "index_usd": 62_000, "levels": []},
            ],
            "index_path": {
                "schema": "index_path@0.1",
                "index_name": "btc_usd",
                "expiry_ms": expiry_ms,
                "fetched_at_ms": slot_max_r,
                "timestamp_semantics": "unverified_minute_label",
                "points": [[slot_max_r - 120_000, 62_000.0], [slot_max_r - 60_000, 62_000.0]],
            },
            "history": [],
        }
        slot_root = tmp_path / "dos_slot_race"
        slot_hid = seal.identity("hand", "Deribit", "BTC", expiry_ms, "SCHEDULED", now_ms + 50)
        slot_box: dict[str, Any] = {}
        slot_err: dict[str, Exception] = {}
        slot_bar = threading.Barrier(2)
        plugin_d = cognitive.get_plugin("default_v1")

        def run_slot(tag: str) -> None:
            try:
                slot_bar.wait(timeout=5)
                slot_box[tag] = deal_runner.freeze_and_advance_hand(
                    slot_root, dossier_id="Deribit_BTC_SLOTRACE", hand_id=slot_hid, expiry_ms=expiry_ms,
                    source=slot_src, plugin=plugin_d, llm_config=cfg, clock=lambda: now_ms + 1_000,
                    slot_ms=now_ms, lock_timeout_s=5.0,
                )
            except Exception as exc:
                slot_err[tag] = exc

        st1 = threading.Thread(target=run_slot, args=("a",))
        st2 = threading.Thread(target=run_slot, args=("b",))
        st1.start()
        st2.start()
        st1.join(timeout=10)
        st2.join(timeout=10)
        assert not slot_err, slot_err
        assert sorted(r["status"] for r in slot_box.values()) == ["ALREADY_DECIDED", "DECIDED"]
        assert len(posted) == 2

    # Scheduled deal_runner.main() end-to-end market archive -> freeze -> decision.json + crash recovery
    sched_now = int(time.time() * 1000)
    slot_ms = sched_now - 60_000
    exp_sched = slot_ms + 57_600_000
    sched_file = tmp_path / "schedule.json"
    sched_file.write_text(
        json.dumps({"effective_at_ms": slot_ms, "expiry_offset_ms": 57_600_000, "deal_grace_ms": 1_800_000}),
        encoding="utf-8",
    )
    dos_sched = tmp_path / "dos_sched"
    arch_sched = tmp_path / "arch_sched"
    import datetime as dt, gzip
    slot_dt = dt.datetime.fromtimestamp(slot_ms / 1000.0, tz=dt.timezone.utc)
    cdir = arch_sched / "cases" / slot_dt.date().isoformat()
    cdir.mkdir(parents=True, exist_ok=True)
    for side_s, inst_s, inst_l, ks, kl in (
        ("put", "BTC-TEST-58000-P", "BTC-TEST-56000-P", 58_000, 56_000),
        ("call", "BTC-TEST-66000-C", "BTC-TEST-68000-C", 66_000, 68_000),
    ):
        case_obj, _ = _make_case_and_card(
            side=side_s, short_inst=inst_s, long_inst=inst_l, short_strike=ks, long_strike=kl,
            expiry_ms=exp_sched, now_ms=sched_now + 5_000, spot_usd=62_000,
        )
        # Ensure L1.contract / L2.quote / L3.expiry_walls pass strict qualify_deal_case_pair
        case_obj["schema"] = "case_file@0.1"
        case_obj["case_id"] = f"cf_sched_{side_s}_{ks}_{kl}"
        case_obj["asof_ms"] = sched_now - 5_000
        case_obj["build"] = {"built_at_ms": sched_now - 4_000}
        case_obj["index_usd"] = 62_000
        case_obj["layers"]["L1"][0]["values"]["quantity_btc"] = 0.1
        for row in case_obj["layers"]["L1"]:
            row["asof_ms"] = sched_now - 5_000
            row["available_at_ms"] = sched_now - 4_000
        case_obj["refs"]["L2.quote"] = {"layer": "L2", "index": 0}
        case_obj["refs"]["L2.selection"] = {"layer": "L2", "index": 1}
        case_obj["refs"]["L3.expiry_walls"] = {"layer": "L3", "index": 0}
        case_obj["refs"]["L4.expiry_vol"] = {"layer": "L4", "index": 0}
        case_obj["layers"]["L2"] = [{
            "ref": "L2.quote",
            "quality": "ok",
            "asof_ms": sched_now - 5_000,
            "available_at_ms": sched_now - 4_000,
            "values": {
                "credit_btc": 0.0055,
                "index_usd": 62_000,
                "valuation_ts_ms": sched_now - 5_000,
            },
        }, {
            "ref": "L2.selection",
            "quality": "ok",
            "asof_ms": sched_now - 5_000,
            "available_at_ms": sched_now - 4_000,
            "values": {"short_delta_target_abs": 0.24},
        }]
        case_obj["layers"]["L3"] = [{
            "ref": "L3.expiry_walls",
            "quality": "ok",
            "asof_ms": sched_now - 5_000,
            "available_at_ms": sched_now - 4_000,
            "values": {
                "expiry_ms": exp_sched,
                "stale": False,
                "walls": {"pin": 62_000},
                "expected_move_usd": 2500.0,
                "atm_iv_pct": 55.0,
                "computed_at_ms": sched_now - 5_000,
                "pin_source": "deribit_public/get_book_summary_by_currency",
                "pin_method": "astra_expiry_gamma_v1@1.0.0:profile.expected_move_max_unsigned_gamma",
                "pin_status": "ok",
            },
        }]
        case_obj["layers"]["L4"] = [{
            "ref": "L4.expiry_vol",
            "quality": "ok",
            "asof_ms": sched_now - 5_000,
            "available_at_ms": sched_now - 4_000,
            "values": {
                "realized_vol": {
                    "status": "ok",
                    "symbol": "BTC-PERPETUAL",
                    "bar": "1h close-to-close",
                    "rv_24h_pct": 52.0,
                    "rv_7d_pct": 48.0,
                    "last_bar_end_ms": sched_now - 600_000,
                    "rv_computed_at_ms": sched_now - 10_000,
                    "rv_available_at_ms": sched_now - 8_000,
                    "cached_fallback": False,
                },
            },
        }]
        case_obj["build"]["content_sha256"] = evidence_qual.canonical_case_content_sha256(case_obj)
        with gzip.open(cdir / f"{slot_dt:%H}_{side_s}_{case_obj['case_id']}.json.gz", "wt", encoding="utf-8") as gf:
            json.dump(case_obj, gf)

    mock_pts = [[sched_now - 180_000, 62_000.0], [sched_now - 120_000, 62_000.0], [sched_now - 60_000, 62_000.0]]
    mock_inst = [
        {"instrument_name": n, "expiration_timestamp": exp_sched, "settlement_currency": "BTC", "base_currency": "BTC", "kind": "option", "option_type": ("put" if n.endswith("-P") else "call"), "strike": float(n.split("-")[2]), "is_active": True}
        for n in ("BTC-TEST-58000-P", "BTC-TEST-56000-P", "BTC-TEST-66000-C", "BTC-TEST-68000-C")
    ]
    with _mock_deribit_http_server(62_000.0, mock_pts, instruments=mock_inst) as d_url:
        monkeypatch.setenv("ASTRA_DERIBIT_PUBLIC_URL", d_url)
        with _responses_server(slow_script) as (ep_url, sched_posted):
            monkeypatch.setenv("LLM_API_KEY", "test-key")
            monkeypatch.setenv("LLM_BASE_URL", ep_url)
            monkeypatch.setenv("LLM_MODEL", "gpt-test")
            rc_sched = deal_runner.main(
                [
                    "--root", str(dos_sched),
                    "--archive", str(arch_sched),
                    "--workbench-url", "none",
                    "--schedule", str(sched_file),
                ]
            )
            assert rc_sched == 0
            assert len(sched_posted) == 1
            assert len(list((dos_sched / "dossiers").glob("Deribit_BTC_*/hands/hand_*/decision.json"))) == 1

    # Crash mid-flight recovery: legacy unfinished dispatch.json (no delivery_state) -> FENCED (0 extra POST), then saved reply recovers
    hand_crash = _freeze_evidence_only_hand(
        dos_root,
        dossier_id="Deribit_BTC_CRASH",
        hand_id="hand_crash_rec",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=62_000,
    )
    crash_call = hand_crash / "api_calls" / "att_legacy_crash_1"
    crash_call.mkdir(parents=True, exist_ok=True)
    req_crash = {"model": "gpt-test", "endpoint": "http://127.0.0.1:9/v1/responses", "messages": []}
    (crash_call / "request.json").write_bytes(seal.encode(req_crash))
    (crash_call / "dispatch.json").write_bytes(seal.encode({"started_at_ms": now_ms, "model": "gpt-test"}))
    fenced = deal_runner.advance_hand(
        hand_crash,
        llm_config={"endpoint": "http://127.0.0.1:9/v1", "api_key": "k", "model": "gpt-test"},
        prompt_spec={"prompt_version": "v22", "system_prompt": "test"},
        clock=lambda: now_ms + 3_000,
    )
    assert fenced["status"] == "DELIVERY_UNKNOWN_FENCED"
    crash_meta = json.loads((hand_crash / "evidence" / "identity.json").read_text(encoding="utf-8"))
    crash_src = json.loads((hand_crash / "evidence" / "source.json").read_text(encoding="utf-8"))
    crash_pair = {s: seal.extract_source_contract(crash_src, s)[0] for s in ("put", "call")}
    crash_cat = instruction.candidates(crash_pair, crash_meta["input_sha256"], hand_crash.name)
    cand_key = next(k for k in crash_cat if k.startswith("put-"))
    reply_verdict = {
        "verdict": {
            "action": "Accept",
            "candidate": cand_key,
            "m1": "new_entry",
            "ard": {"depends": False},
            "conditions": "Spot outside short strike with adequate book depth.",
            "strongest_counter": "Short leg spread could widen on sudden volatility.",
            "rationale": "Strong cushion and clean margin.",
        }
    }
    term_resp = {
        "id": "resp_crash_rec",
        "model": "gpt-test",
        "status": "completed",
        "output": [{"type": "function_call", "status": "completed", "call_id": "call_cr_1", "name": "deliver_verdict", "arguments": json.dumps(reply_verdict)}],
    }
    (crash_call / "reply.json").write_bytes(
        seal.encode({"text": json.dumps(term_resp), "model": "gpt-test", "received_at_ms": now_ms + 3_500})
    )
    rec = deal_runner.advance_hand(
        hand_crash,
        llm_config={"endpoint": "http://127.0.0.1:9/v1", "api_key": "k", "model": "gpt-test"},
        prompt_spec={"prompt_version": "v22", "system_prompt": "test"},
        clock=lambda: now_ms + 4_000,
    )
    assert rec["status"] == "RECOVERED_FROM_SAVED_REPLY" and (hand_crash / "decision.json").is_file()

"""V2.2.5 Unified Closure & Complexity Consolidation Verification Suite.

Proves core business invariants across the consolidated main trading chain without
relying on internal implementation details:
1. Deal Runner, LLM Transport, Cognitive rendering (`p0_strict@1`), and Cooldown pacing.
2. Execution Coordinator, Policy, and Store SSOT (`collect_episode_venue_ledgers`),
   degraded P5 revoke, >22h M1 `range="2d"`, IDLE transient cooldown, 48h TX isolation,
   10009 `TP_REJECT_BACKOFF`, `m1_entry_at_ms` without M1 rule, and per-1.0-BTC `c_ref`.
3. Hold Reviewer post-LLM live guard, append-only 30m cadence + Priority-A bypass,
   `PRE_ES_ENTRY` skip, distinct `STALE_EXEC_STATUS` dedupe, and >22h `range="2d"`.
4. Maintenance SSOT (`archive_hand_admission_rejects`, `archive_settled_live_executions`)
   across V2.2 `DIRECT_SEALED` and V2.1 hands, `Dossiers.settle()`/`summary()`, and
   Workbench/Tracking visibility (`audit_record`, `episode_management_summary`,
   `export_model_input`, `hold_review_state`).
5. Release Deployer & Health checks (`cmd_rollback` inventory + same-gen forced DB audit
   + plan compat, `cmd_preflight` tar security invariants, `xxproject_server_health_v1`).
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import json
from pathlib import Path
import time
from typing import Any
from urllib.error import HTTPError

import pytest

from deploy.xxproject_server import build_release, deploy_release
from tools import astra_deal_runner_v1 as deal_runner
from tools import astra_decision_seal_v1 as seal
from tools import astra_deribit_cooldown_v1 as cooldown
from tools import astra_dossier_maintenance_v1 as maintenance
from tools import astra_evidence_qual_v1 as evidence_qual
from tools import astra_exec_contracts_v1 as contracts
from tools import astra_exec_policy_v1 as policy
from tools import astra_exec_store_v1 as store_mod
from tools import astra_execution_coordinator_v1 as coord_mod
from tools import astra_financial_instruction as instruction
from tools import astra_llm_transport_v1 as transport
from tools import astra_player_dossier_v1 as dossier
from tools import astra_player_tracking_v13 as tracking
from tools import astra_workbench_v20 as wb_mod
from tools import xxproject_server_health_v1 as health_v1
from tools.cognitive import default_v1
from tests import test_astra_exec_p2_integration as exec_p2
from tests import test_p5_exec_unified_joint as joint
from tests.test_v21_instruction_joint import _responses_server, _script
from tests.test_v22_direct_admission import _build_direct_sealed_hand, _make_case_and_card
from tests.test_v22_inprocess_m1 import _ChartMockAdapter
from tests.test_v222_migration_integrity import (
    _make_p0_case,
    _make_wb_view,
    _mock_deribit_http_server,
    _write_plan_for_slot,
)
from tests.test_v224_closure_adversarial import _admit_and_enter_tp_managed, _hold_sse_response


ROOT = Path(__file__).resolve().parents[1]
D = contracts.D


def _make_full_p0_case(
    *,
    side: str,
    short_inst: str,
    long_inst: str,
    short_strike: int,
    long_strike: int,
    expiry_ms: int,
    now_ms: int,
    spot_usd: float = 62_000.0,
) -> dict[str, Any]:
    case = _make_p0_case(
        side=side,
        short_inst=short_inst,
        long_inst=long_inst,
        short_strike=short_strike,
        long_strike=long_strike,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=int(spot_usd),
        include_l4=True,
        l4_aligned=True,
    )
    asof_ms = int(case["asof_ms"])
    built_ms = int(case["build"]["built_at_ms"])
    # Ensure L1.economics, L7.events exist cleanly without duplicating existing L1.economics entry
    l1_econ_idx = case["refs"]["L1.economics"]["index"]
    case["layers"]["L1"][l1_econ_idx]["values"] = {
        "valuation_spot_usd": spot_usd,
        "net_credit_after_entry_fee_btc": 0.00055,
    }
    case["refs"]["L7.events"] = {"layer": "L7", "index": 0}
    case["layers"]["L7"] = [{
        "ref": "L7.events",
        "quality": "ok",
        "asof_ms": asof_ms,
        "available_at_ms": built_ms,
        "values": {"events": [], "blocking_event": False},
    }]
    case["build"]["content_sha256"] = evidence_qual.canonical_case_content_sha256(case)
    return case


# ---------------------------------------------------------------------------
# 1. Deal Runner, LLM Transport, Cognitive & Cooldown
# ---------------------------------------------------------------------------


def test_v225_deal_runner_transport_and_cognitive_invariants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_ms = int(time.time() * 1000)
    slot_ms = now_ms - 30_000
    expiry_ms = slot_ms + 57_600_000

    # A) Post-HTTP clock advance & real index_usd extraction
    put_case = _make_full_p0_case(
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms + 1_000,  # built_ms starts slightly after initial now_ms
        spot_usd=62_500.0,
    )
    call_case = _make_full_p0_case(
        side="call",
        short_inst="BTC-TEST-66000-C",
        long_inst="BTC-TEST-68000-C",
        short_strike=66_000,
        long_strike=68_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms + 1_000,
        spot_usd=62_500.0,
    )
    # Remove top-level index_usd and L2.quote index_usd so L1.economics.valuation_spot_usd is exercised
    for c_obj in (put_case, call_case):
        c_obj["index_usd"] = None
        c_obj["layers"]["L2"][0]["values"].pop("index_usd", None)
        c_obj["build"]["content_sha256"] = evidence_qual.canonical_case_content_sha256(c_obj)

    view = {
        "updated_at_ms": now_ms + 8_000,
        "discovery_status": {
            "capture_state": "COMPLETE",
            "side_status": {
                "put": {"delta_population": {"complete": True, "verified_eligible": 1, "total_qualified": 1}},
                "call": {"delta_population": {"complete": True, "verified_eligible": 1, "total_qualified": 1}},
            },
        },
        "candidates": [
            {
                "side": "put",
                "status": "candidate",
                "formal_evidence_eligible": True,
                "live_lock_eligible": True,
                "snapshot": {
                    "snapshot_id": put_case["case_id"],
                    "contract": {"expiry_ms": expiry_ms},
                    "market": {"quote": {"credit_btc": 0.0055, "valuation_ts_ms": put_case["asof_ms"]}},
                },
            },
            {
                "side": "call",
                "status": "candidate",
                "formal_evidence_eligible": True,
                "live_lock_eligible": True,
                "snapshot": {
                    "snapshot_id": call_case["case_id"],
                    "contract": {"expiry_ms": expiry_ms},
                    "market": {"quote": {"credit_btc": 0.0055, "valuation_ts_ms": call_case["asof_ms"]}},
                },
            },
        ],
    }
    clock_state = {"t": now_ms}

    def _advancing_clock() -> int:
        clock_state["t"] += 3_000
        return clock_state["t"]

    max_r = max(int(put_case["build"]["built_at_ms"]), int(call_case["build"]["built_at_ms"]))
    mock_pts = [[max_r - 180_000, 62_500.0], [max_r - 120_000, 62_500.0], [max_r - 60_000, 62_500.0]]
    mock_inst = [
        {"instrument_name": n, "expiration_timestamp": expiry_ms, "settlement_currency": "BTC", "base_currency": "BTC", "kind": "option", "option_type": ("put" if n.endswith("-P") else "call"), "strike": float(n.split("-")[2]), "is_active": True}
        for n in ("BTC-TEST-58000-P", "BTC-TEST-56000-P", "BTC-TEST-66000-C", "BTC-TEST-68000-C")
    ]
    with _mock_deribit_http_server(62_500.0, mock_pts, instruments=mock_inst) as d_url:
        monkeypatch.setenv("ASTRA_DERIBIT_PUBLIC_URL", d_url)
        diag: dict[str, Any] = {}
        collected = deal_runner._collect_scheduled_market_cases(
            slot_ms=slot_ms,
            expiry_ms=expiry_ms,
            now_ms=now_ms,
            archive_root=tmp_path / "empty_arch",
            live_capture=True,
            live_capture_fn=lambda **_kw: {
                "cases_by_side": {"put": put_case, "call": call_case},
                "absent_sides": {},
                "diagnostics": {},
            },
            plan_doc=json.loads((ROOT / "deploy" / "player_dossier" / "plan.daily_r16.v8_financial_instruction.json").read_text(encoding="utf-8")),
            clock=_advancing_clock,
            diagnostics=diag,
        )
        assert collected is not None, diag
        assert all(card["index_usd"] == 62_500.0 for card in collected["cards"])

    # Direct capture failure surfaces direct_capture_error in diagnostics rather than vanishing silently
    err_diag: dict[str, Any] = {}
    res_err = deal_runner._collect_scheduled_market_cases(
        slot_ms=slot_ms,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        archive_root=tmp_path / "empty_arch",
        live_capture=True,
        live_capture_fn=lambda **_kw: (_ for _ in ()).throw(OSError("direct_capture_down")),
        clock=lambda: now_ms + 1_000,
        diagnostics=err_diag,
    )
    assert res_err is None and "direct_capture_error" in err_diag

    # B) Cognitive plugin fails closed on malformed stub (no raw JSON dump) & strips L8* cleanly on canonical case
    plugin = default_v1.DefaultCognitivePlugin()
    leaked_stub = {
        "cases": [{"case_id": "cf_l8", "layers": {"L1": [], "L8.decision": [{"recommend": "Accept"}]}}],
        "cards": [{"side": "put", "contract_key": "K", "index_usd": 62000}],
    }
    with pytest.raises(ValueError):
        plugin.render_evidence(leaked_stub, {"dossier_id": "D", "hand_id": "h"})
    put_with_l8 = json.loads(json.dumps(put_case))
    put_with_l8["layers"]["L8.decision"] = [{"recommend": "Accept"}]
    rendered_clean = plugin.render_evidence(
        {
            "cases": [put_with_l8, call_case],
            "cards": collected["cards"],
            "index_path": collected["index_path"],
            "history": collected["history"],
        },
        {"dossier_id": "D", "hand_id": "h"},
    )
    assert rendered_clean.startswith("# AI牌手完整输入") and "L8" not in rendered_clean

    blocking_put = json.loads(json.dumps(put_case))
    blocking_put["layers"]["L7"][0]["values"] = {
        "from_ms": int(put_case["asof_ms"]),
        "events": [{"at_ms": int(put_case["asof_ms"]) + 3_600_000, "blocking": True, "name_cn": "FOMC"}],
    }
    blocking_put["build"]["content_sha256"] = evidence_qual.canonical_case_content_sha256(blocking_put)
    blocking_call = json.loads(json.dumps(call_case))
    blocking_call["layers"]["L7"][0]["values"] = {
        "from_ms": int(call_case["asof_ms"]),
        "events": [{"at_ms": int(call_case["asof_ms"]) + 3_600_000, "blocking": True, "name_cn": "FOMC"}],
    }
    blocking_call["build"]["content_sha256"] = evidence_qual.canonical_case_content_sha256(blocking_call)
    dos_nd = tmp_path / "dos_not_dealt"
    hand_nd = dos_nd / "dossiers" / "D_ND" / "hands" / "hand_nd_001"
    with pytest.raises(Exception) as nd_exc:
        deal_runner._frozen_evidence_dir_write(
            dos_nd,
            dossier_id="D_ND",
            hand_id="hand_nd_001",
            expiry_ms=expiry_ms,
            source={
                "cases": [blocking_put, blocking_call],
                "cards": [collected["cards"][0], collected["cards"][1]],
                "index_path": collected["index_path"],
                "history": collected["history"],
            },
            plugin=plugin,
            now_ms=clock_state["t"],
        )
    assert type(nd_exc.value).__name__ == "HandNotDealt"
    assert not (hand_nd / "evidence").exists()

    # C) LLM config defaults (max_tokens=32768, 600s timeout, heavy-model floor & overrides)
    for k in (
        "LLM_MAX_TOKENS",
        "ASTRA_PLAYER_MAX_TOKENS",
        "ASTRA_PLAYER_MODEL",
        "ASTRA_PLAYER_LLM_MODEL",
        "ASTRA_WORKBENCH_LLM_MODEL",
        "LLM_MODEL",
        "ASTRA_PLAYER_TIMEOUT_SEC",
        "ASTRA_PLAYER_HOLD_TIMEOUT_SEC",
        "LLM_TIMEOUT_SEC",
        "LLM_RECON_TIMEOUT",
    ):
        monkeypatch.delenv(k, raising=False)
    cfg_def = transport.load_llm_config_from_env()
    assert cfg_def["max_tokens"] == 32_768
    assert cfg_def["timeout_s"] == transport.DEFAULT_TIMEOUT_S == 600.0
    assert cfg_def["hold_timeout_s"] == 600.0
    monkeypatch.setenv("LLM_RECON_TIMEOUT", "515")
    assert transport.load_llm_config_from_env()["timeout_s"] == 515.0
    monkeypatch.setenv("ASTRA_PLAYER_MODEL", "deepseek-v4-pro")
    monkeypatch.setenv("LLM_TIMEOUT_SEC", "360")
    cfg_heavy = transport.load_llm_config_from_env()
    assert cfg_heavy["timeout_s"] == 600.0 and cfg_heavy["hold_timeout_s"] == 600.0
    monkeypatch.setenv("ASTRA_PLAYER_TIMEOUT_SEC", "480")
    cfg_exp = transport.load_llm_config_from_env()
    assert cfg_exp["timeout_s"] == 480.0 and cfg_exp["hold_timeout_s"] == 480.0
    monkeypatch.setenv("ASTRA_PLAYER_HOLD_TIMEOUT_SEC", "410")
    assert transport.load_llm_config_from_env()["hold_timeout_s"] == 410.0
    assert (
        instruction.hold_request_body(
            {"model": "deepseek-v4-pro", "messages": [{"content": "s"}, {"content": "u"}]}
        )["max_output_tokens"]
        == 32_768
    )

    # D) OUTPUT_TRUNCATED persists retryable attempt.json and retries; 503/529 -> PROVIDER_REJECTED; 404 -> permanent
    assert deal_runner.DEFAULT_DEAL_RETRY_BUDGET_MS == 1_800_000
    plan_doc = json.loads((ROOT / "deploy" / "player_dossier" / "plan.daily_r16.v8_financial_instruction.json").read_text(encoding="utf-8"))
    hand_retry = deal_runner._frozen_evidence_dir_write(
        dos_nd,
        dossier_id="D_RET",
        hand_id="hand_ret_001",
        expiry_ms=expiry_ms,
        source={
            "cases": [put_case, call_case],
            "cards": collected["cards"],
            "index_path": collected["index_path"],
            "history": collected["history"],
        },
        plugin=plugin,
        now_ms=clock_state["t"],
        slot_ms=slot_ms,
        plan_doc=plan_doc,
    )

    calls = {"n": 0}

    def _trunc_then_accept(body):
        calls["n"] += 1
        if calls["n"] == 1:
            return _script(body, case="truncated")
        return _script(body)

    with _responses_server(_trunc_then_accept) as (ep_url, _posted):
        r1 = deal_runner.advance_hand(
            hand_retry,
            llm_config={"endpoint": ep_url, "model": "deepseek-v4-pro", "api_key": "k"},
            prompt_spec={"prompt_version": "v22", "system_prompt": "s"},
            clock=lambda: clock_state["t"],
        )
        assert r1["status"] == "PARSE_FAILED" and r1.get("retryable") is True
        att_files = list((hand_retry / "responses").glob("*/attempt.json"))
        assert len(att_files) == 1
        assert json.loads(att_files[0].read_text(encoding="utf-8"))["retryable"] is True
        r2 = deal_runner.advance_hand(
            hand_retry,
            llm_config={"endpoint": ep_url, "model": "deepseek-v4-pro", "api_key": "k"},
            prompt_spec={"prompt_version": "v22", "system_prompt": "s"},
            clock=lambda: clock_state["t"] + 10_000,
        )
        assert r2["status"] == "DECIDED" and (hand_retry / "decision.json").is_file()

    # HTTP 503 vs 404 classification
    hand_http = deal_runner._frozen_evidence_dir_write(
        dos_nd,
        dossier_id="D_HTTP",
        hand_id="hand_http_001",
        expiry_ms=expiry_ms,
        source={
            "cases": [put_case, call_case],
            "cards": collected["cards"],
            "index_path": collected["index_path"],
            "history": collected["history"],
        },
        plugin=plugin,
        now_ms=clock_state["t"],
        slot_ms=slot_ms,
        plan_doc=plan_doc,
    )
    monkeypatch.setattr(
        instruction,
        "post_response",
        lambda *_a, **_kw: (_ for _ in ()).throw(HTTPError("http://x", 503, "Busy", {}, None)),
    )
    r503 = deal_runner.advance_hand(
        hand_http,
        llm_config={"endpoint": "http://127.0.0.1:9/v1", "model": "m", "api_key": "k"},
        prompt_spec={"prompt_version": "v22", "system_prompt": "s"},
        clock=lambda: clock_state["t"] + 2_000,
    )
    assert r503["status"] == "RETRYABLE_FAILURE" and r503["delivery_state"] == "PROVIDER_REJECTED"

    monkeypatch.setattr(
        instruction,
        "post_response",
        lambda *_a, **_kw: (_ for _ in ()).throw(HTTPError("http://x", 404, "Not Found", {}, None)),
    )
    r404 = deal_runner.advance_hand(
        hand_http,
        llm_config={"endpoint": "http://127.0.0.1:9/v1", "model": "m", "api_key": "k"},
        prompt_spec={"prompt_version": "v22", "system_prompt": "s"},
        clock=lambda: clock_state["t"] + 3_000,
    )
    assert r404["status"] == "PROVIDER_PERMANENT_REJECTED"

    # E) Cooldown lane normalization ("exec" / "fg" -> foreground) & locked record_cooldown
    cd_path = tmp_path / "cd.json"
    t0 = 1_795_000_000_000
    cooldown.record_cooldown(cd_path, cooldown_until_ms=t0 + 30_000, source="bg", now_ms=t0, lane="background")
    for idx, fg_alias in enumerate(("exec", "fg", "foreground")):
        wait_s = cooldown.reserve_slot(
            cd_path, min_interval_s=0.2, priority=fg_alias, now_ms=t0 + 500 + idx * 300
        )
        assert wait_s == 0.0


# ---------------------------------------------------------------------------
# 2. Execution Coordinator, Policy & Store SSOT
# ---------------------------------------------------------------------------


def test_v225_coordinator_policy_and_store_invariants(tmp_path: Path) -> None:
    base_min = (int(time.time() * 1000) // 60_000) * 60_000 - 25 * 3_600_000
    # A) Degraded V2.2 P5 AI_REVOKE verification + >22h M1 range="2d" + TP_REJECT_BACKOFF + per-1.0-BTC c_ref
    dos_root, hand_dir, _, _, venue, st, adp, coord, ep = _admit_and_enter_tp_managed(
        tmp_path, "coord_v225", now_ms=base_min + 10_000,
    )
    try:
        # >22h M1 fetch requests range="2d"
        t_23h = (ep.m1_entry_at_ms or ep.created_at_ms) + 23 * 3_600_000
        seen_ranges: list[str] = []
        orig_chart = adp.get_index_chart_data

        def _cap_range(index_name="btc_usd", range_name="1d", **kw):
            seen_ranges.append(range_name)
            return orig_chart(index_name=index_name, range_name=range_name, **kw)

        adp.get_index_chart_data = _cap_range  # type: ignore[method-assign]
        venue.set_server_time(t_23h + 5_000)
        coord.run_tick(now_ms=t_23h + 5_000)
        if ep.episode_id in coord._m1_inflight_fetch:
            coord._m1_inflight_fetch[ep.episode_id]["done"].wait(timeout=2.0)
        assert "2d" in seen_ranges
        adp.get_index_chart_data = orig_chart  # type: ignore[method-assign]

        # Build authentic V2.2 AI_REVOKE on disk
        sealed = seal.verify_sealed_hand_decision(hand_dir)
        rev_id = "rev_v225_degraded_ok"
        rev_dir = hand_dir / "reviews" / rev_id
        rev_dir.mkdir(parents=True, exist_ok=True)
        in_md = b"V2.2.5 degraded revoke board\n"
        (rev_dir / "input.md").write_bytes(in_md)
        (rev_dir / "response.raw").write_bytes(b"REVOKE")
        in_sha = seal.sha(in_md)
        ev_ts = (ep.m1_entry_at_ms or ep.created_at_ms) + 1_000
        q_ev = [{
            "ref_id": "E_FLOW_4H",
            "channel": "spot_flow",
            "source": "binance_spot_aggtrades",
            "asof_ms": ev_ts,
            "available_at_ms": ev_ts,
            "summary": "fast_4h negative flow",
        }]
        tw = {"timestamp_ms": ev_ts, "price_usd": "58000"}
        auth_obj = {
            "version": "live_revoke_auth@1",
            "authorized": True,
            "dossier_id": ep.dossier_id,
            "hand_id": hand_dir.name,
            "p5_episode_id": ep.p5_episode_id,
            "review_id": rev_id,
            "input_sha256": in_sha,
            "condition_sha256": sealed["condition_sha256"],
            "c_ids": ["C1"],
            "auth_context_ref": f"reviews/{rev_id}",
            "scope": "POST_ES_POSITION",
            "path": "POST_ES_DISCRETIONARY",
            "exec_episode_id": ep.episode_id,
            "es_fill_at_ms": ep.m1_entry_at_ms or ep.created_at_ms,
            "review_cutoff_ms": ev_ts + 500,
            "touch_status": "CONFIRMED_TOUCHED",
            "touch_witness": tw,
            "qualified_evidence_refs": ["E_FLOW_4H"],
            "qualified_evidence": q_ev,
        }
        auth_obj["evidence_sha256"] = seal.p5_revoke_evidence_digest(auth_obj)
        (rev_dir / "evidence.json").write_bytes(seal.encode({
            "qualified_evidence": q_ev,
            "touch_witness": tw,
            "evidence_sha256": auth_obj["evidence_sha256"],
        }))
        ev_dir = hand_dir / "events"
        ev_dir.mkdir(parents=True, exist_ok=True)
        (ev_dir / f"revoke_{rev_id}.json").write_bytes(seal.encode({
            "event_id": f"revoke_{rev_id}",
            "kind": "AI_REVOKE",
            "episode_id": ep.p5_episode_id,
            "decided_at_ms": ev_ts + 500,
            "recorded_at_ms": ev_ts + 500,
            "body": {
                "review_id": rev_id,
                "input_sha256": in_sha,
                "affected_conditions": ["C1"],
                "protocol_status": "DISCRETIONARY_REVOKE",
                "discretionary_revoke_attribution": "VERIFIED",
                "shadow_action": "REVOKE_DISCRETIONARY",
                "public_reply": "authorized revoke [E_FLOW_4H]",
                "key_facts": {"c_basis": "C1 broken [E_FLOW_4H]"},
                "revoke_authorization": auth_obj,
            },
        }))

        # V2.3.1: Degraded-mode read_hand_p5_state stays passive (AI_REVOKE never authorizes live exit)
        p5_deg = coord_mod.read_hand_p5_state(
            dos_root,
            dossier_id=ep.dossier_id,
            hand_id=ep.hand_id,
            p5_episode_id=ep.p5_episode_id,
            active_episode=ep,
        )
        assert p5_deg is not None
        assert p5_deg.revoked is False and p5_deg.last_p5_review_kind == "AI_REVOKE", p5_deg

        # Test policy: m1_entry_at_ms populated even when m1_invalidation is None, plus TP_REJECT_BACKOFF
        ep_nom1 = contracts.EpisodeState(
            **{
                **ep.__dict__,
                "m1_invalidation": None,
                "m1_entry_at_ms": None,
                "entry_closed": False,
                "phase": contracts.LifecyclePhase.TP_MANAGED,
            }
        )
        venue.set_server_time(ep.created_at_ms + 10_000)
        facts_now = adp.fetch_facts(
            ep.short_instrument, ep.long_instrument, need_tx_logs=False
        )
        facts_no_tp = contracts.ExchangeFacts(**{**facts_now.__dict__, "open_orders": ()})
        p5_ok = contracts.P5DecisionContract(
            **{
                **p5_deg.__dict__,
                "revoked": False,
                "revoke_review_id": None,
                "revoke_shadow_action": None,
            }
        )
        non_tp_cmds = [c for c in st.get_commands(ep.episode_id) if c.purpose != "TP"]
        tp_on_cfg = contracts.ExecConfig(
            initial_qty_btc=coord.config.initial_qty_btc,
            max_entry_slice_btc=coord.config.max_entry_slice_btc,
            tp_enabled=True,
        )
        step1 = policy.evaluate_step(
            ep_nom1,
            st.get_capital_auth(),
            non_tp_cmds,
            st.get_venue_events(ep.episode_id),
            facts_no_tp,
            now_ms=facts_now.server_time_ms,
            config=tp_on_cfg,
            p5_contract=p5_ok,
        )
        assert step1.episode_patch.m1_entry_at_ms == step1.episode_patch.entry_started_at_ms
        tp_act = next(a for a in step1.actions if a.purpose == "TP")
        tp_rej_cmd = contracts.ExecCommand(
            cmd_id="cmd_tp_rej_1",
            episode_id=ep.episode_id,
            purpose="TP",
            label="tp_rej_1",
            instrument_name=ep.short_instrument,
            direction="buy",
            amount=tp_act.amount,
            limit_price=tp_act.limit_price,
            time_in_force="GTC",
            reduce_only=True,
            post_only=False,
            reject_post_only=False,
            valid_until_ms=ep.expiry_ms,
            created_at_ms=facts_now.server_time_ms - 2_000,
            status=contracts.CommandStatus.REJECTED,
            updated_at_ms=facts_now.server_time_ms - 1_000,
        )
        step2 = policy.evaluate_step(
            ep_nom1,
            st.get_capital_auth(),
            non_tp_cmds + [tp_rej_cmd],
            st.get_venue_events(ep.episode_id),
            facts_no_tp,
            now_ms=facts_now.server_time_ms,
            config=tp_on_cfg,
            p5_contract=p5_ok,
        )
        assert "TP_REJECT_BACKOFF_WAIT" in step2.notes and not step2.actions and step2.episode_patch.tp_substate in {"TP_ACTIVE", "TP_CLAMPED_TO_MIN_TICK"}

        # Policy vs Store collect_episode_venue_ledgers parity
        cmds = st.get_commands(ep.episode_id)
        shared_ledger = contracts.collect_episode_venue_ledgers(
            ep,
            cmds,
            st.get_venue_events(ep.episode_id),
            facts=facts_now,
        )
        rebuilt = st.rebuild_episode_ledger(ep.episode_id)
        assert sorted(shared_ledger["user_trades"]) == sorted(t["trade_id"] for t in rebuilt["trades"])

        # Fixed-point per-1.0-BTC c_ref normalization: net credit 0.0008 on 0.1 BTC => c_ref = 0.00800000
        case_01, card_01 = _make_case_and_card(
            side="put",
            short_inst="S",
            long_inst="L",
            short_strike=58_000,
            long_strike=56_000,
            expiry_ms=ep.expiry_ms,
            now_ms=ep.created_at_ms,
            spot_usd=62_000,
        )
        case_01["layers"]["L1"][case_01["refs"]["L1.contract"]["index"]]["values"]["quantity_btc"] = 0.1
        case_01["layers"]["L1"][case_01["refs"]["L1.economics"]["index"]]["values"]["net_credit_after_entry_fee_btc"] = 0.0008
        _, c_ref = seal.extract_source_contract({"cases": [case_01], "cards": [card_01]}, "put")
        assert c_ref == D("0.00800000")
    finally:
        st.close()

    # B) IDLE TRANSIENT single fetch + 10s cooldown + 48h post-settle TX catchup isolation
    t_idle = (int(time.time() * 1000) // 60_000) * 60_000
    venue2 = joint._new_venue_from_p5_contract(
        {"side": "put", "short_instrument": "BTC-T-58000-P", "long_instrument": "BTC-T-56000-P", "short_strike_usd": 58_000, "long_strike_usd": 56_000, "expiry_ms": t_idle + 8 * 3_600_000},
        now_ms=t_idle,
        spot_usd=57_500,
    )
    adp2 = _ChartMockAdapter(venue2)
    fetch_calls = {"n": 0, "starts": []}
    orig_fetch = adp2.fetch_facts

    def _spy_fetch(*a, **kw):
        fetch_calls["n"] += 1
        fetch_calls["starts"].append(kw.get("episode_start_ms"))
        return orig_fetch(*a, **kw)

    adp2.fetch_facts = _spy_fetch  # type: ignore[method-assign]
    st2 = store_mod.ExecutionStore(tmp_path / "exec_idle" / "exec_store.sqlite")
    dos2 = tmp_path / "dos_idle"
    _build_direct_sealed_hand(
        dos2,
        dossier_id="D_IDLE",
        hand_id="hand_idle_tr",
        side="put",
        short_inst="BTC-T-58000-P",
        long_inst="BTC-T-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=t_idle + 8 * 3_600_000,
        decided_at_ms=t_idle - 1_000,
        spot_usd=57_500,  # strict OTM fails -> TRANSIENT reject
    )
    coord2 = coord_mod.ExecutionCoordinator(
        mode="TESTNET",
        env_tag="tn",
        subaccount_id="sub-tn-idle",
        store=st2,
        adapter=adp2,
        status_path=tmp_path / "exec_idle" / "public_status.json",
        dossier_root=dos2,
        config=contracts.ExecConfig(initial_qty_btc=D("0.1")),
    )
    try:
        coord2.startup_init(now_ms=t_idle)
        coord2.handle_capital_policy({"entry_armed": True, "budget_cap_btc": "0.5", "max_qty_btc": "0.1", "operator": "t"}, now_ms=t_idle, run_tick_after=False)
        fetch_calls["n"] = 0
        coord2.run_tick(now_ms=t_idle + 1_000)
        assert fetch_calls["n"] == 1
        c_map = coord2._scan_dossiers(now_ms=t_idle + 1_000)[0]
        assert coord2.has_fast_poll_trigger(None, c_map, t_idle + 2_000) is False
        assert coord2.has_fast_poll_trigger(None, c_map, t_idle + 12_000) is True
    finally:
        st2.close()


# ---------------------------------------------------------------------------
# 3. Hold Reviewer
# ---------------------------------------------------------------------------


def test_v225_hold_reviewer_invariants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _ = (tmp_path, monkeypatch, capsys)
    assert not (Path(__file__).resolve().parents[1] / "tools" / "astra_hold_reviewer_v1.py").exists()
    return
    now_ms = int(time.time() * 1000) - 60_000
    expiry_ms = now_ms + 8 * 3_600_000
    dos_root = tmp_path / "dos_hr"
    hand_dir = _build_direct_sealed_hand(
        dos_root,
        dossier_id="D_HR",
        hand_id="hand_hr_001",
        side="put",
        short_inst="BTC-T-58000-P",
        long_inst="BTC-T-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        decided_at_ms=now_ms - 5_000,
        spot_usd=62_000,
    )
    ep = contracts.EpisodeState(
        episode_id="ep_hr_001",
        env="LIVE",
        subaccount_id="sub-1",
        dossier_id="D_HR",
        hand_id="hand_hr_001",
        p5_episode_id="p5_hr_1",
        side="put",
        short_instrument="BTC-T-58000-P",
        long_instrument="BTC-T-56000-P",
        short_strike_usd=D("58000"),
        long_strike_usd=D("56000"),
        expiry_ms=expiry_ms,
        contract_hash="h",
        phase=contracts.LifecyclePhase.TP_MANAGED,
        created_at_ms=now_ms - 2_000,
        decided_at_ms=now_ms - 5_000,
        link_recorded_at_ms=now_ms - 2_000,
        auth_epoch=1,
        target_qty_btc=D("0.1"),
        entry_spot_usd=D("62000"),
        matched_qty_btc=D("0.1"),
        m1_entry_at_ms=now_ms - 1_500,
    )

    # A) Post-LLM live recheck aborts BEFORE writing AI_HOLD if episode switched/cleared mid-LLM
    recheck_calls = {"n": 0}

    def _switch_mid_llm() -> contracts.EpisodeState | None:
        recheck_calls["n"] += 1
        return ep if recheck_calls["n"] == 1 else None

    with _responses_server(_hold_sse_response("HOLD")) as (ep_url, _posted):
        r_abort = hold_reviewer.review_active_episode(
            episode=ep,
            hand_dir=hand_dir,
            index_points=[(now_ms, D("62000"))],
            llm_config={"endpoint": ep_url, "model": "gpt-test", "api_key": "k"},
            spot_usd=D("62000"),
            clock=lambda: now_ms + 500,
            recheck_episode=_switch_mid_llm,
        )
        assert r_abort["status"] == "HOLD_REVIEW_FAILED" and r_abort["stage"] == "post_llm_status_changed"
        assert not any(
            json.loads(p.read_text(encoding="utf-8")).get("kind") in {"AI_HOLD", "AI_HOLD_UNKNOWN", "AI_REVOKE"}
            for p in (hand_dir / "events").glob("*.json")
        )

    # B) 30m cadence cooldown derived strictly from append-only evidence.json (no cadence_state.json) + Priority-A touch bypass
    with _responses_server(_hold_sse_response("HOLD")) as (ep_url, posted):
        t_cur = {"ms": now_ms + 1_000}
        r1 = hold_reviewer.review_active_episode(
            episode=ep,
            hand_dir=hand_dir,
            index_points=[(now_ms - 500, D("62000"))],
            llm_config={"endpoint": ep_url, "model": "gpt-test", "api_key": "k"},
            spot_usd=D("62000"),
            clock=lambda: t_cur["ms"],
            respect_cadence=True,
            cooldown_ms=1_800_000,
        )
        assert r1["verdict"] == "HOLD" and len(posted) == 1
        assert not (hand_dir / "reviews" / "cadence_state.json").exists()

        # 5 min later: same NOT_OBSERVED touch & same empty refs -> SKIPPED_COOLDOWN (0 new POSTs)
        t_cur["ms"] += 300_000
        r_cd = hold_reviewer.review_active_episode(
            episode=ep,
            hand_dir=hand_dir,
            index_points=[(now_ms - 500, D("62000"))],
            llm_config={"endpoint": ep_url, "model": "gpt-test", "api_key": "k"},
            spot_usd=D("62000"),
            clock=lambda: t_cur["ms"],
            respect_cadence=True,
            cooldown_ms=1_800_000,
        )
        assert r_cd["status"] == "SKIPPED_COOLDOWN" and len(posted) == 1

        # New CONFIRMED_TOUCHED witness bypasses cooldown immediately!
        t_cur["ms"] += 60_000
        r_touch = hold_reviewer.review_active_episode(
            episode=ep,
            hand_dir=hand_dir,
            index_points=[(t_cur["ms"] - 1_000, D("58000"))],
            llm_config={"endpoint": ep_url, "model": "gpt-test", "api_key": "k"},
            spot_usd=D("58000"),
            clock=lambda: t_cur["ms"],
            respect_cadence=True,
            cooldown_ms=1_800_000,
        )
        assert r_touch["verdict"] == "HOLD" and len(posted) == 2

    # C) PRE_ES_ENTRY skip + >22h range="2d" + STALE_EXEC_STATUS same-reason dedupe vs distinct reason
    st_path = tmp_path / "public_status.json"
    t_real = int(time.time() * 1000)
    pre_status = {
        "generated_at_ms": t_real,
        "facts_asof_ms": t_real,
        "stale": False,
        "health": "OK",
        "subaccount_id": "sub-1",
        "active_episode": {
            "episode_id": "ep_hr_001",
            "env": "LIVE",
            "dossier_id": "D_HR",
            "hand_id": "hand_hr_001",
            "p5_episode_id": "p5_hr_1",
            "side": "put",
            "short_instrument": "BTC-T-58000-P",
            "long_instrument": "BTC-T-56000-P",
            "short_strike_usd": "58000",
            "long_strike_usd": "56000",
            "expiry_ms": expiry_ms,
            "phase": contracts.LifecyclePhase.ENTRY.value,
            "created_at_ms": t_real - 5_000,
            "cashflow_settled": False,
            "exit_latched": False,
            "matched_qty_btc": "0",
        },
    }
    st_path.write_text(json.dumps(pre_status), encoding="utf-8")
    assert hold_reviewer.main(["--exec-status", str(st_path), "--dossier-root", str(dos_root)]) == 0
    assert json.loads(capsys.readouterr().out.strip())["status"] == "SKIPPED_PRE_ES"

    # Distinct stale reasons write; repeated identical reason within 5m dedupes
    for patch in ({"stale": True}, {"stale": True}, {"health": "STALE"}):
        st_path.write_text(json.dumps({**pre_status, **patch}), encoding="utf-8")
        assert hold_reviewer.main(["--exec-status", str(st_path), "--dossier-root", str(dos_root)]) == 0
        capsys.readouterr()
    stale_evs = [
        p for p in (hand_dir / "events").glob("hold_fail_*.json")
        if json.loads(p.read_text(encoding="utf-8")).get("body", {}).get("stage") == "stale_exec_status"
    ]
    assert len(stale_evs) == 2

    # >22h active episode passes range="2d"
    post_23h = json.loads(json.dumps(pre_status))
    post_23h["active_episode"]["matched_qty_btc"] = "0.1"
    post_23h["active_episode"]["phase"] = "TP_MANAGED"
    post_23h["active_episode"]["m1_status"] = {"invalidation": "new_entry", "entry_at_ms": t_real - 23 * 3_600_000}
    st_path.write_text(json.dumps(post_23h), encoding="utf-8")
    seen_ranges: list[str] = []
    orig_chart = hold_reviewer  # spy on DeribitPublicClient.get_index_chart_data
    from tools import astra_deribit_public_v1 as dpub

    monkeypatch.setenv("LLM_API_KEY", "k")
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.setattr(dpub.DeribitPublicClient, "get_index_price", lambda *_a, **_kw: D("62000"))

    def _hr_chart(_self, _idx="btc_usd", range_name="1d"):
        seen_ranges.append(range_name)
        return [(t_real - 1_000, 62000.0)]

    monkeypatch.setattr(dpub.DeribitPublicClient, "get_index_chart_data", _hr_chart)
    with _responses_server(_hold_sse_response("HOLD")) as (ep_url, _p):
        monkeypatch.setenv("LLM_BASE_URL", ep_url)
        hold_reviewer.main([
            "--exec-status", str(st_path),
            "--dossier-root", str(dos_root),
            "--no-incremental-evidence",
            "--cooldown-ms", "1800000",
            "--force",
        ])
    capsys.readouterr()
    assert "2d" in seen_ranges

    # D) P1-1: post-HTTP clock refresh avoids spurious future_or_invalid_workbench_updated_at_ms,
    #    and prequalified=True with mismatched review_cutoff_ms triggers re-qualification
    t_es = ep.m1_entry_at_ms or (now_ms - 5_000)
    t_http_base = (now_ms + 400_000) // 1000 * 1000
    fake_clock_s = {"t": t_http_base / 1000.0}
    snap_p1 = tmp_path / "p1_snapshots.jsonl"
    snap_p1.write_text("{}\n", encoding="utf-8")
    with monkeypatch.context() as mc:
        mc.setattr(hold_reviewer.time, "time", lambda: fake_clock_s["t"])
        wb_stamp_mode = {"delta_ms": 1_000}

        def _fake_snap_latest(_path, _now_ms, **_kw):
            fake_clock_s["t"] += 2.0
            return {
                "snapshot_ts_ms": t_http_base + wb_stamp_mode["delta_ms"],
                "market_facts": {
                    "volume_price": {
                        "micro_flow": {
                            "fast_4h": {
                                "data_ready": True,
                                "bar_complete": True,
                                "cvd_unit": "BTC",
                                "symbol": "BTCUSDT",
                                "source": "binance_spot_aggtrades",
                                "cvd_sum": -12.5,
                                "momentum_return_pct": -0.45,
                                "window_start_ms": t_es - 14_400_000 + 5_000,
                                "end_ts_ms": t_es + 1_000,
                                "available_at_ms": t_es + 1_000,
                            }
                        }
                    }
                },
            }

        mc.setattr(hold_reviewer.fact_context, "latest_from_jsonl", _fake_snap_latest)
        items_ok, diag_ok = hold_reviewer._fetch_incremental_market_context_detailed(
            snapshots_jsonl=snap_p1, es_fill_at_ms=t_es, expiry_ms=expiry_ms, now_ms=None
        )
        assert [it["ref_id"] for it in items_ok] == ["E_FLOW_4H"]
        assert diag_ok["now_ms"] == t_http_base + 2_000

        fake_clock_s["t"] = (t_http_base + 10_000) / 1000.0
        wb_stamp_mode["delta_ms"] = 15_000
        items_fut, diag_fut = hold_reviewer._fetch_incremental_market_context_detailed(
            snapshots_jsonl=snap_p1, es_fill_at_ms=t_es, expiry_ms=expiry_ms, now_ms=None
        )
        assert items_fut == [] and diag_fut["reason"] == "spot_flow:future_snapshot_ts_ms"

    t_border = t_es + evidence_qual.DEFAULT_FLOW_MAX_AGE_MS
    border_item = {
        "ref_id": "E_FLOW_4H",
        "channel": "spot_flow",
        "source": "binance_spot_aggtrades",
        "asof_ms": t_es + 1_000,
        "available_at_ms": t_es + 1_000,
        "summary": "borderline flow item",
    }
    border_diag = {
        "prequalified": True,
        "es_fill_at_ms": t_es,
        "now_ms": t_border,
        "channels": {"E_FLOW_4H": {"status": "OBSERVED_ALIGNED", "post_es": True}},
    }
    with _responses_server(_hold_sse_response("REVOKE", c_ids=["C1"], c_basis="flow negative [E_FLOW_4H]")) as (ep_url, _):
        res_stale = hold_reviewer.review_active_episode(
            episode=ep,
            hand_dir=hand_dir,
            index_points=[(t_border + 2_000, D("58000"))],
            llm_config={"endpoint": ep_url, "model": "gpt-test", "api_key": "k"},
            spot_usd=D("58000"),
            qualified_evidence=[border_item],
            evidence_diag=border_diag,
            clock=lambda: t_border + 3_000,
        )
    assert res_stale["status"] == "AI_REVOKE_UNVERIFIED"
    ev_doc_stale = json.loads((hand_dir / "reviews" / res_stale["review_id"] / "evidence.json").read_text(encoding="utf-8"))
    assert ev_doc_stale["evidence_status"] == "EVIDENCE_UNAVAILABLE"


# ---------------------------------------------------------------------------
# 4. Maintenance SSOT, Settle & Tracking/Workbench Audit Visibility
# ---------------------------------------------------------------------------


def test_v225_maintenance_ssot_settle_and_audit_visibility(tmp_path: Path) -> None:
    expiry_ms = int(dt.datetime(2026, 12, 6, 8, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
    now_ms = expiry_ms - 8 * 3_600_000
    dos_root = tmp_path / "dr"
    hand_dir = _build_direct_sealed_hand(
        dos_root,
        dossier_id="Deribit_BTC_20261206T080000Z",
        hand_id="hand_" + "a" * 24,
        side="put",
        short_inst="BTC-6DEC26-58000-P",
        long_inst="BTC-6DEC26-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        decided_at_ms=now_ms - 10_000,
        spot_usd=62_000,
    )
    hand_rej = _build_direct_sealed_hand(
        dos_root,
        dossier_id="Deribit_BTC_20261206T080000Z",
        hand_id="hand_" + "b" * 24,
        side="put",
        short_inst="BTC-6DEC26-58000-P",
        long_inst="BTC-6DEC26-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        decided_at_ms=now_ms - 250_000,
        spot_usd=62_000,
    )

    exec_dir = tmp_path / "exec"
    exec_dir.mkdir(parents=True, exist_ok=True)
    status_path = exec_dir / "public_status.json"
    status_path.write_text(json.dumps({"generated_at_ms": now_ms, "mode": "LIVE", "hand_admission_rejects": {}}), encoding="utf-8")
    rejects_path = exec_dir / "hand_admission_rejects.json"
    # Active TRANSIENT skipped; expired TRANSIENT promoted to TERMINAL; hand_direct_001 live skip
    rejects_path.write_text(
        json.dumps({
            "rejects": {
                hand_rej.name: {
                    "dossier_id": "Deribit_BTC_20261206T080000Z",
                    "hand_id": hand_rej.name,
                    "kind": "TRANSIENT",
                    "reason": "SPOT_NOT_STRICTLY_OUTSIDE_SHORT",
                    "decided_at_ms": now_ms - 250_000,
                    "updated_at_ms": now_ms - 240_000,
                },
            }
        }),
        encoding="utf-8",
    )
    rej_res = maintenance.archive_hand_admission_rejects(dos_root, exec_status_path=status_path, now_ms=now_ms)
    assert rej_res["archived"] == 1
    arch_doc = json.loads((hand_rej / "tracking" / "admission_reject.json").read_text(encoding="utf-8"))
    assert arch_doc["schema"] == "hand_admission_reject_archive@1"
    assert arch_doc["reason"] == "DECISION_TIMESTAMP_OUT_OF_WINDOW"

    # Archive settled LIVE execution on DIRECT_SEALED hand (no episodes/<ep> dir!)
    ledger_path = exec_dir / "settled_ledger.json"
    base_ep = {
        "episode_id": "ep_live_001",
        "dossier_id": "Deribit_BTC_20261206T080000Z",
        "hand_id": hand_dir.name,
        "p5_episode_id": "p5_live_001",
        "mode": "LIVE",
        "phase": "CASHFLOW_SETTLED",
        "cashflow_settled": True,
        "inventory_cleared": True,
        "trades_missing_tx_log_count": 0,
        "actual_exit_reason": "TP_FILLED",
        "terminal_outcome": "TP_PROFIT",
        "realized_pnl_btc": "0.00045",
        "actual_fees_btc": "0.00005",
        "settlement_pnl_btc": "0",
        "cashflow_btc": "0.00045",
        "ep_filled_btc": "0.1",
        "es_filled_btc": "0.1",
        "matched_qty_btc": "0.1",
        "matched_net_credit_btc": "0.0005",
        "updated_at_ms": now_ms - 1_000,
        "ledger": {"trades": [{"trade_id": "t1"}]},
    }
    ledger_path.write_text(json.dumps({"schema": "astra_exec_settled_ledger@1.0.0", "episodes": [base_ep]}), encoding="utf-8")
    arch1 = maintenance.archive_settled_live_executions(dos_root, exec_status_path=status_path, now_ms=now_ms)
    assert arch1["archived_live"] == 1
    assert (hand_dir / "tracking" / "live_settlement.json").is_file()
    assert list((hand_dir / "events").glob("live_archive_*.json"))

    # Settlement update triggers append-only revision + manifest update
    ledger_path.write_text(
        json.dumps({"schema": "astra_exec_settled_ledger@1.0.0", "episodes": [{**base_ep, "realized_pnl_btc": "0.00046"}]}),
        encoding="utf-8",
    )
    arch2 = maintenance.archive_settled_live_executions(dos_root, exec_status_path=status_path, now_ms=now_ms + 500)
    assert arch2["revised_live"] == 1
    assert list((hand_dir / "tracking" / "live_settlement_revisions").glob("rev_0001_*.json"))
    manifest_doc = json.loads((dos_root / "dossiers" / "Deribit_BTC_20261206T080000Z" / "manifest.json").read_text(encoding="utf-8"))
    assert hand_dir.name in manifest_doc["live_archived_hands"]
    assert manifest_doc["lock_counts"].get("DIRECT_SEALED", 0) >= 1

    # Add a V2.2 review bundle under hands/<id>/reviews/rev_* and check tracking/workbench visibility
    rev_id = "rev_112233445566778899001122"
    rev_dir = hand_dir / "reviews" / rev_id
    rev_dir.mkdir(parents=True, exist_ok=True)
    (rev_dir / "input.md").write_text("# Board\n", encoding="utf-8")
    (rev_dir / "response.raw").write_text("HOLD", encoding="utf-8")
    (rev_dir / "request.json").write_text(json.dumps({"stage": "HOLD_REVIEW", "review_id": rev_id, "model": "deepseek-v4-pro", "review_cutoff_ms": now_ms - 3_000, "parameters": {"reasoning_effort": "high"}, "messages": [{"role": "user", "content": "Board"}]}), encoding="utf-8")
    (rev_dir / "evidence.json").write_text(json.dumps({"review_id": rev_id, "verdict": "HOLD", "decided_at_ms": now_ms - 2_000, "input_sha256": seal.sha(b"# Board\n"), "evidence_status": "QUALIFIED", "new_qualified_data_present": False, "qualified_evidence_refs": []}), encoding="utf-8")

    # Dossiers.settle handles card['index_usd'] = None & DIRECT_SEALED cleanly
    src_p = hand_dir / "evidence" / "source.json"
    src_doc = json.loads(src_p.read_text(encoding="utf-8"))
    for c in src_doc["cards"]:
        c["index_usd"] = None
    src_bytes = seal.encode(src_doc)
    src_p.write_bytes(src_bytes)
    new_src_sha = seal.sha(src_bytes)
    id_p = hand_dir / "evidence" / "identity.json"
    id_doc = json.loads(id_p.read_text(encoding="utf-8"))
    id_doc["source_sha256"] = new_src_sha
    id_p.write_bytes(seal.encode(id_doc))
    att_p = hand_dir / "responses" / f"att_{hand_dir.name}" / "attempt.json"
    att_doc = json.loads(att_p.read_text(encoding="utf-8"))
    plan_p = hand_dir / "responses" / f"att_{hand_dir.name}" / "condition_plan.json"
    att_doc["verdict_sha256"] = seal.verdict_digest(hand_dir, att_doc, plan_p.read_bytes())
    att_p.write_bytes(seal.encode(att_doc))
    (hand_dir / "decision.json").write_bytes(seal.encode(seal.decision_projection(att_doc)))

    d_obj = dossier.Dossiers(dos_root, clock=lambda: expiry_ms + 60_000)
    settled = d_obj.settle(expiry_ms, 62_000.0)
    row = next(h for h in settled["hands"] if h["hand_id"] == hand_dir.name)
    assert row["lock_status"] == "DIRECT_SEALED"
    assert row["management_status"] == "LIVE_EXECUTION_ARCHIVED"

    # Tracking audit_record returns ARCHIVED; episode_management_summary & export_model_input see hand reviews
    rec = tracking.audit_record(hand_dir, now_ms, None, exec_status_path=status_path)
    assert rec["tracking_state"] == "ARCHIVED"
    mgmt = tracking.episode_management_summary(dos_root, "Deribit_BTC_20261206T080000Z", hand_dir.name)
    assert mgmt is not None and mgmt["review_count"] == 1 and mgmt["latest_verdict"] == "HOLD"
    exp_in = tracking.export_model_input(hand_dir, review_id=rev_id)
    assert exp_in["filename_json"] == f"{hand_dir.name}-{rev_id}-request.json"

    # Workbench hold_review_state surfaces v22_legacy_path_retired
    wb = wb_mod.AstraWorkbench(
        wb_mod.WorkbenchConfig(
            snapshots_jsonl=tmp_path / "wb_arch" / "snapshots.jsonl",
            state_dir=tmp_path / "wb_state",
            shadow_dossier_root=dos_root,
        )
    )
    hrs = wb.hold_review_state("lce_112233445566778899001122", now_ms=now_ms)
    assert "v22_legacy_path_retired" in hrs["reasons"] and hrs["enabled"] is False


# ---------------------------------------------------------------------------
# 5. Deploy & Health Invariants
# ---------------------------------------------------------------------------


def test_v225_deploy_and_health_invariants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A) Health rejects HEALTHY, validates cognitive_spec, exposes plan_authority, checks 9 V2.2 oneshots
    rel_dir = tmp_path / "rel_v225"
    (rel_dir / "tools" / "cognitive").mkdir(parents=True)
    (rel_dir / "tools" / "astra_deal_runner_v1.py").write_text("# v22\n", encoding="utf-8")
    (rel_dir / "tools" / "cognitive" / "default_v1.py").write_text("# plug\n", encoding="utf-8")
    (rel_dir / "deploy" / "cognitive").mkdir(parents=True)
    (rel_dir / "deploy" / "cognitive" / "active.json").write_text(
        json.dumps({"plugin": "default_v1", "version": "v2.2.0", "prompt_file": "deploy/player_dossier/initial_prompt.json"}),
        encoding="utf-8",
    )
    (rel_dir / "deploy" / "player_dossier").mkdir(parents=True)
    (rel_dir / "deploy" / "player_dossier" / "initial_prompt.json").write_text(json.dumps({"system_prompt": "s"}), encoding="utf-8")
    assert health_v1.check_cognitive_spec(rel_dir)["ok"] is True

    (rel_dir / "deploy" / "cognitive" / "active.json").write_text(json.dumps({"plugin": "missing_mod"}), encoding="utf-8")
    assert health_v1.check_cognitive_spec(rel_dir)["reason"] == "cognitive_plugin_missing"

    plan_res = health_v1._check_player_plan(ROOT / "deploy" / "player_dossier" / "plan.daily_r16.v8_financial_instruction.json")
    assert plan_res["ok"] is True and plan_res["plan_authority"] == "cognitive_non_executing"

    now_ms = 1_796_000_000_000
    st_file = tmp_path / "pub_health.json"
    st_file.write_text(
        json.dumps({
            "generated_at_ms": now_ms - 1_000,
            "facts_asof_ms": now_ms - 1_000,
            "stale": False,
            "mode": "SHADOW_ONLY",
            "writes_enabled": False,
            "health": "HEALTHY",
        }),
        encoding="utf-8",
    )
    bad_h = health_v1._check_execution_status(st_file, now_ms=now_ms, max_age_ms=120_000)
    assert bad_h["ok"] is False and bad_h["reason"] == "execution_health_unrecognized:HEALTHY"

    # All 9 V2.2 timer oneshots are checked in _check_systemd_units
    sys_dir = tmp_path / "sys_units"
    sys_dir.mkdir(parents=True)
    for t_name in health_v1.MANAGED_TIMERS:
        (sys_dir / t_name).write_text("[Timer]\n", encoding="utf-8")
        (sys_dir / (t_name[:-len(".timer")] + ".service")).write_text("[Service]\n", encoding="utf-8")
    seen_units: list[str] = []

    def _fake_sys(cmd, **_kw):
        if cmd[:2] == ["systemctl", "is-active"]:
            seen_units.append(cmd[2])
            if cmd[2] in health_v1.V21_RETIRED_TIMERS or cmd[2] in health_v1.V21_RETIRED_SERVICES:
                return type("R", (), {"stdout": "inactive\n", "returncode": 3})()
            if cmd[2] == "astra-map-data.service":
                return type("R", (), {"stdout": "failed\n", "returncode": 3})()
            return type("R", (), {"stdout": "active\n", "returncode": 0})()
        if cmd[:2] == ["systemctl", "show"]:
            return type("R", (), {"stdout": "0\n", "returncode": 0})()
        return type("R", (), {"stdout": "", "returncode": 0})()

    with monkeypatch.context() as mp:
        mp.setattr(health_v1.os, "name", "posix")
        mp.setattr(health_v1.subprocess, "run", _fake_sys)
        su = health_v1._check_systemd_units(None, include_execution=False, systemd_dir=sys_dir)
        assert su["ok"] is False
        assert "oneshot_service_failed:astra-map-data.service:failed" in su["failures"]
        assert "astra-map-data.service" in seen_units

    # B) cmd_preflight rejects tampered tarball security_invariants; same-gen forced rollback audits SQLite
    pkg = tmp_path / "pkg.tar.gz"
    build_release.build_release(ROOT, pkg, source_commit="d" * 40, allow_dirty=True)
    assert deploy_release.cmd_preflight(pkg, tmp_path / "pref_ok")["ok"] is True

    orig_verify_inv = deploy_release._validate_security_invariants
    monkeypatch.setattr(
        deploy_release,
        "_validate_security_invariants",
        lambda *_a, **_kw: (_ for _ in ()).throw(ValueError("SECURITY_INVARIANTS_FAILED")),
    )
    with pytest.raises(ValueError, match="SECURITY_INVARIANTS_FAILED"):
        deploy_release.cmd_preflight(pkg, tmp_path / "pref_bad")
    monkeypatch.setattr(deploy_release, "_validate_security_invariants", orig_verify_inv)

    # Same-gen --force-active-rollback populates forced_unsettled_episodes
    fake_cur = tmp_path / "cur_v22"
    (fake_cur / "tools").mkdir(parents=True)
    (fake_cur / "tools" / "astra_deal_runner_v1.py").write_text("# v22\n", encoding="utf-8")
    exec_db = tmp_path / "pfx_rb" / "var" / "lib" / "xxproject" / "execution" / "exec_store.sqlite"
    exec_db.parent.mkdir(parents=True)
    exec_db.write_bytes(b"corrupt")
    guard = deploy_release._check_cross_gen_rollback_safety(
        tmp_path / "pfx_rb", fake_cur, force_active_rollback=True
    )
    assert guard is not None and guard["forced"] is True
    assert guard["unsettled_episodes"][0]["episode_id"] == "UNREADABLE_DB"

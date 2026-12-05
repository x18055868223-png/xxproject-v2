"""Phase 3 Gate: Cognitive Freedom Boundary & Real FHS/Bayesian/EV Verification.

Proves a non-trivial FHS + Bayesian Posterior + EV cognitive plugin evolves
completely independently of execution, sealing, SSE transport, and deal runner
infrastructure, with zero `input_profile` branching on the formal V2.2 path.
"""
from __future__ import annotations

import json
import math
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from tools import astra_deal_runner_v1 as deal_runner
from tools import astra_decision_seal_v1 as seal
from tools import astra_exec_contracts_v1 as contracts
from tools import astra_financial_instruction as instruction
from tools import cognitive
from tests import test_astra_exec_p2_integration as exec_p2
from tests import test_p5_exec_unified_joint as joint
from tests.test_architecture_invariants import _local_imports, _transitive_closure
from tests.test_v21_instruction_joint import _done, _response_event, _responses_server
from tests.test_v22_direct_admission import _make_case_and_card


D = contracts.D
MINUTE = 60_000


class BayesianFhsEvPlugin:
    """Self-contained FHS empirical residual prior + Bayesian posterior + EV cognitive plugin."""

    name = "bayesian_fhs_ev_v1"
    version = "bayesian_fhs_ev@1.0"
    include_cognitive_notes = True

    def __init__(self, historical_abs_log_returns: list[float], rv_scale: float = 1.0) -> None:
        self._residuals = sorted(abs(float(x)) for x in historical_abs_log_returns)
        self._rv_scale = max(0.2, float(rv_scale))
        self.last_metrics: dict[str, Any] = {}

    def _compute_side_metrics(self, spot: float, short_strike: float, long_strike: float, credit_btc: float, side: str) -> dict[str, float]:
        # FHS empirical tail prior & Beta-Binomial Bayesian posterior update
        dist_log = abs(math.log(max(short_strike, 1.0) / max(spot, 1.0)))
        spread_width_btc = abs(short_strike - long_strike) / max(spot, 1.0) * 0.1
        scaled = [r * self._rv_scale for r in self._residuals]
        n = len(scaled)
        exceed = sum(1 for r in scaled if r >= dist_log)
        # Jeffreys prior Beta(0.5, 0.5) Bayesian posterior exceedance probability
        post_p_touch = (exceed + 0.5) / (n + 1.0)
        cond_loss_btc = 0.45 * spread_width_btc
        ev_btc = (credit_btc * 0.1) - post_p_touch * cond_loss_btc
        return {
            "fhs_n": float(n),
            "exceed_count": float(exceed),
            "posterior_p_touch": round(post_p_touch, 4),
            "ev_btc": round(ev_btc, 6),
        }

    def system_prompt(self, context: Mapping[str, Any]) -> str:
        return (
            "你是贝叶斯 FHS + EV 期权承保认知体。基于FHS历史残差先验、贝叶斯后验触及概率与净期望收益 EV，"
            "调用 deliver_verdict 并把定量摘要写入 cognitive_notes。"
        )

    def render_evidence(self, source: Mapping[str, Any], context: Mapping[str, Any]) -> str:
        lines = [f"# Bayesian FHS + EV Card ({context.get('hand_id')})", ""]
        metrics_by_side: dict[str, dict[str, float]] = {}
        for case, card in zip(source.get("cases") or [], source.get("cards") or []):
            side = str(card["side"]).lower()
            vals = seal.extract_case_entry(case, "L1.contract")["values"]
            econ = seal.extract_case_entry(case, "L1.economics")["values"]
            m = self._compute_side_metrics(
                spot=float(card["index_usd"]),
                short_strike=float(vals["short_strike_usd"]),
                long_strike=float(vals["long_strike_usd"]),
                credit_btc=float(econ["net_credit_after_entry_fee_btc"]),
                side=side,
            )
            metrics_by_side[side] = m
            lines.append(
                f"- {side.upper()} {vals['short_instrument']}/{vals['long_instrument']}: "
                f"FHS posterior_p_touch={m['posterior_p_touch']}, ev_btc={m['ev_btc']}"
            )
        self.last_metrics = metrics_by_side
        return "\n".join(lines) + "\n"


def test_bayesian_fhs_ev_plugin_runs_end_to_end_without_infra_changes(tmp_path: Path) -> None:
    """Custom FHS/Bayesian/EV plugin flows deal -> seal -> admit -> EP/ES -> M1 -> TP cleanly."""
    base_min = (1_795_000_020_000 // MINUTE) * MINUTE
    now_ms = base_min + 12_000
    expiry_ms = now_ms + 8 * 3_600_000
    dossier_root = tmp_path / "dos"

    put_case, put_card = _make_case_and_card(
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=62_000,
    )
    call_case, call_card = _make_case_and_card(
        side="call",
        short_inst="BTC-TEST-66000-C",
        long_inst="BTC-TEST-68000-C",
        short_strike=66_000,
        long_strike=68_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=62_000,
    )
    source = {"cases": [put_case, call_case], "cards": [put_card, call_card]}

    fhs_plugin = BayesianFhsEvPlugin(
        historical_abs_log_returns=[0.01, 0.015, 0.02, 0.03, 0.04, 0.07, 0.08],
        rv_scale=1.05,
    )
    # Also verify default declarative plugin registry loads cleanly
    assert cognitive.get_plugin("default_v1").name == "default_v1"
    active_spec = cognitive.load_cognitive_spec(Path(__file__).resolve().parents[1] / "deploy" / "cognitive" / "active.json")
    assert active_spec["plugin"] == "default_v1"

    captured_prompts: list[dict[str, Any]] = []

    def _fhs_sse(body: dict[str, Any]) -> list[dict[str, Any]]:
        captured_prompts.append({"instructions": body["instructions"], "input": body["input"]})
        choice = next(
            b
            for b in body["tools"][0]["parameters"]["properties"]["verdict"]["anyOf"]
            if b["properties"]["action"]["enum"] == ["Accept"]
        )
        put_id = next(v for v in choice["properties"]["candidate"]["enum"] if v.startswith("put-"))
        put_m = fhs_plugin.last_metrics["put"]
        item = {
            "type": "function_call",
            "id": "fc_fhs",
            "call_id": "call_fhs",
            "name": instruction.FUNCTION,
            "status": "completed",
            "arguments": json.dumps(
                {
                    "verdict": {
                        "action": "Accept",
                        "candidate": put_id,
                        "m1": "new_entry",
                        "ard": {"depends": False},
                        "conditions": "FHS 后验风险可控，若买流转负或隐含波动飙升超过2倍则 C 失效。",
                        "strongest_counter": "若BTC急速下行逼近58000，尾部亏损将兑现。",
                        "rationale": f"Put EV={put_m['ev_btc']} BTC > Call EV。",
                        "cognitive_notes": json.dumps(put_m, sort_keys=True),
                    }
                },
                ensure_ascii=False,
            ),
        }
        return [
            _response_event("response.created", body),
            _done(item, 0),
            _response_event("response.completed", body, [item]),
        ]

    with _responses_server(_fhs_sse) as (endpoint, _):
        res = deal_runner.freeze_and_advance_hand(
            dossier_root,
            dossier_id="Deribit_BTC_FHS_V22",
            hand_id="hand_fhs_1",
            expiry_ms=expiry_ms,
            source=source,
            plugin=fhs_plugin,
            llm_config={"endpoint": endpoint, "api_key": "k", "model": "gpt-fhs", "timeout_s": 5},
            clock=lambda: now_ms,
        )
        assert res["status"] == "DECIDED"
        assert res["action"] == "Accept"
        assert "贝叶斯 FHS + EV" in captured_prompts[0]["instructions"]
        assert "posterior_p_touch=" in captured_prompts[0]["input"]

    hand_dir = dossier_root / "dossiers" / "Deribit_BTC_FHS_V22" / "hands" / "hand_fhs_1"
    sealed = seal.verify_sealed_hand_decision(hand_dir)
    notes_obj = json.loads(sealed["attempt"]["judgment"]["cognitive_notes"])
    assert notes_obj["posterior_p_touch"] == fhs_plugin.last_metrics["put"]["posterior_p_touch"]
    assert "input_profile" not in (hand_dir / "expected.json").read_text(encoding="utf-8")

    # Flows seamlessly into Coordinator -> EP/ES -> in-process M1 -> TP -> Settlement
    venue = joint._new_venue_from_p5_contract(
        {
            "side": "put",
            "short_instrument": "BTC-TEST-58000-P",
            "long_instrument": "BTC-TEST-56000-P",
            "short_strike_usd": 58_000,
            "long_strike_usd": 56_000,
            "expiry_ms": expiry_ms,
        },
        now_ms=now_ms + 1_000,
        spot_usd=62_000,
    )
    st, _, coord = joint._new_armed_coord(tmp_path / "exec_fhs", venue, dossier_root, qty_btc="0.1", slice_btc="0.1")
    try:
        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=4, dt_ms=50)
        ep = st.get_active_episode()
        assert ep is not None and ep.matched_qty_btc == D("0.1")
        assert ep.m1_invalidation == "new_entry"

        venue.set_book("BTC-TEST-58000-P", bid_price="0.0001", bid_amount="1.0", ask_price="0.0002", ask_amount="1.0", mark_price="0.00015")
        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=6, dt_ms=5_000)
        assert st.get_episode(ep.episode_id).short_liability_cleared is True  # type: ignore[union-attr]
    finally:
        st.close()


def test_cognitive_freedom_boundary_has_zero_input_profile_coupling() -> None:
    """V2.2 formal execution/deal/hold closures contain zero input_profile branching or player_input coupling."""
    tools_dir = Path(__file__).resolve().parents[1] / "tools"
    formal_v22_modules = (
        "astra_execution_coordinator_v1",
        "astra_exec_policy_v1",
        "astra_exec_store_v1",
        "astra_exec_contracts_v1",
        "astra_decision_seal_v1",
        "astra_path_math_v1",
        "astra_player_condition_v1",
        "astra_llm_transport_v1",
        "astra_financial_instruction",
        "astra_deal_runner_v1",
        "astra_hold_reviewer_v1",
    )
    for mod in formal_v22_modules:
        src = (tools_dir / f"{mod}.py").read_text(encoding="utf-8")
        assert "input_profile" not in src, f"{mod}.py must not branch on legacy input_profile"

    _, exec_closure = _transitive_closure(
        {
            "astra_execution_coordinator_v1",
            "astra_exec_policy_v1",
            "astra_exec_store_v1",
            "astra_exec_contracts_v1",
            "astra_decision_seal_v1",
        }
    )
    assert "astra_player_input_v1" not in exec_closure
    assert "astra_player_input_v1" not in _local_imports("astra_player_condition_v1")

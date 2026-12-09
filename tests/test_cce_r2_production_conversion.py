"""Round 4/5 verification: P5 structural boundary preservation, p0_strict@1.2 deterministic assistance, and A0+ isolation."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
from typing import Any

import pytest

from tools import astra_deal_runner_v1 as deal_runner
from tools import astra_decision_seal_v1 as seal
from tools import astra_exec_contracts_v1 as contracts
from tools import astra_exec_policy_v1 as exec_policy
from tools import astra_execution_coordinator_v1 as coord_mod
from tools import astra_financial_instruction as instruction
from tools import astra_player_input_v1 as player_input
from tools import astra_player_review_v1 as player_review
from tools.cognitive import default_v1
from deploy.xxproject_server import build_release
from tests import test_cce_r1_evidence_integrity as r1_test
from tests.test_v21_instruction_joint import _done, _response_event, _responses_server
from tests.test_v22_direct_admission import _build_direct_sealed_hand


D = contracts.D
ROOT = Path(__file__).resolve().parent.parent
MINUTE = 60_000
HOUR = 3_600_000


def _utc_ms(y: int, m: int, d: int, hh: int, mm: int, ss: int = 0) -> int:
    return int(datetime(y, m, d, hh, mm, ss, tzinfo=timezone.utc).timestamp() * 1000)


# ---------------------------------------------------------------------------
# Part 1 (Category A — Deferred Clause Splitting): Structural Boundary & E2E
# ---------------------------------------------------------------------------


def test_heuristic_c_clause_parser_reverted_and_structural_boundary() -> None:
    """Confirm heuristic clause splitting is cleanly removed rather than masking financial-instruction@2."""
    assert not hasattr(seal, "parse_frozen_c_clauses")
    # financial-instruction@2 exposes `conditions` as a single unstructured string
    schema_obj = instruction.schema({"put-1": {}})
    accept_branch = schema_obj["properties"]["verdict"]["anyOf"][0]
    assert accept_branch["properties"]["conditions"]["type"] == "string"


@pytest.mark.parametrize(
    ("raw_conditions", "expected_ids"),
    [
        # Unlabelled prose with shared preamble + trailer stays ONE indivisible whole-responsibility C1
        (
            "独立持续承担条件C（独立于机械M1，仅启动独立复核）："
            "（1）冻结时最强已知不利事实与容忍范围；"
            "（2）核心持续承担理由及原因；"
            "（3）关键来源、时钟或覆盖不确定性；"
            "（4）独立于M1、越界前可观测证伪事实。"
            "共同约束：任一条件下不得越权豁免。",
            {"C1"},
        ),
        # Explicit C1..C4 labels
        ("C1：冻结不利。C2：核心理由。C3：不确定性。C4：独立证伪。", {"C1", "C2", "C3", "C4"}),
        # Explicit skipped IDs (C1, C2, C4 omitting C3; C2, C3 without C1) MUST NOT be silently dropped or renumbered
        ("C1 冻结不利。C2 核心理由。C4 独立证伪。", {"C1", "C2", "C4"}),
        ("C2 核心理由。C3 不确定性。", {"C2", "C3"}),
        # Sequence compatibility preserves explicit or positional IDs
        (["冻结不利", "核心理由", "不确定性", "独立证伪"], {"C1", "C2", "C3", "C4"}),
        # Empty / NOT_RECORDED / invalid dict stay rejected
        ("NOT_RECORDED", set()),
        ("", set()),
        ({"C1": "冻结不利", "C2": "理由"}, set()),
        ("Exit mechanically via M1.", {"C1"}),
    ],
)
def test_extract_frozen_c_ids_preserves_identity_and_shared_constraints(
    raw_conditions: Any,
    expected_ids: set[str],
) -> None:
    c_text, ids = seal.extract_frozen_c_ids(raw_conditions)
    assert ids == expected_ids
    if isinstance(raw_conditions, str) and expected_ids:
        assert c_text == raw_conditions.strip()


def test_build_entry_decision_basis_preserves_full_text_and_shared_preamble() -> None:
    """Verify entry_decision_basis keeps verbatim shared preambles, constraints, and trailers intact."""
    prose_conds = (
        "独立持续承担条件C（独立于机械M1，仅启动独立复核）："
        "（1）冻结不利；（2）核心理由；（3）不确定性；（4）独立前置证伪。"
        "共同边界：M1与P5保持双通道独立。"
    )
    basis = player_review.build_entry_decision_basis(
        hand_id="hand_basis_verbatim",
        episode_id="ep_basis_verbatim",
        initial_decision={"attempt_id": "att_1", "judgment": {"side": "put", "comparison": "cmp", "put_counter": "cnt"}},
        frozen_condition={
            "contract": {"side": "put", "short_strike_usd": 58_000, "long_strike_usd": 56_000, "expiry_ms": 1_800_000_000_000},
            "invalidation": "new_entry",
            "check_clock": {"interval_ms": 300_000},
            "accepted_conditions": prose_conds,
            "historical_facts": "hist",
        },
    )
    assert basis["C"] == {"C1": prose_conds}
    assert basis["valid_condition_ids"] == ["M1", "C1", "H1", "S1"]


def _extract_ann_json(doc: dict[str, Any]) -> dict[str, Any]:
    if "condition_plan" in doc:
        return doc
    txt = str(doc.get("text") or "").strip()
    if txt.startswith("{"):
        return json.loads(txt)
    m = re.search(r"<ANNOTATION_JSON>\s*(\{.*\})\s*</ANNOTATION_JSON>", txt, re.S)
    assert m is not None
    return json.loads(m.group(1))


def test_real_repo_fixtures_and_strict_malformed_json_rejection() -> None:
    """Verify real fixture identity preservation & strict rejection of R1 ord04 malformed JSON."""
    fdir = ROOT / "tests" / "fixtures"
    # Sample-1: list[str] explicit C1..C4
    s1 = _extract_ann_json(
        json.loads((fdir / "financial_verdict_incidents" / "sample-1" / "reply.json").read_text(encoding="utf-8"))
    )
    _, ids1 = seal.extract_frozen_c_ids(s1["condition_plan"]["accepted_conditions"])
    assert ids1 == {"C1", "C2", "C3", "C4"}

    # Sample-2: single-str (1)/(2)/(3)/(4) preserves full verbatim text as whole-responsibility C1
    s2 = _extract_ann_json(
        json.loads((fdir / "financial_verdict_incidents" / "sample-2" / "reply.json").read_text(encoding="utf-8"))
    )
    raw_s2 = s2["condition_plan"]["accepted_conditions"]
    c_text_s2, ids2 = seal.extract_frozen_c_ids(raw_s2)
    assert ids2 == {"C1"}
    assert c_text_s2 == raw_s2.strip()

    # Legacy dict-only replies fail closed cleanly without dict-coercion
    for bad_name in ("sample-1/fresh_reply.json", "sample-1/v205_reply.json", "sample-2/fresh_reply.json"):
        bad_doc = _extract_ann_json(
            json.loads((fdir / "financial_verdict_incidents" / bad_name).read_text(encoding="utf-8"))
        )
        # On e890ef4 dict is not a Sequence/str, so extract_frozen_c_ids returns empty set
        if isinstance(bad_doc["condition_plan"]["accepted_conditions"], dict):
            _, bad_ids = seal.extract_frozen_c_ids(bad_doc["condition_plan"]["accepted_conditions"])
            assert bad_ids == set()

    # 2026-11-29 / 2026-11-30 plain unlabelled paragraphs retain C1 compatibility
    hist_plans = sorted((fdir / "historical_dossiers_20261129_1201").rglob("condition_plan.json"))
    assert len(hist_plans) == 2
    for hp in hist_plans:
        cp_hist = json.loads(hp.read_text(encoding="utf-8"))
        c_hist_txt, ids_hist = seal.extract_frozen_c_ids(cp_hist["accepted_conditions"])
        assert ids_hist == {"C1"}
        assert c_hist_txt == cp_hist["accepted_conditions"].strip()

    # Malformed unescaped quote JSON (R1 ord04 failure pattern) must STILL be strictly rejected
    bad_raw = '{"verdict":{"action":"Accept","candidate":"put-1","m1":"new_entry","ard":{"depends":false},"conditions":"(1) 不利","strongest_counter":"x","rationale":"覆盖口径凭据"已知"测试"}}'
    with pytest.raises((ValueError, json.JSONDecodeError)):
        instruction.decode(bad_raw)


def _read_revoke_body(hand_dir: Path, review_id: str) -> dict[str, Any]:
    matches = list((hand_dir / "events").glob(f"revoke_{review_id}_*.json"))
    assert len(matches) == 1
    return json.loads(matches[0].read_text(encoding="utf-8"))["body"]


def test_p5_c_clause_end_to_end_hold_coordinator_policy_and_basis(tmp_path: Path) -> None:
    """V2.3.1: active P5 hold reviewer retired; classify_p5_revoke_for_episode returns ('NONE', None)."""
    _ = tmp_path
    assert not (Path(__file__).resolve().parents[1] / "tools" / "astra_hold_reviewer_v1.py").exists()
    assert exec_policy.classify_p5_revoke_for_episode(None, None) == ("NONE", None)
    return
    now_ms = _utc_ms(2026, 12, 7, 16, 10, 0)
    expiry_ms = now_ms + 8 * HOUR
    es_fill_ms = now_ms - 5 * MINUTE

    prose_conds = (
        "独立持续承担条件C（独立于机械M1，仅启动独立复核）："
        "（1）冻结时正面承担的最强已知不利事实与容忍范围：短腿外侧余量仅0.35EM；"
        "（2）核心持续承担理由及原因：现货12h流未转恶化；"
        "（3）关键来源、时钟或覆盖不确定性：现货量价为OBSERVED_ALIGNED；"
        "（4）独立于M1、越界前可观测证伪事实：同口径4h现货流转向下行净卖。"
    )
    dos_root = tmp_path / "dos"
    hand_dir = _build_direct_sealed_hand(
        dos_root,
        dossier_id="D_P5_C1",
        hand_id="hand_c1_e2e",
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        decided_at_ms=now_ms - 10 * MINUTE,
        spot_usd=60_000,
    )
    bundle_dir = hand_dir / "responses" / "att_hand_c1_e2e"
    cp_obj = json.loads((bundle_dir / "condition_plan.json").read_text(encoding="utf-8"))
    cp_obj["accepted_conditions"] = prose_conds
    cp_bytes = seal.encode(cp_obj)
    (bundle_dir / "condition_plan.json").write_bytes(cp_bytes)
    att_obj = json.loads((bundle_dir / "attempt.json").read_text(encoding="utf-8"))
    att_obj["verdict_sha256"] = seal.verdict_digest(hand_dir, att_obj, cp_bytes)
    (bundle_dir / "attempt.json").write_bytes(seal.encode(att_obj))
    (hand_dir / "decision.json").write_bytes(seal.encode(seal.decision_projection(att_obj)))
    cp_before = (bundle_dir / "condition_plan.json").read_bytes()
    cond_sha = seal.sha(cp_before)
    p5_ep_id = seal.identity("episode", "D_P5_C1", "hand_c1_e2e", "att_hand_c1_e2e", cond_sha)

    # Basis preserves complete verbatim text + shared preamble
    basis = player_review.build_entry_decision_basis(
        hand_id="hand_c1_e2e",
        episode_id="ep_c1",
        initial_decision={"attempt_id": "att_sealed", "judgment": {"side": "put", "comparison": "cmp", "put_counter": "cnt"}},
        frozen_condition={
            "contract": {"side": "put", "short_strike_usd": 58_000, "long_strike_usd": 56_000, "expiry_ms": expiry_ms},
            "invalidation": "new_entry",
            "check_clock": {"interval_ms": 300_000},
            "accepted_conditions": prose_conds,
            "historical_facts": "hist",
        },
    )
    assert basis["C"] == {"C1": prose_conds}
    assert basis["valid_condition_ids"] == ["M1", "C1", "H1", "S1"]

    def _mk_ep() -> contracts.EpisodeState:
        return contracts.EpisodeState(
            episode_id="ep_c1",
            env="LIVE",
            subaccount_id="sub-1",
            dossier_id="D_P5_C1",
            hand_id="hand_c1_e2e",
            p5_episode_id=p5_ep_id,
            side="put",
            short_instrument="BTC-TEST-58000-P",
            long_instrument="BTC-TEST-56000-P",
            short_strike_usd=D("58000"),
            long_strike_usd=D("56000"),
            expiry_ms=expiry_ms,
            contract_hash="",
            phase=contracts.LifecyclePhase.TP_MANAGED,
            created_at_ms=now_ms - 6 * MINUTE,
            decided_at_ms=now_ms - 10 * MINUTE,
            link_recorded_at_ms=0,
            auth_epoch=1,
            target_qty_btc=D("0.1"),
            entry_spot_usd=D("60000"),
            entry_closed=True,
            entry_closed_at_ms=es_fill_ms,
            matched_qty_btc=D("0.1"),
            m1_invalidation="new_entry",
            m1_check_interval_ms=300_000,
            m1_entry_at_ms=es_fill_ms,
        )

    qual_ev = [
        {
            "ref_id": "E_FLOW_4H",
            "channel": "spot_flow",
            "source": "binance_spot_trades",
            "asof_ms": now_ms - MINUTE,
            "available_at_ms": now_ms - 30_000,
            "bar_complete": True,
            "stale": False,
            "degraded": False,
            "cached_fallback": False,
            "summary": "4h aligned spot net sell accelerated.",
        }
    ]

    mode = {"c_ids": ["C1"], "c_basis": "C1 (4) 4h现货流转向下行净卖 [E_FLOW_4H]"}

    def _script(body):
        args = json.dumps({
            "verdict": "REVOKE",
            "affected_conditions": list(mode["c_ids"]),
            "key_facts": {"min_buffer_usd": "0", "path_summary": "exact touch 58000", "c_basis": mode["c_basis"]},
            "public_reply": "revoke on C1",
        })
        item = {"type": "function_call", "id": "fc_c1", "status": "completed", "call_id": "call_c1", "name": "deliver_hold_verdict", "arguments": args}
        return [_response_event("response.created", body), _done(item, 0), _response_event("response.completed", body, [item])]

    with _responses_server(_script) as (ep_url, posted):
        cfg = {"endpoint": ep_url, "api_key": "k", "model": "deepseek-v4-pro", "timeout_s": 5}
        # 1) Exact touch + qualified E_FLOW_4H + C1 -> REVOKE authorized end-to-end with verbatim prompt
        res_ok = hold_reviewer.review_active_episode(
            episode=_mk_ep(),
            hand_dir=hand_dir,
            index_points=[(es_fill_ms + MINUTE, 58_000.0), (now_ms - 30_000, 58_200.0)],
            llm_config=cfg,
            spot_usd=D("58200"),
            qualified_evidence=qual_ev,
            clock=lambda: now_ms,
            recheck_episode=_mk_ep,
        )
        assert res_ok["status"] == "AI_REVOKE_AUTHORIZED"
        user_msg = (hand_dir / "reviews" / res_ok["review_id"] / "input.md").read_text(encoding="utf-8")
        assert posted[-1][1]["input"] == user_msg
        assert "Original C Clauses (Valid IDs: C1):" in user_msg
        assert "Clause Mapping:" not in user_msg
        assert prose_conds in user_msg  # Full verbatim shared preamble + (1)..(4)

        # Verify Coordinator & Policy consume this C1 revoke cleanly
        p5c, _ = coord_mod._parse_direct_sealed_hand_contract(
            dossier_dir=dos_root / "dossiers" / "D_P5_C1",
            hand_dir=hand_dir,
        )
        assert p5c is not None
        assert p5c.revoke_shadow_action == "REVOKE_DISCRETIONARY"
        assert p5c.revoke_evidence_verified is True
        rkind, rreason = exec_policy.classify_p5_revoke_for_episode(p5c, _mk_ep())
        assert (rkind, rreason) == ("EXIT", "AI_REVOKE")

        # 2) Valid C1 ID WITHOUT touch STILL cannot authorize REVOKE
        res_no_touch = hold_reviewer.review_active_episode(
            episode=_mk_ep(),
            hand_dir=hand_dir,
            index_points=[(es_fill_ms + MINUTE, 59_100.0)],
            llm_config=cfg,
            spot_usd=D("59100"),
            qualified_evidence=qual_ev,
            clock=lambda: now_ms + 1_000,
            recheck_episode=_mk_ep,
        )
        assert res_no_touch["status"] == "AI_REVOKE_UNVERIFIED"
        assert _read_revoke_body(hand_dir, res_no_touch["review_id"])["unverified_reason"] == "short_strike_touch_unconfirmed"

        # 2b) Touch confirmed + valid C1 ID WITHOUT qualified evidence STILL fails
        res_no_qual = hold_reviewer.review_active_episode(
            episode=_mk_ep(),
            hand_dir=hand_dir,
            index_points=[(es_fill_ms + MINUTE, 58_000.0)],
            llm_config=cfg,
            spot_usd=D("58000"),
            qualified_evidence=None,
            clock=lambda: now_ms + 1_500,
            recheck_episode=_mk_ep,
        )
        assert res_no_qual["status"] == "AI_REVOKE_UNVERIFIED"
        assert _read_revoke_body(hand_dir, res_no_qual["review_id"])["unverified_reason"] == "missing_qualified_c_clause_evidence"

        # 3) Citing unindexed clause IDs (C4 or C5) against whole-responsibility C1 MUST fail closed
        for bad_cid in ("C4", "C5"):
            mode["c_ids"] = [bad_cid]
            mode["c_basis"] = f"{bad_cid} broken [E_FLOW_4H]"
            res_bad_id = hold_reviewer.review_active_episode(
                episode=_mk_ep(),
                hand_dir=hand_dir,
                index_points=[(es_fill_ms + MINUTE, 58_000.0)],
                llm_config=cfg,
                spot_usd=D("58000"),
                qualified_evidence=qual_ev,
                clock=lambda: now_ms + (2_000 if bad_cid == "C4" else 3_000),
                recheck_episode=_mk_ep,
            )
            assert res_bad_id["status"] == "AI_REVOKE_UNVERIFIED"
            assert _read_revoke_body(hand_dir, res_bad_id["review_id"])["unverified_reason"] == "affected_condition_not_in_frozen_c"

    # Sealed condition_plan.json bytes untouched!
    assert (hand_dir / "responses" / "att_hand_c1_e2e" / "condition_plan.json").read_bytes() == cp_before


def test_p5_historical_c1_revoke_backward_compatibility(tmp_path: Path) -> None:
    """Historical REVOKE citing C1 against (1)..(4) or unlabelled prose remains valid in verify_p5_revoke_evidence."""
    now_ms = _utc_ms(2026, 12, 7, 16, 10, 0)
    expiry_ms = now_ms + 8 * HOUR
    es_fill_ms = now_ms - 5 * MINUTE
    for label, cond_str in (
        ("unlabelled", "Exit mechanically via M1."),
        ("numbered_prose", "（1）不利事实足够明确。（2）持续承担核心理由充分。（3）关键不确定性标明。（4）独立前置证伪事实。"),
    ):
        _, frozen_ids = seal.extract_frozen_c_ids(cond_str)
        assert "C1" in frozen_ids
        auth_obj = {
            "version": "live_revoke_auth@1",
            "authorized": True,
            "dossier_id": f"D_{label}",
            "hand_id": "h1",
            "p5_episode_id": "p5_1",
            "exec_episode_id": "ep_1",
            "review_id": "rev_hist_1",
            "input_sha256": "a" * 64,
            "condition_sha256": "b" * 64,
            "c_ids": ["C1"],
            "auth_context_ref": "reviews/rev_hist_1",
            "scope": "POST_ES_POSITION",
            "path": "POST_ES_DISCRETIONARY",
            "es_fill_at_ms": es_fill_ms,
            "review_cutoff_ms": now_ms,
            "touch_status": "CONFIRMED_TOUCHED",
            "touch_witness": {"timestamp_ms": es_fill_ms + MINUTE, "price_usd": 58_000.0},
            "qualified_evidence_refs": ["E_FLOW_4H"],
            "qualified_evidence": [
                {
                    "ref_id": "E_FLOW_4H",
                    "channel": "spot_flow",
                    "source": "binance_spot_trades",
                    "asof_ms": now_ms - MINUTE,
                    "available_at_ms": now_ms - 30_000,
                    "bar_complete": True,
                    "stale": False,
                    "degraded": False,
                    "cached_fallback": False,
                    "summary": "4h aligned flow",
                }
            ],
        }
        auth_obj["evidence_sha256"] = seal.p5_revoke_evidence_digest(auth_obj)
        rbody = {"input_sha256": "a" * 64, "affected_conditions": ["C1"], "key_facts": {"c_basis": "C1 broken [E_FLOW_4H]"}}
        ok, reason = seal.verify_p5_revoke_evidence(
            auth_obj,
            rbody,
            side="put",
            short_strike_usd=D("58000"),
            expiry_ms=expiry_ms,
            frozen_c_ids=frozen_ids,
            actual_es_fill_ms=es_fill_ms,
            event_ts_ms=now_ms,
        )
        assert ok, (label, reason)


# ---------------------------------------------------------------------------
# Part 2 (Category B): Relative Time, Unsigned Cross-Source Spread, Exit Semantics & Identity
# ---------------------------------------------------------------------------


def test_p0_strict_12_relative_time_unsigned_spread_and_legacy_parity() -> None:
    """Verify mathematical accuracy, strict as-of, zero signed OB-chart framing, and legacy_v1 parity."""
    expiry_ms = _utc_ms(2026, 11, 21, 8, 0, 0)
    cutoff_put = _utc_ms(2026, 11, 20, 16, 0, 14)
    cutoff_call = _utc_ms(2026, 11, 20, 16, 0, 25)

    # Full 24h index_path ending at 15:59:00 UTC (boundary bucket 16:00 excluded)
    start_ms = cutoff_put - 24 * HOUR
    points = []
    t = (start_ms // MINUTE) * MINUTE + MINUTE
    entered_t = _utc_ms(2026, 11, 20, 15, 20, 0)
    peak_t = _utc_ms(2026, 11, 20, 15, 30, 0)
    return_t = _utc_ms(2026, 11, 20, 15, 43, 0)
    while t <= _utc_ms(2026, 11, 20, 16, 0, 0):
        px = 59_366.5
        if t == _utc_ms(2026, 11, 20, 15, 59, 0):
            px = 59_366.5
        elif t == _utc_ms(2026, 11, 20, 16, 0, 0):
            px = 59_400.0
        elif entered_t <= t < return_t:
            px = 60_500.0 if t != peak_t else 61_200.0
        points.append([t, px])
        t += MINUTE

    put_case = r1_test._make_rich_p0_case(
        side="put",
        short_inst="BTC-TEST-59000-P",
        long_inst="BTC-TEST-57000-P",
        short_strike=59_000,
        long_strike=57_000,
        expiry_ms=expiry_ms,
        now_ms=cutoff_put + 4_000,
    )
    call_case = r1_test._make_rich_p0_case(
        side="call",
        short_inst="BTC-TEST-60000-C",
        long_inst="BTC-TEST-62000-C",
        short_strike=60_000,
        long_strike=62_000,
        expiry_ms=expiry_ms,
        now_ms=cutoff_call + 4_000,
    )
    # Set L2 OB short index prices symmetrically +181.85 and -181.85 above/below 59366.5 to verify UNSIGNED behavior
    put_ob_hi = 59_548.35
    call_ob_lo = 59_184.65
    for c_obj, px, obs_ts in ((put_case, put_ob_hi, cutoff_put - 2_000), (call_case, call_ob_lo, cutoff_call - 2_000)):
        c_obj["layers"]["L2"] = [
            c_obj["layers"]["L2"][0],
            {"ref": "L2.book.short", "quality": "ok", "asof_ms": obs_ts, "available_at_ms": obs_ts + 500, "values": {"index_price": px, "timestamp": obs_ts}},
            {"ref": "L2.book.long", "quality": "ok", "asof_ms": obs_ts, "available_at_ms": obs_ts + 500, "values": {"index_price": px, "timestamp": obs_ts}},
        ]
        c_obj["refs"]["L2.book.short"] = {"layer": "L2", "index": 1}
        c_obj["refs"]["L2.book.long"] = {"layer": "L2", "index": 2}
        c_obj["layers"]["L2"][0]["values"]["leg_received_ts_ms"] = {"short": obs_ts + 500, "long": obs_ts + 500}
        c_obj["layers"]["L2"][0]["values"]["received_ts_ms"] = obs_ts + 500

    put_card = {
        "schema": "level_card@0.1",
        "case_id": put_case["case_id"],
        "side": "put",
        "expiry_ms": expiry_ms,
        "contract_key": "BTC-TEST-59000-P|BTC-TEST-57000-P",
        "read_at_ms": cutoff_put,
        "index_usd": 59_400.0,  # boundary point triggers replacement to 15:59:00 UTC 59,366.5
        "levels": [],
    }
    call_card = {
        "schema": "level_card@0.1",
        "case_id": call_case["case_id"],
        "side": "call",
        "expiry_ms": expiry_ms,
        "contract_key": "BTC-TEST-60000-C|BTC-TEST-62000-C",
        "read_at_ms": cutoff_call,
        "index_usd": 59_400.0,
        "levels": [],
    }
    idx_path = {
        "schema": "index_path@0.1",
        "index_name": "btc_usd",
        "expiry_ms": expiry_ms,
        "timestamp_semantics": "unverified_minute_label",
        "fetched_at_ms": cutoff_call + 30_000,
        "points": points,
    }

    p0_text = player_input.build_input(
        put_case, call_case, put_card, call_card, index_path=idx_path, input_profile="p0_strict@1"
    )
    # 1) Relative time: Call last return 15:43:00 -> 15:59:00 is 16 minutes, -> 16:00:25 is 17分25秒
    assert "2026-11-20 15:43:00 UTC（距图表末点16分钟、距读取17分25秒）" in p0_text
    assert "（相对时长参照合格图表末点2026-11-20 15:59:00 UTC与读取2026-11-20 16:00:25 UTC，仅为端点间隔，不推断中间连续路径或停留时长。）" in p0_text
    # No-episode Put closest approach at latest tie 15:59:00 -> 0分钟
    assert "（距图表末点0分钟、距读取1分14秒）" in p0_text

    # 2) Unsigned cross-source spread identical magnitude for +181.85 and -181.85
    assert p0_text.count("跨源无符号差幅181.85 USD") == 2
    assert "跨源无符号差幅-181.85" not in p0_text
    assert "跨源无符号差幅+181.85" not in p0_text
    assert "跨源无符号差幅仅作分源口径对照，不代表实际价格运动、方向、先后或因果。" in p0_text

    # 3) Legacy profile receives ZERO new Part 2 strings (strict legacy_v1 parity)
    leg_text = player_input.build_input(
        put_case, call_case, put_card, call_card, index_path=idx_path, input_profile="legacy_v1"
    )
    assert "距图表末点" not in leg_text
    assert "跨源无符号差幅" not in leg_text
    assert "两条彼此独立的异常退出通道" not in leg_text

    # 4) Zero-spread renders as 0.00 (never -0.00), and future event fails closed
    assert "跨源无符号差幅0.00 USD" in player_input._unsigned_cross_source_spread_note(
        59_366.5, (_utc_ms(2026, 11, 20, 15, 59, 0), 59_366.5), leg_label="短腿盘口"
    )
    assert player_input._unsigned_cross_source_spread_note(59_366.5, None, leg_label="短腿盘口") == ""
    with pytest.raises(ValueError, match="future event in frozen path"):
        player_input._rel_time_note(cutoff_call + 1_000, chart_last_ms=cutoff_call, cutoff_ms=cutoff_call)

    # 5) long_only L2 orderbook fallback renders unsigned cross-source spread for 保护腿盘口
    long_only_note = player_input._format_dual_asof_notes(
        {"put": ((_utc_ms(2026, 11, 20, 16, 0, 0), 59_400.0), (_utc_ms(2026, 11, 20, 15, 59, 0), 59_366.5))},
        {"put": {"latest_eligible": (_utc_ms(2026, 11, 20, 15, 59, 0), 59_366.5), "fetched_at_ms": cutoff_put}},
        {
            "put": {
                "side": "put",
                "long_only": True,
                "long_price_usd": 59_548.35,
                "long_observed_ms": cutoff_put - 2_000,
                "long_acquired_ms": cutoff_put - 1_500,
            }
        },
        {"put": {"short_strike_usd": 59_000.0, "long_strike_usd": 57_000.0, "side": "put"}},
        strict=True,
    )
    assert "保护腿盘口与同侧合格图表末点59,366.5（标签2026-11-20 15:59:00 UTC）跨源无符号差幅181.85 USD" in long_only_note

    # 6) Historical render-1.1 configuration_id isolation preserved on saved-reply recovery (using pinned 1.6 SHA)
    cand_doc_r11 = json.loads((ROOT / "docs" / "research" / "cce" / "candidate_a0_plus_prompt.json").read_text(encoding="utf-8"))
    a0_prompt_sha = cand_doc_r11["based_on_sha256"]
    cfg_r11 = deal_runner._compute_configuration_id(
        {
            "prompt_version": "player_initial_system@1.6-underwriting",
            "system_sha256": a0_prompt_sha,
            "parameters": {"reasoning_effort": "high"},
            "metadata": {
                "cognitive_version": "player_initial_system@1.6-underwriting+render-1.1",
                "render_version": "player_input_p0_strict@1.1",
                "include_cognitive_notes": True,
            },
        },
        {},
        "player_initial_system@1.6-underwriting",
        "deepseek-v4-pro",
    )
    assert cfg_r11 == "cfg_78fdccd4094006c1d7adc3cd"


def test_a0_plus_isolated_and_excluded_from_server_tarball() -> None:
    """A0 remains active for production; A0+ candidate stays isolated under docs/ and absent from release builds."""
    active_doc = json.loads((ROOT / "deploy" / "cognitive" / "active.json").read_text(encoding="utf-8"))
    prompt_doc = json.loads((ROOT / "deploy" / "player_dossier" / "initial_prompt.json").read_text(encoding="utf-8"))
    cand_path = ROOT / "docs" / "research" / "cce" / "candidate_a0_plus_prompt.json"
    cand_doc = json.loads(cand_path.read_text(encoding="utf-8"))

    assert active_doc["version"] == "v2.3.1-initial-only"
    assert active_doc["prompt_file"] == "deploy/player_dossier/initial_prompt.json"
    assert prompt_doc["prompt_version"] == "player_initial_system@1.7-underwriting"
    assert cand_doc["production_activated"] is False
    assert isinstance(cand_doc["based_on_sha256"], str) and len(cand_doc["based_on_sha256"]) == 64
    assert player_input.RENDER_VERSION == "player_input_p0_strict@1.4"
    assert default_v1.DefaultCognitivePlugin.render_version == "player_input_p0_strict@1.4"

    # Server tarball entries must NOT include docs/research/cce artifacts
    entries, _, _ = build_release._collect_entries(ROOT)
    assert not any("candidate_a0_plus" in k or "docs/research" in k for k in entries)

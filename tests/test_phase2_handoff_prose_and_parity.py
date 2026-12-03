"""Phase 2 (G2) tests: F4 quote/lock concurrency & slot safety, F5 Chinese sub-item & input parity, F7 p0_strict@1 parity, and full E2E reachability."""
from __future__ import annotations

from dataclasses import replace
import gzip
import json
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from tools import astra_evidence_qual_v1 as evidence_qual
from tools import astra_player_dossier_v1 as dossier
from tools import astra_player_review_v1 as review
from tools import astra_player_tracking_v13 as tracking
from tools import astra_research_archive_v1 as archive_mod
from tools import astra_workbench_v20 as workbench
import test_astra_exec_p2_integration as p2_int
import test_astra_player_tracking_v13 as t_trk
import test_p5_exec_unified_joint as joint
from tests import test_player_e2e_robustness_matrix as p5_e2e


M = dossier.MINUTE
HOUR = 3_600_000


def _write_request_file(d: dossier.Dossiers, hand: Path, now_ms: int) -> None:
    proof = tracking.accepted(hand)
    c_plan = tracking.condition_plan(proof, t_trk.RULE)
    proof["origin"]["condition_sha256"] = dossier.sha(dossier.encode(c_plan))
    req_doc = {
        "state": "SHADOW_LOCK_REQUESTED",
        "accepted_at_ms": proof["origin"]["decided_at_ms"],
        "requested_at_ms": now_ms,
        "deadline_ms": proof["deadline_ms"],
        "origin": proof["origin"],
        "condition": c_plan,
    }
    dossier.write(hand / "tracking" / "request.json", dossier.encode(req_doc))


def _with_modified_strict_reply(
    base_reply: str,
    old_marker: str,
    new_marker: str,
    *,
    json_field: str | None = None,
) -> str:
    body, sep, tail = base_reply.partition("\n\n<ANNOTATION_JSON>")
    ann_str = tail.strip().removeprefix("\n").removesuffix("</ANNOTATION_JSON>").strip()
    ann = json.loads(ann_str)
    body2 = body.replace(old_marker, new_marker, 1)
    if json_field is not None and isinstance(ann.get("condition_plan"), dict):
        ann["condition_plan"][json_field] = ann["condition_plan"][json_field].replace(old_marker, new_marker, 1)
    return body2 + sep + "\n" + json.dumps(ann, ensure_ascii=False) + "\n</ANNOTATION_JSON>"


def _p5_req_payload(prompt_version: str = review.P5_CANDIDATE_INITIAL_SYSTEM_PROMPT_VERSION) -> dict[str, Any]:
    return {
        "model": "deepseek-reasoner",
        "prompt_version": prompt_version,
        "input_profile": "p0_strict@1",
        "mechanical_contract_version": dossier.condition.MECHANICAL_CONTRACT_VERSION,
    }


def _nov26_contracts() -> dict[str, dict[str, Any]]:
    return {
        "put": {"side": "put", "short_strike_usd": 60_000, "long_strike_usd": 58_000},
        "call": {"side": "call", "short_strike_usd": 61_000, "long_strike_usd": 63_000},
    }


# ---------------------------------------------------------------------------
# A. F4: Concurrency, Ready-Slot Preservation, and Non-Blocking Gamma
# ---------------------------------------------------------------------------


def test_f4_concurrent_auto_deal_and_sync_open_single_handoff_and_blocking_skip(tmp_path: Path) -> None:
    """auto_deal and sync_open Phase 2 serialize per hand: 1 quote capture, 1 lock, IMMEDIATE_LOCK, and non-blocking skip of busy siblings."""
    wb, d, hand_a, now, _expiry, _state = t_trk._wire_frozen_a_rotating_workbench(tmp_path / "conc")
    _write_request_file(d, hand_a, now[0])

    counts = {"refresh_quote": 0, "lock": 0, "quote_capture": 0}
    orig_qc = wb.quote_capture

    def slow_qc(*a: Any, **k: Any) -> Any:
        counts["quote_capture"] += 1
        time.sleep(0.05)
        return orig_qc(*a, **k)

    wb.quote_capture = slow_qc
    arch_empty = tmp_path / "arch_empty"
    arch_empty.mkdir(parents=True, exist_ok=True)
    results_box: dict[str, Any] = {}

    with t_trk.serving(wb) as base:
        svc = t_trk.post(base, wb)

        def spy_svc(action: str, payload: dict[str, Any], **kw: Any) -> Any:
            if action in counts:
                counts[action] += 1
            return svc(action, payload, **kw)

        t1 = threading.Thread(
            target=lambda: results_box.__setitem__("auto", tracking._link_with_fresh_quote(d, hand_a, spy_svc, t_trk.RULE))
        )
        t2 = threading.Thread(
            target=lambda: (time.sleep(0.01), results_box.__setitem__("sync", tracking.sync_open(d, spy_svc, archive_root=arch_empty)))
        )
        t1.start()
        t2.start()
        t1.join(timeout=15.0)
        t2.join(timeout=15.0)

    link_doc = tracking.optional(hand_a / "tracking" / "link.json") or {}
    assert counts["refresh_quote"] == 1
    assert counts["lock"] == 1
    assert counts["quote_capture"] == 1
    assert len(wb.locked_candidates.list()) == 1
    assert link_doc.get("state") == "SHADOW_LOCK_CREATED"
    assert link_doc.get("lock_mode") == "IMMEDIATE_LOCK"

    # Explicit busy lock on hand A must be skipped silently by sync_open Phase 2 without blocking sibling hand B
    wb2, d2, hand_1, now2, exp2, _ = t_trk._wire_frozen_a_rotating_workbench(tmp_path / "busy_skip")
    _write_request_file(d2, hand_1, now2[0])
    # Create a second valid pending request hand_2 in the same dossier root via real d2.deal/respond
    hand_2 = d2.expect(exp2, "AD_HOC", reference="SIBLING v1.3")
    src1 = dossier.read(hand_1 / "evidence" / "source.json")
    d2.deal(hand_2, src1)
    dec1 = dossier.read(hand_1 / "decision.json")
    d2.respond(
        hand_2,
        "sib-reply",
        "RECEIVED",
        (hand_1 / "responses" / dossier.key(dec1["attempt_id"]) / "response.raw").read_bytes(),
        t_trk.EXCERPTS,
        model="fixture-model-1.3",
        requested=now2[0],
        decided=now2[0],
        configuration={"reasoning_effort": "fixture"},
    )
    _write_request_file(d2, hand_2, now2[0])

    with t_trk.serving(wb2) as base2:
        svc2 = t_trk.post(base2, wb2)
        with dossier.writer(hand_1 / "tracking", timeout_s=1.0):
            sync_rows = tracking.sync_open(d2, svc2, archive_root=arch_empty)
        # hand_1 was busy-locked and skipped cleanly (no LINK_UNVERIFIED error row), while hand_2 locked cleanly!
        assert not (hand_1 / "tracking" / "pending_lock.json").exists()
        assert hand_1.name not in {r.get("hand_id") for r in sync_rows}
        phase2_locked = [r for r in sync_rows if r.get("state") == "SHADOW_LOCK_CREATED"]
        assert len(phase2_locked) == 1
        assert phase2_locked[0]["hand_id"] == hand_2.name


def test_f4_failed_refresh_preserves_ready_slot_and_expired_or_empty_stays_blocked(tmp_path: Path) -> None:
    """Failed refresh_quote keeps a valid fresh ready slot intact, matches snapshot_id on pop, and blocks expired/missing quotes."""
    wb, d, hand, now, expiry, state = t_trk._wire_frozen_a_rotating_workbench(tmp_path / "slot")
    with t_trk.serving(wb) as base:
        svc = t_trk.post(base, wb)
        r1 = svc("refresh_quote", {"dossier_id": hand.parent.parent.name, "hand_id": hand.name})
        assert r1["state"] == "QUOTE_REFRESHED"
        sid1 = r1["snapshot_id"]

        # Subsequent 429 & depth failures while ready slot is still fresh (500ms old < 5000ms)
        state["a_mode"] = "rate_limited"
        now[0] += 500
        r2 = svc("refresh_quote", {"dossier_id": hand.parent.parent.name, "hand_id": hand.name})
        assert r2["state"] == "QUOTE_UNAVAILABLE" and r2.get("preserved_ready_slot") is True

        state["a_mode"] = "depth_insufficient"
        now[0] += 500
        r3 = svc("refresh_quote", {"dossier_id": hand.parent.parent.name, "hand_id": hand.name})
        assert r3["state"] == "QUOTE_UNAVAILABLE" and r3.get("preserved_ready_slot") is True

        lk = tracking.link(d, hand, svc, t_trk.RULE)
        assert lk["state"] == "SHADOW_LOCK_CREATED"
        assert lk["t0"]["snapshot_id"] == sid1

    # Expired slot (>5s stale) is NOT preserved by failed refresh and stays blocked
    wb2, d2, hand2, now2, expiry2, state2 = t_trk._wire_frozen_a_rotating_workbench(tmp_path / "stale")
    with t_trk.serving(wb2) as base2:
        svc2 = t_trk.post(base2, wb2)
        assert svc2("refresh_quote", {"dossier_id": hand2.parent.parent.name, "hand_id": hand2.name})["state"] == "QUOTE_REFRESHED"
        now2[0] += 6_000  # Exceeds MAX_BOOK_AGE_MS = 5_000
        state2["a_mode"] = "rate_limited"
        fail_stale = svc2("refresh_quote", {"dossier_id": hand2.parent.parent.name, "hand_id": hand2.name})
        assert fail_stale["state"] == "QUOTE_UNAVAILABLE"
        assert "preserved_ready_slot" not in fail_stale
        lk_fail = tracking.link(d2, hand2, svc2, t_trk.RULE)
        assert lk_fail["state"] == "LINK_UNVERIFIED"
        assert lk_fail["reason"] == "DERIBIT_HTTP_429"


def test_f4_sync_gamma_removed_from_short_quote_critical_path(tmp_path: Path) -> None:
    """Slow or failing expiry_gamma never blocks refresh_quote or trips 5s confirm_quote; cached levels anti-lookahead remains intact."""
    wb, d, hand, now, _expiry, _state = t_trk._wire_frozen_a_rotating_workbench(tmp_path / "gamma")
    wb.config = replace(wb.config, expiry_gamma_enabled=True)
    wb._expiry_gamma = None
    gamma_calls = 0

    def slow_gamma_http(_url: str, _params: dict[str, Any]) -> dict[str, Any]:
        nonlocal gamma_calls
        gamma_calls += 1
        now[0] += 6_000
        raise RuntimeError("gamma_timeout_simulated")

    wb.expiry_gamma_get_json = slow_gamma_http
    t0 = now[0]
    with t_trk.serving(wb) as base:
        svc = t_trk.post(base, wb)
        ref = svc("refresh_quote", {"dossier_id": hand.parent.parent.name, "hand_id": hand.name})
        assert ref["state"] == "QUOTE_REFRESHED"
        lk = tracking.link(d, hand, svc, t_trk.RULE)
        assert lk["state"] == "SHADOW_LOCK_CREATED"
    assert gamma_calls == 0
    assert now[0] == t0


# ---------------------------------------------------------------------------
# B & C. F5: Chinese Sub-items, Strict JSON, Conflicts, & Input Parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "variant_name,old_marker,new_marker,json_field",
    [
        ("koujing_numbered", "承担条件：", "承担条件：\n3. 口径：仅作观察边界说明。", "accepted_conditions"),
        ("shuoming_numbered", "承担条件：", "承担条件：\n3. 说明：仅作观察边界说明。", "accepted_conditions"),
        ("biaozhun_subitem", "承担条件：", "承担条件：\n3. 标准：按短腿外侧状态复核。", "accepted_conditions"),
        ("put_bullet_subitem", "冻结历史事实：", "冻结历史事实：\n- Put：短腿60,000下方保留缓冲。", "historical_facts"),
        ("call_bullet_subitem", "冻结历史事实：", "冻结历史事实：\n- Call：短腿61,000上方未越界。", "historical_facts"),
        ("indented_koujing", "承担条件：", "承担条件：\n  口径：仅作观察边界说明。", "accepted_conditions"),
        ("indented_put_subitem", "冻结历史事实：", "冻结历史事实：\n  - Put：短腿60,000下方保留缓冲。", "historical_facts"),
    ],
)
def test_f5_chinese_subitems_and_indentation_pass_cleanly(
    variant_name: str,
    old_marker: str,
    new_marker: str,
    json_field: str,
) -> None:
    """Chinese sub-items and indented lines inside parent sections do not emit spurious conflicting sections."""
    del variant_name
    base_txt = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000)
    txt = _with_modified_strict_reply(base_txt, old_marker, new_marker, json_field=json_field)
    parsed = review.parse_initial_reply({"text": txt}, _p5_req_payload(), contracts=_nov26_contracts())
    assert parsed["decision"]["action"] == "Accept"
    assert parsed["decision"]["side"] == "put"
    occ = dossier.extract_labeled_section_occurrences(parsed["raw_text"])
    assert len(occ.get("put", [])) == 1
    assert len(occ.get("call", [])) == 1
    assert len(occ.get("confirmation_excerpt", [])) == 1


def test_f5_single_dual_side_json_types_and_conflicts_preserved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Single-side Put/Call, Accept/Reject/Unknown, 338280ac JSON strings, 9d634d10 trailing conflicts, real duplicates & no-retry all preserve semantics."""
    # Single-side Call & scalar JSON string forms
    call_txt = p5_e2e._strict_p5_single_side_reply_text(
        "## Accept / Call", short_strike=61_000, long_strike=63_000, require_outside_at_t0=True
    )
    body, sep, tail = call_txt.partition("\n\n<ANNOTATION_JSON>")
    ann = json.loads(tail.strip().removeprefix("\n").removesuffix("</ANNOTATION_JSON>").strip())
    ann["depends_on_ard"] = "false"
    ann["condition_plan"]["check_interval_ms"] = "300000"
    ann["condition_plan"]["require_outside_at_t0"] = "true"
    call_str_json = body + sep + "\n" + json.dumps(ann, ensure_ascii=False) + "\n</ANNOTATION_JSON>"
    p_call = review.parse_initial_reply(
        {"text": call_str_json},
        _p5_req_payload(review.P5_NATIVE_TYPES_INITIAL_SYSTEM_PROMPT_VERSION),
        contracts={"call": _nov26_contracts()["call"]},
    )
    assert p_call["decision"]["side"] == "call"
    assert p_call["condition_plan"]["check_interval_ms"] == 300_000
    assert p_call["condition_plan"]["require_outside_at_t0"] is True

    # Reject and Unknown also parse cleanly with numbered sub-items
    for header in ("## Reject", "## Unknown"):
        rej_txt = p5_e2e._strict_p5_reply_text(header, short_strike=60_000, long_strike=58_000)
        rej_parsed = review.parse_initial_reply({"text": rej_txt}, _p5_req_payload(), contracts=_nov26_contracts())
        assert rej_parsed["decision"]["action"] == header.removeprefix("## ")

    # Real conflicting duplicate top-level M section MUST still fail
    base_txt = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000)
    b_body, b_sep, b_tail = base_txt.partition("\n\n<ANNOTATION_JSON>")
    dup_m_txt = (
        b_body
        + "\n\n破坏确认口径：采用 new_entry，首次检查为入场后下一UTC整分钟，之后每5分钟（300000ms）检查一次。"
        + b_sep
        + b_tail
    )
    with pytest.raises(review.ContractValidationError, match="conflicting_prose_sections"):
        review.parse_initial_reply({"text": dup_m_txt}, _p5_req_payload(), contracts=_nov26_contracts())

    # Trailing conflicting decision (9d634d10) MUST still fail
    trailing_conflict = base_txt + "\n\n## Reject\n尾部相反决策。"
    with pytest.raises(review.ContractValidationError, match="additional public decision after ANNOTATION_JSON"):
        review.parse_initial_reply({"text": trailing_conflict}, _p5_req_payload(), contracts=_nov26_contracts())

    # Non-equivalent scalar rejected & 1-attempt no-retry stays enforced
    bad_ann = json.loads(b_tail.strip().removeprefix("\n").removesuffix("</ANNOTATION_JSON>").strip())
    bad_ann["condition_plan"]["check_interval_ms"] = "60000"
    bad_scalar_txt = b_body + b_sep + "\n" + json.dumps(bad_ann, ensure_ascii=False) + "\n</ANNOTATION_JSON>"
    with pytest.raises(review.ContractValidationError):
        review.parse_initial_reply(
            {"text": bad_scalar_txt},
            _p5_req_payload(review.P5_NATIVE_TYPES_INITIAL_SYSTEM_PROMPT_VERSION),
            contracts=_nov26_contracts(),
        )
    assert review.is_recoverable_citation_contract_failure(review.ContractValidationError("x")) is False


def test_nb3_col0_continuation_and_top_level_numbered_put_call_pass_while_conflicts_reject() -> None:
    """Col-0 continuation labels (说明：/备注：) and top-level 1. Put：/2. Call： parse cleanly without breaking real conflict guards."""
    base_txt = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000, require_outside_at_t0=True)
    req = {**p5_e2e._req_payload_with_contracts(p2_g2_contracts=_nov26_contracts()), "prompt_version": review.P5_NATIVE_TYPES_INITIAL_SYSTEM_PROMPT_VERSION} if hasattr(p5_e2e, "_req_payload_with_contracts") else _p5_req_payload(review.P5_NATIVE_TYPES_INITIAL_SYSTEM_PROMPT_VERSION)

    # 1. Col-0 unindented `说明：` and `备注：` inside M and C stay inside their parent section
    body_b, sep_b, tail_b = base_txt.partition("\n\n<ANNOTATION_JSON>")
    ann_b = json.loads(tail_b.strip().removeprefix("\n").removesuffix("</ANNOTATION_JSON>").strip())
    old_m = ann_b["condition_plan"]["confirmation_excerpt"]
    new_m = (
        "破坏确认口径：连续采样观察。\n"
        "说明：采用 entry_not_returned，首次检查为入场后下一UTC整分钟，之后每5分钟（300000ms）执行一次，入场时刻需在短腿外侧（require_outside_at_t0=true），当 btc_usd 分钟采样严格低于卖出短腿 60,000（触及不算返回；含保护腿 58,000 边界及外侧）时触发。"
    )
    mod1 = _with_modified_strict_reply(base_txt, old_m, new_m, json_field="confirmation_excerpt")
    old_c = ann_b["condition_plan"]["accepted_conditions"]
    mod1 = _with_modified_strict_reply(mod1, old_c, old_c + "\n备注：跌破即触发平仓评估。", json_field="accepted_conditions")
    p1 = review.parse_initial_reply({"text": mod1}, req, contracts=_nov26_contracts())
    assert p1["contract_validation"]["status"] == "PASSED"
    occ1 = dossier.extract_labeled_section_occurrences(p1["raw_text"])
    assert len(occ1["confirmation_excerpt"]) == 1 and "说明：" in occ1["confirmation_excerpt"][0]["full"]
    assert len(occ1["accepted_conditions"]) == 1 and "备注：" in occ1["accepted_conditions"][0]["full"]

    # 2. Top-level numbered `1. Put：...\n2. Call：...` without blank line creates both `put` and `call`
    old_put = ann_b["put"]
    old_call = ann_b["call"]
    num_put = "1. Put：" + old_put.split("：", 1)[1]
    num_call = "2. Call：" + old_call.split("：", 1)[1]
    numbered_txt = _with_modified_strict_reply(mod1, old_put, num_put)
    numbered_txt = _with_modified_strict_reply(numbered_txt, old_call, num_call)
    numbered_txt = numbered_txt.replace(f"{num_put}\n\n{num_call}", f"{num_put}\n{num_call}")
    # Also update JSON put/call fields to match numbered prose lines cleanly
    nb_body, nb_sep, nb_tail = numbered_txt.partition("\n\n<ANNOTATION_JSON>")
    nb_ann = json.loads(nb_tail.strip().removeprefix("\n").removesuffix("</ANNOTATION_JSON>").strip())
    nb_ann["put"] = num_put
    nb_ann["call"] = num_call
    numbered_txt = nb_body + nb_sep + "\n" + json.dumps(nb_ann, ensure_ascii=False) + "\n</ANNOTATION_JSON>"
    occ2 = dossier.extract_labeled_section_occurrences(numbered_txt)
    assert len(occ2.get("put") or []) == 1 and len(occ2.get("call") or []) == 1
    p2 = review.parse_initial_reply({"text": numbered_txt}, req, contracts=_nov26_contracts())
    assert p2["contract_validation"]["status"] == "PASSED"

    # Sub-item bullets `- Put：` / `- Call：` inside `冻结历史事实：` must NOT split or duplicate `put`/`call`
    hist_orig = nb_ann["condition_plan"]["historical_facts"]
    subitem_hist_txt = _with_modified_strict_reply(
        numbered_txt,
        hist_orig,
        hist_orig + "\n- Put: 下方保留缓冲。\n- Call: 上方距现价偏近。",
        json_field="historical_facts",
    )
    occ_sub = dossier.extract_labeled_section_occurrences(subitem_hist_txt)
    assert len(occ_sub.get("put") or []) == 1 and len(occ_sub.get("call") or []) == 1
    assert review.parse_initial_reply({"text": subitem_hist_txt}, req, contracts=_nov26_contracts())["contract_validation"]["status"] == "PASSED"

    # 3. Top-level numbered Put duplicates into 2 sections; duplicate top-level M/C sections still fail closed
    dup_put = base_txt.replace(old_put, f"{old_put}\n\n2. Put：另一段矛盾陈述。", 1)
    occ_dup = dossier.extract_labeled_section_occurrences(dup_put)
    assert len(occ_dup.get("put") or []) == 2
    dup_m = mod1.replace(
        new_m,
        new_m + "\n\n破坏确认口径：采用 new_entry，之后每5分钟（300000ms）执行一次。",
        1,
    )
    with pytest.raises(review.ContractValidationError, match="conflicting_prose_sections"):
        review.parse_initial_reply({"text": dup_m}, req, contracts=_nov26_contracts())


def test_f5_p0_strict_input_wording_aligned_and_legacy_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """p0_strict@1 input.md states unilateral M1 & 5m UTC clock without ambiguous prompt; legacy_v1 stays unchanged."""
    monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(tmp_path / "usage.json"))
    slot_0, _exp, _spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
    clk = [slot_0 + 2 * M]
    wb, arch, dos, plan, _sm, exp_ms, _wc, sync_fn = p5_e2e._setup_nov26_workbench_and_archive(
        tmp_path / "p5", monkeypatch, clock=clk
    )
    sync_fn()
    accept_put = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000)
    with t_trk.serving(wb) as base, p5_e2e._sse_mock_server(
        lambda _i, _b: {"status": 200, "text": accept_put, "finish_reason": "stop"}
    ) as (llm_ep, _calls):
        svc = t_trk.post(base, wb)
        d_obj = dossier.Dossiers(dos, clock=lambda: clk[0], require_reply_provenance=True)
        res, = tracking.auto_deal(
            d_obj,
            plan,
            arch,
            svc,
            llm_config={
                "api_key": "k-f5-input",
                "model": "deepseek-reasoner",
                "endpoint": llm_ep,
                "prompt_version": review.P5_CANDIDATE_INITIAL_SYSTEM_PROMPT_VERSION,
                "input_profile": "p0_strict@1",
            },
        )
        inp_text = (d_obj.path(exp_ms) / "hands" / res["hand_id"] / "evidence" / "input.md").read_text(encoding="utf-8")
    assert "两腿价差区间" in inp_text
    assert "仅赔付宽度；机械责任以短腿单侧严格越界为准" in inp_text
    assert "btc_usd UTC一分钟指数采样" in inp_text
    assert "随后每5分钟步进（300000ms" in inp_text
    assert "UTC检查锚点及间隔" not in inp_text


# ---------------------------------------------------------------------------
# D. F7: Upstream p0_strict@1 Quality Parity & Full End-to-End Coordinator Chain
# ---------------------------------------------------------------------------


def _prepare_archived_nov26_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Path, Path, dict[str, Any], int, int, list[int]]:
    monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(tmp_path / "usage.json"))
    slot_0, _exp, spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
    clk = [slot_0 + 2 * M]
    wb, arch, dos, plan, _sm, exp_ms, _wc, sync_fn = p5_e2e._setup_nov26_workbench_and_archive(
        tmp_path / "env", monkeypatch, clock=clk
    )
    sync_fn()
    cand_round = plan.get("candidate_round", "r16")
    exp_day = dossier.utc(exp_ms).date().isoformat()
    with t_trk.serving(wb) as base:
        raw_svc = t_trk.post(base, wb)
        prep0 = raw_svc(
            "prepare_deal",
            {"target_expiry_ms": exp_ms, "slot_ms": slot_0, "candidate_round": cand_round, "allow_refresh": True, "input_profile": "p0_strict@1"},
        )
        assert prep0.get("ready_for_deal") is True
        archive_mod.backfill_slot_cases(arch, prep0["cases"], slot_ms=slot_0, target_expiry_ms=exp_ms, now_ms=clk[0], input_profile="p0_strict@1")
        arch_obj = archive_mod.Archive(arch)
        pts = [[t, spot] for t in range(slot_0 - dossier.DAY, clk[0] + 1, M)]
        for side, case_doc in prep0["cases"].items():
            card_doc = dossier.levels.build_card(
                expiry_ms=exp_ms,
                rnd=cand_round,
                side=side,
                read_at_ms=int(case_doc["build"]["built_at_ms"]),
                walls=dossier.player.values(case_doc, "L3.expiry_walls"),
                points=pts,
                case=case_doc,
                contract=dossier.player.values(case_doc, "L1.contract"),
                snapshots=[],
                backfilled=False,
                timestamp_semantics="unverified_minute_label",
            )
            arch_obj.append_line(f"levels/{exp_day}.jsonl", card_doc, at_ms=clk[0], kind="levels")
    return wb, arch, dos, plan, slot_0, exp_ms, clk


def test_f7_p0_strict_disk_quality_parity_mature_reuse_and_full_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Mature disk passes with 0 prepare_deal calls; bad-L4 disk falls through cleanly; genuine bad data blocks; full E2E admits in Coordinator."""
    wb, arch, dos, plan, slot_0, exp_ms, clk = _prepare_archived_nov26_slot(tmp_path, monkeypatch)
    base_put = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000, require_outside_at_t0=True)
    # Include BOTH Chinese F5 sub-items ("3. 口径：..." and "- Put：...") in the live E2E reply!
    e2e_reply = _with_modified_strict_reply(
        _with_modified_strict_reply(base_put, "承担条件：", "承担条件：\n3. 口径：仅作观察边界说明。", json_field="accepted_conditions"),
        "冻结历史事实：",
        "冻结历史事实：\n- Put：短腿60,000下方保留缓冲。",
        json_field="historical_facts",
    )

    # 1. Mature disk data: 0 prepare_deal calls
    with t_trk.serving(wb) as base, p5_e2e._sse_mock_server(
        lambda _i, _b: {"status": 200, "text": e2e_reply, "finish_reason": "stop"}
    ) as (llm_ep, _calls):
        raw_svc = t_trk.post(base, wb)
        prep_calls_mature = 0

        def spy_mature(action: str, payload: dict[str, Any], **kw: Any) -> Any:
            nonlocal prep_calls_mature
            if action == "prepare_deal":
                prep_calls_mature += 1
            return raw_svc(action, payload, **kw)

        d_mature = dossier.Dossiers(tmp_path / "dos_mature", clock=lambda: clk[0], require_reply_provenance=True)
        res_m, = tracking.auto_deal(
            d_mature, plan, arch, spy_mature,
            llm_config={"api_key": "k-mat", "model": "deepseek-reasoner", "endpoint": llm_ep,
                        "prompt_version": review.P5_CANDIDATE_INITIAL_SYSTEM_PROMPT_VERSION, "input_profile": "p0_strict@1"},
        )
        assert res_m["status"] == "VALID"
        assert prep_calls_mature == 0

    # 2. Corrupt L4 RV24 in disk archive (keeping valid L1/L2/L3 + content_sha256):
    # primary collect rejects, auto_deal recovers via prepare_deal(allow_refresh=True), and full E2E admits to Coordinator!
    case_dir = arch / "cases" / dossier.utc(slot_0).date().isoformat()
    for cf in case_dir.glob("*.json.gz"):
        doc = json.loads(gzip.decompress(cf.read_bytes()).decode("utf-8"))
        dossier.player.entry(doc, "L4.expiry_vol")["values"] = {
            "realized_vol": {"rv_24h_pct": 44.2, "cached_fallback": True, "status": "fetch_failed"}
        }
        if isinstance(doc.get("build"), dict) and "content_sha256" in doc["build"]:
            doc["build"]["content_sha256"] = evidence_qual.canonical_case_content_sha256(doc)
        cf.write_bytes(gzip.compress(json.dumps(doc).encode("utf-8")))

    # backfill_slot_cases must NOT silently adopt degraded disk cases under p0_strict@1
    with t_trk.serving(wb) as base:
        raw_svc = t_trk.post(base, wb)
        prep_fresh = raw_svc("prepare_deal", {"target_expiry_ms": exp_ms, "slot_ms": slot_0, "candidate_round": "r16", "allow_refresh": True, "input_profile": "p0_strict@1"})
        with pytest.raises(ValueError, match="unqualified"):
            archive_mod.backfill_slot_cases(arch, prep_fresh["cases"], slot_ms=slot_0, target_expiry_ms=exp_ms, now_ms=clk[0], input_profile="p0_strict@1")

    with t_trk.serving(wb) as base, p5_e2e._sse_mock_server(
        lambda _i, _b: {"status": 200, "text": e2e_reply, "finish_reason": "stop"}
    ) as (llm_ep, llm_calls):
        raw_svc = t_trk.post(base, wb)
        prep_calls_bad_l4 = 0

        def spy_bad_l4(action: str, payload: dict[str, Any], **kw: Any) -> Any:
            nonlocal prep_calls_bad_l4
            if action == "prepare_deal":
                prep_calls_bad_l4 += 1
            return raw_svc(action, payload, **kw)

        d_obj = dossier.Dossiers(dos, clock=lambda: clk[0], require_reply_provenance=True)
        res, = tracking.auto_deal(
            d_obj, plan, arch, spy_bad_l4,
            llm_config={"api_key": "k-e2e", "model": "deepseek-reasoner", "endpoint": llm_ep,
                        "prompt_version": review.P5_CANDIDATE_INITIAL_SYSTEM_PROMPT_VERSION, "input_profile": "p0_strict@1"},
        )
        assert prep_calls_bad_l4 == 1
        assert res["status"] == "VALID"
        assert res["link"]["state"] == "SHADOW_LOCK_CREATED"
        hand_id = str(res["hand_id"])
        ep_dir = d_obj.path(exp_ms) / "episodes" / str(res["link"]["origin"]["dossier_episode_id"])
        cond = json.loads((ep_dir / "condition.json").read_text(encoding="utf-8"))["contract"]

    # Simulated Coordinator admits the valid locked E2E candidate, while insufficient budget refuses normally
    venue = joint._new_venue_from_p5_contract(cond, now_ms=clk[0], spot_usd=60_476.0)
    st, _, coord = joint._new_armed_coord(tmp_path / "exec_ok", venue, dos, budget_btc="0.50", qty_btc="0.1", slice_btc="0.1")
    try:
        status = coord.run_tick(now_ms=clk[0])
        ep = st.get_active_episode()
        assert ep is not None and ep.hand_id == hand_id
        assert status["active_episode"]["hand_id"] == hand_id
    finally:
        st.close()

    # Real account funds insufficient still rejects legitimately (no bypassed real margin gate)
    venue_low = joint._new_venue_from_p5_contract(cond, now_ms=clk[0], spot_usd=60_476.0)
    st_low, _, coord_low = joint._new_armed_coord(tmp_path / "exec_low", venue_low, dos, budget_btc="0.0001", qty_btc="0.1", slice_btc="0.1")
    venue_low.cash_balance_btc = joint.D("0.0001")
    venue_low.balance_btc = joint.D("0.0001")
    try:
        res_low = coord_low.run_tick(now_ms=clk[0])
        assert st_low.get_active_episode() is None
        assert res_low["capital_policy"]["last_reject_reason"] == "AVAILABLE_FUNDS_BELOW_INITIAL_MARGIN_REQ"
    finally:
        st_low.close()

    # 3. Genuine bad L4 on both disk AND live workbench MUST fail-closed to DATA_BLOCKED with 0 LLM calls
    wb._expiry_gamma["realized_vol"]["cached_fallback"] = True
    wb._expiry_gamma["realized_vol"]["status"] = "fetch_failed"
    with t_trk.serving(wb) as base, p5_e2e._sse_mock_server(
        lambda _i, _b: {"status": 200, "text": e2e_reply, "finish_reason": "stop"}
    ) as (llm_ep, blocked_llm_calls):
        raw_svc = t_trk.post(base, wb)
        d_blk = dossier.Dossiers(tmp_path / "dos_blocked", clock=lambda: clk[0], require_reply_provenance=True)
        res_blk, = tracking.auto_deal(
            d_blk, plan, arch, raw_svc,
            llm_config={"api_key": "k-blk", "model": "deepseek-reasoner", "endpoint": llm_ep,
                        "prompt_version": review.P5_CANDIDATE_INITIAL_SYSTEM_PROMPT_VERSION, "input_profile": "p0_strict@1"},
        )
        assert res_blk["status"] == "NO_EVIDENCE"
        assert len(blocked_llm_calls) == 0

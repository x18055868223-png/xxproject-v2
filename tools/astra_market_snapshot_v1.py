"""Foreground single-pass market qualification for direct deal issuance.

Delegates schema qualification to `astra_evidence_qual_v1.qualify_deal_case_pair`
and classifies explicit two-sided vs verified `MARKET_SINGLE_SIDE_ONLY` readiness
without importing Workbench, LockedCandidateStore, or ResearchArchive.
"""
from __future__ import annotations

from collections.abc import Mapping
import math
from typing import Any

try:
    from . import astra_evidence_qual_v1 as evidence_qual
except ImportError:
    import astra_evidence_qual_v1 as evidence_qual

DEFAULT_DEAL_INPUT_PROFILE = "p0_strict@1"
_SUPPORTED_DEAL_INPUT_PROFILES = frozenset({"p0_strict@1"})
_UNSET = object()
_CAPTURE_ERR_CODES = frozenset({
    "delta_population_capture_incomplete",
    "delta_population_greeks_incomplete",
    "discovery_refresh_error",
})


def extract_proven_absent_sides_from_view(
    view: Mapping[str, Any] | None,
    *,
    target_expiry_ms: int,
    slot_ms: int,
    now_ms: int,
    quote_hold_ms: int = evidence_qual.DEFAULT_DEAL_QUOTE_HOLD_MS,
) -> dict[str, dict[str, Any]]:
    """Extract verified single-side market absence proofs from read-only `/api/workbench?view=full`.

    Strictly distinguishes proven market absence (complete discovery with 0 eligible strikes or
    structural no-spread with clean upstream) from missing, stale, pre-slot, wrong-expiry, or
    errored data (which returns `{}` so missing data is never misclassified as market absence).
    """
    if not isinstance(view, Mapping) or not view.get("candidates"):
        return {}
    view_updated_ms = view.get("updated_at_ms")
    if type(view_updated_ms) is not int or view_updated_ms <= 0:
        return {}
    if not (0 <= (now_ms - view_updated_ms) <= quote_hold_ms):
        return {}
    if now_ms >= slot_ms and view_updated_ms < slot_ms:
        return {}

    disc_status = view.get("discovery_status") if isinstance(view.get("discovery_status"), Mapping) else {}
    disc_obj = view.get("discovery") if isinstance(view.get("discovery"), Mapping) else {}
    capture_state = disc_status.get("capture_state") or disc_obj.get("capture_state")
    if capture_state == "MAINTENANCE":
        return {}
    selected_expiry_ms = disc_obj.get("selected_expiry_ms")
    if type(selected_expiry_ms) is int and selected_expiry_ms != target_expiry_ms:
        return {}

    cand_list = [c for c in (view.get("candidates") or []) if isinstance(c, Mapping)]
    disc_cands = disc_obj.get("candidates") if isinstance(disc_obj.get("candidates"), Mapping) else {}
    proven: dict[str, dict[str, Any]] = {}
    structural_by_side: dict[str, bool] = {}

    for side in ("put", "call"):
        item = next((c for c in cand_list if c.get("side") == side), None)
        disc_side = disc_cands.get(side) if isinstance(disc_cands.get(side), Mapping) else None
        snap = item.get("snapshot") if isinstance(item, Mapping) and isinstance(item.get("snapshot"), Mapping) else None
        contract = snap.get("contract") if isinstance(snap, Mapping) and isinstance(snap.get("contract"), Mapping) else {}
        side_exp = (
            contract.get("expiry_ms") if type(contract.get("expiry_ms")) is int
            else (disc_side.get("expiry_ms") if isinstance(disc_side, Mapping) and type(disc_side.get("expiry_ms")) is int else None)
        )
        if type(side_exp) is int and side_exp != target_expiry_ms:
            return {}
        market = snap.get("market") if isinstance(snap, Mapping) and isinstance(snap.get("market"), Mapping) else {}
        quote = market.get("quote") if isinstance(market.get("quote"), Mapping) else {}
        quote_credit = quote.get("credit_btc")
        quote_has_credit = bool(
            isinstance(quote_credit, (int, float))
            and not isinstance(quote_credit, bool)
            and math.isfinite(float(quote_credit))
            and float(quote_credit) > 0
        )
        quote_gaps = (
            list(quote.get("gap_reasons") or [])
            + list(quote.get("quote_gap_reasons") or [])
            + list((item.get("capture_gaps") if isinstance(item, Mapping) else None) or [])
        )
        formal_ok = bool(
            isinstance(item, Mapping)
            and item.get("formal_evidence_eligible") is True
            and item.get("live_lock_eligible") is True
            and snap is not None
            and not item.get("held_capture")
            and quote_has_credit
            and not quote_gaps
        )
        if formal_ok:
            continue
        item_disc_st = (
            item.get("discovery_status")
            if isinstance(item, Mapping) and isinstance(item.get("discovery_status"), Mapping)
            else {}
        )
        d_pop = (
            item_disc_st.get("delta_population")
            if isinstance(item_disc_st.get("delta_population"), Mapping)
            else (disc_side.get("delta_population") if isinstance(disc_side, Mapping) and isinstance(disc_side.get("delta_population"), Mapping) else None)
        )
        raw_gaps = (
            list((disc_side.get("gap_reasons") if isinstance(disc_side, Mapping) else None) or [])
            + list((item.get("capture_gaps") if isinstance(item, Mapping) else None) or [])
            + list(((item.get("review_gate") or {}).get("reasons") if isinstance(item, Mapping) else None) or [])
        )
        gap_reasons = list(dict.fromkeys(str(r) for r in raw_gaps if r))
        item_status = item.get("status") if isinstance(item, Mapping) else "missing"
        disc_side_status = disc_side.get("status") if isinstance(disc_side, Mapping) else None
        has_capture_err = any(
            r in _CAPTURE_ERR_CODES or r.startswith("upstream_") for r in gap_reasons
        )
        if has_capture_err:
            continue
        pop_complete_zero = (
            isinstance(d_pop, Mapping)
            and d_pop.get("complete") is True
            and int(d_pop.get("verified_eligible") or 0) == 0
        )
        structural_no_spread = (
            isinstance(d_pop, Mapping)
            and type(d_pop.get("total_qualified")) is int
            and d_pop.get("total_qualified") == 0
            and not d_pop.get("unacquired")
            and not d_pop.get("delta_missing_or_invalid")
            and disc_status.get("upstream_code") is None
            and disc_side_status == "gap"
        )
        structural_by_side[side] = structural_no_spread
        market_absent = (
            pop_complete_zero
            or structural_no_spread
            or (capture_state == "COMPLETE" and disc_side_status != "candidate" and item_status == "gap")
        )
        if market_absent:
            proven[side] = {
                "status": item_status,
                "gap_reasons": gap_reasons,
                "reason": "、".join(gap_reasons) if gap_reasons else "完整市场发现确认无合格价差候选",
            }

    if capture_state in {"PARTIAL", "INCOMPLETE"}:
        if not (disc_status.get("upstream_code") is None and proven and any(structural_by_side.get(s) for s in proven)):
            return {}
    return proven


def qualify_foreground_deal_pair(
    cases_by_side: Mapping[str, Mapping[str, Any] | None],
    *,
    absent_sides: Mapping[str, Mapping[str, Any]] | None = None,
    target_expiry_ms: int,
    slot_ms: int,
    now_ms: int,
    allow_single_side: bool = True,
    input_profile: Any = _UNSET,
    plan: Mapping[str, Any] | None = None,
    require_content_sha256: bool = True,
    require_l3: bool = True,
) -> dict[str, Any]:
    """Single-pass qualification of put/call cases returning readiness & vetted pair."""
    if input_profile is not _UNSET:
        if input_profile is not None:
            if not isinstance(input_profile, str) or input_profile.strip() not in _SUPPORTED_DEAL_INPUT_PROFILES:
                return {
                    "ready": False,
                    "readiness_status": "UPSTREAM_BLOCKED",
                    "cases": {},
                    "absent_sides": dict(absent_sides or {}),
                    "reason_codes": ["unsupported_input_profile"],
                    "error": f"unsupported input_profile: {input_profile!r}",
                }
            eff_profile: str | None = input_profile.strip()
        else:
            eff_profile = None
    elif isinstance(plan, Mapping) and "input_profile" in plan and plan.get("input_profile") is not None:
        raw_plan_profile = plan.get("input_profile")
        if not isinstance(raw_plan_profile, str) or raw_plan_profile.strip() not in _SUPPORTED_DEAL_INPUT_PROFILES:
            return {
                "ready": False,
                "readiness_status": "UPSTREAM_BLOCKED",
                "cases": {},
                "absent_sides": dict(absent_sides or {}),
                "reason_codes": ["unsupported_input_profile"],
                "error": f"unsupported input_profile: {raw_plan_profile!r}",
            }
        eff_profile = raw_plan_profile.strip()
    else:
        eff_profile = DEFAULT_DEAL_INPUT_PROFILE
    put_case = cases_by_side.get("put") if isinstance(cases_by_side, Mapping) else None
    call_case = cases_by_side.get("call") if isinstance(cases_by_side, Mapping) else None
    present = {
        side: dict(case)
        for side, case in (("put", put_case), ("call", call_case))
        if isinstance(case, Mapping)
    }
    if not present:
        return {
            "ready": False,
            "readiness_status": "MARKET_NO_ELIGIBLE_CANDIDATES" if absent_sides else "UPSTREAM_BLOCKED",
            "cases": {},
            "absent_sides": dict(absent_sides or {}),
            "reason_codes": ["missing_case_pair"],
        }

    single_side = len(present) == 1
    if single_side and not allow_single_side:
        return {
            "ready": False,
            "readiness_status": "UPSTREAM_BLOCKED",
            "cases": present,
            "absent_sides": dict(absent_sides or {}),
            "reason_codes": ["single_side_not_permitted"],
        }

    missing_side = ("call" if "put" in present else "put") if single_side else None
    eff_absent = dict(absent_sides or {})
    if single_side and missing_side is not None:
        proof = eff_absent.get(missing_side)
        if not isinstance(proof, Mapping) or not (str(proof.get("reason") or "").strip() or str(proof.get("status") or "").strip()):
            return {
                "ready": False,
                "readiness_status": "UPSTREAM_BLOCKED",
                "cases": present,
                "absent_sides": eff_absent,
                "reason_codes": [f"{missing_side}_absent_unexplained"],
            }

    qual = evidence_qual.qualify_deal_case_pair(
        present.get("put"),
        present.get("call"),
        target_expiry_ms=target_expiry_ms,
        now_ms=now_ms,
        slot_ms=slot_ms,
        require_in_slot=True,
        require_live_fresh=True,
        require_content_sha256=require_content_sha256,
        require_l3=require_l3,
        input_profile=eff_profile,
        allow_single_side=single_side,
    )
    if not qual.get("ok"):
        return {
            "ready": False,
            "readiness_status": "UPSTREAM_BLOCKED",
            "cases": present,
            "absent_sides": eff_absent,
            "reason_codes": list(qual.get("reason_codes") or ["qualification_failed"]),
            "error": qual.get("error"),
        }

    if eff_profile == "p0_strict@1":
        for side, case in present.items():
            l4_raw = evidence_qual._case_layer_raw(case, "L4.expiry_vol")
            built_ms = (case.get("build") or {}).get("built_at_ms")
            l4_asof = l4_raw.get("asof_ms") if isinstance(l4_raw, Mapping) else None
            if (
                not isinstance(l4_raw, Mapping)
                or l4_raw.get("quality") in {"missing", "unknown", "stale"}
                or (
                    l4_asof is not None
                    and (
                        not evidence_qual.is_clock(l4_asof)
                        or (evidence_qual.is_clock(built_ms) and l4_asof > built_ms)
                    )
                )
            ):
                return {
                    "ready": False,
                    "readiness_status": "UPSTREAM_BLOCKED",
                    "cases": present,
                    "absent_sides": eff_absent,
                    "reason_codes": [f"{side}_l4_rv24_unaligned"],
                    "error": f"{side} L4.expiry_vol quality or asof_ms invalid",
                }

    status = "MARKET_SINGLE_SIDE_ONLY" if single_side else "SOURCE_READY"
    return {
        "ready": True,
        "readiness_status": status,
        "cases": present,
        "absent_sides": eff_absent,
        "qualification": qual,
        "reason_codes": [],
    }

"""Foreground single-pass market qualification for direct deal issuance.

Delegates schema qualification to `astra_evidence_qual_v1.qualify_deal_case_pair`
and classifies explicit two-sided vs verified `MARKET_SINGLE_SIDE_ONLY` readiness
without importing Workbench, LockedCandidateStore, or ResearchArchive.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

try:
    from . import astra_evidence_qual_v1 as evidence_qual
except ImportError:
    import astra_evidence_qual_v1 as evidence_qual


def qualify_foreground_deal_pair(
    cases_by_side: Mapping[str, Mapping[str, Any] | None],
    *,
    absent_sides: Mapping[str, Mapping[str, Any]] | None = None,
    target_expiry_ms: int,
    slot_ms: int,
    now_ms: int,
    allow_single_side: bool = True,
    input_profile: str | None = None,
    require_content_sha256: bool = True,
    require_l3: bool = True,
) -> dict[str, Any]:
    """Single-pass qualification of put/call cases returning readiness & vetted pair."""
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
        if missing_side not in eff_absent or not isinstance(eff_absent[missing_side], Mapping):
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
        input_profile=input_profile,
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

    status = "MARKET_SINGLE_SIDE_ONLY" if single_side else "SOURCE_READY"
    return {
        "ready": True,
        "readiness_status": status,
        "cases": present,
        "absent_sides": eff_absent,
        "qualification": qual,
        "reason_codes": [],
    }

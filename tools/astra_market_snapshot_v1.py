"""Foreground single-pass market qualification for direct deal issuance.

Delegates schema qualification to `astra_evidence_qual_v1.qualify_deal_case_pair`
and classifies explicit two-sided vs verified `MARKET_SINGLE_SIDE_ONLY` readiness
without importing Workbench, LockedCandidateStore, or ResearchArchive.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Callable

try:
    from . import astra_case_file_v1 as case_file_core
    from . import astra_deribit_public_v1 as deribit_public
    from . import astra_event_calendar_v1 as event_calendar
    from . import astra_evidence_qual_v1 as evidence_qual
    from . import astra_expiry_gamma_v1 as expiry_gamma
    from . import astra_underwriting_discovery_v20 as discovery
    from . import astra_underwriting_fact_context_v20 as fact_context
    from . import astra_underwriting_public_quote_v20 as public_quote
    from . import astra_underwriting_v20 as underwriting_core
except ImportError:
    import astra_case_file_v1 as case_file_core
    import astra_deribit_public_v1 as deribit_public
    import astra_event_calendar_v1 as event_calendar
    import astra_evidence_qual_v1 as evidence_qual
    import astra_expiry_gamma_v1 as expiry_gamma
    import astra_underwriting_discovery_v20 as discovery
    import astra_underwriting_fact_context_v20 as fact_context
    import astra_underwriting_public_quote_v20 as public_quote
    import astra_underwriting_v20 as underwriting_core

DEFAULT_DEAL_INPUT_PROFILE = "p0_strict@1"
DEFAULT_SHORT_DELTA_TARGET_ABS = discovery.DEFAULT_SHORT_DELTA_TARGET_ABS


def resolve_expected_short_delta_target(plan: Mapping[str, Any] | None = None) -> float:
    """Resolve active regime target |Delta| from explicit plan override or discovery SSOT."""
    if isinstance(plan, Mapping) and plan.get("short_delta_target_abs") is not None:
        val = evidence_qual.finite_num(plan.get("short_delta_target_abs"))
        if val is not None and 0.0 < val <= 1.0:
            return float(val)
    return float(discovery.DEFAULT_SHORT_DELTA_TARGET_ABS)


def _target_matches(raw: Any, expected: float | None) -> bool:
    if expected is None:
        return True
    if raw is None or isinstance(raw, bool):
        return False
    val = evidence_qual.finite_num(raw)
    return val is not None and abs(val - float(expected)) <= 1e-6
_SUPPORTED_DEAL_INPUT_PROFILES = frozenset({"p0_strict@1"})
_UNSET = object()
_CAPTURE_ERR_CODES = frozenset({
    "delta_population_capture_incomplete",
    "delta_population_greeks_incomplete",
    "discovery_refresh_error",
    "fallback_probe_budget_exhausted",
})


def extract_proven_absent_sides_from_view(
    view: Mapping[str, Any] | None,
    *,
    target_expiry_ms: int,
    slot_ms: int,
    now_ms: int,
    quote_hold_ms: int = evidence_qual.DEFAULT_DEAL_QUOTE_HOLD_MS,
    expected_short_delta_target_abs: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Extract verified single-side market absence proofs from discovery/candidate view structure.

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
    if not _target_matches(disc_obj.get("short_delta_target_abs"), expected_short_delta_target_abs):
        return {}

    cand_list = [c for c in (view.get("candidates") or []) if isinstance(c, Mapping)]
    disc_cands = disc_obj.get("candidates") if isinstance(disc_obj.get("candidates"), Mapping) else {}
    proven: dict[str, dict[str, Any]] = {}
    structural_by_side: dict[str, bool] = {}

    for side in ("put", "call"):
        item = next((c for c in cand_list if c.get("side") == side), None)
        disc_side = disc_cands.get(side) if isinstance(disc_cands.get(side), Mapping) else None
        if isinstance(disc_side, Mapping):
            raw_ds = disc_side.get("short_delta_target_abs")
            if raw_ds is not None and not _target_matches(raw_ds, expected_short_delta_target_abs):
                return {}
        if isinstance(item, Mapping):
            item_disc = item.get("discovery") if isinstance(item.get("discovery"), Mapping) else {}
            raw_id = item_disc.get("short_delta_target_abs")
            if raw_id is not None and not _target_matches(raw_id, expected_short_delta_target_abs):
                return {}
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
        item_width_policy = (
            (item.get("discovery") or {}).get("width_policy")
            if isinstance(item, Mapping) and isinstance(item.get("discovery"), Mapping)
            else None
        )
        all_disqualified_complete = (
            isinstance(d_pop, Mapping)
            and d_pop.get("complete") is True
            and isinstance(item_width_policy, Mapping)
            and item_width_policy.get("all_ranked_disqualified") is True
            and disc_status.get("upstream_code") is None
            and item_status == "gap"
        )
        structural_by_side[side] = structural_no_spread
        market_absent = (
            pop_complete_zero
            or structural_no_spread
            or all_disqualified_complete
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


def qualify_archive_single_side(
    case: Mapping[str, Any],
    *,
    side: str,
    target_expiry_ms: int,
    slot_ms: int,
    now_ms: int,
    plan: Mapping[str, Any] | None = None,
) -> bool:
    """Strict single-side qualification helper for archive case scanning without synthetic absent proofs."""
    eff_profile = DEFAULT_DEAL_INPUT_PROFILE
    if isinstance(plan, Mapping) and plan.get("input_profile") is not None:
        raw_p = plan.get("input_profile")
        if not isinstance(raw_p, str) or raw_p.strip() not in _SUPPORTED_DEAL_INPUT_PROFILES:
            return False
        eff_profile = raw_p.strip()
    exp_target = resolve_expected_short_delta_target(plan)
    qual = evidence_qual.qualify_deal_case_pair(
        case if side == "put" else None,
        case if side == "call" else None,
        target_expiry_ms=target_expiry_ms,
        slot_ms=slot_ms,
        now_ms=now_ms,
        require_in_slot=True,
        require_live_fresh=True,
        input_profile=eff_profile,
        allow_single_side=True,
        expected_short_delta_target_abs=exp_target,
        require_short_delta_target=True,
    )
    return bool(qual.get("ok"))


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

    exp_target = resolve_expected_short_delta_target(plan)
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
        expected_short_delta_target_abs=exp_target,
        require_short_delta_target=True,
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


def _client_raw_get(
    client: Any,
    method: str,
    params: Mapping[str, Any] | None = None,
    *,
    min_interval_s: float | None = None,
    pre_reserved: bool = False,
) -> Any:
    if hasattr(client, "_raw_get"):
        kwargs: dict[str, Any] = {}
        if min_interval_s is not None:
            kwargs["min_interval_s"] = min_interval_s
        if pre_reserved:
            kwargs["pre_reserved"] = True
        if kwargs:
            try:
                return client._raw_get(method, params, **kwargs)
            except TypeError:
                if min_interval_s is not None:
                    try:
                        return client._raw_get(method, params, min_interval_s=min_interval_s)
                    except TypeError:
                        pass
        return client._raw_get(method, params)
    p = dict(params or {})
    if method == "public/get_index_price":
        return {"index_price": float(client.get_index_price(str(p.get("index_name") or "btc_usd")))}
    if method == "public/get_instruments":
        expired_val = str(p.get("expired") or "false").lower() in {"1", "true"} if not isinstance(p.get("expired"), bool) else p["expired"]
        return client.get_instruments(
            currency=str(p.get("currency") or "BTC"),
            kind=str(p.get("kind") or "option"),
            expired=expired_val,
        )
    if method == "public/get_instrument":
        return client.get_instrument(str(p["instrument_name"]))
    if method == "public/get_order_book":
        return client.get_order_book(str(p["instrument_name"]), depth=int(p.get("depth") or 5))
    if method == "public/get_book_summary_by_currency":
        return client.get_book_summary_by_currency(currency=str(p.get("currency") or "BTC"), kind=str(p.get("kind") or "option"))
    if method == "public/get_tradingview_chart_data":
        return client.get_tradingview_chart_data(
            instrument_name=str(p.get("instrument_name") or "BTC-PERPETUAL"),
            resolution=str(p.get("resolution") or "60"),
            start_timestamp=int(p["start_timestamp"]),
            end_timestamp=int(p["end_timestamp"]),
        )
    raise ValueError(f"unsupported_client_method:{method}")


def collect_direct_expiry_gamma(
    public_client: Any,
    *,
    expiry_ms: int | None,
    now_ms: int,
    clock_ms: Callable[[], int] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Fetch option book summary & perp RV directly from Deribit without Workbench."""
    if public_client is None:
        return None, "public_client_missing"
    eval_clock = clock_ms or (lambda: int(time.time() * 1000))

    def _get_json(url: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if hasattr(public_client, "expiry_gamma_get_json"):
            return dict(public_client.expiry_gamma_get_json(url, params))
        path = str(url).strip()
        method = path.split("/api/v2/", 1)[1].lstrip("/") if "/api/v2/" in path else path.lstrip("/")
        return {"result": _client_raw_get(public_client, method, params)}

    try:
        raw = expiry_gamma.collect(_get_json, int(now_ms), clock_ms=eval_clock)
    except Exception as exc:
        return None, f"{type(exc).__name__}:{exc}"[:200]
    if not isinstance(raw, Mapping):
        return None, "expiry_gamma_invalid_result"
    if raw.get("status") == "fetch_failed":
        return None, f"expiry_gamma_fetch_failed:{raw.get('error_type') or 'unknown'}"

    post_now = max(int(now_ms), int(eval_clock()))
    by_expiry: dict[str, Any] = {}
    exp_map = raw.get("expiries") if isinstance(raw.get("expiries"), Mapping) else {}
    for row in exp_map.values():
        if isinstance(row, Mapping) and evidence_qual.is_clock(row.get("expiry_ms")):
            prof = expiry_gamma.for_expiry(raw, int(row["expiry_ms"]), now_ms=post_now)
            if prof is not None:
                by_expiry[prof["expiry"]] = prof
    if evidence_qual.is_clock(expiry_ms):
        prof = expiry_gamma.for_expiry(raw, int(expiry_ms), now_ms=post_now)
        if prof is not None:
            by_expiry[prof["expiry"]] = prof

    view = {
        "schema": raw.get("schema") or expiry_gamma.SCHEMA,
        "status": raw.get("status"),
        "computed_at_ms": raw.get("computed_at_ms"),
        "available_at_ms": raw.get("available_at_ms"),
        "by_expiry": by_expiry,
        "realized_vol": raw.get("realized_vol"),
    }
    return view, None


def load_optional_kpf_basin_references(
    current_map_path: Path | str | None,
    *,
    now_ms: int,
    max_age_ms: int = 172_800_000,
) -> tuple[dict[str, Any] | None, str]:
    """Best-effort read-only KPF_BASIN reference_pool extraction; never blocks on missing/stale sidecars."""
    if not current_map_path:
        return None, "map_path_unconfigured"
    path = Path(current_map_path)
    if not path.is_file():
        return None, "map_file_missing"
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        return None, f"map_file_unreadable:{type(exc).__name__}"
    if not isinstance(loaded, Mapping):
        return None, "map_file_not_mapping"
    btc_map = loaded.get("btc_map") if isinstance(loaded.get("btc_map"), Mapping) else loaded
    cutoff = btc_map.get("cutoff_at_ms")
    if not evidence_qual.is_clock(cutoff) or int(cutoff) > int(now_ms):
        return None, "map_cutoff_invalid_or_future"
    if (int(now_ms) - int(cutoff)) > int(max_age_ms):
        return None, "map_stale"
    raw_pool = btc_map.get("reference_pool")
    if not isinstance(raw_pool, list):
        return None, "map_reference_pool_missing"
    qualified_pool: list[dict[str, Any]] = []
    for row in raw_pool:
        if not isinstance(row, Mapping):
            continue
        if (
            row.get("role") == "KPF_BASIN"
            and row.get("quality") == "OK"
            and row.get("coordinate_qualification") == "COMPARABLE"
            and isinstance(row.get("usage_decision"), Mapping)
            and row["usage_decision"].get("can_use") is True
            and evidence_qual.is_clock(row.get("observation_end_ms"))
            and int(row["observation_end_ms"]) <= int(now_ms)
        ):
            qualified_pool.append(dict(row))
    if not qualified_pool:
        return None, "map_kpf_basin_none_comparable"
    return {
        "cutoff_at_ms": int(cutoff),
        "reference_pool": qualified_pool,
        "presentation": dict(btc_map.get("presentation")) if isinstance(btc_map.get("presentation"), Mapping) else {},
        "co_location": dict(btc_map.get("co_location")) if isinstance(btc_map.get("co_location"), Mapping) else {},
    }, "ok"


def extract_proven_absent_sides_from_discovery(
    discovered: Mapping[str, Any] | None,
    *,
    candidate_items: Sequence[Mapping[str, Any]],
    target_expiry_ms: int,
    slot_ms: int,
    now_ms: int,
    quote_hold_ms: int = evidence_qual.DEFAULT_DEAL_QUOTE_HOLD_MS,
    expected_short_delta_target_abs: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Extract proven single-side absence directly from discovery output without Workbench view."""
    if not isinstance(discovered, Mapping):
        return {}
    cap_ts = discovered.get("captured_ts_ms")
    view_updated_ms = int(cap_ts) if evidence_qual.is_clock(cap_ts) and int(cap_ts) <= int(now_ms) else int(now_ms)
    synthetic_view = {
        "updated_at_ms": view_updated_ms,
        "discovery_status": {
            "capture_state": discovered.get("capture_state"),
            "upstream_code": discovered.get("upstream_status"),
        },
        "discovery": dict(discovered),
        "candidates": [dict(c) for c in candidate_items if isinstance(c, Mapping)],
    }
    return extract_proven_absent_sides_from_view(
        synthetic_view,
        target_expiry_ms=target_expiry_ms,
        slot_ms=slot_ms,
        now_ms=now_ms,
        quote_hold_ms=quote_hold_ms,
        expected_short_delta_target_abs=expected_short_delta_target_abs,
    )


def capture_foreground_deal_cases(
    *,
    target_expiry_ms: int,
    slot_ms: int,
    now_ms: int,
    plan_doc: Mapping[str, Any] | None = None,
    public_client: Any | None = None,
    deribit_base_url: str | None = None,
    cooldown_path: str | None = None,
    snapshots_jsonl: Path | str | None = None,
    current_map_path: Path | str | None = None,
    clock: Callable[[], int] | None = None,
    width_usd: float = discovery.DEFAULT_WIDTH_USD,
    max_discovery_round_s: float = 75.0,
) -> dict[str, Any]:
    """Directly capture 0.24Δ candidate pair, books, expiry_gamma, optional FMZ/KPF, and build case_file@0.1."""
    exp_target = resolve_expected_short_delta_target(plan_doc)
    eval_now = (
        (lambda: max(int(now_ms), int(clock())))
        if clock is not None
        else (lambda: max(int(now_ms), int(time.time() * 1000)))
    )
    client = public_client or deribit_public.DeribitPublicClient(
        base_url=deribit_base_url or os.environ.get("ASTRA_DERIBIT_PUBLIC_URL") or deribit_public.MAINNET_BASE_URL,
        timeout_s=12.0,
        cooldown_path=cooldown_path,
    )
    cap_diag: dict[str, Any] = {}

    def _disc_transport(_base: str, path: str, params: Mapping[str, Any], _timeout: float) -> dict[str, Any]:
        norm = path.lstrip("/")
        res = _client_raw_get(
            client,
            norm,
            params,
            min_interval_s=0.15 if norm == "public/get_order_book" else 0.05,
        )
        return {
            "result": res,
            "data_engine_receipt": {"retrieved_at_ms": eval_now()},
        }

    discovered = discovery.capture_public_deribit_discovery(
        base_url=deribit_base_url or discovery.DERIBIT_BASE_URL,
        timeout_s=10.0,
        captured_ts_ms=int(now_ms),
        quantity_btc=discovery.DEFAULT_QUANTITY_BTC,
        width_usd=width_usd,
        short_delta_target_abs=exp_target,
        transport=_disc_transport,
        min_interval_s=0.0,
        max_round_s=max_discovery_round_s,
    )
    if discovered.get("selected_expiry_ms") != target_expiry_ms:
        cap_diag["discovery_expiry_mismatch"] = {
            "expected": target_expiry_ms,
            "actual": discovered.get("selected_expiry_ms"),
        }
        return {"cases_by_side": {}, "absent_sides": {}, "discovered": discovered, "expiry_gamma": None, "diagnostics": cap_diag}
    if not _target_matches(discovered.get("short_delta_target_abs"), exp_target):
        cap_diag["discovery_target_mismatch"] = {
            "expected": exp_target,
            "actual": discovered.get("short_delta_target_abs"),
        }
        return {"cases_by_side": {}, "absent_sides": {}, "discovered": discovered, "expiry_gamma": None, "diagnostics": cap_diag}

    eg_view, eg_err = collect_direct_expiry_gamma(
        client,
        expiry_ms=target_expiry_ms,
        now_ms=eval_now(),
        clock_ms=eval_now,
    )
    if eg_err:
        cap_diag["expiry_gamma_error"] = eg_err

    opt_btc_map, map_status = load_optional_kpf_basin_references(
        current_map_path,
        now_ms=eval_now(),
    )
    cap_diag["kpf_map_ref_status"] = map_status

    def _make_quote_transport() -> Callable[[str, Mapping[str, Any]], dict[str, Any]]:
        pair_tokens = [0]

        def _qt(path: str, params: Mapping[str, Any]) -> dict[str, Any]:
            norm = path.lstrip("/")
            if norm == "public/get_order_book":
                # Atomically reserve 2 Pool A1 tokens before leg 1 so both legs execute back-to-back (<1.5s skew) without overdraft.
                used_pair = False
                if pair_tokens[0] <= 0 and hasattr(client, "reserve_book_pair"):
                    client.reserve_book_pair(max_wait_s=10.0, yield_bg_ms=5_000)
                    pair_tokens[0] = 2
                if pair_tokens[0] > 0:
                    pair_tokens[0] -= 1
                    used_pair = True
                res = _client_raw_get(
                    client,
                    norm,
                    params,
                    min_interval_s=0.0,
                    pre_reserved=used_pair,
                )
            else:
                res = _client_raw_get(client, norm, params, min_interval_s=0.05)
            return dict(res) if isinstance(res, Mapping) else {}

        return _qt

    cases_by_side: dict[str, dict[str, Any]] = {}
    candidate_items: list[dict[str, Any]] = []
    discovered = dict(discovered)
    disc_cands = dict(discovered.get("candidates") or {}) if isinstance(discovered.get("candidates"), Mapping) else {}
    discovered["candidates"] = disc_cands

    for side in ("put", "call"):
        cand_info = disc_cands.get(side)
        if not isinstance(cand_info, Mapping) or cand_info.get("status") != "candidate":
            candidate_items.append(
                {
                    "side": side,
                    "status": cand_info.get("status") if isinstance(cand_info, Mapping) else "missing",
                    "discovery": dict(cand_info) if isinstance(cand_info, Mapping) else {},
                    "snapshot": None,
                    "formal_evidence_eligible": False,
                    "live_lock_eligible": False,
                    "capture_gaps": [],
                }
            )
            continue
        if not _target_matches(cand_info.get("short_delta_target_abs"), exp_target):
            cap_diag[f"{side}_target_mismatch"] = cand_info.get("short_delta_target_abs")
            candidate_items.append(
                {
                    "side": side,
                    "status": "error",
                    "discovery": dict(cand_info),
                    "snapshot": None,
                    "formal_evidence_eligible": False,
                    "live_lock_eligible": False,
                    "capture_gaps": ["upstream_target_mismatch"],
                }
            )
            continue
        try:
            def _probe_deal_entry(entry: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
                probe_payload = public_quote.capture_candidate(
                    str(entry["short_instrument"]),
                    str(entry["long_instrument"]),
                    float(entry.get("quantity_btc") or discovery.DEFAULT_QUANTITY_BTC),
                    transport=_make_quote_transport(),
                    clock_ms=eval_now,
                )
                probe_payload["origins"] = ["fixed_round"]
                probe_snap = underwriting_core.evaluate(probe_payload)
                return probe_payload, probe_snap, list(probe_payload.get("capture_gaps") or [])

            selected = discovery.select_qualified_candidate(
                cand_info,
                evaluate_entry=_probe_deal_entry,
                allow_fallback=True,
            )
            eff_cand_info = dict(selected["discovery"])
            disc_cands[side] = eff_cand_info
            if selected.get("rejected_candidates"):
                cap_diag[f"{side}_width_fallback"] = {
                    "selected_short": (eff_cand_info.get("candidate") or {}).get("short_instrument"),
                    "selected_long": (eff_cand_info.get("candidate") or {}).get("long_instrument"),
                    "selected_width_usd": eff_cand_info.get("width_usd"),
                    "outcome": selected.get("outcome"),
                    "probes": selected.get("probes"),
                    "rejected": list(selected.get("rejected_candidates") or []),
                }
            if selected["outcome"] in {"disqualified_all", "probe_budget_exhausted"}:
                reasons = list(selected.get("reasons") or ["all_ranked_candidates_disqualified"])
                cap_diag[f"{side}_selection_outcome"] = selected["outcome"]
                candidate_items.append(
                    {
                        "side": side,
                        "status": "gap",
                        "discovery": eff_cand_info,
                        "snapshot": None,
                        "formal_evidence_eligible": False,
                        "live_lock_eligible": False,
                        "capture_gaps": ["fallback_probe_budget_exhausted"] if selected["outcome"] == "probe_budget_exhausted" else [],
                        "review_gate": {"enabled": False, "reasons": reasons},
                    }
                )
                continue

            payload = selected["payload"]
            quote_val_ms = int(payload["market"]["valuation_ts_ms"])
            payload["origins"] = ["fixed_round"]
            if snapshots_jsonl:
                snap_path = Path(snapshots_jsonl)
                if snap_path.is_file():
                    try:
                        cand_fact = fact_context.latest_from_jsonl(snap_path, quote_val_ms)
                        if isinstance(cand_fact, Mapping):
                            payload["fmz_fact_context"] = dict(cand_fact)
                            cap_diag[f"fmz_fact_status_{side}"] = cand_fact.get("status")
                    except Exception as exc:
                        cap_diag[f"fmz_fact_error_{side}"] = f"{type(exc).__name__}:{exc}"[:160]
                else:
                    cap_diag[f"fmz_fact_status_{side}"] = "snapshots_jsonl_missing"

            snapshot = underwriting_core.evaluate(payload)
            if opt_btc_map is not None:
                snapshot.setdefault("data_identity", {})["btc_map"] = dict(opt_btc_map)

            try:
                exog_events = event_calendar.contract_events(quote_val_ms, target_expiry_ms)
            except Exception:
                exog_events = None

            item = {
                "side": side,
                "status": "snapshot",
                "snapshot": snapshot,
                "discovery": eff_cand_info,
                "exogenous_events": exog_events,
                "capture_gaps": list(payload.get("capture_gaps") or []),
                "formal_evidence_eligible": True,
                "live_lock_eligible": True,
            }
            case_doc = case_file_core.build(
                snapshot=snapshot,
                raw_market=payload["market"],
                asof_ms=quote_val_ms,
                item=item,
                view={"expiry_gamma": eg_view or {}, "gaps": []},
                dp_reading=None,
                research_readings=None,
                selection=None,
                built_at_ms=eval_now(),
            )
            cases_by_side[side] = case_doc
            candidate_items.append(item)
        except Exception as exc:
            cap_diag[f"capture_error_{side}"] = f"{type(exc).__name__}:{exc}"[:200]
            candidate_items.append(
                {
                    "side": side,
                    "status": "error",
                    "discovery": dict(cand_info),
                    "snapshot": None,
                    "formal_evidence_eligible": False,
                    "live_lock_eligible": False,
                    "capture_gaps": [f"upstream_quote_capture_error:{type(exc).__name__}"],
                }
            )

    absent_sides: dict[str, dict[str, Any]] = {}
    if len(cases_by_side) < 2:
        proven = extract_proven_absent_sides_from_discovery(
            discovered,
            candidate_items=candidate_items,
            target_expiry_ms=target_expiry_ms,
            slot_ms=slot_ms,
            now_ms=eval_now(),
            expected_short_delta_target_abs=exp_target,
        )
        for abs_side, proof in proven.items():
            if abs_side not in cases_by_side:
                absent_sides[abs_side] = proof

    return {
        "cases_by_side": cases_by_side,
        "absent_sides": absent_sides,
        "discovered": discovered,
        "expiry_gamma": eg_view,
        "diagnostics": cap_diag,
    }


DEFAULT_VOL_REGIME_RATIO_THRESHOLD = 1.15
RV_4H_RETURNS_COUNT = 240
RV_4H_CLOSES_COUNT = 241
RV_4H_MIN_CLOSES_COUNT = 200
RV_4H_BAR_MS = 60_000
RV_4H_MIN_ELAPSED_MS = 180 * RV_4H_BAR_MS
RV_4H_ANNUALIZATION_FACTOR = 365.0 * 6.0
DVOL_PCT_MIN_SANITY = 5.0
DVOL_PCT_MAX_SANITY = 500.0
RV_4H_PCT_MIN_POSITIVE_SANITY = 2.0
RV_4H_PCT_MAX_SANITY = 1000.0


def _slot_minute_ms(slot_ms: int) -> int:
    return (int(slot_ms) // RV_4H_BAR_MS) * RV_4H_BAR_MS


def compute_rv_4h_from_1m_chart(
    chart: Mapping[str, Any] | None,
    *,
    slot_ms: int,
    now_ms: int,
) -> tuple[float | None, dict[str, Any] | None, str | None]:
    """Compute annualized 4h realized vol (%) from finalized 1m closes in [slot_ms - 4h, slot_ms]."""
    anchor_ms = _slot_minute_ms(slot_ms)
    if int(now_ms) < anchor_ms:
        return None, None, "rv_4h_window_not_finalized"
    if not isinstance(chart, Mapping) or str(chart.get("status") or "").lower() != "ok":
        return None, None, "rv_4h_chart_status_not_ok"
    ticks = chart.get("ticks")
    closes = chart.get("close")
    if not isinstance(ticks, Sequence) or not isinstance(closes, Sequence) or len(ticks) != len(closes):
        return None, None, "rv_4h_chart_malformed"
    cutoff_ms = min(anchor_ms, int(now_ms))
    first_bar_ts = anchor_ms - RV_4H_CLOSES_COUNT * RV_4H_BAR_MS
    last_bar_ts = anchor_ms - RV_4H_BAR_MS
    by_ts: dict[int, float] = {}
    for raw_t, raw_c in zip(ticks, closes):
        if isinstance(raw_t, bool) or isinstance(raw_c, bool):
            continue
        try:
            t_ms = int(raw_t)
            c_val = float(raw_c)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(c_val) or c_val <= 0.0:
            continue
        if (
            first_bar_ts <= t_ms <= last_bar_ts
            and (t_ms - first_bar_ts) % RV_4H_BAR_MS == 0
            and (t_ms + RV_4H_BAR_MS) <= cutoff_ms
        ):
            by_ts[t_ms] = c_val
    avail_ts = sorted(by_ts.keys())
    if len(avail_ts) < RV_4H_MIN_CLOSES_COUNT:
        return None, None, f"rv_4h_1m_bars_insufficient:count={len(avail_ts)}"
    elapsed_ms = avail_ts[-1] - avail_ts[0]
    if elapsed_ms < RV_4H_MIN_ELAPSED_MS:
        return None, None, f"rv_4h_1m_span_insufficient:elapsed_ms={elapsed_ms}"
    sum_sq = 0.0
    for i in range(1, len(avail_ts)):
        r = math.log(by_ts[avail_ts[i]] / by_ts[avail_ts[i - 1]])
        sum_sq += r * r
    annualization_factor = (365.0 * 86_400_000.0) / float(elapsed_ms)
    rv_4h_pct = 100.0 * math.sqrt(sum_sq * annualization_factor)
    if not math.isfinite(rv_4h_pct):
        return None, None, "rv_4h_non_finite"
    window = {
        "instrument": "BTC-PERPETUAL",
        "resolution": "1",
        "anchor_slot_ms": anchor_ms,
        "start_ms": anchor_ms - RV_4H_RETURNS_COUNT * RV_4H_BAR_MS,
        "end_ms": anchor_ms,
        "first_bar_ts_ms": avail_ts[0],
        "last_bar_ts_ms": avail_ts[-1],
        "elapsed_ms": elapsed_ms,
        "closes_count": len(avail_ts),
        "returns_count": len(avail_ts) - 1,
        "missing_bars": RV_4H_CLOSES_COUNT - len(avail_ts),
        "annualization_factor": round(annualization_factor, 4),
    }
    return round(rv_4h_pct, 4), window, None


def extract_dvol_pct_at_slot(
    dvol_payload: Mapping[str, Any] | None,
    *,
    slot_ms: int,
    now_ms: int,
    max_staleness_ms: int = 900_000,
) -> tuple[float | None, int | None, str | None]:
    """Extract finalized BTC DVOL (%) anchored at or immediately preceding slot_ms."""
    anchor_ms = _slot_minute_ms(slot_ms)
    if int(now_ms) < anchor_ms:
        return None, None, "dvol_window_not_finalized"
    if not isinstance(dvol_payload, Mapping):
        return None, None, "dvol_payload_missing"
    rows = dvol_payload.get("data")
    if not isinstance(rows, Sequence) or not rows:
        return None, None, "dvol_data_empty"
    cutoff_ms = min(anchor_ms, int(now_ms))
    best_ts: int | None = None
    best_val: float | None = None
    for row in rows:
        if not isinstance(row, Sequence) or len(row) < 5:
            continue
        raw_t, raw_c = row[0], row[4]
        if isinstance(raw_t, bool) or isinstance(raw_c, bool):
            continue
        try:
            t_ms = int(raw_t)
            c_val = float(raw_c)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(c_val) or c_val <= 0.0:
            continue
        # Bar timestamp t_ms covers [t_ms, t_ms + 60s), closing at t_ms + 60s <= anchor_ms.
        bar_close_ms = t_ms + RV_4H_BAR_MS
        if bar_close_ms <= cutoff_ms and (anchor_ms - bar_close_ms) <= max_staleness_ms:
            if best_ts is None or t_ms > best_ts:
                best_ts = t_ms
                best_val = c_val
    if best_val is None or best_ts is None:
        return None, None, "dvol_no_finalized_bar_at_slot"
    return round(best_val, 4), best_ts, None


def evaluate_vol_regime_ratio(
    *,
    rv_4h_pct: float | None,
    dvol_pct: float | None,
    threshold: float = DEFAULT_VOL_REGIME_RATIO_THRESHOLD,
    rv_4h_unit: str = "pct",
    dvol_unit: str = "pct",
    rv_4h_window: Mapping[str, Any] | None = None,
    dvol_ts_ms: int | None = None,
    dvol_source: str | None = None,
    slot_ms: int | None = None,
    checked_at_ms: int | None = None,
) -> dict[str, Any]:
    """Evaluate RV_4h / DVOL hard skip gate with explicit percentage-unit anti-100x guards."""
    base: dict[str, Any] = {
        "slot_ms": int(slot_ms) if slot_ms is not None else None,
        "checked_at_ms": int(checked_at_ms) if checked_at_ms is not None else None,
        "threshold": float(threshold),
        "rv_4h_pct": None,
        "dvol_pct": None,
        "rv_4h_dvol_ratio": None,
        "rv_4h_unit": str(rv_4h_unit),
        "dvol_unit": str(dvol_unit),
        "rv_4h_window": dict(rv_4h_window) if isinstance(rv_4h_window, Mapping) else None,
        "dvol_ts_ms": int(dvol_ts_ms) if dvol_ts_ms is not None else None,
        "dvol_source": dvol_source,
    }
    if rv_4h_unit != "pct" or dvol_unit != "pct":
        return {**base, "status": "transient", "reason": "vol_unit_mismatch_expected_pct"}
    if (
        isinstance(rv_4h_pct, bool)
        or isinstance(dvol_pct, bool)
        or rv_4h_pct is None
        or dvol_pct is None
    ):
        return {**base, "status": "transient", "reason": "vol_regime_inputs_missing"}
    try:
        rv_val = float(rv_4h_pct)
        dv_val = float(dvol_pct)
    except (TypeError, ValueError):
        return {**base, "status": "transient", "reason": "vol_regime_inputs_invalid"}
    if not (math.isfinite(rv_val) and math.isfinite(dv_val)) or rv_val < 0.0 or dv_val <= 0.0:
        return {**base, "status": "transient", "reason": "vol_regime_inputs_non_finite_or_non_positive"}
    # Explicit 100x scale guard: BTC DVOL in % is always in [5, 500]; decimal 0.52 fails closed.
    if dv_val < DVOL_PCT_MIN_SANITY or dv_val > DVOL_PCT_MAX_SANITY:
        return {
            **base,
            "rv_4h_pct": round(rv_val, 4),
            "dvol_pct": round(dv_val, 4),
            "status": "transient",
            "reason": "dvol_scale_invalid_expected_pct",
        }
    if rv_val < RV_4H_PCT_MIN_POSITIVE_SANITY or rv_val > RV_4H_PCT_MAX_SANITY:
        return {
            **base,
            "rv_4h_pct": round(rv_val, 4),
            "dvol_pct": round(dv_val, 4),
            "status": "transient",
            "reason": "rv_4h_scale_invalid_expected_pct",
        }
    ratio = rv_val / dv_val
    ratio_r = round(ratio, 6)
    base.update({
        "rv_4h_pct": round(rv_val, 4),
        "dvol_pct": round(dv_val, 4),
        "rv_4h_dvol_ratio": ratio_r,
    })
    if ratio >= float(threshold):
        return {**base, "status": "blocked_vol_regime", "reason": "HAND_NOT_DEALT_VOL_REGIME"}
    return {**base, "status": "ok", "reason": None}


def capture_vol_regime_gate(
    client: Any,
    *,
    slot_ms: int,
    now_ms: int,
    threshold: float = DEFAULT_VOL_REGIME_RATIO_THRESHOLD,
    fallback_dvol_pct: float | None = None,
    fallback_dvol_ts_ms: int | None = None,
    max_dvol_staleness_ms: int = 900_000,
) -> dict[str, Any]:
    """Fetch slot-anchored 1m BTC-PERPETUAL RV_4h and BTC DVOL via Deribit Pool B and evaluate gate."""
    anchor_ms = _slot_minute_ms(slot_ms)
    base_fail = {
        "slot_ms": int(slot_ms),
        "checked_at_ms": int(now_ms),
        "threshold": float(threshold),
        "rv_4h_pct": None,
        "dvol_pct": None,
        "rv_4h_dvol_ratio": None,
        "rv_4h_unit": "pct",
        "dvol_unit": "pct",
        "rv_4h_window": None,
        "dvol_ts_ms": None,
        "dvol_source": None,
    }
    try:
        chart = client.get_tradingview_chart_data(
            instrument_name="BTC-PERPETUAL",
            resolution="1",
            start_timestamp=anchor_ms - (RV_4H_CLOSES_COUNT + 5) * RV_4H_BAR_MS,
            end_timestamp=anchor_ms,
        )
    except Exception as exc:
        return {**base_fail, "status": "transient", "reason": f"rv_4h_fetch_error:{type(exc).__name__}"}
    rv_4h_pct, rv_window, rv_err = compute_rv_4h_from_1m_chart(chart, slot_ms=slot_ms, now_ms=now_ms)
    if rv_err is not None or rv_4h_pct is None:
        return {**base_fail, "status": "transient", "reason": rv_err or "rv_4h_unavailable"}

    dvol_pct: float | None = None
    dvol_ts_ms: int | None = None
    dvol_source: str | None = None
    dvol_err: str | None = None
    try:
        dvol_raw = client.get_volatility_index_data(
            currency="BTC",
            start_timestamp=anchor_ms - max_dvol_staleness_ms,
            end_timestamp=anchor_ms,
            resolution="60",
        )
        dvol_pct, dvol_ts_ms, dvol_err = extract_dvol_pct_at_slot(
            dvol_raw, slot_ms=slot_ms, now_ms=now_ms, max_staleness_ms=max_dvol_staleness_ms
        )
        if dvol_pct is not None:
            dvol_source = "deribit_public/get_volatility_index_data"
    except Exception as exc:
        dvol_err = f"dvol_fetch_error:{type(exc).__name__}"

    if dvol_pct is None and fallback_dvol_pct is not None and fallback_dvol_ts_ms is not None:
        age = anchor_ms - int(fallback_dvol_ts_ms)
        if 0 <= age <= max_dvol_staleness_ms:
            dvol_pct = float(fallback_dvol_pct)
            dvol_ts_ms = int(fallback_dvol_ts_ms)
            dvol_source = "snapshots_jsonl_fallback"
            dvol_err = None

    if dvol_pct is None:
        return {
            **base_fail,
            "rv_4h_pct": rv_4h_pct,
            "rv_4h_window": rv_window,
            "status": "transient",
            "reason": dvol_err or "dvol_unavailable",
        }
    return evaluate_vol_regime_ratio(
        rv_4h_pct=rv_4h_pct,
        dvol_pct=dvol_pct,
        threshold=threshold,
        rv_4h_window=rv_window,
        dvol_ts_ms=dvol_ts_ms,
        dvol_source=dvol_source,
        slot_ms=slot_ms,
        checked_at_ms=now_ms,
    )

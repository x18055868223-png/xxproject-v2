"""Astra v2.0 local underwriting workbench.

This server-side layer keeps the v2.0 boundary deliberately narrow: it reads a
fresh producer-native SpaceGate fact, refreshes the current two read-only
Deribit vertical candidates, freezes deterministic underwriting snapshots, and
only runs a causal LLM review after an authenticated manual POST passes every
local gate.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from email.message import EmailMessage
import argparse
import gc
import gzip
import hashlib
import hmac
import inspect
import json
import mimetypes
import math
import os
from pathlib import Path
import re
import smtplib
import socket
import ssl
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import unquote, urlparse, parse_qs

if __package__:
    from . import astra_underwriting_discovery_v20 as discovery
    from . import astra_deribit_cooldown_v1 as deribit_cooldown
    from . import astra_underwriting_fact_context_v20 as fact_context
    from . import astra_underwriting_guidance_v20 as guidance
    from . import astra_decision_reduction_v1 as decision_reduction
    from . import astra_spatial_position_v1 as spatial_position
    from . import astra_cross_asset_v1 as cross_asset
    from . import astra_event_calendar_v1 as event_calendar
    from . import astra_expiry_gamma_v1 as expiry_gamma
    from . import astra_lock_levels_v1 as lock_levels
    from . import astra_decision_path_v1 as decision_path
    from . import astra_decision_path_store_v1 as decision_path_store
    from . import astra_decision_path_narrative_v1 as decision_path_narrative
    from . import astra_underwriting_public_quote_v20 as public_quote
    from . import astra_underwriting_review_v20 as review_core
    from . import astra_underwriting_store_v20 as store
    from . import astra_underwriting_v20 as underwriting_core
    from . import astra_data_engine_v23 as data_engine
    from . import astra_data_projection_v23 as data_projection
    from . import astra_map_sources_v24 as map_sources
    from . import astra_map_v24 as map_core
    from . import astra_map_projection_v24 as map_projection
    from . import astra_risk_qualification_v244 as risk_qualification
    from . import astra_evidence_qual_v1 as evidence_qual
    from . import astra_exec_contracts_v1 as exec_contracts
    from . import astra_candidate_asof_v1 as candidate_asof
    from . import astra_wpem_workbench_v1 as wpem_workbench
    from . import astra_thesis_ledger_v1 as thesis_ledger
    from . import astra_hold_review_v1 as hold_review
    from . import astra_wpem_product_review_v1 as wpem_review
    from . import astra_release_identity_v1 as release_core
    from . import astra_chain_audit_v1 as chain_audit
    from . import astra_locked_candidate_store_v1 as locked_store
    from . import astra_locked_candidate_compare_v1 as locked_compare
    from . import astra_workbench_reading_v1 as reading
    from . import astra_case_file_v1 as case_file_core
    from . import astra_session_clock_v1 as session_clock
    from . import astra_entry_warnings_v1 as entry_warnings
    from . import astra_candidate_readings_v1 as candidate_readings
    from . import astra_unsuitable_v1 as unsuitable
    from . import astra_path_stats_v1 as path_stats
    from . import astra_inquiry_view_v1 as inquiry_view
    try:
        from . import astra_player_tracking_v13 as player_tracking
    except ImportError:
        player_tracking = None
    try:   # optional: a missing research module must never stop the workbench
        from . import astra_research_archive_v1 as research_archive_core
        from . import astra_research_promotion_v1 as research_promotion
    except ImportError:
        research_archive_core = research_promotion = None
    from .astra_workbench_session_v1 import WorkbenchSessions
    from . import signal_llm_review
else:  # direct CLI execution from tools/
    import astra_underwriting_discovery_v20 as discovery
    import astra_deribit_cooldown_v1 as deribit_cooldown
    import astra_underwriting_fact_context_v20 as fact_context
    import astra_underwriting_guidance_v20 as guidance
    import astra_decision_reduction_v1 as decision_reduction
    import astra_spatial_position_v1 as spatial_position
    import astra_cross_asset_v1 as cross_asset
    import astra_event_calendar_v1 as event_calendar
    import astra_expiry_gamma_v1 as expiry_gamma
    import astra_lock_levels_v1 as lock_levels
    import astra_decision_path_v1 as decision_path
    import astra_decision_path_store_v1 as decision_path_store
    import astra_decision_path_narrative_v1 as decision_path_narrative
    import astra_underwriting_public_quote_v20 as public_quote
    import astra_underwriting_review_v20 as review_core
    import astra_underwriting_store_v20 as store
    import astra_underwriting_v20 as underwriting_core
    import astra_data_engine_v23 as data_engine
    import astra_data_projection_v23 as data_projection
    import astra_map_sources_v24 as map_sources
    import astra_map_v24 as map_core
    import astra_map_projection_v24 as map_projection
    import astra_risk_qualification_v244 as risk_qualification
    import astra_evidence_qual_v1 as evidence_qual
    import astra_exec_contracts_v1 as exec_contracts
    import astra_candidate_asof_v1 as candidate_asof
    import astra_wpem_workbench_v1 as wpem_workbench
    import astra_thesis_ledger_v1 as thesis_ledger
    import astra_hold_review_v1 as hold_review
    import astra_wpem_product_review_v1 as wpem_review
    import astra_release_identity_v1 as release_core
    import astra_chain_audit_v1 as chain_audit
    import astra_locked_candidate_store_v1 as locked_store
    import astra_locked_candidate_compare_v1 as locked_compare
    import astra_workbench_reading_v1 as reading
    import astra_case_file_v1 as case_file_core
    import astra_session_clock_v1 as session_clock
    import astra_entry_warnings_v1 as entry_warnings
    import astra_candidate_readings_v1 as candidate_readings
    import astra_unsuitable_v1 as unsuitable
    import astra_path_stats_v1 as path_stats
    import astra_inquiry_view_v1 as inquiry_view
    try:
        import astra_player_tracking_v13 as player_tracking
    except ImportError:
        player_tracking = None
    try:   # optional: a missing research module must never stop the workbench
        import astra_research_archive_v1 as research_archive_core
        import astra_research_promotion_v1 as research_promotion
    except ImportError:
        research_archive_core = research_promotion = None
    from astra_workbench_session_v1 import WorkbenchSessions
    import signal_llm_review

_LEGACY_V21_EXECUTION_ALLOWED = False


def _require_legacy_v21_allowed(entrypoint: str) -> None:
    if not _LEGACY_V21_EXECUTION_ALLOWED:
        raise WorkbenchError(410, "v22_legacy_path_retired", f"{entrypoint} is retired in V2.2")

SCHEMA = "astra_workbench@2.0.0"
STATE_SCHEMA = "astra_workbench_state@2.0.0"
TRANSITION_SCHEMA = "astra_workbench_space_gate_transition@2.0.0"
# Since 2026-10-13 the transition log follows the flip anchor's utility (information only);
# admission is net gamma and is tracked in memory with its own since.
ANCHOR_TRANSITION_SCHEMA = "astra_workbench_anchor_utility_transition@1.0.0"
ANCHOR_EFFECTIVE = "ANCHOR_EFFECTIVE"
ANCHOR_INEFFECTIVE = "ANCHOR_INEFFECTIVE"
DAILY_SNAPSHOT_SCHEMA = "astra_workbench_daily_snapshot@2.0.0"

SPACE_ELIGIBLE = "STRUCTURE_ELIGIBLE"
SPACE_BLOCKED = "STRUCTURE_BLOCKED"
REVIEW_COOLDOWN_MS = 600_000
# Load and memory control (2026-10-14, after an 11 h hang under a 1G cgroup limit).
SERIES_BASELINE_LIMIT = 4         # full t0 points kept for warm series metrics (~10 MB each)
VIEW_BODY_TTL_MS = 5_000          # page reads within this share one serialized body
VIEW_BODY_WAIT_S = 15.0           # a reader waits this long for the body being built, then 503
MAX_ACTIVE_REQUESTS = 24          # concurrent HTTP handlers; more get an immediate 503
REQUEST_SOCKET_TIMEOUT_S = 30     # a stalled client cannot pin a handler thread
MEMORY_EVENT_INTERVAL_MS = 900_000
HARD_PASSES_BEFORE_RESTART = 10   # ~5 min at hard level -> stop the watchdog ping -> restart
EMAIL_COOLDOWN_MS = 14_400_000
DEFAULT_DAILY_LIMIT = 15
DEFAULT_HTTP_TIMEOUT = 180
DEFAULT_MODEL = getattr(signal_llm_review, "DEFAULT_MODEL", "deepseek-reasoner")
_BJT_OFFSET_MS = 8 * 3_600_000
MANUAL_REVIEW_COOLDOWN_REASON = "manual_review_cooldown_active"
MANUAL_REVIEW_INFLIGHT_REASON = "manual_review_inflight"
MANUAL_REVIEW_BUDGET_EXHAUSTED_REASON = "manual_review_budget_exhausted"
_POST_ATOMIC_REASONS = {MANUAL_REVIEW_COOLDOWN_REASON, MANUAL_REVIEW_INFLIGHT_REASON}
REVIEW_PURPOSE = "review"
OBSERVATION_PURPOSE = "observation"
_REVIEW_PURPOSES = {REVIEW_PURPOSE, OBSERVATION_PURPOSE}


class UpstreamUnavailable(ValueError):
    """A data source has nothing current; `upstream` names the provider's own reason."""

    def __init__(self, message: str, *, upstream: str | None, last_success_ms: int | None):
        super().__init__(message)
        self.upstream = upstream
        self.last_success_ms = last_success_ms


def _upstream_code(exc: BaseException | None) -> str | None:
    """Classify upstream/local reason: maintenance / budget_yield / shared_cooldown / rate_limited / unavailable."""
    texts, seen = [], set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if getattr(exc, "is_budget_yield", False):
            return "deribit_budget_yield"
        texts.append(f"{getattr(exc, 'code', '')} {type(exc).__name__} {exc}")
        exc = exc.__cause__ or exc.__context__
    text = " ".join(texts)
    if "DERIBIT_MAINTENANCE" in text or "system_maintenance" in text:
        return "deribit_maintenance"
    if "DERIBIT_BUDGET_YIELD" in text or "deribit_budget_yield" in text or "quote paused (" in text:
        return "deribit_budget_yield"
    if "DERIBIT_SHARED_COOLDOWN" in text or "deribit shared cooldown active" in text:
        return "deribit_shared_cooldown"
    if "DERIBIT_HTTP_429" in text or "too_many_requests" in text or "10028" in text:
        return "deribit_rate_limited"
    if any(k in text for k in ("DERIBIT_HTTP_5", "URLError", "timed out", "TimeoutError", "ConnectionError")):
        return "deribit_unavailable"
    return None


DISCOVERY_CAPTURE_SCOPE = {
    "asset": "BTC",
    "target_hours": 24,
    "width_usd": 2000,
    "quantity_btc": 1,
    "delta_target": discovery.DEFAULT_SHORT_DELTA_TARGET_ABS,
    "delta_max": 0.5,
    "capture_contract": discovery.DEFAULT_CAPTURE_CONTRACT,
}


def _delta_target_matches(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool) or not isinstance(a, (int, float)) or not isinstance(b, (int, float)):
        return False
    fa, fb = float(a), float(b)
    return math.isfinite(fa) and math.isfinite(fb) and abs(fa - fb) <= 1e-6
_REAL_DISCOVERY_PUBLIC_GET = discovery._public_get
_REAL_QUOTE_PUBLIC_TRANSPORT = public_quote.public_transport
_DELTA_CACHE_PRODUCT = "deribit.btc.option.greeks_oi.v1"
_DELTA_CACHE_USAGE = "discovery_delta"
_DELTA_CACHE_TTL_MS = 330_000


def _build_last_valid_summary(item: Mapping[str, Any], *, discovered_at_ms: int | None) -> dict[str, Any] | None:
    snap = item.get("snapshot")
    if not isinstance(snap, Mapping):
        return None
    contract = snap.get("contract") or {}
    market = snap.get("market") or {}
    eco = snap.get("economics") or {}
    liab = snap.get("liability") or {}
    disc = item.get("discovery") or {}
    valid_at_ms = market.get("valuation_ts_ms")
    if not isinstance(valid_at_ms, int):
        return None
    spot_usd = market.get("reference_price_usd")
    short_strike = contract.get("short_strike_usd")
    side = item.get("side") or contract.get("side")
    short_outside_pct = None
    if isinstance(short_strike, (int, float)) and isinstance(spot_usd, (int, float)) and spot_usd > 0:
        short_outside_pct = ((spot_usd - short_strike) / spot_usd if side == "put" else (short_strike - spot_usd) / spot_usd) * 100.0
    be_list = liab.get("breakeven_usd") if isinstance(liab.get("breakeven_usd"), Sequence) else []
    be_usd = next((x for x in be_list if isinstance(x, (int, float)) and not isinstance(x, bool)), None)
    short_inst = str(contract.get("short_instrument") or "")
    expiry_token = short_inst.split("-")[1] if len(short_inst.split("-")) >= 2 else None
    return {
        "side": side,
        "candidate_id": snap.get("candidate_id"),
        "snapshot_id": snap.get("snapshot_id"),
        "short_instrument": contract.get("short_instrument"),
        "long_instrument": contract.get("long_instrument"),
        "short_strike_usd": short_strike,
        "long_strike_usd": contract.get("long_strike_usd"),
        "expiry_ms": contract.get("expiry_ms"),
        "expiry_token": expiry_token,
        "width_usd": contract.get("width_usd"),
        "quantity_btc": contract.get("quantity_btc"),
        "spot_usd": spot_usd,
        "breakeven_usd": be_usd,
        "short_outside_pct": short_outside_pct,
        "short_delta": disc.get("short_delta"),
        "short_delta_target_abs": disc.get("short_delta_target_abs"),
        "short_delta_observed_at_ms": disc.get("short_delta_observed_at_ms"),
        "valid_at_ms": valid_at_ms,
        "discovered_at_ms": discovered_at_ms if isinstance(discovered_at_ms, int) else valid_at_ms,
        "net_credit_after_fee_btc": eco.get("net_credit_after_fee_btc"),
        "is_historical_summary": True,
        "formal_evidence_eligible": False,
        "live_lock_eligible": False,
    }


def _annotate_historical_summary(prior: Mapping[str, Any] | None, reasons: Sequence[str], now_ms: int) -> dict[str, Any] | None:
    if not isinstance(prior, Mapping) or not isinstance(prior.get("valid_at_ms"), int):
        return None
    out = deepcopy(dict(prior))
    expiry_ms = out.get("expiry_ms")
    out["expired"] = bool(isinstance(expiry_ms, int) and now_ms >= expiry_ms)
    out["age_ms"] = max(0, int(now_ms) - int(out["valid_at_ms"]))
    out["current_failure_reasons"] = sorted({str(r) for r in (reasons or []) if r})
    out["is_historical_summary"] = True
    out["formal_evidence_eligible"] = False
    out["live_lock_eligible"] = False
    return out


def _dp_with_narrative(session: Mapping[str, Any]) -> dict[str, Any]:
    """A served Decision Path session: a deep copy whose start and now readings carry the
    narrative view (docs/opus/24). Computed on every serve and never persisted; a failure
    leaves the reading without it (the page then shows the table)."""
    out = deepcopy(dict(session))
    readings = out.get("readings")
    if isinstance(readings, dict):
        start = readings.get("start")
        for name in ("start", "now"):
            reading = readings.get(name)
            if isinstance(reading, dict):
                try:   # the now reading also says what changed since the start (`changes` per step)
                    reading["narrative"] = decision_path_narrative.narrate(reading, start if name == "now" else None)
                except Exception:   # the narrative is a view; it must never break serving the session
                    reading.pop("narrative", None)
    return out


class WorkbenchError(Exception):
    def __init__(self, status_code: int, code: str, message: str, *, detail: Any | None = None):
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = code
        self.detail = detail

    def as_payload(self) -> dict[str, Any]:
        payload = {"schema": SCHEMA, "status": "ERROR", "code": self.code, "message": str(self)}
        if self.detail is not None:
            payload["detail"] = self.detail
        return payload


def _now_ms() -> int:
    return int(time.time() * 1000)


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


_PRIVATE_REVIEW_DISPLAY_KEYS = {
    "raw_response",
    "raw_provider_response",
    "provider_raw",
    "provider_response",
    "provider_response_raw",
    "provider_raw_response",
    "provider_reasoning",
    "provider_reasoning_content",
    "raw_reasoning",
    "raw_reasoning_content",
    "reasoning_content",
}


def _strip_private_review_display(value: Any) -> Any:
    if isinstance(value, Mapping):
        out: dict[Any, Any] = {}
        for key, item in value.items():
            key_text = str(key).lower()
            if key_text in _PRIVATE_REVIEW_DISPLAY_KEYS:
                continue
            if key_text.endswith("_raw_response") or key_text.endswith("_reasoning_content"):
                continue
            out[key] = _strip_private_review_display(item)
        return out
    if isinstance(value, list):
        return [_strip_private_review_display(item) for item in value]
    return deepcopy(value)


def _write_json_atomic(path: str | Path, value: Mapping[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(_canonical(dict(value)) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: str | Path, default: Mapping[str, Any] | None = None) -> dict[str, Any]:
    path = Path(path)
    if not path.exists():
        return dict(default or {})
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return dict(default or {})
    return dict(value) if isinstance(value, dict) else dict(default or {})


FULL_RECEIPTS_KEPT = 6
DAILY_SNAPSHOT_ROTATE_BYTES = 64 * 1024 * 1024
DAILY_SNAPSHOT_KEEP_AFTER_ROTATE = 15
# 2026-10-17: 13 rows of ~5.8 MB stayed above 64 MB after each rotation, so every refresh
# of the snapshot hour archived the whole file again (~250 MB of archives a day).
DAILY_SNAPSHOT_KEEP_FRACTION = 0.75


def _compact_receipt(result: Mapping[str, Any]) -> dict[str, Any]:
    """Identity and outcome of an older receipt; its full body stays in review_state/."""
    review = result.get("review") if isinstance(result.get("review"), Mapping) else {}
    keep = ("schema", "status", "candidate_id", "snapshot_id", "side", "purpose", "idempotency_key",
            "llm_call_count", "reason", "execution_allowed", "production_attach_allowed")
    out = {key: result.get(key) for key in keep if key in result}
    if review:
        out["review"] = {key: review.get(key) for key in (
            "status", "applicability", "reviewed_snapshot_id", "candidate_id", "response_protocol",
            "requested_model", "response_model", "research_only") if key in review}
    out["compacted"] = True
    return out


def _slim_receipt(result: Any) -> Any:
    """The receipt as kept in workbench_state.json: WPEM replay blobs (composition_inputs,
    source_bindings; ~98% of a 7.7 MB receipt) are dropped. Nothing reads them back from the
    state: validation replays the in-memory package, display uses the public evidence, and the
    full proof stays in review_state/ and wpem_evidence/."""
    if not isinstance(result, Mapping):
        return deepcopy(result)
    out = deepcopy(dict(result))
    body = out.get("review") if isinstance(out.get("review"), Mapping) else None
    if isinstance(body, dict) and isinstance(body.get("wpem_evidence"), Mapping):
        body["wpem_evidence"] = wpem_workbench.public_evidence(body["wpem_evidence"])
    return out


def _receipt_has_blobs(result: Any) -> bool:
    body = result.get("review") if isinstance(result, Mapping) and isinstance(result.get("review"), Mapping) else {}
    evidence = body.get("wpem_evidence") if isinstance(body.get("wpem_evidence"), Mapping) else {}
    return "composition_inputs" in evidence or "source_bindings" in evidence


def _slim_review_state(review: dict[str, Any]) -> bool:
    """Drop replay blobs from every receipt kept in the state; True when anything changed."""
    changed = False
    if _receipt_has_blobs(review.get("last_result")):
        review["last_result"] = _slim_receipt(review["last_result"])
        changed = True
    for key, entry in list((review.get("idempotency") or {}).items()):
        if isinstance(entry, Mapping) and _receipt_has_blobs(entry.get("result")):
            review["idempotency"][key] = {**entry, "result": _slim_receipt(entry["result"])}
            changed = True
    return changed


def _compact_review_history(review: dict[str, Any]) -> None:
    """Keep full receipts for the newest few settled entries only."""
    _slim_review_state(review)
    idem = review.get("idempotency")
    if not isinstance(idem, dict):
        return
    settled = sorted((key for key, entry in idem.items()
                      if isinstance(entry, Mapping) and isinstance(entry.get("result"), Mapping)
                      and not entry["result"].get("compacted")),
                     key=lambda key: int((idem[key] or {}).get("updated_at_ms") or 0))
    for key in settled[:-FULL_RECEIPTS_KEPT]:
        idem[key] = {**idem[key], "result": _compact_receipt(idem[key]["result"])}


def _read_jsonl_tail(path: str | Path, limit: int) -> list[dict[str, Any]]:
    """The last `limit` JSON lines without parsing the rest of a large file."""
    path = Path(path)
    if limit <= 0 or not path.exists():
        return []
    lines: list[bytes] = []
    with path.open("rb") as handle:
        handle.seek(0, 2)
        position, remainder = handle.tell(), b""
        while position > 0 and len(lines) <= limit:
            step = min(1 << 20, position)
            position -= step
            handle.seek(position)
            chunk = handle.read(step) + remainder
            parts = chunk.split(b"\n")
            remainder = parts[0]
            lines = [line for line in parts[1:] if line.strip()] + lines
        if position == 0 and remainder.strip():
            lines = [remainder] + lines
    rows = []
    for line in lines[-limit:]:
        try:
            value = json.loads(line.decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


_MALLOC_TRIM: list[Any] = []


def _release_memory() -> None:
    """Collect cycles, then hand freed heap back to the OS (glibc keeps it otherwise)."""
    gc.collect()
    try:
        if not _MALLOC_TRIM:
            import ctypes
            import ctypes.util

            name = ctypes.util.find_library("c")
            _MALLOC_TRIM.append(getattr(ctypes.CDLL(name), "malloc_trim", None) if name else None)
        if _MALLOC_TRIM[0] is not None:
            _MALLOC_TRIM[0](0)
    except Exception:
        pass  # not glibc (Windows, musl, macOS): collection alone


def _append_jsonl(path: str | Path, row: Mapping[str, Any]) -> None:
    store.append_jsonl(path, [dict(row)])


def _read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    try:
        return store.read_jsonl(path)
    except ValueError:
        return []


def _bjt_day(ts_ms: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime((int(ts_ms) + _BJT_OFFSET_MS) / 1000))


def _bjt_hour(ts_ms: int) -> int:
    return int(time.strftime("%H", time.gmtime((int(ts_ms) + _BJT_OFFSET_MS) / 1000)))


def _iso_utc(ts_ms: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ts_ms) / 1000))


def _review_receipt_for_display(value: Any) -> Any:
    """Label historical success at read time, without rewriting its evidence."""
    if not isinstance(value, Mapping):
        return deepcopy(value)
    out = deepcopy(dict(value))
    body = out.get("review") if isinstance(out.get("review"), Mapping) else out
    if isinstance(body.get("wpem_evidence"), Mapping):
        body["wpem_evidence"] = wpem_workbench.public_evidence(body["wpem_evidence"])
    for key in ("decision_trace", "llm_explanation", "q1", "q2", "selection_origin"):
        if isinstance(body.get(key), Mapping):
            body[key] = wpem_workbench.public_evidence(body[key])
    if (out.get("status") in {"OK", "RESEARCH_OK", "attached"}
            and body.get("response_protocol") not in {
                review_core.RESPONSE_PROTOCOL,
                wpem_review.RESPONSE_PROTOCOL,
                wpem_review.ROUTING_RESPONSE_PROTOCOL,
                "evidence_points@2.6.4",
            }):
        out.update(status="stale_protocol_review", legacy_status=value.get("status"),
                   current_protocol_qualified=False,
                   expected_response_protocol=review_core.RESPONSE_PROTOCOL,
                   reason_cn="旧协议历史回执，未按当前有限目录复核；未自动重发。")
        if body is not out:
            out["review"] = _review_receipt_for_display(body)
    return _strip_private_review_display(out)


def _accepted_review_status(value: Mapping[str, Any]) -> bool:
    outer_status = value.get("status")
    if isinstance(value.get("review"), Mapping):
        return (outer_status in {"OK", "RESEARCH_OK", "attached"}
                and value["review"].get("status") in {"OK", "RESEARCH_OK"})
    return outer_status in {"OK", "RESEARCH_OK", "attached"}


def _review_body(value: Mapping[str, Any]) -> Mapping[str, Any]:
    return value.get("review") if isinstance(value.get("review"), Mapping) else value


def _review_identity(value: Mapping[str, Any]) -> dict[str, Any]:
    body = _review_body(value)
    validity = body.get("review_validity") if isinstance(body.get("review_validity"), Mapping) else {}
    return {
        "candidate_id": value.get("candidate_id") or body.get("candidate_id") or validity.get("candidate_id"),
        "snapshot_id": (value.get("snapshot_id") or body.get("reviewed_snapshot_id")
                        or body.get("snapshot_id") or validity.get("snapshot_id")),
    }


def _receipt_needs_full_proof(snapshot_id: str | None, receipt: Any) -> bool:
    return bool(snapshot_id and isinstance(receipt, Mapping)
                and _accepted_review_status(receipt)
                and _review_identity(receipt).get("snapshot_id") == snapshot_id)


def _first_int(*values: Any) -> int | None:
    for value in values:
        if isinstance(value, int):
            return value
    return None


def _reviewed_at_ms(value: Mapping[str, Any], fallback: Any = None) -> int | None:
    body = _review_body(value)
    return _first_int(
        value.get("reviewed_at_ms"),
        value.get("completed_at_ms"),
        value.get("recorded_ts_ms"),
        value.get("historical_completed_ts_ms"),
        body.get("reviewed_at_ms"),
        body.get("recorded_ts_ms"),
        fallback,
    )


def _receipt_id(value: Mapping[str, Any]) -> str | None:
    body = _review_body(value)
    for key in ("idempotency_key", "receipt_id", "review_hash", "event_id"):
        if value.get(key):
            return str(value[key])
        if body.get(key):
            return str(body[key])
    try:
        return _hash(value)[:24]
    except Exception:
        return None


def _display_binding(
    value: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    same_input: bool,
    reviewed_at_ms: int | None = None,
) -> dict[str, Any]:
    body = _review_body(value)
    snapshot = candidate.get("snapshot") if isinstance(candidate.get("snapshot"), Mapping) else {}
    validity = body.get("review_validity") if isinstance(body.get("review_validity"), Mapping) else {}
    trace = body.get("decision_trace") if isinstance(body.get("decision_trace"), Mapping) else {}
    trace_binding = trace.get("binding") if isinstance(trace.get("binding"), Mapping) else {}
    identity = _review_identity(value)
    binding = {
        "candidate_id": identity.get("candidate_id") or snapshot.get("candidate_id"),
        "snapshot_id": identity.get("snapshot_id") or snapshot.get("snapshot_id"),
        "evidence_input_hash": trace_binding.get("evidence_input_hash"),
        "frozen_at_ms": _first_int(
            value.get("frozen_at_ms"),
            body.get("frozen_at_ms"),
            validity.get("quote_timestamp_ms"),
            (snapshot.get("market") or {}).get("valuation_ts_ms"),
        ),
        "reviewed_at_ms": reviewed_at_ms if reviewed_at_ms is not None else _reviewed_at_ms(value),
        "receipt_id": _receipt_id(value),
        "same_input": bool(same_input),
    }
    for key in (
        "quote_hash",
        "risk_hash",
        "window_evidence_hash",
        "review_evidence_hash",
        "projection_hash",
        "review_input_version",
        "llm_protocol",
        "routing_schema",
        "routing_hash",
    ):
        if validity.get(key) is not None:
            binding[key] = deepcopy(validity[key])
    return binding


def _with_display_binding(
    value: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    same_input: bool,
    reviewed_at_ms: int | None = None,
) -> dict[str, Any]:
    display = _review_receipt_for_display(value)
    if not isinstance(display, Mapping):
        display = {}
    out = deepcopy(dict(display))
    binding = _display_binding(value, candidate, same_input=same_input, reviewed_at_ms=reviewed_at_ms)
    body = _review_body(value)
    for key in ("research_only", "production_attach_allowed", "execution_allowed"):
        if key not in out and key in body:
            out[key] = deepcopy(body[key])
    out["display_binding"] = binding
    if isinstance(out.get("review"), Mapping):
        nested = deepcopy(dict(out["review"]))
        nested["display_binding"] = deepcopy(binding)
        out["review"] = nested
    return out


def _review_has_display_explanation(value: Mapping[str, Any]) -> bool:
    body = _review_body(value)
    explanation = body.get("llm_explanation")
    if isinstance(explanation, Mapping):
        for key in ("q1", "q2"):
            item = explanation.get(key)
            if isinstance(item, Mapping) and (item.get("points") or item.get("text_cn")):
                return True
    for key in ("q1", "q2"):
        if isinstance(body.get(key), Mapping) and body[key]:
            return True
    return bool(body.get("summary_cn"))


def _decision_trace_evidence_input_hash(value: Mapping[str, Any]) -> str | None:
    body = _review_body(value)
    trace = body.get("decision_trace") if isinstance(body.get("decision_trace"), Mapping) else {}
    binding = trace.get("binding") if isinstance(trace.get("binding"), Mapping) else {}
    evidence_hash = binding.get("evidence_input_hash")
    return evidence_hash if isinstance(evidence_hash, str) and evidence_hash else None


def _current_review_display_binding(
    snapshot: Mapping[str, Any],
    wpem_package: Mapping[str, Any],
    body: Mapping[str, Any],
    *,
    model: str | None,
) -> dict[str, Any] | None:
    review_input = wpem_review.build_review_input(
        snapshot,
        wpem_package,
        research_only=body.get("research_only") is True,
        model=model,
    )
    evidence_input = review_input.get("evidence_input")
    if not isinstance(evidence_input, Mapping) or not evidence_input:
        return None
    expected = wpem_review.review_binding(snapshot, wpem_package, review_input, model=model)
    expected["evidence_input_hash"] = _hash(evidence_input)
    return expected


def _receipt_dedupe_key(value: Mapping[str, Any]) -> tuple[Any, ...]:
    body = _review_body(value)
    validity = body.get("review_validity") if isinstance(body.get("review_validity"), Mapping) else {}
    identity = _review_identity(value)
    return (
        value.get("status"),
        body.get("status"),
        identity.get("candidate_id"),
        identity.get("snapshot_id"),
        body.get("response_protocol"),
        body.get("packet_hash"),
        validity.get("projection_hash") or body.get("projection_hash"),
        validity.get("review_evidence_hash"),
        validity.get("window_evidence_hash"),
        _decision_trace_evidence_input_hash(value),
    )


def _candidate_data_asof_ms(candidate: Mapping[str, Any]) -> int | None:
    snapshot = candidate.get("snapshot") if isinstance(candidate.get("snapshot"), Mapping) else {}
    return _first_int((snapshot.get("market") or {}).get("valuation_ts_ms"))


def _history_receipt(entry: Mapping[str, Any]) -> tuple[Mapping[str, Any], int | None]:
    if isinstance(entry.get("result"), Mapping):
        # Shallow: only a top-level key is added here; display copies deeply later.
        receipt = dict(entry["result"])
        if entry.get("idempotency_key") and not receipt.get("idempotency_key"):
            receipt["idempotency_key"] = entry.get("idempotency_key")
        return receipt, _first_int(entry.get("updated_at_ms"))
    return entry, _reviewed_at_ms(entry)


def _safe_public_text(value: Any) -> Any:
    if not isinstance(value, str):
        return deepcopy(value)
    if re.search(r"[A-Za-z]:[\\/]", value):
        return None
    if value.startswith("\\\\"):
        return None
    if re.search(r"(^|[\s\"'=])/(home|srv|opt|var|tmp)(/|$)", value):
        return None
    return value


_PUBLIC_DROP = object()


def _scrub_public_value(value: Any, *, _usage_qualification: bool = False) -> Any:
    if isinstance(value, Mapping):
        out: dict[Any, Any] = {}
        for key, item in value.items():
            key_text = str(key).lower()
            key_norm = key_text.replace("-", "_")
            if key_text in _PRIVATE_REVIEW_DISPLAY_KEYS:
                continue
            if key_norm != "usage_qualification" and (
                    key_norm in ({"provider_usage", "headers", "x_api_key", "private_key"}
                                 if _usage_qualification else
                                 {"usage", "provider_usage", "headers", "x_api_key", "private_key"})
                    or any(part in key_norm for part in (
                        "api_key", "authorization", "password", "credential", "secret", "private_key"
                    ))):
                continue
            if key_text.endswith("_token") or key_text.endswith("_raw_response") or key_text.endswith("_reasoning_content"):
                continue
            scrubbed = _scrub_public_value(item, _usage_qualification=key_norm == "usage_qualification")
            if scrubbed is not _PUBLIC_DROP:
                out[key] = scrubbed
        return out
    if isinstance(value, list):
        return [
            item for item in (
                _scrub_public_value(item, _usage_qualification=_usage_qualification) for item in value
            )
            if item is not _PUBLIC_DROP
        ]
    if isinstance(value, str):
        safe = _safe_public_text(value)
        return _PUBLIC_DROP if safe is None else safe
    return deepcopy(value)


def _stable_receipt_id(value: Mapping[str, Any] | None) -> str | None:
    if not isinstance(value, Mapping):
        return None
    binding = value.get("display_binding") if isinstance(value.get("display_binding"), Mapping) else {}
    if binding.get("receipt_id"):
        return str(binding["receipt_id"])
    review = value.get("review") if isinstance(value.get("review"), Mapping) else {}
    nested = review.get("display_binding") if isinstance(review.get("display_binding"), Mapping) else {}
    if nested.get("receipt_id"):
        return str(nested["receipt_id"])
    return _receipt_id(value)


def _demotion_reason_cn(reason: Mapping[str, Any] | None) -> str | None:
    if not isinstance(reason, Mapping):
        return None
    code = str(reason.get("code") or "")
    messages = {
        "candidate_id_mismatch": "历史回执绑定的 candidate_id 与当前候选不同，只能折叠参考。",
        "snapshot_id_mismatch": "历史回执绑定的 snapshot_id 与当前快照不同，只能折叠参考。",
        "evidence_input_hash_mismatch": "历史回执的实际 LLM input hash 与当前冻结输入不同，只能折叠参考。",
        "quote_timestamp_not_current": "历史回执报价时间不覆盖当前读取时点，只能折叠参考。",
        "valid_until_expired": "历史回执已超过原记录有效窗口，只能折叠参考。",
        "model_mismatch": "历史回执使用的模型身份与当前配置不同，只能折叠参考。",
        "review_evidence_hash_mismatch": "历史回执的 WPEM evidence hash 与当前证据包不同，只能折叠参考。",
        "quote_hash_mismatch": "历史回执的报价 hash 与当前快照不同，只能折叠参考。",
        "risk_hash_mismatch": "历史回执的风险参考 hash 与当前快照不同，只能折叠参考。",
        "selector_exception": "当前审计重建遇到异常，回执不升级为当前解释；程序事实仍可阅读。",
    }
    return messages.get(code) or (f"历史回执未通过当前选择器检查：{code}。" if code else None)


def _first_demotion_reason(binding: Mapping[str, Any] | None) -> str | None:
    if not isinstance(binding, Mapping):
        return None
    reasons = binding.get("demotion_reasons")
    if isinstance(reasons, list) and reasons:
        return _demotion_reason_cn(reasons[0])
    return None


def _lineage_limitation(message_cn: str, *, error_type: str | None = None) -> dict[str, Any]:
    out = {
        "schema": "observation_lineage@1",
        "status": "LIMITED",
        "reason_cn": message_cn,
        "points": [],
        "evidence": [],
        "program_points": [],
        "source_records": [],
        "input_omissions": [],
        "hash_dictionary": [],
        "proof_limits": [message_cn],
    }
    if error_type:
        out["error_type"] = error_type
    return out


def _public_review_binding_metadata(
    value: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    same_input: bool,
    reviewed_at_ms: int | None = None,
    selector_diagnostics: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    body = _review_body(value)
    out = _display_binding(value, candidate, same_input=same_input, reviewed_at_ms=reviewed_at_ms)
    out["status"] = value.get("status")
    if body is not value:
        out["review_status"] = body.get("status")
    for key in ("response_protocol", "packet_hash", "projection_hash", "requested_model"):
        if body.get(key) is not None:
            out[key] = deepcopy(body[key])
    if isinstance(selector_diagnostics, Mapping):
        out["selector_status"] = selector_diagnostics.get("status")
        reasons = selector_diagnostics.get("demotion_reasons")
        if isinstance(reasons, list):
            out["demotion_reasons"] = deepcopy(reasons)
    return _strip_private_review_display(out)


def _analysis_identity(value: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    body = _review_body(value)
    validity = body.get("review_validity") if isinstance(body.get("review_validity"), Mapping) else {}
    trace = body.get("decision_trace") if isinstance(body.get("decision_trace"), Mapping) else {}
    binding = trace.get("binding") if isinstance(trace.get("binding"), Mapping) else {}
    identity = {
        "model": body.get("requested_model") or validity.get("model") or body.get("model"),
        "review_input_schema": binding.get("schema") or validity.get("review_input_version"),
        "response_protocol": body.get("response_protocol") or binding.get("response_protocol"),
        "prompt_hash": body.get("prompt_hash") or validity.get("prompt_hash"),
        "prompt_id": body.get("prompt_id") or validity.get("prompt_id"),
    }
    return identity if any(item is not None for item in identity.values()) else None


def _is_rejected_review_attempt(value: Mapping[str, Any]) -> bool:
    body = _review_body(value)
    statuses = {
        str(item).lower()
        for item in (value.get("status"), body.get("status"))
        if item is not None
    }
    if statuses & {"rejected", "failed", "error", "timeout", "malformed"}:
        return True
    return bool(value.get("reason_cn") or body.get("reason_cn")) and "not_attached" not in statuses


def _candidate_source_manifest(candidate: Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(candidate.get("source_manifest"), Mapping):
        return candidate["source_manifest"]
    snapshot = candidate.get("snapshot") if isinstance(candidate.get("snapshot"), Mapping) else {}
    identity = snapshot.get("data_identity") if isinstance(snapshot.get("data_identity"), Mapping) else {}
    manifest = identity.get("source_manifest") if isinstance(identity.get("source_manifest"), Mapping) else {}
    return manifest


def _public_source_record(
    record: Mapping[str, Any],
    *,
    candidate_id: Any = None,
    snapshot_id: Any = None,
) -> dict[str, Any] | None:
    identity = record.get("identity") if isinstance(record.get("identity"), Mapping) else {}
    version = record.get("version") if isinstance(record.get("version"), Mapping) else {}
    quality = record.get("quality") if isinstance(record.get("quality"), Mapping) else {}
    collector = record.get("collector") if isinstance(record.get("collector"), Mapping) else {}
    usage = record.get("usage_qualification") if isinstance(record.get("usage_qualification"), Mapping) else {}
    time_info = record.get("time") if isinstance(record.get("time"), Mapping) else {}
    content = record.get("content") if isinstance(record.get("content"), Mapping) else {}
    values = content.get("values") if isinstance(content.get("values"), Mapping) else {}
    content_hashes = {
        key: _safe_public_text(content.get(key))
        for key in ("content_hash", "hash", "sha256", "raw_response_sha256")
        if content.get(key)
    }
    if values.get("source_hash"):
        content_hashes["values.source_hash"] = _safe_public_text(values.get("source_hash"))
    out = {
        "lane": "current_snapshot_source_manifest",
        "candidate_id": candidate_id,
        "snapshot_id": snapshot_id,
        "record_id": _safe_public_text(record.get("record_id")),
        "product_id": _safe_public_text(identity.get("product_id")),
        "provider_id": _safe_public_text(identity.get("provider_id")),
        "source_ref": _safe_public_text(identity.get("source_ref")),
        "definition_version": _safe_public_text(identity.get("definition_version")),
        "market": _safe_public_text(identity.get("market")),
        "asset": _safe_public_text(identity.get("asset")),
        "currency": _safe_public_text(identity.get("currency")),
        "aggregation": _safe_public_text(identity.get("aggregation")),
        "unit": _safe_public_text(identity.get("unit")),
        "time": {
            "observation_start_ms": time_info.get("observation_start_ms"),
            "observation_end_ms": time_info.get("observation_end_ms"),
            "published_at_ms": time_info.get("published_at_ms"),
            "first_seen_at_ms": time_info.get("first_seen_at_ms"),
        },
        "hashes": {
            "source_revision": _safe_public_text(version.get("source_revision")),
            "payload_hash": _safe_public_text(version.get("payload_hash")),
            "normalized_version": _safe_public_text(version.get("normalized_version")),
            "normalizer_version": _safe_public_text(version.get("normalizer_version")),
            "content_hashes": {key: value for key, value in content_hashes.items() if value is not None},
        },
        "quality": {
            "data_state": quality.get("data_state"),
            "reason_codes": deepcopy(quality.get("reason_codes") or []),
            "rule_version": quality.get("rule_version"),
        },
        "collector": {
            "collector_id": _safe_public_text(collector.get("collector_id")),
            "provider_id": _safe_public_text(collector.get("provider_id")),
            "primary_collector": _safe_public_text(collector.get("primary_collector")),
            "accepted_as_current": collector.get("accepted_as_current"),
            "historical_import": collector.get("historical_import"),
        },
        "usage_qualification": {
            "usage": usage.get("usage"),
            "status": usage.get("status"),
            "can_use": usage.get("can_use"),
            "age_ms": usage.get("age_ms"),
            "ttl_ms": usage.get("ttl_ms"),
            "reason_codes": deepcopy(usage.get("reason_codes") or []),
            "qualified_at_ms": usage.get("qualified_at_ms"),
        },
        "source_to_input_mapping": {
            "status": "not_recorded",
            "reason_cn": "source manifest record does not store an exact source-record to clean-input-ref mapping.",
        },
    }
    if not out["record_id"]:
        return None
    return _strip_private_review_display(out)


def _source_ref_record_ids(source_refs: Any) -> list[str]:
    ids: list[str] = []
    for item in source_refs or []:
        if isinstance(item, str):
            ids.append(item)
        elif isinstance(item, Mapping) and isinstance(item.get("record_id"), str):
            ids.append(item["record_id"])
    return ids


def _apply_source_record_forward_maps(
    source_records: list[dict[str, Any]],
    evidence: Sequence[Mapping[str, Any]],
    *,
    enabled: bool,
) -> list[dict[str, Any]]:
    if not enabled:
        return source_records
    linked: dict[str, set[str]] = {}
    known = {record.get("record_id") for record in source_records if record.get("record_id")}
    for item in evidence:
        ref = item.get("ref")
        if not isinstance(ref, str):
            continue
        pointer = item.get("source_pointer") if isinstance(item.get("source_pointer"), Mapping) else {}
        # Some background sources live in the frozen trace, not the current
        # snapshot manifest. Reuse those retained pointers in the forward index.
        for source in pointer.get("source_refs") or []:
            if not isinstance(source, Mapping) or not source.get("record_id"):
                continue
            record_id = source["record_id"]
            if record_id not in known:
                record = {key: deepcopy(source[key]) for key in (
                    "record_id", "product_id", "schema", "content_hash", "time", "usage_qualification"
                ) if key in source}
                record.update(lane=item.get("lane"), candidate_id=pointer.get("trace_candidate_id"),
                              snapshot_id=pointer.get("trace_snapshot_id"),
                              note_cn="来源指针取自这次冻结输入的 Decision Trace，未补造来源原文。")
                source_records.append(_scrub_public_value(record))
                known.add(record_id)
        for record_id in _source_ref_record_ids(pointer.get("source_refs")):
            if record_id in known:
                linked.setdefault(record_id, set()).add(ref)
    for record in source_records:
        record_id = record.get("record_id")
        if record_id in linked:
            record["source_to_input_mapping"] = {
                "status": "exact_record_id_match",
                "method": "trace.source_refs.record_id equality",
                "input_refs": sorted(linked[record_id]),
                "reason_cn": "当前输入 trace.source_refs 中记录了完全相同的 source record_id。",
            }
    return source_records


def _lineage_source_records(candidate: Mapping[str, Any]) -> list[dict[str, Any]]:
    manifest = _candidate_source_manifest(candidate)
    snapshot = candidate.get("snapshot") if isinstance(candidate.get("snapshot"), Mapping) else {}
    records: list[dict[str, Any]] = []
    for record in manifest.get("source_records") or []:
        if isinstance(record, Mapping):
            public = _public_source_record(
                record,
                candidate_id=snapshot.get("candidate_id"),
                snapshot_id=snapshot.get("snapshot_id"),
            )
            if public is not None:
                records.append(public)
    return records


def _trace_for_lineage(value: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    body = _review_body(value)
    trace = body.get("decision_trace") if isinstance(body.get("decision_trace"), Mapping) else {}
    return trace


def _public_trace_evidence_item(
    item: Mapping[str, Any],
    *,
    lane: str,
    trace_binding: Mapping[str, Any],
    candidate_snapshot: Mapping[str, Any],
    receipt_id: str | None,
    referenced_by: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    lineage = item.get("lineage") if isinstance(item.get("lineage"), Mapping) else {}
    source_refs = lineage.get("source_refs") if isinstance(lineage.get("source_refs"), list) else []
    out: dict[str, Any] = {
        "lane": lane,
        "ref": item.get("ref"),
        "label_cn": item.get("label_cn"),
        "group": item.get("group"),
        "referenced": bool(referenced_by),
        "referenced_by": deepcopy(list(referenced_by)),
        "source_pointer": {
            "ref": lineage.get("ref") or item.get("ref"),
            "source_path": _safe_public_text(lineage.get("source_path")),
            "source_refs": _scrub_public_value(source_refs),
            "trace_candidate_id": trace_binding.get("candidate_id"),
            "trace_snapshot_id": trace_binding.get("snapshot_id"),
            "receipt_id": receipt_id,
            "lane": lane,
        },
    }
    if (trace_binding.get("candidate_id") == candidate_snapshot.get("candidate_id")
            and trace_binding.get("snapshot_id") == candidate_snapshot.get("snapshot_id")):
        canonical_paths = {
            "contract": "snapshot.contract",
            "quote": "snapshot.market",
            "fee": "snapshot.fee",
            "risk": "snapshot.risk",
        }
        path = canonical_paths.get(str(item.get("ref")))
        root_key = path.split(".", 1)[1] if path else None
        if path and root_key in candidate_snapshot:
            out["source_pointer"]["canonical_snapshot_pointer"] = {
                "status": "current_trace_snapshot_match",
                "source_path": path,
                "reason_cn": "该 trace 绑定的 candidate/snapshot 与当前候选一致，可回到当前 snapshot 对应字段。",
            }
    for key in ("qualification", "relations", "asof", "scope", "limitations", "shared_dependency"):
        if key in item:
            out[key] = _scrub_public_value(item[key])
    facts = item.get("facts")
    if isinstance(facts, Mapping):
        try:
            if len(_canonical(facts)) <= 900:
                out["facts"] = _scrub_public_value(facts)
            else:
                out["facts_included"] = False
                out["facts_omission_reason_cn"] = "原输入事实过长，保留 ref 与 source_pointer 供页面回到 decision_trace.input_evidence。"
        except Exception:
            out["facts_included"] = False
    return _scrub_public_value(out)


def _lineage_from_trace(
    trace: Mapping[str, Any],
    *,
    receipt_id: str | None,
    lane: str,
    candidate_snapshot: Mapping[str, Any],
    include_points: bool,
) -> dict[str, Any]:
    trace_binding = trace.get("binding") if isinstance(trace.get("binding"), Mapping) else {}
    referenced_by_ref: dict[str, list[dict[str, Any]]] = {}
    if include_points:
        for fallback_index, point in enumerate(trace.get("points") or []):
            if not isinstance(point, Mapping):
                continue
            index = point.get("index")
            array_index = index - 1 if isinstance(index, int) and index > 0 else fallback_index
            for ref in point.get("evidence_refs") or []:
                if isinstance(ref, str):
                    referenced_by_ref.setdefault(ref, []).append({
                        "receipt_id": receipt_id,
                        "question": point.get("question"),
                        "array_index": array_index,
                    })
    evidence = [
        _public_trace_evidence_item(
            item,
            lane=lane,
            trace_binding=trace_binding,
            candidate_snapshot=candidate_snapshot,
            receipt_id=receipt_id,
            referenced_by=referenced_by_ref.get(str(item.get("ref")), ()),
        )
        for item in trace.get("input_evidence") or []
        if isinstance(item, Mapping)
    ]
    points: list[dict[str, Any]] = []
    if include_points:
        for fallback_index, point in enumerate(trace.get("points") or []):
            if not isinstance(point, Mapping):
                continue
            index = point.get("index")
            array_index = index - 1 if isinstance(index, int) and index > 0 else fallback_index
            points.append({
                "receipt_id": receipt_id,
                "lane": lane,
                "question": point.get("question"),
                "array_index": array_index,
                "text_cn": point.get("text_cn"),
                "evidence_refs": deepcopy(point.get("evidence_refs") or []),
            })
    return {
        "points": _strip_private_review_display(points),
        "evidence": evidence,
        "input_omissions": _strip_private_review_display(trace.get("audit_only") or []),
    }


def _append_program_point(
    points: list[dict[str, Any]],
    *,
    question: str,
    field: str,
    text: Any,
    owner: str,
    source_paths: Sequence[str],
    refs: Sequence[str] = (),
) -> None:
    if isinstance(text, str) and text.strip():
        points.append({
            "question": question,
            "field": field,
            "text_cn": text,
            "owner": owner,
            "source_paths": list(source_paths),
            "refs": list(refs),
        })


def _program_lineage_points(candidate: Mapping[str, Any]) -> list[dict[str, Any]]:
    questions = candidate.get("current_questions") if isinstance(candidate.get("current_questions"), Mapping) else {}
    owner = str(questions.get("source_kind") or "deterministic_program_no_llm")
    q1 = questions.get("q1") if isinstance(questions.get("q1"), Mapping) else {}
    q2 = questions.get("q2") if isinstance(questions.get("q2"), Mapping) else {}
    summary = candidate.get("wpem_summary") if isinstance(candidate.get("wpem_summary"), Mapping) else {}
    points: list[dict[str, Any]] = []
    _append_program_point(points, question="q1", field="summary_cn", text=q1.get("summary_cn"), owner=owner,
                          source_paths=("current_questions.q1.summary_cn", "snapshot.contract",
                                        "snapshot.liability", "snapshot.market"))
    for idx, text in enumerate(q1.get("routing_observations_cn") or []):
        _append_program_point(points, question="q1", field=f"routing_observations_cn[{idx}]", text=text, owner=owner,
                              source_paths=("current_questions.q1.routing_observations_cn",
                                            "current_questions.q1.routing_evidence_ids"),
                              refs=q1.get("routing_evidence_ids") or ())
    _append_program_point(points, question="q1", field="window_attribution_cn", text=q1.get("window_attribution_cn") or summary.get("path_cn"),
                          owner=owner,
                          source_paths=("current_questions.q1.window_attribution_cn",
                                        "wpem_summary.path_cn",
                                        "wpem_evidence.same_candidate_window"))
    _append_program_point(points, question="q2", field="summary_cn", text=q2.get("summary_cn"), owner=owner,
                          source_paths=("current_questions.q2.summary_cn", "snapshot.economics", "snapshot.fee"))
    for idx, text in enumerate(q2.get("routing_observations_cn") or []):
        _append_program_point(points, question="q2", field=f"routing_observations_cn[{idx}]", text=text, owner=owner,
                              source_paths=("current_questions.q2.routing_observations_cn",
                                            "current_questions.q2.routing_evidence_ids"),
                              refs=q2.get("routing_evidence_ids") or ())
    _append_program_point(points, question="q2", field="window_tradeoff_cn", text=q2.get("window_tradeoff_cn") or summary.get("compensation_cn"),
                          owner=owner,
                          source_paths=("current_questions.q2.window_tradeoff_cn",
                                        "wpem_summary.compensation_cn",
                                        "wpem_evidence.same_candidate_window"))
    for idx, text in enumerate((q2.get("observable_changes_cn") or [])[:3]):
        _append_program_point(points, question="q2", field=f"observable_changes_cn[{idx}]", text=text, owner=owner,
                              source_paths=("current_questions.q2.observable_changes_cn",
                                            "wpem_evidence.same_candidate_window"))
    _append_program_point(points, question="q2", field="waiting_cost_cn", text=q2.get("waiting_cost_cn"), owner=owner,
                          source_paths=("current_questions.q2.waiting_cost_cn", "snapshot.market"))
    evidence = candidate.get("wpem_evidence") if isinstance(candidate.get("wpem_evidence"), Mapping) else {}
    account = evidence.get("quote_fee_deterministic_responsibility")
    if isinstance(account, Mapping) and account.get("c_minus_f_btc") is not None:
        _append_program_point(
            points,
            question="q2",
            field="quote_fee_deterministic_responsibility.c_minus_f_btc",
            text=f"扣持有至到期费用后的信用 c-f={account.get('c_minus_f_btc')} BTC",
            owner=owner,
            source_paths=("wpem_evidence.quote_fee_deterministic_responsibility",
                          "snapshot.economics", "snapshot.fee"),
            refs=("quote", "fee"),
        )
    return _strip_private_review_display(points)


def _fallback_identity(candidate: Mapping[str, Any]) -> dict[str, Any]:
    snapshot = candidate.get("snapshot") if isinstance(candidate.get("snapshot"), Mapping) else {}
    questions = candidate.get("current_questions") if isinstance(candidate.get("current_questions"), Mapping) else {}
    summary = candidate.get("wpem_summary") if isinstance(candidate.get("wpem_summary"), Mapping) else {}
    evidence = candidate.get("wpem_evidence") if isinstance(candidate.get("wpem_evidence"), Mapping) else {}
    return {
        "schema": "program_fallback_identity@1",
        "hash": _hash({"snapshot": snapshot, "current_questions": questions, "wpem_summary": summary,
                       "fee_remainder": evidence.get("quote_fee_deterministic_responsibility")}),
        "hash_kind": "sha256_canonical_json",
        "inputs": ["snapshot", "current_questions", "wpem_summary", "wpem_evidence.quote_fee_deterministic_responsibility"],
    }


def _hash_dictionary(
    candidate: Mapping[str, Any],
    *,
    source_records: Sequence[Mapping[str, Any]],
) -> list[dict[str, str]]:
    snapshot = candidate.get("snapshot") if isinstance(candidate.get("snapshot"), Mapping) else {}
    identity = snapshot.get("data_identity") if isinstance(snapshot.get("data_identity"), Mapping) else {}
    rows = [
        ("source_sha256", "canonical source bundle bytes or normalized source object",
         "data engine / snapshot builder", "snapshot lineage readers"),
        ("source_record.payload_hash", "one source manifest record payload",
         "data engine normalizer", "source record replay and source audit"),
        ("snapshot_id", "canonical underwriting snapshot",
         "underwriting snapshot builder", "review selector and UI candidate binding"),
        ("packet_hash", "WPEM packet canonical serialization",
         "WPEM packet/replay producer", "WPEM replay validator"),
        ("review_evidence_hash", "WPEM review evidence package",
         "WPEM review evidence builder", "review validity selector"),
        ("window_evidence_hash", "same-candidate WPEM window evidence",
         "WPEM window builder", "review validity selector"),
        ("projection_hash", "complete review input projection",
         "review input builder", "review validity selector"),
        ("evidence_input_hash", "actual clean evidence input sent to LLM",
         "Decision Trace builder", "review selector and lineage replay"),
        ("routing_hash", "information attribution/routing projection",
         "evidence routing builder", "review validity selector"),
        ("receipt_id", "existing review receipt or deterministic receipt hash",
         "review store/read projection", "consumer binding receipt"),
        ("fallback_identity.hash", "program fallback snapshot, current_questions, WPEM summary and fee remainder projection",
         "workbench read projection", "consumer binding receipt"),
    ]
    present_names = {"snapshot_id", "fallback_identity.hash"}
    if identity.get("source_sha256"):
        present_names.add("source_sha256")
    if any((row.get("hashes") or {}).get("payload_hash") for row in source_records):
        present_names.add("source_record.payload_hash")
    result = []
    for name, obj, producer, consumer in rows:
        if name not in present_names and name not in {
            "packet_hash", "review_evidence_hash", "window_evidence_hash", "projection_hash",
            "evidence_input_hash", "routing_hash", "receipt_id",
        }:
            continue
        result.append({
            "name": name,
            "object": obj,
            "producer": producer,
            "consumer": consumer,
            "same_kind_comparison_only": "true",
        })
    return result


def _lineage_proof_limits() -> list[str]:
    return [
        "本追溯是只读消费投影，不是上游市场门或新的交易许可。",
        "旧视图没有记录 consumed_at_ms；页面渲染、用户展开、阅读或交易动作都不能从这里推断。",
        "source_records 只公开来源清单元数据，不公开完整 provider 原文或私有回执。",
        "source_clock_status=NOT_RETAINED 表示原始来源观察时钟未被保留，只能按该缺口阅读。",
        "Decision Trace 的 produced_refs 只覆盖 clean evidence 或模型点，不代表 Data/WPEM 曾生成的全部上游事实。",
        "Displayed 只表示工作台 payload 可展示，不证明用户已经打开折叠区或采纳结论。",
    ]


def _build_observation_lineage(
    candidate: Mapping[str, Any],
    *,
    current_display: Mapping[str, Any] | None,
    historical_display: Mapping[str, Any] | None,
    rejected_binding: Mapping[str, Any] | None,
    rejected_receipt: Mapping[str, Any] | None,
) -> dict[str, Any]:
    snapshot = candidate.get("snapshot") if isinstance(candidate.get("snapshot"), Mapping) else {}
    selected: Mapping[str, Any] | None = None
    lane = "program_fallback"
    include_points = False
    if isinstance(current_display, Mapping):
        selected = current_display
        lane = "current_accepted"
        include_points = True
    elif isinstance(historical_display, Mapping):
        selected = historical_display
        lane = "historical_accepted"
        include_points = True
    elif isinstance(rejected_receipt, Mapping):
        selected = rejected_receipt
        lane = "rejected_input"
        include_points = False
    if isinstance(rejected_receipt, Mapping) and selected is rejected_receipt and isinstance(rejected_binding, Mapping):
        receipt_id = rejected_binding.get("receipt_id") if isinstance(rejected_binding.get("receipt_id"), str) else None
    else:
        receipt_id = _stable_receipt_id(selected)
    trace_lineage = _lineage_from_trace(
        _trace_for_lineage(selected),
        receipt_id=receipt_id,
        lane=lane,
        candidate_snapshot=snapshot,
        include_points=include_points,
    )
    source_records = _lineage_source_records(candidate)
    source_records = _apply_source_record_forward_maps(
        source_records,
        trace_lineage["evidence"],
        enabled=(lane == "current_accepted"),
    )
    return {
        "schema": "observation_lineage@1",
        "candidate_id": snapshot.get("candidate_id"),
        "snapshot_id": snapshot.get("snapshot_id"),
        "selected_trace_lane": lane,
        "points": trace_lineage["points"],
        "evidence": trace_lineage["evidence"],
        "program_points": _program_lineage_points(candidate),
        "source_records": source_records,
        "input_omissions": trace_lineage["input_omissions"],
        "hash_dictionary": _hash_dictionary(candidate, source_records=source_records),
        "display_semantics": {
            "produced": "facts or clean evidence created by upstream builders",
            "included": "facts present in the frozen actual input or public program fallback",
            "referenced": "accepted model points explicitly cited these refs",
            "displayed": "available in the generated workbench payload, not proof of user reading or action",
        },
        "proof_limits": _lineage_proof_limits(),
    }


def _build_consumer_binding_receipt(
    candidate: Mapping[str, Any],
    *,
    data_asof_ms: int | None,
    reason_cn: str,
    current_display: Mapping[str, Any] | None,
    historical_display: Mapping[str, Any] | None,
    rejected_binding: Mapping[str, Any] | None,
    rejected_receipt: Mapping[str, Any] | None,
) -> dict[str, Any]:
    snapshot = candidate.get("snapshot") if isinstance(candidate.get("snapshot"), Mapping) else {}
    questions = candidate.get("current_questions") if isinstance(candidate.get("current_questions"), Mapping) else {}
    current_binding = current_display.get("display_binding") if isinstance(current_display, Mapping) else None
    historical_binding = historical_display.get("display_binding") if isinstance(historical_display, Mapping) else None
    primary_source = "current_accepted" if isinstance(current_display, Mapping) else "program_fallback"
    primary_owner = "accepted_llm_review" if primary_source == "current_accepted" else str(
        questions.get("source_kind") or "deterministic_program_no_llm")
    analysis_receipt = current_display or historical_display or rejected_receipt
    consumed_review_id = _stable_receipt_id(current_display)
    historical_reason_cn = _first_demotion_reason(historical_binding)
    if isinstance(historical_display, Mapping) and not historical_reason_cn:
        historical_reason_cn = "最近 accepted 回执未通过当前选择器，只作历史折叠参考。"
    return {
        "schema": "consumer_binding_receipt@1",
        "candidate_id": snapshot.get("candidate_id"),
        "snapshot_id": snapshot.get("snapshot_id"),
        "data_asof_ms": data_asof_ms,
        "primary_source": primary_source,
        "primary_owner": primary_owner,
        "reason_cn": reason_cn,
        "consumed_review_id": consumed_review_id,
        "fallback_identity": _fallback_identity(candidate),
        "current_binding": _strip_private_review_display(current_binding) if isinstance(current_binding, Mapping) else None,
        "historical_binding": (_strip_private_review_display(historical_binding)
                               if isinstance(historical_binding, Mapping) else None),
        "rejected_binding": _strip_private_review_display(rejected_binding) if isinstance(rejected_binding, Mapping) else None,
        "historical_reason_cn": historical_reason_cn,
        "consumed_at_ms": None,
        "consumed_at_status": "not_recorded",
        "analysis_identity": _analysis_identity(analysis_receipt),
    }


def _strict_current_review_status(
    receipt: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    wpem_package: Mapping[str, Any] | None,
    model: str | None,
    now_ms: int | None,
    diagnostics: dict[str, Any] | None = None,
) -> str:
    reasons: list[dict[str, Any]] = []

    def stale(code: str, **detail: Any) -> str:
        item = {"code": code}
        item.update({key: value for key, value in detail.items() if value is not None})
        reason_cn = _demotion_reason_cn(item)
        if reason_cn:
            item["reason_cn"] = reason_cn
        reasons.append(item)
        if diagnostics is not None:
            diagnostics["status"] = "STALE"
            diagnostics["demotion_reasons"] = deepcopy(reasons)
        return "STALE"

    snapshot = candidate.get("snapshot") if isinstance(candidate.get("snapshot"), Mapping) else None
    if not isinstance(snapshot, Mapping) or not isinstance(wpem_package, Mapping):
        return stale("snapshot_or_wpem_package_missing")
    identity = _review_identity(receipt)
    if identity.get("candidate_id") != snapshot.get("candidate_id"):
        return stale("candidate_id_mismatch",
                     receipt_candidate_id=identity.get("candidate_id"),
                     current_candidate_id=snapshot.get("candidate_id"))
    if identity.get("snapshot_id") != snapshot.get("snapshot_id"):
        return stale("snapshot_id_mismatch",
                     receipt_snapshot_id=identity.get("snapshot_id"),
                     current_snapshot_id=snapshot.get("snapshot_id"))
    body = _review_body(receipt)
    if not _review_has_display_explanation(receipt):
        return stale("display_explanation_missing")
    binding = body.get("review_validity") if isinstance(body.get("review_validity"), Mapping) else {}
    expected_quote_hash = _hash(snapshot.get("market"))
    expected_risk_hash = _hash(snapshot.get("risk"))
    for key, expected in (
        ("candidate_id", snapshot.get("candidate_id")),
        ("snapshot_id", snapshot.get("snapshot_id")),
        ("review_evidence_hash", wpem_package.get("evidence_hash")),
        ("quote_hash", expected_quote_hash),
        ("risk_hash", expected_risk_hash),
    ):
        if binding.get(key) != expected:
            return stale(f"{key}_mismatch", actual=binding.get(key), expected=expected)
    if model is not None and (body.get("requested_model") or binding.get("model")) != model:
        return stale("model_mismatch", actual=body.get("requested_model") or binding.get("model"), expected=model)
    if now_ms is not None:
        quote_ms = binding.get("quote_timestamp_ms")
        if type(quote_ms) is not int or now_ms < quote_ms:
            return stale("quote_timestamp_not_current", quote_timestamp_ms=quote_ms, now_ms=now_ms)
        valid_until = binding.get("valid_until_ms")
        if type(valid_until) is not int or now_ms > valid_until:
            return stale("valid_until_expired", valid_until_ms=valid_until, now_ms=now_ms)
    try:
        frozen_hash = _decision_trace_evidence_input_hash(receipt)
        expected = _current_review_display_binding(snapshot, wpem_package, body, model=model)
        if not isinstance(expected, Mapping):
            return stale("expected_binding_unavailable")
        if not frozen_hash or frozen_hash != expected.get("evidence_input_hash"):
            return stale("evidence_input_hash_mismatch", actual=frozen_hash,
                         expected=expected.get("evidence_input_hash"))
        for key in ("candidate_id", "snapshot_id", "quote_hash", "risk_hash",
                    "window_evidence_hash", "review_evidence_hash",
                    "review_input_version", "projection_hash", "llm_protocol",
                    "routing_schema", "routing_hash", "quote_timestamp_ms"):
            if binding.get(key) != expected.get(key):
                return stale(f"{key}_mismatch", actual=binding.get(key), expected=expected.get(key))
        if diagnostics is not None:
            diagnostics["status"] = "CURRENT"
            diagnostics["demotion_reasons"] = []
        return "CURRENT"
    except Exception as exc:
        return stale("selector_exception", error_type=type(exc).__name__)


def review_display_for_candidate(
    candidate: Mapping[str, Any],
    manual_review_state: Mapping[str, Any] | None = None,
    *,
    wpem_package: Mapping[str, Any] | None = None,
    model: str | None = None,
    now_ms: int | None = None,
    accepted_history: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Select a read-only current/historical review display without changing review authority."""
    data_asof_ms = _candidate_data_asof_ms(candidate)
    snapshot = candidate.get("snapshot") if isinstance(candidate.get("snapshot"), Mapping) else {}
    candidate_id = snapshot.get("candidate_id")
    receipts: list[tuple[Mapping[str, Any], int | None]] = []
    attached = candidate.get("review")
    if isinstance(attached, Mapping):
        receipts.append((attached, _reviewed_at_ms(attached)))
    if isinstance(manual_review_state, Mapping):
        for key, timestamp_key in (("last_result", "last_completed_ts_ms"),
                                   ("previous_valid_result", "historical_completed_ts_ms")):
            receipt = manual_review_state.get(key)
            if isinstance(receipt, Mapping):
                receipts.append((receipt, _first_int(receipt.get(timestamp_key),
                                                     manual_review_state.get(timestamp_key),
                                                     manual_review_state.get("last_completed_ts_ms"))))
    for entry in accepted_history or ():
        if isinstance(entry, Mapping):
            receipts.append(_history_receipt(entry))

    current: list[tuple[int, dict[str, Any]]] = []
    historical: list[tuple[int, dict[str, Any]]] = []
    saw_failure = False
    rejected_candidates: list[tuple[int, Mapping[str, Any], dict[str, Any]]] = []
    seen_receipts: set[tuple[Any, ...]] = set()
    for receipt, reviewed_ms in receipts:
        if not isinstance(receipt, Mapping):
            continue
        dedupe_key = _receipt_dedupe_key(receipt)
        if dedupe_key in seen_receipts:
            continue
        seen_receipts.add(dedupe_key)
        identity = _review_identity(receipt)
        candidate_matches = (not candidate_id
                             or not identity.get("candidate_id")
                             or identity.get("candidate_id") == candidate_id)
        if not _accepted_review_status(receipt):
            if candidate_matches and _is_rejected_review_attempt(receipt):
                saw_failure = saw_failure or bool(receipt.get("status"))
                rejected_candidates.append((
                    reviewed_ms or 0,
                    receipt,
                    _public_review_binding_metadata(
                        receipt,
                        candidate,
                        same_input=False,
                        reviewed_at_ms=reviewed_ms,
                        selector_diagnostics={"status": "REJECTED", "demotion_reasons": [
                            {"code": "receipt_not_accepted"}
                        ]},
                    ),
                ))
            continue
        if candidate_id and identity.get("candidate_id") != candidate_id:
            continue
        diagnostics: dict[str, Any] = {}
        status = _strict_current_review_status(
            receipt, candidate, wpem_package=wpem_package, model=model, now_ms=now_ms,
            diagnostics=diagnostics)
        if status == "CURRENT":
            display = _with_display_binding(
                receipt, candidate, same_input=True, reviewed_at_ms=reviewed_ms)
            display["display_binding"] = _public_review_binding_metadata(
                receipt, candidate, same_input=True, reviewed_at_ms=reviewed_ms,
                selector_diagnostics=diagnostics)
            if isinstance(display.get("review"), Mapping):
                nested = deepcopy(dict(display["review"]))
                nested["display_binding"] = deepcopy(display["display_binding"])
                display["review"] = nested
            current.append((reviewed_ms or 0, display))
        else:
            display = _with_display_binding(
                receipt, candidate, same_input=False, reviewed_at_ms=reviewed_ms)
            display["display_binding"] = _public_review_binding_metadata(
                receipt, candidate, same_input=False, reviewed_at_ms=reviewed_ms,
                selector_diagnostics=diagnostics)
            if isinstance(display.get("review"), Mapping):
                nested = deepcopy(dict(display["review"]))
                nested["display_binding"] = deepcopy(display["display_binding"])
                display["review"] = nested
            historical.append((reviewed_ms or 0, display))

    current_display = max(current, key=lambda item: item[0])[1] if current else None
    historical_display = max(historical, key=lambda item: item[0])[1] if historical else None
    rejected_entry = max(rejected_candidates, key=lambda item: item[0]) if rejected_candidates else None
    rejected_receipt = rejected_entry[1] if rejected_entry else None
    rejected_binding = rejected_entry[2] if rejected_entry else None
    if current_display is not None:
        reason_cn = "当前 accepted 回执与候选、快照、报价、证据输入及来源版本严格一致。"
    elif historical_display is not None:
        reason_cn = "当前无合格模型综合解释；最近 accepted 回执仅作历史参考，不能回填当前。"
    elif saw_failure:
        reason_cn = "当前尝试未形成合格模型综合解释；失败正文不进入消费层，请阅读程序事实底座。"
    else:
        reason_cn = "当前无合格模型综合解释；请阅读程序事实底座。"
    try:
        consumer_binding_receipt = _build_consumer_binding_receipt(
            candidate,
            data_asof_ms=data_asof_ms,
            reason_cn=reason_cn,
            current_display=current_display,
            historical_display=historical_display,
            rejected_binding=rejected_binding,
            rejected_receipt=rejected_receipt,
        )
    except Exception as exc:
        consumer_binding_receipt = {
            "schema": "consumer_binding_receipt@1",
            "status": "LIMITED",
            "candidate_id": snapshot.get("candidate_id"),
            "snapshot_id": snapshot.get("snapshot_id"),
            "data_asof_ms": data_asof_ms,
            "primary_source": "current_accepted" if current_display is not None else "program_fallback",
            "reason_cn": reason_cn,
            "projection_limitations": [{
                "reason_cn": "消费回执投影生成失败；当前/历史选择结果保持原样，程序事实仍可阅读。",
                "error_type": type(exc).__name__,
            }],
            "consumed_at_ms": None,
            "consumed_at_status": "not_recorded",
        }
    try:
        observation_lineage = _build_observation_lineage(
            candidate,
            current_display=current_display,
            historical_display=historical_display,
            rejected_binding=rejected_binding,
            rejected_receipt=rejected_receipt,
        )
    except Exception as exc:
        observation_lineage = _lineage_limitation(
            "追溯投影生成失败；当前/历史选择结果保持原样，程序事实仍可阅读。",
            error_type=type(exc).__name__,
        )
        observation_lineage.update({
            "candidate_id": snapshot.get("candidate_id"),
            "snapshot_id": snapshot.get("snapshot_id"),
        })
    return {
        "current": current_display,
        "historical": historical_display,
        "reason_cn": reason_cn,
        "data_asof_ms": data_asof_ms,
        "consumer_binding_receipt": consumer_binding_receipt,
        "observation_lineage": observation_lineage,
    }



_BOOK_TOPS_CACHE_MAX = 32
_DELTA_MEM_CACHE_MAX = 512


def _slim_btc_map_for_display(raw_map: Mapping[str, Any]) -> dict[str, Any]:
    """Keep price-map display fields while dropping multi-MB source/freeze manifests."""
    return {
        k: deepcopy(v)
        for k, v in raw_map.items()
        if k not in {"source_manifest", "freeze_manifest", "btc_map_manifests"}
    }


def _extract_book_tops_from_point(point: Mapping[str, Any] | None) -> dict[str, Any] | None:
    market = (((point or {}).get("packet") or {}).get("raw_payload") or {}).get("market") or {}
    out: dict[str, Any] = {}
    for leg in ("short", "long"):
        book = market.get(f"{leg}_book") or {}
        if book:
            out[leg] = {"bid": book.get("best_bid_price"), "ask": book.get("best_ask_price")}
    return out or None


def _normalize_review_purpose(purpose: str | None) -> str:
    value = (purpose or REVIEW_PURPOSE).strip().lower()
    if value not in _REVIEW_PURPOSES:
        raise WorkbenchError(400, "bad_request", "purpose must be 'review' or 'observation'")
    return value


def _compact_review(review_annex: Mapping[str, Any] | None) -> dict[str, Any]:
    review_annex = review_annex if isinstance(review_annex, Mapping) else {}
    if review_annex.get("status") != "attached":
        return {"status": review_annex.get("status") or "not_attached",
                "reviewed_snapshot_id": review_annex.get("reviewed_snapshot_id")}
    review = review_annex.get("review") if isinstance(review_annex.get("review"), Mapping) else {}
    return _review_receipt_for_display({
        "status": "attached",
        "response_protocol": review.get("response_protocol"),
        "reviewed_snapshot_id": review_annex.get("reviewed_snapshot_id"),
        "review_hash": review_annex.get("review_hash"),
        "applicability": review.get("applicability"),
        "summary_cn": review.get("summary_cn"),
        "q1": deepcopy(review.get("q1") or {}),
        "q2": deepcopy(review.get("q2") or {}),
        "supports": deepcopy(review.get("supports") or []),
        "counters": deepcopy(review.get("counters") or []),
        "gaps_cn": deepcopy(review.get("gaps_cn") or []),
        "reassess_if_cn": deepcopy(review.get("reassess_if_cn") or []),
        "http_calls": review.get("http_calls"),
        "recorded_ts_ms": review_annex.get("recorded_ts_ms"),
        **{key: deepcopy(review[key]) for key in (
            "review_validity", "llm_explanation", "decision_trace", "selection_origin") if key in review},
    })


@dataclass
class WorkbenchConfig:
    snapshots_jsonl: Path
    state_dir: Path
    frontend_dir: Path | None = None
    server_token: str | None = None
    public_origin: str | None = None
    session_ttl_seconds: int = 43_200
    max_sessions: int = 32
    api_key: str | None = None
    shared_usage_ledger: Path | None = None
    model: str = DEFAULT_MODEL
    endpoint: str | None = None
    daily_http_limit: int = signal_llm_review.DEFAULT_DAILY_HTTP_LIMIT
    review_timeout_s: int = DEFAULT_HTTP_TIMEOUT
    refresh_interval_s: float = 30.0
    review_cooldown_ms: int = REVIEW_COOLDOWN_MS
    email_cooldown_ms: int = EMAIL_COOLDOWN_MS
    daily_snapshot_limit: int = DEFAULT_DAILY_LIMIT
    map_sources_enabled: bool = False
    map_source_config: dict[str, Any] | None = None
    map_source_mode: str = map_projection.SOURCE_MODE_COLLECTOR
    map_producer_current_path: Path | None = None
    map_producer_max_age_ms: int = map_projection.DEFAULT_PRODUCER_MAX_AGE_MS
    risk_model_path: Path | None = None
    risk_protocol_path: Path | None = None
    research_archive_enabled: bool = False
    shadow_dossier_root: Path | None = None
    shadow_service_token: str | None = None
    shadow_experiment: bool = False
    research_sample_interval_ms: int = candidate_asof.DEFAULT_INTERVAL_MS
    research_max_bytes: int = candidate_asof.DEFAULT_MAX_BYTES
    research_max_samples: int = candidate_asof.DEFAULT_MAX_SAMPLES
    wpem_enabled: bool = False
    # Off: each refresh composes WPEM from the current point only (no archive sample, no
    # history replay). The archive stays readable; the lock series is the time memory.
    wpem_history_replay: bool = False
    # WPEM on every refresh for both candidates (the old main-loop behaviour). Off: only the
    # contracts under active lock tracking get a package each refresh; a model review builds
    # its own on demand (2026-10-14: the main-loop output repeated Decision Path readings).
    wpem_main_loop: bool = False
    locked_sample_interval_ms: int = 60_000
    locked_max_active: int = 4
    locked_max_episodes: int = 64
    locked_max_bytes: int = 536_870_912
    locked_max_samples: int = 3000
    locked_compact_interval_ms: int = 10 * 60_000
    scheduled_review_hours_utc: tuple[int, ...] = (2, 14)
    scheduled_review_window_ms: int = 45 * 60_000
    chain_audit_enabled: bool = True
    chain_audit_interval_ms: int = 900_000
    chain_audit_retention_days: int = 30
    # BTC cross-asset reference (background card): Yahoo hourly bars after each US close.
    cross_asset_enabled: bool = False
    # This-expiry walls / pin and realized volatility (Deribit public), every 5 minutes.
    expiry_gamma_enabled: bool = False
    # Memory guard (RSS): above soft, drop caches and skip optional work; above hard, serve
    # only cached page bodies and refuse heavy reads with 503 until back under soft.
    memory_soft_mb: int = 1536
    memory_hard_mb: int = 2560
    exec_status_path: Path | None = None
    exec_stale_after_ms: int = 15_000

    @property
    def state_path(self) -> Path:
        return self.state_dir / "workbench_state.json"

    @property
    def btc_map_state_path(self) -> Path:
        # Map response state lives apart from workbench_state.json, so the 30 s refresh never
        # parses or rewrites the review history just to persist it.
        return self.state_dir / "btc_map_state.json"

    @property
    def ledger_path(self) -> Path:
        return self.state_dir / "underwriting.jsonl"

    @property
    def transitions_path(self) -> Path:
        return self.state_dir / "space_gate_transitions.jsonl"

    @property
    def daily_snapshots_path(self) -> Path:
        return self.state_dir / "daily_snapshots.jsonl"

    @property
    def review_state_dir(self) -> Path:
        return self.state_dir / "review_state"

    @property
    def usage_ledger_path(self) -> Path:
        if self.shared_usage_ledger is None:
            raise ValueError("shared LLM usage ledger must be configured")
        return self.shared_usage_ledger


class SmtpEmailSender:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        username: str | None,
        password: str | None,
        mail_from: str,
        mail_to: str,
        starttls: bool = True,
    ):
        self.host = host
        self.port = int(port)
        self.username = username
        self.password = password
        self.mail_from = mail_from
        self.mail_to = mail_to
        self.starttls = bool(starttls)

    def send(self, subject: str, body: str) -> dict[str, Any]:
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = self.mail_from
        message["To"] = self.mail_to
        message.set_content(body)
        with smtplib.SMTP(self.host, self.port, timeout=15) as client:
            if self.starttls:
                client.starttls(context=ssl.create_default_context())
            if self.username:
                client.login(self.username, self.password or "")
            client.send_message(message)
        return {"status": "sent", "transport": "smtp"}


class AstraWorkbench:
    def __init__(
        self,
        config: WorkbenchConfig,
        *,
        discovery_capture: Callable[..., Mapping[str, Any]] | None = None,
        quote_capture: Callable[..., Mapping[str, Any]] | None = None,
        risk_provider: Callable[[Mapping[str, Any], Mapping[str, Any], int], Mapping[str, Any] | None] | None = None,
        email_sender: Any | None = None,
        llm_transport: Callable[..., Any] | None = None,
        clock_ms: Callable[[], int] | None = None,
        map_source_capture: Callable[..., Any] | None = None,
    ):
        if config.shadow_dossier_root is not None and player_tracking is None:
            raise ValueError("shadow dossier integration modules required for configured archive")
        self.config = config
        self.discovery_capture = discovery_capture or self._default_discovery_capture
        self.quote_capture = quote_capture or self._default_quote_capture
        self.risk_provider = risk_provider
        self.research_archive = None
        self._research_feature_catalog = None
        self._research_feature_catalog_error = None
        self._research_setup_error = None
        self._research_pending_payloads = {}
        self._wpem_pending_payloads = {}
        self._wpem_packages = reading.CompressedPoints(max_items=8, max_bytes=48 * 1024 * 1024)
        self._wpem_display_packages = {}
        self._locked_payloads: dict[str, Any] = {}
        # per side: the last good capture of the shown contract, and the current run of quote gaps
        self._quote_holds: dict[str, dict[str, Any]] = {}
        self._quote_gap_runs: dict[str, dict[str, Any]] = {}
        self._held_snapshot_ids: set[str] = set()
        self._lockable_points = reading.CompressedPoints()
        self._book_tops_cache: dict[str, dict[str, Any] | None] = {}
        self._locked_detail_cache: dict[str, Any] = {}
        self._locked_detail_lock = threading.RLock()
        self.locked_candidates = locked_store.LockedCandidateStore(
            config.state_dir / "locked_candidates", max_active=config.locked_max_active,
            max_episodes=config.locked_max_episodes, max_bytes=config.locked_max_bytes,
            max_samples=config.locked_max_samples)
        self._locked_refresh_error: str | None = None
        self._last_valid_producer_engine: Any = None
        # Display-only continuity caches (observation surface only; never enter formal dealing/locking).
        self._display_last_good_candidates: dict[str, dict[str, Any]] = {}
        self._display_last_good_btc_map: tuple[int, dict[str, Any]] | None = None
        self._display_last_good_fact: tuple[int, dict[str, Any]] | None = None
        self._wpem_archive = candidate_asof.CandidateResearchArchive(
            config.state_dir / "wpem_evidence", interval_ms=config.research_sample_interval_ms,
            max_bytes=config.research_max_bytes, max_samples=config.research_max_samples) if config.wpem_enabled else None
        if config.research_archive_enabled:
            try:
                self.research_archive = candidate_asof.CandidateResearchArchive(
                    config.state_dir / "candidate_research", interval_ms=config.research_sample_interval_ms,
                    max_bytes=config.research_max_bytes, max_samples=config.research_max_samples)
            except Exception as exc:
                self._research_setup_error = type(exc).__name__
            if config.risk_model_path or config.risk_protocol_path:
                try:
                    if not config.risk_model_path or not config.risk_protocol_path:
                        raise ValueError("both risk asset paths are required")
                    if __package__:
                        from . import astra_candidate_features_v1 as candidate_features
                    else:
                        import astra_candidate_features_v1 as candidate_features
                    self._research_feature_catalog = candidate_features.export_feature_catalog(
                        config.risk_model_path, config.risk_protocol_path)
                except Exception as exc:
                    self._research_feature_catalog_error = type(exc).__name__
        self._risk_profile = None
        self._risk_asset_error = None
        if config.risk_model_path or config.risk_protocol_path:
            try:
                if not config.risk_model_path or not config.risk_protocol_path:
                    raise ValueError("both risk asset paths are required")
                self._risk_profile = risk_qualification.load_profile(config.risk_model_path, config.risk_protocol_path)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                self._risk_asset_error = type(exc).__name__
        self.email_sender = email_sender
        self.llm_transport = llm_transport
        self.clock_ms = clock_ms or _now_ms
        self.map_source_capture = map_source_capture
        self.ledger = store.UnderwritingLedger(config.ledger_path)
        self.chain_audit = (chain_audit.ChainAuditLog(
            config.state_dir / "chain_audit", interval_ms=config.chain_audit_interval_ms,
            retention_days=config.chain_audit_retention_days,
            prompt_versions={"review_prompt": wpem_review.EVIDENCE_SYNTHESIS_PROMPT_VERSION,
                             "review_protocol": wpem_review.EVIDENCE_POINTS_RESPONSE_PROTOCOL})
            if config.chain_audit_enabled else None)
        self._ledger_cache: tuple[Any, dict[str, Any]] | None = None
        self._state_cache: tuple[Any, dict[str, Any]] | None = None
        self._state_cache_lock = threading.Lock()
        # Retained lock points are immutable, so their compact metrics are cached by point id.
        self._series_cache: dict[str, dict[str, Any]] | None = None
        self._series_baselines: dict[str, Any] = {}
        self._daily_cache: tuple[Any, list[dict[str, Any]]] | None = None
        # Settlement of expired locks: exchange delivery price, fetched in the background only.
        self.delivery_price_fetch = public_quote.delivery_price
        self._settlement_attempts: dict[str, int] = {}
        self._series_lock = threading.Lock()
        self._ledger_cache_lock = threading.Lock()
        self._exec_file_cache_lock = threading.Lock()
        self._exec_settled_ledger_cache: tuple[Any, dict[str, Any]] | None = None
        self._exec_rejects_cache: tuple[Any, dict[str, dict[str, Any]]] | None = None
        self._exec_status_raw_cache: tuple[Any, dict[str, Any]] | None = None
        self._ai_mgmt_cache_lock = threading.Lock()
        self._ai_mgmt_cache: dict[tuple[str, str, str], tuple[Any, dict[str, Any] | None]] = {}
        self._locked_list_cache_lock = threading.Lock()
        self._locked_list_cache: tuple[Any, dict[str, Any]] | None = None
        self._last_gate_persisted: tuple[Any, Any, Any, int] | None = None
        self.data_engine = data_engine.DataEngine(config.state_dir / "data_engine")
        self.budget = (signal_llm_review.DailyHttpBudget(
            config.usage_ledger_path, limit=config.daily_http_limit)
            if config.shared_usage_ledger is not None else None)
        self._review_lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._view_lock = threading.Lock()
        self._current_view: dict[str, Any] | None = None
        self._last_refresh_error: dict[str, Any] | None = None
        self._background_stop = threading.Event()
        self._background_thread: threading.Thread | None = None
        # Lock sampling runs in its own thread so a slow full refresh cannot stretch it.
        # It never shares the refresh's payload buffers; WPEM package caches are mutated
        # under _wpem_lock; one sampling pass at a time under _locked_sample_lock.
        self._sampler_thread: threading.Thread | None = None
        self._sampler_running = False
        self._locked_sample_lock = threading.Lock()
        self._wpem_lock = threading.RLock()
        self._wpem_pinned: set[str] = set()
        self._sampler_marks: dict[str, int] = {}
        self._discovery_upstream: tuple[str, int] | None = None
        self._deribit_pacer = discovery.DeribitPacer(
            min_interval_s=1.05, priority_min_interval_s=0.08, max_per_second=2, burst_capacity=2.0
        )
        self._deribit_priority_local = threading.local()
        self._discovery_round_seq = 0
        self._delta_mem_cache_lock = threading.Lock()
        self._delta_mem_cache: dict[str, dict[str, Any]] = {}
        self._shadow_quote_slots: dict[str, dict[str, Any]] = {}
        self._shadow_key_locks: dict[str, threading.Lock] = {}
        self._prepare_deal_lock = threading.Lock()
        self._gate_since: tuple[str, int | None] | None = None  # (effective state, since ms)
        self._last_compaction: dict[str, Any] | None = None
        self._last_compaction_ms = 0
        self._map_state_lock = threading.RLock()
        self._map_state_cache: dict[str, Any] | None = None
        self._map_state_migrated = False
        # One serialized page body per view kind, shared by readers for VIEW_BODY_TTL_MS and
        # rebuilt by one reader at a time; _view_version moves on every refresh and action.
        self._body_lock = threading.Lock()        # guards version + cache only; never held while waiting
        self._body_build_lock = threading.Lock()  # one builder at a time; invalidators never take it
        self._body_cache: dict[str, tuple[int, int, bytes, bytes | None]] = {}
        self._view_version = 0
        self._hard_passes = 0
        self.rss_bytes: Callable[[], int | None] = _process_rss_bytes
        self._memory: dict[str, Any] = {"level": "ok", "rss_mb": None, "peak_mb": None}
        self._memory_event_ms = 0
        # Cross-asset reference: fetched in its own thread after each US close, never on a page read.
        self.cross_asset_get_json = cross_asset.default_get_json
        self._cross_asset_thread: threading.Thread | None = None
        self._cross_asset: dict[str, Any] | None = None
        try:
            loaded = json.loads((config.state_dir / "cross_asset.json").read_text(encoding="utf-8"))
            self._cross_asset = loaded if isinstance(loaded, dict) and loaded.get("schema") == cross_asset.SCHEMA else None
        except (OSError, ValueError):
            self._cross_asset = None
        # This-expiry walls, pin and RV: Deribit public data, own thread, never on a page read.
        self.expiry_gamma_get_json = cross_asset.default_get_json
        self._expiry_gamma_thread: threading.Thread | None = None
        self._expiry_gamma: dict[str, Any] | None = None
        try:
            loaded = json.loads((config.state_dir / "expiry_gamma.json").read_text(encoding="utf-8"))
            self._expiry_gamma = (loaded if isinstance(loaded, dict) and loaded.get("schema") == expiry_gamma.SCHEMA
                                  and isinstance(loaded.get("expiries", {}), dict) else None)
        except (OSError, ValueError):
            self._expiry_gamma = None
        # Decision Path verification sessions (docs/astra/DECISION_PATH_DESIGN_20261014.md).
        self.decision_paths = decision_path_store.DecisionPathStore(config.state_dir / "decision_path")
        self._dp_settle_attempts: dict[str, int] = {}
        self._dp_settle_first: dict[str, int] = {}
        self._reconcile_interrupted_review()
        self._reconcile_scheduled_reviews()
        self._compact_state_once()

    def _compact_state_once(self) -> None:
        """Shrink receipts written before compaction existed; a no-op once compact."""
        if not self.config.state_path.is_file():
            return
        review = self._read_state_cached().get("manual_review") or {}
        full = sum(1 for entry in (review.get("idempotency") or {}).values()
                   if isinstance(entry, Mapping) and isinstance(entry.get("result"), Mapping)
                   and not entry["result"].get("compacted"))
        heavy = _receipt_has_blobs(review.get("last_result")) or any(
            isinstance(entry, Mapping) and _receipt_has_blobs(entry.get("result"))
            for entry in (review.get("idempotency") or {}).values())
        if full > FULL_RECEIPTS_KEPT or heavy:
            self._locked_state_update(lambda state: _compact_review_history(state.setdefault("manual_review", {})))

    def _read_state_cached(self) -> dict[str, Any]:
        """Parse the state file once per version for read-only callers; writers parse fresh."""
        try:
            stat = self.config.state_path.stat()
            key: Any = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            key = None
        with self._state_cache_lock:
            if key is not None and self._state_cache is not None and self._state_cache[0] == key:
                return self._state_cache[1]
        state = self._load_state()
        if key is not None:
            with self._state_cache_lock:
                self._state_cache = (key, state)
        return state

    def _reconcile_interrupted_review(self) -> None:
        """On process start, expose a durable receipt without replaying an LLM call."""
        if not self.config.state_path.is_file():
            return
        prior = self._load_state().get("manual_review")
        if not isinstance(prior, Mapping):
            return
        if not isinstance(prior.get("inflight"), Mapping):
            return

        def update(state: dict[str, Any]) -> None:
            review = state.setdefault("manual_review", {})
            inflight = review.get("inflight")
            if not isinstance(inflight, Mapping):
                return
            key = str(inflight.get("idempotency_key") or "")
            candidate_id = str(inflight.get("candidate_id") or "")
            snapshot_id = str(inflight.get("snapshot_id") or "")
            purpose = str(inflight.get("purpose") or REVIEW_PURPOSE)
            research_only = purpose == OBSERVATION_PURPOSE
            state_root = review_core._review_state_root(self.config.review_state_dir, research_only)
            if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", candidate_id):
                path = (review_core._review_state_path(state_root, candidate_id, snapshot_id)
                        if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", snapshot_id)
                        else state_root / ("candidate-" + candidate_id + ".json"))
                persisted = _read_json(path)
            else:
                persisted = {}
            settled = persisted.get("result") if persisted.get("settled") and isinstance(persisted.get("result"), Mapping) else None
            result = {
                "schema": SCHEMA,
                "status": (settled.get("status") if settled else "interrupted_no_automatic_recall"),
                "candidate_id": candidate_id,
                "snapshot_id": persisted.get("snapshot_id") or snapshot_id or None,
                "side": inflight.get("side"),
                "purpose": purpose,
                "idempotency_key": key,
                "review": deepcopy(dict(settled)) if settled else None,
                "llm_call_count": len(persisted.get("attempts") or []),
            }
            review["inflight"] = None
            review["last_completed_ts_ms"] = self.clock_ms()
            review["last_result"] = _slim_receipt(result)
            if key:
                review.setdefault("idempotency", {})[key] = {
                    "status": "settled", "result": _slim_receipt(result), "updated_at_ms": self.clock_ms()}

        self._locked_state_update(update)

    def _default_discovery_capture(self, *, now_ms: int) -> Mapping[str, Any]:
        scope = dict(DISCOVERY_CAPTURE_SCOPE)
        cooldown = self.data_engine.provider_cooldown("deribit", now_ms=now_ms)
        if cooldown is None:
            shared_cd = deribit_cooldown.read_cooldown(now_ms=now_ms, lane="background")
            if shared_cd is not None:
                cooldown = {
                    "until_ms": shared_cd["cooldown_until_ms"],
                    "reason": shared_cd.get("reason") or "DERIBIT_HTTP_429",
                }
        if cooldown is not None:
            reason = str(cooldown.get("reason") or "")
            if reason == "DERIBIT_MAINTENANCE":
                raise self._discovery_unavailable(
                    discovery.DeribitPublicError("DERIBIT_MAINTENANCE", "deribit maintenance cooldown active", status=503),
                    None, now_ms, scope,
                )
            if reason == "DERIBIT_HTTP_429":
                existing = self.data_engine.read(data_projection.DISCOVERY, now_ms=now_ms, usage="health", scope=scope)
                kept = self._usable_partial_discovery(existing, now_ms, code="PROVIDER_COOLDOWN_ACTIVE",
                                                      next_retry_at_ms=cooldown.get("until_ms"))
                if kept is not None:
                    return kept
                raise self._discovery_unavailable(
                    discovery.DeribitPublicError("DERIBIT_HTTP_429", "deribit rate limit cooldown active", status=429),
                    existing, now_ms, scope,
                )

        last_transport_error: dict[str, Exception | None] = {"exc": None}

        def transport(base, path, params, timeout):
            if path == "/public/get_order_book":
                # Charge the wire request on order_book.v1 and avoid slow per-leg
                # DataEngine JSON rewrites; _with_public_greeks handles pacing/retry.
                self.data_engine.reserve_request("deribit.btc.option.order_book.v1", now_ms=self.clock_ms(), count=1)
                if discovery._public_get is _REAL_DISCOVERY_PUBLIC_GET:
                    try:
                        deribit_cooldown.reserve_slot(
                            min_interval_s=1.05,
                            priority="background",
                            bucket="book_ticker",
                        )
                    except deribit_cooldown.DeribitBudgetYieldError as exc_y:
                        exc_by = discovery.DeribitPublicError(
                            "DERIBIT_BUDGET_YIELD",
                            f"deribit_budget_yield ({exc_y.wait_ms}ms)",
                            retry_after_ms=exc_y.wait_ms,
                        )
                        exc_by.is_budget_yield = True  # type: ignore[attr-defined]
                        last_transport_error["exc"] = exc_by
                        raise exc_by from exc_y
                try:
                    body = discovery._public_get(base, path, params, timeout)
                except discovery.DeribitPublicError as exc:
                    if exc.is_maintenance:
                        now_cd = self.clock_ms()
                        self.data_engine.set_provider_cooldown(
                            "deribit", until_ms=now_cd + 30_000, reason="DERIBIT_MAINTENANCE", now_ms=now_cd,
                        )
                    elif exc.is_rate_limit:
                        now_cd = self.clock_ms()
                        wait_ms = exc.retry_after_ms if isinstance(exc.retry_after_ms, int) and exc.retry_after_ms > 0 else 10_000
                        self.data_engine.set_provider_cooldown(
                            "deribit", until_ms=now_cd + wait_ms, reason="DERIBIT_HTTP_429", now_ms=now_cd,
                        )
                        deribit_cooldown.record_cooldown(
                            cooldown_until_ms=now_cd + wait_ms,
                            source="astra_workbench_discovery",
                            reason="DERIBIT_HTTP_429",
                            now_ms=now_cd,
                            lane="background",
                        )
                    raise
                received = self.clock_ms()
                result = body["result"]
                observed = result.get("timestamp") if isinstance(result, Mapping) else received
                return {
                    "result": deepcopy(result),
                    "data_engine_receipt": {"retrieved_at_ms": received, "observation_end_ms": observed},
                }

            product = {"/public/get_index_price": "deribit.btc.index.v1",
                       "/public/get_instruments": "deribit.btc.option.universe.v1"}[path]
            item_scope = {**params, "permission": "public_read_only"}
            last_inner_exc: dict[str, Exception | None] = {"exc": None}

            def acquire():
                if discovery._public_get is _REAL_DISCOVERY_PUBLIC_GET:
                    shared_cd_ms = deribit_cooldown.remaining_ms(now_ms=self.clock_ms(), lane="background")
                    if shared_cd_ms > 0:
                        exc_cd = discovery.DeribitPublicError("DERIBIT_SHARED_COOLDOWN", f"deribit shared cooldown active ({shared_cd_ms}ms)", retry_after_ms=shared_cd_ms)
                        last_inner_exc["exc"] = exc_cd
                        last_transport_error["exc"] = exc_cd
                        raise exc_cd
                    try:
                        deribit_cooldown.reserve_slot(
                            min_interval_s=0.10,
                            priority="background",
                            bucket="general",
                        )
                    except deribit_cooldown.DeribitBudgetYieldError as exc_y:
                        exc_by = discovery.DeribitPublicError("DERIBIT_BUDGET_YIELD", f"deribit_budget_yield ({exc_y.wait_ms}ms)", retry_after_ms=exc_y.wait_ms)
                        exc_by.is_budget_yield = True  # type: ignore[attr-defined]
                        last_inner_exc["exc"] = exc_by
                        last_transport_error["exc"] = exc_by
                        raise exc_by from exc_y
                try:
                    body = discovery._public_get(base, path, params, timeout)
                except discovery.DeribitPublicError as exc:
                    if exc.is_rate_limit:
                        now_cd = self.clock_ms()
                        wait_ms = exc.retry_after_ms if isinstance(exc.retry_after_ms, int) and exc.retry_after_ms > 0 else 10_000
                        self.data_engine.set_provider_cooldown("deribit", until_ms=now_cd + wait_ms, reason="DERIBIT_HTTP_429", now_ms=now_cd)
                        deribit_cooldown.record_cooldown(cooldown_until_ms=now_cd + wait_ms, source="astra_workbench_discovery", reason="DERIBIT_HTTP_429", now_ms=now_cd, lane="background")
                    last_inner_exc["exc"] = exc
                    last_transport_error["exc"] = exc
                    raise
                except Exception:
                    # One paced retry for a transient network error inside the loader.
                    try:
                        if discovery._public_get is _REAL_DISCOVERY_PUBLIC_GET:
                            deribit_cooldown.reserve_slot(
                                min_interval_s=0.10,
                                priority="background",
                                bucket="general",
                                max_wait_s=5.0,
                            )
                        body = discovery._public_get(base, path, params, timeout)
                    except Exception as exc2:
                        last_inner_exc["exc"] = exc2
                        last_transport_error["exc"] = exc2
                        raise
                received = self.clock_ms()
                values = body["result"]
                return {"values": {"result": values}, "observation_end_ms": received,
                        "retrieved_at_ms": received, "ingested_at_ms": received}

            try:
                record = self.data_engine.fetch(product, acquire, now_ms=self.clock_ms(), scope=item_scope)
            except Exception as exc:
                if last_inner_exc["exc"] is not None:
                    raise last_inner_exc["exc"] from exc
                raise
            qualified = self.data_engine.read(product, now_ms=self.clock_ms(), usage="fetch", scope=item_scope)
            if not qualified.get("usage_decision", {}).get("can_use"):
                if last_inner_exc["exc"] is not None:
                    raise last_inner_exc["exc"]
                code = (record.get("fetch_decision") or {}).get("error_code")
                raise ValueError("discovery input unavailable for current use" + (f" ({code})" if code else ""))
            return {"result": deepcopy(record["content"]["values"]["result"]),
                    "data_engine_receipt": {"record_id": record["record_id"],
                                            "retrieved_at_ms": record["time"]["retrieved_at_ms"],
                                            "observation_end_ms": record["time"]["observation_end_ms"]}}

        failure: dict[str, Exception] = {}

        def _delta_cache_get(name: str) -> Mapping[str, Any] | None:
            now_chk = self.clock_ms()
            with self._delta_mem_cache_lock:
                mem = self._delta_mem_cache.get(name)
                mem_copy = deepcopy(dict(mem)) if isinstance(mem, Mapping) else None
            if mem_copy is not None:
                obs = mem_copy.get("delta_observed_at_ms")
                rec = mem_copy.get("delta_book_received_ms")
                if isinstance(obs, int) and isinstance(rec, int) and 0 <= now_chk - obs <= _DELTA_CACHE_TTL_MS and 0 <= now_chk - rec <= _DELTA_CACHE_TTL_MS:
                    return mem_copy
            rec_obj = self.data_engine.read(
                _DELTA_CACHE_PRODUCT, now_ms=now_chk, usage=_DELTA_CACHE_USAGE,
                scope={"instrument_name": name, "permission": "public_read_only"},
            )
            if (rec_obj.get("usage_decision") or {}).get("can_use"):
                vals = (rec_obj.get("content") or {}).get("values") or {}
                if isinstance(vals, Mapping):
                    self._put_delta_mem_cache(name, deepcopy(dict(vals)))
                    return deepcopy(dict(vals))
            return None

        def _choose_start_side() -> str:
            prior = self.data_engine.read(data_projection.DISCOVERY, now_ms=now_ms, usage="health", scope=scope)
            vals = ((prior.get("content") or {}).get("values") or {}) if isinstance(prior, Mapping) else {}
            cands = vals.get("candidates") if isinstance(vals, Mapping) else {}
            if isinstance(cands, Mapping):
                p_cand = cands.get("put") or {}
                c_cand = cands.get("call") or {}
                p_ok = p_cand.get("status") == "candidate"
                c_ok = c_cand.get("status") == "candidate"
                if p_ok and not c_ok:
                    surv_obs = p_cand.get("short_delta_observed_at_ms")
                    if isinstance(surv_obs, int) and (now_ms - surv_obs) <= _DELTA_CACHE_TTL_MS:
                        return "call"
                if c_ok and not p_ok:
                    surv_obs = c_cand.get("short_delta_observed_at_ms")
                    if isinstance(surv_obs, int) and (now_ms - surv_obs) <= _DELTA_CACHE_TTL_MS:
                        return "put"
            seq = self._discovery_round_seq
            self._discovery_round_seq += 1
            return "put" if (seq % 2 == 0) else "call"

        def loader():
            pending_deltas: dict[str, dict[str, Any]] = {}

            def _delta_cache_put(name: str, entry: Mapping[str, Any]) -> None:
                copy_entry = deepcopy(dict(entry))
                pending_deltas[name] = copy_entry
                self._put_delta_mem_cache(name, copy_entry)

            live_http = (discovery._public_get is _REAL_DISCOVERY_PUBLIC_GET) or getattr(self, "_force_discovery_pacing", False)
            active_pacer = (
                self._deribit_pacer
                if live_http
                else discovery.DeribitPacer(min_interval_s=0.0, priority_min_interval_s=0.0,
                                          max_per_second=100, sleep=lambda _: None)
            )
            start_side = _choose_start_side()
            try:
                values = discovery.capture_public_deribit_discovery(
                    captured_ts_ms=now_ms,
                    transport=transport,
                    pacer=active_pacer,
                    retry_delay_s=0.25 if live_http else 0.0,
                    delta_cache_get=_delta_cache_get,
                    delta_cache_put=_delta_cache_put,
                    start_side=start_side,
                )
            except Exception as exc:
                failure["error"] = exc
                raise

            if pending_deltas:
                batch_items = []
                for inst_name, entry in pending_deltas.items():
                    obs_ms = entry.get("delta_observed_at_ms")
                    rec_ms = entry.get("delta_book_received_ms")
                    if not isinstance(obs_ms, int) or not isinstance(rec_ms, int):
                        continue
                    batch_items.append({
                        "product_id": _DELTA_CACHE_PRODUCT,
                        "values": entry,
                        "observation_end_ms": obs_ms,
                        "retrieved_at_ms": rec_ms,
                        "ingested_at_ms": max(rec_ms, obs_ms),
                        "scope": {"instrument_name": inst_name, "permission": "public_read_only"},
                        "data_state": "OK",
                    })
                if batch_items:
                    try:
                        self.data_engine.ingest_batch(batch_items)
                    except Exception:
                        pass

            capture_state = values.get("capture_state") or "COMPLETE"
            upstream_status = values.get("upstream_status")
            if capture_state == "MAINTENANCE" or upstream_status == "deribit_maintenance":
                err = discovery.DeribitPublicError("DERIBIT_MAINTENANCE", "system_maintenance", status=503)
                failure["error"] = err
                raise err

            captured = values["captured_ts_ms"]
            if capture_state == "INCOMPLETE" and upstream_status == "deribit_rate_limited":
                retry_ms = (values.get("data_identity") or {}).get("retry_after_ms")
                now_cd = self.clock_ms()
                wait_ms = retry_ms if isinstance(retry_ms, int) and retry_ms > 0 else 10_000
                deribit_cooldown.record_cooldown(
                    cooldown_until_ms=now_cd + wait_ms,
                    source="astra_workbench_discovery",
                    reason="DERIBIT_HTTP_429",
                    now_ms=now_cd,
                    lane="background",
                )
                err = discovery.DeribitPublicError(
                    "DERIBIT_HTTP_429", "too_many_requests (discovery incomplete)",
                    status=429, retry_after_ms=retry_ms, error_code=10028,
                )
                failure["error"] = err
                raise err

            if capture_state == "COMPLETE":
                return {"values": values, "observation_end_ms": captured,
                        "retrieved_at_ms": captured, "ingested_at_ms": captured,
                        "data_state": "OK", "reason_codes": []}

            retry_ms = (values.get("data_identity") or {}).get("retry_after_ms") or (
                10_000 if upstream_status == "deribit_rate_limited" else 15_000
            )
            return {"values": values, "observation_end_ms": captured,
                    "retrieved_at_ms": captured, "ingested_at_ms": captured,
                    "data_state": "PARTIAL",
                    "reason_codes": list(values.get("gap_reasons") or [str(capture_state).lower()]),
                    "retry_after_ms": int(retry_ms)}

        try:
            record = self.data_engine.fetch(data_projection.DISCOVERY, loader, now_ms=now_ms, scope=scope)
        except Exception as exc:
            # Retry backoff after failure: keep valid PARTIAL side alive if still fresh within delta TTL,
            # while reporting upstream reason when full discovery is unavailable.
            code = getattr(exc, "code", None)
            if code in {"FETCH_BACKOFF_ACTIVE", "FETCH_BUDGET_EXHAUSTED"}:
                existing = self.data_engine.read(data_projection.DISCOVERY, now_ms=now_ms, usage="health", scope=scope)
                kept = self._usable_partial_discovery(
                    existing, now_ms, code=code,
                    next_retry_at_ms=(exc.detail or {}).get("next_retry_at_ms") if isinstance(getattr(exc, "detail", None), Mapping) else None,
                )
                if kept is not None:
                    return kept
            raise self._discovery_unavailable(failure.get("error") or last_transport_error["exc"] or exc, None, now_ms, scope) from exc
        vals = (record.get("content") or {}).get("values") or {}
        if record.get("fetch_decision", {}).get("status") != "CACHE_HIT":
            up = vals.get("upstream_status") if isinstance(vals, Mapping) else None
            if up:
                self._discovery_upstream = (up, now_ms)
            elif (record.get("quality") or {}).get("data_state") == "OK":
                self._discovery_upstream = None
        if isinstance(vals, Mapping) and (record.get("quality") or {}).get("data_state") == "PARTIAL":
            if (record.get("usage_decision") is None or (record.get("usage_decision") or {}).get("can_use")
                    or (record.get("fetch_decision") or {}).get("status") == "FETCHED"):
                return deepcopy(dict(vals))
        if not record.get("usage_decision", {"can_use": True}).get("can_use"):
            raise self._discovery_unavailable(failure.get("error") or last_transport_error["exc"], record, now_ms, scope)
        self._discovery_upstream = None
        return deepcopy(dict(vals))

    def _usable_partial_discovery(
        self,
        existing: Mapping[str, Any] | None,
        now_ms: int,
        *,
        code: str,
        next_retry_at_ms: Any = None,
    ) -> dict[str, Any] | None:
        if not isinstance(existing, Mapping):
            return None
        if (self._discovery_upstream or (None, 0))[0] == "deribit_maintenance":
            return None
        q_state = str((existing.get("quality") or {}).get("data_state") or "").upper()
        if q_state != "PARTIAL":
            return None
        vals = (existing.get("content") or {}).get("values")
        if not isinstance(vals, Mapping) or vals.get("capture_state") != "PARTIAL":
            return None
        if not _delta_target_matches(vals.get("short_delta_target_abs"), DISCOVERY_CAPTURE_SCOPE["delta_target"]):
            return None
        obs_ms = (existing.get("time") or {}).get("observation_end_ms")
        if not isinstance(obs_ms, int) or now_ms - obs_ms > discovery.DEFAULT_DELTA_MAX_AGE_MS:
            return None
        # Ensure at least one side has a candidate whose observed delta is still fresh at now_ms.
        fresh_side = False
        for c in (vals.get("candidates") or {}).values():
            if isinstance(c, Mapping) and c.get("status") == "candidate":
                d_obs = c.get("short_delta_observed_at_ms")
                if isinstance(d_obs, int) and 0 <= now_ms - d_obs <= discovery.DEFAULT_DELTA_MAX_AGE_MS:
                    fresh_side = True
        if not fresh_side:
            return None
        out = deepcopy(dict(vals))
        out["from_backoff_cache"] = True
        out["backoff_reason"] = code
        out["backoff_next_retry_at_ms"] = next_retry_at_ms
        return out

    def _discovery_unavailable(self, exc: Exception | None, record: Mapping[str, Any] | None,
                               now_ms: int, scope: Mapping[str, Any]) -> "UpstreamUnavailable":
        """Name why discovery has nothing current: the exchange's own reason when known."""
        upstream = _upstream_code(exc) if exc is not None else None
        if upstream:
            self._discovery_upstream = (upstream, now_ms)
        elif exc is None and self._discovery_upstream and now_ms - self._discovery_upstream[1] < 120_000:
            # Keep last known upstream code only briefly (2m) when no fresh exception arrived; never mask a new error with a 30m-old 429.
            upstream = self._discovery_upstream[0]
        elif self._discovery_upstream and now_ms - self._discovery_upstream[1] >= 120_000:
            self._discovery_upstream = None
        if record is None:
            try:
                record = self.data_engine.read(data_projection.DISCOVERY, now_ms=now_ms, usage="health", scope=scope)
            except Exception:
                record = None
        last_ok = ((record or {}).get("time") or {}).get("observation_end_ms")
        # Only report a full OK capture or fetch_status.last_success_at_ms as last full success
        fetch_st = self.data_engine.fetch_status(data_projection.DISCOVERY, scope=scope) or {}
        if isinstance(fetch_st.get("last_success_at_ms"), int):
            last_ok = fetch_st["last_success_at_ms"]
        elif isinstance(record, Mapping) and (record.get("quality") or {}).get("data_state") != "OK":
            last_ok = None
        message = "discovery cache unavailable for current use"
        return UpstreamUnavailable(message + (f" ({upstream})" if upstream else ""),
                                   upstream=upstream, last_success_ms=last_ok if isinstance(last_ok, int) else None)

    def _default_quote_capture(
        self,
        short_instrument: str,
        long_instrument: str,
        quantity_btc: float,
        *,
        now_ms: int,
        allow_partial: bool = False,
    ) -> Mapping[str, Any]:
        shared_cd_ms = deribit_cooldown.remaining_ms(now_ms=now_ms, lane="background")
        if shared_cd_ms > 0:
            raise discovery.DeribitPublicError(
                "DERIBIT_SHARED_COOLDOWN",
                f"deribit shared cooldown active ({shared_cd_ms}ms)",
                retry_after_ms=shared_cd_ms,
            )
        metadata_clocks = {}
        book_product = "deribit.btc.option.order_book.v1"
        book_requests = [0]
        pair_credits = [0]
        quote_pacing = (
            public_quote.public_transport is _REAL_QUOTE_PUBLIC_TRANSPORT
            or getattr(self, "_force_quote_pacing", False)
        )
        # The two books are judged together (exchange clocks within 2 s, each within 5 s), so
        # they are read directly and back to back: no engine state load/save, cache hit or
        # lock wait runs between the legs (2026-10-28: ~39% of captures failed the skew check
        # when each leg went through fetch/ingest of the shared engine state). The pair's
        # budget is charged before the reads, the books are recorded after them.
        try:
            self.data_engine.reserve_request(book_product, now_ms=self.clock_ms(), count=2)
            budget_error = None
        except data_engine.DataEngineError as exc:
            budget_error = exc

        def transport(path, params):
            if path == "public/get_order_book":
                if budget_error is not None:
                    raise budget_error
                if quote_pacing:
                    if pair_credits[0] <= 0:
                        try:
                            deribit_cooldown.reserve_slot(
                                min_interval_s=0.15,
                                priority="background",
                                bucket="book_ticker",
                                tokens=2,
                            )
                        except deribit_cooldown.DeribitBudgetYieldError as exc_y:
                            exc_by = discovery.DeribitPublicError(
                                "DERIBIT_BUDGET_YIELD",
                                f"quote yielded to shared budget ({exc_y.wait_ms}ms)",
                                retry_after_ms=exc_y.wait_ms,
                            )
                            exc_by.is_budget_yield = True  # type: ignore[attr-defined]
                            raise exc_by from exc_y
                    mono_now = self._deribit_pacer._monotonic()
                    if pair_credits[0] <= 0:
                        ok, why = self._deribit_pacer.acquire(
                            priority="quote", cost=2.0, deadline_mono=mono_now + 8.0,
                        )
                        if not ok:
                            exc_by = discovery.DeribitPublicError("DERIBIT_BUDGET_YIELD", f"quote paused ({why})")
                            exc_by.is_budget_yield = True  # type: ignore[attr-defined]
                            raise exc_by
                        pair_credits[0] = 2
                    else:
                        ok, why = self._deribit_pacer.acquire(
                            priority="quote", cost=0.0, deadline_mono=mono_now + 5.0,
                        )
                        if not ok:
                            exc_by = discovery.DeribitPublicError("DERIBIT_BUDGET_YIELD", f"quote paused ({why})")
                            exc_by.is_budget_yield = True  # type: ignore[attr-defined]
                            raise exc_by
                    pair_credits[0] = max(0, pair_credits[0] - 1)
                book_requests[0] += 1
                try:
                    return public_quote.public_transport(path, params)
                except discovery.urllib.error.HTTPError as exc:
                    if exc.code == 429:
                        pair_credits[0] = 0
                        ra = discovery._parse_retry_after_ms(getattr(exc, "headers", None))
                        self._deribit_pacer.record_rate_limit(ra)
                        now_cd = self.clock_ms()
                        wait_ms = ra if isinstance(ra, int) and ra > 0 else 10_000
                        self.data_engine.set_provider_cooldown("deribit", until_ms=now_cd + wait_ms, reason="DERIBIT_HTTP_429", now_ms=now_cd)
                        deribit_cooldown.record_cooldown(
                            cooldown_until_ms=now_cd + wait_ms,
                            source="astra_workbench_quote",
                            reason="DERIBIT_HTTP_429",
                            now_ms=now_cd,
                            lane="background",
                        )
                    raise
                except discovery.DeribitPublicError as exc:
                    if exc.is_rate_limit:
                        pair_credits[0] = 0
                        self._deribit_pacer.record_rate_limit(exc.retry_after_ms)
                        now_cd = self.clock_ms()
                        wait_ms = exc.retry_after_ms if isinstance(exc.retry_after_ms, int) and exc.retry_after_ms > 0 else 10_000
                        self.data_engine.set_provider_cooldown("deribit", until_ms=now_cd + wait_ms, reason="DERIBIT_HTTP_429", now_ms=now_cd)
                        deribit_cooldown.record_cooldown(
                            cooldown_until_ms=now_cd + wait_ms,
                            source="astra_workbench_quote",
                            reason="DERIBIT_HTTP_429",
                            now_ms=now_cd,
                            lane="background",
                        )
                    raise
            product = "deribit.btc.option.instrument.v1"
            scope = {"instrument_name": params["instrument_name"], "depth": params.get("depth"),
                     "permission": "public_read_only"}
            def loader():
                if quote_pacing:
                    deribit_cooldown.reserve_slot(
                        min_interval_s=0.10,
                        priority="background",
                        bucket="general",
                    )
                try:
                    values = public_quote.public_transport(path, params)
                except discovery.urllib.error.HTTPError as exc:
                    if exc.code == 429:
                        now_cd = self.clock_ms()
                        self.data_engine.set_provider_cooldown("deribit", until_ms=now_cd + 30_000, reason="DERIBIT_HTTP_429", now_ms=now_cd)
                        deribit_cooldown.record_cooldown(cooldown_until_ms=now_cd + 30_000, source="astra_workbench_instrument", reason="DERIBIT_HTTP_429", now_ms=now_cd, lane="background")
                        raise
                    if quote_pacing:
                        deribit_cooldown.reserve_slot(min_interval_s=0.10, priority="background", bucket="general", max_wait_s=5.0)
                    values = public_quote.public_transport(path, params)
                except Exception as exc:
                    if getattr(exc, "is_budget_yield", False):
                        raise
                    if getattr(exc, "is_rate_limit", False) or getattr(exc, "code", None) in {429, "DERIBIT_HTTP_429"} or "429" in str(exc):
                        now_cd = self.clock_ms()
                        self.data_engine.set_provider_cooldown("deribit", until_ms=now_cd + 30_000, reason="DERIBIT_HTTP_429", now_ms=now_cd)
                        deribit_cooldown.record_cooldown(cooldown_until_ms=now_cd + 30_000, source="astra_workbench_instrument", reason="DERIBIT_HTTP_429", now_ms=now_cd, lane="background")
                        raise
                    # One paced retry for a transient network error, inside the loader.
                    if quote_pacing:
                        deribit_cooldown.reserve_slot(min_interval_s=0.10, priority="background", bucket="general", max_wait_s=5.0)
                    values = public_quote.public_transport(path, params)
                received = self.clock_ms()
                return {"values": values, "observation_end_ms": received,
                        "retrieved_at_ms": received, "ingested_at_ms": received}
            record = self.data_engine.fetch(product, loader, now_ms=self.clock_ms(), scope=scope)
            # a cache hit was qualified for this use just now; anything else is read back
            qualified = (record if (record.get("fetch_decision") or {}).get("status") == "CACHE_HIT"
                         else self.data_engine.read(product, now_ms=self.clock_ms(), usage="fetch", scope=scope))
            decision = qualified.get("usage_decision", {})
            if not decision.get("can_use"):
                error = ValueError("public data unavailable for requested quote use")
                fetched = record.get("fetch_decision") or {}
                # A failed read that fell back to an old record carries the read's own error;
                # otherwise e.g. fetch_stale: the book's exchange clock was already older
                # than the fetch TTL when it arrived. Kept on the capture gap.
                error.code = (str(fetched["error_code"]) if fetched.get("status") == "FETCH_ERROR_USING_CACHE"
                              and fetched.get("error_code")
                              else "fetch_" + str(decision.get("status") or "rejected").lower())
                raise error
            metadata_clocks[params["instrument_name"]] = record["time"]["retrieved_at_ms"]
            return deepcopy(record["content"]["values"])
        payload = None
        try:
            payload = public_quote.capture_candidate(short_instrument, long_instrument, quantity_btc,
                                                      transport=transport, clock_ms=self.clock_ms,
                                                      allow_partial=allow_partial)
            payload["metadata_received_ts_ms"] = {"short": metadata_clocks[short_instrument],
                                                   "long": metadata_clocks[long_instrument]}
        finally:
            # every request sent is charged, also when the capture raised after a re-read
            self._record_quote_books(payload or {}, book_product, extra_requests=book_requests[0] - 2)
        return payload

    def _record_quote_books(self, payload: Mapping[str, Any], product: str, *, extra_requests: int) -> None:
        """Bookkeeping after a direct pair read: the books actually used become the per-leg
        cache records (same scope as before), and retries are charged to the budget. Never
        changes the capture; a failure here is only a missing cache record."""
        market = payload.get("market") or {}
        receipts = market.get("leg_received_ts_ms") or {}
        names = payload.get("candidate") or {}
        if extra_requests > 0:
            try:
                self.data_engine.reserve_request(product, now_ms=self.clock_ms(), count=extra_requests)
            except data_engine.DataEngineError:
                pass  # already sent; the budget only shapes later reads
        for leg in ("short", "long"):
            book = market.get(leg + "_book")
            received = receipts.get(leg)
            if not book or not isinstance(received, int) or not isinstance(book.get("timestamp"), int):
                continue
            inst_name = names.get(leg + "_instrument")
            try:
                self.data_engine.ingest(product, book, observation_end_ms=book["timestamp"],
                                        retrieved_at_ms=received, ingested_at_ms=received,
                                        scope={"instrument_name": inst_name, "depth": 5,
                                               "permission": "public_read_only"})
            except Exception:
                pass
            greeks = book.get("greeks") if isinstance(book.get("greeks"), Mapping) else None
            if isinstance(inst_name, str) and greeks is not None:
                parsed = discovery._named_expiry_ms(inst_name)
                if parsed is not None:
                    probe = {
                        "instrument_name": inst_name,
                        "option_type": parsed[2],
                        "greeks": dict(greeks),
                        "delta_observed_at_ms": book["timestamp"],
                        "delta_source": "public/get_order_book.greeks.delta",
                        "delta_book_received_ms": received,
                    }
                    check_ts = max(received, book["timestamp"])
                    cat, _det, _rsn = discovery._classify_short_delta(
                        probe,
                        check_ts,
                        max_age_ms=discovery.DEFAULT_DELTA_MAX_AGE_MS,
                        max_abs=discovery.DEFAULT_SHORT_DELTA_MAX_ABS,
                    )
                    if cat in {"verified_eligible", "verified_above_max"}:
                        self._put_delta_mem_cache(inst_name, {
                            "instrument_name": inst_name,
                            "greeks": dict(greeks),
                            "delta_observed_at_ms": book["timestamp"],
                            "delta_source": "public/get_order_book.greeks.delta",
                            "delta_book_received_ms": received,
                            "response_hash": discovery._hash({"result": book}),
                        })

    def _put_delta_mem_cache(self, name: str, entry: dict[str, Any]) -> None:
        with self._delta_mem_cache_lock:
            self._delta_mem_cache[name] = entry
            while len(self._delta_mem_cache) > _DELTA_MEM_CACHE_MAX:
                oldest = next(iter(self._delta_mem_cache), None)
                if oldest is None:
                    break
                self._delta_mem_cache.pop(oldest, None)

    def _load_state(self) -> dict[str, Any]:
        state = _read_json(self.config.state_path, {"schema": STATE_SCHEMA})
        state.setdefault("schema", STATE_SCHEMA)
        state.setdefault("space_gate", {})
        state.setdefault("manual_review", {"idempotency": {}})
        state.setdefault("email", {})
        state.setdefault("daily_snapshots", {})
        return state

    def _save_state(self, state: Mapping[str, Any]) -> None:
        _write_json_atomic(self.config.state_path, state)

    def _locked_state_update(self, updater: Callable[[dict[str, Any]], Any]) -> Any:
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        with store._exclusive_file_lock(self.config.state_path):
            state = self._load_state()
            result = updater(state)
            self._save_state(state)
            return result

    def _map_state(self) -> dict[str, Any]:
        """Cached map state; the first read migrates it from the old place in workbench_state.json."""
        with self._map_state_lock:
            if self._map_state_cache is None:
                path = self.config.btc_map_state_path
                loaded = _read_json(path, None) if path.is_file() else None
                if not isinstance(loaded, Mapping) or not loaded:
                    loaded = self._read_state_cached().get("btc_map")
                self._map_state_cache = dict(loaded) if isinstance(loaded, Mapping) else {}
            return self._map_state_cache

    def _map_prior_state(self) -> dict[str, Any]:
        return deepcopy(self._map_state())

    def _store_btc_map_state(self, btc_map: Mapping[str, Any] | None) -> None:
        if not isinstance(btc_map, Mapping):
            return
        with self._map_state_lock:
            prior = self._map_state()
            updated = map_projection.persistable_state(btc_map, prior)
            if updated == prior and self.config.btc_map_state_path.is_file():
                return
            self.config.state_dir.mkdir(parents=True, exist_ok=True)
            _write_json_atomic(self.config.btc_map_state_path, updated)
            self._map_state_cache = updated
        if not self._map_state_migrated:
            # once the map state has its own file, drop the old copy from workbench_state.json
            self._map_state_migrated = True
            if self._read_state_cached().get("btc_map") is not None:
                self._locked_state_update(lambda state: state.pop("btc_map", None))

    def _map_source_mode(self) -> str:
        mode = str(self.config.map_source_mode or map_projection.SOURCE_MODE_COLLECTOR).strip().lower()
        if mode not in {map_projection.SOURCE_MODE_COLLECTOR, map_projection.SOURCE_MODE_PRODUCER_MANIFEST}:
            raise map_projection.SourceConsumerError("MAP_SOURCE_MODE_INVALID", f"unsupported MAP source mode: {mode}")
        return mode

    def _map_source_config(self) -> dict[str, Any]:
        cfg = dict(self.config.map_source_config or {})
        mode = self._map_source_mode()
        cfg["source_mode"] = mode
        if self.config.map_producer_current_path is not None:
            cfg["producer_current_path"] = str(self.config.map_producer_current_path)
        cfg["producer_max_age_ms"] = int(self.config.map_producer_max_age_ms)
        return cfg

    def _producer_source_engine(
        self,
        now_ms: int,
        *,
        expected_manifest_hash: str | None = None,
    ) -> map_projection.ProducerFreezeSourceEngine:
        if self.config.map_sources_enabled:
            raise map_projection.SourceConsumerError(
                "PRODUCER_SOURCE_SLOW_COLLECTION_CONFLICT",
                "producer_manifest source mode forbids ASTRA_MAP_SOURCES_ENABLED=1",
            )
        if self.config.map_producer_current_path is None:
            raise map_projection.SourceConsumerError(
                "PRODUCER_CURRENT_PATH_MISSING",
                "producer_manifest source mode requires ASTRA_MAP_PRODUCER_CURRENT_PATH",
            )
        return map_projection.load_producer_source_engine(
            self.config.map_producer_current_path,
            now_ms=now_ms,
            qualifier_engine=self.data_engine,
            max_age_ms=int(self.config.map_producer_max_age_ms),
            expected_manifest_hash=expected_manifest_hash,
        )

    def _map_engine_for_projection(
        self,
        now_ms: int,
        projection: Mapping[str, Any] | None = None,
    ) -> Any:
        if self._map_source_mode() != map_projection.SOURCE_MODE_PRODUCER_MANIFEST:
            return self.data_engine
        expected = None
        if isinstance(projection, Mapping):
            consumer = projection.get("source_consumer") if isinstance(projection.get("source_consumer"), Mapping) else {}
            if consumer.get("status") != "OK":
                return None
            expected = consumer.get("producer_manifest_hash")
        return self._producer_source_engine(now_ms, expected_manifest_hash=expected)

    def _data_health(self, now_ms: int, projection: Mapping[str, Any] | None = None) -> dict[str, Any]:
        health = self.data_engine.health(now_ms)
        disc_health = (health.get("products") or {}).get(data_projection.DISCOVERY)
        if isinstance(disc_health, Mapping):
            entries = list(disc_health.get("current") or [])
            contract_entries = [
                e for e in entries
                if isinstance(e.get("scope"), Mapping)
                and (e["scope"] or {}).get("capture_contract") == DISCOVERY_CAPTURE_SCOPE["capture_contract"]
            ]
            primary = [
                e for e in contract_entries
                if _delta_target_matches((e["scope"] or {}).get("delta_target"), DISCOVERY_CAPTURE_SCOPE["delta_target"])
            ]
            if primary or contract_entries:
                fetch_st = self.data_engine.fetch_status(data_projection.DISCOVERY, scope=DISCOVERY_CAPTURE_SCOPE) or {}
                p_rec = self.data_engine.read(
                    data_projection.DISCOVERY, now_ms=now_ms, usage="health", scope=DISCOVERY_CAPTURE_SCOPE,
                )
                p_vals = ((p_rec.get("content") or {}).get("values") or {}) if isinstance(p_rec, Mapping) else {}
                updated_disc = dict(disc_health)
                if primary:
                    primary.sort(key=lambda e: int(e.get("observation_end_ms") or 0), reverse=True)
                    latest = primary[0]
                    ud = latest.get("usage_decision") or {}
                    p_status = "OK" if ud.get("status") == "USABLE" else str(ud.get("status") or disc_health.get("status"))
                    if p_status == "OK":
                        uds = latest.get("usage_decisions") or {}
                        if any(name != "health" and not item.get("can_use") for name, item in uds.items()):
                            p_status = "USAGE_LIMITED"
                    updated_disc["current"] = [latest]
                    updated_disc["status"] = p_status
                else:
                    updated_disc["current"] = []
                    updated_disc["status"] = "MISSING"
                updated_disc["capture_state"] = p_vals.get("capture_state") if isinstance(p_vals, Mapping) else None
                updated_disc["next_retry_at_ms"] = fetch_st.get("next_retry_at_ms")
                updated_disc["last_error_code"] = fetch_st.get("last_error_code")
                health["products"][data_projection.DISCOVERY] = updated_disc
        if self._wpem_archive is not None:
            # A full archive stops WPEM memory; surface it instead of failing silently.
            health["wpem_archive"] = {**self._wpem_archive.usage(),
                                      "sampling": bool(self.config.wpem_history_replay)}
        if self._map_source_mode() != map_projection.SOURCE_MODE_PRODUCER_MANIFEST:
            return health
        projection = projection or {}
        producer = projection.get("producer_health") or {}
        products = producer.get("products") or {}
        # Use the existing source selection, without giving its private cache
        # authority over producer-owned background products.
        owned = {(row.get("identity") or {}).get("product_id") for row in
                 map_sources.read_sources(self.data_engine, now_ms, self._map_source_config())}
        owned.update({map_projection.GLOBAL_PRODUCT, map_projection.KPF_PRODUCT})
        owned.update(products)
        for product_id in owned:
            if product_id in self.data_engine.products:
                health["products"][product_id] = deepcopy(products.get(product_id)) or self.data_engine._health_product(
                    self.data_engine.products[product_id], [], now_ms)
        health["map_source_consumer"] = deepcopy(projection.get("source_consumer") or {"status": "NOT_READY"})
        health["map_source_health_schema"] = producer.get("schema")
        return health

    def _attach_source_consumer(
        self,
        projection: dict[str, Any],
        consumer: Mapping[str, Any],
    ) -> dict[str, Any]:
        projection["source_consumer"] = deepcopy(dict(consumer))
        if isinstance(projection.get("btc_map"), Mapping):
            projection["btc_map"]["source_consumer"] = deepcopy(dict(consumer))
            projection["btc_map"]["map_id"] = map_core._hash({
                key: value for key, value in projection["btc_map"].items() if key != "map_id"
            })
        return projection

    def _producer_failure_projection(self, now_ms: int, fmz_fact: Mapping[str, Any],
                                     exc: map_projection.SourceConsumerError) -> dict[str, Any]:
        projection = map_projection.build_projection(
            None, now_ms=now_ms, fmz_fact=fmz_fact, source_records=[],
            config=self._map_source_config(), prior_state=self._map_prior_state(),
            presentation_mode="LIVE")
        if self._last_valid_producer_engine is not None:
            try:
                projection["producer_health"] = self._last_valid_producer_engine.health(now_ms)
            except Exception:
                pass
        consumer = {
            "status": "ERROR", "mode": map_projection.SOURCE_MODE_PRODUCER_MANIFEST,
            "checked_at_ms": now_ms, "current_path": str(self.config.map_producer_current_path),
            "error": exc.as_dict(), "required_background_complete": False,
            "note_cn": "producer冻结来源不可用；本轮只保留合同、报价、风险和FMZ原生硬门的确定性核算。",
        }
        projection["gaps"] = sorted(set(list(projection.get("gaps") or []) + [
            "producer_map_source_unqualified", str(exc.code).lower()]))
        return self._attach_source_consumer(projection, consumer)

    def _build_btc_map_projection(
        self,
        now_ms: int,
        fmz_fact: Mapping[str, Any],
        *,
        collect_slow_sources: bool,
        collect_local_artifacts: bool = False,
    ) -> dict[str, Any]:
        cfg = self._map_source_config()
        if self._map_source_mode() == map_projection.SOURCE_MODE_PRODUCER_MANIFEST:
            if collect_slow_sources:
                raise map_projection.SourceConsumerError(
                    "PRODUCER_SOURCE_SLOW_COLLECTION_CONFLICT",
                    "producer_manifest source mode cannot collect slow sources",
                )
            try:
                producer_engine = self._producer_source_engine(now_ms)
            except map_projection.SourceConsumerError as exc:
                if exc.code in {"PRODUCER_SOURCE_SLOW_COLLECTION_CONFLICT", "PRODUCER_CURRENT_PATH_MISSING"}:
                    raise
                return self._producer_failure_projection(now_ms, fmz_fact, exc)
            self._last_valid_producer_engine = producer_engine
            records = map_projection.read_cached_sources(producer_engine, now_ms, cfg)
            projection = map_projection.build_projection(
                producer_engine,
                now_ms=now_ms,
                fmz_fact=fmz_fact,
                source_records=records,
                config=cfg,
                prior_state=self._map_prior_state(),
            )
            consumer = producer_engine.source_summary(now_ms)
            projection["producer_health"] = producer_engine.health(now_ms)
            background = (projection.get("btc_map") or {}).get("background") if isinstance(projection.get("btc_map"), Mapping) else {}
            states = {
                key: (background.get(key) or {}).get("fact_state")
                for key in ("allocation", "inventory", "financing", "external_conditions")
                if isinstance(background, Mapping)
            }
            consumer["background_fact_states"] = states
            consumer["required_background_complete"] = bool(states) and all(value == "usable" for value in states.values())
            self._attach_source_consumer(projection, consumer)
            if not consumer["required_background_complete"]:
                projection["gaps"] = sorted(set(list(projection.get("gaps") or []) + ["producer_map_background_incomplete"]))
            return projection

        gaps: list[str] = []
        records: list[dict[str, Any]] = []
        if collect_local_artifacts:
            try:
                result = map_projection.collect_kpf_artifacts(
                    self.data_engine, now_ms, cfg,
                )
                gaps.extend(result.get("gaps") or [])
            except Exception as exc:
                gaps.extend(["kpf_local_collection_failed", type(exc).__name__])
        try:
            records = map_projection.collect_or_read_sources(
                self.data_engine,
                now_ms,
                enabled=collect_slow_sources,
                config=cfg,
                capture=self.map_source_capture,
            )
        except Exception as exc:
            gaps.append("btc_map_source_read_failed")
            gaps.append(type(exc).__name__)
        projection = map_projection.build_projection(
            self.data_engine,
            now_ms=now_ms,
            fmz_fact=fmz_fact,
            source_records=records,
            config=cfg,
            prior_state=self._map_prior_state(),
        )
        projection["gaps"] = sorted(set(list(projection.get("gaps") or []) + gaps))
        return projection

    def latest_fact(self, valuation_ms: int) -> dict[str, Any]:
        fact = fact_context.latest_from_jsonl(self.config.snapshots_jsonl, valuation_ms)
        return data_projection.qualify_fmz(self.data_engine, fact, valuation_ms)

    def space_gate_view(self, fmz_fact: Mapping[str, Any], valuation_ms: int) -> dict[str, Any]:
        market_facts = fmz_fact.get("market_facts") if isinstance(fmz_fact.get("market_facts"), Mapping) else {}
        native = market_facts.get("space_gate") if isinstance(market_facts, Mapping) else None
        gaps: list[str] = []
        if fmz_fact.get("status") != "current":
            gaps.extend(str(item) for item in (fmz_fact.get("gap_reasons") or []))
            gaps.append("fmz_fact_not_current")
        gaps.extend(str(item) for item in (fmz_fact.get("space_input_gap_reasons") or []))
        if not isinstance(native, Mapping):
            gaps.extend(str(item) for item in (fmz_fact.get("space_gate_gap_reasons") or []))
            gaps.append("producer_native_space_gate_missing")
            native_state = SPACE_BLOCKED
        else:
            native_state = str(native.get("state") or SPACE_BLOCKED)
        rule = underwriting_core.structure_gate(native)
        # Evaluation only (2026-10-13): the space structure never blocks admission. Missing or
        # stale producer facts stay visible as gap reasons, without gating.
        effective_state = SPACE_ELIGIBLE
        anchor = deepcopy(native.get("anchor")) if isinstance(native, Mapping) and isinstance(native.get("anchor"), Mapping) else None
        net_gamma = deepcopy(native.get("net_gamma")) if isinstance(native, Mapping) and isinstance(native.get("net_gamma"), Mapping) else None
        body = {
            "state": effective_state,
            "producer_state": native_state if native_state in {SPACE_ELIGIBLE, SPACE_BLOCKED} else SPACE_BLOCKED,
            "eligible": effective_state == SPACE_ELIGIBLE,
            "source": ("producer_native_space_gate" if isinstance(native, Mapping)
                       else "producer_native_space_gate_missing"),
            "observed_at_ms": native.get("observed_at_ms") if isinstance(native, Mapping) else None,
            "since_ts_ms": self._effective_since(effective_state, native_state, native, valuation_ms),
            "producer_since_ts_ms": native.get("since_ts_ms") if isinstance(native, Mapping) else None,
            "previous_state": native.get("previous_state") if isinstance(native, Mapping) else None,
            "last_transition_ts_ms": native.get("last_transition_ts_ms") if isinstance(native, Mapping) else None,
            "reason_codes": [] if effective_state == SPACE_ELIGIBLE else rule["blocking_codes"],
            "producer_reason_codes": sorted(set(str(item) for item in ((native or {}).get("reason_codes") or [])))
            if isinstance(native, Mapping) else [],
            "anchor_reason_codes": rule["anchor_codes"],
            "gate_basis": rule["basis"],
            "anchor": anchor,
            "net_gamma": net_gamma,
            "fmz_fact_status": fmz_fact.get("status"),
            "fmz_source_hash": fmz_fact.get("source_hash"),
            "fmz_snapshot_ts_ms": fmz_fact.get("snapshot_ts_ms"),
            "strategy_version": fmz_fact.get("strategy_version"),
            "valuation_ts_ms": valuation_ms,
            "gap_reasons": sorted(set(reason for reason in gaps if reason)),
            "gating": False,
            "note_cn": "空间结构只作评价（锚点评分、净 Gamma、Gamma 体制），不作准入门控；不代表补偿充分、LLM支持或交易批准。",
        }
        body["gate_hash"] = _hash({key: body[key] for key in (
            "state", "producer_state", "observed_at_ms", "since_ts_ms",
            "last_transition_ts_ms", "reason_codes", "anchor", "net_gamma",
            "fmz_source_hash", "gap_reasons"
        )})
        return body

    def _effective_since(self, effective_state: str, native_state: str, native: Any, now_ms: int) -> int | None:
        """When the net-gamma admission last changed, as this workbench saw it. The producer's
        since follows its own anchor-inclusive rule, so it is not reused; after a restart the
        since is unknown until the next change."""
        if self._gate_since is None:
            self._gate_since = (effective_state, None)
        elif self._gate_since[0] != effective_state:
            self._gate_since = (effective_state, now_ms)
        return self._gate_since[1]

    def _email_template(self, transition: Mapping[str, Any]) -> tuple[str, str]:
        if transition.get("schema") == ANCHOR_TRANSITION_SCHEMA:
            current = transition.get("current_state")
            anchor = transition.get("anchor") if isinstance(transition.get("anchor"), Mapping) else {}
            label = "有效" if current == ANCHOR_EFFECTIVE else "失效"
            subject = f"[xxproject] 锚点效用：{label}（信息，不是准入）"
            body = "\n".join([
                f"时间：{_iso_utc(int(transition.get('transition_ts_ms') or self.clock_ms()))}",
                f"锚点：评分 {anchor.get('score')}，状态 {anchor.get('state')}，新鲜度 {anchor.get('freshness')}",
                f"准入（只看净 Gamma）：{'放行' if transition.get('admission_state') == SPACE_ELIGIBLE else '关闭'}",
                "",
                "说明：锚点评分描述现价相对 Flip 轴的贴近程度，自 2026-10-13 起只作信息，不再是准入条件。",
            ])
            return subject, body
        current = transition.get("current_state") or SPACE_BLOCKED
        gate = transition.get("space_gate") if isinstance(transition.get("space_gate"), Mapping) else {}
        anchor = gate.get("anchor") if isinstance(gate.get("anchor"), Mapping) else {}
        gamma = gate.get("net_gamma") if isinstance(gate.get("net_gamma"), Mapping) else {}
        label = "可建立候选" if current == SPACE_ELIGIBLE else "当前不准入"
        subject = f"[xxproject] 空间约束状态：{label}"
        body = "\n".join([
            f"时间：{_iso_utc(int(transition.get('transition_ts_ms') or self.clock_ms()))}",
            f"上一状态：{transition.get('previous_state')}",
            f"当前状态：{current}",
            f"Anchor：{anchor.get('score')} / {anchor.get('state')} / ok={anchor.get('ok')}",
            f"NetGamma：{gamma.get('value')} / valid={gamma.get('valid')} / ok={gamma.get('ok')}",
            "理由：" + ",".join(gate.get("reason_codes") or gate.get("gap_reasons") or []),
            "",
            "说明：仅表示基础空间结构门状态切换。",
            "未代表补偿充分、LLM支持或交易批准。请打开当前工作台查看候选与 M_ref。",
        ])
        return subject, body

    def _attempt_state_email(self, state: dict[str, Any], now_ms: int) -> None:
        email = state.setdefault("email", {})
        pending = email.get("pending_transition")
        if not isinstance(pending, Mapping):
            return
        last_emit = int(email.get("last_emit_ts_ms") or 0)
        if last_emit and now_ms - last_emit < self.config.email_cooldown_ms:
            return
        subject, body = self._email_template(pending)
        record = {
            "attempted_at_ms": now_ms,
            "subject": subject,
            "transition_id": pending.get("transition_id"),
            "current_state": pending.get("current_state"),
        }
        if pending.get("current_state") == email.get("last_sent_state"):
            email["pending_transition"] = None
            return
        email["last_emit_ts_ms"] = now_ms
        if self.email_sender is None:
            email["last_status"] = "not_configured"
            email["last_attempt"] = {**record, "status": "not_sent", "reason": "email_sender_not_configured"}
            return
        try:
            result = self.email_sender.send(subject, body)
        except Exception as exc:
            email["last_status"] = "failed"
            email["last_attempt"] = {**record, "status": "failed", "error_type": type(exc).__name__}
            return
        email["last_status"] = "sent"
        email["last_sent_ts_ms"] = now_ms
        email["last_sent_state"] = pending.get("current_state")
        email["last_attempt"] = {**record, "status": "sent", "result": result if isinstance(result, Mapping) else {}}
        email["pending_transition"] = None

    def _record_space_gate_transition(self, gate: Mapping[str, Any], now_ms: int) -> None:
        anchor = gate.get("anchor") if isinstance(gate.get("anchor"), Mapping) else None
        anchor_state = None if anchor is None else (ANCHOR_EFFECTIVE if anchor.get("ok") is True else ANCHOR_INEFFECTIVE)
        prev_sig = self._last_gate_persisted
        if (prev_sig is not None
                and prev_sig[0] == gate.get("state")
                and prev_sig[1] == gate.get("gate_hash")
                and prev_sig[2] == anchor_state
                and 0 <= now_ms - prev_sig[3] < 300_000):
            # Avoid rewriting+fsyncing workbench_state.json every 15s when gate & anchor are unchanged.
            cur_state = self._read_state_cached()
            if not (cur_state.get("email") or {}).get("pending_transition"):
                return

        def update(state: dict[str, Any]) -> None:
            sg = state.setdefault("space_gate", {})
            sg["last_state"] = gate.get("state")
            sg["last_gate_hash"] = gate.get("gate_hash")
            sg["last_seen_ts_ms"] = now_ms
            previous = sg.get("last_anchor_state")
            if anchor_state is not None:
                sg["last_anchor_state"] = anchor_state
            if previous in {ANCHOR_EFFECTIVE, ANCHOR_INEFFECTIVE} and anchor_state not in {None, previous}:
                transition = {
                    "schema": ANCHOR_TRANSITION_SCHEMA,
                    "kind": "anchor_utility",
                    "transition_id": _hash({"previous": previous, "current": anchor_state,
                                             "gate_hash": gate.get("gate_hash"), "ts": now_ms})[:24],
                    "transition_ts_ms": now_ms,
                    "previous_state": previous,
                    "current_state": anchor_state,
                    "anchor": deepcopy(dict(anchor)),
                    "admission_state": gate.get("state"),
                    "space_gate": deepcopy(dict(gate)),
                    "llm_call_count": 0,
                }
                _append_jsonl(self.config.transitions_path, transition)
                state.setdefault("email", {})["pending_transition"] = transition
            self._attempt_state_email(state, now_ms)

        self._locked_state_update(update)
        self._last_gate_persisted = (gate.get("state"), gate.get("gate_hash"), anchor_state, now_ms)

    def _review_gate(self, snapshot: Mapping[str, Any] | None, gate: Mapping[str, Any]) -> dict[str, Any]:
        reasons: list[str] = []
        if not self.config.server_token or not self.config.api_key or not self._shared_budget_ready():
            reasons.append("manual_review_service_not_configured")
        if gate.get("state") != SPACE_ELIGIBLE:
            reasons.append("structure_gate_not_eligible")
        # The space structure no longer gates, but a non-current or wrong-version FMZ fact is a
        # data qualification problem and still keeps review closed.
        if gate.get("fmz_fact_status") != "current" or "space_gate_producer_version_mismatch" in (gate.get("gap_reasons") or []):
            reasons.append("fmz_fact_not_current")
        if not isinstance(snapshot, Mapping):
            reasons.append("snapshot_missing")
            return {"enabled": False, "reasons": sorted(set(reasons))}
        quote = ((snapshot.get("market") or {}).get("quote") or {})
        economics = snapshot.get("economics") if isinstance(snapshot.get("economics"), Mapping) else {}
        # mu_ref is no longer a precondition (2026-10-12): it has no rigorous
        # producer, and a market-implied mu makes M_ref structurally negative.
        # The fields stay in the contract as null; if a qualified mu ever
        # arrives, a non-positive M_ref still closes the gate below.
        mu_missing = economics.get("mu_ref_btc") is None
        status = snapshot.get("status")
        eff_fee, eff_net, _cond_deliv = underwriting_core.effective_entry_fee_and_net(snapshot)
        mu_only_gap = (status == "information_gap" and mu_missing and eff_net is not None)
        if status != "reviewable" and not mu_only_gap:
            reasons.append("snapshot_not_reviewable")
        if quote.get("credit_btc") is None:
            reasons.append("quote_invalid_or_stale")
        if eff_fee is None:
            reasons.append("fee_missing_or_incomplete")
        margin = economics.get("reference_margin_btc")
        if not mu_missing:
            if margin is not None:
                try:
                    if float(margin) <= 0:
                        reasons.append("m_ref_non_positive")
                except (TypeError, ValueError):
                    reasons.append("m_ref_invalid")
            elif eff_net is not None:
                try:
                    if float(eff_net) - float(economics["mu_ref_btc"]) <= 0:
                        reasons.append("m_ref_non_positive")
                except (TypeError, ValueError):
                    reasons.append("m_ref_invalid")
        return {"enabled": not reasons, "reasons": sorted(set(reasons))}

    def _capture_candidate(
        self,
        side: str,
        discovered: Mapping[str, Any],
        fmz_fact: Mapping[str, Any],
        gate: Mapping[str, Any],
        now_ms: int,
        btc_map_projection: Mapping[str, Any] | None = None,
        tracking: bool = False,
        sink: dict[str, Any] | None = None,
        financial_quote: bool = False,
    ) -> dict[str, Any]:
        candidate_info = ((discovered.get("candidates") or {}).get(side) or {})
        if candidate_info.get("status") != "candidate":
            reasons = list(candidate_info.get("gap_reasons") or ["candidate_not_discovered"])
            return {"side": side, "status": "gap", "discovery": deepcopy(candidate_info),
                    "snapshot": None, "review": {"status": "not_attached"},
                    "review_gate": {"enabled": False, "reasons": sorted(set(reasons + ["snapshot_missing"]))},
                    "reading_guidance": guidance.build_reading_guidance(None, fmz_fact)}
        try:
            quote_options = {"now_ms": now_ms}
            if tracking and getattr(self.quote_capture, "__func__", None) is AstraWorkbench._default_quote_capture:
                quote_options["allow_partial"] = True
            allow_fallback = not tracking and not financial_quote

            def _probe_entry(entry: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
                probe_payload = dict(self.quote_capture(
                    entry["short_instrument"],
                    entry["long_instrument"],
                    entry["quantity_btc"],
                    **quote_options,
                ))
                probe_payload["origins"] = ["state_refresh"]
                probe_snap = underwriting_core.evaluate(probe_payload)
                return probe_payload, probe_snap, list(probe_payload.get("capture_gaps") or [])

            selected = discovery.select_qualified_candidate(
                candidate_info,
                evaluate_entry=_probe_entry,
                allow_fallback=allow_fallback,
            )
            effective_discovery = selected["discovery"]
            payload = selected["payload"]
            if payload is None or (allow_fallback and selected["outcome"] in {"disqualified_all", "probe_budget_exhausted"}):
                reasons = list(selected.get("reasons") or ["candidate_quote_disqualified"])
                cap_gaps = ["fallback_probe_budget_exhausted"] if selected["outcome"] == "probe_budget_exhausted" else []
                return {
                    "side": side,
                    "status": "gap",
                    "discovery": deepcopy(effective_discovery),
                    "snapshot": None,
                    "capture_gaps": cap_gaps,
                    "review": {"status": "not_attached"},
                    "review_gate": {"enabled": False, "reasons": sorted(set(reasons + ["snapshot_missing"]))},
                    "reading_guidance": None if financial_quote else guidance.build_reading_guidance(None, fmz_fact),
                }
            quote_valuation_ms = int((payload.get("market") or {})["valuation_ts_ms"])
            if financial_quote:
                # The raw instrument metadata, books and collection clocks are
                # retained in the lock packet. Research/cache projections are
                # not needed to acquire or attest this financial quote.
                snapshot = selected["snapshot"]
                if sink is not None:
                    sink[snapshot["snapshot_id"]] = payload
                return {"side": side, "status": "snapshot", "snapshot": snapshot,
                        "capture_gaps": payload.get("capture_gaps") or [],
                        "market_marks": _market_marks(payload)}
            candidate_fact = self.latest_fact(quote_valuation_ms)
            candidate_gate = self.space_gate_view(candidate_fact, quote_valuation_ms)
            payload["origins"] = ["state_refresh"]
            payload["fmz_fact_context"] = deepcopy(dict(candidate_fact))
            if self.risk_provider is not None:
                risk = self.risk_provider(payload, candidate_fact, quote_valuation_ms)
                if risk is not None:
                    payload["risk"] = dict(risk)
            eff_wp = effective_discovery.get("width_policy") if isinstance(effective_discovery, Mapping) else None
            effective_discovered = (
                {**discovered, "candidates": {**(discovered.get("candidates") or {}), side: effective_discovery}}
                if isinstance(eff_wp, Mapping) and eff_wp.get("fallback_applied")
                else discovered
            )
            manifest, source_gaps = data_projection.candidate_manifest(
                self.data_engine, payload, candidate_fact, effective_discovered, quote_valuation_ms)
            payload.setdefault("data_identity", {})["source_manifest"] = manifest
            # Routine refreshes replace only the current cache. Persist actual
            # day/manual freezes, rather than every page/collector observation.
            snapshot = underwriting_core.evaluate(payload)
            if isinstance(btc_map_projection, Mapping) and (btc_map_projection.get("btc_map") or {}).get("status") != "error":
                try:
                    map_engine = self._map_engine_for_projection(quote_valuation_ms, btc_map_projection)
                except map_projection.SourceConsumerError as exc:
                    # An atomic producer update during the quote capture must not
                    # mix MAP versions or erase already evaluated contract math.
                    try:
                        btc_map_projection = self._producer_failure_projection(quote_valuation_ms, candidate_fact, exc)
                    except Exception:
                        btc_map_projection = None
                    map_engine = None
                if isinstance(btc_map_projection, Mapping):
                    try:
                        snapshot = map_projection.attach_candidate_map(
                            map_engine,
                            btc_map_projection,
                            snapshot,
                        )
                    except Exception:
                        source_gaps = sorted(set(list(source_gaps) + ["btc_map_attach_failed"]))
            prior = self.ledger.get_reviewed_entry(snapshot["snapshot_id"])
            annex = ({"review_annex": deepcopy(prior.get("review")) or {"status": "not_attached"}}
                     if prior else {"review_annex": {"status": "not_attached"}})
            review_gate = self._review_gate(snapshot, candidate_gate)
            if source_gaps:
                review_gate["enabled"] = False
                review_gate["reasons"] = sorted(set(review_gate["reasons"] + source_gaps))
            try:
                reading_guidance = guidance.build_reading_guidance(snapshot, candidate_fact)
            except Exception as exc:
                reading_guidance = {"status": "error", "error": str(exc)[:160], "notes": []}
            risk_diagnosis = None
            if self.risk_provider is None:
                try:
                    risk_diagnosis = risk_qualification.diagnose(snapshot, self._risk_profile)
                    if self._risk_asset_error:
                        risk_diagnosis["gap_reasons"] = ["risk_model_asset_unusable"]
                        risk_diagnosis["asset_error_type"] = self._risk_asset_error
                    if self.config.risk_model_path or self.config.risk_protocol_path:
                        if isinstance(reading_guidance, dict) and isinstance(reading_guidance.get("notes"), list):
                            reading_guidance["notes"].append({
                                "kind": "risk_reference_gap", "ref": "risk_consumption_diagnosis",
                                "text_cn": "配置的研究模型尚未通过当前合同消费资格；核对资产、期限、完整特征和价系绑定，μ仍缺失。",
                            })
                except Exception as exc:
                    risk_diagnosis = {"status": "error", "gap_reasons": ["risk_diagnosis_error"], "error": str(exc)[:160]}
            if (gate.get("fmz_source_hash") != candidate_gate.get("fmz_source_hash")
                    or gate.get("state") != candidate_gate.get("state")):
                review_gate["enabled"] = False
                review_gate["reasons"] = sorted(set(review_gate["reasons"] + ["candidate_gate_version_changed_during_refresh"]))
            if sink is not None:
                # a lock sample keeps its raw payload private to its own thread
                sink[snapshot["snapshot_id"]] = deepcopy(payload)
            else:
                if self.config.research_archive_enabled:
                    self._research_pending_payloads[snapshot["snapshot_id"]] = deepcopy(payload)
                if self.config.wpem_enabled:
                    self._wpem_pending_payloads[snapshot["snapshot_id"]] = deepcopy(payload)
                self._locked_payloads[snapshot["snapshot_id"]] = deepcopy(payload)
            return {
                "side": side,
                "status": "snapshot",
                "discovery": deepcopy(effective_discovery),
                "snapshot": snapshot,
                "remaining_to_expiry_ms": max(0, int(snapshot["contract"]["expiry_ms"]) - quote_valuation_ms),
                "space_gate": candidate_gate,
                "review": _compact_review(annex.get("review_annex")),
                "review_gate": review_gate,
                "reading_guidance": reading_guidance,
                "risk_consumption_diagnosis": risk_diagnosis,
                "source_manifest": manifest,
                "capture_gaps": deepcopy(payload.get("capture_gaps") or []),
                # Deribit marks of both legs from the books this capture already read; kept
                # beside the frozen snapshot so its identity and evidence are unchanged.
                "market_marks": _market_marks(payload),
            }
        except Exception as exc:
            return {
                "side": side,
                "status": "error",
                "discovery": deepcopy(candidate_info),
                "snapshot": None,
                "review": {"status": "not_attached"},
                "review_gate": {"enabled": False,
                                "reasons": ["candidate_refresh_error", type(exc).__name__]},
                "reading_guidance": None if financial_quote else guidance.build_reading_guidance(None, fmz_fact),
                "error": str(exc)[:240],
            }

    def refresh(self, *, now_ms: int | None = None, record_daily: bool = True) -> dict[str, Any]:
        now = self.clock_ms() if now_ms is None else int(now_ms)
        with self._refresh_lock:
            # Wall time per step, so a slow cycle (and the lock sampling cadence that rides
            # on it) can be explained from the view and the audit log.
            timing: dict[str, int] = {}
            clock = [time.perf_counter()]

            def mark(step: str) -> None:
                current = time.perf_counter()
                timing[step] = int((current - clock[0]) * 1000)
                clock[0] = current

            self._research_pending_payloads.clear()
            self._locked_payloads.clear()
            gaps: list[str] = []
            try:
                fmz_fact = self.latest_fact(now)
            except Exception as exc:
                gaps.append("fmz_fact_error")
                fmz_fact = {"status": "unavailable", "gap_reasons": ["fmz_fact_error", type(exc).__name__], "market_facts": {}}
            gate = self.space_gate_view(fmz_fact, now)
            try:
                self._record_space_gate_transition(gate, now)
            except Exception:
                gaps.append("space_gate_transition_write_error")
            discovered: Mapping[str, Any] | None = None
            discovery_exc: Exception | None = None
            candidates: list[dict[str, Any]] = []
            try:
                ep_st = self._read_public_exec_status()
                ep_active = ep_st.get("active_episode") if isinstance(ep_st, Mapping) else None
                active_ep_open = isinstance(ep_active, Mapping) and not bool(ep_active.get("cashflow_settled"))
                ep_disc_cache = getattr(self, "_active_ep_disc_cache", None)
                if (
                    active_ep_open
                    and getattr(self.discovery_capture, "__func__", None) is AstraWorkbench._default_discovery_capture
                    and ep_disc_cache is not None
                    and 0 <= (now - int(ep_disc_cache[0])) < 120_000
                ):
                    discovered = ep_disc_cache[1]
                else:
                    discovered = self.discovery_capture(now_ms=now)
                    if active_ep_open and isinstance(discovered, Mapping) and discovered.get("capture_state") == "COMPLETE":
                        self._active_ep_disc_cache = (now, discovered)
                    elif not active_ep_open:
                        self._active_ep_disc_cache = None
                mark("discovery")
            except Exception as exc:
                discovery_exc = exc
                gaps.append("discovery_refresh_error")
                upstream = getattr(exc, "upstream", None) or _upstream_code(exc)
                if upstream:
                    gaps.append("upstream_" + upstream)
                candidates = [
                    {"side": side, "status": "error", "snapshot": None,
                     "review": {"status": "not_attached"},
                     # reasons are readable codes; the exception type is kept apart
                     "review_gate": {"enabled": False, "reasons": ["discovery_refresh_error"]
                                     + (["upstream_" + upstream] if upstream else [])},
                     "reading_guidance": guidance.build_reading_guidance(None, fmz_fact),
                     "error": str(exc)[:240], "error_type": type(exc).__name__,
                     "upstream": {"code": upstream, "last_success_ms": getattr(exc, "last_success_ms", None)}}
                    for side in ("put", "call")
                ]
            if discovered is not None:
                discovered = dict(discovered)
                discovered_cands = dict(discovered.get("candidates") or {})
                for side in ("put", "call"):
                    captured_item = self._capture_candidate(
                        side,
                        discovered,
                        fmz_fact,
                        gate,
                        now,
                        btc_map_projection=None,
                    )
                    cap_disc = captured_item.get("discovery")
                    cap_wp = cap_disc.get("width_policy") if isinstance(cap_disc, Mapping) else None
                    if (
                        isinstance(cap_disc, Mapping)
                        and cap_disc.get("status") == "candidate"
                        and isinstance(cap_wp, Mapping)
                        and (cap_wp.get("fallback_applied") or cap_wp.get("all_ranked_disqualified") or cap_wp.get("rejected_candidates"))
                    ):
                        discovered_cands[side] = deepcopy(dict(cap_disc))
                    candidates.append(captured_item)
                discovered["candidates"] = discovered_cands
            mark("candidates")
            # Run display/observation BTC MAP AFTER candidate discovery & quote capture so slow or failing
            # KPF/MAP observation sources never delay or prevent valid candidate publication.
            try:
                btc_projection = self._build_btc_map_projection(
                    now,
                    fmz_fact,
                    collect_slow_sources=self.config.map_sources_enabled,
                    collect_local_artifacts=True,
                )
            except Exception as exc:
                gaps.append("btc_map_projection_error")
                btc_projection = {
                    "btc_map": {
                        "status": "error",
                        "error_type": type(exc).__name__,
                        "error": str(exc)[:240],
                        "reference_pool": [],
                    },
                    "gaps": ["btc_map_projection_error"],
                }
            if isinstance(btc_projection, Mapping) and (btc_projection.get("btc_map") or {}).get("status") != "error":
                for item in candidates:
                    if item.get("status") == "snapshot" and isinstance(item.get("snapshot"), Mapping):
                        try:
                            snap = item["snapshot"]
                            val_ms = int((snap.get("market") or {}).get("valuation_ts_ms") or now)
                            proj_use = btc_projection
                            try:
                                map_engine = self._map_engine_for_projection(val_ms, proj_use)
                            except map_projection.SourceConsumerError as exc:
                                proj_use = self._producer_failure_projection(val_ms, fmz_fact, exc)
                                map_engine = None
                            old_sid = snap.get("snapshot_id")
                            attached_snap = map_projection.attach_candidate_map(map_engine, proj_use, snap)
                            item["snapshot"] = attached_snap
                            new_sid = attached_snap.get("snapshot_id") if isinstance(attached_snap, Mapping) else None
                            if old_sid and new_sid and new_sid != old_sid:
                                for _store in (self._locked_payloads, self._wpem_pending_payloads, self._research_pending_payloads):
                                    if old_sid in _store and new_sid not in _store:
                                        _store[new_sid] = _store.pop(old_sid)
                        except Exception:
                            item["capture_gaps"] = sorted(set(list(item.get("capture_gaps") or []) + ["btc_map_attach_failed"]))
            mark("fact_gate_map")
            finished_at_ms = max(now, self.clock_ms())
            state_snapshot = self._read_state_cached()
            email_state = state_snapshot.get("email") or {}
            prior_last_valid = dict(state_snapshot.get("last_valid_candidates") or {})
            fetch_st = self.data_engine.fetch_status(data_projection.DISCOVERY, scope=DISCOVERY_CAPTURE_SCOPE) or {}
            next_retry_ms = (
                (discovered.get("backoff_next_retry_at_ms") if isinstance(discovered, Mapping) else None)
                or fetch_st.get("next_retry_at_ms")
            )
            overall_capture_state = None
            if isinstance(discovered, Mapping):
                overall_capture_state = discovered.get("capture_state") or (
                    "COMPLETE" if all((c or {}).get("status") == "candidate" for c in (discovered.get("candidates") or {}).values())
                    else "PARTIAL" if any((c or {}).get("status") == "candidate" for c in (discovered.get("candidates") or {}).values())
                    else "INCOMPLETE"
                )
            elif discovery_exc is not None:
                up_code = getattr(discovery_exc, "upstream", None) or _upstream_code(discovery_exc)
                overall_capture_state = "MAINTENANCE" if up_code == "deribit_maintenance" else "INCOMPLETE"
            last_attempt = email_state.get("last_attempt") or {}
            pending_transition = email_state.get("pending_transition") or {}
            view = {
                "schema": SCHEMA,
                "updated_at_ms": finished_at_ms,
                "market_context": deepcopy(dict(fmz_fact)),
                "space_gate": gate,
                "discovery": deepcopy(discovered),
                "discovery_status": {
                    "capture_state": overall_capture_state,
                    "checked_at_ms": finished_at_ms,
                    "observed_at_ms": (discovered.get("captured_ts_ms") if isinstance(discovered, Mapping)
                                       else getattr(discovery_exc, "last_success_ms", None)),
                    "upstream_code": (discovered.get("upstream_status") if isinstance(discovered, Mapping)
                                      else (getattr(discovery_exc, "upstream", None) or _upstream_code(discovery_exc))),
                    "next_retry_at_ms": next_retry_ms,
                    "wire_requests_total": ((discovered.get("data_identity") or {}).get("wire_requests_total")
                                            if isinstance(discovered, Mapping) else 0),
                },
                "candidates": candidates,
                "btc_map": deepcopy(btc_projection.get("btc_map")),
                "btc_map_projection": deepcopy(btc_projection),
                "transitions": self.recent_transitions(limit=30),
                "daily_snapshots": self.recent_daily_snapshots(limit=self.config.daily_snapshot_limit),
                "manual_review_state": self.manual_review_state(finished_at_ms),
                "notification_state": {
                    "last_status": email_state.get("last_status"),
                    "last_attempt": {key: last_attempt.get(key) for key in (
                        "transition_id", "status", "attempted_at_ms", "reason", "error_type")},
                    "pending_transition_id": pending_transition.get("transition_id"),
                    "cooldown_remaining_ms": max(0, self.config.email_cooldown_ms
                                                - (finished_at_ms - int(email_state.get("last_emit_ts_ms") or 0)))
                    if email_state.get("last_emit_ts_ms") else 0,
                },
                "gaps": sorted(set(gaps + list(gate.get("gap_reasons") or []) + list(btc_projection.get("gaps") or []))),
                "llm_call_count": 0,
                "data_health": self._safe_data_health(finished_at_ms, btc_projection),
            }
            mark("view_health")
            try:
                if self.config.wpem_main_loop:
                    self._attach_wpem(view, finished_at_ms)
                    view["wpem_scope"] = {"mode": "main_loop"}
                else:
                    view["wpem_scope"] = self._attach_wpem_for_locks(view, finished_at_ms)
            except Exception:
                view.setdefault("gaps", []).append("wpem_attach_error")
                view["wpem_scope"] = {"mode": "error"}
            mark("wpem")
            if self._wpem_archive is not None and isinstance(view.get("data_health"), dict):
                view["data_health"]["wpem_archive"] = {**self._wpem_archive.usage(),
                                                       "sampling": bool(self.config.wpem_history_replay)}
            self._remember_lockable(view, finished_at_ms)
            updated_last_valid = dict(prior_last_valid)
            new_valid_summaries: dict[str, dict[str, Any]] = {}
            for item in view.get("candidates") or []:
                side = item.get("side")
                disc_side = ((discovered or {}).get("candidates") or {}).get(side) or {}
                disc_pop = disc_side.get("delta_population") if isinstance(disc_side, Mapping) else None
                item["discovery_status"] = {
                    "capture_state": overall_capture_state,
                    "checked_at_ms": finished_at_ms,
                    "observed_at_ms": (discovered.get("captured_ts_ms") if isinstance(discovered, Mapping)
                                       else getattr(discovery_exc, "last_success_ms", None)),
                    "side_complete": bool((disc_pop or {}).get("complete")) if isinstance(disc_pop, Mapping) else (disc_side.get("status") == "candidate"),
                    "delta_population": deepcopy(disc_pop) if isinstance(disc_pop, Mapping) else None,
                    "failure_reason": ((item.get("review_gate") or {}).get("reasons") or [None])[0] if item.get("status") != "snapshot" else None,
                    "upstream_code": view["discovery_status"]["upstream_code"],
                    "next_retry_at_ms": next_retry_ms,
                }
                item_target_ok = _delta_target_matches(
                    (item.get("discovery") or {}).get("short_delta_target_abs")
                    if isinstance(item.get("discovery"), Mapping) else None,
                    DISCOVERY_CAPTURE_SCOPE["delta_target"],
                )
                if item.get("status") == "snapshot" and isinstance(item.get("snapshot"), Mapping) and item_target_ok:
                    item["formal_evidence_eligible"] = True
                    item["live_lock_eligible"] = bool((item.get("lock_availability") or {}).get("enabled"))
                    summary = _build_last_valid_summary(
                        item,
                        discovered_at_ms=discovered.get("captured_ts_ms") if isinstance(discovered, Mapping) else finished_at_ms,
                    )
                    if summary is not None and side in {"put", "call"}:
                        updated_last_valid[side] = summary
                        new_valid_summaries[side] = summary
                else:
                    item["formal_evidence_eligible"] = False
                    item["live_lock_eligible"] = False
                    prior_side = prior_last_valid.get(side)
                    hist = (
                        _annotate_historical_summary(
                            prior_side,
                            (item.get("review_gate") or {}).get("reasons") or [],
                            finished_at_ms,
                        )
                        if isinstance(prior_side, Mapping)
                        and _delta_target_matches(prior_side.get("short_delta_target_abs"), DISCOVERY_CAPTURE_SCOPE["delta_target"])
                        else None
                    )
                    if hist is not None:
                        item["last_valid_candidate"] = hist
            if new_valid_summaries and new_valid_summaries != {k: prior_last_valid.get(k) for k in new_valid_summaries}:
                self._locked_state_update(
                    lambda state: state.setdefault("last_valid_candidates", {}).update(new_valid_summaries)
                )
            if not self._sampler_running:
                try:
                    self._refresh_locked_candidates(view, finished_at_ms)
                except Exception:
                    view.setdefault("gaps", []).append("locked_refresh_error")
            try:
                self._settle_expired_locks(finished_at_ms)
            except Exception:
                view.setdefault("gaps", []).append("locked_settle_error")
            try:
                self._decision_path_housekeeping(finished_at_ms)
            except Exception:
                view.setdefault("gaps", []).append("decision_path_housekeeping_error")
            view["locked_candidates"] = self.locked_candidate_list()
            mark("locked")
            if record_daily:
                try:
                    self._maybe_record_daily_snapshot(view, finished_at_ms)
                except Exception:
                    view.setdefault("gaps", []).append("daily_snapshot_error")
                view["daily_snapshots"] = self.recent_daily_snapshots(limit=self.config.daily_snapshot_limit)
            if self.config.research_archive_enabled:
                try:
                    self._record_research_samples(view, finished_at_ms)
                except Exception:
                    view.setdefault("gaps", []).append("research_sample_error")
            mark("daily_research")
            view["refresh_timing"] = {"steps_ms": dict(timing), "total_ms": sum(timing.values()),
                                      "loop_wait_s": self.config.refresh_interval_s}
            # The page may show the last good capture of the same contract while the newest one
            # is only out of step; everything above (locks, research, daily, audit) used the newest.
            shown, held_ids = self._hold_transient_quote_gaps(view.get("candidates") or [], finished_at_ms)
            for item in shown:
                if item.get("held_capture"):
                    item["formal_evidence_eligible"] = False
                    item["live_lock_eligible"] = False
                elif item.get("status") != "snapshot" or not isinstance(item.get("snapshot"), Mapping):
                    item["formal_evidence_eligible"] = False
                    item["live_lock_eligible"] = False
            shown_display = self._apply_display_continuity(
                shown,
                finished_at_ms,
                discovered=discovered,
                discovery_status=view.get("discovery_status"),
                fmz_fact=fmz_fact,
            )
            display_btc_projection = deepcopy(btc_projection)
            raw_btc_map = display_btc_projection.get("btc_map") if isinstance(display_btc_projection, Mapping) else None
            if isinstance(raw_btc_map, Mapping) and raw_btc_map.get("status") != "error":
                self._display_last_good_btc_map = (finished_at_ms, _slim_btc_map_for_display(raw_btc_map))
            elif self._display_last_good_btc_map is not None:
                err_type = raw_btc_map.get("error_type") if isinstance(raw_btc_map, Mapping) else "btc_map_error"
                fallback_map = deepcopy(self._display_last_good_btc_map[1])
                fallback_map["display_stale"] = {
                    "updated_at_ms": self._display_last_good_btc_map[0],
                    "error_type": err_type,
                }
                display_btc_projection["btc_map"] = fallback_map
            display_fact = deepcopy(dict(fmz_fact))
            if fmz_fact.get("status") != "unavailable" and isinstance(fmz_fact.get("market_facts"), Mapping) and fmz_fact.get("market_facts"):
                self._display_last_good_fact = (finished_at_ms, deepcopy(dict(fmz_fact)))
            elif self._display_last_good_fact is not None:
                display_fact = deepcopy(self._display_last_good_fact[1])
                display_fact["status"] = "background_only"
                display_fact["gap_reasons"] = sorted(set(list(fmz_fact.get("gap_reasons") or []) + ["display_cached_fact"]))
                display_fact["display_stale"] = {"updated_at_ms": self._display_last_good_fact[0]}
            # Daily raw snapshots remain on disk and in the explicit full
            # endpoint; do not retain repeated MAP bodies in the read cache.
            cached_view_snapshot = deepcopy({
                **view,
                "candidates": shown_display,
                "market_context": display_fact,
                "btc_map": deepcopy(display_btc_projection.get("btc_map")),
                "btc_map_projection": display_btc_projection,
                "daily_snapshots": reading.daily_summaries(view.get("daily_snapshots")),
            })
            with self._view_lock:
                self._current_view = cached_view_snapshot
                self._held_snapshot_ids = held_ids
                self._last_refresh_error = None
            self.invalidate_view_body()
            try:
                self._store_btc_map_state(btc_projection.get("btc_map"))
            except Exception:
                pass
            result = self._apply_current_review_availability(view, finished_at_ms)
            # the periodic chain-audit record reads memory from here (cached_view adds its own)
            result["runtime"] = {"memory": dict(self._memory), "threads": threading.active_count()}
            if self.chain_audit is not None:
                try:
                    self.chain_audit.observe(result, finished_at_ms)
                except Exception:
                    pass
        return result

    def _safe_data_health(self, now_ms: int, projection: Mapping[str, Any] | None = None) -> dict[str, Any]:
        try:
            return self._data_health(now_ms, projection)
        except Exception as exc:
            health = self.data_engine.health(now_ms)
            health["projection_health_error"] = f"{type(exc).__name__}:{exc}"[:160]
            return health

    def _wpem_view_for_candidate(
        self,
        cached: Mapping[str, Any] | None,
        item: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Rebuild WPEM against the current cached candidate set, replacing only the selected side."""
        candidates: list[dict[str, Any]] = []
        item_side = item.get("side")
        replaced = False
        if isinstance(cached, Mapping):
            for entry in cached.get("candidates") or []:
                if isinstance(entry, Mapping) and entry.get("side") == item_side:
                    candidates.append(deepcopy(dict(item)))
                    replaced = True
                elif isinstance(entry, Mapping):
                    candidates.append(deepcopy(dict(entry)))
            release_identity = deepcopy(cached.get("release_identity"))
        else:
            release_identity = None
        if not replaced:
            candidates.append(deepcopy(dict(item)))
        return {"candidates": candidates, "release_identity": release_identity}

    @staticmethod
    def _candidate_from_view(view: Mapping[str, Any], item: Mapping[str, Any]) -> dict[str, Any]:
        item_snapshot = item.get("snapshot") if isinstance(item.get("snapshot"), Mapping) else {}
        item_id = item_snapshot.get("candidate_id")
        for entry in view.get("candidates") or []:
            snapshot = entry.get("snapshot") if isinstance(entry, Mapping) else None
            if isinstance(snapshot, Mapping) and snapshot.get("candidate_id") == item_id:
                return deepcopy(dict(entry))
        return deepcopy(dict(item))

    def _attach_wpem(self, view: dict[str, Any], now_ms: int, *, prune: bool = True,
                     pending: dict[str, Any] | None = None, only: set[str] | None = None) -> None:
        pending_payloads = self._wpem_pending_payloads if pending is None else pending
        if not isinstance(view.get("release_identity"), Mapping):
            view["release_identity"] = release_core.release_identity()
        view["runtime_release"] = release_core.runtime_release_info()
        if not self.config.wpem_enabled:
            return
        for item in view.get("candidates") or []:
            snapshot = item.get("snapshot")
            if not isinstance(snapshot, Mapping):
                continue
            snapshot_id = snapshot["snapshot_id"]
            if only is not None and snapshot_id not in only:
                continue  # a peer of the composed candidate, not re-composed here
            prior = item.get("review") or {}
            raw_payload = pending_payloads.pop(snapshot_id, None)
            cross_section = []
            excluded_peers = []

            def attach_package(package: Mapping[str, Any], isolated: Mapping[str, Any] | None = None) -> None:
                item["wpem_evidence"] = wpem_workbench.public_evidence(package)
                with self._wpem_lock:
                    self._wpem_packages[snapshot_id] = package
                    self._wpem_display_packages[snapshot_id] = item["wpem_evidence"]
                summary = wpem_review.window_interpretation(package)
                questions = wpem_workbench.program_questions(snapshot, package)
                validity = {"status": wpem_review.review_status(
                    {**prior, "status": "OK" if prior.get("status") == "attached" else prior.get("status")},
                    snapshot, package, model=self.config.model, now_ms=now_ms),
                    "window_evidence_hash": package["same_candidate_window"]["source_window_evidence_hash"],
                    "evidence_hash": package["evidence_hash"],
                    "public_evidence_url": "/api/workbench/wpem-evidence/"+snapshot_id,
                    "full_proof_url": "/api/workbench/wpem-proof/"+snapshot_id}
                if excluded_peers:
                    validity["cross_section_excluded_peers"] = excluded_peers
                if isolated:
                    note = ("历史证据回放未通过（%s），已隔离；本次仅使用当前冻结截面，"
                            "不能形成完整同窗路径。" % isolated["code"])
                    summary = deepcopy(dict(summary))
                    breaks = list(summary.get("breaks_cn") or [])
                    if note not in breaks:
                        breaks.append(note)
                    summary["breaks_cn"] = breaks
                    questions = deepcopy(dict(questions))
                    audit = deepcopy(questions.get("audit") or {})
                    audit["temporal_scope"] = "current_snapshot_only"
                    audit["history_replay_isolated"] = True
                    audit["history_replay_error_code"] = isolated["code"]
                    audit["history_replay_error_type"] = isolated.get("error_type")
                    questions["audit"] = audit
                    validity.update({
                        "reason": "history_replay_isolated_current_only",
                        "history_replay_isolated": True,
                        "history_replay_error_code": isolated["code"],
                        "history_replay_error_type": isolated.get("error_type"),
                        "history_replay_message_cn": "历史证据不可用，已隔离为当前截面解释。",
                        "temporal_scope": "current_snapshot_only",
                    })
                item["wpem_summary"] = summary
                item["current_questions"] = questions
                item["review_validity"] = validity

            try:
                current_packet = candidate_asof.build_packet(snapshot, raw_payload=raw_payload)
                for peer in view.get("candidates") or []:
                    peer_snapshot = peer.get("snapshot")
                    if (not isinstance(peer_snapshot, Mapping)
                            or peer_snapshot["market"]["valuation_ts_ms"] > snapshot["market"]["valuation_ts_ms"]):
                        continue
                    try:
                        candidate_asof.build_packet(peer_snapshot)
                        cross_section.append(peer_snapshot)
                    except Exception as peer_exc:
                        excluded_peers.append(wpem_workbench.non_comparable_peer(peer_snapshot, peer_exc))
                try:
                    if self.config.wpem_history_replay:
                        package = wpem_workbench.compose(snapshot, self._wpem_archive, self.config.snapshots_jsonl,
                            raw_payload=raw_payload, engine=self.data_engine,
                            release=view["release_identity"], now_ms=now_ms,
                            cross_section=cross_section)
                    else:
                        package = wpem_workbench.compose_current(
                            snapshot, self.config.snapshots_jsonl, raw_payload=raw_payload,
                            engine=self.data_engine, release=view["release_identity"],
                            cross_section=cross_section, current_packet=current_packet,
                            native_cache=(self._wpem_archive.path / "native_sources"
                                          if self._wpem_archive is not None else None))
                    wpem_workbench.require_current_package_binding(snapshot, package)
                    attach_package(package)
                except Exception as history_exc:
                    isolated = wpem_workbench.replay_block(history_exc)
                    isolated["error_type"] = type(history_exc).__name__
                    try:
                        package = wpem_workbench.current_only_evidence(
                            snapshot, current_packet=current_packet,
                            release=view["release_identity"], cross_section=cross_section)
                        wpem_workbench.validate_evidence_package(snapshot, package)
                    except Exception as fallback_exc:
                        raise history_exc from fallback_exc
                    attach_package(package, isolated=isolated)
            except Exception as exc:
                block = wpem_workbench.replay_block(exc)
                with self._wpem_lock:
                    if snapshot_id in self._wpem_packages:
                        del self._wpem_packages[snapshot_id]
                    self._wpem_display_packages.pop(snapshot_id, None)
                item["wpem_evidence"] = {"status": "BLOCKED", "reason": block["code"], "error_code": block["code"]}
                item["wpem_summary"] = wpem_workbench.blocked_summary(snapshot, exc)
                item["current_questions"] = wpem_workbench.blocked_program_questions(snapshot, exc)
                has_review = (isinstance(prior, Mapping)
                              and prior.get("status") not in {None, "", "not_attached", "NOT_RUN", "missing"})
                item["review_validity"] = {"status": "STALE" if has_review else "NOT_RUN",
                                           "reason": "evidence_replay_failed",
                                           "error_code": block["code"]}
        pending_payloads.clear()
        current = {(item.get("snapshot") or {}).get("snapshot_id") for item in view.get("candidates") or []}
        if prune:
            with self._wpem_lock:
                # keep packages a lock sample is still turning into a point
                current |= self._wpem_pinned
                for key in list(self._wpem_packages):
                    if key not in current:
                        del self._wpem_packages[key]
                        self._wpem_display_packages.pop(key, None)
                for key in list(self._wpem_display_packages):
                    if key not in self._wpem_packages:
                        self._wpem_display_packages.pop(key, None)

    def _attach_wpem_for_locks(self, view: dict[str, Any], now_ms: int) -> dict[str, Any]:
        """WPEM only for the displayed contracts that are under active lock tracking. The raw
        payloads of the other displayed candidates are kept until the next refresh, so an
        on-demand review composes its package from the same capture."""
        try:
            active = {e.get("candidate_id") for e in self.locked_candidates.list() if e.get("status") == "active"}
        except Exception:
            active = set()
        shown, locked = set(), set()
        for item in view.get("candidates") or []:
            snapshot = item.get("snapshot") if isinstance(item, Mapping) else None
            if isinstance(snapshot, Mapping):
                shown.add(snapshot["snapshot_id"])
                if snapshot.get("candidate_id") in active:
                    locked.add(snapshot["snapshot_id"])
        keep = {k: v for k, v in self._wpem_pending_payloads.items() if k in shown and k not in locked}
        # with nothing to compose this still sets release_identity and prunes old packages
        self._attach_wpem(view, now_ms, only=locked)
        self._wpem_pending_payloads.update(keep)
        return {"mode": "active_locks_only", "composed": len(locked)}

    def _display_wpem_package(self, snapshot_id: str | None, state: Mapping[str, Any], history: Sequence,
                              attached: Mapping[str, Any] | None = None) -> Any:
        # Reconstruct full replay inputs only when an actual same-snapshot
        # receipt needs strict consumption validation. No receipt means no
        # opinion can gain authority from the small presence/hash descriptor.
        receipts = [attached, state.get("last_result"), state.get("previous_valid_result"),
                    *[_history_receipt(row)[0] for row in history if isinstance(row, Mapping)]]
        if any(_receipt_needs_full_proof(snapshot_id, row) for row in receipts):
            return self._wpem_packages.get(snapshot_id)
        return self._wpem_display_packages.get(snapshot_id)

    def wpem_evidence(self, snapshot_id: str, *, full: bool = True) -> dict[str, Any]:
        """Read existing proof only; this endpoint never refreshes or invokes a model."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", snapshot_id):
            raise WorkbenchError(400, "snapshot_id_invalid", "invalid snapshot identity")
        package = self._wpem_packages.get(snapshot_id) if full else self._wpem_display_packages.get(snapshot_id)
        if package is None:
            raise WorkbenchError(404, "wpem_evidence_not_current", "proof is no longer the current snapshot")
        return package if full else deepcopy(package)

    QUOTE_HOLD_MS = unsuitable.QUOTE_HOLD_MS
    # capture exceptions of the transport, not of the contract (a failed book read raises
    # one of these when the refresh capture is not partial)
    TRANSIENT_CAPTURE_ERRORS = frozenset({"URLError", "HTTPError", "TimeoutError", "timeout", "ConnectionError",
                                          "ConnectionResetError", "ConnectionAbortedError", "RemoteDisconnected",
                                          "IncompleteRead", "OSError", "DataEngineError"})

    @staticmethod
    def _quote_hold_key(item: Mapping[str, Any]) -> tuple | None:
        disc = item.get("discovery") if isinstance(item, Mapping) and isinstance(item.get("discovery"), Mapping) else {}
        raw = (disc.get("candidate") or {}) if isinstance(disc, Mapping) else {}
        if not raw.get("short_instrument") or not raw.get("long_instrument"):
            return None
        return (
            item.get("side"),
            raw["short_instrument"],
            raw["long_instrument"],
            raw.get("quantity_btc"),
            disc.get("short_delta_target_abs"),
        )

    def _transient_quote_gap(self, item: Mapping[str, Any]) -> tuple[bool, list[str]]:
        """(only transient, codes) of a capture's quote problem; (False, []) for a good capture."""
        if item.get("status") == "error":
            kind = next((r for r in (item.get("review_gate") or {}).get("reasons") or []
                         if r != "candidate_refresh_error"), None)
            return kind in self.TRANSIENT_CAPTURE_ERRORS, ["capture_error:" + str(kind)]
        snapshot = item.get("snapshot") if isinstance(item.get("snapshot"), Mapping) else None
        if item.get("status") != "snapshot" or snapshot is None:
            return False, ["snapshot_missing"]
        quote = (snapshot.get("market") or {}).get("quote") or {}
        transient, genuine = unsuitable.split_quote_gaps(quote.get("gap_reasons") or [], item.get("capture_gaps") or [])
        return (bool(transient) and not genuine), sorted(set(transient + genuine))

    def _apply_display_continuity(
        self,
        shown: Sequence[Mapping[str, Any]],
        now_ms: int,
        *,
        discovered: Mapping[str, Any] | None = None,
        discovery_status: Mapping[str, Any] | None = None,
        fmz_fact: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Attach observation-only display continuity when a live candidate slot is absent or stale.

        Never modifies formal_evidence_eligible, live_lock_eligible, lock_availability, or review_gate;
        continuity items keep snapshot=None so core admission and locking remain strictly gated.
        """
        out: list[dict[str, Any]] = []
        gex = ((((fmz_fact or {}).get("market_facts") or {}).get("space_context") or {}).get("gex_info") or {})
        by_expiry = (self._expiry_gamma or {}).get("by_expiry") if isinstance(self._expiry_gamma, Mapping) else None
        realized = (self._expiry_gamma or {}).get("realized_vol") if isinstance(self._expiry_gamma, Mapping) else None
        for raw_item in shown:
            item = dict(raw_item)
            side = item.get("side")
            snap = item.get("snapshot") if isinstance(item.get("snapshot"), Mapping) else None
            disc = item.get("discovery") if isinstance(item.get("discovery"), Mapping) else {}
            target_ok = _delta_target_matches(
                disc.get("short_delta_target_abs"),
                DISCOVERY_CAPTURE_SCOPE["delta_target"],
            )
            if item.get("status") == "snapshot" and snap is not None and not item.get("held_capture") and target_ok and side in {"put", "call"}:
                contract = snap.get("contract") if isinstance(snap.get("contract"), Mapping) else {}
                expiry_ms = contract.get("expiry_ms")
                short_inst = str(contract.get("short_instrument") or "")
                expiry_token = short_inst.split("-")[1].upper() if len(short_inst.split("-")) >= 2 else None
                val_ms = (snap.get("market") or {}).get("valuation_ts_ms")
                updated_at_ms = int(val_ms) if isinstance(val_ms, int) and not isinstance(val_ms, bool) else int(now_ms)
                try:
                    sp = item.get("spatial_position") or spatial_position.assess(snap)
                except Exception:
                    sp = None
                try:
                    rd = item.get("readings") or candidate_readings.build(
                        item,
                        now_ms=now_ms,
                        by_expiry=by_expiry or {},
                        gex_info=gex,
                        realized_vol=realized,
                        history=self._cycle_start_rows(expiry_ms, now_ms),
                        books=self._book_tops(item),
                    )
                except Exception:
                    rd = item.get("readings")
                try:
                    ev = item.get("exogenous_events") or event_calendar.contract_events(now_ms, expiry_ms)
                except Exception:
                    ev = item.get("exogenous_events")
                compact_snap = {
                    k: deepcopy(snap[k])
                    for k in ("candidate_id", "snapshot_id", "contract", "market", "economics", "liability", "fee")
                    if k in snap
                }
                self._display_last_good_candidates[side] = {
                    "snapshot": compact_snap,
                    "discovery": deepcopy(dict(disc)),
                    "readings": deepcopy(rd),
                    "spatial_position": deepcopy(sp),
                    "exogenous_events": deepcopy(ev),
                    "updated_at_ms": updated_at_ms,
                    "expiry_ms": expiry_ms if isinstance(expiry_ms, int) else None,
                    "expiry_token": expiry_token,
                    "short_delta_target_abs": disc.get("short_delta_target_abs"),
                }
                item.pop("display_continuity", None)
                out.append(item)
                continue

            item["formal_evidence_eligible"] = False
            item["live_lock_eligible"] = False
            if snap is None and side in {"put", "call"}:
                prior = self._display_last_good_candidates.get(side)
                if isinstance(prior, Mapping) and _delta_target_matches(
                    prior.get("short_delta_target_abs"),
                    DISCOVERY_CAPTURE_SCOPE["delta_target"],
                ):
                    prior_exp = prior.get("expiry_ms")
                    expired = bool(isinstance(prior_exp, int) and now_ms >= prior_exp)
                    disc_side = ((discovered or {}).get("candidates") or {}).get(side) if isinstance(discovered, Mapping) else None
                    new_exp = ((disc_side or {}).get("candidate") or {}).get("expiry_ms") if isinstance(disc_side, Mapping) else None
                    if not isinstance(new_exp, int) and isinstance(discovered, Mapping):
                        new_exp = discovered.get("target_expiry_ms")
                    cross_cycle = bool(isinstance(new_exp, int) and isinstance(prior_exp, int) and new_exp != prior_exp)
                    is_prev = expired or cross_cycle
                    up_code = (
                        (item.get("discovery_status") or {}).get("upstream_code")
                        or (discovery_status or {}).get("upstream_code")
                    )
                    reasons = sorted({str(r) for r in ((item.get("review_gate") or {}).get("reasons") or []) if r})
                    if is_prev:
                        mode = "previous_cycle"
                    elif up_code or item.get("status") == "error" or any(
                        "error" in r or r.startswith("upstream_") or "rate_limited" in r or "budget" in r
                        for r in reasons
                    ):
                        mode = "refresh_failed"
                    else:
                        mode = "stale_candidate"
                    item["display_continuity"] = {
                        "mode": mode,
                        "is_previous_cycle": is_prev,
                        "expired": expired,
                        "expiry_ms": prior_exp,
                        "expiry_token": prior.get("expiry_token"),
                        "updated_at_ms": prior["updated_at_ms"],
                        "age_ms": max(0, int(now_ms) - int(prior["updated_at_ms"])),
                        "upstream_code": up_code,
                        "reason_codes": reasons,
                        "formal_evidence_eligible": False,
                        "live_lock_eligible": False,
                        "snapshot": deepcopy(prior["snapshot"]),
                        "discovery": deepcopy(prior.get("discovery")),
                        "readings": deepcopy(prior.get("readings")),
                        "spatial_position": deepcopy(prior.get("spatial_position")),
                        "exogenous_events": deepcopy(prior.get("exogenous_events")),
                    }
            out.append(item)
        return out

    def _hold_transient_quote_gaps(self, candidates: Sequence[Mapping[str, Any]],
                                   now_ms: int) -> tuple[list[dict[str, Any]], set[str]]:
        """The candidates the page shows, and the snapshot ids shown from a held capture.

        A capture whose only problem is plumbing (books read out of step, a failed read) is
        replaced, for display only, by the last good capture of the same contract while that
        is at most QUOTE_HOLD_MS old, marked `held_capture`. A held capture is never locked,
        sampled, or frozen into a case file or a verification: those paths refuse or read
        afresh (as a review request does anyway). Past the window, or with any other gap, the
        newest capture is shown as it is; a plumbing-only gap says how long the quote has been
        out of step (`quote_gap_persistence`), from the last good reading of the contract."""
        shown: list[dict[str, Any]] = []
        held_ids: set[str] = set()
        sides = set()
        for item in candidates:
            item = dict(item)
            side = item.get("side")
            sides.add(side)
            key = self._quote_hold_key(item)
            hold, run = self._quote_holds.get(side), self._quote_gap_runs.get(side)
            if hold is not None and hold["key"] != key:
                self._quote_holds.pop(side)  # the shown contract changed
                hold = None
            if run is not None and run["key"] != key:
                self._quote_gap_runs.pop(side)
                run = None
            transient, codes = self._transient_quote_gap(item)
            if not codes:
                valued = ((item.get("snapshot") or {}).get("market") or {}).get("valuation_ts_ms")
                if key is not None and isinstance(valued, int) and not isinstance(valued, bool):
                    self._quote_holds[side] = {"key": key, "item": deepcopy(item), "valuation_ms": valued}
                self._quote_gap_runs.pop(side, None)
                shown.append(item)
                continue
            if run is None:
                run = {"key": key, "since_ms": now_ms,
                       "last_good_ms": hold["valuation_ms"] if hold is not None else None}
                if key is not None:
                    self._quote_gap_runs[side] = run
            age = now_ms - hold["valuation_ms"] if hold is not None else None
            if transient and age is not None and 0 <= age <= self.QUOTE_HOLD_MS:
                held = deepcopy(hold["item"])
                held["held_capture"] = {"age_ms": age, "since_ms": run["since_ms"], "reason_codes": codes,
                                        "valuation_ts_ms": hold["valuation_ms"], "hold_window_ms": self.QUOTE_HOLD_MS}
                # a review request reads the contract afresh (review_candidate), so the held
                # review gate stays as it was; locking would take this point and is refused
                held["lock_availability"] = {"enabled": False, "reason": "quote_held_not_current"}
                held_ids.add(held["snapshot"]["snapshot_id"])
                shown.append(held)
                continue
            if hold is not None:
                # a real gap, or plumbing past the window: the old reading is no longer shown
                self._quote_holds.pop(side, None)
            if transient:
                start = run["last_good_ms"] if run["last_good_ms"] is not None else run["since_ms"]
                item["quote_gap_persistence"] = {"unsynced_ms": max(0, now_ms - start), "since_ms": run["since_ms"],
                                                 "last_good_ms": run["last_good_ms"], "reason_codes": codes,
                                                 "hold_window_ms": self.QUOTE_HOLD_MS}
            shown.append(item)
        for store_ in (self._quote_holds, self._quote_gap_runs):
            for side in [s for s in store_ if s not in sides]:
                store_.pop(side, None)
        return shown, held_ids

    def _remember_lockable(self, view: dict[str, Any], now_ms: int, *,
                           payloads: Mapping[str, Any] | None = None) -> None:
        raw_payloads = self._locked_payloads if payloads is None else payloads
        """Keep a bounded set of exact displayed inputs across refresh races."""
        shown = self._apply_current_review_availability(
            {**view, "candidates": [dict(item) for item in view.get("candidates") or []]}, now_ms)
        for item, displayed in zip(view.get("candidates") or [], shown.get("candidates") or []):
            snapshot = displayed.get("snapshot")
            if not isinstance(snapshot, Mapping):
                item["lock_availability"] = {"enabled": False, "reason": "snapshot_missing"}
                continue
            snapshot_id = snapshot["snapshot_id"]
            try:
                touched = False
                with self._view_lock:
                    if snapshot_id in self._lockable_points:
                        # An unchanged market repeats the same snapshot id; keep it newest so the
                        # bounded cache does not evict a point a lock is about to sample.
                        self._lockable_points.touch(snapshot_id)
                        touched = True
                if not touched:
                    packet = candidate_asof.build_packet(
                        snapshot, raw_payload=raw_payloads.get(snapshot_id),
                        source_receipts=candidate_asof.collect_source_receipts(snapshot, self.data_engine),
                        interval_ms=max(1, self.config.locked_sample_interval_ms))
                    point = {
                        "candidate": deepcopy(displayed), "packet": packet,
                        "recorded_at_ms": max(now_ms, int(snapshot["market"]["valuation_ts_ms"]))}
                    tops = _extract_book_tops_from_point(point)
                    with self._view_lock:
                        self._lockable_points[snapshot_id] = point
                        self._book_tops_cache[snapshot_id] = tops
                        while len(self._book_tops_cache) > _BOOK_TOPS_CACHE_MAX:
                            self._book_tops_cache.pop(next(iter(self._book_tops_cache)))
                item["lock_availability"] = {"enabled": True, "reason": None}
            except Exception as exc:
                item["lock_availability"] = {"enabled": False, "reason": "packet_validation_failed",
                                             "error_type": type(exc).__name__}
        with self._view_lock:
            while len(self._lockable_points) > 12:
                self._lockable_points.pop(next(iter(self._lockable_points)))

    @staticmethod
    def _locked_binding(contract: Mapping[str, Any]) -> dict[str, Any]:
        # No discovery timestamp: this routing binding must not be ingested as
        # a newly observed default-candidate discovery result.
        return {"selection_origin": "locked_contract", "candidates": {
            contract["side"]: {"status": "candidate", "selection_origin": "locked_contract",
                               "candidate": deepcopy(dict(contract))}}}

    def _capture_locked_point(
        self,
        episode: Mapping[str, Any],
        view: Mapping[str, Any],
        now_ms: int,
        *,
        fast_quote: bool = False,
    ) -> dict[str, Any]:
        contract = episode["contract"]
        fact, gate, projection = {}, {}, None
        if not fast_quote:
            fact = self.latest_fact(now_ms)
            gate = self.space_gate_view(fact, now_ms)
            try:
                # Capture against the current producer rotation.
                projection = self._build_btc_map_projection(now_ms, fact, collect_slow_sources=False)
            except Exception:
                projection = view.get("btc_map_projection")
        sink: dict[str, Any] = {}
        item = self._capture_candidate(
            contract["side"], self._locked_binding(contract), fact, gate, now_ms,
            btc_map_projection=projection, tracking=True, sink=sink, financial_quote=fast_quote)
        if (item.get("snapshot") or {}).get("candidate_id") != episode["candidate_id"]:
            # When the capture itself failed, its error type rides on the exception (not in
            # the HTTP payload); the sampler appends it to the gap reason.
            error = WorkbenchError(409, "locked_quote_unavailable", "original contract capture is unavailable")
            if item.get("status") == "error":
                why = [r for r in ((item.get("review_gate") or {}).get("reasons") or [])
                       if r != "candidate_refresh_error"][:1]
                error.cause = why[0] if why else None
            raise error
        snapshot_id = item["snapshot"]["snapshot_id"]
        if fast_quote:
            return self._build_shadow_lock_point(item, now_ms, sink.get(snapshot_id))
        local_view = self._wpem_view_for_candidate(view, item)
        local_view["space_gate"] = gate
        with self._view_lock:
            had_point = snapshot_id in self._lockable_points
        with self._wpem_lock:
            self._wpem_pinned.add(snapshot_id)
            had_package = snapshot_id in self._wpem_packages
        try:
            # Displayed candidates are cross-section peers only: never re-composed or
            # re-packed from this capture's payloads.
            self._attach_wpem(local_view, max(now_ms, self.clock_ms()), prune=False,
                              pending=dict(sink), only={snapshot_id})
            mine = self._candidate_from_view(local_view, item)
            self._remember_lockable({**local_view, "candidates": [mine]}, max(now_ms, self.clock_ms()), payloads=sink)
        finally:
            with self._wpem_lock:
                self._wpem_pinned.discard(snapshot_id)
        # A capture that is not on the page must not crowd the bounded caches the page's
        # lock and review buttons read.
        with self._view_lock:
            point = self._lockable_points.get(snapshot_id)
            shown = {(entry.get("snapshot") or {}).get("snapshot_id")
                     for entry in (self._current_view or {}).get("candidates") or [] if isinstance(entry, Mapping)}
            if snapshot_id not in shown and not had_point and snapshot_id in self._lockable_points:
                del self._lockable_points[snapshot_id]
        if snapshot_id not in shown and not had_package:
            with self._wpem_lock:
                if snapshot_id in self._wpem_packages:
                    del self._wpem_packages[snapshot_id]
                self._wpem_display_packages.pop(snapshot_id, None)
        if point is None:
            cause = (mine.get("lock_availability") or {}).get("error_type")
            raise WorkbenchError(409, "locked_packet_unavailable" + (":" + cause if cause else ""),
                                 "original contract packet did not validate")
        return self._with_expiry_levels(point)

    def _shadow_slot_lock(self, key: str) -> threading.Lock:
        """Return per-request_key mutex for shadow quote/lock serialization without cross-hand blocking."""
        with self._view_lock:
            lock = self._shadow_key_locks.get(key)
            if lock is None:
                if len(self._shadow_key_locks) > 64:
                    for old_k, old_lock in list(self._shadow_key_locks.items()):
                        if len(self._shadow_key_locks) <= 32:
                            break
                        if not old_lock.locked():
                            self._shadow_key_locks.pop(old_k, None)
                lock = threading.Lock()
                self._shadow_key_locks[key] = lock
            return lock

    @staticmethod
    def _slot_ready_and_fresh(
        slot: Any,
        target_contract: Mapping[str, Any],
        at_ms: int,
    ) -> bool:
        if not isinstance(slot, Mapping) or slot.get("status", "ready") != "ready":
            return False
        if slot.get("contract") != target_contract:
            return False
        snap = slot.get("snapshot")
        point = slot.get("point")
        if not isinstance(snap, Mapping) or not isinstance(point, Mapping):
            return False
        if player_tracking.contract_fields(snap.get("contract") or {}) != target_contract:
            return False
        pt_sid = ((point.get("candidate") or {}).get("snapshot") or {}).get("snapshot_id")
        if pt_sid != slot.get("snapshot_id"):
            return False
        if at_ms >= int(target_contract["expiry_ms"]):
            return False
        try:
            player_tracking.confirm_quote(snap, at_ms)
            return True
        except player_tracking.Blocked:
            return False

    def _with_expiry_levels(self, point: Mapping[str, Any], *, allow_refresh: bool = True) -> Mapping[str, Any]:
        """The point with this expiry's price structure (lock_levels@0.1) beside its frozen
        snapshot, aged against the point's own clock so the same point stays the same point.
        Never raises: without it the point is stored as before."""
        try:
            candidate = point.get("candidate")
            if not isinstance(candidate, Mapping) or isinstance(candidate.get("expiry_levels"), Mapping):
                return point
            snapshot = candidate.get("snapshot") or {}
            at = int(point.get("recorded_at_ms") or snapshot["market"]["valuation_ts_ms"])
            expiry = (snapshot.get("contract") or {}).get("expiry_ms")
            profile = expiry_gamma.for_expiry(self._expiry_gamma, expiry, now_ms=at)
            # a profile computed after this point is not what the market showed then
            if profile and isinstance(profile.get("computed_at_ms"), int) and profile["computed_at_ms"] > at:
                profile = None
            if (
                allow_refresh
                and (profile is None or profile.get("stale"))
                and self.config.expiry_gamma_enabled
                and expiry is not None
            ):
                try:
                    self.refresh_expiry_gamma(now_ms=at, force=True)
                    profile = expiry_gamma.for_expiry(self._expiry_gamma, expiry, now_ms=at)
                    if profile and isinstance(profile.get("computed_at_ms"), int) and profile["computed_at_ms"] > at:
                        profile = None
                except Exception:
                    pass
            facts = (snapshot.get("fact_context") or {}).get("market_facts") or {}
            levels = lock_levels.compact(profile, (facts.get("space_context") or {}).get("gex_info"),
                                         (snapshot.get("data_identity") or {}).get("btc_map"),
                                         now_ms=at, expiry_ms=expiry)
            return {**point, "candidate": {**candidate, "expiry_levels": levels}}
        except Exception:
            return point

    def _build_shadow_lock_point(
        self,
        item: Mapping[str, Any],
        now_ms: int,
        raw_payload: Mapping[str, Any] | None,
    ) -> Mapping[str, Any]:
        """Preserve the quote, raw books and clocks for the existing lock protocol."""
        snapshot = item["snapshot"]
        packet = candidate_asof.build_packet(
            snapshot, raw_payload=raw_payload,
            interval_ms=max(1, self.config.locked_sample_interval_ms),
        )
        return {
            "candidate": deepcopy(item),
            "packet": packet,
            "recorded_at_ms": max(now_ms, int(snapshot["market"]["valuation_ts_ms"])),
        }

    def _lock_ready_point(self, point: Mapping[str, Any]) -> Mapping[str, Any]:
        """The point a lock takes as t0. Since the refresh composes WPEM only for contracts
        already locked (2026-10-15), a displayed point lacks the program's questions and research
        context that every later sample has; compose them now for exactly this snapshot, from
        the raw payload in its own packet. Packet, snapshot and identity stay as displayed. A
        failed composition records nothing and never blocks the lock."""
        candidate = point.get("candidate") if isinstance(point, Mapping) else None
        if isinstance(candidate, Mapping) and "current_questions" not in candidate and self.config.wpem_enabled:
            snapshot_id = (candidate.get("snapshot") or {}).get("snapshot_id")
            try:
                raw = (point.get("packet") or {}).get("raw_payload")
                with self._view_lock:
                    cached = self._current_view
                local_view = self._wpem_view_for_candidate(cached, candidate)
                with self._wpem_lock:
                    self._wpem_pinned.add(snapshot_id)
                try:
                    self._attach_wpem(local_view, self.clock_ms(), prune=False,
                                      pending={snapshot_id: deepcopy(raw)} if isinstance(raw, Mapping) else {},
                                      only={snapshot_id})
                finally:
                    with self._wpem_lock:
                        self._wpem_pinned.discard(snapshot_id)
                composed = self._candidate_from_view(local_view, candidate)
                if composed.get("snapshot") == candidate.get("snapshot") and "current_questions" in composed:
                    point = {**point, "candidate": composed}
            except Exception:
                pass
        return self._with_expiry_levels(point)

    def _refresh_locked_candidates(self, view: dict[str, Any], now_ms: int, *, from_refresh: bool = True) -> None:
        """Reuse the collector and exact contract; page reads never come here."""
        self._locked_refresh_error = None
        try:
            listed = self.locked_candidates.list()
        except locked_store.LockedCandidateError as exc:
            self._locked_refresh_error = exc.code
            return
        episodes = [summary for summary in listed if summary.get("status") == locked_store.ACTIVE]
        live_by_hand: dict[str, dict[str, Any]] = {}
        try:
            _, live_by_hand, _, _, _, _ = self._live_execution_index()
        except Exception:
            live_by_hand = {}
        remaining_active = []
        for summary in episodes:
            hand_id = str(((summary.get("ai_shadow") or {}).get("hand_id") or "")).strip()
            live_match = live_by_hand.get(hand_id) if hand_id else None
            if (
                isinstance(live_match, Mapping)
                and live_match.get("cashflow_settled") is True
                and str(live_match.get("mode") or "").upper() in self.LIVE_MODES
            ):
                try:
                    self.locked_candidates.stop(summary["episode_id"], now_ms=now_ms, stop_reason="live_episode_settled")
                    continue
                except Exception:
                    pass
            remaining_active.append(summary)
        episodes = remaining_active
        # A paused or failed policy is not sampled, but it still ends at expiry, so it is
        # settled and aged out by retention like any other.
        for summary in listed:
            expiry = (summary.get("contract") or {}).get("expiry_ms")
            if (summary.get("status") in {locked_store.PAUSED, locked_store.ERROR}
                    and isinstance(expiry, int) and now_ms >= expiry):
                try:
                    self.locked_candidates.record_gap(summary["episode_id"], now_ms=now_ms,
                        reason="contract_expired_settlement_unverified", expired=True)
                except Exception:
                    pass
        if not from_refresh:
            active_ids = {summary["episode_id"] for summary in episodes}
            self._sampler_marks = {k: v for k, v in self._sampler_marks.items() if k in active_ids}
        captured = {}
        locked_ids = {summary.get("candidate_id") for summary in episodes}
        for item in view.get("candidates") or []:
            snapshot = item.get("snapshot") or {}
            if item.get("held_capture"):
                continue   # an earlier reading shown while the newest is out of step: never a new sample
            if snapshot.get("candidate_id") not in locked_ids:
                continue   # no active lock samples it: do not decode the stored point
            with self._view_lock:
                point = self._lockable_points.get(snapshot.get("snapshot_id"))
            # a refresh point older than one interval is not a new sample for the sampler
            if point and (from_refresh or now_ms - int(point.get("recorded_at_ms") or 0) < self.config.locked_sample_interval_ms):
                captured[snapshot["candidate_id"]] = point
        for episode in episodes:
            episode_id = episode["episode_id"]
            try:
                if now_ms >= episode["contract"]["expiry_ms"]:
                    self.locked_candidates.record_gap(episode_id, now_ms=now_ms,
                        reason="contract_expired_settlement_unverified", expired=True)
                    continue
                # The sampler wakes once per interval; allow it to run a little early so the
                # time a capture itself takes does not push every sample to two intervals.
                interval = max(1, self.config.locked_sample_interval_ms)
                slack = 0 if from_refresh else min(15_000, interval // 4)
                last = episode["last_attempt_at_ms"]
                if not from_refresh:
                    # Captures run one after another; gate on the pass start, not on when the
                    # previous capture of this policy happened to finish.
                    last = min(last, self._sampler_marks.get(episode_id, last))
                if now_ms - last < interval - slack:
                    continue
                if not from_refresh:
                    self._sampler_marks[episode_id] = now_ms
                point = captured.get(episode["candidate_id"])
                if point is None:
                    point = self._capture_locked_point(episode, view, self.clock_ms())
                    captured[episode["candidate_id"]] = point
                point = self._with_expiry_levels(point)
                stored = self.locked_candidates.append(episode_id, point, now_ms=max(now_ms, self.clock_ms()))
                if (stored or {}).get("stale_point") and not from_refresh:
                    # the refreshed point predates this policy's last sample: take a fresh one
                    point = self._capture_locked_point(episode, view, self.clock_ms())
                    stored = self.locked_candidates.append(episode_id, point, now_ms=max(now_ms, self.clock_ms()))
                point_id = (stored or {}).get("point_id") or locked_store._hash(point)
                if ((stored or {}).get("latest_point_id") != point_id
                        or int((stored or {}).get("point_count") or 0) <= int(episode.get("point_count") or 0)):
                    continue  # budget pause or write failure: a gap was recorded, no sample
                metrics = self._warm_series_metrics(episode, point, point_id=point_id)
                if metrics is not None:
                    try:
                        self.locked_candidates.append_series(episode_id, [{
                            "point_id": point_id, "step": None,
                            "recorded_at_ms": point.get("recorded_at_ms"), "metrics": metrics}])
                    except Exception:
                        pass  # the next retention pass backfills it before thinning
            except Exception as exc:
                reason = getattr(exc, "code", None) or "locked_capture_failed:" + type(exc).__name__
                cause = getattr(exc, "cause", None)
                if isinstance(cause, str) and cause and ":" not in reason:
                    reason = f"{reason}:{cause}"  # the page maps the part before ":"
                try:
                    self.locked_candidates.record_gap(episode_id, now_ms=max(now_ms, self.clock_ms()), reason=reason)
                except Exception as write_exc:
                    self._locked_refresh_error = "tracking_state_write_failed:" + type(write_exc).__name__
        if from_refresh:
            self._locked_payloads.clear()

    def normalize_locked_series_once(self) -> dict[str, Any]:
        """Dedupe and sort series files written before the upsert (2026-10-14). Runs once per
        state dir (marker file); originals are copied to series/.bak-<ts>/ first."""
        series_dir = self.locked_candidates.series_dir
        marker = series_dir / ".normalized-20261014"
        report: dict[str, Any] = {"files": 0, "removed": 0, "rewritten": 0}
        if marker.exists() or not series_dir.is_dir():
            return report
        backup = series_dir / (".bak-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.clock_ms() / 1000)))
        for path in sorted(series_dir.glob("lce_*.jsonl")):
            try:
                result = self.locked_candidates.normalize_series(path.stem, backup_dir=backup)
            except Exception as exc:
                report.setdefault("errors", []).append(path.stem + ":" + type(exc).__name__)
                continue
            report["files"] += 1
            report["removed"] += result["removed"]
            report["rewritten"] += result["rewritten"]
        if not report.get("errors"):
            marker.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        if self.chain_audit is not None:
            try:
                self.chain_audit.event("lock_series_normalized", self.clock_ms(), report)
            except Exception:
                pass
        return report

    def sample_locked_once(self, now_ms: int | None = None) -> None:
        """One sampling pass from the latest refreshed view, outside the refresh lock."""
        now = self.clock_ms() if now_ms is None else int(now_ms)
        with self._view_lock:
            view = self._current_view
        if not view:
            return
        with self._locked_sample_lock:
            self._refresh_locked_candidates(view, now, from_refresh=False)
            if now - self._last_compaction_ms >= self.config.locked_compact_interval_ms:
                self._last_compaction_ms = now
                self.compact_locked(now)

    def compact_locked(self, now_ms: int) -> dict[str, Any]:
        """Backfill missing metrics rows, archive ended LIVE/unentered trajectories, then apply retention. Never raises."""
        report: dict[str, Any] = {"at_ms": now_ms, "backfilled": 0, "non_shadow_archived": 0}
        try:
            summaries = self.locked_candidates.list()
            for summary in summaries:
                episode_id = summary.get("episode_id")
                if summary.get("index_error") or not episode_id or isinstance(summary.get("cold_archived_at_ms"), int):
                    continue
                index = self.locked_candidates.episode_observations(episode_id)
                series = self.locked_candidates.read_series(episode_id)
                rows = [r for r in index["observations"] if r.get("kind") == "point" and r.get("point_id")
                        and not r.get("thinned") and not _current_metrics((series.get(r["point_id"]) or {}).get("metrics"))]
                if not rows:
                    continue
                cache = self._series_metrics_cache()
                need = [r["point_id"] for r in rows if not _current_metrics(cache.get(r["point_id"]))]
                if need:
                    baseline = None
                    for point_id, point, _error in self.locked_candidates.iter_points([index["baseline_point_id"], *need]):
                        if point is None:
                            continue
                        if baseline is None and point_id == index["baseline_point_id"]:
                            baseline = point
                        if baseline is not None and point_id in need:
                            try:
                                metrics = locked_compare.point_metrics(point, baseline)
                            except Exception:
                                continue
                            with self._series_lock:
                                cache[point_id] = metrics
                out = [{"point_id": r["point_id"], "step": r.get("step"), "recorded_at_ms": r.get("recorded_at_ms"),
                        "metrics": cache[r["point_id"]]} for r in rows if _current_metrics(cache.get(r["point_id"]))]
                self.locked_candidates.append_series(episode_id, out)
                report["backfilled"] += len(out)
            dossier_root = self.config.shadow_dossier_root
            if dossier_root is not None:
                try:
                    exec_status, by_hand_id, _, _, _, all_live_by_hand = self._live_execution_index()
                    _, settled_ledger_ok = self._read_settled_ledger_checked()
                    if self.config.exec_status_path is None:
                        live_index_ok = False
                    else:
                        live_index_ok = bool(
                            settled_ledger_ok
                            and exec_contracts.is_healthy_live_exec_status(
                                exec_status,
                                now_ms=int(self.clock_ms()),
                                default_stale_after_ms=self.config.exec_stale_after_ms,
                            )
                        )
                    live_protected_hands: set[Any] = set(by_hand_id.keys())
                    for k, row in all_live_by_hand.items():
                        if not isinstance(row, Mapping):
                            continue
                        is_settled_zero_fill = (
                            row.get("cashflow_settled") is True
                            and row.get("has_real_fill") is not True
                            and row.get("terminal_outcome") == "ABORTED_ZERO_FILL"
                        )
                        if not is_settled_zero_fill:
                            live_protected_hands.add(k)
                except Exception:
                    live_protected_hands = set()
                    live_index_ok = False
                dossiers_obj = None
                for summary in summaries:
                    episode_id = summary.get("episode_id")
                    origin = summary.get("ai_shadow") if isinstance(summary.get("ai_shadow"), Mapping) else None
                    if (summary.get("index_error") or not episode_id or origin is None
                            or summary.get("status") not in {locked_store.STOPPED, locked_store.EXPIRED}
                            or isinstance(summary.get("cold_archived_at_ms"), int)):
                        continue
                    try:
                        if player_tracking.ensure_terminal_archive(dossier_root, summary):
                            continue
                        did, hid = origin.get("dossier_id"), origin.get("hand_id")
                        if not did or not hid:
                            continue
                        hand = player_tracking.hand_path(dossier_root, did, hid)
                        if player_tracking._valid_live_settlement(hand) is not None:
                            basis = "LIVE_EXECUTION_SETTLED"
                        else:
                            exp_ms = (summary.get("contract") or {}).get("expiry_ms") if isinstance(summary.get("contract"), Mapping) else None
                            is_unentered_expired = (
                                summary.get("status") == locked_store.EXPIRED
                                or (summary.get("status") == locked_store.STOPPED and isinstance(exp_ms, int) and now_ms >= exp_ms)
                            )
                            if (live_index_ok and is_unentered_expired
                                    and (did, hid) not in live_protected_hands and hid not in live_protected_hands
                                    and player_tracking._has_official_outcome(hand.parent.parent)):
                                basis = "UNENTERED_EXPIRED_OFFICIAL"
                            else:
                                continue
                        pt_budget = max(2, int(summary.get("point_count") or 0) + 10, self.config.locked_max_samples)
                        series_res = self.locked_candidate_series(episode_id, max_points=pt_budget)
                        t0_point = self.locked_candidates.read_point(summary["t0_baseline_point_id"])
                        exported = {
                            "episode": series_res["episode"],
                            "point": t0_point,
                            "points": series_res["points"],
                            "gaps": series_res["gaps"],
                            "thinned": series_res["thinned"],
                            "unreadable_points": series_res["unreadable_points"],
                            "settlement": series_res.get("settlement"),
                        }
                        if dossiers_obj is None:
                            dossiers_obj = player_tracking.dossier.Dossiers(dossier_root, clock=lambda: now_ms)
                        player_tracking.publish_non_shadow_trajectory_archive(
                            dossiers_obj, hand, exported, archive_basis=basis, now_ms=now_ms
                        )
                        report["non_shadow_archived"] += 1
                    except PermissionError:
                        report["non_shadow_archive_skipped_ro"] = report.get("non_shadow_archive_skipped_ro", 0) + 1
                        continue
                    except Exception as exc:
                        report.setdefault("non_shadow_archive_errors", []).append(f"{episode_id}:{type(exc).__name__}")
                        continue
            report.update(self.locked_candidates.compact(
                now_ms, series_current=lambda row: _current_metrics((row or {}).get("metrics")),
                shadow_archived=lambda episode: self.config.shadow_dossier_root is not None
                and player_tracking.ensure_terminal_archive(self.config.shadow_dossier_root, episode)))
        except Exception as exc:
            report["error"] = type(exc).__name__
        self._last_compaction = report
        if self.chain_audit is not None and (report.get("deleted_files") or report.get("dropped_episodes") or report.get("error")):
            try:
                self.chain_audit.event("lock_retention", now_ms, report)
            except Exception:
                pass
        return report

    def locked_retention_policy(self) -> dict[str, Any]:
        policy = dict(locked_store.RETENTION_DEFAULTS)
        return {**policy, "compact_interval_ms": self.config.locked_compact_interval_ms,
                "last_compaction": deepcopy(self._last_compaction)}

    LOCK_FLAT_USD = 10.0
    LIVE_MODES = exec_contracts.LIVE_PRODUCTION_MODES

    @staticmethod
    def _exec_float(value: Any) -> float | None:
        if isinstance(value, bool) or value is None:
            return None
        try:
            num = float(value)
        except (TypeError, ValueError):
            return None
        return num if math.isfinite(num) else None

    @staticmethod
    def _exec_int(value: Any) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    @staticmethod
    def _parse_strike_from_instrument(instrument_name: Any) -> float | None:
        if not isinstance(instrument_name, str):
            return None
        parts = instrument_name.strip().split("-")
        if len(parts) >= 4:
            try:
                num = float(parts[2])
                return num if math.isfinite(num) else None
            except ValueError:
                return None
        return None

    @classmethod
    def _ep_exec_mode(cls, ep: Mapping[str, Any], default_mode: Any = None) -> str:
        raw = ep.get("mode") or ep.get("env") or default_mode
        return str(raw or "").strip().upper()

    @classmethod
    def _is_mainnet_filled_exec(cls, summary: Mapping[str, Any]) -> bool:
        mode = str(summary.get("mode") or "").strip().upper()
        env = str(summary.get("env") or "").strip().upper()
        if mode not in cls.LIVE_MODES and env not in cls.LIVE_MODES:
            return False
        ep_f = cls._exec_float(summary.get("ep_filled_btc")) or 0.0
        es_f = cls._exec_float(summary.get("es_filled_btc")) or 0.0
        matched = cls._exec_float(summary.get("matched_qty_btc")) or 0.0
        return ep_f > 0 or es_f > 0 or matched > 0

    def _read_settled_ledger_checked(self) -> tuple[dict[str, Any], bool]:
        """Read sibling settled_ledger.json (read-only) with explicit integrity flag and stat cache; never raises."""
        empty: dict[str, Any] = {"schema": "astra_exec_settled_ledger@1.0.0", "episodes": []}
        status_path = self.config.exec_status_path
        if status_path is None:
            return empty, True
        ledger_path = status_path.parent / "settled_ledger.json"
        try:
            st = ledger_path.stat()
            key: Any = (st.st_size, st.st_mtime_ns)
        except OSError:
            return empty, True
        with self._exec_file_cache_lock:
            hit = self._exec_settled_ledger_cache
            if hit is not None and hit[0] == key:
                return deepcopy(hit[1]), True
        try:
            data = json.loads(ledger_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return empty, False
        if not isinstance(data, Mapping) or not isinstance(data.get("episodes"), list):
            return empty, False
        parsed = {
            "schema": data.get("schema") or "astra_exec_settled_ledger@1.0.0",
            "episodes": [dict(ep) for ep in data["episodes"] if isinstance(ep, Mapping)],
        }
        with self._exec_file_cache_lock:
            self._exec_settled_ledger_cache = (key, deepcopy(parsed))
        return parsed, True

    def _read_settled_ledger(self) -> dict[str, Any]:
        """Read sibling settled_ledger.json (read-only); never raises."""
        ledger, _ = self._read_settled_ledger_checked()
        return ledger

    @classmethod
    def _summarize_live_execution(cls, raw_ep: Mapping[str, Any], *, default_mode: Any = None) -> dict[str, Any]:
        ledger = raw_ep.get("ledger") if isinstance(raw_ep.get("ledger"), Mapping) else {}
        entry = ledger.get("entry") if isinstance(ledger.get("entry"), Mapping) else {}
        acct = ledger.get("accounting") if isinstance(ledger.get("accounting"), Mapping) else {}
        val_raw = acct.get("valuation") if isinstance(acct.get("valuation"), Mapping) else raw_ep.get("valuation")
        valuation = deepcopy(dict(val_raw)) if isinstance(val_raw, Mapping) else None

        ep_filled = cls._exec_float(entry.get("ep_filled_btc"))
        if ep_filled is None:
            ep_filled = cls._exec_float(raw_ep.get("ep_filled_btc"))
        es_filled = cls._exec_float(entry.get("es_filled_btc"))
        if es_filled is None:
            es_filled = cls._exec_float(raw_ep.get("es_filled_btc"))
        matched_qty = cls._exec_float(entry.get("matched_qty_btc"))
        if matched_qty is None:
            matched_qty = cls._exec_float(raw_ep.get("matched_qty_btc"))
        matched_net_credit = cls._exec_float(entry.get("matched_net_credit_btc"))
        if matched_net_credit is None:
            matched_net_credit = cls._exec_float(raw_ep.get("matched_net_credit_btc"))
        unmatched_prot_qty = cls._exec_float(entry.get("unmatched_prot_qty_btc"))
        if unmatched_prot_qty is None:
            unmatched_prot_qty = cls._exec_float(raw_ep.get("unmatched_prot_qty_btc"))
        unmatched_prot_cost = cls._exec_float(entry.get("unmatched_prot_cost_btc"))
        if unmatched_prot_cost is None:
            unmatched_prot_cost = cls._exec_float(acct.get("unmatched_prot_cost_btc"))
        if unmatched_prot_cost is None:
            unmatched_prot_cost = cls._exec_float(raw_ep.get("unmatched_prot_cost_btc"))

        realized_pnl = cls._exec_float(acct.get("episode_total_realized_pnl_btc"))
        if realized_pnl is None:
            realized_pnl = cls._exec_float(raw_ep.get("realized_pnl_btc"))
        if realized_pnl is None:
            realized_pnl = cls._exec_float(acct.get("realized_closed_pnl_btc"))
        realized_closed = cls._exec_float(acct.get("realized_closed_pnl_btc"))
        if realized_closed is None:
            realized_closed = cls._exec_float(raw_ep.get("realized_closed_pnl_btc"))

        u_mark = cls._exec_float(acct.get("unrealized_mark_pnl_btc"))
        u_exec = cls._exec_float(acct.get("unrealized_executable_pnl_btc"))
        t_mark = cls._exec_float(acct.get("total_mtm_mark_pnl_btc"))
        t_exec = cls._exec_float(acct.get("total_mtm_executable_pnl_btc"))
        actual_fees = cls._exec_float(acct.get("actual_fees_btc"))
        if actual_fees is None:
            actual_fees = cls._exec_float(raw_ep.get("actual_fees_btc"))
        settlement_pnl = cls._exec_float(acct.get("settlement_pnl_btc"))
        if settlement_pnl is None:
            settlement_pnl = cls._exec_float(raw_ep.get("settlement_pnl_btc"))
        cashflow = cls._exec_float(acct.get("cashflow_btc"))
        if cashflow is None:
            cashflow = cls._exec_float(raw_ep.get("cashflow_btc"))
        open_entry_credit = cls._exec_float(acct.get("open_entry_credit_btc"))

        entry_started_at_ms = cls._exec_int(raw_ep.get("entry_started_at_ms")) or cls._exec_int(entry.get("entry_started_at_ms"))
        if entry_started_at_ms is None:
            times: list[int] = []
            for row in (ledger.get("trades") or raw_ep.get("trades") or []):
                if isinstance(row, Mapping):
                    for k in ("timestamp_ms", "ts_ms", "timestamp", "executed_at_ms", "recorded_at_ms"):
                        v = cls._exec_int(row.get(k))
                        if v is not None:
                            times.append(v)
            for row in (raw_ep.get("commands") or []):
                if isinstance(row, Mapping):
                    for k in ("filled_at_ms", "created_at_ms", "submitted_at_ms"):
                        v = cls._exec_int(row.get(k))
                        if v is not None:
                            times.append(v)
            if times:
                entry_started_at_ms = min(times)
        if entry_started_at_ms is None:
            entry_started_at_ms = cls._exec_int(raw_ep.get("created_at_ms"))

        short_inst = raw_ep.get("short_instrument")
        long_inst = raw_ep.get("long_instrument")
        short_strike = cls._exec_float(raw_ep.get("short_strike_usd"))
        if short_strike is None:
            short_strike = cls._parse_strike_from_instrument(short_inst)
        long_strike = cls._exec_float(raw_ep.get("long_strike_usd"))
        if long_strike is None:
            long_strike = cls._parse_strike_from_instrument(long_inst)
        entry_spot = cls._exec_float(raw_ep.get("entry_spot_usd"))
        if entry_spot is None:
            entry_spot = cls._exec_float(entry.get("entry_spot_usd"))

        mode_str = str(raw_ep.get("mode") or default_mode or "").strip().upper() or None
        env_str = str(raw_ep.get("env") or "").strip().upper() or None
        has_real_fill = bool(raw_ep.get("has_real_fill")) or (
            (ep_filled or 0.0) > 0 or (es_filled or 0.0) > 0 or (matched_qty or 0.0) > 0
        )
        decision = raw_ep.get("decision") if isinstance(raw_ep.get("decision"), Mapping) else {}
        decided_at = cls._exec_int(raw_ep.get("decided_at_ms")) or cls._exec_int(decision.get("decided_at_ms"))

        return {
            "exec_episode_id": raw_ep.get("episode_id"),
            "hand_id": raw_ep.get("hand_id"),
            "dossier_id": raw_ep.get("dossier_id"),
            "p5_episode_id": raw_ep.get("p5_episode_id"),
            "mode": mode_str,
            "env": env_str,
            "phase": raw_ep.get("phase"),
            "cashflow_settled": raw_ep.get("cashflow_settled"),
            "short_liability_cleared": raw_ep.get("short_liability_cleared"),
            "inventory_cleared": raw_ep.get("inventory_cleared"),
            "ep_filled_btc": ep_filled,
            "es_filled_btc": es_filled,
            "matched_qty_btc": matched_qty,
            "has_real_fill": has_real_fill,
            "short_pos_btc": raw_ep.get("short_pos_btc"),
            "prot_pos_btc": raw_ep.get("prot_pos_btc"),
            "matched_net_credit_btc": matched_net_credit,
            "open_entry_credit_btc": open_entry_credit,
            "unmatched_prot_qty_btc": unmatched_prot_qty,
            "unmatched_prot_cost_btc": unmatched_prot_cost,
            "realized_pnl_btc": realized_pnl,
            "realized_closed_pnl_btc": realized_closed,
            "unrealized_mark_pnl_btc": u_mark,
            "unrealized_executable_pnl_btc": u_exec,
            "total_mtm_mark_pnl_btc": t_mark,
            "total_mtm_executable_pnl_btc": t_exec,
            "actual_fees_btc": actual_fees,
            "settlement_pnl_btc": settlement_pnl,
            "cashflow_btc": cashflow,
            "valuation": valuation,
            "entry": deepcopy(dict(entry)) if entry else {},
            "tp": deepcopy(dict(raw_ep["tp"])) if isinstance(raw_ep.get("tp"), Mapping) else None,
            "revoke": deepcopy(dict(raw_ep["revoke"])) if isinstance(raw_ep.get("revoke"), Mapping) else None,
            "residual": deepcopy(dict(raw_ep["residual"])) if isinstance(raw_ep.get("residual"), Mapping) else None,
            "terminal_outcome": raw_ep.get("terminal_outcome"),
            "actual_exit_reason": raw_ep.get("actual_exit_reason"),
            "exit_latch_reason": raw_ep.get("exit_latch_reason"),
            "entry_closure_reason": raw_ep.get("entry_closure_reason"),
            "entry_attempts": raw_ep.get("entry_attempts"),
            "orders_submitted": raw_ep.get("orders_submitted"),
            "has_real_order": raw_ep.get("has_real_order"),
            "entry_diag": deepcopy(dict(raw_ep["entry_diag"])) if isinstance(raw_ep.get("entry_diag"), Mapping) else None,
            "entry_started_at_ms": entry_started_at_ms,
            "updated_at_ms": cls._exec_int(raw_ep.get("updated_at_ms")),
            "entry_spot_usd": entry_spot,
            "step_notes": deepcopy(raw_ep.get("step_notes")) if raw_ep.get("step_notes") is not None else None,
            "side": raw_ep.get("side"),
            "short_instrument": short_inst,
            "long_instrument": long_inst,
            "short_strike_usd": short_strike,
            "long_strike_usd": long_strike,
            "expiry_ms": cls._exec_int(raw_ep.get("expiry_ms")),
            "decided_at_ms": decided_at,
            "target_qty_btc": cls._exec_float(raw_ep.get("target_qty_btc")),
            "m1_status": deepcopy(dict(raw_ep["m1_status"])) if isinstance(raw_ep.get("m1_status"), Mapping) else None,
            "m1_summary": deepcopy(dict(raw_ep["m1_summary"])) if isinstance(raw_ep.get("m1_summary"), Mapping) else None,
            "alerts": list(raw_ep.get("alerts") or []) if isinstance(raw_ep.get("alerts"), list) else [],
            "observations": deepcopy(dict(raw_ep["observations"])) if isinstance(raw_ep.get("observations"), Mapping) else (deepcopy(dict(ledger["observations"])) if isinstance(ledger.get("observations"), Mapping) else None),
            "p5_status": deepcopy(dict(raw_ep["p5_status"])) if isinstance(raw_ep.get("p5_status"), Mapping) else None,
        }

    def _live_execution_index(
        self, exec_status: Mapping[str, Any] | None = None
    ) -> tuple[dict[str, Any], dict[Any, dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[Any, dict[str, Any]]]:
        """Single-source join index across public_status.json (active + history) and settled_ledger.json."""
        status = dict(exec_status) if exec_status is not None else self._read_public_exec_status()
        settled = self._read_settled_ledger()
        default_mode = status.get("mode")

        raw_by_exec_id: dict[str, dict[str, Any]] = {}
        # Settled ledger first (has full ledger, trades, commands, two_stage_settlement)
        for ep in settled.get("episodes") or []:
            if isinstance(ep, Mapping) and ep.get("episode_id"):
                raw_by_exec_id[str(ep["episode_id"])] = deepcopy(dict(ep))
        # History episodes merge (preferring settled_ledger's fuller structures where present)
        for ep in status.get("history_episodes") or []:
            if not isinstance(ep, Mapping) or not ep.get("episode_id"):
                continue
            eid = str(ep["episode_id"])
            if eid in raw_by_exec_id:
                merged = dict(ep)
                merged.update({k: v for k, v in raw_by_exec_id[eid].items() if v is not None})
                raw_by_exec_id[eid] = merged
            else:
                raw_by_exec_id[eid] = deepcopy(dict(ep))
        # Active episode always takes precedence
        active_ep = status.get("active_episode")
        if isinstance(active_ep, Mapping) and active_ep.get("episode_id"):
            raw_by_exec_id[str(active_ep["episode_id"])] = deepcopy(dict(active_ep))

        by_exec_id: dict[str, dict[str, Any]] = {}
        mainnet_filled_episodes: list[dict[str, Any]] = []
        by_hand_id: dict[Any, dict[str, Any]] = {}
        all_live_by_hand: dict[Any, dict[str, Any]] = {}

        def _put_hand(target: dict[Any, dict[str, Any]], summary: dict[str, Any]) -> None:
            hid = summary.get("hand_id")
            did = summary.get("dossier_id")
            if not hid:
                return
            keys = [(did, hid), hid] if did else [hid]
            for key in keys:
                prev = target.get(key)
                if prev is None:
                    target[key] = summary
                    continue
                prev_active = prev.get("cashflow_settled") is not True
                cur_active = summary.get("cashflow_settled") is not True
                prev_ts = prev.get("updated_at_ms") or prev.get("entry_started_at_ms") or 0
                cur_ts = summary.get("updated_at_ms") or summary.get("entry_started_at_ms") or 0
                if (cur_active and not prev_active) or (cur_active == prev_active and cur_ts >= prev_ts):
                    target[key] = summary

        for eid, raw_ep in raw_by_exec_id.items():
            if not isinstance(raw_ep.get("entry_diag"), Mapping):
                ep_f = self._exec_float(raw_ep.get("ep_filled_btc"))
                es_f = self._exec_float(raw_ep.get("es_filled_btc"))
                zero_fill = raw_ep.get("terminal_outcome") == "ABORTED_ZERO_FILL" or (
                    (ep_f == 0.0 and es_f == 0.0) and raw_ep.get("cashflow_settled") is True
                )
                status_p = self.config.exec_status_path
                if zero_fill and status_p is not None and raw_ep.get("episode_id"):
                    try:
                        diag_rec = exec_contracts.load_entry_diag_from_evidence(
                            evidence_dir=status_p.parent / "evidence",
                            episode_id=str(raw_ep["episode_id"]),
                            created_at_ms=self._exec_int(raw_ep.get("created_at_ms")) or 0,
                            closed_at_ms=self._exec_int(raw_ep.get("entry_closed_at_ms")) or self._exec_int(raw_ep.get("updated_at_ms")),
                            side=str(raw_ep.get("side") or "put"),
                            short_instrument=str(raw_ep.get("short_instrument") or ""),
                            long_instrument=str(raw_ep.get("long_instrument") or ""),
                            short_strike_usd=exec_contracts.D(str(raw_ep.get("short_strike_usd") or "0")),
                            long_strike_usd=exec_contracts.D(str(raw_ep.get("long_strike_usd") or "0")),
                            expiry_ms=self._exec_int(raw_ep.get("expiry_ms")) or 0,
                            target_qty_btc=exec_contracts.D(str(raw_ep.get("target_qty_btc") or "0.1")),
                            min_net_credit_per_btc=exec_contracts.D("0.0008"),
                            max_zero_rec_ep_outlay_btc=exec_contracts.D(str(raw_ep.get("max_zero_rec_ep_outlay_btc") or "0.0006")),
                            entry_closure_reason=raw_ep.get("entry_closure_reason"),
                            terminal_outcome=raw_ep.get("terminal_outcome"),
                            entry_attempts=self._exec_int(raw_ep.get("entry_attempts")) or 0,
                            orders_submitted=self._exec_int(raw_ep.get("orders_submitted")) or len(raw_ep.get("commands") or ()),
                        )
                        if diag_rec:
                            raw_ep["entry_diag"] = diag_rec
                    except Exception:
                        pass
            summary = self._summarize_live_execution(raw_ep, default_mode=default_mode)
            by_exec_id[eid] = summary
            mode = str(summary.get("mode") or "").upper()
            env = str(summary.get("env") or "").upper()
            if mode in self.LIVE_MODES or env in self.LIVE_MODES:
                _put_hand(all_live_by_hand, summary)
            if self._is_mainnet_filled_exec(summary):
                mainnet_filled_episodes.append(summary)
                _put_hand(by_hand_id, summary)

        mainnet_filled_episodes.sort(
            key=lambda item: (item.get("entry_started_at_ms") or item.get("updated_at_ms") or 0),
            reverse=True,
        )
        return status, by_hand_id, mainnet_filled_episodes, by_exec_id, raw_by_exec_id, all_live_by_hand

    @staticmethod
    def _is_v2_plan_id(plan_id: Any) -> bool:
        if not isinstance(plan_id, str):
            return False
        m = re.fullmatch(r"daily_r16@(\d+)", plan_id.strip())
        return bool(m and int(m.group(1)) >= 5)

    @staticmethod
    def _inverse_breakeven_usd(side: Any, short_strike: float | None, credit_per_btc: float | None) -> float | None:
        if short_strike is None or short_strike <= 0 or credit_per_btc is None or credit_per_btc <= 0:
            return None
        s = str(side or "").strip().lower()
        if s == "call":
            denom = 1.0 - credit_per_btc
            return round(short_strike / denom, 2) if denom > 0 else None
        if s == "put":
            return round(short_strike / (1.0 + credit_per_btc), 2)
        return None

    def _resolve_usdt_conversion_rate(
        self,
        exec_status: Mapping[str, Any] | None = None,
        *,
        val: Mapping[str, Any] | None = None,
        fallback_spot: float | None = None,
    ) -> dict[str, Any]:
        """Resolve verifiable BTC->USDT rate with explicit source & timestamp (prefers fresh Binance BTCUSDT)."""
        now_ms = int(self.clock_ms())
        try:
            fact = self.latest_fact(now_ms)
        except Exception:
            fact = None
        if isinstance(fact, Mapping):
            f_px = self._exec_float(fact.get("current_price_usd"))
            f_ts = self._exec_int(fact.get("observation_end_ms") or fact.get("snapshot_ts_ms") or fact.get("asof_ms"))
            f_src = str(fact.get("price_source") or fact.get("source") or "").lower()
            is_fresh = f_ts is not None and 0 <= (now_ms - f_ts) <= 600_000
            if f_px is not None and f_px > 0 and is_fresh and ("deribit" not in f_src):
                return {
                    "rate": round(f_px, 4),
                    "rate_asof_ms": f_ts,
                    "rate_source": "binance_btcusdt",
                    "rate_label": "BTC/USDT",
                    "quote_ccy": "USDT",
                    "is_proxy": False,
                    "rate_stale": False,
                }
        val_m = val if isinstance(val, Mapping) else {}
        acct_m = (exec_status or {}).get("account") if isinstance((exec_status or {}).get("account"), Mapping) else {}
        idx_px = self._exec_float(val_m.get("spot_usd")) or self._exec_float(acct_m.get("spot_usd"))
        idx_ts = (
            self._exec_int(val_m.get("valuation_asof_ms"))
            or self._exec_int((exec_status or {}).get("updated_at_ms"))
            or self._exec_int(acct_m.get("asof_ms"))
        )
        if idx_px is not None and idx_px > 0:
            return {
                "rate": round(idx_px, 4),
                "rate_asof_ms": idx_ts,
                "rate_source": "deribit_btc_usd_index_proxy",
                "rate_label": "Deribit BTC/USD 指数（≈USDT）",
                "quote_ccy": "USDT",
                "is_proxy": True,
                "rate_stale": bool(idx_ts is not None and (now_ms - idx_ts) > 600_000),
            }
        if fallback_spot is not None and fallback_spot > 0:
            return {
                "rate": round(fallback_spot, 4),
                "rate_asof_ms": idx_ts,
                "rate_source": "entry_spot_fallback",
                "rate_label": "入场参考指数（≈USDT）",
                "quote_ccy": "USDT",
                "is_proxy": True,
                "rate_stale": True,
            }
        return {
            "rate": None,
            "rate_asof_ms": None,
            "rate_source": "unavailable",
            "rate_label": "换算价缺失",
            "quote_ccy": "USDT",
            "is_proxy": True,
            "rate_stale": True,
        }

    def _live_outcome(self, live_summary: Mapping[str, Any], exec_status: Mapping[str, Any]) -> dict[str, Any]:
        val = live_summary.get("valuation") if isinstance(live_summary.get("valuation"), Mapping) else {}
        conv = self._resolve_usdt_conversion_rate(
            exec_status,
            val=val,
            fallback_spot=self._exec_float(live_summary.get("entry_spot_usd")),
        )
        spot = self._exec_float(val.get("spot_usd")) or self._exec_float(live_summary.get("entry_spot_usd"))
        conv_rate = self._exec_float(conv.get("rate"))
        realized = self._exec_float(live_summary.get("realized_pnl_btc"))
        realized_closed = self._exec_float(live_summary.get("realized_closed_pnl_btc"))
        if realized_closed is None and realized is not None and live_summary.get("short_liability_cleared") is True:
            realized_closed = realized
        u_mark = self._exec_float(live_summary.get("unrealized_mark_pnl_btc"))
        u_exec = self._exec_float(live_summary.get("unrealized_executable_pnl_btc"))
        # Authoritative BTC ledger already deducts matched EP cost & all fees inside realized_closed_pnl_btc;
        # total_mtm = realized_closed + unrealized (NEVER add matched_net_credit_btc or subtract fees again).
        t_mark = self._exec_float(live_summary.get("total_mtm_mark_pnl_btc"))
        if t_mark is None and realized_closed is not None and u_mark is not None:
            t_mark = round(realized_closed + u_mark, 8)
        t_exec = self._exec_float(live_summary.get("total_mtm_executable_pnl_btc"))
        if t_exec is None and realized_closed is not None and u_exec is not None:
            t_exec = round(realized_closed + u_exec, 8)
        stale = bool(val.get("stale")) or bool(exec_status.get("stale"))
        missing_reasons = list(val.get("missing_reasons") or []) if isinstance(val.get("missing_reasons"), list) else []
        prot_pos = self._exec_float(live_summary.get("prot_pos_btc")) or 0.0
        short_pos = self._exec_float(live_summary.get("short_pos_btc")) or 0.0
        long_bid_empty = (
            bool(val["long_bid_empty"])
            if "long_bid_empty" in val
            else bool(prot_pos > 0 and val.get("long_bid_btc") is None and val.get("long_mark_btc") is not None)
        )
        short_ask_empty = (
            bool(val["short_ask_empty"])
            if "short_ask_empty" in val
            else bool(short_pos > 0 and val.get("short_ask_btc") is None and val.get("short_mark_btc") is not None)
        )
        exec_quote_state = val.get("executable_quote_state") or (
            "NO_EXECUTABLE_BID" if long_bid_empty
            else "NO_EXECUTABLE_ASK" if short_ask_empty
            else "QUOTED" if u_exec is not None
            else "UNAVAILABLE"
        )
        def _to_usdt(v: float | None) -> float | None:
            return round(v * conv_rate, 4) if (v is not None and conv_rate is not None and conv_rate > 0) else None

        out: dict[str, Any] = {
            "verdict": None,
            "basis": None,
            "flat_band_usd": self.LOCK_FLAT_USD,
            "pnl_btc": None,
            "pnl_usdt": None,
            "realized_pnl_btc": realized,
            "realized_pnl_usdt": _to_usdt(realized),
            "realized_closed_pnl_btc": realized_closed,
            "realized_closed_pnl_usdt": _to_usdt(realized_closed),
            "unrealized_mark_pnl_btc": u_mark,
            "unrealized_mark_pnl_usdt": _to_usdt(u_mark),
            "unrealized_executable_pnl_btc": u_exec,
            "unrealized_executable_pnl_usdt": _to_usdt(u_exec),
            "total_mtm_mark_pnl_btc": t_mark,
            "total_mtm_mark_pnl_usdt": _to_usdt(t_mark),
            "total_mtm_executable_pnl_btc": t_exec,
            "total_mtm_executable_pnl_usdt": _to_usdt(t_exec),
            "long_bid_empty": long_bid_empty,
            "short_ask_empty": short_ask_empty,
            "executable_quote_state": exec_quote_state,
            "usdt_conversion": conv,
            "valuation_asof_ms": self._exec_int(val.get("valuation_asof_ms")) or live_summary.get("updated_at_ms"),
            "valuation_stale": stale,
            "missing_reasons": missing_reasons,
        }
        has_realized_closed = realized_closed is not None and abs(realized_closed) > 1e-12
        pnl_btc: float | None = None
        if live_summary.get("cashflow_settled") is True:
            if realized is not None:
                out["basis"] = "live_realized"
                pnl_btc = realized
            else:
                out["basis"] = "live_valuation_missing"
        elif stale:
            out["basis"] = "live_valuation_stale"
        else:
            pref = str(val.get("preferred_basis") or "").upper()
            if pref.startswith("EXECUTABLE") and u_exec is not None:
                if has_realized_closed and t_exec is not None:
                    out["basis"] = "live_total_mtm_executable"
                    pnl_btc = t_exec
                else:
                    out["basis"] = "live_unrealized_executable"
                    pnl_btc = u_exec
            elif u_mark is not None:
                if has_realized_closed and t_mark is not None:
                    out["basis"] = "live_total_mtm_mark"
                    pnl_btc = t_mark
                else:
                    out["basis"] = "live_unrealized_mark"
                    pnl_btc = u_mark
            elif u_exec is not None:
                if has_realized_closed and t_exec is not None:
                    out["basis"] = "live_total_mtm_executable"
                    pnl_btc = t_exec
                else:
                    out["basis"] = "live_unrealized_executable"
                    pnl_btc = u_exec
            elif has_realized_closed:
                out["basis"] = "live_realized_partial"
                pnl_btc = realized_closed
            else:
                out["basis"] = "live_valuation_missing"
        out["pnl_btc"] = pnl_btc
        out["pnl_usdt"] = _to_usdt(pnl_btc)
        if pnl_btc is not None:
            ref_px = conv_rate if (conv_rate is not None and conv_rate > 0) else spot
            if ref_px is not None and ref_px > 0:
                usd_val = pnl_btc * ref_px
                out["verdict"] = ("flat" if abs(usd_val) <= self.LOCK_FLAT_USD
                                  else "profit" if usd_val > 0 else "loss")
            else:
                out["verdict"] = "flat" if pnl_btc == 0 else ("profit" if pnl_btc > 0 else "loss")
        return out

    def _load_exec_hand_enrichment(
        self,
        summary: Mapping[str, Any],
        *,
        include_series: bool = False,
    ) -> dict[str, Any]:
        """Read-only enrichment for V2.2+ direct-sealed exec_* episodes from frozen dossier & m1_history."""
        out: dict[str, Any] = {
            "ai_shadow_extra": {},
            "frozen": {},
            "m1_history": None,
            "objective_evidence": [],
            "historical_reviews": [],
        }
        exec_id = str(summary.get("exec_episode_id") or "").strip()
        did = summary.get("dossier_id")
        hid = summary.get("hand_id")
        side = str(summary.get("side") or "").strip().lower()
        root = self.config.shadow_dossier_root
        hand_dir: Path | None = None
        if root is not None and isinstance(did, str) and did and isinstance(hid, str) and hid:
            cand = Path(root) / "dossiers" / did / "hands" / hid
            if cand.is_dir():
                hand_dir = cand

        def _read_j(p: Path | None) -> dict[str, Any] | None:
            if p is None or not p.is_file():
                return None
            try:
                d = json.loads(p.read_bytes().decode("utf-8"))
                return d if isinstance(d, dict) else None
            except Exception:
                return None

        if hand_dir is not None:
            exp_doc = _read_j(hand_dir / "expected.json") or {}
            dec_doc = _read_j(hand_dir / "decision.json") or {}
            plan_obj = exp_doc.get("plan") if isinstance(exp_doc.get("plan"), Mapping) else {}
            plan_id = plan_obj.get("plan_id") or exp_doc.get("plan_id") or dec_doc.get("plan_id")
            jdg = dec_doc.get("judgment") if isinstance(dec_doc.get("judgment"), Mapping) else {}
            cplan = dec_doc.get("condition_plan") if isinstance(dec_doc.get("condition_plan"), Mapping) else {}
            extra: dict[str, Any] = {}
            if dec_doc.get("model"):
                extra["model"] = dec_doc.get("model")
            if plan_id:
                extra["plan_id"] = plan_id
            if isinstance(exp_doc.get("scheduled_at_ms"), int):
                extra["scheduled_at_ms"] = exp_doc["scheduled_at_ms"]
            if isinstance(exp_doc.get("frozen_at_ms") or dec_doc.get("hand_frozen_at_ms"), int):
                extra["hand_frozen_at_ms"] = exp_doc.get("frozen_at_ms") or dec_doc.get("hand_frozen_at_ms")
            if isinstance(dec_doc.get("decided_at_ms"), int):
                extra["decided_at_ms"] = dec_doc["decided_at_ms"]
            if jdg.get("strongest_counter") or jdg.get("counter"):
                extra["counter_excerpt"] = str(jdg.get("strongest_counter") or jdg.get("counter"))[:360]
            if jdg.get("rationale"):
                extra["rationale_excerpt"] = str(jdg.get("rationale"))[:360]
            if cplan.get("accepted_conditions"):
                extra["conditions_excerpt"] = str(cplan.get("accepted_conditions"))[:600]
            if cplan.get("invalidation"):
                extra["m1_rule"] = cplan.get("invalidation")
            if summary.get("p5_episode_id"):
                extra["dossier_episode_id"] = summary.get("p5_episode_id")
            out["ai_shadow_extra"] = extra

            if include_series:
                src_doc = _read_j(hand_dir / "evidence" / "source.json") or {}
                frozen: dict[str, Any] = {}
                if isinstance(exp_doc.get("frozen_at_ms"), int):
                    frozen["frozen_at_ms"] = exp_doc["frozen_at_ms"]
                cases = src_doc.get("cases") if isinstance(src_doc.get("cases"), list) else []
                chosen = None
                for c in cases:
                    if isinstance(c, Mapping):
                        cs = str(c.get("side") or (c.get("contract") or {}).get("side") or "").strip().lower()
                        if side and cs == side:
                            chosen = c
                            break
                if chosen is None and cases and isinstance(cases[0], Mapping):
                    chosen = cases[0]
                if isinstance(chosen, Mapping):
                    mkt = chosen.get("market") if isinstance(chosen.get("market"), Mapping) else {}
                    frozen["index_usd"] = self._exec_float(mkt.get("index_usd") or mkt.get("spot_usd"))
                    frozen["obs_at_ms"] = self._exec_int(mkt.get("valuation_ts_ms") or chosen.get("asof_ms"))
                    for ent in chosen.get("entries") or ():
                        if not isinstance(ent, Mapping):
                            continue
                        eid = str(ent.get("id") or "")
                        vals = ent.get("values") if isinstance(ent.get("values"), Mapping) else {}
                        if eid in {"L0.market", "L0.clock"} and frozen.get("index_usd") is None:
                            frozen["index_usd"] = self._exec_float(vals.get("index_usd") or vals.get("spot_usd") or vals.get("price_usd"))
                        elif eid == "L2.scale":
                            frozen["expected_move_usd"] = self._exec_float(vals.get("expected_move_usd"))
                        elif eid == "L2.quote":
                            frozen["credit_btc"] = self._exec_float(vals.get("credit_btc") or vals.get("net_credit_btc"))
                            frozen["short_delta"] = self._exec_float(vals.get("short_delta"))
                        elif eid == "L2.selection":
                            frozen["short_delta_target_abs"] = self._exec_float(vals.get("short_delta_target_abs"))
                        elif eid in {"L3.pin", "L4.pin"}:
                            frozen["pin_strike_usd"] = self._exec_float(vals.get("pin_strike_usd") or vals.get("strike_usd"))
                        elif eid == "L4.realized_vol":
                            frozen["rv_24h"] = self._exec_float(vals.get("rv_24h") or vals.get("realized_vol_24h"))
                band = src_doc.get("band_snapshot") if isinstance(src_doc.get("band_snapshot"), Mapping) else {}
                fs = band.get("factor_snapshot") if isinstance(band.get("factor_snapshot"), Mapping) else {}
                flow = fs.get("flow") if isinstance(fs.get("flow"), Mapping) else {}
                if flow:
                    frozen["flow_4h"] = self._exec_float(flow.get("spot_delta_4h") or flow.get("delta_4h_usd"))
                    frozen["flow_12h"] = self._exec_float(flow.get("spot_delta_12h") or flow.get("delta_12h_usd"))
                out["frozen"] = {k: v for k, v in frozen.items() if v is not None}

                ev_p = hand_dir / "tracking" / "objective_evidence.jsonl"
                if ev_p.is_file():
                    rows: list[dict[str, Any]] = []
                    try:
                        for line in ev_p.read_bytes().decode("utf-8", errors="replace").splitlines():
                            t = line.strip()
                            if not t:
                                continue
                            d = json.loads(t)
                            if isinstance(d, dict):
                                rows.append(d)
                    except Exception:
                        pass
                    out["objective_evidence"] = rows

                rev_dir = hand_dir / "reviews"
                if rev_dir.is_dir():
                    revs: list[dict[str, Any]] = []
                    for rsub in sorted(rev_dir.glob("rev_*")):
                        rdoc = _read_j(rsub / "evidence.json")
                        if isinstance(rdoc, dict):
                            revs.append(rdoc)
                    revs.sort(key=lambda r: int(r.get("observed_at_ms") or r.get("recorded_at_ms") or r.get("decided_at_ms") or 0))
                    out["historical_reviews"] = revs

        m1_doc = None
        if include_series:
            status_path = self.config.exec_status_path
            if status_path is not None and exec_id:
                m1_doc = _read_j(status_path.parent / "m1_history" / f"{exec_id}.json")
            if m1_doc is None and hand_dir is not None:
                m1_doc = _read_j(hand_dir / "tracking" / "m1_grid_checks.json")
            out["m1_history"] = m1_doc
        return out

    @classmethod
    def _compute_fill_averages(cls, trades: Sequence[Mapping[str, Any]], entry: Mapping[str, Any], tp: Mapping[str, Any] | None) -> dict[str, Any]:
        sums: dict[str, list[float]] = {}
        fees: dict[str, float] = {}
        for tr in trades:
            if not isinstance(tr, Mapping):
                continue
            purpose = str(tr.get("purpose") or "").upper()
            if not purpose:
                lbl = str(tr.get("label") or "")
                for tag in ("EP", "ES", "TP", "RX", "LX"):
                    if f"_{tag}_" in lbl or lbl.endswith(f"_{tag}"):
                        purpose = tag
                        break
            amt = cls._exec_float(tr.get("amount") or tr.get("qty_btc") or tr.get("filled_amount"))
            px = cls._exec_float(tr.get("price") or tr.get("price_btc"))
            fee = cls._exec_float(tr.get("fee") or tr.get("fee_btc")) or 0.0
            if purpose and amt and amt > 0 and px is not None:
                acc = sums.setdefault(purpose, [0.0, 0.0])
                acc[0] += px * amt
                acc[1] += amt
                fees[purpose] = fees.get(purpose, 0.0) + fee
        def _avg(p: str, fallback_key: str | None = None) -> float | None:
            if p in sums and sums[p][1] > 0:
                return round(sums[p][0] / sums[p][1], 8)
            return cls._exec_float(entry.get(fallback_key)) if fallback_key else None
        return {
            "avg_ep_btc": _avg("EP", "avg_ep_price_btc"),
            "avg_es_btc": _avg("ES", "avg_es_price_btc"),
            "avg_tp_btc": _avg("TP") or (cls._exec_float((tp or {}).get("avg_fill_price_btc"))),
            "avg_rx_btc": _avg("RX"),
            "avg_lx_btc": _avg("LX"),
            "qty_by_purpose": {k: round(v[1], 8) for k, v in sums.items()},
            "fees_by_purpose": {k: round(v, 8) for k, v in fees.items()},
        }

    @classmethod
    def _synthesize_exec_episode(
        cls,
        summary: Mapping[str, Any],
        outcome: Mapping[str, Any],
        ai_mgmt: dict[str, Any] | None = None,
        ai_shadow_extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        exec_id = str(summary.get("exec_episode_id") or "")
        settled = summary.get("cashflow_settled") is True
        did, hid = summary.get("dossier_id"), summary.get("hand_id")
        contract = {
            "side": summary.get("side"),
            "short_instrument": summary.get("short_instrument"),
            "long_instrument": summary.get("long_instrument"),
            "short_strike_usd": summary.get("short_strike_usd"),
            "long_strike_usd": summary.get("long_strike_usd"),
            "expiry_ms": summary.get("expiry_ms"),
            "quantity_btc": summary.get("matched_qty_btc") or summary.get("target_qty_btc") or summary.get("ep_filled_btc"),
        }
        m1_st = summary.get("m1_status") if isinstance(summary.get("m1_status"), Mapping) else {}
        m1_gs = m1_st.get("grid_stats") if isinstance(m1_st.get("grid_stats"), Mapping) else {}
        pt_cnt = int((ai_mgmt or {}).get("objective_evidence_count") or m1_gs.get("due_total") or 0)
        ep: dict[str, Any] = {
            "episode_id": f"exec_{exec_id}",
            "synthesized": True,
            "status": "expired" if settled else "active",
            "created_at_ms": summary.get("entry_started_at_ms") or summary.get("decided_at_ms") or summary.get("updated_at_ms") or 0,
            "latest_decision_asof_ms": outcome.get("valuation_asof_ms") or summary.get("updated_at_ms"),
            "point_count": pt_cnt,
            "gap_count": int(m1_gs.get("uncheckable") or 0),
            "contract": contract,
            "live_execution": deepcopy(dict(summary)),
            "outcome": dict(outcome),
        }
        if did and hid:
            shadow_doc: dict[str, Any] = {
                "dossier_id": did,
                "hand_id": hid,
                "decided_at_ms": summary.get("decided_at_ms"),
            }
            if isinstance(ai_shadow_extra, Mapping):
                for k, v in ai_shadow_extra.items():
                    if v is not None:
                        shadow_doc[k] = v
            ep["ai_shadow"] = shadow_doc
            if ai_mgmt is not None:
                ep["ai_dossier_management"] = ai_mgmt
        return ep

    def _match_live_for_episode(
        self, episode: Mapping[str, Any], by_hand_id: Mapping[Any, dict[str, Any]]
    ) -> dict[str, Any] | None:
        shadow = episode.get("ai_shadow") if isinstance(episode.get("ai_shadow"), Mapping) else None
        if not shadow:
            return None
        did, hid = shadow.get("dossier_id"), shadow.get("hand_id")
        if did and hid and (did, hid) in by_hand_id:
            return by_hand_id[(did, hid)]
        if hid and hid in by_hand_id:
            return by_hand_id[hid]
        return None

    def _series_tail_metrics(self, episode_id: str) -> Mapping[str, Any] | None:
        """Metrics of the newest series row, read from the file's tail only (cached per file version)."""
        try:
            path = self.locked_candidates._series_path(episode_id)
            stat = path.stat()
            key = (stat.st_size, stat.st_mtime_ns)
            cache = self.__dict__.setdefault("_tail_cache", {})
            hit = cache.get(episode_id)
            if hit is not None and hit[0] == key:
                return hit[1]
            with path.open("rb") as handle:
                handle.seek(0, 2)
                handle.seek(max(0, handle.tell() - 16_384))
                lines = handle.read().decode("utf-8", "replace").splitlines()
        except OSError:
            return None
        for line in reversed(lines):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, Mapping) and isinstance(row.get("metrics"), Mapping):
                cache[episode_id] = (key, row["metrics"])
                if len(cache) > 128:
                    cache.pop(next(iter(cache)))
                return row["metrics"]
        return None

    def _series_head_float_pnl(self, episode_id: str) -> float | None:
        """Floating PnL of the first series row that has one: the lock-time value, which is
        already slightly negative (the bid/ask spread paid at lock). Cached once found."""
        cache = self.__dict__.setdefault("_head_float_cache", {})
        if episode_id in cache:
            return cache[episode_id]
        try:
            with self.locked_candidates._series_path(episode_id).open("r", encoding="utf-8") as handle:
                for _, line in zip(range(200), handle):
                    try:
                        metrics = (json.loads(line) or {}).get("metrics") or {}
                    except (ValueError, AttributeError):
                        continue
                    value = metrics.get("float_pnl_btc")
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        cache[episode_id] = float(value)
                        if len(cache) > 128:
                            cache.pop(next(iter(cache)))
                        return float(value)
        except OSError:
            pass
        return None

    def _lock_outcome(self, episode: Mapping[str, Any], settlements: Mapping[str, Any]) -> dict[str, Any]:
        """Profit / loss / flat of one lock, without the amount on the list.

        Expired with a settlement result: that result (the final outcome). Otherwise the
        latest Deribit floating PnL measured from the lock-time floating PnL, so the bid/ask
        spread paid at lock does not read as a loss; in USD at the latest spot."""
        episode_id = str(episode.get("episode_id") or "")
        settled = settlements.get(episode.get("episode_id")) or {}
        out: dict[str, Any] = {"verdict": None, "basis": None, "flat_band_usd": self.LOCK_FLAT_USD}
        mgmt = episode.get("ai_dossier_management") if isinstance(episode.get("ai_dossier_management"), Mapping) else None
        if mgmt is None and episode.get("ai_shadow"):
            mgmt = self._ai_dossier_management(episode, detail=False) or {}
        mgmt = mgmt if isinstance(mgmt, Mapping) else {}
        sm = mgmt.get("shadow_management") if isinstance(mgmt.get("shadow_management"), Mapping) else {}
        if episode.get("ai_shadow") and sm.get("exit_terminal") is True:
            sx = (
                sm.get("shadow_exit") if isinstance(sm.get("shadow_exit"), Mapping)
                else (mgmt.get("shadow_exit") if isinstance(mgmt.get("shadow_exit"), Mapping) else {})
            )
            tier = sx.get("valuation_tier") or sm.get("valuation_tier") or "UNPRICED"
            if (tier == "EXECUTABLE_TWO_LEG_QUOTE"
                    and isinstance(sx.get("exit_pnl_btc"), (int, float))
                    and not isinstance(sx.get("exit_pnl_btc"), bool)):
                exit_btc = float(sx["exit_pnl_btc"])
                spot = sx.get("spot_usd")
                if isinstance(spot, (int, float)) and not isinstance(spot, bool):
                    usd_value = exit_btc * float(spot)
                    out["verdict"] = (
                        "flat" if abs(usd_value) <= self.LOCK_FLAT_USD
                        else ("profit" if usd_value > 0 else "loss")
                    )
                else:
                    out["verdict"] = "flat" if exit_btc == 0 else ("profit" if exit_btc > 0 else "loss")
                out["basis"] = "shadow_exit_frozen"
                out["valuation_tier"] = tier
                out["frozen_exit_pnl_btc"] = exit_btc
                out["measured_from"] = "shadow_exit_two_leg_quote"
            elif tier == "INDICATIVE_MARK_ONLY":
                out["basis"] = "shadow_exit_indicative_only"
                out["verdict"] = None
                out["valuation_tier"] = tier
                out["indicative_exit_pnl_btc"] = sx.get("indicative_exit_pnl_btc")
            else:
                out["basis"] = "shadow_exit_unpriced"
                out["verdict"] = None
                out["valuation_tier"] = "UNPRICED"
            return out
        usd_value = None
        if (episode.get("status") == "expired" and settled.get("status") == "settled"
                and isinstance(settled.get("settlement_result_usd"), (int, float))):
            out["basis"] = "settlement"
            usd_value = float(settled["settlement_result_usd"])
        else:
            if episode.get("status") == "expired":
                out["basis"] = "floating_at_expiry"
                out["fallback_reason"] = ("credit_missing" if settled.get("status") == "settled"
                                          else "delivery_unavailable" if settled.get("status")
                                          else "settlement_pending")
            else:
                out["basis"] = "floating_now" if episode.get("status") == "active" else "floating_at_stop"
            metrics = self._series_tail_metrics(episode_id) or {}
            pnl, spot = metrics.get("float_pnl_btc"), metrics.get("spot_usd")
            start = self._series_head_float_pnl(episode_id)
            if isinstance(pnl, (int, float)) and isinstance(spot, (int, float)) and start is not None:
                usd_value = (float(pnl) - start) * float(spot)
                out["measured_from"] = "lock_time_floating_pnl"
        if usd_value is not None:
            out["verdict"] = ("flat" if abs(usd_value) <= self.LOCK_FLAT_USD
                              else "profit" if usd_value > 0 else "loss")
        return out

    @staticmethod
    def _stat_sig(path: Path | None) -> tuple[Any, ...]:
        if path is None:
            return ()
        try:
            st = path.stat()
            return (str(path), st.st_size, st.st_mtime_ns)
        except OSError:
            return (str(path), None)

    def _ai_dossier_sig(self, root: Path, dossier_id: Any, hand_id: Any, dossier_episode_id: Any) -> tuple[Any, ...]:
        if not (isinstance(dossier_id, str) and isinstance(hand_id, str) and isinstance(dossier_episode_id, str)):
            return ()
        d_dir = root / "dossiers" / dossier_id
        ep_dir = d_dir / "episodes" / dossier_episode_id
        ev_dir = ep_dir / "events"
        rev_dir = ep_dir / "reviews"
        h_track = d_dir / "hands" / hand_id / "tracking"
        ev_count = 0
        rev_count = 0
        try:
            if ev_dir.is_dir():
                ev_count = sum(1 for _ in ev_dir.iterdir())
        except OSError:
            pass
        try:
            if rev_dir.is_dir():
                rev_count = sum(1 for _ in rev_dir.iterdir())
        except OSError:
            pass
        return (
            self._stat_sig(ep_dir),
            self._stat_sig(ev_dir),
            ev_count,
            self._stat_sig(rev_dir),
            rev_count,
            self._stat_sig(ep_dir / "trigger_state.json"),
            self._stat_sig(h_track / "live_settlement.json"),
            self._stat_sig(h_track / "terminal.json"),
            self._stat_sig(h_track / "trajectory_archive.json"),
        )

    @staticmethod
    def _episode_era(episode: Mapping[str, Any]) -> str:
        if episode.get("status") == "active":
            return "v2"
        le = episode.get("live_execution")
        if isinstance(le, Mapping) and le.get("cashflow_settled") is not True:
            return "v2"
        ai_sh = episode.get("ai_shadow")
        if isinstance(ai_sh, Mapping):
            if AstraWorkbench._is_v2_plan_id(ai_sh.get("plan_id")):
                return "v2"
            sched = ai_sh.get("scheduled_at_ms")
            if isinstance(sched, int) and not isinstance(sched, bool) and sched >= 1796227200000:
                return "v2"
        created = episode.get("created_at_ms")
        if isinstance(created, int) and not isinstance(created, bool) and created >= 1796227200000:
            return "v2"
        return "v1"

    def locked_candidate_list(self) -> dict[str, Any]:
        status_path = self.config.exec_status_path
        exec_stale: bool | None = None
        if status_path is not None:
            try:
                exec_stale = bool(self._read_public_exec_status().get("stale"))
            except Exception:
                exec_stale = None
        list_sig = (
            self._stat_sig(self.locked_candidates.index_path),
            self._stat_sig(self.config.state_dir / "locked_settlements.json"),
            self._stat_sig(self.config.state_dir / "decision_path" / "episode_links.json"),
            self._stat_sig(status_path),
            self._stat_sig(status_path.parent / "settled_ledger.json") if status_path is not None else (),
            exec_stale,
            self._locked_refresh_error,
        )
        with self._locked_list_cache_lock:
            cached = self._locked_list_cache
        if cached is not None and cached[0] == list_sig:
            # Verify no AI-shadow dossier directory changed before returning the cached list.
            d_root = self.config.shadow_dossier_root
            cached_payload, cached_dossier_sigs = cached[1]
            if d_root is None or all(
                self._ai_dossier_sig(d_root, *k) == v for k, v in cached_dossier_sigs.items()
            ):
                return deepcopy(cached_payload)
        try:
            episodes = self.locked_candidates.list()
            error = self._locked_refresh_error
        except locked_store.LockedCandidateError as exc:
            episodes, error = [], exc.code
        try:
            settlements = self.locked_settlements()
        except Exception:
            settlements = {}
        try:
            verified = self.decision_paths.verification_for_episode()
        except Exception:
            verified = {}
        try:
            exec_status, by_hand_id, mainnet_filled, _, _, _ = self._live_execution_index()
        except Exception:
            exec_status, by_hand_id, mainnet_filled = {}, {}, []

        dossier_sigs: dict[tuple[str, str, str], tuple[Any, ...]] = {}
        d_root = self.config.shadow_dossier_root
        matched_exec_ids: set[str] = set()
        for episode in episodes:
            if isinstance(episode, dict):
                if episode.get("ai_shadow"):
                    episode["ai_shadow"].pop("counter_excerpt", None)
                    sh = episode["ai_shadow"]
                    if d_root is not None and isinstance(sh, Mapping):
                        k = (sh.get("dossier_id"), sh.get("hand_id"), sh.get("dossier_episode_id"))
                        if all(isinstance(x, str) and x for x in k):
                            dossier_sigs[k] = self._ai_dossier_sig(d_root, *k)
                    episode["ai_dossier_management"] = self._ai_dossier_management(episode, detail=False)
                live_summary = self._match_live_for_episode(episode, by_hand_id)
                if live_summary is not None:
                    if live_summary.get("exec_episode_id"):
                        matched_exec_ids.add(str(live_summary["exec_episode_id"]))
                    episode["live_execution"] = deepcopy(live_summary)
                    try:
                        episode["outcome"] = self._live_outcome(live_summary, exec_status)
                    except Exception:
                        episode["outcome"] = {"verdict": None, "basis": "live_valuation_missing"}
                else:
                    try:
                        episode["outcome"] = self._lock_outcome(episode, settlements)
                    except Exception:
                        episode["outcome"] = {"verdict": None, "basis": None}
                episode["verification_id"] = verified.get(episode.get("episode_id"))
                episode["era"] = self._episode_era(episode)

        for summary in mainnet_filled:
            eid = str(summary.get("exec_episode_id") or "")
            if not eid or eid in matched_exec_ids:
                continue
            outcome = self._live_outcome(summary, exec_status)
            stub_shadow = ({"ai_shadow": {"dossier_id": summary.get("dossier_id"), "hand_id": summary.get("hand_id")}}
                           if summary.get("dossier_id") and summary.get("hand_id") else None)
            ai_mgmt = self._ai_dossier_management(stub_shadow, detail=False) if stub_shadow else None
            enrich_min = self._load_exec_hand_enrichment(summary, include_series=False)
            synth = self._synthesize_exec_episode(
                summary, outcome, ai_mgmt=ai_mgmt, ai_shadow_extra=enrich_min.get("ai_shadow_extra"),
            )
            synth["era"] = self._episode_era(synth)
            episodes.append(synth)

        payload = {"schema": "locked_candidate_list@1.0.0", "episodes": episodes,
                   "error": error, "sample_interval_ms": self.config.locked_sample_interval_ms,
                   "max_active": self.config.locked_max_active, "max_samples": self.config.locked_max_samples,
                   "max_bytes": self.config.locked_max_bytes, "llm_call_count": 0}
        with self._locked_list_cache_lock:
            self._locked_list_cache = (list_sig, (deepcopy(payload), dossier_sigs))
        return payload

    def _ai_dossier_management(self, episode: Mapping[str, Any] | None, *, detail: bool = False) -> dict[str, Any] | None:
        root = self.config.shadow_dossier_root
        shadow = episode.get("ai_shadow") if isinstance(episode, Mapping) else None
        if root is None or not isinstance(shadow, Mapping):
            return None
        d_id, h_id, ep_id = shadow.get("dossier_id"), shadow.get("hand_id"), shadow.get("dossier_episode_id")
        cache_key = (d_id, h_id, ep_id) if (not detail and all(isinstance(x, str) and x for x in (d_id, h_id, ep_id))) else None
        sig = self._ai_dossier_sig(root, d_id, h_id, ep_id) if cache_key is not None else None
        if cache_key is not None:
            with self._ai_mgmt_cache_lock:
                hit = self._ai_mgmt_cache.get(cache_key)
                if hit is not None and hit[0] == sig:
                    return deepcopy(hit[1]) if hit[1] is not None else None
        try:
            reader = getattr(player_tracking, "episode_management_summary", None)
            if reader is None:
                return None
            result = reader(root, d_id, h_id, ep_id, include_reply=detail)
        except Exception:
            return None
        if cache_key is not None:
            with self._ai_mgmt_cache_lock:
                if len(self._ai_mgmt_cache) > 128:
                    self._ai_mgmt_cache.clear()
                self._ai_mgmt_cache[cache_key] = (sig, deepcopy(result) if result is not None else None)
        return result

    def locked_candidate_detail(self, episode_id: str, *, include_raw: bool = True,
                                baseline_point_id: str | None = None,
                                latest_point_id: str | None = None) -> dict[str, Any]:
        if not include_raw:
            with self._locked_detail_lock:
                result = self._locked_candidate_reading(episode_id)
        else:
            result = self._locked_candidate_projection(episode_id, include_raw=include_raw,
                baseline_point_id=baseline_point_id, latest_point_id=latest_point_id)
        result["verification_commitments"] = self._lock_commitments(episode_id)
        result["ai_dossier_management"] = self._ai_dossier_management(result.get("episode"), detail=True)
        return result

    def _lock_commitments(self, episode_id: str) -> dict[str, Any] | None:
        """Limit price and plan recorded by the Decision Path verification this lock came from;
        None for a lock without one. A read failure never breaks the detail."""
        try:
            reader = getattr(self.decision_paths, "commitments", None)
            vid = self.decision_paths.verification_for_episode().get(episode_id) if reader else None
            return reader(vid) if vid else None
        except Exception:
            return None

    def record_action(self, kind: str, result: Mapping[str, Any] | None = None, *,
                      request: Mapping[str, Any] | None = None, error_code: str | None = None) -> None:
        """Append one user action to the main-chain audit log; never raises."""
        if self.chain_audit is None:
            return
        request = request or {}
        result = result or {}
        review = result.get("review") if isinstance(result.get("review"), Mapping) else {}
        episode = result.get("episode") if isinstance(result.get("episode"), Mapping) else {}
        detail = {
            "ok": error_code is None,
            "error_code": error_code,
            "candidate_id": request.get("candidate_id") or result.get("candidate_id"),
            "snapshot_id": request.get("snapshot_id") or result.get("snapshot_id"),
            "purpose": request.get("purpose"),
            "idempotency_key": request.get("idempotency_key"),
            "status": result.get("status") or review.get("status"),
            "reason": result.get("reason"),
            "llm_call_count": result.get("llm_call_count"),
            "applicability": review.get("applicability"),
            "response_protocol": review.get("response_protocol"),
            "created": result.get("created"),
            "episode_id": episode.get("episode_id") or request.get("episode_id"),
            "episode_status": episode.get("status"),
            "new_reference": request.get("new_reference"),
            "source_episode_id": request.get("source_episode_id"),
        }
        with self._view_lock:
            view = self._current_view or {}
            context = {"market_context": {"current_price_usd": (view.get("market_context") or {}).get("current_price_usd"),
                                          "strategy_version": (view.get("market_context") or {}).get("strategy_version")},
                       "space_gate": {"state": (view.get("space_gate") or {}).get("state")}}
        self.chain_audit.event(kind, self.clock_ms(), {k: v for k, v in detail.items() if v is not None}, context)

    def _realign_metrics_for_live(self, metrics: Mapping[str, Any], pt_ts: int | None, live_summary: Mapping[str, Any]) -> dict[str, Any]:
        """Recompute floating PnL / remaining credit / max profit from actual Mainnet fills."""
        out = dict(metrics)
        out["real_pnl_aligned"] = True
        entry_started = self._exec_int(live_summary.get("entry_started_at_ms"))
        settled_at = self._exec_int(live_summary.get("updated_at_ms")) if live_summary.get("cashflow_settled") is True else None
        if entry_started is not None and isinstance(pt_ts, int) and pt_ts < entry_started:
            out["float_pnl_btc"] = None
            out["max_profit_btc"] = None
            out["remaining_credit_btc"] = None
            out["pre_live_fill"] = True
            return out
        if settled_at is not None and isinstance(pt_ts, int) and pt_ts > settled_at:
            out["float_pnl_btc"] = None
            out["max_profit_btc"] = None
            out["remaining_credit_btc"] = None
            out["post_live_settled"] = True
            return out

        ep_filled = self._exec_float(live_summary.get("ep_filled_btc")) or 0.0
        es_filled = self._exec_float(live_summary.get("es_filled_btc")) or 0.0
        matched_qty = self._exec_float(live_summary.get("matched_qty_btc")) or 0.0
        matched_net_credit = self._exec_float(live_summary.get("matched_net_credit_btc"))
        unmatched_prot_qty = self._exec_float(live_summary.get("unmatched_prot_qty_btc")) or 0.0
        unmatched_prot_cost = self._exec_float(live_summary.get("unmatched_prot_cost_btc")) or 0.0
        entry = live_summary.get("entry") if isinstance(live_summary.get("entry"), Mapping) else {}
        avg_ep = self._exec_float(entry.get("avg_ep_price_btc"))
        avg_es = self._exec_float(entry.get("avg_es_price_btc"))
        if matched_net_credit is None and matched_qty > 0 and avg_es is not None and avg_ep is not None:
            matched_net_credit = (avg_es - avg_ep) * matched_qty

        short_mark = self._exec_float(out.get("short_mark_btc"))
        long_mark = self._exec_float(out.get("long_mark_btc"))
        raw_trades = live_summary.get("trades")
        if isinstance(raw_trades, Sequence) and not isinstance(raw_trades, (str, bytes)) and isinstance(pt_ts, int):
            timed_trades = [
                t for t in raw_trades
                if isinstance(t, Mapping)
                and self._exec_int(t.get("timestamp_ms")) is not None
                and self._exec_int(t.get("timestamp_ms")) <= pt_ts
            ]
            if timed_trades:
                cum_cash = 0.0
                cur_ep = 0.0
                cur_es = 0.0
                cur_close = 0.0
                cur_lx = 0.0
                cash_ok = True
                for t in timed_trades:
                    cd = self._exec_float(t.get("cash_delta_btc"))
                    q = self._exec_float(t.get("qty_btc"))
                    p = str(t.get("purpose") or "").upper()
                    if cd is None or q is None:
                        cash_ok = False
                        break
                    cum_cash += cd
                    if p == "EP":
                        cur_ep += q
                    elif p == "ES":
                        cur_es += q
                    elif p in {"TP", "RX"}:
                        cur_close += q
                    elif p == "LX":
                        cur_lx += q
                if cash_ok:
                    open_s = max(0.0, cur_es - cur_close)
                    open_l = max(0.0, cur_ep - cur_lx)
                    gaps: list[str] = []
                    if open_s > 0 and short_mark is None:
                        gaps.append("short_mark_missing")
                    if open_l > 0 and long_mark is None:
                        gaps.append("long_mark_missing")
                    out["max_profit_btc"] = (
                        (matched_net_credit - unmatched_prot_cost)
                        if (cur_es > 0 and matched_net_credit is not None)
                        else None
                    )
                    if not gaps:
                        short_liability = (short_mark or 0.0) * open_s
                        long_value = (long_mark or 0.0) * open_l
                        out["remaining_credit_btc"] = (short_liability - long_value) if open_s > 0 else None
                        out["float_pnl_btc"] = cum_cash + long_value - short_liability
                        out["float_gaps"] = []
                    else:
                        out["remaining_credit_btc"] = None
                        out["float_pnl_btc"] = None
                        out["float_gaps"] = gaps
                    return out
        if matched_qty > 0:
            gaps: list[str] = []
            if matched_net_credit is None:
                gaps.append("baseline_entry_after_fee_missing")
            if short_mark is None:
                gaps.append("short_mark_missing")
            if long_mark is None:
                gaps.append("long_mark_missing")
            out["max_profit_btc"] = (matched_net_credit - unmatched_prot_cost) if matched_net_credit is not None else None
            if not gaps:
                remaining = (short_mark - long_mark) * matched_qty
                unmatched_pnl = (long_mark * unmatched_prot_qty - unmatched_prot_cost) if unmatched_prot_qty > 0 else -unmatched_prot_cost
                out["remaining_credit_btc"] = remaining
                out["float_pnl_btc"] = matched_net_credit - remaining + unmatched_pnl
                out["float_gaps"] = []
            else:
                out["remaining_credit_btc"] = None
                out["float_pnl_btc"] = None
                out["float_gaps"] = gaps
        elif ep_filled > 0:
            out["max_profit_btc"] = None
            out["remaining_credit_btc"] = None
            gaps = []
            if long_mark is None:
                gaps.append("long_mark_missing")
            ep_cost = (avg_ep * ep_filled) if avg_ep is not None else (unmatched_prot_cost if unmatched_prot_cost > 0 else None)
            if ep_cost is None:
                gaps.append("entry_long_missing")
            if not gaps:
                out["float_pnl_btc"] = long_mark * ep_filled - ep_cost
                out["float_gaps"] = []
            else:
                out["float_pnl_btc"] = None
                out["float_gaps"] = gaps
        elif es_filled > 0:
            out["max_profit_btc"] = None
            out["remaining_credit_btc"] = None
            if short_mark is not None and avg_es is not None:
                out["float_pnl_btc"] = (avg_es - short_mark) * es_filled
                out["float_gaps"] = []
            else:
                out["float_pnl_btc"] = None
                out["float_gaps"] = ["short_mark_missing"] if short_mark is None else ["entry_short_missing"]
        return out

    def locked_candidate_series(self, episode_id: str, *, max_points: int = 480) -> dict[str, Any]:
        """Per-point metrics of one locked policy over time; no LLM, no market refresh."""
        ep_id = str(episode_id or "")
        if re.fullmatch(r"exec_[A-Za-z0-9_-]{1,80}", ep_id):
            exec_status, _, _, by_exec_id, _, _ = self._live_execution_index()
            raw_exec_id = ep_id[5:]
            summary = by_exec_id.get(raw_exec_id)
            if summary is None or not self._is_mainnet_filled_exec(summary):
                raise WorkbenchError(404, "episode_not_found", "locked policy not found")
            outcome = self._live_outcome(summary, exec_status)
            enrich = self._load_exec_hand_enrichment(summary, include_series=True)
            synth = self._synthesize_exec_episode(summary, outcome, ai_shadow_extra=enrich.get("ai_shadow_extra"))
            side = str(summary.get("side") or "").strip().lower()
            ks = self._exec_float(summary.get("short_strike_usd"))
            m_qty = self._exec_float(summary.get("matched_qty_btc"))
            m_cred = self._exec_float(summary.get("matched_net_credit_btc"))
            cred_unit = (m_cred / m_qty) if (m_qty and m_qty > 0 and m_cred is not None) else None
            be_usd = self._inverse_breakeven_usd(side, ks, cred_unit)
            pts_by_ts: dict[int, dict[str, Any]] = {}
            series_sources: list[str] = []
            m1_hist = enrich.get("m1_history") if isinstance(enrich.get("m1_history"), Mapping) else None
            bars = m1_hist.get("bars") if (m1_hist and isinstance(m1_hist.get("bars"), list)) else []
            if bars:
                series_sources.append("m1_index_bars")
                for b in bars:
                    if isinstance(b, (list, tuple)) and len(b) >= 2:
                        bts = self._exec_int(b[0])
                        bpx = self._exec_float(b[1])
                        if bts is not None and bpx is not None and bpx > 0:
                            dist = round(((bpx - ks) if side == "put" else (ks - bpx)), 2) if ks is not None else None
                            pts_by_ts[bts] = {
                                "point_id": f"m1bar_{bts}",
                                "recorded_at_ms": bts,
                                "decision_asof_ms": bts,
                                "source": "m1_index_bar",
                                "metrics": {
                                    "index_usd": bpx,
                                    "short_buffer_usd": dist,
                                    "breakeven_usd": be_usd,
                                    "float_pnl_btc": None,
                                    "realized_closed_pnl_btc": None,
                                    "total_mtm_mark_pnl_btc": None,
                                },
                            }
            hist_revs = enrich.get("historical_reviews") or []
            if hist_revs:
                series_sources.append("historical_review_evidence")
                for rv in hist_revs:
                    rts = self._exec_int(rv.get("observed_at_ms") or rv.get("recorded_at_ms") or rv.get("decided_at_ms"))
                    diag = rv.get("evidence_diag") if isinstance(rv.get("evidence_diag"), Mapping) else {}
                    rpx = self._exec_float(rv.get("spot_usd") or rv.get("index_usd") or diag.get("spot_usd") or diag.get("index_usd"))
                    if rts is not None and rpx is not None and rpx > 0:
                        dist = round(((rpx - ks) if side == "put" else (ks - rpx)), 2) if ks is not None else None
                        pts_by_ts[rts] = {
                            "point_id": f"rev_{rts}",
                            "recorded_at_ms": rts,
                            "decision_asof_ms": rts,
                            "source": "historical_review_evidence",
                            "metrics": {
                                "index_usd": rpx,
                                "short_buffer_usd": dist,
                                "breakeven_usd": be_usd,
                                "float_pnl_btc": None,
                                "realized_closed_pnl_btc": None,
                                "total_mtm_mark_pnl_btc": None,
                            },
                        }
            obj_rows = enrich.get("objective_evidence") or []
            if obj_rows:
                series_sources.append("objective_evidence")
                for o in obj_rows:
                    ots = self._exec_int(o.get("ts_ms") or o.get("recorded_at_ms"))
                    if ots is None:
                        continue
                    opx = self._exec_float(o.get("spot_usd"))
                    dist = self._exec_float(o.get("buffer_usd"))
                    if dist is None and opx is not None and ks is not None:
                        dist = round(((opx - ks) if side == "put" else (ks - opx)), 2)
                    pts_by_ts[ots] = {
                        "point_id": f"obj_{ots}",
                        "recorded_at_ms": ots,
                        "decision_asof_ms": ots,
                        "source": "objective_evidence",
                        "trigger_kind": o.get("trigger_kind"),
                        "metrics": {
                            "index_usd": opx,
                            "short_buffer_usd": dist,
                            "breakeven_usd": self._exec_float(o.get("breakeven_usd")) or be_usd,
                            "short_mark_btc": self._exec_float(o.get("short_mark_btc")),
                            "long_mark_btc": self._exec_float(o.get("long_mark_btc")),
                            "realized_closed_pnl_btc": self._exec_float(o.get("realized_closed_pnl_btc")),
                            "unrealized_mark_pnl_btc": self._exec_float(o.get("unrealized_mark_pnl_btc")),
                            "float_pnl_btc": (
                                self._exec_float(o.get("total_mtm_mark_pnl_btc"))
                                if self._exec_float(o.get("total_mtm_mark_pnl_btc")) is not None
                                else self._exec_float(o.get("unrealized_mark_pnl_btc"))
                            ),
                            "total_mtm_mark_pnl_btc": self._exec_float(o.get("total_mtm_mark_pnl_btc")),
                        },
                    }
            e_ts = self._exec_int(summary.get("entry_started_at_ms"))
            e_px = self._exec_float(summary.get("entry_spot_usd"))
            if e_ts is not None and e_px is not None and e_px > 0 and e_ts not in pts_by_ts:
                pts_by_ts[e_ts] = {
                    "point_id": f"entry_{e_ts}",
                    "recorded_at_ms": e_ts,
                    "decision_asof_ms": e_ts,
                    "source": "entry_anchor",
                    "metrics": {
                        "index_usd": e_px,
                        "short_buffer_usd": round(((e_px - ks) if side == "put" else (ks - e_px)), 2) if ks is not None else None,
                        "breakeven_usd": be_usd,
                        "float_pnl_btc": 0.0,
                        "realized_closed_pnl_btc": 0.0,
                        "total_mtm_mark_pnl_btc": 0.0,
                    },
                }
            val_m = summary.get("valuation") if isinstance(summary.get("valuation"), Mapping) else {}
            l_ts = self._exec_int(val_m.get("valuation_asof_ms") or summary.get("updated_at_ms"))
            l_px = self._exec_float(val_m.get("spot_usd"))
            if l_ts is not None and l_px is not None and l_px > 0 and l_ts not in pts_by_ts:
                pts_by_ts[l_ts] = {
                    "point_id": f"latest_{l_ts}",
                    "recorded_at_ms": l_ts,
                    "decision_asof_ms": l_ts,
                    "source": "latest_valuation",
                    "metrics": {
                        "index_usd": l_px,
                        "short_buffer_usd": round(((l_px - ks) if side == "put" else (ks - l_px)), 2) if ks is not None else None,
                        "breakeven_usd": be_usd,
                        "short_mark_btc": self._exec_float(val_m.get("short_mark_btc")),
                        "long_mark_btc": self._exec_float(val_m.get("long_mark_btc")),
                        "realized_closed_pnl_btc": outcome.get("realized_closed_pnl_btc"),
                        "unrealized_mark_pnl_btc": outcome.get("unrealized_mark_pnl_btc"),
                        "float_pnl_btc": outcome.get("pnl_btc"),
                        "total_mtm_mark_pnl_btc": outcome.get("total_mtm_mark_pnl_btc"),
                    },
                }
            ordered_pts = [pts_by_ts[t] for t in sorted(pts_by_ts)]
            thinned = False
            cap_n = max(16, int(max_points))
            if len(ordered_pts) > cap_n:
                step = max(1, len(ordered_pts) // cap_n)
                ordered_pts = [p for i, p in enumerate(ordered_pts) if i == 0 or i == len(ordered_pts) - 1 or p.get("source") == "objective_evidence" or (i % step == 0)]
                thinned = True
            for _p in ordered_pts:
                _m = _p.get("metrics") or {}
                _px = _m.get("index_usd")
                _p.setdefault("asof_ms", _p.get("recorded_at_ms"))
                _p["spot_usd"] = _px
                if _px is not None and _px > 0 and ks is not None:
                    _p["short_distance_pct"] = round((((_px - ks) if side == "put" else (ks - _px)) / _px) * 100.0, 4)
                if m_cred is not None:
                    _p["max_profit_btc"] = m_cred
                for _k in (
                    "float_pnl_btc", "realized_closed_pnl_btc", "unrealized_mark_pnl_btc",
                    "total_mtm_mark_pnl_btc", "short_mark_btc", "long_mark_btc",
                    "short_buffer_usd", "breakeven_usd",
                ):
                    if _k in _m:
                        _p[_k] = _m[_k]
            has_mark_series = any(p["metrics"].get("total_mtm_mark_pnl_btc") is not None for p in ordered_pts)
            note_cn = (
                "已从 M1 指数分钟序列与客观证据档案还原真实路径；未采集逐分钟期权标记价的区间保留为空，不伪造插值。"
                if ordered_pts and not has_mark_series
                else ("已从客观证据档案与 M1 指数序列还原持仓路径。" if ordered_pts else "暂无持久化持仓采样点。")
            )
            return {"schema": locked_compare.SERIES_SCHEMA, "episode": synth,
                    "live_execution": deepcopy(summary), "real_pnl_aligned": True,
                    "settlement": None,
                    "series_sources": series_sources,
                    "series_note_cn": note_cn,
                    "m1_checks": list((m1_hist or {}).get("checks") or []),
                    "thesis_ledger": {"schema": thesis_ledger.SCHEMA, "status": "NO_SAMPLES", "theses": [], "llm_call_count": 0},
                    "hold_review": None, "points": ordered_pts, "gaps": [], "thinned": thinned,
                    "retention": self.locked_retention_policy(),
                    "unreadable_points": 0, "llm_call_count": 0, "execution_allowed": False}
        if not re.fullmatch(r"lce_[0-9a-f]{24}", ep_id):
            raise WorkbenchError(400, "invalid_episode_id", "invalid locked policy id")
        try:
            index = self.locked_candidates.episode_observations(episode_id)
        except locked_store.LockedCandidateError as exc:
            raise WorkbenchError(404 if exc.code == "episode_not_found" else 409, exc.code, exc.code) from exc
        observations = index["observations"]
        stored_series = self.locked_candidates.read_series(episode_id)
        points = [row for row in observations if row.get("kind") == "point" and row.get("point_id")]
        # rows folded out of the index after retention live on in the series file
        known = {row["point_id"] for row in points}
        points += [{"kind": "point", "point_id": pid, "recorded_at_ms": row.get("recorded_at_ms"),
                    "step": row.get("step"), "thinned": True}
                   for pid, row in stored_series.items() if pid not in known]
        points.sort(key=lambda row: (int(row.get("recorded_at_ms") or 0), str(row.get("point_id"))))
        gaps = [{"recorded_at_ms": row.get("recorded_at_ms"), "reason": (row.get("gap") or {}).get("reason"),
                 "expired": bool((row.get("gap") or {}).get("expired"))}
                for row in observations if row.get("kind") != "point"]
        total_points = len(points)
        all_points = list(points)
        # Long episodes are thinned evenly; the first and last point are always kept.
        if len(points) > max_points:
            stride = (len(points) - 1) / (max_points - 1)
            points = [points[round(i * stride)] for i in range(max_points)]
        cache = self._series_metrics_cache()
        local = {pid: row["metrics"] for pid, row in stored_series.items()}
        with self._series_lock:
            missing = [row["point_id"] for row in points if not row.get("thinned")
                       and not _current_metrics(local.get(row["point_id"]))
                       and not _current_metrics(cache.get(row["point_id"]))]
        computed: dict[str, dict[str, Any]] = {}
        if missing:
            baseline = None
            wanted = [index["baseline_point_id"], *[pid for pid in missing if pid != index["baseline_point_id"]]]
            for point_id, point, error in self.locked_candidates.iter_points(wanted):
                if point is None:
                    continue
                if baseline is None and point_id == index["baseline_point_id"]:
                    baseline = point
                if baseline is None:
                    break
                if point_id in missing:
                    try:
                        computed[point_id] = locked_compare.point_metrics(point, baseline)
                    except Exception:
                        continue
            if computed:
                with self._series_lock:
                    cache.update(computed)
                    if len(cache) > 20_000:
                        for key in list(cache)[: len(cache) - 20_000]:
                            cache.pop(key, None)
                    snapshot = dict(cache)
                # A GET never writes the locked store; retention backfills the series file.
                self._save_series_cache(snapshot)
        episode = index["episode"]
        try:
            _, by_hand_id, _, _, raw_by_exec_id, _ = self._live_execution_index()
            live_summary = self._match_live_for_episode(episode, by_hand_id)
            if live_summary is not None:
                raw_ep_match = raw_by_exec_id.get(str(live_summary.get("exec_episode_id") or ""))
                if isinstance(raw_ep_match, Mapping):
                    raw_trades = (raw_ep_match.get("ledger") or {}).get("trades") if isinstance(raw_ep_match.get("ledger"), Mapping) else None
                    if not isinstance(raw_trades, list):
                        raw_trades = raw_ep_match.get("trades")
                    if isinstance(raw_trades, list) and raw_trades:
                        live_summary = {**live_summary, "trades": raw_trades}
        except Exception:
            live_summary = None

        series, unreadable = [], 0
        for row in points:
            pid = row["point_id"]
            metrics = next((m for m in (computed.get(pid), local.get(pid), cache.get(pid)) if _current_metrics(m)),
                           None) or local.get(pid) or cache.get(pid)
            if metrics is None:
                unreadable += 1
                continue
            pt_ts = self._exec_int(metrics.get("asof_ms")) or self._exec_int(row.get("recorded_at_ms"))
            if live_summary is not None:
                metrics = self._realign_metrics_for_live(metrics, pt_ts, live_summary)
            series.append({"step": row.get("step"), "recorded_at_ms": row.get("recorded_at_ms"),
                           "point_id": pid, **metrics})
        ledger_rows = []
        for row in all_points:
            pid = row["point_id"]
            metrics = next((m for m in (computed.get(pid), local.get(pid), cache.get(pid)) if _current_metrics(m)),
                           None) or local.get(pid) or cache.get(pid)
            if metrics is not None:
                pt_ts = self._exec_int(metrics.get("asof_ms")) or self._exec_int(row.get("recorded_at_ms"))
                if live_summary is not None:
                    metrics = self._realign_metrics_for_live(metrics, pt_ts, live_summary)
                    if metrics.get("post_live_settled"):
                        continue
                ledger_rows.append({"point_id": pid, "recorded_at_ms": row.get("recorded_at_ms"), "metrics": metrics})
        contract = episode.get("contract") if isinstance(episode.get("contract"), Mapping) else {}
        try:
            ledger = thesis_ledger.build(
                ledger_rows, side=str(contract.get("side") or ""), now_ms=self.clock_ms(),
                interval_ms=self.config.locked_sample_interval_ms,
                baseline_point_id=episode.get("t0_baseline_point_id"),
                expiry_ms=contract.get("expiry_ms"), active=episode.get("status") == "active")
        except Exception as exc:
            ledger = {"schema": thesis_ledger.SCHEMA, "status": "ERROR", "error_type": type(exc).__name__,
                      "theses": [], "llm_call_count": 0}
        out = {"schema": locked_compare.SERIES_SCHEMA, "episode": index["episode"],
               "settlement": None if live_summary is not None else self.locked_settlements().get(episode_id),
               "thesis_ledger": ledger,
               "hold_review": self.hold_review_state(episode_id, episode=episode, ledger=ledger),
               "points": series, "gaps": gaps, "thinned": len(points) < total_points,
               "retention": self.locked_retention_policy(),
               "unreadable_points": unreadable, "llm_call_count": 0, "execution_allowed": False}
        if live_summary is not None:
            out["live_execution"] = deepcopy(live_summary)
            out["real_pnl_aligned"] = True
        return out

    def _warm_series_metrics(self, episode: Mapping[str, Any], point: Mapping[str, Any], *,
                             point_id: str | None = None) -> dict[str, Any] | None:
        """The appended point is in memory: compute its metrics now instead of re-reading it later."""
        try:
            point_id = point_id or locked_store._hash(point)
            cache = self._series_metrics_cache()
            if _current_metrics(cache.get(point_id)):
                return cache[point_id]
            baseline_id = episode["t0_baseline_point_id"]
            baseline = self._series_baselines.get(baseline_id)
            if baseline is None:
                found = next(self.locked_candidates.iter_points([baseline_id]), (None, None, "missing"))
                if found[1] is None:
                    return None
                baseline = self._series_baselines[baseline_id] = found[1]
                if len(self._series_baselines) > SERIES_BASELINE_LIMIT:
                    self._series_baselines.pop(next(iter(self._series_baselines)))
            metrics = locked_compare.point_metrics(point, baseline)
            with self._series_lock:
                cache[point_id] = metrics
            return metrics
        except Exception:
            return None  # the series endpoint computes it on demand instead

    SETTLEMENT_SCHEMA = "locked_candidate_settlement@1.0.0"
    SETTLEMENT_RETRY_MS = 10 * 60_000
    SETTLEMENT_GIVE_UP_MS = 48 * 3_600_000

    def _settlements_path(self) -> Path:
        return self.config.state_dir / "locked_settlements.json"

    def locked_settlements(self) -> dict[str, Any]:
        loaded = _read_json(self._settlements_path(), {})
        rows = loaded.get("episodes") if loaded.get("schema") == self.SETTLEMENT_SCHEMA else None
        return dict(rows) if isinstance(rows, Mapping) else {}

    def _settle_expired_locks(self, now_ms: int) -> None:
        """After expiry: delivery price -> terminal payout -> t0 net credit minus payout. Never raises."""
        try:
            if os.environ.get("ASTRA_SHADOW_SETTLEMENT_ENABLED", "1").strip() == "0":
                return
            if os.environ.get("ASTRA_PLAYER_EXECUTION_MODE", "").strip().upper() in self.LIVE_MODES:
                return
            exec_mode = str(self._read_public_exec_status().get("mode") or "").strip().upper()
            if exec_mode in self.LIVE_MODES:
                return
            settled = self.locked_settlements()
            pending = [e for e in self.locked_candidates.list()
                       if (e.get("status") == "expired" or (e.get("status") == "stopped" and e.get("ai_shadow")))
                       and settled.get(e["episode_id"], {}).get("status") != "settled"
                       and isinstance((e.get("contract") or {}).get("expiry_ms"), int)
                       and now_ms >= e["contract"]["expiry_ms"] + 2 * 60_000]
        except Exception:
            return
        changed = False
        for episode in pending:
            episode_id = episode["episode_id"]
            previous = settled.get(episode_id)
            retry_ms = 60 * 60_000 if previous else self.SETTLEMENT_RETRY_MS
            last_attempt = max(self._settlement_attempts.get(episode_id, 0), (previous or {}).get("settled_at_ms", 0))
            if now_ms - last_attempt < retry_ms:
                continue
            self._settlement_attempts[episode_id] = now_ms
            contract = episode["contract"]
            row: dict[str, Any] = {"episode_id": episode_id, "expiry_ms": contract["expiry_ms"], "settled_at_ms": now_ms,
                                   "actual_trade_pnl_recorded": False, "llm_call_count": 0}
            try:
                delivery = self.delivery_price_fetch(contract["expiry_ms"])
            except Exception as exc:
                delivery, row["fetch_error"] = None, type(exc).__name__
            if delivery is None:
                if previous or now_ms - contract["expiry_ms"] < self.SETTLEMENT_GIVE_UP_MS:
                    continue  # not published yet; retry later
                row.update(status="delivery_price_unavailable")
            else:
                quantity = float(contract.get("quantity_btc") or 1.0)
                payout = underwriting_core.inverse_spread_payout(contract["side"], contract["short_strike_usd"],
                                                          contract["long_strike_usd"], delivery["delivery_price_usd"], quantity)
                entry = None
                delivery_fee = 0.0
                cond_deliv = False
                found = next(self.locked_candidates.iter_points([episode["t0_baseline_point_id"]]), (None, None, None))
                if found[1] is not None:
                    snapshot = locked_compare._point_snapshot(found[1])
                    entry = locked_compare._number(((snapshot.get("economics") or {}).get("net_credit_after_entry_fee_btc")))
                    sp_s, sp_l, df_rate, df_cap = underwriting_core.snapshot_delivery_periods(snapshot)
                    if sp_s in underwriting_core.CONDITIONAL_DELIVERY_PERIODS or sp_l in underwriting_core.CONDITIONAL_DELIVERY_PERIODS:
                        cond_deliv = True
                        delivery_fee = underwriting_core.conditional_delivery_fee_btc(
                            contract["side"], contract["short_strike_usd"], contract["long_strike_usd"],
                            delivery["delivery_price_usd"], quantity,
                            short_period=sp_s, long_period=sp_l,
                            rate_btc_per_unit=df_rate, cap_payoff_ratio=df_cap,
                        )
                net_res = None if entry is None else entry - payout - delivery_fee
                row.update(status="settled", delivery=delivery, payout_btc=payout,
                           delivery_fee_btc=delivery_fee,
                           entry_after_fee_btc=entry,
                           settlement_result_btc=net_res,
                           settlement_result_usd=None if net_res is None else net_res * delivery["delivery_price_usd"],
                           meaning_cn=(
                               "按交易所交割价计算的到期静态结果：锁定时扣入场费后信用减去到期赔付与实值条件性交割费（币本位；虚值交割费为 0）；不是实际成交记录。"
                               if cond_deliv else
                               "按交易所交割价计算的到期静态结果：锁定时扣入场费后信用减去到期赔付（币本位）；日度期权交割费按 0；不是实际成交记录。"
                           ))
                if previous:
                    row["prior_unavailable"] = previous
            settled[episode_id] = row
            changed = True
            if self.chain_audit is not None:
                self.chain_audit.event("lock_settled", now_ms, {k: v for k, v in row.items() if v is not None})
        if changed:
            try:
                path = self._settlements_path()
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"schema": self.SETTLEMENT_SCHEMA, "episodes": settled},
                                          ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                os.replace(tmp, path)
            except OSError:
                pass

    def _series_cache_path(self) -> Path:
        return self.config.state_dir / "locked_series_cache.json"

    def _series_metrics_cache(self) -> dict[str, dict[str, Any]]:
        """Metrics of immutable points survive restarts; a damaged file is simply rebuilt."""
        with self._series_lock:
            if self._series_cache is None:
                loaded = _read_json(self._series_cache_path(), {})
                points = loaded.get("points") if loaded.get("schema") == locked_compare.SERIES_SCHEMA else None
                self._series_cache = dict(points) if isinstance(points, Mapping) else {}
            return self._series_cache

    def _save_series_cache(self, points: Mapping[str, Any]) -> None:
        try:
            path = self._series_cache_path()
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"schema": locked_compare.SERIES_SCHEMA, "points": points},
                                      ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass  # the cache only saves time

    def _locked_candidate_reading(self, episode_id: str) -> dict[str, Any]:
        episode = next((item for item in self.locked_candidate_list()["episodes"]
                        if item["episode_id"] == episode_id), None)
        if episode is None:
            raise WorkbenchError(404, "episode_not_found", "locked policy not found")
        if episode.get("index_error"):
            raise WorkbenchError(409, "index_integrity_error", "this policy index is unavailable")

        live_exec = episode.get("live_execution") if isinstance(episode.get("live_execution"), Mapping) else None
        raw_exec: dict[str, Any] | None = None
        if live_exec is not None and live_exec.get("exec_episode_id"):
            try:
                _, _, _, _, raw_by_exec_id, _ = self._live_execution_index()
                raw_exec = raw_by_exec_id.get(str(live_exec["exec_episode_id"]))
            except Exception:
                raw_exec = None

        if episode.get("synthesized") and live_exec is not None:
            c = episode.get("contract") if isinstance(episode.get("contract"), Mapping) else {}
            side = str(c.get("side") or live_exec.get("side") or "").strip().lower()
            ks = self._exec_float(c.get("short_strike_usd"))
            kl = self._exec_float(c.get("long_strike_usd"))
            width = abs(ks - kl) if (ks is not None and kl is not None) else None
            expiry = c.get("expiry_ms")
            now_ms = self.clock_ms()
            val = live_exec.get("valuation") if isinstance(live_exec.get("valuation"), Mapping) else {}
            entry_m = live_exec.get("entry") if isinstance(live_exec.get("entry"), Mapping) else {}
            tp_m = live_exec.get("tp") if isinstance(live_exec.get("tp"), Mapping) else None
            trades_list = deepcopy(((raw_exec or {}).get("ledger") or {}).get("trades") or (raw_exec or {}).get("trades") or [])
            cmds_list = deepcopy((raw_exec or {}).get("commands") or (raw_exec or {}).get("open_or_unknown_commands") or [])
            obs_m = deepcopy(live_exec.get("observations") or ((raw_exec or {}).get("ledger") or {}).get("observations") or (raw_exec or {}).get("observations"))
            fill_avgs = self._compute_fill_averages(trades_list, entry_m, tp_m)
            enrich = self._load_exec_hand_enrichment(live_exec, include_series=True)
            frozen = enrich.get("frozen") or {}
            m1_hist = enrich.get("m1_history")
            obj_rows = enrich.get("objective_evidence") or []
            hist_revs = enrich.get("historical_reviews") or []

            ep_copy = deepcopy(episode)
            if isinstance(ep_copy.get("ai_shadow"), dict) and isinstance(enrich.get("ai_shadow_extra"), Mapping):
                for ek, ev in enrich["ai_shadow_extra"].items():
                    if ev is not None:
                        ep_copy["ai_shadow"].setdefault(ek, ev)

            m_qty = self._exec_float(live_exec.get("matched_qty_btc"))
            m_cred = self._exec_float(live_exec.get("matched_net_credit_btc"))
            cred_unit = (m_cred / m_qty) if (m_qty and m_qty > 0 and m_cred is not None) else None
            be_usd = self._inverse_breakeven_usd(side, ks, cred_unit)
            e_spot = self._exec_float(live_exec.get("entry_spot_usd")) or self._exec_float((live_exec.get("m1_status") or {}).get("entry_index_usd") if isinstance(live_exec.get("m1_status"), Mapping) else None)
            f_spot = self._exec_float(frozen.get("index_usd"))
            cur_spot = self._exec_float(val.get("spot_usd"))
            em_usd = self._exec_float(frozen.get("expected_move_usd"))
            e_buf = round(((e_spot - ks) if side == "put" else (ks - e_spot)), 2) if (e_spot is not None and ks is not None) else None
            f_buf = round(((f_spot - ks) if side == "put" else (ks - f_spot)), 2) if (f_spot is not None and ks is not None) else None
            c_buf = round(((cur_spot - ks) if side == "put" else (ks - cur_spot)), 2) if (cur_spot is not None and ks is not None) else None
            buf_delta = round(c_buf - e_buf, 2) if (c_buf is not None and e_buf is not None) else None
            e_buf_pct = round((e_buf / e_spot) * 100.0, 3) if (e_buf is not None and e_spot and e_spot > 0) else None
            c_buf_pct = round((c_buf / cur_spot) * 100.0, 3) if (c_buf is not None and cur_spot and cur_spot > 0) else None
            e_sigma = round(e_buf / em_usd, 3) if (e_buf is not None and em_usd and em_usd > 0) else None
            c_sigma = round(c_buf / em_usd, 3) if (c_buf is not None and em_usd and em_usd > 0) else None

            out_m = ep_copy.get("outcome") if isinstance(ep_copy.get("outcome"), Mapping) else {}
            conv = out_m.get("usdt_conversion") if isinstance(out_m.get("usdt_conversion"), Mapping) else self._resolve_usdt_conversion_rate(val=val, fallback_spot=e_spot)
            m1_st = live_exec.get("m1_status") if isinstance(live_exec.get("m1_status"), Mapping) else {}
            m1_gs = (
                (m1_hist.get("grid_stats") if isinstance(m1_hist, Mapping) and isinstance(m1_hist.get("grid_stats"), Mapping) else None)
                or (m1_st.get("grid_stats") if isinstance(m1_st.get("grid_stats"), Mapping) else None)
                or ((live_exec.get("m1_summary") or {}).get("grid_stats") if isinstance(live_exec.get("m1_summary"), Mapping) else None)
            )
            def _fmt_usd(x: float | None) -> str:
                return f"${x:,.2f}" if x is not None else "—"
            def _fmt_signed_usd(x: float | None) -> str:
                return (f"+${x:,.2f}" if x > 0 else f"-${abs(x):,.2f}" if x < 0 else "$0.00") if x is not None else "—"
            def _fmt_btc(x: float | None) -> str:
                if x is None:
                    return "—"
                s = f"{x:.8f}".rstrip("0").rstrip(".")
                return f"{s} BTC"

            compare_rows: list[dict[str, Any]] = [
                {
                    "key": "index_spot",
                    "label": "标的指数（BTC/USD）",
                    "baseline_text": _fmt_usd(e_spot) + (f"（冻结 {_fmt_usd(f_spot)}）" if (f_spot is not None and e_spot != f_spot) else ""),
                    "latest_text": _fmt_usd(cur_spot),
                    "delta_text": _fmt_signed_usd(round(cur_spot - e_spot, 2)) if (cur_spot is not None and e_spot is not None) else "—",
                    "status": "changed" if (cur_spot is not None and e_spot is not None and cur_spot != e_spot) else "same",
                },
                {
                    "key": "short_buffer",
                    "label": f"短腿缓冲（短腿 {_fmt_usd(ks)}）",
                    "baseline_text": (_fmt_usd(e_buf) + (f" · {e_buf_pct:.2f}%" if e_buf_pct is not None else "") + (f" · {e_sigma:.2f}σ" if e_sigma is not None else "")) if e_buf is not None else "—",
                    "latest_text": (_fmt_usd(c_buf) + (f" · {c_buf_pct:.2f}%" if c_buf_pct is not None else "") + (f" · {c_sigma:.2f}σ" if c_sigma is not None else "")) if c_buf is not None else "—",
                    "delta_text": (_fmt_signed_usd(buf_delta) + ("（更安全）" if buf_delta > 0 else "（余量收窄）" if buf_delta < 0 else "")) if buf_delta is not None else "—",
                    "status": "improved" if (buf_delta is not None and buf_delta > 0) else ("adverse" if (buf_delta is not None and buf_delta < 0) else "same"),
                },
                {
                    "key": "breakeven",
                    "label": "实盘盈亏平衡点（逆向）",
                    "baseline_text": _fmt_usd(be_usd),
                    "latest_text": "空头义务已解除" if live_exec.get("short_liability_cleared") else _fmt_usd(be_usd),
                    "delta_text": _fmt_signed_usd(round((be_usd - cur_spot) if side == "call" else (cur_spot - be_usd), 2)) if (be_usd is not None and cur_spot is not None and not live_exec.get("short_liability_cleared")) else "—",
                    "status": "improved" if live_exec.get("short_liability_cleared") else "same",
                },
            ]
            if em_usd is not None:
                compare_rows.append({
                    "key": "expected_move",
                    "label": "冻结预期波动（1σ）",
                    "baseline_text": _fmt_usd(em_usd) + (f"（冻结缓冲 {_fmt_usd(f_buf)}）" if f_buf is not None else ""),
                    "latest_text": f"剩余 {c_sigma:.2f}σ" if c_sigma is not None else "—",
                    "delta_text": f"{(c_sigma - e_sigma):+.2f}σ" if (c_sigma is not None and e_sigma is not None) else "—",
                    "status": "same",
                })
            tp_ord_st = str((tp_m or {}).get("order_status") or (tp_m or {}).get("substate") or "")
            short_pos_v = self._exec_float(live_exec.get("short_pos_btc"))
            prot_pos_v = self._exec_float(live_exec.get("prot_pos_btc"))
            compare_rows.append({
                "key": "short_leg_tp",
                "label": "空头义务与 TP85",
                "baseline_text": f"卖 {m_qty or '—'} BTC @ {_fmt_btc(fill_avgs.get('avg_es_btc'))}",
                "latest_text": (
                    f"已清零（TP 已成交 @ {_fmt_btc(fill_avgs.get('avg_tp_btc'))}）"
                    if live_exec.get("short_liability_cleared")
                    else f"剩余 {short_pos_v if short_pos_v is not None else '—'} BTC · TP {tp_ord_st or '—'}"
                ),
                "delta_text": "义务解除" if live_exec.get("short_liability_cleared") else "持有中",
                "status": "improved" if live_exec.get("short_liability_cleared") else "same",
            })
            lb_bid = self._exec_float(val.get("long_bid_btc"))
            lb_ask = self._exec_float(val.get("long_ask_btc"))
            lb_mark = self._exec_float(val.get("long_mark_btc"))
            compare_rows.append({
                "key": "long_leg_quote",
                "label": "保护腿（多头）报价",
                "baseline_text": f"买 {live_exec.get('ep_filled_btc') or '—'} BTC @ {_fmt_btc(fill_avgs.get('avg_ep_btc'))}",
                "latest_text": (
                    f"持仓 {prot_pos_v or 0} BTC · 标记 {_fmt_btc(lb_mark)} · 买一 {'无买盘' if out_m.get('long_bid_empty') else _fmt_btc(lb_bid)} · 卖一 {_fmt_btc(lb_ask)}"
                ),
                "delta_text": "无可执行买盘（非零价值）" if out_m.get("long_bid_empty") else ("有报价" if lb_bid is not None else "—"),
                "status": "warn" if out_m.get("long_bid_empty") else "same",
            })
            if m1_gs:
                compare_rows.append({
                    "key": "m1_grid",
                    "label": "M1 机械网格核验",
                    "baseline_text": f"规则 {m1_st.get('invalidation') or (m1_hist or {}).get('invalidation') or '—'} · 5m 网格",
                    "latest_text": f"到期 {m1_gs.get('due_total', 0)} · 通过 {m1_gs.get('checked_ok', 0)} · 触发 {m1_gs.get('triggered', 0)} · 不可核验 {m1_gs.get('uncheckable', 0)}",
                    "delta_text": (
                        f"已停止（{m1_gs.get('stopped_reason')}）" if m1_gs.get("stopped_reason")
                        else f"补采轮询 {m1_gs.get('retry_polls', 0)} 次"
                    ),
                    "status": "adverse" if (m1_gs.get("triggered") or 0) > 0 else ("warn" if (m1_gs.get("uncheckable") or 0) > 0 else "improved"),
                })
            elif m1_st:
                unck = m1_st.get("uncheckable") if isinstance(m1_st.get("uncheckable"), Mapping) else {}
                due_arr = unck.get("due_checkpoints") if isinstance(unck.get("due_checkpoints"), list) else []
                compare_rows.append({
                    "key": "m1_grid",
                    "label": "M1 机械网格核验",
                    "baseline_text": f"规则 {m1_st.get('invalidation') or '—'} · 5m 网格",
                    "latest_text": f"状态 {m1_st.get('health') or '—'} · 待核网格 {len(due_arr)}" + (f"（轮询 {unck.get('consecutive_failures')} 次）" if unck.get("consecutive_failures") else ""),
                    "delta_text": "空头已清零，历史异常不再构成当前风险" if live_exec.get("short_liability_cleared") else (str(unck.get("gap_kind") or "—")),
                    "status": "same" if live_exec.get("short_liability_cleared") else ("warn" if due_arr else "improved"),
                })
            if frozen.get("pin_strike_usd") is not None or hist_revs:
                last_pin = None
                if hist_revs:
                    ld = hist_revs[-1].get("evidence_diag") if isinstance(hist_revs[-1].get("evidence_diag"), Mapping) else {}
                    last_pin = self._exec_float(ld.get("pin_strike_usd") or hist_revs[-1].get("pin_strike_usd"))
                if frozen.get("pin_strike_usd") is not None or last_pin is not None:
                    compare_rows.append({
                        "key": "pin_strike",
                        "label": "同到期 Pin 位置",
                        "baseline_text": _fmt_usd(self._exec_float(frozen.get("pin_strike_usd"))),
                        "latest_text": _fmt_usd(last_pin) if last_pin is not None else "未采集最新 Pin",
                        "delta_text": _fmt_signed_usd(round(last_pin - float(frozen["pin_strike_usd"]), 2)) if (last_pin is not None and frozen.get("pin_strike_usd") is not None) else "—",
                        "status": "same",
                    })
            if frozen.get("flow_4h") is not None or frozen.get("flow_12h") is not None:
                compare_rows.append({
                    "key": "spot_flow",
                    "label": "入场冻结现货主动流",
                    "baseline_text": f"4h {frozen.get('flow_4h', '—')} · 12h {frozen.get('flow_12h', '—')}",
                    "latest_text": "（见客观证据档案 / 历史复核）",
                    "delta_text": "—",
                    "status": "same",
                })

            obs_count = len(obj_rows) or len((m1_hist or {}).get("bars") or []) or len(hist_revs)
            limitations: list[str] = []
            if not obj_rows:
                limitations.append("本局尚无维护侧车写入的逐点期权标记价序列，曲线以真实指数与成交锚点呈现，不伪造插值。")
            if out_m.get("long_bid_empty"):
                limitations.append("残余保护腿当前盘口无买单（long_bid_btc=null），即时变现下限按 0 计算，不代表合约真实零价值。")
            if live_exec.get("short_liability_cleared") and not live_exec.get("cashflow_settled"):
                limitations.append("空头义务已解除（TP 成交），M1 实时轮询已停止，等待到期官方结算。")

            return {
                "schema": locked_compare.SCHEMA,
                "synthesized": True,
                "episode": ep_copy,
                "fixed_contract": {**dict(c), "width_usd": width},
                "baseline": {
                    "asof_ms": live_exec.get("entry_started_at_ms"),
                    "frozen_at_ms": frozen.get("frozen_at_ms"),
                    "frozen_index_usd": f_spot,
                    "entry_spot_usd": e_spot,
                    "entry_buffer_usd": e_buf,
                    "entry_buffer_pct": e_buf_pct,
                    "expected_move_usd": em_usd,
                    "frozen_credit_btc": frozen.get("credit_btc"),
                    "actual_breakeven_usd": be_usd,
                    "fill_averages": fill_avgs,
                    "matched_net_credit_btc": m_cred,
                    "credit_per_btc": round(cred_unit, 8) if cred_unit is not None else None,
                    "observations": obs_m,
                },
                "latest": {
                    "asof_ms": val.get("valuation_asof_ms") or live_exec.get("updated_at_ms"),
                    "spot_usd": cur_spot,
                    "buffer_usd": c_buf,
                    "buffer_pct": c_buf_pct,
                    "long_mark_btc": lb_mark,
                    "long_bid_btc": lb_bid,
                    "long_ask_btc": lb_ask,
                    "long_bid_empty": out_m.get("long_bid_empty"),
                    "executable_quote_state": out_m.get("executable_quote_state"),
                    "phase": live_exec.get("phase"),
                    "short_liability_cleared": live_exec.get("short_liability_cleared"),
                    "cashflow_settled": live_exec.get("cashflow_settled"),
                },
                "overview": {
                    "remaining_to_expiry_ms": max(0, expiry - now_ms) if isinstance(expiry, int) else None,
                    "baseline_breakeven_usd": be_usd,
                    "entry_buffer_usd": e_buf,
                    "current_buffer_usd": c_buf,
                    "buffer_delta_usd": buf_delta,
                    "expected_move_usd": em_usd,
                    "entry_sigma": e_sigma,
                    "current_sigma": c_sigma,
                    "reference_result": {
                        "realized_closed_pnl_btc": out_m.get("realized_closed_pnl_btc"),
                        "unrealized_mark_pnl_btc": out_m.get("unrealized_mark_pnl_btc"),
                        "total_mtm_mark_pnl_btc": out_m.get("total_mtm_mark_pnl_btc"),
                        "total_mtm_executable_pnl_btc": out_m.get("total_mtm_executable_pnl_btc"),
                        "pnl_btc": out_m.get("pnl_btc"),
                        "pnl_usdt": out_m.get("pnl_usdt"),
                    },
                    "path_now": (
                        "SHORT_LIABILITY_CLEARED" if live_exec.get("short_liability_cleared")
                        else ("OUTSIDE_SHORT" if (c_buf is not None and c_buf > 0) else ("AT_OR_INSIDE_SHORT" if c_buf is not None else None))
                    ),
                },
                "rows": compare_rows,
                "explanations": {},
                "process": {"observed_count": obs_count, "gaps": []},
                "m1_history": (
                    {
                        "grid_stats": m1_gs,
                        "had_historical_uncheckable": bool((m1_hist or {}).get("had_historical_uncheckable") or m1_st.get("had_historical_uncheckable") or ((m1_gs or {}).get("historical_uncheckable_count") or 0) > 0),
                        "checks": list((m1_hist or {}).get("checks") or [])[-192:],
                        "bar_count": (m1_hist or {}).get("bar_count"),
                        "conflict_count": (m1_hist or {}).get("conflict_count"),
                        "source": (m1_hist or {}).get("source") or ("m1_history" if m1_hist else "public_status"),
                    }
                    if (m1_hist or m1_gs or m1_st)
                    else None
                ),
                "objective_evidence": obj_rows[-96:],
                "historical_review_count": len(hist_revs),
                "fill_averages": fill_avgs,
                "observations": obs_m,
                "usdt_conversion": conv,
                "sampling": {
                    "interval_ms": self.config.locked_sample_interval_ms,
                    "sampler_thread": self._sampler_running,
                    "retention": self.locked_retention_policy(),
                    "collector_error": self._locked_refresh_error or self._last_refresh_error,
                    "max_active": self.config.locked_max_active,
                },
                "limitations_cn": limitations,
                "settlement": None,
                "live_execution": deepcopy(dict(live_exec)),
                "trades": trades_list,
                "commands": cmds_list,
                "two_stage_settlement": deepcopy(((raw_exec or {}).get("ledger") or {}).get("two_stage_settlement")),
                "llm_call_count": 0,
            }

        # Only selected files are stat'ed; unchanged immutable points need not be
        # decompressed, replayed and projected for each reader/tab.
        paths = [self.locked_candidates.index_path]
        signature: list[Any] = []
        for path in paths:
            try:
                stat = path.stat()
                signature.append((str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
            except FileNotFoundError:
                signature.append((str(path), None))
        try:
            hr = (self._read_state_cached().get("hold_review") or {}).get(episode_id)
            signature.append(hr.get("updated_at_ms") if isinstance(hr, Mapping) else None)
        except Exception:
            signature.append(None)
        try:
            signature += [self.locked_candidates.point_read_signature(episode[key])
                          for key in ("t0_baseline_point_id", "latest_point_id")]
        except locked_store.LockedCandidateError as exc:
            raise WorkbenchError(409, exc.code, "this policy evidence is unavailable") from exc
        cached = self._locked_detail_cache.get(episode_id)
        if cached is None or cached[0] != signature:
            result = self._locked_candidate_projection(episode_id, include_raw=False)
            # The page reads each row's text and values. Per-row raw sources (hundreds of KB for
            # the context rows) stay behind the exact-pair evidence endpoint.
            for row in result.get("rows") or []:
                if isinstance(row, dict) and row.pop("raw", None) is not None:
                    row["raw_deferred"] = True
            self._locked_detail_cache[episode_id] = (signature, result)
            while len(self._locked_detail_cache) > 4:
                self._locked_detail_cache.pop(next(iter(self._locked_detail_cache)))
        else:
            result = cached[1]
        result = deepcopy(result)
        if live_exec is not None:
            result["settlement"] = None
            result["live_execution"] = deepcopy(dict(live_exec))
            if isinstance(result.get("episode"), dict):
                result["episode"]["live_execution"] = deepcopy(dict(live_exec))
            result["trades"] = deepcopy(((raw_exec or {}).get("ledger") or {}).get("trades") or (raw_exec or {}).get("trades") or [])
            result["commands"] = deepcopy((raw_exec or {}).get("commands") or (raw_exec or {}).get("open_or_unknown_commands") or [])
            result["two_stage_settlement"] = deepcopy(((raw_exec or {}).get("ledger") or {}).get("two_stage_settlement"))
        else:
            result["settlement"] = self.locked_settlements().get(episode_id)
        expiry = result.get("fixed_contract", {}).get("expiry_ms")
        if isinstance(expiry, int):
            result["overview"]["remaining_to_expiry_ms"] = max(0, expiry - self.clock_ms())
        result["overview"]["path_now"] = self._lock_path_now(episode_id, result, self.clock_ms())
        result["sampling"]["collector_error"] = self._locked_refresh_error or self._last_refresh_error
        return result

    PATH_SAMPLE_FRESH_MS = 10 * 60_000   # the thesis ledger's gap rule
    PATH_TOUCH_BASIS_CN = "按锁定后的采样点判断（约每分钟一个）：两次采样之间的短暂触及看不到"

    def _lock_first_touch(self, episode_id: str, overview: Mapping[str, Any]) -> tuple[int | None, int]:
        """(time of the first sample since lock with the short leg reached, samples read). Reads the
        series metrics already on disk or in the cache (the thesis ledger's L1 key short_distance_pct);
        points whose metrics were never computed are skipped, the detail's latest distance is checked too."""
        index = self.locked_candidates.episode_observations(episode_id)
        stored = self.locked_candidates.read_series(episode_id)
        cache = self._series_metrics_cache()
        times = {row["point_id"]: row.get("recorded_at_ms") for row in index["observations"]
                 if row.get("kind") == "point" and row.get("point_id")}
        for pid, row in stored.items():
            times.setdefault(pid, row.get("recorded_at_ms"))
        start = times.get(index.get("baseline_point_id"))
        checked = 0
        for pid, at in sorted(((p, t) for p, t in times.items() if isinstance(t, int)), key=lambda pt: pt[1]):
            if isinstance(start, int) and at < start:
                continue
            metrics = (stored.get(pid) or {}).get("metrics") or cache.get(pid) or {}
            distance = metrics.get("short_distance_pct") if isinstance(metrics, Mapping) else None
            if isinstance(distance, (int, float)) and not isinstance(distance, bool):
                checked += 1
                if distance <= 0:
                    return at, checked
        latest = (overview.get("short_distance") or {}) if isinstance(overview.get("short_distance"), Mapping) else {}
        value = latest.get("value")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            checked += 1
            if value <= 0:
                at = latest.get("asof_ms")
                return (at if isinstance(at, int) else self.clock_ms()), checked
        return None, checked

    def _lock_path_now(self, episode_id: str, result: Mapping[str, Any], now_ms: int) -> dict[str, Any]:
        """Conditional remaining risk of a locked policy (docs/opus/23 §2.2 ③, path statistics of
        docs/opus/16 §3.3-3.4): untouched since lock -> the next survival row; touched -> what a touch
        at that many hours left has led to. Only 08:00 UTC expiries with <= 24.5 hours left."""
        contract = result.get("fixed_contract") or {}
        side, expiry = contract.get("side"), contract.get("expiry_ms")
        out: dict[str, Any] = {"applicable": False, "why_cn": None, "side": side, "hours_left": None,
                               "touched": None, "survival": None, "touch_cn": None, "basis_cn": None,
                               "first_touch_ms": None, "samples_checked": 0, "touch_basis_cn": self.PATH_TOUCH_BASIS_CN}
        try:
            if side not in {"put", "call"} or not isinstance(expiry, int):
                out["why_cn"] = "合约方向或到期缺失"
                return out
            # frozen samples cannot say "not touched yet": only a live lock with a fresh sample
            if (result.get("episode") or {}).get("status") != "active":
                out["why_cn"] = "锁定已结束，不再给剩余路径的读数"
                return out
            latest_at = (result.get("latest") or {}).get("recorded_at_ms") or (result.get("latest") or {}).get("asof_ms")
            if not isinstance(latest_at, int) or now_ms - latest_at > self.PATH_SAMPLE_FRESH_MS:
                out["why_cn"] = "最近 10 分钟没有新采样，暂不判断是否触及"
                return out
            clock = session_clock.reading(now_ms, expiry)
            out["hours_left"] = clock.get("hours_to_expiry")
            ok, why = path_stats.daily_basis(clock)
            if not ok:
                out["why_cn"] = why
                return out
            first, checked = self._lock_first_touch(episode_id, result.get("overview") or {})
            out["samples_checked"] = checked
            if checked == 0:
                out["why_cn"] = "锁定后没有可读的采样，无法判断是否触及"
                return out
            out["applicable"] = True
            out["touched"] = first is not None
            if first is not None:
                out["first_touch_ms"] = first
                out["touch_cn"] = path_stats.touch_text((expiry - first) / 3_600_000)
                out["basis_cn"] = path_stats.TOUCH_NOTE_CN
            else:
                row = path_stats.next_survival(float(out["hours_left"]), side)
                if row is None:
                    out["why_cn"] = "已过最后一个统计时点（02:00 UTC）"
                else:
                    out["survival"] = {"hour_utc": row[0], "later_touch_pct": row[1], "beyond_pct": row[2]}
                out["basis_cn"] = path_stats.SURVIVAL_NOTE_CN
        except Exception as exc:  # a display reading never breaks the detail
            out.update({"applicable": False, "why_cn": "读数失败", "error_type": type(exc).__name__})
        return out

    def _locked_candidate_projection(self, episode_id: str, *, include_raw: bool,
                                     baseline_point_id: str | None = None,
                                     latest_point_id: str | None = None) -> dict[str, Any]:
        try:
            detail = (self.locked_candidates.detail_pair(episode_id, baseline_point_id, latest_point_id)
                      if baseline_point_id is not None and latest_point_id is not None
                      else self.locked_candidates.detail(episode_id))
            ai_shadow = (detail.get("episode") or {}).get("ai_shadow") or {}
            base_cand = ((detail.get("baseline") or {}).get("candidate") or {}) if isinstance(detail.get("baseline"), Mapping) else {}
            base_levels = base_cand.get("expiry_levels") if isinstance(base_cand, Mapping) else None
            if (self.config.shadow_dossier_root is not None and player_tracking is not None
                    and isinstance(ai_shadow, Mapping) and ai_shadow.get("dossier_id") and ai_shadow.get("hand_id")
                    and (not isinstance(base_levels, Mapping) or base_levels.get("computed_at_ms") is None)):
                try:
                    pd = player_tracking.dossier
                    src_path = (self.config.shadow_dossier_root / "dossiers"
                                / pd.key(ai_shadow["dossier_id"]) / "hands"
                                / pd.key(ai_shadow["hand_id"]) / "evidence" / "source.json")
                    if src_path.is_file():
                        src = pd.read(src_path)
                        side = ((detail.get("episode") or {}).get("contract") or {}).get("side")
                        for case in src.get("cases") or []:
                            if (pd.player.values(case, "L1.contract") or {}).get("side") == side:
                                ew = pd.player.values(case, "L3.expiry_walls") or {}
                                walls = ew.get("walls")
                                if isinstance(walls, Mapping):
                                    detail = {
                                        **detail,
                                        "baseline": {
                                            **detail["baseline"],
                                            "candidate": {
                                                **base_cand,
                                                "expiry_levels_backfill": {
                                                    "walls": dict(walls),
                                                    "asof_ms": ew.get("computed_at_ms") or (case.get("build") or {}).get("built_at_ms"),
                                                    "source": "shadow_dossier.evidence.source.L3.expiry_walls",
                                                },
                                            },
                                        },
                                    }
                                break
                except Exception:
                    pass
            result = locked_compare.build_followup(detail, now_ms=self.clock_ms(), include_raw=include_raw)
        except locked_store.LockedCandidateError as exc:
            raise WorkbenchError(404 if exc.code == "episode_not_found" else 409, exc.code, exc.code) from exc
        result["sampling"] = {"interval_ms": self.config.locked_sample_interval_ms,
                              "sampler_thread": self._sampler_running,
                              "retention": self.locked_retention_policy(),
                              "collector_error": self._locked_refresh_error or self._last_refresh_error,
                              "max_active": self.config.locked_max_active}
        latest = detail.get("latest") or {}
        candidate = deepcopy(latest.get("candidate") or {})
        snapshot = candidate.get("snapshot") or {}
        review_state, history = self.manual_review_state(), self._manual_review_receipt_history()
        candidate["review_display"] = review_display_for_candidate(
            candidate, review_state,
            wpem_package=self._display_wpem_package(snapshot.get("snapshot_id"), review_state, history, candidate.get("review")),
            model=self.config.model, now_ms=self.clock_ms(),
            accepted_history=history)
        accepted = locked_compare.public_review_explanation(candidate)
        if accepted is not None:
            # A later review is a separate annex. Neither immutable point nor
            # baseline's explanation is changed by a current display read.
            result["explanations"]["latest"]["accepted_review"] = accepted
            result["explanations"]["latest"]["review_added_after_point_capture"] = True
        result["llm_call_count"] = 0
        return result

    def _inquiry_reader(self) -> Any:
        """The research archive's question sheets (docs/opus/14), read-only."""
        reader = getattr(self, "_inquiry_reader_obj", None)
        if reader is None:
            root = os.environ.get("ASTRA_RESEARCH_ARCHIVE") or "/var/lib/xxproject/research_archive"
            hours = getattr(research_archive_core, "INQUIRY_HOURS_UTC", inquiry_view.SCHEDULED_HOURS_UTC)
            reader = self._inquiry_reader_obj = inquiry_view.InquiryReader(root, scheduled_hours=tuple(hours))
        return reader

    def inquiry(self, short: Any, long: Any, file: Any = None, *, summary: bool = False) -> dict[str, Any]:
        try:
            return self._inquiry_reader().view(short, long, file, summary=summary)
        except inquiry_view.InquiryViewError as exc:
            raise WorkbenchError(exc.status, exc.code, "question sheet request rejected") from exc
        except Exception as exc:   # noqa: BLE001 - an unreadable archive is a 503, never a dropped connection
            raise WorkbenchError(503, "research_archive_unreadable", type(exc).__name__) from exc

    def _au_context(self, session: Mapping[str, Any], shown: Any) -> dict[str, Any]:
        """What the audit step showed when it was opened or marked: the question sheet the page
        reported (checked against the contract's list) and the newest one the server sees, plus
        the model review the page reported. A failed archive read never fails the mark."""
        contract = session.get("contract") or {}
        shown = shown if isinstance(shown, Mapping) else {}
        review: dict[str, Any] = {}
        if shown.get("review_kind") in {"current", "historical", "program"}:
            review["review_kind"] = shown["review_kind"]
        at = shown.get("review_at_ms")
        if isinstance(at, int) and not isinstance(at, bool) and 0 <= at < 10 ** 14:
            review["review_at_ms"] = at
        out: dict[str, Any] = {"review_shown": review or None}
        try:
            key = inquiry_view.contract_key(contract.get("short_instrument"), contract.get("long_instrument"))
            reader = self._inquiry_reader()
            listed = {s["file"] for s in reader.sheets(key)}
            file = shown.get("inquiry_file")
            out["inquiry_shown"] = None if file is None else (file if file in listed else "unlisted")
            out["inquiry_latest"] = reader.latest_ref(key)
        except Exception as exc:   # noqa: BLE001 - recorded, never raised
            out["inquiry"] = {"unavailable": type(exc).__name__}
        return out

    def candidate_evidence(self, snapshot_id: str) -> dict[str, Any]:
        with self._view_lock:
            point = self._lockable_points.get(snapshot_id)
        if point is None:
            raise WorkbenchError(409, "evidence_not_retained", "this exact displayed input is no longer retained")
        return locked_compare._public_point(point)

    def _deribit_cooldown_remaining_ms(self, now_ms: int) -> int:
        prov_cd = self.data_engine.provider_cooldown("deribit", now_ms=now_ms)
        prov_ms = (
            max(0, int(prov_cd["until_ms"]) - now_ms)
            if isinstance(prov_cd, Mapping) and isinstance(prov_cd.get("until_ms"), int)
            else 0
        )
        pacer_ms = int(round(max(0.0, float(self._deribit_pacer.stats().get("cooldown_remaining_s") or 0.0)) * 1000))
        return max(int(deribit_cooldown.remaining_ms(now_ms=now_ms, lane="background")), pacer_ms, prov_ms)

    def _prepare_shadow_deal(self, body: Mapping[str, Any]) -> dict[str, Any]:
        _require_legacy_v21_allowed("prepare_deal")
        allowed_keys = {"target_expiry_ms", "slot_ms", "candidate_round", "allow_refresh", "input_profile"}
        if not isinstance(body, Mapping) or not (set(body) <= allowed_keys):
            raise WorkbenchError(400, "invalid_shadow_request", "unexpected prepare_deal fields")
        target_expiry_ms = body.get("target_expiry_ms")
        if target_expiry_ms is not None and (type(target_expiry_ms) is not int or target_expiry_ms <= 0):
            raise WorkbenchError(400, "invalid_shadow_request", "target_expiry_ms must be a positive integer")
        slot_ms = body.get("slot_ms")
        if slot_ms is not None and (type(slot_ms) is not int or slot_ms <= 0):
            raise WorkbenchError(400, "invalid_shadow_request", "slot_ms must be a positive integer")
        candidate_round = body.get("candidate_round")
        if candidate_round is not None and not isinstance(candidate_round, str):
            raise WorkbenchError(400, "invalid_shadow_request", "candidate_round must be a string")
        raw_profile = body.get("input_profile")
        if raw_profile is not None and not isinstance(raw_profile, str):
            raise WorkbenchError(400, "invalid_shadow_request", "input_profile must be a string")
        effective_profile = raw_profile or "p0_strict@1"
        allow_refresh = bool(body.get("allow_refresh"))
        capture_err_codes = {
            "delta_population_capture_incomplete",
            "delta_population_greeks_incomplete",
            "discovery_refresh_error",
            "fallback_probe_budget_exhausted",
        }

        def _evaluate(now: int) -> dict[str, Any]:
            with self._view_lock:
                view = deepcopy(self._current_view or {})
            eg_raw = deepcopy(self._expiry_gamma)
            cooldown_ms = self._deribit_cooldown_remaining_ms(now)
            disc_status = view.get("discovery_status") if isinstance(view.get("discovery_status"), Mapping) else {}
            disc_obj = view.get("discovery") if isinstance(view.get("discovery"), Mapping) else {}
            disc_target_ok = _delta_target_matches(disc_obj.get("short_delta_target_abs"), DISCOVERY_CAPTURE_SCOPE["delta_target"])
            capture_state = disc_status.get("capture_state") or disc_obj.get("capture_state")
            selected_expiry_ms = disc_obj.get("selected_expiry_ms")
            effective_expiry_ms = (
                target_expiry_ms if isinstance(target_expiry_ms, int)
                else (selected_expiry_ms if isinstance(selected_expiry_ms, int) else None)
            )
            sides: dict[str, dict[str, Any]] = {}
            market_absent_by_side: dict[str, bool] = {}
            structural_absent_by_side: dict[str, bool] = {}
            cand_list = [c for c in (view.get("candidates") or []) if isinstance(c, Mapping)]
            disc_cands = disc_obj.get("candidates") if isinstance(disc_obj.get("candidates"), Mapping) else {}
            for side in ("put", "call"):
                item = next((c for c in cand_list if c.get("side") == side), None)
                disc_side = disc_cands.get(side) if isinstance(disc_cands.get(side), Mapping) else None
                snap = item.get("snapshot") if isinstance(item, Mapping) and isinstance(item.get("snapshot"), Mapping) else None
                contract = snap.get("contract") if isinstance(snap, Mapping) and isinstance(snap.get("contract"), Mapping) else {}
                market = snap.get("market") if isinstance(snap, Mapping) and isinstance(snap.get("market"), Mapping) else {}
                quote = market.get("quote") if isinstance(market.get("quote"), Mapping) else {}
                side_exp = (
                    contract.get("expiry_ms") if isinstance(contract.get("expiry_ms"), int)
                    else (disc_side.get("expiry_ms") if isinstance(disc_side, Mapping) and isinstance(disc_side.get("expiry_ms"), int) else None)
                )
                if effective_expiry_ms is None and isinstance(side_exp, int):
                    effective_expiry_ms = side_exp
                expiry_matches = bool(effective_expiry_ms is not None and side_exp == effective_expiry_ms)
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
                item_disc = item.get("discovery") if isinstance(item, Mapping) and isinstance(item.get("discovery"), Mapping) else {}
                item_target_ok = _delta_target_matches(item_disc.get("short_delta_target_abs"), DISCOVERY_CAPTURE_SCOPE["delta_target"])
                raw_ds_target = disc_side.get("short_delta_target_abs") if isinstance(disc_side, Mapping) else None
                disc_side_absent_ok = raw_ds_target is None or _delta_target_matches(raw_ds_target, DISCOVERY_CAPTURE_SCOPE["delta_target"])
                raw_item_target = item_disc.get("short_delta_target_abs")
                item_absent_ok = raw_item_target is None or _delta_target_matches(raw_item_target, DISCOVERY_CAPTURE_SCOPE["delta_target"])
                formal_ok = bool(
                    isinstance(item, Mapping)
                    and item.get("formal_evidence_eligible") is True
                    and item.get("live_lock_eligible") is True
                    and snap is not None
                    and not item.get("held_capture")
                    and item_target_ok
                    and quote_has_credit
                    and not quote_gaps
                )
                val_ts = (
                    market.get("valuation_ts_ms") if isinstance(market.get("valuation_ts_ms"), int)
                    else (quote.get("valuation_ts_ms") if isinstance(quote.get("valuation_ts_ms"), int) else None)
                )
                slot_window_ok = (
                    (val_ts is not None and val_ts >= slot_ms)
                    if (isinstance(slot_ms, int) and now >= slot_ms)
                    else (val_ts is not None)
                )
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
                    r in capture_err_codes or r.startswith("upstream_") for r in gap_reasons
                )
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
                absent_target_ok = disc_target_ok and disc_side_absent_ok and item_absent_ok
                structural_absent_by_side[side] = (
                    (not formal_ok)
                    and (not has_capture_err)
                    and absent_target_ok
                    and structural_no_spread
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
                market_absent_by_side[side] = (
                    (not formal_ok)
                    and (not has_capture_err)
                    and absent_target_ok
                    and (
                        pop_complete_zero
                        or structural_no_spread
                        or all_disqualified_complete
                        or (capture_state == "COMPLETE" and disc_side_status != "candidate" and item_status == "gap")
                    )
                )
                sides[side] = {
                    "status": item_status,
                    "snapshot_id": snap.get("snapshot_id") if isinstance(snap, Mapping) and isinstance(snap.get("snapshot_id"), str) else None,
                    "expiry_ms": side_exp,
                    "expiry_matches": expiry_matches,
                    "formal_evidence_eligible": formal_ok,
                    "live_lock_eligible": bool(isinstance(item, Mapping) and item.get("live_lock_eligible") is True),
                    "valuation_ts_ms": val_ts,
                    "slot_window_ok": bool(slot_window_ok),
                    "gap_reasons": gap_reasons,
                    "delta_population": deepcopy(dict(d_pop)) if isinstance(d_pop, Mapping) else None,
                }

            put_ts = sides["put"]["valuation_ts_ms"]
            call_ts = sides["call"]["valuation_ts_ms"]
            pair_skew_ms = abs(put_ts - call_ts) if (isinstance(put_ts, int) and isinstance(call_ts, int)) else None
            pair_skew_ok = pair_skew_ms is not None and pair_skew_ms <= 60_000

            walls_profile = (
                expiry_gamma.for_expiry(eg_raw, effective_expiry_ms, now_ms=now)
                if isinstance(effective_expiry_ms, int)
                else None
            )
            walls_dict = (walls_profile or {}).get("walls") if isinstance(walls_profile, Mapping) else {}
            pin_val = walls_dict.get("pin") if isinstance(walls_dict, Mapping) else None
            l3_computed = (walls_profile or {}).get("computed_at_ms") if isinstance(walls_profile, Mapping) else None
            l3_age_ms = (
                (now - l3_computed)
                if (isinstance(l3_computed, int) and not isinstance(l3_computed, bool))
                else None
            )
            l3_age_ok = bool(
                l3_age_ms is not None
                and 0 <= l3_age_ms <= evidence_qual.DEFAULT_DEAL_L3_MAX_AGE_MS
            )
            exp_move_val = (walls_profile or {}).get("expected_move_usd") if isinstance(walls_profile, Mapping) else None
            atm_iv_val = (walls_profile or {}).get("atm_iv_pct") if isinstance(walls_profile, Mapping) else None
            l3_walls_ok = bool(
                isinstance(walls_profile, Mapping)
                and not walls_profile.get("stale")
                and l3_age_ok
                and isinstance(pin_val, (int, float))
                and not isinstance(pin_val, bool)
                and math.isfinite(float(pin_val))
                and pin_val > 0
                and isinstance(exp_move_val, (int, float))
                and not isinstance(exp_move_val, bool)
                and math.isfinite(float(exp_move_val))
                and exp_move_val > 0
                and isinstance(atm_iv_val, (int, float))
                and not isinstance(atm_iv_val, bool)
                and math.isfinite(float(atm_iv_val))
                and atm_iv_val > 0
            )
            rv_obj = (eg_raw or {}).get("realized_vol") if isinstance(eg_raw, Mapping) else None
            rv_24h = rv_obj.get("rv_24h_pct") if isinstance(rv_obj, Mapping) else None
            rv_qual = evidence_qual.qualify_expiry_realized_vol(rv_obj, cutoff_ms=now)
            l4_rv_ok = bool(rv_qual.get("status") == evidence_qual.QUAL_ALIGNED)
            m_ctx = view.get("market_context") if isinstance(view.get("market_context"), Mapping) else {}
            m_facts = m_ctx.get("market_facts") if isinstance(m_ctx.get("market_facts"), Mapping) else {}
            vp = m_facts.get("volume_price") if isinstance(m_facts.get("volume_price"), Mapping) else {}
            micro_flow = (
                vp.get("micro_flow")
                if isinstance(vp.get("micro_flow"), Mapping)
                else (m_facts.get("micro_flow") if isinstance(m_facts.get("micro_flow"), Mapping) else None)
            )
            l5_micro_flow_present = bool(isinstance(micro_flow, Mapping) and micro_flow)

            reasons: list[str] = []
            view_updated_ms = view.get("updated_at_ms") if isinstance(view.get("updated_at_ms"), int) else None
            both_eligible = sides["put"]["formal_evidence_eligible"] and sides["call"]["formal_evidence_eligible"]
            any_expiry_mismatch = False
            if isinstance(target_expiry_ms, int):
                if isinstance(selected_expiry_ms, int) and selected_expiry_ms != target_expiry_ms:
                    any_expiry_mismatch = True
                    reasons.append("selected_expiry_mismatch")
                for s in ("put", "call"):
                    s_exp = sides[s]["expiry_ms"]
                    if isinstance(s_exp, int) and s_exp != target_expiry_ms:
                        any_expiry_mismatch = True
                        reasons.append(f"{s}_expiry_mismatch")
            eligible_sides = [s for s in ("put", "call") if sides[s]["formal_evidence_eligible"]]
            non_eligible_sides = [s for s in ("put", "call") if not sides[s]["formal_evidence_eligible"]]
            all_missing_market_absent = bool(non_eligible_sides) and all(
                market_absent_by_side[s] for s in non_eligible_sides
            )
            single_side_confirmed_absent = len(eligible_sides) == 1 and all_missing_market_absent
            both_sides_confirmed_absent = len(eligible_sides) == 0 and all_missing_market_absent
            structural_causes_partial = bool(
                capture_state in {"PARTIAL", "INCOMPLETE"}
                and disc_status.get("upstream_code") is None
                and all_missing_market_absent
                and any(structural_absent_by_side.get(s) for s in non_eligible_sides)
            )
            quote_hold_ms = int(getattr(unsuitable, "QUOTE_HOLD_MS", 180_000))
            view_stale = isinstance(view_updated_ms, int) and (now - view_updated_ms) > quote_hold_ms
            view_pre_slot = isinstance(slot_ms, int) and now >= slot_ms and (
                view_updated_ms is None or view_updated_ms < slot_ms
            )
            active_sides = tuple(eligible_sides) if single_side_confirmed_absent else ("put", "call")
            active_expiry_matches = all(sides[s]["expiry_matches"] for s in active_sides)
            active_slot_ok = all(sides[s]["slot_window_ok"] for s in active_sides)
            active_skew_ok = pair_skew_ok if len(active_sides) == 2 else True
            active_quote_stale = any(
                isinstance(sides[s]["valuation_ts_ms"], int)
                and (now - int(sides[s]["valuation_ts_ms"])) > quote_hold_ms
                for s in active_sides
            )
            required_l3_l4_ok = (l3_walls_ok and l4_rv_ok) if effective_profile == "p0_strict@1" else l3_walls_ok

            if not view or not view.get("candidates"):
                if cooldown_ms > 0:
                    readiness_status = "DERIBIT_429_COOLDOWN"
                    reasons.append("deribit_cooldown_active")
                else:
                    readiness_status = "DISCOVERY_INCOMPLETE"
                    reasons.append("workbench_view_empty")
            elif any_expiry_mismatch:
                readiness_status = "EXPIRY_MISMATCH"
            elif not (both_eligible or single_side_confirmed_absent):
                if cooldown_ms > 0:
                    readiness_status = "DERIBIT_429_COOLDOWN"
                    reasons.append("deribit_cooldown_active")
                elif view_pre_slot and all_missing_market_absent:
                    readiness_status = "STALE_OR_PRE_SLOT_VIEW"
                    reasons.append("pre_slot_view")
                elif view_stale and all_missing_market_absent:
                    readiness_status = "STALE_OR_PRE_SLOT_VIEW"
                    reasons.append("view_or_quote_stale")
                elif both_sides_confirmed_absent and (
                    capture_state not in {"PARTIAL", "INCOMPLETE", "MAINTENANCE"} or structural_causes_partial
                ):
                    readiness_status = "MARKET_NO_ELIGIBLE_CANDIDATES"
                    for s in non_eligible_sides:
                        reasons.append(f"{s}_market_candidate_absent")
                else:
                    readiness_status = "DISCOVERY_INCOMPLETE"
                    for s in non_eligible_sides:
                        reasons.append(f"{s}_not_eligible")
                    if capture_state in {"PARTIAL", "INCOMPLETE", "MAINTENANCE"}:
                        reasons.append(f"capture_state_{str(capture_state).lower()}")
            elif capture_state == "MAINTENANCE" or (
                capture_state in {"PARTIAL", "INCOMPLETE"} and not structural_causes_partial
            ):
                readiness_status = "DISCOVERY_INCOMPLETE"
                reasons.append(f"capture_state_{str(capture_state).lower()}")
            elif not active_expiry_matches:
                readiness_status = "EXPIRY_MISMATCH"
                reasons.append("candidate_expiry_mismatch")
            elif not active_slot_ok or not active_skew_ok or view_stale or active_quote_stale or (single_side_confirmed_absent and view_pre_slot):
                readiness_status = "STALE_OR_PRE_SLOT_VIEW"
                if not active_slot_ok:
                    reasons.append("valuation_before_slot")
                if not active_skew_ok:
                    reasons.append("pair_skew_exceeded")
                if single_side_confirmed_absent and view_pre_slot:
                    reasons.append("pre_slot_view")
                if view_stale or active_quote_stale:
                    reasons.append("view_or_quote_stale")
            elif not required_l3_l4_ok:
                readiness_status = "L3_OR_L4_INCOMPLETE"
                if not l3_walls_ok:
                    reasons.append("l3_expiry_walls_missing_or_stale")
                if effective_profile == "p0_strict@1" and not l4_rv_ok:
                    reasons.append("l4_rv_24h_missing")
            elif single_side_confirmed_absent:
                readiness_status = "MARKET_SINGLE_SIDE_ONLY"
                for s in non_eligible_sides:
                    reasons.append(f"{s}_market_candidate_absent")
            else:
                readiness_status = "SOURCE_READY"

            absent_sides: dict[str, dict[str, Any]] = {}
            if single_side_confirmed_absent or both_sides_confirmed_absent:
                for s in non_eligible_sides:
                    if market_absent_by_side.get(s):
                        s_info = sides[s]
                        s_gaps = [str(g) for g in (s_info.get("gap_reasons") or ()) if g]
                        absent_sides[s] = {
                            "status": s_info.get("status"),
                            "gap_reasons": s_gaps,
                            "reason": "、".join(s_gaps) if s_gaps else "完整市场发现确认无合格价差候选",
                        }

            return {
                "readiness_status": readiness_status,
                "checked_at_ms": now,
                "view_updated_at_ms": view_updated_ms,
                "effective_expiry_ms": effective_expiry_ms,
                "selected_expiry_ms": selected_expiry_ms,
                "discovery_capture_state": capture_state,
                "deribit_cooldown_remaining_ms": cooldown_ms,
                "pair_skew_ms": pair_skew_ms,
                "pair_skew_ok": pair_skew_ok,
                "sides": sides,
                "absent_sides": absent_sides,
                "channels": {
                    "l3_expiry_gamma": {
                        "ok": l3_walls_ok,
                        "pin": pin_val,
                        "age_ms": l3_age_ms,
                        "stale": bool(not l3_age_ok or (walls_profile or {}).get("stale")) if isinstance(walls_profile, Mapping) else True,
                    },
                    "l4_realized_vol": {"ok": l4_rv_ok, "rv_24h_pct": rv_24h, "qual_status": rv_qual.get("status")},
                    "l5_micro_flow": {"present": l5_micro_flow_present},
                },
                "reasons": list(dict.fromkeys(reasons)),
            }

        state = _evaluate(self.clock_ms())
        refreshed = False
        if (
            allow_refresh
            and state["readiness_status"] not in {"SOURCE_READY", "MARKET_SINGLE_SIDE_ONLY", "MARKET_NO_ELIGIBLE_CANDIDATES"}
            and state["deribit_cooldown_remaining_ms"] == 0
        ):
            with self._prepare_deal_lock:
                state = _evaluate(self.clock_ms())
                if (
                    state["readiness_status"] not in {"SOURCE_READY", "MARKET_SINGLE_SIDE_ONLY", "MARKET_NO_ELIGIBLE_CANDIDATES"}
                    and state["deribit_cooldown_remaining_ms"] == 0
                ):
                    prev_prio = getattr(self._deribit_priority_local, "mode", "background")
                    self._deribit_priority_local.mode = "background"
                    try:
                        if self.config.expiry_gamma_enabled:
                            l3_ch = state["channels"]["l3_expiry_gamma"]
                            l3_age = l3_ch.get("age_ms")
                            force_eg = bool(
                                not l3_ch["ok"]
                                or (effective_profile == "p0_strict@1" and not state["channels"]["l4_realized_vol"]["ok"])
                                or (isinstance(l3_age, int) and l3_age > 240_000)
                            )
                            try:
                                self.refresh_expiry_gamma(now_ms=self.clock_ms(), force=force_eg)
                            except Exception:
                                pass
                            refreshed = True
                            state = _evaluate(self.clock_ms())
                        if (
                            state["readiness_status"] not in {"SOURCE_READY", "MARKET_SINGLE_SIDE_ONLY", "MARKET_NO_ELIGIBLE_CANDIDATES"}
                            and state["deribit_cooldown_remaining_ms"] == 0
                        ):
                            self.refresh(now_ms=self.clock_ms(), record_daily=False)
                            refreshed = True
                            state = _evaluate(self.clock_ms())
                    finally:
                        self._deribit_priority_local.mode = prev_prio

        quote_hold_final = int(getattr(unsuitable, "QUOTE_HOLD_MS", 180_000))
        cases_out: dict[str, Any] | None = None
        is_single_side = state["readiness_status"] == "MARKET_SINGLE_SIDE_ONLY"
        dealable_sides = [
            s for s in ("put", "call")
            if state["sides"][s]["formal_evidence_eligible"]
        ]
        expected_deal_count = 1 if is_single_side else 2
        exp_match = bool(dealable_sides) and all(
            state["sides"][s]["expiry_matches"]
            and (target_expiry_ms is None or state["sides"][s]["expiry_ms"] == target_expiry_ms)
            and isinstance(state["sides"][s].get("snapshot_id"), str)
            for s in dealable_sides
        )

        if (
            state["readiness_status"] in {"SOURCE_READY", "MARKET_SINGLE_SIDE_ONLY"}
            and len(dealable_sides) == expected_deal_count
            and exp_match
        ):
            try:
                built_cases = {
                    s: self.case_file(state["sides"][s]["snapshot_id"])
                    for s in dealable_sides
                }
                now_final = self.clock_ms()
                qual = evidence_qual.qualify_deal_case_pair(
                    built_cases.get("put"),
                    built_cases.get("call"),
                    target_expiry_ms=state["effective_expiry_ms"],
                    now_ms=now_final,
                    slot_ms=slot_ms,
                    require_in_slot=bool(isinstance(slot_ms, int) and now_final >= slot_ms),
                    require_live_fresh=True,
                    require_content_sha256=True,
                    require_l3=True,
                    min_valuation_at_slot=True,
                    input_profile=effective_profile,
                    quote_hold_ms=quote_hold_final,
                    allow_single_side=is_single_side,
                    expected_short_delta_target_abs=DISCOVERY_CAPTURE_SCOPE["delta_target"],
                    require_short_delta_target=True,
                )
                if not qual["ok"]:
                    built_cases = {
                        s: self.case_file(state["sides"][s]["snapshot_id"], rebuild=True)
                        for s in dealable_sides
                    }
                    now_final = self.clock_ms()
                    qual = evidence_qual.qualify_deal_case_pair(
                        built_cases.get("put"),
                        built_cases.get("call"),
                        target_expiry_ms=state["effective_expiry_ms"],
                        now_ms=now_final,
                        slot_ms=slot_ms,
                        require_in_slot=bool(isinstance(slot_ms, int) and now_final >= slot_ms),
                        require_live_fresh=True,
                        require_content_sha256=True,
                        require_l3=True,
                        min_valuation_at_slot=True,
                        input_profile=effective_profile,
                        quote_hold_ms=quote_hold_final,
                        allow_single_side=is_single_side,
                        expected_short_delta_target_abs=DISCOVERY_CAPTURE_SCOPE["delta_target"],
                        require_short_delta_target=True,
                    )
                if qual["ok"]:
                    cases_out = built_cases
                else:
                    state["readiness_status"] = "L3_OR_L4_INCOMPLETE"
                    state["reasons"] = list(dict.fromkeys([
                        *state["reasons"],
                        "built_case_qualification_failed",
                        *qual.get("reason_codes", []),
                    ]))
            except WorkbenchError:
                cases_out = None
                state["readiness_status"] = "DISCOVERY_INCOMPLETE"
                state["reasons"] = list(dict.fromkeys([*state["reasons"], "case_file_build_failed"]))

        ready_ok = state["readiness_status"] in {"SOURCE_READY", "MARKET_SINGLE_SIDE_ONLY"} and cases_out is not None
        out: dict[str, Any] = {
            "enabled": self.config.shadow_experiment,
            "ready_for_deal": ready_ok,
            "readiness_status": state["readiness_status"],
            "checked_at_ms": state["checked_at_ms"],
            "view_updated_at_ms": state["view_updated_at_ms"],
            "target_expiry_ms": state["effective_expiry_ms"],
            "selected_expiry_ms": state["selected_expiry_ms"],
            "slot_ms": slot_ms,
            "candidate_round": candidate_round,
            "input_profile": effective_profile,
            "discovery_capture_state": state["discovery_capture_state"],
            "deribit_cooldown_remaining_ms": state["deribit_cooldown_remaining_ms"],
            "pair_skew_ms": state["pair_skew_ms"],
            "pair_skew_ok": state["pair_skew_ok"],
            "sides": state["sides"],
            "channels": state["channels"],
            "reasons": state["reasons"],
            "blockers": [] if ready_ok else list(state["reasons"]),
            "refreshed": refreshed,
            "refresh_triggered": refreshed,
            "refresh_debounced": False,
            "execution_allowed": False,
        }
        if state.get("absent_sides"):
            out["absent_sides"] = state["absent_sides"]
        if cases_out is not None:
            out["cases"] = cases_out
        return out

    def shadow_tracking(self, action: str, body: Mapping[str, Any]) -> dict[str, Any]:
        root = self.config.shadow_dossier_root
        if root is None:
            raise WorkbenchError(404, "shadow_dossiers_disabled", "shadow dossier storage is not configured")
        if action == "readiness":
            now = self.clock_ms()
            episodes = self.locked_candidates.list()
            with self._view_lock:
                view = deepcopy(self._current_view or {})
            candidates = list(view.get("candidates") or [])
            ready = []
            candidate_sides: dict[str, dict[str, Any]] = {}
            for row in candidates:
                if isinstance(row, Mapping) and row.get("side") in {"put", "call"}:
                    snap_c = (row.get("snapshot") or {}).get("contract") if isinstance(row.get("snapshot"), Mapping) else {}
                    candidate_sides[row["side"]] = {
                        "status": row.get("status"),
                        "expiry_ms": (snap_c or {}).get("expiry_ms") or (row.get("discovery") or {}).get("expiry_ms"),
                        "formal_evidence_eligible": bool(row.get("formal_evidence_eligible")),
                        "live_lock_eligible": bool(row.get("live_lock_eligible")),
                    }
                snapshot = row.get("snapshot") if isinstance(row, Mapping) else None
                if snapshot:
                    try:
                        player_tracking.confirm_quote(snapshot, now)
                    except player_tracking.Blocked:
                        continue
                    ready.append(player_tracking.contract_fields(snapshot["contract"]))
            hot_episodes = sum(1 for e in episodes if not isinstance(e.get("cold_archived_at_ms"), int))
            cold_archived_episodes = len(episodes) - hot_episodes
            return {
                "enabled": self.config.shadow_experiment,
                "synced_contracts": ready,
                "active": sum(e.get("status") == locked_store.ACTIVE for e in episodes),
                "episodes": len(episodes),
                "hot_episodes": hot_episodes,
                "cold_archived_episodes": cold_archived_episodes,
                "max_active": self.config.locked_max_active,
                "max_episodes": self.config.locked_max_episodes,
                "view_updated_at_ms": view.get("updated_at_ms") if isinstance(view.get("updated_at_ms"), int) else None,
                "discovery_capture_state": (view.get("discovery_status") or {}).get("capture_state") if isinstance(view.get("discovery_status"), Mapping) else None,
                "deribit_cooldown_remaining_ms": self._deribit_cooldown_remaining_ms(now),
                "candidate_sides": candidate_sides,
                "execution_allowed": False,
            }
        if action == "prepare_deal":
            return self._prepare_shadow_deal(body)
        hand = player_tracking.hand_path(root, body.get("dossier_id"), body.get("hand_id"))
        if action == "refresh_quote":
            if not self.config.shadow_experiment:
                raise player_tracking.Blocked("shadow_experiment_disabled")
            proof = player_tracking.accepted(hand)
            now = self.clock_ms()
            if now >= proof["deadline_ms"]:
                raise player_tracking.Blocked("shadow_handoff_expired")
            contract = player_tracking.contract_fields(proof["contract"])
            if now >= int(contract["expiry_ms"]):
                raise player_tracking.Blocked("contract_expired")
            key = proof["origin"]["request_key"]

            def _record_unavailable(err_code: str, detail_text: str | None = None) -> dict[str, Any]:
                failed_at = max(now, self.clock_ms())
                preserved_ready = False
                with self._view_lock:
                    existing = self._shadow_quote_slots.get(key)
                    if self._slot_ready_and_fresh(existing, contract, failed_at):
                        preserved_ready = True
                    else:
                        self._shadow_quote_slots[key] = {
                            "status": "unavailable",
                            "contract": dict(contract),
                            "error": err_code,
                            **({"detail": detail_text} if detail_text else {}),
                            "recorded_at_ms": failed_at,
                        }
                        while len(self._shadow_quote_slots) > 16:
                            self._shadow_quote_slots.pop(next(iter(self._shadow_quote_slots)))
                return {
                    "state": "QUOTE_UNAVAILABLE",
                    "error": err_code,
                    **({"detail": detail_text} if detail_text else {}),
                    **({"preserved_ready_slot": True} if preserved_ready else {}),
                    "execution_allowed": False,
                }

            with self._shadow_slot_lock(key):
                if (hand / "tracking/request.json").is_file():
                    lock_proof, _ = player_tracking.request_proof(hand, _proof=proof)
                    if self.locked_candidates.lookup_shadow_request(key, lock_proof["origin"]):
                        return {"state": "QUOTE_ALREADY_LOCKED", "execution_allowed": False}
                cooldown_ms = self._deribit_cooldown_remaining_ms(now)
                if cooldown_ms > 0:
                    return _record_unavailable("DERIBIT_HTTP_429", f"deribit cooldown active ({cooldown_ms}ms)")

                capture_now = self.clock_ms()
                sink: dict[str, Any] = {}
                try:
                    item = self._capture_candidate(
                        contract["side"], self._locked_binding(contract), {}, {}, capture_now,
                        sink=sink, financial_quote=True)
                except Exception as exc:
                    return _record_unavailable(type(exc).__name__)
                snap = item.get("snapshot")
                if not isinstance(snap, Mapping):
                    gaps = item.get("capture_gaps") or (item.get("discovery") or {}).get("gap_reasons") or []
                    err = str(item.get("error") or (gaps[0] if gaps else "") or "quote_capture_unavailable")
                    review_reasons = (item.get("review_gate") or {}).get("reasons") or []
                    for exc_name in ("TimeoutError", "URLError", "ConnectionError", "OSError"):
                        if exc_name in review_reasons and exc_name not in err:
                            return _record_unavailable(exc_name, err)
                    return _record_unavailable(err)
                if player_tracking.contract_fields(snap["contract"]) != contract:
                    return _record_unavailable("contract_mismatch")
                refreshed_at = max(capture_now, self.clock_ms())
                try:
                    ready_point = self._build_shadow_lock_point(
                        item, refreshed_at, sink.get(snap["snapshot_id"])
                    )
                except Exception as exc:
                    return _record_unavailable("packet_validation_failed:" + type(exc).__name__)
                ready_snap = (ready_point.get("candidate") or {}).get("snapshot") or snap
                post_ready_at = max(refreshed_at, self.clock_ms())
                if post_ready_at >= int(ready_snap["contract"]["expiry_ms"]):
                    return _record_unavailable("contract_expired")
                try:
                    player_tracking.confirm_quote(ready_snap, post_ready_at)
                except player_tracking.Blocked as exc:
                    quote_gaps = ((ready_snap.get("market") or {}).get("quote") or {}).get("gap_reasons") or []
                    return _record_unavailable(exc.code, str(quote_gaps[0]) if quote_gaps else None)
                with self._view_lock:
                    self._shadow_quote_slots[key] = {
                        "status": "ready",
                        "snapshot": deepcopy(ready_snap),
                        "point": deepcopy(ready_point),
                        "contract": dict(contract),
                        "snapshot_id": ready_snap["snapshot_id"],
                        "recorded_at_ms": post_ready_at,
                    }
                    while len(self._shadow_quote_slots) > 16:
                        self._shadow_quote_slots.pop(next(iter(self._shadow_quote_slots)))
                return {"state": "QUOTE_REFRESHED", "snapshot_id": ready_snap["snapshot_id"], "execution_allowed": False}
        proof, request = player_tracking.request_proof(hand)
        origin = proof["origin"]
        key = origin["request_key"]
        try:
            result = self.locked_candidates.lookup_shadow_request(key, origin)
            if result is None and action == "lock":
                with self._shadow_slot_lock(key):
                    result = self.locked_candidates.lookup_shadow_request(key, origin)
                    if result is None:
                        if player_tracking._link_blocked(hand / "tracking"):
                            return {"state": "LINK_UNVERIFIED", "execution_allowed": False}
                        now = self.clock_ms()
                        if not self.config.shadow_experiment:
                            raise player_tracking.Blocked("shadow_experiment_disabled")
                        if not request["requested_at_ms"] <= now < proof["deadline_ms"]:
                            raise player_tracking.Blocked("shadow_handoff_expired")
                        target_contract = player_tracking.contract_fields(proof["contract"])
                        if now >= int(target_contract["expiry_ms"]):
                            raise player_tracking.Blocked("contract_expired")
                        slot_cand: tuple[dict[str, Any], dict[str, Any]] | None = None
                        slot_unavailable: dict[str, Any] | None = None
                        with self._view_lock:
                            slot = self._shadow_quote_slots.get(key)
                            if isinstance(slot, Mapping) and slot.get("contract") == target_contract:
                                if slot.get("status") == "unavailable":
                                    slot_unavailable = deepcopy(dict(slot))
                                elif (
                                    slot.get("status", "ready") == "ready"
                                    and isinstance(slot.get("snapshot"), Mapping)
                                    and isinstance(slot.get("point"), Mapping)
                                    and player_tracking.contract_fields(slot["snapshot"]["contract"]) == target_contract
                                    and ((slot["point"].get("candidate") or {}).get("snapshot") or {}).get("snapshot_id") == slot.get("snapshot_id")
                                ):
                                    slot_cand = (deepcopy(dict(slot["snapshot"])), deepcopy(dict(slot["point"])))
                            view_matches = [
                                deepcopy(dict(c["snapshot"]))
                                for c in ((self._current_view or {}).get("candidates") or ())
                                if (
                                    isinstance(c, Mapping)
                                    and isinstance(c.get("snapshot"), Mapping)
                                    and player_tracking.contract_fields(c["snapshot"]["contract"]) == target_contract
                                )
                            ]
                            view_snap = view_matches[0] if len(view_matches) == 1 else None
                            view_held = bool(view_snap is not None and view_snap["snapshot_id"] in self._held_snapshot_ids)
                            view_retained = bool(view_snap is not None and view_snap["snapshot_id"] in self._lockable_points)

                        def _is_fresh_quote(candidate_snap: Mapping[str, Any]) -> bool:
                            try:
                                player_tracking.confirm_quote(candidate_snap, now)
                                return True
                            except player_tracking.Blocked:
                                return False

                        view_val_ts = ((view_snap.get("market") or {}).get("valuation_ts_ms") if isinstance(view_snap, Mapping) else None)
                        view_newer_than_failure = bool(
                            slot_unavailable is None
                            or (
                                isinstance(view_val_ts, int)
                                and isinstance(slot_unavailable.get("recorded_at_ms"), int)
                                and view_val_ts > slot_unavailable["recorded_at_ms"]
                            )
                        )

                        if slot_cand is not None and _is_fresh_quote(slot_cand[0]):
                            snap, slot_point = slot_cand
                        elif view_snap is not None and view_newer_than_failure and not view_held and view_retained and _is_fresh_quote(view_snap):
                            snap, slot_point = view_snap, None
                        elif slot_unavailable is not None and not view_newer_than_failure:
                            slot_reason = player_tracking._resolve_lock_failure_reason(
                                "exact_current_contract_not_found",
                                slot_unavailable.get("error") or slot_unavailable.get("detail"),
                            )
                            if slot_reason != "quote_unavailable":
                                raise player_tracking.Blocked(slot_reason)
                            if view_snap is not None and not _is_fresh_quote(view_snap):
                                raise player_tracking.Blocked("tracking_quote_stale_or_unsynced")
                            raise player_tracking.Blocked("quote_unavailable")
                        elif slot_cand is not None:
                            snap, slot_point = slot_cand
                        elif view_snap is not None:
                            snap, slot_point = view_snap, None
                        else:
                            raise player_tracking.Blocked("exact_current_contract_not_found")
                        try:
                            result = self.lock_candidate(
                                snap["candidate_id"],
                                snap["snapshot_id"],
                                key,
                                authorization=None,
                                _shadow=(proof, request, slot_point),
                            )
                        finally:
                            with self._view_lock:
                                cur_slot = self._shadow_quote_slots.get(key)
                                if (
                                    isinstance(cur_slot, Mapping)
                                    and cur_slot.get("status", "ready") == "ready"
                                    and cur_slot.get("snapshot_id") == snap["snapshot_id"]
                                ):
                                    self._shadow_quote_slots.pop(key, None)
            if result is None:
                return {"state": "LINK_UNVERIFIED", "execution_allowed": False}
            episode = result["episode"]
            if action == "quote":
                with self._view_lock:
                    view = self._current_view or {}
                try:
                    point = self._capture_locked_point(episode, view, self.clock_ms(), fast_quote=True)
                    return {
                        "state": "QUOTE_CAPTURED",
                        "episode": episode,
                        "latest_point": point,
                        "execution_allowed": False,
                    }
                except Exception as exc:
                    return {
                        "state": "QUOTE_UNAVAILABLE",
                        "episode": episode,
                        "latest_point": None,
                        "error": type(exc).__name__,
                        "execution_allowed": False,
                    }
            if action == "stop":
                ai_shadow = episode.get("ai_shadow")
                if (not isinstance(ai_shadow, Mapping)
                        or ai_shadow.get("request_key") != key
                        or ai_shadow.get("hand_id") != origin["hand_id"]
                        or ai_shadow.get("dossier_id") != origin["dossier_id"]):
                    raise player_tracking.Blocked("shadow_stop_identity_mismatch")
                link_rec = player_tracking.optional(hand / "tracking" / "link.json")
                if not (isinstance(link_rec, dict) and link_rec.get("execution_allowed") is False):
                    raise player_tracking.Blocked("shadow_stop_authority_mismatch")
                live_settled = False
                try:
                    _, live_by_hand, _, _, _, _ = self._live_execution_index()
                    live_match = live_by_hand.get(origin["hand_id"])
                    live_settled = bool(
                        isinstance(live_match, Mapping)
                        and live_match.get("cashflow_settled") is True
                        and str(live_match.get("mode") or "").upper() in self.LIVE_MODES
                    )
                except Exception:
                    live_settled = False
                if not live_settled and (hand / "tracking" / "live_settlement.json").is_file():
                    live_settled = True
                if not live_settled and not player_tracking.has_verified_shadow_revoke(hand):
                    raise player_tracking.Blocked("shadow_stop_unverified")
                stopped = self.locked_candidates.stop(
                    episode["episode_id"],
                    now_ms=self.clock_ms(),
                    stop_reason="live_episode_settled" if live_settled else "shadow_revoked_terminal",
                )
                self.invalidate_view_body()
                return {
                    "state": "LIVE_STOPPED" if live_settled else "SHADOW_STOPPED",
                    "episode": stopped,
                    "execution_allowed": False,
                }
            try:
                point = self.locked_candidates.read_point(episode["t0_baseline_point_id"])
                t0 = player_tracking.tracker_t0(origin, episode, point)
            except (locked_store.LockedCandidateError, player_tracking.Blocked) as exc:
                raise WorkbenchError(503, "native_commit_unconfirmed", "observe existing request via recover") from exc
            output = {"state": "SHADOW_LOCK_CREATED" if result["created"] else "ALREADY_LINKED",
                      "episode": episode, "t0": t0, "point": point, "execution_allowed": False}
            if action == "export":
                pt_budget = max(2, int(episode.get("point_count") or 0) + 10, self.config.locked_max_samples)
                series = self.locked_candidate_series(episode["episode_id"], max_points=pt_budget)
                # Capture the authoritative version of the episode used by the series reader.
                output["episode"] = series["episode"]
                if series["settlement"]:
                    # The ordinary tracker computes this through native BTC commercial math.
                    output["settlement"] = series["settlement"]
                latest_id = (series["episode"] or {}).get("latest_point_id")
                if latest_id:
                    try:
                        output["latest_point"] = self.locked_candidates.read_point(latest_id)
                    except locked_store.LockedCandidateError:
                        output["latest_point"] = None
                output.update({k: series[k] for k in ("points", "gaps", "thinned", "unreadable_points")})
            return output
        except locked_store.LockedCandidateError as exc:
            raise WorkbenchError(409, exc.code, exc.code) from exc

    def lock_candidate(self, candidate_id: str, snapshot_id: str, request_key: str, *,
                       authorization: str | None, new_reference: bool = False,
                       source_episode_id: str | None = None, _shadow: tuple | None = None) -> dict[str, Any]:
        if _shadow is None and not self._authorized(authorization):
            raise WorkbenchError(401, "unauthorized", "valid Authorization: Bearer token is required")
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", snapshot_id)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_key)):
            raise WorkbenchError(400, "bad_lock_request", "snapshot_id and idempotency_key are required")
        if source_episode_id is not None and (not isinstance(source_episode_id, str)
                or not re.fullmatch(r"lce_[0-9a-f]{24}", source_episode_id)):
            raise WorkbenchError(400, "bad_lock_request", "invalid source episode")
        if source_episode_id and not new_reference:
            raise WorkbenchError(400, "new_reference_required", "source episode requires explicit new_reference")
        # Cache publication is brief; local persistence must not wait for the
        # collector's network-wide refresh lock. Published points are immutable.
        try:
            if source_episode_id and not candidate_id:
                candidate_id = self.locked_candidates.detail(source_episode_id)["episode"]["candidate_id"]
            shadow_proof = _shadow[0] if _shadow else None
            shadow_request = _shadow[1] if _shadow else None
            shadow_point = _shadow[2] if (_shadow and len(_shadow) >= 3) else None
            origin = shadow_proof["origin"] if _shadow else None
            existing = (self.locked_candidates.lookup_shadow_request(request_key, origin) if _shadow else
                        self.locked_candidates.lookup_request(request_key, candidate_id=candidate_id,
                            snapshot_id=snapshot_id, new_reference=new_reference, source_episode_id=source_episode_id))
            if existing is not None:
                return {**existing, "llm_call_count": 0, "execution_allowed": False}
            if source_episode_id:
                point = self.locked_candidates.retained_point(source_episode_id, snapshot_id)
            elif _shadow and isinstance(shadow_point, Mapping):
                point = deepcopy(dict(shadow_point))
            else:
                with self._view_lock:
                    if snapshot_id in self._held_snapshot_ids:
                        raise WorkbenchError(409, "quote_held_not_current",
                                             "the shown quote is an earlier reading; lock after the next synced read")
                    point = self._lockable_points.get(snapshot_id)
            if point is None or point["candidate"]["snapshot"]["snapshot_id"] != snapshot_id:
                raise WorkbenchError(409, "lock_snapshot_not_retained", "displayed input is no longer retained; refresh explicitly")
            if point["candidate"]["snapshot"]["candidate_id"] != candidate_id:
                raise WorkbenchError(409, "lock_candidate_mismatch", "snapshot does not belong to selected contract")
            if self.clock_ms() >= point["candidate"]["snapshot"]["contract"]["expiry_ms"]:
                raise WorkbenchError(409, "contract_expired", "expired contract cannot start regular observation")
            if _shadow:
                player_tracking.confirm_quote(point["candidate"]["snapshot"], self.clock_ms())
                if not shadow_proof.get("sealed_contract_plan"):
                    point = self._with_expiry_levels(point, allow_refresh=False)
            else:
                point = self._lock_ready_point(point)
            at = self.clock_ms()
            if _shadow:
                snapshot = point["candidate"]["snapshot"]
                target_contract = player_tracking.contract_fields(shadow_proof["contract"])
                if player_tracking.contract_fields(snapshot["contract"]) != target_contract:
                    raise player_tracking.Blocked("exact_current_contract_not_found")
                if at >= int(target_contract["expiry_ms"]):
                    raise WorkbenchError(409, "contract_expired", "expired contract cannot start regular observation")
                if not shadow_request["requested_at_ms"] <= at < shadow_proof["deadline_ms"]:
                    raise player_tracking.Blocked("shadow_handoff_expired")
                player_tracking.confirm_quote(snapshot, at)
                player_tracking.condition_at_t0(shadow_proof, shadow_request["condition"], snapshot, at)
            try:
                formal_handoff = bool(origin and origin.get("scheduled_at_ms") is not None
                                      and shadow_proof.get("sealed_contract_plan"))
                financial_handoff = (formal_handoff and
                                     at < origin["decided_at_ms"] + exec_contracts.ExecConfig().max_decision_age_ms)
                if formal_handoff:
                    packet = point["packet"]
                    raw = packet.get("raw_payload") or {}
                    clocks = raw.get("metadata_received_ts_ms") or {}
                    asof = snapshot["market"]["valuation_ts_ms"]
                    if (packet["replay"]["raw_quote_status"] != "raw_leg_books_replayed"
                            or not {"short_book", "long_book"} <= (raw.get("market") or {}).keys()
                            or any(type(clocks.get(side)) is not int or not 0 < clocks[side] <= asof
                                   for side in ("short", "long"))):
                        raise player_tracking.Blocked("tracking_quote_evidence_missing")
                result = self.locked_candidates.lock(point, request_key=request_key, now_ms=at,
                                                     new_reference=new_reference, source_episode_id=source_episode_id,
                                                     shadow_origin=origin, financial_handoff=financial_handoff)
            except locked_store.LockedCandidateError as exc:
                # the lock-time composition makes every attempt a new point: a retry of the same key
                # that raced the first one gets the first result, not request_key_reused
                if exc.code != "request_key_reused":
                    raise
                existing = (self.locked_candidates.lookup_shadow_request(request_key, origin) if _shadow else
                            self.locked_candidates.lookup_request(request_key, candidate_id=candidate_id,
                                snapshot_id=snapshot_id, new_reference=new_reference,
                                source_episode_id=source_episode_id))
                if existing is None:
                    raise
                result = existing
        except locked_store.LockedCandidateError as exc:
            raise WorkbenchError(409, exc.code, exc.code) from exc
        return {**result, "llm_call_count": 0, "execution_allowed": False}

    def stop_locked_candidate(self, episode_id: str, *, authorization: str | None) -> dict[str, Any]:
        if not self._authorized(authorization):
            raise WorkbenchError(401, "unauthorized", "valid Authorization: Bearer token is required")
        try:
            episode = self.locked_candidates.stop(episode_id, now_ms=self.clock_ms())
        except locked_store.LockedCandidateError as exc:
            raise WorkbenchError(404 if exc.code == "episode_not_found" else 409, exc.code, exc.code) from exc
        return {"episode": episode, "llm_call_count": 0, "execution_allowed": False}

    HOLD_REVIEW_COOLDOWN_MS = 5 * 60_000
    HOLD_REVIEW_FAILED_COOLDOWN_MS = 60_000  # a paid call that failed: no rapid re-clicks
    HOLD_REVIEW_INFLIGHT_MS = 5 * 60_000
    # A review right after locking only restates the lock: require some held history.
    HOLD_REVIEW_MIN_HISTORY_MS = 15 * 60_000

    @staticmethod
    def _ledger_history_ms(ledger: Mapping[str, Any] | None) -> int:
        coverage = (ledger or {}).get("coverage") or {}
        t0, latest = coverage.get("t0_ms"), coverage.get("latest_ms")
        return latest - t0 if isinstance(t0, int) and isinstance(latest, int) else 0

    def _hold_cooldown_ms(self, slot: Mapping[str, Any], now: int) -> int:
        waits = []
        last_ok = slot.get("last_ok_at_ms")
        if isinstance(last_ok, int):
            waits.append(self.HOLD_REVIEW_COOLDOWN_MS - (now - last_ok))
        last_failed = slot.get("last_failed_at_ms")
        if isinstance(last_failed, int):
            waits.append(self.HOLD_REVIEW_FAILED_COOLDOWN_MS - (now - last_failed))
        return max([0, *waits])

    def hold_review_state(self, episode_id: str, *, now_ms: int | None = None,
                          episode: Mapping[str, Any] | None = None,
                          ledger: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Last hold review of one lock and whether a new one can run now (no model call)."""
        now = self.clock_ms() if now_ms is None else now_ms
        slot = ((self._read_state_cached().get("hold_review") or {}).get(episode_id) or {})
        if episode is None and re.fullmatch(r"lce_[0-9a-f]{24}", str(episode_id or "")):
            try:
                episode = (self.locked_candidates.episode_observations(episode_id) or {}).get("episode")
            except Exception:
                episode = None
        reasons = []
        if not _LEGACY_V21_EXECUTION_ALLOWED:
            reasons.append("v22_legacy_path_retired")
        if (isinstance(episode, Mapping) and episode.get("ai_shadow")
                and (self.config.shadow_experiment or self.config.shadow_dossier_root is not None)):
            reasons.append("ai_shadow_hold_review_unified")
        if not self.config.server_token or not self.config.api_key or not self._shared_budget_ready():
            reasons.append("manual_review_service_not_configured")
        if isinstance(episode, Mapping) and episode.get("status") != "active":
            reasons.append("lock_not_active")
        inflight = slot.get("inflight_since_ms")
        if isinstance(inflight, int) and now - inflight < self.HOLD_REVIEW_INFLIGHT_MS:
            reasons.append("hold_review_inflight")
        cooldown = self._hold_cooldown_ms(slot, now)
        if cooldown:
            reasons.append("hold_review_cooldown")
        early = 0
        if ledger is not None:
            early = max(0, self.HOLD_REVIEW_MIN_HISTORY_MS - self._ledger_history_ms(ledger))
            if early:
                reasons.append("hold_review_too_early")
        return {"schema": hold_review.RESULT_SCHEMA, "last": deepcopy(slot.get("last")),
                "history_needed_ms": early,
                "last_failed": deepcopy(slot.get("last_failed")),
                "enabled": not reasons, "reasons": reasons, "cooldown_remaining_ms": cooldown}

    def hold_review_locked(self, episode_id: str, idempotency_key: str, *,
                           authorization: str | None) -> dict[str, Any]:
        """One model explanation of a held lock's ledger. Synchronous; one budgeted call."""
        _require_legacy_v21_allowed("hold_review_locked")
        if not self._authorized(authorization):
            raise WorkbenchError(401, "unauthorized", "valid Authorization: Bearer token is required")
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", idempotency_key or ""):
            raise WorkbenchError(400, "idempotency_key_invalid", "idempotency_key is required")
        if (self.config.shadow_experiment or self.config.shadow_dossier_root is not None) and re.fullmatch(r"lce_[0-9a-f]{24}", str(episode_id or "")):
            try:
                target_ep = (self.locked_candidates.episode_observations(episode_id) or {}).get("episode")
            except locked_store.LockedCandidateError:
                target_ep = None
            if isinstance(target_ep, Mapping) and target_ep.get("ai_shadow"):
                raise WorkbenchError(
                    409,
                    "ai_shadow_hold_review_unified",
                    "AI 影子合约持仓复核已统一由事件门驱动，请前往「每日交割卷宗与 AI 牌手审计」查看，不再从旧工作台通道重复触发",
                )
        if not self.config.api_key or not self._shared_budget_ready():
            raise WorkbenchError(503, "manual_review_service_not_configured", "model review is not configured")
        # A replayed key returns its stored result even after the lock has ended.
        stored = (((self._read_state_cached().get("hold_review") or {}).get(episode_id) or {})
                  .get("keys") or {}).get(idempotency_key)
        if stored is not None:
            return deepcopy(stored)
        series = self.locked_candidate_series(episode_id, max_points=2)
        episode = series.get("episode") or {}
        ledger = series.get("thesis_ledger") or {}
        if episode.get("ai_shadow") and (self.config.shadow_experiment or self.config.shadow_dossier_root is not None):
            raise WorkbenchError(
                409,
                "ai_shadow_hold_review_unified",
                "AI 影子合约持仓复核已统一由事件门驱动，请前往「每日交割卷宗与 AI 牌手审计」查看，不再从旧工作台通道重复触发",
            )
        if episode.get("status") != "active":
            raise WorkbenchError(409, "lock_not_active", "only a lock that is still held can be reviewed")
        if ledger.get("status") != "OK":
            raise WorkbenchError(409, "thesis_ledger_unavailable", "the lock has no ledger yet")
        if self._ledger_history_ms(ledger) < self.HOLD_REVIEW_MIN_HISTORY_MS:
            raise WorkbenchError(409, "hold_review_too_early", "review after 15 minutes of held history")
        now = self.clock_ms()

        def begin(state: dict[str, Any]) -> dict[str, Any] | None:
            slots = state.setdefault("hold_review", {})
            # most recently used last, so trimming never drops the lock being reviewed
            slot = slots.pop(episode_id, None) or {}
            slots[episode_id] = slot
            done = (slot.get("keys") or {}).get(idempotency_key)
            if done is not None:
                return deepcopy(done)
            inflight = slot.get("inflight_since_ms")
            if isinstance(inflight, int) and now - inflight < self.HOLD_REVIEW_INFLIGHT_MS:
                raise WorkbenchError(409, "hold_review_inflight", "a hold review of this lock is running")
            if self._hold_cooldown_ms(slot, now):
                raise WorkbenchError(429, "hold_review_cooldown", "wait before reviewing this lock again")
            slot["inflight_since_ms"] = now
            for key in list(slots)[:-16]:  # keep the state small: at most 16 locks
                slots.pop(key, None)
            return None

        replay = self._locked_state_update(begin)
        if replay is not None:
            return replay
        result: dict[str, Any] = {"schema": hold_review.RESULT_SCHEMA, "episode_id": episode_id,
                                  "idempotency_key": idempotency_key, "requested_at_ms": now,
                                  "input_schema": hold_review.INPUT_SCHEMA,
                                  "prompt_version": hold_review.PROMPT_VERSION, "model": self.config.model,
                                  "ledger_at_ms": (ledger.get("coverage") or {}).get("latest_ms"),
                                  "llm_call_count": 0, "execution_allowed": False}
        # Everything after the in-flight flag is inside try/finally: the flag always clears.
        try:
            contract = episode.get("contract") if isinstance(episode.get("contract"), Mapping) else {}
            review_input = hold_review.build_input(
                ledger, contract, now_ms=now,
                events=event_calendar.contract_events(now, contract.get("expiry_ms")))
            digest = hold_review.input_hash(review_input)
            result["input_hash"] = digest
            try:
                reservation = self.budget.reserve(1, role="astra_hold_review", packet_hash=digest,
                                                  model=self.config.model)
            except signal_llm_review.DailyBudgetExceeded:
                result.update(status="BUDGET_EXHAUSTED", reason="daily_budget_exhausted")
                return result
            send = self.llm_transport or signal_llm_review._post_chat_completion
            result["llm_call_count"] = 1
            try:
                response = send(self.config.api_key, self.config.model,
                                hold_review.build_request(review_input, self.config.model),
                                self.config.review_timeout_s, endpoint=self.config.endpoint)
            except Exception as exc:
                self._complete_budget(reservation, "ERROR")
                result.update(status="CALL_FAILED", reason=type(exc).__name__)
                return result
            try:
                usage = signal_llm_review._response_usage(response)
            except Exception:
                usage = None
            self._complete_budget(reservation, "HTTP_OK", usage)
            try:
                answer = signal_llm_review.parse_chat_response(response, strict_json_object=True)
                result["answer"] = hold_review.validate(answer, review_input)
                result["status"] = "OK"
            except Exception as exc:  # any malformed answer is an invalid response, never a crash
                reason = str(exc) if isinstance(exc, hold_review.HoldReviewInvalid) else type(exc).__name__
                result.update(status="INVALID_RESPONSE", reason=reason[:80])
            return result
        except Exception as exc:
            result.update(status="ERROR", reason=type(exc).__name__)
            return result
        finally:
            result.setdefault("status", "ERROR")
            result["finished_at_ms"] = self.clock_ms()

            def finish(state: dict[str, Any]) -> None:
                slot = state.setdefault("hold_review", {}).setdefault(episode_id, {})
                slot["inflight_since_ms"] = None
                keys = slot.setdefault("keys", {})
                keys[idempotency_key] = deepcopy(result)
                for key in list(keys)[:-8]:
                    keys.pop(key, None)
                if result["status"] == "OK":
                    slot["last"] = deepcopy(result)
                    slot["last_ok_at_ms"] = result["finished_at_ms"]
                elif result.get("llm_call_count"):
                    slot["last_failed"] = deepcopy(result)
                    slot["last_failed_at_ms"] = result["finished_at_ms"]

            try:
                self._locked_state_update(finish)
            except Exception:
                pass

    def hold_review_overview(self, locked: Mapping[str, Any] | None) -> list[dict[str, Any]]:
        """The last valid hold review of each lock, for the reasoning audit (newest first).
        Every one was made while the contract was locked; the episode says which contract."""
        try:
            slots = (self._read_state_cached().get("hold_review") or {})
            episodes = {e.get("episode_id"): e for e in (locked or {}).get("episodes") or [] if isinstance(e, Mapping)}
        except Exception:
            return []
        out = []
        for episode_id, slot in slots.items():
            last = (slot or {}).get("last") if isinstance(slot, Mapping) else None
            episode = episodes.get(episode_id)
            if not isinstance(last, Mapping) or last.get("status") != "OK" or episode is None:
                continue
            contract = episode.get("contract") or {}
            out.append({
                "episode_id": episode_id, "candidate_id": episode.get("candidate_id"),
                "side": contract.get("side"), "short_instrument": contract.get("short_instrument"),
                "short_strike_usd": contract.get("short_strike_usd"), "long_strike_usd": contract.get("long_strike_usd"),
                "expiry_ms": contract.get("expiry_ms"), "episode_status": episode.get("status"),
                "locked_at_ms": episode.get("created_at_ms"), "finished_at_ms": last.get("finished_at_ms"),
                "ledger_at_ms": last.get("ledger_at_ms"), "answer": last.get("answer"),
                "model": last.get("model"), "prompt_version": last.get("prompt_version"),
                "input_hash": last.get("input_hash"), "lock_state": "locked",
            })
        out.sort(key=lambda r: -(r.get("finished_at_ms") or 0))
        return out[:8]

    def _complete_budget(self, reservation: Mapping[str, Any] | None, status: str, usage: Any = None) -> None:
        try:
            self.budget.complete((reservation or {}).get("reservation_id"), status, usage)
        except Exception:
            pass

    def _record_research_samples(self, view: dict[str, Any], recorded_at_ms: int) -> None:
        """Optional local retention; failures do not erase the current contract view."""
        view["research_archive"] = {"enabled": True, "setup_error_type": self._research_setup_error,
                                   "feature_catalog_error_type": self._research_feature_catalog_error}
        for candidate in view["candidates"]:
            if self._research_setup_error or self.research_archive is None:
                candidate["research_archive"] = {"status": "error", "reason": "research_archive_setup_failed"}
            elif not isinstance(candidate.get("snapshot"), Mapping):
                candidate["research_archive"] = {"status": "skipped", "reason": "verified_snapshot_missing"}
            else:
                try:
                    candidate["research_archive"] = self.research_archive.sample(
                        candidate["snapshot"], recorded_at_ms=recorded_at_ms,
                        feature_catalog=self._research_feature_catalog,
                        feature_catalog_error=self._research_feature_catalog_error,
                        raw_payload=self._research_pending_payloads.pop(candidate["snapshot"]["snapshot_id"], None),
                        source_receipts=candidate_asof.collect_source_receipts(candidate["snapshot"], self.data_engine))
                except Exception as exc:
                    candidate["research_archive"] = {"status": "error", "reason": "research_archive_write_failed",
                                                       "error_type": type(exc).__name__}
        self._research_pending_payloads.clear()

    def refresh_cross_asset(self, now_ms: int | None = None, *, force: bool = False) -> dict[str, Any] | None:
        now = self.clock_ms() if now_ms is None else now_ms
        if not force and not cross_asset.due(self._cross_asset, now):
            return self._cross_asset
        result = cross_asset.collect(self.cross_asset_get_json, now)
        try:
            json.dumps(result, allow_nan=False)  # a non-finite value must never reach the page
        except (TypeError, ValueError):
            result = {"schema": cross_asset.SCHEMA, "status": "invalid_values", "computed_at_ms": now}
        previous = self._cross_asset
        if result.get("status") != "ok" and isinstance(previous, dict) and previous.get("status") == "ok":
            # keep the last good reading on screen with its own clock; the failure is shown beside it
            result = {**previous, "last_attempt": {"computed_at_ms": now, "status": result.get("status"),
                                                   "error_type": result.get("error_type")}}
        self._cross_asset = result
        try:
            _write_json_atomic(self.config.state_dir / "cross_asset.json", result)
        except (OSError, TypeError, ValueError):
            pass
        return result

    def cross_asset_view(self, candidates: Sequence[Mapping[str, Any]], now_ms: int) -> dict[str, Any] | None:
        current = self._cross_asset
        expiries = []
        for item in candidates or []:
            snapshot = item.get("snapshot") if isinstance(item, Mapping) else None
            contract = snapshot.get("contract") if isinstance(snapshot, Mapping) else None
            expiry = contract.get("expiry_ms") if isinstance(contract, Mapping) else None
            if isinstance(expiry, int) and not isinstance(expiry, bool):
                expiries.append(expiry)
        try:
            window = cross_asset.contract_window(now_ms, min(expiries)) if expiries else None
        except Exception:  # a background card must never break the page
            window = None
        if current is None and window is None:
            return None
        return {**(current or {"schema": cross_asset.SCHEMA, "status": "not_collected"}), "contract_window": window}

    LEDGER_HISTORY_TTL_MS = 60_000
    CYCLE_REF_WINDOW_MS = 60 * 60_000     # the first hour of an expiry's 24-hour cycle
    CYCLE_REF_KEEP = 4                    # expiries whose cycle-start rows stay cached

    def _ledger_history(self, now_ms: int) -> list[dict[str, Any]] | None:
        """Recent research-archive ledger rows (today and yesterday, UTC) for the entry
        warnings; cached for a minute because page bodies are rebuilt every few seconds.
        None when the archive cannot be read."""
        cached = getattr(self, "_ledger_history_cache", None)
        if cached and now_ms - cached[0] < self.LEDGER_HISTORY_TTL_MS:
            return cached[1]
        try:
            root = Path(os.environ.get("ASTRA_RESEARCH_ARCHIVE") or "/var/lib/xxproject/research_archive") / "ledger"
            if not root.is_dir():
                rows = None
            else:
                rows = []
                # the 6-hour lookback needs yesterday's file only in the first hours of a UTC day
                backs = (1, 0) if time.gmtime(now_ms / 1000).tm_hour < 7 else (0,)
                for back in backs:
                    day = time.strftime("%Y-%m-%d", time.gmtime(now_ms / 1000 - back * 86_400))
                    for r in _read_jsonl_tail(root / f"{day}.jsonl", 4000):
                        if isinstance(r.get("at_ms"), int) and now_ms - r["at_ms"] <= 7 * 3_600_000:
                            rows.append({"at_ms": r["at_ms"], "side": r.get("side"), "displayed": r.get("displayed"),
                                         "contract_key": r.get("contract_key"),
                                         "expiry_ms": r.get("expiry_ms"), "expiry_atm_iv_pct": r.get("expiry_atm_iv_pct"),
                                         "short_mark_iv": (r.get("short") or {}).get("mark_iv")
                                         if isinstance(r.get("short"), Mapping) else None,
                                         "rv_24h_pct": r.get("rv_24h_pct")})
        except Exception:
            rows = None
        self._ledger_history_cache = (now_ms, rows)
        return rows

    def _cycle_start_rows(self, expiry_ms: Any, now_ms: int) -> list[dict[str, Any]] | None:
        """Ledger rows of one expiry in the first hour of its 24-hour cycle, for the readings'
        cycle-start reference (docs/opus/23 §2.2 ②). Once that hour is over the rows never
        change, so they are cached per expiry; before then they are re-read with the history."""
        if not isinstance(expiry_ms, int):
            return None
        start = expiry_ms - 24 * 3_600_000
        cache = getattr(self, "_cycle_ref_cache", None)
        if cache is None:
            cache = self._cycle_ref_cache = {}
        if expiry_ms in cache:
            return cache[expiry_ms]
        if now_ms < start:
            return None
        try:
            root = Path(os.environ.get("ASTRA_RESEARCH_ARCHIVE") or "/var/lib/xxproject/research_archive") / "ledger"
            day = time.strftime("%Y-%m-%d", time.gmtime(start / 1000))
            path = root / f"{day}.jsonl"
            rows = [] if not path.is_file() else [
                {"at_ms": r["at_ms"], "expiry_ms": r.get("expiry_ms"), "expiry_atm_iv_pct": r.get("expiry_atm_iv_pct")}
                for r in _read_jsonl_tail(path, 50_000)
                if isinstance(r.get("at_ms"), int) and r.get("expiry_ms") == expiry_ms
                and start <= r["at_ms"] <= start + self.CYCLE_REF_WINDOW_MS]
        except Exception:
            return None
        if now_ms > start + self.CYCLE_REF_WINDOW_MS + self.LEDGER_HISTORY_TTL_MS:
            cache[expiry_ms] = rows
            while len(cache) > self.CYCLE_REF_KEEP:
                cache.pop(next(iter(cache)))
        return rows

    def _attach_session_layers(self, view: dict[str, Any], now_ms: int) -> None:
        """Session clock (docs/opus/12) for the page and, per candidate, the unvalidated
        entry warnings (docs/opus/13). Display layers: a failure never breaks the view."""
        candidates = [c for c in view.get("candidates") or [] if isinstance(c, Mapping)]
        expiries = [((c.get("snapshot") or {}).get("contract") or {}).get("expiry_ms") for c in candidates]
        expiry = next((e for e in expiries if isinstance(e, int) and e > now_ms), None)
        try:
            view["session_clock"] = session_clock.reading(now_ms, expiry)
        except Exception as exc:
            view["session_clock"] = {"schema": session_clock.SCHEMA, "error_type": type(exc).__name__}
        if not candidates:
            return
        history = self._ledger_history(now_ms)
        gex = ((((view.get("market_context") or {}).get("market_facts") or {}).get("space_context") or {})
               .get("gex_info") or {})
        by_expiry = (view.get("expiry_gamma") or {}).get("by_expiry") or {}
        realized = (view.get("expiry_gamma") or {}).get("realized_vol")
        others = {c.get("side"): c for c in candidates}
        for item in candidates:
            # the readings first: the busy-window note records the same distance the card shows
            expiry_ms = ((item.get("snapshot") or {}).get("contract") or {}).get("expiry_ms")
            item["readings"] = candidate_readings.build(item, now_ms=now_ms, by_expiry=by_expiry, gex_info=gex,
                                                        realized_vol=realized,
                                                        history=self._cycle_start_rows(expiry_ms, now_ms),
                                                        books=self._book_tops(item))
            try:
                item["entry_warnings"] = _entry_warnings_for(item, now_ms, gex, by_expiry, others, history,
                                                             distance_in_moves=_readings_dim(item), realized=realized)
            except Exception as exc:
                item["entry_warnings"] = {"rules": entry_warnings.RULES, "error_type": type(exc).__name__}
            # what makes this contract unsuitable now (vetoes and cautions), the same builders as V
            try:
                item["unsuitable"] = unsuitable.card(item)
            except Exception as exc:
                item["unsuitable"] = {"schema": unsuitable.SCHEMA, "error_type": type(exc).__name__}

    @staticmethod
    def _attach_exogenous_events(view: dict[str, Any], now_ms: int) -> None:
        """Scheduled US macro releases from the static calendar: the next two weeks for the page,
        and per candidate the ones inside its remaining life. Pure lookup, display only."""
        try:
            view["exogenous_events"] = event_calendar.upcoming(now_ms)
        except Exception as exc:  # a display module must never break the page
            view["exogenous_events"] = {"schema": event_calendar.SCHEMA, "error_type": type(exc).__name__}
        for item in view.get("candidates") or []:
            snapshot = item.get("snapshot") if isinstance(item, Mapping) else None
            contract = snapshot.get("contract") if isinstance(snapshot, Mapping) else None
            expiry = contract.get("expiry_ms") if isinstance(contract, Mapping) else None
            try:
                item["exogenous_events"] = event_calendar.contract_events(now_ms, expiry)
            except Exception:
                item["exogenous_events"] = None

    def refresh_expiry_gamma(self, now_ms: int | None = None, *, force: bool = False) -> dict[str, Any] | None:
        now = self.clock_ms() if now_ms is None else now_ms
        if not force and not expiry_gamma.due(self._expiry_gamma, now):
            return self._expiry_gamma
        if (deribit_cooldown.remaining_ms(now_ms=now, lane="background") > 0
                or self._deribit_pacer.stats().get("cooldown_remaining_s", 0.0) > 0.0
                or self.data_engine.provider_cooldown("deribit", now_ms=now) is not None):
            return self._expiry_gamma
        def _paced_expiry_gamma_get_json(url: str, params: Mapping[str, Any]) -> Any:
            if self.expiry_gamma_get_json is cross_asset.default_get_json:
                if deribit_cooldown.remaining_ms(now_ms=self.clock_ms(), lane="background") > 0:
                    raise discovery.DeribitPublicError("DERIBIT_SHARED_COOLDOWN", "deribit shared cooldown active")
                deribit_cooldown.reserve_slot(
                    min_interval_s=0.10,
                    priority="background",
                    bucket="general",
                )
            try:
                return self.expiry_gamma_get_json(url, params)
            except discovery.urllib.error.HTTPError as exc:
                if exc.code == 429:
                    now_cd = self.clock_ms()
                    ra = discovery._parse_retry_after_ms(getattr(exc, "headers", None))
                    wait_ms = max(30_000, ra if isinstance(ra, int) and ra > 0 else 30_000)
                    self._deribit_pacer.record_rate_limit(wait_ms)
                    self.data_engine.set_provider_cooldown("deribit", until_ms=now_cd + wait_ms, reason="DERIBIT_HTTP_429", now_ms=now_cd)
                    deribit_cooldown.record_cooldown(cooldown_until_ms=now_cd + wait_ms, source="astra_workbench_expiry_gamma", reason="DERIBIT_HTTP_429", now_ms=now_cd, lane="background")
                raise

        sig = inspect.signature(expiry_gamma.collect)
        if "clock_ms" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            result = expiry_gamma.collect(_paced_expiry_gamma_get_json, now, clock_ms=self.clock_ms)
        else:
            result = expiry_gamma.collect(_paced_expiry_gamma_get_json, now)
        try:
            json.dumps(result, allow_nan=False)
        except (TypeError, ValueError):
            result = {"schema": expiry_gamma.SCHEMA, "status": "invalid_values", "computed_at_ms": now}
        previous = self._expiry_gamma
        rv = result.get("realized_vol") if isinstance(result.get("realized_vol"), Mapping) else {}
        old_rv = (previous or {}).get("realized_vol") if isinstance(previous, dict) else None
        if (result.get("status") == "ok" and rv.get("rv_24h_pct") is None and rv.get("rv_7d_pct") is None
                and isinstance(old_rv, Mapping) and old_rv.get("last_bar_end_ms")):
            # a failed chart request keeps the last good RV; its bar end time says how old it is
            result = {
                **result,
                "realized_vol": {
                    **old_rv,
                    "rv_computed_at_ms": old_rv.get("rv_computed_at_ms"),
                    "rv_available_at_ms": old_rv.get("rv_available_at_ms"),
                    "last_bar_end_ms": old_rv.get("last_bar_end_ms"),
                    "cached_fallback": True,
                    "last_attempt": rv.get("status") or "no_value",
                    "last_attempt_at_ms": now,
                    "last_attempt_error_type": rv.get("error_type"),
                },
            }
        if result.get("status") != "ok" and isinstance(previous, dict) and previous.get("status") == "ok":
            # keep the last good walls with their own clock; the page marks them stale by age
            result = {**previous, "last_attempt": {"computed_at_ms": now, "status": result.get("status"),
                                                   "error_type": result.get("error_type")}}
        self._expiry_gamma = result
        try:
            _write_json_atomic(self.config.state_dir / "expiry_gamma.json", result)
        except (OSError, TypeError, ValueError):
            pass
        return result

    def expiry_gamma_view(self, candidates: Sequence[Mapping[str, Any]], now_ms: int) -> dict[str, Any]:
        """Walls for all collected active expiries (and candidate expiries), plus realized volatility."""
        current = self._expiry_gamma
        if not isinstance(current, Mapping):
            return {"schema": expiry_gamma.SCHEMA, "status": "not_collected" if self.config.expiry_gamma_enabled else "disabled"}
        by_expiry = {}
        raw_expiries = current.get("expiries")
        if isinstance(raw_expiries, Mapping):
            for row in raw_expiries.values():
                if isinstance(row, Mapping):
                    exp_val = row.get("expiry_ms")
                    if isinstance(exp_val, int) and not isinstance(exp_val, bool):
                        profile = expiry_gamma.for_expiry(current, exp_val, now_ms=now_ms)
                        if profile is not None:
                            by_expiry[profile["expiry"]] = profile
        for item in candidates or []:
            expiry = (((item.get("snapshot") or (item.get("display_continuity") or {}).get("snapshot")) or {}).get("contract") or {}).get("expiry_ms") if isinstance(item, Mapping) else None
            profile = expiry_gamma.for_expiry(current, expiry, now_ms=now_ms)
            if profile is not None:
                by_expiry[profile["expiry"]] = profile
        return {"schema": expiry_gamma.SCHEMA, "status": current.get("status"),
                "computed_at_ms": current.get("computed_at_ms"), "available_at_ms": current.get("available_at_ms"),
                "last_attempt": current.get("last_attempt"),
                "by_expiry": by_expiry, "realized_vol": current.get("realized_vol")}

    # ---------------------------------------------------------------- Decision Path
    DP_SETTLE_DELAY_MS = 2 * 60_000

    def decision_path_overview(self) -> dict[str, Any]:
        """Small enough for every page read: the step order and the sessions of contracts that
        have not expired yet, newest first (expired ones are closed, settled and deleted)."""
        try:
            items = self.decision_paths.summaries(now_ms=self.clock_ms())
        except Exception as exc:
            return {"path_version": decision_path.PATH_VERSION, "error_type": type(exc).__name__}
        open_by = {}
        for item in items:
            if item["status"] == decision_path_store.OPEN and item.get("candidate_id") not in open_by:
                open_by[item["candidate_id"]] = {k: item.get(k) for k in
                                                 ("verification_id", "side", "started_at_ms", "last_watch_at_ms",
                                                  "short_strike_usd")}
        return {"path_version": decision_path.PATH_VERSION, "steps": decision_path.steps_public(),
                "open": open_by, "recent": items[:decision_path_store.MAX_OPEN],
                "unreadable_sessions": getattr(self.decision_paths, "unreadable", 0)}

    def _dp_item(self, item: Mapping[str, Any], now_ms: int) -> dict[str, Any]:
        """A candidate with the read-time program layers the page also shows, including the
        entry warnings (docs/opus/13) that the Decision Path's time step reads (docs/opus/20)."""
        frame_view = {"candidates": [deepcopy(dict(item))]}
        self._attach_exogenous_events(frame_view, now_ms)
        self._attach_decision_reduction(frame_view)
        out = frame_view["candidates"][0]
        need_warnings = not isinstance(out.get("entry_warnings"), Mapping)
        if need_warnings or not isinstance(out.get("readings"), Mapping):
            # blocks already on the item are kept; a missing one comes from the page's own candidate
            # (same snapshot) or is computed now, the readings first (the note records their distance)
            try:
                view = self.cached_view() or {}
                sid = (out.get("snapshot") or {}).get("snapshot_id")
                same = next((c for c in view.get("candidates") or [] if isinstance(c, Mapping)
                             and (c.get("snapshot") or {}).get("snapshot_id") == sid), None) or {}
                gex = ((((view.get("market_context") or {}).get("market_facts") or {}).get("space_context") or {})
                       .get("gex_info") or {})
                by_expiry = (view.get("expiry_gamma") or {}).get("by_expiry") or {}
                history = None
                if not isinstance(out.get("readings"), Mapping):
                    if isinstance(same.get("readings"), Mapping):
                        out["readings"] = deepcopy(same["readings"])
                    else:
                        out["readings"] = candidate_readings.build(
                            out, now_ms=now_ms, by_expiry=by_expiry, gex_info=gex,
                            realized_vol=(view.get("expiry_gamma") or {}).get("realized_vol"),
                            history=self._cycle_start_rows(((out.get("snapshot") or {}).get("contract") or {})
                                                           .get("expiry_ms"), now_ms),
                            books=self._book_tops(out))
                if need_warnings:
                    if isinstance(same.get("entry_warnings"), Mapping):
                        out["entry_warnings"] = deepcopy(same["entry_warnings"])
                    else:
                        others = {c.get("side"): c for c in view.get("candidates") or [] if isinstance(c, Mapping)}
                        others[out.get("side")] = out
                        out["entry_warnings"] = _entry_warnings_for(
                            out, now_ms, gex, by_expiry, others,
                            history if history is not None else self._ledger_history(now_ms),
                            distance_in_moves=_readings_dim(out),
                            realized=(view.get("expiry_gamma") or {}).get("realized_vol"))
            except Exception as exc:
                if need_warnings:
                    out["entry_warnings"] = {"rules": entry_warnings.RULES, "error_type": type(exc).__name__}
        return out

    def _dp_frame(self, item: Mapping[str, Any], now_ms: int, fact: Mapping[str, Any] | None = None) -> dict[str, Any]:
        fact = fact if fact is not None else self.latest_fact(now_ms)
        expiry = ((item.get("snapshot") or {}).get("contract") or {}).get("expiry_ms")
        try:
            window = cross_asset.contract_window(now_ms, expiry) if isinstance(expiry, int) else None
        except Exception:
            window = None
        try:
            clock = session_clock.reading(now_ms, expiry if isinstance(expiry, int) else None)
        except Exception:
            clock = None
        # both legs' top of book from the frozen capture (Q2: discount a wide wing, docs/opus/20;
        # P: the two-leg mid against the reservation price)
        tops = self._book_tops(item) or {}
        return {"at_ms": now_ms, "candidate": item, "market_facts": fact.get("market_facts") or {},
                "fmz_status": fact.get("status"), "fmz_age_ms": fact.get("age_ms"),
                "expiry_walls": expiry_gamma.for_expiry(self._expiry_gamma, expiry, now_ms=now_ms),
                "realized_vol": (self._expiry_gamma or {}).get("realized_vol"),
                "cross_window": window, "transitions": self.recent_transitions(limit=30),
                "session_clock": clock, "long_book_top": tops.get("long"), "short_book_top": tops.get("short")}

    def _book_tops(self, item: Mapping[str, Any]) -> dict[str, Any] | None:
        """{"short": {bid, ask}, "long": {bid, ask}} in BTC from the frozen capture of this
        candidate's snapshot; a leg without a book is left out, None when the capture is gone."""
        try:
            sid = (item.get("snapshot") or {}).get("snapshot_id")
            if not sid:
                return None
            with self._view_lock:
                if sid in self._book_tops_cache:
                    cached = self._book_tops_cache[sid]
                    return deepcopy(cached) if cached is not None else None
                point = self._lockable_points.get(sid)
            tops = _extract_book_tops_from_point(point) if point is not None else None
            if point is not None:
                with self._view_lock:
                    self._book_tops_cache[sid] = tops
                    while len(self._book_tops_cache) > _BOOK_TOPS_CACHE_MAX:
                        self._book_tops_cache.pop(next(iter(self._book_tops_cache)))
            return deepcopy(tops) if tops is not None else None
        except Exception:
            return None

    _case_file_lock = threading.Lock()

    def case_file(self, snapshot_id: str, *, rebuild: bool = False) -> dict[str, Any]:
        """The frozen case file of one displayed capture (docs/opus/03). Built once from the
        exact lockable point (snapshot + raw books), the served view and the program reading,
        then stored; later reads return the stored case unless rebuild=True refreshes from
        current view/lockable state. A case whose program reading failed is returned, not stored."""
        if not re.fullmatch(r"[0-9a-f]{64}", snapshot_id or ""):
            raise WorkbenchError(400, "bad_snapshot_id", "a 64-hex snapshot id is required")
        path = self.config.state_dir / "case_files" / (snapshot_id + ".json")
        with self._case_file_lock:   # one build per snapshot; concurrent first reads wait
            if not rebuild and path.exists():
                return json.loads(path.read_text(encoding="utf-8"))
            with self._view_lock:
                if snapshot_id in self._held_snapshot_ids:
                    # frozen only while it is the newest reading; a held one is never frozen late
                    raise WorkbenchError(409, "quote_held_not_current", "this capture is shown as an earlier reading")
                point = self._lockable_points.get(snapshot_id)
                cur_ref = self._current_view
            cur = deepcopy(cur_ref) if isinstance(cur_ref, Mapping) else {}
            if not point:
                raise WorkbenchError(404, "case_snapshot_unavailable", "this capture is no longer held; use a current one")
            packet = point.get("packet") or {}
            snapshot = packet.get("snapshot") or {}
            raw_market = ((packet.get("raw_payload") or {}).get("market")) or {}
            now = self.clock_ms()
            cands_cur = list(cur.get("candidates") or [])
            view = {
                "schema": cur.get("schema") or SCHEMA,
                "gaps": list(cur.get("gaps") or []),
                "data_health": cur.get("data_health") or {},
                "release_identity": cur.get("release_identity") or {},
                "market_context": cur.get("market_context") or self.latest_fact(now),
                "space_gate": cur.get("space_gate") or {},
                "daily_snapshots": list(cur.get("daily_snapshots") or []),
                "candidates": cands_cur,
                "locked_candidates": self.locked_candidate_list(),
                "expiry_gamma": self.expiry_gamma_view(cands_cur, now),
            }
            try:
                view["transitions"] = self.recent_transitions(limit=1000)
            except Exception:
                view["transitions"] = list(cur.get("transitions") or [])
            item = next((c for c in cands_cur
                         if ((c.get("snapshot") or {}).get("snapshot_id")) == snapshot_id), None)
            if item is None:
                item = self._dp_item(point.get("candidate") or {}, now)
            if isinstance(item, dict) and item.get("exogenous_events") is None:
                exp_ms = ((snapshot.get("contract") or {}).get("expiry_ms"))
                try:
                    item["exogenous_events"] = event_calendar.contract_events(now, exp_ms)
                except Exception:
                    item["exogenous_events"] = None
            selection = None
            try:
                dp_reading = decision_path.build(self._dp_frame(self._dp_item(item, now), now))
                # the hard rules (V) and the round numbers (P) of this capture, kept outside the
                # layers: the scorecard and the player read them, the inquirer never does
                selection = decision_path.selection(dp_reading)
                # the case keeps the component steps only (D0..H, AU): the composites of
                # dp-2026-10-27.1 restate them, and the inquirer reads the case as it is
                dp_reading["steps"] = {k: v for k, v in (dp_reading.get("steps") or {}).items()
                                       if k in decision_path.COMPONENT_IDS or k == "AU"}
            except Exception:
                dp_reading = None
            asof = int((snapshot.get("market") or {}).get("valuation_ts_ms") or now)
            body_readings = self._research_readings(snapshot, raw_market, view, asof)
            body = case_file_core.build(snapshot=snapshot, raw_market=raw_market, asof_ms=asof,
                                        item=item, view=view, dp_reading=dp_reading, built_at_ms=now,
                                        research_readings=body_readings, selection=selection)
            if dp_reading is None or body_readings is None:
                body["build"]["stored"] = False   # a transient failure is returned, never frozen
                return body
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=snapshot_id + ".", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(_canonical(dict(body)) + "\n")
            os.replace(tmp, path)
            return json.loads(path.read_text(encoding="utf-8"))

    def _research_readings(self, snapshot: Mapping[str, Any], raw_market: Mapping[str, Any],
                           view: Mapping[str, Any], asof_ms: int) -> dict[str, Any] | None:
        """User-approved research readings (E4) evaluated on this capture with the same
        ledger-row fields the forward validation used. None when they cannot be read."""
        if research_promotion is None or research_archive_core is None:
            return None
        try:
            root = os.environ.get("ASTRA_RESEARCH_ARCHIVE") or "/var/lib/xxproject/research_archive"
            readings = research_promotion.active_readings(root)
            contract = snapshot.get("contract") or {}
            key = research_archive_core.contract_key(contract)
            active = {research_archive_core.instrument_key(e.get("contract") or {})
                      for e in self.locked_candidates.list() if e.get("status") == "active"}
            record = {"key": key, "side": contract.get("side"),
                      "short_strike_usd": contract.get("short_strike_usd"),
                      "long_strike_usd": contract.get("long_strike_usd"), "expiry_ms": contract.get("expiry_ms")}
            row = research_archive_core.ledger_row(record, raw_market.get("short_book") or {},
                                                   raw_market.get("long_book") or {},
                                                   research_archive_core._program_states(view),
                                                   now_ms=asof_ms, displayed=True, locked=key in active)
            states_at = (view.get("market_context") or {}).get("snapshot_ts_ms")
            return research_promotion.evaluate_readings(readings, row,
                                                       states_at if isinstance(states_at, int) else None)
        except Exception:
            return None

    def _dp_current_candidate(self, candidate_id: str, snapshot_id: str | None = None) -> dict[str, Any] | None:
        with self._view_lock:
            for entry in (self._current_view or {}).get("candidates") or []:
                snapshot = entry.get("snapshot") if isinstance(entry, Mapping) else None
                if not isinstance(snapshot, Mapping) or snapshot.get("candidate_id") != candidate_id:
                    continue
                if entry.get("held_capture"):
                    continue   # an earlier reading: a verification starts or refreshes on a current one
                if snapshot_id is None or snapshot.get("snapshot_id") == snapshot_id:
                    return deepcopy(dict(entry))
        if snapshot_id is not None:
            with self._view_lock:
                point = self._lockable_points.get(snapshot_id)
            if point and (point["candidate"].get("snapshot") or {}).get("candidate_id") == candidate_id:
                return deepcopy(dict(point["candidate"]))
        return None

    def _dp_require(self, authorization: str | None) -> None:
        if not self._authorized(authorization):
            raise WorkbenchError(401, "unauthorized", "valid Authorization: Bearer token is required")

    @staticmethod
    def _dp_error(exc: "decision_path_store.DecisionPathError") -> WorkbenchError:
        return WorkbenchError(exc.status, exc.code, exc.code)

    def decision_path_session(self, vid: str) -> dict[str, Any]:
        try:
            return _dp_with_narrative(self.decision_paths.get(vid))
        except decision_path_store.DecisionPathError as exc:
            raise self._dp_error(exc) from exc

    def decision_path_start(self, candidate_id: str, snapshot_id: str, *, authorization: str | None) -> dict[str, Any]:
        """Start (or continue) verifying the policy shown on the page. Read-only market access."""
        self._dp_require(authorization)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", candidate_id or "") or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", snapshot_id or ""):
            raise WorkbenchError(400, "bad_verification_request", "candidate_id and snapshot_id are required")
        existing = self.decision_paths.open_for(candidate_id)
        if existing is not None:
            return {"session": self.decision_path_session(existing["verification_id"]), "created": False,
                    "llm_call_count": 0, "execution_allowed": False}
        with self._view_lock:
            held = snapshot_id in self._held_snapshot_ids
        if held:
            raise WorkbenchError(409, "quote_held_not_current", "the shown quote is an earlier reading; retry after the next read")
        item = self._dp_current_candidate(candidate_id, snapshot_id)
        if item is None:
            raise WorkbenchError(409, "candidate_not_current", "the displayed policy was replaced; reload and retry")
        now = self.clock_ms()
        expiry = ((item.get("snapshot") or {}).get("contract") or {}).get("expiry_ms")
        if isinstance(expiry, int) and now >= expiry:
            raise WorkbenchError(409, "contract_expired", "expired contract cannot be verified")
        item = self._dp_item(item, now)
        reading = decision_path.build(self._dp_frame(item, now))
        try:
            session, created = self.decision_paths.start(candidate=item, reading=reading, now_ms=now)
        except decision_path_store.DecisionPathError as exc:
            raise self._dp_error(exc) from exc
        if self.chain_audit is not None and created:
            self.chain_audit.event("decision_path_started", now, {"verification_id": session["verification_id"],
                                   "candidate_id": candidate_id, "path_version": session["path_version"]})
        return {"session": _dp_with_narrative(session), "created": created, "llm_call_count": 0, "execution_allowed": False}

    def decision_path_refresh(self, vid: str, *, authorization: str | None) -> dict[str, Any]:
        """Re-read the same contract now: the page's current capture if it is the same
        contract, else one public quote capture of that contract (as lock sampling does)."""
        self._dp_require(authorization)
        session = self.decision_path_session(vid)
        if session["status"] != decision_path_store.OPEN:
            raise WorkbenchError(409, "verification_closed", "verification is closed")
        now = self.clock_ms()
        contract = session["contract"]
        if now >= int(contract.get("expiry_ms") or 0):
            raise WorkbenchError(409, "contract_expired", "contract expired")
        item = self._dp_current_candidate(session["candidate_id"])
        fact = self.latest_fact(now)
        if item is None:
            gate = self.space_gate_view(fact, now)
            try:
                projection = self._build_btc_map_projection(now, fact, collect_slow_sources=False)
            except Exception:
                projection = (self._current_view or {}).get("btc_map_projection")
            item = self._capture_candidate(contract["side"], self._locked_binding(contract), fact, gate, now,
                                           btc_map_projection=projection, tracking=True, sink={})
            if (item.get("snapshot") or {}).get("candidate_id") != session["candidate_id"]:
                raise WorkbenchError(409, "locked_quote_unavailable", "same-contract capture is unavailable")
        now = max(now, self.clock_ms())
        item = self._dp_item(item, now)
        reading = decision_path.build(self._dp_frame(item, now, fact))
        try:
            session = self.decision_paths.set_now(vid, reading, now_ms=now)
        except decision_path_store.DecisionPathError as exc:
            raise self._dp_error(exc) from exc
        return {"session": _dp_with_narrative(session), "llm_call_count": 0, "execution_allowed": False}

    def decision_path_step(self, vid: str, step_id: str, lean: Any, *, authorization: str | None,
                           shown: Any = None, choice: Any = None, note: Any = None,
                           reasons: Any = None) -> dict[str, Any]:
        self._dp_require(authorization)
        try:
            context = None
            if str(step_id) == "AU":
                current = self.decision_paths.get(vid)
                if current.get("au_mode"):
                    context = self._au_context(current, shown)
            session = self.decision_paths.step(vid, str(step_id), lean=lean if lean is None else str(lean),
                                               now_ms=self.clock_ms(), context=context, choice=choice,
                                               note=note, reasons=reasons)
        except decision_path_store.DecisionPathError as exc:
            raise self._dp_error(exc) from exc
        return {"session": _dp_with_narrative(session), "llm_call_count": 0, "execution_allowed": False}

    def _dp_lock_point(self, session: Mapping[str, Any], now_ms: int) -> dict[str, Any]:
        """The newest retained page point of this contract, or a fresh same-contract capture."""
        candidate_id = session["candidate_id"]
        fresh_ms = max(60_000, 2 * self.config.locked_sample_interval_ms)
        with self._view_lock:
            # Only the shown candidates of this contract: the cache decompresses on every read,
            # so it is never scanned while _view_lock is held.
            ids = [(entry.get("snapshot") or {}).get("snapshot_id")
                   for entry in (self._current_view or {}).get("candidates") or []
                   if isinstance(entry, Mapping) and (entry.get("snapshot") or {}).get("candidate_id") == candidate_id
                   and not entry.get("held_capture")]
            points = [p for p in (self._lockable_points.get(i) for i in ids if i) if p is not None]
        points = [p for p in points if now_ms - int(p.get("recorded_at_ms") or 0) <= fresh_ms]
        if points:
            return max(points, key=lambda p: int(p.get("recorded_at_ms") or 0))
        episode_like = {"contract": session["contract"], "candidate_id": candidate_id}
        point = self._capture_locked_point(episode_like, self._current_view or {}, now_ms)
        snapshot = point["candidate"].get("snapshot") or {}
        # a tracking capture may be partial; it must not become a lock's t0 baseline
        if (point["candidate"].get("capture_gaps")
                or (snapshot.get("economics") or {}).get("net_credit_after_entry_fee_btc") is None):
            raise WorkbenchError(409, "locked_quote_unavailable", "same-contract quote is incomplete; retry")
        return point

    def decision_path_conclude(self, vid: str, choice: str, request_key: str, *,
                               authorization: str | None, limit: Any = None) -> dict[str, Any]:
        """lock / decline / watch. Lock creates the tracking lock now (t0 = conclusion); `limit` is
        the user's own limit price kept with the conclusion (a record, never an order)."""
        self._dp_require(authorization)
        if choice not in decision_path.CONCLUSIONS:
            raise WorkbenchError(400, "bad_conclusion", "choice must be lock, decline or watch")
        try:   # before any lock exists: a bad limit must not leave a lock without its conclusion
            decision_path_store.check_limit(choice, limit)
        except decision_path_store.DecisionPathError as exc:
            raise self._dp_error(exc) from exc
        session = self.decision_path_session(vid)
        if session["status"] != decision_path_store.OPEN:
            raise WorkbenchError(409, "verification_closed", "verification is closed")
        now = self.clock_ms()
        episode_id, lock_result = None, None
        if choice == "lock":
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_key or ""):
                raise WorkbenchError(400, "bad_lock_request", "idempotency_key is required")
            if now >= int(session["contract"].get("expiry_ms") or 0):
                raise WorkbenchError(409, "contract_expired", "expired contract cannot start regular observation")
        try:
            # one conclusion at a time: a racing decline cannot leave a lock without its verification
            self.decision_paths.claim(vid, now_ms=now)
        except decision_path_store.DecisionPathError as exc:
            raise self._dp_error(exc) from exc
        try:
            if choice == "lock":
                point = self._dp_lock_point(session, now)
                if point["candidate"]["snapshot"]["candidate_id"] != session["candidate_id"]:
                    raise WorkbenchError(409, "lock_candidate_mismatch", "snapshot does not belong to verified contract")
                point = self._lock_ready_point(point)
                try:
                    lock_result = self.locked_candidates.lock(point, request_key=request_key, now_ms=self.clock_ms())
                except locked_store.LockedCandidateError as exc:
                    raise WorkbenchError(409, exc.code, exc.code) from exc
                episode_id = (lock_result.get("episode") or {}).get("episode_id")
            session = self.decision_paths.conclude(vid, choice, now_ms=self.clock_ms(), episode_id=episode_id,
                                                   lock_created=None if lock_result is None else bool(lock_result.get("created")),
                                                   limit=limit)
        except decision_path_store.DecisionPathError as exc:
            raise self._dp_error(exc) from exc
        finally:
            self.decision_paths.release(vid)
        if self.chain_audit is not None:
            self.chain_audit.event("decision_path_concluded", now, {"verification_id": vid, "choice": choice,
                                   "episode_id": episode_id, "path_version": session.get("path_version")})
        return {"session": _dp_with_narrative(session), "lock": lock_result, "llm_call_count": 0, "execution_allowed": False}

    def _decision_path_housekeeping(self, now_ms: int) -> None:
        """Close sessions still open at expiry, then backfill the static settlement result of
        every verified policy (locked or not) from the exchange delivery price. Never raises."""
        try:
            self.decision_paths.expire_due(now_ms)
            pending = self.decision_paths.unsettled_after(now_ms, delay_ms=self.DP_SETTLE_DELAY_MS)
        except Exception:
            return
        deliveries: dict[int, Any] = {}
        for item in pending:
            vid = item["verification_id"]
            if now_ms - self._dp_settle_attempts.get(vid, 0) < self.SETTLEMENT_RETRY_MS:
                continue
            self._dp_settle_attempts[vid] = now_ms
            # give up 48 h after the first attempt, not after expiry: a long outage must not
            # turn one transient failure into a permanent "unavailable"
            first = self._dp_settle_first.setdefault(vid, now_ms)
            try:
                session = self.decision_paths.get(vid)
                if session["status"] == decision_path_store.OPEN:
                    continue
                contract = session["contract"]
                expiry = contract["expiry_ms"]
                if expiry not in deliveries:
                    try:
                        deliveries[expiry] = self.delivery_price_fetch(expiry)
                    except Exception:
                        deliveries[expiry] = None
                delivery = deliveries[expiry]
                if delivery is None:
                    if now_ms - first >= self.SETTLEMENT_GIVE_UP_MS:
                        self.decision_paths.settle(vid, {"status": "delivery_price_unavailable"}, now_ms=now_ms)
                    continue
                price = float(delivery["delivery_price_usd"])
                payout = underwriting_core.inverse_spread_payout(
                    contract["side"], contract["short_strike_usd"], contract["long_strike_usd"], price,
                    float(contract.get("quantity_btc") or 1.0))
                entry = session.get("entry_after_fee_btc")
                result = decision_path.outcome(contract, entry if isinstance(entry, (int, float)) else None, payout, price)
                self.decision_paths.settle(vid, {"status": "settled", "delivery_price_usd": price, "payout_btc": payout,
                                                 "entry_basis": "verification_start_quote", **(result or {})},
                                           now_ms=now_ms)
            except Exception as exc:
                # a session that cannot be settled stops being retried after the lock give-up window
                if now_ms - self._dp_settle_first.get(vid, now_ms) >= self.SETTLEMENT_GIVE_UP_MS:
                    try:
                        self.decision_paths.settle(vid, {"status": "settlement_failed",
                                                         "error_type": type(exc).__name__}, now_ms=now_ms)
                    except Exception:
                        pass

    def invalidate_view_body(self) -> None:
        # Safe under any other lock: _body_lock is only ever held for a dict/int update.
        with self._body_lock:
            self._view_version += 1
            self._body_cache.clear()

    def _cached_body(self, view_kind: str, now: int, *, allow_stale_ms: int = 0) -> tuple[bytes, bytes | None] | None:
        with self._body_lock:
            hit = self._body_cache.get(view_kind)
            if hit is None:
                return None
            if hit[0] == self._view_version and 0 <= now - hit[1] < VIEW_BODY_TTL_MS:
                return hit[2], hit[3]
            if allow_stale_ms and 0 <= now - hit[1] < allow_stale_ms:
                return hit[2], hit[3]
            return None

    def view_body(self, view_kind: str, *, bust: bool = False) -> tuple[bytes, bytes | None]:
        """Serialized GET /api/workbench body (page or reading), built once per VIEW_BODY_TTL_MS
        and shared. ``bust=True`` forces a fresh local read-only re-projection (zero extra Deribit calls)."""
        now = self.clock_ms()
        hard = self._memory.get("level") == "hard"
        if not bust:
            hit = self._cached_body(view_kind, now, allow_stale_ms=120_000 if hard else 0)
            if hit is not None:
                return hit
        if hard:
            raise WorkbenchError(503, "memory_pressure", "工作台内存紧张，稍后自动重试")
        if not self._body_build_lock.acquire(timeout=VIEW_BODY_WAIT_S):
            raise WorkbenchError(503, "server_busy", "工作台繁忙，稍后自动重试")
        try:
            if not bust:
                hit = self._cached_body(view_kind, self.clock_ms())  # built while we waited
                if hit is not None:
                    return hit
            with self._body_lock:
                version = self._view_version
            built_at = self.clock_ms()
            result = self.cached_view(reading_only=True)
            payload = reading.workbench_page(result) if view_kind == "page" else result
            body = (_canonical(dict(payload)) + "\n").encode("utf-8")
            packed = gzip.compress(body, compresslevel=1, mtime=0) if len(body) > 65536 else None
            with self._body_lock:
                if version == self._view_version:  # not invalidated meanwhile
                    self._body_cache[view_kind] = (version, built_at, body, packed)
            return body, packed
        finally:
            self._body_build_lock.release()

    def memory_guard(self, now_ms: int | None = None) -> dict[str, Any]:
        """Called after every refresh pass. Soft: drop caches, collect, skip optional work.
        Hard: page reads get the last body (or 503), heavy reads 503. Events are rate-limited."""
        now = self.clock_ms() if now_ms is None else now_ms
        rss = self.rss_bytes()
        if rss is None:
            return self._memory
        mb = rss / 1_048_576
        level = "hard" if mb >= self.config.memory_hard_mb else "soft" if mb >= self.config.memory_soft_mb else "ok"
        previous = self._memory.get("level")
        if level != "ok":
            with self._view_lock:
                current = {((item.get("snapshot") or {}).get("snapshot_id"))
                           for item in (self._current_view or {}).get("candidates") or []
                           if isinstance(item, Mapping) and isinstance(item.get("snapshot"), Mapping)}
            with self._wpem_lock:
                pinned = set(self._wpem_pinned)
                for key in list(self._wpem_packages):
                    if key not in current and key not in pinned:
                        del self._wpem_packages[key]
            with self._locked_detail_lock:
                self._locked_detail_cache.clear()
            with self._series_lock:
                self._series_baselines.clear()
                self._series_cache = None
            with self._delta_mem_cache_lock:
                self._delta_mem_cache.clear()
            self._daily_cache = None
            self.locked_candidates.drop_cache()
            with self._ledger_cache_lock:
                self._ledger_cache = None
            if self.ledger.has_full_state_cache():
                self.ledger.drop_full_state_cache()
            if previous not in {"soft", "hard"}:
                self.ledger.drop_cache()
            _release_memory()
            after = self.rss_bytes()
            mb_after = after / 1_048_576 if after is not None else mb
            level = "hard" if mb_after >= self.config.memory_hard_mb else "soft" if mb_after >= self.config.memory_soft_mb else "ok"
        peak = max(mb, self._memory.get("peak_mb") or 0)
        self._memory = {"level": level, "rss_mb": round(mb, 1), "peak_mb": round(peak, 1),
                        "soft_mb": self.config.memory_soft_mb, "hard_mb": self.config.memory_hard_mb,
                        "checked_at_ms": now}
        # level changes are recorded; flapping is limited to one record per interval (hard always)
        if level != previous and (level == "hard" or now - self._memory_event_ms >= MEMORY_EVENT_INTERVAL_MS):
            self._memory_event_ms = now
            audit = getattr(self, "chain_audit", None)
            if audit is not None:
                try:
                    audit.event("memory_" + level, now, dict(self._memory))
                except Exception:
                    pass
        return self._memory

    def cached_view(self, *, reading_only: bool = False) -> dict[str, Any]:
        """Read the collector's cache. Page reads never cause external requests."""
        now = self.clock_ms()
        with self._view_lock:
            view = ({**self._current_view,
                     "candidates": [dict(item) for item in self._current_view.get("candidates") or []]}
                    if reading_only and self._current_view is not None else deepcopy(self._current_view))
            failure = deepcopy(self._last_refresh_error)
        if view is None:
            fact = self.latest_fact(now)
            warm_proj: Mapping[str, Any] | None = None
            if self._map_source_mode() == map_projection.SOURCE_MODE_PRODUCER_MANIFEST:
                try:
                    warm_proj = self._build_btc_map_projection(now, fact, collect_slow_sources=False)
                except Exception:
                    warm_proj = None
            warm = {"schema": SCHEMA, "updated_at_ms": None, "served_at_ms": now,
                    "locked_candidates": self.locked_candidate_list(),
                    "market_context": fact, "space_gate": self.space_gate_view(fact, now),
                    "candidates": [], "gaps": ["data_collector_warming_up"],
                    "daily_snapshots": self.recent_daily_snapshots(),
                    "transitions": self.recent_transitions(),
                    "manual_review_state": self.manual_review_state(now), "llm_call_count": 0,
                    "data_health": self._data_health(now, warm_proj),
                    "btc_map": deepcopy((warm_proj or {}).get("btc_map")) if warm_proj else None,
                    "btc_map_projection": deepcopy(warm_proj) if warm_proj else None,
                    "cross_asset": self.cross_asset_view([], now),
                    "expiry_gamma": self.expiry_gamma_view([], now), "decision_path": self.decision_path_overview(),
                    "runtime_release": release_core.runtime_release_info()}
            self._attach_exogenous_events(warm, now)
            self._attach_session_layers(warm, now)
            warm["hold_reviews"] = self.hold_review_overview(warm["locked_candidates"])
            warm["player_audit_available"] = self.config.shadow_dossier_root is not None
            result = self._attach_decision_reduction(self._apply_current_review_availability(warm, now))
            return reading.workbench_reading(result) if reading_only else result
        # Recheck facts and current use, without overwriting frozen candidate evidence.
        fact = self.latest_fact(now)
        if (fact.get("status") == "unavailable" or not fact.get("market_facts")) and self._display_last_good_fact is not None:
            fact = {
                **deepcopy(self._display_last_good_fact[1]),
                "status": "background_only",
                "gap_reasons": sorted(set(list(fact.get("gap_reasons") or []) + ["display_cached_fact"])),
                "display_stale": {"updated_at_ms": self._display_last_good_fact[0]},
            }
        gate = self.space_gate_view(fact, now)
        view.update({"served_at_ms": now, "market_context": fact, "space_gate": gate,
                     "locked_candidates": self.locked_candidate_list(),
                     "manual_review_state": self.manual_review_state(now),
                     "cross_asset": self.cross_asset_view(view.get("candidates") or [], now),
                     "expiry_gamma": self.expiry_gamma_view(view.get("candidates") or [], now),
                     "decision_path": self.decision_path_overview(),
                     "runtime_release": release_core.runtime_release_info(),
                     "deribit_budget": deribit_cooldown.bucket_status(now_ms=now),
                     "ai_hold_review_retired": True,
                     "runtime": {"memory": dict(self._memory), "threads": threading.active_count()}})
        for item in view.get("candidates") or []:
            held = item.get("held_capture")
            if isinstance(held, Mapping) and isinstance(held.get("valuation_ts_ms"), int):
                # the age of the shown reading at this read, not at the refresh that chose it
                item["held_capture"] = {**held, "age_ms": max(0, now - held["valuation_ts_ms"])}
                item["formal_evidence_eligible"] = False
                item["live_lock_eligible"] = False
            hist = item.get("last_valid_candidate")
            if isinstance(hist, Mapping) and isinstance(hist.get("valid_at_ms"), int):
                expiry_ms = hist.get("expiry_ms")
                item["last_valid_candidate"] = {
                    **hist,
                    "age_ms": max(0, now - int(hist["valid_at_ms"])),
                    "expired": bool(isinstance(expiry_ms, int) and now >= expiry_ms),
                    "is_historical_summary": True,
                    "formal_evidence_eligible": False,
                    "live_lock_eligible": False,
                }
                item["formal_evidence_eligible"] = False
                item["live_lock_eligible"] = False
            dc = item.get("display_continuity")
            if isinstance(dc, Mapping) and isinstance(dc.get("updated_at_ms"), int):
                dc_exp = dc.get("expiry_ms")
                dc_expired = bool(isinstance(dc_exp, int) and now >= dc_exp)
                item["display_continuity"] = {
                    **dc,
                    "age_ms": max(0, now - int(dc["updated_at_ms"])),
                    "expired": dc_expired,
                    "is_previous_cycle": bool(dc.get("is_previous_cycle") or dc_expired),
                    "mode": "previous_cycle" if (dc.get("is_previous_cycle") or dc_expired) else dc.get("mode"),
                    "formal_evidence_eligible": False,
                    "live_lock_eligible": False,
                }
                item["formal_evidence_eligible"] = False
                item["live_lock_eligible"] = False
        self._attach_exogenous_events(view, now)
        self._attach_session_layers(view, now)
        view["hold_reviews"] = self.hold_review_overview(view["locked_candidates"])
        usage_engines: dict[Any, Any] = {}
        view["btc_map_current_usage"] = self._map_current_usage(view.get("btc_map"), now, engines=usage_engines)
        # Global display is a current cache projection. Candidate MAPs stay frozen.
        current_projection = (view.get("btc_map_projection") or {}) if reading_only else self._build_btc_map_projection(now, fact, collect_slow_sources=False)
        cur_map = current_projection.get("btc_map") if reading_only else deepcopy(current_projection.get("btc_map"))
        if isinstance(cur_map, Mapping) and cur_map.get("status") != "error":
            if (
                self._display_last_good_btc_map is None
                or not reading_only
                or (cur_map.get("map_id") and cur_map.get("map_id") != self._display_last_good_btc_map[1].get("map_id"))
            ):
                self._display_last_good_btc_map = (now, _slim_btc_map_for_display(cur_map))
            view["btc_map"] = cur_map
        elif self._display_last_good_btc_map is not None:
            fb_map = deepcopy(self._display_last_good_btc_map[1])
            fb_map["display_stale"] = {
                "updated_at_ms": self._display_last_good_btc_map[0],
                "error_type": (cur_map.get("error_type") if isinstance(cur_map, Mapping) else "btc_map_error"),
            }
            view["btc_map"] = fb_map
        else:
            view["btc_map"] = cur_map
        if not reading_only:
            view["data_health"] = self._data_health(now, current_projection)
            view["daily_snapshots"] = self.recent_daily_snapshots(limit=self.config.daily_snapshot_limit)
        prior_map_gaps = set((view.get("btc_map_projection") or {}).get("gaps") or [])
        view["gaps"] = sorted((set(view.get("gaps") or []) - prior_map_gaps)
                              | set(current_projection.get("gaps") or []))
        view["btc_map_projection"] = current_projection if reading_only else deepcopy(current_projection)
        for item in view.get("candidates") or []:
            snapshot = item.get("snapshot") or {}
            quoted_at = (snapshot.get("market") or {}).get("valuation_ts_ms")
            reasons = list((item.get("review_gate") or {}).get("reasons") or [])
            if not isinstance(quoted_at, int) or not 0 <= now - quoted_at <= 5_000:
                reasons.append("cached_quote_not_current")
            if not gate.get("eligible"):
                reasons.append("space_gate_not_eligible")
            if gate.get("fmz_source_hash") != (item.get("space_gate") or {}).get("fmz_source_hash"):
                reasons.append("candidate_gate_version_changed_during_refresh")
            item["current_usage"] = {"checked_at_ms": now,
                                     "quote_current": isinstance(quoted_at, int) and 0 <= now - quoted_at <= 5_000}
            # One candidate's broken receipt or map identity must not fail every reader's page.
            try:
                item["btc_map_current_usage"] = self._map_current_usage(
                    (snapshot.get("data_identity") or {}).get("btc_map"), now, engines=usage_engines)
                item["btc_map_review_delta"] = self._map_review_delta(snapshot, view["manual_review_state"])
                prior=item.get('review') or {}
                package=(self._wpem_packages.get(snapshot.get('snapshot_id'))
                         if _receipt_needs_full_proof(snapshot.get('snapshot_id'), prior)
                         else self._wpem_display_packages.get(snapshot.get('snapshot_id'))) if self.config.wpem_enabled else None
                if package is not None:
                    prior=item.get('review') or {}
                    item['review_validity']={**(item.get('review_validity') or {}),
                        'status':wpem_review.review_status(
                            {**prior,'status':'OK' if prior.get('status')=='attached' else prior.get('status')},
                            snapshot,package,model=self.config.model,now_ms=now),'checked_at_ms':now}
            except Exception as exc:
                item["projection_error"] = type(exc).__name__
                reasons.append("candidate_projection_failed")
            if reasons:
                item["review_gate"] = {"enabled": False, "reasons": sorted(set(reasons))}
        if failure:
            view["collector_failure"] = failure
            view["gaps"] = sorted(set(view.get("gaps", []) + ["data_collector_refresh_failed"]))
        view["scheduled_review"] = self.scheduled_review_status(now)
        view["player_audit_available"] = self.config.shadow_dossier_root is not None
        result = self._attach_decision_reduction(self._apply_current_review_availability(view, now))
        return reading.workbench_reading(result) if reading_only else result

    def _map_current_usage(self, mapping: Mapping[str, Any] | None, now_ms: int, *,
                           engines: dict[Any, Any] | None = None) -> dict[str, Any]:
        """Requalify source identities without mutating the frozen MAP or calling HTTP."""
        if not isinstance(mapping, Mapping):
            return {"status": "MISSING", "checked_at_ms": now_ms, "changed_sources": [], "unusable_sources": []}
        consumer = mapping.get("source_consumer") if isinstance(mapping.get("source_consumer"), Mapping) else {}
        if self._map_source_mode() == map_projection.SOURCE_MODE_PRODUCER_MANIFEST and consumer.get("status") != "OK":
            return {"status": "ERROR", "checked_at_ms": now_ms, "changed_sources": [], "unusable_sources": [],
                    "error": deepcopy(consumer.get("error") or {"code": "PRODUCER_SOURCE_UNQUALIFIED"})}
        try:
            key = consumer.get("producer_manifest_hash")
            if engines is not None and key in engines:
                engine = engines[key]
                if isinstance(engine, map_projection.SourceConsumerError):
                    raise engine
            else:
                try:
                    engine = self._map_engine_for_projection(now_ms, {"source_consumer": mapping.get("source_consumer")})
                except map_projection.SourceConsumerError as exc:
                    if engines is not None:
                        engines[key] = exc
                    raise
                if engines is not None:
                    engines[key] = engine
        except map_projection.SourceConsumerError as exc:
            return {"status": "ERROR", "checked_at_ms": now_ms, "changed_sources": [], "unusable_sources": [],
                    "error": exc.as_dict()}
        changed, unusable = [], []
        rows = (mapping.get("source_manifest") or {}).get("source_records") or []
        for row in rows:
            identity = row.get("identity") or {}
            product = identity.get("product_id")
            if not product:
                continue
            usage = (row.get("usage_qualification") or {}).get("usage") or "background"
            current = engine.read(product, now_ms=now_ms, usage=usage, scope=identity.get("scope"))
            if not current.get("usage_decision", {}).get("can_use"):
                unusable.append(product)
            if current.get("record_id") != row.get("record_id"):
                changed.append(product)
        return {"status": "REQUIRES_RECHECK" if changed or unusable else "UNCHANGED" if rows else "MISSING",
                "checked_at_ms": now_ms, "frozen_map_id": mapping.get("map_id"),
                "changed_sources": sorted(set(changed)), "unusable_sources": sorted(set(unusable)),
                "note_cn": "当前缓存重新核对，仅提示来源变更或失效；不覆盖冻结账，也不自动补发评审。"}

    def _ledger_review_index(self) -> dict[str, dict[str, Any]]:
        """Lightweight incremental review-only index avoiding pinning 800+ MB of unreviewed snapshots."""
        return self.ledger.review_index()

    def _ledger_state(self) -> dict[str, Any]:
        """Explicit full-ledger replay helper (not used on hot workbench paths)."""
        try:
            st = Path(self.ledger.path).stat()
            key: Any = (st.st_size, st.st_mtime_ns)
        except OSError:
            key = None
        with self._ledger_cache_lock:
            if key is not None and self._ledger_cache is not None and self._ledger_cache[0] == key:
                return self._ledger_cache[1]
        state = self.ledger.state()
        if key is not None:
            with self._ledger_cache_lock:
                self._ledger_cache = (key, state)
        return state

    def _map_review_delta(self, snapshot: Mapping[str, Any], review_state: Mapping[str, Any]) -> dict[str, Any]:
        receipt = review_state.get("last_result") or {}
        if receipt.get("candidate_id") != snapshot.get("candidate_id") or not receipt.get("snapshot_id"):
            return {}
        reviewed = (self.ledger.get_reviewed_entry(receipt["snapshot_id"]) or {}).get("snapshot")
        if not isinstance(reviewed, Mapping):
            return {"summary_cn": "最近回执的冻结资料未读回；不套用到当前保单。"}
        differences = []
        for key, name in (("contract", "合同"), ("market", "报价与估值时间"), ("fee", "费用假设"),
                          ("risk", "冻结风险参考"), ("fact_context", "FMZ事实截面")):
            if reviewed.get(key) != snapshot.get(key):
                differences.append(name + "已有变化，旧评审不能覆盖当前版本。")
        old_map = (reviewed.get("data_identity") or {}).get("btc_map") or {}
        new_map = (snapshot.get("data_identity") or {}).get("btc_map") or {}
        for name, title in (("allocation", "配置"), ("inventory", "库存"),
                            ("financing", "融资"), ("external_conditions", "外部条件")):
            if (old_map.get("background") or {}).get(name) != (new_map.get("background") or {}).get(name):
                differences.append(title + "背景版本已有变化。")
        return {"summary_cn": "最近评审仍绑定原冻结版，当前资料已有变化。" if differences else
                "最近评审与本张候选冻结版一致；仍需核对当前来源资格。",
                "differences_cn": differences, "reviewed_at_ms": review_state.get("last_completed_ts_ms"),
                "same_snapshot": receipt.get("snapshot_id") == snapshot.get("snapshot_id")}

    def _maybe_record_daily_snapshot(self, view: Mapping[str, Any], now_ms: int) -> None:
        if _bjt_hour(now_ms) != 23:
            return
        day = _bjt_day(now_ms)

        def update(state: dict[str, Any]) -> None:
            daily = state.setdefault("daily_snapshots", {})
            if daily.get("last_bjt_day") == day:
                return
            for item in view.get("candidates") or []:
                if isinstance(item.get("snapshot"), Mapping):
                    self.ledger.record_snapshot(item["snapshot"], now_ms=now_ms)
            row = {
                "schema": DAILY_SNAPSHOT_SCHEMA,
                "snapshot_id": _hash({"day": day, "updated_at_ms": view.get("updated_at_ms"),
                                      "gate": view.get("space_gate")})[:24],
                "bjt_day": day,
                "recorded_ts_ms": now_ms,
                "space_gate": deepcopy(view.get("space_gate")),
                "candidates": [
                    {
                        "side": item.get("side"),
                        "snapshot_id": (item.get("snapshot") or {}).get("snapshot_id")
                        if isinstance(item.get("snapshot"), Mapping) else None,
                        "candidate_id": (item.get("snapshot") or {}).get("candidate_id")
                        if isinstance(item.get("snapshot"), Mapping) else None,
                        "status": item.get("status"),
                        "contract": deepcopy((item.get("snapshot") or {}).get("contract")),
                        "liability": deepcopy((item.get("snapshot") or {}).get("liability")),
                        "market": deepcopy((item.get("snapshot") or {}).get("market")),
                        "fee": deepcopy((item.get("snapshot") or {}).get("fee")),
                        "risk": deepcopy((item.get("snapshot") or {}).get("risk")),
                        "economics": deepcopy((item.get("snapshot") or {}).get("economics")),
                        "gap_reasons": deepcopy((item.get("snapshot") or {}).get("gap_reasons")),
                        "manual_decision": (item.get("snapshot") or {}).get("manual_decision"),
                        "btc_map": deepcopy((((item.get("snapshot") or {}).get("data_identity") or {}).get("btc_map"))),
                        "review": deepcopy(item.get("review")),
                        "review_gate": deepcopy(item.get("review_gate")),
                        "reading_guidance": deepcopy(item.get("reading_guidance")),
                    }
                    for item in view.get("candidates") or []
                ],
                "manual_review_state": deepcopy(view.get("manual_review_state")),
                "btc_map": deepcopy(view.get("btc_map")),
                "gaps": deepcopy(view.get("gaps")),
                "data_health": deepcopy(view.get("data_health")),
                "source_manifests": [deepcopy(item.get("source_manifest")) for item in view.get("candidates") or []],
                "btc_map_manifests": [
                    deepcopy(((((item.get("snapshot") or {}).get("data_identity") or {}).get("btc_map") or {}).get("source_manifest")))
                    for item in view.get("candidates") or []
                ],
                "versions": {"workbench": SCHEMA,
                             "fmz_strategy": ((view.get("space_gate") or {}).get("strategy_version"))},
                "llm_call_count": 0,
            }
            _append_jsonl(self.config.daily_snapshots_path, row)
            daily["last_bjt_day"] = day
            daily["last_snapshot_id"] = row["snapshot_id"]

        self._locked_state_update(update)
        self._rotate_daily_snapshots()

    def recent_transitions(self, *, limit: int = 30) -> list[dict[str, Any]]:
        return _read_jsonl_tail(self.config.transitions_path, max(0, int(limit)))

    def recent_daily_snapshots(self, *, limit: int = DEFAULT_DAILY_LIMIT) -> list[dict[str, Any]]:
        """Parsed once per file change and limit; callers only read the rows."""
        limit = max(0, int(limit))
        path = self.config.daily_snapshots_path
        try:
            st = Path(path).stat()
            key: Any = (str(path), limit, st.st_size, st.st_mtime_ns, st.st_ino)
        except OSError:
            key = None
        cached = self._daily_cache
        if key is not None and cached is not None and cached[0] == key:
            return list(cached[1])
        rows = _read_jsonl_tail(path, limit)
        self._daily_cache = (key, rows) if key is not None else None
        return list(rows)

    def _rotate_daily_snapshots(self) -> None:
        """Move older daily snapshots to a gzip archive once the live file grows large."""
        path = self.config.daily_snapshots_path
        try:
            if path.stat().st_size <= DAILY_SNAPSHOT_ROTATE_BYTES:
                return
            keep = _read_jsonl_tail(path, DAILY_SNAPSHOT_KEEP_AFTER_ROTATE)
            lines = [json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in keep]
            # What stays must fit well under the threshold, or every later call rotates again.
            budget = int(DAILY_SNAPSHOT_ROTATE_BYTES * DAILY_SNAPSHOT_KEEP_FRACTION)
            while len(lines) > 1 and sum(len(line.encode("utf-8")) for line in lines) > budget:
                lines.pop(0)
            if len(lines) <= 1 and len(_read_jsonl_tail(path, 2)) <= 1:
                return  # one oversized row alone: archiving it again would change nothing
            archive = path.with_name(f"daily_snapshots-archive-{self.clock_ms()}.jsonl.gz")
            with path.open("rb") as source, gzip.open(archive, "wb", compresslevel=6) as target:
                while True:
                    block = source.read(1 << 20)
                    if not block:
                        break
                    target.write(block)
            tmp = path.with_suffix(".tmp")
            with tmp.open("w", encoding="utf-8", newline="\n") as handle:
                handle.writelines(lines)
            os.replace(tmp, path)
        except OSError:
            return

    def manual_review_state(self, now_ms: int | None = None) -> dict[str, Any]:
        now = self.clock_ms() if now_ms is None else int(now_ms)
        state = self._read_state_cached()
        review = state.get("manual_review") if isinstance(state.get("manual_review"), Mapping) else {}
        last_started = int(review.get("last_started_ts_ms") or 0)
        cooldown_until = max(0, last_started + self.config.review_cooldown_ms)
        if cooldown_until <= now:
            cooldown_until = 0
        previous_valid = None
        last_result = review.get("last_result") or {}
        if isinstance(last_result, Mapping) and last_result and last_result.get("status") not in {"OK", "RESEARCH_OK", "attached"}:
            # Historical fallback is derived from existing immutable receipts.
            # It never replaces the failed attempt or applies to a new snapshot.
            successes = [row for row in (review.get("idempotency") or {}).values()
                         if isinstance(row, Mapping) and isinstance(row.get("result"), Mapping)
                         and not row["result"].get("compacted")
                         and row["result"].get("status") in {"OK", "RESEARCH_OK", "attached"}]
            if successes:
                saved = max(successes, key=lambda row: int(row.get("updated_at_ms") or 0))
                previous_valid = _review_receipt_for_display(saved["result"])
                previous_valid.update(historical_only=True,
                                      historical_completed_ts_ms=saved.get("updated_at_ms"))
        return {
            "cooldown_until_ms": cooldown_until,
            "cooldown_remaining_ms": max(0, cooldown_until - now),
            "inflight": deepcopy(review.get("inflight")),
            "last_started_ts_ms": review.get("last_started_ts_ms"),
            "last_completed_ts_ms": review.get("last_completed_ts_ms"),
            "last_result": _review_receipt_for_display(review.get("last_result")),
            "previous_valid_result": previous_valid,
            "daily_http_budget": self.budget.snapshot() if self._shared_budget_ready() else None,
        }

    def _manual_review_receipt_history(self) -> list[dict[str, Any]]:
        state = self._read_state_cached()
        review = state.get("manual_review") if isinstance(state.get("manual_review"), Mapping) else {}
        history: list[dict[str, Any]] = []
        for key, entry in (review.get("idempotency") or {}).items():
            if not isinstance(entry, Mapping) or not isinstance(entry.get("result"), Mapping):
                continue
            if entry["result"].get("compacted"):
                continue  # outcome only; the full receipt is in review_state/
            row = dict(entry)  # freshly parsed state; shallow copy is enough
            row["idempotency_key"] = key
            history.append(row)
        return history

    def review_availability(
        self,
        now_ms: int | None = None,
        *,
        manual_review_state: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        state = (deepcopy(dict(manual_review_state))
                 if isinstance(manual_review_state, Mapping)
                 else self.manual_review_state(now_ms))
        reasons: list[str] = []
        if isinstance(state.get("inflight"), Mapping):
            reasons.append(MANUAL_REVIEW_INFLIGHT_REASON)
        try:
            if int(state.get("cooldown_remaining_ms") or 0) > 0:
                reasons.append(MANUAL_REVIEW_COOLDOWN_REASON)
        except (TypeError, ValueError):
            pass
        if self._budget_exhausted(state.get("daily_http_budget")):
            reasons.append(MANUAL_REVIEW_BUDGET_EXHAUSTED_REASON)
        return {"enabled": not reasons, "reasons": sorted(set(reasons))}

    def _budget_exhausted(self, budget_state: Any) -> bool:
        if not isinstance(budget_state, Mapping):
            return False
        try:
            used = int(budget_state.get("http_calls_used") or 0)
            limit = int(budget_state.get("http_calls_limit", self.config.daily_http_limit))
        except (TypeError, ValueError):
            return False
        return limit >= 0 and used >= limit

    def _merge_review_availability(
        self,
        review_gate: Mapping[str, Any] | None,
        availability: Mapping[str, Any],
    ) -> dict[str, Any]:
        gate = dict(review_gate or {})
        reasons = list(gate.get("reasons") or [])
        reasons.extend(availability.get("reasons") or [])
        merged_reasons = sorted(set(reasons))
        gate["reasons"] = merged_reasons
        gate["enabled"] = bool(gate.get("enabled")) and not (availability.get("reasons") or [])
        return gate

    def _observation_review_gate(
        self,
        item: Mapping[str, Any],
        now_ms: int,
        *,
        current_gate: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        reasons: list[str] = []
        if not self.config.server_token or not self.config.api_key or not self._shared_budget_ready():
            reasons.append("manual_review_service_not_configured")
        snapshot = item.get("snapshot") if isinstance(item.get("snapshot"), Mapping) else None
        if not isinstance(snapshot, Mapping):
            reasons.append("snapshot_missing")
            return {"enabled": False, "reasons": sorted(set(reasons))}
        quoted_at = (snapshot.get("market") or {}).get("valuation_ts_ms")
        if not isinstance(quoted_at, int):
            reasons.append("snapshot_time_missing")
        if isinstance(current_gate, Mapping):
            current_hash = current_gate.get("fmz_source_hash")
            item_hash = (item.get("space_gate") or {}).get("fmz_source_hash")
            if current_hash and item_hash and current_hash != item_hash:
                reasons.append("candidate_gate_version_changed_during_refresh")
        if self.config.wpem_enabled and snapshot.get("snapshot_id") not in self._wpem_packages:
            reasons.append("wpem_evidence_unavailable")
        return {"enabled": not reasons, "reasons": sorted(set(reasons))}

    @staticmethod
    def _attach_decision_reduction(view: dict[str, Any]) -> dict[str, Any]:
        """Read-time only (after the review gate is current); never stored with a point."""
        for item in view.get("candidates") or []:
            try:
                item["decision_reduction"] = decision_reduction.reduce(item)
            except Exception as exc:
                item["decision_reduction"] = {"schema": decision_reduction.SCHEMA, "error": type(exc).__name__}
            if isinstance(item.get("snapshot"), Mapping):
                # a pure function of the frozen snapshot, so any recorded snapshot can be re-read later
                try:
                    item["spatial_position"] = spatial_position.assess(item["snapshot"])
                except Exception as exc:
                    item["spatial_position"] = {"schema": spatial_position.SCHEMA, "error": type(exc).__name__}
        return view

    def _apply_current_review_availability(self, view: dict[str, Any], now_ms: int) -> dict[str, Any]:
        state = view.get("manual_review_state") if isinstance(view.get("manual_review_state"), Mapping) else None
        if state is None:
            state = self.manual_review_state(now_ms)
            view["manual_review_state"] = state
        availability = self.review_availability(now_ms, manual_review_state=state)
        view["manual_review_availability"] = availability
        current_gate = view.get("space_gate") if isinstance(view.get("space_gate"), Mapping) else None
        accepted_history = self._manual_review_receipt_history()
        for item in view.get("candidates") or []:
            snapshot = item.get("snapshot") if isinstance(item.get("snapshot"), Mapping) else None
            package = (self._display_wpem_package(snapshot.get("snapshot_id"), state, accepted_history, item.get("review"))
                       if self.config.wpem_enabled and isinstance(snapshot, Mapping) else None)
            item["review_display"] = review_display_for_candidate(
                item,
                state,
                wpem_package=package,
                model=self.config.model,
                now_ms=now_ms,
                accepted_history=accepted_history,
            )
            item["observation_review"] = self._merge_review_availability(
                self._observation_review_gate(item, now_ms, current_gate=current_gate),
                availability,
            )
            item["review_gate"] = self._merge_review_availability(item.get("review_gate"), availability)
        return view

    def _shared_budget_ready(self) -> bool:
        """A configured path alone must never become a new, isolated quota."""
        if self.budget is None or self.config.shared_usage_ledger is None:
            return False
        path = self.config.shared_usage_ledger
        if not path.is_file():
            return False
        try:
            value = json.loads(path.read_text(encoding="utf-8-sig"))
            return (isinstance(value, dict)
                    and isinstance(value.get("date_bjt"), str)
                    and isinstance(value.get("http_calls_used"), int)
                    and value["http_calls_used"] >= 0)
        except (OSError, UnicodeError, json.JSONDecodeError):
            return False

    def _authorized(self, authorization: str | None) -> bool:
        if not self.config.server_token:
            return False
        prefix = "Bearer "
        return (isinstance(authorization, str) and authorization.startswith(prefix)
                and hmac.compare_digest(authorization[len(prefix):], self.config.server_token))

    def review_candidate(
        self,
        candidate_id: str,
        idempotency_key: str,
        *,
        authorization: str | None,
        purpose: str | None = REVIEW_PURPOSE,
        locked_episode_id: str | None = None,
        snapshot_id: str | None = None,
        _scheduled: bool = False,
    ) -> dict[str, Any]:
        # _scheduled is set only by this process's own scheduler, never from HTTP.
        if _scheduled and self.config.shadow_experiment:
            raise WorkbenchError(409, "legacy_schedule_disabled", "formal shadow experiment uses AI Player v1")
        if not _scheduled and not self._authorized(authorization):
            raise WorkbenchError(401, "unauthorized", "valid Authorization: Bearer token is required")
        if not candidate_id or not idempotency_key:
            raise WorkbenchError(400, "bad_request", "candidate_id and idempotency_key are required")
        purpose = _normalize_review_purpose(purpose)
        request_binding = ({"locked_episode_id": locked_episode_id, "requested_snapshot_id": snapshot_id}
                           if locked_episode_id else {})
        now = self.clock_ms()
        existing = self._idempotency_result(idempotency_key, candidate_id=candidate_id, purpose=purpose)
        if existing is not None:
            if any(existing.get(key) != value for key, value in request_binding.items()):
                raise WorkbenchError(409, "idempotency_key_conflict", "review request belongs to a different locked input")
            return existing
        # A manual lock refreshes only the chosen existing contract. Discovery
        # remains the collector's responsibility and cannot silently replace it.
        with self._refresh_lock:
            with self._view_lock:
                cached = deepcopy(self._current_view)
            previous = next((entry for entry in (cached or {}).get("candidates", [])
                             if (entry.get("snapshot") or {}).get("candidate_id") == candidate_id), None)
            discovered = (cached or {}).get("discovery") or {}
            btc_projection = (cached or {}).get("btc_map_projection") if isinstance(cached, Mapping) else None
            discovery_ts = discovered.get("captured_ts_ms")
            refetched_discovery, refetch_error = False, None
            if locked_episode_id:
                try:
                    locked = self.locked_candidates.detail(locked_episode_id)
                except locked_store.LockedCandidateError as exc:
                    raise WorkbenchError(409, exc.code, exc.code) from exc
                episode = locked["episode"]
                if (episode["candidate_id"] != candidate_id or episode["latest_snapshot_id"] != snapshot_id
                        or episode["status"] != "active"):
                    raise WorkbenchError(409, "locked_review_target_changed", "refresh the selected locked observation")
                previous = locked["latest"]["candidate"]
                discovered = self._locked_binding(episode["contract"])
                discovery_ts = now
            elif (_scheduled and previous
                  and not (isinstance(discovery_ts, int) and 0 <= now - discovery_ts <= discovery.DEFAULT_DELTA_MAX_AGE_MS)):
                # The view's discovery can already be a cache hit near its 5-minute TTL, and the
                # second side waits out the first side's LLM call (2026-10-14..19: 7 idle side
                # slots). A scheduled run fetches discovery again; the candidate_id check below
                # still rejects the run if the market moved to different legs.
                try:
                    discovered = self.discovery_capture(now_ms=now)
                    discovery_ts = discovered.get("captured_ts_ms")
                    refetched_discovery = True
                    # the capture is stamped when it finished, after `now` was read
                    now = self.clock_ms()
                except Exception as exc:
                    refetch_error = getattr(exc, "upstream", None) or _upstream_code(exc) or type(exc).__name__
            item = None
            if previous and isinstance(discovery_ts, int) and 0 <= now - discovery_ts <= discovery.DEFAULT_DELTA_MAX_AGE_MS:
                fact = self.latest_fact(now)
                gate = self.space_gate_view(fact, now)
                if not isinstance(btc_projection, Mapping):
                    btc_projection = self._build_btc_map_projection(
                        now,
                        fact,
                        collect_slow_sources=False,
                    )
                item = self._capture_candidate(previous["side"], discovered, fact, gate, now,
                                               btc_map_projection=btc_projection, tracking=bool(locked_episode_id))
                if (item.get("snapshot") or {}).get("candidate_id") != candidate_id:
                    item = None
                if item:
                    cached = cached or {"candidates": []}
                    if locked_episode_id:
                        local_view = self._wpem_view_for_candidate(cached, item)
                        local_view["space_gate"] = gate
                        self._attach_wpem(local_view, self.clock_ms(), prune=False)
                        self._remember_lockable(local_view, self.clock_ms())
                        item = self._candidate_from_view(local_view, item)
                        point = self._lockable_points.get(item["snapshot"]["snapshot_id"])
                        if point is None:
                            raise WorkbenchError(409, "locked_packet_unavailable", "current locked input did not validate")
                        point = self._with_expiry_levels(point)
                        appended = self.locked_candidates.append(locked_episode_id, point, now_ms=self.clock_ms())
                        if appended["latest_snapshot_id"] != item["snapshot"]["snapshot_id"]:
                            raise WorkbenchError(409, "locked_sampling_paused", "current locked input was not retained")
                    else:
                        cached["candidates"] = [item if entry.get("side") == item["side"] else entry
                                                 for entry in cached["candidates"]]
                        if refetched_discovery:
                            synced_disc = deepcopy(discovered)
                            item_disc = item.get("discovery") if isinstance(item, Mapping) else None
                            if (
                                isinstance(synced_disc, dict)
                                and isinstance(synced_disc.get("candidates"), dict)
                                and isinstance(item_disc, Mapping)
                                and isinstance(item_disc.get("width_policy"), Mapping)
                                and item_disc["width_policy"].get("fallback_applied")
                            ):
                                synced_disc["candidates"][item["side"]] = deepcopy(dict(item_disc))
                            cached["discovery"] = synced_disc
                    cached.update({"updated_at_ms": self.clock_ms(), "market_context": fact,
                                   "space_gate": gate, "btc_map_projection": deepcopy(btc_projection),
                                   "btc_map": deepcopy((btc_projection or {}).get("btc_map")),
                                   "data_health": self._data_health(self.clock_ms(), btc_projection)})
                    if not locked_episode_id:
                        with self._view_lock:
                            self._current_view = deepcopy(cached)
                        self.invalidate_view_body()
                    self._store_btc_map_state((btc_projection or {}).get("btc_map"))
        if item is None:
            result = {"schema": SCHEMA, "status": "rejected", **request_binding,
                      "reason": "locked_quote_unavailable" if locked_episode_id else "candidate_not_current",
                      "candidate_id": candidate_id, "idempotency_key": idempotency_key,
                      "purpose": purpose,
                      "llm_call_count": 0}
            if refetch_error:
                result["discovery_refetch_error"] = str(refetch_error)[:80]
            self._store_idempotency(idempotency_key, result, candidate_id=candidate_id, purpose=purpose)
            return result
        now = self.clock_ms()
        if purpose == OBSERVATION_PURPOSE and self.config.wpem_enabled and not locked_episode_id:
            local_view = self._wpem_view_for_candidate(cached, item)
            self._attach_wpem(local_view, now)
            item = self._candidate_from_view(local_view, item)
        if not locked_episode_id:
            self._remember_lockable({"candidates": [item], "space_gate": (cached or {}).get("space_gate")}, now)
        current_gate = (cached or {}).get("space_gate") if isinstance(cached, Mapping) else None
        base_gate = (self._observation_review_gate(item, now, current_gate=current_gate)
                     if purpose == OBSERVATION_PURPOSE else item.get("review_gate") or {})
        availability = self.review_availability(now)
        gate = self._merge_review_availability(base_gate, availability)
        availability_reasons = set(availability.get("reasons") or [])
        atomic_reason_active = bool(availability_reasons.intersection(_POST_ATOMIC_REASONS))
        budget_exhausted = MANUAL_REVIEW_BUDGET_EXHAUSTED_REASON in availability_reasons
        if (not base_gate.get("enabled")) or (budget_exhausted and not atomic_reason_active):
            result = {"schema": SCHEMA, "status": "rejected",
                      **request_binding,
                      "reason": "observation_review_unavailable" if purpose == OBSERVATION_PURPOSE else "review_gate_disabled",
                      "candidate_id": candidate_id, "snapshot_id": item["snapshot"]["snapshot_id"],
                      "side": item.get("side"),
                      "purpose": purpose,
                      ("observation_review" if purpose == OBSERVATION_PURPOSE else "review_gate"): deepcopy(gate),
                      "idempotency_key": idempotency_key,
                      "llm_call_count": 0}
            self._store_idempotency(idempotency_key, result, candidate_id=candidate_id, purpose=purpose)
            return result
        if not self.config.api_key or not self._shared_budget_ready():
            raise WorkbenchError(503, "llm_not_configured",
                                 "LLM key and existing shared usage ledger are required")
        snapshot = item["snapshot"]
        wpem_evidence = self._wpem_packages.get(snapshot["snapshot_id"])
        if self.config.wpem_enabled and wpem_evidence is None:
            local_view = self._wpem_view_for_candidate(cached, item)
            self._attach_wpem(local_view, now)
            item = self._candidate_from_view(local_view, item)
            snapshot = item["snapshot"]
            wpem_evidence = self._wpem_packages.get(snapshot["snapshot_id"])
            if wpem_evidence is None:
                raise WorkbenchError(409, "wpem_evidence_unavailable", "current evidence did not replay")
        self.ledger.record_snapshot(snapshot, now_ms=now)
        research_only = purpose == OBSERVATION_PURPOSE
        self._begin_review(candidate_id, snapshot["snapshot_id"], item.get("side"), idempotency_key, now, purpose=purpose,
                           ignore_cooldown=_scheduled)
        try:
            result = review_core.run_review(
                snapshot,
                self.ledger,
                self.config.review_state_dir,
                api_key=self.config.api_key,
                model=self.config.model,
                budget=self.budget,
                transport=self.llm_transport,
                timeout=self.config.review_timeout_s,
                endpoint=self.config.endpoint,
                wpem_evidence=wpem_evidence,
                research_only=research_only,
            )
            if research_only:
                result = deepcopy(dict(result))
                result["production_attach_allowed"] = False
                result["execution_allowed"] = False
            wrapped = {"schema": SCHEMA, "status": result.get("status") or "review_failed", "candidate_id": candidate_id,
                       **request_binding,
                       "side": item.get("side"),
                       "purpose": purpose,
                       "snapshot_id": snapshot["snapshot_id"], "idempotency_key": idempotency_key,
                       "review": result, "llm_call_count": result.get("http_calls", 0)}
            if research_only:
                wrapped["production_attach_allowed"] = False
                wrapped["execution_allowed"] = False
            self._finish_review(idempotency_key, wrapped, self.clock_ms())
            return _review_receipt_for_display(wrapped)
        except WorkbenchError as exc:
            wrapped = {"schema": SCHEMA, "status": "ERROR", "candidate_id": candidate_id,
                       **request_binding,
                       "side": item.get("side"),
                       "purpose": purpose,
                       "idempotency_key": idempotency_key, "error": exc.as_payload(),
                       "llm_call_count": 0}
            self._finish_review(idempotency_key, wrapped, self.clock_ms())
            raise
        except Exception as exc:
            wrapped = {"schema": SCHEMA, "status": "ERROR", "candidate_id": candidate_id,
                       **request_binding,
                       "side": item.get("side"),
                       "purpose": purpose,
                       "idempotency_key": idempotency_key,
                       "error": {"code": "review_failed", "message": str(exc)[:240],
                                 "error_type": type(exc).__name__},
                       "llm_call_count": 0}
            self._finish_review(idempotency_key, wrapped, self.clock_ms())
            return wrapped

    def _idempotency_result(
        self,
        key: str,
        *,
        candidate_id: str | None = None,
        purpose: str | None = None,
    ) -> dict[str, Any] | None:
        state = self._load_state()
        review = state.get("manual_review") if isinstance(state.get("manual_review"), Mapping) else {}
        entry = (review.get("idempotency") or {}).get(key)
        if not isinstance(entry, Mapping) or not isinstance(entry.get("result"), Mapping):
            return None
        result = _review_receipt_for_display(entry.get("result"))
        if candidate_id is not None or purpose is not None:
            stored_candidate = str(result.get("candidate_id") or entry.get("candidate_id") or "")
            stored_purpose = str(result.get("purpose") or entry.get("purpose") or REVIEW_PURPOSE)
            expected_purpose = _normalize_review_purpose(purpose)
            if ((candidate_id is not None and stored_candidate and stored_candidate != candidate_id)
                    or stored_purpose != expected_purpose):
                raise WorkbenchError(409, "idempotency_key_conflict",
                                     "idempotency key was already used for a different candidate or purpose",
                                     detail={"existing_candidate_id": stored_candidate or None,
                                             "existing_purpose": stored_purpose,
                                             "candidate_id": candidate_id,
                                             "purpose": expected_purpose})
        return result

    def _store_idempotency(
        self,
        key: str,
        result: Mapping[str, Any],
        *,
        candidate_id: str | None = None,
        purpose: str | None = None,
    ) -> None:
        def update(state: dict[str, Any]) -> None:
            review = state.setdefault("manual_review", {})
            idem = review.setdefault("idempotency", {})
            idem[key] = {"status": "settled", "result": _slim_receipt(result),
                         "candidate_id": candidate_id or result.get("candidate_id"),
                         "purpose": purpose or result.get("purpose") or REVIEW_PURPOSE,
                         "updated_at_ms": self.clock_ms()}
            _compact_review_history(review)
            if len(idem) > 200:
                for old_key in sorted(idem, key=lambda k: int((idem[k] or {}).get("updated_at_ms") or 0))[:-200]:
                    idem.pop(old_key, None)

        self._locked_state_update(update)

    def _begin_review(self, candidate_id: str, snapshot_id: str, side: str | None,
                      key: str, now_ms: int, *, purpose: str = REVIEW_PURPOSE, ignore_cooldown: bool = False) -> None:
        def update(state: dict[str, Any]) -> None:
            review = state.setdefault("manual_review", {})
            idem = review.setdefault("idempotency", {})
            if key in idem and isinstance(idem[key].get("result"), Mapping):
                raise WorkbenchError(409, "idempotency_race", "idempotency key already settled")
            inflight = review.get("inflight")
            if isinstance(inflight, Mapping):
                raise WorkbenchError(409, "review_inflight", "another manual review is already running")
            last_started = int(review.get("last_started_ts_ms") or 0)
            if not ignore_cooldown and last_started and now_ms - last_started < self.config.review_cooldown_ms:
                raise WorkbenchError(429, "review_cooldown", "manual review cooldown is still active",
                                     detail={"cooldown_until_ms": last_started + self.config.review_cooldown_ms})
            review["inflight"] = {"candidate_id": candidate_id, "snapshot_id": snapshot_id,
                                  "side": side, "idempotency_key": key,
                                  "purpose": purpose,
                                  "started_ts_ms": now_ms}
            review["last_started_ts_ms"] = now_ms
            idem[key] = {"status": "inflight", "candidate_id": candidate_id,
                         "purpose": purpose, "updated_at_ms": now_ms}

        self._locked_state_update(update)

    def _finish_review(self, key: str, result: Mapping[str, Any], now_ms: int) -> None:
        def update(state: dict[str, Any]) -> None:
            review = state.setdefault("manual_review", {})
            review["inflight"] = None
            review["last_completed_ts_ms"] = now_ms
            review["last_result"] = _slim_receipt(result)
            review.setdefault("idempotency", {})[key] = {
                "status": "settled",
                "result": _slim_receipt(result),
                "candidate_id": result.get("candidate_id"),
                "purpose": result.get("purpose") or REVIEW_PURPOSE,
                "updated_at_ms": now_ms,
            }
            _compact_review_history(review)

        self._locked_state_update(update)

    # ── scheduled reviews ─────────────────────────────
    _SCHEDULE_TRANSIENT = {"cached_quote_not_current", "candidate_gate_version_changed_during_refresh"}

    def _scheduled_slot(self, now_ms: int) -> str | None:
        """The UTC slot ('YYYY-MM-DDTHH') whose window contains now, if any."""
        if self.config.shadow_experiment:
            return None
        from datetime import datetime, timezone
        moment = datetime.fromtimestamp(now_ms / 1000, timezone.utc)
        for hour in self.config.scheduled_review_hours_utc:
            start = moment.replace(hour=int(hour) % 24, minute=0, second=0, microsecond=0)
            if 0 <= now_ms - int(start.timestamp() * 1000) < self.config.scheduled_review_window_ms:
                return start.strftime("%Y-%m-%dT%H")
        return None

    def scheduled_review_status(self, now_ms: int | None = None) -> dict[str, Any]:
        from datetime import datetime, timedelta, timezone
        now = self.clock_ms() if now_ms is None else int(now_ms)
        hours = [] if self.config.shadow_experiment else sorted({int(h) % 24 for h in self.config.scheduled_review_hours_utc})
        moment = datetime.fromtimestamp(now / 1000, timezone.utc)
        upcoming = []
        for day in (0, 1):
            for hour in hours:
                start = (moment + timedelta(days=day)).replace(hour=hour, minute=0, second=0, microsecond=0)
                if int(start.timestamp() * 1000) > now:
                    upcoming.append(int(start.timestamp() * 1000))
        slots = (self._read_state_cached().get("scheduled_review") or {}).get("slots") or {}
        last_key = max(slots) if slots else None
        return {"hours_utc": hours, "window_ms": self.config.scheduled_review_window_ms,
                "paused_for_shadow_experiment": self.config.shadow_experiment,
                "next_due_ms": min(upcoming) if upcoming else None,
                "last_slot": last_key, "last": slots.get(last_key) if last_key else None}

    def _reconcile_scheduled_reviews(self) -> None:
        """On process start a slot still 'running' was cut off by the restart: say so (the
        claim retries it once if its window is still open) instead of showing it forever."""
        slots = (self._read_state_cached().get("scheduled_review") or {}).get("slots") or {}
        if not any(isinstance(v, Mapping) and v.get("status") == "running" for v in slots.values()):
            return

        def update(state: dict[str, Any]) -> None:
            for entry in ((state.get("scheduled_review") or {}).get("slots") or {}).values():
                if isinstance(entry, dict) and entry.get("status") == "running":
                    entry.update(status="interrupted", interrupted_at_ms=self.clock_ms())

        self._locked_state_update(update)

    def _maybe_scheduled_review(self, now_ms: int, *, wait: bool = False) -> str | None:
        """Claim the current slot once (persisted, so restarts do not repeat it) and review both sides."""
        if not self.config.scheduled_review_hours_utc:
            return None
        slot = self._scheduled_slot(now_ms)
        if slot is None:
            return None

        def claim(state: dict[str, Any]) -> bool:
            sched = state.setdefault("scheduled_review", {})
            slots = sched.setdefault("slots", {})
            prior = slots.get(slot)
            if prior is not None and not (isinstance(prior, Mapping) and prior.get("status") in {"interrupted", "incomplete"}
                                          and int(prior.get("retries") or 0) < 1):
                return False
            retries = int(prior.get("retries") or 0) + 1 if isinstance(prior, Mapping) else 0
            slots[slot] = {"started_at_ms": now_ms, "status": "running", "sides": {},
                           **({"retries": retries, "interrupted_at_ms": prior.get("interrupted_at_ms")} if retries else {})}
            for old in sorted(slots)[:-28]:
                slots.pop(old, None)
            return True

        if not self._locked_state_update(claim):
            return None
        worker = threading.Thread(target=self._run_scheduled_review, args=(slot,), name="astra-scheduled-review", daemon=True)
        worker.start()
        if wait:
            worker.join()
        return slot

    _SCHEDULE_RETRYABLE = re.compile(r"snapshot_missing|quote|book|skew|depth|stale|unavailable|busy|timeout|discovery")

    def _run_scheduled_review(self, slot: str) -> None:
        with self._view_lock:
            items = [dict(item) for item in (self._current_view or {}).get("candidates") or []]
        entry_now = ((self._read_state_cached().get("scheduled_review") or {}).get("slots") or {}).get(slot) or {}
        attempt = int(entry_now.get("retries") or 0) if isinstance(entry_now, Mapping) else 0
        outcomes: dict[str, Any] = {}
        for item in items:
            snapshot = item.get("snapshot") if isinstance(item.get("snapshot"), Mapping) else None
            side = item.get("side")
            if snapshot is None:
                outcomes[side] = {"status": "skipped", "reason": "snapshot_missing"}
                continue
            reasons = set((item.get("review_gate") or {}).get("reasons") or [])
            purpose = REVIEW_PURPOSE if reasons <= self._SCHEDULE_TRANSIENT else OBSERVATION_PURPOSE
            # a retry must not replay the first attempt's stored (interrupted) result
            key = f"sched-{slot.replace(':', '')}-{side}" + (f"-r{attempt}" if attempt else "")
            try:
                result = self.review_candidate(snapshot["candidate_id"], key, authorization=None,
                                               purpose=purpose, _scheduled=True)
                outcomes[side] = {"status": result.get("status"), "purpose": purpose, "reason": result.get("reason"),
                                  "snapshot_id": result.get("snapshot_id"), "idempotency_key": key,
                                  "llm_call_count": result.get("llm_call_count")}
                self.record_action("scheduled_review", result, request={"candidate_id": snapshot["candidate_id"],
                                   "purpose": purpose, "idempotency_key": key})
            except WorkbenchError as exc:
                outcomes[side] = {"status": "error", "purpose": purpose, "reason": exc.code, "idempotency_key": key}
                self.record_action("scheduled_review_rejected", None, request={"candidate_id": snapshot["candidate_id"],
                                   "purpose": purpose, "idempotency_key": key}, error_code=exc.code)
            except Exception as exc:  # the scheduler must never take the workbench down
                outcomes[side] = {"status": "error", "purpose": purpose, "reason": type(exc).__name__, "idempotency_key": key}

        transient = bool(outcomes) and all(
            o.get("status") in {"skipped", "error", "rejected"}
            and self._SCHEDULE_RETRYABLE.search(str(o.get("reason") or "")) for o in outcomes.values())

        def finish(state: dict[str, Any]) -> None:
            entry = state.setdefault("scheduled_review", {}).setdefault("slots", {}).setdefault(slot, {})
            entry.update(status="incomplete" if transient else "done", finished_at_ms=self.clock_ms(), sides=outcomes)

        self._locked_state_update(finish)
        # a review builds large transient objects (packets, prompts, annexes): return them now
        _release_memory()

    def start_background(self) -> None:
        if self._background_thread and self._background_thread.is_alive():
            return
        self._background_stop.clear()

        def run() -> None:
            try:
                self.ledger.warm_index()
            except Exception:
                pass
            while not self._background_stop.is_set():
                try:
                    self.refresh()
                    self._maybe_scheduled_review(self.clock_ms())
                except Exception as exc:
                    with self._view_lock:
                        self._last_refresh_error = {"failed_at_ms": self.clock_ms(),
                                                    "error_type": type(exc).__name__}
                    self._decision_path_housekeeping(self.clock_ms())  # never raises
                try:
                    level = self.memory_guard().get("level")
                except Exception:
                    level = None
                self._hard_passes = self._hard_passes + 1 if level == "hard" else 0
                # liveness, not success: a failing refresh still loops; a hung one stops pinging.
                # Memory that stays hard for HARD_PASSES_BEFORE_RESTART passes is treated as hung
                # too: the page would otherwise keep serving old bodies or 503 indefinitely.
                if self._hard_passes < HARD_PASSES_BEFORE_RESTART:
                    _sd_notify("WATCHDOG=1")
                if self._background_stop.wait(max(1.0, float(self.config.refresh_interval_s))):
                    break

        self._background_thread = threading.Thread(target=run, name="astra-workbench-v20", daemon=True)
        self._background_thread.start()

        def sample() -> None:
            try:
                self.normalize_locked_series_once()
            except Exception:
                pass
            interval_s = max(5.0, self.config.locked_sample_interval_ms / 1000)
            while not self._background_stop.is_set():
                started = time.monotonic()
                try:
                    self.sample_locked_once()
                except Exception as exc:
                    self._locked_refresh_error = "sampler_failed:" + type(exc).__name__
                # wake once per interval, measured from the start of the previous pass
                if self._background_stop.wait(max(1.0, interval_s - (time.monotonic() - started))):
                    break

        def cross() -> None:
            while not self._background_stop.is_set():
                try:
                    self.refresh_cross_asset()
                except Exception:  # a background card must never take the workbench down
                    pass
                if self._background_stop.wait(300):
                    break

        if self.config.cross_asset_enabled and not (self._cross_asset_thread and self._cross_asset_thread.is_alive()):
            self._cross_asset_thread = threading.Thread(target=cross, name="astra-cross-asset", daemon=True)
            self._cross_asset_thread.start()

        def walls() -> None:
            while not self._background_stop.is_set():
                try:
                    self.refresh_expiry_gamma()
                except Exception:  # a structure reading must never take the workbench down
                    pass
                if self._background_stop.wait(30):
                    break

        if self.config.expiry_gamma_enabled and not (self._expiry_gamma_thread and self._expiry_gamma_thread.is_alive()):
            self._expiry_gamma_thread = threading.Thread(target=walls, name="astra-expiry-gamma", daemon=True)
            self._expiry_gamma_thread.start()

        self._sampler_running = True
        if not (self._sampler_thread and self._sampler_thread.is_alive()):
            self._sampler_thread = threading.Thread(target=sample, name="astra-locked-sampler", daemon=True)
            self._sampler_thread.start()

    def stop_background(self) -> None:
        self._background_stop.set()
        for thread in (self._background_thread, self._sampler_thread, self._cross_asset_thread,
                       self._expiry_gamma_thread):
            if thread:
                thread.join(timeout=5)
        self._sampler_running = bool(self._sampler_thread and self._sampler_thread.is_alive())

    def _default_capital_policy_view(self) -> dict[str, Any]:
        return {
            "entry_armed": False,
            "entry_paused": True,
            "auth_epoch": 0,
            "budget_gate_enabled": False,
            "budget_cap_btc": None,
            "effective_budget_btc": None,
            "pnl_settled_btc": "0",
            "grant_baseline_pnl_btc": "0",
            "max_qty_btc": "0.1",
            "max_active_episodes": 1,
            "min_net_credit_per_btc": "0.0008",
            "max_zero_rec_ep_unit_btc": "0.0100",
            "updated_at_ms": 0,
            "last_reject_reason": None,
        }

    def _read_public_exec_status(self, now_ms: int | None = None) -> dict[str, Any]:
        """Read coordinator atomic public_status.json (without locked_unfilled_hands enrichment)."""
        now_ms = int(self.clock_ms()) if now_ms is None else int(now_ms)
        status_path = self.config.exec_status_path
        if status_path is None:
            out: dict[str, Any] = {
                "schema": "astra_exec_status@1.0.0",
                "contract_version": "live-exec-behavior@1.3.0",
                "cockpit_mode": "READ_ONLY",
                "mode": "SHADOW_ONLY",
                "writes_enabled": False,
                "writes_disabled_reason": None,
                "manual_takeover_required": False,
                "lifecycle_view": "IDLE",
                "generated_at_ms": now_ms,
                "facts_asof_ms": None,
                "stale_after_ms": self.config.exec_stale_after_ms,
                "stale": False,
                "status_age_ms": 0,
                "facts_age_ms": None,
                "health": "SHADOW_IDLE",
                "venue_connected": False,
                "last_error": None,
                "subaccount_id": "",
                "capital_policy": self._default_capital_policy_view(),
                "account": None,
                "active_episode": None,
                "history_episodes": [],
            }
        elif not status_path.is_file():
            out = {
                "schema": "astra_exec_status@1.0.0",
                "contract_version": "live-exec-behavior@1.3.0",
                "cockpit_mode": "READ_ONLY",
                "mode": "SHADOW_ONLY",
                "writes_enabled": False,
                "writes_disabled_reason": None,
                "manual_takeover_required": False,
                "lifecycle_view": "IDLE",
                "generated_at_ms": now_ms,
                "facts_asof_ms": None,
                "stale_after_ms": self.config.exec_stale_after_ms,
                "stale": True,
                "status_age_ms": None,
                "facts_age_ms": None,
                "health": "DISCONNECTED",
                "venue_connected": False,
                "last_error": "coordinator_status_missing",
                "subaccount_id": "",
                "capital_policy": self._default_capital_policy_view(),
                "account": None,
                "active_episode": None,
                "history_episodes": [],
            }
        else:
            try:
                st = status_path.stat()
                st_key: Any = (st.st_size, st.st_mtime_ns)
            except OSError:
                st_key = None
            data: dict[str, Any] | None = None
            if st_key is not None:
                with self._exec_file_cache_lock:
                    hit = self._exec_status_raw_cache
                    if hit is not None and hit[0] == st_key:
                        data = hit[1]
            try:
                if data is None:
                    loaded = json.loads(status_path.read_text(encoding="utf-8"))
                    if not isinstance(loaded, dict):
                        raise ValueError("status_not_dict")
                    data = loaded
                    if st_key is not None:
                        with self._exec_file_cache_lock:
                            self._exec_status_raw_cache = (st_key, data)
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                out = {
                    "schema": "astra_exec_status@1.0.0",
                    "contract_version": "live-exec-behavior@1.3.0",
                    "cockpit_mode": "READ_ONLY",
                    "mode": "SHADOW_ONLY",
                    "writes_enabled": False,
                    "writes_disabled_reason": None,
                    "manual_takeover_required": False,
                    "lifecycle_view": "IDLE",
                    "generated_at_ms": now_ms,
                    "facts_asof_ms": None,
                    "stale_after_ms": self.config.exec_stale_after_ms,
                    "stale": True,
                    "status_age_ms": None,
                    "facts_age_ms": None,
                    "health": "DISCONNECTED",
                    "venue_connected": False,
                    "last_error": f"status_unreadable:{type(exc).__name__}",
                    "subaccount_id": "",
                    "capital_policy": self._default_capital_policy_view(),
                    "account": None,
                    "active_episode": None,
                    "history_episodes": [],
                }
            else:
                fresh = exec_contracts.evaluate_exec_status_freshness(
                    data,
                    now_ms=now_ms,
                    default_stale_after_ms=self.config.exec_stale_after_ms,
                    require_active_facts=True,
                )
                status_age = fresh["age_ms"]
                facts_age = fresh["facts_age_ms"]
                is_stale = bool(fresh["stale"])
                out = deepcopy(data)
                out.pop("pending_approval_candidates", None)
                out.setdefault("cockpit_mode", "READ_ONLY")
                out.setdefault("lifecycle_view", (out.get("active_episode") or {}).get("phase") or "IDLE")
                out["status_age_ms"] = status_age
                out["facts_age_ms"] = facts_age
                out["stale"] = is_stale
                if is_stale and out.get("health") in {"OK", "SHADOW_IDLE", None}:
                    out["health"] = "STALE"

        active_ep = out.get("active_episode")
        if isinstance(active_ep, dict):
            ledger = active_ep.get("ledger")
            acct = ledger.get("accounting") if isinstance(ledger, dict) else None
            val = acct.get("valuation") if isinstance(acct, dict) else None
            if isinstance(val, dict):
                val["stale"] = bool(val.get("stale")) or bool(out.get("stale"))
        has_active = isinstance(active_ep, Mapping)
        raw_occ = out.get("slot_occupancy") if isinstance(out.get("slot_occupancy"), Mapping) else {}
        out["slot_occupancy"] = {
            "active_count": int(raw_occ.get("active_count")) if isinstance(raw_occ.get("active_count"), int) else (1 if has_active else 0),
            "max_active": int(raw_occ.get("max_active")) if isinstance(raw_occ.get("max_active"), int) else 1,
            "occupied": bool(raw_occ.get("occupied")) if "occupied" in raw_occ else has_active,
        }
        return out

    def _read_all_hand_admission_rejects(self, exec_status: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        """Read authoritative hand admission rejects from 0o644 projection, falling back to public_status if absent/corrupt."""
        status_path = self.config.exec_status_path
        if status_path is not None:
            proj_path = status_path.parent / "hand_admission_rejects.json"
            try:
                st = proj_path.stat()
                key: Any = (st.st_size, st.st_mtime_ns)
            except OSError:
                key = None
            if key is not None:
                with self._exec_file_cache_lock:
                    hit = self._exec_rejects_cache
                    if hit is not None and hit[0] == key:
                        return {k: dict(v) for k, v in hit[1].items()}
                try:
                    doc = json.loads(proj_path.read_text(encoding="utf-8"))
                    if isinstance(doc, Mapping) and isinstance(doc.get("rejects"), Mapping):
                        parsed = {
                            str(k): dict(v)
                            for k, v in doc["rejects"].items()
                            if isinstance(k, str) and isinstance(v, Mapping)
                        }
                        with self._exec_file_cache_lock:
                            self._exec_rejects_cache = (key, {k: dict(v) for k, v in parsed.items()})
                        return parsed
                except (OSError, ValueError, json.JSONDecodeError):
                    pass
        inline = exec_status.get("hand_admission_rejects")
        if isinstance(inline, Mapping):
            return {str(k): dict(v) for k, v in inline.items() if isinstance(k, str) and isinstance(v, Mapping)}
        return {}

    def _locked_unfilled_hands(
        self,
        exec_status: Mapping[str, Any],
        all_live_by_hand: Mapping[Any, Mapping[str, Any]],
        mainnet_filled_by_hand: Mapping[Any, Mapping[str, Any]],
        now_ms: int,
    ) -> list[dict[str, Any]]:
        try:
            locked_list = self.locked_candidates.list()
        except Exception:
            return []
        cap_policy = exec_status.get("capital_policy") if isinstance(exec_status.get("capital_policy"), Mapping) else {}
        entry_armed = False if cap_policy.get("entry_paused") is True else cap_policy.get("entry_armed")
        writes_enabled = exec_status.get("writes_enabled")
        slot_occ = exec_status.get("slot_occupancy") if isinstance(exec_status.get("slot_occupancy"), Mapping) else {}
        active_ep = exec_status.get("active_episode") if isinstance(exec_status.get("active_episode"), Mapping) else None
        hand_rejects = self._read_all_hand_admission_rejects(exec_status)
        dossier_root = self.config.shadow_dossier_root

        out: list[dict[str, Any]] = []
        for ep in locked_list:
            if not isinstance(ep, Mapping):
                continue
            shadow = ep.get("ai_shadow") if isinstance(ep.get("ai_shadow"), Mapping) else None
            if not shadow or not shadow.get("hand_id"):
                continue
            did, hid = shadow.get("dossier_id"), shadow.get("hand_id")
            if (did and (did, hid) in mainnet_filled_by_hand) or (hid in mainnet_filled_by_hand):
                continue

            live_ep = (all_live_by_hand.get((did, hid)) if did else None) or all_live_by_hand.get(hid)
            contract = ep.get("contract") if isinstance(ep.get("contract"), Mapping) else {}
            expiry_ms = self._exec_int(contract.get("expiry_ms"))
            is_unexpired = ep.get("status") == "active" or (expiry_ms is not None and expiry_ms > now_ms)

            recent_live_0_fill = False
            if live_ep is not None:
                upd_ms = self._exec_int(live_ep.get("updated_at_ms"))
                recent_live_0_fill = (
                    live_ep.get("cashflow_settled") is not True
                    or (upd_ms is not None and now_ms - upd_ms <= 24 * 3_600_000)
                    or (expiry_ms is not None and expiry_ms > now_ms - 24 * 3_600_000)
                )
            if not (recent_live_0_fill or (live_ep is None and is_unexpired)):
                continue

            decided_at_ms = self._exec_int(shadow.get("decided_at_ms")) or (
                self._exec_int(live_ep.get("decided_at_ms")) if live_ep else None
            )
            archived_rej = None
            if dossier_root is not None and did:
                try:
                    hand_dir = player_tracking.hand_path(dossier_root, did, hid)
                    archived_rej = player_tracking._valid_admission_reject_archive(hand_dir)
                except Exception:
                    archived_rej = None
            proj_rej = hand_rejects.get(hid) if isinstance(hand_rejects.get(hid), Mapping) else None
            # Prefer a sealed TERMINAL dossier archive over mutable coordinator projections (matches audit_record).
            if isinstance(archived_rej, Mapping) and archived_rej.get("kind") == "TERMINAL":
                hand_rej = archived_rej
            else:
                hand_rej = proj_rej or archived_rej
            if live_ep is not None:
                if live_ep.get("cashflow_settled") is not True and active_ep and live_ep.get("exec_episode_id") == active_ep.get("episode_id"):
                    stage_label = "建仓尝试中 · 0 成交"
                    closure = active_ep.get("entry_closure_reason") or active_ep.get("entry_halt_reason")
                    reason_text = f"执行局 {live_ep.get('exec_episode_id')} 正在建仓（{closure or '暂未成交'}）。"
                else:
                    stage_label = "零成交中止"
                    closure = live_ep.get("entry_closure_reason") or live_ep.get("actual_exit_reason") or live_ep.get("terminal_outcome")
                    ed = live_ep.get("entry_diag") if isinstance(live_ep.get("entry_diag"), Mapping) else None
                    if ed and ed.get("market_value_btc") and ed.get("allowed_value_btc"):
                        dom_r = str(ed.get("dominant_reason") or "")
                        cmp_op = "<" if dom_r in {"ES_WAIT_BID_ABOVE_FLOOR", "EP_WAIT_EXCHANGE_MIN_BAND"} else ">"
                        px_lbl = "短腿买一" if dom_r == "ES_WAIT_BID_ABOVE_FLOOR" else ("限价" if dom_r == "EP_WAIT_EXCHANGE_MIN_BAND" else "现场卖一")
                        con_cn = "零回收成本上限" if ed.get("binding_constraint") == "zero_rec_ep_cap" else str(ed.get("binding_constraint") or "规则上限")
                        ord_cnt = int(ed.get("orders_submitted") or 0)
                        ord_txt = "未提交真实订单" if ord_cnt == 0 else f"已提交 {ord_cnt} 笔订单"
                        reason_text = (
                            f"主网零成交中止（{closure or 'ABORTED_ZERO_FILL'}）："
                            f"{px_lbl} {ed['market_value_btc']} {cmp_op} 允许上限 {ed['allowed_value_btc']} BTC"
                            f"（{con_cn}，{ord_txt}）。"
                        )
                    else:
                        reason_text = f"主网零成交中止（{closure or 'ABORTED_ZERO_FILL'}），未形成真实持仓。"
            elif hand_rej and hand_rej.get("kind") == "TERMINAL":
                stage_label = "执行准入未放行"
                rej_reason = str(hand_rej.get("reason") or "TERMINAL_REJECT")
                last_tr = hand_rej.get("last_transient_reason")
                if last_tr and last_tr != rej_reason:
                    reason_text = f"本手终止拒因：{rej_reason}（前序暂态拦截：{last_tr}）。"
                else:
                    reason_text = f"本手终止拒因：{rej_reason}。"
            elif slot_occ.get("occupied") and active_ep is not None:
                stage_label = "等待槽位 · 已有在途实盘局"
                reason_text = f"当前已有在途执行局 {active_ep.get('episode_id')}（{active_ep.get('phase') or 'ACTIVE'}），单槽位占用中。"
            elif writes_enabled is False:
                stage_label = "写入已停用"
                reason_text = f"执行器 writes_enabled=false（{exec_status.get('writes_disabled_reason') or '停写保护'}），不会新开仓。"
            elif entry_armed is False:
                stage_label = "新开仓已暂停"
                reason_text = "新开仓已暂停（entry_armed=false）：出现 Accept 也不会自动开仓。"
            elif hand_rej:
                stage_label = "执行准入未放行"
                rej_reason = str(hand_rej.get("reason") or "REJECTED")
                last_tr = hand_rej.get("last_transient_reason")
                if last_tr and last_tr != rej_reason:
                    reason_text = f"本手拦截原因：{rej_reason}（前序暂态拦截：{last_tr}）。"
                else:
                    reason_text = f"本手拦截原因：{rej_reason}。"
            elif decided_at_ms is not None and now_ms - decided_at_ms > 180_000:
                stage_label = "已过 180 秒接单窗（未记录逐手拒因）"
                reason_text = "距 AI 牌手 Accept（decided_at_ms）已超过 P5 180 秒接单有效期，且未保留逐手准入拦截记录。"
            else:
                stage_label = "等待执行器接单"
                reason_text = "处于 P5 180 秒接单窗口内，等待执行器检查资金门并尝试建仓。"

            item_out = {
                "dossier_id": did,
                "hand_id": hid,
                "tracker_episode_id": ep.get("episode_id"),
                "exec_episode_id": live_ep.get("exec_episode_id") if live_ep else None,
                "side": contract.get("side"),
                "short_instrument": contract.get("short_instrument"),
                "long_instrument": contract.get("long_instrument"),
                "short_strike_usd": contract.get("short_strike_usd"),
                "long_strike_usd": contract.get("long_strike_usd"),
                "expiry_ms": expiry_ms,
                "locked_at_ms": ep.get("created_at_ms"),
                "decided_at_ms": decided_at_ms,
                "stage_label": stage_label,
                "reason_text": reason_text,
            }
            if live_ep and isinstance(live_ep.get("entry_diag"), Mapping):
                item_out["entry_diag"] = dict(live_ep["entry_diag"])
            if hand_rej is not None:
                item_out["admission_reject"] = dict(hand_rej)
            out.append(item_out)
        out.sort(key=lambda item: (item.get("locked_at_ms") or item.get("decided_at_ms") or 0), reverse=True)
        return out

    def execution_live_status(self) -> dict[str, Any]:
        """Read coordinator atomic public_status.json (read-only cockpit) and enforce server-side staleness."""
        now_ms = int(self.clock_ms())
        out = self._read_public_exec_status(now_ms=now_ms)
        try:
            _, by_hand_id, _, by_exec_id, _, all_live_by_hand = self._live_execution_index(out)
            if isinstance(out.get("history_episodes"), list):
                for hist_ep in out["history_episodes"]:
                    if isinstance(hist_ep, dict) and hist_ep.get("episode_id") in by_exec_id:
                        enriched = by_exec_id[str(hist_ep["episode_id"])]
                        if not isinstance(hist_ep.get("entry_diag"), Mapping) and isinstance(enriched.get("entry_diag"), Mapping):
                            hist_ep["entry_diag"] = deepcopy(dict(enriched["entry_diag"]))
                        if hist_ep.get("orders_submitted") is None and enriched.get("orders_submitted") is not None:
                            hist_ep["orders_submitted"] = enriched["orders_submitted"]
                        if hist_ep.get("has_real_order") is None and enriched.get("has_real_order") is not None:
                            hist_ep["has_real_order"] = enriched["has_real_order"]
            out["locked_unfilled_hands"] = self._locked_unfilled_hands(out, all_live_by_hand, by_hand_id, now_ms)
        except Exception:
            out["locked_unfilled_hands"] = []
        act_ep = out.get("active_episode") if isinstance(out.get("active_episode"), Mapping) else {}
        act_val = ((act_ep.get("ledger") or {}).get("valuation") if isinstance(act_ep.get("ledger"), Mapping) else {})
        out["usdt_conversion"] = self._resolve_usdt_conversion_rate(
            out,
            val=act_val if isinstance(act_val, Mapping) else None,
            fallback_spot=self._exec_float(act_ep.get("entry_spot_usd")),
        )
        out["ai_hold_review_retired"] = True
        return out


def _process_rss_bytes() -> int | None:
    """Resident set size of this process (Linux /proc); None elsewhere."""
    try:
        with open("/proc/self/statm", "rb") as handle:
            pages = int(handle.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError, AttributeError):
        return None


class WorkbenchHTTPServer(ThreadingHTTPServer):
    """At most MAX_ACTIVE_REQUESTS handlers at once; the rest get an immediate 503 instead of
    queueing threads behind a stuck one. Clients that hang up are not logged as errors."""

    daemon_threads = True
    request_queue_size = 64

    def __init__(self, *args: Any, max_active: int = MAX_ACTIVE_REQUESTS, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._active = threading.BoundedSemaphore(max_active)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._active.acquire(blocking=False):
            body = json.dumps({"code": "server_busy", "message": "工作台繁忙，稍后自动重试"}).encode("ascii") + b"\n"
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json; charset=utf-8\r\n"
                                b"Retry-After: 5\r\nCache-Control: no-store\r\nConnection: close\r\n"
                                b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._active.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._active.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        import sys  # noqa: PLC0415
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def _sd_notify(message: str) -> bool:
    """systemd notify protocol without the systemd package; a no-op outside systemd."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return False
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(message.encode("ascii"))
        return True
    except OSError:
        return False


# _entry_warnings_for computes the distance itself (no readings block on the item)
OWN_DISTANCE: Any = object()


def _readings_dim(item: Mapping[str, Any]) -> Any:
    """The candidate readings' short-leg distance in expected moves (None when they could not
    compute it), or OWN_DISTANCE when the item has no usable readings block."""
    readings = item.get("readings")
    move = readings.get("expected_move") if isinstance(readings, Mapping) and not readings.get("error_type") else None
    if not isinstance(move, Mapping):
        return OWN_DISTANCE
    value = move.get("distance_in_moves")
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _warning_context(row: Mapping[str, Any], spot: Any, hours: float, realized: Mapping[str, Any] | None) -> dict[str, Any]:
    """What the premium-thickening kind is read against (entry_warnings@0.3, docs/opus/27 §3A): the
    realized vol of the ledger's own source, and this expiry's pin and walls against the spot."""
    # stale walls (expiry_gamma STALE_MS) describe an old book: no level is read from them
    walls = row.get("walls") if isinstance(row.get("walls"), Mapping) and not row.get("stale") else {}
    levels = [{"kind": k, "strike": walls[k]} for k in ("pin", "gamma_call", "gamma_put", "oi_call", "oi_put")
              if isinstance(walls.get(k), (int, float)) and not isinstance(walls.get(k), bool)]
    rv = (realized or {}).get("rv_24h_pct") if isinstance(realized, Mapping) else None
    return {"rv_24h_pct": rv, "spot_usd": spot, "expected_move_usd": row.get("expected_move_usd"),
            "hours_left": hours, "levels": levels}


def _entry_warnings_for(item: Mapping[str, Any], now_ms: int, gex: Mapping[str, Any], by_expiry: Mapping[str, Any],
                        others: Mapping[Any, Any], history: list[dict[str, Any]] | None,
                        distance_in_moves: Any = OWN_DISTANCE,
                        realized: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """The entry warnings (vetoes) and the busy-window note for one candidate, on the ledger's definitions.
    The note records `distance_in_moves` (the candidate readings' number, None included, so the note
    and the card agree); without it, its own computation from this expiry's Deribit ATM IV."""
    snapshot = item.get("snapshot") or {}
    contract = snapshot.get("contract") or {}
    side, expiry = contract.get("side"), contract.get("expiry_ms")
    if side not in {"put", "call"} or not isinstance(expiry, int):
        return None
    marks = item.get("market_marks") or {}
    label = case_file_core.expiry_label(expiry)
    row = next((r for r in by_expiry.values() if isinstance(r, Mapping) and r.get("expiry_ms") == expiry), {})
    spot = (snapshot.get("market") or {}).get("reference_price_usd")
    strike = contract.get("short_strike_usd")
    hours = (expiry - now_ms) / 3_600_000
    atm = row.get("atm_iv_pct")
    dim = None if distance_in_moves is OWN_DISTANCE else distance_in_moves
    if distance_in_moves is OWN_DISTANCE and all(isinstance(v, (int, float)) and v > 0 for v in (spot, strike, atm)) and hours > 0:
        cushion = (1.0 if side == "call" else -1.0) * (strike / spot - 1.0) * 100.0
        dim = cushion / (atm * math.sqrt(hours / 8760.0))
    # the other side counts only when it expires on the same day (its IV sits on the same smile)
    other = (others or {}).get("call" if side == "put" else "put")
    other = other if isinstance(other, Mapping) else {}
    ocontract = (other.get("snapshot") or {}).get("contract") or {}
    same_expiry = ocontract.get("expiry_ms") == expiry

    def key(c: Mapping[str, Any]) -> str | None:
        return f"{c['short_instrument']}|{c['long_instrument']}" if c.get("short_instrument") and c.get("long_instrument") else None

    out = entry_warnings.evaluate(
        side=side, now_ms=now_ms, contract_expiry_ms=expiry, contract_expiry_label=label,
        term_structure=gex.get("term_structure"), expiry_atm_iv=atm, short_iv=marks.get("short_mark_iv"),
        other_short_iv=(other.get("market_marks") or {}).get("short_mark_iv") if same_expiry else None,
        distance_in_moves=dim, history=history if history is not None else [],
        clock_reading=session_clock.reading(now_ms, expiry),
        contract_key=key(contract), other_contract_key=key(ocontract) if same_expiry else None,
        context=_warning_context(row, spot, hours, realized))
    out["history_available"] = history is not None
    return out


def _market_marks(payload: Mapping[str, Any]) -> dict[str, Any]:
    market = payload.get("market") if isinstance(payload.get("market"), Mapping) else {}
    out: dict[str, Any] = {"source": "deribit_public_order_book.mark_price"}
    times = []
    for leg in ("short", "long"):
        book = market.get(leg + "_book") if isinstance(market.get(leg + "_book"), Mapping) else {}
        mark = book.get("mark_price")
        out[leg + "_mark_btc"] = float(mark) if isinstance(mark, (int, float)) and not isinstance(mark, bool) else None
        iv = book.get("mark_iv")
        out[leg + "_mark_iv"] = float(iv) if isinstance(iv, (int, float)) and not isinstance(iv, bool) else None
        if isinstance(book.get("timestamp"), int):
            times.append(book["timestamp"])
    out["observed_ms"] = max(times) if times else None
    return out


def _current_metrics(metrics: Any) -> bool:
    """A metrics row of the current series version (older rows lack later readings)."""
    return isinstance(metrics, Mapping) and (metrics.get("metrics_version") or 1) >= locked_compare.SERIES_METRICS_VERSION


def make_handler(workbench: AstraWorkbench):
    sessions = WorkbenchSessions(workbench.config.server_token, workbench.config.public_origin,
                                 now_ms=workbench.clock_ms,
                                 ttl_seconds=workbench.config.session_ttl_seconds,
                                 max_sessions=workbench.config.max_sessions,
                                 store_path=workbench.config.state_dir / "sessions.json")
    proof_slots = threading.BoundedSemaphore(1)

    class Handler(BaseHTTPRequestHandler):
        server_version = "AstraWorkbenchV20/1.0"
        timeout = REQUEST_SOCKET_TIMEOUT_S

        def _json(self, status: int, payload: Mapping[str, Any], *, headers: Mapping[str, str] | None = None) -> None:
            body = (_canonical(dict(payload)) + "\n").encode("utf-8")
            if len(body) > 65536 and self._accepts_gzip():
                self._send_json_body(status, gzip.compress(body, compresslevel=1, mtime=0), content_encoding="gzip", headers=headers)
            else:
                self._send_json_body(status, body, headers=headers)

        def _send_json_body(self, status: int, body: bytes, *, content_encoding: str | None = None,
                            headers: Mapping[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            if content_encoding:
                self.send_header("Content-Encoding", content_encoding)
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _send_raw_download(self, status: int, body: bytes, *, content_type: str,
                               filename: str | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            if filename:
                safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(filename)).strip("._") or "download"
                self.send_header("Content-Disposition", f'attachment; filename="{safe_name}"')
            self.end_headers()
            self.wfile.write(body)

        def _accepts_gzip(self) -> bool:
            for token in (self.headers.get("Accept-Encoding") or "").split(","):
                name, *parameters = token.lower().split(";")
                if name.strip() != "gzip":
                    continue
                quality = next((part.strip()[2:] for part in parameters if part.strip().startswith("q=")), "1")
                try:
                    if 0 < float(quality) <= 1:
                        return True
                except ValueError:
                    pass
            return False

        def _wpem_proof_json(self, proof: Mapping[str, Any]) -> None:
            if self._accepts_gzip():
                compressed = reading.gzip_json(proof, compresslevel=6)
                if len(compressed) <= 8_000_000:
                    self._send_json_body(200, compressed, content_encoding="gzip")
                    return
            else:
                parts, size = [], 0
                for part in json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":")).iterencode(dict(proof)):
                    encoded = part.encode("utf-8")
                    size += len(encoded)
                    if size > 8_000_000:
                        break
                    parts.append(encoded)
                else:
                    self._send_json_body(200, b"".join(parts) + b"\n")
                    return
            self._json(413, {
                "schema": SCHEMA,
                "code": "proof_size_budget_exceeded",
                "evidence_hash": proof["evidence_hash"],
            })

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            heavy = (parsed.path.endswith("/evidence")
                     or (player_tracking is not None and parsed.path != player_tracking.AUDIT_PATH + "/current"
                         and (parsed.path == player_tracking.AUDIT_PATH
                         or parsed.path.startswith(player_tracking.AUDIT_PATH + "/")))
                     or parsed.path.startswith(("/api/workbench/candidate-evidence/", "/api/workbench/wpem-proof/",
                                                "/api/workbench/case-file/"))
                     or parse_qs(parsed.query).get("view") == ["full"])
            if heavy and workbench._memory.get("level") == "hard":
                self._json(503, {"schema": SCHEMA, "code": "memory_pressure", "message": "工作台内存紧张，稍后自动重试"},
                           headers={"Retry-After": "30"})
                return
            if heavy and not proof_slots.acquire(blocking=False):
                self._json(429, {"schema": SCHEMA, "code": "evidence_export_busy",
                                 "message": "An evidence read is in progress; retry explicitly."})
                return
            try:
                self._get()
            finally:
                if heavy:
                    proof_slots.release()

        def _get(self) -> None:
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            if player_tracking is not None and (parsed.path == player_tracking.AUDIT_PATH
                    or parsed.path.startswith(player_tracking.AUDIT_PATH + "/")):
                self._player_audit(parsed.path, query)
                return
            if parsed.path == "/api/workbench/execution/live":
                if workbench.config.server_token and not sessions.authorize("GET", self.headers, self.client_address[0]).ok:
                    self._json(401, {"schema": SCHEMA, "code": "unauthorized"})
                    return
                self._json(200, workbench.execution_live_status())
                return
            if parsed.path == "/api/workbench/session/check":
                # For the public proxy's auth_request: 204 with a live session, 401 otherwise; never a body.
                access = sessions.authorize("GET", self.headers, self.client_address[0])
                self.send_response(204 if access.ok else 401)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            if parsed.path == "/api/workbench/session":
                self._json(200, sessions.status(self.headers, self.client_address[0]))
                return
            if parsed.path.startswith("/api/workbench/candidate-evidence/"):
                try:
                    self._json(200, workbench.candidate_evidence(unquote(parsed.path.rsplit("/", 1)[-1])))
                except WorkbenchError as exc:
                    self._json(exc.status_code, exc.as_payload())
                return
            if parsed.path == "/api/workbench/locked-candidates":
                self._json(200, workbench.locked_candidate_list())
                return
            if parsed.path == "/api/workbench/inquiry":
                try:
                    one = lambda name: (query.get(name) or [None])[0]  # noqa: E731
                    self._json(200, workbench.inquiry(one("short"), one("long"), one("file"),
                                                      summary=one("summary") == "1"))
                except WorkbenchError as exc:
                    self._json(exc.status_code, exc.as_payload())
                return
            if parsed.path == "/api/workbench/decision-path":
                self._json(200, workbench.decision_path_overview())
                return
            dp_get = re.fullmatch(r"/api/workbench/decision-path/(dpv_[0-9a-f]{16})", parsed.path)
            if dp_get:
                try:
                    self._json(200, workbench.decision_path_session(dp_get.group(1)))
                except WorkbenchError as exc:
                    self._json(exc.status_code, exc.as_payload())
                return
            if parsed.path == "/api/workbench/chain-audit":
                if workbench.chain_audit is None:
                    self._json(404, {"schema": SCHEMA, "code": "chain_audit_disabled"})
                else:
                    self._json(200, workbench.chain_audit.index())
                return
            if parsed.path.startswith("/api/workbench/chain-audit/"):
                name = unquote(parsed.path.rsplit("/", 1)[-1])
                try:
                    if workbench.chain_audit is None:
                        raise FileNotFoundError(name)
                    data = workbench.chain_audit.read_file(name)
                except ValueError:
                    self._json(400, {"schema": SCHEMA, "code": "invalid_audit_file"})
                    return
                except FileNotFoundError:
                    self._json(404, {"schema": SCHEMA, "code": "audit_file_not_found"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(data)
                return
            if parsed.path.startswith("/api/workbench/locked-candidates/") and parsed.path.endswith("/series"):
                try:
                    result = workbench.locked_candidate_series(unquote(parsed.path.split("/")[-2]))
                    self._json(200, self._locked_public_proof(result))
                except WorkbenchError as exc:
                    self._json(exc.status_code, exc.as_payload())
                except Exception as exc:
                    self._json(500, {"schema": SCHEMA, "status": "ERROR", "code": "locked_series_unavailable",
                                     "error_type": type(exc).__name__})
                return
            if parsed.path.startswith("/api/workbench/locked-candidates/"):
                try:
                    evidence = parsed.path.endswith("/evidence")
                    episode_id = unquote(parsed.path.split("/")[-2 if evidence else -1])
                    if evidence:
                        baseline_id = query.get("baseline_point_id", [None])[0]
                        latest_id = query.get("latest_point_id", [None])[0]
                        if not baseline_id or not latest_id:
                            raise WorkbenchError(400, "exact_pair_required", "both displayed point identities are required")
                        result = workbench.locked_candidate_detail(episode_id, include_raw=True,
                            baseline_point_id=baseline_id, latest_point_id=latest_id)
                    else:
                        result = workbench.locked_candidate_detail(episode_id, include_raw=False)
                    self._json(200, self._locked_public_proof(result))
                except WorkbenchError as exc:
                    self._json(exc.status_code, exc.as_payload())
                except Exception as exc:
                    self._json(500, {"schema": SCHEMA, "status": "ERROR",
                                     "code": "locked_projection_unavailable", "error_type": type(exc).__name__})
                return
            if parsed.path == "/api/workbench":
                try:
                    view_kind = (query.get("view") or ["reading"])[0]
                    if view_kind == "full":
                        self._json(200, workbench.cached_view(reading_only=False))
                    else:
                        bust_flag = str((query.get("bust") or [""])[0]).strip().lower() in {"1", "true", "yes"}
                        body, packed = workbench.view_body("page" if view_kind == "page" else "reading", bust=bust_flag)
                        if packed is not None and self._accepts_gzip():
                            self._send_json_body(200, packed, content_encoding="gzip")
                        else:
                            self._send_json_body(200, body)
                except WorkbenchError as exc:
                    self._json(exc.status_code, exc.as_payload(), headers={"Retry-After": "5"})
                except Exception as exc:
                    self._json(500, {"schema": SCHEMA, "status": "ERROR",
                                     "code": "refresh_failed", "message": str(exc)[:240]})
                return
            if parsed.path == "/api/workbench/review-state":
                state = workbench.manual_review_state()
                self._json(200, {"schema": SCHEMA,
                                 "manual_review_state": state,
                                 "manual_review_availability": workbench.review_availability(
                                     manual_review_state=state)})
                return
            if parsed.path.startswith("/api/workbench/wpem-evidence/"):
                try:
                    proof = workbench.wpem_evidence(unquote(parsed.path.rsplit("/", 1)[-1]), full=False)
                    self._json(200, wpem_workbench.public_evidence(proof))
                except WorkbenchError as exc:
                    self._json(exc.status_code, exc.as_payload())
                return
            if parsed.path.startswith("/api/workbench/case-file/"):
                if not sessions.authorize("GET", self.headers, self.client_address[0]).ok:
                    self._json(401, {"schema": SCHEMA, "code": "unauthorized"})
                    return
                try:
                    self._json(200, workbench.case_file(unquote(parsed.path.rsplit("/", 1)[-1])))
                except WorkbenchError as exc:
                    self._json(exc.status_code, exc.as_payload())
                except Exception as exc:
                    self._json(500, {"schema": SCHEMA, "status": "ERROR", "code": "case_file_failed",
                                     "message": type(exc).__name__})
                return
            if parsed.path.startswith("/api/workbench/wpem-proof/"):
                if not sessions.authorize("GET", self.headers, self.client_address[0]).ok:
                    self._json(401, {"schema":SCHEMA,"code":"unauthorized"})
                    return
                try:
                    proof = workbench.wpem_evidence(unquote(parsed.path.rsplit("/", 1)[-1]))
                    self._wpem_proof_json(proof)
                except WorkbenchError as exc:
                    self._json(exc.status_code,exc.as_payload())
                return
            self._serve_static(parsed.path)

        def _player_audit(self, path: str, query: Mapping[str, list[str]] | None = None) -> None:
            access = sessions.authorize("GET", self.headers, self.client_address[0])
            if not access.ok:
                self._json(access.status_code, {"code": access.reason})
                return
            root = workbench.config.shadow_dossier_root
            if root is None:
                self._json(404, {"code": "shadow_dossiers_disabled"})
                return
            try:
                def _safe_tracker_ids() -> dict[str, Any]:
                    try:
                        return {e["episode_id"]: e["status"] for e in workbench.locked_candidates.list() if not e.get("index_error")}
                    except locked_store.LockedCandidateError:
                        return {}

                if path == player_tracking.AUDIT_PATH + "/current":
                    ids = _safe_tracker_ids()
                    self._shadow_json({"hand": player_tracking.current_scheduled(root, workbench.clock_ms(), ids, exec_status_path=workbench.config.exec_status_path)})
                    return

                if path == player_tracking.AUDIT_PATH:
                    ids = _safe_tracker_ids()
                    now = workbench.clock_ms()
                    data = player_tracking.audit_index(root, now, ids, exec_status_path=workbench.config.exec_status_path)
                    self._shadow_json(data)
                    return
                parts = [unquote(part) for part in path[len(player_tracking.AUDIT_PATH) + 1:].split("/")]
                if len(parts) == 2:
                    dossier_id, hand_id = parts
                    hand = player_tracking.hand_path(root, dossier_id, hand_id)
                    ids = _safe_tracker_ids()
                    now = workbench.clock_ms()
                    data = player_tracking.audit_record(hand, now, ids, detail=True, exec_status_path=workbench.config.exec_status_path)
                    self._shadow_json(data)
                    return
                if len(parts) == 3:
                    dossier_id, hand_id, kind = parts
                    hand = player_tracking.hand_path(root, dossier_id, hand_id)
                    if kind == "trajectory":
                        _, trajectory = player_tracking.terminal_trajectory(hand)
                        self._send_json_body(200, trajectory)
                        return
                    if kind == "originals":
                        self._shadow_json(player_tracking.audit_originals(hand))
                        return
                    if kind in {"model-input", "model-input.md", "request.json"}:
                        raw_rev = ((query or {}).get("review_id") or [None])[0]
                        review_id = raw_rev.strip() if raw_rev is not None else None
                        exported = player_tracking.export_model_input(hand, review_id=review_id)
                        if kind == "model-input":
                            self._shadow_json(exported)
                        elif kind == "model-input.md":
                            body = exported["full_model_input_md"].encode("utf-8")
                            if len(body) > player_tracking.MAX_BYTES:
                                self._json(413, {"code": "shadow_evidence_size_limit"})
                            else:
                                self._send_raw_download(
                                    200,
                                    body,
                                    content_type="text/markdown; charset=utf-8",
                                    filename=exported["filename_md"],
                                )
                        else:
                            body = (json.dumps(
                                exported["request"], ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False
                            ) + "\n").encode("utf-8")
                            if len(body) > player_tracking.MAX_BYTES:
                                self._json(413, {"code": "shadow_evidence_size_limit"})
                            else:
                                self._send_raw_download(
                                    200,
                                    body,
                                    content_type="application/json; charset=utf-8",
                                    filename=exported["filename_json"],
                                )
                        return
                self._json(404, {"code": "shadow_evidence_not_found"})
            except FileNotFoundError:
                self._json(404, {"code": "shadow_evidence_not_found"})
            except (OSError, ValueError, KeyError, TypeError, locked_store.LockedCandidateError) as exc:
                print(
                    f"[workbench] player_audit error path={path} err={type(exc).__name__}",
                    file=sys.stderr,
                    flush=True,
                )
                self._json(409, {"code": "shadow_evidence_unavailable"})

        def _locked_public_proof(self, result: Mapping[str, Any]) -> Mapping[str, Any]:
            if sessions.authorize("GET", self.headers, self.client_address[0]).ok:
                return result
            out = dict(result)
            episode = out.get("episode") or {}
            origin = episode.get("ai_shadow") or {}
            if "counter_excerpt" in origin:
                out["episode"] = {**episode, "ai_shadow": {
                    key: value for key, value in origin.items() if key != "counter_excerpt"}}
            mgmt = out.get("ai_dossier_management")
            if isinstance(mgmt, Mapping):
                redacted = dict(mgmt)
                latest = redacted.get("latest_review")
                if isinstance(latest, Mapping):
                    redacted["latest_review"] = {
                        key: value for key, value in latest.items()
                        if key not in {"public_reply", "error", "input_sha256", "raw_sha256"}
                    }
                if "hold_reviews" in redacted:
                    redacted["hold_reviews"] = []
                strip_sx = {"source_decision_raw_sha256", "source_input_sha256"}
                if isinstance(redacted.get("shadow_exit"), Mapping):
                    redacted["shadow_exit"] = {
                        key: value for key, value in redacted["shadow_exit"].items()
                        if key not in strip_sx
                    }
                if isinstance(redacted.get("shadow_management"), Mapping):
                    sm_copy = dict(redacted["shadow_management"])
                    if isinstance(sm_copy.get("shadow_exit"), Mapping):
                        sm_copy["shadow_exit"] = {
                            key: value for key, value in sm_copy["shadow_exit"].items()
                            if key not in strip_sx
                        }
                    for key in strip_sx:
                        sm_copy.pop(key, None)
                    redacted["shadow_management"] = sm_copy
                out["ai_dossier_management"] = redacted
            return out

        def _shadow_json(self, data: Mapping[str, Any]) -> None:
            encoded = (_canonical(dict(data)) + "\n").encode("utf-8")
            if len(encoded) > player_tracking.MAX_BYTES:
                self._json(413, {"code": "shadow_evidence_size_limit"})
            else:
                self._send_json_body(200, encoded)

        def _shadow_service(self, action: str) -> None:
            token = workbench.config.shadow_service_token
            auth = self.headers.get("Authorization", "")
            if (self.client_address[0] not in {"127.0.0.1", "::1"}
                    or any(self.headers.get(k) for k in ("Origin", "Forwarded", "X-Forwarded-For"))
                    or not token or token == workbench.config.server_token
                    or not hmac.compare_digest(auth.encode(), ("Bearer " + token).encode())):
                self._json(401, {"code": "shadow_service_credential_required"})
                return
            if action not in {"lock", "recover", "export", "readiness", "prepare_deal", "quote", "refresh_quote", "stop"}:
                self._json(404, {"code": "not_found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4096:
                    raise WorkbenchError(413, "request_size_invalid", "shadow service request too large")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict) or (
                    (set(body) != set()) if action == "readiness"
                    else not (set(body) <= {"target_expiry_ms", "slot_ms", "candidate_round", "allow_refresh", "input_profile"}) if action == "prepare_deal"
                    else (set(body) != {"dossier_id", "hand_id"})
                ):
                    raise WorkbenchError(400, "invalid_shadow_request", "send only dossier_id and hand_id")
                result = workbench.shadow_tracking(action, body)
                if action in {"lock", "recover"} and result.get("episode"):
                    workbench.invalidate_view_body()
                self._shadow_json(result)
            except WorkbenchError as exc:
                self._json(exc.status_code, exc.as_payload())
            except player_tracking.Blocked as exc:
                self._json(409, {"code": exc.code})
            except FileNotFoundError:
                self._json(404, {"code": "shadow_evidence_not_found"})
            except (OSError, ValueError, KeyError, TypeError, StopIteration) as exc:
                print(
                    f"[workbench] shadow_service error action={action} err={type(exc).__name__}",
                    file=sys.stderr,
                    flush=True,
                )
                self._json(503, {"code": "shadow_service_unverified"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if player_tracking is not None and parsed.path.startswith(player_tracking.SERVICE_PATH + "/"):
                self._shadow_service(parsed.path[len(player_tracking.SERVICE_PATH) + 1:])
                return
            if parsed.path == "/api/workbench/execution" or parsed.path.startswith("/api/workbench/execution/"):
                self._json(403, {"schema": SCHEMA, "status": "ERROR",
                                 "code": "execution_control_disabled_readonly_cockpit",
                                 "message": "工作台已收束为纯只读驾驶舱，不开放前端交易控制写入"})
                return
            if parsed.path == "/api/workbench/session":
                result = sessions.login("POST", self.headers, self.client_address[0])
                self._json(result.status_code, result.body, headers=result.headers)
                return
            lock_path = "/api/workbench/locked-candidates"
            stop_match = re.fullmatch(re.escape(lock_path) + r"/(lce_[0-9a-f]{24})/stop", parsed.path)
            hold_match = re.fullmatch(re.escape(lock_path) + r"/(lce_[0-9a-f]{24})/hold-review", parsed.path)
            dp_path = "/api/workbench/decision-path"
            dp_match = re.fullmatch(re.escape(dp_path) + r"/(dpv_[0-9a-f]{16})/(refresh|step|conclude)", parsed.path)
            if (parsed.path not in {"/api/workbench/review", lock_path, dp_path} and not stop_match and not hold_match
                    and not dp_match):
                self._json(404, {"schema": SCHEMA, "status": "ERROR", "code": "not_found"})
                return
            body: dict[str, Any] = {}
            try:
                access = sessions.authorize("POST", self.headers, self.client_address[0])
                if not access.ok:
                    raise WorkbenchError(access.status_code, access.reason, "private access verification required")
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 < length <= 8192:
                    self._json(413, {"schema": SCHEMA, "status": "ERROR", "code": "request_size_invalid"})
                    return
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                if not isinstance(body, dict):
                    raise WorkbenchError(400, "bad_json", "request body must be an object")
                if parsed.path == dp_path or dp_match:
                    if parsed.path == dp_path:
                        result = workbench.decision_path_start(str(body.get("candidate_id") or ""),
                            str(body.get("snapshot_id") or ""), authorization=access.authorization_for_workbench)
                    elif dp_match.group(2) == "refresh":
                        result = workbench.decision_path_refresh(dp_match.group(1),
                            authorization=access.authorization_for_workbench)
                    elif dp_match.group(2) == "step":
                        result = workbench.decision_path_step(dp_match.group(1), body.get("step"), body.get("lean"),
                            authorization=access.authorization_for_workbench, shown=body.get("shown"),
                            choice=body.get("choice"), note=body.get("note"), reasons=body.get("reasons"))
                    else:
                        result = workbench.decision_path_conclude(dp_match.group(1), str(body.get("choice") or ""),
                            str(body.get("idempotency_key") or ""), authorization=access.authorization_for_workbench,
                            limit=body.get("limit"))
                    workbench.invalidate_view_body()
                    self._json(200, result)
                    if not (dp_match and dp_match.group(2) == "step"):
                        workbench.record_action("decision_path", {k: v for k, v in result.items() if k != "session"},
                                                request={**body, "verification_id": dp_match.group(1) if dp_match else None})
                    return
                if parsed.path == lock_path:
                    if "new_reference" in body and not isinstance(body["new_reference"], bool):
                        raise WorkbenchError(400, "bad_lock_request", "new_reference must be boolean")
                    result = workbench.lock_candidate(
                        str(body.get("candidate_id") or ""), str(body.get("snapshot_id") or ""),
                        str(body.get("idempotency_key") or ""),
                        authorization=access.authorization_for_workbench,
                        new_reference=body.get("new_reference", False),
                        source_episode_id=body.get("source_episode_id"))
                elif stop_match:
                    result = workbench.stop_locked_candidate(stop_match.group(1),
                        authorization=access.authorization_for_workbench)
                elif hold_match:
                    result = workbench.hold_review_locked(hold_match.group(1),
                        str(body.get("idempotency_key") or ""),
                        authorization=access.authorization_for_workbench)
                else:
                    result = workbench.review_candidate(
                        str(body.get("candidate_id") or ""),
                        str(body.get("idempotency_key") or ""),
                        authorization=access.authorization_for_workbench,
                        purpose=str(body.get("purpose") or REVIEW_PURPOSE),
                        locked_episode_id=body.get("locked_episode_id"),
                        snapshot_id=body.get("snapshot_id"),
                    )
                workbench.invalidate_view_body()
                self._json(200, result)
                audit_kind = ("lock" if parsed.path == lock_path else "lock_stop" if stop_match
                              else "hold_review" if hold_match else "review")
                episode_ref = (stop_match or hold_match).group(1) if (stop_match or hold_match) else None
                workbench.record_action(audit_kind, result, request={**body, "episode_id": episode_ref})
            except WorkbenchError as exc:
                self._json(exc.status_code, exc.as_payload())
                if parsed.path == dp_path or dp_match:
                    return
                if exc.status_code not in (401, 403):
                    audit_kind = ("lock" if parsed.path == lock_path else "lock_stop" if stop_match
                                  else "hold_review" if hold_match else "review")
                    episode_ref = (stop_match or hold_match).group(1) if (stop_match or hold_match) else None
                    workbench.record_action(audit_kind + "_rejected", None,
                                            request={**(body if isinstance(body, dict) else {}),
                                                     "episode_id": episode_ref},
                                            error_code=exc.code)
            except (ValueError, UnicodeError):
                self._json(400, {"schema": SCHEMA, "status": "ERROR", "code": "bad_json"})
            except locked_store.LockedCandidateError as exc:
                self._json(409, {"schema": SCHEMA, "status": "ERROR", "code": exc.code})
            except Exception as exc:  # answer with JSON instead of dropping the connection
                self._json(500, {"schema": SCHEMA, "status": "ERROR", "code": "internal_error",
                                 "error_type": type(exc).__name__})

        def do_DELETE(self) -> None:
            if urlparse(self.path).path != "/api/workbench/session":
                self._json(404, {"schema": SCHEMA, "code": "not_found"})
                return
            result = sessions.logout("DELETE", self.headers, self.client_address[0])
            self._json(result.status_code, result.body, headers=result.headers)

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _serve_static(self, raw_path: str) -> None:
            root = workbench.config.frontend_dir
            if root is None:
                self._json(404, {"schema": SCHEMA, "status": "ERROR", "code": "static_not_configured"})
                return
            root = root.resolve()
            relative = unquote(raw_path.lstrip("/")) or "index.html"
            target = (root / relative).resolve()
            if target.is_dir():
                target = (target / "index.html").resolve()
            if root not in target.parents and target != root:
                self._json(403, {"schema": SCHEMA, "status": "ERROR", "code": "static_forbidden"})
                return
            if not target.is_file():
                fallback = root / "index.html"
                target = fallback if fallback.is_file() else target
            if not target.is_file():
                self._json(404, {"schema": SCHEMA, "status": "ERROR", "code": "static_not_found"})
                return
            data = target.read_bytes()
            content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            if content_type.startswith("text/") or target.suffix in {".js", ".json", ".css", ".html"}:
                content_type += "; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Handler


def _smtp_sender_from_env() -> SmtpEmailSender | None:
    host = os.environ.get("ASTRA_WORKBENCH_SMTP_HOST")
    mail_to = os.environ.get("ASTRA_WORKBENCH_SMTP_TO")
    mail_from = os.environ.get("ASTRA_WORKBENCH_SMTP_FROM")
    if not host or not mail_to or not mail_from:
        return None
    return SmtpEmailSender(
        host=host,
        port=int(os.environ.get("ASTRA_WORKBENCH_SMTP_PORT") or "587"),
        username=os.environ.get("ASTRA_WORKBENCH_SMTP_USERNAME"),
        password=os.environ.get("ASTRA_WORKBENCH_SMTP_PASSWORD"),
        mail_from=mail_from,
        mail_to=mail_to,
        starttls=os.environ.get("ASTRA_WORKBENCH_SMTP_STARTTLS", "1") not in {"0", "false", "False"},
    )


def config_from_env() -> WorkbenchConfig:
    state_dir = Path(os.environ.get("ASTRA_WORKBENCH_STATE_DIR") or ".artifacts/astra-workbench-v20")
    frontend = os.environ.get("ASTRA_WORKBENCH_FRONTEND_DIR") or "deploy/signal_audit/frontend"
    producer_path = os.environ.get("ASTRA_MAP_PRODUCER_CURRENT_PATH") or os.environ.get("ASTRA_MAP_PRODUCER_PATH")
    return WorkbenchConfig(
        snapshots_jsonl=Path(os.environ.get("ASTRA_WORKBENCH_SNAPSHOTS_JSONL") or "demo/logs/snapshots.jsonl"),
        state_dir=state_dir,
        frontend_dir=Path(frontend) if frontend else None,
        server_token=os.environ.get("ASTRA_WORKBENCH_TOKEN"),
        public_origin=os.environ.get("ASTRA_WORKBENCH_PUBLIC_ORIGIN"),
        session_ttl_seconds=int(os.environ.get("ASTRA_WORKBENCH_SESSION_TTL_SECONDS") or "43200"),
        max_sessions=int(os.environ.get("ASTRA_WORKBENCH_MAX_SESSIONS") or "32"),
        api_key=os.environ.get("LLM_API_KEY") or os.environ.get("ASTRA_WORKBENCH_LLM_API_KEY"),
        shared_usage_ledger=(Path(os.environ["ASTRA_WORKBENCH_USAGE_LEDGER"])
                             if os.environ.get("ASTRA_WORKBENCH_USAGE_LEDGER") else None),
        model=os.environ.get("ASTRA_WORKBENCH_LLM_MODEL") or DEFAULT_MODEL,
        endpoint=os.environ.get("LLM_BASE_URL") or os.environ.get("ASTRA_WORKBENCH_LLM_ENDPOINT"),
        daily_http_limit=int(os.environ.get("ASTRA_WORKBENCH_DAILY_HTTP_LIMIT")
                             or os.environ.get("LLM_DAILY_HTTP_CAP")
                             or str(signal_llm_review.DEFAULT_DAILY_HTTP_LIMIT)),
        review_timeout_s=int(os.environ.get("ASTRA_WORKBENCH_REVIEW_TIMEOUT_S") or str(DEFAULT_HTTP_TIMEOUT)),
        refresh_interval_s=float(os.environ.get("ASTRA_WORKBENCH_REFRESH_SECONDS") or "30"),
        wpem_enabled=os.environ.get("ASTRA_WORKBENCH_WPEM_ENABLED", "0") == "1",
        wpem_history_replay=os.environ.get("ASTRA_WPEM_HISTORY_REPLAY", "0") == "1",
        wpem_main_loop=os.environ.get("ASTRA_WPEM_MAIN_LOOP", "0") == "1",
        locked_sample_interval_ms=max(1000, int(os.environ.get("ASTRA_LOCKED_SAMPLE_INTERVAL_MS") or "60000")),
        locked_max_active=int(os.environ.get("ASTRA_LOCKED_MAX_ACTIVE") or "4"),
        locked_max_episodes=int(os.environ.get("ASTRA_LOCKED_MAX_EPISODES") or "64"),
        locked_max_bytes=int(os.environ.get("ASTRA_LOCKED_MAX_BYTES") or "536870912"),
        locked_max_samples=int(os.environ.get("ASTRA_LOCKED_MAX_SAMPLES") or "3000"),
        locked_compact_interval_ms=int(os.environ.get("ASTRA_LOCKED_COMPACT_INTERVAL_MS") or "600000"),
        scheduled_review_hours_utc=tuple(int(h) for h in (os.environ.get("ASTRA_SCHEDULED_REVIEW_HOURS_UTC", "2,14") or "").split(",") if h.strip()),
        chain_audit_enabled=os.environ.get("ASTRA_CHAIN_AUDIT_ENABLED", "1") == "1",
        chain_audit_interval_ms=int(os.environ.get("ASTRA_CHAIN_AUDIT_INTERVAL_MS") or "900000"),
        chain_audit_retention_days=int(os.environ.get("ASTRA_CHAIN_AUDIT_RETENTION_DAYS") or "30"),
        cross_asset_enabled=os.environ.get("ASTRA_CROSS_ASSET_ENABLED", "1") == "1",
        expiry_gamma_enabled=os.environ.get("ASTRA_EXPIRY_GAMMA_ENABLED", "1") == "1",
        memory_soft_mb=int(os.environ.get("ASTRA_WORKBENCH_MEMORY_SOFT_MB") or "1536"),
        memory_hard_mb=int(os.environ.get("ASTRA_WORKBENCH_MEMORY_HARD_MB") or "2560"),
        exec_status_path=(Path(os.environ["ASTRA_EXEC_STATUS_PATH"]) if os.environ.get("ASTRA_EXEC_STATUS_PATH") else None),
        exec_stale_after_ms=int(os.environ.get("ASTRA_EXEC_STALE_AFTER_MS") or "15000"),
        map_sources_enabled=os.environ.get("ASTRA_MAP_SOURCES_ENABLED") == "1",
        map_source_mode=os.environ.get("ASTRA_MAP_SOURCE_MODE") or map_projection.SOURCE_MODE_COLLECTOR,
        map_producer_current_path=Path(producer_path) if producer_path else None,
        map_producer_max_age_ms=int(os.environ.get("ASTRA_MAP_PRODUCER_MAX_AGE_MS") or str(map_projection.DEFAULT_PRODUCER_MAX_AGE_MS)),
        risk_model_path=Path(os.environ["ASTRA_RISK_MODEL_PATH"]) if os.environ.get("ASTRA_RISK_MODEL_PATH") else None,
        risk_protocol_path=Path(os.environ["ASTRA_RISK_PROTOCOL_PATH"]) if os.environ.get("ASTRA_RISK_PROTOCOL_PATH") else None,
        research_archive_enabled=os.environ.get("ASTRA_RESEARCH_ARCHIVE_ENABLED") == "1",
        shadow_dossier_root=(Path(os.environ["ASTRA_AI_SHADOW_DOSSIER_ROOT"])
                            if os.environ.get("ASTRA_AI_SHADOW_DOSSIER_ROOT") else None),
        shadow_service_token=os.environ.get("ASTRA_AI_SHADOW_LOCK_TOKEN"),
        shadow_experiment=os.environ.get("ASTRA_AI_SHADOW_EXPERIMENT") == "1",
        research_sample_interval_ms=int(os.environ.get("ASTRA_RESEARCH_SAMPLE_INTERVAL_MS") or str(candidate_asof.DEFAULT_INTERVAL_MS)),
        research_max_bytes=int(os.environ.get("ASTRA_RESEARCH_MAX_BYTES") or str(candidate_asof.DEFAULT_MAX_BYTES)),
        research_max_samples=int(os.environ.get("ASTRA_RESEARCH_MAX_SAMPLES") or str(candidate_asof.DEFAULT_MAX_SAMPLES)),
        map_source_config={
            name: os.environ[env_name]
            for name, env_name in (
                ("kpf_manifest_path", "ASTRA_MAP_KPF_MANIFEST_PATH"),
                ("kpf_snapshot_path", "ASTRA_MAP_KPF_SNAPSHOT_PATH"),
                ("kpf_audit_path", "ASTRA_MAP_KPF_AUDIT_PATH"),
                ("kpf_debug_path", "ASTRA_MAP_KPF_DEBUG_PATH"),
            ) if os.environ.get(env_name)
        },
    )


def serve(config: WorkbenchConfig, *, host: str = "127.0.0.1", port: int = 8890) -> None:
    workbench = AstraWorkbench(config, email_sender=_smtp_sender_from_env())
    workbench.start_background()
    server = WorkbenchHTTPServer((host, int(port)), make_handler(workbench))
    _sd_notify("READY=1")
    try:
        server.serve_forever()
    finally:
        workbench.stop_background()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Astra v2.0 local underwriting workbench API.")
    parser.add_argument("--host", default=os.environ.get("ASTRA_WORKBENCH_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("ASTRA_WORKBENCH_PORT", "8895")))
    args = parser.parse_args(argv)
    serve(config_from_env(), host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

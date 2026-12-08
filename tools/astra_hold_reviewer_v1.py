"""Isolated P5 position hold reviewer with dual-proof exit authorization.

Required position-lifecycle component (not passive observation). Operates on read-only
`public_status.json`, verified sealed `decision.json`, post-ES index facts,
and `hands/<hand_id>/events/`. Zero dependency on Workbench, ResearchArchive, or M1 locking.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import argparse
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Mapping, Sequence

try:
    from . import astra_decision_seal_v1 as seal
    from . import astra_evidence_qual_v1 as evidence_qual
    from . import astra_exec_contracts_v1 as contracts
    from . import astra_financial_instruction as instruction
    from . import astra_llm_transport_v1 as transport
    from . import astra_market_snapshot_v1 as market_snap
    from . import astra_underwriting_fact_context_v20 as fact_context
except ImportError:
    import astra_decision_seal_v1 as seal
    import astra_evidence_qual_v1 as evidence_qual
    import astra_exec_contracts_v1 as contracts
    import astra_financial_instruction as instruction
    import astra_llm_transport_v1 as transport
    import astra_market_snapshot_v1 as market_snap
    import astra_underwriting_fact_context_v20 as fact_context


HOLD_SYSTEM_PROMPT = (
    "你是中性回路实盘持仓复核 AI。只可调用 deliver_hold_verdict 输出 HOLD、REVOKE 或 UNKNOWN，"
    "严禁改选 Put/Call；REVOKE 必须同时具备真实短腿已触及证据与已检定合格的入场后 C 条款破坏事实，"
    "且 affected_conditions 须引用冻结 C 条款编号、c_basis 须明确引用合格证据 ref_id。"
    "当 Qualified Post-ES Incremental Evidence 为 UNAVAILABLE 时，禁止在 HOLD 中声称已确认 C 条款成立，"
    "应如实说明缺少合格入场后 C 证据或输出 UNKNOWN。"
)
# Aligned with ExecutionCoordinator ExecConfig.status_stale_age_ms (45s: covers 5s active / 30s+15s idle flush cadence).
DEFAULT_MAX_STATUS_AGE_MS = contracts.ExecConfig().status_stale_age_ms
DEFAULT_HOLD_REVIEW_COOLDOWN_MS = 30 * 60_000
DEFAULT_STALE_STATUS_DEDUPE_MS = 300_000
_P5_CHANNEL_MAX_AGE_MS = seal.P5_CHANNEL_MAX_AGE_MS
_P5_REF_ID_RE = seal.P5_REF_ID_RE


class StaleExecStatusError(ValueError):
    """Raised when Coordinator `public_status.json` fails timestamp freshness validation."""


_atomic_write_bytes = seal.atomic_write_bytes


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    _atomic_write_bytes(path, seal.encode(dict(payload)))


def _record_hold_review_failure(
    hand_dir: Path,
    *,
    episode: contracts.EpisodeState,
    review_id: str,
    stage: str,
    exc: Exception,
    now_ms: int,
) -> dict[str, Any]:
    fail_id = f"hold_fail_{review_id}_{now_ms}"
    ev_dir = hand_dir / "events"
    err_str = f"{type(exc).__name__}:{exc}"[:240]
    with seal.hand_exclusive_lock(hand_dir, timeout_s=5.0):
        _atomic_write_json(
            ev_dir / f"{fail_id}.json",
            {
                "event_id": fail_id,
                "kind": "HOLD_REVIEW_FAILED",
                "episode_id": episode.p5_episode_id,
                "recorded_at_ms": int(now_ms),
                "body": {
                    "review_id": review_id,
                    "stage": stage,
                    "exec_episode_id": episode.episode_id,
                    "hand_id": hand_dir.name,
                    "error": err_str,
                },
            },
        )
    return {
        "status": "HOLD_REVIEW_FAILED",
        "review_id": review_id,
        "stage": stage,
        "event_id": fail_id,
        "error": str(exc),
    }


def evaluate_post_es_touch(
    *,
    side: str,
    short_strike_usd: Decimal,
    es_fill_at_ms: int | None,
    index_points: Sequence[tuple[int, float | Decimal]],
) -> dict[str, Any]:
    """Verify whether BTC_USD reached or breached the short strike strictly at/after ES fill."""
    if es_fill_at_ms is None or isinstance(es_fill_at_ms, bool) or not isinstance(es_fill_at_ms, int) or es_fill_at_ms <= 0:
        return {"status": "UNKNOWN", "qualified": False, "reason": "es_fill_timestamp_unavailable"}
    if side not in {"put", "call"}:
        return {"status": "UNKNOWN", "qualified": False, "reason": "invalid_contract_side"}
    try:
        strike_dec = short_strike_usd if isinstance(short_strike_usd, Decimal) else Decimal(str(short_strike_usd))
    except (InvalidOperation, ValueError, TypeError):
        return {"status": "UNKNOWN", "qualified": False, "reason": "invalid_short_strike"}
    if not strike_dec.is_finite() or strike_dec <= 0:
        return {"status": "UNKNOWN", "qualified": False, "reason": "invalid_short_strike"}

    parsed_pts: list[tuple[int, Decimal]] = []
    for row in index_points or ():
        if not isinstance(row, (list, tuple)) or len(row) != 2:
            continue
        ts_raw, px_raw = row[0], row[1]
        if isinstance(ts_raw, bool) or isinstance(px_raw, bool):
            continue
        if isinstance(ts_raw, int):
            ts_val = ts_raw
        elif isinstance(ts_raw, float) and math.isfinite(ts_raw) and ts_raw.is_integer():
            ts_val = int(ts_raw)
        else:
            continue
        if ts_val < int(es_fill_at_ms):
            continue
        try:
            px_dec = px_raw if isinstance(px_raw, Decimal) else Decimal(str(px_raw))
        except (InvalidOperation, ValueError, TypeError):
            continue
        if not px_dec.is_finite() or px_dec <= 0:
            continue
        parsed_pts.append((ts_val, px_dec))

    post_pts = sorted(parsed_pts, key=lambda item: item[0])
    if not post_pts:
        return {"status": "UNKNOWN", "qualified": False, "reason": "no_post_es_index_samples"}
    touch_pts = [
        (ts, px)
        for ts, px in post_pts
        if (px <= strike_dec if side == "put" else px >= strike_dec)
    ]
    if touch_pts:
        wt, wp = touch_pts[0]
        return {
            "status": "CONFIRMED_TOUCHED",
            "qualified": True,
            "witness_point": {"timestamp_ms": wt, "price_usd": str(wp)},
            "sample_count": len(post_pts),
        }
    return {
        "status": "NOT_OBSERVED_SUFFICIENT_COVERAGE",
        "qualified": False,
        "witness_point": None,
        "sample_count": len(post_pts),
    }


def _position_scope(episode: contracts.EpisodeState) -> str:
    has_es = (
        episode.matched_qty_btc > contracts.ZERO
        or (episode.m1_entry_at_ms is not None and episode.m1_entry_at_ms > 0)
        or getattr(episode, "es_filled_btc", contracts.ZERO) > contracts.ZERO
    )
    return "POST_ES_POSITION" if has_es else "PRE_ES_ENTRY"


_extract_frozen_c_ids = seal.extract_frozen_c_ids


def qualify_p5_incremental_evidence_with_diag(
    raw_source: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None,
    *,
    es_fill_at_ms: int | None,
    now_ms: int,
    expiry_ms: int | None = None,
    source_ok: bool | None = None,
    source_error: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Qualify post-ES incremental evidence using evidence_qual@1 and return structured diagnostics."""
    diag: dict[str, Any] = {
        "es_fill_at_ms": es_fill_at_ms,
        "now_ms": int(now_ms) if isinstance(now_ms, int) else None,
        "channels": {},
    }
    if source_ok is not None:
        diag["source_ok"] = bool(source_ok)
    if source_error:
        diag["source_error"] = str(source_error)

    if raw_source is None or isinstance(raw_source, (str, bytes, bytearray)):
        diag["reason"] = str(source_error or "no_qualified_evidence_source")
        diag["qualified_count"] = 0
        return [], diag
    if not evidence_qual.is_clock(now_ms):
        diag["reason"] = "invalid_now_ms"
        diag["qualified_count"] = 0
        return [], diag
    if not evidence_qual.is_clock(es_fill_at_ms):
        diag["reason"] = "es_fill_timestamp_unavailable"
        diag["qualified_count"] = 0
        return [], diag

    def _post_es(ts_ms: Any) -> bool:
        return (
            evidence_qual.is_clock(es_fill_at_ms)
            and evidence_qual.is_clock(ts_ms)
            and int(ts_ms) > int(es_fill_at_ms)
        )

    out: list[dict[str, Any]] = []
    if isinstance(raw_source, Mapping):
        raw_updated = raw_source.get("updated_at_ms")
        if raw_updated is not None and (not evidence_qual.is_clock(raw_updated) or int(raw_updated) > int(now_ms)):
            diag["reason"] = "future_or_invalid_source_updated_at_ms"
            diag["qualified_count"] = 0
            return [], diag

        m_ctx = raw_source.get("market_context") if isinstance(raw_source.get("market_context"), Mapping) else {}
        m_facts = m_ctx.get("market_facts") if isinstance(m_ctx.get("market_facts"), Mapping) else {}
        vp = m_facts.get("volume_price") if isinstance(m_facts.get("volume_price"), Mapping) else {}
        micro = (
            vp.get("micro_flow")
            if isinstance(vp.get("micro_flow"), Mapping)
            else (m_facts.get("micro_flow") if isinstance(m_facts.get("micro_flow"), Mapping) else vp)
        )
        if isinstance(micro, Mapping):
            for win_key, ref_id in (("fast_4h", "E_FLOW_4H"), ("slow_12h", "E_FLOW_12H")):
                q = evidence_qual.qualify_spot_window(
                    micro.get(win_key),
                    cutoff_ms=now_ms,
                    max_age_ms=evidence_qual.DEFAULT_FLOW_MAX_AGE_MS,
                    require_provenance=True,
                    extra_scopes=(vp, micro),
                    window_name=win_key,
                )
                post_ok = q.get("status") == evidence_qual.QUAL_ALIGNED and _post_es(q.get("end_ms"))
                diag["channels"][ref_id] = {
                    "status": q.get("status"),
                    "reason_codes": list(q.get("reason_codes") or []),
                    "post_es": bool(post_ok),
                }
                if post_ok:
                    avail_ms = q.get("available_at_ms") or q["end_ms"]
                    out.append(
                        {
                            "ref_id": ref_id,
                            "channel": "spot_flow",
                            "source": str(q["source"]),
                            "asof_ms": int(q["end_ms"]),
                            "available_at_ms": int(avail_ms),
                            "summary": (
                                f"{win_key} {q['symbol']} cvd={q['cvd_sum']:+.2f} BTC "
                                f"ret={q['return_pct']:+.2f}% (end_ms={q['end_ms']})"
                            ),
                        }
                    )

        eg = raw_source.get("expiry_gamma") if isinstance(raw_source.get("expiry_gamma"), Mapping) else {}
        profile: Mapping[str, Any] | None = None
        if evidence_qual.is_clock(expiry_ms):
            by_exp = eg.get("by_expiry")
            if isinstance(by_exp, Mapping):
                for row in by_exp.values():
                    if isinstance(row, Mapping) and row.get("expiry_ms") == expiry_ms:
                        profile = row
                        break
            elif eg.get("expiry_ms") == expiry_ms:
                profile = eg
        if isinstance(profile, Mapping):
            lev = dict(profile)
            if lev.get("computed_at_ms") is None and evidence_qual.is_clock(eg.get("computed_at_ms")):
                lev["computed_at_ms"] = eg["computed_at_ms"]
            if lev.get("available_at_ms") is None and evidence_qual.is_clock(eg.get("available_at_ms")):
                lev["available_at_ms"] = eg["available_at_ms"]
            pq = evidence_qual.qualify_live_pin(
                lev,
                expiry_ms=expiry_ms,
                cutoff_ms=now_ms,
                max_age_ms=evidence_qual.DEFAULT_PIN_MAX_AGE_MS,
            )
            post_ok = pq.get("status") == evidence_qual.QUAL_ALIGNED and _post_es(pq.get("computed_at_ms"))
            diag["channels"]["E_GAMMA_PIN"] = {
                "status": pq.get("status"),
                "reason_codes": list(pq.get("reason_codes") or []),
                "post_es": bool(post_ok),
            }
            if post_ok:
                em = evidence_qual.finite_num(lev.get("expected_move_usd"))
                iv = evidence_qual.finite_num(lev.get("atm_iv_pct"))
                extra_parts = [f"pin={pq['pin']:.0f}"]
                if em is not None and em > 0:
                    extra_parts.append(f"em={em:.0f}")
                if iv is not None and iv > 0:
                    extra_parts.append(f"atm_iv={iv:.1f}%")
                out.append(
                    {
                        "ref_id": "E_GAMMA_PIN",
                        "channel": "pin_structure",
                        "source": str(pq["pin_source"]),
                        "expiry_ms": int(pq["expiry_ms"]),
                        "asof_ms": int(pq["computed_at_ms"]),
                        "available_at_ms": int(pq.get("available_at_ms") or pq["computed_at_ms"]),
                        "summary": f"{' '.join(extra_parts)} (computed_at_ms={pq['computed_at_ms']})",
                    }
                )
        else:
            diag["channels"]["E_GAMMA_PIN"] = {"status": "UNKNOWN", "reason_codes": ["pin_expiry_missing"], "post_es": False}

        rq = evidence_qual.qualify_expiry_realized_vol(eg.get("realized_vol"), cutoff_ms=now_ms)
        rv_post_ok = (
            rq.get("status") == evidence_qual.QUAL_ALIGNED
            and rq.get("reconstructed_offline") is not True
            and _post_es(rq.get("last_bar_end_ms"))
        )
        diag["channels"]["E_RV24"] = {
            "status": rq.get("status"),
            "reason_codes": list(rq.get("reason_codes") or []),
            "post_es": bool(rv_post_ok),
        }
        if rv_post_ok:
            out.append(
                {
                    "ref_id": "E_RV24",
                    "channel": "rv24_background",
                    "source": str(rq["source"]),
                    "asof_ms": int(rq["last_bar_end_ms"]),
                    "available_at_ms": int(rq.get("rv_available_at_ms") or rq["rv_computed_at_ms"]),
                    "summary": f"rv24={rq['rv_24h_pct']:.1f}% (last_bar_end_ms={rq['last_bar_end_ms']})",
                }
            )
        diag["qualified_count"] = len(out)
        if not out:
            diag["reason"] = str(source_error or "no_post_es_qualified_evidence")
        return out, diag

    if not isinstance(raw_source, Sequence):
        diag["reason"] = str(source_error or "invalid_evidence_source")
        diag["qualified_count"] = 0
        return [], diag
    seen_refs: set[str] = set()
    rejected: list[dict[str, str]] = []
    for item in raw_source:
        if not isinstance(item, Mapping):
            continue
        ref_id = evidence_qual.clean_text(item.get("ref_id"))
        channel = evidence_qual.clean_text(item.get("channel"))
        source = evidence_qual.clean_text(item.get("source"))
        summary = evidence_qual.clean_text(item.get("summary"))
        asof_ms = item.get("asof_ms")
        avail_ms = item.get("available_at_ms")
        if (
            ref_id is None
            or not _P5_REF_ID_RE.match(ref_id)
            or ref_id in seen_refs
            or channel not in _P5_CHANNEL_MAX_AGE_MS
            or not evidence_qual.is_valid_provenance_token(source)
            or summary is None
            or item.get("stale") is True
            or item.get("degraded") is True
            or item.get("cached_fallback") is True
            or item.get("compat_backfill_applied") is True
            or ("bar_complete" in item and item.get("bar_complete") is not True)
            or not _post_es(asof_ms)
            or int(asof_ms) > int(now_ms)
            or (int(now_ms) - int(asof_ms)) > _P5_CHANNEL_MAX_AGE_MS[channel]
        ):
            rejected.append({"ref_id": str(ref_id or "?"), "reason": "unqualified_or_stale_item"})
            continue
        if channel == "pin_structure":
            if source != evidence_qual.PIN_SOURCE or not evidence_qual.is_clock(expiry_ms) or item.get("expiry_ms") != int(expiry_ms):
                rejected.append({"ref_id": ref_id, "reason": "pin_source_or_expiry_mismatch"})
                continue
        elif channel == "rv24_background":
            if source != evidence_qual.RV_SOURCE:
                rejected.append({"ref_id": ref_id, "reason": "rv_source_mismatch"})
                continue
        elif item.get("expiry_ms") is not None and evidence_qual.is_clock(expiry_ms) and item.get("expiry_ms") != int(expiry_ms):
            rejected.append({"ref_id": ref_id, "reason": "expiry_mismatch"})
            continue
        if avail_ms is not None and (
            not evidence_qual.is_clock(avail_ms)
            or int(avail_ms) < int(asof_ms)
            or int(avail_ms) > int(now_ms)
        ):
            rejected.append({"ref_id": ref_id, "reason": "invalid_available_at_ms"})
            continue
        seen_refs.add(ref_id)
        entry: dict[str, Any] = {
            "ref_id": ref_id,
            "channel": channel,
            "source": str(source),
            "asof_ms": int(asof_ms),
            "available_at_ms": int(avail_ms if avail_ms is not None else asof_ms),
            "summary": summary,
        }
        if channel == "pin_structure":
            entry["expiry_ms"] = int(expiry_ms)  # type: ignore[arg-type]
        elif item.get("expiry_ms") is not None:
            entry["expiry_ms"] = int(item["expiry_ms"])
        out.append(entry)
    if rejected:
        diag["rejected"] = rejected
    diag["qualified_count"] = len(out)
    if not out:
        diag["reason"] = str(source_error or ("all_items_rejected" if rejected else "no_post_es_qualified_evidence"))
    return out, diag


def qualify_p5_incremental_evidence(
    raw_source: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None,
    *,
    es_fill_at_ms: int | None,
    now_ms: int,
    expiry_ms: int | None = None,
) -> list[dict[str, Any]]:
    """Qualify post-ES incremental evidence using evidence_qual@1; raw strings never qualify."""
    items, _ = qualify_p5_incremental_evidence_with_diag(
        raw_source,
        es_fill_at_ms=es_fill_at_ms,
        now_ms=now_ms,
        expiry_ms=expiry_ms,
    )
    return items


def _fetch_incremental_market_context_detailed(
    *,
    snapshots_jsonl: Path | str | None = None,
    public_client: Any | None = None,
    es_fill_at_ms: int | None = None,
    expiry_ms: int | None = None,
    now_ms: int | None = None,
    clock_ms: Callable[[], int] | None = None,
    enabled: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Direct objective fetch of post-ES incremental evidence (snapshots.jsonl flow + Deribit pin/RV24) without Workbench."""

    def _eval_now() -> int:
        if now_ms is not None:
            return int(now_ms)
        if clock_ms is not None:
            return int(clock_ms())
        return int(time.time() * 1000)

    if not enabled or (not snapshots_jsonl and public_client is None):
        items, diag = qualify_p5_incremental_evidence_with_diag(
            None,
            es_fill_at_ms=es_fill_at_ms,
            now_ms=_eval_now(),
            expiry_ms=expiry_ms,
            source_ok=False,
            source_error="incremental_evidence_disabled",
        )
        diag["prequalified"] = True
        diag["source_mode"] = "direct_objective"
        return items, diag

    pre_now = _eval_now()
    source_errors: dict[str, str] = {}
    m_ctx: dict[str, Any] = {}
    if snapshots_jsonl:
        snap_path = Path(snapshots_jsonl)
        if snap_path.is_file():
            try:
                loaded_ctx = fact_context.latest_from_jsonl(snap_path, pre_now)
                if isinstance(loaded_ctx, Mapping):
                    m_ctx = dict(loaded_ctx)
            except Exception as exc:
                source_errors["spot_flow"] = f"{type(exc).__name__}:{exc}"[:160]
        else:
            source_errors["spot_flow"] = "snapshots_jsonl_missing"

    eg_view: dict[str, Any] = {}
    if public_client is not None:
        fetched_eg, eg_err = market_snap.collect_direct_expiry_gamma(
            public_client,
            expiry_ms=expiry_ms,
            now_ms=pre_now,
            clock_ms=clock_ms or (lambda: int(time.time() * 1000)),
        )
        if isinstance(fetched_eg, Mapping):
            eg_view = dict(fetched_eg)
        if eg_err:
            source_errors["expiry_gamma"] = str(eg_err)[:160]

    # Refresh wall clock strictly AFTER all I/O completes (V2.2.6 P1-1 parity).
    post_now = _eval_now()
    if m_ctx:
        snap_ts = m_ctx.get("snapshot_ts_ms")
        if not evidence_qual.is_clock(snap_ts):
            m_ctx = {}
            source_errors["spot_flow"] = "snapshots_jsonl_empty_or_unusable"
        elif int(snap_ts) > post_now:
            m_ctx = {}
            source_errors["spot_flow"] = "future_snapshot_ts_ms"

    raw_source: dict[str, Any] | None = (
        {"market_context": m_ctx, "expiry_gamma": eg_view}
        if (m_ctx or eg_view)
        else None
    )
    src_err_str = "; ".join(f"{k}:{v}" for k, v in sorted(source_errors.items())) if source_errors else None
    items, diag = qualify_p5_incremental_evidence_with_diag(
        raw_source,
        es_fill_at_ms=es_fill_at_ms,
        now_ms=post_now,
        expiry_ms=expiry_ms,
        source_ok=bool(m_ctx or eg_view),
        source_error=src_err_str if not (m_ctx or eg_view) else None,
    )
    diag["prequalified"] = True
    diag["source_mode"] = "direct_objective"
    if source_errors:
        diag["source_errors"] = source_errors
    return items, diag


def _fetch_incremental_market_context(
    *,
    snapshots_jsonl: Path | str | None = None,
    public_client: Any | None = None,
    es_fill_at_ms: int | None = None,
    expiry_ms: int | None = None,
    now_ms: int | None = None,
    clock_ms: Callable[[], int] | None = None,
    enabled: bool = True,
) -> list[dict[str, Any]]:
    """Direct objective fetch of qualified post-ES market context (flow/gamma/rv24) beyond raw spot touch."""
    items, _ = _fetch_incremental_market_context_detailed(
        snapshots_jsonl=snapshots_jsonl,
        public_client=public_client,
        es_fill_at_ms=es_fill_at_ms,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        clock_ms=clock_ms,
        enabled=enabled,
    )
    return items


def _latest_episode_review_evidence(hand_dir: Path, episode_id: str) -> dict[str, Any] | None:
    reviews_dir = hand_dir / "reviews"
    if not reviews_dir.is_dir():
        return None
    best: dict[str, Any] | None = None
    best_key = (-1, "")
    for ev_path in reviews_dir.glob("rev_*/evidence.json"):
        try:
            doc = json.loads(ev_path.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(doc, Mapping) or doc.get("exec_episode_id") != episode_id:
            continue
        dec_ms = doc.get("decided_at_ms")
        if type(dec_ms) is not int:
            continue
        cand_key = (dec_ms, str(doc.get("review_id") or ev_path.parent.name))
        if cand_key > best_key:
            best_key = cand_key
            best = dict(doc)
    return best


def _recent_identical_stale_event(
    hand_dir: Path,
    *,
    exc: Exception,
    now_ms: int,
    dedupe_ms: int = DEFAULT_STALE_STATUS_DEDUPE_MS,
) -> bool:
    ev_dir = hand_dir / "events"
    if not ev_dir.is_dir():
        return False
    target_err = f"{type(exc).__name__}:{exc}"[:240]
    for ev_path in ev_dir.glob("hold_fail_*.json"):
        try:
            doc = json.loads(ev_path.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(doc, Mapping) or doc.get("kind") != "HOLD_REVIEW_FAILED":
            continue
        rec_ms = doc.get("recorded_at_ms")
        body = doc.get("body") if isinstance(doc.get("body"), Mapping) else {}
        if (
            type(rec_ms) is int
            and (now_ms - rec_ms) < dedupe_ms
            and body.get("stage") == "stale_exec_status"
            and str(body.get("error") or "") == target_err
        ):
            return True
    return False


def review_active_episode(
    *,
    episode: contracts.EpisodeState,
    hand_dir: Path,
    index_points: Sequence[tuple[int, float | Decimal]],
    llm_config: Mapping[str, Any],
    spot_usd: Decimal,
    qualified_evidence: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    evidence_diag: Mapping[str, Any] | None = None,
    extra_evidence_summary: str = "",
    clock: Callable[[], int] | None = None,
    recheck_episode: Callable[[], contracts.EpisodeState | None] | None = None,
    respect_cadence: bool = False,
    cooldown_ms: int = DEFAULT_HOLD_REVIEW_COOLDOWN_MS,
) -> dict[str, Any]:
    """Run one typed P5 hold review for an active episode and write its P5 hand event."""
    if episode.cashflow_settled or episode.exit_latched or getattr(episode, "short_liability_cleared", False):
        return {"status": "SKIPPED_TERMINAL", "episode_id": episode.episode_id}
    lock_cm = seal.hand_exclusive_lock(hand_dir / "reviews", timeout_s=0.0)
    try:
        lock_cm.__enter__()
    except BlockingIOError:
        return {"status": "HOLD_REVIEW_BUSY", "episode_id": episode.episode_id, "hand_id": hand_dir.name}
    try:
        return _review_active_episode_locked(
            episode=episode,
            hand_dir=hand_dir,
            index_points=index_points,
            llm_config=llm_config,
            spot_usd=spot_usd,
            qualified_evidence=qualified_evidence,
            evidence_diag=evidence_diag,
            extra_evidence_summary=extra_evidence_summary,
            clock=clock,
            recheck_episode=recheck_episode,
            respect_cadence=respect_cadence,
            cooldown_ms=cooldown_ms,
        )
    finally:
        lock_cm.__exit__(None, None, None)


def _review_active_episode_locked(
    *,
    episode: contracts.EpisodeState,
    hand_dir: Path,
    index_points: Sequence[tuple[int, float | Decimal]],
    llm_config: Mapping[str, Any],
    spot_usd: Decimal,
    qualified_evidence: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    evidence_diag: Mapping[str, Any] | None = None,
    extra_evidence_summary: str = "",
    clock: Callable[[], int] | None = None,
    recheck_episode: Callable[[], contracts.EpisodeState | None] | None = None,
    respect_cadence: bool = False,
    cooldown_ms: int = DEFAULT_HOLD_REVIEW_COOLDOWN_MS,
) -> dict[str, Any]:
    now_ms = int((clock or (lambda: time.time_ns() // 1_000_000))())
    review_id = seal.identity("rev", episode.episode_id, hand_dir.name, now_ms)
    try:
        sealed = seal.verify_sealed_hand_decision(hand_dir, expected_dossier_id=episode.dossier_id)
    except Exception as exc:
        return _record_hold_review_failure(
            hand_dir,
            episode=episode,
            review_id=review_id,
            stage="sealed_evidence_verify",
            exc=exc,
            now_ms=now_ms,
        )
    cond_plan = sealed["condition_plan"] or {}
    c_text, frozen_c_ids = seal.extract_frozen_c_ids(cond_plan.get("accepted_conditions"))
    cond_sha = str(sealed["condition_sha256"])

    es_fill_ms = episode.m1_entry_at_ms or episode.entry_closed_at_ms
    if spot_usd <= contracts.ZERO or not index_points:
        return _record_hold_review_failure(
            hand_dir,
            episode=episode,
            review_id=review_id,
            stage="incomplete_evidence",
            exc=ValueError("empty_or_invalid_market_index_data"),
            now_ms=now_ms,
        )
    position_scope = _position_scope(episode)
    if position_scope == "POST_ES_POSITION":
        touch_eval = evaluate_post_es_touch(
            side=episode.side,
            short_strike_usd=episode.short_strike_usd,
            es_fill_at_ms=es_fill_ms,
            index_points=index_points,
        )
        if touch_eval.get("status") == "UNKNOWN":
            return _record_hold_review_failure(
                hand_dir,
                episode=episode,
                review_id=review_id,
                stage="incomplete_evidence",
                exc=ValueError(str(touch_eval.get("reason") or "post_es_touch_unknown")),
                now_ms=now_ms,
            )
    else:
        touch_eval = {"status": "PRE_ES_UNFILLED", "qualified": False}

    def _run_live_recheck(stage_on_change: str) -> dict[str, Any] | None:
        if recheck_episode is None:
            return None
        recheck_now = int((clock or (lambda: time.time_ns() // 1_000_000))())
        try:
            latest_ep = recheck_episode()
        except StaleExecStatusError as exc:
            return _record_hold_review_failure(
                hand_dir,
                episode=episode,
                review_id=review_id,
                stage="stale_exec_status",
                exc=exc,
                now_ms=recheck_now,
            )
        except Exception as exc:
            return _record_hold_review_failure(
                hand_dir,
                episode=episode,
                review_id=review_id,
                stage=stage_on_change,
                exc=exc,
                now_ms=recheck_now,
            )
        if (
            latest_ep is None
            or latest_ep.cashflow_settled
            or latest_ep.exit_latched
            or getattr(latest_ep, "short_liability_cleared", False)
            or latest_ep.episode_id != episode.episode_id
            or latest_ep.hand_id != episode.hand_id
            or latest_ep.dossier_id != episode.dossier_id
            or _position_scope(latest_ep) != position_scope
        ):
            reason = (
                "episode_cleared_or_settled"
                if latest_ep is None or latest_ep.cashflow_settled or getattr(latest_ep, "short_liability_cleared", False)
                else (
                    f"episode_exit_latched:{latest_ep.exit_latch_reason}"
                    if latest_ep.exit_latched
                    else (
                        f"episode_switched:{latest_ep.episode_id}"
                        if latest_ep.episode_id != episode.episode_id or latest_ep.hand_id != episode.hand_id
                        else f"position_scope_changed:{_position_scope(latest_ep)}"
                    )
                )
            )
            return _record_hold_review_failure(
                hand_dir,
                episode=episode,
                review_id=review_id,
                stage=stage_on_change,
                exc=ValueError(reason),
                now_ms=recheck_now,
            )
        return None

    # Pre-POST applicability & freshness guard: re-verify live status right before invoking the model.
    pre_fail = _run_live_recheck("pre_post_status_changed")
    if pre_fail is not None:
        return pre_fail

    if (
        isinstance(evidence_diag, Mapping)
        and evidence_diag.get("prequalified") is True
        and evidence_diag.get("es_fill_at_ms") == es_fill_ms
        and evidence_diag.get("now_ms") == now_ms
        and isinstance(qualified_evidence, Sequence)
        and not isinstance(qualified_evidence, (str, bytes, bytearray))
    ):
        qualified_items = [dict(it) for it in qualified_evidence if isinstance(it, Mapping)]
        merged_diag = {k: v for k, v in evidence_diag.items() if k != "prequalified"}
    else:
        src_ok_arg = evidence_diag.get("source_ok") if isinstance(evidence_diag, Mapping) else None
        src_err_arg = str(evidence_diag.get("source_error") or "") if isinstance(evidence_diag, Mapping) else None
        qualified_items, computed_diag = qualify_p5_incremental_evidence_with_diag(
            qualified_evidence,
            es_fill_at_ms=es_fill_ms,
            now_ms=now_ms,
            expiry_ms=episode.expiry_ms,
            source_ok=src_ok_arg,
            source_error=src_err_arg or None,
        )
        merged_diag = dict(computed_diag)
        if isinstance(evidence_diag, Mapping):
            if not merged_diag.get("channels") and isinstance(evidence_diag.get("channels"), Mapping) and evidence_diag["channels"]:
                merged_diag["channels"] = dict(evidence_diag["channels"])
            if not qualified_items and evidence_diag.get("reason"):
                merged_diag["reason"] = str(evidence_diag["reason"])
    has_qualified = bool(qualified_items)
    evidence_status = "QUALIFIED" if has_qualified else "EVIDENCE_UNAVAILABLE"
    all_qualified_refs = [it["ref_id"] for it in qualified_items]

    touch_now = touch_eval.get("status") == "CONFIRMED_TOUCHED"
    touch_witness_ts = (
        (touch_eval.get("witness_point") or {}).get("timestamp_ms")
        if touch_now and isinstance(touch_eval.get("witness_point"), Mapping)
        else None
    )
    if respect_cadence:
        ep_slot = _latest_episode_review_evidence(hand_dir, episode.episode_id)
        last_review_ms = ep_slot.get("decided_at_ms") if isinstance(ep_slot, Mapping) else None
        last_touch_status = ep_slot.get("touch_status") if isinstance(ep_slot, Mapping) else None
        last_tw_obj = ep_slot.get("touch_witness") if isinstance(ep_slot, Mapping) else None
        last_tw_ts = last_tw_obj.get("timestamp_ms") if isinstance(last_tw_obj, Mapping) else None
        last_refs = set(ep_slot.get("qualified_evidence_refs") or ()) if isinstance(ep_slot, Mapping) else set()
        has_new_refs = bool(set(all_qualified_refs) - last_refs)
        new_touch = bool(
            touch_now
            and (last_touch_status != "CONFIRMED_TOUCHED" or (touch_witness_ts is not None and touch_witness_ts != last_tw_ts))
        )
        eff_cooldown = max(0, int(cooldown_ms))
        cooldown_elapsed = (
            not isinstance(last_review_ms, int)
            or eff_cooldown == 0
            or (now_ms - last_review_ms) >= eff_cooldown
        )
        if not (cooldown_elapsed or new_touch or has_new_refs):
            return {
                "status": "SKIPPED_COOLDOWN",
                "episode_id": episode.episode_id,
                "hand_id": hand_dir.name,
                "last_review_at_ms": last_review_ms,
                "cooldown_ms": eff_cooldown,
                "remaining_ms": max(0, eff_cooldown - (now_ms - last_review_ms)),
            }
    clean_extra_ev = str(extra_evidence_summary or "").strip()
    if qualified_items:
        manifest_lines = [
            f"- [{it['ref_id']}] ({it['channel']} | source={it['source']} | asof_ms={it['asof_ms']}): {it['summary']}"
            for it in qualified_items
        ]
        inc_facts_text = "\n".join(manifest_lines)
    else:
        inc_facts_text = (
            "UNAVAILABLE (only spot/index path observed; independent qualified post-ES C-clause evidence "
            "unavailable — cannot authorize discretionary REVOKE solely from spot/touch)."
        )
    obs_note = f"\nUnverified Observational Note (non-authoritative):\n{clean_extra_ev}\n" if clean_extra_ev else ""
    valid_ids_str = ", ".join(sorted(frozen_c_ids)) if frozen_c_ids else "NONE"
    prompt_body = (
        f"Episode: {episode.episode_id} ({episode.short_instrument} / {episode.long_instrument})\n"
        f"Side: {episode.side}, Short Strike: {episode.short_strike_usd}, Spot: {spot_usd}\n"
        f"Position Scope: {position_scope}, Touch Status: {touch_eval['status']}\n"
        f"Original C Clauses (Valid IDs: {valid_ids_str}):\n{c_text or 'NONE'}\n"
        f"Qualified Post-ES Incremental Evidence:\n{inc_facts_text}\n"
        f"{obs_note}"
    )
    input_bytes = prompt_body.encode("utf-8")
    input_sha = seal.sha(input_bytes)
    endpoint = instruction.responses_endpoint(str(llm_config["endpoint"]))
    request_payload = {
        "verdict_interface": instruction.HOLD_INTERFACE,
        "review_id": review_id,
        "review_cutoff_ms": now_ms,
        "model": str(llm_config["model"]),
        "endpoint": endpoint,
        "parameters": {
            "reasoning_effort": str(llm_config.get("reasoning_effort", "high")),
            "max_tokens": int(llm_config.get("max_tokens", 32_768)),
        },
        "messages": [
            {"role": "system", "content": HOLD_SYSTEM_PROMPT},
            {"role": "user", "content": prompt_body},
        ],
        "metadata": {"review_id": review_id, "episode_id": episode.episode_id, "hand_id": hand_dir.name},
    }
    wire_body = instruction.hold_request_body(request_payload)
    request_payload["body_sha256"] = transport.digest(wire_body)

    ev_dir = hand_dir / "events"
    rev_dir = hand_dir / "reviews" / seal.key(review_id)
    try:
        reply = instruction.post_response(
            request_payload,
            str(llm_config.get("api_key") or ""),
            timeout=float(llm_config.get("hold_timeout_s", llm_config.get("timeout_s", transport.DEFAULT_TIMEOUT_S))),
            idle_timeout=float(llm_config.get("idle_timeout_s", transport.DEFAULT_IDLE_TIMEOUT_S)),
            receipt_clock=clock or (lambda: time.time_ns() // 1_000_000),
        )
        raw_reply_bytes = str(reply.get("text") or "").encode("utf-8")
        verdict, detail = instruction.reduce_hold_response(instruction.unwrap_terminal_response(reply["text"]))
    except Exception as exc:
        return _record_hold_review_failure(
            hand_dir,
            episode=episode,
            review_id=review_id,
            stage="llm_delivery",
            exc=exc,
            now_ms=int((clock or (lambda: time.time_ns() // 1_000_000))()),
        )

    fin_ms = max(now_ms, int((clock or (lambda: time.time_ns() // 1_000_000))()))
    common_ev_meta = {
        "input_sha256": input_sha,
        "new_qualified_data_present": has_qualified,
        "evidence_status": evidence_status,
        "qualified_evidence_refs": all_qualified_refs,
        "evidence_diag": merged_diag,
    }

    def _persist_review_and_event(
        ev_id: str,
        ev_payload: Mapping[str, Any],
        *,
        ev_refs: list[str],
        ev_items: list[dict[str, Any]],
        ev_sha: str | None = None,
    ) -> None:
        evidence_doc = {
            "schema": "p5_hold_review_evidence@1",
            "review_id": review_id,
            "dossier_id": episode.dossier_id,
            "hand_id": hand_dir.name,
            "p5_episode_id": episode.p5_episode_id,
            "exec_episode_id": episode.episode_id,
            "position_scope": position_scope,
            "verdict": verdict,
            "input_sha256": input_sha,
            "condition_sha256": cond_sha,
            "es_fill_at_ms": es_fill_ms,
            "review_cutoff_ms": now_ms,
            "decided_at_ms": fin_ms,
            "touch_status": touch_eval.get("status"),
            "touch_witness": touch_eval.get("witness_point"),
            "new_qualified_data_present": has_qualified,
            "evidence_status": evidence_status,
            "qualified_evidence_refs": ev_refs,
            "qualified_evidence": ev_items,
            "evidence_diag": merged_diag,
            "evidence_sha256": ev_sha,
        }
        with seal.hand_exclusive_lock(hand_dir, timeout_s=5.0):
            _atomic_write_bytes(rev_dir / "input.md", input_bytes)
            _atomic_write_json(rev_dir / "request.json", request_payload)
            _atomic_write_bytes(rev_dir / "response.raw", raw_reply_bytes)
            _atomic_write_json(rev_dir / "evidence.json", evidence_doc)
            _atomic_write_json(ev_dir / f"{ev_id}.json", ev_payload)

    # Post-LLM applicability & freshness guard before persisting any HOLD, UNKNOWN, or REVOKE decision.
    post_fail = _run_live_recheck("post_llm_status_changed")
    if post_fail is not None:
        return post_fail

    if verdict == "HOLD":
        ev_id = f"hold_{review_id}_{fin_ms}"
        hold_verified = not (position_scope == "POST_ES_POSITION" and not has_qualified)
        _persist_review_and_event(
            ev_id,
            {
                "event_id": ev_id,
                "kind": "AI_HOLD",
                "episode_id": episode.p5_episode_id,
                "decided_at_ms": fin_ms,
                "recorded_at_ms": fin_ms,
                "body": {
                    "review_id": review_id,
                    "verdict": "HOLD",
                    **common_ev_meta,
                    "hold_verified": hold_verified,
                    **detail,
                },
            },
            ev_refs=all_qualified_refs,
            ev_items=qualified_items,
        )
        return {
            "status": "AI_HOLD" if hold_verified else "AI_HOLD_UNVERIFIED_EVIDENCE",
            "review_id": review_id,
            "verdict": "HOLD",
            "hold_verified": hold_verified,
            "evidence_status": evidence_status,
        }

    if verdict == "UNKNOWN":
        ev_id = f"unknown_{review_id}_{fin_ms}"
        _persist_review_and_event(
            ev_id,
            {
                "event_id": ev_id,
                "kind": "AI_HOLD_UNKNOWN",
                "episode_id": episode.p5_episode_id,
                "decided_at_ms": fin_ms,
                "recorded_at_ms": fin_ms,
                "body": {"review_id": review_id, "verdict": "UNKNOWN", **common_ev_meta, **detail},
            },
            ev_refs=all_qualified_refs,
            ev_items=qualified_items,
        )
        return {
            "status": "AI_HOLD_UNKNOWN",
            "review_id": review_id,
            "verdict": "UNKNOWN",
            "evidence_status": evidence_status,
        }

    # REVOKE: strict dual-proof + qualified post-ES evidence + frozen-C clause binding
    ev_id = f"revoke_{review_id}_{fin_ms}"
    affected_upper = [str(x).strip().upper() for x in (detail.get("affected_conditions") or ()) if str(x).strip()]
    c_ids_valid = bool(frozen_c_ids) and bool(affected_upper) and set(affected_upper).issubset(frozen_c_ids)
    c_basis_text = str((detail.get("key_facts") or {}).get("c_basis") or "").strip()
    cited_refs = [
        item["ref_id"]
        for item in qualified_items
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(item['ref_id'])}(?![A-Za-z0-9_])", c_basis_text)
    ]
    cited_items = [it for it in qualified_items if it["ref_id"] in cited_refs]
    tw = touch_eval.get("witness_point") if isinstance(touch_eval.get("witness_point"), Mapping) else None
    tw_ts = tw.get("timestamp_ms") if isinstance(tw, Mapping) else None
    touch_pre_expiry = isinstance(tw_ts, int) and 0 < tw_ts < int(episode.expiry_ms) and tw_ts <= now_ms
    common_body = {
        "review_id": review_id,
        **common_ev_meta,
        "affected_conditions": affected_upper or detail["affected_conditions"],
        "public_reply": detail["public_reply"],
        "key_facts": detail["key_facts"],
    }
    ev_refs_persisted = all_qualified_refs
    ev_items_persisted = qualified_items
    ev_sha_persisted: str | None = None
    if (
        position_scope == "POST_ES_POSITION"
        and touch_eval.get("status") == "CONFIRMED_TOUCHED"
        and touch_pre_expiry
        and bool(qualified_items)
        and c_ids_valid
        and bool(c_basis_text)
        and bool(cited_refs)
        and isinstance(es_fill_ms, int)
        and es_fill_ms > 0
    ):
        auth_obj: dict[str, Any] = {
            "version": "live_revoke_auth@1",
            "authorized": True,
            "dossier_id": episode.dossier_id,
            "hand_id": hand_dir.name,
            "p5_episode_id": episode.p5_episode_id,
            "review_id": review_id,
            "input_sha256": input_sha,
            "condition_sha256": cond_sha,
            "c_ids": affected_upper,
            "auth_context_ref": f"reviews/{seal.key(review_id)}",
            "scope": "POST_ES_POSITION",
            "path": "POST_ES_DISCRETIONARY",
            "exec_episode_id": episode.episode_id,
            "es_fill_at_ms": es_fill_ms,
            "review_cutoff_ms": now_ms,
            "touch_status": "CONFIRMED_TOUCHED",
            "touch_witness": touch_eval["witness_point"],
            "qualified_evidence_refs": cited_refs,
            "qualified_evidence": cited_items,
        }
        ev_sha_persisted = seal.p5_revoke_evidence_digest(auth_obj)
        auth_obj["evidence_sha256"] = ev_sha_persisted
        ev_refs_persisted = cited_refs
        ev_items_persisted = cited_items
        body = {
            **common_body,
            "shadow_action": "REVOKE_DISCRETIONARY",
            "protocol_status": "DISCRETIONARY_REVOKE",
            "discretionary_revoke_attribution": "VERIFIED",
            "revoke_authorization": auth_obj,
        }
        auth_status = "AI_REVOKE_AUTHORIZED"
    elif position_scope == "PRE_ES_ENTRY" and c_ids_valid:
        body = {
            **common_body,
            "shadow_action": "REVOKE_DISCRETIONARY",
            "protocol_status": "DISCRETIONARY_REVOKE",
            "discretionary_revoke_attribution": "VERIFIED",
            "revoke_authorization": {
                "version": "live_revoke_auth@1",
                "authorized": True,
                "dossier_id": episode.dossier_id,
                "hand_id": hand_dir.name,
                "p5_episode_id": episode.p5_episode_id,
                "review_id": review_id,
                "input_sha256": input_sha,
                "condition_sha256": cond_sha,
                "c_ids": affected_upper,
                "auth_context_ref": f"reviews/{seal.key(review_id)}",
                "scope": "PRE_ES_ENTRY",
                "path": "PRE_ES_ENTRY",
                "exec_episode_id": episode.episode_id,
            },
        }
        auth_status = "AI_REVOKE_PRE_ES_HALT"
    else:
        if position_scope == "POST_ES_POSITION":
            if touch_eval.get("status") != "CONFIRMED_TOUCHED" or not touch_pre_expiry:
                unver_reason = "short_strike_touch_unconfirmed"
            elif not qualified_items:
                unver_reason = "missing_qualified_c_clause_evidence"
            elif not c_ids_valid:
                unver_reason = "affected_condition_not_in_frozen_c"
            else:
                unver_reason = "c_basis_missing_qualified_ref"
        else:
            unver_reason = "affected_condition_not_in_frozen_c"
        body = {
            **common_body,
            "shadow_action": "REVOKE_UNVERIFIED_ATTRIBUTION",
            "protocol_status": "DISCRETIONARY_REVOKE_UNVERIFIED",
            "discretionary_revoke_attribution": "UNVERIFIED",
            "touch_status": touch_eval.get("status"),
            "unverified_reason": unver_reason,
        }
        auth_status = "AI_REVOKE_UNVERIFIED"

    _persist_review_and_event(
        ev_id,
        {
            "event_id": ev_id,
            "kind": "AI_REVOKE",
            "episode_id": episode.p5_episode_id,
            "decided_at_ms": fin_ms,
            "recorded_at_ms": fin_ms,
            "observed_at_ms": fin_ms,
            "body": body,
        },
        ev_refs=ev_refs_persisted,
        ev_items=ev_items_persisted,
        ev_sha=ev_sha_persisted,
    )
    return {"status": auth_status, "review_id": review_id, "verdict": "REVOKE"}


def _episode_from_public_status(
    status_path: Path,
    *,
    now_ms: int | None = None,
    max_age_ms: int = DEFAULT_MAX_STATUS_AGE_MS,
) -> contracts.EpisodeState | None:
    """Reconstruct read-only EpisodeState from Coordinator `public_status.json` (`0o644`) after freshness validation."""
    doc = json.loads(status_path.read_bytes().decode("utf-8"))
    if not isinstance(doc, Mapping):
        raise StaleExecStatusError("public_status_not_mapping")
    if str(doc.get("health") or "").upper() == "STALE":
        raise StaleExecStatusError("status_marked_stale")
    ref_now = int(now_ms if now_ms is not None else time.time() * 1000)
    doc_limit = doc.get("stale_after_ms")
    caller_limit = max(1, int(max_age_ms))
    eff_limit = (
        min(caller_limit, int(doc_limit))
        if (type(doc_limit) is int and doc_limit > 0)
        else caller_limit
    )
    fresh = contracts.evaluate_exec_status_freshness(
        doc,
        now_ms=ref_now,
        default_stale_after_ms=DEFAULT_MAX_STATUS_AGE_MS,
        max_age_ms=eff_limit,
        max_facts_age_ms=eff_limit,
        require_active_facts=True,
    )
    if not fresh["ok"]:
        raise StaleExecStatusError(str(fresh.get("reason") or "stale_exec_status"))
    active = doc.get("active_episode")
    if not isinstance(active, Mapping):
        return None
    D = contracts.D
    m1 = active.get("m1_status") if isinstance(active.get("m1_status"), Mapping) else {}
    tp = active.get("tp") if isinstance(active.get("tp"), Mapping) else {}
    raw_interval = m1.get("check_interval_ms")
    matched_qty = D(str(active.get("matched_qty_btc") or "0"))
    es_filled = D(str(active.get("es_filled_btc") or "0"))
    ep_obj = contracts.EpisodeState(
        episode_id=str(active["episode_id"]),
        env=str(active.get("env") or ""),
        subaccount_id=str(doc.get("subaccount_id") or ""),
        dossier_id=str(active["dossier_id"]),
        hand_id=str(active["hand_id"]),
        p5_episode_id=str(active.get("p5_episode_id") or ""),
        side=str(active["side"]),
        short_instrument=str(active["short_instrument"]),
        long_instrument=str(active["long_instrument"]),
        short_strike_usd=D(str(active["short_strike_usd"])),
        long_strike_usd=D(str(active["long_strike_usd"])),
        expiry_ms=int(active["expiry_ms"]),
        contract_hash="",
        phase=contracts.LifecyclePhase(str(active["phase"])),
        created_at_ms=int(active["created_at_ms"]),
        decided_at_ms=int(active.get("decided_at_ms") or 0),
        link_recorded_at_ms=int(active.get("link_recorded_at_ms") or 0),
        auth_epoch=int(active.get("auth_epoch") or 0),
        target_qty_btc=D(str(active.get("target_qty_btc") or "0.1")),
        entry_spot_usd=D(str(active.get("entry_spot_usd") or "0")),
        entry_started_at_ms=active.get("entry_started_at_ms"),
        entry_halted=bool(active.get("entry_halted", False)),
        entry_halt_reason=active.get("entry_halt_reason"),
        entry_closed=bool(active.get("entry_closed", False)),
        entry_closed_at_ms=active.get("entry_closed_at_ms"),
        entry_closure_reason=active.get("entry_closure_reason"),
        matched_qty_btc=matched_qty,
        matched_net_credit_btc=D(str(active.get("matched_net_credit_btc") or "0")),
        unmatched_prot_qty_btc=D(str(active.get("unmatched_prot_qty_btc") or "0")),
        unmatched_prot_cost_btc=D(str(active.get("unmatched_prot_cost_btc") or "0")),
        tp_budget_total_btc=D(str(tp.get("budget_total_btc") or "0")),
        tp_cap_init_btc=D(str(tp.get("cap_init_btc") or "0")),
        exit_latched=bool(active.get("exit_latched", False)),
        exit_latch_reason=active.get("exit_latch_reason"),
        exit_started_at_ms=active.get("exit_started_at_ms"),
        short_liability_cleared=bool(active.get("short_liability_cleared", False)),
        inventory_cleared=bool(active.get("inventory_cleared", False)),
        cashflow_settled=bool(active.get("cashflow_settled", False)),
        terminal_outcome=active.get("terminal_outcome"),
        m1_invalidation=m1.get("invalidation"),
        m1_check_interval_ms=int(raw_interval) if isinstance(raw_interval, int) and raw_interval > 0 else 300_000,
        m1_entry_at_ms=m1.get("entry_at_ms"),
        m1_entry_index_usd=D(str(m1["entry_index_usd"])) if m1.get("entry_index_usd") is not None else None,
        m1_last_checked_at_ms=m1.get("last_checked_at_ms"),
        m1_triggered_at_ms=m1.get("triggered_at_ms"),
    )
    if es_filled > contracts.ZERO:
        object.__setattr__(ep_obj, "es_filled_btc", es_filled)
    return ep_obj


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="xxproject V2.2 isolated P5 hold reviewer")
    parser.add_argument("--exec-status", default=None)
    parser.add_argument("--exec-db", default=None)
    parser.add_argument("--dossier-root", required=True)
    parser.add_argument("--cooldown-file", default=os.environ.get("ASTRA_DERIBIT_COOLDOWN_FILE"))
    parser.add_argument("--deribit-base-url", default=None)
    parser.add_argument(
        "--snapshots-jsonl",
        default=os.environ.get("ASTRA_WORKBENCH_SNAPSHOTS_JSONL") or "/var/lib/xxproject/signal_native/logs/snapshots.jsonl",
    )
    parser.add_argument("--no-incremental-evidence", action="store_true")
    parser.add_argument("--max-status-age-ms", type=int, default=DEFAULT_MAX_STATUS_AGE_MS)
    parser.add_argument(
        "--cooldown-ms",
        type=int,
        default=None,
    )
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--allow-pre-es", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.cooldown_ms is None:
        raw_cd = os.environ.get("ASTRA_HOLD_REVIEW_COOLDOWN_MS")
        if raw_cd is not None and raw_cd.strip() != "":
            try:
                args.cooldown_ms = int(raw_cd.strip())
            except ValueError as exc:
                raise ValueError(f"invalid_ASTRA_HOLD_REVIEW_COOLDOWN_MS:{raw_cd!r}") from exc
        else:
            args.cooldown_ms = DEFAULT_HOLD_REVIEW_COOLDOWN_MS
    if int(args.cooldown_ms) < 0:
        raise ValueError(f"negative_cooldown_ms_forbidden:{args.cooldown_ms}")

    recheck_fn: Callable[[], contracts.EpisodeState | None]
    if args.exec_status or not args.exec_db:
        status_path = Path(args.exec_status or "/var/lib/xxproject/execution/public_status.json")
        if not status_path.is_file():
            print(json.dumps({"status": "NO_EXEC_STATUS", "exec_status": str(status_path)}, ensure_ascii=False))
            return 0
        recheck_fn = lambda: _episode_from_public_status(status_path, max_age_ms=int(args.max_status_age_ms))
        try:
            ep = recheck_fn()
        except (StaleExecStatusError, ValueError, json.JSONDecodeError, OSError) as exc:
            try:
                raw_st = json.loads(status_path.read_bytes().decode("utf-8"))
                act = raw_st.get("active_episode") if isinstance(raw_st, Mapping) else None
                if isinstance(act, Mapping) and act.get("dossier_id") and act.get("hand_id") and act.get("episode_id"):
                    stale_hand = Path(args.dossier_root) / "dossiers" / str(act["dossier_id"]) / "hands" / str(act["hand_id"])
                    if stale_hand.is_dir():
                        st_now = int(time.time() * 1000)
                        try:
                            with seal.hand_exclusive_lock(stale_hand / "reviews", timeout_s=0.0):
                                if not _recent_identical_stale_event(stale_hand, exc=exc, now_ms=st_now):
                                    st_ep = contracts.EpisodeState(
                                        episode_id=str(act["episode_id"]),
                                        env=str(act.get("env") or ""),
                                        subaccount_id=str(raw_st.get("subaccount_id") or ""),
                                        dossier_id=str(act["dossier_id"]),
                                        hand_id=str(act["hand_id"]),
                                        p5_episode_id=str(act.get("p5_episode_id") or ""),
                                        side=str(act.get("side") or "put"),
                                        short_instrument=str(act.get("short_instrument") or ""),
                                        long_instrument=str(act.get("long_instrument") or ""),
                                        short_strike_usd=contracts.D("0"),
                                        long_strike_usd=contracts.D("0"),
                                        expiry_ms=int(act.get("expiry_ms") or 0),
                                        contract_hash="",
                                        phase=contracts.LifecyclePhase.TP_MANAGED,
                                        created_at_ms=int(act.get("created_at_ms") or 0),
                                        decided_at_ms=int(act.get("decided_at_ms") or 0),
                                        link_recorded_at_ms=0,
                                        auth_epoch=0,
                                        target_qty_btc=contracts.D("0.1"),
                                        entry_spot_usd=contracts.D("0"),
                                    )
                                    _record_hold_review_failure(
                                        stale_hand,
                                        episode=st_ep,
                                        review_id=seal.identity("rev", st_ep.episode_id, stale_hand.name, st_now),
                                        stage="stale_exec_status",
                                        exc=exc,
                                        now_ms=st_now,
                                    )
                        except BlockingIOError:
                            pass
            except Exception:
                pass
            print(
                json.dumps(
                    {"status": "STALE_EXEC_STATUS", "reason": str(exc), "exec_status": str(status_path)},
                    ensure_ascii=False,
                )
            )
            return 0
    else:
        exec_db = Path(args.exec_db)
        if not exec_db.is_file():
            print(json.dumps({"status": "NO_EXEC_DB", "exec_db": str(exec_db)}, ensure_ascii=False))
            return 0
        try:
            from .astra_exec_store_v1 import ExecutionStore
        except ImportError:
            from astra_exec_store_v1 import ExecutionStore
        def _read_db_active() -> contracts.EpisodeState | None:
            st_ro = ExecutionStore(exec_db, read_only=True)
            try:
                return st_ro.get_active_episode()
            finally:
                st_ro.close()

        recheck_fn = _read_db_active
        ep = _read_db_active()

    try:
        from .astra_deribit_public_v1 import DeribitPublicClient, MAINNET_BASE_URL
    except ImportError:
        from astra_deribit_public_v1 import DeribitPublicClient, MAINNET_BASE_URL

    if ep is None or ep.cashflow_settled or ep.exit_latched or getattr(ep, "short_liability_cleared", False):
        print(json.dumps({"status": "IDLE"}, ensure_ascii=False))
        return 0

    hand_dir = Path(args.dossier_root) / "dossiers" / ep.dossier_id / "hands" / ep.hand_id
    if not (hand_dir / "decision.json").is_file():
        print(json.dumps({"status": "HAND_NOT_FOUND", "hand_id": ep.hand_id}, ensure_ascii=False))
        return 0

    if args.dry_run:
        print(json.dumps({"status": "DRY_RUN", "episode_id": ep.episode_id, "hand_id": ep.hand_id}, ensure_ascii=False))
        return 0

    if not args.allow_pre_es and _position_scope(ep) == "PRE_ES_ENTRY":
        print(
            json.dumps(
                {"status": "SKIPPED_PRE_ES", "episode_id": ep.episode_id, "hand_id": ep.hand_id},
                ensure_ascii=False,
            )
        )
        return 0

    llm_config = transport.load_llm_config_from_env()
    if not llm_config.get("endpoint"):
        print(json.dumps({"status": "LLM_UNCONFIGURED", "episode_id": ep.episode_id}, ensure_ascii=False))
        return 1

    client = DeribitPublicClient(
        base_url=args.deribit_base_url or MAINNET_BASE_URL,
        cooldown_path=args.cooldown_file,
    )
    fetch_now_ms = int(time.time() * 1000)
    es_fill_ref_ms = ep.m1_entry_at_ms or ep.entry_closed_at_ms
    chart_range = (
        "2d"
        if (isinstance(es_fill_ref_ms, int) and es_fill_ref_ms > 0 and (fetch_now_ms - es_fill_ref_ms) > (22 * 3_600_000))
        else "1d"
    )
    try:
        spot_usd = client.get_index_price("btc_usd")
        index_points = client.get_index_chart_data("btc_usd", chart_range)
        if spot_usd <= 0 or not index_points:
            raise ValueError("empty_or_invalid_deribit_index_data")
    except Exception as exc:
        fail_res = _record_hold_review_failure(
            hand_dir,
            episode=ep,
            review_id=seal.identity("rev", ep.episode_id, hand_dir.name, fetch_now_ms),
            stage="deribit_market_fetch",
            exc=exc,
            now_ms=fetch_now_ms,
        )
        print(json.dumps(fail_res, ensure_ascii=False))
        return 0

    qual_ev, ev_diag = _fetch_incremental_market_context_detailed(
        snapshots_jsonl=args.snapshots_jsonl,
        public_client=client,
        es_fill_at_ms=es_fill_ref_ms,
        expiry_ms=ep.expiry_ms,
        enabled=(not args.no_incremental_evidence),
    )
    res = review_active_episode(
        episode=ep,
        hand_dir=hand_dir,
        index_points=index_points,
        llm_config=llm_config,
        spot_usd=spot_usd,
        qualified_evidence=qual_ev,
        evidence_diag=ev_diag,
        recheck_episode=recheck_fn,
        respect_cadence=(not args.force) and int(args.cooldown_ms) > 0,
        cooldown_ms=int(args.cooldown_ms),
    )
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

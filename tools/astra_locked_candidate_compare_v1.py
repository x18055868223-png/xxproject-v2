"""Public follow-up view for one locked Astra underwriting candidate.

The module compares already-frozen points for the same candidate. It does not
call providers, choose a new side, update the store, run an LLM, or grant any
execution permission.
"""

from __future__ import annotations

from copy import deepcopy
import math
from typing import Any, Mapping, Sequence

if __package__:
    from .astra_workbench_reading_v1 import reading_value
    from . import astra_evidence_qual_v1 as evidence_qual
    from . import astra_lock_levels_v1 as lock_levels
    from . import astra_observation_replay_v1 as public_replay
    from . import astra_underwriting_real_replay_v20 as real_replay
    from . import astra_underwriting_v20 as core
    from . import astra_wpem_product_review_v1 as wpem_review
else:
    from astra_workbench_reading_v1 import reading_value
    import astra_evidence_qual_v1 as evidence_qual
    import astra_lock_levels_v1 as lock_levels
    import astra_observation_replay_v1 as public_replay
    import astra_underwriting_real_replay_v20 as real_replay
    import astra_underwriting_v20 as core
    import astra_wpem_product_review_v1 as wpem_review


SCHEMA = "locked_candidate_followup@1.0.0"

_CONTRACT_KEYS = (
    "venue",
    "underlying",
    "settlement_currency",
    "short_instrument",
    "long_instrument",
    "side",
    "quantity_btc",
    "expiry_ms",
)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    return value if isinstance(value, int) else None


def _dig(value: Mapping[str, Any], path: Sequence[str]) -> Any:
    current: Any = value
    for part in path:
        if not isinstance(current, Mapping) or part not in current:
            return None
        current = current[part]
    return current


def _point_snapshot(point: Mapping[str, Any]) -> Mapping[str, Any]:
    packet = _mapping(point.get("packet"))
    candidate = _mapping(point.get("candidate"))
    snapshot = packet.get("snapshot")
    if isinstance(snapshot, Mapping):
        return snapshot
    snapshot = candidate.get("snapshot")
    return snapshot if isinstance(snapshot, Mapping) else {}


def _contract_key(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    contract = _mapping(snapshot.get("contract"))
    return {key: contract.get(key) for key in _CONTRACT_KEYS}


def _point_id(point: Mapping[str, Any], snapshot: Mapping[str, Any]) -> Any:
    return point.get("point_id") or point.get("id") or point.get("store_point_id")


def _point_asof(point: Mapping[str, Any], snapshot: Mapping[str, Any]) -> int | None:
    packet = _mapping(point.get("packet"))
    return _int(_dig(snapshot, ("market", "valuation_ts_ms"))) or _int(_dig(packet, ("cutoff", "decision_asof_ms")))


def _point_recorded(point: Mapping[str, Any]) -> int | None:
    return _int(point.get("recorded_at_ms")) or _int(point.get("recorded_ms"))


def _public_packet(point: Mapping[str, Any]) -> dict[str, Any] | None:
    packet = _mapping(point.get("packet"))
    if not packet:
        return None
    raw_payload = _mapping(packet.get("raw_payload"))
    public_packet = {
        "schema": packet.get("schema"),
        "packet_hash": packet.get("packet_hash"),
        "identity": deepcopy(packet.get("identity")),
        "cutoff": deepcopy(packet.get("cutoff")),
        "valuation": deepcopy(packet.get("valuation")),
        "window": deepcopy(packet.get("window")),
        "risk": deepcopy(packet.get("risk")),
        "gaps": deepcopy(packet.get("gaps")),
        "replay": deepcopy(packet.get("replay")),
        "sources": {
            key: deepcopy(_mapping(packet.get("sources")).get(key))
            for key in ("record_ids", "clock_gaps", "manifest_clock_gaps", "acquisition_receipts", "raw_payload_hash")
        },
    }
    if raw_payload:
        public_packet["raw_payload"] = {
            "schema": raw_payload.get("schema"),
            "candidate": deepcopy(raw_payload.get("candidate")),
            "metadata": deepcopy(raw_payload.get("metadata")),
            "metadata_received_ts_ms": deepcopy(raw_payload.get("metadata_received_ts_ms")),
            "market": deepcopy(raw_payload.get("market")),
            "fee": deepcopy(raw_payload.get("fee")),
            "data_identity": deepcopy(raw_payload.get("data_identity")),
        }
    return public_replay.scrub_public(public_packet)


def _snapshot_candidate(point: Mapping[str, Any], snapshot: Mapping[str, Any]) -> dict[str, Any]:
    candidate = _mapping(point.get("candidate"))
    source = candidate if candidate else {"candidate_id": snapshot.get("candidate_id"), "snapshot": snapshot}
    allowed = {
        "candidate_id",
        "side",
        "status",
        "remaining_to_expiry_ms",
        "snapshot",
        "current_questions",
        "wpem_summary",
        "wpem_evidence",
        "review_display",
        "research_archive",
        "source_manifest",
    }
    public_candidate = {key: deepcopy(source[key]) for key in allowed if key in source}
    public_snapshot = _mapping(public_candidate.get("snapshot"))
    if public_snapshot:
        public_candidate["snapshot"] = {
            key: deepcopy(public_snapshot[key])
            for key in (
                "schema",
                "snapshot_id",
                "candidate_id",
                "contract",
                "data_identity",
                "fact_context",
                "market",
                "fee",
                "risk",
                "economics",
                "liability",
                "status",
                "gap_reasons",
                "execution_allowed",
            )
            if key in public_snapshot
        }
    return public_replay.scrub_public(public_candidate)


def _public_point(point: Mapping[str, Any], *, point_id: Any | None = None, include_raw: bool = True) -> dict[str, Any]:
    snapshot = _point_snapshot(point)
    return {
        "point_id": point_id if point_id is not None else _point_id(point, snapshot),
        "snapshot_id": snapshot.get("snapshot_id"),
        "asof_ms": _point_asof(point, snapshot),
        "recorded_at_ms": _point_recorded(point),
        **({"public_candidate": _snapshot_candidate(point, snapshot),
            "public_packet": _public_packet(point)} if include_raw else {"evidence_deferred": True}),
    }


def _format_value(value: Any, unit: str | None = None) -> str:
    if value is None:
        return "缺失"
    if isinstance(value, (int, float)) and unit in {"pct", "个百分点"}:
        text = f"{value:.3f}".rstrip("0").rstrip(".")
        if text == "-0":
            text = "0"
    elif isinstance(value, float):
        text = f"{value:.10g}"
    else:
        text = str(value)
    return f"{text} {unit}" if unit else text


def _fact(value: Any, *, unit: str | None, asof_ms: int | None, text_cn: str | None,
          meta: Mapping[str, Any], raw: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return {
        "text_cn": text_cn or _format_value(value, unit),
        "value": deepcopy(value),
        "unit": unit,
        "asof_ms": asof_ms,
        "meta": {key: deepcopy(item) for key, item in meta.items() if item is not None},
        "raw": public_replay.scrub_public(raw or {}),
    }


def _wire_fact(item: dict[str, Any] | None) -> dict[str, Any] | None:
    if item is None:
        return None
    out = {key: deepcopy(item.get(key)) for key in ("text_cn", "value", "unit", "asof_ms")}
    if item.get("stale") is True:
        out["stale"] = True
    if item.get("compat_backfill_applied"):
        out["compat_backfill_applied"] = True
        out["backfill_source"] = item.get("backfill_source")
    return out


def _meta_compatible(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    for key in ("semantic_key", "method", "product", "source", "window", "unit"):
        left = a.get(key)
        right = b.get(key)
        if left is None or right is None:
            return False
        if left != right:
            return False
    return True


def _numeric(value: Any) -> float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)) else None


def _change_cn(t0: dict[str, Any] | None, t1: dict[str, Any] | None) -> tuple[str, str]:
    if t0 is None and t1 is None:
        return "两端均缺失。", "missing"
    if t0 is None:
        return "基线未记录，后续首次出现；不按 0 计算。", "new_fact"
    if t1 is None:
        return "后续未记录；不按 0 计算。", "latest_missing"
    if t0.get("value") is None and t1.get("value") is None:
        return "两端该值均缺失；未把缺失当作保持不变。", "missing"
    if t0.get("value") is None:
        return "基线该值缺失，最近首次可读；不按 0 计算。", "new_fact"
    if t1.get("value") is None:
        return "最近该值缺失，不能判断原值是否保持。", "latest_missing"
    if t1.get("stale") is True:
        return "最近读数偏旧，不判未变。", "stale"
    if t0.get("compat_backfill_applied") or t1.get("compat_backfill_applied"):
        # Same reader on the same frozen market facts; the recomputed end has no retained
        # source clock and no routing qualification, so only the content is compared.
        left, right = _mapping(t0.get("meta")), _mapping(t1.get("meta"))
        if any(left.get(key) is None or left.get(key) != right.get(key)
               for key in ("semantic_key", "method", "source", "unit")):
            return "来源或读法不同；两端可读，但不给精确 delta。", "not_precise"
        if t0.get("value") == t1.get("value"):
            return "内容未变化（重算端由当时市场事实按同一读法得出，来源时点未留存）。", "unchanged"
        return "内容发生变化（重算端由当时市场事实按同一读法得出，来源时点未留存）；不推断支持强弱。", "changed"
    if not _meta_compatible(_mapping(t0.get("meta")), _mapping(t1.get("meta"))):
        return "来源、方法、产品、窗口或单位不同；两端可读，但不给精确 delta。", "not_precise"
    if t0.get("asof_ms") is not None and t0.get("asof_ms") == t1.get("asof_ms"):
        return "来源时钟未变化，不计为新增确认。", "same_clock"
    if t0.get("asof_ms") is None or t1.get("asof_ms") is None:
        return "来源时点未留存；两端原值可读，不给精确变化。", "not_precise"
    left = _numeric(t0.get("value"))
    right = _numeric(t1.get("value"))
    if left is not None and right is not None:
        delta = right - left
        if delta == 0:
            return "数值未变化。", "unchanged"
        direction = "增加" if delta > 0 else "减少"
        unit = t0.get('unit') or t1.get('unit')
        if unit == "pct" and abs(delta) < 0.001:
            return ("微增" if delta > 0 else "微降") + "（小于 0.001 个百分点）。", "changed"
        return f"{direction} {_format_value(abs(delta), '个百分点' if unit == 'pct' else unit)}。", "changed"
    if t0.get("value") == t1.get("value"):
        return "内容未变化。", "unchanged"
    return "内容发生变化；仅按原字段并列，不推断支持强弱。", "changed"


def _row(key: str, group: str, label_cn: str, t0: dict[str, Any] | None,
         t1: dict[str, Any] | None, meaning_cn: str) -> dict[str, Any]:
    change_cn, status = _change_cn(t0, t1)
    return {
        "key": key,
        "group": group,
        "label_cn": label_cn,
        "t0": _wire_fact(t0),
        "t1": _wire_fact(t1),
        "change_cn": change_cn,
        "meaning_cn": meaning_cn,
        "status": status,
        "raw": public_replay.scrub_public({
            "t0": _mapping(t0).get("raw") if t0 else None,
            "t1": _mapping(t1).get("raw") if t1 else None,
            "meta0": _mapping(t0).get("meta") if t0 else None,
            "meta1": _mapping(t1).get("meta") if t1 else None,
        }),
    }


def _spot(snapshot: Mapping[str, Any]) -> float | None:
    return _number(_dig(snapshot, ("economics", "valuation_spot_usd"))) or _number(_dig(snapshot, ("market", "reference_price_usd")))


def _quote_source_clock(snapshot: Mapping[str, Any]) -> int | None:
    quote = _mapping(_dig(snapshot, ("market", "quote")))
    times = [
        value for value in (_mapping(quote.get("exchange_times_ms")) or {}).values()
        if isinstance(value, int) and not isinstance(value, bool)
    ]
    if times:
        return max(times)
    return None


def _distance_fact(snapshot: Mapping[str, Any], boundary: Any, kind: str) -> dict[str, Any] | None:
    contract = _mapping(snapshot.get("contract"))
    quote = _mapping(_dig(snapshot, ("market", "quote")))
    distance = core.signed_boundary_distance(
        contract.get("side"),
        _spot(snapshot),
        boundary,
        boundary_kind=kind,
    )
    if distance is None:
        return None
    key = f"liability.{kind}_distance_pct"
    return _fact(
        distance["signed_distance_pct"],
        unit="pct",
        asof_ms=_quote_source_clock(snapshot),
        text_cn=f"{_format_value(distance['signed_distance_pct'], 'pct')}；边界 {_format_value(distance['boundary_usd'], 'USD')}",
        meta={"semantic_key": key, "method": "signed_boundary_distance", "product": "underwriting_snapshot",
              "source": _dig(snapshot, ("market", "reference_source")) or "snapshot.market",
              "window": quote.get("kind") or "reference_quote", "unit": "pct"},
        raw={**distance, "quote_gap_reasons": quote.get("gap_reasons"), "exchange_times_ms": quote.get("exchange_times_ms")},
    )


def _value_fact(snapshot: Mapping[str, Any], path: Sequence[str], key: str, label: str, unit: str | None,
                *, method: str = "snapshot_field", asof_ms: int | None = None,
                source: str = "snapshot", window: str = "point") -> dict[str, Any] | None:
    value = _dig(snapshot, path)
    if value is None:
        return None
    return _fact(
        value,
        unit=unit,
        asof_ms=asof_ms,
        text_cn=f"{label}：{_format_value(value, unit)}",
        meta={"semantic_key": key, "method": method, "product": "underwriting_snapshot",
              "source": source, "window": window, "unit": unit if unit is not None else "mixed"},
        raw={"path": ".".join(path), "value": value},
    )


def _research_items(candidate: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    context = _mapping(_mapping(candidate.get("current_questions")).get("research_context"))
    items = context.get("items")
    return [item for item in items if isinstance(item, Mapping)] if isinstance(items, list) else []


def _research_item(candidate: Mapping[str, Any], *, item_id: str | None = None,
                   source_asset: str | None = None) -> Mapping[str, Any] | None:
    for item in _research_items(candidate):
        if item_id is not None and item.get("id") == item_id:
            return item
        if source_asset is not None and item.get("source_asset") == source_asset:
            return item
    return None


def _item_source_clock(item: Mapping[str, Any]) -> int | None:
    if item.get("source_clock_status") == "RETAINED":
        return _int(item.get("source_observed_ms")) or _int(item.get("asof_ms"))
    return None


def _research_context_fact(candidate: Mapping[str, Any], key: str, label: str,
                           *, item_id: str | None = None, source_asset: str | None = None) -> dict[str, Any] | None:
    item = _research_item(candidate, item_id=item_id, source_asset=source_asset)
    if item is None:
        return None
    value = deepcopy(item.get("readings")) if isinstance(item.get("readings"), Mapping) else item.get("text_cn")
    return _fact(
        value,
        unit=None,
        asof_ms=_item_source_clock(item),
        text_cn=str(item.get("text_cn") or item.get("producer_label_cn") or label),
        meta={
            "semantic_key": key,
            "method": item.get("source_ref") or item.get("source_asset"),
            "product": item.get("source_asset"),
            "source": item.get("source_ref"),
            "window": item.get("source_clock_status") or item.get("freshness_status"),
            "unit": "mixed",
        },
        raw=item,
    )


# Row key, research-context item ids (the producer qualifies active flow as either), WPEM
# source asset and source_ref, and the pure reader WPEM itself applies to the market facts
# (astra_wpem_product_review_v1._contextual_market_reads).
_CONTEXT_SPECS = (
    ("context.tmv_price_path", "TMV 路径", ("context.tmv_price_path",), "tmv_price_path",
     "fact_context.market_facts.volume_price", wpem_review._context_tmv_readings),
    ("context.funding", "资金费率", ("context.funding",), "funding_context",
     "fact_context.market_facts.volume_price.funding", wpem_review._context_funding_readings),
    ("context.skew", "Skew", ("context.skew",), "srd_skew_aggregate",
     "fact_context.market_facts.skew", wpem_review._context_skew_readings),
    ("context.active_flow", "主动流", ("context.active_flow", "context.active_flow_unqualified"), "active_flow_cvd",
     "fact_context.market_facts.volume_price.micro_flow.combined", wpem_review._context_flow_readings),
    ("context.option_space", "期权空间/Gamma", ("context.option_space",), "space_gate_gamma_regime",
     "fact_context.market_facts.gamma_regime", wpem_review._context_space_readings),
    ("context.macro", "宏观压力", ("context.macro",), "macro_pressure",
     "fact_context.market_facts.macro_pressure", wpem_review._context_macro_readings),
)
BACKFILL_SOURCE = "snapshot.fact_context.market_facts"


def _has_content(value: Any) -> bool:
    if isinstance(value, Mapping):
        return any(_has_content(item) for item in value.values())
    if isinstance(value, list):
        return bool(value)
    return value is not None


def _backfilled_context_fact(snapshot: Mapping[str, Any], key: str, asset: str, source_ref: str,
                             reader: Any) -> dict[str, Any] | None:
    """A context reading recomputed from the point's own frozen market facts, for points whose
    WPEM layer was never composed (lock t0 since 2026-10-15). Flagged; never a native item."""
    facts = _mapping(_dig(snapshot, ("fact_context", "market_facts")))
    if not facts:
        return None
    try:
        readings = reader(facts)
        text = wpem_review._context_text_for_asset(asset, readings)
    except Exception:
        return None
    if not _has_content(readings):
        return None
    fact = _fact(
        readings,
        unit=None,
        asof_ms=None,
        text_cn=text,
        meta={"semantic_key": key, "method": source_ref, "product": asset, "source": source_ref,
              "window": "market_facts_backfill", "unit": "mixed"},
        raw={"source_ref": source_ref, "readings": readings, "compat_backfill_applied": True},
    )
    fact["compat_backfill_applied"] = True
    fact["backfill_source"] = BACKFILL_SOURCE
    return fact


def _context_facts(candidate: Mapping[str, Any], snapshot: Mapping[str, Any]) -> dict[str, dict[str, Any] | None]:
    native = bool(_research_items(candidate))
    out: dict[str, dict[str, Any] | None] = {}
    for key, label, item_ids, asset, source_ref, reader in _CONTEXT_SPECS:
        if native:
            out[key] = next((fact for item_id in item_ids
                             if (fact := _research_context_fact(candidate, key, label, item_id=item_id)) is not None), None)
        else:
            out[key] = _backfilled_context_fact(snapshot, key, asset, source_ref, reader)
    return out


def _routing_relations_fact(candidate: Mapping[str, Any]) -> dict[str, Any] | None:
    routing = _mapping(_mapping(candidate.get("wpem_evidence")).get("evidence_routing"))
    if not routing:
        return None
    value = {
        "selection_summary": deepcopy(routing.get("selection_summary")),
        "dependency_blocks": deepcopy(routing.get("dependency_blocks")),
        "limitations": deepcopy(routing.get("limitations")),
    }
    return _fact(
        value,
        unit=None,
        asof_ms=_int(_dig(routing, ("binding", "decision_asof_ms"))),
        text_cn="已保留同一输入的支持、反证、资料限制和直接引用。",
        meta={"semantic_key": "context.routing_relations", "method": routing.get("schema"),
              "product": "wpem_evidence.evidence_routing", "source": routing.get("routing_hash"),
              "window": routing.get("loop_digest") or "current_frozen_input", "unit": "mixed"},
        raw=routing,
    )


def _window_fact(candidate: Mapping[str, Any]) -> dict[str, Any] | None:
    evidence = _mapping(candidate.get("wpem_evidence"))
    window = _mapping(evidence.get("same_candidate_window"))
    if not window:
        return None
    coverage = _mapping(window.get("coverage_summary"))
    value = {
        "path": _dig(window, ("LevelDeltaPath", "path")),
        "coverage_summary": deepcopy(coverage),
        "summary_cn": _mapping(candidate.get("wpem_summary")).get("path_cn"),
    }
    return _fact(
        value,
        unit=None,
        asof_ms=_int(evidence.get("decision_asof_ms")),
        text_cn=str(_mapping(candidate.get("wpem_summary")).get("path_cn") or _dig(window, ("LevelDeltaPath", "path", "status")) or "同候选窗口"),
        meta={"semantic_key": "context.latest_window", "method": "same_candidate_window",
              "product": "wpem_evidence", "source": evidence.get("evidence_hash"),
              "window": _dig(window, ("LevelDeltaPath", "path", "status")) or "window_status_unknown",
              "unit": "mixed"},
        raw=window,
    )


def _question_fact(candidate: Mapping[str, Any], question: str, asof_ms: int | None) -> dict[str, Any] | None:
    current_questions = _mapping(candidate.get("current_questions"))
    body = _mapping(current_questions.get(question))
    if not body:
        return None
    value = {
        "summary_cn": body.get("summary_cn"),
        "evidence_refs": deepcopy(body.get("evidence_refs") or body.get("routing_evidence_ids") or []),
    }
    if not value["summary_cn"] and not value["evidence_refs"]:
        return None
    return _fact(
        value,
        unit=None,
        asof_ms=asof_ms,
        text_cn=str(value["summary_cn"] or value["evidence_refs"]),
        meta={"semantic_key": f"opinion.{question}.direct_refs", "method": "direct_refs_only",
              "product": "current_questions", "source": "candidate.current_questions",
              "window": question, "unit": "mixed"},
        raw=value,
    )


def _close_fee(point: Mapping[str, Any]) -> dict[str, Any]:
    packet = _mapping(point.get("packet"))
    raw = _mapping(packet.get("raw_payload"))
    candidate = _mapping(raw.get("candidate"))
    metadata = _mapping(raw.get("metadata"))
    market = _mapping(raw.get("market"))
    try:
        short_name = str(candidate["short_instrument"])
        long_name = str(candidate["long_instrument"])
        fee_detail = real_replay._entry_fee(
            {
                "short_metadata": _mapping(metadata.get("long")),
                "long_metadata": _mapping(metadata.get("short")),
                "short_name": long_name,
                "long_name": short_name,
            },
            {
                long_name: _mapping(market.get("long_book")),
                short_name: _mapping(market.get("short_book")),
            },
            float(candidate["quantity_btc"]),
        )
        detail = deepcopy(fee_detail)
        detail.pop("delivery_fee_btc", None)
        detail.pop("delivery_fee_status", None)
        detail.pop("delivery_fee_rule", None)
        detail.pop("total_fee_btc", None)
        detail.pop("covers", None)
        detail["meaning"] = "same configured taker-fee support range, applied to close legs: sell long bid and buy short ask"
        return {
            "basis": "configured_assumption",
            "close_fee_btc": fee_detail["entry_fee_btc"],
            "covers": ["early_exit"],
            "detail": detail,
        }
    except (KeyError, TypeError, ValueError):
        return {"basis": "unknown", "gap_reasons": ["close_fee_unavailable"],
                "bound_close_fee_btc": _close_fee_bound(candidate, metadata, market)}


def _close_fee_bound(candidate: Mapping[str, Any], metadata: Mapping[str, Any],
                     market: Mapping[str, Any]) -> float | None:
    """Fee of the close upper bound: buy the whole short back, sell only what the protection
    leg's bids take (the unsold rest trades nothing and pays nothing). None if the short
    side itself cannot be bought back."""
    try:
        quantity = float(candidate["quantity_btc"])
        short_fee, _ = real_replay._consume_fee(
            _mapping(market.get("short_book")).get("asks"), quantity,
            real_replay._number("short taker_commission", _mapping(metadata.get("short")).get("taker_commission")),
            bid=False)
        bids = [level for level in _mapping(market.get("long_book")).get("bids") or []
                if isinstance(level, (list, tuple)) and len(level) == 2]
        sellable = min(quantity, sum(float(amount) for _, amount in bids if float(amount) > 0))
        long_fee = 0.0
        if sellable > 1e-12:
            long_fee, _ = real_replay._consume_fee(
                bids, sellable,
                real_replay._number("long taker_commission", _mapping(metadata.get("long")).get("taker_commission")),
                bid=True)
        return short_fee + long_fee
    except (KeyError, TypeError, ValueError):
        return None


def _close_quote(point: Mapping[str, Any]) -> dict[str, Any]:
    snapshot = _point_snapshot(point)
    packet = _mapping(point.get("packet"))
    raw = _mapping(packet.get("raw_payload"))
    market = _mapping(raw.get("market"))
    asof = _point_asof(point, snapshot) or _dig(snapshot, ("market", "valuation_ts_ms")) or 0
    fee = _close_fee(point)
    contract = _mapping(snapshot.get("contract"))
    quote = core.reference_close_quote(contract, market, int(asof), fee=fee)
    bound = _close_upper_bound(contract, market, quote, fee)
    if bound is not None:
        quote["upper_bound"] = bound
    return quote


def _close_upper_bound(contract: Mapping[str, Any], market: Mapping[str, Any],
                       quote: Mapping[str, Any], fee: Mapping[str, Any]) -> dict[str, Any] | None:
    """Near expiry a deep OTM protection leg often has no bid at all. When that is the only
    quote gap, the close cost still has a conservative upper bound: buy the short back at its
    asks, sell what the protection bids take, value the rest of that leg at zero. Never a fill
    price; the exact debit stays null. Kept here, not in the core module, whose source hash
    is part of frozen review inputs."""
    if list(quote.get("quote_gap_reasons") or []) != ["long_depth_insufficient"]:
        return None
    try:
        quantity = float(contract["quantity_btc"])
        short_buy, _ = core._consume_depth(_mapping(market.get("short_book")).get("asks"), quantity, bid=False)
    except (KeyError, TypeError, ValueError):
        return None
    if short_buy is None:
        return None
    long_bids = core._clean_depth_levels(_mapping(market.get("long_book")).get("bids"))
    long_bids.sort(key=lambda item: item[0], reverse=True)
    remaining, proceeds = quantity, 0.0
    for price, amount in long_bids:
        take = min(amount, remaining)
        proceeds += take * price
        remaining -= take
    # The exact close fee is unknown for the same reason (no bids to sell into); the bound
    # uses the fee of its own trades (short bought back, partial protection sale).
    bound_fee = _number(quote.get("close_fee_btc"))
    if bound_fee is None:
        bound_fee = _number(fee.get("bound_close_fee_btc"))
    debit = short_buy - proceeds
    return {
        "basis": "long_bid_shortfall_valued_zero",
        "debit_upper_bound_btc": debit,
        "close_fee_upper_bound_btc": bound_fee,
        "net_debit_upper_bound_after_close_fee_btc": debit + bound_fee if bound_fee is not None else None,
        "long_bid_filled_btc": quantity - max(remaining, 0.0),
        "long_sale_partial_btc": proceeds,
        "executable_or_filled": False,
    }


def _quote_clock_from_quote(quote: Mapping[str, Any]) -> int | None:
    times = [
        value for value in (_mapping(quote.get("exchange_times_ms")) or {}).values()
        if isinstance(value, int) and not isinstance(value, bool)
    ]
    return max(times) if times else None


def _close_fact(close_quote: Mapping[str, Any], path: str, key: str, label: str) -> dict[str, Any] | None:
    value = close_quote.get(path)
    if value is None and path not in close_quote:
        return None
    return _fact(
        value,
        unit="BTC",
        asof_ms=_quote_clock_from_quote(close_quote),
        text_cn=f"{label}：{_format_value(value, 'BTC')}",
        meta={"semantic_key": key, "method": "close_book_estimate", "product": "two_leg_public_book",
              "source": "close_quote.public_book", "window": close_quote.get("kind") or "close_quote",
              "unit": "BTC"},
        raw=close_quote,
    )


def _facts(point: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    snapshot = _point_snapshot(point)
    candidate = _mapping(point.get("candidate"))
    asof = _point_asof(point, snapshot)
    contract = _mapping(snapshot.get("contract"))
    quote = _mapping(_dig(snapshot, ("market", "quote")))
    quote_clock = _quote_source_clock(snapshot)
    quote_source = _dig(snapshot, ("market", "reference_source")) or "snapshot.market.quote"
    quote_window = quote.get("kind") or "reference_quote"
    fee = _mapping(snapshot.get("fee"))
    risk = _mapping(snapshot.get("risk"))
    close = _close_quote(point)
    context = _context_facts(candidate, snapshot)
    out: dict[str, dict[str, Any]] = {}
    for key, fact in {
        "liability.short_distance": _distance_fact(snapshot, contract.get("short_strike_usd"), "short"),
        "liability.protection_distance": _distance_fact(snapshot, contract.get("long_strike_usd"), "protection"),
        "quote.visible_credit_btc": _value_fact(snapshot, ("economics", "visible_credit_btc"), "quote.visible_credit_btc", "当前新开可见信用", "BTC", asof_ms=quote_clock, source=str(quote_source), window=str(quote_window)),
        "quote.net_credit_after_entry_fee_btc": _value_fact(snapshot, ("economics", "net_credit_after_entry_fee_btc"), "quote.net_credit_after_entry_fee_btc", "新开扣入场费后信用", "BTC", asof_ms=quote_clock, source=str(quote_source), window=str(quote_window)),
        "fee.entry_fee_btc": _value_fact(snapshot, ("fee", "entry_fee_btc"), "fee.entry_fee_btc", "入场费", "BTC", asof_ms=quote_clock, source=str(fee.get("basis") or "snapshot.fee"), window=",".join(sorted(str(item) for item in fee.get("covers") or [])) or str(quote_window)),
        "risk.mu_ref_btc": _value_fact(snapshot, ("economics", "mu_ref_btc"), "risk.mu_ref_btc", "冻结 μ_ref", "BTC", asof_ms=_int(risk.get("input_ts_ms")), source=str(risk.get("source_kind") or "snapshot.risk"), window=str(risk.get("model_hash") or risk.get("source_fact_hash") or "risk_identity_missing")),
        "risk.reference_margin_btc": _value_fact(snapshot, ("economics", "reference_margin_btc"), "risk.reference_margin_btc", "冻结 M_ref", "BTC", asof_ms=_int(risk.get("input_ts_ms")), source=str(risk.get("source_kind") or "snapshot.risk"), window=str(risk.get("model_hash") or risk.get("source_fact_hash") or "risk_identity_missing")),
        # A risk reference never computed here (no risk model configured) says nothing at either end.
        "risk.status": None if risk.get("status") == "missing" else _value_fact(snapshot, ("risk", "status"), "risk.status", "风险参考状态", None, asof_ms=_int(risk.get("input_ts_ms")), source=str(risk.get("source_kind") or "snapshot.risk"), window=str(risk.get("model_hash") or risk.get("source_fact_hash") or "risk_identity_missing")),
        "close.debit_btc": _close_fact(close, "debit_btc", "close.debit_btc", "平仓借记估计"),
        "close.net_debit_after_close_fee_btc": _close_fact(close, "net_debit_after_close_fee_btc", "close.net_debit_after_close_fee_btc", "含平仓费借记估计"),
        "context.latest_window": _window_fact(candidate),
        **context,
        "context.routing_relations": _routing_relations_fact(candidate),
        "opinion.q1.direct_refs": _question_fact(candidate, "q1", asof),
        "opinion.q2.direct_refs": _question_fact(candidate, "q2", asof),
    }.items():
        if fact is not None:
            out[key] = fact
    return out


def _baseline_breakevens(snapshot: Mapping[str, Any]) -> list[float]:
    roots = _dig(snapshot, ("liability", "breakeven_usd"))
    if not isinstance(roots, list):
        return []
    return [value for value in (_number(item) for item in roots) if value is not None]


def _unknown_baseline_breakeven_row(baseline: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    key = "liability.baseline_breakeven_unknown"
    t0 = _fact(
        None,
        unit="USD",
        asof_ms=_quote_source_clock(baseline),
        text_cn="基线未形成原生盈亏平衡价",
        meta={"semantic_key": key, "method": "fixed_baseline_breakeven", "product": "underwriting_snapshot",
              "source": "snapshot.liability.breakeven_usd", "window": "missing", "unit": "USD"},
        raw={"breakeven_usd": _dig(baseline, ("liability", "breakeven_usd"))},
    )
    row = _row(
        key,
        "liability",
        "基线原生盈亏平衡价",
        t0,
        None,
        "t0 未形成原生 BE；后续新开信用不会回写这一冻结事实。",
    )
    row["status"] = "unknown"
    row["change_cn"] = "t0 未形成原生 BE；不按 0 计算，也不由 t1 新信用补写。"
    overview = {"boundary_usd": None, "status": "unknown", "t0": _wire_fact(t0), "t1": None}
    return row, overview


def _breakeven_rows(baseline: Mapping[str, Any], latest: Mapping[str, Any] | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows: list[dict[str, Any]] = []
    overview: list[dict[str, Any]] = []
    roots = _baseline_breakevens(baseline)
    if not roots:
        row, item = _unknown_baseline_breakeven_row(baseline)
        return [row], [item]
    for index, boundary in enumerate(roots):
        t0 = _distance_fact(baseline, boundary, f"baseline_breakeven_{index + 1}")
        t1 = _distance_fact(latest, boundary, f"baseline_breakeven_{index + 1}") if latest is not None else None
        key = f"liability.baseline_breakeven_{index + 1}_distance"
        if t0 is not None:
            t0["meta"]["semantic_key"] = key
        if t1 is not None:
            t1["meta"]["semantic_key"] = key
        rows.append(_row(
            key,
            "liability",
            f"基线原生盈亏平衡线 {index + 1}",
            t0,
            t1,
            "该边界固定来自 t0 原生快照；t1 新信用不改写冻结 BE。",
        ))
        overview.append({
            "boundary_usd": boundary,
            "t0": _wire_fact(t0),
            "t1": _wire_fact(t1),
        })
    return rows, overview


def _reference_result(baseline: Mapping[str, Any], close_quote: Mapping[str, Any]) -> dict[str, Any]:
    entry_credit = _number(_dig(baseline, ("economics", "visible_credit_btc")))
    entry_fee = _number(_dig(baseline, ("fee", "entry_fee_btc")))
    entry_after_fee = _number(_dig(baseline, ("economics", "net_credit_after_entry_fee_btc")))
    gaps: list[str] = []
    if entry_credit is None:
        gaps.append("baseline_entry_credit_missing")
    if entry_fee is None:
        gaps.append("baseline_entry_fee_missing")
    if entry_after_fee is None and entry_credit is not None and entry_fee is not None:
        entry_after_fee = entry_credit - entry_fee
    if entry_after_fee is None:
        gaps.append("baseline_entry_after_fee_missing")
    close_debit = _number(close_quote.get("debit_btc"))
    close_fee = _number(close_quote.get("close_fee_btc"))
    if close_debit is None:
        gaps.append("close_debit_missing")
    if close_fee is None:
        gaps.append("close_fee_missing")
    result = None
    if entry_after_fee is not None and close_debit is not None and close_fee is not None:
        result = entry_after_fee - close_debit - close_fee
    # No exact close because the protection leg has no bid: the close upper bound (that leg
    # valued at zero) gives the result a conservative lower bound, never a fill.
    bound = close_quote.get("upper_bound") if isinstance(close_quote.get("upper_bound"), Mapping) else {}
    bound_debit = _number(bound.get("debit_upper_bound_btc"))
    bound_net = _number(bound.get("net_debit_upper_bound_after_close_fee_btc"))
    lower_bound = None
    if result is None and entry_after_fee is not None and bound_net is not None:
        lower_bound = entry_after_fee - bound_net
    return public_replay.scrub_public({
        "kind": "entry_minus_reference_close_estimate",
        "formula": "t0_entry_credit_btc - t0_entry_fee_btc - reference_close_debit_btc - reference_close_fee_btc",
        "entry_credit_btc": entry_credit,
        "entry_fee_btc": entry_fee,
        "entry_after_fee_btc": entry_after_fee,
        "close_debit_btc": close_debit,
        "close_fee_btc": close_fee,
        "reference_result_btc": result,
        # bound fields only when a bound exists: frozen review inputs replay byte-identical
        **({"close_debit_upper_bound_btc": bound_debit, "close_net_debit_upper_bound_btc": bound_net,
            "reference_result_lower_bound_btc": lower_bound, "bound_basis": bound.get("basis")}
           if lower_bound is not None else {}),
        "asof_ms": _quote_clock_from_quote(close_quote),
        "source_book_hash": close_quote.get("source_book_hash"),
        "gap_reasons": sorted(set([*gaps, *(close_quote.get("gap_reasons") or [])])),
        "actual_trade_pnl_recorded": False,
        "meaning_cn": "这是按冻结 t0 入场信用和当前参考平仓报价估算的账本差额，不是实际成交 PnL。",
    })


def _reference_result_row(reference: Mapping[str, Any]) -> dict[str, Any]:
    fact = _fact(
        reference.get("reference_result_btc"),
        unit="BTC",
        asof_ms=_int(reference.get("asof_ms")),
        text_cn=f"参考结果：{_format_value(reference.get('reference_result_btc'), 'BTC')}",
        meta={"semantic_key": "reference.reference_result_btc", "method": "entry_minus_close_estimate",
              "product": "locked_candidate_followup", "source": "t0_snapshot_and_reference_close_quote",
              "window": reference.get("source_book_hash") or "quote_clock_missing", "unit": "BTC"},
        raw=reference,
    )
    row = _row(
        "reference.reference_result_btc",
        "quote_fee",
        "t0信用 - 入场费 - 当前平仓借记/费",
        None,
        fact,
        "仅为引用账本估算，不是实际成交 PnL；缺任一腿、费用或深度则显示 unknown。",
    )
    row["status"] = "reference_only" if reference.get("reference_result_btc") is not None else "unknown"
    row["change_cn"] = "按 t0 入场信用 - 入场费 - 参考平仓借记 - 平仓费计算；未记录实际成交。"
    lower = reference.get("reference_result_lower_bound_btc")
    if lower is not None:
        row["change_cn"] += f"保护腿无足够买盘时按 0 计，参考结果不低于 {_format_value(lower, 'BTC')}（保守下界，不是可成交价）。"
    return row


_ROW_SPECS = (
    ("liability.short_distance", "liability", "短腿责任边界距离", "正值表示仍在该侧不利边界外；负值表示已经越过短腿责任边界。"),
    ("liability.protection_distance", "liability", "保护腿边界距离", "保护腿开始抵消短腿行权内在责任，仍非清算线。"),
    ("quote.visible_credit_btc", "quote_fee", "新开可见信用", "这是同一保单如果重新新开的公开盘口信用；不是已经成交，也不是平仓成本。"),
    ("quote.net_credit_after_entry_fee_btc", "quote_fee", "新开扣入场费后信用", "只说明新开视角的可见信用，不用于改写 t0 原生 BE。"),
    ("fee.entry_fee_btc", "quote_fee", "入场费", "入场费、delivery fee、平仓费分开；缺失时只限制本行。"),
    ("close.debit_btc", "quote_fee", "平仓借记估计", "使用 short ask 买回、long bid 卖出；数值越大表示平仓支出越高。"),
    ("close.net_debit_after_close_fee_btc", "quote_fee", "含平仓费借记估计", "只在平仓费支持范围明确时计算；不把 delivery fee 当平仓费。"),
    ("risk.mu_ref_btc", "risk", "冻结 μ_ref", "风险参考缺失只限制本行和 M_ref，不触发新的风险判断。"),
    ("risk.reference_margin_btc", "risk", "冻结 M_ref", "M_ref 是冻结风险参考下的补偿余量，不是交易许可。"),
    ("risk.status", "risk", "风险参考状态", "状态仅按既有 risk 字段并列。"),
    ("context.latest_window", "context", "同候选观察窗口", "只报告已保留的同候选观察点与窗口限制，不称完整 Path。"),
    ("context.tmv_price_path", "context", "TMV 价格路径", "按 research_context 的既有来源、方法和窗口显示；换源换窗不给精确 delta。"),
    ("context.funding", "context", "资金费率", "只保留已有来源事实，不补造缺失源钟。"),
    ("context.skew", "context", "Skew", "只保留已有来源事实，不补造缺失源钟。"),
    ("context.active_flow", "context", "主动流", "只保留已有来源事实，不按中文情绪推断支持变强或变弱。"),
    ("context.option_space", "context", "期权空间/Gamma", "只比较同源同窗口的期权空间和 Gamma 背景。"),
    ("context.macro", "context", "宏观压力", "宏观背景只作为已有事实并列，不升级为保单结论。"),
    ("context.routing_relations", "context", "证据路由关系", "展示已有 WPEM 证据关系和依赖组，不新增评分或风险灯。"),
    ("opinion.q1.direct_refs", "opinion", "原 Q1 观点与直接 refs", "只保留原观点和直接引用，不从中文情绪或数组位置推断支持变化。"),
    ("opinion.q2.direct_refs", "opinion", "原 Q2 观点与直接 refs", "只保留原观点和直接引用，不从中文情绪或数组位置推断支持变化。"),
)


# Built by WPEM composition only: a t0 point without it cannot be reconstructed.
_COMPOSED_ONLY_KEYS = ("context.latest_window", "context.routing_relations",
                       "opinion.q1.direct_refs", "opinion.q2.direct_refs")
NOT_RECORDED_AT_LOCK = "not_recorded_at_lock"


def _composed(candidate: Mapping[str, Any]) -> bool:
    return isinstance(candidate.get("current_questions"), Mapping) or isinstance(candidate.get("wpem_evidence"), Mapping)


def _mark_not_recorded_at_lock(rows: list[dict[str, Any]], baseline_candidate: Mapping[str, Any]) -> None:
    """A lock whose t0 was never composed (2026-10-15 .. 10-27): rows that only a composition
    produces are 'not generated at lock', not facts that appeared after it."""
    if _composed(baseline_candidate):
        return
    for row in rows:
        if row.get("t0") is None and row.get("group") in {"context", "opinion"}:
            row["status"] = NOT_RECORDED_AT_LOCK
            row["change_cn"] = ("锁定时未生成（当时未组合证据层），不与最新对比。" if row.get("key") in _COMPOSED_ONLY_KEYS
                                else "锁定时未记录，也无法由当时市场事实重算；不与最新对比。")


TRACE_ONLY = "trace"


def _window_insufficient(point: Any) -> bool:
    """No covered same-candidate window at this end (absent, or every window INSUFFICIENT_WINDOW)."""
    windows = _dig(_mapping(_mapping(point).get("value")), ("coverage_summary", "windows"))
    statuses = {_mapping(item).get("status") for item in windows} if isinstance(windows, list) else set()
    return statuses <= {"INSUFFICIENT_WINDOW"}


def _mark_trace_only(rows: list[dict[str, Any]]) -> None:
    """Rows kept in the contract for traceability but not read on the page: the evidence-routing
    graph (ids and dependency groups), and the observation window while it has no coverage."""
    for row in rows:
        if row.get("key") == "context.routing_relations" or (
                row.get("key") == "context.latest_window"
                and _window_insufficient(row.get("t0")) and _window_insufficient(row.get("t1"))):
            row["display"] = TRACE_ONLY


# key, label, levels field, product
_LEVEL_SPECS = (
    ("levels.pin", "本期 Pin", "pin", "expiry_profile"),
    ("levels.gamma_put", "Put Gamma 墙", "gamma_put", "expiry_profile"),
    ("levels.gamma_call", "Call Gamma 墙", "gamma_call", "expiry_profile"),
    ("levels.oi_put", "Put 持仓墙", "oi_put", "expiry_profile"),
    ("levels.oi_call", "Call 持仓墙", "oi_call", "expiry_profile"),
    ("levels.max_pain_this", "本期最大痛点", "max_pain_this", "gexmonitor"),
    ("levels.magnet", "磁吸位（全期限）", "magnet", "gexmonitor"),
    ("levels.flip", "Gamma 翻转位", "flip", "btc_map"),
    ("levels.cost_sth", "短期持有者成本", "cost_sth", "btc_map"),
    ("levels.cost_lth", "长期持有者成本", "cost_lth", "btc_map"),
)
# Levels a lock taken before 2026-10-27 can still recompute from its own snapshot (gexmonitor
# gex_info and the BTC MAP are frozen in it); the expiry profile was never saved.
_LEVEL_RECOVERABLE = ("max_pain_this", "magnet", "flip", "cost_sth", "cost_lth")
_LEVEL_BACKFILL_SOURCE = {"gexmonitor": "snapshot.fact_context.market_facts.space_context.gex_info",
                          "btc_map": "snapshot.data_identity.btc_map"}


def _levels(point: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    levels = _mapping(_mapping(_mapping(point).get("candidate")).get("expiry_levels"))
    return levels if levels.get("schema") == lock_levels.SCHEMA else None


def _level_fact(levels: Mapping[str, Any] | None, key: str, field: str, product: str,
                label: str, short_strike: float | None) -> dict[str, Any] | None:
    if levels is None:
        return None
    value = _number(levels.get(field))
    clock = {"expiry_profile": "computed_at_ms", "gexmonitor": "gex_asof_ms", "btc_map": "map_asof_ms"}[product]
    fact = _fact(
        value,
        unit="USD",
        asof_ms=_int(levels.get(clock)),
        text_cn=f"{label}：{_format_value(value, 'USD')}",
        meta={"semantic_key": key, "method": "lock_levels", "product": product, "source": lock_levels.SCHEMA,
              "window": levels.get("expiry") or "expiry_unknown", "unit": "USD"},
        raw={"field": field, "value": value, "stale": levels.get("stale"), "age_ms": levels.get("age_ms")},
    )
    if product == "expiry_profile" and levels.get("stale") is True:
        fact["stale"] = True
    fact["to_short_pct"] = ((value - short_strike) / short_strike * 100
                            if value is not None and short_strike else None)
    return fact


def _backfilled_levels(point: Mapping[str, Any]) -> dict[str, Any] | None:
    """The recoverable levels of a point stored without its levels block, recomputed by the
    same pure function from the gexmonitor and BTC MAP inputs frozen in its snapshot."""
    snapshot = _point_snapshot(point)
    gex = _dig(snapshot, ("fact_context", "market_facts", "space_context", "gex_info"))
    btc_map = _dig(snapshot, ("data_identity", "btc_map"))
    if not isinstance(gex, Mapping) and not isinstance(btc_map, Mapping):
        return None
    try:
        levels = lock_levels.compact(None, _mapping(gex), _mapping(btc_map),
                                     now_ms=_point_recorded(point) or _point_asof(point, snapshot) or 0,
                                     expiry_ms=_int(_dig(snapshot, ("contract", "expiry_ms"))))
    except Exception:
        return None
    return levels if any(levels.get(field) is not None for field in _LEVEL_RECOVERABLE) else None


def _level_rows(baseline: Mapping[str, Any], latest: Mapping[str, Any] | None,
                contract: Mapping[str, Any]) -> list[dict[str, Any]]:
    """This expiry's structure at lock and now. A t0 without the levels block (locks before
    2026-10-27) recomputes the levels its snapshot still holds (flagged compat backfill); the
    expiry-profile levels (pin, walls) stay 'not recorded at lock'."""
    t0_levels, t1_levels = _levels(baseline), _levels(latest)
    if t0_levels is None and t1_levels is None:
        return []
    backfill = _backfilled_levels(baseline) if t0_levels is None else None
    profile_bf = _mapping(_mapping(_mapping(baseline).get("candidate")).get("expiry_levels_backfill"))
    profile_walls = _mapping(profile_bf.get("walls"))
    strike = _number(contract.get("short_strike_usd"))
    rows = []
    for key, label, field, product in _LEVEL_SPECS:
        recomputed = backfill is not None and field in _LEVEL_RECOVERABLE
        t0 = _level_fact(t0_levels if t0_levels is not None else backfill if recomputed else None,
                         key, field, product, label, strike)
        if recomputed and t0 is not None:
            t0["compat_backfill_applied"] = True
            t0["backfill_source"] = _LEVEL_BACKFILL_SOURCE[product]
        elif product == "expiry_profile" and (t0 is None or t0.get("value") is None) and _number(profile_walls.get(field)) is not None:
            bf_levels = {
                **(dict(t0_levels) if isinstance(t0_levels, Mapping) else {"schema": lock_levels.SCHEMA}),
                field: _number(profile_walls.get(field)),
                "computed_at_ms": _int(profile_bf.get("asof_ms")),
            }
            t0 = _level_fact(bf_levels, key, field, product, label, strike)
            if t0 is not None:
                t0["compat_backfill_applied"] = True
                t0["backfill_source"] = str(profile_bf.get("source") or "shadow_dossier.evidence.source.L3.expiry_walls")
        t1 = _level_fact(t1_levels, key, field, product, label, strike)
        row = _row(key, "levels", label, t0, t1, "本期结构读数，锁定时与最新并列；距短腿为（价位 − 短腿行权价）/短腿行权价。")
        row["to_short_pct"] = {"t0": t0.get("to_short_pct") if t0 else None, "t1": t1.get("to_short_pct") if t1 else None}
        row["stale"] = {"t0": bool(t0_levels and t0_levels.get("stale")), "t1": bool(t1_levels and t1_levels.get("stale"))}
        profile_missing = t0_levels is None or (product == "expiry_profile" and t0_levels.get("computed_at_ms") is None)
        if profile_missing and (t0 is None or t0.get("value") is None):
            row["status"] = NOT_RECORDED_AT_LOCK
            if product == "expiry_profile":
                row["t0_missing_reason"] = "expiry_profile_not_saved"
                row["change_cn"] = "锁定时未保存本期期权分布，无法重算；不与最新对比。"
            elif t0 is not None and field == "max_pain_this":
                row["t0_missing_reason"] = "source_not_covering_expiry"
                row["change_cn"] = "锁定时数据源只给出相邻到期日的最大痛点，未覆盖本到期日；不与最新对比。"
            else:
                row["change_cn"] = "锁定时未记录本期结构（该功能上线前锁定），不与最新对比。"
        rows.append(row)
    return rows


def _observation_point_id(item: Mapping[str, Any]) -> Any:
    for key in ("point_id", "id", "store_point_id"):
        if item.get(key) is not None:
            return item.get(key)
    nested = item.get("point")
    if isinstance(nested, Mapping):
        return _point_id(nested, _point_snapshot(nested))
    return None


def _observation_clock(item: Mapping[str, Any]) -> int | None:
    for key in ("source_clock_ms", "asof_ms", "decision_asof_ms"):
        value = _int(item.get(key))
        if value is not None:
            return value
    nested = item.get("point")
    if isinstance(nested, Mapping):
        return _point_asof(nested, _point_snapshot(nested))
    return None


def _process_int(detail: Mapping[str, Any], key: str) -> int | None:
    summary = _mapping(detail.get("summary"))
    episode = _mapping(detail.get("episode"))
    return _int(detail.get(key)) or _int(summary.get(key)) or _int(episode.get(key))


def _process(detail: Mapping[str, Any]) -> dict[str, Any]:
    observations = detail.get("observations") if isinstance(detail.get("observations"), list) else []
    point_rows: list[Mapping[str, Any]] = []
    gap_rows: list[Mapping[str, Any]] = []
    other_rows: list[Mapping[str, Any]] = []
    seen: set[tuple[Any, int | None]] = set()
    times: list[int] = []
    for item in observations:
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("kind") or item.get("type") or "").lower()
        if kind == "point":
            point_id = _observation_point_id(item)
            clock = _observation_clock(item)
            identity = (point_id, clock)
            if identity in seen:
                continue
            seen.add(identity)
            point_rows.append(item)
            if clock is not None:
                times.append(clock)
        elif kind == "gap":
            gap_rows.append(item)
        else:
            other_rows.append(item)
    times = sorted(set(times))
    gaps = [b - a for a, b in zip(times, times[1:])]
    count = len(point_rows)
    replayed = detail.get("intermediate_packets_replayed")
    if not isinstance(replayed, bool):
        replayed = _mapping(detail.get("summary")).get("intermediate_packets_replayed")
    index_range = {
        "baseline_decision_asof_ms": _process_int(detail, "baseline_decision_asof_ms"),
        "latest_decision_asof_ms": _process_int(detail, "latest_decision_asof_ms"),
        "first_observed_point_ms": times[0] if times else None,
        "last_observed_point_ms": times[-1] if times else None,
        "intermediate_packets_replayed": replayed if isinstance(replayed, bool) else None,
    }
    baseline_id = _mapping(detail.get("episode")).get("t0_baseline_point_id")
    after_lock = [row for row in point_rows if _observation_point_id(row) != baseline_id]
    archived_times = sorted(t for row in after_lock if (t := _int(row.get("recorded_at_ms"))) is not None)
    return {
        "summary_cn": f"索引范围内已记录 {count} 个已锁定观察点；gap 单列展示，不把采样前等待、未回放中间包或 gap 当作完整 Path 覆盖。",
        "observed_count": count,
        "first_ms": times[0] if times else None,
        "last_ms": times[-1] if times else None,
        "max_gap_ms": max(gaps) if gaps else 0,
        "post_lock_observed_count": len(after_lock),
        "post_lock_first_recorded_ms": archived_times[0] if archived_times else None,
        "post_lock_last_recorded_ms": archived_times[-1] if archived_times else None,
        "post_lock_span_ms": archived_times[-1] - archived_times[0] if len(archived_times) > 1 else 0,
        "index_range": index_range,
        "observations": public_replay.scrub_public(point_rows),
        "gaps": public_replay.scrub_public(gap_rows),
        "other_events": public_replay.scrub_public(other_rows),
    }


def _review_status_accepted(value: Any) -> bool:
    text = str(value or "").strip().upper()
    if text in {"", "NOT_ATTACHED", "REJECTED", "STALE", "FAILED", "FAIL", "ERROR"}:
        return False
    return text in {"ACCEPTED", "OK", "PASS", "RESEARCH_OK", "APPROVED"}


def public_review_explanation(candidate: Mapping[str, Any]) -> dict[str, Any] | None:
    """Whitelisted current accepted-review body strictly bound to this snapshot."""
    review_display = _mapping(candidate.get("review_display"))
    review = review_display.get("current")
    if not isinstance(review, Mapping):
        return None
    snapshot = _mapping(candidate.get("snapshot"))
    binding = _mapping(review.get("display_binding")) or _mapping(_dig(review, ("review", "display_binding")))
    if binding.get("selector_status") != "CURRENT":
        return None
    if binding.get("same_input") is not True:
        return None
    candidate_id = candidate.get("candidate_id") or snapshot.get("candidate_id")
    snapshot_id = snapshot.get("snapshot_id")
    if candidate_id is None or snapshot_id is None:
        return None
    if binding.get("candidate_id") != candidate_id:
        return None
    if binding.get("snapshot_id") != snapshot_id:
        return None
    body = _mapping(review.get("review")) or review
    status_values = (review.get("status"), body.get("status"))
    if not any(_review_status_accepted(item) for item in status_values):
        return None
    rejected = {"NOT_ATTACHED", "REJECTED", "STALE", "FAILED", "FAIL", "ERROR"}
    if any(str(item or "").strip().upper() in rejected for item in status_values):
        return None
    allowed = {
        "status",
        "candidate_id",
        "snapshot_id",
        "reviewed_snapshot_id",
        "reviewed_at_ms",
        "response_protocol",
        "applicability",
        "summary_cn",
        "q1",
        "q2",
        "llm_explanation",
        "explanation",
        "selected_claim_ids",
        "selected_counter_ids",
        "selected_gap_ids",
        "selected_reassess_condition_ids",
        "display_binding",
        "production_attach_allowed",
        "execution_allowed",
    }
    out = {key: deepcopy(review[key]) for key in allowed if key in review}
    for key in allowed:
        if key not in out and key in body:
            out[key] = deepcopy(body[key])
    if not out:
        return None
    return public_replay.scrub_public(out)


def _explanations(point: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if point is None:
        return None
    candidate = _mapping(point.get("candidate"))
    return public_replay.scrub_public({
        "current_questions": deepcopy(candidate.get("current_questions")),
        "wpem_summary": deepcopy(candidate.get("wpem_summary")),
        "accepted_review": public_review_explanation(candidate),
        "direct_refs_only": True,
    })


SERIES_SCHEMA = "locked_candidate_series@1.0.0"
# 2: adds Deribit-style floating PnL from leg marks; rows of an older version are
# recomputed while the point file still exists.
# 3: thesis-ledger inputs read straight from the producer facts (anchor score, net gamma
# sign, 4h/12h flow, M-DIE, time left); flow/TMV/gamma/macro no longer depend on WPEM's
# research context (which also matched context.active_flow_unqualified by prefix).
# 4: adds decoupled short_buyback_quote, expected_move_usd, and 4h/12h flow CVD/momentum/asof.
# 5: enforces evidence_qual@1 spot flow qualification (no null flow_window_basis) and expanded pin series keys.
SERIES_METRICS_VERSION = 5


def _leg_marks(point: Mapping[str, Any]) -> dict[str, float | None]:
    """Deribit mark price of each leg (BTC per contract) from the retained public books."""
    market = _mapping(_mapping(_mapping(point.get("packet")).get("raw_payload")).get("market"))
    return {leg: _number(_mapping(market.get(leg + "_book")).get("mark_price")) for leg in ("short", "long")}


def floating_pnl(point: Mapping[str, Any], baseline: Mapping[str, Any]) -> dict[str, Any]:
    """Floating PnL the way Deribit shows it for an open option position: per leg
    (mark - entry) x signed size, summed. Entry is the lock-time executable price of
    each leg (short sold at the bid, long bought at the ask). No fees, no close cost:
    a held position is settled at delivery, not closed."""
    base = _point_snapshot(baseline)
    quote = _mapping(_dig(base, ("market", "quote")))
    quantity = _number(_dig(base, ("contract", "quantity_btc")))
    entry_short = _number(quote.get("short_sale_btc"))
    entry_long = _number(quote.get("long_purchase_btc"))
    entry_basis = "lock_quote_depth"
    if (entry_short is None or entry_long is None) and quantity is not None:
        # The lock-time quote can be withheld for a quality gap (e.g. leg time skew) while
        # both books are still there: use their top of book, as a fill at lock would have.
        books = _mapping(_mapping(_mapping(baseline.get("packet")).get("raw_payload")).get("market"))
        bid = _number(_mapping(books.get("short_book")).get("best_bid_price"))
        ask = _number(_mapping(books.get("long_book")).get("best_ask_price"))
        if bid is not None and ask is not None:
            entry_short, entry_long, entry_basis = bid * quantity, ask * quantity, "lock_top_of_book"
    marks = _leg_marks(point)
    gaps = [name for name, value in (("entry_short_missing", entry_short), ("entry_long_missing", entry_long),
                                     ("quantity_missing", quantity), ("short_mark_missing", marks["short"]),
                                     ("long_mark_missing", marks["long"])) if value is None]
    value = remaining = None
    # A credit spread's profit is capped at the entry credit; what is still to be earned
    # is the spread's current mark value, i.e. max profit minus the floating PnL.
    max_profit = entry_short - entry_long if entry_short is not None and entry_long is not None else None
    if not gaps:
        remaining = (marks["short"] - marks["long"]) * quantity
        value = max_profit - remaining
    return {"float_pnl_btc": value, "short_mark_btc": marks["short"], "long_mark_btc": marks["long"],
            "entry_short_btc": entry_short, "entry_long_btc": entry_long, "entry_basis": entry_basis,
            "max_profit_btc": max_profit,
            "remaining_credit_btc": remaining, "float_gaps": gaps}


def _reading(candidate: Mapping[str, Any], prefix: str, path: Sequence[str]) -> Any:
    for item in _research_items(candidate):
        if str(item.get("id") or "").startswith(prefix):
            value = _dig(_mapping(item.get("readings")), path)
            if value is not None:
                return value
    return None


def _flow_asof_ms(fast: Mapping[str, Any]) -> int | None:
    """Resolve the closing clock of the same fast window that provided CVD."""
    if not isinstance(fast, Mapping):
        return None
    ts, _ = evidence_qual.extract_spot_end_clock(fast)
    return ts


def short_buyback_quote(point: Mapping[str, Any]) -> dict[str, Any]:
    """Quote buying back ONLY the short leg at public asks, independent of long_book."""
    snapshot = _point_snapshot(point)
    packet = _mapping(point.get("packet"))
    raw = _mapping(packet.get("raw_payload"))
    market = _mapping(raw.get("market"))
    short_book = _mapping(market.get("short_book"))
    metadata = _mapping(raw.get("metadata"))
    short_meta = _mapping(metadata.get("short"))
    contract = _mapping(snapshot.get("contract"))

    quantity = _number(contract.get("quantity_btc"))
    if quantity is None:
        quantity = _number(_dig(raw, ("candidate", "quantity_btc")))
    short_instrument = contract.get("short_instrument") or _dig(raw, ("candidate", "short_instrument"))
    asof = _point_asof(point, snapshot) or _int(_dig(snapshot, ("market", "valuation_ts_ms")))
    short_quote_asof_ms = _int(short_book.get("timestamp"))

    gaps: list[str] = []
    if not short_book:
        gaps.append("short_book_missing")
    else:
        if short_instrument and "instrument_name" in short_book and short_book.get("instrument_name") != short_instrument:
            gaps.append("short_book_instrument_mismatch")
        if "state" in short_book and short_book.get("state") != "open":
            gaps.append("short_book_not_open")
        if short_quote_asof_ms is None:
            gaps.append("short_book_timestamp_missing")
        else:
            leg_received = _int(_dig(market, ("leg_received_ts_ms", "short")))
            if leg_received is None:
                leg_received = _int(market.get("received_ts_ms"))
            if (leg_received is not None and short_quote_asof_ms > leg_received) or (
                asof is not None and (short_quote_asof_ms > asof or asof - short_quote_asof_ms > core.MAX_BOOK_AGE_MS)
            ):
                gaps.append("short_book_stale")
        best_bid = core._best_book_price(short_book.get("bids"), bid=True)
        best_ask = core._best_book_price(short_book.get("asks"), bid=False)
        if best_bid is not None and best_ask is not None and best_bid > best_ask:
            gaps.append("short_crossed_book")

    if quantity is None or quantity <= 0:
        gaps.append("quantity_missing")

    short_ask: float | None = None
    if short_book and quantity is not None and quantity > 0:
        short_ask, _ = core._consume_depth(short_book.get("asks"), quantity, bid=False)
        if short_ask is None:
            gaps.append("short_depth_insufficient")

    commission = _number(short_meta.get("taker_commission"))
    if commission is None or commission < 0:
        gaps.append("missing_taker_commission")

    blocking_quote_gaps = [g for g in gaps if g != "missing_taker_commission"]
    short_fee: float | None = None
    if not blocking_quote_gaps and short_ask is not None and commission is not None and commission >= 0:
        try:
            clean_asks = [list(level) for level in core._clean_depth_levels(short_book.get("asks"))]
            short_fee, _ = real_replay._consume_fee(clean_asks, quantity, commission, bid=False)
        except (KeyError, TypeError, ValueError):
            gaps.append("missing_taker_commission")
            short_fee = None

    ask_out = short_ask if not blocking_quote_gaps else None
    fee_out = short_fee if (ask_out is not None and short_fee is not None) else None
    total_out = (ask_out + fee_out) if (ask_out is not None and fee_out is not None) else None
    return {
        "short_buyback_ask_btc": ask_out,
        "short_buyback_fee_btc": fee_out,
        "short_buyback_total_btc": total_out,
        "short_quote_asof_ms": short_quote_asof_ms,
        "short_buyback_gaps": sorted(set(gaps)),
    }


def _producer_facts(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Ledger inputs from S.fact_context.market_facts; None where the producer gave nothing."""
    fact_ctx = _mapping(snapshot.get("fact_context"))
    facts = _mapping(fact_ctx.get("market_facts"))
    vp = _mapping(facts.get("volume_price"))
    flow = _mapping(vp.get("micro_flow"))

    def leg(name: str, key: str) -> Any:
        return _mapping(flow.get(name)).get(key)

    snapshot_asof = (
        _int(_dig(snapshot, ("market", "valuation_ts_ms")))
        or _int(fact_ctx.get("snapshot_ts_ms"))
        or _int(facts.get("asof_ms"))
        or _int(vp.get("asof_ms"))
    )
    fast_win = _mapping(flow.get("fast_4h"))
    q_fast = evidence_qual.qualify_spot_window(
        flow.get("fast_4h"),
        cutoff_ms=snapshot_asof,
        extra_scopes=(vp, flow),
        window_name="fast_4h",
    )
    q_slow = evidence_qual.qualify_spot_window(
        flow.get("slow_12h"),
        cutoff_ms=snapshot_asof,
        extra_scopes=(vp, flow),
        window_name="slow_12h",
    )
    fast_aligned = q_fast["status"] == evidence_qual.QUAL_ALIGNED
    slow_aligned = q_slow["status"] == evidence_qual.QUAL_ALIGNED
    flow_basis = None
    if fast_aligned:
        flow_basis = {
            "source": q_fast["source"],
            "symbol": q_fast["symbol"],
            "start_ms": q_fast["start_ms"],
            "end_ms": q_fast["end_ms"],
            "available_at_ms": q_fast["available_at_ms"],
            "bar_complete": q_fast["bar_complete"],
        }
        for extra_key in ("last_bar_index", "cum_cvd_btc", "cum_session_id", "cum_gap_count"):
            if extra_key in fast_win and fast_win.get(extra_key) is not None:
                flow_basis[extra_key] = fast_win.get(extra_key)

    score = _number(_dig(facts, ("space_gate", "anchor", "score")))
    if score is None:
        score = _number(_dig(facts, ("anchor", "anchor_gravity_ref_score")))
    return {
        "anchor_score": score,
        "net_gamma_sign": _dig(facts, ("space_gate", "net_gamma", "sign")),
        "net_gamma_conflict": _dig(facts, ("space_gate", "net_gamma", "conflict")),
        "gamma_regime": _dig(facts, ("gamma_regime", "regime")),
        "flow_direction": leg("combined", "direction"),
        "flow_ready": leg("combined", "data_ready"),
        "flow_fast_4h": leg("fast_4h", "direction"),
        "flow_slow_12h": leg("slow_12h", "direction"),
        "flow_fast_4h_ready": fast_aligned,
        "flow_slow_12h_ready": slow_aligned,
        "flow_qualification_status": q_fast["status"],
        "flow_qualification_reasons": list(q_fast.get("reason_codes") or []),
        "flow_cvd_4h": _number(leg("fast_4h", "cvd_sum")),
        "flow_cvd_12h": _number(leg("slow_12h", "cvd_sum")),
        "flow_momentum_4h_pct": _number(leg("fast_4h", "momentum_return_pct")),
        "flow_momentum_12h_pct": _number(leg("slow_12h", "momentum_return_pct")),
        "flow_asof_ms": q_fast["end_ms"] if fast_aligned else None,
        "flow_window_basis": flow_basis,
        "tmv_state": vp.get("tmv_state"),
        "macro_regime": _dig(facts, ("macro_pressure", "macro_regime")),
        "mdie_direction": _dig(facts, ("m_die", "direction")),
        "mdie_shape": _dig(facts, ("m_die", "move_shape")),
    }


def point_metrics(point: Mapping[str, Any], baseline: Mapping[str, Any]) -> dict[str, Any]:
    """Compact, numbers-first reading of one retained point against the fixed t0.

    Distances follow core.signed_boundary_distance (percent of the boundary,
    positive = still outside). The reference result uses the t0 entry credit
    and this point's close quote, exactly as the follow-up row does.
    """
    snapshot = _point_snapshot(point)
    base = _point_snapshot(baseline)
    candidate = _mapping(point.get("candidate"))
    contract = _mapping(snapshot.get("contract"))
    side = contract.get("side")
    spot = _spot(snapshot)

    def distance(boundary: Any, kind: str) -> float | None:
        found = core.signed_boundary_distance(side, spot, boundary, boundary_kind=kind)
        return None if found is None else found["signed_distance_pct"]

    breakevens = _baseline_breakevens(base)
    close = _close_quote(point)
    reference = _reference_result(base, close)
    short_buyback = short_buyback_quote(point)
    quote = _mapping(_dig(snapshot, ("market", "quote")))
    gate = _mapping(candidate.get("space_gate"))
    produced = _producer_facts(snapshot)
    # Older captures without producer facts keep the research-context readings.
    fallback = {
        "flow_direction": lambda: _reading(candidate, "context.active_flow", ("combined", "direction")),
        "flow_ready": lambda: _reading(candidate, "context.active_flow", ("combined", "data_ready")),
        "tmv_state": lambda: _reading(candidate, "context.tmv_price_path", ("tmv_state",)),
        "gamma_regime": lambda: _reading(candidate, "context.option_space", ("gamma_regime", "regime")),
        "macro_regime": lambda: _reading(candidate, "context.macro", ("macro_regime",)),
    }
    for key, read in fallback.items():
        if produced.get(key) is None:
            produced[key] = read()
    asof = _point_asof(point, snapshot)
    expiry = _number(contract.get("expiry_ms"))
    levels = lock_levels.series_subset(candidate.get("expiry_levels"))
    expected_move = _number(_dig(candidate, ("expiry_levels", "expected_move_usd")))
    if expected_move is None:
        expected_move = _number(candidate.get("expected_move_usd"))
    return {
        "asof_ms": asof,
        "spot_usd": spot,
        "expected_move_usd": expected_move,
        "short_distance_pct": distance(contract.get("short_strike_usd"), "short"),
        "protection_distance_pct": distance(contract.get("long_strike_usd"), "protection"),
        "breakeven_distance_pct": distance(breakevens[0], "breakeven") if breakevens else None,
        "visible_credit_btc": _number(_dig(snapshot, ("economics", "visible_credit_btc"))),
        "close_debit_btc": _number(close.get("debit_btc")),
        "close_fee_btc": _number(close.get("close_fee_btc")),
        "short_buyback_ask_btc": short_buyback["short_buyback_ask_btc"],
        "short_buyback_fee_btc": short_buyback["short_buyback_fee_btc"],
        "short_buyback_total_btc": short_buyback["short_buyback_total_btc"],
        "short_quote_asof_ms": short_buyback["short_quote_asof_ms"],
        "short_buyback_gaps": list(short_buyback["short_buyback_gaps"]),
        "reference_result_btc": _number(reference.get("reference_result_btc")),
        # protection leg without bid valued at zero: a conservative bound, only when present
        **({"reference_result_lower_bound_btc": _number(reference["reference_result_lower_bound_btc"])}
           if reference.get("reference_result_lower_bound_btc") is not None else {}),
        "reference_gaps": list(reference.get("gap_reasons") or []),
        "quote_gaps": list(quote.get("gap_reasons") or []),
        # The workbench gate stopped gating on 2026-10-13; the producer's native state keeps the
        # lane meaningful and continuous with older points.
        "space_gate_state": (gate.get("producer_state") if gate.get("gating") is False else gate.get("state"))
        or ("STRUCTURE_ELIGIBLE" if gate.get("eligible") is True
            else "STRUCTURE_BLOCKED" if gate.get("eligible") is False else None),
        **produced,
        "remaining_ms": int(expiry - asof) if expiry is not None and isinstance(asof, int) else None,
        **floating_pnl(point, baseline),
        # this expiry's structure, only on points that carry it (locks from 2026-10-27)
        **({"levels": levels} if levels else {}),
        "metrics_version": SERIES_METRICS_VERSION,
    }


def build_followup(detail: Mapping[str, Any], *, now_ms: int, include_raw: bool = True) -> dict[str, Any]:
    """Build the public same-candidate follow-up contract."""
    if not isinstance(detail, Mapping):
        raise ValueError("locked_candidate_detail_required")
    baseline = detail.get("baseline")
    if not isinstance(baseline, Mapping):
        raise ValueError("baseline_point_required")
    latest = detail.get("latest")
    latest_point = latest if isinstance(latest, Mapping) else None
    baseline_snapshot = _point_snapshot(baseline)
    if not baseline_snapshot:
        raise ValueError("baseline_snapshot_missing")
    latest_snapshot = _point_snapshot(latest_point) if latest_point else None
    if latest_snapshot:
        if _contract_key(latest_snapshot) != _contract_key(baseline_snapshot):
            raise ValueError("locked_candidate_identity_mismatch")
        if latest_snapshot.get("candidate_id") != baseline_snapshot.get("candidate_id"):
            raise ValueError("locked_candidate_identity_mismatch")

    # Compare original numeric/accounting inputs. Only the explanatory candidate
    # source bodies are projected before building display rows.
    fact_baseline = baseline if include_raw else {**baseline, "candidate": reading_value(dict(_mapping(baseline.get("candidate"))))}
    fact_latest = latest_point if include_raw or latest_point is None else {**latest_point, "candidate": reading_value(dict(_mapping(latest_point.get("candidate"))))}
    t0_facts = _facts(fact_baseline)
    t1_facts = _facts(fact_latest) if fact_latest else {}
    rows = [
        _row(key, group, label, t0_facts.get(key), t1_facts.get(key), meaning)
        for key, group, label, meaning in _ROW_SPECS
        if key in t0_facts or key in t1_facts
    ]
    _mark_not_recorded_at_lock(rows, _mapping(fact_baseline.get("candidate")))
    _mark_trace_only(rows)
    breakeven_rows, breakeven_distances = _breakeven_rows(baseline_snapshot, latest_snapshot)
    rows[2:2] = breakeven_rows
    rows.extend(_level_rows(baseline, latest_point, _mapping(baseline_snapshot.get("contract"))))

    overview_snapshot = latest_snapshot or baseline_snapshot
    close_estimate = _close_quote(latest_point or baseline)
    reference_result = _reference_result(baseline_snapshot, close_estimate)
    rows.append(_reference_result_row(reference_result))
    contract = _mapping(baseline_snapshot.get("contract"))
    episode = _mapping(detail.get("episode"))
    baseline_point_id = episode.get("t0_baseline_point_id") or _point_id(baseline, baseline_snapshot)
    latest_point_id = episode.get("latest_point_id") or (_point_id(latest_point, latest_snapshot) if latest_point and latest_snapshot else None)
    remaining = None
    expiry = _int(contract.get("expiry_ms"))
    if expiry is not None:
        remaining = max(0, expiry - int(now_ms))
    output = {
        "schema": SCHEMA,
        "episode": public_replay.scrub_public(deepcopy(detail.get("episode"))),
        "fixed_contract": public_replay.scrub_public({key: deepcopy(contract.get(key)) for key in (*_CONTRACT_KEYS, "short_strike_usd", "long_strike_usd", "width_usd")}),
        "baseline": _public_point(baseline, point_id=baseline_point_id, include_raw=include_raw),
        "latest": _public_point(latest_point, point_id=latest_point_id, include_raw=include_raw) if latest_point else None,
        "overview": {
            "short_distance": _wire_fact(_distance_fact(overview_snapshot, contract.get("short_strike_usd"), "short")),
            "baseline_breakeven_usd": _baseline_breakevens(baseline_snapshot),
            "breakeven_distances": breakeven_distances,
            "remaining_to_expiry_ms": remaining,
            "close_estimate": public_replay.scrub_public(close_estimate),
            "reference_result": public_replay.scrub_public(reference_result),
        },
        "rows": rows,
        "process": _process(detail),
        "explanations": {
            "baseline": _explanations(fact_baseline),
            "latest": _explanations(fact_latest),
        },
        "limitations_cn": [
            "本视图只比较同一锁定候选的已观察点，不代表完整路径或连续监控已覆盖。",
            "t0 原生盈亏平衡价固定保留；t1 新开信用和平仓估计分行显示。",
            "缺少来源、窗口、费用、深度或时钟时只限制对应行；不会补零或改写冻结事实。",
            "本视图不调用 LLM、不生成交易许可、不记录实际成交。",
        ],
    }
    if latest_point is None:
        output["limitations_cn"].append("尚无后续观察点。")
    if close_estimate.get("gap_reasons"):
        output["limitations_cn"].append("平仓估计存在报价或费用缺口：" + "、".join(close_estimate["gap_reasons"]))
    if reference_result.get("reference_result_lower_bound_btc") is not None:
        output["limitations_cn"].append(
            "保护腿没有足够买盘，平仓借记按保护腿未成交部分计 0 给出上界（含平仓费）"
            f"{_format_value(reference_result.get('close_net_debit_upper_bound_btc'), 'BTC')}，"
            f"对应参考结果下界 {_format_value(reference_result.get('reference_result_lower_bound_btc'), 'BTC')}；"
            "这是保守估计，不是可成交价。")
    return public_replay.scrub_public(output)


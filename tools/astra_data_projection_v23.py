"""Thin wrappers for already captured facts. No network or market inference."""
from copy import deepcopy
import math
from typing import Any, Mapping

if __package__:
    from . import astra_underwriting_discovery_v20 as discovery
    from . import astra_underwriting_v20 as core
else:
    import astra_underwriting_discovery_v20 as discovery
    import astra_underwriting_v20 as core

BRIDGE = "fmz.bridge.snapshots.v1"
GATE = "fmz.spacegate.current.v1"
BOOK = "deribit.btc.vertical.two_leg_book.v1"
DISCOVERY = "deribit.btc.discovery.current.v1"


def _clock(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


# FMZ gate codes that say the net gamma value itself is unusable (missing, wrong asset,
# unknown / future / old clock). Any other reason for valid=false is a market reading.
NET_GAMMA_DATA_CODES = frozenset({
    "SPACE_GATE_GEX_INFO_MISSING", "SPACE_GATE_GEX_INFO_ASSET_MISMATCH",
    "SPACE_GATE_NET_GAMMA_MISSING", "SPACE_GATE_NET_GAMMA_SOURCE_TS_MISSING",
    "SPACE_GATE_NET_GAMMA_SOURCE_TS_FUTURE", "SPACE_GATE_NET_GAMMA_NOT_FRESH",
})
NET_GAMMA_READING_CODES = ("SPACE_GATE_NET_GAMMA_NOT_POSITIVE",)


def _net_gamma_quality(gamma: Mapping[str, Any], gate_codes: Any) -> tuple[str, list[str]]:
    codes = {str(code) for code in gate_codes or [] if code} if isinstance(gate_codes, (list, tuple)) else set()
    readings = [code for code in NET_GAMMA_READING_CODES if code in codes]
    if gamma.get("conflict"):
        readings.append("SPACE_GATE_NET_GAMMA_CONFLICT")
    if gamma.get("valid"):
        return "OK", readings
    value = gamma.get("value")
    numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
    data_codes = sorted(codes & NET_GAMMA_DATA_CODES)
    if numeric and value <= 0 and not data_codes:
        return "OK", sorted(set(readings) | {"SPACE_GATE_NET_GAMMA_NOT_POSITIVE"})
    return "INVALID", data_codes or ["SPACE_GATE_NET_GAMMA_NOT_VALID"]


def fmz_records(engine, fact: Mapping[str, Any], now: int) -> list[dict]:
    ts = _clock(fact.get("snapshot_ts_ms"))
    if ts is None:
        return []
    fields = ("source_hash", "snapshot_ts_ms", "strategy_version", "underlying", "runtime_mode",
              "current_price_usd", "current_price_source", "price_observed_ms", "market_facts")
    bridge = engine.ingest(BRIDGE, {key: fact.get(key) for key in fields},
                           observation_end_ms=ts, retrieved_at_ms=None, ingested_at_ms=now,
                           source_revision=fact.get("source_hash"),
                           data_state="OK" if fact.get("status") == "current" else "PARTIAL",
                           reason_codes=fact.get("gap_reasons") or [])
    records = [engine.read(BRIDGE, now_ms=now, usage="current_fact")]
    facts = fact.get("market_facts") or {}
    gate = facts.get("space_gate") or {}
    gate_ts = _clock(gate.get("observed_at_ms"))
    if gate_ts is not None:
        engine.ingest(GATE, gate, observation_end_ms=gate_ts, retrieved_at_ms=None,
                      ingested_at_ms=now, source_revision=fact.get("source_hash"),
                      parent_record_ids=[bridge["record_id"]], data_state="OK")
        records.append(engine.read(GATE, now_ms=now, usage="space_gate"))
    gamma = gate.get("net_gamma") or {}
    gamma_ts = _clock(gamma.get("source_ts_ms"))
    if gamma_ts is not None:
        # Upstream clock and values stay stable when another FMZ tick repeats
        # the same response; a new bridge timestamp is not a GEX revision.
        stable_gamma = {key: gamma.get(key) for key in
                        ("value", "unit", "sign", "source", "source_ts_ms", "valid", "transition", "conflict")}
        # A conflict (gexmonitor net GEX and the GGR proxy disagree) and a non-positive value
        # (a negative gamma regime) are market readings the space evaluation reports, not
        # invalid data. FMZ's "valid" folds the sign in, so its gate codes separate the two.
        state, codes = _net_gamma_quality(gamma, gate.get("reason_codes"))
        engine.ingest("gex.netgamma.proxy.v1", stable_gamma, observation_end_ms=gamma_ts,
                      retrieved_at_ms=None, ingested_at_ms=now,
                      data_state=state, reason_codes=codes)
        records.append(engine.read("gex.netgamma.proxy.v1", now_ms=now, usage="space_gate"))
    anchor = (facts.get("space_context") or {}).get("anchor") or {}
    anchor_ts = _clock(anchor.get("gex_source_ts_ms"))
    if anchor_ts is not None:
        engine.ingest("gex.effective.accepted.v1", anchor, observation_end_ms=anchor_ts,
                      retrieved_at_ms=None, ingested_at_ms=now,
                      data_state="OK" if anchor.get("ready") else "PARTIAL")
        records.append(engine.read("gex.effective.accepted.v1", now_ms=now, usage="space_gate"))
    macro = facts.get("macro_pressure") or {}
    macro_ts = _clock(macro.get("last_data_time"))
    if macro_ts is not None:
        stable_macro = {key: value for key, value in macro.items() if key not in {"data_age_ms"}}
        engine.ingest("macro.risk_state.components.v1", stable_macro, observation_end_ms=macro_ts,
                      retrieved_at_ms=None, ingested_at_ms=now, data_state="PARTIAL",
                      reason_codes=["FIELD_CLOCKS_AND_RELEASE_SCHEDULE_RETAINED_IN_COMPONENTS"])
        records.append(engine.read("macro.risk_state.components.v1", now_ms=now, usage="background"))
    return records


def qualify_fmz(engine, fact: Mapping[str, Any], now: int) -> dict:
    projected = deepcopy(dict(fact))
    records = fmz_records(engine, projected, now)
    bridge = next((r for r in records if r.get("identity", {}).get("product_id") == BRIDGE), None)
    projected["data_engine_usage"] = deepcopy((bridge or {}).get("usage_decision") or
                                             {"can_use": False, "status": "MISSING"})
    if projected.get("status") == "current" and not projected["data_engine_usage"].get("can_use"):
        projected["status"] = "background_only"
        projected["gap_reasons"] = sorted(set(projected.get("gap_reasons", []) + ["data_engine_fmz_usage_rejected"]))
    # The space structure is evaluation only (2026-10-13): a rejected space input (stale or
    # invalid gate / net gamma) marks the space evaluation, never the fact. It used to turn
    # the whole fact into background_only, which also closed model review.
    rejected = [record for record in records
                if record.get("identity", {}).get("product_id") in {GATE, "gex.netgamma.proxy.v1"}
                and not record.get("usage_decision", {}).get("can_use")]
    projected["space_input_gap_reasons"] = (
        ["data_engine_space_input_usage_rejected"] if rejected else [])
    projected["space_input_rejected"] = [
        {"product_id": record.get("identity", {}).get("product_id"),
         "status": record.get("usage_decision", {}).get("status"),
         "reason_codes": list(record.get("usage_decision", {}).get("reason_codes") or [])}
        for record in rejected]
    return projected


def candidate_manifest(engine, payload: Mapping[str, Any], fact: Mapping[str, Any],
                       discovered: Mapping[str, Any], now: int) -> tuple[dict, list[str]]:
    market = payload["market"]
    contract = core.candidate_identity(payload["candidate"], payload["metadata"], now)
    scope = {"candidate_id": contract["candidate_id"], "quantity_btc": contract["quantity_btc"],
             "short": contract["short_instrument"], "long": contract["long_instrument"]}
    records = fmz_records(engine, fact, now)
    quote = core.visible_credit(contract, market, now)
    book_times = [_clock((market.get(leg + "_book") or {}).get("timestamp")) for leg in ("short", "long")]
    observation = min(t for t in book_times if t is not None) if any(t is not None for t in book_times) else 0
    engine.ingest(BOOK, {"short_book": market.get("short_book"), "long_book": market.get("long_book"),
                         "quantity_btc": contract["quantity_btc"], "leg_received_ts_ms": market.get("leg_received_ts_ms"),
                         "combined_quote": quote}, observation_end_ms=observation,
                  retrieved_at_ms=market.get("received_ts_ms"), ingested_at_ms=now, scope=scope,
                  data_state="OK" if not quote["gap_reasons"] else "INVALID", reason_codes=quote["gap_reasons"])
    book = engine.read(BOOK, now_ms=now, usage="candidate_quote", scope=scope)
    records.append(book)
    records.append(engine.ingest("deribit.btc.option.instrument.v1", payload["metadata"],
                                observation_end_ms=max((payload.get("metadata_received_ts_ms") or {}).values(), default=now),
                                retrieved_at_ms=max((payload.get("metadata_received_ts_ms") or {}).values(), default=now),
                                ingested_at_ms=now, scope=scope))
    records.append(engine.ingest("deribit.btc.index.v1", {"index_price": market["reference_price_usd"],
                                  "reference_source": market["reference_source"],
                                  "short_index": (market.get("short_book") or {}).get("index_price"),
                                  "long_index": (market.get("long_book") or {}).get("index_price")},
                                observation_end_ms=observation, retrieved_at_ms=market.get("received_ts_ms"),
                                ingested_at_ms=now, scope=scope))
    fee = payload.get("fee") or {}
    records.append(engine.ingest("deribit.btc.option.fee_schedule.v1", fee,
                                observation_end_ms=now, retrieved_at_ms=None, ingested_at_ms=now, scope=scope,
                                data_state="OK" if fee.get("basis") in {"configured_assumption", "actual"} else "MISSING"))
    risk = payload.get("risk") or {}
    risk_ts = _clock(risk.get("input_ts_ms"))
    if risk_ts is not None:
        records.append(engine.ingest("risk.astra.frozen_mu.reference.v1", risk,
                                    observation_end_ms=risk_ts, retrieved_at_ms=None, ingested_at_ms=now,
                                    scope=scope, source_revision=risk.get("input_row_hash"),
                                    data_state="OK" if risk.get("support_verified") else "INVALID"))
    discovery_ts = _clock(discovered.get("captured_ts_ms"))
    if discovery_ts is not None:
        d_target = discovered.get("short_delta_target_abs")
        d_max = discovered.get("short_delta_max_abs")
        d_width = discovered.get("width_usd")
        d_qty = discovered.get("quantity_btc")
        d_hours = discovered.get("target_hours")
        d_scope = {
            "asset": "BTC",
            "target_hours": int(d_hours) if isinstance(d_hours, (int, float)) and not isinstance(d_hours, bool) and float(d_hours).is_integer() else (float(d_hours) if isinstance(d_hours, (int, float)) and not isinstance(d_hours, bool) else 24),
            "width_usd": int(d_width) if isinstance(d_width, (int, float)) and not isinstance(d_width, bool) and float(d_width).is_integer() else (float(d_width) if isinstance(d_width, (int, float)) and not isinstance(d_width, bool) else 2000),
            "quantity_btc": int(d_qty) if isinstance(d_qty, (int, float)) and not isinstance(d_qty, bool) and float(d_qty).is_integer() else (float(d_qty) if isinstance(d_qty, (int, float)) and not isinstance(d_qty, bool) else 1),
            "delta_target": round(float(d_target), 6) if isinstance(d_target, (int, float)) and not isinstance(d_target, bool) and math.isfinite(float(d_target)) else None,
            "delta_max": round(float(d_max), 6) if isinstance(d_max, (int, float)) and not isinstance(d_max, bool) else discovery.DEFAULT_SHORT_DELTA_MAX_ABS,
        }
        records.append(engine.ingest(DISCOVERY, discovered, observation_end_ms=discovery_ts,
                                    retrieved_at_ms=None, ingested_at_ms=now,
                                    scope=d_scope))
    critical = {BOOK: "candidate_quote", "deribit.btc.option.instrument.v1": "contract_definition",
                "deribit.btc.index.v1": "candidate_quote", "deribit.btc.option.fee_schedule.v1": "underwriting_accounting",
                "risk.astra.frozen_mu.reference.v1": "underwriting_accounting"}
    qualified = []
    gaps = []
    for record in records:
        product_id = record.get("identity", {}).get("product_id")
        if product_id in critical:
            record = engine.read(product_id, now_ms=now, usage=critical[product_id], scope=scope)
            if not record.get("usage_decision", {}).get("can_use"):
                gaps.append("data_engine_quote_usage_rejected" if product_id == BOOK else "data_engine_required_source_usage_rejected")
        qualified.append(record)
    manifest = engine.freeze(qualified, cutoff_at_ms=now, candidate_id=contract["candidate_id"])
    return manifest, gaps

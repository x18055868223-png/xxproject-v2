"""Bounded immutable input cache and display-only projections.

Qualification and accounting always run on original inputs before projection.
No clock, value, binding, or permission is synthesized here.
"""
from collections.abc import MutableMapping
import gzip
import io
import json

try:
    from . import astra_underwriting_discovery_v20 as _discovery
except ImportError:
    import astra_underwriting_discovery_v20 as _discovery


def gzip_json(value, *, compresslevel=1):
    """Serialize without materializing a second full JSON string/byte pair."""
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", compresslevel=compresslevel, mtime=0) as zipped:
        with io.TextIOWrapper(zipped, encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return buffer.getvalue()


class CompressedPoints(MutableMapping):
    def __init__(self, max_items=12, max_bytes=16 * 1024 * 1024):
        self.entries = {}
        self.max_items = max_items
        self.max_bytes = max_bytes

    @property
    def stored_bytes(self):
        return sum(len(value) for value in self.entries.values())

    def __getitem__(self, key):
        with gzip.GzipFile(fileobj=io.BytesIO(self.entries[key]), mode="rb") as zipped:
            return json.load(io.TextIOWrapper(zipped, encoding="utf-8"))

    def __setitem__(self, key, value):
        packed = gzip_json(value)
        if len(packed) > self.max_bytes:
            raise ValueError("lockable_input_size_budget_exceeded")
        self.entries[key] = packed
        while len(self.entries) > self.max_items or self.stored_bytes > self.max_bytes:
            del self.entries[next(iter(self.entries))]

    def __delitem__(self, key):
        del self.entries[key]

    def touch(self, key):
        """Mark an existing entry as most recently used, so eviction takes older ones first."""
        if key in self.entries:
            self.entries[key] = self.entries.pop(key)

    def __iter__(self):
        return iter(self.entries)

    def __len__(self):
        return len(self.entries)

    def __contains__(self, key):
        return key in self.entries


def reading_value(value):
    """Omit source bodies, retain their identities, clocks and qualifications."""
    if isinstance(value, list):
        return [reading_value(item) for item in value]
    if not isinstance(value, dict):
        return value
    source_record = "record_id" in value and "identity" in value and "content" in value
    result = {key: reading_value(item) for key, item in value.items()
              if not (source_record and key == "content") and key != "source_dependencies"}
    if source_record:
        result["content_deferred"] = True
    if "source_dependencies" in value:
        result["source_dependencies_deferred"] = True
    return result


def daily_summaries(values):
    return [{**{key: item.get(key) for key in ("schema", "snapshot_id", "recorded_ts_ms", "bjt_day", "space_gate")},
             "candidates": [{key: candidate.get(key) for key in ("side", "candidate_id", "snapshot_id", "review")}
                            for candidate in item.get("candidates", [])]}
            for item in values or []]


def workbench_reading(view):
    source = {key: value for key, value in view.items() if key not in {"btc_map_projection", "daily_snapshots"}}
    source["daily_snapshots"] = daily_summaries(view.get("daily_snapshots"))
    result = reading_value(source)
    result["display_projection"] = "workbench_reading@1.0.0"
    for candidate in result.get("candidates", []):
        identity = (candidate.get("snapshot") or {}).get("snapshot_id")
        if identity:
            candidate["evidence_url"] = "/api/workbench/candidate-evidence/" + identity
    return result


_PAGE_CANDIDATE_KEYS = (
    "side", "status", "error", "snapshot", "discovery", "current_questions", "reading_guidance", "wpem_summary",
    "review_validity", "review_gate", "observation_review", "lock_availability", "current_usage",
    "remaining_to_expiry_ms", "review_display", "evidence_url", "space_gate", "decision_reduction", "market_marks", "upstream", "error_type", "spatial_position",
    "exogenous_events", "entry_warnings", "readings", "unsuitable",
    "last_valid_candidate", "held_capture", "capture_gaps", "discovery_status", "formal_evidence_eligible", "live_lock_eligible", "display_continuity",
)
_PAGE_SNAPSHOT_DROP = {"data_identity", "origins", "llm_review"}
_PAGE_DISPLAY_DROP = {"observation_lineage"}


def workbench_page(reading):
    """What the v3 page draws, nothing more: source identities, WPEM proof bodies,
    full receipts already projected into review_display, and MAP presentation
    stay on the reading and full views. Builds new containers; never mutates."""
    page = {key: value for key, value in reading.items()
            if key not in {"discovery", "btc_map_current_usage", "btc_map", "data_health", "manual_review_state", "candidates"}}
    page["display_projection"] = "workbench_page@1.0.0"
    btc_map = reading.get("btc_map") or {}
    page["btc_map"] = {key: btc_map.get(key) for key in ("current_price_usd", "background", "reference_pool", "display_stale") if key in btc_map}
    state = reading.get("manual_review_state") or {}
    page["manual_review_state"] = {
        **{key: value for key, value in state.items() if key not in {"last_result", "previous_valid_result"}},
        **{key: {"status": (state.get(key) or {}).get("status")} for key in ("last_result", "previous_valid_result")
           if isinstance(state.get(key), dict)},
    }
    health = reading.get("data_health") or {}
    products = {}
    for product_id, product in (health.get("products") or {}).items():
        entries = list(product.get("current") or [])
        first = None
        if product_id == "deribit.btc.discovery.current.v1":
            primary = [
                e for e in entries
                if isinstance(e, dict) and isinstance(e.get("scope"), dict)
                and e["scope"].get("capture_contract") == _discovery.DEFAULT_CAPTURE_CONTRACT
                and isinstance(e["scope"].get("delta_target"), (int, float))
                and not isinstance(e["scope"].get("delta_target"), bool)
                and abs(float(e["scope"]["delta_target"]) - _discovery.DEFAULT_SHORT_DELTA_TARGET_ABS) <= 1e-6
            ]
            has_contract_entry = any(
                isinstance(e, dict) and isinstance(e.get("scope"), dict)
                and e["scope"].get("capture_contract") == _discovery.DEFAULT_CAPTURE_CONTRACT
                for e in entries
            )
            if primary:
                primary.sort(key=lambda e: int(e.get("observation_end_ms") or 0), reverse=True)
                first = primary[0]
        if first is None and entries and not (product_id == "deribit.btc.discovery.current.v1" and has_contract_entry):
            dict_entries = [e for e in entries if isinstance(e, dict)]
            if product_id == "deribit.btc.discovery.current.v1":
                dict_entries = [
                    e for e in dict_entries
                    if isinstance(e.get("scope"), dict)
                    and isinstance(e["scope"].get("delta_target"), (int, float))
                    and not isinstance(e["scope"].get("delta_target"), bool)
                    and abs(float(e["scope"]["delta_target"]) - _discovery.DEFAULT_SHORT_DELTA_TARGET_ABS) <= 1e-6
                ]
            first = max(dict_entries, key=lambda e: int(e.get("observation_end_ms") or 0)) if dict_entries else None
        products[product_id] = {
            **{key: product.get(key) for key in ("status", "collector_id", "affected_consumers", "usage_decision", "capture_state", "next_retry_at_ms", "last_error_code") if key in product},
            "current": [{key: first.get(key) for key in ("usage_decision", "observation_end_ms", "data_state")}] if isinstance(first, dict) else [],
        }
    page["data_health"] = {"generated_at_ms": health.get("generated_at_ms"), "products": products}
    candidates = []
    for item in reading.get("candidates") or []:
        candidate = {key: item.get(key) for key in _PAGE_CANDIDATE_KEYS if key in item}
        snapshot = candidate.get("snapshot")
        if isinstance(snapshot, dict):
            candidate["snapshot"] = {key: value for key, value in snapshot.items() if key not in _PAGE_SNAPSHOT_DROP}
        display = candidate.get("review_display")
        if isinstance(display, dict):
            candidate["review_display"] = {key: value for key, value in display.items() if key not in _PAGE_DISPLAY_DROP}
        discovery = candidate.get("discovery")
        if isinstance(discovery, dict):
            candidate["discovery"] = {key: value for key, value in discovery.items() if key != "metadata"}
        dc = candidate.get("display_continuity")
        if isinstance(dc, dict) and isinstance(dc.get("snapshot"), dict):
            dc["snapshot"] = {key: value for key, value in dc["snapshot"].items() if key not in _PAGE_SNAPSHOT_DROP}
        candidates.append(candidate)
    page["candidates"] = candidates
    return page

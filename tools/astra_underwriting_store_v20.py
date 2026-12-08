"""Append-only local store for Astra v2.0 underwriting snapshots.

The store is deliberately outside FMZ execution. It only freezes local
read-only candidate snapshots, deduplicates repeated entry origins, and binds
optional already-produced reviews to the exact snapshot they reviewed.
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Mapping, Sequence

if __package__:
    from . import astra_underwriting_v20 as core
else:  # direct execution/import from tools/
    import astra_underwriting_v20 as core


EVENT_SCHEMA = "astra_underwriting_store_event@2.0.0"
STATE_SCHEMA = "astra_underwriting_store_state@2.0.0"
CARD_ANNEX_SCHEMA = "astra_underwriting_card_annex@2.0.0"

SNAPSHOT_EVENT = "snapshot_recorded"
ORIGIN_EVENT = "snapshot_origins_merged"
INVALIDATION_EVENT = "snapshot_invalidated"
REVIEW_EVENT = "review_attached"

ATTENTION_STATUSES = {"expired_or_stale", "information_gap", "reference_insufficient"}
FORBIDDEN_REVIEW_FIELDS = {
    "contract",
    "market",
    "fee",
    "risk",
    "economics",
    "liability",
    "execution_allowed",
    "snapshot",
    "candidate",
    "metadata",
}

_APPEND_LOCK = threading.Lock()


def _canonical(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _now_ms() -> int:
    return int(time.time() * 1000)


@contextmanager
def _exclusive_file_lock(target_path: str | Path):
    lock_path = Path(str(target_path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _event(event_type: str, body: Mapping[str, Any], now_ms: int | None) -> dict[str, Any]:
    recorded_ms = _now_ms() if now_ms is None else int(now_ms)
    event = {
        "schema": EVENT_SCHEMA,
        "event_type": event_type,
        "recorded_ts_ms": recorded_ms,
        **dict(body),
    }
    event["event_id"] = _hash({"event": event, "time_ns": time.time_ns()})
    return event


def read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_json(path: str | Path, value: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_canonical(value) + "\n", encoding="utf-8")


def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    path = Path(path)
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8-sig") as handle:
        for line_no, line in enumerate(handle, start=1):
            text = line.strip()
            if not text:
                continue
            try:
                value = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path} line {line_no} is not valid JSON") from exc
            if not isinstance(value, dict):
                raise ValueError(f"{path} line {line_no} is not a JSON object")
            rows.append(value)
    return rows


def append_jsonl(path: str | Path, rows: Sequence[Mapping[str, Any]]) -> None:
    with _APPEND_LOCK:
        with _exclusive_file_lock(path):
            _append_jsonl_unlocked(path, rows)


def _append_jsonl_unlocked(path: str | Path, rows: Sequence[Mapping[str, Any]]) -> None:
    if not rows:
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = "".join(_canonical(dict(row)) + "\n" for row in rows).encode("utf-8")
    with path.open("ab") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _origins(snapshot: Mapping[str, Any]) -> list[str]:
    origins = sorted(set(snapshot.get("origins") or []))
    if not origins or set(origins) - core.ORIGINS:
        raise ValueError("snapshot origins are invalid")
    return origins


def _validate_snapshot(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    if snapshot.get("schema") != core.SCHEMA:
        raise ValueError("unsupported underwriting snapshot schema")
    core.llm_applicability_packet(snapshot)
    return deepcopy(dict(snapshot))


def _empty_state() -> dict[str, Any]:
    return {
        "schema": STATE_SCHEMA,
        "snapshots": {},
        "order": [],
        "candidate_order": {},
        "active_by_candidate": {},
    }


def rebuild_state(path: str | Path) -> dict[str, Any]:
    return _advance_state(_empty_state(), read_jsonl(path))


def _advance_state(base: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Apply ledger rows on top of an already replayed state.

    `base` is never mutated: containers are copied and an entry is copied before
    it changes, so readers still holding `base` keep a consistent object. Frozen
    snapshot bodies are shared. Replaying rows A then rows B equals replaying A+B.
    """
    state = {
        "schema": STATE_SCHEMA,
        "snapshots": dict(base["snapshots"]),
        "order": list(base["order"]),
        "candidate_order": {key: list(value) for key, value in base["candidate_order"].items()},
        "active_by_candidate": dict(base["active_by_candidate"]),
    }
    copied: set[str] = set()

    def _entry(snapshot_id: Any) -> dict[str, Any] | None:
        entry = state["snapshots"].get(snapshot_id)
        if entry is not None and snapshot_id not in copied:
            entry = {**entry, "origins": set(entry["origins"])}
            state["snapshots"][snapshot_id] = entry
            copied.add(snapshot_id)
        return entry

    for row in rows:
        if row.get("schema") != EVENT_SCHEMA:
            raise ValueError("unsupported underwriting ledger event schema")
        event_type = row.get("event_type")
        if event_type == SNAPSHOT_EVENT:
            snapshot = _validate_snapshot(row.get("snapshot") or {})
            snapshot_id = snapshot["snapshot_id"]
            origins = set(row.get("origins") or _origins(snapshot))
            entry = _entry(snapshot_id)
            if entry is None:
                candidate_id = snapshot["candidate_id"]
                candidate_order = state["candidate_order"].setdefault(candidate_id, [])
                candidate_order.append(snapshot_id)
                entry = {
                    "snapshot": snapshot,
                    "origins": set(),
                    "candidate_id": candidate_id,
                    "version": len(candidate_order),
                    "first_event_id": row.get("event_id"),
                    "first_recorded_ts_ms": row.get("recorded_ts_ms"),
                    "latest_event_id": row.get("event_id"),
                    "latest_recorded_ts_ms": row.get("recorded_ts_ms"),
                    "invalidated_by_snapshot_id": None,
                    "invalidated_reason": None,
                    "invalidated_ts_ms": None,
                    "review": None,
                }
                state["snapshots"][snapshot_id] = entry
                copied.add(snapshot_id)
                state["order"].append(snapshot_id)
                state["active_by_candidate"][candidate_id] = snapshot_id
            entry["origins"].update(origins)
            entry["latest_event_id"] = row.get("event_id")
            entry["latest_recorded_ts_ms"] = row.get("recorded_ts_ms")
        elif event_type == ORIGIN_EVENT:
            entry = _entry(row.get("snapshot_id"))
            if entry is None:
                raise ValueError("origin merge references an unknown snapshot")
            entry["origins"].update(row.get("origins") or [])
            entry["latest_event_id"] = row.get("event_id")
            entry["latest_recorded_ts_ms"] = row.get("recorded_ts_ms")
        elif event_type == INVALIDATION_EVENT:
            entry = _entry(row.get("snapshot_id"))
            if entry is None:
                raise ValueError("invalidation references an unknown snapshot")
            entry["invalidated_by_snapshot_id"] = row.get("invalidated_by_snapshot_id")
            entry["invalidated_reason"] = row.get("reason")
            entry["invalidated_ts_ms"] = row.get("recorded_ts_ms")
            entry["latest_event_id"] = row.get("event_id")
            entry["latest_recorded_ts_ms"] = row.get("recorded_ts_ms")
        elif event_type == REVIEW_EVENT:
            entry = _entry(row.get("snapshot_id"))
            if entry is None:
                raise ValueError("review references an unknown snapshot")
            entry["review"] = {
                "status": "attached",
                "reviewed_snapshot_id": row.get("snapshot_id"),
                "review_hash": row.get("review_hash"),
                "review": deepcopy(row.get("review")),
                "recorded_ts_ms": row.get("recorded_ts_ms"),
                "event_id": row.get("event_id"),
            }
            entry["latest_event_id"] = row.get("event_id")
            entry["latest_recorded_ts_ms"] = row.get("recorded_ts_ms")
        else:
            raise ValueError(f"unsupported underwriting ledger event type: {event_type}")

    for snapshot_id, entry in state["snapshots"].items():
        if entry["invalidated_by_snapshot_id"] is not None:
            continue
        state["active_by_candidate"][entry["candidate_id"]] = snapshot_id
    return state


def _snapshot_with_store_fields(entry: Mapping[str, Any]) -> dict[str, Any]:
    snapshot = deepcopy(entry["snapshot"])
    snapshot["origins"] = sorted(entry["origins"])
    if entry.get("review"):
        review = entry["review"]
        snapshot["llm_review"] = {
            "status": "attached",
            "reviewed_snapshot_id": review["reviewed_snapshot_id"],
            "review_hash": review["review_hash"],
        }
    return snapshot


def _attention(entry: Mapping[str, Any]) -> dict[str, Any]:
    snapshot = entry["snapshot"]
    reasons: list[str] = []
    if entry.get("invalidated_by_snapshot_id"):
        reasons.append("snapshot_invalidated_by_newer_version")
    if snapshot.get("status") in ATTENTION_STATUSES:
        reasons.append(f"snapshot_status_{snapshot.get('status')}")
    should_surface = bool(reasons)
    return {
        "should_surface": should_surface,
        "suppression_allowed": not should_surface,
        "reminder_cooldown_can_hide": False if should_surface else True,
        "reasons": reasons,
    }


def build_card_annex(state: Mapping[str, Any], snapshot_id: str) -> dict[str, Any]:
    entry = state["snapshots"].get(snapshot_id)
    if entry is None:
        raise KeyError(f"unknown snapshot_id: {snapshot_id}")
    active = state["active_by_candidate"].get(entry["candidate_id"]) == snapshot_id
    return {
        "schema": CARD_ANNEX_SCHEMA,
        "snapshot": _snapshot_with_store_fields(entry),
        "store": {
            "ledger_schema": EVENT_SCHEMA,
            "snapshot_id": snapshot_id,
            "candidate_id": entry["candidate_id"],
            "version": entry["version"],
            "is_active_version": active,
            "invalidated_by_snapshot_id": entry.get("invalidated_by_snapshot_id"),
            "invalidated_reason": entry.get("invalidated_reason"),
            "origins": sorted(entry["origins"]),
            "origin_count_collapsed": len(entry["origins"]),
            "sample_unit": "candidate_snapshot",
            "dedupe_basis": "snapshot_id_excluding_origin",
            "first_recorded_ts_ms": entry.get("first_recorded_ts_ms"),
            "latest_recorded_ts_ms": entry.get("latest_recorded_ts_ms"),
        },
        "review_annex": deepcopy(entry.get("review")) or {
            "status": "not_attached",
            "reviewed_snapshot_id": None,
        },
        "operator_attention": _attention(entry),
        "execution_allowed": False,
    }


def transient_card_annex(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    snapshot = _validate_snapshot(snapshot)
    entry = {
        "snapshot": snapshot,
        "origins": set(_origins(snapshot)),
        "candidate_id": snapshot["candidate_id"],
        "version": 1,
        "first_recorded_ts_ms": None,
        "latest_recorded_ts_ms": None,
        "invalidated_by_snapshot_id": None,
        "invalidated_reason": None,
        "review": None,
    }
    state = _empty_state()
    state["snapshots"][snapshot["snapshot_id"]] = entry
    state["active_by_candidate"][snapshot["candidate_id"]] = snapshot["snapshot_id"]
    return build_card_annex(state, snapshot["snapshot_id"])


def _bound_review_id(review: Mapping[str, Any], explicit_snapshot_id: str | None) -> str:
    if not isinstance(review, Mapping):
        raise ValueError("review must be a JSON object")
    review_ids = [
        review.get("reviewed_snapshot_id"),
        review.get("snapshot_id"),
        review.get("source_snapshot_id"),
    ]
    bound = next((str(item) for item in review_ids if item), None)
    if not bound:
        raise ValueError("review must contain a reviewed_snapshot_id")
    if explicit_snapshot_id and str(explicit_snapshot_id) != bound:
        raise ValueError("review snapshot identifiers disagree")
    for item in review_ids:
        if item and str(item) != bound:
            raise ValueError("review snapshot identifiers disagree")
    return bound


def _validate_review_payload(review: Mapping[str, Any]) -> dict[str, Any]:
    clean = deepcopy(dict(review))
    forbidden = sorted(FORBIDDEN_REVIEW_FIELDS.intersection(clean))
    if forbidden:
        raise ValueError("review cannot replace snapshot fields: " + ",".join(forbidden))
    return clean


def _validate_same_snapshot_review(snapshot: Mapping[str, Any], review: Mapping[str, Any]) -> None:
    """The ledger itself accepts only a validated, current v2 causal review."""
    if __package__:
        from . import astra_underwriting_review_v20 as review_core
    else:
        import astra_underwriting_review_v20 as review_core

    expected = {"schema", "status", "response_protocol", "reviewed_snapshot_id",
                "candidate_id", "packet_hash", "projection_hash", "claim_catalog_hash",
                "applicability", "selected_claim_ids", "selected_counter_ids",
                "selected_gap_ids", "selected_reassess_condition_ids", "supports",
                "counters", "q1", "q2", "gaps_cn", "reassess_if_cn", "summary_cn",
                "deterministic_financials", "http_calls"}
    wpem_evidence = None
    review_input = None
    if review.get("response_protocol") in {"bounded_claim_ids@2.5.0", "bounded_claim_ids@2.6.2", "evidence_points@2.6.4"}:
        expected.update({"wpem_evidence", "review_validity"})
        if review.get("response_protocol") in {"bounded_claim_ids@2.6.2", "evidence_points@2.6.4"}:
            expected.add("llm_explanation")
        if review.get("response_protocol") == "evidence_points@2.6.4":
            expected.update({"decision_trace", "selection_origin"})
        wpem_evidence = review.get("wpem_evidence")
        if not isinstance(wpem_evidence, Mapping):
            raise ValueError("WPEM review requires its frozen evidence")
        if __package__:
            from . import astra_wpem_product_review_v1 as product
        else:
            import astra_wpem_product_review_v1 as product
        validity = review.get("review_validity") or {}
        # Replay the recorded contract, never silently upgrade a historical input.
        review_input = product._rebuilt_review_input_for_schema(
            snapshot, wpem_evidence, research_only=False,
            model=validity.get("model"), schema=validity.get("review_input_version"))
    if set(review) != expected or review.get("schema") != review_core.SCHEMA or review.get("status") != "OK":
        raise ValueError("only a complete v2 causal review may be attached")
    if (snapshot["data_identity"]["kind"] in {"historical_replay", "synthetic_fixture"}
            or snapshot["market"]["reference_source"] == "synthetic_fixture"):
        raise ValueError("synthetic or historical snapshot cannot receive a live review")
    allowed_http_calls = {1} if review.get("response_protocol") == "evidence_points@2.6.4" else {1, 2}
    if (review.get("candidate_id") != snapshot["candidate_id"]
            or review.get("packet_hash") != core._hash(core.llm_applicability_packet(snapshot))
            or type(review.get("http_calls")) is not int
            or review["http_calls"] not in allowed_http_calls):
        raise ValueError("review packet or candidate identity does not match the frozen snapshot")
    payload = {key: review[key] for key in (
        "response_protocol", "reviewed_snapshot_id", "projection_hash",
        "claim_catalog_hash", "applicability", "selected_claim_ids",
        "selected_counter_ids", "selected_gap_ids",
        "selected_reassess_condition_ids")}
    if review.get("response_protocol") == "bounded_claim_ids@2.6.2":
        explanation = review.get("llm_explanation") if isinstance(review.get("llm_explanation"), Mapping) else {}
        payload["explanation"] = {
            key: {
                "text_cn": (explanation.get(key) or {}).get("text_cn"),
                "evidence_refs": (explanation.get(key) or {}).get("evidence_refs"),
            }
            for key in ("q1", "q2")
        }
    elif review.get("response_protocol") == "evidence_points@2.6.4":
        explanation = review.get("llm_explanation") or {}
        payload = {"response_protocol": review["response_protocol"]}
        for key in ("q1", "q2"):
            payload[key] = [
                {"text_cn": point.get("text_cn"), "evidence_refs": point.get("evidence_refs")}
                for point in (explanation.get(key) or {}).get("points", [])
                if isinstance(point, Mapping)
            ]
    normalized = review_core.validate_wire_response(snapshot, payload, review_input=review_input,
                                                    wpem_evidence=wpem_evidence)
    for key in expected - {"http_calls"}:
        if review.get(key) != normalized.get(key):
            raise ValueError("review normalized fields do not match the bounded catalog")


_TAIL_CHECK_BYTES = 256
_REVIEWED_LRU_MAX = 16
_FAST_HEAD_BYTES = 4096
_FAST_TAIL_BYTES = 4096

_RE_EVENT_TYPE = re.compile(rb'"event_type"\s*:\s*"([^"\\]+)"')
_RE_CANDIDATE_ID = re.compile(rb'"candidate_id"\s*:\s*"([^"\\]+)"')
_RE_EVENT_ID = re.compile(rb'"event_id"\s*:\s*"([^"\\]+)"')
_RE_RECORDED_TS = re.compile(rb'"recorded_ts_ms"\s*:\s*(-?\d+)')
_RE_ORIGINS = re.compile(rb'"origins"\s*:\s*(\[[^\]]*\])')
_RE_TAIL_SNAPSHOT_ID = re.compile(rb',"snapshot_id"\s*:\s*"([^"\\]+)"\s*\}\s*$')
_RE_TAIL_REVIEW_META = re.compile(
    rb',"review_hash"\s*:\s*"([^"\\]+)"\s*,\s*"schema"\s*:\s*"[^"\\]+"\s*,\s*"snapshot_id"\s*:\s*"([^"\\]+)"\s*\}\s*$'
)


def _slim_snapshot_for_index(snapshot: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Keep display/delta fields of a reviewed snapshot while dropping multi-MB source manifests."""
    if not isinstance(snapshot, Mapping):
        return None
    out: dict[str, Any] = {}
    for key, value in snapshot.items():
        if key == "data_identity":
            continue
        out[key] = deepcopy(value)
    data_identity = snapshot.get("data_identity")
    if isinstance(data_identity, Mapping):
        slim_identity: dict[str, Any] = {}
        if "kind" in data_identity:
            slim_identity["kind"] = data_identity.get("kind")
        btc_map = data_identity.get("btc_map")
        if isinstance(btc_map, Mapping):
            bg = btc_map.get("background")
            slim_map: dict[str, Any] = {}
            if "map_id" in btc_map:
                slim_map["map_id"] = btc_map.get("map_id")
            if isinstance(bg, Mapping):
                slim_map["background"] = {
                    k: deepcopy(bg[k])
                    for k in ("allocation", "inventory", "financing", "external_conditions")
                    if k in bg
                }
            if slim_map:
                slim_identity["btc_map"] = slim_map
        if slim_identity:
            out["data_identity"] = slim_identity
    return out


def _slim_review_for_index(review: Any) -> Any:
    """Drop multi-MB frozen wpem_evidence from in-memory index entries; full review stays on disk."""
    if not isinstance(review, Mapping):
        return deepcopy(review)
    return {key: deepcopy(value) for key, value in review.items() if key != "wpem_evidence"}


def _extract_snapshot_meta_fast(line: bytes) -> tuple[str, str | None, list[str] | None, int | None] | None:
    """Extract canonical snapshot_recorded header/tail metadata without full multi-MB json.loads."""
    if len(line) <= _FAST_HEAD_BYTES:
        return None
    head = line[:_FAST_HEAD_BYTES]
    sep = head.find(b'"snapshot":')
    if sep < 0:
        return None
    prefix = head[:sep]
    ev = _RE_EVENT_TYPE.search(prefix)
    if not ev or ev.group(1) != b"snapshot_recorded":
        return None
    tail = line[-_FAST_TAIL_BYTES:]
    sid_m = _RE_TAIL_SNAPSHOT_ID.search(tail)
    cid_m = _RE_CANDIDATE_ID.search(prefix)
    ts_m = _RE_RECORDED_TS.search(prefix)
    org_m = _RE_ORIGINS.search(prefix)
    if not (sid_m and cid_m and ts_m and org_m):
        return None
    try:
        sid = sid_m.group(1).decode("utf-8")
        cid = cid_m.group(1).decode("utf-8")
        ts = int(ts_m.group(1))
        origins = json.loads(org_m.group(1).decode("utf-8"))
        if not isinstance(origins, list) or not all(isinstance(x, str) for x in origins):
            return None
        return sid, cid, origins, ts
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return None


def _extract_review_meta_fast(line: bytes) -> tuple[str, str | None, str | None, int | None, str | None] | None:
    """Extract canonical review_attached metadata without parsing multi-MB wpem_evidence."""
    if len(line) <= _FAST_HEAD_BYTES:
        return None
    head = line[:_FAST_HEAD_BYTES]
    sep = head.find(b'"review":')
    if sep < 0:
        return None
    prefix = head[:sep]
    ev = _RE_EVENT_TYPE.search(prefix)
    if not ev or ev.group(1) != b"review_attached":
        return None
    tail = line[-_FAST_TAIL_BYTES:]
    tail_m = _RE_TAIL_REVIEW_META.search(tail)
    ts_m = _RE_RECORDED_TS.search(prefix)
    eid_m = _RE_EVENT_ID.search(prefix)
    if not (tail_m and ts_m):
        return None
    try:
        rhash = tail_m.group(1).decode("utf-8")
        sid = tail_m.group(2).decode("utf-8")
        ts = int(ts_m.group(1))
        eid = eid_m.group(1).decode("utf-8") if eid_m else None
        cid_m = _RE_CANDIDATE_ID.search(prefix)
        cid = cid_m.group(1).decode("utf-8") if cid_m else None
        return sid, cid, rhash, ts, eid
    except (UnicodeDecodeError, ValueError):
        return None


def _empty_meta_index() -> dict[str, Any]:
    return {
        "snapshots": {},
        "order": [],
        "candidate_order": {},
        "active_by_candidate": {},
    }


def _build_card_annex_from_entry(
    entry: Mapping[str, Any],
    snapshot_id: str,
    *,
    is_active_version: bool,
) -> dict[str, Any]:
    return {
        "schema": CARD_ANNEX_SCHEMA,
        "snapshot": _snapshot_with_store_fields(entry),
        "store": {
            "ledger_schema": EVENT_SCHEMA,
            "snapshot_id": snapshot_id,
            "candidate_id": entry["candidate_id"],
            "version": entry["version"],
            "is_active_version": is_active_version,
            "invalidated_by_snapshot_id": entry.get("invalidated_by_snapshot_id"),
            "invalidated_reason": entry.get("invalidated_reason"),
            "origins": sorted(entry["origins"]),
            "origin_count_collapsed": len(entry["origins"]),
            "sample_unit": "candidate_snapshot",
            "dedupe_basis": "snapshot_id_excluding_origin",
            "first_recorded_ts_ms": entry.get("first_recorded_ts_ms"),
            "latest_recorded_ts_ms": entry.get("latest_recorded_ts_ms"),
        },
        "review_annex": deepcopy(entry.get("review")) or {
            "status": "not_attached",
            "reviewed_snapshot_id": None,
        },
        "operator_attention": _attention(entry),
        "execution_allowed": False,
    }


class UnderwritingLedger:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        # (file identity, consumed offset, consumed line count, bytes before offset, state)
        self._cache: tuple[Any, int, int, bytes, dict[str, Any]] | None = None
        # Lightweight byte-offset metadata index (never retains snapshot or review bodies in RAM).
        self._meta_cache: tuple[Any, int, int, bytes, dict[str, Any]] | None = None
        # Bounded LRU of slim reviewed entries for O(1) workbench lookups.
        self._reviewed_entry_lru: OrderedDict[str, tuple[tuple[int, int] | None, dict[str, Any]]] = OrderedDict()
        self._cache_lock = threading.Lock()

    def has_full_state_cache(self) -> bool:
        with self._cache_lock:
            return self._cache is not None

    def drop_cache(self) -> None:
        with self._cache_lock:
            self._cache = None
            self._meta_cache = None
            self._reviewed_entry_lru.clear()

    def drop_full_state_cache(self) -> None:
        with self._cache_lock:
            self._cache = None

    def warm_index(self) -> int:
        """Build/advance only the lightweight byte-offset metadata index."""
        return len(self._meta_index()["snapshots"])

    def state(self) -> dict[str, Any]:
        """The replayed ledger. Append-only growth is replayed incrementally (only the new
        complete lines); any other change of the file replays it whole. The returned state is
        shared: callers only read it."""
        with self._cache_lock:
            try:
                st = self.path.stat()
            except FileNotFoundError:
                self._cache = None
                return _empty_state()
            identity = (st.st_dev, st.st_ino)
            cache = self._cache
            with self.path.open("rb") as handle:
                if (cache is not None and cache[0] == identity and st.st_size >= cache[1]
                        and self._tail_matches(handle, cache[1], cache[3])):
                    _identity, offset, line_no, _tail, state = cache
                else:
                    offset, line_no, state = 0, 0, _empty_state()
                handle.seek(offset)
                rows: list[dict[str, Any]] = []
                unterminated: dict[str, Any] | None = None
                while True:
                    line = handle.readline()
                    if not line:
                        break
                    text = line.decode("utf-8-sig" if offset == 0 else "utf-8").strip()
                    if not line.endswith(b"\n"):
                        # The last line without its newline: used when it already parses (as the
                        # full replay did), but never cached, so it is replayed again once complete.
                        try:
                            value = json.loads(text) if text else None
                        except json.JSONDecodeError:
                            value = None  # still being written
                        unterminated = value if isinstance(value, dict) else None
                        break
                    line_no += 1
                    offset += len(line)
                    if not text:
                        continue
                    try:
                        value = json.loads(text)
                    except json.JSONDecodeError as exc:
                        raise ValueError(f"{self.path} line {line_no} is not valid JSON") from exc
                    if not isinstance(value, dict):
                        raise ValueError(f"{self.path} line {line_no} is not a JSON object")
                    rows.append(value)
                if rows:
                    state = _advance_state(state, rows)
                start = max(0, offset - _TAIL_CHECK_BYTES)
                handle.seek(start)
                tail = handle.read(offset - start)
            self._cache = (identity, offset, line_no, tail, state)
            return _advance_state(state, [unterminated]) if unterminated is not None else state

    def _meta_index(self) -> dict[str, Any]:
        """Incremental byte-offset metadata index; never retains full snapshot or review bodies."""
        with self._cache_lock:
            try:
                st = self.path.stat()
            except FileNotFoundError:
                self._meta_cache = None
                self._reviewed_entry_lru.clear()
                return _empty_meta_index()
            identity = (st.st_dev, st.st_ino)
            cache = self._meta_cache
            with self.path.open("rb") as handle:
                if (cache is not None and cache[0] == identity and st.st_size >= cache[1]
                        and self._tail_matches(handle, cache[1], cache[3])):
                    _id, offset, line_no, _tail, base_index = cache
                    shared_base = True
                else:
                    offset, line_no, base_index = 0, 0, _empty_meta_index()
                    shared_base = False
                    self._reviewed_entry_lru.clear()
                handle.seek(offset)
                snapshots: dict[str, dict[str, Any]] = base_index["snapshots"]
                order: list[str] = base_index["order"]
                candidate_order: dict[str, list[str]] = base_index["candidate_order"]
                copied_entries: set[str] = set()
                dirty = False

                def _ensure_mutable() -> None:
                    nonlocal snapshots, order, candidate_order, shared_base, dirty
                    if not dirty:
                        if shared_base:
                            snapshots = dict(snapshots)
                            order = list(order)
                            candidate_order = {k: list(v) for k, v in candidate_order.items()}
                            shared_base = False
                        dirty = True

                def _mutable_entry(sid_key: Any) -> dict[str, Any] | None:
                    ent = snapshots.get(sid_key)
                    if ent is not None and sid_key not in copied_entries:
                        ent = dict(ent)
                        snapshots[sid_key] = ent
                        copied_entries.add(sid_key)
                    return ent

                def _record_snap_meta(sid: str, cid: str | None, origins: Sequence[str], ts: Any, l_start: int, l_len: int) -> None:
                    _ensure_mutable()
                    entry = _mutable_entry(sid)
                    if entry is None:
                        c_ord = candidate_order.setdefault(cid, []) if cid else []
                        if cid:
                            c_ord.append(sid)
                        entry = {
                            "offset": l_start,
                            "length": l_len,
                            "candidate_id": cid,
                            "origins": frozenset(origins or ()),
                            "version": len(c_ord) if cid else 1,
                            "first_recorded_ts_ms": ts,
                            "latest_recorded_ts_ms": ts,
                            "invalidated_by_snapshot_id": None,
                            "invalidated_reason": None,
                            "review_offset": None,
                            "review_hash": None,
                            "review_recorded_ts_ms": None,
                            "review_event_id": None,
                        }
                        snapshots[sid] = entry
                        copied_entries.add(sid)
                        order.append(sid)
                    else:
                        if entry.get("offset") is None:
                            entry["offset"] = l_start
                            entry["length"] = l_len
                            if cid and not entry.get("candidate_id"):
                                entry["candidate_id"] = cid
                            eff_cid = entry.get("candidate_id")
                            if eff_cid:
                                c_ord = candidate_order.setdefault(eff_cid, [])
                                if sid not in c_ord:
                                    c_ord.append(sid)
                                entry["version"] = len(c_ord)
                        entry["origins"] = entry["origins"] | frozenset(origins or ())
                        entry["latest_recorded_ts_ms"] = ts

                while True:
                    line_start = offset
                    line = handle.readline()
                    if not line:
                        break
                    if not line.endswith(b"\n"):
                        break
                    line_no += 1
                    line_len = len(line)
                    offset += line_len
                    if not line.strip():
                        continue
                    # Fast byte-level path for multi-MB canonical snapshot_recorded / review_attached lines.
                    snap_fast = _extract_snapshot_meta_fast(line)
                    if snap_fast is not None:
                        sid, cid, origins, ts = snap_fast
                        _record_snap_meta(sid, cid, origins or [], ts, line_start, line_len)
                        continue
                    rev_fast = _extract_review_meta_fast(line)
                    if rev_fast is not None:
                        sid, _cid, rhash, ts, eid = rev_fast
                        _ensure_mutable()
                        entry = _mutable_entry(sid)
                        if entry is not None:
                            entry["review_offset"] = (line_start, line_len)
                            entry["review_hash"] = rhash
                            entry["review_recorded_ts_ms"] = ts
                            entry["review_event_id"] = eid
                            entry["latest_recorded_ts_ms"] = ts
                            self._reviewed_entry_lru.pop(sid, None)
                        continue
                    # Fallback JSON parse for small events (origin merge, invalidation, or non-canonical test rows).
                    try:
                        row = json.loads(line.decode("utf-8-sig" if line_start == 0 else "utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if not isinstance(row, dict):
                        continue
                    event_type = row.get("event_type")
                    if event_type == SNAPSHOT_EVENT:
                        snap = row.get("snapshot")
                        sid = row.get("snapshot_id") or (snap.get("snapshot_id") if isinstance(snap, dict) else None)
                        if not isinstance(sid, str) or not sid:
                            continue
                        cid = row.get("candidate_id") or (snap.get("candidate_id") if isinstance(snap, dict) else None)
                        origins = row.get("origins") or (snap.get("origins") if isinstance(snap, dict) else []) or []
                        _record_snap_meta(sid, cid, origins, row.get("recorded_ts_ms"), line_start, line_len)
                    elif event_type == ORIGIN_EVENT:
                        _ensure_mutable()
                        entry = _mutable_entry(row.get("snapshot_id"))
                        if entry is not None:
                            entry["origins"] = entry["origins"] | frozenset(row.get("origins") or ())
                            entry["latest_recorded_ts_ms"] = row.get("recorded_ts_ms")
                    elif event_type == INVALIDATION_EVENT:
                        _ensure_mutable()
                        entry = _mutable_entry(row.get("snapshot_id"))
                        if entry is not None:
                            entry["invalidated_by_snapshot_id"] = row.get("invalidated_by_snapshot_id")
                            entry["invalidated_reason"] = row.get("reason")
                            entry["latest_recorded_ts_ms"] = row.get("recorded_ts_ms")
                    elif event_type == REVIEW_EVENT:
                        sid = row.get("snapshot_id")
                        if isinstance(sid, str) and sid:
                            _ensure_mutable()
                            entry = _mutable_entry(sid)
                            if entry is None:
                                entry = {
                                    "offset": None,
                                    "length": 0,
                                    "candidate_id": row.get("candidate_id"),
                                    "origins": frozenset(),
                                    "version": 1,
                                    "first_recorded_ts_ms": row.get("recorded_ts_ms"),
                                    "latest_recorded_ts_ms": row.get("recorded_ts_ms"),
                                    "invalidated_by_snapshot_id": None,
                                    "invalidated_reason": None,
                                    "review_offset": None,
                                    "review_hash": None,
                                    "review_recorded_ts_ms": None,
                                    "review_event_id": None,
                                }
                                snapshots[sid] = entry
                                copied_entries.add(sid)
                                order.append(sid)
                            entry["review_offset"] = (line_start, line_len)
                            entry["review_hash"] = row.get("review_hash")
                            entry["review_recorded_ts_ms"] = row.get("recorded_ts_ms")
                            entry["review_event_id"] = row.get("event_id")
                            entry["latest_recorded_ts_ms"] = row.get("recorded_ts_ms")
                            self._reviewed_entry_lru.pop(sid, None)
                if dirty:
                    new_active: dict[str, str] = {}
                    for sid in order:
                        entry = snapshots[sid]
                        cid = entry.get("candidate_id")
                        if cid and entry.get("invalidated_by_snapshot_id") is None:
                            new_active[cid] = sid
                    index = {
                        "snapshots": snapshots,
                        "order": order,
                        "candidate_order": candidate_order,
                        "active_by_candidate": new_active,
                    }
                else:
                    index = base_index
                start = max(0, offset - _TAIL_CHECK_BYTES)
                handle.seek(start)
                tail = handle.read(offset - start)
            self._meta_cache = (identity, offset, line_no, tail, index)
            return index

    def _read_line_json(self, offset: int, length: int) -> dict[str, Any] | None:
        try:
            with self.path.open("rb") as handle:
                handle.seek(offset)
                raw = handle.read(length)
            row = json.loads(raw.decode("utf-8-sig" if offset == 0 else "utf-8"))
            return row if isinstance(row, dict) else None
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None

    def has_snapshot(self, snapshot_id: str) -> bool:
        entry = self._meta_index()["snapshots"].get(snapshot_id)
        return entry is not None and entry.get("offset") is not None

    def load_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        """Read one full snapshot from disk by byte offset without replaying the whole ledger."""
        entry = self._meta_index()["snapshots"].get(snapshot_id)
        if entry is None or entry.get("offset") is None:
            return None
        row = self._read_line_json(int(entry["offset"]), int(entry["length"]))
        snap = row.get("snapshot") if isinstance(row, dict) else None
        return snap if isinstance(snap, dict) else None

    def load_review(self, snapshot_id: str) -> dict[str, Any] | None:
        """Read one full review annex (including wpem_evidence) from disk on demand."""
        entry = self._meta_index()["snapshots"].get(snapshot_id)
        rev_loc = entry.get("review_offset") if entry is not None else None
        if not rev_loc:
            return None
        row = self._read_line_json(int(rev_loc[0]), int(rev_loc[1]))
        if not isinstance(row, dict):
            return None
        return {
            "status": "attached",
            "reviewed_snapshot_id": snapshot_id,
            "review_hash": row.get("review_hash"),
            "review": deepcopy(row.get("review")),
            "recorded_ts_ms": row.get("recorded_ts_ms"),
            "event_id": row.get("event_id"),
        }

    def _load_slim_reviewed_entry(self, snapshot_id: str, meta: Mapping[str, Any]) -> dict[str, Any] | None:
        rev_loc = meta.get("review_offset")
        if not rev_loc:
            return None
        rev_row = self._read_line_json(int(rev_loc[0]), int(rev_loc[1]))
        if not isinstance(rev_row, dict):
            return None
        snap_obj: dict[str, Any] | None = None
        if meta.get("offset") is not None:
            snap_row = self._read_line_json(int(meta["offset"]), int(meta["length"]))
            if isinstance(snap_row, dict) and isinstance(snap_row.get("snapshot"), dict):
                snap_obj = _slim_snapshot_for_index(snap_row["snapshot"])
        return {
            "snapshot": snap_obj,
            "review": {
                "status": "attached",
                "reviewed_snapshot_id": snapshot_id,
                "review_hash": rev_row.get("review_hash"),
                "review": _slim_review_for_index(rev_row.get("review")),
                "recorded_ts_ms": rev_row.get("recorded_ts_ms"),
                "event_id": rev_row.get("event_id"),
            },
        }

    def get_reviewed_entry(self, snapshot_id: str) -> dict[str, Any] | None:
        """O(1) bounded-memory lookup of one slim reviewed entry (strips multi-MB manifests/wpem_evidence)."""
        if not isinstance(snapshot_id, str) or not snapshot_id:
            return None
        index = self._meta_index()
        meta = index["snapshots"].get(snapshot_id)
        if meta is None or not meta.get("review_offset"):
            return None
        rev_loc = meta["review_offset"]
        with self._cache_lock:
            cached = self._reviewed_entry_lru.get(snapshot_id)
            if cached is not None and cached[0] == rev_loc:
                self._reviewed_entry_lru.move_to_end(snapshot_id)
                return cached[1]
        loaded = self._load_slim_reviewed_entry(snapshot_id, meta)
        if loaded is None:
            return None
        with self._cache_lock:
            self._reviewed_entry_lru[snapshot_id] = (rev_loc, loaded)
            self._reviewed_entry_lru.move_to_end(snapshot_id)
            while len(self._reviewed_entry_lru) > _REVIEWED_LRU_MAX:
                self._reviewed_entry_lru.popitem(last=False)
        return loaded

    def review_index(self) -> dict[str, dict[str, Any]]:
        """Return {snapshot_id: {'snapshot': slim_snap, 'review': slim_review}} for reviewed snapshots.

        Avoids pinning multi-MB unreviewed snapshots, wpem_evidence, or full source_manifests in RAM.
        """
        index = self._meta_index()
        reviewed: dict[str, dict[str, Any]] = {}
        for sid in index["order"]:
            meta = index["snapshots"].get(sid)
            if meta is None or not meta.get("review_offset"):
                continue
            entry = self._load_slim_reviewed_entry(sid, meta)
            if entry is not None:
                reviewed[sid] = entry
        return reviewed

    @staticmethod
    def _tail_matches(handle: Any, offset: int, tail: bytes) -> bool:
        handle.seek(offset - len(tail))
        return handle.read(len(tail)) == tail

    def record_payload(self, payload: Mapping[str, Any], now_ms: int | None = None) -> dict[str, Any]:
        snapshot = core.evaluate(payload)
        return self.record_snapshot(snapshot, now_ms=now_ms)

    def record_snapshot(self, snapshot: Mapping[str, Any], now_ms: int | None = None) -> dict[str, Any]:
        snapshot = _validate_snapshot(snapshot)
        origins = _origins(snapshot)
        snapshot_id = snapshot["snapshot_id"]
        with _APPEND_LOCK:
            with _exclusive_file_lock(self.path):
                index = self._meta_index()
                existing = index["snapshots"].get(snapshot_id)
                events: list[dict[str, Any]] = []
                if existing is None or existing.get("offset") is None:
                    candidate_id = snapshot["candidate_id"]
                    events.append(
                        _event(
                            SNAPSHOT_EVENT,
                            {
                                "snapshot_id": snapshot_id,
                                "candidate_id": candidate_id,
                                "origins": origins,
                                "snapshot": snapshot,
                            },
                            now_ms,
                        )
                    )
                    for old_id in index["candidate_order"].get(candidate_id, []):
                        old = index["snapshots"][old_id]
                        if old.get("invalidated_by_snapshot_id") is None:
                            events.append(
                                _event(
                                    INVALIDATION_EVENT,
                                    {
                                        "snapshot_id": old_id,
                                        "candidate_id": candidate_id,
                                        "invalidated_by_snapshot_id": snapshot_id,
                                        "reason": "superseded_by_changed_quote_or_input",
                                    },
                                    now_ms,
                                )
                            )
                else:
                    missing = sorted(set(origins) - set(existing["origins"]))
                    if missing:
                        events.append(
                            _event(
                                ORIGIN_EVENT,
                                {
                                    "snapshot_id": snapshot_id,
                                    "candidate_id": existing["candidate_id"],
                                    "origins": missing,
                                },
                                now_ms,
                            )
                        )
                _append_jsonl_unlocked(self.path, events)
        index = self._meta_index()
        meta = index["snapshots"][snapshot_id]
        review = self.load_review(snapshot_id) if meta.get("review_offset") else None
        entry = {
            "snapshot": snapshot,
            "origins": set(meta["origins"]),
            "candidate_id": meta["candidate_id"] or snapshot["candidate_id"],
            "version": meta["version"],
            "first_recorded_ts_ms": meta.get("first_recorded_ts_ms"),
            "latest_recorded_ts_ms": meta.get("latest_recorded_ts_ms"),
            "invalidated_by_snapshot_id": meta.get("invalidated_by_snapshot_id"),
            "invalidated_reason": meta.get("invalidated_reason"),
            "review": review,
        }
        active = index["active_by_candidate"].get(entry["candidate_id"]) == snapshot_id
        return _build_card_annex_from_entry(entry, snapshot_id, is_active_version=active)

    def attach_review(
        self,
        review: Mapping[str, Any],
        snapshot_id: str | None = None,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        clean = _validate_review_payload(review)
        bound_id = _bound_review_id(review, snapshot_id)
        with _APPEND_LOCK:
            with _exclusive_file_lock(self.path):
                index = self._meta_index()
                meta = index["snapshots"].get(bound_id)
                if meta is None or meta.get("offset") is None:
                    raise ValueError("review references a snapshot that is not in the ledger")
                raw_snapshot = self.load_snapshot(bound_id)
                if raw_snapshot is None:
                    raise ValueError("review references a snapshot that is not in the ledger")
                prior_review = self.load_review(bound_id) if meta.get("review_offset") else None
                entry = {
                    "snapshot": raw_snapshot,
                    "origins": set(meta["origins"]),
                    "candidate_id": meta["candidate_id"] or raw_snapshot["candidate_id"],
                    "version": meta["version"],
                    "first_recorded_ts_ms": meta.get("first_recorded_ts_ms"),
                    "latest_recorded_ts_ms": meta.get("latest_recorded_ts_ms"),
                    "invalidated_by_snapshot_id": meta.get("invalidated_by_snapshot_id"),
                    "invalidated_reason": meta.get("invalidated_reason"),
                    "review": prior_review,
                }
                snapshot = _snapshot_with_store_fields(entry)
                core.llm_applicability_packet(snapshot)
                _validate_same_snapshot_review(snapshot, clean)
                if prior_review is not None:
                    if prior_review.get("review_hash") != _hash(clean):
                        raise ValueError("a different review is already frozen for this snapshot")
                    active = index["active_by_candidate"].get(entry["candidate_id"]) == bound_id
                    return _build_card_annex_from_entry(entry, bound_id, is_active_version=active)
                event = _event(
                    REVIEW_EVENT,
                    {
                        "snapshot_id": bound_id,
                        "candidate_id": snapshot["candidate_id"],
                        "review_hash": _hash(clean),
                        "review": clean,
                    },
                    now_ms,
                )
                _append_jsonl_unlocked(self.path, [event])
        index = self._meta_index()
        meta = index["snapshots"][bound_id]
        attached = {
            "status": "attached",
            "reviewed_snapshot_id": bound_id,
            "review_hash": event["review_hash"],
            "review": clean,
            "recorded_ts_ms": event["recorded_ts_ms"],
            "event_id": event["event_id"],
        }
        entry = {
            "snapshot": raw_snapshot,
            "origins": set(meta["origins"]),
            "candidate_id": meta["candidate_id"] or raw_snapshot["candidate_id"],
            "version": meta["version"],
            "first_recorded_ts_ms": meta.get("first_recorded_ts_ms"),
            "latest_recorded_ts_ms": meta.get("latest_recorded_ts_ms"),
            "invalidated_by_snapshot_id": meta.get("invalidated_by_snapshot_id"),
            "invalidated_reason": meta.get("invalidated_reason"),
            "review": attached,
        }
        active = index["active_by_candidate"].get(entry["candidate_id"]) == bound_id
        return _build_card_annex_from_entry(entry, bound_id, is_active_version=active)

    def llm_packet(self, snapshot_id: str) -> dict[str, Any]:
        index = self._meta_index()
        meta = index["snapshots"].get(snapshot_id)
        if meta is None or meta.get("offset") is None:
            raise KeyError(f"unknown snapshot_id: {snapshot_id}")
        raw_snapshot = self.load_snapshot(snapshot_id)
        if raw_snapshot is None:
            raise KeyError(f"unknown snapshot_id: {snapshot_id}")
        review = (
            {
                "status": "attached",
                "reviewed_snapshot_id": snapshot_id,
                "review_hash": meta.get("review_hash"),
            }
            if meta.get("review_offset")
            else None
        )
        entry = {"snapshot": raw_snapshot, "origins": set(meta["origins"]), "review": review}
        return core.llm_applicability_packet(_snapshot_with_store_fields(entry))


def load_payload(path: str | Path) -> dict[str, Any]:
    payload = read_json(path)
    if not isinstance(payload, dict):
        raise ValueError("input payload must be a JSON object")
    return payload


def add_origins(payload: Mapping[str, Any], origins: Sequence[str]) -> dict[str, Any]:
    merged = deepcopy(dict(payload))
    current = set(merged.get("origins") or [])
    current.update(origins)
    if set(current) - core.ORIGINS:
        raise ValueError("invalid entry origin")
    merged["origins"] = sorted(current)
    return merged

"""Default neutral cognitive plugin wrapping frozen market/evidence rendering."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any, Mapping

from . import register_plugin


_DEFAULT_PROMPT_PATH = (
    Path(__file__).resolve().parents[2] / "deploy" / "player_dossier" / "initial_prompt.json"
)


def _is_int(value: Any) -> bool:
    return type(value) is int and value > 0


def _validate_index_path(index_path: Any, *, expected_expiry_ms: int, max_read_ms: int) -> Mapping[str, Any]:
    if not isinstance(index_path, Mapping):
        raise ValueError("index_path must be a mapping")
    if index_path.get("schema") != "index_path@0.1":
        raise ValueError("index_path_identity_or_time_conflict:invalid_schema")
    exp_val = index_path.get("expiry_ms")
    if index_path.get("index_name") != "btc_usd" or not _is_int(exp_val) or exp_val != expected_expiry_ms:
        raise ValueError("index_path_identity_or_time_conflict:expiry_or_index_name")
    points = index_path.get("points")
    if not isinstance(points, list):
        raise ValueError("index_path_identity_or_time_conflict:invalid_points")
    seen_pts: dict[int, float] = {}
    for row in points:
        if not isinstance(row, (list, tuple)) or len(row) != 2:
            raise ValueError("index_path_identity_or_time_conflict:malformed_point")
        t_raw, p_raw = row[0], row[1]
        if isinstance(t_raw, bool) or isinstance(p_raw, bool):
            raise ValueError("index_path_identity_or_time_conflict:invalid_point_value")
        if isinstance(t_raw, int):
            t_val = t_raw
        elif isinstance(t_raw, float) and math.isfinite(t_raw) and t_raw.is_integer():
            t_val = int(t_raw)
        else:
            raise ValueError("index_path_identity_or_time_conflict:invalid_point_timestamp")
        if not isinstance(p_raw, (int, float)) or not math.isfinite(float(p_raw)):
            raise ValueError("index_path_identity_or_time_conflict:invalid_point_value")
        p_val = float(p_raw)
        if t_val <= 0 or p_val <= 0:
            raise ValueError("index_path_identity_or_time_conflict:invalid_point_value")
        if t_val > max_read_ms:
            raise ValueError(f"index_path_identity_or_time_conflict:future_point:{t_val}>{max_read_ms}")
        prev_p = seen_pts.get(t_val)
        if prev_p is not None and prev_p != p_val:
            raise ValueError(f"index_path_identity_or_time_conflict:conflicting_duplicate:{t_val}")
        seen_pts[t_val] = p_val
    fetched_ms = index_path.get("fetched_at_ms")
    if fetched_ms is not None:
        if not _is_int(fetched_ms) or (seen_pts and fetched_ms < max(seen_pts)):
            raise ValueError("index_path_identity_or_time_conflict:invalid_fetched_at_ms")
    return index_path


def _validate_history(source: Mapping[str, Any], *, expected_expiry_ms: int, max_read_ms: int) -> list[Any]:
    if "history" not in source or not isinstance(source.get("history"), list):
        raise ValueError("missing_required_source_evidence:history")
    history = list(source["history"])
    if "ard_history" in source and source.get("ard_history") != source.get("history"):
        raise ValueError("conflicting_history_keys")
    for row in history:
        if not isinstance(row, Mapping):
            raise ValueError("history_identity_or_time_conflict:non_mapping_row")
        if row.get("schema") != "structure_snapshot@0.1":
            raise ValueError("history_identity_or_time_conflict:invalid_schema")
        row_exp = row.get("expiry_ms")
        if not _is_int(row_exp) or row_exp != expected_expiry_ms:
            raise ValueError("history_identity_or_time_conflict:wrong_expiry")
        at_val = row.get("at_ms")
        if not _is_int(at_val):
            raise ValueError("history_identity_or_time_conflict:invalid_at_ms")
        if at_val > max_read_ms:
            raise ValueError(f"history_identity_or_time_conflict:future_at_ms:{at_val}>{max_read_ms}")
        avail_val = row.get("available_at_ms")
        if avail_val is not None:
            if not _is_int(avail_val) or avail_val < at_val or avail_val > max_read_ms:
                raise ValueError(f"history_identity_or_time_conflict:invalid_or_future_available_at_ms:{avail_val}")
    return history


def _validate_band_snapshot(source: Mapping[str, Any], *, min_read_ms: int) -> Mapping[str, Any] | None:
    if "ard_band_snapshot" in source and source.get("ard_band_snapshot") != source.get("band_snapshot"):
        raise ValueError("conflicting_band_snapshot_keys")
    band_snapshot = source.get("band_snapshot")
    if band_snapshot is None:
        return None
    if not isinstance(band_snapshot, Mapping):
        raise ValueError("band_snapshot_identity_or_time_conflict:non_mapping")
    anchor = ((band_snapshot.get("factor_snapshot") or {}).get("anchor") or {}) if isinstance(
        band_snapshot.get("factor_snapshot"), Mapping
    ) else {}
    for field_name, ts in (
        ("source_available_at_ms", band_snapshot.get("source_available_at_ms")),
        ("snapshot_exported_ms", band_snapshot.get("snapshot_exported_ms")),
        ("ingested_at_ms", band_snapshot.get("ingested_at_ms")),
        ("gex_source_ts_ms", anchor.get("gex_source_ts_ms") if isinstance(anchor, Mapping) else None),
    ):
        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
            if not math.isfinite(float(ts)) or float(ts) > min_read_ms:
                raise ValueError(f"band_snapshot_future_time_conflict:{field_name}:{ts}>{min_read_ms}")
    return band_snapshot


class DefaultCognitivePlugin:
    name = "default_v1"
    version = "player_initial_system@1.7-underwriting+render-1.5"
    render_version = "player_input_p0_strict@1.5"
    include_cognitive_notes = True

    def __init__(self, prompt_path: Path | None = None) -> None:
        self._prompt_path = prompt_path or _DEFAULT_PROMPT_PATH

    def _load_prompt_doc(self, context: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        ctx_pf = context.get("prompt_file") if isinstance(context, Mapping) else None
        if ctx_pf:
            raw_pf = str(ctx_pf).strip()
            pf = Path(raw_pf)
            if not pf.is_absolute() and not pf.is_file():
                repo_pf = Path(__file__).resolve().parents[2] / pf
                if repo_pf.is_file():
                    pf = repo_pf
            if not pf.is_file():
                raise FileNotFoundError(f"prompt_file not found: {raw_pf}")
            doc = json.loads(pf.read_bytes().decode("utf-8"))
            if isinstance(doc, Mapping) and doc.get("system_prompt"):
                return doc
            raise ValueError(f"prompt_file missing system_prompt: {raw_pf}")
        if self._prompt_path.is_file():
            doc = json.loads(self._prompt_path.read_bytes().decode("utf-8"))
            if isinstance(doc, Mapping) and doc.get("system_prompt"):
                return doc
        return {}

    def system_prompt(self, context: Mapping[str, Any]) -> str:
        doc = self._load_prompt_doc(context)
        if doc:
            return str(doc["system_prompt"])
        return (
            "你是承保影子牌手。阅读冻结牌面，调用 deliver_verdict 输出 Accept、Reject 或 Unknown。"
        )

    def prompt_version(self, context: Mapping[str, Any] | None = None) -> str:
        doc = self._load_prompt_doc(context)
        pv = doc.get("prompt_version") if doc else None
        return str(pv).strip() if isinstance(pv, str) and pv.strip() else self.version

    def provenance(self) -> dict[str, Any]:
        try:
            from .. import astra_player_input_v1 as player_input
        except ImportError:
            import astra_player_input_v1 as player_input

        tools_dir = Path(__file__).resolve().parents[1]
        gen: dict[str, str] = {}
        for mod_path in (
            Path(__file__).resolve(),
            tools_dir / "astra_player_input_v1.py",
            tools_dir / "astra_anchor_relative_v1.py",
            tools_dir / "astra_player_condition_v1.py",
            tools_dir / "astra_level_behaviour_v1.py",
        ):
            if mod_path.is_file():
                gen[mod_path.name] = hashlib.sha256(mod_path.read_bytes()).hexdigest()
        return {
            "render_version": getattr(player_input, "RENDER_VERSION", self.render_version),
            "generator": gen,
        }

    def render_evidence(self, source: Mapping[str, Any], context: Mapping[str, Any]) -> str:
        try:
            from .. import astra_player_input_v1 as player_input
        except ImportError:
            import astra_player_input_v1 as player_input

        if not isinstance(source, Mapping):
            raise ValueError("source must be a mapping")
        cases = source.get("cases")
        cards = source.get("cards")
        if not isinstance(cases, list) or not isinstance(cards, list) or not cases or len(cases) != len(cards):
            raise ValueError("non-empty aligned cases and cards are required")

        by_side: dict[str, tuple[Mapping[str, Any], Mapping[str, Any]]] = {}
        reads: list[int] = []
        expiries: set[int] = set()
        for case, card in zip(cases, cards):
            if not isinstance(case, Mapping) or not isinstance(card, Mapping):
                raise ValueError("case and card entries must be mappings")
            side = str(card.get("side") or "").lower()
            if side not in {"put", "call"} or side in by_side:
                raise ValueError(f"invalid or duplicate card side: {side!r}")
            read_at_ms = card.get("read_at_ms")
            expiry_ms = card.get("expiry_ms")
            if not _is_int(read_at_ms) or not _is_int(expiry_ms):
                raise ValueError(f"missing positive int read_at_ms/expiry_ms on {side} card")
            lvls = card.get("levels")
            if not isinstance(lvls, list) or any(
                not isinstance(r, Mapping)
                or isinstance(r.get("k"), bool)
                or not isinstance(r.get("k"), (int, float))
                or not math.isfinite(float(r["k"]))
                for r in lvls
            ):
                raise ValueError(f"missing_required_source_evidence:levels on {side} card")
            by_side[side] = (case, card)
            reads.append(read_at_ms)
            expiries.add(expiry_ms)

        if len(expiries) != 1:
            raise ValueError("pair expiry_ms mismatch across cards")
        expected_expiry_ms = next(iter(expiries))
        ctx_exp = context.get("expiry_ms") if isinstance(context, Mapping) else None
        if ctx_exp is not None and (not _is_int(ctx_exp) or ctx_exp != expected_expiry_ms):
            raise ValueError(f"context expiry_ms mismatch: {ctx_exp!r} != {expected_expiry_ms}")

        if len(by_side) == 1:
            absent_sides = source.get("absent_sides")
            expected_absent = {"put", "call"} - set(by_side)
            if not isinstance(absent_sides, Mapping) or set(absent_sides.keys()) != expected_absent:
                raise ValueError("single-side source requires absent_sides matching missing side")
        elif source.get("absent_sides"):
            raise ValueError("unexpected_absent_sides_on_two_side_source")

        if "index_path" not in source or source.get("index_path") is None:
            raise ValueError("missing_required_source_evidence:index_path")
        min_read_ms = min(reads)
        max_read_ms = max(reads)
        index_path = _validate_index_path(
            source["index_path"],
            expected_expiry_ms=expected_expiry_ms,
            max_read_ms=max_read_ms,
        )
        history = _validate_history(source, expected_expiry_ms=expected_expiry_ms, max_read_ms=max_read_ms)
        band_snapshot = _validate_band_snapshot(source, min_read_ms=min_read_ms)

        put_case, put_card = by_side.get("put", (None, None))
        call_case, call_card = by_side.get("call", (None, None))
        return player_input.build_input(
            put_case,
            call_case,
            put_card,
            call_card,
            events=source.get("events"),
            index_path=index_path,
            ard_history=history,
            ard_band_snapshot=band_snapshot,
            input_profile="p0_strict@1",
            absent_sides=source.get("absent_sides"),
        )


register_plugin(DefaultCognitivePlugin())

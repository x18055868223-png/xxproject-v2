"""Direct sealed initial-deal runner with unified `advance_hand()` continuation.

Eliminates Workbench, LockedCandidateStore, `tracking/link.json`, and `episodes/`
pre-freezing from the formal deal path. Uses `astra_llm_transport_v1` (300s idle
timeout + TCP keepalive + SNTP check), `1800s` total retry budget, `DELIVERY_UNKNOWN`
idempotency fences, and atomic sealing to `decision.json` (`financial-verdict-frozen@1`).
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import datetime as dt
import gzip
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Callable, Mapping
from urllib.parse import quote

try:
    from . import astra_decision_seal_v1 as seal
    from . import astra_financial_instruction as instruction
    from . import astra_llm_transport_v1 as transport
    from . import astra_market_snapshot_v1 as market_snap
except ImportError:
    import astra_decision_seal_v1 as seal
    import astra_financial_instruction as instruction
    import astra_llm_transport_v1 as transport
    import astra_market_snapshot_v1 as market_snap


DEFAULT_DEAL_RETRY_BUDGET_MS = 1_800_000
DEFAULT_NTP_MAX_SKEW_MS = 5_000
MIN_DEAL_DTE_MS = 30 * 60_000
DAY_MS = 86_400_000

_atomic_write_bytes = seal.atomic_write_bytes
_http_get_json = transport.http_get_json


def _read_json(path: Path) -> Any:
    return json.loads(path.read_bytes().decode("utf-8"))


def _read_optional(path: Path) -> Any:
    try:
        return _read_json(path)
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return None


def _seal_attempt_and_decision(
    hand_dir: Path,
    *,
    attempt_id: str,
    model: str,
    channel: str,
    configuration_id: str,
    decided_at_ms: int,
    recorded_at_ms: int,
    request_payload: Mapping[str, Any],
    raw_bytes: bytes,
    judgment: Mapping[str, Any],
    condition_plan: Mapping[str, Any] | None,
) -> dict[str, Any]:
    bundle_dir = hand_dir / "responses" / seal.key(attempt_id)
    bundle_dir.mkdir(parents=True, exist_ok=True)
    req_bytes = seal.encode(dict(request_payload))
    plan_bytes = seal.encode(dict(condition_plan)) if condition_plan is not None else None
    _atomic_write_bytes(bundle_dir / "request.json", req_bytes)
    _atomic_write_bytes(bundle_dir / "response.raw", raw_bytes)
    if plan_bytes is not None:
        _atomic_write_bytes(bundle_dir / "condition_plan.json", plan_bytes)

    siblings = sorted(
        p for p in (hand_dir / "responses").glob("*/attempt.json")
        if not p.parent.name.startswith(".") and p.parent != bundle_dir
    )
    req_ts = request_payload.get("requested_at_ms")
    eff_requested = int(req_ts) if isinstance(req_ts, int) and not isinstance(req_ts, bool) else int(decided_at_ms)
    id_doc = _read_optional(hand_dir / "evidence" / "identity.json")
    expected_input_sha = str(id_doc.get("input_sha256") or "") if isinstance(id_doc, Mapping) else ""
    if "packet_hash" in request_payload and request_payload.get("packet_hash") != expected_input_sha:
        raise ValueError("request packet_hash mismatches frozen evidence input_sha256")
    packet_hash = str(request_payload.get("packet_hash") or expected_input_sha)
    attempt: dict[str, Any] = {
        "attempt_id": attempt_id,
        "ordinal": len(siblings) + 1,
        "hand_id": hand_dir.name,
        "status": "VALID",
        "parser": seal.VERDICT_SEAL,
        "verdict_interface": instruction.INTERFACE,
        "judgment": dict(judgment),
        "raw_sha256": seal.sha(raw_bytes),
        "request_sha256": seal.sha(req_bytes),
        "input_sha256": packet_hash,
        "configuration_id": configuration_id,
        "requested_at_ms": eff_requested,
        "decided_at_ms": int(decided_at_ms),
        "recorded_at_ms": int(recorded_at_ms),
        "channel": channel,
        "model": model,
    }
    pv = request_payload.get("prompt_version") or (request_payload.get("metadata") or {}).get("prompt_version")
    if pv:
        attempt["prompt_version"] = str(pv)
    attempt["verdict_sha256"] = seal.verdict_digest(hand_dir, attempt, plan_bytes)
    _atomic_write_bytes(bundle_dir / "attempt.json", seal.encode(attempt))
    decision = seal.decision_projection(attempt)
    _atomic_write_bytes(hand_dir / "decision.json", seal.encode(decision))
    return decision


def _reduce_and_seal_saved_reply(
    hand_dir: Path,
    *,
    attempt_id: str,
    model: str,
    configuration_id: str,
    decided_at_ms: int,
    recorded_at_ms: int,
    request_payload: Mapping[str, Any],
    raw_text: str,
    catalog: Mapping[str, Any],
    status: str,
) -> dict[str, Any]:
    try:
        response_obj = instruction.unwrap_terminal_response(raw_text)
        judgment, cond_plan = instruction.reduce_response(response_obj, catalog)
    except Exception as exc:
        err_code = str(getattr(exc, "code", None) or "DELIVERY_PROTOCOL_ERROR")
        retryable = err_code in {"OUTPUT_TRUNCATED", "PROVIDER_INCOMPLETE"}
        bundle_dir = hand_dir / "responses" / seal.key(attempt_id)
        bundle_dir.mkdir(parents=True, exist_ok=True)
        req_bytes = seal.encode(dict(request_payload))
        raw_bytes = raw_text.encode("utf-8")
        _atomic_write_bytes(bundle_dir / "request.json", req_bytes)
        _atomic_write_bytes(bundle_dir / "response.raw", raw_bytes)
        id_doc = _read_optional(hand_dir / "evidence" / "identity.json")
        expected_input_sha = str(id_doc.get("input_sha256") or "") if isinstance(id_doc, Mapping) else ""
        packet_hash = str(request_payload.get("packet_hash") or expected_input_sha)
        req_ts = request_payload.get("requested_at_ms")
        eff_requested = int(req_ts) if isinstance(req_ts, int) and not isinstance(req_ts, bool) else int(decided_at_ms)
        failed_attempt: dict[str, Any] = {
            "attempt_id": attempt_id,
            "hand_id": hand_dir.name,
            "status": "PARSE_FAILED",
            "parser": seal.VERDICT_SEAL,
            "verdict_interface": instruction.INTERFACE,
            "error_code": err_code,
            "error": str(exc)[:500],
            "retryable": retryable,
            "raw_sha256": seal.sha(raw_bytes),
            "request_sha256": seal.sha(req_bytes),
            "input_sha256": packet_hash,
            "configuration_id": configuration_id,
            "requested_at_ms": eff_requested,
            "decided_at_ms": int(decided_at_ms),
            "recorded_at_ms": int(recorded_at_ms),
            "channel": "API_AUTO",
            "model": model,
        }
        _atomic_write_bytes(bundle_dir / "attempt.json", seal.encode(failed_attempt))
        return {
            "status": "PARSE_FAILED",
            "hand_id": hand_dir.name,
            "attempt_id": attempt_id,
            "error_code": err_code,
            "error": str(exc),
            "retryable": retryable,
        }
    dec = _seal_attempt_and_decision(
        hand_dir,
        attempt_id=attempt_id,
        model=model,
        channel="API_AUTO",
        configuration_id=configuration_id,
        decided_at_ms=decided_at_ms,
        recorded_at_ms=recorded_at_ms,
        request_payload=request_payload,
        raw_bytes=raw_text.encode("utf-8"),
        judgment=judgment,
        condition_plan=cond_plan,
    )
    return {
        "status": status,
        "hand_id": hand_dir.name,
        "attempt_id": attempt_id,
        "decision": dec,
        "action": judgment["action"],
    }


def _validate_evidence_bundle(
    hand_dir: Path,
    *,
    expected_expiry_ms: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any], bytes, bytes] | None:
    ev_dir = hand_dir / "evidence"
    input_path = ev_dir / "input.md"
    source_path = ev_dir / "source.json"
    id_path = ev_dir / "identity.json"
    if not (input_path.is_file() and source_path.is_file() and id_path.is_file()):
        return None
    try:
        input_bytes = input_path.read_bytes()
        input_bytes.decode("utf-8")
        source_bytes = source_path.read_bytes()
        src_obj = json.loads(source_bytes.decode("utf-8"))
        id_doc = json.loads(id_path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return None
    if not (isinstance(src_obj, dict) and isinstance(id_doc, dict)):
        return None
    frozen_at_ms = id_doc.get("hand_frozen_at_ms")
    in_sha = id_doc.get("input_sha256")
    src_sha = id_doc.get("source_sha256")
    if (
        type(frozen_at_ms) is not int
        or frozen_at_ms <= 0
        or not isinstance(in_sha, str)
        or not in_sha
        or not isinstance(src_sha, str)
        or not src_sha
        or not (seal.sha_matches(input_bytes, in_sha) and seal.sha_matches(source_bytes, src_sha))
    ):
        return None
    cases = src_obj.get("cases")
    cards = src_obj.get("cards")
    if not isinstance(cases, list) or not isinstance(cards, list) or len(cases) != len(cards) or not cards:
        return None
    seen_sides: set[str] = set()
    for card in cards:
        if not isinstance(card, Mapping):
            return None
        side = str(card.get("side") or "").lower()
        if side not in {"put", "call"} or side in seen_sides:
            return None
        seen_sides.add(side)
        try:
            contract, _ = seal.extract_source_contract(src_obj, side)
        except ValueError:
            return None
        if expected_expiry_ms is not None and contract.get("expiry_ms") != expected_expiry_ms:
            return None
    if not seen_sides:
        return None
    return id_doc, src_obj, input_bytes, source_bytes


def _freeze_state(hand_dir: Path, expected_expiry_ms: int | None = None) -> str:
    """Classify freeze state: ABSENT_OR_EMPTY, PARTIAL_RECOVERABLE, PARTIAL_CORRUPT, COMMITTED_VALID, or COMMITTED_CORRUPT."""
    exp_path = hand_dir / "expected.json"
    if not exp_path.exists() and not exp_path.is_symlink():
        if not hand_dir.exists():
            return "ABSENT_OR_EMPTY"
        if not hand_dir.is_dir():
            return "PARTIAL_CORRUPT"
        lock_file = hand_dir / seal.HAND_LOCK_FILENAME
        has_content = any(p != lock_file and not p.is_dir() for p in hand_dir.rglob("*"))
        if any((hand_dir / n).exists() or (hand_dir / n).is_symlink() for n in ("api_calls", "responses", "decision.json")):
            return "PARTIAL_CORRUPT"
        if not has_content:
            return "ABSENT_OR_EMPTY"
        ev_dir = hand_dir / "evidence"
        allowed_files = {lock_file, ev_dir / "input.md", ev_dir / "source.json", ev_dir / "identity.json"}
        for p in hand_dir.rglob("*"):
            if p.is_dir():
                if p != ev_dir:
                    return "PARTIAL_CORRUPT"
            elif p not in allowed_files:
                return "PARTIAL_CORRUPT"
        if _validate_evidence_bundle(hand_dir, expected_expiry_ms=expected_expiry_ms) is None:
            return "PARTIAL_CORRUPT"
        return "PARTIAL_RECOVERABLE"

    if not exp_path.is_file():
        return "COMMITTED_CORRUPT"
    exp = _read_optional(exp_path)
    if (
        not isinstance(exp, dict)
        or exp.get("hand_id") != hand_dir.name
        or exp.get("dossier_id") != hand_dir.parent.parent.name
    ):
        return "COMMITTED_CORRUPT"
    exp_ms = exp.get("expiry_ms")
    if type(exp_ms) is not int or exp_ms <= 0:
        return "COMMITTED_CORRUPT"
    if expected_expiry_ms is not None and exp_ms != expected_expiry_ms:
        return "COMMITTED_CORRUPT"
    if exp.get("verdict_seal") != seal.VERDICT_SEAL:
        return "COMMITTED_CORRUPT"
    plan = exp.get("plan")
    if not isinstance(plan, Mapping) or plan.get("verdict_interface") != instruction.INTERFACE:
        return "COMMITTED_CORRUPT"
    bundle = _validate_evidence_bundle(hand_dir, expected_expiry_ms=exp_ms)
    if bundle is None:
        return "COMMITTED_CORRUPT"
    id_doc = bundle[0]
    in_sha = id_doc["input_sha256"]
    src_sha = id_doc["source_sha256"]
    if exp.get("evidence_input_sha256") != in_sha or exp.get("evidence_source_sha256") != src_sha:
        return "COMMITTED_CORRUPT"
    return "COMMITTED_VALID"


def _is_hand_freeze_complete(hand_dir: Path) -> bool:
    """Single authoritative freeze-commit boundary: expected.json committed last & hashes match."""
    return _freeze_state(hand_dir) == "COMMITTED_VALID"


def _frozen_evidence_dir_write(
    dossier_root: Path,
    *,
    dossier_id: str,
    hand_id: str,
    expiry_ms: int,
    source: Mapping[str, Any],
    plugin: Any,
    now_ms: int,
    slot_ms: int | None = None,
    plan_doc: Mapping[str, Any] | None = None,
) -> Path:
    """Write evidence contents then commit `expected.json` LAST so partial crashes never leave unrecoverable hands."""
    hand_dir = dossier_root / "dossiers" / dossier_id / "hands" / hand_id
    fstate = _freeze_state(hand_dir, expected_expiry_ms=expiry_ms)
    if fstate == "COMMITTED_VALID":
        return hand_dir
    if fstate == "COMMITTED_CORRUPT":
        raise ValueError(f"FROZEN_EVIDENCE_CORRUPT:{hand_dir.name}")
    if fstate == "PARTIAL_CORRUPT":
        raise ValueError(f"PARTIAL_FREEZE_CORRUPT:{hand_dir.name}")

    if isinstance(plan_doc, Mapping) and plan_doc.get("plan_id"):
        plan_block: dict[str, Any] = dict(plan_doc)
        plan_block.setdefault("verdict_interface", instruction.INTERFACE)
    else:
        plan_block = {
            **(dict(plan_doc) if isinstance(plan_doc, Mapping) else {}),
            "plan_id": str((plan_doc or {}).get("plan_id") or f"cog:{getattr(plugin, 'name', 'custom')}"),
            "verdict_interface": str((plan_doc or {}).get("verdict_interface") or instruction.INTERFACE),
        }

    if fstate == "PARTIAL_RECOVERABLE":
        id_doc = _read_json(hand_dir / "evidence" / "identity.json")
        in_sha = str(id_doc["input_sha256"])
        src_sha = str(id_doc["source_sha256"])
        expected_doc: dict[str, Any] = {
            "dossier_id": dossier_id,
            "hand_id": hand_id,
            "expiry_ms": int(expiry_ms),
            "verdict_seal": seal.VERDICT_SEAL,
            "evidence_input_sha256": in_sha,
            "evidence_source_sha256": src_sha,
            "plan": plan_block,
        }
        if slot_ms is not None:
            expected_doc["sample"] = "SCHEDULED"
            expected_doc["scheduled_at_ms"] = int(slot_ms)
            expected_doc["reference"] = int(slot_ms)
        else:
            expected_doc["sample"] = "AD_HOC"
        _atomic_write_bytes(hand_dir / "expected.json", seal.encode(expected_doc))
        return hand_dir

    ctx = {"dossier_id": dossier_id, "hand_id": hand_id, "expiry_ms": expiry_ms, "now_ms": now_ms}
    # Serialize frozen source BEFORE calling plugin.render_evidence(deepcopy(...)) so plugins cannot mutate contracts,
    # and run render_evidence BEFORE creating directories so HandNotDealt exits cleanly with zero residue.
    source_bytes = seal.encode(dict(source))
    rendered = str(plugin.render_evidence(deepcopy(dict(source)), ctx))
    input_bytes = rendered.encode("utf-8")
    ev_dir = hand_dir / "evidence"
    ev_dir.mkdir(parents=True, exist_ok=True)
    in_sha = seal.sha(input_bytes)
    src_sha = seal.sha(source_bytes)
    identity_doc = {
        "input_sha256": in_sha,
        "source_sha256": src_sha,
        "hand_frozen_at_ms": now_ms,
        "cognitive_plugin": getattr(plugin, "name", "custom"),
        "cognitive_version": getattr(plugin, "version", "v2.2"),
    }
    expected_doc = {
        "dossier_id": dossier_id,
        "hand_id": hand_id,
        "expiry_ms": int(expiry_ms),
        "verdict_seal": seal.VERDICT_SEAL,
        "evidence_input_sha256": in_sha,
        "evidence_source_sha256": src_sha,
        "plan": plan_block,
    }
    if slot_ms is not None:
        expected_doc["sample"] = "SCHEDULED"
        expected_doc["scheduled_at_ms"] = int(slot_ms)
        expected_doc["reference"] = int(slot_ms)
    else:
        expected_doc["sample"] = "AD_HOC"
    # Content-before-commit order: expected.json lands LAST as the atomic visibility boundary.
    _atomic_write_bytes(ev_dir / "input.md", input_bytes)
    _atomic_write_bytes(ev_dir / "source.json", source_bytes)
    _atomic_write_bytes(ev_dir / "identity.json", seal.encode(identity_doc))
    _atomic_write_bytes(hand_dir / "expected.json", seal.encode(expected_doc))
    return hand_dir


def _due_scheduled_slots(schedule_doc: Mapping[str, Any] | None, now_ms: int) -> list[tuple[int, int]]:
    if not isinstance(schedule_doc, Mapping):
        return []
    first = schedule_doc.get("effective_at_ms")
    exp_off = schedule_doc.get("expiry_offset_ms")
    grace = schedule_doc.get("deal_grace_ms")
    if any(type(v) is not int or v <= 0 for v in (first, exp_off, grace)):
        return []
    out: list[tuple[int, int]] = []
    for slot_ms in range(int(first), int(now_ms) + 1, DAY_MS):
        expiry_ms = slot_ms + int(exp_off)
        if slot_ms <= now_ms < (slot_ms + int(grace)) and expiry_ms > now_ms:
            out.append((slot_ms, expiry_ms))
    return out


def _extract_case_index_usd(case: Mapping[str, Any]) -> float | None:
    """Resolve authoritative BTC spot/index price from real `case_file@0.1` layers."""
    l1_e = seal.extract_case_entry(case, "L1.economics").get("values") or {}
    l2_b = seal.extract_case_entry(case, "L2.book").get("values") or {}
    l2_short = l2_b.get("short") if isinstance(l2_b, Mapping) else {}
    l2_s_vals = (
        l2_short.get("values") if isinstance(l2_short, Mapping) and isinstance(l2_short.get("values"), Mapping) else l2_short
    ) or {}
    l0_cs = seal.extract_case_entry(case, "L0.cross_section").get("values") or {}
    l0_anchor = l0_cs.get("anchor") if isinstance(l0_cs, Mapping) else {}
    l0_fmz = seal.extract_case_entry(case, "L0.fmz_fact").get("values") or {}
    l2_q = seal.extract_case_entry(case, "L2.quote").get("values") or {}
    candidates = (
        l1_e.get("valuation_spot_usd") if isinstance(l1_e, Mapping) else None,
        l2_s_vals.get("index_price") if isinstance(l2_s_vals, Mapping) else None,
        l0_anchor.get("price_usd") if isinstance(l0_anchor, Mapping) else None,
        l0_fmz.get("current_price_usd") if isinstance(l0_fmz, Mapping) else None,
        l2_q.get("index_usd") if isinstance(l2_q, Mapping) else None,
        case.get("index_usd"),
    )
    for val in candidates:
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)) and float(val) > 0:
            return float(val)
    return None


def _collect_scheduled_market_cases(
    *,
    slot_ms: int,
    expiry_ms: int,
    now_ms: int,
    archive_root: Path | None,
    workbench_url: str | None,
    workbench_token: str = "",
    plan_doc: Mapping[str, Any] | None = None,
    clock: Callable[[], int] | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Gather & qualify foreground put/call (or proven single-side) cases under authoritative Plan rules."""
    cases_by_side: dict[str, dict[str, Any]] = {}
    slot_dt = dt.datetime.fromtimestamp(slot_ms / 1000.0, tz=dt.timezone.utc)
    if archive_root is not None:
        case_dir = Path(archive_root) / "cases" / slot_dt.date().isoformat()
        if case_dir.is_dir():
            for side in ("put", "call"):
                matches = sorted(case_dir.glob(f"{slot_dt:%H}_{side}_*.json.gz"))
                best_key: tuple[int, int, str] | None = None
                best_case: dict[str, Any] | None = None
                for match_path in matches:
                    try:
                        with gzip.open(match_path, "rt", encoding="utf-8") as fh:
                            loaded = json.loads(fh.read())
                        if not isinstance(loaded, dict):
                            continue
                        # Keep only cases that pass single-side strict qualification for this slot/expiry
                        # so stale or wrong-expiry archive files never shadow fresh read-only Workbench cases.
                        if market_snap.qualify_archive_single_side(
                            loaded,
                            side=side,
                            target_expiry_ms=expiry_ms,
                            slot_ms=slot_ms,
                            now_ms=now_ms,
                            plan=plan_doc,
                        ):
                            built_ts = int((loaded.get("build") or {}).get("built_at_ms") or 0)
                            asof_ts = int(loaded.get("asof_ms") or 0)
                            cand_key = (built_ts, asof_ts, match_path.name)
                            if best_key is None or cand_key > best_key:
                                best_key = cand_key
                                best_case = loaded
                    except (OSError, ValueError, json.JSONDecodeError):
                        pass
                if best_case is not None:
                    cases_by_side[side] = best_case

    absent_sides: dict[str, dict[str, Any]] = {}
    wb_base = (workbench_url or "").strip().rstrip("/")
    if wb_base and wb_base.lower() not in {"none", "off"} and len(cases_by_side) < 2:
        try:
            view = _http_get_json(f"{wb_base}/api/workbench", token=workbench_token, timeout_s=15.0)
            if isinstance(view, Mapping):
                for row in view.get("candidates") or []:
                    if not isinstance(row, Mapping):
                        continue
                    side = row.get("side")
                    if side not in {"put", "call"} or side in cases_by_side:
                        continue
                    snap = row.get("snapshot") if isinstance(row.get("snapshot"), Mapping) else {}
                    sid = snap.get("snapshot_id")
                    if isinstance(sid, str) and sid and row.get("formal_evidence_eligible") is True:
                        case_doc = _http_get_json(
                            f"{wb_base}/api/workbench/case-file/{quote(sid, safe='')}",
                            token=workbench_token,
                            timeout_s=15.0,
                        )
                        if isinstance(case_doc, dict):
                            cases_by_side[side] = case_doc
                if len(cases_by_side) < 2:
                    view_now_ms = max(now_ms, int(clock())) if clock is not None else now_ms
                    proven_abs = market_snap.extract_proven_absent_sides_from_view(
                        view,
                        target_expiry_ms=expiry_ms,
                        slot_ms=slot_ms,
                        now_ms=view_now_ms,
                    )
                    for abs_side, proof in proven_abs.items():
                        if abs_side not in cases_by_side:
                            absent_sides[abs_side] = proof
        except Exception as exc:
            if diagnostics is not None:
                diagnostics["workbench_error"] = f"{type(exc).__name__}:{exc}"

    if not cases_by_side:
        return None
    eval_now_ms = max(now_ms, int(clock())) if clock is not None else now_ms
    qual = market_snap.qualify_foreground_deal_pair(
        cases_by_side,
        absent_sides=absent_sides or None,
        target_expiry_ms=expiry_ms,
        slot_ms=slot_ms,
        now_ms=eval_now_ms,
        allow_single_side=bool(absent_sides),
        plan=plan_doc,
    )
    if not qual.get("ready"):
        if diagnostics is not None:
            diagnostics["qualification_failed"] = list(qual.get("reason_codes") or [])
        return None
    cases_list = [qual["cases"][s] for s in ("put", "call") if s in qual["cases"]]
    cards_list: list[dict[str, Any]] = []
    for case in cases_list:
        l1_c = seal.extract_case_entry(case, "L1.contract").get("values") or {}
        side_str = str(l1_c.get("side") or "")
        card = {
            "schema": "level_card@0.1",
            "case_id": case["case_id"],
            "side": side_str,
            "expiry_ms": l1_c.get("expiry_ms"),
            "contract_key": f"{l1_c.get('short_instrument')}|{l1_c.get('long_instrument')}",
            "read_at_ms": (case.get("build") or {}).get("built_at_ms") or eval_now_ms,
            "index_usd": _extract_case_index_usd(case),
        }
        seal.extract_source_contract({"cases": [case], "cards": [card]}, side_str)
        cards_list.append(card)
    out_doc: dict[str, Any] = {
        "cases": cases_list,
        "cards": cards_list,
        "received_at_ms": eval_now_ms,
        "source": "deal_runner_foreground_market",
        "readiness_status": qual["readiness_status"],
    }
    if qual.get("absent_sides"):
        out_doc["absent_sides"] = dict(qual["absent_sides"])
    return out_doc


def advance_hand(
    hand_dir: Path,
    *,
    llm_config: Mapping[str, Any],
    prompt_spec: Mapping[str, str],
    clock: Callable[[], int] | None = None,
    ntp_checker: Callable[[], Mapping[str, Any]] | None = None,
    check_ntp: bool = False,
    retry_budget_ms: int = DEFAULT_DEAL_RETRY_BUDGET_MS,
    max_ntp_skew_ms: int = DEFAULT_NTP_MAX_SKEW_MS,
    include_cognitive_notes: bool = False,
    retry_unknown: bool = False,
    lock_timeout_s: float = 0.0,
) -> dict[str, Any]:
    """Unified initial-deal, transient-retry, and crash-recovery progression for one frozen hand."""
    if not hand_dir.is_dir():
        return {"status": "INCOMPLETE_FROZEN_EVIDENCE", "hand_id": hand_dir.name}
    try:
        with seal.hand_exclusive_lock(hand_dir, timeout_s=lock_timeout_s):
            return _advance_hand_locked(
                hand_dir,
                llm_config=llm_config,
                prompt_spec=prompt_spec,
                clock=clock,
                ntp_checker=ntp_checker,
                check_ntp=check_ntp,
                retry_budget_ms=retry_budget_ms,
                max_ntp_skew_ms=max_ntp_skew_ms,
                include_cognitive_notes=include_cognitive_notes,
                retry_unknown=retry_unknown,
            )
    except BlockingIOError:
        return {"status": "HAND_LOCKED_BUSY", "hand_id": hand_dir.name}


def _advance_hand_locked(
    hand_dir: Path,
    *,
    llm_config: Mapping[str, Any],
    prompt_spec: Mapping[str, str],
    clock: Callable[[], int] | None = None,
    ntp_checker: Callable[[], Mapping[str, Any]] | None = None,
    check_ntp: bool = False,
    retry_budget_ms: int = DEFAULT_DEAL_RETRY_BUDGET_MS,
    max_ntp_skew_ms: int = DEFAULT_NTP_MAX_SKEW_MS,
    include_cognitive_notes: bool = False,
    retry_unknown: bool = False,
) -> dict[str, Any]:
    now_ms = int((clock or (lambda: time.time_ns() // 1_000_000))())

    # 1. Already sealed -> verify & return idempotently (zero duplicate LLM calls)
    if (hand_dir / "decision.json").is_file():
        verified = seal.verify_sealed_hand_decision(hand_dir)
        return {
            "status": "ALREADY_DECIDED",
            "hand_id": hand_dir.name,
            "decision": verified["decision"],
            "action": verified["attempt"]["judgment"]["action"],
        }

    fstate = _freeze_state(hand_dir)
    if fstate == "COMMITTED_CORRUPT":
        return {"status": "FROZEN_EVIDENCE_CORRUPT", "hand_id": hand_dir.name}
    if fstate == "PARTIAL_CORRUPT":
        return {"status": "PARTIAL_FREEZE_CORRUPT", "hand_id": hand_dir.name}
    if fstate != "COMMITTED_VALID":
        return {"status": "INCOMPLETE_FROZEN_EVIDENCE", "hand_id": hand_dir.name}

    expected = _read_optional(hand_dir / "expected.json")
    meta = _read_optional(hand_dir / "evidence" / "identity.json")
    source = _read_optional(hand_dir / "evidence" / "source.json")
    input_path = hand_dir / "evidence" / "input.md"
    if not (isinstance(expected, dict) and isinstance(meta, dict) and isinstance(source, dict) and input_path.is_file()):
        return {"status": "HAND_EVIDENCE_MISSING", "hand_id": hand_dir.name}

    # 2. Unprojected VALID attempt.json -> verify & project decision.json without altering ordinal/attempt.json
    responses_dir = hand_dir / "responses"
    if responses_dir.is_dir():
        for att_path in sorted(p for p in responses_dir.glob("*/attempt.json") if not p.parent.name.startswith(".")):
            att = _read_optional(att_path)
            if not isinstance(att, dict) or att.get("status") != "VALID":
                continue
            bundle_dir = att_path.parent
            raw_path = bundle_dir / "response.raw"
            if not raw_path.is_file():
                raise ValueError("sealed attempt missing response.raw")
            seal.verify_frozen_verdict(hand_dir, att, raw_path.read_bytes())
            decision = seal.decision_projection(att)
            _atomic_write_bytes(hand_dir / "decision.json", seal.encode(decision))
            return {
                "status": "RECOVERED_DECISION_PROJECTION",
                "hand_id": hand_dir.name,
                "attempt_id": str(att.get("attempt_id") or bundle_dir.name),
                "decision": decision,
                "action": (att.get("judgment") or {}).get("action"),
            }

    # Build authoritative candidate contract pair from evidence/source.json
    contract_pair: dict[str, dict[str, Any]] = {}
    for side in ("put", "call"):
        try:
            c_dict, _ = seal.extract_source_contract(source, side)
            contract_pair[side] = c_dict
        except ValueError:
            continue
    if not contract_pair:
        return {"status": "DEAL_BLOCKED", "hand_id": hand_dir.name, "reason": "NO_VALID_CONTRACT_PAIR"}

    catalog = instruction.candidates(contract_pair, str(meta["input_sha256"]), hand_dir.name)
    api_calls_dir = hand_dir / "api_calls"

    # 3. Crash recovery / DELIVERY_UNKNOWN fence BEFORE DTE / reply_grace / retry_budget / NTP checks
    rejected_attempts = 0
    if api_calls_dir.is_dir():
        for call_dir in sorted(p for p in api_calls_dir.iterdir() if p.is_dir() and not p.name.startswith(".")):
            req_path = call_dir / "request.json"
            reply_path = call_dir / "reply.json"
            disp_path = call_dir / "dispatch.json"
            partial_path = call_dir / "partial_reply.json"
            not_sent_path = call_dir / "not_sent.json"
            if reply_path.exists():
                existing_att = _read_optional(hand_dir / "responses" / seal.key(call_dir.name) / "attempt.json")
                if isinstance(existing_att, dict) and existing_att.get("status") == "PARSE_FAILED":
                    if existing_att.get("retryable") is True:
                        rejected_attempts += 1
                        continue
                    return {
                        "status": "PARSE_FAILED",
                        "hand_id": hand_dir.name,
                        "attempt_id": call_dir.name,
                        "error_code": existing_att.get("error_code"),
                        "error": existing_att.get("error"),
                        "retryable": False,
                    }
                reply_doc = _read_optional(reply_path) if reply_path.is_file() else None
                req_doc = _read_optional(req_path) if req_path.is_file() else None
                if not (isinstance(reply_doc, dict) and isinstance(reply_doc.get("text"), str) and isinstance(req_doc, dict)):
                    return {
                        "status": "DELIVERY_UNKNOWN_FENCED",
                        "hand_id": hand_dir.name,
                        "attempt_id": call_dir.name,
                        "reason": "corrupt_saved_reply_or_request",
                    }
                if "packet_hash" in req_doc and req_doc.get("packet_hash") != meta["input_sha256"]:
                    return {
                        "status": "DELIVERY_UNKNOWN_FENCED",
                        "hand_id": hand_dir.name,
                        "attempt_id": call_dir.name,
                        "reason": "saved_request_packet_hash_mismatch",
                    }
                if "verdict_seal" not in req_doc:
                    req_doc = {**req_doc, "verdict_seal": seal.VERDICT_SEAL}
                elif req_doc.get("verdict_seal") != seal.VERDICT_SEAL:
                    return {
                        "status": "DELIVERY_UNKNOWN_FENCED",
                        "hand_id": hand_dir.name,
                        "attempt_id": call_dir.name,
                        "reason": "invalid_request_verdict_seal",
                    }
                return _reduce_and_seal_saved_reply(
                    hand_dir,
                    attempt_id=call_dir.name,
                    model=str(reply_doc.get("model") or req_doc.get("model") or ""),
                    configuration_id=seal.identity("cfg", prompt_spec.get("prompt_version", "v22"), req_doc.get("model")),
                    decided_at_ms=int(reply_doc.get("received_at_ms") or reply_doc.get("decided_at_ms") or now_ms),
                    recorded_at_ms=now_ms,
                    request_payload=req_doc,
                    raw_text=reply_doc["text"],
                    catalog=catalog,
                    status="RECOVERED_FROM_SAVED_REPLY",
                )
            if not_sent_path.is_file():
                continue
            disp = _read_optional(disp_path) if disp_path.is_file() else None
            has_inflight_artifact = disp_path.exists() or req_path.exists() or partial_path.exists()
            is_retryable_rejected = (
                isinstance(disp, dict)
                and disp.get("delivery_state") == "PROVIDER_REJECTED"
                and not partial_path.exists()
            )
            if is_retryable_rejected:
                rejected_attempts += 1
            if not retry_unknown and has_inflight_artifact and not is_retryable_rejected:
                reason = (
                    str(disp.get("error") or disp.get("delivery_state") or "prior_delivery_unknown")
                    if isinstance(disp, dict)
                    else "inflight_or_corrupt_dispatch_request"
                )
                return {
                    "status": "DELIVERY_UNKNOWN_FENCED",
                    "hand_id": hand_dir.name,
                    "attempt_id": call_dir.name,
                    "reason": reason,
                }
    if rejected_attempts >= 3:
        return {
            "status": "DEAL_BLOCKED",
            "hand_id": hand_dir.name,
            "reason": "PROVIDER_REJECTED_RETRY_CAP_EXCEEDED",
        }

    # 4. Enforce DTE, reply_grace_ms, retry_budget_ms, NTP checks before live POST
    expiry_ms = int(expected.get("expiry_ms") or 0)
    if expiry_ms <= now_ms or (expiry_ms - now_ms) < MIN_DEAL_DTE_MS:
        return {"status": "DEAL_BLOCKED", "hand_id": hand_dir.name, "reason": "EXPIRY_OR_DTE_BELOW_30M"}

    frozen_at_ms = int(meta.get("hand_frozen_at_ms") or expected.get("frozen_at_ms") or now_ms)
    plan_cfg = expected.get("plan") if isinstance(expected.get("plan"), Mapping) else {}
    plan_reply_grace = plan_cfg.get("reply_grace_ms")
    if type(plan_reply_grace) is int and plan_reply_grace > 0 and now_ms >= min(expiry_ms, frozen_at_ms + plan_reply_grace):
        return {"status": "DEAL_BLOCKED", "hand_id": hand_dir.name, "reason": "REPLY_WINDOW_CLOSED"}
    if (now_ms - frozen_at_ms) > int(retry_budget_ms):
        return {"status": "DEAL_BLOCKED", "hand_id": hand_dir.name, "reason": "DEAL_RETRY_BUDGET_EXPIRED"}

    if check_ntp:
        ntp_res = (ntp_checker() if ntp_checker is not None else transport.check_ntp_skew(max_skew_ms=max_ntp_skew_ms))
        if not ntp_res.get("ok"):
            return {
                "status": "DEAL_BLOCKED",
                "hand_id": hand_dir.name,
                "reason": str(ntp_res.get("error") or "NTP_SKEW_HIGH"),
            }

    api_calls_dir.mkdir(parents=True, exist_ok=True)
    # 5. Single live provider request via unified transport
    existing_calls = [p for p in api_calls_dir.iterdir() if p.is_dir() and not p.name.startswith(".")]
    attempt_id = f"att_{len(existing_calls) + 1:03d}_{now_ms}"
    call_dir = api_calls_dir / attempt_id
    call_dir.mkdir(parents=True, exist_ok=True)

    raw_input = input_path.read_text(encoding="utf-8")
    sys_prompt = str(prompt_spec.get("system_prompt") or "")
    endpoint = instruction.responses_endpoint(str(llm_config["endpoint"]))
    request_payload = {
        "verdict_seal": seal.VERDICT_SEAL,
        "verdict_interface": instruction.INTERFACE,
        "stage": "initial",
        "fidelity": "EXACT",
        "requested_at_ms": int(now_ms),
        "packet_hash": meta["input_sha256"],
        "model": str(llm_config["model"]),
        "endpoint": endpoint,
        "parameters": {
            "reasoning_effort": str(llm_config.get("reasoning_effort", "high")),
            "max_tokens": int(llm_config.get("max_tokens", 32_768)),
        },
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": raw_input},
        ],
        "metadata": {
            "initial_context": {
                "dossier_id": hand_dir.parent.parent.name,
                "hand_id": hand_dir.name,
                "attempt_id": attempt_id,
            },
            "contract_pair": contract_pair,
            "prompt_version": prompt_spec.get("prompt_version", "v22"),
            "include_cognitive_notes": bool(include_cognitive_notes),
        },
    }
    wire_body = instruction.request_body(request_payload)
    request_payload["body_sha256"] = transport.digest(wire_body)
    _atomic_write_bytes(call_dir / "request.json", seal.encode(request_payload))
    _atomic_write_bytes(
        call_dir / "dispatch.json",
        seal.encode({"delivery_state": "DISPATCHED", "dispatched_at_ms": now_ms}),
    )

    def _on_partial(p: Mapping[str, Any]) -> None:
        _atomic_write_bytes(call_dir / "partial_reply.json", seal.encode(dict(p)))

    try:
        reply = instruction.post_response(
            request_payload,
            str(llm_config.get("api_key") or ""),
            timeout=float(llm_config.get("timeout_s", transport.DEFAULT_TIMEOUT_S)),
            idle_timeout=float(llm_config.get("idle_timeout_s", transport.DEFAULT_IDLE_TIMEOUT_S)),
            on_partial=_on_partial,
            receipt_clock=clock or (lambda: time.time_ns() // 1_000_000),
        )
    except Exception as exc:
        err_code = getattr(exc, "code", None)
        http_status = getattr(exc, "code", None) if isinstance(getattr(exc, "code", None), int) else None
        if http_status in {400, 401, 403, 404, 405, 422}:
            delivery_state = "PROVIDER_PERMANENT_REJECTED"
            res_status = "PROVIDER_PERMANENT_REJECTED"
        elif http_status in {429, 503, 529}:
            delivery_state = "PROVIDER_REJECTED"
            res_status = "RETRYABLE_FAILURE"
        else:
            delivery_state = "DELIVERY_UNKNOWN"
            res_status = "DELIVERY_UNKNOWN"
        _atomic_write_bytes(
            call_dir / "dispatch.json",
            seal.encode(
                {
                    "delivery_state": delivery_state,
                    "error": f"{type(exc).__name__}:{exc}"[:240],
                    "error_code": err_code if isinstance(err_code, str) else None,
                    "recorded_at_ms": int((clock or (lambda: time.time_ns() // 1_000_000))()),
                }
            ),
        )
        return {
            "status": res_status,
            "hand_id": hand_dir.name,
            "attempt_id": attempt_id,
            "delivery_state": delivery_state,
            "error": str(exc),
        }

    # Save raw reply atomically BEFORE reducing/sealing so crash here never re-POSTs
    _atomic_write_bytes(call_dir / "reply.json", seal.encode(reply))
    rec_now = int((clock or (lambda: time.time_ns() // 1_000_000))())
    return _reduce_and_seal_saved_reply(
        hand_dir,
        attempt_id=attempt_id,
        model=str(reply.get("model") or request_payload["model"]),
        configuration_id=seal.identity("cfg", prompt_spec.get("prompt_version", "v22"), request_payload["model"]),
        decided_at_ms=int(reply.get("received_at_ms") or rec_now),
        recorded_at_ms=rec_now,
        request_payload=request_payload,
        raw_text=reply["text"],
        catalog=catalog,
        status="DECIDED",
    )


def freeze_and_advance_hand(
    dossier_root: Path,
    *,
    dossier_id: str,
    hand_id: str,
    expiry_ms: int,
    source: Mapping[str, Any],
    plugin: Any,
    llm_config: Mapping[str, Any],
    clock: Callable[[], int] | None = None,
    ntp_checker: Callable[[], Mapping[str, Any]] | None = None,
    check_ntp: bool = False,
    retry_budget_ms: int = DEFAULT_DEAL_RETRY_BUDGET_MS,
    slot_ms: int | None = None,
    plan_doc: Mapping[str, Any] | None = None,
    include_cognitive_notes: bool | None = None,
    prompt_file: str | Path | None = None,
    lock_timeout_s: float = 0.0,
) -> dict[str, Any]:
    """Freeze evidence via any CognitivePlugin and advance directly to sealed decision.json under one per-hand lock."""
    now_ms = int((clock or (lambda: time.time_ns() // 1_000_000))())
    hand_dir = dossier_root / "dossiers" / dossier_id / "hands" / hand_id
    ctx: dict[str, Any] = {"dossier_id": dossier_id, "hand_id": hand_id, "expiry_ms": expiry_ms, "now_ms": now_ms}
    if prompt_file:
        ctx["prompt_file"] = str(prompt_file)
    prompt_spec = {
        "prompt_version": str(getattr(plugin, "version", "v2.2")),
        "system_prompt": str(plugin.system_prompt(ctx)),
    }
    eff_notes = (
        bool(include_cognitive_notes)
        if include_cognitive_notes is not None
        else bool(getattr(plugin, "include_cognitive_notes", False))
    )
    try:
        with seal.hand_exclusive_lock(hand_dir, timeout_s=lock_timeout_s):
            _frozen_evidence_dir_write(
                dossier_root,
                dossier_id=dossier_id,
                hand_id=hand_id,
                expiry_ms=expiry_ms,
                source=source,
                plugin=plugin,
                now_ms=now_ms,
                slot_ms=slot_ms,
                plan_doc=plan_doc,
            )
            return _advance_hand_locked(
                hand_dir,
                llm_config=llm_config,
                prompt_spec=prompt_spec,
                clock=clock,
                ntp_checker=ntp_checker,
                check_ntp=check_ntp,
                retry_budget_ms=retry_budget_ms,
                include_cognitive_notes=eff_notes,
            )
    except BlockingIOError:
        return {"status": "HAND_LOCKED_BUSY", "hand_id": hand_dir.name}
    except ValueError as exc:
        msg = str(exc)
        if msg.startswith("FROZEN_EVIDENCE_CORRUPT"):
            return {"status": "FROZEN_EVIDENCE_CORRUPT", "hand_id": hand_dir.name}
        if msg.startswith("PARTIAL_FREEZE_CORRUPT"):
            return {"status": "PARTIAL_FREEZE_CORRUPT", "hand_id": hand_dir.name}
        raise


def _find_pending_hands(root: Path) -> list[Path]:
    dossiers_dir = root / "dossiers"
    if not dossiers_dir.is_dir():
        return []
    pending: list[Path] = []
    for hand_dir in sorted(dossiers_dir.glob("*/hands/*")):
        if not hand_dir.is_dir():
            continue
        if (hand_dir / "decision.json").is_file():
            continue
        if _is_hand_freeze_complete(hand_dir):
            pending.append(hand_dir)
    return pending


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="xxproject V2.2 direct sealed deal runner")
    parser.add_argument("--root", default="/var/lib/xxproject/workbench/shadow_dossiers")
    parser.add_argument("--archive", default=os.environ.get("ASTRA_RESEARCH_ARCHIVE_ROOT", "/var/lib/xxproject/research_archive"))
    parser.add_argument("--workbench-url", default=os.environ.get("ASTRA_WORKBENCH_URL", "http://127.0.0.1:8895"))
    parser.add_argument("--cognitive-spec", default=None)
    parser.add_argument("--plan", default=None)
    parser.add_argument("--schedule", default=None)
    parser.add_argument("--hand-dir", default=None)
    parser.add_argument("--check-ntp", action="store_true")
    parser.add_argument("--retry-budget-ms", type=int, default=DEFAULT_DEAL_RETRY_BUDGET_MS)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    try:
        from . import cognitive
    except ImportError:
        import cognitive

    plugin_name = "default_v1"
    include_notes = False
    prompt_file: str | None = None
    if args.cognitive_spec:
        spec_path = Path(args.cognitive_spec)
        if not spec_path.is_file():
            print(json.dumps({"status": "INVALID_COGNITIVE_SPEC", "path": str(spec_path)}, ensure_ascii=False))
            return 1
        try:
            spec = cognitive.load_cognitive_spec(spec_path)
            if not isinstance(spec, Mapping):
                raise ValueError("cognitive spec must be a JSON object")
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(json.dumps({"status": "INVALID_COGNITIVE_SPEC", "path": str(spec_path), "error": str(exc)}, ensure_ascii=False))
            return 1
        plugin_name = str(spec.get("plugin") or plugin_name)
        include_notes = bool(spec.get("include_cognitive_notes", False))
        raw_pf = spec.get("prompt_file")
        if isinstance(raw_pf, str) and raw_pf.strip():
            prompt_file = raw_pf.strip()
    try:
        plugin = cognitive.get_plugin(plugin_name)
    except KeyError as exc:
        print(json.dumps({"status": "INVALID_COGNITIVE_SPEC", "plugin": plugin_name, "error": str(exc)}, ensure_ascii=False))
        return 1
    include_notes = include_notes or bool(getattr(plugin, "include_cognitive_notes", False))

    root_path = Path(args.root)
    plan_arg = args.plan or args.schedule
    plan_doc: dict[str, Any] | None = None
    if plan_arg:
        plan_path = Path(plan_arg)
        if not plan_path.is_file():
            print(json.dumps({"status": "INVALID_PLAN", "path": str(plan_path)}, ensure_ascii=False))
            return 1
        try:
            loaded_plan = _read_json(plan_path)
            if not isinstance(loaded_plan, dict) or any(
                type(loaded_plan.get(k)) is not int or loaded_plan[k] <= 0
                for k in ("effective_at_ms", "expiry_offset_ms", "deal_grace_ms")
            ):
                raise ValueError("plan missing positive schedule integers")
            plan_doc = loaded_plan
        except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
            print(json.dumps({"status": "INVALID_PLAN", "path": str(plan_path), "error": str(exc)}, ensure_ascii=False))
            return 1
    now_ms = int(time.time() * 1000)
    due_slots = _due_scheduled_slots(plan_doc, now_ms) if not args.hand_dir else []
    targets = [Path(args.hand_dir)] if args.hand_dir else _find_pending_hands(root_path)
    corrupt_results: list[dict[str, Any]] = []
    scheduled_new: list[tuple[int, int, str, str, Path]] = []
    scheduled_recover: list[tuple[int, int, str, str, Path]] = []
    for slot_ms, expiry_ms in due_slots:
        exp_dt = dt.datetime.fromtimestamp(expiry_ms / 1000.0, tz=dt.timezone.utc)
        did = f"Deribit_BTC_{exp_dt:%Y%m%dT%H%M%SZ}"
        hid = seal.identity("hand", "Deribit", "BTC", expiry_ms, "SCHEDULED", slot_ms)
        hdir = root_path / "dossiers" / did / "hands" / hid
        if (hdir / "decision.json").is_file():
            continue
        fstate = _freeze_state(hdir, expected_expiry_ms=expiry_ms)
        if fstate == "COMMITTED_CORRUPT":
            corrupt_results.append({"status": "FROZEN_EVIDENCE_CORRUPT", "hand_id": hid, "dossier_id": did})
        elif fstate == "PARTIAL_CORRUPT":
            corrupt_results.append({"status": "PARTIAL_FREEZE_CORRUPT", "hand_id": hid, "dossier_id": did})
        elif fstate == "PARTIAL_RECOVERABLE":
            scheduled_recover.append((slot_ms, expiry_ms, did, hid, hdir))
        elif fstate == "ABSENT_OR_EMPTY":
            scheduled_new.append((slot_ms, expiry_ms, did, hid, hdir))
    if args.dry_run:
        print(json.dumps({
            "status": "DRY_RUN",
            "plugin": plugin.name,
            "plan_id": (plan_doc or {}).get("plan_id") if isinstance(plan_doc, Mapping) else None,
            "schedule_version": (plan_doc or {}).get("version") if isinstance(plan_doc, Mapping) else None,
            "pending_hands": [str(p) for p in targets],
            "due_scheduled_hands": [str(row[4]) for row in scheduled_new + scheduled_recover],
            "recoverable_hands": [str(row[4]) for row in scheduled_recover],
            "corrupt_hands": [r["hand_id"] for r in corrupt_results],
        }, ensure_ascii=False))
        return 0
    if not targets and not scheduled_new and not scheduled_recover:
        if corrupt_results:
            print(json.dumps({"status": "FROZEN_EVIDENCE_CORRUPT", "results": corrupt_results}, ensure_ascii=False))
            return 0
        print(json.dumps({"status": "IDLE", "pending_hands": 0}, ensure_ascii=False))
        return 0

    llm_config = transport.load_llm_config_from_env()
    if not llm_config.get("endpoint"):
        print(json.dumps({"status": "LLM_UNCONFIGURED", "pending_hands": [p.name for p in targets]}, ensure_ascii=False))
        return 1

    def _prompt_spec_for(did: str, hid: str, exp_ms: Any) -> dict[str, str]:
        ctx: dict[str, Any] = {
            "dossier_id": did,
            "hand_id": hid,
            "expiry_ms": exp_ms,
            "now_ms": now_ms,
        }
        if prompt_file:
            ctx["prompt_file"] = prompt_file
        return {
            "prompt_version": str(getattr(plugin, "version", "v2.2")),
            "system_prompt": str(plugin.system_prompt(ctx)),
        }

    wb_token = str(os.environ.get("ASTRA_WORKBENCH_TOKEN") or "").strip()
    archive_root = Path(args.archive) if args.archive else None
    results = list(corrupt_results)
    for slot_ms, expiry_ms, did, hid, hdir in scheduled_recover:
        try:
            with seal.hand_exclusive_lock(hdir, timeout_s=5.0):
                _frozen_evidence_dir_write(
                    root_path,
                    dossier_id=did,
                    hand_id=hid,
                    expiry_ms=expiry_ms,
                    source={},
                    plugin=plugin,
                    now_ms=now_ms,
                    slot_ms=slot_ms,
                    plan_doc=plan_doc,
                )
                results.append(
                    _advance_hand_locked(
                        hdir,
                        llm_config=llm_config,
                        prompt_spec=_prompt_spec_for(did, hid, expiry_ms),
                        check_ntp=bool(args.check_ntp),
                        retry_budget_ms=int(args.retry_budget_ms),
                        include_cognitive_notes=include_notes,
                    )
                )
        except Exception as exc:
            results.append({"status": "ERROR", "hand_id": hid, "error": f"{type(exc).__name__}:{exc}"})
    for slot_ms, expiry_ms, did, hid, hdir in scheduled_new:
        try:
            mkt_diag: dict[str, Any] = {}
            src_doc = _collect_scheduled_market_cases(
                slot_ms=slot_ms,
                expiry_ms=expiry_ms,
                now_ms=now_ms,
                archive_root=archive_root,
                workbench_url=args.workbench_url,
                workbench_token=wb_token,
                plan_doc=plan_doc,
                clock=lambda: int(time.time() * 1000),
                diagnostics=mkt_diag,
            )
            if src_doc is None:
                entry: dict[str, Any] = {"status": "SCHEDULE_MARKET_NOT_READY", "hand_id": hid, "dossier_id": did}
                if mkt_diag:
                    entry["diagnostics"] = mkt_diag
                results.append(entry)
                continue
            results.append(
                freeze_and_advance_hand(
                    root_path,
                    dossier_id=did,
                    hand_id=hid,
                    expiry_ms=expiry_ms,
                    source=src_doc,
                    plugin=plugin,
                    llm_config=llm_config,
                    check_ntp=bool(args.check_ntp),
                    retry_budget_ms=int(args.retry_budget_ms),
                    slot_ms=slot_ms,
                    plan_doc=plan_doc,
                    include_cognitive_notes=include_notes,
                    prompt_file=prompt_file,
                    lock_timeout_s=5.0,
                )
            )
        except Exception as exc:
            st_name = "HAND_NOT_DEALT_EVENT" if type(exc).__name__ == "HandNotDealt" else "ERROR"
            results.append({"status": st_name, "hand_id": hid, "error": f"{type(exc).__name__}:{exc}"})
    for hand_dir in targets:
        try:
            exp_doc = _read_optional(hand_dir / "expected.json") or {}
            did = str(exp_doc.get("dossier_id") or hand_dir.parent.parent.name)
            exp_ms = exp_doc.get("expiry_ms")
            results.append(
                advance_hand(
                    hand_dir,
                    llm_config=llm_config,
                    prompt_spec=_prompt_spec_for(did, hand_dir.name, exp_ms),
                    check_ntp=bool(args.check_ntp),
                    retry_budget_ms=int(args.retry_budget_ms),
                    include_cognitive_notes=include_notes,
                    lock_timeout_s=5.0,
                )
            )
        except Exception as exc:
            results.append({"status": "ERROR", "hand_id": hand_dir.name, "error": f"{type(exc).__name__}:{exc}"})
    print(json.dumps({"status": "OK", "results": results}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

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

try:
    from . import astra_anchor_relative_v1 as ard
    from . import astra_decision_seal_v1 as seal
    from . import astra_deribit_public_v1 as deribit_public
    from . import astra_expiry_structure_v1 as expiry_structure
    from . import astra_financial_instruction as instruction
    from . import astra_level_behaviour_v1 as levels
    from . import astra_llm_transport_v1 as transport
    from . import astra_market_snapshot_v1 as market_snap
except ImportError:
    import astra_anchor_relative_v1 as ard
    import astra_decision_seal_v1 as seal
    import astra_deribit_public_v1 as deribit_public
    import astra_expiry_structure_v1 as expiry_structure
    import astra_financial_instruction as instruction
    import astra_level_behaviour_v1 as levels
    import astra_llm_transport_v1 as transport
    import astra_market_snapshot_v1 as market_snap


def _get_deribit_public_client(
    *,
    deribit_base_url: str | None = None,
    cooldown_path: str | None = None,
) -> deribit_public.DeribitPublicClient:
    eff_url = (deribit_base_url or os.environ.get("ASTRA_DERIBIT_PUBLIC_URL") or deribit_public.MAINNET_BASE_URL).strip()
    eff_cd = cooldown_path if cooldown_path is not None else (os.environ.get("ASTRA_DERIBIT_COOLDOWN_FILE") or None)
    return deribit_public.DeribitPublicClient(
        base_url=eff_url,
        timeout_s=12.0,
        cooldown_path=eff_cd,
    )


DEFAULT_DEAL_RETRY_BUDGET_MS = 1_800_000
DEFAULT_NTP_MAX_SKEW_MS = 5_000
MIN_DEAL_DTE_MS = 30 * 60_000
DAY_MS = 86_400_000

_atomic_write_bytes = seal.atomic_write_bytes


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


def _extract_rules_sha256(rendered: str) -> str | None:
    if "## 怎么读" in rendered and "## 本局牌面" in rendered and "## 读完后另写" in rendered:
        rules = rendered.split("## 怎么读", 1)[1].split("## 本局牌面", 1)[0] + rendered.split("## 读完后另写", 1)[1]
    elif "## 本局牌面" in rendered:
        rules = rendered.split("## 本局牌面", 1)[0]
    else:
        return None
    return seal.sha(rules.encode("utf-8"))


def _compute_configuration_id(
    req_doc: Mapping[str, Any],
    meta: Mapping[str, Any],
    fallback_prompt_version: str,
    model: Any,
) -> str:
    req_meta = req_doc.get("metadata") if isinstance(req_doc.get("metadata"), Mapping) else {}
    req_pv = req_doc.get("prompt_version") or req_meta.get("prompt_version") or fallback_prompt_version
    sys_sha = req_doc.get("system_sha256")
    render_ver = req_meta.get("render_version") or meta.get("render_version")
    raw_sdt = req_meta.get("short_delta_target_abs")
    sdt_part: tuple[str, ...] = ()
    if isinstance(raw_sdt, (int, float)) and not isinstance(raw_sdt, bool) and math.isfinite(float(raw_sdt)):
        sdt_part = (f"delta:{float(raw_sdt):.4f}",)
    if sys_sha or render_ver:
        cog_ver = req_meta.get("cognitive_version") or meta.get("cognitive_version")
        params = req_doc.get("parameters") if isinstance(req_doc.get("parameters"), Mapping) else {}
        return seal.identity(
            "cfg",
            req_pv,
            model,
            cog_ver,
            render_ver,
            sys_sha,
            params.get("reasoning_effort"),
            bool(req_meta.get("include_cognitive_notes")),
            *sdt_part,
        )
    return seal.identity("cfg", req_pv, model, *sdt_part)


def _extract_source_short_delta_target(source: Mapping[str, Any], plan_block: Mapping[str, Any]) -> float | None:
    vals: list[float] = []
    total_cases = 0
    for c in source.get("cases") or ():
        if not isinstance(c, Mapping):
            continue
        total_cases += 1
        try:
            sel = seal.extract_case_entry(c, "L2.selection")
        except Exception:
            sel = None
        sel_vals = sel.get("values") if isinstance(sel, Mapping) else None
        raw = sel_vals.get("short_delta_target_abs") if isinstance(sel_vals, Mapping) else None
        if raw is None and isinstance(sel_vals, Mapping) and isinstance(sel_vals.get("candidate"), Mapping):
            raw = sel_vals["candidate"].get("short_delta_target_abs")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)) and float(raw) > 0:
            vals.append(round(float(raw), 6))
    if total_cases > 0:
        if len(vals) != total_cases or (max(vals) - min(vals)) > 1e-6:
            return None
        return vals[0]
    p_raw = plan_block.get("short_delta_target_abs") if isinstance(plan_block, Mapping) else None
    if isinstance(p_raw, (int, float)) and not isinstance(p_raw, bool) and math.isfinite(float(p_raw)) and float(p_raw) > 0:
        return round(float(p_raw), 6)
    return None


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
    cognitive_spec_version: str | None = None,
    clock: Callable[[], int] | None = None,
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
        if id_doc.get("short_delta_target_abs") is not None:
            expected_doc["short_delta_target_abs"] = id_doc["short_delta_target_abs"]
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
    frozen_at_ms = max(now_ms, int(clock())) if clock is not None else now_ms
    ev_dir = hand_dir / "evidence"
    ev_dir.mkdir(parents=True, exist_ok=True)
    in_sha = seal.sha(input_bytes)
    src_sha = seal.sha(source_bytes)
    identity_doc: dict[str, Any] = {
        "input_sha256": in_sha,
        "source_sha256": src_sha,
        "hand_frozen_at_ms": frozen_at_ms,
        "cognitive_plugin": getattr(plugin, "name", "custom"),
        "cognitive_version": getattr(plugin, "version", "v2.2"),
    }
    source_delta_target = _extract_source_short_delta_target(source, plan_block)
    if source_delta_target is not None:
        identity_doc["short_delta_target_abs"] = source_delta_target
    observed_reads = [
        c["read_at_ms"]
        for c in (source.get("cards") or [])
        if isinstance(c, Mapping) and type(c.get("read_at_ms")) is int
    ]
    if observed_reads:
        identity_doc["source_observed_at_ms"] = observed_reads
    if type(source.get("received_at_ms")) is int:
        identity_doc["source_bundle_available_at_ms"] = source["received_at_ms"]
    prov_fn = getattr(plugin, "provenance", None)
    prov = prov_fn() if callable(prov_fn) else None
    render_ver = (
        (prov.get("render_version") if isinstance(prov, Mapping) else None)
        or getattr(plugin, "render_version", None)
    )
    if isinstance(render_ver, str) and render_ver.strip():
        identity_doc["render_version"] = render_ver.strip()
    if cognitive_spec_version:
        identity_doc["cognitive_spec_version"] = cognitive_spec_version
    rules_sha = _extract_rules_sha256(rendered)
    if rules_sha:
        identity_doc["rules_sha256"] = rules_sha
    if isinstance(prov, Mapping) and isinstance(prov.get("generator"), Mapping) and prov["generator"]:
        identity_doc["generator"] = dict(prov["generator"])
    expected_doc = {
        "dossier_id": dossier_id,
        "hand_id": hand_id,
        "expiry_ms": int(expiry_ms),
        "verdict_seal": seal.VERDICT_SEAL,
        "evidence_input_sha256": in_sha,
        "evidence_source_sha256": src_sha,
        "plan": plan_block,
    }
    if source_delta_target is not None:
        expected_doc["short_delta_target_abs"] = source_delta_target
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


def _load_expiry_jsonl(
    archive_root: Path | None,
    subdir: str,
    expiry_day: str,
    errors: list[str],
) -> list[dict[str, Any]]:
    if archive_root is None:
        return []
    path = Path(archive_root) / subdir / f"{expiry_day}.jsonl"
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        errors.append(f"{subdir}_read:{type(exc).__name__}:{exc}")
        return out
    for idx, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            errors.append(f"{subdir}_json:{idx}:{exc}")
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


VOL_REGIME_RATIO_THRESHOLD = market_snap.DEFAULT_VOL_REGIME_RATIO_THRESHOLD
DEFAULT_TABLE_EFFECTIVE_BARRIER_MIN = 0.76
BARRIER_GATE_DVOL_MIN_PCT = 5.0
BARRIER_GATE_DVOL_MAX_PCT = 350.0
_BARRIER_GATE_TOL = 1e-12


def _vol_regime_latch_path(root_path: Path, dossier_id: str, hand_id: str) -> Path:
    return root_path / "vol_regime_skips" / f"{dossier_id}_{hand_id}.json"


def _barrier_skip_latch_path(root_path: Path, dossier_id: str, hand_id: str) -> Path:
    return root_path / "barrier_skips" / f"{dossier_id}_{hand_id}.json"


def _read_barrier_skip_latch(root_path: Path, dossier_id: str, hand_id: str, slot_ms: int) -> dict[str, Any] | None:
    p = _barrier_skip_latch_path(root_path, dossier_id, hand_id)
    if not p.is_file():
        return None
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    if (
        isinstance(doc, dict)
        and doc.get("status") == "HAND_NOT_DEALT_BARRIER_COLLAPSE"
        and doc.get("dossier_id") == dossier_id
        and doc.get("hand_id") == hand_id
        and type(doc.get("slot_ms")) is int
        and doc.get("slot_ms") == int(slot_ms)
    ):
        return doc
    return None


def _write_barrier_skip_latch(
    root_path: Path,
    dossier_id: str,
    hand_id: str,
    slot_ms: int,
    barrier_gate: Mapping[str, Any],
    *,
    now_ms: int,
) -> dict[str, Any]:
    p = _barrier_skip_latch_path(root_path, dossier_id, hand_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    receipt = {
        "schema": "barrier_skip_receipt@1.0.0",
        "status": "HAND_NOT_DEALT_BARRIER_COLLAPSE",
        "dossier_id": dossier_id,
        "hand_id": hand_id,
        "slot_ms": int(slot_ms),
        "recorded_at_ms": int(now_ms),
        "threshold": barrier_gate.get("threshold", DEFAULT_TABLE_EFFECTIVE_BARRIER_MIN),
        "d_eff_table": barrier_gate.get("d_eff_table"),
        "eff_vol_denom": barrier_gate.get("eff_vol_denom"),
        "dvol_pct": barrier_gate.get("dvol_pct"),
        "rv_4h_dvol_ratio": barrier_gate.get("rv_4h_dvol_ratio"),
        "sides": barrier_gate.get("sides"),
    }
    seal.atomic_write_bytes(p, (json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return receipt


def evaluate_table_effective_barrier_gate(
    src_doc: Mapping[str, Any] | None,
    vol_gate: Mapping[str, Any] | None,
    *,
    threshold: float = DEFAULT_TABLE_EFFECTIVE_BARRIER_MIN,
) -> dict[str, Any]:
    """Evaluate whole-table zero-momentum effective predictive barrier d_eff_table >= threshold.

    Never drops an individual side from src_doc; returns one of:
    - status="ok" (d_eff_table >= threshold)
    - status="blocked_barrier_collapse" (d_eff_table + 1e-12 < threshold)
    - status="data_blocked" (missing/invalid vol inputs or non-OTM/malformed geometry)
    """
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not math.isfinite(float(threshold))
        or float(threshold) <= 0.0
    ):
        return {
            "schema": "table_barrier_gate@1.0.0",
            "threshold": None,
            "d_eff_table": None,
            "eff_vol_denom": None,
            "dvol_pct": None,
            "rv_4h_dvol_ratio": None,
            "sides": {},
            "status": "data_blocked",
            "reason": "barrier_gate_invalid_threshold",
        }
    threshold_f = float(threshold)
    base: dict[str, Any] = {
        "schema": "table_barrier_gate@1.0.0",
        "threshold": threshold_f,
        "d_eff_table": None,
        "eff_vol_denom": None,
        "dvol_pct": None,
        "rv_4h_dvol_ratio": None,
        "sides": {},
    }
    if not isinstance(vol_gate, Mapping) or vol_gate.get("status") != "ok":
        return {**base, "status": "data_blocked", "reason": "barrier_gate_vol_gate_not_ok"}
    raw_dvol = vol_gate.get("dvol_pct")
    raw_ratio = vol_gate.get("rv_4h_dvol_ratio")
    if isinstance(raw_dvol, bool) or isinstance(raw_ratio, bool) or raw_dvol is None or raw_ratio is None:
        return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_vol_inputs"}
    try:
        dvol_pct = float(raw_dvol)
        rv_ratio = float(raw_ratio)
    except (TypeError, ValueError):
        return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_vol_inputs"}
    if not (math.isfinite(dvol_pct) and BARRIER_GATE_DVOL_MIN_PCT <= dvol_pct <= BARRIER_GATE_DVOL_MAX_PCT):
        return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_dvol_pct"}
    if not (math.isfinite(rv_ratio) and rv_ratio >= 0.0):
        return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_rv_ratio"}
    eff_vol_denom = 0.5 + 0.5 * rv_ratio

    if not isinstance(src_doc, Mapping):
        return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_candidate_geometry"}
    cases = src_doc.get("cases")
    cards = src_doc.get("cards")
    if not isinstance(cases, (list, tuple)) or not isinstance(cards, (list, tuple)) or not cases or not cards:
        return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_candidate_geometry"}

    cards_by_side: dict[str, Mapping[str, Any]] = {}
    for card in cards:
        if not isinstance(card, Mapping):
            return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_candidate_geometry"}
        s_name = str(card.get("side") or "").strip().lower()
        if s_name not in {"put", "call"} or s_name in cards_by_side:
            return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_candidate_geometry"}
        cards_by_side[s_name] = card

    avail_sides: list[str] = []
    for case in cases:
        if not isinstance(case, Mapping):
            return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_candidate_geometry"}
        c_side: str | None = None
        try:
            ref = (case.get("refs") or {}).get("L1.contract")
            if isinstance(ref, Mapping):
                c_vals = ((case.get("layers") or {}).get(ref["layer"]) or [])[int(ref["index"])]["values"]
                c_side = str(c_vals.get("side") or "").strip().lower()
        except Exception:
            c_side = None
        if c_side not in {"put", "call"} or c_side in avail_sides:
            return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_candidate_geometry"}
        avail_sides.append(c_side)

    sides_diag: dict[str, dict[str, float]] = {}
    raw_d_effs: list[float] = []
    for side in ("put", "call"):
        if side not in avail_sides:
            continue
        card = cards_by_side.get(side)
        if card is None:
            return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_candidate_geometry"}
        try:
            contract, _ = seal.extract_source_contract(src_doc, side)
            raw_ks = contract.get("short_strike_usd")
            raw_exp = contract.get("expiry_ms")
            raw_s0 = card.get("index_usd")
            raw_read = card.get("read_at_ms")
            if (
                isinstance(raw_ks, bool)
                or isinstance(raw_exp, bool)
                or isinstance(raw_s0, bool)
                or isinstance(raw_read, bool)
                or not isinstance(raw_exp, int)
                or not isinstance(raw_read, int)
            ):
                return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_candidate_geometry"}
            ks = float(raw_ks)
            s0 = float(raw_s0)
            exp_ms = int(raw_exp)
            read_ms = int(raw_read)
        except Exception:
            return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_candidate_geometry"}
        if not (math.isfinite(ks) and ks > 0.0 and math.isfinite(s0) and s0 > 0.0 and 0 < read_ms < exp_ms):
            return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_candidate_geometry"}
        # Strict OTM guard: Put requires S_0 > K_s, Call requires K_s > S_0.
        if (side == "put" and not (s0 > ks)) or (side == "call" and not (ks > s0)):
            return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_candidate_geometry"}

        tau_ms = exp_ms - read_ms
        tau_years = tau_ms / (365.0 * 86_400_000.0)
        em_dvol_usd = s0 * (dvol_pct / 100.0) * math.sqrt(tau_years)
        if not (math.isfinite(em_dvol_usd) and em_dvol_usd > 0.0):
            return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_candidate_geometry"}
        d_nominal = abs(s0 - ks) / em_dvol_usd
        d_eff = d_nominal / eff_vol_denom
        if not (math.isfinite(d_nominal) and math.isfinite(d_eff)):
            return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_candidate_geometry"}
        raw_d_effs.append(d_eff)
        sides_diag[side] = {
            "index_usd": round(s0, 4),
            "short_strike_usd": round(ks, 4),
            "tau_hours": round(tau_ms / 3_600_000.0, 4),
            "em_dvol_usd": round(em_dvol_usd, 4),
            "d_nominal": round(d_nominal, 6),
            "d_eff": round(d_eff, 6),
        }

    if not raw_d_effs:
        return {**base, "status": "data_blocked", "reason": "barrier_gate_invalid_candidate_geometry"}
    d_eff_table = max(raw_d_effs)
    out = {
        "schema": "table_barrier_gate@1.0.0",
        "threshold": float(threshold),
        "d_eff_table": round(d_eff_table, 6),
        "eff_vol_denom": round(eff_vol_denom, 6),
        "dvol_pct": round(dvol_pct, 4),
        "rv_4h_dvol_ratio": round(rv_ratio, 6),
        "sides": sides_diag,
    }
    if d_eff_table + _BARRIER_GATE_TOL < float(threshold):
        return {**out, "status": "blocked_barrier_collapse", "reason": "HAND_NOT_DEALT_BARRIER_COLLAPSE"}
    return {**out, "status": "ok", "reason": None}


def _read_vol_regime_latch(root_path: Path, dossier_id: str, hand_id: str, slot_ms: int) -> dict[str, Any] | None:
    p = _vol_regime_latch_path(root_path, dossier_id, hand_id)
    if not p.is_file():
        return None
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    if (
        isinstance(doc, dict)
        and doc.get("status") == "HAND_NOT_DEALT_VOL_REGIME"
        and doc.get("dossier_id") == dossier_id
        and doc.get("hand_id") == hand_id
        and int(doc.get("slot_ms") or -1) == int(slot_ms)
    ):
        return doc
    return None


def _write_vol_regime_latch(
    root_path: Path,
    dossier_id: str,
    hand_id: str,
    slot_ms: int,
    gate: Mapping[str, Any],
    *,
    now_ms: int,
) -> dict[str, Any]:
    p = _vol_regime_latch_path(root_path, dossier_id, hand_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    receipt = {
        "schema": "vol_regime_skip_receipt@1.0.0",
        "status": "HAND_NOT_DEALT_VOL_REGIME",
        "dossier_id": dossier_id,
        "hand_id": hand_id,
        "slot_ms": int(slot_ms),
        "recorded_at_ms": int(now_ms),
        "threshold": gate.get("threshold", VOL_REGIME_RATIO_THRESHOLD),
        "rv_4h_pct": gate.get("rv_4h_pct"),
        "dvol_pct": gate.get("dvol_pct"),
        "rv_4h_dvol_ratio": gate.get("rv_4h_dvol_ratio"),
        "rv_4h_window": gate.get("rv_4h_window"),
        "dvol_ts_ms": gate.get("dvol_ts_ms"),
        "dvol_source": gate.get("dvol_source"),
    }
    seal.atomic_write_bytes(p, (json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return receipt


def _fallback_dvol_from_snapshots(snapshots_jsonl: Path | str | None, slot_ms: int) -> tuple[float | None, int | None]:
    if not snapshots_jsonl:
        return None, None
    sp = Path(snapshots_jsonl)
    if not sp.is_file():
        return None, None
    try:
        from tools import astra_underwriting_fact_context_v20 as _fc
    except ImportError:
        import astra_underwriting_fact_context_v20 as _fc  # type: ignore
    try:
        fact = _fc.latest_from_jsonl(sp, int(slot_ms))
        if not isinstance(fact, Mapping):
            return None, None
        gex = ((fact.get("space_context") or {}).get("gex_info") or {}) if isinstance(fact.get("space_context"), Mapping) else {}
        dv = gex.get("dvol")
        ts = fact.get("asof_ms") or fact.get("ts_ms")
        if dv is not None and not isinstance(dv, bool) and ts is not None:
            return float(dv), int(ts)
    except Exception:
        return None, None
    return None, None


def _collect_scheduled_market_cases(
    *,
    slot_ms: int,
    expiry_ms: int,
    now_ms: int,
    archive_root: Path | None,
    plan_doc: Mapping[str, Any] | None = None,
    clock: Callable[[], int] | None = None,
    diagnostics: dict[str, Any] | None = None,
    public_client: Any = None,
    snapshots_jsonl: Path | str | None = None,
    current_map_path: Path | str | None = None,
    deribit_base_url: str | None = None,
    cooldown_path: str | None = None,
    live_capture: bool = True,
    live_capture_fn: Callable[..., Mapping[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Gather & qualify foreground put/call (or proven single-side) cases directly from objective sources."""
    cases_by_side: dict[str, dict[str, Any]] = {}
    archive_sides: set[str] = set()
    exp_target = market_snap.resolve_expected_short_delta_target(plan_doc)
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
                        # so stale or wrong-expiry archive files never shadow fresh foreground captures.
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
                    archive_sides.add(side)

    client = (
        public_client
        if public_client is not None
        else (
            _get_deribit_public_client()
            if (deribit_base_url is None and cooldown_path is None)
            else _get_deribit_public_client(deribit_base_url=deribit_base_url, cooldown_path=cooldown_path)
        )
    )
    direct_ran = False
    direct_result: Mapping[str, Any] | None = None
    direct_sides: set[str] = set()

    def _run_direct_capture() -> Mapping[str, Any] | None:
        nonlocal direct_ran, direct_result
        if direct_ran:
            return direct_result
        direct_ran = True
        cap_fn = live_capture_fn or market_snap.capture_foreground_deal_cases
        try:
            res = cap_fn(
                target_expiry_ms=expiry_ms,
                slot_ms=slot_ms,
                now_ms=now_ms,
                plan_doc=plan_doc,
                public_client=client,
                deribit_base_url=deribit_base_url,
                cooldown_path=cooldown_path,
                snapshots_jsonl=snapshots_jsonl,
                current_map_path=current_map_path,
                clock=clock,
            )
            direct_result = res if isinstance(res, Mapping) else None
            if diagnostics is not None and isinstance(direct_result, Mapping):
                sub_diag = direct_result.get("diagnostics")
                if isinstance(sub_diag, Mapping) and sub_diag:
                    diagnostics["direct_capture"] = dict(sub_diag)
            return direct_result
        except Exception as exc:
            if diagnostics is not None:
                diagnostics["direct_capture_error"] = f"{type(exc).__name__}:{exc}"
            direct_result = None
            return None

    def _case_matches_regime(case_doc: Any) -> bool:
        if not isinstance(case_doc, dict):
            return False
        try:
            l1 = seal.extract_case_entry(case_doc, "L1.contract").get("values") or {}
            if l1.get("expiry_ms") != expiry_ms:
                return False
            l2_sel = seal.extract_case_entry(case_doc, "L2.selection").get("values") or {}
            raw_dt = l2_sel.get("short_delta_target_abs")
            if raw_dt is None or isinstance(raw_dt, bool) or not isinstance(raw_dt, (int, float)) or not math.isfinite(float(raw_dt)):
                return False
            return abs(float(raw_dt) - exp_target) <= 1e-6
        except Exception:
            return False

    absent_sides: dict[str, dict[str, Any]] = {}
    if live_capture and len(cases_by_side) < 2:
        cap = _run_direct_capture()
        if isinstance(cap, Mapping):
            cap_cases = cap.get("cases_by_side") if isinstance(cap.get("cases_by_side"), Mapping) else {}
            for side in ("put", "call"):
                if side not in cases_by_side and _case_matches_regime(cap_cases.get(side)):
                    cases_by_side[side] = dict(cap_cases[side])
                    direct_sides.add(side)
            if len(cases_by_side) < 2:
                cap_abs = cap.get("absent_sides") if isinstance(cap.get("absent_sides"), Mapping) else {}
                for abs_side, proof in cap_abs.items():
                    if abs_side not in cases_by_side and isinstance(proof, Mapping):
                        absent_sides[abs_side] = dict(proof)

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
    if not qual.get("ready") and archive_sides and live_capture:
        # Recover mixed archive+live skew or stale archive pair via fresh direct objective capture.
        cap = _run_direct_capture()
        if isinstance(cap, Mapping):
            cap_cases = cap.get("cases_by_side") if isinstance(cap.get("cases_by_side"), Mapping) else {}
            fresh_pair = dict(cases_by_side)
            replaced = False
            retry_direct_sides: set[str] = set()
            for s in ("put", "call"):
                c_doc = cap_cases.get(s)
                if _case_matches_regime(c_doc):
                    fresh_pair[s] = dict(c_doc)
                    retry_direct_sides.add(s)
                    replaced = True
            if replaced:
                retry_absent: dict[str, Any] = {}
                if len(fresh_pair) < 2:
                    cap_abs = cap.get("absent_sides") if isinstance(cap.get("absent_sides"), Mapping) else {}
                    retry_absent = {
                        str(s_k): dict(p_v)
                        for s_k, p_v in cap_abs.items()
                        if s_k not in fresh_pair and isinstance(p_v, Mapping)
                    }
                eval_now_ms = max(eval_now_ms, int(clock())) if clock is not None else eval_now_ms
                qual_retry = market_snap.qualify_foreground_deal_pair(
                    fresh_pair,
                    absent_sides=retry_absent or None,
                    target_expiry_ms=expiry_ms,
                    slot_ms=slot_ms,
                    now_ms=eval_now_ms,
                    allow_single_side=bool(retry_absent),
                    plan=plan_doc,
                )
                if qual_retry.get("ready"):
                    qual = qual_retry
                    absent_sides = retry_absent
                    direct_sides = retry_direct_sides

    if not qual.get("ready"):
        if diagnostics is not None:
            diagnostics["qualification_failed"] = list(qual.get("reason_codes") or [])
        return None

    cases_list = [qual["cases"][s] for s in ("put", "call") if s in qual["cases"]]
    reads: list[int] = []
    for case in cases_list:
        built_ts = (case.get("build") or {}).get("built_at_ms")
        if type(built_ts) is not int or built_ts <= 0:
            if diagnostics is not None:
                diagnostics["case_clock_error"] = f"missing_built_at_ms:{case.get('case_id')}"
            return None
        reads.append(built_ts)
    min_read = min(reads)
    max_read = max(reads)
    expected_legs: dict[str, tuple[str, float]] = {}
    for case in cases_list:
        l1_vals = seal.extract_case_entry(case, "L1.contract").get("values") or {}
        c_side = str(l1_vals.get("side") or "").lower()
        for leg_name, strike_key in (("short_instrument", "short_strike_usd"), ("long_instrument", "long_strike_usd")):
            iname = str(l1_vals.get(leg_name) or "")
            raw_k = l1_vals.get(strike_key)
            if not iname or c_side not in {"put", "call"} or isinstance(raw_k, bool) or not isinstance(raw_k, (int, float)) or not math.isfinite(float(raw_k)) or float(raw_k) <= 0:
                if diagnostics is not None:
                    diagnostics["instruments_error"] = f"invalid_contract_leg:{leg_name}"
                return None
            expected_legs[iname] = (c_side, float(raw_k))
    wanted = set(expected_legs)
    try:
        raw_instruments = client.get_instruments(currency="BTC", kind="option", expired=False)
        matching_rows = [r for r in raw_instruments if isinstance(r, Mapping) and r.get("instrument_name") in wanted]
        by_iname_bytes: dict[str, dict[bytes, dict[str, Any]]] = {}
        for r in matching_rows:
            iname = str(r["instrument_name"])
            by_iname_bytes.setdefault(iname, {})[seal.encode(dict(r))] = dict(r)
        conflicting_names = sorted(k for k, v in by_iname_bytes.items() if len(v) > 1)
        if conflicting_names:
            if diagnostics is not None:
                diagnostics["instruments_error"] = f"conflicting_instrument_rows:{conflicting_names}"
            return None
        instrument_proof = [next(iter(v.values())) for v in by_iname_bytes.values()]
        verified_names: set[str] = set()
        for r in instrument_proof:
            iname = str(r["instrument_name"])
            exp_side, exp_strike = expected_legs[iname]
            exp_ts = r.get("expiration_timestamp")
            r_strike = r.get("strike")
            r_kind = r.get("kind")
            r_base = r.get("base_currency")
            if (
                type(exp_ts) is int
                and exp_ts == expiry_ms
                and r.get("settlement_currency") == "BTC"
                and r.get("is_active") is True
                and str(r.get("option_type") or "").lower() == exp_side
                and not isinstance(r_strike, bool)
                and isinstance(r_strike, (int, float))
                and math.isfinite(float(r_strike))
                and abs(float(r_strike) - exp_strike) <= 1e-6
                and (r_kind is None or r_kind == "option")
                and (r_base is None or r_base == "BTC")
            ):
                verified_names.add(iname)
        if not wanted or verified_names != wanted:
            if diagnostics is not None:
                diagnostics["instruments_error"] = f"unverified_legs:{sorted(wanted - verified_names)}"
            return None
    except Exception as exc:
        if diagnostics is not None:
            diagnostics["instruments_error"] = f"{type(exc).__name__}:{exc}"
        return None

    try:
        raw_points = client.get_index_chart_data(index_name="btc_usd", range_name="2d")
        received_at_ms = max(eval_now_ms, int(clock())) if clock is not None else max(eval_now_ms, int(time.time() * 1000))
        if received_at_ms < max_read:
            received_at_ms = max_read
        pts_by_ts: dict[int, float] = {}
        for row in raw_points or ():
            if not isinstance(row, (list, tuple)) or len(row) != 2:
                continue
            t_raw, p_raw = row[0], row[1]
            if isinstance(t_raw, bool) or isinstance(p_raw, bool):
                continue
            if isinstance(t_raw, int):
                t_val = t_raw
            elif isinstance(t_raw, float) and math.isfinite(t_raw) and t_raw.is_integer():
                t_val = int(t_raw)
            else:
                continue
            try:
                p_val = float(p_raw)
            except (TypeError, ValueError):
                continue
            if t_val <= 0 or not math.isfinite(p_val) or p_val <= 0 or t_val > max_read:
                continue
            prev_p = pts_by_ts.get(t_val)
            if prev_p is not None and prev_p != p_val:
                if diagnostics is not None:
                    diagnostics["index_path_error"] = f"conflicting_duplicate_timestamp:{t_val}"
                return None
            pts_by_ts[t_val] = p_val
        points = [[t, p] for t, p in sorted(pts_by_ts.items())]
        if not points:
            if diagnostics is not None:
                diagnostics["index_path_error"] = "empty_index_points"
            return None
    except Exception as exc:
        if diagnostics is not None:
            diagnostics["index_path_error"] = f"{type(exc).__name__}:{exc}"
        return None

    for case, tick in zip(cases_list, reads):
        l1_c = seal.extract_case_entry(case, "L1.contract").get("values") or {}
        side_str = str(l1_c.get("side") or "")
        cut = [p for p in points if p[0] <= tick]
        if not cut or (tick - cut[-1][0]) > levels.PATH_EDGE_MS:
            if diagnostics is not None:
                diagnostics["index_path_error"] = f"{side_str}:edge_uncovered"
            return None
        eligible_cut = [p for p in points if p[0] <= tick - 60_000]
        if not eligible_cut or (tick - eligible_cut[-1][0]) > levels.PATH_EDGE_MS:
            if diagnostics is not None:
                diagnostics["index_path_error"] = f"{side_str}:no_eligible_point_before_boundary"
            return None

    aux_errors: list[str] = []
    history = expiry_structure.load_structure_history(
        archive_root,
        expiry_ms,
        max_read,
        cases=cases_list,
        errors=aux_errors,
    )
    resolved_band = ard.resolve_band_snapshot(archive_root, min_read, errors=aux_errors)
    expiry_day = dt.datetime.fromtimestamp(expiry_ms / 1000.0, tz=dt.timezone.utc).date().isoformat()
    existing_levels = _load_expiry_jsonl(archive_root, "levels", expiry_day, aux_errors)
    existing_flow = _load_expiry_jsonl(archive_root, "flow", expiry_day, aux_errors)
    if diagnostics is not None:
        if aux_errors:
            diagnostics["archive_aux_errors"] = aux_errors
        if resolved_band is None:
            diagnostics["band_snapshot_status"] = "absent_or_ineligible"

    candidate_round = str((plan_doc or {}).get("candidate_round") or "r16")
    cards_list: list[dict[str, Any]] = []
    for case, tick in zip(cases_list, reads):
        l1_c = seal.extract_case_entry(case, "L1.contract").get("values") or {}
        side_str = str(l1_c.get("side") or "")
        native = [
            r
            for r in existing_levels
            if r.get("schema") == levels.CARD_SCHEMA
            and r.get("round") == candidate_round
            and r.get("case_id") == case["case_id"]
            and r.get("backfilled") is False
            and r.get("side") == side_str
            and r.get("expiry_ms") == expiry_ms
            and r.get("read_at_ms") == tick
        ]
        if len(native) > 1:
            dedup_cards: dict[bytes, dict[str, Any]] = {seal.encode(r): r for r in native}
            native = list(dedup_cards.values())
            if len(native) > 1:
                if diagnostics is not None:
                    diagnostics["level_card_conflict"] = side_str
                return None
        if len(native) == 1:
            card = native[0]
        else:
            eligible_cut = [p for p in points if p[0] <= tick - 60_000]
            snaps = [
                r
                for r in history
                if r.get("schema") == expiry_structure.SNAPSHOT_SCHEMA
                and type(r.get("at_ms")) is int
                and type(r.get("available_at_ms")) is int
                and 0 < r["at_ms"] <= r["available_at_ms"] <= tick
                and r.get("compat_backfill_applied") is not True
                and isinstance(r.get("strikes"), list)
                and r["strikes"]
            ]
            best_snap = max(snaps, key=lambda r: (r["at_ms"], r["available_at_ms"])) if snaps else None
            strikes = (
                [
                    g["k"]
                    for g in (best_snap.get("strikes") or [])
                    if isinstance(g, Mapping)
                    and not isinstance(g.get("k"), bool)
                    and isinstance(g.get("k"), (int, float))
                    and math.isfinite(float(g["k"]))
                ]
                if best_snap is not None
                else []
            )
            side_flow = sorted(
                (
                    r
                    for r in existing_flow
                    if r.get("schema") == expiry_structure.FLOW_SCHEMA
                    and (r.get("expiry_ms") is None or r.get("expiry_ms") == expiry_ms)
                    and type(r.get("from_ms")) is int
                    and type(r.get("to_ms")) is int
                    and 0 < r["from_ms"] <= r["to_ms"] <= tick
                    and (
                        r.get("available_at_ms") is None
                        or (type(r.get("available_at_ms")) is int and r["to_ms"] <= r["available_at_ms"] <= tick)
                    )
                ),
                key=lambda r: (r["from_ms"], r["to_ms"]),
            )
            walls = seal.extract_case_entry(case, "L3.expiry_walls").get("values") or {}
            gap = "targeted_backfill_card_from_native_case" if side_str in direct_sides else "scheduled_card_from_native_case"
            card = levels.build_card(
                expiry_ms=expiry_ms,
                rnd=candidate_round,
                side=side_str,
                read_at_ms=tick,
                walls=walls,
                points=eligible_cut,
                case=case,
                contract=l1_c,
                strikes=strikes or None,
                snapshots=snaps,
                flow_rows=side_flow,
                extra_gaps=[gap],
                timestamp_semantics="unverified_minute_label",
            )
            idx_val = card.get("index_usd")
            if not isinstance(idx_val, (int, float)) or isinstance(idx_val, bool) or not math.isfinite(float(idx_val)) or float(idx_val) <= 0:
                if diagnostics is not None:
                    diagnostics["index_path_error"] = f"{side_str}:invalid_card_index"
                return None
        seal.extract_source_contract({"cases": [case], "cards": [card]}, side_str)
        cards_list.append(card)

    index_path_doc = {
        "schema": "index_path@0.1",
        "index_name": "btc_usd",
        "expiry_ms": expiry_ms,
        "fetched_at_ms": received_at_ms,
        "timestamp_semantics": "unverified_minute_label",
        "points": points,
    }
    source_label = "direct objective capture + Deribit public read" if direct_ran else "native research archive + Deribit public read"
    out_doc: dict[str, Any] = {
        "cases": cases_list,
        "cards": cards_list,
        "index_path": index_path_doc,
        "history": history,
        "instruments": instrument_proof,
        "received_at_ms": received_at_ms,
        "source": source_label,
        "readiness_status": qual["readiness_status"],
    }
    if resolved_band is not None:
        out_doc["band_snapshot"] = resolved_band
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
                req_meta = req_doc.get("metadata") if isinstance(req_doc.get("metadata"), Mapping) else {}
                digest_mismatch: str | None = None
                if "user_sha256" in req_doc and req_doc.get("user_sha256") != meta["input_sha256"]:
                    digest_mismatch = "saved_request_user_sha256_mismatch"
                elif "source_sha256" in req_meta and req_meta.get("source_sha256") != meta["source_sha256"]:
                    digest_mismatch = "saved_request_source_sha256_mismatch"
                elif "messages_sha256" in req_doc and (
                    not isinstance(req_doc.get("messages"), list)
                    or req_doc.get("messages_sha256") != transport.digest(req_doc["messages"])
                ):
                    digest_mismatch = "saved_request_messages_sha256_mismatch"
                elif "system_sha256" in req_doc and (
                    not isinstance(req_doc.get("messages"), list)
                    or not req_doc["messages"]
                    or not isinstance(req_doc["messages"][0], Mapping)
                    or req_doc.get("system_sha256") != seal.sha(str(req_doc["messages"][0].get("content") or "").encode("utf-8"))
                ):
                    digest_mismatch = "saved_request_system_sha256_mismatch"
                elif "body_sha256" in req_doc and req_doc.get("body_sha256") != transport.digest(instruction.request_body(req_doc)):
                    digest_mismatch = "saved_request_body_sha256_mismatch"
                elif "provider_body_sha256" in req_doc and req_doc.get("provider_body_sha256") != req_doc.get("body_sha256"):
                    digest_mismatch = "saved_request_provider_body_sha256_mismatch"
                elif (
                    "provider_body_sha256" in req_doc or "request_body_sha256" in reply_doc
                ) and (
                    not isinstance(reply_doc.get("request_body_sha256"), str)
                    or reply_doc.get("request_body_sha256") != req_doc.get("body_sha256")
                ):
                    digest_mismatch = "saved_reply_request_body_sha256_mismatch"
                if digest_mismatch is not None:
                    return {
                        "status": "DELIVERY_UNKNOWN_FENCED",
                        "hand_id": hand_dir.name,
                        "attempt_id": call_dir.name,
                        "reason": digest_mismatch,
                    }
                return _reduce_and_seal_saved_reply(
                    hand_dir,
                    attempt_id=call_dir.name,
                    model=str(reply_doc.get("model") or req_doc.get("model") or ""),
                    configuration_id=_compute_configuration_id(
                        req_doc,
                        meta,
                        str(prompt_spec.get("prompt_version") or "v22"),
                        req_doc.get("model"),
                    ),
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

    raw_input_bytes = input_path.read_bytes()
    user_sha = seal.sha(raw_input_bytes)
    if user_sha != meta["input_sha256"]:
        raise ValueError("input.md digest mismatches frozen identity.json input_sha256")
    raw_input = raw_input_bytes.decode("utf-8")

    api_calls_dir.mkdir(parents=True, exist_ok=True)
    # 5. Single live provider request via unified transport
    existing_calls = [p for p in api_calls_dir.iterdir() if p.is_dir() and not p.name.startswith(".")]
    attempt_id = f"att_{len(existing_calls) + 1:03d}_{now_ms}"
    call_dir = api_calls_dir / attempt_id
    call_dir.mkdir(parents=True, exist_ok=True)

    sys_prompt = str(prompt_spec.get("system_prompt") or "")
    prompt_ver = str(prompt_spec.get("prompt_version") or "v22")
    endpoint = instruction.responses_endpoint(str(llm_config["endpoint"]))
    sys_sha = seal.sha(sys_prompt.encode("utf-8"))
    messages = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": raw_input},
    ]
    req_metadata: dict[str, Any] = {
        "initial_context": {
            "dossier_id": hand_dir.parent.parent.name,
            "hand_id": hand_dir.name,
            "attempt_id": attempt_id,
        },
        "contract_pair": contract_pair,
        "prompt_version": prompt_ver,
        "include_cognitive_notes": bool(include_cognitive_notes),
        "source_sha256": meta.get("source_sha256"),
        "cognitive_plugin": meta.get("cognitive_plugin"),
        "cognitive_version": meta.get("cognitive_version"),
    }
    if meta.get("render_version"):
        req_metadata["render_version"] = meta["render_version"]
    if meta.get("cognitive_spec_version"):
        req_metadata["cognitive_spec_version"] = meta["cognitive_spec_version"]
    if meta.get("short_delta_target_abs") is not None:
        req_metadata["short_delta_target_abs"] = meta["short_delta_target_abs"]
    request_payload = {
        "verdict_seal": seal.VERDICT_SEAL,
        "verdict_interface": instruction.INTERFACE,
        "stage": "initial",
        "fidelity": "EXACT",
        "requested_at_ms": int(now_ms),
        "packet_hash": meta["input_sha256"],
        "prompt_version": prompt_ver,
        "system_sha256": sys_sha,
        "user_sha256": user_sha,
        "messages_sha256": transport.digest(messages),
        "model": str(llm_config["model"]),
        "endpoint": endpoint,
        "parameters": {
            "reasoning_effort": str(llm_config.get("reasoning_effort", "high")),
            "max_tokens": int(llm_config.get("max_tokens", 32_768)),
        },
        "messages": messages,
        "metadata": req_metadata,
    }
    wire_body = instruction.request_body(request_payload)
    body_sha = transport.digest(wire_body)
    request_payload["body_sha256"] = body_sha
    request_payload["provider_body_sha256"] = body_sha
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

    sent_sha = reply.get("request_body_sha256")
    if not isinstance(sent_sha, str) or sent_sha != body_sha:
        _atomic_write_bytes(
            call_dir / "dispatch.json",
            seal.encode(
                {
                    "delivery_state": "DELIVERY_UNKNOWN",
                    "error": f"wire_body_sha256_mismatch:{sent_sha}!={body_sha}"[:240],
                    "error_code": "WIRE_BODY_DIGEST_MISMATCH",
                    "recorded_at_ms": int((clock or (lambda: time.time_ns() // 1_000_000))()),
                }
            ),
        )
        return {
            "status": "DELIVERY_UNKNOWN",
            "hand_id": hand_dir.name,
            "attempt_id": attempt_id,
            "delivery_state": "DELIVERY_UNKNOWN",
            "error": "wire_body_sha256_mismatch",
        }

    # Save raw reply atomically BEFORE reducing/sealing so crash here never re-POSTs
    _atomic_write_bytes(call_dir / "reply.json", seal.encode(reply))
    rec_now = int((clock or (lambda: time.time_ns() // 1_000_000))())
    return _reduce_and_seal_saved_reply(
        hand_dir,
        attempt_id=attempt_id,
        model=str(reply.get("model") or request_payload["model"]),
        configuration_id=_compute_configuration_id(request_payload, meta, prompt_ver, request_payload["model"]),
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
    cognitive_spec_version: str | None = None,
    lock_timeout_s: float = 0.0,
) -> dict[str, Any]:
    """Freeze evidence via any CognitivePlugin and advance directly to sealed decision.json under one per-hand lock."""
    now_ms = int((clock or (lambda: time.time_ns() // 1_000_000))())
    hand_dir = dossier_root / "dossiers" / dossier_id / "hands" / hand_id
    ctx: dict[str, Any] = {"dossier_id": dossier_id, "hand_id": hand_id, "expiry_ms": expiry_ms, "now_ms": now_ms}
    if prompt_file:
        ctx["prompt_file"] = str(prompt_file)
    pv_fn = getattr(plugin, "prompt_version", None)
    prompt_ver = str(pv_fn(ctx) if callable(pv_fn) else getattr(plugin, "version", "v2.2"))
    prompt_spec = {
        "prompt_version": prompt_ver,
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
                cognitive_spec_version=cognitive_spec_version,
                clock=clock,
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
    parser.add_argument(
        "--archive",
        default=os.environ.get("ASTRA_RESEARCH_ARCHIVE_ROOT")
        or os.environ.get("ASTRA_RESEARCH_ARCHIVE")
        or "/var/lib/xxproject/research_archive",
    )
    parser.add_argument(
        "--snapshots-jsonl",
        default=os.environ.get("ASTRA_WORKBENCH_SNAPSHOTS_JSONL") or "/var/lib/xxproject/signal_native/logs/snapshots.jsonl",
    )
    parser.add_argument(
        "--current-map-path",
        default=os.environ.get("ASTRA_MAP_PRODUCER_CURRENT_PATH") or "/opt/astra-map-data/state/current_map.json",
    )
    parser.add_argument("--deribit-base-url", default=None)
    parser.add_argument("--cooldown-file", default=os.environ.get("ASTRA_DERIBIT_COOLDOWN_FILE"))
    parser.add_argument("--no-live-capture", action="store_true")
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
    cognitive_spec_version: str | None = None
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
        raw_cv = spec.get("version")
        if isinstance(raw_cv, str) and raw_cv.strip():
            cognitive_spec_version = raw_cv.strip()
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
        pv_fn = getattr(plugin, "prompt_version", None)
        return {
            "prompt_version": str(pv_fn(ctx) if callable(pv_fn) else getattr(plugin, "version", "v2.2")),
            "system_prompt": str(plugin.system_prompt(ctx)),
        }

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
                    cognitive_spec_version=cognitive_spec_version,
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
            latched = _read_vol_regime_latch(root_path, did, hid, slot_ms)
            if latched is not None:
                results.append(
                    {
                        "status": "HAND_NOT_DEALT_VOL_REGIME",
                        "hand_id": hid,
                        "dossier_id": did,
                        "slot_ms": slot_ms,
                        "latched": True,
                        "vol_regime_gate": latched,
                    }
                )
                continue

            latched_barrier = _read_barrier_skip_latch(root_path, did, hid, slot_ms)
            if latched_barrier is not None:
                results.append(
                    {
                        "status": "HAND_NOT_DEALT_BARRIER_COLLAPSE",
                        "hand_id": hid,
                        "dossier_id": did,
                        "slot_ms": slot_ms,
                        "latched": True,
                        "barrier_gate": latched_barrier,
                    }
                )
                continue

            gate_client = (
                _get_deribit_public_client()
                if (args.deribit_base_url is None and args.cooldown_file is None)
                else _get_deribit_public_client(
                    deribit_base_url=args.deribit_base_url,
                    cooldown_path=args.cooldown_file,
                )
            )
            fb_dvol, fb_dvol_ts = _fallback_dvol_from_snapshots(args.snapshots_jsonl, slot_ms)
            vol_gate = market_snap.capture_vol_regime_gate(
                gate_client,
                slot_ms=slot_ms,
                now_ms=now_ms,
                threshold=VOL_REGIME_RATIO_THRESHOLD,
                fallback_dvol_pct=fb_dvol,
                fallback_dvol_ts_ms=fb_dvol_ts,
            )
            if vol_gate.get("status") == "blocked_vol_regime":
                receipt = _write_vol_regime_latch(
                    root_path, did, hid, slot_ms, vol_gate, now_ms=now_ms
                )
                results.append(
                    {
                        "status": "HAND_NOT_DEALT_VOL_REGIME",
                        "hand_id": hid,
                        "dossier_id": did,
                        "slot_ms": slot_ms,
                        "latched": False,
                        "vol_regime_gate": receipt,
                    }
                )
                continue
            if vol_gate.get("status") != "ok":
                results.append(
                    {
                        "status": "DATA_BLOCKED",
                        "hand_id": hid,
                        "dossier_id": did,
                        "slot_ms": slot_ms,
                        "reason": vol_gate.get("reason") or "vol_regime_evidence_unavailable",
                        "vol_regime_gate": vol_gate,
                    }
                )
                continue

            mkt_diag: dict[str, Any] = {}
            src_doc = _collect_scheduled_market_cases(
                slot_ms=slot_ms,
                expiry_ms=expiry_ms,
                now_ms=now_ms,
                archive_root=archive_root,
                plan_doc=plan_doc,
                clock=lambda: int(time.time() * 1000),
                diagnostics=mkt_diag,
                public_client=gate_client,
                snapshots_jsonl=args.snapshots_jsonl,
                current_map_path=args.current_map_path,
                deribit_base_url=args.deribit_base_url,
                cooldown_path=args.cooldown_file,
                live_capture=(not args.no_live_capture),
            )
            if src_doc is None:
                entry: dict[str, Any] = {"status": "SCHEDULE_MARKET_NOT_READY", "hand_id": hid, "dossier_id": did}
                if mkt_diag:
                    entry["diagnostics"] = mkt_diag
                results.append(entry)
                continue
            barrier_gate = evaluate_table_effective_barrier_gate(
                src_doc,
                vol_gate,
                threshold=DEFAULT_TABLE_EFFECTIVE_BARRIER_MIN,
            )
            if barrier_gate.get("status") == "blocked_barrier_collapse":
                b_receipt = _write_barrier_skip_latch(
                    root_path, did, hid, slot_ms, barrier_gate, now_ms=now_ms
                )
                results.append(
                    {
                        "status": "HAND_NOT_DEALT_BARRIER_COLLAPSE",
                        "hand_id": hid,
                        "dossier_id": did,
                        "slot_ms": slot_ms,
                        "latched": False,
                        "barrier_gate": b_receipt,
                    }
                )
                continue
            if barrier_gate.get("status") != "ok":
                results.append(
                    {
                        "status": "DATA_BLOCKED",
                        "hand_id": hid,
                        "dossier_id": did,
                        "slot_ms": slot_ms,
                        "reason": barrier_gate.get("reason") or "barrier_gate_data_blocked",
                        "barrier_gate": barrier_gate,
                    }
                )
                continue

            src_doc["vol_regime_gate"] = vol_gate
            src_doc["barrier_gate"] = barrier_gate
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
                    cognitive_spec_version=cognitive_spec_version,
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

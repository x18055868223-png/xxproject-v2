"""Cryptographic verification and direct admission reader for sealed hand verdicts.

Single authoritative verification path for `financial-verdict-frozen@1` artifacts
under `hands/<hand_id>/`. Pure standard library so the live execution closure never
imports workbench, shadow-tracking, research-archive, or LLM review modules.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any


VERDICT_SEAL = "financial-verdict-frozen@1"
VERDICT_INTERFACE = "financial-instruction@2"
DECISION_FIELDS = (
    "attempt_id",
    "raw_sha256",
    "parser",
    "judgment",
    "configuration_id",
    "decided_at_ms",
    "recorded_at_ms",
    "channel",
    "model",
)
CONTRACT_FIELDS = (
    "venue",
    "underlying",
    "settlement_currency",
    "quantity_btc",
    "side",
    "short_instrument",
    "long_instrument",
    "short_strike_usd",
    "long_strike_usd",
    "expiry_ms",
)
VALID_M1_INVALIDATIONS = frozenset({"new_entry", "entry_not_returned"})
HAND_LOCK_FILENAME = ".writer.lock"

_SEAL_CACHE_LOCK = threading.Lock()
_SEAL_CACHE: dict[tuple[str, tuple[tuple[str, int, int], ...]], dict[str, Any]] = {}
_SEAL_CACHE_MAX = 64
_HELD_LOCK_STATE = threading.local()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha_matches(data: bytes, expected: Any) -> bool:
    """Compare raw SHA-256 first, falling back to LF-normalized bytes for CRLF checkouts."""
    if not isinstance(expected, str) or not expected:
        return False
    if sha(data) == expected:
        return True
    return b"\r\n" in data and sha(data.replace(b"\r\n", b"\n")) == expected


@contextmanager
def hand_exclusive_lock(
    target_dir: Path,
    *,
    timeout_s: float = 0.0,
    poll_interval_s: float = 0.025,
) -> Iterator[Path]:
    """Single cross-process & cross-thread exclusive advisory OS file lock (`.writer.lock`)."""
    lock_path = Path(target_dir) / HAND_LOCK_FILENAME
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    held: dict[str, int] | None = getattr(_HELD_LOCK_STATE, "depths", None)
    if held is None:
        held = {}
        _HELD_LOCK_STATE.depths = held
    key_str = str(lock_path.resolve())
    depth = held.get(key_str, 0)
    if depth > 0:
        held[key_str] = depth + 1
        try:
            yield lock_path
        finally:
            held[key_str] = depth
        return

    with lock_path.open("a+b") as lock_fh:
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        sleep_s = max(0.005, float(poll_interval_s))
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    lock_fh.seek(0)
                    msvcrt.locking(lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, PermissionError, OSError) as exc:
                if time.monotonic() >= deadline:
                    if isinstance(exc, BlockingIOError):
                        raise
                    raise BlockingIOError(f"hand lock busy: {lock_path}") from exc
                time.sleep(sleep_s)
        held[key_str] = 1
        try:
            yield lock_path
        finally:
            held.pop(key_str, None)
            try:
                if os.name == "nt":
                    import msvcrt

                    lock_fh.seek(0)
                    msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def encode(value: Any) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")


def key(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_@-]{1,90}", value):
        raise ValueError("invalid record key")
    return value


def identity(prefix: str, *values: Any) -> str:
    return f"{prefix}_{sha(encode(values))[:24]}"


def _read_json(path: Path) -> Any:
    return json.loads(path.read_bytes().decode("utf-8"))


def decision_projection(attempt: Mapping[str, Any]) -> dict[str, Any]:
    decision = {k: attempt[k] for k in DECISION_FIELDS}
    if "verdict_sha256" in attempt:
        decision["verdict_sha256"] = attempt["verdict_sha256"]
    decision["response"] = f"responses/{key(attempt['attempt_id'])}/response.raw"
    return decision


def verdict_digest(hand: Path, attempt: Mapping[str, Any], plan_bytes: bytes | None, *, lf_normalize: bool = False) -> str:
    evidence = hand / "evidence"
    exp_bytes = (hand / "expected.json").read_bytes()
    id_bytes = (evidence / "identity.json").read_bytes()
    p_bytes = plan_bytes
    if lf_normalize:
        exp_bytes = exp_bytes.replace(b"\r\n", b"\n")
        id_bytes = id_bytes.replace(b"\r\n", b"\n")
        p_bytes = p_bytes.replace(b"\r\n", b"\n") if p_bytes is not None else None
    return sha(
        encode(
            {
                "attempt": {k: v for k, v in attempt.items() if k != "verdict_sha256"},
                "expected_sha256": sha(exp_bytes),
                "evidence_sha256": sha(id_bytes),
                "condition_plan_sha256": sha(p_bytes) if p_bytes is not None else None,
            }
        )
    )


def verify_frozen_verdict(
    hand: Path,
    attempt: Mapping[str, Any],
    raw: bytes,
    *,
    expected_verdict_interface: str = VERDICT_INTERFACE,
) -> dict[str, Any] | None:
    """Verify the atomic attempt bundle and return its saved condition_plan (if Accept)."""
    expected = _read_json(hand / "expected.json")
    seal = attempt.get("parser")
    bundle = hand / "responses" / key(attempt["attempt_id"])
    req_path = bundle / "request.json"
    req_bytes = req_path.read_bytes() if req_path.is_file() else None
    request = json.loads(req_bytes.decode("utf-8")) if req_bytes is not None else {}
    if (
        (expected.get("plan") or {}).get("verdict_interface") != expected_verdict_interface
        and seal != VERDICT_SEAL
        and "verdict_sha256" not in attempt
        and "verdict_seal" not in expected
        and "verdict_seal" not in request
    ):
        return None
    if (
        seal != VERDICT_SEAL
        or attempt.get("hand_id") != hand.name
        or expected.get("hand_id") != hand.name
        or expected.get("dossier_id") != hand.parent.parent.name
        or expected.get("verdict_seal", VERDICT_SEAL) != VERDICT_SEAL
        or request.get("verdict_seal") != VERDICT_SEAL
        or attempt.get("verdict_interface") != (expected.get("plan") or {}).get("verdict_interface")
        or req_bytes is None
        or not sha_matches(raw, attempt.get("raw_sha256"))
    ):
        raise ValueError("frozen verdict identity mismatch")
    evidence = hand / "evidence"
    meta = _read_json(evidence / "identity.json")
    full_raw_path = bundle / "response.full.raw"
    if (
        not sha_matches(req_bytes, attempt.get("request_sha256"))
        or (
            "full_raw_sha256" in attempt
            and not sha_matches(full_raw_path.read_bytes(), attempt["full_raw_sha256"])
        )
        or not sha_matches((evidence / "input.md").read_bytes(), meta.get("input_sha256"))
        or not sha_matches((evidence / "source.json").read_bytes(), meta.get("source_sha256"))
    ):
        raise ValueError("frozen verdict evidence mismatch")
    path = bundle / "condition_plan.json"
    plan_bytes = path.read_bytes() if path.is_file() else None
    action = ((attempt.get("judgment") or {}) if isinstance(attempt.get("judgment"), Mapping) else {}).get("action")
    if (action == "Accept") != (plan_bytes is not None):
        raise ValueError("frozen verdict or condition plan integrity mismatch")
    expected_vsha = attempt.get("verdict_sha256")
    if verdict_digest(hand, attempt, plan_bytes) != expected_vsha:
        if verdict_digest(hand, attempt, plan_bytes, lf_normalize=True) != expected_vsha:
            raise ValueError("frozen verdict or condition plan integrity mismatch")
    return json.loads(plan_bytes.decode("utf-8")) if plan_bytes is not None else None


def extract_case_entry(case: Mapping[str, Any], ref: str) -> dict[str, Any]:
    """Mirror `astra_structural_board_v1.entry` without importing tracking/research modules."""
    address = (case.get("refs") or {}).get(ref)
    if not isinstance(address, Mapping):
        return {}
    try:
        row = case["layers"][address["layer"]][address["index"]]
    except (KeyError, IndexError, TypeError):
        return {}
    return dict(row) if isinstance(row, Mapping) and row.get("ref") == ref else {}


def _opt_decimal(val: Any) -> Decimal | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        d = Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


def extract_source_contract(source: Mapping[str, Any], side: str) -> tuple[dict[str, Any], Decimal | None]:
    """Extract bound contract fields and net credit reference from `evidence/source.json`."""
    if side not in {"put", "call"}:
        raise ValueError(f"invalid contract side: {side!r}")
    cases = source.get("cases")
    cards = source.get("cards")
    if not isinstance(cases, list) or not isinstance(cards, list) or len(cases) != len(cards):
        raise ValueError("evidence source.json missing paired cases/cards")

    matched: tuple[Mapping[str, Any], Mapping[str, Any]] | None = None
    for case, card in zip(cases, cards):
        if isinstance(card, Mapping) and str(card.get("side") or "").lower() == side:
            matched = (case, card)
            break
    if matched is None:
        raise ValueError(f"missing {side} contract in evidence source.json")

    case, card = matched
    c_row = extract_case_entry(case, "L1.contract")
    contract = c_row.get("values") if isinstance(c_row.get("values"), Mapping) else None
    if not isinstance(contract, Mapping):
        raise ValueError("missing L1.contract in evidence source.json")
    if (
        case.get("schema") != "case_file@0.1"
        or card.get("schema") != "level_card@0.1"
        or not case.get("case_id")
        or card.get("case_id") != case.get("case_id")
        or str(card.get("side") or "").lower() != side
        or str(contract.get("side") or "").lower() != side
        or card.get("expiry_ms") != contract.get("expiry_ms")
        or card.get("contract_key") != f"{contract.get('short_instrument')}|{contract.get('long_instrument')}"
    ):
        raise ValueError("evidence source contract/card identity mismatch")

    short_s = _opt_decimal(contract.get("short_strike_usd"))
    long_s = _opt_decimal(contract.get("long_strike_usd"))
    qty = _opt_decimal(contract.get("quantity_btc"))
    expiry_ms = contract.get("expiry_ms")
    if (
        short_s is None
        or long_s is None
        or qty is None
        or short_s <= 0
        or long_s <= 0
        or qty <= 0
        or type(expiry_ms) is not int
        or expiry_ms <= 0
        or (short_s <= long_s if side == "put" else short_s >= long_s)
        or contract.get("underlying") != "BTC"
        or contract.get("settlement_currency") != "BTC"
        or contract.get("venue") != "Deribit"
        or not contract.get("short_instrument")
        or not contract.get("long_instrument")
    ):
        raise ValueError("invalid responsibility contract geometry in evidence source.json")

    econ_vals = extract_case_entry(case, "L1.economics").get("values")
    c_ref: Decimal | None = None
    if isinstance(econ_vals, Mapping):
        c_ref = _opt_decimal(econ_vals.get("net_credit_after_entry_fee_btc"))
    return {k: contract[k] for k in CONTRACT_FIELDS if k in contract}, c_ref


def _stat_sig(paths: list[tuple[str, Path]]) -> tuple[tuple[str, int, int], ...]:
    sig: list[tuple[str, int, int]] = []
    for label, p in paths:
        try:
            st = p.stat()
            sig.append((label, int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            sig.append((label, -1, -1))
    return tuple(sig)


def verify_sealed_hand_decision(
    hand: Path,
    *,
    expected_dossier_id: str | None = None,
) -> dict[str, Any]:
    """Verify `decision.json` -> `attempt.json` -> `response.raw` -> `condition_plan.json` -> `evidence/`.

    Cached on `(resolved hand path, mtime_ns/size tuple)` for the sealed hand artifacts so repeated
    coordinator scans do zero redundant SHA-256 work while detecting any file mutation or tamper immediately.
    """
    dec_path = hand / "decision.json"
    dec_bytes = dec_path.read_bytes()
    dec = json.loads(dec_bytes.decode("utf-8"))
    if not isinstance(dec, dict):
        raise ValueError("decision.json must be a JSON object")
    attempt_id = key(str(dec.get("attempt_id") or ""))
    bundle = hand / "responses" / attempt_id
    sig_paths = [
        ("decision.json", dec_path),
        ("expected.json", hand / "expected.json"),
        ("identity.json", hand / "evidence" / "identity.json"),
        ("input.md", hand / "evidence" / "input.md"),
        ("source.json", hand / "evidence" / "source.json"),
        ("attempt.json", bundle / "attempt.json"),
        ("request.json", bundle / "request.json"),
        ("response.raw", bundle / "response.raw"),
        ("response.full.raw", bundle / "response.full.raw"),
        ("condition_plan.json", bundle / "condition_plan.json"),
    ]
    cache_key = (str(hand.resolve()), _stat_sig(sig_paths))
    with _SEAL_CACHE_LOCK:
        cached = _SEAL_CACHE.get(cache_key)
    if cached is not None:
        return deepcopy(cached)

    if expected_dossier_id and hand.parent.parent.name != expected_dossier_id:
        raise ValueError("hand dossier_id mismatch")
    if dec.get("parser") != VERDICT_SEAL or not isinstance(dec.get("verdict_sha256"), str):
        raise ValueError("decision.json is not sealed with financial-verdict-frozen@1")
    attempt = _read_json(bundle / "attempt.json")
    if not isinstance(attempt, dict) or attempt.get("status") != "VALID":
        raise ValueError("sealed attempt is missing or not VALID")
    if decision_projection(attempt) != dec:
        raise ValueError("decision.json projection differs from sealed attempt.json")
    raw = (bundle / "response.raw").read_bytes()
    if not sha_matches(raw, dec.get("raw_sha256")):
        raise ValueError("response.raw hash mismatch")

    cond_plan = verify_frozen_verdict(hand, attempt, raw)
    judgment = attempt.get("judgment") if isinstance(attempt.get("judgment"), Mapping) else {}
    action = str(judgment.get("action") or "")
    meta = _read_json(hand / "evidence" / "identity.json")
    source = _read_json(hand / "evidence" / "source.json")

    contract: dict[str, Any] = {}
    c_ref: Decimal | None = None
    cond_sha = ""
    if action == "Accept":
        if not isinstance(cond_plan, dict):
            raise ValueError("Accept decision missing condition_plan.json")
        invalidation = str(cond_plan.get("invalidation") or "")
        if invalidation not in VALID_M1_INVALIDATIONS:
            raise ValueError(f"unsupported condition_plan invalidation: {invalidation!r}")
        check_interval = cond_plan.get("check_interval_ms")
        if type(check_interval) is not int or check_interval < 60_000 or check_interval % 60_000 != 0:
            raise ValueError(f"invalid condition_plan check_interval_ms: {check_interval!r}")
        side = str(judgment.get("side") or "").lower()
        contract, c_ref = extract_source_contract(source, side)
        cond_sha = sha((bundle / "condition_plan.json").read_bytes())

    result = {
        "decision": dec,
        "attempt": attempt,
        "condition_plan": cond_plan,
        "condition_sha256": cond_sha,
        "decision_sha256": sha(dec_bytes),
        "input_sha256": str(meta.get("input_sha256") or ""),
        "raw_sha256": str(dec.get("raw_sha256") or ""),
        "contract": contract,
        "c_decision_ref_btc": c_ref,
        "hand_frozen_at_ms": meta.get("hand_frozen_at_ms"),
    }
    with _SEAL_CACHE_LOCK:
        if len(_SEAL_CACHE) >= _SEAL_CACHE_MAX:
            _SEAL_CACHE.clear()
        _SEAL_CACHE[cache_key] = deepcopy(result)
    return result


def verify_linked_condition_matches_sealed(cond: Mapping[str, Any], sealed: Mapping[str, Any]) -> None:
    """Verify legacy episode condition.json agrees bit-for-bit with sealed verdict & condition_plan."""
    plan = sealed.get("condition_plan") if isinstance(sealed.get("condition_plan"), Mapping) else {}
    contract = sealed.get("contract") if isinstance(sealed.get("contract"), Mapping) else {}
    cond_contract = cond.get("contract") if isinstance(cond.get("contract"), Mapping) else {}
    if not contract or any(cond_contract.get(k) != v for k, v in contract.items()):
        raise ValueError("frozen execution conditions differ from sealed responsibility at T0")
    if not plan:
        raise ValueError("frozen execution conditions differ from sealed responsibility at T0")
    clock = cond.get("check_clock") if isinstance(cond.get("check_clock"), Mapping) else {}
    if (
        cond.get("invalidation") != plan.get("invalidation")
        or clock.get("interval_ms") != plan.get("check_interval_ms")
        or cond.get("historical_facts") != plan.get("historical_facts")
        or cond.get("accepted_conditions") != plan.get("accepted_conditions")
        or cond.get("confirmation_excerpt") != plan.get("confirmation_excerpt")
        or bool(cond.get("require_outside_at_t0", True)) != bool(plan.get("require_outside_at_t0", True))
    ):
        raise ValueError("frozen execution conditions differ from sealed responsibility at T0")
    ard_mean = plan.get("ard_responsibility_meaning")
    ard_rev = plan.get("ard_review_on")
    ard_basis = cond.get("ard_basis")
    if ard_mean or ard_rev:
        if (
            not isinstance(ard_basis, Mapping)
            or ard_basis.get("responsibility_meaning") != ard_mean
            or ard_basis.get("review_on") != ard_rev
        ):
            raise ValueError("frozen execution conditions differ from sealed responsibility at T0")
    elif ard_basis:
        raise ValueError("frozen execution conditions differ from sealed responsibility at T0")


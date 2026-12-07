"""Cryptographic verification and direct admission reader for sealed hand verdicts.

Single authoritative verification path for `financial-verdict-frozen@1` artifacts
under `hands/<hand_id>/`. Pure standard library so the live execution closure never
imports workbench, shadow-tracking, research-archive, or LLM review modules.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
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


try:
    from .astra_player_condition_v1 import CONTRACT_FIELDS
except ImportError:
    from astra_player_condition_v1 import CONTRACT_FIELDS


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
VALID_M1_INVALIDATIONS = frozenset({"new_entry", "entry_not_returned"})
HAND_LOCK_FILENAME = ".writer.lock"
P5_CHANNEL_MAX_AGE_MS = {
    "spot_flow": 3_600_000,
    "pin_structure": 1_200_000,
    "rv24_background": 5_400_000,
}
P5_PIN_SOURCE = "deribit_public/get_book_summary_by_currency"
P5_RV_SOURCE = "deribit_public/get_tradingview_chart_data"
P5_REF_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_:-]{1,47}$")
_C_ID_RE = re.compile(r"\bC\d+\b", re.IGNORECASE)
_MAX_EXPLICIT_C = 20
_MAX_ORDINAL_C = 12
_MIN_ORDINAL_SEG_CHARS = 5
_MAX_ORDINAL_PREAMBLE_RATIO = 0.45
_CLAUSE_BOUNDARY = r"(?:^|(?<=[\n\r])|(?<=[。；;！!？?：:】\]」』”’]))[ \t]*"
_C_EXPL_HEADER_RE = re.compile(
    _CLAUSE_BOUNDARY
    + r"(?:[-*•][ \t]+)?(?:\*\*)?(?:[【\[\(（][ \t]*)?"
    + r"(C(?:\s*[\(（][1-9]\d?[\)）]|[1-9]\d?))"
    + r"(?=(?:\*\*)?(?:[\s:：、.．\)）】\]\-—–·•]|[\u4e00-\u9fff]|$))",
    re.IGNORECASE,
)
_C_ITEM_LEAD_RE = re.compile(
    r"^[ \t]*(?:[-*•][ \t]+)?(?:\*\*)?(?:[【\[\(（][ \t]*)?"
    + r"(C(?:\s*[\(（][1-9]\d?[\)）]|[1-9]\d?))"
    + r"(?=(?:\*\*)?(?:[\s:：、.．\)）】\]\-—–·•]|[\u4e00-\u9fff]|$))",
    re.IGNORECASE,
)
_C_NUM_RE = re.compile(r"([1-9]\d?)")
_ORDINAL_FAMILIES = (
    (
        "paren_strict",
        re.compile(r"(?:^|(?<=[\n\r])|(?<=[。！!？?：:】\]」』”’]))[ \t]*(?:[-*•][ \t]+)?(\([1-9]\d?\)|（[1-9]\d?）)"),
    ),
    (
        "paren_semi",
        re.compile(r"(?:^|(?<=[\n\r])|(?<=[。；;！!？?：:】\]」』”’]))[ \t]*(?:[-*•][ \t]+)?(\([1-9]\d?\)|（[1-9]\d?）)"),
    ),
    (
        "rparen_strict",
        re.compile(r"(?:^|(?<=[\n\r])|(?<=[。！!？?：:】\]」』”’]))[ \t]*(?:[-*•][ \t]+)?([1-9]\d?[\)）])"),
    ),
    (
        "rparen_semi",
        re.compile(r"(?:^|(?<=[\n\r])|(?<=[。；;！!？?：:】\]」』”’]))[ \t]*(?:[-*•][ \t]+)?([1-9]\d?[\)）])"),
    ),
    (
        "line_dot",
        re.compile(r"(?:^|(?<=[\n\r]))[ \t]*([1-9]\d?[\.、])(?!\d)"),
    ),
)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_INVALID_PROVENANCE_TOKENS = frozenset({"unknown", "none", "null", "n/a", "na", "unset"})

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


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` atomically via temporary file + fsync + replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{os.getpid()}-{time.time_ns() & 0xffffffff}.tmp")
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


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
        or (attempt.get("input_sha256") and attempt.get("input_sha256") != meta.get("input_sha256"))
        or ("packet_hash" in request and request.get("packet_hash") != meta.get("input_sha256"))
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
        c_net = _opt_decimal(econ_vals.get("net_credit_after_entry_fee_btc"))
        if c_net is not None and qty > 0:
            c_ref = (c_net / qty).quantize(Decimal("0.00000001"))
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
        expected = _read_json(hand / "expected.json")
        exp_expiry = expected.get("expiry_ms")
        if type(exp_expiry) is int and exp_expiry > 0 and contract.get("expiry_ms") != exp_expiry:
            raise ValueError("sealed contract expiry_ms mismatch with expected.json")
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


def c_clause_sort_key(cid: str) -> tuple[int, str]:
    """Sort canonical C-clause IDs numerically (C1, C2, ..., C10) with lexicographic tie-breaker."""
    s = str(cid or "").strip().upper()
    if s.startswith("C") and s[1:].isdigit():
        return (int(s[1:]), s)
    return (10**9, s)


def _extract_c_num(token: str) -> int:
    return int(_C_NUM_RE.search(token).group(1))


def _slice_clauses_from_hits(text: str, hits: Sequence[tuple[int, str, str]]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for idx, (slice_start, cid, marker) in enumerate(hits):
        end = hits[idx + 1][0] if idx + 1 < len(hits) else len(text)
        out.append({"id": cid, "marker": marker, "text": text[slice_start:end].strip()})
    return out


def _pick_ordinal_chain(text: str, pat: re.Pattern[str]) -> list[dict[str, str]] | None:
    raw = [(m.start(1), _extract_c_num(m.group(1)), m.group(1)) for m in pat.finditer(text)]
    if len(raw) < 2:
        return None
    chain: list[tuple[int, str, str]] = []
    expected = 1
    for start, num, tok in raw:
        if num == expected and num <= _MAX_ORDINAL_C:
            chain.append((start, f"C{num}", tok))
            expected += 1
    if len(chain) < 2:
        return None
    slices = _slice_clauses_from_hits(text, chain)
    if any(len(cl["text"]) - len(cl["marker"]) < _MIN_ORDINAL_SEG_CHARS for cl in slices):
        return None
    chosen_starts = {start for start, _, _ in chain}
    first_pos, last_pos = chain[0][0], chain[-1][0]
    for start, num, _ in raw:
        if start not in chosen_starts and 2 <= num <= len(chain) and first_pos < start < last_pos:
            return None
    if len(text[:first_pos].strip()) >= len(text) * _MAX_ORDINAL_PREAMBLE_RATIO:
        return None
    return slices


def parse_frozen_c_clauses(raw_conditions: Any) -> tuple[str, list[dict[str, str]]]:
    """Parse frozen C-clauses into verbatim text and ordered `{id, marker, text}` descriptors."""
    if isinstance(raw_conditions, str):
        stripped = raw_conditions.strip()
        cond_list = [stripped] if stripped and stripped.upper() != "NOT_RECORDED" else []
    elif isinstance(raw_conditions, Sequence) and not isinstance(raw_conditions, (bytes, bytearray)):
        cond_list = [
            s
            for s in (str(x).strip() for x in raw_conditions if x is not None and not isinstance(x, bool))
            if s and s.upper() != "NOT_RECORDED"
        ]
    else:
        cond_list = []
    if not cond_list:
        return "", []
    c_text = "\n".join(cond_list)

    if len(cond_list) >= 2:
        lead_ids: list[str] = []
        lead_markers: list[str] = []
        all_ok = True
        for item in cond_list:
            m = _C_ITEM_LEAD_RE.match(item)
            if not m:
                all_ok = False
                break
            num = _extract_c_num(m.group(1))
            if not (1 <= num <= _MAX_EXPLICIT_C):
                all_ok = False
                break
            cid = f"C{num}"
            if cid in lead_ids:
                all_ok = False
                break
            lead_ids.append(cid)
            lead_markers.append(m.group(1).strip())
        if all_ok:
            return c_text, [
                {"id": cid, "marker": mk, "text": item}
                for cid, mk, item in zip(lead_ids, lead_markers, cond_list)
            ]
        out: list[dict[str, str]] = []
        for idx, item in enumerate(cond_list):
            m = _C_ITEM_LEAD_RE.match(item)
            mk = m.group(1).strip() if (m and _extract_c_num(m.group(1)) == idx + 1) else ""
            out.append({"id": f"C{idx + 1}", "marker": mk, "text": item})
        return c_text, out

    text = cond_list[0]
    expl_raw: list[tuple[int, int, str]] = []
    for m in _C_EXPL_HEADER_RE.finditer(text):
        num = _extract_c_num(m.group(1))
        if 1 <= num <= _MAX_EXPLICIT_C:
            st = m.start()
            while st < m.start(1) and text[st] in " \t":
                st += 1
            expl_raw.append((st, num, m.group(1).strip()))
    if expl_raw:
        c1_idx = next((i for i, (_, num, _) in enumerate(expl_raw) if num == 1), None)
        if c1_idx is not None:
            contig: list[tuple[int, str, str]] = []
            expected = 1
            for st, num, tok in expl_raw[c1_idx:]:
                if num == expected:
                    contig.append((st, f"C{num}", tok))
                    expected += 1
            if len(contig) >= 2:
                slices = _slice_clauses_from_hits(text, contig)
                if all(len(cl["text"]) > len(cl["marker"]) for cl in slices):
                    return c_text, slices

            inc: list[tuple[int, str, str]] = []
            prev_num = 0
            for st, num, tok in expl_raw[c1_idx:]:
                if num > prev_num:
                    inc.append((st, f"C{num}", tok))
                    prev_num = num
            if len(inc) >= 2:
                slices = _slice_clauses_from_hits(text, inc)
                if all(len(cl["text"]) - len(cl["marker"]) >= _MIN_ORDINAL_SEG_CHARS for cl in slices):
                    return c_text, slices

    for _fname, pat in _ORDINAL_FAMILIES:
        slices = _pick_ordinal_chain(text, pat)
        if slices is not None:
            return c_text, slices

    return c_text, [{"id": "C1", "marker": "", "text": text}]


def extract_frozen_c_ids(raw_conditions: Any) -> tuple[str, set[str]]:
    """Extract canonical frozen C-clause text and valid C-clause IDs (C1, C2, ...)."""
    c_text, clauses = parse_frozen_c_clauses(raw_conditions)
    return c_text, {cl["id"] for cl in clauses}


def p5_revoke_evidence_digest(auth_fields: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 digest over P5 revoke authorization & qualified evidence."""
    payload = {
        "dossier_id": auth_fields.get("dossier_id"),
        "hand_id": auth_fields.get("hand_id"),
        "p5_episode_id": auth_fields.get("p5_episode_id"),
        "exec_episode_id": auth_fields.get("exec_episode_id"),
        "review_id": auth_fields.get("review_id"),
        "input_sha256": auth_fields.get("input_sha256"),
        "condition_sha256": auth_fields.get("condition_sha256"),
        "scope": auth_fields.get("scope"),
        "path": auth_fields.get("path"),
        "c_ids": auth_fields.get("c_ids"),
        "es_fill_at_ms": auth_fields.get("es_fill_at_ms"),
        "review_cutoff_ms": auth_fields.get("review_cutoff_ms"),
        "touch_status": auth_fields.get("touch_status"),
        "touch_witness": auth_fields.get("touch_witness"),
        "qualified_evidence_refs": auth_fields.get("qualified_evidence_refs"),
        "qualified_evidence": auth_fields.get("qualified_evidence"),
    }
    return sha(encode(payload))


def verify_p5_revoke_evidence(
    auth: Mapping[str, Any],
    rbody: Mapping[str, Any],
    *,
    side: str,
    short_strike_usd: Decimal | int | float | str,
    expiry_ms: int,
    frozen_c_ids: set[str] | frozenset[str] | Sequence[str],
    hand_dir: Path | None = None,
    actual_es_fill_ms: int | None = None,
    event_ts_ms: int | None = None,
    require_independent_evidence: bool = True,
) -> tuple[bool, str]:
    """Independently verify P5 revoke authorization, touch witness, qualified post-ES evidence, and review artifacts."""
    if not isinstance(auth, Mapping) or not isinstance(rbody, Mapping):
        return False, "invalid_revoke_mapping"
    norm_side = str(side or "").strip().lower()
    if norm_side not in {"put", "call"}:
        return False, "invalid_contract_side"
    k_s = _opt_decimal(short_strike_usd)
    if k_s is None or k_s <= 0 or type(expiry_ms) is not int or expiry_ms <= 0:
        return False, "invalid_contract_parameters"

    eff_indep = bool(require_independent_evidence or "qualified_evidence" in auth or "evidence_sha256" in auth)
    in_sha = auth.get("input_sha256")
    if eff_indep:
        if not isinstance(in_sha, str) or not _HEX64_RE.match(in_sha):
            return False, "invalid_input_sha256"
        if rbody.get("input_sha256") and rbody.get("input_sha256") != in_sha:
            return False, "input_sha256_mismatch"

    raw_c_ids = auth.get("c_ids")
    if not isinstance(raw_c_ids, list) or not raw_c_ids or any(not isinstance(x, str) or not x.strip() for x in raw_c_ids):
        return False, "missing_c_ids"
    c_ids_norm = [x.strip().upper() for x in raw_c_ids]
    frozen_norm = {str(x).strip().upper() for x in (frozen_c_ids or ()) if str(x).strip()}
    if eff_indep and not frozen_norm:
        return False, "frozen_c_ids_empty"
    if frozen_norm and not set(c_ids_norm).issubset(frozen_norm):
        return False, "c_ids_not_in_frozen_c"

    raw_aff = rbody.get("affected_conditions")
    if eff_indep or raw_aff is not None:
        if not isinstance(raw_aff, list) or not raw_aff or any(not isinstance(x, str) or not x.strip() for x in raw_aff):
            return False, "affected_conditions_missing"
        aff_norm = [x.strip().upper() for x in raw_aff]
        if set(aff_norm) != set(c_ids_norm):
            return False, "affected_conditions_c_ids_mismatch"

    scope = str(auth.get("scope") or "")
    if scope not in {"POST_ES_POSITION", "PRE_ES_ENTRY"}:
        return False, "unsupported_revoke_scope"

    if scope == "POST_ES_POSITION":
        if auth.get("touch_status") != "CONFIRMED_TOUCHED":
            return False, "touch_status_not_confirmed"
        tw = auth.get("touch_witness")
        if not isinstance(tw, Mapping):
            return False, "missing_touch_witness"
        tw_ts = tw.get("timestamp_ms")
        tw_px = _opt_decimal(tw.get("price_usd"))
        if type(tw_ts) is not int or tw_ts <= 0 or tw_px is None or tw_px <= 0:
            return False, "invalid_touch_witness"
        if (tw_px > k_s) if norm_side == "put" else (tw_px < k_s):
            return False, "touch_witness_not_breaching_short_strike"
        es_fill_ms = auth.get("es_fill_at_ms")
        if type(es_fill_ms) is not int or es_fill_ms <= 0:
            return False, "invalid_es_fill_at_ms"
        if actual_es_fill_ms is not None and (type(actual_es_fill_ms) is not int or actual_es_fill_ms <= 0 or es_fill_ms != actual_es_fill_ms):
            return False, "es_fill_at_ms_mismatch"
        if tw_ts < es_fill_ms or tw_ts >= expiry_ms:
            return False, "touch_witness_timestamp_out_of_bounds"

        has_cutoff = "review_cutoff_ms" in auth
        cutoff_ms = auth.get("review_cutoff_ms")
        if eff_indep or has_cutoff:
            if type(cutoff_ms) is not int or cutoff_ms <= 0:
                return False, "invalid_review_cutoff_ms"
            if tw_ts > cutoff_ms:
                return False, "touch_witness_after_review_cutoff"
            if event_ts_ms is not None and (type(event_ts_ms) is not int or event_ts_ms <= 0 or cutoff_ms > event_ts_ms):
                return False, "review_cutoff_after_event_ts"
        elif event_ts_ms is not None and (type(event_ts_ms) is not int or event_ts_ms <= 0 or tw_ts > event_ts_ms):
            return False, "touch_witness_after_event_ts"

        if eff_indep:
            q_refs = auth.get("qualified_evidence_refs")
            if (
                not isinstance(q_refs, list)
                or not q_refs
                or any(not isinstance(r, str) or not P5_REF_ID_RE.match(r) for r in q_refs)
                or len(set(q_refs)) != len(q_refs)
            ):
                return False, "invalid_qualified_evidence_refs"
            q_items = auth.get("qualified_evidence")
            if not isinstance(q_items, list) or not q_items or any(not isinstance(it, Mapping) for it in q_items):
                return False, "missing_qualified_evidence"
            item_refs = [it.get("ref_id") for it in q_items]
            if (
                any(not isinstance(r, str) or not P5_REF_ID_RE.match(r) for r in item_refs)
                or len(set(item_refs)) != len(item_refs)
                or set(item_refs) != set(q_refs)
            ):
                return False, "qualified_evidence_ref_mismatch"

            for it in q_items:
                ch = it.get("channel")
                if not isinstance(ch, str) or ch not in P5_CHANNEL_MAX_AGE_MS:
                    return False, "invalid_evidence_channel"
                src = it.get("source")
                if not isinstance(src, str) or not src.strip() or src.strip().lower() in _INVALID_PROVENANCE_TOKENS:
                    return False, "invalid_evidence_source"
                if ch == "pin_structure":
                    if src != P5_PIN_SOURCE or it.get("expiry_ms") != expiry_ms:
                        return False, "pin_evidence_source_or_expiry_mismatch"
                elif ch == "rv24_background":
                    if src != P5_RV_SOURCE:
                        return False, "rv_evidence_source_mismatch"
                elif it.get("expiry_ms") is not None and it.get("expiry_ms") != expiry_ms:
                    return False, "evidence_expiry_mismatch"

                if (
                    it.get("stale") is True
                    or it.get("degraded") is True
                    or it.get("bar_complete") is False
                    or it.get("cached_fallback") is True
                    or it.get("compat_backfill_applied") is True
                ):
                    return False, "evidence_marked_stale_or_degraded"
                if "bar_complete" in it and it.get("bar_complete") is not True:
                    return False, "evidence_bar_incomplete"
                summ = it.get("summary")
                if not isinstance(summ, str) or not summ.strip():
                    return False, "missing_evidence_summary"

                asof_ms = it.get("asof_ms")
                avail_ms = it.get("available_at_ms")
                if type(asof_ms) is not int or asof_ms <= 0 or type(avail_ms) is not int or avail_ms <= 0:
                    return False, "invalid_evidence_clocks"
                if not (es_fill_ms < asof_ms <= avail_ms <= cutoff_ms) or asof_ms >= expiry_ms:
                    return False, "evidence_clock_order_violation"
                if (cutoff_ms - asof_ms) > P5_CHANNEL_MAX_AGE_MS[ch]:
                    return False, "evidence_stale_for_channel"

            kf = rbody.get("key_facts")
            c_basis = kf.get("c_basis") if isinstance(kf, Mapping) else None
            if not isinstance(c_basis, str) or not c_basis.strip():
                return False, "missing_key_facts_c_basis"
            for ref_id in q_refs:
                if not re.search(rf"(?<![A-Za-z0-9_]){re.escape(ref_id)}(?![A-Za-z0-9_])", c_basis):
                    return False, f"c_basis_missing_ref:{ref_id}"

            ev_sha = auth.get("evidence_sha256")
            if not isinstance(ev_sha, str) or ev_sha != p5_revoke_evidence_digest(auth):
                return False, "evidence_sha256_mismatch"

            if hand_dir is not None:
                try:
                    safe_rev = key(str(auth.get("review_id") or ""))
                except ValueError:
                    return False, "invalid_review_id"
                if auth.get("auth_context_ref") != f"reviews/{safe_rev}":
                    return False, "invalid_auth_context_ref"
                rev_dir = Path(hand_dir) / "reviews" / safe_rev
                if not rev_dir.is_dir():
                    return False, "missing_review_dir"
                in_path = rev_dir / "input.md"
                raw_path = rev_dir / "response.raw"
                ev_path = rev_dir / "evidence.json"
                if not in_path.is_file() or not raw_path.is_file() or not ev_path.is_file():
                    return False, "missing_review_artifacts"
                try:
                    if not sha_matches(in_path.read_bytes(), in_sha):
                        return False, "review_input_sha_mismatch"
                    if not raw_path.read_bytes().strip():
                        return False, "empty_review_response_raw"
                    ev_doc = _read_json(ev_path)
                except (OSError, ValueError, UnicodeDecodeError):
                    return False, "corrupt_review_artifacts"
                if not isinstance(ev_doc, Mapping):
                    return False, "corrupt_review_evidence_json"
                if (
                    ev_doc.get("evidence_sha256") != ev_sha
                    or ev_doc.get("qualified_evidence") != q_items
                    or ev_doc.get("touch_witness") != tw
                ):
                    return False, "review_evidence_json_mismatch"

    return True, "ok"


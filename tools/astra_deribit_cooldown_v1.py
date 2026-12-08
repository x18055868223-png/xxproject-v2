"""Cross-process Deribit HTTP 429 cooldown coordination via atomic JSON file.

Enabled only when ``ASTRA_DERIBIT_COOLDOWN_FILE`` is set (or an explicit path is
passed). When disabled or on read/write error, all helpers fail open so single-
process behavior and isolated unit tests remain completely unaffected.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None  # Windows fallback uses in-process lock

ENV_KEY = "ASTRA_DERIBIT_COOLDOWN_FILE"
READONLY_ENV_KEY = "ASTRA_DERIBIT_COOLDOWN_READONLY_FILES"
SCHEMA = "astra_deribit_cooldown@1.0.0"
MAX_COOLDOWN_MS = 300_000
_LOCAL_SLOT_LOCK = threading.Lock()
_LOCAL_SLOT_STATE: dict[str, tuple[int, int, int, int, int, int, int]] = {}
_FALLBACK_COUNTS: dict[str, int] = {"lock_timeout": 0, "os_error": 0, "no_path": 0}


class DeribitBudgetYieldError(RuntimeError):
    """Raised when local Deribit budget wait exceeds max_wait_s (distinct from upstream HTTP 429)."""

    def __init__(self, message: str, *, wait_ms: int, max_wait_s: float, bucket: str) -> None:
        super().__init__(message)
        self.wait_ms = int(wait_ms)
        self.max_wait_s = float(max_wait_s)
        self.bucket = str(bucket)
        self.is_budget_yield = True
        self.is_rate_limit = False
        self.code = "DERIBIT_BUDGET_YIELD"
        self.status = None
        self.retry_after_ms = int(wait_ms)


def _now_ms(now_ms: int | None) -> int:
    return int(time.time() * 1000) if now_ms is None else int(now_ms)


def resolve_path(path: str | Path | None = None) -> Path | None:
    """Resolve explicit cooldown path or ``ASTRA_DERIBIT_COOLDOWN_FILE`` env var."""
    if path is not None:
        text = str(path).strip()
        return Path(text) if text else None
    text = (os.environ.get(ENV_KEY) or "").strip()
    return Path(text) if text else None


def resolve_readonly_paths() -> list[Path]:
    """Resolve optional read-only cooldown paths from ``ASTRA_DERIBIT_COOLDOWN_READONLY_FILES``."""
    raw = (os.environ.get(READONLY_ENV_KEY) or "").strip()
    if not raw:
        return []
    out: list[Path] = []
    for part in raw.split(os.pathsep):
        cleaned = part.strip()
        if cleaned:
            out.append(Path(cleaned))
    return out


def _normalize_lane(lane: str | None) -> str:
    norm = str(lane or "background").strip().lower()
    if norm in {"foreground", "high", "formal", "quote", "exec", "fg"}:
        return "foreground"
    return "background"


def _infer_legacy_lane(source: str) -> str:
    low = str(source or "").lower().replace("-", "_")
    if any(tok in low for tok in ("signal_producer", "gex", "research_archive", "discovery", "expiry_gamma", "workbench", "background")):
        return "background"
    return "foreground"


def _try_flock_ex(fd: int, *, timeout_s: float = 0.5) -> bool:
    """Acquire non-blocking POSIX flock within timeout_s; return False on contention timeout."""
    if _fcntl is None:
        return True
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    while True:
        try:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)


def _read_single_cooldown(
    target: Path | None,
    *,
    now: int,
    lane: str | None = None,
) -> dict[str, Any] | None:
    if target is None or not target.is_file():
        return None
    try:
        raw = target.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None

    lanes_raw = data.get("lanes") if isinstance(data.get("lanes"), dict) else None
    req_lane = _normalize_lane(lane) if lane is not None else None
    until: int | None = None
    eff_source = str(data.get("source") or "")
    eff_reason = str(data.get("reason") or "DERIBIT_HTTP_429")
    eff_updated = data.get("updated_at_ms")

    if lanes_raw is not None:
        fg_entry = lanes_raw.get("foreground") if isinstance(lanes_raw.get("foreground"), dict) else None
        bg_entry = lanes_raw.get("background") if isinstance(lanes_raw.get("background"), dict) else None
        candidates_e: list[dict[str, Any]] = []
        if req_lane == "foreground":
            if fg_entry is not None:
                candidates_e.append(fg_entry)
        else:
            if fg_entry is not None:
                candidates_e.append(fg_entry)
            if bg_entry is not None:
                candidates_e.append(bg_entry)
        best_e: dict[str, Any] | None = None
        for entry in candidates_e:
            u = entry.get("cooldown_until_ms")
            if isinstance(u, int) and not isinstance(u, bool) and now < u <= now + MAX_COOLDOWN_MS + 60_000:
                if best_e is None or u > best_e["cooldown_until_ms"]:
                    best_e = entry
        if best_e is None:
            return None
        until = int(best_e["cooldown_until_ms"])
        eff_source = str(best_e.get("source") or eff_source)
        eff_reason = str(best_e.get("reason") or eff_reason)
        eff_updated = best_e.get("updated_at_ms", eff_updated)
    else:
        raw_until = data.get("cooldown_until_ms")
        if isinstance(raw_until, bool) or not isinstance(raw_until, int):
            return None
        if raw_until <= now or raw_until > now + MAX_COOLDOWN_MS + 60_000:
            return None
        entry_lane = str(data.get("lane") or _infer_legacy_lane(eff_source))
        if req_lane == "foreground" and _normalize_lane(entry_lane) != "foreground":
            return None
        until = raw_until

    return {
        "schema": SCHEMA,
        "cooldown_until_ms": until,
        "remaining_ms": until - now,
        "source": eff_source,
        "reason": eff_reason,
        "lane": req_lane or str(data.get("lane") or "foreground"),
        "updated_at_ms": eff_updated,
    }


def read_cooldown(
    path: str | Path | None = None,
    *,
    now_ms: int | None = None,
    lane: str | None = None,
) -> dict[str, Any] | None:
    """Return active cooldown metadata if unexpired for the requested lane, else ``None``."""
    now = _now_ms(now_ms)
    if path is not None:
        return _read_single_cooldown(resolve_path(path), now=now, lane=lane)
    candidates: list[Path] = []
    primary = resolve_path()
    if primary is not None:
        candidates.append(primary)
    for ro_path in resolve_readonly_paths():
        if ro_path not in candidates:
            candidates.append(ro_path)
    best: dict[str, Any] | None = None
    for cand in candidates:
        item = _read_single_cooldown(cand, now=now, lane=lane)
        if item is not None and (best is None or item["cooldown_until_ms"] > best["cooldown_until_ms"]):
            best = item
    return best


def remaining_ms(
    path: str | Path | None = None,
    *,
    now_ms: int | None = None,
    lane: str | None = None,
) -> int:
    """Return remaining cooldown milliseconds for ``lane``, or ``0`` when inactive/unset."""
    active = read_cooldown(path, now_ms=now_ms, lane=lane)
    return int(active["remaining_ms"]) if active is not None else 0


def _pacer_lock_path(target: Path) -> Path:
    return target.with_name(f".{target.name}.pacer")


def record_cooldown(
    path: str | Path | None = None,
    *,
    cooldown_until_ms: int,
    source: str,
    reason: str = "DERIBIT_HTTP_429",
    now_ms: int | None = None,
    lane: str | None = None,
) -> dict[str, Any] | None:
    """Atomically record or extend a Deribit cooldown deadline isolated by lane."""
    target = resolve_path(path)
    if target is None:
        return None
    now = _now_ms(now_ms)
    eff_lane = _normalize_lane(lane if lane is not None else _infer_legacy_lane(source))
    capped_until = min(int(cooldown_until_ms), now + MAX_COOLDOWN_MS)
    if capped_until <= now:
        return None

    existing_doc: dict[str, Any] = {}
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_doc = loaded
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            existing_doc = {}

    lanes: dict[str, dict[str, Any]] = {}
    if isinstance(existing_doc.get("lanes"), dict):
        for ln in ("foreground", "background"):
            entry = existing_doc["lanes"].get(ln)
            if isinstance(entry, dict):
                u = entry.get("cooldown_until_ms")
                if isinstance(u, int) and not isinstance(u, bool) and now < u <= now + MAX_COOLDOWN_MS:
                    lanes[ln] = dict(entry)
    elif isinstance(existing_doc.get("cooldown_until_ms"), int) and not isinstance(existing_doc.get("cooldown_until_ms"), bool):
        old_u = int(existing_doc["cooldown_until_ms"])
        if now < old_u <= now + MAX_COOLDOWN_MS:
            old_ln = _normalize_lane(existing_doc.get("lane") or _infer_legacy_lane(str(existing_doc.get("source") or "")))
            lanes[old_ln] = {
                "cooldown_until_ms": old_u,
                "source": str(existing_doc.get("source") or ""),
                "reason": str(existing_doc.get("reason") or "DERIBIT_HTTP_429"),
                "updated_at_ms": existing_doc.get("updated_at_ms"),
            }

    prev_lane = lanes.get(eff_lane)
    effective_until = capped_until
    if prev_lane is not None:
        effective_until = min(
            max(int(prev_lane["cooldown_until_ms"]), capped_until),
            now + MAX_COOLDOWN_MS,
        )
    lanes[eff_lane] = {
        "cooldown_until_ms": effective_until,
        "source": str(source),
        "reason": str(reason),
        "updated_at_ms": now,
    }
    fg_u = int(lanes["foreground"]["cooldown_until_ms"]) if "foreground" in lanes else 0
    bg_u = int(lanes["background"]["cooldown_until_ms"]) if "background" in lanes else 0
    top_until = fg_u if fg_u > now else max(fg_u, bg_u, effective_until)
    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "lane": "foreground" if fg_u > now else eff_lane,
        "cooldown_until_ms": top_until,
        "source": str(source),
        "reason": str(reason),
        "updated_at_ms": now,
        "lanes": lanes,
    }
    tmp_path: Path | None = None
    lock_fd: int | None = None
    pacer_path = _pacer_lock_path(target)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if _fcntl is not None:
            lock_fd = os.open(str(pacer_path), os.O_CREAT | os.O_RDWR, 0o664)
            try:
                os.chmod(pacer_path, 0o664)
            except OSError:
                pass
            if not _try_flock_ex(lock_fd, timeout_s=0.5):
                return None
            # Re-read under lock so concurrent lane writers never clobber one another.
            if target.is_file():
                try:
                    loaded = json.loads(target.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and isinstance(loaded.get("lanes"), dict):
                        for ln in ("foreground", "background"):
                            if ln == eff_lane:
                                continue
                            entry = loaded["lanes"].get(ln)
                            if isinstance(entry, dict):
                                u = entry.get("cooldown_until_ms")
                                if isinstance(u, int) and not isinstance(u, bool) and now < u <= now + MAX_COOLDOWN_MS:
                                    prev = lanes.get(ln)
                                    if prev is None or u > int(prev.get("cooldown_until_ms") or 0):
                                        lanes[ln] = dict(entry)
                        cur_self = loaded["lanes"].get(eff_lane)
                        if isinstance(cur_self, dict):
                            u_self = cur_self.get("cooldown_until_ms")
                            if isinstance(u_self, int) and not isinstance(u_self, bool) and u_self > effective_until and u_self <= now + MAX_COOLDOWN_MS:
                                effective_until = u_self
                                lanes[eff_lane]["cooldown_until_ms"] = effective_until
                        fg_u = int(lanes["foreground"]["cooldown_until_ms"]) if "foreground" in lanes else 0
                        bg_u = int(lanes["background"]["cooldown_until_ms"]) if "background" in lanes else 0
                        payload["lanes"] = lanes
                        payload["lane"] = "foreground" if fg_u > now else eff_lane
                        payload["cooldown_until_ms"] = fg_u if fg_u > now else max(fg_u, bg_u, effective_until)
                except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    pass
        tmp_path = target.with_name(f".{target.name}.tmp-{os.getpid()}-{time.time_ns()}")
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
        with tmp_path.open("w", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            try:
                os.chmod(tmp_path, 0o664)
            except OSError:
                pass
        os.replace(tmp_path, target)
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return None
    finally:
        if lock_fd is not None:
            try:
                if _fcntl is not None:
                    _fcntl.flock(lock_fd, _fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(lock_fd)
            except OSError:
                pass
    return {**payload, "remaining_ms": effective_until - now}


BOOK_TICKER_ENDPOINTS = frozenset({
    "public/ticker",
    "public/get_order_book",
    "public/get_order_book_by_instrument_id",
})
BOOK_TICKER_CAP_MILLI = 4_000
BOOK_TICKER_FG_RESERVE_MILLI = 2_000
BOOK_TICKER_REFILL_MILLI_PER_SEC = 800
# Official Deribit unauth non-matching pool: 20 req/s (10,000 credits/s), burst 100 (50,000 credits).
# Pool A1 calls ALSO consume non-matching credits (overlapping limits), so A1 deductions drain B too.
GENERAL_CAP_MILLI = 80_000
GENERAL_FG_RESERVE_MILLI = 20_000
GENERAL_REFILL_MILLI_PER_SEC = 16_000
MAX_FUTURE_QUEUE_MS = 120_000
_GENERAL_LAST_MONO: float = 0.0
_GENERAL_LOCK = threading.Lock()


def pacer_fallback_stats() -> dict[str, int]:
    """Return process-local counts of shared-pacer lock/path fallbacks."""
    with _LOCAL_SLOT_LOCK:
        return dict(_FALLBACK_COUNTS)


def bucket_for_method(method: str | None) -> str:
    """Classify a Deribit public RPC method into strict book_ticker (A1) vs general (B)."""
    norm = str(method or "").strip().split("?", 1)[0].lstrip("/").lower()
    if norm.startswith("api/v2/"):
        norm = norm[len("api/v2/"):]
    return "book_ticker" if norm in BOOK_TICKER_ENDPOINTS else "general"


def _normalize_pacer_tuple(
    st: tuple[int, ...] | None,
) -> tuple[int, int, int, int, int, int, int, int, int, int, int]:
    if not st:
        return (
            0,
            0,
            0,
            BOOK_TICKER_CAP_MILLI,
            0,
            GENERAL_CAP_MILLI,
            0,
            BOOK_TICKER_CAP_MILLI,
            0,
            GENERAL_CAP_MILLI,
            0,
        )
    bg_next = st[0] if len(st) >= 1 else 0
    fg_until = st[1] if len(st) >= 2 else 0
    fg_next = st[2] if len(st) >= 3 else 0
    a1_milli = min(BOOK_TICKER_CAP_MILLI, st[3]) if len(st) >= 4 else BOOK_TICKER_CAP_MILLI
    a1_ts = st[4] if len(st) >= 5 else 0
    b_milli = min(GENERAL_CAP_MILLI, st[5]) if len(st) >= 6 else GENERAL_CAP_MILLI
    b_ts = st[6] if len(st) >= 7 else 0
    rt_a1 = min(BOOK_TICKER_CAP_MILLI, st[7]) if len(st) >= 8 else a1_milli
    rt_a1_ts = st[8] if len(st) >= 9 else a1_ts
    rt_b = min(GENERAL_CAP_MILLI, st[9]) if len(st) >= 10 else b_milli
    rt_b_ts = st[10] if len(st) >= 11 else b_ts
    return bg_next, fg_until, fg_next, a1_milli, a1_ts, b_milli, b_ts, rt_a1, rt_a1_ts, rt_b, rt_b_ts


def _parse_pacer_state(raw: str) -> tuple[int, int, int, int, int, int, int, int, int, int, int]:
    parts = tuple(int(p) for p in raw.strip().split() if p.isdigit())
    return _normalize_pacer_tuple(parts)


def _refill_milli(
    cur_milli: int,
    cur_ts: int,
    target_ms: int,
    *,
    cap_milli: int,
    refill_per_sec: int,
) -> tuple[int, int]:
    clamped = min(cap_milli, max(0, cur_milli))
    if cur_ts <= 0:
        return clamped, target_ms
    if target_ms <= cur_ts:
        return clamped, cur_ts
    delta_ms = target_ms - cur_ts
    gained = (delta_ms * refill_per_sec) // 1000
    return min(cap_milli, clamped + gained), target_ms


def _refill_a1_milli(a1_milli: int, a1_ts: int, target_ms: int) -> tuple[int, int]:
    return _refill_milli(
        a1_milli,
        a1_ts,
        target_ms,
        cap_milli=BOOK_TICKER_CAP_MILLI,
        refill_per_sec=BOOK_TICKER_REFILL_MILLI_PER_SEC,
    )


def _refill_b_milli(b_milli: int, b_ts: int, target_ms: int) -> tuple[int, int]:
    return _refill_milli(
        b_milli,
        b_ts,
        target_ms,
        cap_milli=GENERAL_CAP_MILLI,
        refill_per_sec=GENERAL_REFILL_MILLI_PER_SEC,
    )


def _read_pacer_tuple(slot_path: Path | None) -> tuple[int, ...] | None:
    if slot_path is None:
        return _LOCAL_SLOT_STATE.get("__inproc_default__")
    if _fcntl is None:
        return _LOCAL_SLOT_STATE.get(str(slot_path))
    try:
        raw = slot_path.read_bytes()[:280].decode("utf-8", errors="ignore")
    except OSError:
        return _LOCAL_SLOT_STATE.get(str(slot_path))
    return _parse_pacer_state(raw)


def foreground_active(path: str | Path | None = None, *, now_ms: int | None = None) -> bool:
    """Best-effort read-only check of whether the foreground lane recently claimed a pacer window."""
    target = resolve_path(path)
    slot_path = _pacer_lock_path(target) if target is not None else None
    now = _now_ms(now_ms)
    st = _read_pacer_tuple(slot_path)
    if not st:
        return False
    fg_until = st[1]
    return now < fg_until <= now + MAX_FUTURE_QUEUE_MS


def bucket_available(path: str | Path | None = None, *, now_ms: int | None = None, bucket: str = "book_ticker") -> float:
    """Best-effort read-only view of available shared tokens (A1 in [0,4.0] or B in [0,80.0])."""
    is_gen = str(bucket or "book_ticker").strip().lower() == "general"
    cap = GENERAL_CAP_MILLI if is_gen else BOOK_TICKER_CAP_MILLI
    target = resolve_path(path)
    slot_path = _pacer_lock_path(target) if target is not None else None
    now = _now_ms(now_ms)
    st = _read_pacer_tuple(slot_path)
    if not st:
        return cap / 1000.0
    norm = _normalize_pacer_tuple(st)
    if is_gen:
        b_milli, b_ts, rt_b, rt_b_ts = norm[5], norm[6], norm[9], norm[10]
        if b_ts > now + MAX_FUTURE_QUEUE_MS:
            b_milli, b_ts = GENERAL_CAP_MILLI, now
        if rt_b_ts > now + MAX_FUTURE_QUEUE_MS:
            rt_b, rt_b_ts = GENERAL_CAP_MILLI, now
        cur_proj, _ = _refill_b_milli(b_milli, b_ts, now)
        cur_rt, _ = _refill_b_milli(rt_b, rt_b_ts, now)
        cur_milli = min(cur_proj, cur_rt)
    else:
        a1_milli, a1_ts, rt_a1, rt_a1_ts = norm[3], norm[4], norm[7], norm[8]
        if a1_ts > now + MAX_FUTURE_QUEUE_MS:
            a1_milli, a1_ts = BOOK_TICKER_CAP_MILLI, now
        if rt_a1_ts > now + MAX_FUTURE_QUEUE_MS:
            rt_a1, rt_a1_ts = BOOK_TICKER_CAP_MILLI, now
        cur_proj, _ = _refill_a1_milli(a1_milli, a1_ts, now)
        cur_rt, _ = _refill_a1_milli(rt_a1, rt_a1_ts, now)
        cur_milli = min(cur_proj, cur_rt)
    return round(cur_milli / 1000.0, 3)


def bucket_status(path: str | Path | None = None, *, now_ms: int | None = None) -> dict[str, Any]:
    """Compact read-only snapshot of cross-process A1 and B pools for status diagnostics."""
    now = _now_ms(now_ms)
    return {
        "a1_available": bucket_available(path, now_ms=now, bucket="book_ticker"),
        "a1_cap": BOOK_TICKER_CAP_MILLI / 1000.0,
        "a1_fg_reserve": BOOK_TICKER_FG_RESERVE_MILLI / 1000.0,
        "a1_refill_per_s": BOOK_TICKER_REFILL_MILLI_PER_SEC / 1000.0,
        "b_available": bucket_available(path, now_ms=now, bucket="general"),
        "b_cap": GENERAL_CAP_MILLI / 1000.0,
        "b_fg_reserve": GENERAL_FG_RESERVE_MILLI / 1000.0,
        "b_refill_per_s": GENERAL_REFILL_MILLI_PER_SEC / 1000.0,
        "foreground_active": foreground_active(path, now_ms=now),
        "background_cooldown_remaining_ms": remaining_ms(path, now_ms=now, lane="background"),
        "foreground_cooldown_remaining_ms": remaining_ms(path, now_ms=now, lane="foreground"),
        "fallback_counts": pacer_fallback_stats(),
    }


def reserve_slot(
    path: str | Path | None = None,
    *,
    min_interval_s: float = 1.05,
    max_wait_s: float = 15.0,
    priority: str = "background",
    yield_bg_ms: int = 2_000,
    bucket: str | None = None,
    method: str | None = None,
    tokens: int = 1,
    raise_on_cap: bool = True,
    now_ms: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> float:
    """Reserve a cross-process Deribit public-API pacing slot next to the cooldown file.

    Enforces two overlapping Deribit unauthenticated IP limits in one lockfile:
    - ``book_ticker`` (Pool A1: public/ticker, public/get_order_book*): cap=4.0, refill=0.80 req/s,
      2.0-token permanent foreground reserve. Every A1 call ALSO drains Pool B (overlapping pool).
    - ``general`` (Pool B: non-matching endpoints): cap=80.0, refill=16.0 req/s,
      20.0-token permanent foreground reserve. Never drains Pool A1.

    Foreground calls strictly honor ``a1_milli``/``b_milli`` (use ``tokens=2`` to reserve a paired
    two-leg quote atomically before firing leg 1 and leg 2 back-to-back). When required wait
    exceeds ``max_wait_s``, raises ``DeribitBudgetYieldError`` without advancing state or raiding
    reserves (distinct from upstream HTTP 429). Lock contention / OSError / unset path falls back
    to the conservative in-process token bucket instead of returning 0 unpaced.
    """
    eff_bucket = (
        bucket_for_method(method)
        if (bucket is None and method is not None)
        else ("general" if str(bucket or "book_ticker").strip().lower() == "general" else "book_ticker")
    )
    is_fg = _normalize_lane(priority) == "foreground"
    interval_ms = int(round(max(0.0, float(min_interval_s)) * 1000.0))
    tok_count = max(1, int(tokens))
    cost_milli = tok_count * 1_000
    if not is_fg and interval_ms <= 0 and eff_bucket == "book_ticker":
        return 0.0
    if eff_bucket == "book_ticker":
        max_allowed = BOOK_TICKER_CAP_MILLI if is_fg else (BOOK_TICKER_CAP_MILLI - BOOK_TICKER_FG_RESERVE_MILLI)
        if cost_milli > max_allowed:
            raise DeribitBudgetYieldError(
                f"deribit_budget_yield:requested_tokens={tok_count}>allowed={max_allowed // 1000}",
                wait_ms=0,
                max_wait_s=max_wait_s,
                bucket=eff_bucket,
            )
    else:
        max_allowed = GENERAL_CAP_MILLI if is_fg else (GENERAL_CAP_MILLI - GENERAL_FG_RESERVE_MILLI)
        if cost_milli > max_allowed:
            raise DeribitBudgetYieldError(
                f"deribit_budget_yield:requested_tokens={tok_count}>allowed={max_allowed // 1000}",
                wait_ms=0,
                max_wait_s=max_wait_s,
                bucket=eff_bucket,
            )

    yield_ms = max(0, int(yield_bg_ms))
    target = resolve_path(path)
    slot_path = _pacer_lock_path(target) if target is not None else None
    cap_ms = int(round(max(0.0, float(max_wait_s)) * 1000.0))

    def _compute(
        bg_next: int,
        fg_until: int,
        fg_next: int,
        a1_milli: int,
        a1_ts: int,
        b_milli: int,
        b_ts: int,
        rt_a1: int,
        rt_a1_ts: int,
        rt_b: int,
        rt_b_ts: int,
        now: int,
    ) -> tuple[int, bool, tuple[int, int, int, int, int, int, int, int, int, int, int]]:
        # Fixed sanity cap avoids short max_wait_s FG callers resetting legitimately queued bg_next.
        if bg_next > now + MAX_FUTURE_QUEUE_MS:
            bg_next = now
        if fg_until > now + max(MAX_FUTURE_QUEUE_MS, yield_ms + 5_000):
            fg_until = now
        if fg_next > now + MAX_FUTURE_QUEUE_MS:
            fg_next = now
        if a1_ts > now + MAX_FUTURE_QUEUE_MS:
            a1_milli, a1_ts = BOOK_TICKER_CAP_MILLI, now
        if b_ts > now + MAX_FUTURE_QUEUE_MS:
            b_milli, b_ts = GENERAL_CAP_MILLI, now
        if rt_a1_ts > now + MAX_FUTURE_QUEUE_MS:
            rt_a1, rt_a1_ts = BOOK_TICKER_CAP_MILLI, now
        if rt_b_ts > now + MAX_FUTURE_QUEUE_MS:
            rt_b, rt_b_ts = GENERAL_CAP_MILLI, now
        unchanged = (bg_next, fg_until, fg_next, a1_milli, a1_ts, b_milli, b_ts, rt_a1, rt_a1_ts, rt_b, rt_b_ts)

        cur_a1, cur_a1_ts = _refill_a1_milli(a1_milli, a1_ts, now)
        cur_b, cur_b_ts = _refill_b_milli(b_milli, b_ts, now)
        # Real-time uninflated buckets track only already-dispatched / FG grants so future BG queues
        # cannot fast-forward unearned refill tokens to FG, while still preserving FG's reserve at now.
        cur_rt_a1, cur_rt_a1_ts = _refill_a1_milli(rt_a1, rt_a1_ts, now)
        cur_rt_b, cur_rt_b_ts = _refill_b_milli(rt_b, rt_b_ts, now)
        if cur_a1_ts <= now and cur_rt_a1_ts <= now:
            cur_rt_a1 = min(cur_rt_a1, cur_a1)
        if cur_b_ts <= now and cur_rt_b_ts <= now:
            cur_rt_b = min(cur_rt_b, cur_b)

        b_reserve = 0 if is_fg else GENERAL_FG_RESERVE_MILLI
        b_floor = cost_milli + b_reserve
        b_refill_wait = (
            ((b_floor - cur_b) * 1000 + GENERAL_REFILL_MILLI_PER_SEC - 1) // GENERAL_REFILL_MILLI_PER_SEC
            if cur_b < b_floor
            else 0
        )
        rt_b_wait = (
            ((b_floor - cur_rt_b) * 1000 + GENERAL_REFILL_MILLI_PER_SEC - 1) // GENERAL_REFILL_MILLI_PER_SEC
            if cur_rt_b < b_floor
            else 0
        )
        b_ready_at = max(
            now,
            (max(now, cur_b_ts) + b_refill_wait) if b_refill_wait > 0 else now,
            (max(now, cur_rt_b_ts) + rt_b_wait) if rt_b_wait > 0 else now,
        )

        if eff_bucket == "general":
            granted = max(now, b_ready_at)
            w = max(0, granted - now)
            if w > cap_ms and raise_on_cap:
                return w, True, unchanged
            w_eff = min(w, cap_ms)
            granted_eff = now + w_eff
            b_at_grant, b_grant_ts = _refill_b_milli(cur_b, cur_b_ts, granted_eff)
            new_b = max(b_reserve, b_at_grant - cost_milli)
            new_b_ts = max(b_grant_ts, granted_eff)
            if is_fg or granted_eff <= now:
                rt_b_g, rt_b_g_ts = _refill_b_milli(cur_rt_b, cur_rt_b_ts, granted_eff)
                new_rt_b = max(b_reserve, rt_b_g - cost_milli)
                new_rt_b_ts = max(rt_b_g_ts, granted_eff)
                if new_b_ts <= new_rt_b_ts:
                    new_rt_b = min(new_rt_b, new_b)
            else:
                new_rt_b, new_rt_b_ts = cur_rt_b, cur_rt_b_ts
            return w_eff, False, (bg_next, fg_until, fg_next, a1_milli, a1_ts, new_b, new_b_ts, rt_a1, rt_a1_ts, new_rt_b, new_rt_b_ts)

        a1_reserve = 0 if is_fg else BOOK_TICKER_FG_RESERVE_MILLI
        a1_floor = cost_milli + a1_reserve
        a1_refill_wait = (
            ((a1_floor - cur_a1) * 1000 + BOOK_TICKER_REFILL_MILLI_PER_SEC - 1) // BOOK_TICKER_REFILL_MILLI_PER_SEC
            if cur_a1 < a1_floor
            else 0
        )
        rt_a1_wait = (
            ((a1_floor - cur_rt_a1) * 1000 + BOOK_TICKER_REFILL_MILLI_PER_SEC - 1) // BOOK_TICKER_REFILL_MILLI_PER_SEC
            if cur_rt_a1 < a1_floor
            else 0
        )
        a1_ready_at = max(
            now,
            (max(now, cur_a1_ts) + a1_refill_wait) if a1_refill_wait > 0 else now,
            (max(now, cur_rt_a1_ts) + rt_a1_wait) if rt_a1_wait > 0 else now,
        )
        if is_fg:
            lane_at = max(now, fg_next) if interval_ms > 0 else now
            granted = max(lane_at, a1_ready_at, b_ready_at)
            w = max(0, granted - now)
            if w > cap_ms and raise_on_cap:
                return w, True, unchanged
            w_eff = min(w, cap_ms)
            granted_eff = now + w_eff
            a1_at_grant, a1_grant_ts = _refill_a1_milli(cur_a1, cur_a1_ts, granted_eff)
            b_at_grant, b_grant_ts = _refill_b_milli(cur_b, cur_b_ts, granted_eff)
            new_a1 = max(0, a1_at_grant - cost_milli)
            new_a1_ts = max(a1_grant_ts, granted_eff)
            new_b = max(0, b_at_grant - cost_milli)
            new_b_ts = max(b_grant_ts, granted_eff)
            rt_a1_g, rt_a1_g_ts = _refill_a1_milli(cur_rt_a1, cur_rt_a1_ts, granted_eff)
            new_rt_a1 = max(0, rt_a1_g - cost_milli)
            new_rt_a1_ts = max(rt_a1_g_ts, granted_eff)
            if new_a1_ts <= new_rt_a1_ts:
                new_rt_a1 = min(new_rt_a1, new_a1)
            rt_b_g, rt_b_g_ts = _refill_b_milli(cur_rt_b, cur_rt_b_ts, granted_eff)
            new_rt_b = max(0, rt_b_g - cost_milli)
            new_rt_b_ts = max(rt_b_g_ts, granted_eff)
            if new_b_ts <= new_rt_b_ts:
                new_rt_b = min(new_rt_b, new_b)
            new_fg_next = granted_eff + interval_ms if interval_ms > 0 else fg_next
            new_fg_until = max(fg_until, granted_eff + yield_ms)
            new_bg_next = max(bg_next, new_fg_until)
            return w_eff, False, (
                new_bg_next,
                new_fg_until,
                new_fg_next,
                new_a1,
                new_a1_ts,
                new_b,
                new_b_ts,
                new_rt_a1,
                new_rt_a1_ts,
                new_rt_b,
                new_rt_b_ts,
            )

        lane_at = max(now, bg_next, fg_until)
        granted = max(lane_at, a1_ready_at, b_ready_at)
        w = max(0, granted - now)
        if w > cap_ms and raise_on_cap:
            return w, True, unchanged
        w_eff = min(w, cap_ms)
        granted_eff = now + w_eff
        a1_at_grant, a1_grant_ts = _refill_a1_milli(cur_a1, cur_a1_ts, granted_eff)
        b_at_grant, b_grant_ts = _refill_b_milli(cur_b, cur_b_ts, granted_eff)
        new_a1 = max(a1_reserve, a1_at_grant - cost_milli)
        new_a1_ts = max(a1_grant_ts, granted_eff)
        new_b = max(b_reserve, b_at_grant - cost_milli)
        new_b_ts = max(b_grant_ts, granted_eff)
        if granted_eff <= now:
            rt_a1_g, rt_a1_g_ts = _refill_a1_milli(cur_rt_a1, cur_rt_a1_ts, granted_eff)
            new_rt_a1 = max(a1_reserve, rt_a1_g - cost_milli)
            new_rt_a1_ts = max(rt_a1_g_ts, granted_eff)
            if new_a1_ts <= new_rt_a1_ts:
                new_rt_a1 = min(new_rt_a1, new_a1)
            rt_b_g, rt_b_g_ts = _refill_b_milli(cur_rt_b, cur_rt_b_ts, granted_eff)
            new_rt_b = max(b_reserve, rt_b_g - cost_milli)
            new_rt_b_ts = max(rt_b_g_ts, granted_eff)
            if new_b_ts <= new_rt_b_ts:
                new_rt_b = min(new_rt_b, new_b)
        else:
            new_rt_a1, new_rt_a1_ts = cur_rt_a1, cur_rt_a1_ts
            new_rt_b, new_rt_b_ts = cur_rt_b, cur_rt_b_ts
        new_bg_next = min(granted_eff + interval_ms, now + MAX_FUTURE_QUEUE_MS)
        return w_eff, False, (
            new_bg_next,
            fg_until,
            fg_next,
            new_a1,
            new_a1_ts,
            new_b,
            new_b_ts,
            new_rt_a1,
            new_rt_a1_ts,
            new_rt_b,
            new_rt_b_ts,
        )

    def _run_local(key: str, *, fallback_reason: str | None = None) -> tuple[int, bool]:
        with _LOCAL_SLOT_LOCK:
            if fallback_reason:
                _FALLBACK_COUNTS[fallback_reason] = _FALLBACK_COUNTS.get(fallback_reason, 0) + 1
            now = _now_ms(now_ms)
            prev = _normalize_pacer_tuple(_LOCAL_SLOT_STATE.get(key))
            w_val, cap_exceeded, nxt = _compute(*prev, now)
            if not cap_exceeded:
                _LOCAL_SLOT_STATE[key] = nxt
            return w_val, cap_exceeded

    wait_ms = 0
    exceeded = False
    if slot_path is None:
        wait_ms, exceeded = _run_local("__inproc_default__", fallback_reason="no_path")
    elif _fcntl is not None:
        used_shared = False
        fb_reason = "os_error"
        try:
            slot_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(slot_path), os.O_CREAT | os.O_RDWR, 0o664)
            try:
                try:
                    os.chmod(slot_path, 0o664)
                except OSError:
                    pass
                if _try_flock_ex(fd, timeout_s=0.5):
                    try:
                        raw = os.pread(fd, 280, 0).decode("utf-8", errors="ignore")
                        prev = _parse_pacer_state(raw)
                        now = _now_ms(now_ms)
                        wait_ms, exceeded, nxt = _compute(*prev, now)
                        if not exceeded:
                            os.ftruncate(fd, 0)
                            os.pwrite(
                                fd,
                                (" ".join(str(v) for v in nxt) + "\n").encode("ascii"),
                                0,
                            )
                        used_shared = True
                    finally:
                        _fcntl.flock(fd, _fcntl.LOCK_UN)
                else:
                    fb_reason = "lock_timeout"
            finally:
                os.close(fd)
        except OSError:
            fb_reason = "os_error"
        if not used_shared:
            wait_ms, exceeded = _run_local(str(slot_path), fallback_reason=fb_reason)
    else:
        wait_ms, exceeded = _run_local(str(slot_path))

    if exceeded:
        raise DeribitBudgetYieldError(
            f"deribit_budget_yield:{eff_bucket}:wait_ms={wait_ms}>max_wait_ms={cap_ms}",
            wait_ms=wait_ms,
            max_wait_s=max_wait_s,
            bucket=eff_bucket,
        )

    total_wait_s = 0.0
    if eff_bucket == "general" and interval_ms > 0:
        gap_s = interval_ms / 1000.0
        global _GENERAL_LAST_MONO
        wait_g = 0.0
        with _GENERAL_LOCK:
            now_m = time.monotonic()
            if _GENERAL_LAST_MONO > 0.0:
                rem_g = (_GENERAL_LAST_MONO + gap_s) - now_m
                if rem_g > 0.0:
                    wait_g = rem_g
                    _GENERAL_LAST_MONO = now_m + rem_g
                else:
                    _GENERAL_LAST_MONO = now_m
            else:
                _GENERAL_LAST_MONO = now_m
        if wait_g > 0.0:
            total_wait_s = max(total_wait_s, wait_g)

    if wait_ms > 0:
        total_wait_s = max(total_wait_s, wait_ms / 1000.0)
    if total_wait_s > 0.0:
        sleep(total_wait_s)
    return total_wait_s

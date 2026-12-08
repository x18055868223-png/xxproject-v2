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
_LOCAL_SLOT_STATE: dict[str, tuple[int, int, int]] = {}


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
_GENERAL_LAST_MONO: float = 0.0
_GENERAL_LOCK = threading.Lock()


def bucket_for_method(method: str | None) -> str:
    """Classify a Deribit public RPC method into strict book_ticker (A1) vs general (B)."""
    norm = str(method or "").strip().split("?", 1)[0].lstrip("/").lower()
    if norm.startswith("api/v2/"):
        norm = norm[len("api/v2/"):]
    return "book_ticker" if norm in BOOK_TICKER_ENDPOINTS else "general"


def _parse_pacer_state(raw: str) -> tuple[int, int, int, int, int]:
    parts = [p for p in raw.strip().split() if p.isdigit()]
    bg_next = int(parts[0]) if len(parts) >= 1 else 0
    fg_until = int(parts[1]) if len(parts) >= 2 else 0
    fg_next = int(parts[2]) if len(parts) >= 3 else 0
    a1_milli = min(BOOK_TICKER_CAP_MILLI, int(parts[3])) if len(parts) >= 4 else BOOK_TICKER_CAP_MILLI
    a1_ts = int(parts[4]) if len(parts) >= 5 else 0
    return bg_next, fg_until, fg_next, a1_milli, a1_ts


def _refill_a1_milli(a1_milli: int, a1_ts: int, target_ms: int) -> tuple[int, int]:
    if a1_ts <= 0:
        return min(BOOK_TICKER_CAP_MILLI, max(0, a1_milli)), target_ms
    if target_ms <= a1_ts:
        return min(BOOK_TICKER_CAP_MILLI, max(0, a1_milli)), a1_ts
    delta_ms = target_ms - a1_ts
    gained = (delta_ms * BOOK_TICKER_REFILL_MILLI_PER_SEC) // 1000
    return min(BOOK_TICKER_CAP_MILLI, max(0, a1_milli) + gained), target_ms


def foreground_active(path: str | Path | None = None, *, now_ms: int | None = None) -> bool:
    """Best-effort read-only check of whether the foreground lane recently claimed a pacer window."""
    target = resolve_path(path)
    if target is None:
        return False
    slot_path = _pacer_lock_path(target)
    now = _now_ms(now_ms)
    if _fcntl is None:
        st = _LOCAL_SLOT_STATE.get(str(slot_path))
        fg_until = st[1] if st else 0
        return fg_until > now
    try:
        raw = slot_path.read_bytes()[:160].decode("utf-8", errors="ignore")
    except OSError:
        return False
    _bg, fg_until, _fg, _a1, _a1ts = _parse_pacer_state(raw)
    return now < fg_until <= now + 30_000


def bucket_available(path: str | Path | None = None, *, now_ms: int | None = None) -> float:
    """Best-effort read-only view of available shared book_ticker tokens in [0.0, 4.0]."""
    target = resolve_path(path)
    if target is None:
        return BOOK_TICKER_CAP_MILLI / 1000.0
    slot_path = _pacer_lock_path(target)
    now = _now_ms(now_ms)
    if _fcntl is None:
        st = _LOCAL_SLOT_STATE.get(str(slot_path))
        if not st:
            return BOOK_TICKER_CAP_MILLI / 1000.0
        a1_milli = st[3] if len(st) >= 4 else BOOK_TICKER_CAP_MILLI
        a1_ts = st[4] if len(st) >= 5 else 0
    else:
        try:
            raw = slot_path.read_bytes()[:160].decode("utf-8", errors="ignore")
        except OSError:
            return BOOK_TICKER_CAP_MILLI / 1000.0
        _, _, _, a1_milli, a1_ts = _parse_pacer_state(raw)
    cur_milli, _ = _refill_a1_milli(a1_milli, a1_ts, now)
    return round(cur_milli / 1000.0, 3)


def reserve_slot(
    path: str | Path | None = None,
    *,
    min_interval_s: float = 1.05,
    max_wait_s: float = 15.0,
    priority: str = "background",
    yield_bg_ms: int = 2_000,
    bucket: str | None = None,
    method: str | None = None,
    now_ms: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> float:
    """Reserve a cross-process Deribit public-API pacing slot next to the cooldown file.

    Endpoints in ``bucket="book_ticker"`` share Deribit's strict IP limit (1 req/s, burst 5),
    bounded to cap=4.0 tokens at 0.80 req/s refill with a 2.0-token foreground reserve.
    Non-matching endpoints (``bucket="general"``; 20 req/s pool) never drain ``book_ticker``
    tokens or trigger background yield against ``book_ticker``.
    """
    eff_bucket = (
        bucket_for_method(method)
        if (bucket is None and method is not None)
        else ("general" if str(bucket or "book_ticker").strip().lower() == "general" else "book_ticker")
    )
    is_fg = _normalize_lane(priority) == "foreground"
    interval_ms = int(round(max(0.0, float(min_interval_s)) * 1000.0))
    if eff_bucket == "general":
        gap_s = min(0.05, max(0.0, float(min_interval_s))) if interval_ms > 0 else 0.0
        if gap_s <= 0.0:
            return 0.0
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
            sleep(wait_g)
        return wait_g

    yield_ms = max(0, int(yield_bg_ms))
    target = resolve_path(path)
    if target is None or (not is_fg and interval_ms <= 0):
        return 0.0
    slot_path = _pacer_lock_path(target)
    cap_ms = int(round(max(1.0, float(max_wait_s)) * 1000.0))
    wait_ms = 0

    def _compute(
        bg_next: int, fg_until: int, fg_next: int, a1_milli: int, a1_ts: int, now: int
    ) -> tuple[int, int, int, int, int, int]:
        # Guard against stale future timestamps from clock jumps or runaway queues.
        if bg_next > now + cap_ms + interval_ms:
            bg_next = now
        if fg_until > now + max(cap_ms, yield_ms + 5_000):
            fg_until = now
        if fg_next > now + cap_ms + interval_ms:
            fg_next = now
        cur_milli, cur_ts = _refill_a1_milli(a1_milli, a1_ts, now)
        if is_fg:
            # Foreground deals must meet tight <2s skew and <5s book-age SLAs; never stall on background's token bucket.
            # Drain tokens down to 0 and advance fg_until so background absorbs all post-burst refill wait.
            granted = max(now, fg_next) if interval_ms > 0 else now
            w = max(0, granted - now)
            w_eff = min(w, cap_ms)
            granted_eff = now + w_eff
            toks_at_grant, _ = _refill_a1_milli(cur_milli, cur_ts, granted_eff)
            new_a1 = max(0, toks_at_grant - 1_000)
            new_a1_ts = max(cur_ts, granted_eff)
            new_fg_next = granted_eff + interval_ms if interval_ms > 0 else fg_next
            new_fg_until = max(fg_until, granted_eff + yield_ms)
            new_bg_next = max(bg_next, new_fg_until)
            return w_eff, new_bg_next, new_fg_until, new_fg_next, new_a1, new_a1_ts

        req_floor = 1_000 + BOOK_TICKER_FG_RESERVE_MILLI
        refill_wait = (
            ((req_floor - cur_milli) * 1000 + BOOK_TICKER_REFILL_MILLI_PER_SEC - 1) // BOOK_TICKER_REFILL_MILLI_PER_SEC
            if cur_milli < req_floor
            else 0
        )
        token_ready_at = max(now, cur_ts) + refill_wait
        lane_at = max(now, bg_next, fg_until)
        granted = max(lane_at, token_ready_at)
        w = max(0, granted - now)
        w_eff = min(w, cap_ms)
        granted_eff = now + w_eff
        toks_at_grant, grant_ts = _refill_a1_milli(cur_milli, cur_ts, granted_eff)
        new_a1 = max(0, toks_at_grant - 1_000)
        new_a1_ts = max(grant_ts, granted_eff)
        new_bg_next = min(granted_eff + interval_ms, now + cap_ms + interval_ms)
        return w_eff, new_bg_next, fg_until, fg_next, new_a1, new_a1_ts

    if _fcntl is not None:
        try:
            slot_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(slot_path), os.O_CREAT | os.O_RDWR, 0o664)
            try:
                try:
                    os.chmod(slot_path, 0o664)
                except OSError:
                    pass
                if not _try_flock_ex(lock_fd_inner := fd, timeout_s=0.5):
                    return 0.0
                try:
                    raw = os.pread(lock_fd_inner, 160, 0).decode("utf-8", errors="ignore")
                    bg_next, fg_until, fg_next, a1_milli, a1_ts = _parse_pacer_state(raw)
                    now = _now_ms(now_ms)
                    wait_ms, new_bg, new_fg_until, new_fg_next, new_a1, new_a1_ts = _compute(
                        bg_next, fg_until, fg_next, a1_milli, a1_ts, now
                    )
                    os.ftruncate(lock_fd_inner, 0)
                    os.pwrite(
                        lock_fd_inner,
                        f"{new_bg} {new_fg_until} {new_fg_next} {new_a1} {new_a1_ts}\n".encode("ascii"),
                        0,
                    )
                finally:
                    _fcntl.flock(lock_fd_inner, _fcntl.LOCK_UN)
            finally:
                os.close(fd)
        except OSError:
            return 0.0
    else:
        key = str(slot_path)
        with _LOCAL_SLOT_LOCK:
            now = _now_ms(now_ms)
            st = _LOCAL_SLOT_STATE.get(key)
            if st and len(st) >= 5:
                bg_next, fg_until, fg_next, a1_milli, a1_ts = st[0], st[1], st[2], st[3], st[4]
            elif st:
                bg_next, fg_until, fg_next, a1_milli, a1_ts = st[0], st[1], st[2], BOOK_TICKER_CAP_MILLI, 0
            else:
                bg_next, fg_until, fg_next, a1_milli, a1_ts = 0, 0, 0, BOOK_TICKER_CAP_MILLI, 0
            wait_ms, new_bg, new_fg_until, new_fg_next, new_a1, new_a1_ts = _compute(
                bg_next, fg_until, fg_next, a1_milli, a1_ts, now
            )
            _LOCAL_SLOT_STATE[key] = (new_bg, new_fg_until, new_fg_next, new_a1, new_a1_ts)
    if wait_ms > 0:
        wait_s = min(wait_ms / 1000.0, max(0.0, float(max_wait_s)))
        if wait_s > 0:
            sleep(wait_s)
        return wait_s
    return 0.0

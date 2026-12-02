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


def _read_single_cooldown(target: Path | None, *, now: int) -> dict[str, Any] | None:
    if target is None or not target.is_file():
        return None
    try:
        raw = target.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    until = data.get("cooldown_until_ms")
    if isinstance(until, bool) or not isinstance(until, int):
        return None
    if until <= now or until > now + MAX_COOLDOWN_MS + 60_000:
        return None
    return {
        "schema": SCHEMA,
        "cooldown_until_ms": until,
        "remaining_ms": until - now,
        "source": str(data.get("source") or ""),
        "reason": str(data.get("reason") or "DERIBIT_HTTP_429"),
        "updated_at_ms": data.get("updated_at_ms"),
    }


def read_cooldown(
    path: str | Path | None = None, *, now_ms: int | None = None
) -> dict[str, Any] | None:
    """Return active cooldown metadata if unexpired, else ``None``."""
    now = _now_ms(now_ms)
    if path is not None:
        return _read_single_cooldown(resolve_path(path), now=now)
    candidates: list[Path] = []
    primary = resolve_path()
    if primary is not None:
        candidates.append(primary)
    for ro_path in resolve_readonly_paths():
        if ro_path not in candidates:
            candidates.append(ro_path)
    best: dict[str, Any] | None = None
    for cand in candidates:
        item = _read_single_cooldown(cand, now=now)
        if item is not None and (best is None or item["cooldown_until_ms"] > best["cooldown_until_ms"]):
            best = item
    return best


def remaining_ms(path: str | Path | None = None, *, now_ms: int | None = None) -> int:
    """Return remaining cooldown milliseconds, or ``0`` when inactive/unset."""
    active = read_cooldown(path, now_ms=now_ms)
    return int(active["remaining_ms"]) if active is not None else 0


def record_cooldown(
    path: str | Path | None = None,
    *,
    cooldown_until_ms: int,
    source: str,
    reason: str = "DERIBIT_HTTP_429",
    now_ms: int | None = None,
) -> dict[str, Any] | None:
    """Atomically record or extend a shared Deribit cooldown deadline."""
    target = resolve_path(path)
    if target is None:
        return None
    now = _now_ms(now_ms)
    capped_until = min(int(cooldown_until_ms), now + MAX_COOLDOWN_MS)
    if capped_until <= now:
        return None
    existing = read_cooldown(target, now_ms=now)
    effective_until = capped_until
    if existing is not None:
        effective_until = min(
            max(int(existing["cooldown_until_ms"]), capped_until),
            now + MAX_COOLDOWN_MS,
        )
    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "cooldown_until_ms": effective_until,
        "source": str(source),
        "reason": str(reason),
        "updated_at_ms": now,
    }
    tmp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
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
    return {**payload, "remaining_ms": effective_until - now}


def _parse_pacer_state(raw: str) -> tuple[int, int, int]:
    parts = [p for p in raw.strip().split() if p.isdigit()]
    if len(parts) >= 3:
        return int(parts[0]), int(parts[1]), int(parts[2])
    if len(parts) == 2:
        return int(parts[0]), int(parts[1]), 0
    if len(parts) == 1:
        return int(parts[0]), 0, 0
    return 0, 0, 0


def reserve_slot(
    path: str | Path | None = None,
    *,
    min_interval_s: float = 1.05,
    max_wait_s: float = 15.0,
    priority: str = "background",
    yield_bg_ms: int = 2_000,
    now_ms: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> float:
    """Reserve a cross-process Deribit public-API pacing slot next to the cooldown file.

    Two lanes prevent background loops (signal_producer 32-ticker sweep, research_archive,
    background discovery/expiry_gamma) from queueing formal deal/quote/lock requests:
    - ``priority="foreground"``: NEVER waits behind ``bg_next_ms``; enforces only a tiny
      foreground spacing (``min_interval_s``) and advances ``fg_until_ms`` so background
      callers yield cleanly for ``yield_bg_ms``.
    - ``priority="background"``: paces background requests across processes by
      ``min_interval_s`` and yields whenever ``fg_until_ms > now``.

    Returns seconds waited (0.0 when disabled or uncontended). Fails open on OSError
    so isolated tests and restricted sandboxes are never blocked.
    """
    is_fg = str(priority or "background").lower() in {"foreground", "high", "formal", "quote"}
    interval_ms = int(round(max(0.0, float(min_interval_s)) * 1000.0))
    yield_ms = max(0, int(yield_bg_ms))
    target = resolve_path(path)
    if target is None or (not is_fg and interval_ms <= 0):
        return 0.0
    slot_path = target.with_name(f".{target.name}.pacer")
    cap_ms = int(round(max(1.0, float(max_wait_s)) * 1000.0))
    wait_ms = 0

    def _compute(bg_next: int, fg_until: int, fg_next: int, now: int) -> tuple[int, int, int, int]:
        # Guard against stale future timestamps from clock jumps or runaway queues.
        if bg_next > now + cap_ms + interval_ms:
            bg_next = now
        if fg_until > now + max(cap_ms, yield_ms + 5_000):
            fg_until = now
        if fg_next > now + cap_ms + interval_ms:
            fg_next = now
        if is_fg:
            granted = max(now, fg_next) if interval_ms > 0 else now
            w = max(0, granted - now)
            new_fg_next = granted + interval_ms if interval_ms > 0 else fg_next
            new_fg_until = max(fg_until, granted + yield_ms)
            new_bg_next = max(bg_next, new_fg_until)
            return w, new_bg_next, new_fg_until, new_fg_next
        granted = max(now, bg_next, fg_until)
        w = max(0, granted - now)
        new_bg_next = min(granted + interval_ms, now + cap_ms + interval_ms)
        return w, new_bg_next, fg_until, fg_next

    if _fcntl is not None:
        try:
            slot_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(slot_path), os.O_CREAT | os.O_RDWR, 0o664)
            try:
                try:
                    os.chmod(slot_path, 0o664)
                except OSError:
                    pass
                _fcntl.flock(fd, _fcntl.LOCK_EX)
                try:
                    raw = os.pread(fd, 128, 0).decode("utf-8", errors="ignore")
                    bg_next, fg_until, fg_next = _parse_pacer_state(raw)
                    now = _now_ms(now_ms)
                    wait_ms, new_bg, new_fg_until, new_fg_next = _compute(bg_next, fg_until, fg_next, now)
                    os.ftruncate(fd, 0)
                    os.pwrite(fd, f"{new_bg} {new_fg_until} {new_fg_next}\n".encode("ascii"), 0)
                finally:
                    _fcntl.flock(fd, _fcntl.LOCK_UN)
            finally:
                os.close(fd)
        except OSError:
            return 0.0
    else:
        key = str(slot_path)
        with _LOCAL_SLOT_LOCK:
            now = _now_ms(now_ms)
            bg_next, fg_until, fg_next = _LOCAL_SLOT_STATE.get(key, (0, 0, 0))
            wait_ms, new_bg, new_fg_until, new_fg_next = _compute(bg_next, fg_until, fg_next, now)
            _LOCAL_SLOT_STATE[key] = (new_bg, new_fg_until, new_fg_next)
    if wait_ms > 0:
        wait_s = min(wait_ms / 1000.0, max(0.0, float(max_wait_s)))
        if wait_s > 0:
            sleep(wait_s)
        return wait_s
    return 0.0

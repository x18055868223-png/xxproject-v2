"""Pure option responsibility boundary and BTC index path math (zero external imports)."""
from __future__ import annotations

import math
from typing import Any, Mapping, Sequence


def number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def responsibility_zone(index: float, contract: Mapping[str, Any]) -> str:
    short, long = contract["short_strike_usd"], contract["long_strike_usd"]
    direction = -1 if contract["side"] == "put" else 1
    if index == short:
        return "正处短腿边界"
    if index == long:
        return "正处保护腿边界"
    if direction * (index - short) < 0:
        return "在责任区外"
    return "已越过保护腿" if direction * (index - long) > 0 else "在责任区内（短腿与保护腿之间）"


def responsibility_trace(points: Sequence[tuple[int, float]], side: str, short: float) -> dict[str, Any]:
    """Strict inside episodes; a touch neither enters nor returns outside.

    Caller supplies a continuous, time-cut series. An episode already open at the
    left edge has no known entry time. No full-window extreme stands in for it.
    """
    direction = -1 if side == "put" else 1
    episodes: list[dict[str, Any]] = []
    active: dict[str, Any] | None = None
    previous: int | None = None
    touches: list[int] = []
    for t, p in points:
        depth = direction * (p - short)
        state = 1 if depth > 0 else -1 if depth < 0 else 0
        if state == 0:
            touches.append(t)
        if state == 1:
            if active is None:
                active = {
                    "entered_ms": t if previous is not None and previous <= 0 else None,
                    "observed_from_ms": t,
                    "peak_ms": t,
                    "peak_price": p,
                    "depth_usd": depth,
                    "returned_ms": None,
                }
            if depth >= active["depth_usd"]:
                active.update(peak_ms=t, peak_price=p, depth_usd=depth)
        elif state == -1 and active is not None:
            active["returned_ms"] = t
            episodes.append(active)
            active = None
        if state or previous is None:
            previous = state
    if active is not None:
        episodes.append(active)
    return {"episodes": episodes, "touches": touches}

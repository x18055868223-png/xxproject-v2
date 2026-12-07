"""Thin foreground Deribit public market REST client with lane-isolated cooldown.

Never imports Workbench, LockedCandidateStore, ResearchArchive, or SignalLLMReview.
"""
from __future__ import annotations

import http.client
import json
import math
import ssl
import time
from decimal import Decimal
from typing import Any, Mapping
from urllib.parse import urlencode, urlparse

try:
    from . import astra_deribit_cooldown_v1 as cooldown
except ImportError:
    import astra_deribit_cooldown_v1 as cooldown


MAINNET_BASE_URL = "https://www.deribit.com"
TESTNET_BASE_URL = "https://test.deribit.com"


class PublicRateLimitError(RuntimeError):
    def __init__(self, message: str, *, retry_after_ms: int | None = None) -> None:
        super().__init__(message)
        self.retry_after_ms = retry_after_ms


class DeribitPublicClient:
    """Short-timeout HTTP/HTTPS client using foreground cooldown & pacer lanes."""

    def __init__(
        self,
        base_url: str = MAINNET_BASE_URL,
        *,
        timeout_s: float = 4.0,
        cooldown_path: str | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        parsed = urlparse(base_url.strip())
        self._scheme = parsed.scheme.lower()
        self._host = parsed.hostname or "www.deribit.com"
        self._port = parsed.port or (443 if self._scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        self._timeout_s = max(0.5, float(timeout_s))
        self._cooldown_path = cooldown_path
        self._ssl_ctx = ssl_context

    def _raw_get(self, method: str, params: Mapping[str, Any] | None = None) -> Any:
        now_ms = int(time.time() * 1000)
        rem_ms = cooldown.remaining_ms(self._cooldown_path, now_ms=now_ms, lane="foreground")
        if rem_ms > 0:
            raise PublicRateLimitError(f"foreground_cooldown_active:{rem_ms}ms", retry_after_ms=rem_ms)
        cooldown.reserve_slot(self._cooldown_path, min_interval_s=0.15, max_wait_s=5.0, priority="foreground")

        qs = urlencode(
            {
                k: json.dumps(v).lower() if isinstance(v, bool) else v
                for k, v in (params or {}).items()
                if v is not None
            }
        )
        path = f"{self._base_path}/api/v2/{method}"
        if qs:
            path = f"{path}?{qs}"
        conn: http.client.HTTPConnection | None = None
        try:
            if self._scheme == "https":
                conn = http.client.HTTPSConnection(
                    self._host, self._port, timeout=self._timeout_s, context=self._ssl_ctx
                )
            else:
                conn = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout_s)
            conn.request("GET", path, headers={"Accept": "application/json", "Connection": "close"})
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            if resp.status == 429:
                ra = resp.getheader("Retry-After")
                try:
                    ra_ms = int(float(ra) * 1000.0) if ra is not None else 15_000
                except (ValueError, TypeError):
                    ra_ms = 15_000
                cooldown.record_cooldown(
                    self._cooldown_path,
                    cooldown_until_ms=int(time.time() * 1000) + max(1_000, ra_ms),
                    source="deribit_public_foreground",
                    reason="DERIBIT_HTTP_429",
                    lane="foreground",
                )
                raise PublicRateLimitError("deribit_http_429", retry_after_ms=ra_ms)
            if resp.status >= 400:
                raise RuntimeError(f"deribit_http_{resp.status}:{raw[:200]}")
            payload = json.loads(raw)
            if isinstance(payload, Mapping) and payload.get("error"):
                raise RuntimeError(f"deribit_rpc_error:{payload['error']}")
            return payload.get("result") if isinstance(payload, Mapping) else payload
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def get_server_time_ms(self) -> int:
        return int(self._raw_get("public/get_time"))

    def get_index_price(self, index_name: str = "btc_usd") -> Decimal:
        res = self._raw_get("public/get_index_price", {"index_name": index_name}) or {}
        return Decimal(str(res["index_price"]))

    def get_instruments(self, *, currency: str = "BTC", kind: str = "option", expired: bool = False) -> list[dict[str, Any]]:
        res = self._raw_get("public/get_instruments", {"currency": currency, "kind": kind, "expired": expired})
        return list(res) if isinstance(res, list) else []

    def get_order_book(self, instrument_name: str, *, depth: int = 5) -> dict[str, Any]:
        res = self._raw_get("public/get_order_book", {"instrument_name": instrument_name, "depth": int(depth)})
        return dict(res) if isinstance(res, Mapping) else {}

    def get_index_chart_data(self, index_name: str = "btc_usd", range_name: str = "1d") -> tuple[tuple[int, float], ...]:
        res = self._raw_get("public/get_index_chart_data", {"index_name": index_name, "range": range_name})
        rows = res.get("data") if isinstance(res, Mapping) else res
        if not isinstance(rows, list):
            return ()
        out: list[tuple[int, float]] = []
        for row in rows:
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                t_raw, p_raw = row[0], row[1]
                if isinstance(t_raw, bool) or isinstance(p_raw, bool):
                    continue
                if isinstance(t_raw, int):
                    t_val = t_raw
                elif isinstance(t_raw, float) and math.isfinite(t_raw) and t_raw.is_integer():
                    t_val = int(t_raw)
                else:
                    continue
                if t_val <= 0:
                    continue
                try:
                    p_val = float(p_raw)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(p_val) or p_val <= 0:
                    continue
                out.append((t_val, p_val))
        return tuple(out)

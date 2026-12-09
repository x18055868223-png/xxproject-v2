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
        self.is_rate_limit = True
        self.code = "DERIBIT_HTTP_429"
        self.status = 429


class DeribitPublicClient:
    """Short-timeout HTTP/HTTPS client using foreground cooldown & pacer lanes."""

    def __init__(
        self,
        base_url: str = MAINNET_BASE_URL,
        *,
        timeout_s: float = 4.0,
        cooldown_path: str | None = None,
        ssl_context: ssl.SSLContext | None = None,
        min_interval_s: float = 0.15,
    ) -> None:
        parsed = urlparse(base_url.strip())
        self._scheme = parsed.scheme.lower()
        self._host = parsed.hostname or "www.deribit.com"
        self._port = parsed.port or (443 if self._scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        self._timeout_s = max(0.5, float(timeout_s))
        self._cooldown_path = cooldown_path
        self._ssl_ctx = ssl_context
        self._min_interval_s = max(0.0, float(min_interval_s))
        self._instruments_cache: dict[tuple[str, str, bool], tuple[float, list[dict[str, Any]]]] = {}

    def reserve_book_pair(self, *, max_wait_s: float = 10.0, yield_bg_ms: int = 5_000) -> float:
        """Atomically reserve 2 foreground Pool A1 tokens so paired leg quotes stay within <1.5s skew."""
        now_ms = int(time.time() * 1000)
        rem_ms = cooldown.remaining_ms(self._cooldown_path, now_ms=now_ms, lane="foreground")
        if rem_ms > 0:
            raise PublicRateLimitError(f"foreground_cooldown_active:{rem_ms}ms", retry_after_ms=rem_ms)
        return cooldown.reserve_slot(
            self._cooldown_path,
            min_interval_s=0.0,
            max_wait_s=max_wait_s,
            priority="foreground",
            yield_bg_ms=yield_bg_ms,
            bucket="book_ticker",
            tokens=2,
        )

    def _raw_get(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        min_interval_s: float | None = None,
        pre_reserved: bool = False,
        max_wait_s: float = 10.0,
    ) -> Any:
        now_ms = int(time.time() * 1000)
        rem_ms = cooldown.remaining_ms(self._cooldown_path, now_ms=now_ms, lane="foreground")
        if rem_ms > 0:
            raise PublicRateLimitError(f"foreground_cooldown_active:{rem_ms}ms", retry_after_ms=rem_ms)
        bucket = cooldown.bucket_for_method(method)
        eff_interval = self._min_interval_s if min_interval_s is None else max(0.0, float(min_interval_s))
        if not pre_reserved:
            cooldown.reserve_slot(
                self._cooldown_path,
                min_interval_s=eff_interval,
                max_wait_s=max_wait_s,
                priority="foreground",
                yield_bg_ms=4_000 if bucket == "book_ticker" else 2_500,
                bucket=bucket,
            )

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
                err = payload["error"]
                if isinstance(err, Mapping) and (
                    err.get("code") == 10028 or "too_many_requests" in str(err.get("message") or "").lower()
                ):
                    cooldown.record_cooldown(
                        self._cooldown_path,
                        cooldown_until_ms=int(time.time() * 1000) + 15_000,
                        source="deribit_public_foreground",
                        reason="DERIBIT_HTTP_429",
                        lane="foreground",
                    )
                    raise PublicRateLimitError("deribit_rpc_10028_too_many_requests", retry_after_ms=15_000)
                raise RuntimeError(f"deribit_rpc_error:{err}")
            res = payload.get("result") if isinstance(payload, Mapping) else payload
            if str(method).lstrip("/").lower() == "public/get_instruments" and isinstance(res, list):
                p = params or {}
                cache_key = (str(p.get("currency") or "BTC"), str(p.get("kind") or "option"), bool(p.get("expired", False)))
                self._instruments_cache[cache_key] = (
                    time.monotonic(),
                    [dict(r) for r in res if isinstance(r, Mapping)],
                )
            return res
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

    def get_instruments(
        self,
        *,
        currency: str = "BTC",
        kind: str = "option",
        expired: bool = False,
        max_age_s: float = 60.0,
    ) -> list[dict[str, Any]]:
        key = (str(currency), str(kind), bool(expired))
        if max_age_s > 0.0:
            cached = self._instruments_cache.get(key)
            if cached is not None and 0.0 <= (time.monotonic() - cached[0]) <= max_age_s:
                return [dict(r) for r in cached[1]]
        res = self._raw_get("public/get_instruments", {"currency": currency, "kind": kind, "expired": expired})
        return list(res) if isinstance(res, list) else []

    def get_instrument(self, instrument_name: str) -> dict[str, Any]:
        res = self._raw_get("public/get_instrument", {"instrument_name": instrument_name})
        return dict(res) if isinstance(res, Mapping) else {}

    def get_order_book(self, instrument_name: str, *, depth: int = 5) -> dict[str, Any]:
        res = self._raw_get("public/get_order_book", {"instrument_name": instrument_name, "depth": int(depth)})
        return dict(res) if isinstance(res, Mapping) else {}

    def get_book_summary_by_currency(self, *, currency: str = "BTC", kind: str = "option") -> list[dict[str, Any]]:
        res = self._raw_get("public/get_book_summary_by_currency", {"currency": currency, "kind": kind})
        return [dict(r) for r in res if isinstance(r, Mapping)] if isinstance(res, list) else []

    def get_tradingview_chart_data(
        self,
        *,
        instrument_name: str = "BTC-PERPETUAL",
        resolution: str = "60",
        start_timestamp: int,
        end_timestamp: int,
    ) -> dict[str, Any]:
        res = self._raw_get(
            "public/get_tradingview_chart_data",
            {
                "instrument_name": instrument_name,
                "resolution": resolution,
                "start_timestamp": int(start_timestamp),
                "end_timestamp": int(end_timestamp),
            },
        )
        return dict(res) if isinstance(res, Mapping) else {}

    def get_volatility_index_data(
        self,
        *,
        currency: str = "BTC",
        start_timestamp: int,
        end_timestamp: int,
        resolution: str = "60",
    ) -> dict[str, Any]:
        res = self._raw_get(
            "public/get_volatility_index_data",
            {
                "currency": currency,
                "start_timestamp": int(start_timestamp),
                "end_timestamp": int(end_timestamp),
                "resolution": str(resolution),
            },
        )
        return dict(res) if isinstance(res, Mapping) else {}

    def get_delivery_prices(
        self,
        index_name: str = "btc_usd",
        *,
        start_timestamp: int,
        end_timestamp: int,
        count: int = 10,
    ) -> dict[str, Any]:
        res = self._raw_get(
            "public/get_delivery_prices",
            {
                "index_name": index_name,
                "start_timestamp": int(start_timestamp),
                "end_timestamp": int(end_timestamp),
                "count": int(count),
            },
        )
        return dict(res) if isinstance(res, Mapping) else {}

    def expiry_gamma_get_json(self, url: str, params: Mapping[str, Any]) -> dict[str, Any]:
        """Adapter for `astra_expiry_gamma_v1.collect()` over the foreground client."""
        parsed = urlparse(str(url).strip())
        path = parsed.path
        if "/api/v2/" in path:
            method = path.split("/api/v2/", 1)[1].lstrip("/")
        else:
            method = path.lstrip("/")
        if not method.startswith("public/"):
            raise ValueError(f"unsupported_deribit_public_method:{method!r}")
        res = self._raw_get(method, params)
        return {"result": res}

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

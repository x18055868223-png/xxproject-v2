"""Single-writer live execution coordinator, Keep-Alive Deribit adapter, P5 bridge, and admin control socket."""

from __future__ import annotations

import argparse
from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal, DecimalException
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import shutil
import socket
import socketserver
import ssl
import struct
import threading
import time
from typing import Any, Callable, Mapping, Protocol, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse

if __package__:
    from . import astra_decision_seal_v1 as decision_seal
    from . import astra_player_condition_v1 as player_condition
    from .astra_exec_contracts_v1 import (
        ALLOWED_MODES,
        BEHAVIOR_SPEC_VERSION,
        D,
        ONE,
        SAT,
        ZERO,
        ActionType,
        BookQuote,
        BookStatus,
        CapitalAuthorization,
        CommandStatus,
        EpisodeState,
        ExecCommand,
        ExecConfig,
        ExchangeFacts,
        ExchangeOrder,
        ExchangePosition,
        InstrumentSpec,
        LifecyclePhase,
        OrderReconcileProbe,
        P5DecisionContract,
        TxLogEntry,
        VenueTrade,
        ceil_1e8,
        collect_episode_venue_ledgers,
        compute_contract_hash,
        contract_hash_for_contract,
        compute_margin_and_cash_requirements,
        conservative_split_buy_outlay_btc,
        dataclass_to_jsonable,
        dec_str,
        facts_clock_skew_ms,
        is_designated_mainnet_spm_single_episode_scope,
        load_entry_diag_from_evidence,
        make_order_label,
        matches_episode_future,
        opt_dec,
        quant_qty,
        resolve_configured_qty_btc,
        short_mark_from_book,
        sweep_ask_price,
    )
    from .astra_exec_policy_v1 import (
        _book_fresh_ok,
        _entry_capital_and_margin_ok,
        check_new_exposure_permission,
        classify_p5_revoke_for_episode,
        mechanical_condition_active,
        evaluate_step,
    )
    from .astra_exec_store_v1 import ExecutionStore
else:
    import astra_decision_seal_v1 as decision_seal
    import astra_player_condition_v1 as player_condition
    from astra_exec_contracts_v1 import (
        ALLOWED_MODES,
        BEHAVIOR_SPEC_VERSION,
        D,
        ONE,
        SAT,
        ZERO,
        ActionType,
        BookQuote,
        BookStatus,
        CapitalAuthorization,
        CommandStatus,
        EpisodeState,
        ExecCommand,
        ExecConfig,
        ExchangeFacts,
        ExchangeOrder,
        ExchangePosition,
        InstrumentSpec,
        LifecyclePhase,
        OrderReconcileProbe,
        P5DecisionContract,
        TxLogEntry,
        VenueTrade,
        ceil_1e8,
        collect_episode_venue_ledgers,
        compute_contract_hash,
        contract_hash_for_contract,
        compute_margin_and_cash_requirements,
        conservative_split_buy_outlay_btc,
        dataclass_to_jsonable,
        dec_str,
        facts_clock_skew_ms,
        is_designated_mainnet_spm_single_episode_scope,
        load_entry_diag_from_evidence,
        make_order_label,
        matches_episode_future,
        opt_dec,
        quant_qty,
        resolve_configured_qty_btc,
        short_mark_from_book,
        sweep_ask_price,
    )
    from astra_exec_policy_v1 import (
        _book_fresh_ok,
        _entry_capital_and_margin_ok,
        check_new_exposure_permission,
        classify_p5_revoke_for_episode,
        mechanical_condition_active,
        evaluate_step,
    )
    from astra_exec_store_v1 import ExecutionStore

SCHEMA = "astra_exec_coordinator@1.2.0"
STATUS_SCHEMA = "astra_exec_status@1.0.0"
REJECTS_LEDGER_SCHEMA = "astra_exec_hand_admission_rejects@1.0.0"
POST_SETTLE_TX_RECONCILE_WINDOW_MS = 2 * 3_600_000
POST_SETTLE_TX_RECONCILE_INTERVAL_MS = 15 * 60_000
POST_SETTLE_TX_CATCHUP_LOOKBACK_MS = 48 * 3_600_000
TESTNET_BASE_URL = "https://test.deribit.com"
MAINNET_BASE_URL = "https://www.deribit.com"
DEFAULT_SUBACCOUNT_CURRENCY = "BTC"
_VALID_LINK_STATES = {"SHADOW_LOCK_CREATED", "ALREADY_LINKED", "DIRECT_SEALED"}
_BACKOFF_SCHEDULE_S = (2, 4, 8, 15)


class VenueTransportError(RuntimeError):
    """Raised on exchange transport / API / rate-limit failure."""

    def __init__(
        self,
        code: str | int,
        message: str,
        *,
        retry_after_ms: int | None = None,
        raw_error: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(f"{code}: {message}")
        self.code = str(code)
        self.message = message
        self.retry_after_ms = retry_after_ms
        self.raw_error = dict(raw_error) if isinstance(raw_error, Mapping) else None


EVIDENCE_SCHEMA = "astra_exec_critical_evidence@1.0.0"


def _serialize_book_evidence(book: BookQuote | None) -> dict[str, Any] | None:
    if book is None:
        return None
    return {
        "instrument_name": book.instrument_name,
        "status": book.status.value,
        "bid_price": dec_str(book.bid_price) if book.bid_price is not None else None,
        "bid_amount": dec_str(book.bid_amount),
        "ask_price": dec_str(book.ask_price) if book.ask_price is not None else None,
        "ask_amount": dec_str(book.ask_amount),
        "mark_price": dec_str(book.mark_price) if book.mark_price is not None else None,
        "min_price": dec_str(book.min_price) if book.min_price is not None else None,
        "max_price": dec_str(book.max_price) if book.max_price is not None else None,
        "timestamp_ms": book.timestamp_ms,
        "fetched_at_ms": book.fetched_at_ms,
        "bids": [[dec_str(px), dec_str(sz)] for px, sz in book.bids],
        "asks": [[dec_str(px), dec_str(sz)] for px, sz in book.asks],
    }


def _snapshot_facts_evidence(facts: ExchangeFacts | None) -> dict[str, Any]:
    missing: list[str] = []
    if facts is None:
        return {
            "asof_ms": None,
            "server_time_ms": None,
            "api_error": None,
            "books": {"short": None, "long": None},
            "account": None,
            "positions": None,
            "open_orders": None,
            "evidence_missing": ["facts", "short_book", "long_book", "account", "positions", "open_orders"],
        }
    short_book = _serialize_book_evidence(facts.short_book)
    long_book = _serialize_book_evidence(facts.long_book)
    if short_book is None:
        missing.append("short_book")
    if long_book is None:
        missing.append("long_book")
    account = {
        "margin_model": facts.margin_model,
        "portfolio_margining_enabled": facts.portfolio_margining_enabled,
        "balance_btc": dec_str(facts.balance_btc) if facts.balance_btc is not None else None,
        "equity_btc": dec_str(facts.equity_btc),
        "available_funds_btc": dec_str(facts.available_funds_btc),
        "initial_margin_btc": dec_str(facts.initial_margin_btc),
        "maintenance_margin_btc": dec_str(facts.maintenance_margin_btc),
        "spot_usd": dec_str(facts.spot_usd),
    }
    positions = [
        {
            "instrument_name": p.instrument_name,
            "kind": p.kind,
            "size": dec_str(p.size),
            "average_price": dec_str(p.average_price) if p.average_price is not None else None,
            "mark_price": dec_str(p.mark_price) if p.mark_price is not None else None,
        }
        for p in facts.positions
        if p.size != ZERO
    ]
    open_orders = [
        {
            "order_id": o.order_id,
            "label": o.label,
            "instrument_name": o.instrument_name,
            "direction": o.direction,
            "amount": dec_str(o.amount),
            "filled_amount": dec_str(o.filled_amount),
            "price": dec_str(o.price),
            "order_state": o.order_state,
            "time_in_force": o.time_in_force,
        }
        for o in facts.open_orders
    ]
    return {
        "asof_ms": facts.asof_ms,
        "server_time_ms": facts.server_time_ms,
        "api_error": facts.api_error,
        "books": {"short": short_book, "long": long_book},
        "account": account,
        "positions": positions,
        "open_orders": open_orders,
        "evidence_missing": missing,
    }


class CriticalEventEvidenceRecorder:
    """Best-effort, non-blocking append-only JSONL recorder for critical execution evidence.

    Writes monthly files under `<execution_dir>/evidence/exec_evidence-YYYY-MM.jsonl` outside routine
    log retention so entry, M1/P5 triggers, TP/RX/LX submits/fills, and abnormal exits retain raw
    orderbook and account receipts without ever blocking or raising into the live trading path.
    """

    def __init__(
        self,
        evidence_dir: Path,
        *,
        max_queue: int = 512,
        min_free_bytes: int = 256 * 1024 * 1024,
    ) -> None:
        self.evidence_dir = Path(evidence_dir)
        self.min_free_bytes = max(0, int(min_free_bytes))
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=max(16, int(max_queue)))
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._closed = False
        self._written_count = 0
        self._dropped_count = 0
        self._last_error: str | None = None

    def _ensure_started(self) -> None:
        if self._thread is not None or self._closed:
            return
        with self._lock:
            if self._thread is not None or self._closed:
                return
            t = threading.Thread(target=self._worker_loop, name="astra-exec-evidence", daemon=True)
            self._thread = t
            t.start()

    def record(self, payload: Mapping[str, Any]) -> None:
        if self._closed:
            return
        try:
            self._ensure_started()
            self._queue.put_nowait(dict(payload))
        except queue.Full:
            with self._lock:
                self._dropped_count += 1
                self._last_error = "evidence_queue_full"
        except Exception as exc:
            with self._lock:
                self._dropped_count += 1
                self._last_error = f"enqueue:{type(exc).__name__}"

    def _write_one(self, item: Mapping[str, Any]) -> None:
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(self.evidence_dir, 0o755)
            except OSError:
                pass
        if self.min_free_bytes > 0:
            try:
                usage = shutil.disk_usage(self.evidence_dir)
                if usage.free < self.min_free_bytes:
                    with self._lock:
                        self._dropped_count += 1
                        self._last_error = f"low_disk_free:{usage.free}"
                    return
            except OSError:
                pass
        ts_ms = item.get("recorded_at_ms")
        dt = datetime.fromtimestamp((int(ts_ms) / 1000.0) if isinstance(ts_ms, int) and ts_ms > 0 else time.time(), tz=timezone.utc)
        target = self.evidence_dir / f"exec_evidence-{dt.strftime('%Y-%m')}.jsonl"
        line = (json.dumps(dict(item), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        is_new = not target.exists()
        with target.open("ab") as fh:
            fh.write(line)
            fh.flush()
        if is_new and os.name != "nt":
            try:
                os.chmod(target, 0o644)
            except OSError:
                pass
        with self._lock:
            self._written_count += 1

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                try:
                    self._write_one(item)
                except Exception as exc:
                    with self._lock:
                        self._dropped_count += 1
                        self._last_error = f"write:{type(exc).__name__}:{str(exc)[:120]}"
            finally:
                self._queue.task_done()

    def flush(self, timeout_s: float = 2.0) -> None:
        if self._thread is None:
            return
        deadline = time.monotonic() + max(0.05, float(timeout_s))
        while getattr(self._queue, "unfinished_tasks", 0) > 0 and time.monotonic() < deadline:
            time.sleep(0.01)

    def close(self, timeout_s: float = 2.0) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            t = self._thread
        if t is None:
            return
        try:
            self._queue.put(None, timeout=0.5)
        except Exception:
            pass
        t.join(timeout=max(0.1, float(timeout_s)))

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "evidence_dir": str(self.evidence_dir),
                "written_count": self._written_count,
                "dropped_count": self._dropped_count,
                "last_error": self._last_error,
            }


class WriteBlockedByModeError(PermissionError):
    """Raised when transport write is attempted in SHADOW_ONLY, DRY_RUN, or writes_disabled."""


class EnvironmentGuardError(ValueError):
    """Raised when endpoint URL conflicts with configured execution mode (e.g. mainnet blocked)."""


class ExchangeAdapter(Protocol):
    def fetch_facts(
        self,
        short_instrument: str,
        long_instrument: str,
        *,
        need_tx_logs: bool = True,
    ) -> ExchangeFacts: ...
    def submit_order(
        self,
        *,
        instrument_name: str,
        direction: str,
        amount: Decimal,
        limit_price: Decimal,
        label: str,
        time_in_force: str,
        reduce_only: bool,
        post_only: bool,
        reject_post_only: bool,
        valid_until_ms: int,
    ) -> ExchangeOrder: ...
    def cancel_by_label(self, label: str) -> int: ...
    def get_order_state_by_label(self, label: str) -> list[ExchangeOrder]: ...
    def get_server_time_ms(self) -> int: ...
    def disable_cancel_on_disconnect(self) -> bool: ...
    def get_cancel_on_disconnect(self) -> dict[str, Any]: ...
    def get_index_chart_data(
        self,
        index_name: str = "btc_usd",
        range_name: str = "1d",
        *,
        timeout_s: float = 3.0,
    ) -> tuple[tuple[int, Decimal], ...] | None: ...


def validate_endpoint_for_mode(mode: str, base_url: str) -> None:
    if mode not in ALLOWED_MODES:
        raise EnvironmentGuardError(f"FORBIDDEN_MODE:{mode} (allowed={ALLOWED_MODES}; mainnet excluded in pre-live)")
    parsed = urlparse(base_url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https" or not host:
        raise EnvironmentGuardError(f"INVALID_HTTPS_ENDPOINT:{base_url}")
    if mode == "TESTNET" and host != "test.deribit.com":
        raise EnvironmentGuardError(f"TESTNET_REQUIRES_TEST_DERIBIT_URL: {base_url}")
    if mode == "LIVE" and host != "www.deribit.com":
        raise EnvironmentGuardError(f"LIVE_REQUIRES_MAINNET_DERIBIT_URL: {base_url}")
    if host == "www.deribit.com" and mode not in {"SHADOW_ONLY", "DRY_RUN", "LIVE"}:
        raise EnvironmentGuardError("MAINNET_WRITES_FORBIDDEN_IN_PRELIVE")


def _atomic_write_json(path: Path, payload: Mapping[str, Any], *, mode: int = 0o640) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{time.time_ns()}")
    raw = (json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    with tmp.open("wb") as fh:
        fh.write(raw)
        fh.flush()
        os.fsync(fh.fileno())
    if os.name != "nt":
        os.chmod(tmp, mode)
    os.replace(tmp, path)


def _safe_coord_pos_dec(value: Any) -> Decimal | None:
    try:
        px = opt_dec(value)
    except (DecimalException, ValueError, TypeError):
        return None
    if px is None or not px.is_finite() or px <= ZERO:
        return None
    return px


def _book_from_deribit(raw: Mapping[str, Any], instrument_name: str, fetched_at_ms: int) -> BookQuote:
    raw_bids = raw.get("bids") or []
    raw_asks = raw.get("asks") or []
    bids_list: list[tuple[Decimal, Decimal]] = []
    for lv in raw_bids[:10]:
        if isinstance(lv, (list, tuple)) and len(lv) >= 2:
            bpx = _safe_coord_pos_dec(lv[0])
            bsz = _safe_coord_pos_dec(lv[1])
            if bpx is not None and bsz is not None:
                bids_list.append((bpx, bsz))
            if len(bids_list) >= 5:
                break
    asks_list: list[tuple[Decimal, Decimal]] = []
    for lv in raw_asks[:10]:
        if isinstance(lv, (list, tuple)) and len(lv) >= 2:
            apx = _safe_coord_pos_dec(lv[0])
            asz = _safe_coord_pos_dec(lv[1])
            if apx is not None and asz is not None:
                asks_list.append((apx, asz))
            if len(asks_list) >= 5:
                break
    bids = tuple(bids_list)
    asks = tuple(asks_list)
    bid_px = bids[0][0] if bids else None
    bid_sz = bids[0][1] if bids else ZERO
    ask_px = asks[0][0] if asks else None
    ask_sz = asks[0][1] if asks else ZERO
    status = BookStatus.OK if (bid_px is not None and ask_px is not None) else BookStatus.EMPTY_SIDE
    return BookQuote(
        instrument_name=instrument_name,
        bid_price=bid_px,
        bid_amount=bid_sz,
        ask_price=ask_px,
        ask_amount=ask_sz,
        mark_price=opt_dec(raw.get("mark_price")),
        min_price=opt_dec(raw.get("min_price")),
        max_price=opt_dec(raw.get("max_price")),
        timestamp_ms=int(raw.get("timestamp") or fetched_at_ms),
        status=status,
        fetched_at_ms=int(fetched_at_ms),
        bids=bids,
        asks=asks,
    )


def _order_from_deribit(raw: Mapping[str, Any]) -> ExchangeOrder:
    return ExchangeOrder(
        order_id=str(raw["order_id"]),
        label=str(raw.get("label") or ""),
        instrument_name=str(raw["instrument_name"]),
        direction=str(raw["direction"]).lower(),
        amount=D(raw["amount"]),
        filled_amount=D(raw.get("filled_amount", 0)),
        price=D(raw["price"]),
        average_price=opt_dec(raw.get("average_price")),
        order_state=str(raw["order_state"]).lower(),
        time_in_force=str(raw.get("time_in_force", "good_til_cancelled")),
        reduce_only=bool(raw.get("reduce_only", False)),
        post_only=bool(raw.get("post_only", False)),
        creation_timestamp_ms=int(raw.get("creation_timestamp") or 0),
        last_update_timestamp_ms=int(raw.get("last_update_timestamp") or raw.get("creation_timestamp") or 0),
    )


def _trade_from_deribit(raw: Mapping[str, Any]) -> VenueTrade:
    return VenueTrade(
        trade_id=str(raw["trade_id"]),
        order_id=str(raw["order_id"]),
        label=str(raw.get("label") or ""),
        instrument_name=str(raw["instrument_name"]),
        direction=str(raw["direction"]).lower(),
        amount=D(raw["amount"]),
        price=D(raw["price"]),
        fee=D(raw["fee"]),
        fee_currency=str(raw.get("fee_currency") or "BTC"),
        timestamp_ms=int(raw["timestamp"]),
        liquidity=str(raw.get("liquidity") or ""),
    )


def _tx_from_deribit(raw: Mapping[str, Any]) -> TxLogEntry:
    raw_info = raw.get("info")
    info_map = dict(raw_info) if isinstance(raw_info, Mapping) else {}
    return TxLogEntry(
        id=int(raw["id"]),
        type=str(raw["type"]).lower(),
        instrument_name=str(raw.get("instrument_name") or ""),
        timestamp_ms=int(raw["timestamp"]),
        amount=D(raw.get("amount") or 0),
        price=opt_dec(raw.get("price")),
        cashflow=D(raw.get("cashflow") or 0),
        change=D(raw.get("change") or 0),
        commission=D(raw.get("commission") or 0),
        currency=str(raw.get("currency") or "BTC"),
        trade_id=raw.get("trade_id"),
        order_id=raw.get("order_id"),
        settlement_price=opt_dec(raw.get("settlement_price") or info_map.get("settlement_price")),
        info=info_map,
    )


def _parse_retry_after_ms(header_val: str | None) -> int | None:
    if not header_val:
        return None
    try:
        secs = float(header_val.strip())
        if secs > 0:
            return int(secs * 1000)
    except ValueError:
        pass
    return None


class DeribitRestAdapter:
    """Stdlib Deribit REST v2 client with persistent HTTPS Keep-Alive, read/write separation, and hard write guard."""

    def __init__(
        self,
        *,
        mode: str = "SHADOW_ONLY",
        base_url: str = TESTNET_BASE_URL,
        client_id: str | None = None,
        client_secret: str | None = None,
        subaccount_id: str = "",
        allow_main_account: bool = False,
        read_only_access_token: str | None = None,
        read_only_token_file: Path | None = None,
        connect_timeout_s: float = 2.0,
        read_timeout_s: float = 2.5,
        write_timeout_s: float = 3.0,
        max_rtt_for_clock_ms: int = 1_500,
        timeout_s: float | None = None,
        http_fn: Any = None,
        abort_check: Callable[[], bool] | None = None,
    ) -> None:
        validate_endpoint_for_mode(mode, base_url)
        has_ro_tok = bool((read_only_access_token and str(read_only_access_token).strip()) or read_only_token_file)
        if has_ro_tok:
            if mode not in {"SHADOW_ONLY", "DRY_RUN"}:
                raise EnvironmentGuardError("READ_ONLY_TOKEN_FORBIDDEN_IN_WRITE_MODE")
            if client_id or client_secret:
                raise EnvironmentGuardError("RAW_CREDENTIALS_FORBIDDEN_WITH_READ_ONLY_TOKEN")
        self.mode = mode
        self.base_url = base_url.rstrip("/")
        parsed = urlparse(self.base_url)
        self._host = parsed.hostname or "test.deribit.com"
        self._port = parsed.port or 443
        self._base_path = parsed.path.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.subaccount_id = subaccount_id
        self.allow_main_account = bool(allow_main_account)
        self._read_only_mode = has_ro_tok
        self._read_only_token_file = Path(read_only_token_file) if read_only_token_file else None
        self.connect_timeout_s = float(connect_timeout_s)
        self.read_timeout_s = float(timeout_s if timeout_s is not None else read_timeout_s)
        self.write_timeout_s = float(timeout_s if timeout_s is not None else write_timeout_s)
        self.max_rtt_for_clock_ms = int(max_rtt_for_clock_ms)
        self._http_fn = http_fn
        self._abort_check = abort_check
        self._ssl_ctx = ssl.create_default_context()
        self._conn: http.client.HTTPSConnection | None = None
        self._conn_last_used_mono: float = 0.0
        self._access_token: str | None = (
            str(read_only_access_token).strip() if (read_only_access_token and str(read_only_access_token).strip()) else None
        )
        self._token_expires_ms: int = 0
        self.last_auth_scope: str | None = None
        self.keepalive_reused_count: int = 0
        self.keepalive_new_conn_count: int = 0
        self._server_offset_ms: int = 0
        self._has_server_offset: bool = False
        self._last_clock_rtt_ok: bool = True
        self.last_rpc_rtt_ms: int | None = None
        self._spec_cache: dict[str, InstrumentSpec] = {}
        self._book_cache: dict[str, tuple[int, BookQuote | None, Decimal]] = {}
        # Subaccount Pool A2 (auth public/get_order_book: 1 req/s, burst 5 -> cap 4.0, refill 0.80/s)
        # and conservative unauth fallback (SHADOW_ONLY: cap 2.0, refill 0.50/s) + Pool B chart spacing.
        self._book_bucket_lock = threading.Lock()
        self._a2_milli: int = 4_000
        self._a2_ts_ms: int = 0
        self._shadow_a1_milli: int = 2_000
        self._shadow_a1_ts_ms: int = 0
        self._general_last_mono: float = 0.0
        self._force_book_pacing: bool = False
        self._sleep_fn: Callable[[float], None] = time.sleep
        self.last_index_chart_error: str | None = None
        self.a2_book_wait_count: int = 0
        self.a2_book_wait_ms_total: int = 0

    def _reserve_book_tokens(self, tokens: int, *, authenticated: bool, max_wait_s: float = 6.0) -> float:
        """Reserve 1 or 2 order-book tokens atomically so paired legs stay within <1.5s skew."""
        if self._http_fn is not None and not self._force_book_pacing:
            return 0.0
        cost_milli = max(1, int(tokens)) * 1_000
        cap_milli = 4_000 if authenticated else 2_000
        refill_per_s = 800 if authenticated else 500
        if cost_milli > cap_milli:
            cost_milli = cap_milli
        cap_wait_ms = int(round(max(0.5, float(max_wait_s)) * 1000.0))
        with self._book_bucket_lock:
            now_ms = int(time.monotonic() * 1000)
            cur_milli = self._a2_milli if authenticated else self._shadow_a1_milli
            cur_ts = self._a2_ts_ms if authenticated else self._shadow_a1_ts_ms
            if cur_ts <= 0:
                cur_milli = cap_milli
                cur_ts = now_ms
            elif now_ms > cur_ts:
                gained = ((now_ms - cur_ts) * refill_per_s) // 1000
                cur_milli = min(cap_milli, cur_milli + gained)
                cur_ts = now_ms
            wait_ms = (
                ((cost_milli - cur_milli) * 1000 + refill_per_s - 1) // refill_per_s
                if cur_milli < cost_milli
                else 0
            )
            granted_ms = max(now_ms, cur_ts) + wait_ms
            eff_wait_ms = max(0, granted_ms - now_ms)
            if eff_wait_ms > cap_wait_ms:
                raise VenueTransportError(
                    "a2_budget_yield" if authenticated else "a1_shadow_budget_yield",
                    f"book token bucket wait {eff_wait_ms}ms exceeds {cap_wait_ms}ms",
                )
            gained_at_grant = ((granted_ms - cur_ts) * refill_per_s) // 1000 if granted_ms > cur_ts else 0
            new_milli = max(0, min(cap_milli, cur_milli + gained_at_grant) - cost_milli)
            if authenticated:
                self._a2_milli = new_milli
                self._a2_ts_ms = granted_ms
            else:
                self._shadow_a1_milli = new_milli
                self._shadow_a1_ts_ms = granted_ms
            if eff_wait_ms > 0:
                self.a2_book_wait_count += 1
                self.a2_book_wait_ms_total += eff_wait_ms
        if eff_wait_ms > 0:
            self._sleep_fn(eff_wait_ms / 1000.0)
            return eff_wait_ms / 1000.0
        return 0.0

    def set_abort_check(self, fn: Callable[[], bool] | None) -> None:
        self._abort_check = fn

    def close(self) -> None:
        self._close_conn()

    def _close_conn(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def _ensure_conn(self, *, op_timeout_s: float, refresh_if_idle_s: float | None = None) -> tuple[http.client.HTTPSConnection, bool]:
        now_mono = time.monotonic()
        if (
            self._conn is not None
            and refresh_if_idle_s is not None
            and (now_mono - self._conn_last_used_mono) > refresh_if_idle_s
        ):
            self._close_conn()
        if self._conn is None:
            conn = http.client.HTTPSConnection(
                self._host,
                port=self._port,
                timeout=self.connect_timeout_s,
                context=self._ssl_ctx,
            )
            conn.connect()
            if conn.sock is not None:
                conn.sock.settimeout(op_timeout_s)
            self._conn = conn
            self._conn_last_used_mono = time.monotonic()
            return conn, False
        if self._conn.sock is not None:
            self._conn.sock.settimeout(op_timeout_s)
        return self._conn, True

    def _has_private_auth(self) -> bool:
        return bool((self.client_id and self.client_secret) or self._read_only_mode)

    def reload_readonly_token(self) -> bool:
        """Reload bearer read-only token from configured token file without touching trading writes."""
        if not self._read_only_mode or self._read_only_token_file is None:
            return False
        tok = self._read_only_token_file.read_text(encoding="utf-8").strip()
        if not tok:
            raise VenueTransportError("credentials_missing", "read_only_token_file_empty")
        self._access_token = tok
        self._token_expires_ms = 0
        return True

    def _allow_private_writes(self) -> bool:
        if self._read_only_mode:
            return False
        host = self._host.lower()
        if self.mode == "TESTNET" and host == "test.deribit.com":
            return True
        if self.mode == "LIVE" and host == "www.deribit.com":
            return True
        return False

    def estimated_server_time_ms(self) -> int:
        now_ms = int(time.time() * 1000)
        return now_ms + self._server_offset_ms if self._has_server_offset else now_ms

    def _update_clock_from_envelope(self, envelope: Mapping[str, Any], t0_ms: int, t1_ms: int) -> None:
        rtt_ms = max(0, t1_ms - t0_ms)
        self.last_rpc_rtt_ms = rtt_ms
        us_out = envelope.get("usOut")
        if isinstance(us_out, int) and not isinstance(us_out, bool):
            if rtt_ms <= self.max_rtt_for_clock_ms:
                srv_ms = us_out // 1000
                midpoint_ms = (t0_ms + t1_ms) // 2
                self._server_offset_ms = srv_ms - midpoint_ms
                self._has_server_offset = True
                self._last_clock_rtt_ok = True
            else:
                self._last_clock_rtt_ok = False

    def _raw_call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        private: bool = False,
        is_write: bool = False,
    ) -> Any:
        if not is_write and self._abort_check is not None and self._abort_check():
            raise VenueTransportError("control_interrupted", "aborted_by_control_signal")

        if self._http_fn is not None:
            t0_ms = int(time.time() * 1000)
            try:
                res = self._http_fn(method, dict(params or {}), private=private)
            except HTTPError as exc:
                body_txt = exc.read().decode("utf-8", errors="replace")[:300]
                retry_ms = _parse_retry_after_ms(exc.headers.get("Retry-After") if exc.headers else None)
                if exc.code == 429:
                    raise VenueTransportError(429, f"http_429:{body_txt}", retry_after_ms=retry_ms) from exc
                raise VenueTransportError("network_unknown" if is_write else exc.code, body_txt) from exc
            except (URLError, TimeoutError, socket.timeout, OSError) as exc:
                raise VenueTransportError("network_unknown" if is_write else "network_error", str(exc)) from exc
            t1_ms = int(time.time() * 1000)
            self.last_rpc_rtt_ms = max(0, t1_ms - t0_ms)
            if isinstance(res, Mapping) and ("result" in res or "error" in res):
                self._update_clock_from_envelope(res, t0_ms, t1_ms)
                if res.get("error"):
                    err = res["error"]
                    code = err.get("code", "rpc_error")
                    msg = str(err.get("message") or err)
                    raise VenueTransportError(code, msg, retry_after_ms=None)
                return res.get("result")
            return res

        headers = {
            "Accept": "application/json",
            "Connection": "keep-alive",
        }
        if private:
            token = self._ensure_auth()
            headers["Authorization"] = f"Bearer {token}"
        use_jsonrpc_post = method == "public/auth"
        path = f"{self._base_path}/api/v2/{method}"
        body_bytes: bytes | None = None
        if use_jsonrpc_post:
            headers["Content-Type"] = "application/json"
            body_bytes = json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": method, "params": dict(params or {})}
            ).encode("utf-8")
        else:
            qs = urlencode(
                {
                    k: json.dumps(v).lower() if isinstance(v, bool) else v
                    for k, v in (params or {}).items()
                    if v is not None
                }
            )
            if qs:
                path = f"{path}?{qs}"

        op_timeout = self.write_timeout_s if is_write else self.read_timeout_s
        max_attempts = 1 if is_write else 2

        for attempt in range(max_attempts):
            t0_ms = int(time.time() * 1000)
            reused = False
            try:
                conn, reused = self._ensure_conn(
                    op_timeout_s=op_timeout,
                    refresh_if_idle_s=20.0 if is_write else None,
                )
                if reused:
                    self.keepalive_reused_count += 1
                else:
                    self.keepalive_new_conn_count += 1
                if use_jsonrpc_post:
                    conn.request("POST", path, body=body_bytes, headers=headers)
                else:
                    conn.request("GET", path, headers=headers)
                resp = conn.getresponse()
                raw_bytes = resp.read()
                self._conn_last_used_mono = time.monotonic()
                t1_ms = int(time.time() * 1000)
            except (
                http.client.RemoteDisconnected,
                http.client.BadStatusLine,
                http.client.CannotSendRequest,
                ConnectionResetError,
                BrokenPipeError,
                EOFError,
            ) as exc:
                self._close_conn()
                # Spec 5.1: ONLY idempotent reads on a reused socket may reconnect & retry ONCE; writes NEVER retry!
                if not is_write and reused and attempt == 0:
                    continue
                raise VenueTransportError("network_unknown" if is_write else "network_error", str(exc)) from exc
            except (TimeoutError, socket.timeout, OSError, http.client.HTTPException) as exc:
                self._close_conn()
                raise VenueTransportError("network_unknown" if is_write else "network_error", str(exc)) from exc

            body_txt = raw_bytes.decode("utf-8", errors="replace")
            if resp.status >= 400:
                retry_ms = _parse_retry_after_ms(resp.getheader("Retry-After"))
                if resp.status == 429:
                    raise VenueTransportError(429, f"http_429:{body_txt[:240]}", retry_after_ms=retry_ms)
                if is_write and (resp.status >= 500 or resp.status == 408):
                    raise VenueTransportError("network_unknown", f"http_{resp.status}:{body_txt[:240]}")
                try:
                    err_obj = (json.loads(body_txt).get("error") or {})
                    code = err_obj.get("code", resp.status)
                    msg = str(err_obj.get("message") or body_txt[:240])
                    raise VenueTransportError(
                        code,
                        msg,
                        retry_after_ms=retry_ms if code in {429, 10028} else None,
                        raw_error=err_obj if isinstance(err_obj, Mapping) else {"http_status": resp.status, "body": body_txt[:512]},
                    )
                except (json.JSONDecodeError, AttributeError):
                    raise VenueTransportError(resp.status, body_txt[:240], raw_error={"http_status": resp.status, "body": body_txt[:512]})

            try:
                data = json.loads(body_txt)
            except json.JSONDecodeError as exc:
                self._close_conn()
                raise VenueTransportError("network_unknown" if is_write else "invalid_json", str(exc)) from exc

            if isinstance(data, Mapping):
                self._update_clock_from_envelope(data, t0_ms, t1_ms)
                if data.get("error"):
                    err = data["error"]
                    code = err.get("code", "rpc_error")
                    msg = str(err.get("message") or err)
                    raise VenueTransportError(
                        code,
                        msg,
                        retry_after_ms=None,
                        raw_error=err if isinstance(err, Mapping) else {"error": str(err)[:512]},
                    )
                return data.get("result")
            self.last_rpc_rtt_ms = max(0, t1_ms - t0_ms)
            return data

        raise VenueTransportError("network_unknown" if is_write else "network_error", "exhausted_attempts")

    def _ensure_auth(self) -> str:
        if self._read_only_mode:
            if not self._access_token and self._read_only_token_file is not None:
                self.reload_readonly_token()
            if not self._access_token:
                raise VenueTransportError("credentials_missing", "read_only_token_missing")
            return self._access_token
        now_ms = int(time.time() * 1000)
        if self._access_token and now_ms < (self._token_expires_ms - 30_000):
            return self._access_token
        if not self.client_id or not self.client_secret:
            raise VenueTransportError("credentials_missing", "Deribit API credentials not configured")
        res = self._raw_call(
            "public/auth",
            {"grant_type": "client_credentials", "client_id": self.client_id, "client_secret": self.client_secret},
            private=False,
            is_write=False,
        )
        self._access_token = str(res["access_token"])
        self._token_expires_ms = now_ms + int(res.get("expires_in", 900)) * 1000
        self.last_auth_scope = str(res.get("scope") or "")
        return self._access_token

    def get_server_time_ms(self) -> int:
        t0_ms = int(time.time() * 1000)
        res = int(self._raw_call("public/get_time", {}, private=False, is_write=False))
        t1_ms = int(time.time() * 1000)
        rtt_ms = max(0, t1_ms - t0_ms)
        self.last_rpc_rtt_ms = rtt_ms
        if rtt_ms <= self.max_rtt_for_clock_ms:
            self._server_offset_ms = res - ((t0_ms + t1_ms) // 2)
            self._has_server_offset = True
            self._last_clock_rtt_ok = True
        else:
            self._last_clock_rtt_ok = False
        return res

    def get_cancel_on_disconnect(self) -> dict[str, Any]:
        """Strictly read-only query of Deribit cancel_on_disconnect state (scope=account)."""
        if not self._has_private_auth():
            raise VenueTransportError("credentials_missing", "Deribit API credentials not configured")
        res = self._raw_call("private/get_cancel_on_disconnect", {"scope": "account"}, private=True, is_write=False)
        if not isinstance(res, Mapping):
            raise VenueTransportError("dcod_invalid_response", "Expected an account setting object")
        return dict(res)

    def disable_cancel_on_disconnect(self) -> bool:
        if not self._allow_private_writes():
            raise WriteBlockedByModeError(f"disable_cancel_on_disconnect blocked in mode={self.mode}")
        self._raw_call("private/disable_cancel_on_disconnect", {"scope": "account"}, private=True, is_write=True)
        return True

    def get_index_chart_data(
        self,
        index_name: str = "btc_usd",
        range_name: str = "1d",
        *,
        timeout_s: float = 3.0,
    ) -> tuple[tuple[int, Decimal], ...] | None:
        """Bounded short-timeout Pool B index chart query isolated from private keepalive socket."""
        self.last_index_chart_error = None
        # Light intra-process Pool B spacing (>=100ms) so retries never burst.
        wait_g = 0.0
        with self._book_bucket_lock:
            now_m = time.monotonic()
            if self._general_last_mono > 0.0:
                rem_g = (self._general_last_mono + 0.10) - now_m
                if rem_g > 0.0:
                    wait_g = rem_g
                    self._general_last_mono = now_m + rem_g
                else:
                    self._general_last_mono = now_m
            else:
                self._general_last_mono = now_m
        if wait_g > 0.0:
            self._sleep_fn(wait_g)
        qs = urlencode({"index_name": index_name, "range": range_name})
        path = f"{self._base_path}/api/v2/public/get_index_chart_data?{qs}"
        conn: http.client.HTTPSConnection | None = None
        try:
            conn = http.client.HTTPSConnection(
                self._host,
                self._port,
                timeout=max(0.2, float(timeout_s)),
                context=self._ssl_ctx,
            )
            conn.request("GET", path, headers={"Accept": "application/json", "Connection": "close"})
            resp = conn.getresponse()
            raw_bytes = resp.read()
            if resp.status == 429:
                self.last_index_chart_error = "http_429"
                return None
            if resp.status >= 400:
                self.last_index_chart_error = f"http_{resp.status}"
                return None
            payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
            if isinstance(payload, Mapping) and isinstance(payload.get("error"), Mapping):
                err = payload["error"]
                if err.get("code") == 10028 or "too_many_requests" in str(err.get("message") or "").lower():
                    self.last_index_chart_error = "rpc_10028"
                else:
                    self.last_index_chart_error = f"rpc_{err.get('code') or 'error'}"
                return None
            result = payload.get("result") if isinstance(payload, Mapping) else None
            rows = result.get("data") if isinstance(result, Mapping) else result
            if not isinstance(rows, list):
                self.last_index_chart_error = "invalid_payload"
                return None
            pts: list[tuple[int, Decimal]] = []
            for row in rows:
                if not isinstance(row, (list, tuple)) or len(row) < 2:
                    continue
                ts = _opt_int_ms(row[0])
                px = opt_dec(row[1])
                if ts is not None and px is not None and px > ZERO:
                    pts.append((ts, px))
            return tuple(pts)
        except Exception as exc:
            self.last_index_chart_error = type(exc).__name__
            return None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _get_instrument_spec(self, instrument_name: str) -> InstrumentSpec:
        cached = self._spec_cache.get(instrument_name)
        if cached is not None:
            return cached
        raw = self._raw_call(
            "public/get_instrument", {"instrument_name": instrument_name}, private=False, is_write=False
        )
        spec = InstrumentSpec.from_deribit(raw)
        self._spec_cache[instrument_name] = spec
        return spec

    def submit_order(
        self,
        *,
        instrument_name: str,
        direction: str,
        amount: Decimal,
        limit_price: Decimal,
        label: str,
        time_in_force: str,
        reduce_only: bool,
        post_only: bool,
        reject_post_only: bool,
        valid_until_ms: int,
    ) -> ExchangeOrder:
        if not self._allow_private_writes():
            raise WriteBlockedByModeError(f"order submit blocked in mode={self.mode}")
        tif_map = {"GTC": "good_til_cancelled", "IOC": "immediate_or_cancel", "FOK": "fill_or_kill"}
        method = "private/buy" if direction.lower() == "buy" else "private/sell"
        params = {
            "instrument_name": instrument_name,
            "amount": dec_str(amount),
            "type": "limit",
            "price": dec_str(limit_price),
            "time_in_force": tif_map.get(time_in_force.upper(), time_in_force),
            "label": label,
            "reduce_only": bool(reduce_only),
            "post_only": bool(post_only),
            "reject_post_only": bool(reject_post_only) if post_only else False,
            "valid_until": int(valid_until_ms),
        }
        res = self._raw_call(method, params, private=True, is_write=True)
        order_raw = res.get("order") if isinstance(res, Mapping) else res
        raw_trades = res.get("trades") if isinstance(res, Mapping) else None
        parsed_trades: tuple[VenueTrade, ...] = ()
        if isinstance(raw_trades, list):
            parsed_trades = tuple(
                _trade_from_deribit(t) for t in raw_trades if isinstance(t, Mapping) and t.get("trade_id")
            )
        return replace(_order_from_deribit(order_raw), trades=parsed_trades)

    def cancel_by_label(self, label: str) -> int:
        if not self._allow_private_writes():
            raise WriteBlockedByModeError(f"cancel_by_label blocked in mode={self.mode}")
        res = self._raw_call("private/cancel_by_label", {"label": label}, private=True, is_write=True)
        return int(res or 0)

    def get_order_state(self, order_id: str) -> ExchangeOrder:
        if not self._has_private_auth():
            raise VenueTransportError("credentials_missing", "Deribit API credentials not configured")
        res = self._raw_call("private/get_order_state", {"order_id": order_id}, private=True, is_write=False)
        if not isinstance(res, Mapping) or not res.get("order_id"):
            raise VenueTransportError(10004, "order_not_found")
        return _order_from_deribit(res)

    def get_order_state_by_label(self, label: str) -> list[ExchangeOrder]:
        if not self._has_private_auth():
            return []
        res = self._raw_call(
            "private/get_order_state_by_label",
            {"currency": "BTC", "label": label},
            private=True,
            is_write=False,
        )
        if not res:
            return []
        rows = [res] if isinstance(res, Mapping) else list(res)
        return [_order_from_deribit(x) for x in rows if isinstance(x, Mapping) and x.get("order_id")]

    def get_order_history_by_instrument(
        self,
        instrument_name: str,
        *,
        count: int = 200,
        offset: int = 0,
        include_old: bool = True,
        include_unfilled: bool = True,
        historical: bool = False,
    ) -> list[ExchangeOrder]:
        if not self._has_private_auth():
            return []
        res = self._raw_call(
            "private/get_order_history_by_instrument",
            {
                "instrument_name": instrument_name,
                "count": int(count),
                "offset": int(offset),
                "include_old": bool(include_old),
                "include_unfilled": bool(include_unfilled),
                "historical": bool(historical),
            },
            private=True,
            is_write=False,
        )
        if not res:
            return []
        return [_order_from_deribit(x) for x in res if isinstance(x, Mapping) and x.get("order_id")]

    def fetch_facts(
        self,
        short_instrument: str = "",
        long_instrument: str = "",
        *,
        need_tx_logs: bool = True,
        episode_start_ms: int | None = None,
        book_max_age_ms: int = 0,
    ) -> ExchangeFacts:
        server_sample_t0 = int(time.time() * 1000)
        server_ms = self.get_server_time_ms()
        server_sample_t1 = int(time.time() * 1000)
        server_sample_mid_ms = (server_sample_t0 + server_sample_t1) // 2

        def _co_sampled_times() -> tuple[int, int]:
            now_asof = int(time.time() * 1000)
            eff_srv = (
                (now_asof + self._server_offset_ms)
                if self._has_server_offset
                else (server_ms + max(0, now_asof - server_sample_mid_ms))
            )
            return now_asof, eff_srv

        short_spec = self._get_instrument_spec(short_instrument) if short_instrument else None
        long_spec = self._get_instrument_spec(long_instrument) if long_instrument else None

        short_book: BookQuote | None = None
        long_book: BookQuote | None = None
        spot_usd = ZERO
        book_priv = self._has_private_auth()

        def _fetch_one_book(inst: str) -> BookQuote | None:
            nonlocal spot_usd
            now_ms = int(time.time() * 1000)
            if book_max_age_ms > 0:
                cached = self._book_cache.get(inst)
                if cached is not None and 0 <= (now_ms - cached[0]) <= book_max_age_ms:
                    if spot_usd <= ZERO and cached[2] > ZERO:
                        spot_usd = cached[2]
                    return cached[1]
            raw_b = self._raw_call(
                "public/get_order_book",
                {"instrument_name": inst, "depth": 5},
                private=book_priv,
                is_write=False,
            )
            fetched_ms = int(time.time() * 1000)
            book = _book_from_deribit(raw_b, inst, fetched_ms)
            idx_px = opt_dec(raw_b.get("index_price")) or ZERO
            if spot_usd <= ZERO and idx_px > ZERO:
                spot_usd = idx_px
            self._book_cache[inst] = (fetched_ms, book, idx_px)
            return book

        def _is_book_cached(inst: str, now_check_ms: int) -> bool:
            if book_max_age_ms <= 0:
                return False
            cached = self._book_cache.get(inst)
            return cached is not None and 0 <= (now_check_ms - cached[0]) <= book_max_age_ms

        def _fetch_books() -> None:
            nonlocal short_book, long_book
            chk_now = int(time.time() * 1000)
            uncached_n = sum(
                1
                for inst in (short_instrument, long_instrument)
                if inst and not _is_book_cached(inst, chk_now)
            )
            if uncached_n > 0:
                self._reserve_book_tokens(uncached_n, authenticated=book_priv)
            if short_instrument:
                try:
                    short_book = _fetch_one_book(short_instrument)
                except VenueTransportError as exc:
                    if exc.code not in {"10020", "instrument_not_found"}:
                        raise
            if long_instrument:
                try:
                    long_book = _fetch_one_book(long_instrument)
                except VenueTransportError as exc:
                    if exc.code not in {"10020", "instrument_not_found"}:
                        raise

        if not self._has_private_auth():
            _fetch_books()
            asof_now, srv_now = _co_sampled_times()
            unauth_err = None if self.mode == "SHADOW_ONLY" else "credentials_missing"
            return ExchangeFacts(
                asof_ms=asof_now,
                server_time_ms=srv_now,
                spot_usd=spot_usd,
                equity_btc=ZERO,
                available_funds_btc=ZERO,
                initial_margin_btc=ZERO,
                maintenance_margin_btc=ZERO,
                positions=(),
                open_orders=(),
                open_orders_complete=self.mode == "SHADOW_ONLY",
                history_complete=self.mode == "SHADOW_ONLY",
                recent_orders_by_label={},
                recent_trades=(),
                tx_logs=(),
                tx_logs_complete=False,
                short_book=short_book,
                long_book=long_book,
                short_spec=short_spec,
                long_spec=long_spec,
                subaccount_id=self.subaccount_id,
                api_error=unauth_err,
                balance_btc=ZERO,
                portfolio_margining_enabled=False,
                margin_model="SM",
                trades_complete=self.mode == "SHADOW_ONLY",
                positions_complete=self.mode == "SHADOW_ONLY",
                clock_rtt_ok=self._last_clock_rtt_ok,
                venue_host=self._host,
            )

        sub_norm = str(self.subaccount_id or "").strip()
        if self.mode != "SHADOW_ONLY" and (not sub_norm or sub_norm == "0"):
            asof_now, srv_now = _co_sampled_times()
            return ExchangeFacts(
                asof_ms=asof_now,
                server_time_ms=srv_now,
                spot_usd=spot_usd,
                equity_btc=ZERO,
                available_funds_btc=ZERO,
                initial_margin_btc=ZERO,
                maintenance_margin_btc=ZERO,
                positions=(),
                open_orders=(),
                open_orders_complete=False,
                history_complete=False,
                recent_orders_by_label={},
                recent_trades=(),
                tx_logs=(),
                tx_logs_complete=False,
                short_book=None,
                long_book=None,
                short_spec=short_spec,
                long_spec=long_spec,
                subaccount_id=self.subaccount_id,
                api_error="subaccount_id_required_non_shadow",
                balance_btc=ZERO,
                portfolio_margining_enabled=False,
                margin_model="SM",
                trades_complete=False,
                positions_complete=False,
                clock_rtt_ok=self._last_clock_rtt_ok,
            )

        acct = self._raw_call(
            "private/get_account_summary", {"currency": "BTC", "extended": True}, private=True, is_write=False
        )
        pm_enabled = bool(acct.get("portfolio_margining_enabled", False))
        margin_model = str(acct.get("margin_model") or ("PM" if pm_enabled else "SM"))
        balance_btc = D(acct.get("balance") if acct.get("balance") is not None else (acct.get("equity") or 0))
        if spot_usd <= ZERO and acct.get("index_price") is not None:
            spot_usd = opt_dec(acct.get("index_price")) or ZERO

        acct_type = str(acct.get("type") or "").strip().lower()
        acct_id_str = str(acct.get("id") or "").strip()
        acct_user_str = str(acct.get("username") or "").strip()
        if self.mode != "SHADOW_ONLY" and (acct_id_str == "0" or (acct_type == "main" and not self.allow_main_account)):
            asof_now, srv_now = _co_sampled_times()
            return ExchangeFacts(
                asof_ms=asof_now,
                server_time_ms=srv_now,
                spot_usd=spot_usd,
                equity_btc=ZERO,
                available_funds_btc=ZERO,
                initial_margin_btc=ZERO,
                maintenance_margin_btc=ZERO,
                positions=(),
                open_orders=(),
                open_orders_complete=False,
                history_complete=False,
                recent_orders_by_label={},
                recent_trades=(),
                tx_logs=(),
                tx_logs_complete=False,
                short_book=None,
                long_book=None,
                short_spec=short_spec,
                long_spec=long_spec,
                subaccount_id=self.subaccount_id,
                api_error=f"main_account_forbidden:type={acct.get('type')}:id={acct.get('id')}",
                balance_btc=ZERO,
                portfolio_margining_enabled=pm_enabled,
                margin_model=margin_model,
                account_type=acct_type,
                trades_complete=False,
                positions_complete=False,
                clock_rtt_ok=self._last_clock_rtt_ok,
                authenticated_account_id=acct_id_str,
                authenticated_account_username=acct_user_str,
                venue_host=self._host,
            )

        if self.subaccount_id:
            acct_ids = {x for x in (acct_id_str, acct_user_str) if x}
            if str(self.subaccount_id).strip() not in acct_ids:
                asof_now, srv_now = _co_sampled_times()
                return ExchangeFacts(
                    asof_ms=asof_now,
                    server_time_ms=srv_now,
                    spot_usd=spot_usd,
                    equity_btc=ZERO,
                    available_funds_btc=ZERO,
                    initial_margin_btc=ZERO,
                    maintenance_margin_btc=ZERO,
                    positions=(),
                    open_orders=(),
                    open_orders_complete=False,
                    history_complete=False,
                    recent_orders_by_label={},
                    recent_trades=(),
                    tx_logs=(),
                    tx_logs_complete=False,
                    short_book=None,
                    long_book=None,
                    short_spec=short_spec,
                    long_spec=long_spec,
                    subaccount_id=self.subaccount_id,
                    api_error=f"subaccount_mismatch:expected={self.subaccount_id}:got={acct.get('id')}/{acct.get('username')}",
                    balance_btc=ZERO,
                    portfolio_margining_enabled=pm_enabled,
                    margin_model=margin_model,
                    account_type=acct_type,
                    trades_complete=False,
                    positions_complete=False,
                    clock_rtt_ok=self._last_clock_rtt_ok,
                    authenticated_account_id=acct_id_str,
                    authenticated_account_username=acct_user_str,
                    venue_host=self._host,
                )

        # Fetch open_orders before positions (reduces spurious RX on concurrent TP fill), and books last for max freshness.
        raw_open = self._raw_call(
            "private/get_open_orders_by_currency", {"currency": "BTC"}, private=True, is_write=False
        ) or []
        open_orders = tuple(_order_from_deribit(o) for o in raw_open)

        by_lbl: dict[str, list[ExchangeOrder]] = {}
        for o in open_orders:
            if o.label:
                by_lbl.setdefault(o.label, []).append(o)

        # R-01: NEVER filter get_positions by kind="option"!
        raw_pos = self._raw_call("private/get_positions", {"currency": "BTC"}, private=True, is_write=False) or []
        positions = tuple(
            ExchangePosition(
                instrument_name=str(p["instrument_name"]),
                kind=str(p.get("kind") or "option").lower(),
                size=D(p["size"]),
                average_price=opt_dec(p.get("average_price")),
                mark_price=opt_dec(p.get("mark_price")),
                index_price=opt_dec(p.get("index_price")),
            )
            for p in raw_pos
            if D(p.get("size") or 0) != ZERO
        )
        if spot_usd <= ZERO:
            for p in positions:
                if p.index_price is not None and p.index_price > ZERO:
                    spot_usd = p.index_price
                    break

        recent_trades: tuple[VenueTrade, ...] = ()
        trades_complete = True
        if short_instrument or long_instrument:
            trades_by_id: dict[str, VenueTrade] = {}
            trades_complete = False
            tr_start = (
                max(0, int(episode_start_ms) - 120_000)
                if episode_start_ms is not None and episode_start_ms > 0
                else (server_ms - 72 * 3_600_000)
            )
            tr_end = server_ms + 60_000
            for _ in range(25):
                trades_res = self._raw_call(
                    "private/get_user_trades_by_currency_and_time",
                    {
                        "currency": "BTC",
                        "start_timestamp": tr_start,
                        "end_timestamp": tr_end,
                        "count": 200,
                        "sorting": "asc",
                    },
                    private=True,
                    is_write=False,
                )
                page_trades = trades_res.get("trades") if isinstance(trades_res, Mapping) else trades_res or []
                has_more = bool(isinstance(trades_res, Mapping) and trades_res.get("has_more"))
                prev_len = len(trades_by_id)
                max_ts = tr_start
                for t in page_trades:
                    vt = _trade_from_deribit(t)
                    trades_by_id[vt.trade_id] = vt
                    if vt.timestamp_ms > max_ts:
                        max_ts = vt.timestamp_ms
                if not has_more:
                    trades_complete = True
                    break
                if len(trades_by_id) == prev_len or max_ts <= tr_start:
                    tr_start = max_ts + 1
                else:
                    tr_start = max_ts
            recent_trades = tuple(sorted(trades_by_id.values(), key=lambda x: (x.timestamp_ms, x.trade_id)))

        tx_logs: list[TxLogEntry] = []
        tx_complete = False
        if need_tx_logs:
            if short_instrument or long_instrument or episode_start_ms is not None:
                end_ms = server_ms + 60_000
                start_ms = (
                    max(0, int(episode_start_ms) - 120_000)
                    if episode_start_ms is not None and episode_start_ms > 0
                    else (server_ms - 48 * 3_600_000)
                )
                cont = None
                for _ in range(15):
                    tx_res = self._raw_call(
                        "private/get_transaction_log",
                        {
                            "currency": "BTC",
                            "start_timestamp": start_ms,
                            "end_timestamp": end_ms,
                            "count": 200,
                            "continuation": cont,
                        },
                        private=True,
                        is_write=False,
                    )
                    rows = tx_res.get("logs") if isinstance(tx_res, Mapping) else []
                    tx_logs.extend(_tx_from_deribit(x) for x in rows)
                    cont = tx_res.get("continuation") if isinstance(tx_res, Mapping) else None
                    if not cont:
                        tx_complete = True
                        break

        _fetch_books()
        asof_done, srv_done = _co_sampled_times()
        return ExchangeFacts(
            asof_ms=asof_done,
            server_time_ms=srv_done,
            spot_usd=spot_usd,
            equity_btc=D(acct.get("equity") or 0),
            available_funds_btc=D(acct.get("available_funds") or 0),
            initial_margin_btc=D(acct.get("initial_margin") or 0),
            maintenance_margin_btc=D(acct.get("maintenance_margin") or 0),
            positions=positions,
            open_orders=open_orders,
            open_orders_complete=True,
            history_complete=trades_complete,
            recent_orders_by_label={k: tuple(v) for k, v in by_lbl.items()},
            recent_trades=recent_trades,
            tx_logs=tuple(tx_logs),
            tx_logs_complete=tx_complete,
            short_book=short_book,
            long_book=long_book,
            short_spec=short_spec,
            long_spec=long_spec,
            subaccount_id=self.subaccount_id,
            balance_btc=balance_btc,
            portfolio_margining_enabled=pm_enabled,
            margin_model=margin_model,
            account_type=acct_type,
            trades_complete=trades_complete,
            positions_complete=True,
            clock_rtt_ok=self._last_clock_rtt_ok,
            authenticated_account_id=acct_id_str,
            authenticated_account_username=acct_user_str,
            venue_host=self._host,
        )


def _read_json_optional(path: Path) -> Any:
    try:
        return json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return None


def _opt_int_ms(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip()
        if s and (s.isdigit() or (s.startswith("-") and s[1:].isdigit())):
            return int(s)
    return None


def _extract_c_decision_ref_btc(
    *,
    link: Mapping[str, Any],
    cond: Mapping[str, Any],
    hand_dir: Path,
    side: str,
) -> Decimal | None:
    """Extract per-1.0-BTC net credit after entry fee strictly for non-blocking observation (Spec 2.2.3 & Task Doc 3.3)."""
    try:
        contract_map = cond.get("contract") if isinstance(cond.get("contract"), Mapping) else {}
        t0 = link.get("t0") if isinstance(link.get("t0"), Mapping) else {}
        econ = t0.get("economy") if isinstance(t0.get("economy"), Mapping) else {}
        qty_raw = (
            (contract_map or {}).get("quantity_btc")
            or ((t0.get("contract") if isinstance(t0.get("contract"), Mapping) else {}) or {}).get("quantity_btc")
            or 1
        )
        try:
            qty_dec = D(qty_raw)
        except Exception:
            qty_dec = ONE
        if qty_dec <= ZERO:
            qty_dec = ONE

        net_entry = opt_dec((econ or {}).get("net_credit_after_entry_fee_btc"))
        if net_entry is not None:
            return (net_entry / qty_dec).quantize(SAT)

        src = _read_json_optional(hand_dir / "evidence" / "source.json")
        if isinstance(src, Mapping):
            cases = src.get("cases")
            if isinstance(cases, list):
                for case in cases:
                    if not isinstance(case, Mapping):
                        continue
                    l1_c = decision_seal.extract_case_entry(case, "L1.contract").get("values")
                    c_contract = l1_c if isinstance(l1_c, Mapping) else (case.get("contract") if isinstance(case.get("contract"), Mapping) else {})
                    l1_e = decision_seal.extract_case_entry(case, "L1.economics").get("values")
                    c_econ = l1_e if isinstance(l1_e, Mapping) else (case.get("economics") if isinstance(case.get("economics"), Mapping) else {})
                    c_side = str(c_contract.get("side") or "").lower()
                    if side and c_side and c_side != side.lower():
                        continue
                    c_net = opt_dec(c_econ.get("net_credit_after_entry_fee_btc"))
                    if c_net is not None:
                        c_qty = opt_dec(c_contract.get("quantity_btc")) or ONE
                        if c_qty <= ZERO:
                            c_qty = ONE
                        return (c_net / c_qty).quantize(SAT)
    except Exception:
        return None
    return None


def _authorize_revoke_event_for_hand_detailed(
    ev: Mapping[str, Any],
    *,
    dossier_id: str,
    hand_id: str,
    p5_episode_id: str,
    condition_sha256: str,
    cond_triggered: bool,
    side: str = "",
    short_strike_usd: Decimal | None = None,
    expiry_ms: int = 0,
    frozen_c_ids: set[str] | frozenset[str] = frozenset(),
    hand_dir: Path | None = None,
    direct_sealed: bool = False,
    actual_es_fill_ms: int | None = None,
) -> tuple[bool, str, str, str | None, str | None, dict[str, Any]]:
    """Positive-only revoke event authorization returning (ok, action, scope, exec_ep, cond_sha, meta)."""
    def _fail(reason: str) -> tuple[bool, str, str, str | None, str | None, dict[str, Any]]:
        return False, "REVOKE_UNVERIFIED_ATTRIBUTION", "UNVERIFIED", None, None, {
            "fail_reason": reason,
            "evidence_verified": False,
        }

    ev_ep = str(ev.get("episode_id") or "").strip()
    if ev_ep and p5_episode_id and ev_ep != str(p5_episode_id):
        return _fail("episode_id_mismatch")

    rbody = ev.get("body") if isinstance(ev.get("body"), Mapping) else None
    if not isinstance(rbody, Mapping):
        return _fail("missing_revoke_body")

    proto = str(rbody.get("protocol_status") or "")
    attrib = str(rbody.get("discretionary_revoke_attribution") or "")
    act_s = str(rbody.get("shadow_action") or "")
    if (
        proto == "DISCRETIONARY_REVOKE_UNVERIFIED"
        or attrib == "UNVERIFIED"
        or act_s == "REVOKE_UNVERIFIED_ATTRIBUTION"
    ):
        return _fail(str(rbody.get("unverified_reason") or "revoke_marked_unverified"))

    auth = rbody.get("revoke_authorization")
    if act_s == "REVOKE_ALIGNED":
        if not cond_triggered:
            return _fail("mechanical_condition_not_triggered")
        if proto not in {"", "ALIGNED", "REVOKE_VERIFIED"}:
            return _fail("invalid_aligned_protocol_status")
        if isinstance(auth, Mapping):
            if (
                auth.get("authorized") is not True
                or str(auth.get("path") or "") != "MECHANICAL_M1"
                or (auth.get("dossier_id") and str(auth.get("dossier_id")) != str(dossier_id))
                or (auth.get("hand_id") and str(auth.get("hand_id")) != str(hand_id))
                or (auth.get("p5_episode_id") and str(auth.get("p5_episode_id")) != str(p5_episode_id))
                or (auth.get("review_id") and str(auth.get("review_id")) != str(rbody.get("review_id") or ""))
            ):
                return _fail("aligned_auth_identity_mismatch")
        return True, "REVOKE_ALIGNED", "MECHANICAL_M1", None, (condition_sha256 or None), {
            "fail_reason": None,
            "evidence_verified": False,
        }

    if act_s == "REVOKE_DISCRETIONARY":
        if proto != "DISCRETIONARY_REVOKE" or attrib != "VERIFIED":
            return _fail("invalid_discretionary_protocol_status")
        if not isinstance(auth, Mapping):
            return _fail("missing_revoke_authorization")
        if (
            auth.get("version") != "live_revoke_auth@1"
            or auth.get("authorized") is not True
            or not dossier_id
            or not hand_id
            or not p5_episode_id
            or str(auth.get("dossier_id") or "") != str(dossier_id)
            or str(auth.get("hand_id") or "") != str(hand_id)
            or str(auth.get("p5_episode_id") or "") != str(p5_episode_id)
        ):
            return _fail("auth_identity_mismatch")
        rev_id = str(rbody.get("review_id") or "")
        in_sha = str(rbody.get("input_sha256") or "")
        auth_csha = str(auth.get("condition_sha256") or "")
        if (
            not rev_id
            or str(auth.get("review_id") or "") != rev_id
            or not in_sha
            or str(auth.get("input_sha256") or "") != in_sha
            or not auth_csha
            or (condition_sha256 and auth_csha != str(condition_sha256))
        ):
            return _fail("auth_digest_mismatch")
        c_ids = auth.get("c_ids")
        ctx_ref = auth.get("auth_context_ref")
        if not isinstance(c_ids, list) or not c_ids or not isinstance(ctx_ref, str) or not ctx_ref.strip():
            return _fail("missing_c_ids_or_context_ref")
        scope = str(auth.get("scope") or "")
        path = str(auth.get("path") or "")
        exec_ep = str(auth.get("exec_episode_id") or "").strip() or None
        if scope == "POST_ES_POSITION" and path != "POST_ES_DISCRETIONARY":
            return _fail("invalid_post_es_path")
        if scope == "PRE_ES_ENTRY" and path != "PRE_ES_ENTRY":
            return _fail("invalid_pre_es_path")
        if scope not in {"POST_ES_POSITION", "PRE_ES_ENTRY"}:
            return _fail("unsupported_auth_scope")
        if scope == "POST_ES_POSITION" and not exec_ep:
            return _fail("missing_exec_episode_id")

        require_indep = bool(direct_sealed or "qualified_evidence" in auth or "evidence_sha256" in auth)
        ran_indep_verify = bool(side and short_strike_usd is not None and expiry_ms > 0)
        if ran_indep_verify:
            ev_ts = (
                _opt_int_ms(ev.get("decided_at_ms"))
                or _opt_int_ms(ev.get("recorded_at_ms"))
                or _opt_int_ms(ev.get("observed_at_ms"))
            )
            ok_ev, ev_reason = decision_seal.verify_p5_revoke_evidence(
                auth,
                rbody,
                side=side,
                short_strike_usd=short_strike_usd,
                expiry_ms=expiry_ms,
                frozen_c_ids=frozen_c_ids,
                hand_dir=hand_dir,
                actual_es_fill_ms=actual_es_fill_ms,
                event_ts_ms=ev_ts,
                require_independent_evidence=require_indep,
            )
            if not ok_ev:
                return _fail(ev_reason)
        elif require_indep:
            return _fail("missing_contract_for_independent_verify")

        if scope == "POST_ES_POSITION":
            tw = auth.get("touch_witness")
            try:
                es_fill_ms = _opt_int_ms(auth.get("es_fill_at_ms"))
                tw_ts = _opt_int_ms(tw.get("timestamp_ms")) if isinstance(tw, Mapping) else None
                tw_px = opt_dec(tw.get("price_usd")) if isinstance(tw, Mapping) else None
            except (DecimalException, TypeError, ValueError):
                return _fail("invalid_touch_witness_numbers")
            if not ran_indep_verify and (
                auth.get("touch_status") != "CONFIRMED_TOUCHED"
                or tw_ts is None
                or tw_ts <= 0
                or tw_px is None
                or not tw_px.is_finite()
                or tw_px <= ZERO
                or es_fill_ms is None
                or es_fill_ms <= 0
                or tw_ts < es_fill_ms
                or not exec_ep
            ):
                return _fail("invalid_post_es_touch_witness")
            return True, "REVOKE_DISCRETIONARY", "POST_ES_POSITION", exec_ep, auth_csha, {
                "fail_reason": None,
                "es_fill_at_ms": es_fill_ms,
                "touch_ts_ms": tw_ts,
                "touch_price_usd": tw_px,
                "evidence_verified": require_indep,
            }
        return True, "REVOKE_PRE_ES_ENTRY", "PRE_ES_ENTRY", exec_ep, auth_csha, {
            "fail_reason": None,
            "evidence_verified": require_indep,
        }

    return _fail("unsupported_shadow_action")


def _authorize_revoke_event_for_hand(
    ev: Mapping[str, Any],
    *,
    dossier_id: str,
    hand_id: str,
    p5_episode_id: str,
    condition_sha256: str,
    cond_triggered: bool,
) -> tuple[bool, str, str, str | None, str | None]:
    """Positive-only revoke event authorization returning (ok, normalized_action, scope, exec_episode_id, cond_sha)."""
    ok, act, scope, exec_ep, csha, _ = _authorize_revoke_event_for_hand_detailed(
        ev,
        dossier_id=dossier_id,
        hand_id=hand_id,
        p5_episode_id=p5_episode_id,
        condition_sha256=condition_sha256,
        cond_triggered=cond_triggered,
    )
    return ok, act, scope, exec_ep, csha


def _path_exists_safe(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return True


def _mechanical_condition_binding_from_episode(
    episode_dir: Path,
    frozen: Mapping[str, Any],
) -> dict[str, str] | None:
    """Verify frozen condition digest directly against episode.json without importing dossier/tracking."""
    meta = _read_json_optional(episode_dir / "episode.json")
    if not isinstance(meta, dict) or meta.get("episode_id") != episode_dir.name:
        return None
    hand_id = str(meta.get("hand_id") or "")
    if not hand_id:
        return None
    if "frozen_condition_sha256" in meta:
        if decision_seal.sha(decision_seal.encode(frozen)) != meta.get("frozen_condition_sha256"):
            return None
        csha = meta.get("condition_sha256")
        if not isinstance(csha, str) or not csha:
            return None
        return {
            "dossier_id": episode_dir.parent.parent.name,
            "hand_id": hand_id,
            "p5_episode_id": episode_dir.name,
            "condition_sha256": csha,
        }
    return None


def _mechanical_check_receipt(
    ev,
    path,
    dossier_id,
    hand_id,
    p5_episode_id,
    *,
    legacy_ctx: dict[str, Any] | None = None,
):
    """Accept only the fixed-clock check writer, independently of AI review events."""
    observed, available, recorded = (ev.get(k) for k in ("observed_at_ms", "available_at_ms", "recorded_at_ms"))
    body = ev.get("body")
    if (not isinstance(body, dict) or ev.get("episode_id") != p5_episode_id
            or ev.get("scope") != "AFTER_ENTRY_OR_UNCLOCKED" or ev.get("mode") != "SHADOW_ONLY"
            or any(type(t) is not int for t in (observed, available, recorded))
            or not 0 < observed <= available <= recorded):
        return None
    result, used = body.get("result"), body.get("path_used")
    if (not isinstance(result, dict) or result.get("status") != "triggered"
            or result.get("check_at_ms") != observed or not isinstance(used, dict)
            or ev.get("event_id") != path.stem):
        return None
    binding = body.get("mechanical_condition")
    frozen_path = path.parent.parent / "condition.json"
    if binding is None:
        # Original native checker records predate the inline binding. Authenticate against their frozen input.
        if legacy_ctx is not None and "frozen" in legacy_ctx:
            frozen = legacy_ctx["frozen"]
            meta = legacy_ctx["meta"]
        else:
            frozen = _read_json_optional(frozen_path)
            meta = _read_json_optional(frozen_path.with_name("episode.json"))
            if legacy_ctx is not None:
                legacy_ctx["frozen"] = frozen
                legacy_ctx["meta"] = meta
        if (path.stem != decision_seal.identity("check", observed, used, available)
                or not isinstance(meta, dict) or meta.get("hand_id") != hand_id or meta.get("episode_id") != p5_episode_id
                or not isinstance(frozen, dict) or "confirmation_excerpt" not in frozen
                or player_condition.check_condition(frozen_path, used, observed) != result):
            return None
        if legacy_ctx is not None and "binding" in legacy_ctx:
            binding = legacy_ctx["binding"]
        else:
            binding = _mechanical_condition_binding_from_episode(path.parent.parent, frozen)
            if legacy_ctx is not None:
                legacy_ctx["binding"] = binding
        if not binding or binding.get("hand_id") != hand_id:
            return None
        digest = binding["condition_sha256"]
    else:
        if (not isinstance(binding, dict)
                or path.stem != decision_seal.identity("check", observed, used, available, result, binding)
                or binding.get("dossier_id") != dossier_id
                or binding.get("hand_id") != hand_id or binding.get("p5_episode_id") != p5_episode_id):
            return None
        digest = binding.get("condition_sha256")
    if not isinstance(digest, str) or len(digest) != 64:
        return None
    return digest, observed, recorded


def _scan_episode_events(
    ev_dir: Path | Sequence[Path] | None,
    *,
    dossier_id: str = "",
    hand_id: str = "",
    p5_episode_id: str = "",
    condition_sha256: str = "",
    side: str = "",
    short_strike_usd: Decimal | None = None,
    expiry_ms: int = 0,
    frozen_c_ids: set[str] | frozenset[str] = frozenset(),
    hand_dir: Path | None = None,
    direct_sealed: bool = False,
) -> dict[str, Any]:
    """Scan one or more events/ directories via os.scandir with per-file & permission isolation."""
    revoked = False
    rev_id: str | None = None
    rev_act: str | None = None
    rev_at: int | None = None
    rev_auth_scope: str | None = None
    rev_exec_ep_id: str | None = None
    rev_cond_sha: str | None = None
    rev_es_fill_ms: int | None = None
    rev_touch_ts_ms: int | None = None
    rev_touch_px: Decimal | None = None
    rev_ev_verified = False
    unverified_rev_act: str | None = None
    mechanical_checks = []
    cond_triggered = False
    cond_triggered_at: int | None = None
    shadow_exited = False
    latest_valid_review_ts = 0
    latest_fail_ts = 0
    latest_ev_unavail_key: tuple[int, str] = (0, "")
    latest_ev_ok_key: tuple[int, str] = (0, "")
    latest_p5_review: tuple[int, str, str, str | None] = (0, "", "", None)
    entry_revalidations: list[tuple[int, str, Mapping[str, Any]]] = []
    events_readable = True
    read_error: str | None = None

    ev_dirs: list[Path] = []
    if isinstance(ev_dir, Path):
        ev_dirs = [ev_dir]
    elif ev_dir is not None:
        ev_dirs = [Path(p) for p in ev_dir if p is not None]

    if ev_dirs:
        event_paths: list[Path] = []
        seen_paths: set[str] = set()
        for d in ev_dirs:
            try:
                with os.scandir(d) as it:
                    dir_paths = sorted(
                        (Path(entry.path) for entry in it if entry.name.endswith(".json")),
                        key=lambda p: p.name,
                    )
                for p in dir_paths:
                    key_p = str(p.resolve())
                    if key_p not in seen_paths:
                        seen_paths.add(key_p)
                        event_paths.append(p)
            except FileNotFoundError:
                continue
            except OSError as exc:
                events_readable = False
                read_error = read_error or f"events_dir_oserror:{exc}"

        ai_revoke_rows: list[tuple[int, str, Mapping[str, Any]]] = []
        legacy_ctx: dict[str, Any] = {}
        for p in event_paths:
            try:
                ev = _read_json_optional(p)
                if not isinstance(ev, dict):
                    events_readable = False
                    read_error = read_error or f"corrupt_event_json:{p.name}"
                    continue
                ev_ep = str(ev.get("episode_id") or "").strip()
                if ev_ep and p5_episode_id and ev_ep != str(p5_episode_id):
                    continue
                kind = str(ev.get("kind") or "")
                if kind == "AI_REVOKE":
                    if not isinstance(ev.get("body"), Mapping):
                        events_readable = False
                        read_error = read_error or f"malformed_ai_revoke:{p.name}"
                        continue
                    ev_ts = _opt_int_ms(ev.get("recorded_at_ms"))
                    if ev_ts is None:
                        ev_ts = _opt_int_ms(ev.get("decided_at_ms"))
                    if ev_ts is None:
                        ev_ts = _opt_int_ms(ev.get("observed_at_ms")) or 0
                    ai_revoke_rows.append((ev_ts, p.name, ev))
                elif kind == "AI_HOLD":
                    ev_ts = (
                        _opt_int_ms(ev.get("recorded_at_ms"))
                        or _opt_int_ms(ev.get("decided_at_ms"))
                        or _opt_int_ms(ev.get("observed_at_ms"))
                        or 0
                    )
                    rbody = ev.get("body") if isinstance(ev.get("body"), Mapping) else {}
                    ev_unavail = (
                        rbody.get("new_qualified_data_present") is False
                        or rbody.get("evidence_status") == "EVIDENCE_UNAVAILABLE"
                        or rbody.get("hold_verified") is False
                    )
                    if ev_unavail:
                        latest_ev_unavail_key = max(latest_ev_unavail_key, (ev_ts, p.name))
                        fail_st = "evidence_unavailable"
                    else:
                        latest_valid_review_ts = max(latest_valid_review_ts, ev_ts)
                        latest_ev_ok_key = max(latest_ev_ok_key, (ev_ts, p.name))
                        fail_st = None
                    latest_p5_review = max(latest_p5_review, (ev_ts, p.name, kind, fail_st))
                elif kind == "AI_HOLD_UNKNOWN":
                    ev_ts = (
                        _opt_int_ms(ev.get("recorded_at_ms"))
                        or _opt_int_ms(ev.get("decided_at_ms"))
                        or _opt_int_ms(ev.get("observed_at_ms"))
                        or 0
                    )
                    rbody = ev.get("body") if isinstance(ev.get("body"), Mapping) else {}
                    ev_unavail = (
                        rbody.get("new_qualified_data_present") is False
                        or rbody.get("evidence_status") == "EVIDENCE_UNAVAILABLE"
                    )
                    if ev_unavail:
                        latest_ev_unavail_key = max(latest_ev_unavail_key, (ev_ts, p.name))
                        fail_st = "evidence_unavailable"
                    else:
                        latest_valid_review_ts = max(latest_valid_review_ts, ev_ts)
                        fail_st = None
                    latest_p5_review = max(latest_p5_review, (ev_ts, p.name, kind, fail_st))
                elif kind == "HOLD_REVIEW_PASSED":
                    ev_ts = (
                        _opt_int_ms(ev.get("recorded_at_ms"))
                        or _opt_int_ms(ev.get("decided_at_ms"))
                        or _opt_int_ms(ev.get("observed_at_ms"))
                        or 0
                    )
                    latest_valid_review_ts = max(latest_valid_review_ts, ev_ts)
                    latest_ev_ok_key = max(latest_ev_ok_key, (ev_ts, p.name))
                    latest_p5_review = max(latest_p5_review, (ev_ts, p.name, kind, None))
                elif kind == "CONDITION_TRIGGERED":
                    receipt = _mechanical_check_receipt(
                        ev,
                        p,
                        dossier_id,
                        hand_id,
                        p5_episode_id,
                        legacy_ctx=legacy_ctx,
                    )
                    if receipt and (not condition_sha256 or receipt[0] == condition_sha256):
                        mechanical_checks.append(receipt)
                    cond_triggered = True
                    obs_ts = (
                        _opt_int_ms(ev.get("observed_at_ms"))
                        or _opt_int_ms(ev.get("recorded_at_ms"))
                        or _opt_int_ms(ev.get("decided_at_ms"))
                        or 0
                    )
                    cond_triggered_at = max(cond_triggered_at or 0, obs_ts)
                elif kind == "HOLD_REVIEW_FAILED":
                    fail_ts = (
                        _opt_int_ms(ev.get("recorded_at_ms"))
                        or _opt_int_ms(ev.get("observed_at_ms"))
                        or _opt_int_ms(ev.get("decided_at_ms"))
                        or 0
                    )
                    latest_fail_ts = max(latest_fail_ts, fail_ts)
                    rbody = ev.get("body") if isinstance(ev.get("body"), Mapping) else {}
                    fail_st = str(rbody.get("stage") or "").strip() or None
                    latest_p5_review = max(latest_p5_review, (fail_ts, p.name, kind, fail_st))
                elif kind == "SHADOW_EXITED":
                    shadow_exited = True
                elif kind == "ENTRY_REVALIDATED":
                    rbody = ev.get("body")
                    if not isinstance(rbody, Mapping):
                        events_readable = False
                        read_error = read_error or f"malformed_entry_revalidated:{p.name}"
                        continue
                    reval_ts = (
                        _opt_int_ms(rbody.get("revalidated_at_ms"))
                        or _opt_int_ms(ev.get("decided_at_ms"))
                        or _opt_int_ms(ev.get("recorded_at_ms"))
                        or 0
                    )
                    entry_revalidations.append((reval_ts, p.name, ev))
            except Exception as exc:
                events_readable = False
                read_error = read_error or f"event_parse_error:{p.name}:{exc}"
                continue

        # P5 active AI hold review / AI_REVOKE authorization retired in V2.3.1.
        # Record historical review metadata for audit visibility only; never grant live revoke authority.
        for ev_ts, fname, ev in ai_revoke_rows:
            latest_p5_review = max(latest_p5_review, (ev_ts, fname, "AI_REVOKE", "retired_no_live_authority"))

    hold_llm_unavail = False
    hold_ev_unavail = False
    last_rev_ts, _, last_rev_kind, last_fail_stage = latest_p5_review
    return {
        "revoked": revoked,
        "revoke_review_id": rev_id,
        "revoke_shadow_action": rev_act if rev_act else unverified_rev_act,
        "revoke_at_ms": rev_at,
        "revoke_auth_scope": rev_auth_scope,
        "revoke_exec_episode_id": rev_exec_ep_id,
        "revoke_condition_sha256": rev_cond_sha,
        "revoke_es_fill_at_ms": rev_es_fill_ms,
        "revoke_touch_ts_ms": rev_touch_ts_ms,
        "revoke_touch_price_usd": rev_touch_px,
        "revoke_evidence_verified": rev_ev_verified,
        "mechanical_checks": tuple(mechanical_checks),
        "condition_triggered": cond_triggered,
        "condition_triggered_at_ms": cond_triggered_at,
        "hold_review_llm_unavailable": hold_llm_unavail,
        "hold_review_evidence_unavailable": hold_ev_unavail,
        "last_p5_review_kind": last_rev_kind or None,
        "last_p5_review_at_ms": last_rev_ts if last_rev_ts > 0 else None,
        "last_p5_fail_stage": last_fail_stage,
        "shadow_exited": shadow_exited,
        "entry_revalidations": entry_revalidations,
        "events_readable": events_readable,
        "read_error": read_error,
    }


def _degraded_contract_from_events(
    *,
    dossier_id: str,
    hand_id: str,
    p5_episode_id: str,
    ev_dir: Path | Sequence[Path] | None,
    reason: str,
    decision: str = "UNREADABLE",
    decided_at_ms: int = 0,
    link_recorded_at_ms: int = 0,
    link_state: str = "UNREADABLE",
    shadow_terminal_excluded: bool = False,
    side: str = "",
    short_strike_usd: Decimal | None = None,
    expiry_ms: int = 0,
    frozen_c_ids: set[str] | frozenset[str] = frozenset(),
    hand_dir: Path | None = None,
    direct_sealed: bool = False,
) -> P5DecisionContract:
    try:
        ev_info = _scan_episode_events(
            ev_dir,
            dossier_id=dossier_id,
            hand_id=hand_id,
            p5_episode_id=p5_episode_id,
            condition_sha256="",
            side=side,
            short_strike_usd=short_strike_usd,
            expiry_ms=expiry_ms,
            frozen_c_ids=frozen_c_ids,
            hand_dir=hand_dir,
            direct_sealed=direct_sealed,
        )
    except Exception as exc:
        ev_info = {
            "revoked": False,
            "revoke_review_id": None,
            "revoke_shadow_action": None,
            "revoke_at_ms": None,
            "revoke_auth_scope": None,
            "revoke_exec_episode_id": None,
            "revoke_condition_sha256": None,
            "condition_triggered": False,
            "condition_triggered_at_ms": None,
            "hold_review_llm_unavailable": False,
            "shadow_exited": False,
            "entry_revalidations": [],
            "events_readable": False,
            "read_error": f"events_scan_failed:{exc}",
        }
    return P5DecisionContract(
        dossier_id=dossier_id,
        hand_id=hand_id,
        episode_id=p5_episode_id,
        decision_id="",
        decision=decision,
        side="",
        short_instrument="",
        long_instrument="",
        short_strike_usd=ZERO,
        long_strike_usd=ZERO,
        expiry_ms=0,
        decided_at_ms=decided_at_ms,
        link_recorded_at_ms=link_recorded_at_ms,
        link_state=link_state,
        decision_sha256="",
        condition_sha256="",
        input_sha256="",
        raw_sha256="",
        revoked=bool(ev_info["revoked"]),
        revoke_review_id=ev_info["revoke_review_id"],
        revoke_shadow_action=ev_info["revoke_shadow_action"],
        revoke_at_ms=ev_info["revoke_at_ms"],
        revoke_auth_scope=ev_info["revoke_auth_scope"],
        revoke_exec_episode_id=ev_info["revoke_exec_episode_id"],
        revoke_condition_sha256=ev_info["revoke_condition_sha256"],
        revoke_es_fill_at_ms=ev_info.get("revoke_es_fill_at_ms"),
        revoke_touch_ts_ms=ev_info.get("revoke_touch_ts_ms"),
        revoke_touch_price_usd=ev_info.get("revoke_touch_price_usd"),
        revoke_evidence_verified=bool(ev_info.get("revoke_evidence_verified", False)),
        mechanical_checks=ev_info.get("mechanical_checks", ()),
        condition_triggered=bool(ev_info["condition_triggered"]),
        condition_triggered_at_ms=ev_info["condition_triggered_at_ms"],
        hold_review_llm_unavailable=bool(ev_info["hold_review_llm_unavailable"]),
        hold_review_evidence_unavailable=bool(ev_info.get("hold_review_evidence_unavailable", False)),
        last_p5_review_kind=ev_info.get("last_p5_review_kind"),
        last_p5_review_at_ms=ev_info.get("last_p5_review_at_ms"),
        last_p5_fail_stage=ev_info.get("last_p5_fail_stage"),
        shadow_terminal_excluded=bool(shadow_terminal_excluded or ev_info.get("shadow_exited")),
        facts_readable=False,
        read_error=ev_info["read_error"] or reason,
    )


def _read_shadow_exit_snapshot(dossier_root: Path | None, dossier_id: str, hand_id: str) -> Mapping[str, Any] | None:
    if dossier_root is None or not dossier_id or not hand_id:
        return None
    sx_meta = _read_json_optional(dossier_root / "dossiers" / dossier_id / "hands" / hand_id / "tracking" / "shadow_exit.json")
    snap = sx_meta.get("snapshot") if isinstance(sx_meta, Mapping) else None
    return snap if isinstance(snap, Mapping) else None


def _parse_direct_sealed_hand_contract(
    dossier_dir: Path,
    hand_dir: Path,
    *,
    ep_dir_hint: Path | None = None,
    ep_hint_lookup: Callable[[str], Path | None] | None = None,
    realtime_now_ms: int | None = None,
    is_consumed: Callable[..., bool] | None = None,
) -> tuple[P5DecisionContract | None, dict[str, Any] | None]:
    """Direct sealed admission directly from verified `decision.json` without tracking/link.json."""
    dec_path = hand_dir / "decision.json"
    if not _path_exists_safe(dec_path):
        return None, None
    dec = _read_json_optional(dec_path)
    if not isinstance(dec, dict):
        return _degraded_contract_from_events(
            dossier_id=dossier_dir.name,
            hand_id=hand_dir.name,
            p5_episode_id=ep_dir_hint.name if ep_dir_hint is not None else "",
            ev_dir=hand_dir / "events",
            reason="corrupt_decision_json",
            link_state="DIRECT_SEALED",
        ), {"hold_review_llm_unavailable": False, "shadow_exit_snapshot": None}

    judgment_pre = dec.get("judgment") if isinstance(dec.get("judgment"), Mapping) else {}
    action_pre = str(judgment_pre.get("action") or dec.get("action") or dec.get("decision") or "")
    if action_pre and action_pre != "Accept":
        return None, None

    if realtime_now_ms is not None:
        exp_doc = _read_json_optional(hand_dir / "expected.json")
        if isinstance(exp_doc, dict):
            auth_exp = _opt_int_ms(exp_doc.get("expiry_ms"))
            if auth_exp is not None and auth_exp > 0 and auth_exp <= realtime_now_ms:
                return None, None

    pre_attempt_id = str(dec.get("attempt_id") or "")
    try:
        dec_bytes = dec_path.read_bytes()
        pre_dec_sha = hashlib.sha256(dec_bytes).hexdigest()
    except OSError:
        pre_dec_sha = ""
    if is_consumed is not None and pre_attempt_id and pre_dec_sha and is_consumed(
        hand_id=hand_dir.name,
        decision_id=pre_attempt_id,
        decision_sha256=pre_dec_sha,
    ):
        return None, None

    try:
        sealed = decision_seal.verify_sealed_hand_decision(hand_dir, expected_dossier_id=dossier_dir.name)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        deg = _degraded_contract_from_events(
            dossier_id=dossier_dir.name,
            hand_id=hand_dir.name,
            p5_episode_id=ep_dir_hint.name if ep_dir_hint is not None else "",
            ev_dir=[hand_dir / "events"] + ([ep_dir_hint / "events"] if ep_dir_hint is not None else []),
            reason=f"direct_seal_invalid:{exc}",
            decision=action_pre or "Accept",
            decided_at_ms=_opt_int_ms(dec.get("decided_at_ms")) or 0,
            link_recorded_at_ms=_opt_int_ms(dec.get("decided_at_ms")) or 0,
            link_state="DIRECT_SEALED",
            hand_dir=hand_dir,
            direct_sealed=True,
        )
        return deg, {"hold_review_llm_unavailable": deg.hold_review_llm_unavailable, "shadow_exit_snapshot": None}

    attempt = sealed["attempt"]
    judgment = attempt.get("judgment") if isinstance(attempt.get("judgment"), Mapping) else {}
    action = str(judgment.get("action") or "")
    if action != "Accept":
        return None, None

    contract_map = sealed["contract"]
    cond_plan = sealed["condition_plan"] or {}
    side = str(judgment.get("side") or contract_map.get("side") or "").lower()
    if side not in {"put", "call"}:
        return None, None

    short_strike = D(contract_map["short_strike_usd"])
    long_strike = D(contract_map["long_strike_usd"])
    expiry_ms = _opt_int_ms(contract_map.get("expiry_ms"))
    decided_at_ms = _opt_int_ms(dec.get("decided_at_ms"))
    if expiry_ms is None or expiry_ms <= 0 or decided_at_ms is None:
        return _degraded_contract_from_events(
            dossier_id=dossier_dir.name,
            hand_id=hand_dir.name,
            p5_episode_id=ep_dir_hint.name if ep_dir_hint is not None else "",
            ev_dir=hand_dir / "events",
            reason="missing_or_invalid_timestamps",
            link_state="DIRECT_SEALED",
        ), {"hold_review_llm_unavailable": False, "shadow_exit_snapshot": None}

    if realtime_now_ms is not None and expiry_ms <= realtime_now_ms:
        return None, None

    ep_dir = ep_dir_hint
    episodes_dir = dossier_dir / "episodes"
    if ep_dir is None and ep_hint_lookup is not None:
        ep_dir = ep_hint_lookup(hand_dir.name)
    elif ep_dir is None and ep_hint_lookup is None and episodes_dir.is_dir():
        try:
            with os.scandir(episodes_dir) as it_ep:
                for entry in sorted(it_ep, key=lambda e: e.name):
                    if not entry.name.startswith("episode_"):
                        continue
                    cand_ep = Path(entry.path)
                    ep_meta = _read_json_optional(cand_ep / "episode.json")
                    if isinstance(ep_meta, dict) and str(ep_meta.get("hand_id") or "") == hand_dir.name:
                        ep_dir = cand_ep
                        break
        except OSError:
            ep_dir = None

    cond_sha = str(sealed["condition_sha256"])
    dec_sha = str(sealed["decision_sha256"])
    in_sha = str(sealed["input_sha256"])
    raw_sha = str(sealed["raw_sha256"])
    dec_attempt_id = str(dec.get("attempt_id") or "")
    p5_ep_id = (
        ep_dir.name
        if ep_dir is not None
        else decision_seal.identity("episode", dossier_dir.name, hand_dir.name, dec_attempt_id, cond_sha)
    )
    expected_chash = compute_contract_hash(
        dossier_id=dossier_dir.name,
        hand_id=hand_dir.name,
        p5_episode_id=p5_ep_id,
        decision_sha256=dec_sha,
        condition_sha256=cond_sha,
        short_instrument=str(contract_map["short_instrument"]),
        long_instrument=str(contract_map["long_instrument"]),
        expiry_ms=expiry_ms,
    )
    if is_consumed is not None and is_consumed(
        hand_id=hand_dir.name,
        p5_episode_id=p5_ep_id,
        contract_hash=expected_chash,
        decision_id=dec_attempt_id,
        decision_sha256=dec_sha,
    ):
        return None, None

    _, frozen_c_ids = decision_seal.extract_frozen_c_ids(cond_plan.get("accepted_conditions"))
    ev_dirs = [hand_dir / "events"]
    if ep_dir is not None:
        ev_dirs.append(ep_dir / "events")
    ev_info = _scan_episode_events(
        ev_dirs,
        dossier_id=dossier_dir.name,
        hand_id=hand_dir.name,
        p5_episode_id=p5_ep_id,
        condition_sha256=cond_sha,
        side=side,
        short_strike_usd=short_strike,
        expiry_ms=expiry_ms,
        frozen_c_ids=frozen_c_ids,
        hand_dir=hand_dir,
        direct_sealed=True,
    )
    matched_revals: list[tuple[int, str]] = []
    for reval_ts, fname, ev in ev_info.get("entry_revalidations") or ():
        rbody = ev.get("body") if isinstance(ev.get("body"), Mapping) else {}
        if (
            reval_ts > 0
            and reval_ts >= decided_at_ms
            and str(rbody.get("verdict") or "") == "VALID"
            and str(rbody.get("dossier_id") or "") == dossier_dir.name
            and str(rbody.get("hand_id") or "") == hand_dir.name
            and str(rbody.get("episode_id") or "") == p5_ep_id
            and str(rbody.get("short_instrument") or "") == str(contract_map["short_instrument"])
            and str(rbody.get("long_instrument") or "") == str(contract_map["long_instrument"])
            and _opt_int_ms(rbody.get("expiry_ms")) == expiry_ms
            and str(rbody.get("decision_sha256") or "") == dec_sha
            and str(rbody.get("condition_sha256") or "") == cond_sha
        ):
            matched_revals.append((reval_ts, fname))
    best_reval_ts: int | None = None
    best_reval_hand_id: str | None = None
    best_reval_chash: str | None = None
    if matched_revals:
        best_reval_ts, _ = max(matched_revals, key=lambda item: (item[0], item[1]))
        best_reval_hand_id = hand_dir.name
        best_reval_chash = expected_chash

    hand_shadow_terminal = bool(
        _path_exists_safe(hand_dir / "tracking" / "shadow_exit.json")
        or _path_exists_safe(hand_dir / "tracking" / "terminal.json")
    )
    contract = P5DecisionContract(
        dossier_id=dossier_dir.name,
        hand_id=hand_dir.name,
        episode_id=p5_ep_id,
        decision_id=dec_attempt_id,
        decision=action,
        side=side,
        short_instrument=str(contract_map["short_instrument"]),
        long_instrument=str(contract_map["long_instrument"]),
        short_strike_usd=short_strike,
        long_strike_usd=long_strike,
        expiry_ms=expiry_ms,
        decided_at_ms=decided_at_ms,
        link_recorded_at_ms=decided_at_ms,
        link_state="DIRECT_SEALED",
        decision_sha256=dec_sha,
        condition_sha256=cond_sha,
        input_sha256=in_sha,
        raw_sha256=raw_sha,
        c_decision_ref_btc=sealed["c_decision_ref_btc"],
        revoked=bool(ev_info["revoked"]),
        revoke_review_id=ev_info["revoke_review_id"],
        revoke_shadow_action=ev_info["revoke_shadow_action"],
        revoke_at_ms=ev_info["revoke_at_ms"],
        revoke_auth_scope=ev_info["revoke_auth_scope"],
        revoke_exec_episode_id=ev_info["revoke_exec_episode_id"],
        revoke_condition_sha256=ev_info["revoke_condition_sha256"],
        revoke_es_fill_at_ms=ev_info.get("revoke_es_fill_at_ms"),
        revoke_touch_ts_ms=ev_info.get("revoke_touch_ts_ms"),
        revoke_touch_price_usd=ev_info.get("revoke_touch_price_usd"),
        revoke_evidence_verified=bool(ev_info.get("revoke_evidence_verified", False)),
        mechanical_checks=ev_info.get("mechanical_checks", ()),
        condition_triggered=bool(ev_info["condition_triggered"]),
        condition_triggered_at_ms=ev_info["condition_triggered_at_ms"],
        hold_review_llm_unavailable=bool(ev_info["hold_review_llm_unavailable"]),
        hold_review_evidence_unavailable=bool(ev_info.get("hold_review_evidence_unavailable", False)),
        last_p5_review_kind=ev_info.get("last_p5_review_kind"),
        last_p5_review_at_ms=ev_info.get("last_p5_review_at_ms"),
        last_p5_fail_stage=ev_info.get("last_p5_fail_stage"),
        entry_revalidated_at_ms=best_reval_ts,
        entry_revalidated_hand_id=best_reval_hand_id,
        entry_revalidated_contract_hash=best_reval_chash,
        shadow_terminal_excluded=bool(hand_shadow_terminal or ev_info.get("shadow_exited")),
        facts_readable=bool(ev_info["events_readable"]),
        read_error=ev_info["read_error"],
        direct_sealed=True,
        m1_invalidation=str(cond_plan.get("invalidation") or "") or None,
        m1_check_interval_ms=int(cond_plan.get("check_interval_ms") or 300_000),
        require_outside_at_t0=bool(cond_plan.get("require_outside_at_t0", True)),
    )
    aux_entry = {
        "hold_review_llm_unavailable": bool(ev_info["hold_review_llm_unavailable"]),
        "shadow_exit_snapshot": None,
    }
    return contract, aux_entry


def _parse_single_hand_contract(
    dossier_dir: Path,
    hand_dir: Path,
    *,
    ep_dir_hint: Path | None = None,
    ep_hint_lookup: Callable[[str], Path | None] | None = None,
    realtime_now_ms: int | None = None,
    is_consumed: Callable[..., bool] | None = None,
) -> tuple[P5DecisionContract | None, dict[str, Any] | None]:
    """Parse one hand's P5 files isolated from all other hands/dossiers (direct sealed OR legacy linked)."""
    link = _read_json_optional(hand_dir / "tracking" / "link.json")
    if not isinstance(link, dict):
        return _parse_direct_sealed_hand_contract(
            dossier_dir,
            hand_dir,
            ep_dir_hint=ep_dir_hint,
            ep_hint_lookup=ep_hint_lookup,
            realtime_now_ms=realtime_now_ms,
            is_consumed=is_consumed,
        )
    link_state = str(link.get("state") or "")
    if link_state not in _VALID_LINK_STATES:
        return None, None

    origin = link.get("origin") if isinstance(link.get("origin"), Mapping) else {}
    if origin.get("dossier_id") and str(origin["dossier_id"]) != dossier_dir.name:
        return None, None
    if origin.get("hand_id") and str(origin["hand_id"]) != hand_dir.name:
        return None, None

    link_recorded_at_ms = _opt_int_ms(link.get("recorded_at_ms"))
    origin_ep_id = str(origin.get("dossier_episode_id") or (ep_dir_hint.name if ep_dir_hint is not None else ""))
    origin_dec_id = str(origin.get("decision_id") or "")
    origin_dec_sha = str(origin.get("decision_sha256") or "")
    if is_consumed is not None and is_consumed(
        hand_id=hand_dir.name,
        p5_episode_id=origin_ep_id,
        decision_id=origin_dec_id,
        decision_sha256=origin_dec_sha,
    ):
        return None, None

    def _hand_authoritatively_expired() -> bool:
        if realtime_now_ms is None:
            return False
        auth_exp = _opt_int_ms(link.get("expiry_ms"))
        if auth_exp is None:
            auth_exp = _opt_int_ms(origin.get("expiry_ms"))
        if auth_exp is None:
            exp_doc = _read_json_optional(hand_dir / "expected.json")
            if isinstance(exp_doc, dict):
                auth_exp = _opt_int_ms(exp_doc.get("expiry_ms"))
        return auth_exp is not None and auth_exp > 0 and auth_exp <= realtime_now_ms

    episodes_dir = dossier_dir / "episodes"
    ep_dir = ep_dir_hint
    hand_shadow_terminal = bool(
        _path_exists_safe(hand_dir / "tracking" / "shadow_exit.json")
        or _path_exists_safe(hand_dir / "tracking" / "terminal.json")
    )
    try:
        if ep_dir is None and origin_ep_id and episodes_dir.is_dir():
            cand_ep = episodes_dir / origin_ep_id
            if cand_ep.is_dir():
                ep_dir = cand_ep
        if ep_dir is None and ep_hint_lookup is not None:
            ep_dir = ep_hint_lookup(hand_dir.name)
        if ep_dir is None and ep_hint_lookup is None and episodes_dir.is_dir():
            with os.scandir(episodes_dir) as it_ep:
                for entry in sorted(it_ep, key=lambda e: e.name):
                    if not entry.name.startswith("episode_"):
                        continue
                    cand_ep = Path(entry.path)
                    ep_meta = _read_json_optional(cand_ep / "episode.json")
                    if isinstance(ep_meta, dict) and str(ep_meta.get("hand_id") or "") == hand_dir.name:
                        ep_dir = cand_ep
                        break
    except OSError as exc:
        if _hand_authoritatively_expired():
            return None, None
        deg = _degraded_contract_from_events(
            dossier_id=dossier_dir.name,
            hand_id=hand_dir.name,
            p5_episode_id=origin_ep_id,
            ev_dir=None,
            reason=f"episodes_dir_oserror:{exc}",
            decision="Accept",
            decided_at_ms=link_recorded_at_ms or 0,
            link_recorded_at_ms=link_recorded_at_ms or 0,
            link_state=link_state,
            shadow_terminal_excluded=hand_shadow_terminal,
        )
        return deg, {"hold_review_llm_unavailable": deg.hold_review_llm_unavailable, "shadow_exit_snapshot": None}

    def _degrade_linked_hand(reason: str) -> tuple[P5DecisionContract | None, dict[str, Any] | None]:
        if _hand_authoritatively_expired():
            return None, None
        deg = _degraded_contract_from_events(
            dossier_id=dossier_dir.name,
            hand_id=hand_dir.name,
            p5_episode_id=ep_dir.name if ep_dir is not None else origin_ep_id,
            ev_dir=(ep_dir / "events") if ep_dir is not None else None,
            reason=reason,
            decision="Accept",
            decided_at_ms=link_recorded_at_ms or 0,
            link_recorded_at_ms=link_recorded_at_ms or 0,
            link_state=link_state,
            shadow_terminal_excluded=hand_shadow_terminal,
        )
        return deg, {"hold_review_llm_unavailable": deg.hold_review_llm_unavailable, "shadow_exit_snapshot": None}

    dec_path = hand_dir / "decision.json"
    dec = _read_json_optional(dec_path)
    if not isinstance(dec, dict):
        return _degrade_linked_hand("corrupt_or_missing_decision_json")
    dec_attempt_id = str(dec.get("attempt_id") or dec.get("decision_id") or "")
    origin_dec_id = str(origin.get("decision_id") or "")
    if dec_attempt_id and origin_dec_id and dec_attempt_id != origin_dec_id:
        return _degrade_linked_hand("decision_id_mismatch")

    try:
        ep_exists = ep_dir is not None and ep_dir.is_dir()
    except OSError as exc:
        return _degrade_linked_hand(f"ep_dir_oserror:{exc}")
    if not ep_exists or ep_dir is None:
        return _degrade_linked_hand("missing_episode_dir")

    cond_path = ep_dir / "condition.json"
    cond = _read_json_optional(cond_path)
    if not isinstance(cond, dict):
        return _degrade_linked_hand("corrupt_or_missing_condition_json")
    exp_doc = _read_json_optional(hand_dir / "expected.json")
    exp_plan = exp_doc.get("plan") if isinstance(exp_doc, Mapping) and isinstance(exp_doc.get("plan"), Mapping) else {}
    must_verify_seal = (
        dec.get("parser") == decision_seal.VERDICT_SEAL
        or "verdict_sha256" in dec
        or (
            isinstance(exp_doc, Mapping)
            and (
                exp_doc.get("verdict_seal") == decision_seal.VERDICT_SEAL
                or exp_plan.get("verdict_interface") == decision_seal.VERDICT_INTERFACE
            )
        )
    )
    sealed_cond_plan: Mapping[str, Any] = {}
    try:
        if must_verify_seal:
            sealed = decision_seal.verify_sealed_hand_decision(hand_dir, expected_dossier_id=dossier_dir.name)
            if sealed["decision"] != dec or origin.get("dossier_episode_id") != ep_dir.name:
                raise ValueError("sealed handoff identity mismatch")
            if origin.get("condition_sha256") and sealed["condition_sha256"] != origin.get("condition_sha256"):
                raise ValueError("sealed condition hash mismatch")
            decision_seal.verify_linked_condition_matches_sealed(cond, sealed)
            if isinstance(sealed.get("condition_plan"), Mapping):
                sealed_cond_plan = sealed["condition_plan"]
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return _degrade_linked_hand(f"frozen_execution_verdict_invalid:{exc}")
    contract_map = cond.get("contract") if isinstance(cond.get("contract"), Mapping) else {}
    if (
        not isinstance(contract_map, Mapping)
        or not contract_map.get("short_instrument")
        or not contract_map.get("long_instrument")
    ):
        return _degrade_linked_hand("missing_contract_instruments")

    judgment = dec.get("judgment") if isinstance(dec.get("judgment"), Mapping) else {}
    action = str(judgment.get("action") or dec.get("action") or dec.get("decision") or "")
    side = str(
        judgment.get("side")
        or dec.get("chosen_side")
        or dec.get("side")
        or contract_map.get("side")
        or ""
    ).lower()
    if side not in {"put", "call"}:
        if action == "Accept":
            return _degrade_linked_hand("invalid_contract_side")
        return None, None

    try:
        short_strike = D(contract_map["short_strike_usd"])
        long_strike = D(contract_map["long_strike_usd"])
        cond_bytes = cond_path.read_bytes()
        dec_bytes = dec_path.read_bytes()
    except Exception as exc:
        return _degrade_linked_hand(f"contract_parse_or_read_error:{exc}")

    expiry_ms = _opt_int_ms(contract_map.get("expiry_ms"))
    decided_at_ms = _opt_int_ms(dec.get("decided_at_ms"))
    if expiry_ms is None or expiry_ms <= 0 or decided_at_ms is None or link_recorded_at_ms is None:
        return _degrade_linked_hand("missing_or_invalid_timestamps")

    raw_sha = str(dec.get("raw_sha256") or "")
    cond_sha = str(origin.get("condition_sha256") or hashlib.sha256(cond_bytes).hexdigest())
    dec_sha = str(origin.get("decision_sha256") or hashlib.sha256(dec_bytes).hexdigest())
    in_sha = str(origin.get("input_sha256") or "")
    c_ref = _extract_c_decision_ref_btc(link=link, cond=cond, hand_dir=hand_dir, side=side)
    p5_ep_id = ep_dir.name
    if realtime_now_ms is not None and expiry_ms <= realtime_now_ms:
        return None, None
    expected_chash = compute_contract_hash(
        dossier_id=dossier_dir.name,
        hand_id=hand_dir.name,
        p5_episode_id=p5_ep_id,
        decision_sha256=dec_sha,
        condition_sha256=cond_sha,
        short_instrument=str(contract_map["short_instrument"]),
        long_instrument=str(contract_map["long_instrument"]),
        expiry_ms=expiry_ms,
    )
    if is_consumed is not None and is_consumed(
        hand_id=hand_dir.name,
        p5_episode_id=p5_ep_id,
        contract_hash=expected_chash,
        decision_id=dec_attempt_id,
        decision_sha256=dec_sha,
    ):
        return None, None

    raw_conds = cond.get("accepted_conditions") if cond.get("accepted_conditions") is not None else cond.get("conditions")
    _, frozen_c_ids = decision_seal.extract_frozen_c_ids(raw_conds)
    ev_info = _scan_episode_events(
        [ep_dir / "events", hand_dir / "events"],
        dossier_id=dossier_dir.name,
        hand_id=hand_dir.name,
        p5_episode_id=p5_ep_id,
        condition_sha256=cond_sha,
        side=side,
        short_strike_usd=short_strike,
        expiry_ms=expiry_ms,
        frozen_c_ids=frozen_c_ids,
        hand_dir=hand_dir,
        direct_sealed=False,
    )
    matched_revals: list[tuple[int, str]] = []
    for reval_ts, fname, ev in ev_info.get("entry_revalidations") or ():
        rbody = ev.get("body") if isinstance(ev.get("body"), Mapping) else {}
        if (
            reval_ts > 0
            and reval_ts >= max(decided_at_ms, link_recorded_at_ms)
            and str(rbody.get("verdict") or "") == "VALID"
            and str(rbody.get("dossier_id") or "") == dossier_dir.name
            and str(rbody.get("hand_id") or "") == hand_dir.name
            and str(rbody.get("episode_id") or "") == p5_ep_id
            and str(rbody.get("short_instrument") or "") == str(contract_map["short_instrument"])
            and str(rbody.get("long_instrument") or "") == str(contract_map["long_instrument"])
            and _opt_int_ms(rbody.get("expiry_ms")) == expiry_ms
            and str(rbody.get("decision_sha256") or "") == dec_sha
            and str(rbody.get("condition_sha256") or "") == cond_sha
        ):
            matched_revals.append((reval_ts, fname))
    best_reval_ts: int | None = None
    best_reval_hand_id: str | None = None
    best_reval_chash: str | None = None
    if matched_revals:
        best_reval_ts, _ = max(matched_revals, key=lambda item: (item[0], item[1]))
        best_reval_hand_id = hand_dir.name
        best_reval_chash = expected_chash
    sx_snap = _read_shadow_exit_snapshot(dossier_dir.parent.parent, dossier_dir.name, hand_dir.name)
    clock_map = cond.get("check_clock") if isinstance(cond.get("check_clock"), Mapping) else {}
    linked_m1_inv = str(cond.get("invalidation") or sealed_cond_plan.get("invalidation") or "") or None
    linked_m1_interval = _opt_int_ms(clock_map.get("interval_ms")) or _opt_int_ms(sealed_cond_plan.get("check_interval_ms")) or 300_000
    contract = P5DecisionContract(
        dossier_id=dossier_dir.name,
        hand_id=hand_dir.name,
        episode_id=p5_ep_id,
        decision_id=dec_attempt_id,
        decision=action,
        side=side,
        short_instrument=str(contract_map["short_instrument"]),
        long_instrument=str(contract_map["long_instrument"]),
        short_strike_usd=short_strike,
        long_strike_usd=long_strike,
        expiry_ms=expiry_ms,
        decided_at_ms=decided_at_ms,
        link_recorded_at_ms=link_recorded_at_ms,
        link_state=link_state,
        decision_sha256=dec_sha,
        condition_sha256=cond_sha,
        input_sha256=in_sha,
        raw_sha256=raw_sha,
        c_decision_ref_btc=c_ref,
        revoked=bool(ev_info["revoked"]),
        revoke_review_id=ev_info["revoke_review_id"],
        revoke_shadow_action=ev_info["revoke_shadow_action"],
        revoke_at_ms=ev_info["revoke_at_ms"],
        revoke_auth_scope=ev_info["revoke_auth_scope"],
        revoke_exec_episode_id=ev_info["revoke_exec_episode_id"],
        revoke_condition_sha256=ev_info["revoke_condition_sha256"],
        revoke_es_fill_at_ms=ev_info.get("revoke_es_fill_at_ms"),
        revoke_touch_ts_ms=ev_info.get("revoke_touch_ts_ms"),
        revoke_touch_price_usd=ev_info.get("revoke_touch_price_usd"),
        revoke_evidence_verified=bool(ev_info.get("revoke_evidence_verified", False)),
        mechanical_checks=ev_info.get("mechanical_checks", ()),
        condition_triggered=bool(ev_info["condition_triggered"]),
        condition_triggered_at_ms=ev_info["condition_triggered_at_ms"],
        hold_review_llm_unavailable=bool(ev_info["hold_review_llm_unavailable"]),
        hold_review_evidence_unavailable=bool(ev_info.get("hold_review_evidence_unavailable", False)),
        last_p5_review_kind=ev_info.get("last_p5_review_kind"),
        last_p5_review_at_ms=ev_info.get("last_p5_review_at_ms"),
        last_p5_fail_stage=ev_info.get("last_p5_fail_stage"),
        entry_revalidated_at_ms=best_reval_ts,
        entry_revalidated_hand_id=best_reval_hand_id,
        entry_revalidated_contract_hash=best_reval_chash,
        shadow_terminal_excluded=bool(hand_shadow_terminal or ev_info.get("shadow_exited")),
        facts_readable=bool(ev_info["events_readable"]),
        read_error=ev_info["read_error"],
        m1_invalidation=linked_m1_inv,
        m1_check_interval_ms=linked_m1_interval,
        require_outside_at_t0=bool(cond.get("require_outside_at_t0", False)),
    )
    aux_entry = {
        "hold_review_llm_unavailable": bool(ev_info["hold_review_llm_unavailable"]),
        "shadow_exit_snapshot": sx_snap,
    }
    return contract, aux_entry


def read_hand_p5_state(
    dossier_root: Path | None,
    *,
    dossier_id: str,
    hand_id: str,
    p5_episode_id: str,
    active_episode: EpisodeState | None = None,
) -> P5DecisionContract | None:
    """Total reader for one target hand; never raises on PermissionError/EIO/UnicodeDecodeError, fails closed on new exposure."""
    if dossier_root is None or not dossier_id or not hand_id:
        return None
    dossier_dir = dossier_root / "dossiers" / dossier_id
    hand_dir = dossier_dir / "hands" / hand_id
    ep_dir = (dossier_dir / "episodes" / p5_episode_id) if p5_episode_id else None
    ep_hint = ep_dir if (ep_dir is not None and ep_dir.is_dir()) else None
    deg_side = active_episode.side if active_episode is not None else ""
    deg_strike = active_episode.short_strike_usd if active_episode is not None else None
    deg_expiry = active_episode.expiry_ms if active_episode is not None else 0
    deg_direct = active_episode is not None and (ep_hint is None or not _path_exists_safe(hand_dir / "tracking" / "link.json"))
    try:
        if dossier_dir.is_dir() and hand_dir.is_dir():
            if deg_direct and _path_exists_safe(hand_dir / "decision.json"):
                parsed, _ = _parse_direct_sealed_hand_contract(
                    dossier_dir,
                    hand_dir,
                    ep_dir_hint=ep_hint,
                )
            else:
                parsed, _ = _parse_single_hand_contract(
                    dossier_dir,
                    hand_dir,
                    ep_dir_hint=ep_hint,
                )
            if parsed is not None:
                return parsed
    except Exception as exc:
        ev_cands: list[Path] = []
        if ep_dir is not None:
            ev_cands.append(ep_dir / "events")
        ev_cands.append(hand_dir / "events")
        return _degraded_contract_from_events(
            dossier_id=dossier_id,
            hand_id=hand_id,
            p5_episode_id=p5_episode_id,
            ev_dir=ev_cands,
            reason=f"hand_state_error:{exc}",
            side=deg_side,
            short_strike_usd=deg_strike,
            expiry_ms=deg_expiry,
            hand_dir=hand_dir,
            direct_sealed=deg_direct,
        )

    # Check whether ep_dir or hand events/ exists cleanly before treating missing events/ as empty; fail closed!
    ev_dir_cands: list[Path] = []
    fallback_reason = "hand_files_unreadable"
    if ep_dir is not None:
        try:
            if ep_dir.is_dir():
                ev_dir_cands.append(ep_dir / "events")
            elif not (hand_dir / "events").is_dir():
                fallback_reason = "episode_dir_missing"
        except OSError as exc:
            fallback_reason = f"episode_dir_oserror:{exc}"
    try:
        if (hand_dir / "events").is_dir():
            ev_dir_cands.append(hand_dir / "events")
    except OSError:
        pass
    return _degraded_contract_from_events(
        dossier_id=dossier_id,
        hand_id=hand_id,
        p5_episode_id=p5_episode_id,
        ev_dir=ev_dir_cands or None,
        reason=fallback_reason,
        side=deg_side,
        short_strike_usd=deg_strike,
        expiry_ms=deg_expiry,
        hand_dir=hand_dir,
        direct_sealed=deg_direct,
    )


def scan_p5_dossier_root(
    dossier_root: Path | None,
    *,
    realtime_now_ms: int | None = None,
    is_consumed: Callable[..., bool] | None = None,
) -> tuple[dict[str, P5DecisionContract], dict[str, dict[str, Any]]]:
    """Read-only per-hand isolated scanner for P5 hands/episodes/events (never aborts whole root on historical bad data)."""
    if dossier_root is None:
        return {}, {}
    dossiers_dir = dossier_root / "dossiers"
    if not dossiers_dir.is_dir():
        return {}, {}

    out: dict[str, P5DecisionContract] = {}
    aux: dict[str, dict[str, Any]] = {}
    try:
        dossier_dirs = sorted(dossiers_dir.iterdir())
    except OSError:
        return {}, {}

    for dossier_dir in dossier_dirs:
        try:
            if not dossier_dir.is_dir():
                continue
            hands_dir = dossier_dir / "hands"
            if not hands_dir.is_dir():
                continue
            episodes_dir = dossier_dir / "episodes"
            ep_by_hand: dict[str, Path] | None = None

            def _lookup_ep_dir(target_hand_id: str, _eps_dir: Path = episodes_dir) -> Path | None:
                nonlocal ep_by_hand
                if ep_by_hand is None:
                    built: dict[str, Path] = {}
                    if _eps_dir.is_dir():
                        for ep_dir_item in sorted(_eps_dir.glob("episode_*")):
                            try:
                                ep_meta = _read_json_optional(ep_dir_item / "episode.json")
                                if isinstance(ep_meta, dict) and ep_meta.get("hand_id"):
                                    built[str(ep_meta["hand_id"])] = ep_dir_item
                            except Exception:
                                continue
                    ep_by_hand = built
                return ep_by_hand.get(target_hand_id)

            for hand_dir in sorted(hands_dir.glob("hand_*")):
                try:
                    if not hand_dir.is_dir():
                        continue
                    contract, aux_entry = _parse_single_hand_contract(
                        dossier_dir,
                        hand_dir,
                        ep_hint_lookup=_lookup_ep_dir,
                        realtime_now_ms=realtime_now_ms,
                        is_consumed=is_consumed,
                    )
                    if contract is not None and aux_entry is not None:
                        out[hand_dir.name] = contract
                        aux[hand_dir.name] = aux_entry
                except Exception:
                    continue
        except Exception:
            continue
    return out, aux


def derive_actual_exit_reason(ep: EpisodeState, ledger: Mapping[str, Any]) -> str | None:
    """Derive human/cockpit-readable actual exit reason for settled or exit-latched episodes."""
    if not ep.cashflow_settled and not ep.exit_latched and ep.terminal_outcome is None:
        return None
    entry_blk = ledger.get("entry") or {}
    trades = ledger.get("trades") or []
    ep_filled = D(entry_blk.get("ep_filled_btc") or 0)
    es_filled = D(entry_blk.get("es_filled_btc") or 0)

    def _has_purpose_fill(purpose: str) -> bool:
        return any(
            str(t.get("purpose") or "") == purpose
            and (t.get("qty_btc") is None or D(t.get("qty_btc") or 0) > ZERO)
            for t in trades
        )

    tp_filled = _has_purpose_fill("TP")
    rx_filled = _has_purpose_fill("RX")
    lx_filled = _has_purpose_fill("LX")

    def _settled_non_rx_fallback() -> str:
        if ep.terminal_outcome == "EXPIRY_SETTLED":
            return "TP_FILLED_AND_EXPIRY_SETTLED" if tp_filled else "NATURAL_EXPIRY_SETTLED"
        if ep.terminal_outcome == "EARLY_FLAT_SETTLED" or tp_filled:
            return "TP_FILLED_EARLY_EXIT"
        return "NATURAL_EXPIRY_SETTLED"

    if (
        ep.terminal_outcome == "ABORTED_ZERO_FILL"
        or (ep.cashflow_settled and ep_filled == ZERO and es_filled == ZERO)
        or (ep.entry_closure_reason and ep.entry_closure_reason.startswith("ABORTED_ZERO_FILL"))
    ):
        return "ENTRY_ABORTED_ZERO_FILL"
    if (
        (ep.entry_closure_reason and ep.entry_closure_reason.startswith("LONG_ONLY_ABORT"))
        or (ep.cashflow_settled and ep_filled > ZERO and es_filled == ZERO)
    ):
        return "LONG_ONLY_ABORT_EXIT"
    if ep.exit_latch_reason == "M1_MECHANICAL":
        if ep.cashflow_settled and not rx_filled:
            return _settled_non_rx_fallback()
        return "M1_MECHANICAL_EXIT"
    if ep.exit_latch_reason == "AI_REVOKE":
        if ep.cashflow_settled and not rx_filled:
            return _settled_non_rx_fallback()
        return "AI_REVOKE_EXIT"
    if ep.operator_exit_all or ep.exit_latch_reason == "OPERATOR_EXIT_ALL":
        if ep.cashflow_settled and not rx_filled and not lx_filled:
            return _settled_non_rx_fallback()
        return "OPERATOR_EXIT_ALL"
    if ep.exit_latch_reason == "NAKED_SHORT_BREACH":
        if ep.cashflow_settled and not rx_filled:
            return _settled_non_rx_fallback()
        return "NAKED_SHORT_BREACH_EXIT"
    if ep.terminal_outcome == "EARLY_FLAT_SETTLED" or (
        ep.cashflow_settled and tp_filled and ep.terminal_outcome != "EXPIRY_SETTLED"
    ):
        return "TP_FILLED_EARLY_EXIT"
    if ep.terminal_outcome == "EXPIRY_SETTLED" and tp_filled:
        return "TP_FILLED_AND_EXPIRY_SETTLED"
    if ep.cashflow_settled:
        return "NATURAL_EXPIRY_SETTLED"
    return f"{ep.exit_latch_reason}_EXIT" if ep.exit_latch_reason else None


_TERMINAL_ADMISSION_REASONS = frozenset({
    "DECISION_TIMESTAMP_OUT_OF_WINDOW",
    "LINK_TIMESTAMP_OUT_OF_WINDOW",
    "DECISION_EXPIRED",
    "ENTRY_WINDOW_EXPIRED",
    "DELAYED_LOCK_EXPIRED",
    "CONTRACT_EXPIRED",
    "CONTRACT_MISMATCH",
    "DTE_BELOW_30M",
    "SHADOW_TERMINAL_HAND_EXCLUDED",
    "P5_ALREADY_REVOKED",
    "P5_PRE_ENTRY_CONDITION_TRIGGERED",
    "P5_NOT_ACCEPT",
    "P5_HAND_IDENTITY_MISMATCH",
    "REVOKED_BEFORE_ENTRY",
    "REVOKED_BY_AI",
    "DUPLICATE_DECISION",
    "INVALID_CONTRACT",
    "MISSING_LINK",
    "MISSING_DECISION",
})


def _classify_reject_kind(reason: str) -> str:
    norm = str(reason or "").strip().upper()
    if norm in _TERMINAL_ADMISSION_REASONS or norm.startswith(("INVALID_LINK_STATE:", "P5_INVALID", "CONTRACT_")):
        return "TERMINAL"
    return "TRANSIENT"


def _serialize_commands(cmds: Sequence[ExecCommand]) -> list[dict[str, Any]]:
    return [
        {
            "cmd_id": c.cmd_id,
            "purpose": c.purpose,
            "label": c.label,
            "status": c.status.value,
            "instrument_name": c.instrument_name,
            "direction": c.direction,
            "amount": dec_str(c.amount),
            "filled_amount": dec_str(c.filled_amount),
            "limit_price": dec_str(c.limit_price),
            "time_in_force": c.time_in_force,
            "venue_order_id": c.venue_order_id,
            "last_error": c.last_error,
            "created_at_ms": c.created_at_ms,
            "updated_at_ms": c.updated_at_ms,
        }
        for c in cmds
    ]


def _merge_m1_alerts(
    ep: EpisodeState,
    uncheckable_state: Mapping[str, Any] | None,
    *,
    stopped_reason: str | None = None,
) -> list[str]:
    alerts = [a for a in ep.alerts if not str(a).startswith("M1_DATA_GAP_UNCHECKABLE:")]
    if (
        uncheckable_state
        and uncheckable_state.get("persistent")
        and not ep.cashflow_settled
        and not ep.short_liability_cleared
        and not ep.exit_latched
        and ep.m1_triggered_at_ms is None
        and stopped_reason != "m1_expiry_silence"
    ):
        gap_code = str(uncheckable_state.get("gap_kind") or uncheckable_state.get("reason") or "unknown")
        alerts.append(f"M1_DATA_GAP_UNCHECKABLE:{gap_code[:48]}")
    return alerts


def _compute_m1_grid_stats(
    grid_log: Mapping[str, Any] | None,
    *,
    ep: EpisodeState | None = None,
    uncheckable_state: Mapping[str, Any] | None = None,
    awaiting_finalization: Sequence[int] = (),
) -> dict[str, Any]:
    checks_map = grid_log.get("checks") if isinstance(grid_log, Mapping) and isinstance(grid_log.get("checks"), Mapping) else {}
    checked_ok = 0
    triggered = 0
    uncheckable_logged = 0
    awaiting_logged = 0
    for row in checks_map.values():
        if not isinstance(row, Mapping):
            continue
        st = str(row.get("status") or "")
        if st == "not_triggered":
            checked_ok += 1
        elif st == "triggered":
            triggered += 1
        elif st == "uncheckable":
            uncheckable_logged += 1
        elif st == "awaiting_finalization":
            awaiting_logged += 1
    stopped_reason = grid_log.get("stopped_reason") if isinstance(grid_log, Mapping) else None
    stopped_at_ms = grid_log.get("stopped_at_ms") if isinstance(grid_log, Mapping) else None
    silenced_or_cleared = bool(
        stopped_reason == "m1_expiry_silence"
        or (ep is not None and (ep.short_liability_cleared or ep.cashflow_settled))
    )
    active_uncheckable = (
        len(list(uncheckable_state.get("due_checkpoints") or ()))
        if (uncheckable_state and not silenced_or_cleared and (ep is None or ep.m1_triggered_at_ms is None))
        else 0
    )
    eff_uncheckable = max(active_uncheckable, uncheckable_logged if not silenced_or_cleared else 0)
    eff_awaiting = max(len(awaiting_finalization), awaiting_logged if not silenced_or_cleared else 0)
    hist_cps = set(grid_log.get("historical_uncheckable_cps") or ()) if isinstance(grid_log, Mapping) else set()
    if uncheckable_state:
        for cp in (uncheckable_state.get("due_checkpoints") or ()):
            if isinstance(cp, int):
                hist_cps.add(cp)
    if not stopped_reason and ep is not None:
        if ep.m1_triggered_at_ms is not None:
            stopped_reason = "m1_triggered"
        elif ep.cashflow_settled:
            stopped_reason = "cashflow_settled"
        elif ep.short_liability_cleared:
            stopped_reason = "short_liability_cleared"
        elif ep.exit_latched:
            stopped_reason = "exit_latched"
    due_total = len(checks_map)
    if ep is not None and ep.m1_entry_at_ms is not None and ep.m1_last_checked_at_ms is not None:
        iv = ep.m1_check_interval_ms if ep.m1_check_interval_ms >= 60_000 else 300_000
        first_cp = (ep.m1_entry_at_ms // 60_000 + 1) * 60_000
        if ep.m1_last_checked_at_ms >= first_cp:
            inferred_checked = ((ep.m1_last_checked_at_ms - first_cp) // iv) + 1
            if ep.m1_triggered_at_ms is not None:
                triggered = max(triggered, 1)
                checked_ok = max(checked_ok, max(0, inferred_checked - 1))
            else:
                checked_ok = max(checked_ok, inferred_checked)
    due_total = max(due_total, checked_ok + triggered + eff_uncheckable + eff_awaiting)
    return {
        "due_total": int(due_total),
        "checked_ok": int(checked_ok),
        "triggered": int(triggered),
        "uncheckable": int(eff_uncheckable),
        "awaiting_finalization": int(eff_awaiting),
        "poll_attempts": int((grid_log or {}).get("poll_attempts") or 0),
        "retry_polls": int((grid_log or {}).get("retry_polls") or 0),
        "historical_uncheckable_count": len(hist_cps),
        "stopped_reason": stopped_reason,
        "stopped_at_ms": stopped_at_ms,
    }


def _build_m1_status_block(
    ep: EpisodeState,
    uncheckable_state: Mapping[str, Any] | None,
    *,
    spot_usd: Decimal | None = None,
    grid_log: Mapping[str, Any] | None = None,
    maturing_checkpoints: Sequence[int] = (),
    awaiting_finalization: Sequence[int] = (),
    finalize_buffer_ms: int = 120_000,
    carry_forward_grace_ms: int = 180_000,
    history_file: str | None = None,
) -> dict[str, Any]:
    stopped_reason_log = grid_log.get("stopped_reason") if isinstance(grid_log, Mapping) else None
    is_silenced = stopped_reason_log == "m1_expiry_silence"
    if ep.m1_triggered_at_ms is not None:
        m1_health = "TRIGGERED"
    elif (
        ep.short_liability_cleared
        or ep.cashflow_settled
        or is_silenced
        or ep.m1_invalidation not in {"new_entry", "entry_not_returned"}
        or ep.m1_entry_at_ms is None
    ):
        m1_health = "INACTIVE"
    elif uncheckable_state and uncheckable_state.get("persistent"):
        m1_health = "UNCHECKABLE_PERSISTENT"
    elif uncheckable_state:
        m1_health = "UNCHECKABLE_TRANSIENT"
    elif awaiting_finalization:
        m1_health = "AWAITING_FINALIZATION"
    else:
        m1_health = "OK"
    stats = _compute_m1_grid_stats(
        grid_log,
        ep=ep,
        uncheckable_state=uncheckable_state,
        awaiting_finalization=awaiting_finalization if m1_health != "INACTIVE" else (),
    )
    block: dict[str, Any] = {
        "invalidation": ep.m1_invalidation,
        "check_interval_ms": ep.m1_check_interval_ms,
        "finalize_buffer_ms": int(finalize_buffer_ms),
        "carry_forward_grace_ms": int(carry_forward_grace_ms),
        "entry_at_ms": ep.m1_entry_at_ms,
        "entry_index_usd": dec_str(ep.m1_entry_index_usd),
        "last_checked_at_ms": ep.m1_last_checked_at_ms,
        "triggered_at_ms": ep.m1_triggered_at_ms,
        "health": m1_health,
        "grid_stats": stats,
        "had_historical_uncheckable": bool(stats["historical_uncheckable_count"] > 0),
        "maturing_checkpoints": list(maturing_checkpoints) if m1_health not in {"INACTIVE", "TRIGGERED"} else [],
        "awaiting_finalization_checkpoints": list(awaiting_finalization) if m1_health not in {"INACTIVE", "TRIGGERED"} else [],
    }
    if history_file:
        block["history_file"] = history_file
    if spot_usd is not None and spot_usd > ZERO and ep.short_strike_usd > ZERO:
        outside = (spot_usd > ep.short_strike_usd) if ep.side == "put" else (spot_usd < ep.short_strike_usd)
        block["auxiliary_spot_usd"] = dec_str(spot_usd)
        block["auxiliary_spot_outside_short"] = bool(outside)
    if uncheckable_state and ep.m1_triggered_at_ms is None and not ep.short_liability_cleared and not ep.cashflow_settled and not is_silenced:
        block["uncheckable"] = {
            "since_ms": uncheckable_state.get("since_ms"),
            "last_at_ms": uncheckable_state.get("last_at_ms"),
            "consecutive_failures": uncheckable_state.get("consecutive_failures"),
            "persistent": bool(uncheckable_state.get("persistent")),
            "gap_kind": uncheckable_state.get("gap_kind"),
            "reason": uncheckable_state.get("reason"),
            "due_checkpoints": list(uncheckable_state.get("due_checkpoints") or ()),
        }
    return block


def _build_settled_summary(
    ep_hist: EpisodeState,
    hist_ledger: Mapping[str, Any],
    *,
    mode: str,
    updated_at_ms: int,
    orders_submitted: int = 0,
    entry_diag: Mapping[str, Any] | None = None,
    m1_summary: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    entry_blk = hist_ledger["entry"]
    acct_blk = hist_ledger["accounting"]
    ep_filled_str = entry_blk["ep_filled_btc"]
    es_filled_str = entry_blk["es_filled_btc"]
    has_fill = bool(D(ep_filled_str) > ZERO or D(es_filled_str) > ZERO)
    return {
        "episode_id": ep_hist.episode_id,
        "hand_id": ep_hist.hand_id,
        "dossier_id": ep_hist.dossier_id,
        "p5_episode_id": ep_hist.p5_episode_id,
        "env": ep_hist.env,
        "mode": mode,
        "side": ep_hist.side,
        "short_instrument": ep_hist.short_instrument,
        "long_instrument": ep_hist.long_instrument,
        "short_strike_usd": dec_str(ep_hist.short_strike_usd),
        "long_strike_usd": dec_str(ep_hist.long_strike_usd),
        "expiry_ms": ep_hist.expiry_ms,
        "created_at_ms": ep_hist.created_at_ms,
        "decided_at_ms": ep_hist.decided_at_ms,
        "entry_started_at_ms": ep_hist.entry_started_at_ms,
        "entry_closed_at_ms": ep_hist.entry_closed_at_ms,
        "exit_started_at_ms": ep_hist.exit_started_at_ms,
        "updated_at_ms": int(updated_at_ms),
        "phase": ep_hist.phase.value,
        "terminal_outcome": ep_hist.terminal_outcome,
        "actual_exit_reason": derive_actual_exit_reason(ep_hist, hist_ledger),
        "exit_latch_reason": ep_hist.exit_latch_reason,
        "entry_closure_reason": ep_hist.entry_closure_reason,
        "entry_attempts": int(ep_hist.entry_attempts),
        "orders_submitted": int(orders_submitted),
        "has_real_order": bool(int(orders_submitted) > 0 or int(ep_hist.entry_attempts) > 0),
        "max_zero_rec_ep_outlay_btc": dec_str(ep_hist.max_zero_rec_ep_outlay_btc),
        "entry_diag": dict(entry_diag) if isinstance(entry_diag, Mapping) else None,
        "ep_filled_btc": ep_filled_str,
        "es_filled_btc": es_filled_str,
        "has_real_fill": has_fill,
        "matched_qty_btc": str(entry_blk.get("matched_qty_btc", dec_str(ep_hist.matched_qty_btc))),
        "matched_net_credit_btc": str(entry_blk.get("matched_net_credit_btc", dec_str(ep_hist.matched_net_credit_btc))),
        "unmatched_prot_qty_btc": str(entry_blk.get("unmatched_prot_qty_btc", dec_str(ep_hist.unmatched_prot_qty_btc))),
        "unmatched_prot_cost_btc": str(entry_blk.get("unmatched_prot_cost_btc", dec_str(ep_hist.unmatched_prot_cost_btc))),
        "realized_pnl_btc": acct_blk["episode_total_realized_pnl_btc"],
        "realized_closed_pnl_btc": acct_blk["realized_closed_pnl_btc"],
        "settlement_pnl_btc": acct_blk["settlement_pnl_btc"],
        "actual_fees_btc": acct_blk["actual_fees_btc"],
        "cashflow_btc": acct_blk["cashflow_btc"],
        "trades_missing_tx_log_count": len(acct_blk["trades_missing_tx_log"]),
        "short_liability_cleared": ep_hist.short_liability_cleared,
        "inventory_cleared": ep_hist.inventory_cleared,
        "cashflow_settled": ep_hist.cashflow_settled,
        "entry_spot_usd": dec_str(ep_hist.entry_spot_usd),
        "m1_summary": dict(m1_summary) if isinstance(m1_summary, Mapping) else None,
    }


class ExecutionCoordinator:
    """Single-writer orchestrator coordinating exchange facts, policy decisions, SQLite & read-only cockpit status."""

    def __init__(
        self,
        *,
        mode: str = "SHADOW_ONLY",
        env_tag: str = "tn",
        subaccount_id: str = "",
        allow_main_account: bool | None = None,
        store: ExecutionStore,
        adapter: ExchangeAdapter,
        status_path: Path,
        dossier_root: Path | None = None,
        config: ExecConfig | None = None,
    ) -> None:
        if mode not in ALLOWED_MODES:
            raise EnvironmentGuardError(f"INVALID_MODE:{mode}")
        if mode == "LIVE":
            env_norm = str(env_tag or "").strip().lower()
            if env_norm in {"", "tn", "test", "testnet", "dry", "shadow"}:
                raise EnvironmentGuardError(f"INVALID_LIVE_ENV_TAG:{env_tag}")
            sub_norm = str(subaccount_id or "").strip()
            if not sub_norm or sub_norm == "0":
                raise EnvironmentGuardError("LIVE_ACCOUNT_ID_REQUIRED")
            if isinstance(adapter, DeribitRestAdapter) and not adapter._allow_private_writes():
                raise EnvironmentGuardError("LIVE_ADAPTER_WRITES_NOT_PERMITTED")
        self.mode = mode
        self.env_tag = env_tag
        self.subaccount_id = subaccount_id
        self.allow_main_account: bool = bool(
            allow_main_account if allow_main_account is not None else getattr(adapter, "allow_main_account", False)
        )
        self.store = store
        self.adapter = adapter
        self.status_path = Path(status_path)
        self.dossier_root = Path(dossier_root) if dossier_root else None
        self.config = config or ExecConfig()
        self._lock = threading.RLock()
        self._ctrl_state_lock = threading.Lock()
        self._pending_control_ops: int = 0
        self._pending_exit_all: int = 0
        self._pending_disarm_entry: int = 0
        self._mem_writes_disabled: bool = bool(self.store.writes_disabled()[0])
        self._dcod_confirmed: bool = self.mode not in {"TESTNET", "LIVE"}
        self._dcod_error: str | None = None
        self._last_dcod_attempt_ms: int = 0
        self._post_settle_tx_checked_ms: dict[str, int] = self.store.get_post_settle_tx_reconciled_ms()
        self._control_interrupt = threading.Event()
        self._wake_event = threading.Event()
        if hasattr(self.adapter, "set_abort_check"):
            self.adapter.set_abort_check(self._should_abort_reads)
        self._last_facts: ExchangeFacts | None = None
        self._last_error: str | None = None
        self._last_reject_reason: str | None = None
        self._hand_rejects: dict[str, dict[str, Any]] = self.store.get_hand_admission_rejects()
        self._hand_rejects_ver: int = 0
        self._rejects_ledger_sig: tuple[int, str] | None = None
        self._last_evaluated_min_cash_btc: Decimal | None = None
        self._rate_limited_until_ms: int | None = None
        self._backoff_step: int = 0
        self._last_venue_poll_ms: int = 0
        self._last_tick_duration_ms: int | None = None
        self._last_step_notes: list[str] = []
        self._last_entry_wait_diag: dict[str, Any] | None = None
        self._entry_diag_by_ep: dict[str, dict[str, Any]] = {}
        self._settled_entry_diag_cache: dict[str, dict[str, Any] | None] = {}
        self._settled_ledger_sig: tuple[int, str] | None = None
        self._cached_history_sig: tuple[int, str] | None = None
        self._cached_history_episodes: list[dict[str, Any]] = []
        self._tx_log_synced_episodes: set[str] = set()
        self._last_idle_fast_scan_ms: int = 0
        self._idle_fast_scan_interval_ms: int = 2_000
        self._m1_fetch_timeout_s: float = 3.0
        self._m1_retry_cooldown_ms: int = 15_000
        # Deribit public/get_index_chart_data has no published finalization SLA; live R16 probe
        # reached 74s before settling. Wait 120s before adjudicating any minute bar, and keep
        # exact carry-forward bars (px == prev_minute) provisional up to 180s to prevent poisoning.
        self._m1_bar_finalize_ms: int = 120_000
        self._m1_carry_forward_grace_ms: int = 180_000
        self._m1_last_failed_fetch: dict[str, int] = {}
        self._m1_consecutive_failures: dict[str, int] = {}
        self._m1_force_range_2d: dict[str, bool] = {}
        self._m1_last_evidence_sig: dict[str, tuple[Any, ...]] = {}
        self._m1_last_evidence_at_ms: dict[str, int] = {}
        self._m1_last_pending_sig: dict[str, tuple[Any, ...]] = {}
        self._m1_last_pending_at_ms: dict[str, int] = {}
        self._m1_inflight_fetch: dict[str, dict[str, Any]] = {}
        self._m1_point_cache: dict[str, dict[int, Decimal]] = {}
        self._m1_provisional_ts: dict[str, set[int]] = {}
        self._m1_point_conflicts: dict[str, list[tuple[int, Decimal]]] = {}
        self._m1_uncheckable_state: dict[str, dict[str, Any]] = {}
        self._m1_grid_logs: dict[str, dict[str, Any]] = {}
        self._m1_maturing_checkpoints: dict[str, list[int]] = {}
        self._m1_awaiting_finalization: dict[str, list[int]] = {}
        self._m1_exported_history_files: set[str] = set()
        self._m1_persistent_gap_ms: int = 60_000
        self._events_dir_fast_cache: dict[tuple[Any, ...], tuple[tuple[Any, ...], bool]] = {}
        self._evidence = CriticalEventEvidenceRecorder(self.status_path.parent / "evidence")

    @staticmethod
    def _parse_m1_points(res: Any) -> tuple[tuple[int, Decimal], ...] | None:
        if res is None:
            return None
        pts: list[tuple[int, Decimal]] = []
        for row in res:
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                ts = _opt_int_ms(row[0])
                px = _safe_coord_pos_dec(row[1])
                if ts is not None and px is not None:
                    pts.append((ts, px))
        return tuple(pts)

    def _poll_m1_index_points_nonblocking(
        self,
        episode_id: str,
        t_now: int,
        *,
        obs_server_ms: int,
        range_name: str = "1d",
    ) -> tuple[str, tuple[tuple[int, Decimal], ...] | None, int | None]:
        """Launch or harvest an async background index-chart fetch without blocking the main loop."""
        fn = getattr(self.adapter, "get_index_chart_data", None)
        if not callable(fn):
            return "failed", None, None
        hard_timeout_s = max(0.05, float(self._m1_fetch_timeout_s))
        rec = self._m1_inflight_fetch.get(episode_id)
        if rec is not None:
            done_evt = rec["done"]
            if done_evt.is_set():
                self._m1_inflight_fetch.pop(episode_id, None)
                pts = self._parse_m1_points(rec["box"].get("res"))
                rec_obs_srv = int(rec.get("obs_server_ms") or t_now)
                stale_timed_out = bool(
                    rec.get("timed_out")
                    and (pts is None or (t_now - int(rec.get("started_ms") or 0)) > 60_000)
                )
                if not stale_timed_out:
                    return ("ready", pts, rec_obs_srv) if pts is not None else ("failed", None, None)
            elif (time.monotonic() - rec["started_mono"]) >= hard_timeout_s:
                # Keep rec in _m1_inflight_fetch while thread is still alive so <=1 M1 fetch exists per episode.
                rec["timed_out"] = True
                return "failed", None, None
            else:
                return "pending", None, None

        box: dict[str, Any] = {}
        done_evt = threading.Event()

        def _worker() -> None:
            try:
                box["res"] = fn(index_name="btc_usd", range_name=range_name, timeout_s=hard_timeout_s)
            except TypeError:
                try:
                    box["res"] = fn("btc_usd", range_name)
                except Exception:
                    box["res"] = None
            except Exception:
                box["res"] = None
            finally:
                done_evt.set()
                self._wake_event.set()

        th = threading.Thread(target=_worker, daemon=True)
        rec = {
            "thread": th,
            "box": box,
            "done": done_evt,
            "started_mono": time.monotonic(),
            "started_ms": t_now,
            "obs_server_ms": int(obs_server_ms),
            "timed_out": False,
            "logged_pending": False,
        }
        self._m1_inflight_fetch[episode_id] = rec
        th.start()
        if done_evt.is_set():
            self._m1_inflight_fetch.pop(episode_id, None)
            pts = self._parse_m1_points(box.get("res"))
            return ("ready", pts, int(obs_server_ms)) if pts is not None else ("failed", None, None)
        return "pending", None, None

    def _get_m1_uncheckable_state(self, episode_id: str) -> dict[str, Any] | None:
        if episode_id in self._m1_uncheckable_state:
            return self._m1_uncheckable_state[episode_id]
        persisted = self.store.load_m1_uncheckable_state(episode_id)
        if persisted is not None:
            self._m1_uncheckable_state[episode_id] = persisted
        return persisted

    def _get_m1_grid_log(self, episode_id: str) -> dict[str, Any]:
        cached = self._m1_grid_logs.get(episode_id)
        if cached is not None:
            return cached
        loaded = self.store.load_m1_grid_log(episode_id)
        self._m1_grid_logs[episode_id] = loaded
        return loaded

    def _record_m1_grid_checkpoint(
        self,
        ep: EpisodeState,
        check_at_ms: int,
        *,
        status: str,
        now_ms: int,
        index_price_usd: float | None = None,
        gap_kind: str | None = None,
        reason: str | None = None,
        chart_range: str | None = None,
    ) -> None:
        log = self._get_m1_grid_log(ep.episode_id)
        key = str(int(check_at_ms))
        prev = log["checks"].get(key)
        is_retry = prev is not None and prev.get("status") in {"uncheckable", "awaiting_finalization"}
        first_at = int(prev["first_attempt_ms"]) if (prev and isinstance(prev.get("first_attempt_ms"), int)) else int(now_ms)
        retry_cnt = int(prev.get("retry_count") or 0) + (1 if is_retry else 0) if prev else 0
        dist_usd: float | None = None
        if index_price_usd is not None and ep.short_strike_usd > ZERO:
            short_f = float(ep.short_strike_usd)
            dist_usd = round((index_price_usd - short_f) if ep.side == "put" else (short_f - index_price_usd), 4)
        row: dict[str, Any] = {
            "check_at_ms": int(check_at_ms),
            "status": status,
            "first_attempt_ms": first_at,
            "last_attempt_ms": int(now_ms),
            "resolved_at_ms": int(now_ms) if status in {"not_triggered", "triggered"} else None,
            "retry_count": retry_cnt,
            "index_price_usd": round(float(index_price_usd), 6) if index_price_usd is not None else (prev.get("index_price_usd") if prev else None),
            "short_strike_usd": float(ep.short_strike_usd),
            "distance_usd": dist_usd if dist_usd is not None else (prev.get("distance_usd") if prev else None),
            "gap_kind": gap_kind if status in {"uncheckable", "awaiting_finalization"} else None,
            "reason": reason if status in {"uncheckable", "awaiting_finalization"} else None,
            "chart_range": chart_range or (prev.get("chart_range") if prev else None),
            "had_uncheckable": bool((prev or {}).get("had_uncheckable")) or status == "uncheckable",
        }
        log["checks"][key] = row
        if status == "uncheckable" and int(check_at_ms) not in log["historical_uncheckable_cps"]:
            log["historical_uncheckable_cps"].append(int(check_at_ms))
            log["historical_uncheckable_cps"].sort()

    def _export_m1_history_snapshot(
        self,
        ep: EpisodeState,
        *,
        now_ms: int,
        stopped_reason: str | None = None,
    ) -> str | None:
        """Write compact 0o644 M1 grid-check & finalized bar history readable by dossier maintenance and Workbench."""
        ep_id = ep.episode_id
        dst = self.status_path.parent / "m1_history" / f"{ep_id}.json"
        log = self._get_m1_grid_log(ep_id)
        if (
            log.get("stopped_reason")
            and (stopped_reason or ep.short_liability_cleared)
            and not ep.cashflow_settled
            and dst.is_file()
        ):
            self._m1_exported_history_files.add(ep_id)
            return f"m1_history/{ep_id}.json"
        if stopped_reason and not log.get("stopped_reason"):
            log["stopped_reason"] = stopped_reason
            log["stopped_at_ms"] = int(now_ms)
            self.store.save_m1_grid_log(ep_id, log)
        bars_map = self._m1_point_cache.get(ep_id)
        conflicts_list = self._m1_point_conflicts.get(ep_id)
        prov_set = self._m1_provisional_ts.get(ep_id)
        if bars_map is None:
            bars_map, conflicts_list, prov_set = self.store.load_m1_bar_state_with_provisional(ep_id)
        uncheck = self._get_m1_uncheckable_state(ep_id)
        stats = _compute_m1_grid_stats(
            log,
            ep=ep,
            uncheckable_state=uncheck,
            awaiting_finalization=self._m1_awaiting_finalization.get(ep_id, ()),
        )
        checks_sorted = [
            log["checks"][k]
            for k in sorted(log["checks"], key=lambda x: int(x) if str(x).isdigit() else 0)
        ]
        if not checks_sorted and not bars_map and not stopped_reason:
            return None
        payload = {
            "schema": "astra_m1_grid_history@1.0.0",
            "episode_id": ep_id,
            "hand_id": ep.hand_id,
            "dossier_id": ep.dossier_id,
            "side": ep.side,
            "short_instrument": ep.short_instrument,
            "long_instrument": ep.long_instrument,
            "short_strike_usd": dec_str(ep.short_strike_usd),
            "long_strike_usd": dec_str(ep.long_strike_usd),
            "expiry_ms": ep.expiry_ms,
            "invalidation": ep.m1_invalidation,
            "check_interval_ms": ep.m1_check_interval_ms,
            "finalize_buffer_ms": int(self._m1_bar_finalize_ms),
            "carry_forward_grace_ms": int(self._m1_carry_forward_grace_ms),
            "entry_at_ms": ep.m1_entry_at_ms,
            "entry_index_usd": dec_str(ep.m1_entry_index_usd),
            "last_checked_at_ms": ep.m1_last_checked_at_ms,
            "triggered_at_ms": ep.m1_triggered_at_ms,
            "short_liability_cleared": bool(ep.short_liability_cleared),
            "cashflow_settled": bool(ep.cashflow_settled),
            "updated_at_ms": int(now_ms),
            "grid_stats": stats,
            "had_historical_uncheckable": bool(stats["historical_uncheckable_count"] > 0),
            "checks": checks_sorted,
            "bar_count": len(bars_map or {}),
            "provisional_count": len(prov_set or ()),
            "conflict_count": len(conflicts_list or ()),
            "bars": [
                [int(ts), dec_str(px)]
                for ts, px in sorted((bars_map or {}).items())
                if ts not in (prov_set or set())
            ],
            "conflicts": [
                [int(ts), dec_str(px)]
                for ts, px in sorted((conflicts_list or ()), key=lambda p: (int(p[0]), str(p[1])))
            ],
        }
        try:
            hist_dir = self.status_path.parent / "m1_history"
            hist_dir.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                try:
                    os.chmod(hist_dir, 0o755)
                except OSError:
                    pass
            dst = hist_dir / f"{ep_id}.json"
            tmp = hist_dir / f".{ep_id}.json.tmp"
            raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            tmp.write_bytes(raw)
            if os.name != "nt":
                try:
                    os.chmod(tmp, 0o644)
                except OSError:
                    pass
            os.replace(tmp, dst)
            self._m1_exported_history_files.add(ep_id)
            return f"m1_history/{ep_id}.json"
        except OSError:
            return None

    def _clear_ep_m1_runtime(
        self,
        episode_id: str,
        *,
        clear_persisted: bool = False,
        ep: EpisodeState | None = None,
        now_ms: int | None = None,
        stopped_reason: str | None = None,
    ) -> None:
        if ep is not None and stopped_reason:
            self._export_m1_history_snapshot(
                ep,
                now_ms=int(now_ms if now_ms is not None else time.time() * 1000),
                stopped_reason=stopped_reason,
            )
        self._m1_inflight_fetch.pop(episode_id, None)
        self._m1_last_failed_fetch.pop(episode_id, None)
        self._m1_consecutive_failures.pop(episode_id, None)
        self._m1_force_range_2d.pop(episode_id, None)
        self._m1_last_evidence_sig.pop(episode_id, None)
        self._m1_last_evidence_at_ms.pop(episode_id, None)
        self._m1_last_pending_sig.pop(episode_id, None)
        self._m1_last_pending_at_ms.pop(episode_id, None)
        self._m1_maturing_checkpoints.pop(episode_id, None)
        self._m1_awaiting_finalization.pop(episode_id, None)
        self._m1_point_cache.pop(episode_id, None)
        self._m1_provisional_ts.pop(episode_id, None)
        self._m1_point_conflicts.pop(episode_id, None)
        self._m1_uncheckable_state.pop(episode_id, None)
        if clear_persisted:
            # Keep m1_grid_log:<ep> persisted for settled ledger audit; clear transient uncheckable & raw cache.
            self.store.clear_m1_bar_cache(episode_id)
            self._m1_grid_logs.pop(episode_id, None)

    def _mark_m1_uncheckable(
        self,
        ep: EpisodeState,
        t_now: int,
        *,
        due: Sequence[int],
        reason: str,
        gap_kind: str | None = None,
        detail_extra: Mapping[str, Any] | None = None,
    ) -> None:
        prev = self._get_m1_uncheckable_state(ep.episode_id)
        first_at = int(prev["first_at_ms"]) if (prev and isinstance(prev.get("first_at_ms"), int)) else t_now
        count = (int(prev["consecutive_failures"]) + 1) if prev else 1
        # Measure overdue age past the bar's finalization eligibility boundary, not raw minute close,
        # so the very first transient miss at due[0] + _m1_bar_finalize_ms stays UNCHECKABLE_TRANSIENT.
        due_age = max(0, t_now - (int(due[0]) + self._m1_bar_finalize_ms)) if due else 0
        persistent = bool(
            (count >= 2 and (t_now - first_at) >= self._m1_persistent_gap_ms)
            or due_age >= (2 * self._m1_persistent_gap_ms)
        )
        eff_gap_kind = gap_kind or reason
        state = {
            "since_ms": first_at,
            "first_at_ms": first_at,
            "last_at_ms": t_now,
            "consecutive_failures": count,
            "persistent": persistent,
            "reason": reason,
            "gap_kind": eff_gap_kind,
            "due_checkpoints": list(due),
        }
        if detail_extra:
            state.update(dict(detail_extra))
        self._m1_uncheckable_state[ep.episode_id] = state
        self.store.save_m1_uncheckable_state(ep.episode_id, state)
        ev_sig = (reason, eff_gap_kind, persistent, int(due[0]) if due else None, len(due))
        prev_sig = self._m1_last_evidence_sig.get(ep.episode_id)
        prev_at = self._m1_last_evidence_at_ms.get(ep.episode_id, 0)
        if ev_sig != prev_sig or (t_now - prev_at) >= 300_000:
            self._m1_last_evidence_sig[ep.episode_id] = ev_sig
            self._m1_last_evidence_at_ms[ep.episode_id] = t_now
            self._emit_critical_evidence(
                "M1_CHECK",
                now_ms=t_now,
                episode_id=ep.episode_id,
                hand_id=ep.hand_id,
                dossier_id=ep.dossier_id,
                detail={
                    "status": "uncheckable",
                    "reason": reason,
                    "gap_kind": eff_gap_kind,
                    "due_checkpoints": list(due),
                    "persistent": persistent,
                    "consecutive_failures": count,
                    "uncheckable_since_ms": first_at,
                    **(dict(detail_extra) if detail_extra else {}),
                },
            )

    def _merge_m1_authoritative_points(
        self,
        ep: EpisodeState,
        raw_points: tuple[tuple[int, Decimal], ...],
        *,
        obs_server_ms: int,
    ) -> list[tuple[int, float]]:
        ep_id = ep.episode_id
        if ep_id not in self._m1_point_cache:
            persisted_bars, persisted_conflicts, persisted_prov = self.store.load_m1_bar_state_with_provisional(ep_id)
            self._m1_point_cache[ep_id] = persisted_bars
            self._m1_point_conflicts[ep_id] = persisted_conflicts
            self._m1_provisional_ts[ep_id] = persisted_prov
        cache = self._m1_point_cache[ep_id]
        conflicts = self._m1_point_conflicts.setdefault(ep_id, [])
        prov_cache = self._m1_provisional_ts.setdefault(ep_id, set())

        assert ep.m1_entry_at_ms is not None
        # Stage copies so partial batch mutations never diverge memory from disk, and strictly bound by maturity + causality.
        staged_bars: dict[int, Decimal] = {}
        staged_prov: set[int] = set()
        disk_pruned = False
        for ts, px in cache.items():
            if ts % 60_000 == 0 and ep.m1_entry_at_ms < ts < ep.expiry_ms and ts <= obs_server_ms and px.is_finite() and px > ZERO:
                staged_bars[ts] = px
                if ts in prov_cache:
                    staged_prov.add(ts)
            else:
                disk_pruned = True
        staged_conflicts: list[tuple[int, Decimal]] = []
        conflict_keys: set[tuple[int, float]] = set()
        for ts, px in conflicts:
            if ts % 60_000 == 0 and ep.m1_entry_at_ms < ts < ep.expiry_ms and ts <= obs_server_ms and px.is_finite() and px > ZERO:
                k = (ts, float(px))
                if k not in conflict_keys:
                    conflict_keys.add(k)
                    staged_conflicts.append((ts, px))
            else:
                disk_pruned = True

        # Pre-index all valid 60s bars in raw_points (including t <= m1_entry_at_ms, e.g. bar before first_cp)
        # so exact carry-forward (px[t] == px[t - 60s]) is detected on bar #0 as well.
        raw_minute_px: dict[int, Decimal] = {}
        for ts, px in raw_points:
            if ts % 60_000 == 0 and (ts + 5_000) <= obs_server_ms and px.is_finite() and px > ZERO:
                raw_minute_px.setdefault(ts, px)

        off_grid: list[tuple[int, Decimal]] = []
        dirty = disk_pruned
        seen_in_batch: dict[int, Decimal] = {}
        for ts, px in raw_points:
            if not px.is_finite() or px <= ZERO:
                continue
            if ts % 60_000 != 0:
                if ep.m1_entry_at_ms < ts < ep.expiry_ms and ts <= obs_server_ms:
                    off_grid.append((ts, px))
                continue
            if ts <= ep.m1_entry_at_ms or ts >= ep.expiry_ms or (ts + 5_000) > obs_server_ms:
                continue
            age_ms = obs_server_ms - ts
            prev_min_px = raw_minute_px.get(ts - 60_000)
            if prev_min_px is None:
                prev_min_px = staged_bars.get(ts - 60_000)
            is_carry_forward = prev_min_px is not None and float(px) == float(prev_min_px)
            finalized_now = (age_ms >= self._m1_bar_finalize_ms) and (
                (not is_carry_forward) or age_ms >= self._m1_carry_forward_grace_ms
            )
            batch_first = seen_in_batch.get(ts)
            if batch_first is not None:
                if float(batch_first) != float(px):
                    for c_px in (batch_first, px):
                        k = (ts, float(c_px))
                        if k not in conflict_keys:
                            conflict_keys.add(k)
                            staged_conflicts.append((ts, c_px))
                            dirty = True
                    if ts in staged_prov:
                        staged_prov.discard(ts)
                        dirty = True
                continue
            seen_in_batch[ts] = px
            prev_px = staged_bars.get(ts)
            if prev_px is None:
                staged_bars[ts] = px
                if not finalized_now:
                    staged_prov.add(ts)
                dirty = True
            elif ts in staged_prov:
                if float(prev_px) != float(px):
                    staged_bars[ts] = px
                    dirty = True
                if finalized_now:
                    staged_prov.discard(ts)
                    dirty = True
            elif float(prev_px) != float(px):
                k = (ts, float(px))
                if k not in conflict_keys:
                    conflict_keys.add(k)
                    staged_conflicts.append((ts, px))
                    dirty = True

        if dirty:
            self.store.save_m1_bar_state(ep_id, staged_bars, staged_conflicts, provisional_ts=staged_prov)
        self._m1_point_cache[ep_id] = staged_bars
        self._m1_provisional_ts[ep_id] = staged_prov
        self._m1_point_conflicts[ep_id] = staged_conflicts

        # Strictly exclude provisional minute bars from mechanical M1 adjudication & clock advancement.
        # Conflicting timestamps expose every distinct observed price so duplicate detection fails closed.
        conflict_ts = {c_ts for c_ts, _ in staged_conflicts}
        merged: list[tuple[int, float]] = [
            (ts, float(px))
            for ts, px in sorted(staged_bars.items())
            if (ts not in staged_prov and (ts + self._m1_bar_finalize_ms) <= obs_server_ms)
            or (ts in conflict_ts and (ts + 5_000) <= obs_server_ms)
        ]
        merged_keys = set(merged)
        for ts, px in staged_conflicts:
            if (ts + 5_000) <= obs_server_ms:
                pair = (ts, float(px))
                if pair not in merged_keys:
                    merged_keys.add(pair)
                    merged.append(pair)
        merged.extend((ts, float(px)) for ts, px in off_grid)
        merged.sort(key=lambda pair: pair[0])
        return merged

    def _run_in_process_m1_check(
        self,
        ep: EpisodeState,
        t_now: int,
        *,
        obs_server_ms: int | None = None,
    ) -> EpisodeState:
        """Evaluate due 5m UTC-minute M1 boundary checks in-process without blocking TP/emergency exits."""
        if (
            ep.cashflow_settled
            or ep.short_liability_cleared
            or ep.exit_latched
            or ep.m1_triggered_at_ms is not None
            or ep.m1_invalidation not in {"new_entry", "entry_not_returned"}
            or ep.m1_entry_at_ms is None
            or ep.m1_entry_index_usd is None
            or ep.m1_entry_index_usd <= ZERO
        ):
            stop_why = (
                "m1_triggered" if ep.m1_triggered_at_ms is not None
                else "cashflow_settled" if ep.cashflow_settled
                else "short_liability_cleared" if (ep.short_liability_cleared and ep.entry_closed)
                else "exit_latched" if (ep.exit_latched and ep.m1_entry_at_ms is not None)
                else None
            )
            if ep.short_liability_cleared and ep.entry_closed and not ep.cashflow_settled:
                # Stop active polling & clear transient uncheckable, but keep finalized bars & grid log until settlement.
                self.store.clear_m1_uncheckable_state(ep.episode_id)
                self._clear_ep_m1_runtime(
                    ep.episode_id,
                    clear_persisted=False,
                    ep=ep,
                    now_ms=t_now,
                    stopped_reason=stop_why,
                )
            else:
                self._clear_ep_m1_runtime(
                    ep.episode_id,
                    clear_persisted=bool(ep.cashflow_settled),
                    ep=ep,
                    now_ms=t_now,
                    stopped_reason=stop_why,
                )
            return ep

        eff_srv_ms = (
            int(obs_server_ms)
            if obs_server_ms is not None
            else (self._estimated_server_ms(self._last_facts, t_now) if self._last_facts is not None else t_now)
        )
        interval_ms = ep.m1_check_interval_ms if ep.m1_check_interval_ms >= 60_000 else 300_000
        silence_ms = max(0, int(getattr(self.config, "m1_expiry_silence_ms", 0) or 0))
        m1_cutoff_ms = ep.expiry_ms - silence_ms
        first_at_ms = (ep.m1_entry_at_ms // 60_000 + 1) * 60_000
        last_checked = ep.m1_last_checked_at_ms
        due: list[int] = []
        maturing: list[int] = []
        cp = first_at_ms
        while cp < m1_cutoff_ms and (cp + 5_000) <= eff_srv_ms:
            if last_checked is None or cp > last_checked:
                if (cp + self._m1_bar_finalize_ms) <= eff_srv_ms:
                    due.append(cp)
                else:
                    maturing.append(cp)
            cp += interval_ms
        self._m1_maturing_checkpoints[ep.episode_id] = maturing
        if not due:
            self._m1_awaiting_finalization.pop(ep.episode_id, None)
            if not maturing and silence_ms > 0 and eff_srv_ms >= m1_cutoff_ms:
                # Smoothly stop active M1 polling once pre-expiry silence begins and all < cutoff checkpoints are resolved.
                self.store.clear_m1_uncheckable_state(ep.episode_id)
                self._clear_ep_m1_runtime(
                    ep.episode_id,
                    clear_persisted=False,
                    ep=ep,
                    now_ms=t_now,
                    stopped_reason="m1_expiry_silence",
                )
            return ep

        prev_fail = self._m1_last_failed_fetch.get(ep.episode_id)
        if prev_fail is not None:
            fail_n = max(1, int(self._m1_consecutive_failures.get(ep.episode_id, 1)))
            cooldown_ms = min(60_000, self._m1_retry_cooldown_ms * (2 ** max(0, min(fail_n - 2, 2))))
            if 0 <= (t_now - prev_fail) < cooldown_ms:
                return ep
            self._m1_last_failed_fetch.pop(ep.episode_id, None)

        chart_range = (
            "2d"
            if (self._m1_force_range_2d.get(ep.episode_id) or (eff_srv_ms - ep.m1_entry_at_ms) > 22 * 3_600_000)
            else "1d"
        )
        fetch_state, raw_points, fetch_obs_srv = self._poll_m1_index_points_nonblocking(
            ep.episode_id,
            t_now,
            obs_server_ms=eff_srv_ms,
            range_name=chart_range,
        )
        if fetch_state == "pending":
            rec = self._m1_inflight_fetch.get(ep.episode_id)
            if rec is not None and not rec.get("logged_pending"):
                rec["logged_pending"] = True
                # Dedupe pending fetch evidence over 5m window (prevents 2000+ poll rows during outages).
                psig = (int(due[0]), len(due), chart_range)
                prev_psig = self._m1_last_pending_sig.get(ep.episode_id)
                prev_pat = self._m1_last_pending_at_ms.get(ep.episode_id, 0)
                if psig != prev_psig or (t_now - prev_pat) >= 300_000:
                    self._m1_last_pending_sig[ep.episode_id] = psig
                    self._m1_last_pending_at_ms[ep.episode_id] = t_now
                    self._emit_critical_evidence(
                        "M1_CHECK",
                        now_ms=t_now,
                        episode_id=ep.episode_id,
                        hand_id=ep.hand_id,
                        dossier_id=ep.dossier_id,
                        detail={
                            "status": "uncheckable",
                            "reason": "index_chart_fetch_pending",
                            "due_checkpoints": due,
                        },
                    )
            return ep

        grid_log = self._get_m1_grid_log(ep.episode_id)
        grid_log["poll_attempts"] = int(grid_log.get("poll_attempts") or 0) + 1
        if prev_fail is not None or self._m1_uncheckable_state.get(ep.episode_id) or self._m1_awaiting_finalization.get(ep.episode_id):
            grid_log["retry_polls"] = int(grid_log.get("retry_polls") or 0) + 1

        if fetch_state != "ready" or raw_points is None:
            self._m1_last_failed_fetch[ep.episode_id] = t_now
            self._m1_consecutive_failures[ep.episode_id] = self._m1_consecutive_failures.get(ep.episode_id, 0) + 1
            adp_err = getattr(self.adapter, "last_index_chart_error", None)
            fail_reason = f"index_chart_data_unavailable:{adp_err}" if adp_err else "index_chart_data_unavailable"
            self._record_m1_grid_checkpoint(
                ep, due[0], status="uncheckable", now_ms=t_now,
                gap_kind="index_chart_data_unavailable", reason=fail_reason, chart_range=chart_range,
            )
            self.store.save_m1_grid_log(ep.episode_id, grid_log)
            self._export_m1_history_snapshot(ep, now_ms=t_now)
            self._mark_m1_uncheckable(ep, t_now, due=due, reason=fail_reason, gap_kind="index_chart_data_unavailable")
            return ep

        record = {
            "contract": {
                "venue": "Deribit",
                "underlying": "BTC",
                "settlement_currency": "BTC",
                "quantity_btc": dec_str(ep.target_qty_btc),
                "side": ep.side,
                "short_instrument": ep.short_instrument,
                "long_instrument": ep.long_instrument,
                "short_strike_usd": float(ep.short_strike_usd),
                "long_strike_usd": float(ep.long_strike_usd),
                "expiry_ms": ep.expiry_ms,
            },
            "entry_at_ms": ep.m1_entry_at_ms,
            "entry_index_usd": float(ep.m1_entry_index_usd),
            "historical_facts": "-",
            "accepted_conditions": "-",
            "invalidation": ep.m1_invalidation,
            "invalidation_meaning": player_condition.RULES[ep.m1_invalidation],
            "check_clock": {"first_at_ms": first_at_ms, "interval_ms": interval_ms},
            "sampling": player_condition.SAMPLING,
        }
        merge_obs_srv = min(eff_srv_ms, fetch_obs_srv) if fetch_obs_srv is not None else eff_srv_ms
        merged_pts = self._merge_m1_authoritative_points(ep, raw_points, obs_server_ms=merge_obs_srv)
        index_path = {
            "index_name": "btc_usd",
            "expiry_ms": ep.expiry_ms,
            "points": merged_pts,
        }
        prov_set = self._m1_provisional_ts.get(ep.episode_id, set())
        conflicts_now = self._m1_point_conflicts.get(ep.episode_id, ())
        bars_now = self._m1_point_cache.get(ep.episode_id, {})

        last_ok_cp: int | None = None
        last_ok_res: dict[str, Any] | None = None
        for check_at_ms in due:
            has_conflict = any(first_at_ms <= cts <= check_at_ms for cts, _ in conflicts_now)
            has_provisional = (not has_conflict) and any(
                first_at_ms <= pts_ts <= check_at_ms for pts_ts in prov_set
            )
            if has_provisional:
                # Hold carry-forward/provisional checkpoint without triggering false exit or advancing clock.
                if last_ok_cp is not None:
                    self.store.update_episode_m1_state(
                        ep.episode_id,
                        m1_last_checked_at_ms=last_ok_cp,
                        now_ms=t_now,
                    )
                    self._m1_uncheckable_state.pop(ep.episode_id, None)
                    self.store.clear_m1_uncheckable_state(ep.episode_id)
                awaiting = [c for c in due if c >= check_at_ms]
                self._m1_awaiting_finalization[ep.episode_id] = awaiting
                self._m1_last_failed_fetch[ep.episode_id] = t_now
                self._m1_consecutive_failures[ep.episode_id] = 1
                self._record_m1_grid_checkpoint(
                    ep,
                    check_at_ms,
                    status="awaiting_finalization",
                    now_ms=t_now,
                    gap_kind="provisional_bar_awaiting_finalization",
                    reason="carry_forward_or_unfinalized_minute_bar",
                    chart_range=chart_range,
                )
                self.store.save_m1_grid_log(ep.episode_id, grid_log)
                self._export_m1_history_snapshot(ep, now_ms=t_now)
                return self.store.get_episode(ep.episode_id) or ep

            res = player_condition.check_condition_record(
                record, index_path, check_at_ms, expiry_silence_ms=silence_ms
            )
            st = res.get("status")
            cp_px_dec = bars_now.get(check_at_ms)
            cp_px_f = float(cp_px_dec) if cp_px_dec is not None else None
            if st == "triggered":
                self._m1_last_failed_fetch.pop(ep.episode_id, None)
                self._m1_consecutive_failures.pop(ep.episode_id, None)
                self._m1_force_range_2d.pop(ep.episode_id, None)
                self._m1_last_evidence_sig.pop(ep.episode_id, None)
                self._m1_last_evidence_at_ms.pop(ep.episode_id, None)
                self._m1_awaiting_finalization.pop(ep.episode_id, None)
                self._m1_uncheckable_state.pop(ep.episode_id, None)
                self.store.clear_m1_uncheckable_state(ep.episode_id)
                self._record_m1_grid_checkpoint(
                    ep, check_at_ms, status="triggered", now_ms=t_now,
                    index_price_usd=cp_px_f, chart_range=chart_range,
                )
                grid_log["stopped_reason"] = "m1_triggered"
                grid_log["stopped_at_ms"] = int(t_now)
                self.store.save_m1_grid_log(ep.episode_id, grid_log)
                self.store.update_episode_m1_state(
                    ep.episode_id,
                    m1_last_checked_at_ms=check_at_ms,
                    m1_triggered_at_ms=check_at_ms,
                    now_ms=t_now,
                )
                ep_updated = self.store.get_episode(ep.episode_id) or ep
                self._export_m1_history_snapshot(ep_updated, now_ms=t_now, stopped_reason="m1_triggered")
                self._emit_critical_evidence(
                    "M1_CHECK",
                    now_ms=t_now,
                    episode_id=ep.episode_id,
                    hand_id=ep.hand_id,
                    dossier_id=ep.dossier_id,
                    detail={"invalidation": ep.m1_invalidation, **res},
                )
                return ep_updated
            if st == "not_triggered":
                last_ok_cp = check_at_ms
                last_ok_res = res
                self._record_m1_grid_checkpoint(
                    ep, check_at_ms, status="not_triggered", now_ms=t_now,
                    index_price_usd=cp_px_f, chart_range=chart_range,
                )
            else:
                self._m1_awaiting_finalization.pop(ep.episode_id, None)
                self._m1_last_failed_fetch[ep.episode_id] = t_now
                self._m1_consecutive_failures[ep.episode_id] = self._m1_consecutive_failures.get(ep.episode_id, 0) + 1
                gap_k = str(res.get("gap_kind") or "uncheckable")
                if chart_range == "1d" and gap_k in {"missing_minutes", "missing_and_off_grid"}:
                    self._m1_force_range_2d[ep.episode_id] = True
                if last_ok_cp is not None:
                    self.store.update_episode_m1_state(
                        ep.episode_id,
                        m1_last_checked_at_ms=last_ok_cp,
                        now_ms=t_now,
                    )
                remaining_due = [c for c in due if c >= check_at_ms]
                for rem_cp in remaining_due:
                    self._record_m1_grid_checkpoint(
                        ep, rem_cp, status="uncheckable", now_ms=t_now,
                        gap_kind=gap_k, reason=str(res.get("reason") or "uncheckable"), chart_range=chart_range,
                    )
                self.store.save_m1_grid_log(ep.episode_id, grid_log)
                self._export_m1_history_snapshot(self.store.get_episode(ep.episode_id) or ep, now_ms=t_now)
                self._mark_m1_uncheckable(
                    ep,
                    t_now,
                    due=remaining_due or [check_at_ms],
                    reason=str(res.get("reason") or "uncheckable"),
                    gap_kind=gap_k,
                    detail_extra={"invalidation": ep.m1_invalidation, **res},
                )
                return self.store.get_episode(ep.episode_id) or ep

        if last_ok_cp is not None and last_ok_res is not None:
            self._m1_last_failed_fetch.pop(ep.episode_id, None)
            self._m1_consecutive_failures.pop(ep.episode_id, None)
            self._m1_force_range_2d.pop(ep.episode_id, None)
            self._m1_last_evidence_sig.pop(ep.episode_id, None)
            self._m1_last_evidence_at_ms.pop(ep.episode_id, None)
            self._m1_awaiting_finalization.pop(ep.episode_id, None)
            self._m1_uncheckable_state.pop(ep.episode_id, None)
            self.store.clear_m1_uncheckable_state(ep.episode_id)
            self.store.save_m1_grid_log(ep.episode_id, grid_log)
            self.store.update_episode_m1_state(
                ep.episode_id,
                m1_last_checked_at_ms=last_ok_cp,
                now_ms=t_now,
            )
            ep_updated = self.store.get_episode(ep.episode_id) or ep
            if not maturing and silence_ms > 0 and eff_srv_ms >= m1_cutoff_ms:
                self._clear_ep_m1_runtime(
                    ep.episode_id,
                    clear_persisted=False,
                    ep=ep_updated,
                    now_ms=t_now,
                    stopped_reason="m1_expiry_silence",
                )
            else:
                self._export_m1_history_snapshot(ep_updated, now_ms=t_now)
            self._emit_critical_evidence(
                "M1_CHECK",
                now_ms=t_now,
                episode_id=ep.episode_id,
                hand_id=ep.hand_id,
                dossier_id=ep.dossier_id,
                detail={"invalidation": ep.m1_invalidation, "resolved_checkpoints": list(due), **last_ok_res},
            )
            return ep_updated
        return ep

    def _terminal_reject_revalidated_open(self, p5c: P5DecisionContract, prev_rej: Mapping[str, Any], now_ms: int) -> bool:
        """Allow explicit U6 operator ENTRY_REVALIDATED to reopen only a prior TTL-expired TERMINAL reject."""
        if prev_rej.get("reason") not in {"DECISION_TIMESTAMP_OUT_OF_WINDOW", "LINK_TIMESTAMP_OUT_OF_WINDOW"}:
            return False
        reval_ts = getattr(p5c, "entry_revalidated_at_ms", None)
        if not isinstance(reval_ts, int) or reval_ts <= 0:
            return False
        prev_reval = prev_rej.get("entry_revalidated_at_ms")
        prev_reval_int = int(prev_reval) if isinstance(prev_reval, int) and prev_reval > 0 else 0
        if reval_ts <= prev_reval_int:
            return False
        return -5_000 <= (now_ms - reval_ts) <= self.config.max_decision_age_ms

    def _emit_critical_evidence(
        self,
        event_type: str,
        *,
        now_ms: int,
        episode_id: str | None = None,
        hand_id: str | None = None,
        dossier_id: str | None = None,
        facts: ExchangeFacts | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        try:
            self._evidence.record({
                "schema": EVIDENCE_SCHEMA,
                "event_type": str(event_type),
                "recorded_at_ms": int(now_ms),
                "mode": self.mode,
                "env": self.env_tag,
                "subaccount_id": self.subaccount_id,
                "episode_id": episode_id,
                "hand_id": hand_id,
                "dossier_id": dossier_id,
                "detail": dict(detail or {}),
                "venue_snapshot": _snapshot_facts_evidence(facts),
            })
        except Exception:
            pass

    def flush_evidence(self, timeout_s: float = 2.0) -> None:
        self._evidence.flush(timeout_s=timeout_s)

    def close_evidence(self, timeout_s: float = 2.0) -> None:
        self._evidence.close(timeout_s=timeout_s)

    def _should_abort_reads(self) -> bool:
        return self._control_interrupt.is_set() or self._pending_control_ops > 0

    def _enter_control_op(
        self,
        *,
        disable_writes: bool = False,
        exit_all: bool = False,
        disarm_entry: bool = False,
    ) -> None:
        with self._ctrl_state_lock:
            self._pending_control_ops += 1
            if disable_writes:
                self._mem_writes_disabled = True
            if exit_all:
                self._pending_exit_all += 1
            if disarm_entry:
                self._pending_disarm_entry += 1
            self._control_interrupt.set()
            self._wake_event.set()

    def _leave_control_op(self, *, exit_all: bool = False, disarm_entry: bool = False) -> None:
        with self._ctrl_state_lock:
            self._pending_control_ops = max(0, self._pending_control_ops - 1)
            if exit_all:
                self._pending_exit_all = max(0, self._pending_exit_all - 1)
            if disarm_entry:
                self._pending_disarm_entry = max(0, self._pending_disarm_entry - 1)
            if self._pending_control_ops == 0:
                self._control_interrupt.clear()

    def writes_permitted_by_mode(self) -> bool:
        if self._mem_writes_disabled:
            return False
        disabled, _ = self.store.writes_disabled()
        if disabled:
            self._mem_writes_disabled = True
            return False
        if self.mode not in {"TESTNET", "LIVE"}:
            return False
        if isinstance(self.adapter, DeribitRestAdapter) and not self.adapter._allow_private_writes():
            return False
        return True

    def _check_dcod_for_mode(self, now_ms: int, *, startup: bool = False) -> None:
        """Verify cancel_on_disconnect is off (LIVE uses strictly read-only get_cancel_on_disconnect)."""
        if not self.writes_permitted_by_mode() or self._dcod_confirmed:
            return
        if not startup and self._last_dcod_attempt_ms > 0 and (now_ms - self._last_dcod_attempt_ms) < 5_000:
            return
        self._last_dcod_attempt_ms = now_ms
        try:
            if self.mode == "LIVE":
                if not hasattr(self.adapter, "get_cancel_on_disconnect"):
                    self._dcod_confirmed = False
                    self._dcod_error = "dcod_unconfirmed:read_probe_unavailable"
                    self._last_error = self._dcod_error
                    return
                dcod = self.adapter.get_cancel_on_disconnect()
                if not isinstance(dcod, Mapping) or dcod.get("scope") != "account" or type(dcod.get("enabled")) is not bool:
                    self._dcod_confirmed = False
                    self._dcod_error = "dcod_unconfirmed:invalid_account_setting"
                    self._last_error = self._dcod_error
                elif dcod["enabled"] is False:
                    self._dcod_confirmed = True
                    self._dcod_error = None
                else:
                    self._dcod_confirmed = False
                    self._dcod_error = "dcod_unconfirmed:dcod_enabled_on_account_requires_manual_disable"
                    self._last_error = self._dcod_error
            else:
                self.adapter.disable_cancel_on_disconnect()
                self._dcod_confirmed = True
                self._dcod_error = None
        except Exception as exc:
            self._dcod_confirmed = False
            prefix = "dcod_unconfirmed:startup_dcod" if startup else "dcod_unconfirmed"
            self._dcod_error = f"{prefix}:{exc}"
            self._last_error = self._dcod_error

    def _ensure_dcod_disabled(self, now_ms: int) -> None:
        self._check_dcod_for_mode(now_ms, startup=False)

    def _next_backoff_ms(self, retry_after_ms: int | None) -> int:
        if retry_after_ms is not None and retry_after_ms > 0:
            return int(retry_after_ms)
        secs = _BACKOFF_SCHEDULE_S[min(self._backoff_step, len(_BACKOFF_SCHEDULE_S) - 1)]
        self._backoff_step = min(self._backoff_step + 1, len(_BACKOFF_SCHEDULE_S) - 1)
        return secs * 1000

    def startup_init(
        self,
        *,
        initial_entry_armed: bool | None = None,
        initial_budget_cap_btc: Decimal | None = None,
        initial_max_qty_btc: Decimal | None = None,
        reset_grant_baseline: bool = False,
        now_ms: int | None = None,
    ) -> None:
        self._mem_writes_disabled = bool(self.store.writes_disabled()[0])
        if self.writes_permitted_by_mode():
            self._check_dcod_for_mode(int(now_ms if now_ms is not None else time.time() * 1000), startup=True)

        t_init = int(now_ms if now_ms is not None else time.time() * 1000)
        del initial_budget_cap_btc
        if (
            initial_entry_armed is not None
            or initial_max_qty_btc is not None
            or reset_grant_baseline
        ):
            t_now = t_init
            cur_auth = self.store.get_capital_auth()
            want_armed = cur_auth.entry_armed if initial_entry_armed is None else bool(initial_entry_armed)
            # K-W3: never silently override a persisted operator disarm / EXIT_ALL on restart unless reset_grant_baseline=True.
            if (
                initial_entry_armed is True
                and cur_auth.auth_epoch > 0
                and not cur_auth.entry_armed
                and not reset_grant_baseline
            ):
                want_armed = False
            want_qty = cur_auth.max_qty_btc if initial_max_qty_btc is None else initial_max_qty_btc
            if (
                want_armed != cur_auth.entry_armed
                or want_qty != cur_auth.max_qty_btc
                or reset_grant_baseline
            ):
                try:
                    cap_body: dict[str, Any] = {
                        "entry_armed": want_armed,
                        "max_qty_btc": dec_str(want_qty),
                        "reset_grant_baseline": reset_grant_baseline,
                        "operator": "startup_env",
                        "note": "startup_config_sync",
                    }
                    self.handle_capital_policy(
                        cap_body,
                        now_ms=now_ms,
                        run_tick_after=False,
                    )
                except Exception as exc:
                    # Fail-closed: if startup arming fails funds/mode check, force entry_armed=False!
                    self._last_error = f"startup_capital_policy_rejected:{exc}"
                    self._last_reject_reason = str(exc)
                    if cur_auth.entry_armed:
                        self.store.set_capital_policy(
                            entry_armed=False,
                            operator="startup_guard",
                            note=f"disarmed_on_startup_error:{exc}",
                            now_ms=t_now,
                        )
        orphan_rejects = [hid for hid in list(self._hand_rejects) if self.store.has_consumed_hand(hid)]
        if orphan_rejects:
            updated_rej = dict(self._hand_rejects)
            for hid in orphan_rejects:
                updated_rej.pop(hid, None)
            self._hand_rejects = updated_rej
            self._hand_rejects_ver += 1
            self.store.set_hand_admission_rejects(self._hand_rejects)
        self._emit_settled_ledger_if_needed(now_ms=t_init)
        self._emit_hand_rejects_ledger_if_needed(now_ms=t_init)
        if self.mode == "SHADOW_ONLY" and self.store.get_active_episode() is None:
            writes_off, writes_off_reason = self.store.writes_disabled()
            self._emit_status(
                self.store.get_latest_episode(),
                None,
                writes_off=writes_off,
                writes_off_reason=writes_off_reason,
                now_ms=t_init,
            )

    def recommended_poll_ms(self, ep: EpisodeState | None, cmds: Sequence[ExecCommand]) -> int:
        if ep is None or ep.cashflow_settled:
            return 30_000
        if any(c.is_blocking_unknown for c in cmds) or ep.phase in {LifecyclePhase.ENTRY, LifecyclePhase.EXIT_LATCHED} or ep.exit_latched:
            return 1_000
        if ep.short_liability_cleared:
            return 15_000
        return 5_000

    def _is_consumed_decision_tuple(
        self,
        *,
        hand_id: str,
        p5_episode_id: str = "",
        contract_hash: str = "",
        decision_id: str = "",
        decision_sha256: str = "",
    ) -> bool:
        return self.store.has_consumed_decision(
            hand_id=hand_id,
            p5_episode_id=p5_episode_id,
            contract_hash=contract_hash,
            decision_id=decision_id,
            decision_sha256=decision_sha256,
        )

    def _scan_dossiers(
        self,
        *,
        now_ms: int | None = None,
    ) -> tuple[dict[str, P5DecisionContract], dict[str, dict[str, Any]]]:
        """Scan P5 dossiers fresh without global stale-contract fallback."""
        try:
            return scan_p5_dossier_root(
                self.dossier_root,
                realtime_now_ms=now_ms,
                is_consumed=(self._is_consumed_decision_tuple if now_ms is not None else None),
            )
        except Exception as exc:
            self._last_error = f"dossier_scan_error:{exc}"
            return {}, {}

    def _refresh_now_ms(self, cur_now_ms: int, *, synthetic_clock: bool, facts: ExchangeFacts | None = None) -> int:
        if not synthetic_clock:
            return int(time.time() * 1000)
        if facts is not None and facts.asof_ms > cur_now_ms:
            return int(facts.asof_ms)
        return int(cur_now_ms)

    def _writes_currently_allowed(self, *, from_control: bool = False) -> bool:
        if not self.writes_permitted_by_mode():
            return False
        if self._pending_disarm_entry > 0 or self._pending_exit_all > 0:
            return False
        if not from_control and (self._pending_control_ops > 0 or self._control_interrupt.is_set()):
            return False
        return True

    def _estimated_server_ms(self, facts: ExchangeFacts, now_ms: int) -> int:
        if hasattr(self.adapter, "estimated_server_time_ms") and isinstance(self.adapter, DeribitRestAdapter):
            if self.adapter._has_server_offset:
                return self.adapter.estimated_server_time_ms()
        if facts.server_time_ms > 0 and facts.asof_ms > 0:
            return facts.server_time_ms + max(0, now_ms - facts.asof_ms)
        return facts.server_time_ms if facts.server_time_ms > 0 else now_ms

    def _probe_missing_commands(
        self,
        ep: EpisodeState,
        cmds: Sequence[ExecCommand],
        facts: ExchangeFacts,
        now_ms: int,
    ) -> ExchangeFacts:
        """Targeted complete-evidence order probe ONLY when an open/unknown command is absent from open_orders."""
        if not facts.open_orders_complete:
            return facts
        open_oids = {o.order_id for o in facts.open_orders}
        open_lbls = {o.label for o in facts.open_orders if o.label}
        missing = [
            c
            for c in cmds
            if c.is_open_or_unknown
            and not ((c.venue_order_id and c.venue_order_id in open_oids) or (c.label and c.label in open_lbls))
        ]
        if not missing:
            return facts

        probes = dict(facts.order_probes)
        fresh_srv_ms: int | None = None
        clock_rtt_ok = facts.clock_rtt_ok
        try:
            fresh_srv_ms = self.adapter.get_server_time_ms()
            if isinstance(self.adapter, DeribitRestAdapter):
                clock_rtt_ok = self.adapter._last_clock_rtt_ok
        except Exception:
            fresh_srv_ms = None
            clock_rtt_ok = False

        for cmd in missing:
            if self._control_interrupt.is_set():
                break
            cmd_srv_ref = fresh_srv_ms if fresh_srv_ms is not None else now_ms
            cmd_age_ms = max(0, cmd_srv_ref - cmd.created_at_ms)
            matched_by_oid: dict[str, ExchangeOrder] = {}
            order_state_status = "NOT_QUERIED"
            label_query_status = "NOT_QUERIED"
            endpoint_contradiction = False

            # 1. Known venue_order_id -> private/get_order_state
            if cmd.venue_order_id and hasattr(self.adapter, "get_order_state"):
                try:
                    vo = self.adapter.get_order_state(cmd.venue_order_id)  # type: ignore[attr-defined]
                    order_state_status = "FOUND"
                    matched_by_oid[vo.order_id] = vo
                    if vo.order_state == "open":
                        # Contradicts absence from open_orders snapshot!
                        endpoint_contradiction = True
                except VenueTransportError as exc:
                    if exc.code in {"10004", "11000", "not_found", "order_not_found"}:
                        order_state_status = "NOT_FOUND"
                    else:
                        order_state_status = "ERROR"
                        if exc.code in {"429", "10028"}:
                            self._rate_limited_until_ms = now_ms + self._next_backoff_ms(exc.retry_after_ms)
                except Exception as exc:
                    err_s = str(exc).lower()
                    if "10004" in err_s or "11000" in err_s or "not_found" in err_s:
                        order_state_status = "NOT_FOUND"
                    else:
                        order_state_status = "ERROR"

            # 2. Label hot-cache query (< 25m) vs explicit EXPIRED_HOT_CACHE (>= 25m)
            if order_state_status != "FOUND":
                if cmd_age_ms < self.config.label_hot_cache_limit_ms:
                    try:
                        found_lbl = self.adapter.get_order_state_by_label(cmd.label)
                        if found_lbl:
                            label_query_status = "FOUND"
                            for o in found_lbl:
                                matched_by_oid[o.order_id] = o
                                if o.order_state == "open":
                                    endpoint_contradiction = True
                        else:
                            label_query_status = "EMPTY_CONFIRMED"
                    except VenueTransportError as exc:
                        if exc.code in {"10004", "11000", "not_found", "order_not_found"}:
                            label_query_status = "EMPTY_CONFIRMED"
                        else:
                            label_query_status = "ERROR"
                            if exc.code in {"429", "10028"}:
                                self._rate_limited_until_ms = now_ms + self._next_backoff_ms(exc.retry_after_ms)
                    except Exception:
                        label_query_status = "ERROR"
                else:
                    label_query_status = "EXPIRED_HOT_CACHE"

            # 3. Paginated private/get_order_history_by_instrument (recent + archive when >= 20m or hot-cache miss)
            inst_recent_complete = False
            inst_archive_complete = False
            need_inst_hist = (order_state_status != "FOUND") or (cmd.venue_order_id is None)
            if need_inst_hist:
                if hasattr(self.adapter, "get_order_history_by_instrument"):
                    offset = 0
                    for _ in range(self.config.max_history_pages):
                        if self._control_interrupt.is_set():
                            break
                        try:
                            page = self.adapter.get_order_history_by_instrument(  # type: ignore[attr-defined]
                                cmd.instrument_name,
                                count=200,
                                offset=offset,
                                include_old=True,
                                include_unfilled=True,
                                historical=False,
                            )
                        except VenueTransportError as exc:
                            if exc.code in {"429", "10028"}:
                                self._rate_limited_until_ms = now_ms + self._next_backoff_ms(exc.retry_after_ms)
                            break
                        except Exception:
                            break
                        for o in page:
                            if (cmd.venue_order_id and o.order_id == cmd.venue_order_id) or (
                                o.label and o.label == cmd.label
                            ):
                                if o.order_id in matched_by_oid and matched_by_oid[o.order_id].order_state != o.order_state:
                                    endpoint_contradiction = True
                                matched_by_oid[o.order_id] = o
                        if cmd.venue_order_id is not None and cmd.venue_order_id in matched_by_oid:
                            inst_recent_complete = True
                            break
                        if len(page) < 200:
                            inst_recent_complete = True
                            break
                        offset += len(page)

                    need_archive = (
                        cmd_age_ms >= self.config.archive_history_threshold_ms
                        or order_state_status == "NOT_FOUND"
                    ) and not (cmd.venue_order_id is not None and cmd.venue_order_id in matched_by_oid)
                    if need_archive:
                        offset = 0
                        for _ in range(self.config.max_history_pages):
                            if self._control_interrupt.is_set():
                                break
                            try:
                                page = self.adapter.get_order_history_by_instrument(  # type: ignore[attr-defined]
                                    cmd.instrument_name,
                                    count=200,
                                    offset=offset,
                                    include_old=True,
                                    include_unfilled=True,
                                    historical=True,
                                )
                            except VenueTransportError as exc:
                                if exc.code in {"429", "10028"}:
                                    self._rate_limited_until_ms = now_ms + self._next_backoff_ms(exc.retry_after_ms)
                                break
                            except Exception:
                                break
                            for o in page:
                                if (cmd.venue_order_id and o.order_id == cmd.venue_order_id) or (
                                    o.label and o.label == cmd.label
                                ):
                                    if o.order_id in matched_by_oid and matched_by_oid[o.order_id].order_state != o.order_state:
                                        endpoint_contradiction = True
                                    matched_by_oid[o.order_id] = o
                            if cmd.venue_order_id is not None and cmd.venue_order_id in matched_by_oid:
                                inst_archive_complete = True
                                break
                            if len(page) < 200:
                                inst_archive_complete = True
                                break
                            offset += len(page)
                else:
                    # Fallback if a minimal test adapter only populates facts.recent_orders_by_label
                    for o in facts.recent_orders_by_label.get(cmd.label, ()):
                        matched_by_oid[o.order_id] = o
                    inst_recent_complete = bool(facts.history_complete)
                    inst_archive_complete = bool(facts.history_complete)

            dup_label = len(matched_by_oid) > 1 or (
                cmd.venue_order_id is not None and any(oid != cmd.venue_order_id for oid in matched_by_oid)
            )
            probes[cmd.cmd_id] = OrderReconcileProbe(
                cmd_id=cmd.cmd_id,
                order_state_status=order_state_status,
                label_query_status=label_query_status,
                inst_history_recent_complete=inst_recent_complete,
                inst_history_archive_complete=inst_archive_complete,
                matched_orders=tuple(matched_by_oid.values()),
                duplicate_label_conflict=dup_label,
                endpoint_contradiction=endpoint_contradiction,
                fresh_est_server_ms=fresh_srv_ms,
            )

        return replace(facts, clock_rtt_ok=clock_rtt_ok, order_probes=probes)

    def _execute_actions(
        self,
        ep_id: str,
        actions: Sequence[Any],
        facts: ExchangeFacts,
        now_ms: int,
        *,
        from_control: bool = False,
        synthetic_clock: bool = True,
    ) -> bool:
        did_sync_venue_op = False
        if not self.writes_permitted_by_mode():
            return False

        for act in actions:
            if not self.writes_permitted_by_mode():
                break
            if act.action_type == ActionType.SUBMIT:
                # Unified final send-boundary verification: refresh clock & current hand P5 facts right before wire submit!
                ep_cur = self.store.get_episode(ep_id)
                if ep_cur is None or not self.writes_permitted_by_mode():
                    break
                send_now_ms = self._refresh_now_ms(now_ms, synthetic_clock=synthetic_clock, facts=facts)
                est_srv_ms = self._estimated_server_ms(facts, send_now_ms)
                purpose = act.purpose or "EP"
                amt = act.amount or ZERO
                p5c_send = (
                    read_hand_p5_state(
                        self.dossier_root,
                        dossier_id=ep_cur.dossier_id,
                        hand_id=ep_cur.hand_id,
                        p5_episode_id=ep_cur.p5_episode_id,
                        active_episode=ep_cur,
                    )
                    if self.dossier_root is not None
                    else None
                )

                cmds_cur = self.store.get_commands(ep_id)
                short_pos = ZERO
                prot_pos = ZERO
                has_ext_pos = False
                for p in facts.positions:
                    if p.instrument_name == ep_cur.short_instrument:
                        short_pos += p.size
                    elif p.instrument_name == ep_cur.long_instrument:
                        prot_pos += p.size
                    elif matches_episode_future(p.instrument_name, ep_cur.short_instrument):
                        if est_srv_ms < ep_cur.expiry_ms and p.size != ZERO:
                            has_ext_pos = True
                    elif p.size != ZERO:
                        has_ext_pos = True
                short_qty = max(ZERO, -short_pos)
                pending_es = sum((c.reserved_remaining for c in cmds_cur if c.purpose == "ES" and c.is_open_or_unknown), ZERO)
                pending_lx = sum((c.reserved_remaining for c in cmds_cur if c.purpose == "LX" and c.is_open_or_unknown), ZERO)
                avail_prot = max(ZERO, prot_pos - pending_lx)
                res_short = short_qty + pending_es
                rev_kind_send, _ = classify_p5_revoke_for_episode(p5c_send, ep_cur)
                exit_pending = rev_kind_send == "EXIT" or mechanical_condition_active(
                    ep_cur, p5c_send, send_now_ms, m1_expiry_silence_ms=self.config.m1_expiry_silence_ms
                )

                if purpose in {"EP", "ES"}:
                    auth_cur = self.store.get_capital_auth()
                    perm_send = check_new_exposure_permission(
                        purpose=purpose,
                        p5_contract=p5c_send,
                        episode=ep_cur,
                        capital_auth=auth_cur,
                        effective_budget_btc=None,
                        writes_permitted=self._writes_currently_allowed(from_control=from_control),
                        writes_disabled=not self.writes_permitted_by_mode(),
                        dcod_confirmed=self._dcod_confirmed,
                        now_ms=send_now_ms,
                        venue_now_ms=est_srv_ms,
                        config=self.config,
                        require_p5_facts=True,
                        last_ep_fill_at_ms=ep_cur.last_ep_fill_at_ms if purpose == "ES" else None,
                        available_prot_btc=avail_prot,
                        reserved_short_btc=res_short,
                        slice_qty_btc=amt,
                        clock_skew_high=facts_clock_skew_ms(facts, send_now_ms) > self.config.max_clock_skew_ms,
                        has_external_pos=has_ext_pos,
                        live_spot_usd=facts.spot_usd,
                    )
                    if not perm_send.allowed:
                        if perm_send.halt_entry and not ep_cur.entry_closed:
                            did_sync_venue_op = True
                        continue
                    if purpose == "EP" and not (
                        _book_fresh_ok(facts.long_book, send_now_ms, self.config.max_book_fetch_age_ms)
                        and _book_fresh_ok(facts.short_book, send_now_ms, self.config.max_book_fetch_age_ms)
                    ):
                        continue
                    if purpose == "ES" and not _book_fresh_ok(facts.short_book, send_now_ms, self.config.max_book_fetch_age_ms):
                        continue
                elif purpose == "TP":
                    if (
                        self._pending_exit_all > 0
                        or ep_cur.exit_latched
                        or exit_pending
                        or short_qty <= ZERO
                        or est_srv_ms >= (ep_cur.expiry_ms - self.config.tp_submit_cutoff_ms)
                    ):
                        if exit_pending and not ep_cur.exit_latched:
                            did_sync_venue_op = True
                        continue
                elif purpose == "LX":
                    if (
                        ((self._pending_exit_all > 0 or ep_cur.exit_latched or exit_pending) and not ep_cur.short_liability_cleared)
                        or est_srv_ms >= (ep_cur.expiry_ms - self.config.lx_submit_cutoff_ms)
                        or not _book_fresh_ok(facts.long_book, send_now_ms, self.config.max_book_fetch_age_ms)
                    ):
                        if exit_pending and not ep_cur.exit_latched:
                            did_sync_venue_op = True
                        continue
                elif purpose == "RX":
                    if (
                        est_srv_ms >= (ep_cur.expiry_ms - self.config.rx_submit_cutoff_ms)
                        or not _book_fresh_ok(facts.short_book, send_now_ms, self.config.max_book_fetch_age_ms)
                    ):
                        continue

                valid_until_ms = min(est_srv_ms + self.config.request_valid_window_ms, ep_cur.expiry_ms - 1_000)
                if valid_until_ms <= (est_srv_ms + self.config.min_valid_until_lead_ms):
                    continue

                now_ms = send_now_ms

                lbl = make_order_label(self.env_tag, ep_cur.episode_id, purpose, ep_cur.next_cmd_seq)
                cmd = ExecCommand(
                    cmd_id=f"{ep_cur.episode_id}:cmd_{ep_cur.next_cmd_seq:04d}_{purpose}",
                    episode_id=ep_id,
                    purpose=purpose,
                    label=lbl,
                    instrument_name=act.instrument_name or "",
                    direction=act.direction or "buy",
                    amount=amt,
                    limit_price=act.limit_price or ZERO,
                    time_in_force=act.time_in_force or "IOC",
                    reduce_only=act.reduce_only,
                    post_only=act.post_only,
                    reject_post_only=act.reject_post_only,
                    valid_until_ms=valid_until_ms,
                    created_at_ms=now_ms,
                    status=CommandStatus.PREPARED_UNKNOWN,
                    updated_at_ms=now_ms,
                )
                self.store.create_command_intent(
                    cmd,
                    now_ms=now_ms,
                    estimated_abort_loss_btc=getattr(act, "estimated_abort_loss_btc", None),
                )
                try:
                    vo = self.adapter.submit_order(
                        instrument_name=cmd.instrument_name,
                        direction=cmd.direction,
                        amount=cmd.amount,
                        limit_price=cmd.limit_price,
                        label=cmd.label,
                        time_in_force=cmd.time_in_force,
                        reduce_only=cmd.reduce_only,
                        post_only=cmd.post_only,
                        reject_post_only=cmd.reject_post_only,
                        valid_until_ms=cmd.valid_until_ms,
                    )
                    mapped = {
                        "open": CommandStatus.OPEN,
                        "filled": CommandStatus.FILLED,
                        "cancelled": CommandStatus.CANCELLED,
                        "rejected": CommandStatus.REJECTED,
                    }.get(vo.order_state, CommandStatus.OPEN)
                    vo_trades = getattr(vo, "trades", ()) or ()
                    accepted_trade_qty = ZERO
                    if vo_trades:
                        _ins_cnt, accepted_trade_qty = self.store.ingest_order_trades(
                            ep_cur,
                            vo_trades,
                            subaccount_id=self.subaccount_id,
                            now_ms=now_ms,
                            extra_order_id_to_cmd={vo.order_id: cmd} if vo.order_id else None,
                        )
                    # Do NOT release IOC reservation into FILLED/CANCELLED if trades are incomplete!
                    effective_status = mapped
                    if (
                        mapped in {CommandStatus.FILLED, CommandStatus.CANCELLED}
                        and vo.filled_amount > ZERO
                        and accepted_trade_qty < vo.filled_amount
                    ):
                        effective_status = CommandStatus.SUBMIT_UNKNOWN
                    self.store.update_command_state(
                        cmd.cmd_id,
                        status=effective_status,
                        venue_order_id=vo.order_id,
                        filled_amount=vo.filled_amount,
                        now_ms=now_ms,
                    )
                    self._emit_critical_evidence(
                        "CMD_SUBMIT_RESULT",
                        now_ms=now_ms,
                        episode_id=ep_id,
                        hand_id=ep_cur.hand_id,
                        dossier_id=ep_cur.dossier_id,
                        facts=facts,
                        detail={
                            "cmd_id": cmd.cmd_id,
                            "purpose": purpose,
                            "label": cmd.label,
                            "instrument_name": cmd.instrument_name,
                            "direction": cmd.direction,
                            "amount": dec_str(cmd.amount),
                            "limit_price": dec_str(cmd.limit_price),
                            "time_in_force": cmd.time_in_force,
                            "reduce_only": cmd.reduce_only,
                            "post_only": cmd.post_only,
                            "venue_order_id": vo.order_id,
                            "order_state": vo.order_state,
                            "effective_status": effective_status.value,
                            "filled_amount": dec_str(vo.filled_amount),
                            "average_price": dec_str(vo.average_price) if vo.average_price is not None else None,
                            "trades": [dataclass_to_jsonable(t) for t in vo_trades],
                        },
                    )
                    if effective_status in {CommandStatus.FILLED, CommandStatus.CANCELLED} or purpose in {"EP", "ES", "RX", "LX"}:
                        did_sync_venue_op = True
                except VenueTransportError as exc:
                    err_status = CommandStatus.REJECTED
                    if exc.code in {"429", "10028"}:
                        self._rate_limited_until_ms = now_ms + self._next_backoff_ms(exc.retry_after_ms)
                        err_status = CommandStatus.SUBMIT_UNKNOWN
                        self.store.update_command_state(
                            cmd.cmd_id, status=err_status, last_error=str(exc), now_ms=now_ms
                        )
                    elif (
                        exc.code in {"network_unknown", "network_error", "timeout", "submit_ack", "408", "10040", "13028", "-32603"}
                        or exc.code.startswith("network")
                    ):
                        err_status = CommandStatus.SUBMIT_UNKNOWN
                        self.store.update_command_state(
                            cmd.cmd_id, status=err_status, last_error=str(exc), now_ms=now_ms
                        )
                    elif exc.code == "13888":
                        err_status = CommandStatus.EXPIRED_UNFILLED
                        self.store.update_command_state(
                            cmd.cmd_id, status=err_status, last_error=str(exc), now_ms=now_ms
                        )
                    else:
                        self.store.update_command_state(
                            cmd.cmd_id, status=err_status, last_error=str(exc), now_ms=now_ms
                        )
                        if exc.code == "10009" and purpose == "RX":
                            did_sync_venue_op = True
                    self._emit_critical_evidence(
                        "CMD_SUBMIT_ERROR",
                        now_ms=now_ms,
                        episode_id=ep_id,
                        hand_id=ep_cur.hand_id,
                        dossier_id=ep_cur.dossier_id,
                        facts=facts,
                        detail={
                            "cmd_id": cmd.cmd_id,
                            "purpose": purpose,
                            "label": cmd.label,
                            "instrument_name": cmd.instrument_name,
                            "direction": cmd.direction,
                            "amount": dec_str(cmd.amount),
                            "limit_price": dec_str(cmd.limit_price),
                            "time_in_force": cmd.time_in_force,
                            "effective_status": err_status.value,
                            "error_code": exc.code,
                            "error_message": exc.message,
                            "raw_error": exc.raw_error,
                        },
                    )
                except Exception as exc:
                    self.store.update_command_state(
                        cmd.cmd_id, status=CommandStatus.SUBMIT_UNKNOWN, last_error=str(exc), now_ms=now_ms
                    )
                    self._emit_critical_evidence(
                        "CMD_SUBMIT_ERROR",
                        now_ms=now_ms,
                        episode_id=ep_id,
                        hand_id=ep_cur.hand_id,
                        dossier_id=ep_cur.dossier_id,
                        facts=facts,
                        detail={
                            "cmd_id": cmd.cmd_id,
                            "purpose": purpose,
                            "label": cmd.label,
                            "instrument_name": cmd.instrument_name,
                            "effective_status": CommandStatus.SUBMIT_UNKNOWN.value,
                            "error_code": type(exc).__name__,
                            "error_message": str(exc),
                        },
                    )

            elif act.action_type == ActionType.CANCEL_BY_LABEL and act.target_cmd_id and act.target_label:
                if not self.writes_permitted_by_mode():
                    break
                ep_cancel = self.store.get_episode(ep_id)
                cancel_hand_id = ep_cancel.hand_id if ep_cancel is not None else None
                cancel_dossier_id = ep_cancel.dossier_id if ep_cancel is not None else None
                self.store.update_command_state(
                    act.target_cmd_id,
                    status=CommandStatus.CANCEL_UNKNOWN,
                    cancel_requested_at_ms=now_ms,
                    now_ms=now_ms,
                )
                try:
                    cancelled_n = self.adapter.cancel_by_label(act.target_label)
                    did_sync_venue_op = True
                    self._emit_critical_evidence(
                        "CMD_CANCEL_RESULT",
                        now_ms=now_ms,
                        episode_id=ep_id,
                        hand_id=cancel_hand_id,
                        dossier_id=cancel_dossier_id,
                        facts=facts,
                        detail={
                            "target_cmd_id": act.target_cmd_id,
                            "target_label": act.target_label,
                            "cancelled_count": cancelled_n,
                        },
                    )
                except VenueTransportError as exc:
                    if exc.code in {"429", "10028"}:
                        self._rate_limited_until_ms = now_ms + self._next_backoff_ms(exc.retry_after_ms)
                    self.store.update_command_state(
                        act.target_cmd_id,
                        status=CommandStatus.CANCEL_UNKNOWN,
                        last_error=str(exc),
                        now_ms=now_ms,
                    )
                    self._emit_critical_evidence(
                        "CMD_CANCEL_ERROR",
                        now_ms=now_ms,
                        episode_id=ep_id,
                        hand_id=cancel_hand_id,
                        dossier_id=cancel_dossier_id,
                        facts=facts,
                        detail={
                            "target_cmd_id": act.target_cmd_id,
                            "target_label": act.target_label,
                            "error_code": exc.code,
                            "error_message": exc.message,
                            "raw_error": exc.raw_error,
                        },
                    )
                except Exception as exc:
                    self.store.update_command_state(
                        act.target_cmd_id,
                        status=CommandStatus.CANCEL_UNKNOWN,
                        last_error=str(exc),
                        now_ms=now_ms,
                    )
                    self._emit_critical_evidence(
                        "CMD_CANCEL_ERROR",
                        now_ms=now_ms,
                        episode_id=ep_id,
                        hand_id=cancel_hand_id,
                        dossier_id=cancel_dossier_id,
                        facts=facts,
                        detail={
                            "target_cmd_id": act.target_cmd_id,
                            "target_label": act.target_label,
                            "error_code": type(exc).__name__,
                            "error_message": str(exc),
                        },
                    )
        return did_sync_venue_op

    def _record_hand_reject(
        self,
        p5c: P5DecisionContract,
        reason: str,
        now_ms: int,
        *,
        facts: ExchangeFacts | None = None,
    ) -> None:
        hid = str(getattr(p5c, "hand_id", "") or "").strip()
        if not hid or not reason:
            return
        prev = self._hand_rejects.get(hid)
        # Write-once immutability: once a hand's admission reject is TERMINAL, never overwrite
        # its primary denial/TTL attribution with later post-TTL shadow events (M1/REVOKE/pause).
        if isinstance(prev, Mapping) and prev.get("kind") == "TERMINAL":
            return
        kind = _classify_reject_kind(reason)
        first_transient = prev.get("first_transient_reason") if isinstance(prev, Mapping) else None
        last_transient = prev.get("last_transient_reason") if isinstance(prev, Mapping) else None
        if kind == "TRANSIENT":
            if not first_transient:
                first_transient = last_transient or reason
            last_transient = reason
        elif last_transient is None and isinstance(prev, Mapping) and prev.get("kind") == "TRANSIENT":
            last_transient = prev.get("reason")
            if not first_transient:
                first_transient = last_transient
        elif not first_transient and last_transient:
            first_transient = last_transient
        reval_raw = getattr(p5c, "entry_revalidated_at_ms", None)
        entry_reval_ms = int(reval_raw) if isinstance(reval_raw, int) and reval_raw > 0 else None
        if (isinstance(prev, Mapping)
                and prev.get("reason") == reason
                and prev.get("kind") == kind
                and prev.get("first_transient_reason") == first_transient
                and prev.get("last_transient_reason") == last_transient
                and prev.get("entry_revalidated_at_ms") == entry_reval_ms):
            return
        entry: dict[str, Any] = {
            "dossier_id": getattr(p5c, "dossier_id", None),
            "hand_id": hid,
            "reason": reason,
            "kind": kind,
            "first_transient_reason": first_transient,
            "last_transient_reason": last_transient,
            "decided_at_ms": getattr(p5c, "decided_at_ms", None),
            "entry_revalidated_at_ms": entry_reval_ms,
            "first_rejected_at_ms": prev.get("first_rejected_at_ms") if isinstance(prev, Mapping) and isinstance(prev.get("first_rejected_at_ms"), int) else int(now_ms),
            "updated_at_ms": int(now_ms),
        }
        updated = dict(self._hand_rejects)
        updated[hid] = entry
        self._hand_rejects = updated
        self._hand_rejects_ver += 1
        self.store.set_hand_admission_rejects(self._hand_rejects)
        self._emit_critical_evidence(
            "ADMIT_REJECT_TRANSITION",
            now_ms=now_ms,
            hand_id=hid,
            dossier_id=getattr(p5c, "dossier_id", None),
            facts=facts,
            detail=entry,
        )

    def _clear_hand_reject(self, hand_id: str) -> None:
        if hand_id in self._hand_rejects:
            updated = dict(self._hand_rejects)
            updated.pop(hand_id, None)
            self._hand_rejects = updated
            self._hand_rejects_ver += 1
            self.store.set_hand_admission_rejects(self._hand_rejects)

    def _record_global_gate_rejects(
        self,
        candidates: Sequence[P5DecisionContract],
        reason: str,
        t_now: int,
    ) -> None:
        for p5c in candidates:
            if p5c.decision != "Accept":
                continue
            if p5c.expiry_ms > 0 and p5c.expiry_ms <= t_now:
                continue
            cand_chash = compute_contract_hash(
                dossier_id=p5c.dossier_id,
                hand_id=p5c.hand_id,
                p5_episode_id=p5c.episode_id,
                decision_sha256=p5c.decision_sha256,
                condition_sha256=p5c.condition_sha256,
                short_instrument=p5c.short_instrument,
                long_instrument=p5c.long_instrument,
                expiry_ms=p5c.expiry_ms,
            )
            if self.store.has_consumed_decision(
                hand_id=p5c.hand_id,
                p5_episode_id=p5c.episode_id,
                contract_hash=cand_chash,
                decision_id=p5c.decision_id,
                decision_sha256=p5c.decision_sha256,
            ):
                continue
            prev_rej = self._hand_rejects.get(p5c.hand_id)
            if (
                isinstance(prev_rej, Mapping)
                and prev_rej.get("kind") == "TERMINAL"
                and not self._terminal_reject_revalidated_open(p5c, prev_rej, t_now)
            ):
                continue
            reval_ts = getattr(p5c, "entry_revalidated_at_ms", None)
            reval_in_win = (
                isinstance(reval_ts, int)
                and reval_ts > 0
                and reval_ts >= max(p5c.decided_at_ms, p5c.link_recorded_at_ms)
                and -5_000 <= (t_now - reval_ts) <= self.config.max_decision_age_ms
            )
            out_of_win = (
                not reval_in_win
                and (
                    p5c.decided_at_ms <= 0
                    or (t_now - p5c.decided_at_ms) > self.config.max_decision_age_ms
                )
            )
            eff_reason = "DECISION_TIMESTAMP_OUT_OF_WINDOW" if (out_of_win and p5c.hand_id in self._hand_rejects) else None if out_of_win else reason
            if eff_reason is not None:
                self._record_hand_reject(p5c, eff_reason, t_now)

    def _pending_post_settle_tx_episodes(self, t_now: int) -> list[EpisodeState]:
        unauth_shadow = (
            isinstance(self.adapter, DeribitRestAdapter)
            and not self.adapter._has_private_auth()
        )
        if self.mode == "SHADOW_ONLY" or unauth_shadow:
            return []
        recent = self.store.list_recent_filled_settled_episodes(
            since_ms=t_now - POST_SETTLE_TX_CATCHUP_LOOKBACK_MS,
            limit=10,
        )
        due: list[EpisodeState] = []
        for cand_ep, cand_settled_ms in recent:
            age_ms = t_now - cand_settled_ms
            if age_ms <= 0 or age_ms > POST_SETTLE_TX_CATCHUP_LOOKBACK_MS:
                continue
            last_chk = self._post_settle_tx_checked_ms.get(cand_ep.episode_id)
            if age_ms <= POST_SETTLE_TX_RECONCILE_WINDOW_MS:
                if last_chk is None or (t_now - last_chk) >= POST_SETTLE_TX_RECONCILE_INTERVAL_MS:
                    due.append(cand_ep)
            elif last_chk is None or last_chk < (cand_settled_ms + POST_SETTLE_TX_RECONCILE_WINDOW_MS):
                due.append(cand_ep)
        return due

    def _record_post_settle_tx_reconciled(self, eps: Sequence[EpisodeState], facts: ExchangeFacts, t_now: int) -> None:
        if not eps or facts.api_error is not None or not getattr(facts, "tx_logs_complete", True):
            return
        ids: list[str] = []
        for cand_ep in eps:
            self.store.ingest_facts_events(cand_ep, facts, now_ms=t_now)
            self._post_settle_tx_checked_ms[cand_ep.episode_id] = t_now
            ids.append(cand_ep.episode_id)
        self.store.mark_post_settle_tx_reconciled(ids, t_now)

    def _try_admit_p5_candidate(
        self,
        contracts_map: Mapping[str, P5DecisionContract],
        t_now: int,
        *,
        from_control: bool = False,
        synthetic_clock: bool = True,
    ) -> tuple[EpisodeState | None, ExchangeFacts | None]:
        """Automatically admit a fresh, valid P5 Accept via unified check_new_exposure_permission before & after slow query."""
        self._last_evaluated_min_cash_btc = None
        candidates = sorted(
            contracts_map.values(),
            key=lambda x: (x.decided_at_ms, x.hand_id),
            reverse=True,
        )
        writes_ok = self._writes_currently_allowed(from_control=from_control)
        if not writes_ok:
            self._record_global_gate_rejects(candidates, "WRITES_NOT_PERMITTED", t_now)
            return None, None
        if not self._dcod_confirmed:
            self._last_reject_reason = "DCOD_UNCONFIRMED"
            self._record_global_gate_rejects(candidates, "DCOD_UNCONFIRMED", t_now)
            return None, None
        auth = self.store.get_capital_auth()
        b_eff = None
        if not auth.entry_armed:
            self._record_global_gate_rejects(candidates, "OPERATOR_PAUSE_ENTRY", t_now)
            return None, None

        newest_reject_reason: str | None = None
        evaluated_current_candidate = False
        last_fetched_facts: ExchangeFacts | None = None
        for p5c in candidates:
            if p5c.decision != "Accept":
                continue
            if p5c.expiry_ms > 0 and p5c.expiry_ms <= t_now:
                continue
            cand_chash = contract_hash_for_contract(p5c)
            if self.store.has_consumed_decision(
                hand_id=p5c.hand_id,
                p5_episode_id=p5c.episode_id,
                contract_hash=cand_chash,
                decision_id=p5c.decision_id,
                decision_sha256=p5c.decision_sha256,
            ):
                continue
            prev_rej = self._hand_rejects.get(p5c.hand_id)
            if (
                isinstance(prev_rej, Mapping)
                and prev_rej.get("kind") == "TERMINAL"
                and not self._terminal_reject_revalidated_open(p5c, prev_rej, t_now)
            ):
                # Never re-activate, re-evaluate, or overwrite an already-TERMINAL hand reject.
                evaluated_current_candidate = True
                if newest_reject_reason is None and prev_rej.get("reason"):
                    newest_reject_reason = str(prev_rej.get("reason"))
                continue
            evaluated_current_candidate = True
            pre_perm = check_new_exposure_permission(
                purpose="ADMIT",
                p5_contract=p5c,
                episode=None,
                capital_auth=auth,
                effective_budget_btc=b_eff,
                writes_permitted=writes_ok,
                writes_disabled=not self.writes_permitted_by_mode(),
                dcod_confirmed=self._dcod_confirmed,
                now_ms=t_now,
                venue_now_ms=0,
                config=self.config,
                require_p5_facts=True,
            )
            if not pre_perm.allowed:
                self._record_hand_reject(p5c, pre_perm.reason, t_now)
                if newest_reject_reason is None:
                    newest_reject_reason = pre_perm.reason
                continue

            facts = self._fetch_facts_safe(
                p5c.short_instrument,
                p5c.long_instrument,
                t_now=t_now,
                need_tx_logs=False,
                use_cache=False,
                episode_start_ms=t_now,
            )
            if facts is not None:
                last_fetched_facts = facts
            if facts is None or facts.api_error is not None:
                rej_reason = f"VENUE_FACTS_UNAVAILABLE:{(facts.api_error if facts else None) or self._last_error}"
                self._last_reject_reason = rej_reason
                self._record_hand_reject(p5c, rej_reason, t_now)
                return None, facts

            # Post-query verification: refresh clock, current hand P5 facts, and control/authorization state!
            t_post = self._refresh_now_ms(t_now, synthetic_clock=synthetic_clock, facts=facts)
            est_srv_ms = self._estimated_server_ms(facts, t_post)
            p5c_post = read_hand_p5_state(
                self.dossier_root,
                dossier_id=p5c.dossier_id,
                hand_id=p5c.hand_id,
                p5_episode_id=p5c.episode_id,
            )
            auth_post = self.store.get_capital_auth()
            b_eff_post = None
            has_existing_pos = any(p.size != ZERO for p in facts.positions)
            post_perm = check_new_exposure_permission(
                purpose="ADMIT",
                p5_contract=p5c_post,
                episode=None,
                capital_auth=auth_post,
                effective_budget_btc=b_eff_post,
                writes_permitted=self._writes_currently_allowed(from_control=from_control),
                writes_disabled=not self.writes_permitted_by_mode(),
                dcod_confirmed=self._dcod_confirmed,
                now_ms=t_post,
                venue_now_ms=est_srv_ms,
                config=self.config,
                require_p5_facts=True,
                clock_skew_high=facts_clock_skew_ms(facts, t_post) > self.config.max_clock_skew_ms,
                has_external_pos=has_existing_pos,
                live_spot_usd=facts.spot_usd,
            )
            if not post_perm.allowed:
                self._record_hand_reject(p5c, post_perm.reason, t_post, facts=facts)
                if newest_reject_reason is None:
                    newest_reject_reason = post_perm.reason
                self._last_reject_reason = newest_reject_reason
                if post_perm.reason in {"CLOCK_SKEW_HIGH", "NON_ZERO_EXISTING_VENUE_POSITIONS", "WRITES_NOT_PERMITTED", "WRITES_DISABLED"}:
                    return None, facts
                continue
            assert p5c_post is not None
            if not facts.open_orders_complete or len(facts.open_orders) > 0:
                self._last_reject_reason = "NON_ZERO_EXISTING_OPEN_ORDERS"
                self._record_hand_reject(p5c, "NON_ZERO_EXISTING_OPEN_ORDERS", t_post, facts=facts)
                return None, facts
            if facts.short_spec is None or facts.long_spec is None:
                self._record_hand_reject(p5c, "INSTRUMENT_SPEC_MISSING", t_post, facts=facts)
                if newest_reject_reason is None:
                    newest_reject_reason = "INSTRUMENT_SPEC_MISSING"
                continue

            qty = quant_qty(min(auth_post.max_qty_btc, self.config.initial_qty_btc), facts.short_spec.min_trade_amount)
            if qty < facts.short_spec.min_trade_amount:
                self._last_reject_reason = "AUTHORIZED_QTY_BELOW_MIN_TRADE_AMOUNT"
                self._record_hand_reject(p5c, "AUTHORIZED_QTY_BELOW_MIN_TRADE_AMOUNT", t_post, facts=facts)
                return None, facts

            ask_est = sweep_ask_price(facts.long_book, qty) or ZERO
            if ask_est > ZERO:
                ask_est = min(ask_est, self.config.max_zero_rec_ep_unit_btc)
            unpaid_prot_est = (
                conservative_split_buy_outlay_btc(ask_est, qty, facts.long_spec)
                if ask_est > ZERO
                else ceil_1e8(qty * self.config.max_zero_rec_ep_unit_btc)
            )
            temp_ep = EpisodeState(
                episode_id="cand",
                env=self.env_tag,
                subaccount_id=self.subaccount_id,
                dossier_id=p5c_post.dossier_id,
                hand_id=p5c_post.hand_id,
                p5_episode_id=p5c_post.episode_id,
                side=p5c_post.side,
                short_instrument=p5c_post.short_instrument,
                long_instrument=p5c_post.long_instrument,
                short_strike_usd=p5c_post.short_strike_usd,
                long_strike_usd=p5c_post.long_strike_usd,
                expiry_ms=p5c_post.expiry_ms,
                contract_hash="",
                phase=LifecyclePhase.ENTRY,
                created_at_ms=t_post,
                target_qty_btc=qty,
            )
            apply_fixed = not is_designated_mainnet_spm_single_episode_scope(
                mode=self.mode,
                subaccount_id=self.subaccount_id,
                allow_main_account=self.allow_main_account,
                facts=facts,
                target_qty_btc=qty,
                max_qty_btc=auth_post.max_qty_btc,
                config=self.config,
            )
            if facts.spot_usd > ZERO:
                _, _, eff_min_cash = compute_margin_and_cash_requirements(
                    side=temp_ep.side,
                    short_strike_usd=temp_ep.short_strike_usd,
                    long_strike_usd=temp_ep.long_strike_usd,
                    spot_usd=facts.spot_usd,
                    qty_btc=qty,
                    unpaid_prot_cost_btc=unpaid_prot_est,
                    short_mark_btc=short_mark_from_book(facts.short_book),
                    portfolio_margining_enabled=facts.portfolio_margining_enabled,
                    put_stress_spot_factor=self.config.put_stress_spot_factor,
                    candidate_min_cash_pm_per_btc=self.config.candidate_min_cash_pm_per_btc,
                    candidate_min_cash_sm_per_btc=self.config.candidate_min_cash_sm_per_btc,
                    apply_fixed_candidate_min_cash=apply_fixed,
                )
                self._last_evaluated_min_cash_btc = eff_min_cash
            gate_ok, gate_reason = _entry_capital_and_margin_ok(
                episode=temp_ep,
                facts=facts,
                target_qty_btc=qty,
                paid_ep_outlay_btc=ZERO,
                paid_unmatched_ep_outlay_btc=ZERO,
                unpaid_prot_cost_btc=unpaid_prot_est,
                effective_budget_btc=b_eff_post,
                config=self.config,
                apply_fixed_candidate_min_cash=apply_fixed,
            )
            if not gate_ok:
                self._record_hand_reject(p5c, gate_reason, t_post, facts=facts)
                if newest_reject_reason is None:
                    newest_reject_reason = gate_reason
                continue

            chash = contract_hash_for_contract(p5c_post)
            ep_id = f"ep_{hashlib.sha256(f'{p5c_post.hand_id}:{t_post}'.encode('utf-8')).hexdigest()[:12]}"
            ep = EpisodeState(
                episode_id=ep_id,
                env=self.env_tag,
                subaccount_id=self.subaccount_id,
                dossier_id=p5c_post.dossier_id,
                hand_id=p5c_post.hand_id,
                p5_episode_id=p5c_post.episode_id,
                side=p5c_post.side,
                short_instrument=p5c_post.short_instrument,
                long_instrument=p5c_post.long_instrument,
                short_strike_usd=p5c_post.short_strike_usd,
                long_strike_usd=p5c_post.long_strike_usd,
                expiry_ms=p5c_post.expiry_ms,
                contract_hash=chash,
                phase=LifecyclePhase.ENTRY,
                created_at_ms=t_post,
                decision_id=p5c_post.decision_id,
                decision_sha256=p5c_post.decision_sha256,
                auth_epoch=auth_post.auth_epoch,
                target_qty_btc=qty,
                min_net_credit_per_btc=self.config.min_net_credit_per_btc,
                max_zero_rec_ep_outlay_btc=ceil_1e8(qty * self.config.max_zero_rec_ep_unit_btc),
                effective_budget_at_entry_btc=auth_post.budget_cap_btc if auth_post.budget_cap_btc is not None else ZERO,
                margin_model_at_entry=facts.margin_model,
                entry_spot_usd=facts.spot_usd if facts.spot_usd > ZERO else None,
                decided_at_ms=p5c_post.decided_at_ms,
                link_recorded_at_ms=p5c_post.link_recorded_at_ms,
                c_decision_ref_btc=p5c_post.c_decision_ref_btc,
                m1_invalidation=p5c_post.m1_invalidation or None,
                m1_check_interval_ms=p5c_post.m1_check_interval_ms,
            )
            if not self._writes_currently_allowed(from_control=from_control):
                return None, facts
            self.store.create_episode(ep)
            self._clear_hand_reject(ep.hand_id)
            self._last_reject_reason = None
            self._emit_critical_evidence(
                "ADMIT_OK",
                now_ms=t_post,
                episode_id=ep.episode_id,
                hand_id=ep.hand_id,
                dossier_id=ep.dossier_id,
                facts=facts,
                detail={
                    "side": ep.side,
                    "short_instrument": ep.short_instrument,
                    "long_instrument": ep.long_instrument,
                    "target_qty_btc": dec_str(ep.target_qty_btc),
                    "entry_spot_usd": dec_str(ep.entry_spot_usd) if ep.entry_spot_usd is not None else None,
                    "c_decision_ref_btc": dec_str(ep.c_decision_ref_btc) if ep.c_decision_ref_btc is not None else None,
                    "candidate_min_cash_btc": dec_str(self._last_evaluated_min_cash_btc) if self._last_evaluated_min_cash_btc is not None else None,
                    "margin_model": ep.margin_model_at_entry,
                    "decided_at_ms": ep.decided_at_ms,
                    "link_recorded_at_ms": ep.link_recorded_at_ms,
                },
            )
            return ep, facts

        if newest_reject_reason is not None:
            self._last_reject_reason = newest_reject_reason
        elif not evaluated_current_candidate:
            self._last_reject_reason = None
        return None, last_fetched_facts

    def run_tick(self, *, now_ms: int | None = None, max_followups: int = 3) -> dict[str, Any]:
        if self._pending_control_ops > 0 or self._control_interrupt.is_set():
            t_bail = int(now_ms if now_ms is not None else time.time() * 1000)
            with self._lock:
                writes_off, writes_off_reason = self.store.writes_disabled()
                return self._emit_status(
                    self.store.get_active_episode() or self.store.get_latest_episode(),
                    self._last_facts,
                    writes_off=writes_off,
                    writes_off_reason=writes_off_reason,
                    now_ms=t_bail,
                )
        with self._lock:
            return self._run_tick_locked(now_ms=now_ms, max_followups=max_followups, from_control=False)

    def _need_tx_logs(
        self,
        ep: EpisodeState,
        cmds_pre: Sequence[ExecCommand],
        events_pre: Sequence[Mapping[str, Any]],
        t_now: int,
    ) -> bool:
        user_trade_ids: set[str] = set()
        tx_trade_ids: set[str] = set()
        trade_filled = ZERO
        for ev in events_pre:
            raw = ev.get("raw") or {}
            ev_type = ev.get("event_type")
            if ev_type == "USER_TRADE":
                tid = raw.get("trade_id")
                if tid:
                    user_trade_ids.add(str(tid))
                if "amount" in raw:
                    trade_filled += D(raw["amount"])
            elif ev_type == "TX_LOG":
                if str(raw.get("type") or "").lower() == "trade" and raw.get("trade_id"):
                    tx_trade_ids.add(str(raw["trade_id"]))
        if user_trade_ids - tx_trade_ids:
            return True
        if any(
            c.is_blocking_unknown and not (c.status == CommandStatus.CANCEL_UNKNOWN and c.venue_order_id)
            for c in cmds_pre
        ):
            return True
        cmd_filled = sum((c.filled_amount for c in cmds_pre), ZERO)
        if cmd_filled > trade_filled:
            return True
        est_srv_ms = self._estimated_server_ms(self._last_facts, t_now) if self._last_facts is not None else t_now
        if max(t_now, est_srv_ms) >= (ep.expiry_ms - 60_000):
            return True
        if ep.phase == LifecyclePhase.INVENTORY_CLEARED:
            return True
        if (cmds_pre or events_pre) and ep.episode_id not in self._tx_log_synced_episodes:
            return True
        return False

    def _run_tick_locked(
        self,
        *,
        now_ms: int | None = None,
        max_followups: int = 3,
        from_control: bool = False,
    ) -> dict[str, Any]:
        tick_start_mono = time.monotonic()
        synthetic_clock = now_ms is not None
        t_now = int(now_ms if synthetic_clock else time.time() * 1000)
        if not from_control and (self._pending_control_ops > 0 or self._control_interrupt.is_set()):
            writes_off, writes_off_reason = self.store.writes_disabled()
            self._last_tick_duration_ms = int((time.monotonic() - tick_start_mono) * 1000)
            return self._emit_status(
                self.store.get_active_episode() or self.store.get_latest_episode(),
                self._last_facts,
                writes_off=writes_off,
                writes_off_reason=writes_off_reason,
                now_ms=t_now,
            )

        active = self.store.get_active_episode()
        if active is None:
            c_map, aux_map = self._scan_dossiers(now_ms=t_now)
            self._last_idle_fast_scan_ms = t_now
        else:
            c_map, aux_map = {}, {}
        writes_off, writes_off_reason = self.store.writes_disabled()
        self._ensure_dcod_disabled(t_now)

        if self._rate_limited_until_ms is not None and t_now < self._rate_limited_until_ms:
            self._last_tick_duration_ms = int((time.monotonic() - tick_start_mono) * 1000)
            return self._emit_status(
                active or self.store.get_latest_episode(),
                self._last_facts,
                c_map,
                aux_map,
                writes_off=writes_off,
                writes_off_reason=writes_off_reason,
                now_ms=t_now,
            )

        prefetched_facts: ExchangeFacts | None = None
        if active is None:
            admitted_ep, admitted_facts = self._try_admit_p5_candidate(
                c_map,
                t_now,
                from_control=from_control,
                synthetic_clock=synthetic_clock,
            )
            if admitted_ep is not None:
                active = admitted_ep
                prefetched_facts = admitted_facts
            else:
                # Spec 5.2 (Fixing D-9): IDLE polls account/positions ONLY — NEVER polls expired option books!
                self._last_step_notes = []
                self._last_entry_wait_diag = None
                due_post_settle = self._pending_post_settle_tx_episodes(t_now)
                need_post_settle_tx = bool(due_post_settle)
                min_post_start_ms = min((ep_p.created_at_ms for ep_p in due_post_settle), default=None)
                facts = (
                    admitted_facts
                    if admitted_facts is not None and not need_post_settle_tx
                    else self._fetch_facts_safe(
                        "",
                        "",
                        t_now=t_now,
                        need_tx_logs=need_post_settle_tx,
                        allow_account_only=True,
                        use_cache=False,
                        episode_start_ms=min_post_start_ms,
                    )
                )
                t_now = self._refresh_now_ms(t_now, synthetic_clock=synthetic_clock, facts=facts)
                if need_post_settle_tx and facts is not None and facts.api_error is None:
                    self._record_post_settle_tx_reconciled(due_post_settle, facts, t_now)
                self._last_venue_poll_ms = t_now
                self._last_tick_duration_ms = int((time.monotonic() - tick_start_mono) * 1000)
                return self._emit_status(
                    self.store.get_latest_episode(),
                    facts,
                    c_map,
                    aux_map,
                    writes_off=writes_off,
                    writes_off_reason=writes_off_reason,
                    now_ms=t_now,
                )

        for pass_idx in range(max_followups + 1):
            if (not from_control) and (self._pending_control_ops > 0 or self._control_interrupt.is_set()):
                break
            if from_control and self._pending_control_ops > 0:
                break
            if not synthetic_clock and pass_idx > 0:
                t_now = int(time.time() * 1000)
            ep = self.store.get_active_episode()
            if ep is None:
                break
            cmds_pre = self.store.get_commands(ep.episode_id)
            events_pre = self.store.get_venue_events(ep.episode_id)
            need_tx = self._need_tx_logs(ep, cmds_pre, events_pre, t_now)
            due_post_settle = self._pending_post_settle_tx_episodes(t_now) if pass_idx == 0 else []

            if pass_idx == 0 and prefetched_facts is not None:
                facts = prefetched_facts
                prefetched_facts = None
                effective_need_tx = False
            else:
                effective_need_tx = need_tx
                steady_book_max_age = (
                    15_000
                    if (
                        ep.phase in {LifecyclePhase.TP_MANAGED, LifecyclePhase.SHORT_LIABILITY_CLEARED}
                        and not ep.exit_latched
                        and not any(c.is_blocking_unknown for c in cmds_pre)
                    )
                    else (0 if ep.phase == LifecyclePhase.ENTRY else (1_200 if pass_idx > 0 else 0))
                )
                facts = self._fetch_facts_safe(
                    ep.short_instrument,
                    ep.long_instrument,
                    t_now=t_now,
                    need_tx_logs=effective_need_tx,
                    use_cache=False,
                    episode_start_ms=ep.created_at_ms,
                    book_max_age_ms=steady_book_max_age,
                )
            if facts is None:
                break
            t_now = self._refresh_now_ms(t_now, synthetic_clock=synthetic_clock, facts=facts)
            self._last_venue_poll_ms = t_now

            if facts.api_error is None:
                self.store.ingest_facts_events(ep, facts, now_ms=t_now)
            if pass_idx == 0 and due_post_settle:
                post_min_start = min(ep_p.created_at_ms for ep_p in due_post_settle)
                post_facts = self._fetch_facts_safe(
                    "",
                    "",
                    t_now=t_now,
                    need_tx_logs=True,
                    allow_account_only=True,
                    use_cache=False,
                    episode_start_ms=post_min_start,
                )
                if post_facts is not None and post_facts.api_error is None:
                    self._record_post_settle_tx_reconciled(due_post_settle, post_facts, t_now)
            if facts.api_error is None:
                if effective_need_tx and facts.tx_logs_complete:
                    self._tx_log_synced_episodes.add(ep.episode_id)
                cmds_mid = self.store.get_commands(ep.episode_id)
                facts = self._probe_missing_commands(ep, cmds_mid, facts, t_now)
                self._last_facts = facts
                t_now = self._refresh_now_ms(t_now, synthetic_clock=synthetic_clock, facts=facts)

            cmds = self.store.get_commands(ep.episode_id)
            events = self.store.get_venue_events(ep.episode_id)
            foreign_uids, foreign_oids = self.store.get_foreign_attribution_ids(ep.episode_id)
            auth_cur = self.store.get_capital_auth()
            b_eff = None
            prev_unck = self._get_m1_uncheckable_state(ep.episode_id) or {}
            prev_m1_sig = (
                ep.m1_last_checked_at_ms,
                ep.m1_triggered_at_ms,
                bool(prev_unck.get("persistent")),
                prev_unck.get("gap_kind") or prev_unck.get("reason"),
                (self._get_m1_grid_log(ep.episode_id) or {}).get("stopped_reason"),
            )
            m1_obs_srv = self._estimated_server_ms(facts, t_now) if facts.api_error is None else t_now
            ep = self._run_in_process_m1_check(ep, t_now, obs_server_ms=m1_obs_srv)
            cur_unck = self._get_m1_uncheckable_state(ep.episode_id) or {}
            cur_m1_sig = (
                ep.m1_last_checked_at_ms,
                ep.m1_triggered_at_ms,
                bool(cur_unck.get("persistent")),
                cur_unck.get("gap_kind") or cur_unck.get("reason"),
                (self._get_m1_grid_log(ep.episode_id) or {}).get("stopped_reason"),
            )
            if cur_m1_sig != prev_m1_sig:
                self._emit_status(
                    ep,
                    self._last_facts,
                    c_map,
                    aux_map,
                    writes_off=writes_off,
                    writes_off_reason=writes_off_reason,
                    now_ms=t_now,
                )
            # Re-read the active hand's P5 facts AFTER venue/probe queries so concurrent revokes or read failures take effect immediately!
            p5c = read_hand_p5_state(
                self.dossier_root,
                dossier_id=ep.dossier_id,
                hand_id=ep.hand_id,
                p5_episode_id=ep.p5_episode_id,
                active_episode=ep,
            )

            apply_fixed_step = not is_designated_mainnet_spm_single_episode_scope(
                mode=self.mode,
                subaccount_id=self.subaccount_id,
                allow_main_account=self.allow_main_account,
                facts=facts,
                target_qty_btc=ep.target_qty_btc,
                max_qty_btc=auth_cur.max_qty_btc,
                config=self.config,
            )
            res = evaluate_step(
                ep,
                auth_cur,
                cmds,
                events,
                facts,
                t_now,
                self.config,
                effective_budget_btc=b_eff,
                p5_contract=p5c,
                writes_disabled=not self.writes_permitted_by_mode(),
                require_p5_facts=True,
                dcod_confirmed=self._dcod_confirmed,
                apply_fixed_candidate_min_cash=apply_fixed_step,
                foreign_event_uids=foreign_uids,
                foreign_order_ids=foreign_oids,
            )
            self._last_step_notes = list(res.notes)
            self._last_entry_wait_diag = dict(res.entry_wait_diag) if res.entry_wait_diag else None
            if ep.phase == LifecyclePhase.ENTRY and res.entry_wait_diag:
                d_ep = self._entry_diag_by_ep.setdefault(
                    ep.episode_id,
                    {"wait_counts": {}, "first_wait_at_ms": t_now, "last_wait_at_ms": t_now, "last_wait": None, "last_wait_by_reason": {}},
                )
                r_code = str(res.entry_wait_diag.get("reason") or "")
                if r_code:
                    d_ep["wait_counts"][r_code] = d_ep["wait_counts"].get(r_code, 0) + 1
                    d_ep.setdefault("last_wait_by_reason", {})[r_code] = dict(res.entry_wait_diag)
                d_ep["last_wait_at_ms"] = t_now
                d_ep["last_wait"] = dict(res.entry_wait_diag)
            cmds_by_id = {c.cmd_id: c for c in cmds}
            for cid, (nst, nf, noid) in res.command_resolutions.items():
                prev_c = cmds_by_id.get(cid)
                self.store.update_command_state(cid, status=nst, filled_amount=nf, venue_order_id=noid, now_ms=t_now)
                if prev_c is not None and (prev_c.status != nst or prev_c.filled_amount != nf):
                    self._emit_critical_evidence(
                        "CMD_RESOLUTION",
                        now_ms=t_now,
                        episode_id=ep.episode_id,
                        hand_id=ep.hand_id,
                        dossier_id=ep.dossier_id,
                        facts=facts,
                        detail={
                            "cmd_id": cid,
                            "purpose": prev_c.purpose,
                            "label": prev_c.label,
                            "instrument_name": prev_c.instrument_name,
                            "prev_status": prev_c.status.value,
                            "new_status": nst.value,
                            "prev_filled_amount": dec_str(prev_c.filled_amount),
                            "new_filled_amount": dec_str(nf),
                            "venue_order_id": noid or prev_c.venue_order_id,
                        },
                    )
            self.store.apply_episode_patch(ep.episode_id, res.episode_patch, now_ms=t_now)
            patch = res.episode_patch
            if patch.phase == LifecyclePhase.TP_MANAGED and ep.phase != LifecyclePhase.TP_MANAGED:
                ep_tp = self.store.get_episode(ep.episode_id) or ep
                self._emit_status(
                    ep_tp,
                    self._last_facts,
                    c_map,
                    aux_map,
                    writes_off=writes_off,
                    writes_off_reason=writes_off_reason,
                    now_ms=t_now,
                )
            milestone_changes: dict[str, Any] = {}
            if patch.exit_latched and not ep.exit_latched:
                milestone_changes["exit_latched"] = patch.exit_latch_reason or "EXIT_LATCHED"
            if patch.entry_halted and not ep.entry_halted:
                milestone_changes["entry_halted"] = patch.entry_halt_reason or "ENTRY_HALTED"
            if patch.entry_closed and not ep.entry_closed:
                milestone_changes["entry_closed"] = patch.entry_closure_reason or "ENTRY_CLOSED"
            if patch.rx_cash_wall_10009 != ep.rx_cash_wall_10009:
                milestone_changes["rx_cash_wall_10009"] = bool(patch.rx_cash_wall_10009)
            if patch.short_liability_cleared and not ep.short_liability_cleared:
                milestone_changes["short_liability_cleared"] = True
            if patch.cashflow_settled and not ep.cashflow_settled:
                milestone_changes["cashflow_settled"] = patch.terminal_outcome or "SETTLED"
            if milestone_changes:
                detail_ms: dict[str, Any] = {
                    "changes": milestone_changes,
                    "phase_before": ep.phase.value,
                    "phase_after": patch.phase.value if patch.phase is not None else ep.phase.value,
                    "exit_latch_reason": patch.exit_latch_reason,
                    "entry_halt_reason": patch.entry_halt_reason,
                    "entry_closure_reason": patch.entry_closure_reason,
                    "terminal_outcome": patch.terminal_outcome,
                    "alerts": list(patch.alerts),
                    "step_notes": list(res.notes),
                }
                if patch.entry_closed or patch.cashflow_settled:
                    d_mem = self._entry_diag_by_ep.get(ep.episode_id)
                    if d_mem:
                        wc = d_mem["wait_counts"]
                        dom = max(wc.items(), key=lambda kv: (kv[1], kv[0]))[0] if wc else None
                        lw_by_r = d_mem.get("last_wait_by_reason") or {}
                        lw = (lw_by_r.get(dom) if dom else None) or d_mem.get("last_wait") or {}
                        ep_after_diag = self.store.get_episode(ep.episode_id) or ep
                        cmds_after_diag = self.store.get_commands(ep.episode_id)
                        entry_diag_final = {
                            **{k: v for k, v in lw.items() if k != "reason"},
                            "dominant_reason": dom or lw.get("reason"),
                            "wait_counts": dict(wc),
                            "first_wait_at_ms": d_mem.get("first_wait_at_ms"),
                            "last_wait_at_ms": d_mem.get("last_wait_at_ms"),
                            "terminal_reason": patch.entry_closure_reason or patch.terminal_outcome,
                            "entry_attempts": int(ep_after_diag.entry_attempts),
                            "orders_submitted": len(cmds_after_diag),
                            "has_real_order": bool(len(cmds_after_diag) > 0 or int(ep_after_diag.entry_attempts) > 0),
                            "source": "live_tracker",
                        }
                        detail_ms["entry_diag"] = entry_diag_final
                        self._settled_entry_diag_cache[ep.episode_id] = dict(entry_diag_final)
                if patch.cashflow_settled:
                    try:
                        detail_ms["settled_ledger"] = self.store.rebuild_episode_ledger(ep.episode_id)
                    except Exception:
                        pass
                self._emit_critical_evidence(
                    "EPISODE_MILESTONE",
                    now_ms=t_now,
                    episode_id=ep.episode_id,
                    hand_id=ep.hand_id,
                    dossier_id=ep.dossier_id,
                    facts=facts,
                    detail=detail_ms,
                )
            if (
                res.episode_patch.short_liability_cleared
                and res.episode_patch.entry_closed
                and not res.episode_patch.cashflow_settled
            ):
                self._m1_uncheckable_state.pop(ep.episode_id, None)
                self.store.clear_m1_uncheckable_state(ep.episode_id)
                ep_slc = self.store.get_episode(ep.episode_id) or ep
                self._export_m1_history_snapshot(ep_slc, now_ms=t_now, stopped_reason="short_liability_cleared")
            if res.episode_patch.cashflow_settled:
                self._tx_log_synced_episodes.discard(ep.episode_id)
                ep_set = self.store.get_episode(ep.episode_id) or ep
                self._clear_ep_m1_runtime(
                    ep.episode_id,
                    clear_persisted=True,
                    ep=ep_set,
                    now_ms=t_now,
                    stopped_reason="cashflow_settled",
                )
                self._entry_diag_by_ep.pop(ep.episode_id, None)
                self._last_entry_wait_diag = None
                self._post_settle_tx_checked_ms[ep.episode_id] = t_now
                self.store.mark_post_settle_tx_reconciled(ep.episode_id, t_now)

            did_op = self._execute_actions(
                ep.episode_id,
                res.actions,
                facts,
                t_now,
                from_control=from_control,
                synthetic_clock=synthetic_clock,
            )
            if not did_op:
                ep_after_op = self.store.get_episode(ep.episode_id)
                if (
                    facts.api_error is None
                    and not effective_need_tx
                    and not facts.tx_logs_complete
                    and ep_after_op is not None
                    and ep_after_op.phase == LifecyclePhase.INVENTORY_CLEARED
                    and not ep_after_op.cashflow_settled
                ):
                    did_op = True
                else:
                    break
            if synthetic_clock:
                t_now += 1
        else:
            ep_last = self.store.get_active_episode()
            if (
                ep_last is not None
                and self._pending_control_ops == 0
                and (from_control or not self._control_interrupt.is_set())
            ):
                if not synthetic_clock:
                    t_now = int(time.time() * 1000)
                cmds_last = self.store.get_commands(ep_last.episode_id)
                events_last = self.store.get_venue_events(ep_last.episode_id)
                need_tx_last = self._need_tx_logs(ep_last, cmds_last, events_last, t_now)
                final_facts = self._fetch_facts_safe(
                    ep_last.short_instrument,
                    ep_last.long_instrument,
                    t_now=t_now,
                    need_tx_logs=need_tx_last,
                    use_cache=False,
                    episode_start_ms=ep_last.created_at_ms,
                )
                if final_facts is not None and final_facts.api_error is None:
                    t_now = self._refresh_now_ms(t_now, synthetic_clock=synthetic_clock, facts=final_facts)
                    self.store.ingest_facts_events(ep_last, final_facts, now_ms=t_now)
                    if need_tx_last and final_facts.tx_logs_complete:
                        self._tx_log_synced_episodes.add(ep_last.episode_id)

        writes_off, writes_off_reason = self.store.writes_disabled()
        ep_show = self.store.get_active_episode() or self.store.get_latest_episode()
        if ep_show is None or ep_show.cashflow_settled:
            self._last_step_notes = []
            self._last_entry_wait_diag = None
        self._last_tick_duration_ms = int((time.monotonic() - tick_start_mono) * 1000)
        return self._emit_status(
            ep_show,
            self._last_facts,
            c_map,
            aux_map,
            writes_off=writes_off,
            writes_off_reason=writes_off_reason,
            now_ms=t_now,
        )

    def _fetch_facts_safe(
        self,
        short_inst: str | None,
        long_inst: str | None,
        *,
        t_now: int,
        need_tx_logs: bool = True,
        allow_account_only: bool = False,
        use_cache: bool = True,
        episode_start_ms: int | None = None,
        book_max_age_ms: int = 0,
    ) -> ExchangeFacts | None:
        try:
            if (short_inst and long_inst) or allow_account_only:
                if isinstance(self.adapter, DeribitRestAdapter):
                    facts = self.adapter.fetch_facts(
                        short_inst or "",
                        long_inst or "",
                        need_tx_logs=need_tx_logs,
                        episode_start_ms=episode_start_ms,
                        book_max_age_ms=book_max_age_ms,
                    )
                else:
                    facts = self.adapter.fetch_facts(
                        short_inst or "",
                        long_inst or "",
                        need_tx_logs=need_tx_logs,
                    )
                self._last_facts = facts
                self._last_error = facts.api_error
                if facts.api_error is None:
                    self._backoff_step = 0
                    self._rate_limited_until_ms = None
                elif facts.rate_limited_until_ms is not None:
                    self._rate_limited_until_ms = max(self._rate_limited_until_ms or 0, int(facts.rate_limited_until_ms))
                return facts
            return self._last_facts if use_cache else None
        except VenueTransportError as exc:
            if exc.code == "control_interrupted":
                return self._last_facts if use_cache else None
            self._last_error = f"{exc.code}:{exc.message}"
            if exc.code in {"429", "10028"}:
                self._rate_limited_until_ms = t_now + self._next_backoff_ms(exc.retry_after_ms)
            return self._last_facts if use_cache else None
        except Exception as exc:
            self._last_error = str(exc)
            return self._last_facts if use_cache else None

    def _emit_status(
        self,
        ep: EpisodeState | None,
        facts: ExchangeFacts | None,
        contracts_map: Mapping[str, P5DecisionContract] | None = None,
        aux_map: Mapping[str, dict[str, Any]] | None = None,
        *,
        writes_off: bool,
        writes_off_reason: str | None,
        now_ms: int,
    ) -> dict[str, Any]:
        facts_asof = facts.asof_ms if facts else 0
        facts_age = max(0, now_ms - facts_asof) if facts_asof > 0 else None

        auth, pnl_settled, b_eff = self.store.get_effective_budget_state()
        writes_en = self.writes_permitted_by_mode()

        active_block = None
        manual_takeover = False
        prot_pos_status = ZERO
        active_ep = ep if (ep is not None and not ep.cashflow_settled) else None
        cmds_for_poll: list[ExecCommand] = self.store.get_commands(active_ep.episode_id) if active_ep is not None else []
        rec_poll_ms = self.recommended_poll_ms(active_ep, cmds_for_poll)
        # OPS-B5: align advertised staleness bound with active cadence (15s active vs 45s at 30s idle cadence).
        stale_after = (
            self.config.status_warn_age_ms
            if active_ep is not None
            else max(self.config.status_warn_age_ms, rec_poll_ms + self.config.status_warn_age_ms)
        )
        venue_ok = (
            facts is not None
            and facts.api_error is None
            and (facts_age is None or facts_age <= max(self.config.status_stale_age_ms, stale_after))
        )

        if active_ep is not None:
            cmds = cmds_for_poll
            all_cmds_json = _serialize_commands(cmds)
            open_or_unk = [x for x, c in zip(all_cmds_json, cmds) if c.is_open_or_unknown]

            short_pos = (
                sum((p.size for p in facts.positions if p.instrument_name == ep.short_instrument), ZERO)
                if facts
                else ZERO
            )
            prot_pos = (
                sum((p.size for p in facts.positions if p.instrument_name == ep.long_instrument), ZERO)
                if facts
                else ZERO
            )
            prot_pos_status = prot_pos
            pending_lx = sum((c.reserved_remaining for c in cmds if c.purpose == "LX" and c.is_open_or_unknown), ZERO)
            pending_es = sum((c.reserved_remaining for c in cmds if c.purpose == "ES" and c.is_open_or_unknown), ZERO)
            avail_prot = max(ZERO, prot_pos - pending_lx)
            res_short = max(ZERO, -short_pos) + pending_es

            tp_cmd = next((c for c in reversed(cmds) if c.purpose == "TP"), None)
            active_tp = tp_cmd if (tp_cmd and tp_cmd.is_open_or_unknown) else None
            lx_cmd = next((c for c in reversed(cmds) if c.purpose == "LX"), None)
            shadow_sx = ((aux_map or {}).get(ep.hand_id) or {}).get("shadow_exit_snapshot")
            if shadow_sx is None:
                shadow_sx = _read_shadow_exit_snapshot(self.dossier_root, ep.dossier_id, ep.hand_id)
            ledger = self.store.rebuild_episode_ledger(ep.episode_id, facts=facts, shadow_counterfactual=shadow_sx)
            if writes_off and (open_or_unk or short_pos != ZERO or prot_pos != ZERO):
                manual_takeover = True

            res_status = "NONE"
            if ep.cashflow_settled:
                res_status = "SETTLED"
            elif lx_cmd and lx_cmd.is_open_or_unknown:
                res_status = "LX_ACTIVE"
            elif prot_pos > ZERO and ep.short_liability_cleared:
                res_status = "RESIDUAL_HOLD"

            tp_spent = D(ledger["accounting"]["tp_spend_ex_fee_btc"]) + D(ledger["accounting"]["tp_fees_btc"])
            rx_stage: int | None = None
            if ep.exit_latched and ep.exit_started_at_ms is not None:
                dt_rx = max(0, now_ms - ep.exit_started_at_ms)
                rx_stage = (
                    2
                    if (
                        ep.operator_exit_all
                        or (dt_rx >= self.config.rx_stage1_window_ms and ep.rx_quote_samples >= self.config.rx_stage1_min_samples)
                    )
                    else 1
                )

            p5c_show = (contracts_map or {}).get(ep.hand_id)
            if p5c_show is None and self.dossier_root is not None:
                p5c_show = read_hand_p5_state(
                    self.dossier_root,
                    dossier_id=ep.dossier_id,
                    hand_id=ep.hand_id,
                    p5_episode_id=ep.p5_episode_id,
                    active_episode=ep,
                )
            p5_status_block = {
                "facts_readable": p5c_show.facts_readable if p5c_show is not None else None,
                "read_error": p5c_show.read_error if p5c_show is not None else None,
                "revoked": p5c_show.revoked if p5c_show is not None else False,
                "revoke_shadow_action": p5c_show.revoke_shadow_action if p5c_show is not None else None,
                "revoke_evidence_verified": p5c_show.revoke_evidence_verified if p5c_show is not None else False,
                "hold_review_llm_unavailable": (
                    p5c_show.hold_review_llm_unavailable
                    if p5c_show is not None
                    else ("HOLD_REVIEW_LLM_UNAVAILABLE" in ep.alerts)
                ),
                "hold_review_evidence_unavailable": (
                    p5c_show.hold_review_evidence_unavailable
                    if p5c_show is not None
                    else ("HOLD_REVIEW_EVIDENCE_UNAVAILABLE" in ep.alerts)
                ),
                "last_review_kind": p5c_show.last_p5_review_kind if p5c_show is not None else None,
                "last_review_at_ms": p5c_show.last_p5_review_at_ms if p5c_show is not None else None,
                "last_fail_stage": p5c_show.last_p5_fail_stage if p5c_show is not None else None,
            }
            active_block = {
                "episode_id": ep.episode_id,
                "hand_id": ep.hand_id,
                "dossier_id": ep.dossier_id,
                "p5_episode_id": ep.p5_episode_id,
                "mode": self.mode,
                "env": ep.env,
                "side": ep.side,
                "short_instrument": ep.short_instrument,
                "long_instrument": ep.long_instrument,
                "short_strike_usd": dec_str(ep.short_strike_usd),
                "long_strike_usd": dec_str(ep.long_strike_usd),
                "expiry_ms": ep.expiry_ms,
                "created_at_ms": ep.created_at_ms,
                "decided_at_ms": ep.decided_at_ms,
                "link_recorded_at_ms": ep.link_recorded_at_ms,
                "auth_epoch": ep.auth_epoch,
                "target_qty_btc": dec_str(ep.target_qty_btc),
                "margin_model_at_entry": ep.margin_model_at_entry,
                "entry_spot_usd": dec_str(ep.entry_spot_usd),
                "phase": ep.phase.value,
                "terminal_outcome": ep.terminal_outcome,
                "short_liability_cleared": ep.short_liability_cleared,
                "inventory_cleared": ep.inventory_cleared,
                "cashflow_settled": ep.cashflow_settled,
                "entry_started_at_ms": ep.entry_started_at_ms,
                "entry_halted": ep.entry_halted,
                "entry_halt_reason": ep.entry_halt_reason,
                "entry_closed": ep.entry_closed,
                "entry_closed_at_ms": ep.entry_closed_at_ms,
                "entry_closure_reason": ep.entry_closure_reason,
                "exit_latched": ep.exit_latched,
                "exit_latch_reason": ep.exit_latch_reason,
                "exit_started_at_ms": ep.exit_started_at_ms,
                "short_pos_btc": dec_str(short_pos),
                "prot_pos_btc": dec_str(prot_pos),
                "available_prot_btc": dec_str(avail_prot),
                "reserved_short_btc": dec_str(res_short),
                "matched_qty_btc": dec_str(ep.matched_qty_btc),
                "matched_net_credit_btc": dec_str(ep.matched_net_credit_btc),
                "unmatched_prot_qty_btc": dec_str(ep.unmatched_prot_qty_btc),
                "unmatched_prot_cost_btc": dec_str(ep.unmatched_prot_cost_btc),
                "tp": {
                    "substate": ep.tp_substate,
                    "budget_total_btc": dec_str(ep.tp_budget_total_btc),
                    "spent_btc": dec_str(tp_spent),
                    "cap_init_btc": dec_str(ep.tp_cap_init_btc),
                    "target_capture_ratio": dec_str(ep.tp_target_capture_ratio),
                    "active_limit_price_btc": dec_str(active_tp.limit_price) if active_tp else None,
                    "active_remaining_btc": dec_str(active_tp.reserved_remaining) if active_tp else "0",
                    "order_status": tp_cmd.status.value if tp_cmd else None,
                },
                "revoke": {
                    "exit_latched": ep.exit_latched,
                    "exit_latch_reason": ep.exit_latch_reason,
                    "exit_started_at_ms": ep.exit_started_at_ms,
                    "operator_exit_all": ep.operator_exit_all,
                    "rx_attempts": ep.rx_attempts,
                    "rx_quote_samples": ep.rx_quote_samples,
                    "rx_stage": rx_stage,
                    "cash_wall_10009": ep.rx_cash_wall_10009,
                },
                "residual": {
                    "status": res_status,
                    "unmatched_prot_qty_btc": dec_str(ep.unmatched_prot_qty_btc),
                    "unmatched_prot_cost_btc": dec_str(ep.unmatched_prot_cost_btc),
                    "recovery_btc": ledger["accounting"]["unmatched_prot_recovery_btc"],
                },
                "commands": all_cmds_json,
                "open_or_unknown_commands": open_or_unk,
                "observations": ledger["observations"],
                "ep_filled_btc": ledger["entry"]["ep_filled_btc"],
                "es_filled_btc": ledger["entry"]["es_filled_btc"],
                "has_real_fill": bool(
                    D(ledger["entry"]["ep_filled_btc"]) > ZERO or D(ledger["entry"]["es_filled_btc"]) > ZERO
                ),
                "actual_exit_reason": derive_actual_exit_reason(ep, ledger),
                "step_notes": list(self._last_step_notes),
                "entry_diag": dict(self._last_entry_wait_diag) if (ep.phase == LifecyclePhase.ENTRY and self._last_entry_wait_diag) else None,
                "alerts": _merge_m1_alerts(
                    ep,
                    self._get_m1_uncheckable_state(ep.episode_id),
                    stopped_reason=(self._get_m1_grid_log(ep.episode_id) or {}).get("stopped_reason"),
                ),
                "m1_status": _build_m1_status_block(
                    ep,
                    self._get_m1_uncheckable_state(ep.episode_id),
                    spot_usd=facts.spot_usd if facts else None,
                    grid_log=self._get_m1_grid_log(ep.episode_id),
                    maturing_checkpoints=self._m1_maturing_checkpoints.get(ep.episode_id, ()),
                    awaiting_finalization=self._m1_awaiting_finalization.get(ep.episode_id, ()),
                    finalize_buffer_ms=self._m1_bar_finalize_ms,
                    carry_forward_grace_ms=self._m1_carry_forward_grace_ms,
                    history_file=(
                        f"m1_history/{ep.episode_id}.json"
                        if (ep.episode_id in self._m1_exported_history_files or (self.status_path.parent / "m1_history" / f"{ep.episode_id}.json").is_file())
                        else None
                    ),
                ),
                "p5_status": p5_status_block,
                "ledger": ledger,
                "shadow_counterfactual": shadow_sx,
            }

        if writes_off:
            health = "WRITE_DISABLED"
        elif self.mode == "SHADOW_ONLY" and active_block is None:
            health = "SHADOW_IDLE"
        elif self._last_error or self._dcod_error or (self._rate_limited_until_ms and now_ms < self._rate_limited_until_ms):
            health = "DEGRADED"
        elif facts is not None and facts_age is not None and facts_age > stale_after:
            health = "STALE"
        else:
            health = "OK" if (venue_ok or self.mode in {"SHADOW_ONLY", "DRY_RUN"}) else "DISCONNECTED"

        acct_block = None
        if facts is not None:
            mm_ratio = (
                dec_str((facts.equity_btc / facts.maintenance_margin_btc).quantize(Decimal("0.01")))
                if facts.maintenance_margin_btc > ZERO
                else None
            )
            eff_qty = (
                active_ep.target_qty_btc
                if active_ep is not None
                else min(auth.max_qty_btc, self.config.initial_qty_btc)
            )
            apply_fixed = not is_designated_mainnet_spm_single_episode_scope(
                mode=self.mode,
                subaccount_id=self.subaccount_id,
                allow_main_account=self.allow_main_account,
                facts=facts,
                target_qty_btc=eff_qty,
                max_qty_btc=auth.max_qty_btc,
                config=self.config,
            )
            if apply_fixed:
                cand_cash_val: Decimal | None = ceil_1e8(
                    self.config.initial_qty_btc
                    * (
                        self.config.candidate_min_cash_pm_per_btc
                        if facts.portfolio_margining_enabled
                        else self.config.candidate_min_cash_sm_per_btc
                    )
                )
            elif active_ep is not None and facts.spot_usd > ZERO:
                rem_prot = max(ZERO, active_ep.target_qty_btc - prot_pos_status)
                if rem_prot <= ZERO:
                    est_unpaid = ZERO
                elif facts.long_spec is not None:
                    ask_est = sweep_ask_price(facts.long_book, rem_prot) or ZERO
                    est_unpaid = (
                        conservative_split_buy_outlay_btc(ask_est, rem_prot, facts.long_spec)
                        if ask_est > ZERO
                        else ceil_1e8(rem_prot * self.config.max_zero_rec_ep_unit_btc)
                    )
                else:
                    est_unpaid = ceil_1e8(rem_prot * self.config.max_zero_rec_ep_unit_btc)
                _, _, cand_cash_val = compute_margin_and_cash_requirements(
                    side=active_ep.side,
                    short_strike_usd=active_ep.short_strike_usd,
                    long_strike_usd=active_ep.long_strike_usd,
                    spot_usd=facts.spot_usd,
                    qty_btc=active_ep.target_qty_btc,
                    unpaid_prot_cost_btc=est_unpaid,
                    short_mark_btc=short_mark_from_book(facts.short_book),
                    portfolio_margining_enabled=facts.portfolio_margining_enabled,
                    put_stress_spot_factor=self.config.put_stress_spot_factor,
                    candidate_min_cash_pm_per_btc=self.config.candidate_min_cash_pm_per_btc,
                    candidate_min_cash_sm_per_btc=self.config.candidate_min_cash_sm_per_btc,
                    apply_fixed_candidate_min_cash=False,
                )
            elif self._last_evaluated_min_cash_btc is not None:
                cand_cash_val = self._last_evaluated_min_cash_btc
            else:
                cand_cash_val = None
            acct_block = {
                "spot_usd": dec_str(facts.spot_usd),
                "balance_btc": dec_str(facts.balance_btc if facts.balance_btc is not None else facts.equity_btc),
                "equity_btc": dec_str(facts.equity_btc),
                "available_funds_btc": dec_str(facts.available_funds_btc),
                "initial_margin_btc": dec_str(facts.initial_margin_btc),
                "maintenance_margin_btc": dec_str(facts.maintenance_margin_btc),
                "margin_buffer_ratio": mm_ratio,
                "portfolio_margining_enabled": facts.portfolio_margining_enabled,
                "margin_model": facts.margin_model,
                "candidate_min_cash_btc": dec_str(cand_cash_val) if cand_cash_val is not None else None,
                "candidate_min_cash_fixed_floor_applied": apply_fixed,
            }

        settled_ver = self.store.settled_state_version()
        hist_sig = (settled_ver, self.mode)
        if self._cached_history_sig != hist_sig:
            settled_pairs = self.store.list_settled_episodes_with_updated_at(limit=200)
            built_history: list[dict[str, Any]] = []
            for ep_hist, upd_ms in settled_pairs:
                hist_ledger = self.store.rebuild_episode_ledger(ep_hist.episode_id)
                summary = self._settled_summary_for_episode(ep_hist, hist_ledger, updated_at_ms=upd_ms)
                built_history.append(summary)
            self._cached_history_episodes = built_history
            self._cached_history_sig = hist_sig
        history = [dict(item) for item in self._cached_history_episodes]
        reject_items = sorted(
            self._hand_rejects.items(),
            key=lambda kv: int((kv[1] or {}).get("updated_at_ms") or 0),
            reverse=True,
        )[:128]

        rpc_rtt = self.adapter.last_rpc_rtt_ms if isinstance(self.adapter, DeribitRestAdapter) else None
        effective_last_err = self._last_error or self._dcod_error or (
            "dcod_unconfirmed" if (self.writes_permitted_by_mode() and not self._dcod_confirmed) else None
        )
        payload = {
            "schema": STATUS_SCHEMA,
            "contract_version": BEHAVIOR_SPEC_VERSION,
            "cockpit_mode": "READ_ONLY",
            "mode": self.mode,
            "writes_enabled": writes_en,
            "writes_disabled_reason": writes_off_reason,
            "manual_takeover_required": manual_takeover,
            "lifecycle_view": active_block["phase"] if active_block is not None else "IDLE",
            "generated_at_ms": now_ms,
            "facts_asof_ms": facts_asof or None,
            "stale_after_ms": stale_after,
            "stale": False,
            "status_age_ms": 0,
            "facts_age_ms": facts_age,
            "health": health,
            "venue_connected": bool(
                facts is not None
                and facts.api_error is None
                and not effective_last_err
                and not (self._rate_limited_until_ms and now_ms < self._rate_limited_until_ms)
            ),
            "last_error": effective_last_err,
            "subaccount_id": self.subaccount_id,
            "slot_occupancy": {
                "active_count": 1 if active_block else 0,
                "max_active": self.config.max_active_episodes,
                "occupied": bool(active_block),
            },
            "capital_policy": {
                "entry_armed": auth.entry_armed,
                "entry_paused": (not auth.entry_armed) or (not writes_en),
                "auth_epoch": auth.auth_epoch,
                "budget_gate_enabled": False,
                "budget_cap_btc": None,
                "effective_budget_btc": None,
                "pnl_settled_btc": dec_str(pnl_settled),
                "grant_baseline_pnl_btc": dec_str(auth.grant_baseline_pnl_btc),
                "max_qty_btc": dec_str(auth.max_qty_btc),
                "configured_qty_btc": dec_str(self.config.initial_qty_btc),
                "max_entry_slice_btc": dec_str(self.config.max_entry_slice_btc),
                "max_active_episodes": self.config.max_active_episodes,
                "min_net_credit_per_btc": dec_str(self.config.min_net_credit_per_btc),
                "max_zero_rec_ep_unit_btc": dec_str(self.config.max_zero_rec_ep_unit_btc),
                "updated_at_ms": auth.updated_at_ms,
                "last_reject_reason": self._last_reject_reason,
            },
            "telemetry": {
                "recommended_poll_ms": rec_poll_ms,
                "last_tick_duration_ms": self._last_tick_duration_ms,
                "last_rpc_rtt_ms": rpc_rtt,
                "evidence": self._evidence.stats(),
            },
            "account": acct_block,
            "active_episode": active_block,
            "history_episodes": history,
            "hand_admission_rejects": {k: dict(v) for k, v in reject_items},
        }
        _atomic_write_json(self.status_path, payload, mode=0o644)
        self._emit_settled_ledger_if_needed(now_ms=now_ms)
        self._emit_hand_rejects_ledger_if_needed(now_ms=now_ms)
        return payload

    def _emit_hand_rejects_ledger_if_needed(self, *, now_ms: int) -> None:
        sig = (self._hand_rejects_ver, self.mode)
        rejects_path = self.status_path.parent / "hand_admission_rejects.json"
        if self._rejects_ledger_sig == sig and rejects_path.exists():
            return
        payload = {
            "schema": REJECTS_LEDGER_SCHEMA,
            "mode": self.mode,
            "generated_at_ms": now_ms,
            "count": len(self._hand_rejects),
            "rejects": {k: dict(v) for k, v in sorted(self._hand_rejects.items())},
        }
        _atomic_write_json(rejects_path, payload, mode=0o644)
        self._rejects_ledger_sig = sig

    def _settled_summary_for_episode(
        self,
        ep_hist: EpisodeState,
        hist_ledger: Mapping[str, Any],
        *,
        updated_at_ms: int,
        cmds: Sequence[ExecCommand] | None = None,
    ) -> dict[str, Any]:
        cmds_list = list(cmds) if cmds is not None else self.store.get_commands(ep_hist.episode_id)
        orders_sub = len(cmds_list)
        entry_blk = hist_ledger["entry"]
        is_zero_fill = ep_hist.terminal_outcome == "ABORTED_ZERO_FILL" or (
            D(entry_blk["ep_filled_btc"]) == ZERO and D(entry_blk["es_filled_btc"]) == ZERO
        )
        diag: dict[str, Any] | None = None
        if is_zero_fill:
            if ep_hist.episode_id in self._settled_entry_diag_cache:
                cached = self._settled_entry_diag_cache[ep_hist.episode_id]
                diag = dict(cached) if cached is not None else None
            else:
                try:
                    diag = load_entry_diag_from_evidence(
                        evidence_dir=self._evidence.evidence_dir,
                        episode_id=ep_hist.episode_id,
                        created_at_ms=ep_hist.created_at_ms,
                        closed_at_ms=ep_hist.entry_closed_at_ms or updated_at_ms,
                        side=ep_hist.side,
                        short_instrument=ep_hist.short_instrument,
                        long_instrument=ep_hist.long_instrument,
                        short_strike_usd=ep_hist.short_strike_usd,
                        long_strike_usd=ep_hist.long_strike_usd,
                        expiry_ms=ep_hist.expiry_ms,
                        target_qty_btc=ep_hist.target_qty_btc,
                        min_net_credit_per_btc=ep_hist.min_net_credit_per_btc,
                        max_zero_rec_ep_outlay_btc=ep_hist.max_zero_rec_ep_outlay_btc,
                        entry_closure_reason=ep_hist.entry_closure_reason,
                        terminal_outcome=ep_hist.terminal_outcome,
                        entry_attempts=ep_hist.entry_attempts,
                        orders_submitted=orders_sub,
                    )
                except Exception:
                    diag = None
                self._settled_entry_diag_cache[ep_hist.episode_id] = dict(diag) if diag is not None else None
        m1_hist_log = self.store.load_m1_grid_log(ep_hist.episode_id)
        m1_hist_stats = _compute_m1_grid_stats(m1_hist_log, ep=ep_hist)
        m1_hist_file = (
            f"m1_history/{ep_hist.episode_id}.json"
            if (self.status_path.parent / "m1_history" / f"{ep_hist.episode_id}.json").is_file()
            else None
        )
        m1_sum_doc = (
            {
                "invalidation": ep_hist.m1_invalidation,
                "check_interval_ms": ep_hist.m1_check_interval_ms,
                "entry_at_ms": ep_hist.m1_entry_at_ms,
                "last_checked_at_ms": ep_hist.m1_last_checked_at_ms,
                "triggered_at_ms": ep_hist.m1_triggered_at_ms,
                "grid_stats": m1_hist_stats,
                "had_historical_uncheckable": bool(m1_hist_stats["historical_uncheckable_count"] > 0),
                "history_file": m1_hist_file,
            }
            if (ep_hist.m1_entry_at_ms is not None or m1_hist_stats["due_total"] > 0 or m1_hist_file)
            else None
        )
        return _build_settled_summary(
            ep_hist,
            hist_ledger,
            mode=self.mode,
            updated_at_ms=updated_at_ms,
            orders_submitted=orders_sub,
            entry_diag=diag,
            m1_summary=m1_sum_doc,
        )

    def _emit_settled_ledger_if_needed(
        self,
        *,
        now_ms: int,
        settled_pairs: list[tuple[EpisodeState, int]] | None = None,
        ledgers_by_id: Mapping[str, dict[str, Any]] | None = None,
        summaries_by_id: Mapping[str, dict[str, Any]] | None = None,
    ) -> None:
        settled_ver = self.store.settled_state_version()
        sig = (settled_ver, self.mode)
        settled_path = self.status_path.parent / "settled_ledger.json"
        if self._settled_ledger_sig == sig and settled_path.exists():
            return
        if settled_pairs is None:
            settled_pairs = self.store.list_settled_episodes_with_updated_at(limit=None)
        episodes_out: list[dict[str, Any]] = []
        for ep_hist, upd_ms in settled_pairs:
            hist_ledger = (
                dict(ledgers_by_id[ep_hist.episode_id])
                if ledgers_by_id and ep_hist.episode_id in ledgers_by_id
                else self.store.rebuild_episode_ledger(ep_hist.episode_id)
            )
            hist_cmds = self.store.get_commands(ep_hist.episode_id)
            summary = (
                dict(summaries_by_id[ep_hist.episode_id])
                if summaries_by_id and ep_hist.episode_id in summaries_by_id
                else self._settled_summary_for_episode(
                    ep_hist, hist_ledger, updated_at_ms=upd_ms, cmds=hist_cmds,
                )
            )
            summary["ledger"] = hist_ledger
            summary["commands"] = _serialize_commands(hist_cmds)
            episodes_out.append(summary)
        settled_payload = {
            "schema": "astra_exec_settled_ledger@1.0.0",
            "mode": self.mode,
            "generated_at_ms": now_ms,
            "episodes": episodes_out,
        }
        _atomic_write_json(settled_path, settled_payload, mode=0o644)
        self._settled_ledger_sig = sig

    # ------------------------------------------------------------------
    # Backend Admin / Local Socket Control Operations (No Frontend Control Surface)
    # ------------------------------------------------------------------
    def handle_health_fresh(self, *, now_ms: int | None = None) -> dict[str, Any]:
        """Query fresh venue snapshot + command state directly (never SQLite-only)."""
        with self._lock:
            t_now = int(now_ms if now_ms is not None else time.time() * 1000)
            active = self.store.get_active_episode()
            short_i = active.short_instrument if active else ""
            long_i = active.long_instrument if active else ""

            unauth_shadow_idle = (
                isinstance(self.adapter, DeribitRestAdapter)
                and self.mode == "SHADOW_ONLY"
                and not self.adapter._has_private_auth()
            )
            if not (short_i and long_i) and unauth_shadow_idle:
                try:
                    srv = self.adapter.get_server_time_ms()
                    return {
                        "ok": True,
                        "mode": self.mode,
                        "server_time_ms": srv,
                        "facts_asof_ms": t_now,
                        "open_positions_count": 0,
                        "open_orders_count": 0,
                        "active_or_unknown_commands_count": 0,
                        "active_unsettled_episode": active.episode_id if active else None,
                        "safe_for_deploy": active is None,
                    }
                except Exception as exc:
                    return {
                        "ok": False,
                        "mode": self.mode,
                        "error": f"venue_unreachable:{exc}",
                        "safe_for_deploy": False,
                    }

            facts = self._fetch_facts_safe(
                short_i,
                long_i,
                t_now=t_now,
                need_tx_logs=False,
                allow_account_only=True,
                use_cache=False,
            )
            if facts is None or facts.api_error is not None or (t_now - facts.asof_ms) > self.config.status_stale_age_ms:
                return {
                    "ok": False,
                    "mode": self.mode,
                    "error": (facts.api_error if facts else None) or self._last_error or "facts_unavailable_or_stale",
                    "safe_for_deploy": False,
                }
            cmds = self.store.get_commands(active.episode_id) if active else []
            open_or_unk = [c for c in cmds if c.is_open_or_unknown]
            open_pos_cnt = sum(1 for p in facts.positions if p.size != ZERO)
            safe = (
                (open_pos_cnt == 0)
                and (len(open_or_unk) == 0)
                and (active is None or active.cashflow_settled)
                and (len(facts.open_orders) == 0)
            )
            writes_en = self.writes_permitted_by_mode()
            health_val = (
                "WRITE_DISABLED"
                if not writes_en
                else ("DEGRADED" if (self._last_error or self._dcod_error) else "OK")
            )
            open_or_unk_json = [
                {
                    "cmd_id": c.cmd_id,
                    "purpose": c.purpose,
                    "status": c.status.value,
                    "instrument_name": c.instrument_name,
                    "venue_order_id": c.venue_order_id,
                }
                for c in open_or_unk
            ]
            return {
                "ok": True,
                "mode": self.mode,
                "health": health_val,
                "writes_enabled": writes_en,
                "stale": False,
                "server_time_ms": facts.server_time_ms,
                "facts_asof_ms": facts.asof_ms,
                "open_positions_count": open_pos_cnt,
                "open_orders_count": len(facts.open_orders),
                "active_or_unknown_commands_count": len(open_or_unk),
                "open_or_unknown_commands": open_or_unk_json,
                "active_unsettled_episode": active.episode_id if active else None,
                "safe_for_deploy": safe,
            }

    def handle_capital_policy(
        self,
        body: Mapping[str, Any],
        *,
        now_ms: int | None = None,
        run_tick_after: bool = True,
    ) -> dict[str, Any]:
        """Configure continuous capital authorization (arm/pause, budget_cap_btc, max_qty_btc, reset_grant_baseline)."""
        want_armed_raw = body.get("entry_armed")
        if not isinstance(want_armed_raw, bool):
            raise ValueError("entry_armed_bool_required")
        disarm = not want_armed_raw
        self._enter_control_op(disarm_entry=disarm)
        left = False
        try:
            with self._lock:
                t_now = int(now_ms if now_ms is not None else time.time() * 1000)
                cur_auth = self.store.get_capital_auth()
                new_cap = D(body["budget_cap_btc"]) if body.get("budget_cap_btc") is not None else cur_auth.budget_cap_btc
                new_qty = D(body["max_qty_btc"]) if body.get("max_qty_btc") is not None else cur_auth.max_qty_btc
                reset_base = bool(body.get("reset_grant_baseline", False))
                operator = str(body.get("operator") or "admin_control")
                note = str(body.get("note") or "")

                if new_cap < ZERO:
                    raise ValueError("budget_cap_btc_must_be_non_negative")
                if new_qty <= ZERO:
                    raise ValueError("max_qty_btc_must_be_positive")

                risk_increasing = bool(
                    want_armed_raw
                    and (
                        not cur_auth.entry_armed
                        or new_qty > cur_auth.max_qty_btc
                        or reset_base
                    )
                )
                if want_armed_raw:
                    if not self.writes_permitted_by_mode() or self._pending_exit_all > 0 or self._pending_disarm_entry > 0:
                        disabled, reason = self.store.writes_disabled()
                        raise ValueError(f"writes_not_permitted:mode={self.mode}:disabled={disabled}:{reason or ''}")
                    if new_qty > self.config.initial_qty_btc or new_qty > self.config.max_authorized_qty_btc:
                        raise ValueError(
                            f"max_qty_exceeds_configured_qty:{dec_str(min(self.config.initial_qty_btc, self.config.max_authorized_qty_btc))}"
                        )

                if not disarm:
                    self._leave_control_op(disarm_entry=False)
                    left = True

                if risk_increasing:
                    facts = self._fetch_facts_safe(
                        "",
                        "",
                        t_now=t_now,
                        need_tx_logs=False,
                        allow_account_only=True,
                        use_cache=False,
                    )
                    if facts is None or facts.api_error is not None:
                        raise ValueError("venue_facts_unavailable_for_capital_authorization")
                    bal = facts.balance_btc if facts.balance_btc is not None else facts.equity_btc
                    if bal <= ZERO or (self.store.get_active_episode() is None and facts.available_funds_btc <= ZERO):
                        raise ValueError(
                            f"subaccount_funds_empty:avail={dec_str(facts.available_funds_btc)}:bal={dec_str(bal)}"
                        )
                    if not self.writes_permitted_by_mode() or self._pending_exit_all > 0 or self._pending_disarm_entry > 0:
                        disabled, reason = self.store.writes_disabled()
                        raise ValueError(f"writes_not_permitted:mode={self.mode}:disabled={disabled}:{reason or ''}")

                updated_auth = self.store.set_capital_policy(
                    entry_armed=want_armed_raw,
                    budget_cap_btc=new_cap,
                    max_qty_btc=new_qty,
                    reset_grant_baseline=reset_base,
                    operator=operator,
                    note=note,
                    now_ms=t_now,
                )
                if not left:
                    self._leave_control_op(disarm_entry=disarm)
                    left = True
                self._wake_event.set()
                status, tick_error = self._finish_control_tick_locked(
                    op_label="capital_policy_post_tick",
                    now_ms=now_ms,
                    fallback_now_ms=t_now,
                    run_tick_after=run_tick_after,
                )
                res = {
                    "ok": True,
                    "action": "SET_CAPITAL_POLICY",
                    "auth_epoch": updated_auth.auth_epoch,
                    "entry_armed": updated_auth.entry_armed,
                    "budget_gate_enabled": False,
                    "budget_cap_btc": dec_str(updated_auth.budget_cap_btc),
                    "status": status,
                }
                self._emit_critical_evidence(
                    "CONTROL_OP",
                    now_ms=t_now,
                    facts=self._last_facts,
                    detail={
                        "action": "SET_CAPITAL_POLICY",
                        "operator": operator,
                        "note": note,
                        "entry_armed": updated_auth.entry_armed,
                        "max_qty_btc": dec_str(updated_auth.max_qty_btc),
                        "auth_epoch": updated_auth.auth_epoch,
                    },
                )
                if tick_error is not None:
                    res["tick_error"] = tick_error
                return res
        finally:
            if not left:
                self._leave_control_op(disarm_entry=disarm)

    def _finish_control_tick_locked(
        self,
        *,
        op_label: str,
        now_ms: int | None,
        fallback_now_ms: int,
        run_tick_after: bool = True,
    ) -> tuple[dict[str, Any], str | None]:
        """Run immediate follow-up tick after control latch, falling back cleanly to atomic status emit."""
        tick_error: str | None = None
        if run_tick_after:
            try:
                return self._run_tick_locked(now_ms=now_ms, from_control=True), None
            except Exception as exc:
                tick_error = str(exc)
                self._last_error = f"{op_label}:{exc}"
        writes_off, writes_off_reason = self.store.writes_disabled()
        status = self._emit_status(
            self.store.get_active_episode() or self.store.get_latest_episode(),
            self._last_facts,
            writes_off=writes_off,
            writes_off_reason=writes_off_reason,
            now_ms=int(now_ms if now_ms is not None else (time.time() * 1000 if run_tick_after else fallback_now_ms)),
        )
        return status, tick_error

    def handle_exit_all(
        self,
        *,
        operator: str = "admin_control",
        reason: str = "OPERATOR_EXIT_ALL",
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Interrupt active reads, durably fsync EXIT_ALL latch to SQLite, then execute unwind tick."""
        self._enter_control_op(exit_all=True)
        left = False
        try:
            with self._lock:
                t_now = int(now_ms if now_ms is not None else time.time() * 1000)
                active_ep_id = self.store.latch_exit_all(now_ms=t_now, operator=operator, reason=reason)
                self._emit_critical_evidence(
                    "CONTROL_OP",
                    now_ms=t_now,
                    episode_id=active_ep_id,
                    facts=self._last_facts,
                    detail={"action": "EXIT_ALL", "operator": operator, "reason": reason},
                )
                self._leave_control_op(exit_all=True)
                left = True
                self._wake_event.set()
                status, tick_error = self._finish_control_tick_locked(
                    op_label="exit_all_post_tick", now_ms=now_ms, fallback_now_ms=t_now
                )
                res = {
                    "ok": True,
                    "action": "EXIT_ALL",
                    "episode_id": active_ep_id,
                    "status": status,
                }
                if tick_error is not None:
                    res["tick_error"] = tick_error
                return res
        finally:
            if not left:
                self._leave_control_op(exit_all=True)

    def handle_disable_writes(
        self,
        reason: str,
        *,
        operator: str = "admin_control",
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Interrupt active reads, durably fsync one-way writes_disabled latch to SQLite, and emit takeover alert."""
        self._enter_control_op(disable_writes=True)
        left = False
        try:
            with self._lock:
                t_now = int(now_ms if now_ms is not None else time.time() * 1000)
                self.store.set_writes_disabled(reason or "OPERATOR_DISABLE_WRITES", now_ms=t_now, operator=operator)
                self._emit_critical_evidence(
                    "CONTROL_OP",
                    now_ms=t_now,
                    facts=self._last_facts,
                    detail={"action": "DISABLE_WRITES", "operator": operator, "reason": reason or "OPERATOR_DISABLE_WRITES"},
                )
                self._leave_control_op()
                left = True
                self._wake_event.set()
                status, tick_error = self._finish_control_tick_locked(
                    op_label="disable_writes_post_tick", now_ms=now_ms, fallback_now_ms=t_now
                )
                active = status.get("active_episode") or {}
                open_cnt = len(active.get("open_or_unknown_commands") or [])
                res = {
                    "ok": True,
                    "action": "DISABLE_WRITES",
                    "writes_enabled": False,
                    "manual_takeover_required": bool(status.get("manual_takeover_required")),
                    "open_orders_warning": (
                        f"{open_cnt} open/unknown orders remain on exchange; manual exchange takeover required"
                        if (open_cnt or status.get("manual_takeover_required"))
                        else None
                    ),
                    "status": status,
                }
                if tick_error is not None:
                    res["tick_error"] = tick_error
                return res
        finally:
            if not left:
                self._leave_control_op()

    def has_fast_poll_trigger(
        self,
        active: EpisodeState | None,
        c_map: Mapping[str, P5DecisionContract],
        now_ms: int,
    ) -> bool:
        """Return True ONLY on actionable admission or active exit triggers via unified permission rules."""
        if active is None:
            writes_ok = self._writes_currently_allowed()
            if not writes_ok:
                return False
            auth = self.store.get_capital_auth()
            b_eff = None
            for c in c_map.values():
                cand_chash = contract_hash_for_contract(c)
                if self.store.has_consumed_decision(
                    hand_id=c.hand_id,
                    p5_episode_id=c.episode_id,
                    contract_hash=cand_chash,
                    decision_id=c.decision_id,
                    decision_sha256=c.decision_sha256,
                ):
                    continue
                prev_rej = self._hand_rejects.get(c.hand_id)
                if (
                    isinstance(prev_rej, Mapping)
                    and prev_rej.get("kind") == "TERMINAL"
                    and not self._terminal_reject_revalidated_open(c, prev_rej, now_ms)
                ):
                    continue
                if isinstance(prev_rej, Mapping) and prev_rej.get("kind") == "TRANSIENT":
                    rej_reason = str(prev_rej.get("reason") or "")
                    if rej_reason in {
                        "SPOT_NOT_STRICTLY_OUTSIDE_SHORT",
                        "AVAILABLE_FUNDS_BELOW_INITIAL_MARGIN_REQ",
                        "BALANCE_BELOW_CANDIDATE_MIN_CASH",
                        "MARGIN_BUFFER_BELOW_MINIMUM",
                        "NON_ZERO_EXISTING_OPEN_ORDERS",
                    }:
                        upd_ms = _opt_int_ms(prev_rej.get("updated_at_ms"))
                        if upd_ms is not None and 0 <= (now_ms - upd_ms) < 10_000:
                            continue
                perm = check_new_exposure_permission(
                    purpose="ADMIT",
                    p5_contract=c,
                    episode=None,
                    capital_auth=auth,
                    effective_budget_btc=b_eff,
                    writes_permitted=writes_ok,
                    writes_disabled=not self.writes_permitted_by_mode(),
                    dcod_confirmed=self._dcod_confirmed,
                    now_ms=now_ms,
                    venue_now_ms=0,
                    config=self.config,
                    require_p5_facts=True,
                )
                if perm.allowed:
                    return True
            return False
        ev_cache_key: tuple[Any, ...] | None = None
        ev_dir_sig: tuple[Any, ...] | None = None
        if not c_map.get(active.hand_id) and self.dossier_root is not None:
            ep_dir = self.dossier_root / "dossiers" / active.dossier_id / "episodes" / active.p5_episode_id
            ev_dir = ep_dir / "events"
            hand_ev_dir = self.dossier_root / "dossiers" / active.dossier_id / "hands" / active.hand_id / "events"
            ev_cache_key = (
                str(ev_dir),
                str(hand_ev_dir),
                active.episode_id,
                active.exit_latched,
                active.entry_closed,
                active.entry_halted,
                active.entry_halt_reason,
            )
            try:
                dir_sigs: list[Any] = []
                for d_cand in (ev_dir, hand_ev_dir):
                    try:
                        st_d = d_cand.stat()
                        entries_d: list[tuple[str, int, int]] = []
                        with os.scandir(d_cand) as it:
                            for de in it:
                                try:
                                    dst = de.stat()
                                    entries_d.append((de.name, dst.st_mtime_ns, dst.st_size))
                                except OSError:
                                    entries_d.append((de.name, -1, -1))
                        entries_d.sort()
                        dir_sigs.append((st_d.st_mtime_ns, tuple(entries_d)))
                    except FileNotFoundError:
                        dir_sigs.append((-1, ()))
                cond_sig: tuple[int, int] | None = None
                if not active.entry_closed:
                    try:
                        cst = (ep_dir / "condition.json").stat()
                        cond_sig = (cst.st_mtime_ns, cst.st_size)
                    except OSError:
                        cond_sig = (-1, -1)
                ev_dir_sig = (tuple(dir_sigs), cond_sig)
                cached = self._events_dir_fast_cache.get(ev_cache_key)
                if cached is not None and cached[0] == ev_dir_sig and not cached[1]:
                    return False
            except OSError:
                ev_dir_sig = None
        p5c = c_map.get(active.hand_id) or read_hand_p5_state(
            self.dossier_root,
            dossier_id=active.dossier_id,
            hand_id=active.hand_id,
            p5_episode_id=active.p5_episode_id,
            active_episode=active,
        )
        triggered = False
        if p5c is not None:
            if (not active.exit_latched and active.entry_halt_reason != "M1_MECHANICAL"
                    and mechanical_condition_active(
                        active, p5c, now_ms, m1_expiry_silence_ms=self.config.m1_expiry_silence_ms
                    )):
                triggered = True
            elif (
                (p5c.condition_triggered or not p5c.facts_readable)
                and not active.entry_closed
                and not active.entry_halted
            ):
                triggered = True
        # Never negative-cache if any mechanical trigger/readability signal is present.
        can_cache_false = (
            not triggered
            and p5c is not None
            and p5c.facts_readable
            and not p5c.condition_triggered
        )
        if ev_cache_key is not None and ev_dir_sig is not None:
            if len(self._events_dir_fast_cache) > 16:
                self._events_dir_fast_cache.clear()
            if can_cache_false or triggered:
                self._events_dir_fast_cache[ev_cache_key] = (ev_dir_sig, triggered)
        return triggered

    def should_poll_now(self, *, now_ms: int | None = None) -> bool:
        """Thread-safe daemon poll check holding _lock around shared SQLite connection and P5 reader."""
        if self._pending_control_ops > 0 or self._control_interrupt.is_set():
            return False
        with self._lock:
            if self._pending_control_ops > 0 or self._control_interrupt.is_set():
                return False
            t_now = int(now_ms if now_ms is not None else time.time() * 1000)
            active = self.store.get_active_episode()
            cmds = self.store.get_commands(active.episode_id) if active else []
            poll_ms = self.recommended_poll_ms(active, cmds)
            should_poll = (t_now - self._last_venue_poll_ms) >= poll_ms or self._wake_event.is_set()
            if not should_poll:
                if active is None:
                    if self._writes_currently_allowed() and self._dcod_confirmed:
                        if t_now < self._last_idle_fast_scan_ms:
                            self._last_idle_fast_scan_ms = 0
                        if (t_now - self._last_idle_fast_scan_ms) >= self._idle_fast_scan_interval_ms:
                            self._last_idle_fast_scan_ms = t_now
                            auth = self.store.get_capital_auth()
                            if auth.entry_armed:
                                c_map = self._scan_dossiers(now_ms=t_now)[0]
                                if self.has_fast_poll_trigger(active, c_map, t_now):
                                    should_poll = True
                else:
                    if self.has_fast_poll_trigger(active, {}, t_now):
                        should_poll = True
            if should_poll:
                self._wake_event.clear()
            return should_poll

    def record_daemon_loop_error(self, exc: Exception) -> None:
        with self._lock:
            self._last_error = f"daemon_loop:{type(exc).__name__}:{exc}"


def load_control_token(*, token_file: Path | None = None) -> str | None:
    """Load dedicated execution control token strictly from LoadCredential or isolated token file."""
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir:
        cand = Path(cred_dir) / "exec_control_token"
        if cand.is_file():
            return cand.read_text(encoding="utf-8").strip()
    if token_file and Path(token_file).is_file():
        return Path(token_file).read_text(encoding="utf-8").strip()
    env_file = os.environ.get("ASTRA_EXEC_CONTROL_TOKEN_FILE")
    if env_file and Path(env_file).is_file():
        return Path(env_file).read_text(encoding="utf-8").strip()
    return None


def _build_control_handler(
    coordinator: ExecutionCoordinator,
    *,
    expected_token: str,
    allowed_peer_uids: set[int] | None = None,
) -> type[BaseHTTPRequestHandler]:
    class ControlHandler(BaseHTTPRequestHandler):
        def _authorize(self) -> tuple[bool, int, str]:
            af_unix = getattr(socket, "AF_UNIX", None)
            if af_unix is not None and self.connection.family == af_unix:
                if allowed_peer_uids is not None and hasattr(socket, "SO_PEERCRED"):
                    creds = self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                    _pid, uid, _gid = struct.unpack("3i", creds)
                    if uid not in allowed_peer_uids:
                        return False, 403, f"peer_uid_forbidden:{uid}"
            else:
                host = self.client_address[0] if self.client_address else ""
                if host not in {"127.0.0.1", "::1"}:
                    return False, 403, "loopback_only"
            auth = self.headers.get("Authorization", "")
            if not expected_token or not hmac.compare_digest(
                auth.encode("utf-8"), f"Bearer {expected_token}".encode("utf-8")
            ):
                return False, 401, "invalid_exec_control_token"
            return True, 200, "ok"

        def _send(self, code: int, payload: Mapping[str, Any]) -> None:
            raw = (json.dumps(dict(payload), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            ok, st, reason = self._authorize()
            if not ok:
                self._send(st, {"ok": False, "code": reason})
                return
            if self.path.split("?", 1)[0] == "/health-fresh":
                res = coordinator.handle_health_fresh()
                self._send(200 if res.get("ok") else 503, res)
                return
            self._send(404, {"ok": False, "code": "not_found"})

        def do_POST(self) -> None:
            ok, st, reason = self._authorize()
            if not ok:
                self._send(st, {"ok": False, "code": reason})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length < 0 or length > 32_768:
                    self._send(413, {"ok": False, "code": "body_too_large"})
                    return
                raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
                body = json.loads(raw or "{}")
                if not isinstance(body, dict):
                    raise ValueError("body_must_be_object")
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send(400, {"ok": False, "code": f"invalid_request:{exc}"})
                return
            try:
                path = self.path.split("?", 1)[0]
                if path == "/capital-policy":
                    self._send(200, coordinator.handle_capital_policy(body))
                elif path == "/exit-all":
                    self._send(
                        200,
                        coordinator.handle_exit_all(
                            operator=str(body.get("operator") or "admin_socket"),
                            reason=str(body.get("reason") or "OPERATOR_EXIT_ALL"),
                        ),
                    )
                elif path == "/disable-writes":
                    self._send(
                        200,
                        coordinator.handle_disable_writes(
                            str(body.get("reason") or "OPERATOR_DISABLE_WRITES"),
                            operator=str(body.get("operator") or "admin_socket"),
                        ),
                    )
                else:
                    self._send(404, {"ok": False, "code": "not_found"})
            except ValueError as exc:
                self._send(409, {"ok": False, "code": str(exc)})
            except Exception as exc:
                self._send(500, {"ok": False, "code": f"{type(exc).__name__}:{exc}"})

        def log_message(self, format: str, *args: Any) -> None:
            return

    return ControlHandler


if hasattr(socketserver, "UnixStreamServer"):
    class UnixControlHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
else:
    UnixControlHTTPServer = None  # type: ignore[assignment,misc]


def start_control_server(
    coordinator: ExecutionCoordinator,
    *,
    expected_token: str,
    unix_socket: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 0,
    allowed_peer_uids: set[int] | None = None,
) -> tuple[Any, str]:
    handler = _build_control_handler(coordinator, expected_token=expected_token, allowed_peer_uids=allowed_peer_uids)
    if unix_socket is not None and UnixControlHTTPServer is not None and hasattr(socket, "AF_UNIX"):
        unix_socket.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(unix_socket.parent, 0o750)
        unix_socket.unlink(missing_ok=True)
        srv = UnixControlHTTPServer(str(unix_socket), handler)
        if os.name != "nt":
            os.chmod(unix_socket, 0o660)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, f"unix://{unix_socket}"
    srv = ThreadingHTTPServer((host, port), handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://{host}:{srv.server_address[1]}"


def _default_allowed_peer_uids() -> set[int]:
    """Allow root (uid 0) and coordinator UID strictly (bitnami & read-only workbench excluded by default)."""
    uids: set[int] = {0}
    if hasattr(os, "getuid"):
        uids.add(os.getuid())
    return uids


def _is_posix_runtime() -> bool:
    return os.name != "nt"


def _load_credential_secret(name: str, env_var: str) -> str | None:
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir:
        cand = Path(cred_dir) / name
        if cand.is_file():
            val = cand.read_text(encoding="utf-8").strip()
            if val:
                return val
    val_env = os.environ.get(env_var)
    return val_env.strip() if isinstance(val_env, str) and val_env.strip() else None


def _expected_host_for_env(env: str) -> str:
    env_norm = str(env or "").strip().lower()
    if env_norm == "live":
        return "www.deribit.com"
    if env_norm == "tn":
        return "test.deribit.com"
    raise ValueError(f"unsupported_episode_env_for_admin_resolution:{env!r}")


def verify_and_resolve_stale_unknown_command(
    store: ExecutionStore,
    adapter: ExchangeAdapter,
    cmd_id: str,
    *,
    target_status: CommandStatus,
    operator: str,
    evidence_note: str,
    mode: str | None = None,
    env_tag: str | None = None,
    subaccount_id: str | None = None,
    allow_main_account: bool | None = None,
    status_path: Path | None = None,
    config: ExecConfig | None = None,
    now_ms: int | None = None,
) -> ExecCommand:
    """Query live/verified venue evidence before resolving an unsubmitted UNKNOWN command past hot-cache."""
    if target_status != CommandStatus.EXPIRED_UNFILLED:
        raise ValueError(f"invalid_admin_resolution_status:{target_status.value}")
    if not callable(getattr(adapter, "get_order_history_by_instrument", None)):
        raise ValueError("instrument_history_endpoint_required")

    row = store.conn.execute("SELECT * FROM commands WHERE cmd_id=?", (cmd_id,)).fetchone()
    if row is None:
        raise KeyError(f"missing_command:{cmd_id}")
    ep = store.get_episode(str(row["episode_id"]))
    if ep is None:
        raise KeyError(f"missing_episode:{row['episode_id']}")
    cmd = next((c for c in store.get_commands(ep.episode_id) if c.cmd_id == cmd_id), None)
    if cmd is None:
        raise KeyError(f"missing_command:{cmd_id}")

    ep_env = str(ep.env or "").strip().lower()
    expected_host = _expected_host_for_env(ep_env)
    ep_sub = str(ep.subaccount_id or "").strip()
    if not ep_sub or ep_sub == "0":
        raise ValueError(f"episode_subaccount_required:{ep_sub!r}")

    if env_tag is not None and str(env_tag).strip() != "":
        if str(env_tag).strip().lower() != ep_env:
            raise ValueError(f"admin_resolve_env_mismatch:caller={env_tag!r}:episode={ep_env!r}")
    if subaccount_id is not None and str(subaccount_id).strip() != "":
        if str(subaccount_id).strip() != ep_sub:
            raise ValueError(f"admin_resolve_subaccount_mismatch:caller={subaccount_id!r}:episode={ep_sub!r}")
    if mode is not None and str(mode).strip() != "":
        mode_u = str(mode).strip().upper()
        if (ep_env == "live" and mode_u == "TESTNET") or (ep_env == "tn" and mode_u == "LIVE"):
            raise ValueError(f"admin_resolve_mode_mismatch:mode={mode_u!r}:episode_env={ep_env!r}")

    if isinstance(adapter, DeribitRestAdapter):
        if not adapter._has_private_auth():
            raise ValueError("private_venue_auth_required_for_admin_unknown_resolution")
        if str(adapter._host or "").strip().lower() != expected_host:
            raise ValueError(f"venue_host_mismatch:adapter={adapter._host!r}:expected={expected_host!r}")
        if str(adapter.subaccount_id or "").strip() != ep_sub:
            raise ValueError(f"adapter_subaccount_mismatch:adapter={adapter.subaccount_id!r}:episode={ep_sub!r}")

    all_ep_cmds = store.get_commands(ep.episode_id)
    if any(
        c.cmd_id != cmd.cmd_id and c.instrument_name == cmd.instrument_name and c.is_open_or_unknown
        for c in all_ep_cmds
    ):
        raise ValueError("other_open_or_unknown_on_instrument")

    t_now = int(now_ms if now_ms is not None else time.time() * 1000)
    probe_coord = ExecutionCoordinator(
        mode="SHADOW_ONLY",
        env_tag=ep_env,
        subaccount_id=ep_sub,
        allow_main_account=allow_main_account,
        store=store,
        adapter=adapter,
        status_path=status_path or store.db_path.with_suffix(".admin_probe.json"),
        config=config,
    )
    facts = probe_coord._fetch_facts_safe(
        ep.short_instrument,
        ep.long_instrument,
        t_now=t_now,
        need_tx_logs=True,
        use_cache=False,
        episode_start_ms=ep.created_at_ms,
    )
    if facts is None or facts.api_error is not None:
        raise ValueError(f"venue_facts_unavailable_for_admin_unknown_resolution:{getattr(facts, 'api_error', 'none')}")
    if str(facts.venue_host or "").strip().lower() != expected_host:
        raise ValueError(f"venue_proof_host_mismatch:{facts.venue_host!r}!={expected_host!r}")
    auth_id = str(facts.authenticated_account_id or "").strip()
    auth_user = str(facts.authenticated_account_username or "").strip()
    if not auth_id or auth_id == "0" or ep_sub not in ({auth_id, auth_user} - {""}):
        raise ValueError(f"venue_proof_authenticated_account_mismatch:{auth_id!r}/{auth_user!r}!={ep_sub!r}")
    if str(facts.account_type or "").strip().lower() == "main" and not bool(allow_main_account):
        raise ValueError("main_account_forbidden_for_admin_unknown_resolution")

    if facts.open_orders_complete:
        open_match = [
            o for o in facts.open_orders
            if (cmd.venue_order_id and o.order_id == cmd.venue_order_id) or (cmd.label and o.label == cmd.label)
        ]
        if open_match:
            raise ValueError(f"venue_order_active_or_filled_refusing_admin_clear:{open_match[0].order_id}")

    probed = probe_coord._probe_missing_commands(ep, [cmd], facts, t_now)
    probe = probed.order_probes.get(cmd.cmd_id)
    if probe is None:
        raise ValueError("venue_probe_missing")
    if probe.endpoint_contradiction:
        raise ValueError("venue_proof_endpoint_contradiction")
    if probe.duplicate_label_conflict:
        raise ValueError("venue_proof_duplicate_label_conflict")
    if probed.clock_rtt_ok is not True:
        raise ValueError("venue_proof_clock_rtt_unreliable")
    if probe.fresh_est_server_ms is None:
        raise ValueError("venue_proof_missing_fresh_server_time")
    srv_ms = int(probe.fresh_est_server_ms)

    open_orders_list = list(probed.open_orders)
    open_match_count = sum(
        1 for o in open_orders_list
        if (cmd.venue_order_id and o.order_id == cmd.venue_order_id) or (cmd.label and o.label == cmd.label)
    )
    if open_match_count > 0:
        raise ValueError("venue_order_active_or_filled_refusing_admin_clear")

    if len(probe.matched_orders) > 1:
        raise ValueError("venue_proof_duplicate_label_conflict")
    if len(probe.matched_orders) == 1:
        vo = probe.matched_orders[0]
        raise ValueError(f"venue_order_found_use_automatic_reconcile:{vo.order_id}:{vo.order_state}")

    events = store.get_venue_events(ep.episode_id)
    foreign_uids, foreign_oids = store.get_foreign_attribution_ids(ep.episode_id)
    ledgers = collect_episode_venue_ledgers(
        ep,
        all_ep_cmds,
        events,
        facts=probed,
        foreign_event_uids=foreign_uids,
        foreign_order_ids=foreign_oids,
        assume_open_at_expiry=True,
    )
    matched_trades = [
        tr for tr in probed.recent_trades
        if (cmd.venue_order_id and tr.order_id == cmd.venue_order_id) or (cmd.label and tr.label == cmd.label)
    ]
    inst = cmd.instrument_name
    ep_net = ledgers["ep_net_signed"].get(inst, ZERO)
    venue_pos = sum((p.size for p in probed.positions if p.instrument_name == inst), ZERO)
    if srv_ms < ep.expiry_ms:
        pos_ok = bool(probed.positions_complete and ep_net == venue_pos)
    else:
        st1_abs = ledgers["stage1_abs_by_inst"].get(inst, ZERO)
        pre_exp_abs = abs(ep_net)
        pos_ok = bool(
            probed.positions_complete
            and probed.tx_logs_complete
            and venue_pos == ZERO
            and (
                (pre_exp_abs > ZERO and st1_abs == pre_exp_abs)
                or (pre_exp_abs == ZERO and st1_abs == ZERO and srv_ms >= ep.expiry_ms + 5_000)
            )
        )
    proof: dict[str, Any] = {
        "proof_mode": "NEGATIVE_ABSENCE_PAST_HOT_CACHE",
        "source": type(adapter).__name__,
        "env": ep_env,
        "venue_host": expected_host,
        "subaccount_id": ep_sub,
        "authenticated_account_id": auth_id,
        "authenticated_account_username": auth_user,
        "episode_id": ep.episode_id,
        "cmd_id": cmd.cmd_id,
        "label": cmd.label,
        "instrument_name": cmd.instrument_name,
        "direction": cmd.direction,
        "amount": dec_str(cmd.amount),
        "verified_at_ms": t_now,
        "server_time_ms": srv_ms,
        "clock_rtt_ok": True,
        "open_orders_complete": bool(probed.open_orders_complete),
        "open_match_count": open_match_count,
        "label_query_status": probe.label_query_status,
        "inst_history_recent_complete": bool(probe.inst_history_recent_complete),
        "inst_history_archive_complete": bool(probe.inst_history_archive_complete),
        "matched_order_count": 0,
        "trades_complete": bool(probed.trades_complete),
        "matched_trade_count": len(matched_trades),
        "positions_complete": bool(probed.positions_complete),
        "position_reconciled": pos_ok,
        "tx_logs_complete": bool(probed.tx_logs_complete),
        "endpoint_contradiction": False,
        "duplicate_label_conflict": False,
    }
    return store.resolve_stale_unknown_command_admin_only(
        cmd_id,
        target_status=target_status,
        operator=operator,
        evidence_note=evidence_note,
        now_ms=t_now,
        venue_proof=proof,
    )


def _resolve_cli_entry_exec_config(
    configured_qty: Decimal,
    *,
    raw_max_entry_slice_btc: Any = None,
    raw_entry_max_slippage_ticks: Any = None,
) -> ExecConfig:
    """Resolve CLI/env-configured entry slicing and slippage config without altering ExecConfig() defaults."""
    if isinstance(raw_max_entry_slice_btc, bool):
        raise ValueError(f"INVALID_MAX_ENTRY_SLICE_BTC:value={raw_max_entry_slice_btc!r}")
    if raw_max_entry_slice_btc is not None and not (
        isinstance(raw_max_entry_slice_btc, str) and not raw_max_entry_slice_btc.strip()
    ):
        eff_max_slice = resolve_configured_qty_btc(raw_max_entry_slice_btc, max_qty=configured_qty)
    else:
        eff_max_slice = min(configured_qty, Decimal("1.0"))

    if isinstance(raw_entry_max_slippage_ticks, bool):
        raise ValueError(f"INVALID_ENTRY_MAX_SLIPPAGE_TICKS:value={raw_entry_max_slippage_ticks!r}")
    if raw_entry_max_slippage_ticks is not None and not (
        isinstance(raw_entry_max_slippage_ticks, str) and not raw_entry_max_slippage_ticks.strip()
    ):
        if isinstance(raw_entry_max_slippage_ticks, int):
            eff_slippage_ticks = raw_entry_max_slippage_ticks
        elif isinstance(raw_entry_max_slippage_ticks, str):
            try:
                eff_slippage_ticks = int(raw_entry_max_slippage_ticks.strip())
            except ValueError as exc:
                raise ValueError(
                    f"INVALID_ENTRY_MAX_SLIPPAGE_TICKS:value={raw_entry_max_slippage_ticks!r}"
                ) from exc
        else:
            raise ValueError(f"INVALID_ENTRY_MAX_SLIPPAGE_TICKS:value={raw_entry_max_slippage_ticks!r}")
        if eff_slippage_ticks < 0 or eff_slippage_ticks > 5:
            raise ValueError(
                f"INVALID_ENTRY_MAX_SLIPPAGE_TICKS:value={raw_entry_max_slippage_ticks!r}:allowed=[0,5]"
            )
    else:
        eff_slippage_ticks = 1

    if configured_qty > Decimal("0.2"):
        eff_entry_window_ms = 180_000
        eff_max_decision_age_ms = max(180_000, eff_entry_window_ms + 30_000)
    else:
        eff_entry_window_ms = 60_000
        eff_max_decision_age_ms = 180_000

    return ExecConfig(
        initial_qty_btc=configured_qty,
        max_entry_slice_btc=eff_max_slice,
        entry_max_slippage_ticks=eff_slippage_ticks,
        entry_window_ms=eff_entry_window_ms,
        max_decision_age_ms=eff_max_decision_age_ms,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="xxproject Single-Writer Execution Coordinator (v1.2.0)")
    parser.add_argument("--mode", choices=ALLOWED_MODES, default=None)
    parser.add_argument("--env-tag", default=None)
    parser.add_argument(
        "--subaccount-id",
        default=(os.environ.get("ASTRA_EXEC_SUBACCOUNT_ID") or os.environ.get("ASTRA_EXEC_ACCOUNT_ID") or ""),
    )
    parser.add_argument(
        "--allow-main-account",
        action="store_true",
        default=os.environ.get("ASTRA_EXEC_ALLOW_MAIN_ACCOUNT", "").strip().lower() in {"1", "true", "yes"},
    )
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--status-path", type=Path, required=True)
    parser.add_argument("--dossier-root", type=Path, default=None)
    parser.add_argument("--control-socket", type=Path, default=None)
    parser.add_argument("--control-port", type=int, default=0)
    parser.add_argument("--control-token-file", type=Path, default=None)
    parser.add_argument("--allowed-peer-uids", default=os.environ.get("ASTRA_EXEC_ALLOWED_PEER_UIDS", ""))
    raw_entry_armed = os.environ.get("ASTRA_EXEC_ENTRY_ARMED")
    default_entry_armed = raw_entry_armed.strip() if raw_entry_armed and raw_entry_armed.strip() else None
    parser.add_argument("--entry-armed", choices=("0", "1"), default=default_entry_armed)
    parser.add_argument("--budget-cap-btc", default=None, help="Deprecated legacy flag (ignored in V2.2.8+)")
    parser.add_argument("--max-qty-btc", default=os.environ.get("ASTRA_EXEC_MAX_QTY_BTC"))
    parser.add_argument("--max-entry-slice-btc", default=os.environ.get("ASTRA_EXEC_MAX_ENTRY_SLICE_BTC"))
    parser.add_argument(
        "--entry-max-slippage-ticks", default=os.environ.get("ASTRA_EXEC_ENTRY_MAX_SLIPPAGE_TICKS")
    )
    parser.add_argument("--reset-grant-baseline", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--admin-resolve-unknown-cmd", default=None)
    parser.add_argument("--target-status", choices=("EXPIRED_UNFILLED",), default="EXPIRED_UNFILLED")
    parser.add_argument("--operator", default="admin_cli")
    parser.add_argument("--evidence-note", default="")
    args = parser.parse_args(argv)

    if args.admin_resolve_unknown_cmd:
        cid_adm = _load_credential_secret("deribit_exec_client_id", "DERIBIT_EXEC_CLIENT_ID")
        csec_adm = _load_credential_secret("deribit_exec_client_secret", "DERIBIT_EXEC_CLIENT_SECRET")
        ro_adm_path: Path | None = None
        cred_adm_dir = os.environ.get("CREDENTIALS_DIRECTORY")
        if cred_adm_dir and (Path(cred_adm_dir) / "deribit_exec_readonly_token").is_file():
            ro_adm_path = Path(cred_adm_dir) / "deribit_exec_readonly_token"
        elif os.environ.get("DERIBIT_EXEC_READONLY_TOKEN_FILE"):
            ro_adm_path = Path(os.environ["DERIBIT_EXEC_READONLY_TOKEN_FILE"])

        st_admin = ExecutionStore(args.db)
        try:
            row_adm = st_admin.conn.execute(
                "SELECT episode_id FROM commands WHERE cmd_id=?",
                (args.admin_resolve_unknown_cmd,),
            ).fetchone()
            if row_adm is None:
                raise KeyError(f"missing_command:{args.admin_resolve_unknown_cmd}")
            ep_adm = st_admin.get_episode(str(row_adm["episode_id"]))
            if ep_adm is None:
                raise KeyError(f"missing_episode:{row_adm['episode_id']}")
            ep_env = str(ep_adm.env or "").strip().lower()
            expected_host = _expected_host_for_env(ep_env)
            expected_url = MAINNET_BASE_URL if ep_env == "live" else TESTNET_BASE_URL
            ep_sub = str(ep_adm.subaccount_id or "").strip()
            if not ep_sub or ep_sub == "0":
                raise ValueError(f"episode_subaccount_required:{ep_sub!r}")

            env_tag_given = args.env_tag or os.environ.get("ASTRA_EXEC_ENV_TAG")
            if env_tag_given and str(env_tag_given).strip().lower() != ep_env:
                raise ValueError(f"admin_resolve_env_mismatch:caller={env_tag_given!r}:episode={ep_env!r}")
            base_url_given = args.base_url or os.environ.get("ASTRA_EXEC_BASE_URL")
            if base_url_given:
                given_host = (urlparse(str(base_url_given).strip()).hostname or "").lower()
                if given_host != expected_host:
                    raise EnvironmentGuardError(f"admin_resolve_host_mismatch:url={base_url_given!r}:expected={expected_host!r}")
            if args.subaccount_id and str(args.subaccount_id).strip() != ep_sub:
                raise ValueError(f"admin_resolve_subaccount_mismatch:caller={args.subaccount_id!r}:episode={ep_sub!r}")
            if args.mode is not None:
                m_u = str(args.mode).strip().upper()
                if (ep_env == "live" and m_u == "TESTNET") or (ep_env == "tn" and m_u == "LIVE"):
                    raise EnvironmentGuardError(f"admin_resolve_mode_mismatch:mode={m_u!r}:episode_env={ep_env!r}")

            adp_mode = "SHADOW_ONLY" if ro_adm_path is not None else ("LIVE" if ep_env == "live" else "TESTNET")
            adp_admin = DeribitRestAdapter(
                mode=adp_mode,
                base_url=expected_url,
                client_id=cid_adm,
                client_secret=csec_adm,
                subaccount_id=ep_sub,
                allow_main_account=args.allow_main_account,
                read_only_token_file=ro_adm_path,
            )
            resolved_cmd = verify_and_resolve_stale_unknown_command(
                st_admin,
                adp_admin,
                args.admin_resolve_unknown_cmd,
                target_status=CommandStatus(args.target_status),
                operator=args.operator,
                evidence_note=args.evidence_note,
                mode=args.mode,
                env_tag=ep_env,
                subaccount_id=ep_sub,
                allow_main_account=args.allow_main_account,
                status_path=args.status_path,
            )
            print(
                json.dumps(
                    {
                        "ok": True,
                        "action": "ADMIN_RESOLVE_UNKNOWN_CMD",
                        "cmd_id": resolved_cmd.cmd_id,
                        "status": resolved_cmd.status.value,
                        "last_error": resolved_cmd.last_error,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        finally:
            st_admin.close()

    eff_mode = args.mode or "SHADOW_ONLY"
    eff_env_tag = args.env_tag or (
        "live" if eff_mode == "LIVE" else (os.environ.get("ASTRA_EXEC_ENV_TAG") or "tn")
    )
    eff_base_url = args.base_url or os.environ.get("ASTRA_EXEC_BASE_URL") or (
        MAINNET_BASE_URL if eff_mode == "LIVE" else TESTNET_BASE_URL
    )

    if _is_posix_runtime() and eff_mode != "SHADOW_ONLY" and not args.once and args.control_socket is None:
        raise EnvironmentGuardError("CONTROL_SOCKET_REQUIRED_ON_POSIX_NON_SHADOW")

    cid = _load_credential_secret("deribit_exec_client_id", "DERIBIT_EXEC_CLIENT_ID")
    csec = _load_credential_secret("deribit_exec_client_secret", "DERIBIT_EXEC_CLIENT_SECRET")
    ro_tok_path: Path | None = None
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir and (Path(cred_dir) / "deribit_exec_readonly_token").is_file():
        ro_tok_path = Path(cred_dir) / "deribit_exec_readonly_token"
    elif os.environ.get("DERIBIT_EXEC_READONLY_TOKEN_FILE"):
        ro_tok_path = Path(os.environ["DERIBIT_EXEC_READONLY_TOKEN_FILE"])
    adapter = DeribitRestAdapter(
        mode=eff_mode,
        base_url=eff_base_url,
        client_id=cid,
        client_secret=csec,
        subaccount_id=args.subaccount_id,
        allow_main_account=args.allow_main_account,
        read_only_token_file=ro_tok_path,
    )
    configured_qty = resolve_configured_qty_btc(args.max_qty_btc)
    explicit_qty_given = args.max_qty_btc is not None and bool(str(args.max_qty_btc).strip())
    coord_config = _resolve_cli_entry_exec_config(
        configured_qty,
        raw_max_entry_slice_btc=args.max_entry_slice_btc,
        raw_entry_max_slippage_ticks=args.entry_max_slippage_ticks,
    )
    store = ExecutionStore(args.db)
    try:
        coord = ExecutionCoordinator(
            mode=eff_mode,
            env_tag=eff_env_tag,
            subaccount_id=args.subaccount_id,
            allow_main_account=args.allow_main_account,
            store=store,
            adapter=adapter,
            status_path=args.status_path,
            dossier_root=args.dossier_root,
            config=coord_config,
        )
        init_armed = None if args.entry_armed is None else (args.entry_armed == "1")
        init_qty = configured_qty if explicit_qty_given else None
        coord.startup_init(
            initial_entry_armed=init_armed,
            initial_max_qty_btc=init_qty,
            reset_grant_baseline=bool(args.reset_grant_baseline),
        )
        if args.once:
            res = coord.run_tick()
            print(json.dumps({"ok": True, "mode": eff_mode, "health": res["health"]}, ensure_ascii=False))
            return 0

        tok = load_control_token(token_file=args.control_token_file) or ""
        raw_uids = str(getattr(args, "allowed_peer_uids", "") or "").strip()
        if raw_uids:
            allowed_uids: set[int] | None = {int(x.strip()) for x in raw_uids.split(",") if x.strip()}
        elif args.control_socket is not None and os.name != "nt":
            allowed_uids = _default_allowed_peer_uids()
        else:
            allowed_uids = None
        srv, _addr = start_control_server(
            coord,
            expected_token=tok,
            unix_socket=args.control_socket,
            port=args.control_port,
            allowed_peer_uids=allowed_uids,
        )
        try:
            # Target 0.25s active / 0.5s idle local watcher cadence + adaptive 1s / 5s / 30s venue polling
            while True:
                try:
                    if coord.should_poll_now():
                        coord.run_tick()
                except KeyboardInterrupt:
                    raise
                except Exception as exc:
                    coord.record_daemon_loop_error(exc)
                has_active = False
                try:
                    with coord._lock:
                        has_active = coord.store.get_active_episode() is not None
                except Exception:
                    pass
                coord._wake_event.wait(timeout=0.25 if has_active else 0.5)
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        coord.close_evidence()
        adapter.close()
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

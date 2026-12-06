"""Single authoritative SSE/HTTP LLM transport and pure-stdlib SNTP clock check.

Used by both initial deal delivery (`astra_deal_runner_v1`) and P5 hold review
(`astra_hold_reviewer_v1`), replacing fragmented legacy streaming wrappers and fixing
the 120s hidden idle-timeout cutoff with a 300s stream idle timeout and TCP keepalive.
"""
from __future__ import annotations

import gzip
import hashlib
import http.client
import json
import os
import socket
import struct
import subprocess
import time
from typing import Any, Callable, Mapping
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen


DEFAULT_TIMEOUT_S = 600.0
DEFAULT_IDLE_TIMEOUT_S = 300.0
TERMINALS = {
    "response.completed": "completed",
    "response.incomplete": "incomplete",
    "response.failed": "failed",
}


class DeliveryError(ValueError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, value in pairs:
        if name in result:
            raise ValueError(f"duplicate field {name}")
        result[name] = value
    return result


def _invalid_number(value: str) -> None:
    raise ValueError(f"invalid JSON number {value}")


def decode(data: bytes | str) -> Any:
    return json.loads(data, object_pairs_hook=_unique, parse_constant=_invalid_number)


def http_get_json(url: str, *, token: str = "", timeout_s: float = 15.0) -> Any:
    """GET JSON payload over HTTP(S) with optional Bearer token and transparent gzip decompression."""
    headers = {"Accept": "application/json", "Accept-Encoding": "gzip"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = Request(url, headers=headers, method="GET")
    with urlopen(req, timeout=timeout_s) as resp:
        raw = resp.read()
        if (resp.headers.get("Content-Encoding") or "").strip().lower() == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return json.loads(raw.decode("utf-8"))


def responses_endpoint(endpoint: str) -> str:
    parts = urlsplit(endpoint)
    if (
        parts.scheme != "https"
        and not (parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1"))
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        raise ValueError("invalid Responses endpoint")
    base = parts.path.rstrip("/").removesuffix("/chat/completions").removesuffix("/responses")
    return urlunsplit((parts.scheme, parts.netloc, base + "/responses", "", ""))


def has_completed_financial_item(response: Mapping[str, Any]) -> bool:
    return any(
        isinstance(item, dict) and item.get("type") == "function_call" and item.get("status") == "completed"
        for item in (response.get("output") or ())
    )


def _enable_tcp_keepalive(sock: Any) -> None:
    if sock is None or not hasattr(sock, "setsockopt"):
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        pass
    for opt_name, val in (("TCP_KEEPIDLE", 60), ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 4)):
        opt = getattr(socket, opt_name, None)
        if opt is not None and hasattr(socket, "IPPROTO_TCP"):
            try:
                sock.setsockopt(socket.IPPROTO_TCP, opt, val)
            except OSError:
                pass


def stream_responses(
    *,
    endpoint: str,
    api_key: str,
    body: Mapping[str, Any],
    request_identity: str = "",
    timeout: float = DEFAULT_TIMEOUT_S,
    idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT_S,
    on_partial: Callable[[dict[str, Any]], None] | None = None,
    receipt_clock: Callable[[], int] | None = None,
) -> dict[str, Any]:
    """Execute one Responses API POST/SSE stream with protocol equivalence & partial archival."""
    eff_timeout = max(1.0, float(timeout))
    eff_idle = max(1.0, float(DEFAULT_IDLE_TIMEOUT_S if idle_timeout is None else idle_timeout))
    parts = urlsplit(endpoint)
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = cls(parts.hostname, parts.port, timeout=eff_timeout)
    deadline = time.monotonic() + eff_timeout
    wire = bytearray()
    completed_financial_item = False
    path = parts.path or "/v1/responses"
    if parts.query:
        path = f"{path}?{parts.query}"

    def archive_progress(completed: bool = False) -> None:
        nonlocal completed_financial_item
        completed_financial_item = completed_financial_item or completed
        if on_partial is not None:
            on_partial(
                dict(
                    text=wire.decode("utf-8", errors="replace"),
                    partial_bytes=len(wire),
                    completed_financial_item=completed_financial_item,
                )
            )

    try:
        encoded_body = canonical(body).encode("utf-8")
        conn.request(
            "POST",
            path,
            encoded_body,
            {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
            },
        )
        sock = conn.sock
        _enable_tcp_keepalive(sock)
        reply = conn.getresponse()
        if reply.status != 200:
            raise HTTPError(endpoint, reply.status, reply.reason, reply.headers, None)
        buffer = bytearray()
        data: list[bytes] = []
        response_id: str | None = None
        done: dict[int, dict[str, Any]] = {}
        finished_arguments: dict[int, str] = {}
        observed: dict[int, str] = {}
        received_at_ms: int | None = None

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Responses delivery deadline expired")
            if sock is not None:
                sock.settimeout(min(eff_idle, remaining))
            chunk = reply.read1(65536)
            if not chunk:
                raise DeliveryError("DELIVERY_UNKNOWN", "stream ended before provider terminal")
            received_at_ms = receipt_clock() if receipt_clock is not None else None
            wire.extend(chunk)
            buffer.extend(chunk)
            while b"\n" in buffer:
                line, _, tail = buffer.partition(b"\n")
                buffer = bytearray(tail)
                line = line.rstrip(b"\r")
                if line.startswith(b"data:"):
                    data.append(bytes(line[5:]).removeprefix(b" "))
                if line or not data:
                    continue
                raw = b"\n".join(data)
                data.clear()
                if raw == b"[DONE]":
                    continue
                event = decode(raw)
                kind = event["type"]
                if kind == "response.created":
                    rid = event["response"]["id"]
                    if response_id is not None and rid != response_id:
                        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "mixed response identities")
                    response_id = rid
                elif kind in ("response.output_item.added", "response.output_item.done"):
                    item = event["item"]
                    if item.get("type") == "function_call":
                        index = event["output_index"]
                        if observed.setdefault(index, item["id"]) != item["id"]:
                            raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "conflicting function identity")
                        if kind == "response.output_item.done":
                            if index in done and done[index] != item:
                                raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "conflicting completed item")
                            done[index] = item
                            if item.get("status") == "completed" and not completed_financial_item:
                                archive_progress(completed=True)
                elif kind in ("response.function_call_arguments.delta", "response.function_call_arguments.done"):
                    index = event["output_index"]
                    if observed.setdefault(index, event["item_id"]) != event["item_id"]:
                        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "mixed function argument streams")
                    if kind == "response.function_call_arguments.done":
                        arguments = event["arguments"]
                        if type(arguments) is not str or finished_arguments.setdefault(index, arguments) != arguments:
                            raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "conflicting finalized function arguments")
                        if not completed_financial_item:
                            archive_progress(completed=True)
                elif kind in TERMINALS:
                    final = event["response"]
                    if (
                        not final.get("id")
                        or response_id not in (None, final["id"])
                        or final.get("status") != TERMINALS[kind]
                        or final.get("model") != body["model"]
                    ):
                        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "provider terminal identity mismatch")
                    output = final["output"]
                    if not completed_financial_item and has_completed_financial_item(final):
                        archive_progress(completed=True)
                    if any(
                        type(i) != int
                        or not 0 <= i < len(output)
                        or output[i].get("id") != item_id
                        or output[i].get("type") != "function_call"
                        for i, item_id in observed.items()
                    ):
                        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "terminal omits an observed function")
                    if any(
                        type(i) != int or not 0 <= i < len(output) or item != output[i]
                        for i, item in done.items()
                    ):
                        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "terminal differs from completed function item")
                    if any(output[i].get("arguments") != args for i, args in finished_arguments.items()):
                        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "terminal differs from finalized function arguments")
                    incomplete = final.get("incomplete_details") or {}
                    return dict(
                        text=raw.decode("utf-8"),
                        model=final["model"],
                        http_status=200,
                        endpoint=endpoint,
                        usage=final.get("usage") or {},
                        received_at_ms=received_at_ms,
                        request_body_sha256=digest(body),
                        request_identity=request_identity,
                        finish_reason="length" if incomplete.get("reason") == "max_output_tokens" else final["status"],
                    )
    except Exception as exc:
        if wire:
            archive_progress()
        if (
            isinstance(exc, (ValueError, TypeError, AttributeError, KeyError, RecursionError))
            and not isinstance(exc, DeliveryError)
        ):
            raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "invalid Responses event structure") from exc
        raise
    finally:
        conn.close()


_NTP_DELTA_1900_TO_1970 = 2_208_988_800


def check_ntp_skew(
    host: str = "pool.ntp.org",
    *,
    port: int = 123,
    max_skew_ms: int = 5_000,
    timeout_s: float = 1.5,
) -> dict[str, Any]:
    """Pure-stdlib SNTPv4 clock skew check returning `{ok, skew_ms, server_ms, rtt_ms, error}`."""
    pkt = b"\x1b" + 47 * b"\x00"
    last_exc: OSError | None = None
    for _attempt in range(2):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(max(0.2, float(timeout_s)))
        try:
            t0_ms = int(time.time() * 1000)
            sock.sendto(pkt, (host, int(port)))
            resp, _ = sock.recvfrom(1024)
            t1_ms = int(time.time() * 1000)
            if len(resp) < 48:
                return {"ok": False, "skew_ms": None, "server_ms": None, "rtt_ms": t1_ms - t0_ms, "error": "short_ntp_packet"}
            tx_sec, tx_frac = struct.unpack("!2I", resp[40:48])
            server_s = (tx_sec - _NTP_DELTA_1900_TO_1970) + (tx_frac / (1 << 32))
            server_ms = int(round(server_s * 1000.0))
            local_mid = (t0_ms + t1_ms) // 2
            skew_ms = abs(server_ms - local_mid)
            ok = skew_ms <= int(max_skew_ms)
            return {
                "ok": ok,
                "skew_ms": skew_ms,
                "server_ms": server_ms,
                "rtt_ms": max(0, t1_ms - t0_ms),
                "error": None if ok else f"ntp_skew_exceeded:{skew_ms}ms>{max_skew_ms}ms",
            }
        except OSError as exc:
            last_exc = exc
        finally:
            sock.close()
    if os.name == "posix":
        try:
            res = subprocess.run(
                ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            if res.returncode == 0 and res.stdout.strip().lower() == "yes":
                return {
                    "ok": True,
                    "skew_ms": None,
                    "server_ms": None,
                    "rtt_ms": None,
                    "error": None,
                    "source": "timedatectl",
                }
        except (OSError, subprocess.SubprocessError):
            pass
    return {"ok": False, "skew_ms": None, "server_ms": None, "rtt_ms": None, "error": f"ntp_unreachable:{last_exc}"}


def load_llm_config_from_env() -> dict[str, Any]:
    """Read authoritative LLM endpoint/model/credentials from standard service env vars."""
    api_key = (
        os.environ.get("ASTRA_PLAYER_LLM_API_KEY")
        or os.environ.get("LLM_API_KEY")
        or os.environ.get("ASTRA_WORKBENCH_LLM_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or ""
    ).strip()
    endpoint = (
        os.environ.get("ASTRA_PLAYER_LLM_ENDPOINT")
        or os.environ.get("LLM_BASE_URL")
        or os.environ.get("ASTRA_WORKBENCH_LLM_ENDPOINT")
        or os.environ.get("OPENAI_BASE_URL")
        or ""
    ).strip()
    model = (
        os.environ.get("ASTRA_PLAYER_MODEL")
        or os.environ.get("ASTRA_PLAYER_LLM_MODEL")
        or os.environ.get("ASTRA_WORKBENCH_LLM_MODEL")
        or os.environ.get("LLM_MODEL")
        or "deepseek-flash"
    ).strip()
    effort = (
        os.environ.get("ASTRA_PLAYER_REASONING_EFFORT")
        or os.environ.get("LLM_RECON_EFFORT")
        or "high"
    ).strip()
    player_timeout = (os.environ.get("ASTRA_PLAYER_TIMEOUT_SEC") or "").strip()
    generic_timeout = (
        os.environ.get("LLM_TIMEOUT_SEC")
        or os.environ.get("LLM_RECON_TIMEOUT")
        or ""
    ).strip()
    raw_hold_timeout = (os.environ.get("ASTRA_PLAYER_HOLD_TIMEOUT_SEC") or "").strip()
    raw_max_tokens = os.environ.get("ASTRA_PLAYER_MAX_TOKENS") or os.environ.get("LLM_MAX_TOKENS")
    # Preserve V2.1 heavy-model protection so generic flash timeouts never starve pro/reasoner runs.
    is_heavy_model = "pro" in model.lower() or "reasoner" in model.lower()
    if player_timeout:
        timeout_s = float(player_timeout)
    elif generic_timeout:
        timeout_s = max(float(generic_timeout), DEFAULT_TIMEOUT_S) if is_heavy_model else float(generic_timeout)
    else:
        timeout_s = DEFAULT_TIMEOUT_S
    if raw_hold_timeout:
        hold_timeout_s = float(raw_hold_timeout)
    elif player_timeout:
        hold_timeout_s = timeout_s
    elif is_heavy_model:
        hold_timeout_s = max(timeout_s, DEFAULT_TIMEOUT_S)
    else:
        hold_timeout_s = min(timeout_s, DEFAULT_TIMEOUT_S)
    try:
        max_tokens = max(1024, int(raw_max_tokens)) if raw_max_tokens else 32_768
    except (TypeError, ValueError):
        max_tokens = 32_768
    return {
        "api_key": api_key,
        "endpoint": endpoint,
        "model": model,
        "reasoning_effort": effort,
        "max_tokens": max_tokens,
        "timeout_s": timeout_s,
        "hold_timeout_s": hold_timeout_s,
        "idle_timeout_s": DEFAULT_IDLE_TIMEOUT_S,
    }

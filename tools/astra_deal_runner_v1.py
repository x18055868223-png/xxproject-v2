"""Direct sealed initial-deal runner with unified `advance_hand()` continuation.

Eliminates Workbench, LockedCandidateStore, `tracking/link.json`, and `episodes/`
pre-freezing from the formal deal path. Uses `astra_llm_transport_v1` (300s idle
timeout + TCP keepalive + SNTP check), `<300s` total retry budget, `DELIVERY_UNKNOWN`
idempotency fences, and atomic sealing to `decision.json` (`financial-verdict-frozen@1`).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import time
from typing import Any, Callable, Mapping

try:
    from . import astra_decision_seal_v1 as seal
    from . import astra_financial_instruction as instruction
    from . import astra_llm_transport_v1 as transport
    from . import astra_market_snapshot_v1 as market_snap
except ImportError:
    import astra_decision_seal_v1 as seal
    import astra_financial_instruction as instruction
    import astra_llm_transport_v1 as transport
    import astra_market_snapshot_v1 as market_snap


DEFAULT_DEAL_RETRY_BUDGET_MS = 300_000
DEFAULT_NTP_MAX_SKEW_MS = 5_000
MIN_DEAL_DTE_MS = 30 * 60_000


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{time.time_ns()}")
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_bytes().decode("utf-8"))


def _read_optional(path: Path) -> Any:
    try:
        return _read_json(path)
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return None


def _seal_attempt_and_decision(
    hand_dir: Path,
    *,
    attempt_id: str,
    model: str,
    channel: str,
    configuration_id: str,
    decided_at_ms: int,
    recorded_at_ms: int,
    request_payload: Mapping[str, Any],
    raw_bytes: bytes,
    judgment: Mapping[str, Any],
    condition_plan: Mapping[str, Any] | None,
) -> dict[str, Any]:
    bundle_dir = hand_dir / "responses" / seal.key(attempt_id)
    bundle_dir.mkdir(parents=True, exist_ok=True)
    req_bytes = seal.encode(dict(request_payload))
    plan_bytes = seal.encode(dict(condition_plan)) if condition_plan is not None else None
    _atomic_write_bytes(bundle_dir / "request.json", req_bytes)
    _atomic_write_bytes(bundle_dir / "response.raw", raw_bytes)
    if plan_bytes is not None:
        _atomic_write_bytes(bundle_dir / "condition_plan.json", plan_bytes)

    siblings = sorted(p for p in (hand_dir / "responses").glob("*/attempt.json") if not p.parent.name.startswith("."))
    attempt: dict[str, Any] = {
        "attempt_id": attempt_id,
        "ordinal": len(siblings) + 1,
        "hand_id": hand_dir.name,
        "status": "VALID",
        "parser": seal.VERDICT_SEAL,
        "verdict_interface": instruction.INTERFACE,
        "judgment": dict(judgment),
        "raw_sha256": seal.sha(raw_bytes),
        "request_sha256": seal.sha(req_bytes),
        "configuration_id": configuration_id,
        "decided_at_ms": int(decided_at_ms),
        "recorded_at_ms": int(recorded_at_ms),
        "channel": channel,
        "model": model,
    }
    attempt["verdict_sha256"] = seal.verdict_digest(hand_dir, attempt, plan_bytes)
    _atomic_write_bytes(bundle_dir / "attempt.json", seal.encode(attempt))
    decision = seal.decision_projection(attempt)
    _atomic_write_bytes(hand_dir / "decision.json", seal.encode(decision))
    return decision


def _reduce_and_seal_saved_reply(
    hand_dir: Path,
    *,
    attempt_id: str,
    model: str,
    configuration_id: str,
    decided_at_ms: int,
    recorded_at_ms: int,
    request_payload: Mapping[str, Any],
    raw_text: str,
    catalog: Mapping[str, Any],
    status: str,
) -> dict[str, Any]:
    try:
        response_obj = instruction.unwrap_terminal_response(raw_text)
        judgment, cond_plan = instruction.reduce_response(response_obj, catalog)
    except Exception as exc:
        return {
            "status": "PARSE_FAILED",
            "hand_id": hand_dir.name,
            "attempt_id": attempt_id,
            "error_code": getattr(exc, "code", "DELIVERY_PROTOCOL_ERROR"),
            "error": str(exc),
        }
    dec = _seal_attempt_and_decision(
        hand_dir,
        attempt_id=attempt_id,
        model=model,
        channel="API_AUTO",
        configuration_id=configuration_id,
        decided_at_ms=decided_at_ms,
        recorded_at_ms=recorded_at_ms,
        request_payload=request_payload,
        raw_bytes=raw_text.encode("utf-8"),
        judgment=judgment,
        condition_plan=cond_plan,
    )
    return {
        "status": status,
        "hand_id": hand_dir.name,
        "attempt_id": attempt_id,
        "decision": dec,
        "action": judgment["action"],
    }


def _acquire_hand_lock(hand_dir: Path):
    """Best-effort exclusive non-blocking per-hand lock preventing duplicate LLM dispatch."""
    lock_path = hand_dir / ".deal_runner.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        import fcntl

        fh = lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return ("posix", fh, lock_path)
        except OSError:
            fh.close()
            return None
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
        return ("win", None, lock_path)
    except FileExistsError:
        return None


def _release_hand_lock(token: Any) -> None:
    if token is None:
        return
    kind, fh, lock_path = token
    if fh is not None:
        if kind == "posix":
            try:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()
    elif kind == "win":
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def advance_hand(
    hand_dir: Path,
    *,
    llm_config: Mapping[str, Any],
    prompt_spec: Mapping[str, str],
    clock: Callable[[], int] | None = None,
    ntp_checker: Callable[[], Mapping[str, Any]] | None = None,
    check_ntp: bool = False,
    retry_budget_ms: int = DEFAULT_DEAL_RETRY_BUDGET_MS,
    max_ntp_skew_ms: int = DEFAULT_NTP_MAX_SKEW_MS,
    include_cognitive_notes: bool = False,
    retry_unknown: bool = False,
) -> dict[str, Any]:
    """Unified initial-deal, transient-retry, and crash-recovery progression for one frozen hand."""
    lock_token = _acquire_hand_lock(hand_dir)
    if lock_token is None:
        return {"status": "HAND_LOCKED_BUSY", "hand_id": hand_dir.name}
    try:
        return _advance_hand_locked(
            hand_dir,
            llm_config=llm_config,
            prompt_spec=prompt_spec,
            clock=clock,
            ntp_checker=ntp_checker,
            check_ntp=check_ntp,
            retry_budget_ms=retry_budget_ms,
            max_ntp_skew_ms=max_ntp_skew_ms,
            include_cognitive_notes=include_cognitive_notes,
            retry_unknown=retry_unknown,
        )
    finally:
        _release_hand_lock(lock_token)


def _advance_hand_locked(
    hand_dir: Path,
    *,
    llm_config: Mapping[str, Any],
    prompt_spec: Mapping[str, str],
    clock: Callable[[], int] | None = None,
    ntp_checker: Callable[[], Mapping[str, Any]] | None = None,
    check_ntp: bool = False,
    retry_budget_ms: int = DEFAULT_DEAL_RETRY_BUDGET_MS,
    max_ntp_skew_ms: int = DEFAULT_NTP_MAX_SKEW_MS,
    include_cognitive_notes: bool = False,
    retry_unknown: bool = False,
) -> dict[str, Any]:
    now_ms = int((clock or (lambda: time.time_ns() // 1_000_000))())

    # 1. Already sealed -> verify & return idempotently (zero duplicate LLM calls)
    if (hand_dir / "decision.json").is_file():
        verified = seal.verify_sealed_hand_decision(hand_dir)
        return {
            "status": "ALREADY_DECIDED",
            "hand_id": hand_dir.name,
            "decision": verified["decision"],
            "action": verified["attempt"]["judgment"]["action"],
        }

    expected = _read_optional(hand_dir / "expected.json")
    meta = _read_optional(hand_dir / "evidence" / "identity.json")
    source = _read_optional(hand_dir / "evidence" / "source.json")
    input_path = hand_dir / "evidence" / "input.md"
    if not (isinstance(expected, dict) and isinstance(meta, dict) and isinstance(source, dict) and input_path.is_file()):
        return {"status": "HAND_EVIDENCE_MISSING", "hand_id": hand_dir.name}

    expiry_ms = int(expected.get("expiry_ms") or 0)
    if expiry_ms <= now_ms or (expiry_ms - now_ms) < MIN_DEAL_DTE_MS:
        return {"status": "DEAL_BLOCKED", "hand_id": hand_dir.name, "reason": "EXPIRY_OR_DTE_BELOW_30M"}

    frozen_at_ms = int(meta.get("hand_frozen_at_ms") or expected.get("frozen_at_ms") or now_ms)
    if (now_ms - frozen_at_ms) > int(retry_budget_ms):
        return {"status": "DEAL_BLOCKED", "hand_id": hand_dir.name, "reason": "DEAL_RETRY_BUDGET_EXPIRED"}

    if check_ntp:
        ntp_res = (ntp_checker() if ntp_checker is not None else transport.check_ntp_skew(max_skew_ms=max_ntp_skew_ms))
        if not ntp_res.get("ok"):
            return {
                "status": "DEAL_BLOCKED",
                "hand_id": hand_dir.name,
                "reason": str(ntp_res.get("error") or "NTP_SKEW_HIGH"),
            }

    # Build authoritative candidate contract pair from evidence/source.json
    contract_pair: dict[str, dict[str, Any]] = {}
    for side in ("put", "call"):
        try:
            c_dict, _ = seal.extract_source_contract(source, side)
            contract_pair[side] = c_dict
        except ValueError:
            continue
    if not contract_pair:
        return {"status": "DEAL_BLOCKED", "hand_id": hand_dir.name, "reason": "NO_VALID_CONTRACT_PAIR"}

    catalog = instruction.candidates(contract_pair, str(meta["input_sha256"]), hand_dir.name)
    api_calls_dir = hand_dir / "api_calls"
    api_calls_dir.mkdir(parents=True, exist_ok=True)

    # 2. Crash recovery / DELIVERY_UNKNOWN fence: scan existing api_calls first!
    for call_dir in sorted(p for p in api_calls_dir.iterdir() if p.is_dir() and not p.name.startswith(".")):
        req_doc = _read_optional(call_dir / "request.json")
        reply_doc = _read_optional(call_dir / "reply.json")
        if isinstance(req_doc, dict) and isinstance(reply_doc, dict) and isinstance(reply_doc.get("text"), str):
            return _reduce_and_seal_saved_reply(
                hand_dir,
                attempt_id=call_dir.name,
                model=str(reply_doc.get("model") or req_doc.get("model") or ""),
                configuration_id=seal.identity("cfg", prompt_spec.get("prompt_version", "v22"), req_doc.get("model")),
                decided_at_ms=int(reply_doc.get("received_at_ms") or now_ms),
                recorded_at_ms=now_ms,
                request_payload=req_doc,
                raw_text=reply_doc["text"],
                catalog=catalog,
                status="RECOVERED_FROM_SAVED_REPLY",
            )
        disp = _read_optional(call_dir / "dispatch.json")
        if (
            isinstance(disp, dict)
            and disp.get("delivery_state") in {"DELIVERY_UNKNOWN", "DISPATCHED"}
            and not retry_unknown
        ):
            return {
                "status": "DELIVERY_UNKNOWN_FENCED",
                "hand_id": hand_dir.name,
                "attempt_id": call_dir.name,
                "reason": str(disp.get("error") or "prior_delivery_unknown"),
            }
        if isinstance(req_doc, dict) and reply_doc is None and disp is None and not retry_unknown:
            return {
                "status": "DELIVERY_UNKNOWN_FENCED",
                "hand_id": hand_dir.name,
                "attempt_id": call_dir.name,
                "reason": "inflight_or_incomplete_dispatch_request",
            }

    # 3. Single live provider request via unified transport
    existing_calls = [p for p in api_calls_dir.iterdir() if p.is_dir() and not p.name.startswith(".")]
    attempt_id = f"att_{len(existing_calls) + 1:03d}_{now_ms}"
    call_dir = api_calls_dir / attempt_id
    call_dir.mkdir(parents=True, exist_ok=True)

    raw_input = input_path.read_text(encoding="utf-8")
    sys_prompt = str(prompt_spec.get("system_prompt") or "")
    endpoint = instruction.responses_endpoint(str(llm_config["endpoint"]))
    request_payload = {
        "verdict_seal": seal.VERDICT_SEAL,
        "verdict_interface": instruction.INTERFACE,
        "stage": "initial",
        "fidelity": "EXACT",
        "packet_hash": meta["input_sha256"],
        "model": str(llm_config["model"]),
        "endpoint": endpoint,
        "parameters": {
            "reasoning_effort": str(llm_config.get("reasoning_effort", "high")),
            "max_tokens": int(llm_config.get("max_tokens", 16_000)),
        },
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": raw_input},
        ],
        "metadata": {
            "initial_context": {
                "dossier_id": hand_dir.parent.parent.name,
                "hand_id": hand_dir.name,
                "attempt_id": attempt_id,
            },
            "contract_pair": contract_pair,
            "prompt_version": prompt_spec.get("prompt_version", "v22"),
            "include_cognitive_notes": bool(include_cognitive_notes),
        },
    }
    wire_body = instruction.request_body(request_payload)
    request_payload["body_sha256"] = transport.digest(wire_body)
    _atomic_write_bytes(call_dir / "request.json", seal.encode(request_payload))
    _atomic_write_bytes(
        call_dir / "dispatch.json",
        seal.encode({"delivery_state": "DISPATCHED", "dispatched_at_ms": now_ms}),
    )

    def _on_partial(p: Mapping[str, Any]) -> None:
        _atomic_write_bytes(call_dir / "partial_reply.json", seal.encode(dict(p)))

    try:
        reply = instruction.post_response(
            request_payload,
            str(llm_config.get("api_key") or ""),
            timeout=float(llm_config.get("timeout_s", 360.0)),
            idle_timeout=float(llm_config.get("idle_timeout_s", transport.DEFAULT_IDLE_TIMEOUT_S)),
            on_partial=_on_partial,
            receipt_clock=clock or (lambda: time.time_ns() // 1_000_000),
        )
    except Exception as exc:
        err_code = getattr(exc, "code", None)
        http_status = getattr(exc, "code", None) if isinstance(getattr(exc, "code", None), int) else None
        is_rejected = http_status is not None and 400 <= http_status < 500 and http_status != 408
        delivery_state = "PROVIDER_REJECTED" if is_rejected else "DELIVERY_UNKNOWN"
        _atomic_write_bytes(
            call_dir / "dispatch.json",
            seal.encode(
                {
                    "delivery_state": delivery_state,
                    "error": f"{type(exc).__name__}:{exc}"[:240],
                    "error_code": err_code if isinstance(err_code, str) else None,
                    "recorded_at_ms": int((clock or (lambda: time.time_ns() // 1_000_000))()),
                }
            ),
        )
        return {
            "status": "RETRYABLE_FAILURE" if delivery_state == "PROVIDER_REJECTED" else delivery_state,
            "hand_id": hand_dir.name,
            "attempt_id": attempt_id,
            "delivery_state": delivery_state,
            "error": str(exc),
        }

    # Save raw reply atomically BEFORE reducing/sealing so crash here never re-POSTs
    _atomic_write_bytes(call_dir / "reply.json", seal.encode(reply))
    rec_now = int((clock or (lambda: time.time_ns() // 1_000_000))())
    return _reduce_and_seal_saved_reply(
        hand_dir,
        attempt_id=attempt_id,
        model=str(reply.get("model") or request_payload["model"]),
        configuration_id=seal.identity("cfg", prompt_spec.get("prompt_version", "v22"), request_payload["model"]),
        decided_at_ms=int(reply.get("received_at_ms") or rec_now),
        recorded_at_ms=rec_now,
        request_payload=request_payload,
        raw_text=reply["text"],
        catalog=catalog,
        status="DECIDED",
    )


def freeze_and_advance_hand(
    dossier_root: Path,
    *,
    dossier_id: str,
    hand_id: str,
    expiry_ms: int,
    source: Mapping[str, Any],
    plugin: Any,
    llm_config: Mapping[str, Any],
    clock: Callable[[], int] | None = None,
    ntp_checker: Callable[[], Mapping[str, Any]] | None = None,
    check_ntp: bool = False,
    retry_budget_ms: int = DEFAULT_DEAL_RETRY_BUDGET_MS,
) -> dict[str, Any]:
    """Freeze evidence via any CognitivePlugin and advance directly to sealed decision.json."""
    now_ms = int((clock or (lambda: time.time_ns() // 1_000_000))())
    hand_dir = dossier_root / "dossiers" / dossier_id / "hands" / hand_id
    ctx = {"dossier_id": dossier_id, "hand_id": hand_id, "expiry_ms": expiry_ms, "now_ms": now_ms}

    if not (hand_dir / "evidence" / "identity.json").is_file():
        ev_dir = hand_dir / "evidence"
        ev_dir.mkdir(parents=True, exist_ok=True)
        rendered = str(plugin.render_evidence(source, ctx))
        input_bytes = rendered.encode("utf-8")
        source_bytes = seal.encode(dict(source))
        identity_doc = {
            "input_sha256": seal.sha(input_bytes),
            "source_sha256": seal.sha(source_bytes),
            "hand_frozen_at_ms": now_ms,
            "cognitive_plugin": getattr(plugin, "name", "custom"),
            "cognitive_version": getattr(plugin, "version", "v2.2"),
        }
        expected_doc = {
            "dossier_id": dossier_id,
            "hand_id": hand_id,
            "expiry_ms": int(expiry_ms),
            "verdict_seal": seal.VERDICT_SEAL,
            "plan": {
                "plan_id": f"cog:{getattr(plugin, 'name', 'custom')}",
                "verdict_interface": instruction.INTERFACE,
            },
        }
        _atomic_write_bytes(ev_dir / "input.md", input_bytes)
        _atomic_write_bytes(ev_dir / "source.json", source_bytes)
        _atomic_write_bytes(ev_dir / "identity.json", seal.encode(identity_doc))
        _atomic_write_bytes(hand_dir / "expected.json", seal.encode(expected_doc))

    prompt_spec = {
        "prompt_version": str(getattr(plugin, "version", "v2.2")),
        "system_prompt": str(plugin.system_prompt(ctx)),
    }
    return advance_hand(
        hand_dir,
        llm_config=llm_config,
        prompt_spec=prompt_spec,
        clock=clock,
        ntp_checker=ntp_checker,
        check_ntp=check_ntp,
        retry_budget_ms=retry_budget_ms,
        include_cognitive_notes=bool(getattr(plugin, "include_cognitive_notes", False)),
    )


def _find_pending_hands(root: Path) -> list[Path]:
    dossiers_dir = root / "dossiers"
    if not dossiers_dir.is_dir():
        return []
    pending: list[Path] = []
    for hand_dir in sorted(dossiers_dir.glob("*/hands/*")):
        if not hand_dir.is_dir():
            continue
        if (hand_dir / "decision.json").is_file():
            continue
        if (hand_dir / "expected.json").is_file() and (hand_dir / "evidence" / "identity.json").is_file():
            pending.append(hand_dir)
    return pending


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="xxproject V2.2 direct sealed deal runner")
    parser.add_argument("--root", default="/var/lib/xxproject/workbench/shadow_dossiers")
    parser.add_argument("--cognitive-spec", default=None)
    parser.add_argument("--schedule", default=None)
    parser.add_argument("--hand-dir", default=None)
    parser.add_argument("--check-ntp", action="store_true")
    parser.add_argument("--retry-budget-ms", type=int, default=DEFAULT_DEAL_RETRY_BUDGET_MS)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    try:
        from . import cognitive
    except ImportError:
        import cognitive

    plugin_name = "default_v1"
    include_notes = False
    if args.cognitive_spec:
        spec_path = Path(args.cognitive_spec)
        if spec_path.is_file():
            spec = cognitive.load_cognitive_spec(spec_path)
            plugin_name = str(spec.get("plugin") or plugin_name)
            include_notes = bool(spec.get("include_cognitive_notes", False))
    plugin = cognitive.get_plugin(plugin_name)
    include_notes = include_notes or bool(getattr(plugin, "include_cognitive_notes", False))

    schedule_doc = _read_optional(Path(args.schedule)) if args.schedule else None
    targets = [Path(args.hand_dir)] if args.hand_dir else _find_pending_hands(Path(args.root))
    if args.dry_run:
        print(json.dumps({
            "status": "DRY_RUN",
            "plugin": plugin.name,
            "schedule_version": (schedule_doc or {}).get("version") if isinstance(schedule_doc, Mapping) else None,
            "pending_hands": [str(p) for p in targets],
        }, ensure_ascii=False))
        return 0
    if not targets:
        print(json.dumps({"status": "IDLE", "pending_hands": 0}, ensure_ascii=False))
        return 0

    llm_config = transport.load_llm_config_from_env()
    if not llm_config.get("endpoint"):
        print(json.dumps({"status": "LLM_UNCONFIGURED", "pending_hands": [p.name for p in targets]}, ensure_ascii=False))
        return 1

    prompt_spec = {
        "prompt_version": str(getattr(plugin, "version", "v2.2")),
        "system_prompt": str(plugin.system_prompt({})),
    }
    results = []
    for hand_dir in targets:
        try:
            results.append(
                advance_hand(
                    hand_dir,
                    llm_config=llm_config,
                    prompt_spec=prompt_spec,
                    check_ntp=bool(args.check_ntp),
                    retry_budget_ms=int(args.retry_budget_ms),
                    include_cognitive_notes=include_notes,
                )
            )
        except Exception as exc:
            results.append({"status": "ERROR", "hand_id": hand_dir.name, "error": f"{type(exc).__name__}:{exc}"})
    print(json.dumps({"status": "OK", "results": results}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

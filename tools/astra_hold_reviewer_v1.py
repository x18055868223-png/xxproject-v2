"""Isolated P5 position hold reviewer with dual-proof exit authorization.

Required position-lifecycle component (not passive observation). Operates directly on
`ExecutionStore(read_only=True)`, verified sealed `decision.json`, post-ES index facts,
and `hands/<hand_id>/events/`. Zero dependency on Workbench, ResearchArchive, or M1 locking.
"""
from __future__ import annotations

from decimal import Decimal
import argparse
import json
import os
from pathlib import Path
import time
from typing import Any, Callable, Mapping, Sequence
from urllib.request import Request, urlopen

try:
    from . import astra_decision_seal_v1 as seal
    from . import astra_exec_contracts_v1 as contracts
    from . import astra_financial_instruction as instruction
    from . import astra_llm_transport_v1 as transport
except ImportError:
    import astra_decision_seal_v1 as seal
    import astra_exec_contracts_v1 as contracts
    import astra_financial_instruction as instruction
    import astra_llm_transport_v1 as transport


HOLD_SYSTEM_PROMPT = (
    "你是中性回路实盘持仓复核 AI。只可调用 deliver_hold_verdict 输出 HOLD、REVOKE 或 UNKNOWN，"
    "严禁改选 Put/Call；REVOKE 必须同时具备真实短腿已触及证据与独立 C 条款破坏。"
)
# Aligned with ExecutionCoordinator ExecConfig.status_stale_age_ms (45s: covers 5s active / 30s+15s idle flush cadence).
DEFAULT_MAX_STATUS_AGE_MS = contracts.ExecConfig().status_stale_age_ms


class StaleExecStatusError(ValueError):
    """Raised when Coordinator `public_status.json` fails timestamp freshness validation."""


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{time.time_ns()}")
    data = seal.encode(dict(payload))
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _record_hold_review_failure(
    hand_dir: Path,
    *,
    episode: contracts.EpisodeState,
    review_id: str,
    stage: str,
    exc: Exception,
    now_ms: int,
) -> dict[str, Any]:
    fail_id = f"hold_fail_{review_id}_{now_ms}"
    ev_dir = hand_dir / "events"
    err_str = f"{type(exc).__name__}:{exc}"[:240]
    with seal.hand_exclusive_lock(hand_dir, timeout_s=5.0):
        _atomic_write_json(
            ev_dir / f"{fail_id}.json",
            {
                "event_id": fail_id,
                "kind": "HOLD_REVIEW_FAILED",
                "episode_id": episode.p5_episode_id,
                "recorded_at_ms": int(now_ms),
                "body": {
                    "review_id": review_id,
                    "stage": stage,
                    "exec_episode_id": episode.episode_id,
                    "hand_id": hand_dir.name,
                    "error": err_str,
                },
            },
        )
    return {
        "status": "HOLD_REVIEW_FAILED",
        "review_id": review_id,
        "stage": stage,
        "event_id": fail_id,
        "error": str(exc),
    }


def evaluate_post_es_touch(
    *,
    side: str,
    short_strike_usd: Decimal,
    es_fill_at_ms: int | None,
    index_points: Sequence[tuple[int, float | Decimal]],
) -> dict[str, Any]:
    """Verify whether BTC_USD reached or breached the short strike strictly at/after ES fill."""
    if es_fill_at_ms is None or es_fill_at_ms <= 0:
        return {"status": "UNKNOWN", "qualified": False, "reason": "es_fill_timestamp_unavailable"}
    post_pts = sorted(
        ((int(ts), Decimal(str(px))) for ts, px in index_points if int(ts) >= int(es_fill_at_ms) and Decimal(str(px)) > 0),
        key=lambda row: row[0],
    )
    if not post_pts:
        return {"status": "UNKNOWN", "qualified": False, "reason": "no_post_es_index_samples"}
    touch_pts = [
        (ts, px)
        for ts, px in post_pts
        if (px <= short_strike_usd if side == "put" else px >= short_strike_usd)
    ]
    if touch_pts:
        wt, wp = touch_pts[0]
        return {
            "status": "CONFIRMED_TOUCHED",
            "qualified": True,
            "witness_point": {"timestamp_ms": wt, "price_usd": str(wp)},
            "sample_count": len(post_pts),
        }
    return {
        "status": "NOT_OBSERVED_SUFFICIENT_COVERAGE",
        "qualified": False,
        "witness_point": None,
        "sample_count": len(post_pts),
    }


def _position_scope(episode: contracts.EpisodeState) -> str:
    post_es = episode.matched_qty_btc > contracts.ZERO or episode.entry_closed
    return "POST_ES_POSITION" if (post_es and episode.matched_qty_btc > contracts.ZERO) else "PRE_ES_ENTRY"


def _fetch_incremental_market_context(workbench_url: str | None, *, token: str = "", timeout_s: float = 3.0) -> str:
    """Read-only fail-soft summary of fresh market context (flow/gamma/vol) beyond raw spot/index touch."""
    base = (workbench_url or "").strip().rstrip("/")
    if not base or base.lower() in {"none", "off"}:
        return ""
    try:
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = Request(f"{base}/api/workbench?view=full", headers=headers, method="GET")
        with urlopen(req, timeout=timeout_s) as resp:
            view = json.loads(resp.read().decode("utf-8"))
        if not isinstance(view, Mapping):
            return ""
        m_ctx = view.get("market_context") if isinstance(view.get("market_context"), Mapping) else {}
        m_facts = m_ctx.get("market_facts") if isinstance(m_ctx.get("market_facts"), Mapping) else {}
        parts: list[str] = []
        vp = m_facts.get("volume_price") if isinstance(m_facts.get("volume_price"), Mapping) else {}
        if vp:
            parts.append(f"volume_price={json.dumps(dict(vp), ensure_ascii=False, sort_keys=True)[:600]}")
        eg = view.get("expiry_gamma") if isinstance(view.get("expiry_gamma"), Mapping) else {}
        if eg and not eg.get("stale"):
            parts.append(f"expiry_gamma={json.dumps({k: eg[k] for k in ('walls', 'atm_iv_pct', 'expected_move_usd') if k in eg}, ensure_ascii=False, sort_keys=True)[:300]}")
        return "\n".join(parts)
    except Exception:
        return ""


def review_active_episode(
    *,
    episode: contracts.EpisodeState,
    hand_dir: Path,
    index_points: Sequence[tuple[int, float | Decimal]],
    llm_config: Mapping[str, Any],
    spot_usd: Decimal,
    extra_evidence_summary: str = "",
    clock: Callable[[], int] | None = None,
    recheck_episode: Callable[[], contracts.EpisodeState | None] | None = None,
) -> dict[str, Any]:
    """Run one typed P5 hold review for an active episode and write its P5 hand event."""
    now_ms = int((clock or (lambda: time.time_ns() // 1_000_000))())
    if episode.cashflow_settled or episode.exit_latched:
        return {"status": "SKIPPED_TERMINAL", "episode_id": episode.episode_id}

    review_id = seal.identity("rev", episode.episode_id, hand_dir.name, now_ms)
    try:
        sealed = seal.verify_sealed_hand_decision(hand_dir, expected_dossier_id=episode.dossier_id)
    except Exception as exc:
        return _record_hold_review_failure(
            hand_dir,
            episode=episode,
            review_id=review_id,
            stage="sealed_evidence_verify",
            exc=exc,
            now_ms=now_ms,
        )
    cond_plan = sealed["condition_plan"] or {}
    c_text = str(cond_plan.get("accepted_conditions") or "")
    cond_sha = str(sealed["condition_sha256"])

    es_fill_ms = episode.m1_entry_at_ms or episode.entry_closed_at_ms
    if spot_usd <= contracts.ZERO or not index_points:
        return _record_hold_review_failure(
            hand_dir,
            episode=episode,
            review_id=review_id,
            stage="incomplete_evidence",
            exc=ValueError("empty_or_invalid_market_index_data"),
            now_ms=now_ms,
        )
    position_scope = _position_scope(episode)
    if position_scope == "POST_ES_POSITION":
        touch_eval = evaluate_post_es_touch(
            side=episode.side,
            short_strike_usd=episode.short_strike_usd,
            es_fill_at_ms=es_fill_ms,
            index_points=index_points,
        )
        if touch_eval.get("status") == "UNKNOWN":
            return _record_hold_review_failure(
                hand_dir,
                episode=episode,
                review_id=review_id,
                stage="incomplete_evidence",
                exc=ValueError(str(touch_eval.get("reason") or "post_es_touch_unknown")),
                now_ms=now_ms,
            )
    else:
        touch_eval = {"status": "PRE_ES_UNFILLED", "qualified": False}

    # Pre-POST applicability & freshness guard: re-verify live status right before invoking the model.
    if recheck_episode is not None:
        recheck_now = int((clock or (lambda: time.time_ns() // 1_000_000))())
        try:
            latest_ep = recheck_episode()
        except StaleExecStatusError as exc:
            return _record_hold_review_failure(
                hand_dir,
                episode=episode,
                review_id=review_id,
                stage="stale_exec_status",
                exc=exc,
                now_ms=recheck_now,
            )
        except Exception as exc:
            return _record_hold_review_failure(
                hand_dir,
                episode=episode,
                review_id=review_id,
                stage="pre_post_status_changed",
                exc=exc,
                now_ms=recheck_now,
            )
        if (
            latest_ep is None
            or latest_ep.cashflow_settled
            or latest_ep.exit_latched
            or latest_ep.episode_id != episode.episode_id
            or latest_ep.hand_id != episode.hand_id
            or latest_ep.dossier_id != episode.dossier_id
            or _position_scope(latest_ep) != position_scope
        ):
            reason = (
                "episode_cleared_or_settled"
                if latest_ep is None or latest_ep.cashflow_settled
                else (
                    f"episode_exit_latched:{latest_ep.exit_latch_reason}"
                    if latest_ep.exit_latched
                    else (
                        f"episode_switched:{latest_ep.episode_id}"
                        if latest_ep.episode_id != episode.episode_id or latest_ep.hand_id != episode.hand_id
                        else f"position_scope_changed:{_position_scope(latest_ep)}"
                    )
                )
            )
            return _record_hold_review_failure(
                hand_dir,
                episode=episode,
                review_id=review_id,
                stage="pre_post_status_changed",
                exc=ValueError(reason),
                now_ms=recheck_now,
            )

    clean_extra_ev = str(extra_evidence_summary or "").strip()
    has_independent_c_evidence = bool(clean_extra_ev)
    inc_facts_text = (
        clean_extra_ev
        if has_independent_c_evidence
        else "UNAVAILABLE (only spot/index path observed; independent C-clause evidence unavailable — cannot authorize discretionary REVOKE solely from spot/touch)."
    )
    prompt_body = (
        f"Episode: {episode.episode_id} ({episode.short_instrument} / {episode.long_instrument})\n"
        f"Side: {episode.side}, Short Strike: {episode.short_strike_usd}, Spot: {spot_usd}\n"
        f"Position Scope: {position_scope}, Touch Status: {touch_eval['status']}\n"
        f"Original C Clauses:\n{c_text}\n"
        f"Incremental Facts:\n{inc_facts_text}\n"
    )
    input_sha = seal.sha(prompt_body.encode("utf-8"))
    endpoint = instruction.responses_endpoint(str(llm_config["endpoint"]))
    request_payload = {
        "verdict_interface": instruction.HOLD_INTERFACE,
        "review_id": review_id,
        "model": str(llm_config["model"]),
        "endpoint": endpoint,
        "parameters": {
            "reasoning_effort": str(llm_config.get("reasoning_effort", "high")),
            "max_tokens": int(llm_config.get("max_tokens", 12_000)),
        },
        "messages": [
            {"role": "system", "content": HOLD_SYSTEM_PROMPT},
            {"role": "user", "content": prompt_body},
        ],
        "metadata": {"review_id": review_id, "episode_id": episode.episode_id, "hand_id": hand_dir.name},
    }
    wire_body = instruction.hold_request_body(request_payload)
    request_payload["body_sha256"] = transport.digest(wire_body)

    ev_dir = hand_dir / "events"
    try:
        reply = instruction.post_response(
            request_payload,
            str(llm_config.get("api_key") or ""),
            timeout=float(llm_config.get("hold_timeout_s", llm_config.get("timeout_s", 300.0))),
            idle_timeout=float(llm_config.get("idle_timeout_s", transport.DEFAULT_IDLE_TIMEOUT_S)),
            receipt_clock=clock or (lambda: time.time_ns() // 1_000_000),
        )
        verdict, detail = instruction.reduce_hold_response(instruction.unwrap_terminal_response(reply["text"]))
    except Exception as exc:
        return _record_hold_review_failure(
            hand_dir,
            episode=episode,
            review_id=review_id,
            stage="llm_delivery",
            exc=exc,
            now_ms=int((clock or (lambda: time.time_ns() // 1_000_000))()),
        )

    fin_ms = int((clock or (lambda: time.time_ns() // 1_000_000))())
    if verdict == "HOLD":
        ev_id = f"hold_{review_id}_{fin_ms}"
        with seal.hand_exclusive_lock(hand_dir, timeout_s=5.0):
            _atomic_write_json(
                ev_dir / f"{ev_id}.json",
                {
                    "event_id": ev_id,
                    "kind": "AI_HOLD",
                    "episode_id": episode.p5_episode_id,
                    "decided_at_ms": fin_ms,
                    "recorded_at_ms": fin_ms,
                    "body": {"review_id": review_id, "verdict": "HOLD", **detail},
                },
            )
        return {"status": "AI_HOLD", "review_id": review_id, "verdict": "HOLD"}

    if verdict == "UNKNOWN":
        ev_id = f"unknown_{review_id}_{fin_ms}"
        with seal.hand_exclusive_lock(hand_dir, timeout_s=5.0):
            _atomic_write_json(
                ev_dir / f"{ev_id}.json",
                {
                    "event_id": ev_id,
                    "kind": "AI_HOLD_UNKNOWN",
                    "episode_id": episode.p5_episode_id,
                    "decided_at_ms": fin_ms,
                    "recorded_at_ms": fin_ms,
                    "body": {"review_id": review_id, "verdict": "UNKNOWN", **detail},
                },
            )
        return {"status": "AI_HOLD_UNKNOWN", "review_id": review_id, "verdict": "UNKNOWN"}

    # REVOKE: strict dual-proof authorization (NEVER auto-unlock exit on unconfirmed touch!)
    ev_id = f"revoke_{review_id}_{fin_ms}"
    common_body = {
        "review_id": review_id,
        "input_sha256": input_sha,
        "affected_conditions": detail["affected_conditions"],
        "public_reply": detail["public_reply"],
        "key_facts": detail["key_facts"],
    }
    c_basis_text = str((detail.get("key_facts") or {}).get("c_basis") or "").strip()
    if (
        position_scope == "POST_ES_POSITION"
        and touch_eval.get("status") == "CONFIRMED_TOUCHED"
        and has_independent_c_evidence
        and bool(detail.get("affected_conditions"))
        and bool(c_basis_text)
    ):
        body = {
            **common_body,
            "shadow_action": "REVOKE_DISCRETIONARY",
            "protocol_status": "DISCRETIONARY_REVOKE",
            "discretionary_revoke_attribution": "VERIFIED",
            "revoke_authorization": {
                "version": "live_revoke_auth@1",
                "authorized": True,
                "dossier_id": episode.dossier_id,
                "hand_id": hand_dir.name,
                "p5_episode_id": episode.p5_episode_id,
                "review_id": review_id,
                "input_sha256": input_sha,
                "condition_sha256": cond_sha,
                "c_ids": detail["affected_conditions"],
                "auth_context_ref": f"reviews/{review_id}",
                "scope": "POST_ES_POSITION",
                "path": "POST_ES_DISCRETIONARY",
                "exec_episode_id": episode.episode_id,
                "es_fill_at_ms": es_fill_ms,
                "touch_status": "CONFIRMED_TOUCHED",
                "touch_witness": touch_eval["witness_point"],
            },
        }
        auth_status = "AI_REVOKE_AUTHORIZED"
    elif position_scope == "PRE_ES_ENTRY":
        body = {
            **common_body,
            "shadow_action": "REVOKE_DISCRETIONARY",
            "protocol_status": "DISCRETIONARY_REVOKE",
            "discretionary_revoke_attribution": "VERIFIED",
            "revoke_authorization": {
                "version": "live_revoke_auth@1",
                "authorized": True,
                "dossier_id": episode.dossier_id,
                "hand_id": hand_dir.name,
                "p5_episode_id": episode.p5_episode_id,
                "review_id": review_id,
                "input_sha256": input_sha,
                "condition_sha256": cond_sha,
                "c_ids": detail["affected_conditions"],
                "auth_context_ref": f"reviews/{review_id}",
                "scope": "PRE_ES_ENTRY",
                "path": "PRE_ES_ENTRY",
                "exec_episode_id": episode.episode_id,
            },
        }
        auth_status = "AI_REVOKE_PRE_ES_HALT"
    else:
        unver_reason = (
            "missing_independent_c_clause_evidence"
            if (position_scope == "POST_ES_POSITION" and touch_eval.get("status") == "CONFIRMED_TOUCHED" and not has_independent_c_evidence)
            else "short_strike_touch_unconfirmed"
        )
        body = {
            **common_body,
            "shadow_action": "REVOKE_UNVERIFIED_ATTRIBUTION",
            "protocol_status": "DISCRETIONARY_REVOKE_UNVERIFIED",
            "discretionary_revoke_attribution": "UNVERIFIED",
            "touch_status": touch_eval.get("status"),
            "unverified_reason": unver_reason,
        }
        auth_status = "AI_REVOKE_UNVERIFIED"

    with seal.hand_exclusive_lock(hand_dir, timeout_s=5.0):
        _atomic_write_json(
            ev_dir / f"{ev_id}.json",
            {
                "event_id": ev_id,
                "kind": "AI_REVOKE",
                "episode_id": episode.p5_episode_id,
                "decided_at_ms": fin_ms,
                "recorded_at_ms": fin_ms,
                "observed_at_ms": fin_ms,
                "body": body,
            },
        )
    return {"status": auth_status, "review_id": review_id, "verdict": "REVOKE"}


def _episode_from_public_status(
    status_path: Path,
    *,
    now_ms: int | None = None,
    max_age_ms: int = DEFAULT_MAX_STATUS_AGE_MS,
) -> contracts.EpisodeState | None:
    """Reconstruct read-only EpisodeState from Coordinator `public_status.json` (`0o644`) after freshness validation."""
    doc = json.loads(status_path.read_bytes().decode("utf-8"))
    if not isinstance(doc, Mapping):
        raise StaleExecStatusError("public_status_not_mapping")
    gen_ms = doc.get("generated_at_ms")
    if type(gen_ms) is not int or gen_ms <= 0:
        raise StaleExecStatusError("missing_or_invalid_generated_at_ms")
    if doc.get("stale") is True or str(doc.get("health") or "").upper() == "STALE":
        raise StaleExecStatusError("status_marked_stale")
    ref_now = int(now_ms if now_ms is not None else time.time() * 1000)
    age_ms = ref_now - gen_ms
    if age_ms < -5_000:
        raise StaleExecStatusError(f"future_status_timestamp:age_ms={age_ms}")
    limit_ms = max(1, int(max_age_ms))
    if age_ms > limit_ms:
        raise StaleExecStatusError(f"status_expired:age_ms={age_ms}>max_age_ms={limit_ms}")
    active = doc.get("active_episode")
    if not isinstance(active, Mapping):
        return None
    D = contracts.D
    m1 = active.get("m1_status") if isinstance(active.get("m1_status"), Mapping) else {}
    tp = active.get("tp") if isinstance(active.get("tp"), Mapping) else {}
    raw_interval = m1.get("check_interval_ms")
    return contracts.EpisodeState(
        episode_id=str(active["episode_id"]),
        env=str(active.get("env") or ""),
        subaccount_id=str(doc.get("subaccount_id") or ""),
        dossier_id=str(active["dossier_id"]),
        hand_id=str(active["hand_id"]),
        p5_episode_id=str(active.get("p5_episode_id") or ""),
        side=str(active["side"]),
        short_instrument=str(active["short_instrument"]),
        long_instrument=str(active["long_instrument"]),
        short_strike_usd=D(str(active["short_strike_usd"])),
        long_strike_usd=D(str(active["long_strike_usd"])),
        expiry_ms=int(active["expiry_ms"]),
        contract_hash="",
        phase=contracts.LifecyclePhase(str(active["phase"])),
        created_at_ms=int(active["created_at_ms"]),
        decided_at_ms=int(active.get("decided_at_ms") or 0),
        link_recorded_at_ms=int(active.get("link_recorded_at_ms") or 0),
        auth_epoch=int(active.get("auth_epoch") or 0),
        target_qty_btc=D(str(active.get("target_qty_btc") or "0.1")),
        entry_spot_usd=D(str(active.get("entry_spot_usd") or "0")),
        entry_started_at_ms=active.get("entry_started_at_ms"),
        entry_halted=bool(active.get("entry_halted", False)),
        entry_halt_reason=active.get("entry_halt_reason"),
        entry_closed=bool(active.get("entry_closed", False)),
        entry_closed_at_ms=active.get("entry_closed_at_ms"),
        entry_closure_reason=active.get("entry_closure_reason"),
        matched_qty_btc=D(str(active.get("matched_qty_btc") or "0")),
        matched_net_credit_btc=D(str(active.get("matched_net_credit_btc") or "0")),
        unmatched_prot_qty_btc=D(str(active.get("unmatched_prot_qty_btc") or "0")),
        unmatched_prot_cost_btc=D(str(active.get("unmatched_prot_cost_btc") or "0")),
        tp_budget_total_btc=D(str(tp.get("budget_total_btc") or "0")),
        tp_cap_init_btc=D(str(tp.get("cap_init_btc") or "0")),
        exit_latched=bool(active.get("exit_latched", False)),
        exit_latch_reason=active.get("exit_latch_reason"),
        exit_started_at_ms=active.get("exit_started_at_ms"),
        short_liability_cleared=bool(active.get("short_liability_cleared", False)),
        inventory_cleared=bool(active.get("inventory_cleared", False)),
        cashflow_settled=bool(active.get("cashflow_settled", False)),
        terminal_outcome=active.get("terminal_outcome"),
        m1_invalidation=m1.get("invalidation"),
        m1_check_interval_ms=int(raw_interval) if isinstance(raw_interval, int) and raw_interval > 0 else 300_000,
        m1_entry_at_ms=m1.get("entry_at_ms"),
        m1_entry_index_usd=D(str(m1["entry_index_usd"])) if m1.get("entry_index_usd") is not None else None,
        m1_last_checked_at_ms=m1.get("last_checked_at_ms"),
        m1_triggered_at_ms=m1.get("triggered_at_ms"),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="xxproject V2.2 isolated P5 hold reviewer")
    parser.add_argument("--exec-status", default=None)
    parser.add_argument("--exec-db", default=None)
    parser.add_argument("--dossier-root", required=True)
    parser.add_argument("--cooldown-file", default=os.environ.get("ASTRA_DERIBIT_COOLDOWN_FILE"))
    parser.add_argument("--deribit-base-url", default=None)
    parser.add_argument("--workbench-url", default=os.environ.get("ASTRA_WORKBENCH_URL", "http://127.0.0.1:8895"))
    parser.add_argument("--max-status-age-ms", type=int, default=DEFAULT_MAX_STATUS_AGE_MS)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    recheck_fn: Callable[[], contracts.EpisodeState | None]
    if args.exec_status or not args.exec_db:
        status_path = Path(args.exec_status or "/var/lib/xxproject/execution/public_status.json")
        if not status_path.is_file():
            print(json.dumps({"status": "NO_EXEC_STATUS", "exec_status": str(status_path)}, ensure_ascii=False))
            return 0
        recheck_fn = lambda: _episode_from_public_status(status_path, max_age_ms=int(args.max_status_age_ms))
        try:
            ep = recheck_fn()
        except (StaleExecStatusError, ValueError, json.JSONDecodeError, OSError) as exc:
            try:
                raw_st = json.loads(status_path.read_bytes().decode("utf-8"))
                act = raw_st.get("active_episode") if isinstance(raw_st, Mapping) else None
                if isinstance(act, Mapping) and act.get("dossier_id") and act.get("hand_id") and act.get("episode_id"):
                    stale_hand = Path(args.dossier_root) / "dossiers" / str(act["dossier_id"]) / "hands" / str(act["hand_id"])
                    if stale_hand.is_dir():
                        st_now = int(time.time() * 1000)
                        st_ep = contracts.EpisodeState(
                            episode_id=str(act["episode_id"]),
                            env=str(act.get("env") or ""),
                            subaccount_id=str(raw_st.get("subaccount_id") or ""),
                            dossier_id=str(act["dossier_id"]),
                            hand_id=str(act["hand_id"]),
                            p5_episode_id=str(act.get("p5_episode_id") or ""),
                            side=str(act.get("side") or "put"),
                            short_instrument=str(act.get("short_instrument") or ""),
                            long_instrument=str(act.get("long_instrument") or ""),
                            short_strike_usd=contracts.D("0"),
                            long_strike_usd=contracts.D("0"),
                            expiry_ms=int(act.get("expiry_ms") or 0),
                            contract_hash="",
                            phase=contracts.LifecyclePhase.TP_MANAGED,
                            created_at_ms=int(act.get("created_at_ms") or 0),
                            decided_at_ms=int(act.get("decided_at_ms") or 0),
                            link_recorded_at_ms=0,
                            auth_epoch=0,
                            target_qty_btc=contracts.D("0.1"),
                            entry_spot_usd=contracts.D("0"),
                        )
                        _record_hold_review_failure(
                            stale_hand,
                            episode=st_ep,
                            review_id=seal.identity("rev", st_ep.episode_id, stale_hand.name, st_now),
                            stage="stale_exec_status",
                            exc=exc,
                            now_ms=st_now,
                        )
            except Exception:
                pass
            print(
                json.dumps(
                    {"status": "STALE_EXEC_STATUS", "reason": str(exc), "exec_status": str(status_path)},
                    ensure_ascii=False,
                )
            )
            return 0
    else:
        exec_db = Path(args.exec_db)
        if not exec_db.is_file():
            print(json.dumps({"status": "NO_EXEC_DB", "exec_db": str(exec_db)}, ensure_ascii=False))
            return 0
        try:
            from .astra_exec_store_v1 import ExecutionStore
        except ImportError:
            from astra_exec_store_v1 import ExecutionStore
        def _read_db_active() -> contracts.EpisodeState | None:
            st_ro = ExecutionStore(exec_db, read_only=True)
            try:
                return st_ro.get_active_episode()
            finally:
                st_ro.close()

        recheck_fn = _read_db_active
        ep = _read_db_active()

    try:
        from .astra_deribit_public_v1 import DeribitPublicClient, MAINNET_BASE_URL
    except ImportError:
        from astra_deribit_public_v1 import DeribitPublicClient, MAINNET_BASE_URL

    if ep is None or ep.cashflow_settled or ep.exit_latched:
        print(json.dumps({"status": "IDLE"}, ensure_ascii=False))
        return 0

    hand_dir = Path(args.dossier_root) / "dossiers" / ep.dossier_id / "hands" / ep.hand_id
    if not (hand_dir / "decision.json").is_file():
        print(json.dumps({"status": "HAND_NOT_FOUND", "hand_id": ep.hand_id}, ensure_ascii=False))
        return 0

    if args.dry_run:
        print(json.dumps({"status": "DRY_RUN", "episode_id": ep.episode_id, "hand_id": ep.hand_id}, ensure_ascii=False))
        return 0

    llm_config = transport.load_llm_config_from_env()
    if not llm_config.get("endpoint"):
        print(json.dumps({"status": "LLM_UNCONFIGURED", "episode_id": ep.episode_id}, ensure_ascii=False))
        return 1

    client = DeribitPublicClient(
        base_url=args.deribit_base_url or MAINNET_BASE_URL,
        cooldown_path=args.cooldown_file,
    )
    fetch_now_ms = int(time.time() * 1000)
    try:
        spot_usd = client.get_index_price("btc_usd")
        index_points = client.get_index_chart_data("btc_usd", "1d")
        if spot_usd <= 0 or not index_points:
            raise ValueError("empty_or_invalid_deribit_index_data")
    except Exception as exc:
        fail_res = _record_hold_review_failure(
            hand_dir,
            episode=ep,
            review_id=seal.identity("rev", ep.episode_id, hand_dir.name, fetch_now_ms),
            stage="deribit_market_fetch",
            exc=exc,
            now_ms=fetch_now_ms,
        )
        print(json.dumps(fail_res, ensure_ascii=False))
        return 0

    wb_token = str(os.environ.get("ASTRA_WORKBENCH_TOKEN") or "").strip()
    extra_ev = _fetch_incremental_market_context(args.workbench_url, token=wb_token, timeout_s=3.0)
    res = review_active_episode(
        episode=ep,
        hand_dir=hand_dir,
        index_points=index_points,
        llm_config=llm_config,
        spot_usd=spot_usd,
        extra_evidence_summary=extra_ev,
        recheck_episode=recheck_fn,
    )
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

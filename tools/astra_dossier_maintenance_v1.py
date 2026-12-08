"""Isolated dossier maintenance and admission-reject / live-settlement archival sidecar.

Single SSOT for canonical `hand_admission_reject_archive@1` and `live_execution_archive@1`
archival across V2.2 (`DIRECT_SEALED`) and V2.1 dossiers. Failures here never block business paths.
"""
from __future__ import annotations

import argparse
from decimal import Decimal
import json
import os
from pathlib import Path
import time
from typing import Any, Callable, Mapping

try:
    from . import astra_decision_seal_v1 as seal
    from . import astra_exec_contracts_v1 as exec_contracts
except ImportError:
    import astra_decision_seal_v1 as seal
    import astra_exec_contracts_v1 as exec_contracts

LIVE_ECO_SCALAR_KEYS = (
    "actual_exit_reason",
    "terminal_outcome",
    "final_phase",
    "realized_pnl_btc",
    "actual_fees_btc",
    "settlement_pnl_btc",
    "cashflow_btc",
    "ep_filled_btc",
    "es_filled_btc",
    "matched_qty_btc",
    "matched_net_credit_btc",
)
LIVE_ECO_NUMERIC_KEYS = frozenset({
    "realized_pnl_btc",
    "actual_fees_btc",
    "settlement_pnl_btc",
    "cashflow_btc",
    "ep_filled_btc",
    "es_filled_btc",
    "matched_qty_btc",
    "matched_net_credit_btc",
})


def _read_json_mapping(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    try:
        doc = json.loads(path.read_bytes().decode("utf-8"))
        return dict(doc) if isinstance(doc, Mapping) else None
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return None


def norm_eco_val(key_name: str, value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if key_name in LIVE_ECO_NUMERIC_KEYS:
        try:
            dval = Decimal(str(value).strip())
            if dval.is_finite():
                return exec_contracts.dec_str(dval)
        except Exception:
            pass
    return value


def has_real_live_fill(item: Mapping[str, Any]) -> bool:
    """Single authority deciding whether a LIVE execution item incurred real exchange fills."""
    if not isinstance(item, Mapping):
        return False
    if item.get("has_real_fill") is True:
        return True
    ledger = item.get("ledger") if isinstance(item.get("ledger"), Mapping) else {}
    entry = ledger.get("entry") if isinstance(ledger.get("entry"), Mapping) else {}
    for src in (item, entry):
        for key_name in ("ep_filled_btc", "es_filled_btc", "matched_qty_btc"):
            raw = src.get(key_name)
            if isinstance(raw, bool) or raw is None:
                continue
            try:
                if Decimal(str(raw).strip()) > Decimal("0"):
                    return True
            except Exception:
                continue
    trades = ledger.get("trades") if isinstance(ledger.get("trades"), list) else item.get("trades")
    return isinstance(trades, list) and len(trades) > 0


def live_revision_diffs(current_doc: Mapping[str, Any], candidate_doc: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    diffs: dict[str, dict[str, Any]] = {}
    for k in LIVE_ECO_SCALAR_KEYS:
        if k not in current_doc:
            continue
        cur_v = norm_eco_val(k, current_doc.get(k))
        cand_v = norm_eco_val(k, candidate_doc.get(k))
        if cur_v != cand_v:
            diffs[k] = {"before": current_doc.get(k), "after": candidate_doc.get(k)}
    for k in ("trades", "two_stage_settlement"):
        if k not in current_doc:
            continue
        cur_v = current_doc.get(k)
        cand_v = candidate_doc.get(k)
        if cur_v != cand_v:
            diffs[k] = {"before": cur_v, "after": cand_v}
    return diffs


def valid_live_settlement(hand_dir: Path) -> dict[str, Any] | None:
    doc = _read_json_mapping(hand_dir / "tracking" / "live_settlement.json")
    if (
        isinstance(doc, dict)
        and doc.get("schema") == "live_execution_archive@1"
        and doc.get("hand_id") == hand_dir.name
        and doc.get("dossier_id") == hand_dir.parent.parent.name
        and isinstance(doc.get("exec_episode_id"), str)
        and bool(doc.get("exec_episode_id", "").strip())
    ):
        return doc
    return None


def valid_admission_reject_archive(hand_dir: Path) -> dict[str, Any] | None:
    doc = _read_json_mapping(hand_dir / "tracking" / "admission_reject.json")
    if (
        isinstance(doc, dict)
        and doc.get("schema") == "hand_admission_reject_archive@1"
        and doc.get("hand_id") == hand_dir.name
        and doc.get("dossier_id") == hand_dir.parent.parent.name
        and isinstance(doc.get("reason"), str)
        and bool(doc.get("reason", "").strip())
    ):
        return doc
    return None


def read_hand_admission_rejects_projection(
    exec_status_path: Path | str | None = None,
    rejects_path: Path | str | None = None,
) -> dict[str, dict[str, Any]]:
    """Read authoritative per-hand reject projection (`hand_admission_rejects.json`), falling back to `public_status.json`."""
    rej_file = Path(rejects_path) if rejects_path else None
    if rej_file is None:
        cand_env = os.environ.get("ASTRA_EXEC_REJECTS_PATH")
        if cand_env:
            rej_file = Path(cand_env)
    status_ref = exec_status_path or os.environ.get("ASTRA_EXEC_STATUS_PATH")
    if rej_file is None and status_ref:
        rej_file = Path(status_ref).parent / "hand_admission_rejects.json"
    if rej_file is None:
        default_rej = Path("/var/lib/xxproject/execution/hand_admission_rejects.json")
        if default_rej.is_file():
            rej_file = default_rej
    rej_doc = _read_json_mapping(rej_file)
    if isinstance(rej_doc, Mapping) and isinstance(rej_doc.get("rejects"), Mapping):
        return {
            str(k): dict(v)
            for k, v in rej_doc["rejects"].items()
            if isinstance(k, str) and isinstance(v, Mapping)
        }
    status_cand = Path(status_ref) if status_ref else Path("/var/lib/xxproject/execution/public_status.json")
    st_doc = _read_json_mapping(status_cand)
    if isinstance(st_doc, Mapping) and isinstance(st_doc.get("hand_admission_rejects"), Mapping):
        return {
            str(k): dict(v)
            for k, v in st_doc["hand_admission_rejects"].items()
            if isinstance(k, str) and isinstance(v, Mapping)
        }
    return {}


def active_or_filled_live_hand_keys_checked(
    exec_status_path: Path | str | None = None,
    *,
    settled_ledger_path: Path | str | None = None,
    now_ms: int | None = None,
    require_healthy_status: bool = False,
) -> tuple[set[Any], bool]:
    """Return `(hand keys holding/settled real LIVE responsibility, projection_read_ok)`."""
    keys: set[Any] = set()
    ok = True
    status_ref = exec_status_path or os.environ.get("ASTRA_EXEC_STATUS_PATH")
    base_dir = Path(status_ref).parent if status_ref else Path("/var/lib/xxproject/execution")
    ledger_file = Path(settled_ledger_path) if settled_ledger_path else (base_dir / "settled_ledger.json")
    if ledger_file.is_file():
        sdoc = _read_json_mapping(ledger_file)
        if not isinstance(sdoc, Mapping) or not isinstance(sdoc.get("episodes"), list):
            ok = False
        else:
            for ep in sdoc["episodes"]:
                if isinstance(ep, Mapping) and ep.get("hand_id") and has_real_live_fill(ep):
                    hid = str(ep["hand_id"]).strip()
                    keys.add(hid)
                    did = str(ep.get("dossier_id") or "").strip()
                    if did:
                        keys.add((did, hid))
    status_file = Path(status_ref) if status_ref else (base_dir / "public_status.json")
    if status_file.is_file():
        pdoc = _read_json_mapping(status_file)
        if not isinstance(pdoc, Mapping):
            ok = False
        else:
            if require_healthy_status and not exec_contracts.is_healthy_live_exec_status(pdoc, now_ms=now_ms):
                ok = False
            candidates: list[Any] = [pdoc.get("active_episode")]
            hist = pdoc.get("history_episodes")
            if isinstance(hist, list):
                candidates.extend(hist)
            for ep in candidates:
                if not isinstance(ep, Mapping) or not ep.get("hand_id"):
                    continue
                if ep.get("cashflow_settled") is not True or has_real_live_fill(ep):
                    hid = str(ep["hand_id"]).strip()
                    keys.add(hid)
                    did = str(ep.get("dossier_id") or "").strip()
                    if did:
                        keys.add((did, hid))
    elif require_healthy_status:
        ok = False
    return keys, ok


def _valid_revisions(hand_dir: Path, base_rec: Mapping[str, Any], base_sha: str) -> list[dict[str, Any]]:
    try:
        from . import astra_player_dossier_v1 as dossier_mod
    except ImportError:
        import astra_player_dossier_v1 as dossier_mod
    return dossier_mod.valid_live_settlement_revisions(
        hand_dir,
        base_rec,
        base_sha,
        dossier_id=hand_dir.parent.parent.name,
    )


def effective_live_settlement(hand_dir: Path) -> dict[str, Any] | None:
    live_path = hand_dir / "tracking" / "live_settlement.json"
    if not live_path.is_file():
        return None
    try:
        raw = live_path.read_bytes()
        base_sha = seal.sha(raw)
        base_rec = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return None
    if not (
        isinstance(base_rec, dict)
        and base_rec.get("schema") == "live_execution_archive@1"
        and base_rec.get("hand_id") == hand_dir.name
        and base_rec.get("dossier_id") == hand_dir.parent.parent.name
        and isinstance(base_rec.get("exec_episode_id"), str)
        and bool(base_rec.get("exec_episode_id", "").strip())
    ):
        return None
    revs = _valid_revisions(hand_dir, base_rec, base_sha)
    if not revs:
        return {**base_rec, "revision_count": 0, "original_live_settlement_sha256": base_sha}
    latest = revs[-1]
    merged = dict(base_rec)
    for k in (
        *LIVE_ECO_SCALAR_KEYS,
        "trades",
        "two_stage_settlement",
        "settled_at_ms",
    ):
        if k in latest:
            merged[k] = latest[k]
    merged["original_live_settlement_sha256"] = base_sha
    merged["revision_count"] = len(revs)
    merged["revision_id"] = latest.get("revision_id")
    merged["revision_seq"] = latest.get("revision_seq")
    merged["revised_at_ms"] = latest.get("revised_at_ms")
    merged["latest_revision_path"] = latest.get("_relpath")
    return merged


def _write_live_event_if_absent(
    event_base_dir: Path,
    *,
    event_id: str,
    kind: str,
    p5_ep_id: str,
    body: Mapping[str, Any],
    observed_at_ms: int,
    available_at_ms: int,
) -> bool:
    ev_path = event_base_dir / "events" / f"{seal.key(event_id)}.json"
    if ev_path.is_file():
        return False
    payload = {
        "event_id": event_id,
        "kind": kind,
        "episode_id": p5_ep_id,
        "observed_at_ms": observed_at_ms,
        "available_at_ms": available_at_ms,
        "decided_at_ms": None,
        "recorded_at_ms": available_at_ms,
        "body": dict(body),
    }
    seal.atomic_write_bytes(ev_path, seal.encode(payload))
    return True


def archive_hand_admission_rejects(
    dossier_root: Path,
    *,
    exec_status_path: Path | str | None = None,
    rejects_path: Path | str | None = None,
    settled_ledger_path: Path | str | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Archive canonical TERMINAL/TTL-expired `hand_admission_reject_archive@1` records into hand folders."""
    live_keys, proj_ok = active_or_filled_live_hand_keys_checked(
        exec_status_path, settled_ledger_path=settled_ledger_path
    )
    for key_item in live_keys:
        if isinstance(key_item, tuple) and len(key_item) == 2:
            try:
                did_k = seal.key(str(key_item[0]).strip())
                hid_k = seal.key(str(key_item[1]).strip())
            except ValueError:
                continue
            hand_live = dossier_root / "dossiers" / did_k / "hands" / hid_k
            stale_p = hand_live / "tracking" / "admission_reject.json"
            if stale_p.is_file():
                try:
                    with seal.hand_exclusive_lock(hand_live, timeout_s=0.0):
                        stale_p.unlink(missing_ok=True)
                except BlockingIOError:
                    pass

    rejects = read_hand_admission_rejects_projection(
        exec_status_path=exec_status_path, rejects_path=rejects_path
    )
    if not rejects:
        return {"archived": 0, "rows": [], "error": None if proj_ok else "status_unreadable"}

    eff_now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    archived = 0
    rows: list[dict[str, Any]] = []
    for raw_hid, entry in sorted(rejects.items()):
        raw_did = entry.get("dossier_id")
        if not isinstance(raw_did, str) or not raw_did.strip():
            continue
        try:
            dossier_id = seal.key(raw_did.strip())
            hand_id = seal.key(str(entry.get("hand_id") or raw_hid).strip())
        except ValueError:
            continue
        hand_dir = dossier_root / "dossiers" / dossier_id / "hands" / hand_id
        if not hand_dir.is_dir():
            continue

        target = hand_dir / "tracking" / "admission_reject.json"
        try:
            with seal.hand_exclusive_lock(hand_dir, timeout_s=0.0):
                if (
                    valid_live_settlement(hand_dir) is not None
                    or hand_id in live_keys
                    or (dossier_id, hand_id) in live_keys
                ):
                    target.unlink(missing_ok=True)
                    continue
                existing = valid_admission_reject_archive(hand_dir)
                if isinstance(existing, Mapping) and existing.get("kind") == "TERMINAL":
                    continue

                raw_kind = str(entry.get("kind") or "").strip().upper()
                raw_reason = str(entry.get("reason") or "").strip()
                decided_ms = entry.get("decided_at_ms")
                if raw_kind == "TERMINAL" and raw_reason:
                    eff_kind = "TERMINAL"
                    eff_reason = raw_reason
                    last_transient = entry.get("last_transient_reason")
                    basis = "COORDINATOR_TERMINAL_REJECT"
                elif raw_kind == "TRANSIENT" and raw_reason:
                    exp_doc = _read_json_mapping(hand_dir / "expected.json") or {}
                    expiry_ms = exp_doc.get("expiry_ms") if type(exp_doc.get("expiry_ms")) is int else None
                    reval_ms = entry.get("entry_revalidated_at_ms")
                    anchor_ms = max((t for t in (decided_ms, reval_ms) if type(t) is int), default=None)
                    updated_ms = entry.get("updated_at_ms") if type(entry.get("updated_at_ms")) is int else 0
                    if (
                        (anchor_ms is not None and eff_now_ms > max(anchor_ms + 180_000, updated_ms + 30_000))
                        or (type(expiry_ms) is int and eff_now_ms >= expiry_ms)
                    ):
                        eff_kind = "TERMINAL"
                        eff_reason = "DECISION_TIMESTAMP_OUT_OF_WINDOW"
                        last_transient = entry.get("last_transient_reason") or raw_reason
                        basis = "TRANSIENT_TTL_EXPIRED"
                    else:
                        continue
                else:
                    continue

                if (
                    isinstance(existing, Mapping)
                    and existing.get("kind") == eff_kind
                    and existing.get("reason") == eff_reason
                    and existing.get("last_transient_reason") == last_transient
                    and existing.get("updated_at_ms") == entry.get("updated_at_ms")
                ):
                    continue

                first_transient = entry.get("first_transient_reason") or last_transient
                payload = {
                    "schema": "hand_admission_reject_archive@1",
                    "dossier_id": dossier_id,
                    "hand_id": hand_id,
                    "kind": eff_kind,
                    "reason": eff_reason,
                    "first_transient_reason": first_transient,
                    "last_transient_reason": last_transient,
                    "final_unentered": True,
                    "archived_basis": basis,
                    "decided_at_ms": decided_ms,
                    "first_rejected_at_ms": entry.get("first_rejected_at_ms"),
                    "updated_at_ms": entry.get("updated_at_ms"),
                    "archived_at_ms": eff_now_ms,
                }
                seal.atomic_write_bytes(target, seal.encode(payload))
                archived += 1
                rows.append({
                    "state": "ADMISSION_REJECT_ARCHIVED",
                    "dossier_id": dossier_id,
                    "hand_id": hand_id,
                    "reason": eff_reason,
                    "last_transient_reason": last_transient,
                })
        except BlockingIOError:
            continue
    return {"archived": archived, "rows": rows, "error": None}


def _resolve_settled_ledger_path(
    settled_ledger_path: Path | str | None = None,
    exec_status_path: Path | str | None = None,
) -> Path | None:
    cand = settled_ledger_path or os.environ.get("ASTRA_EXEC_SETTLED_LEDGER_PATH")
    if not cand:
        status_ref = exec_status_path or os.environ.get("ASTRA_EXEC_STATUS_PATH")
        if status_ref:
            cand = Path(status_ref).parent / "settled_ledger.json"
        else:
            default_ledger = Path("/var/lib/xxproject/execution/settled_ledger.json")
            cand = default_ledger if default_ledger.is_file() else None
    return Path(cand) if cand else None


def archive_settled_live_executions(
    dossier_root: Path,
    *,
    exec_status_path: Path | str | None = None,
    settled_ledger_path: Path | str | None = None,
    now_ms: int | None = None,
    require_v21_episode_dir: bool = False,
    summary_clock: Callable[[], int] | None = None,
) -> dict[str, Any]:
    """Archive settled LIVE episodes from `settled_ledger.json` into V2.2 DIRECT_SEALED & V2.1 dossiers."""
    ledger_file = _resolve_settled_ledger_path(settled_ledger_path, exec_status_path)
    if ledger_file is None or not ledger_file.is_file():
        return {"archived_live": 0, "revised_live": 0, "rows": [], "eligible_items": [], "error": None}
    doc = _read_json_mapping(ledger_file)
    if not isinstance(doc, Mapping) or doc.get("schema") != "astra_exec_settled_ledger@1.0.0":
        return {"archived_live": 0, "revised_live": 0, "rows": [], "eligible_items": [], "error": "settled_ledger_invalid"}
    episodes = doc.get("episodes")
    if not isinstance(episodes, list):
        return {"archived_live": 0, "revised_live": 0, "rows": [], "eligible_items": [], "error": "settled_ledger_invalid"}

    archived_live = 0
    revised_live = 0
    rows: list[dict[str, Any]] = []
    eligible_items: list[dict[str, Any]] = []
    summary_expiries: dict[str, int] = {}

    for item in episodes:
        if not isinstance(item, Mapping):
            continue
        if (
            str(item.get("mode") or "").strip().upper() not in {"LIVE", "MAINNET"}
            or item.get("cashflow_settled") is not True
            or item.get("inventory_cleared") is not True
            or int(item.get("trades_missing_tx_log_count") or 0) != 0
            or (item.get("terminal_outcome") == "ABORTED_ZERO_FILL" and not has_real_live_fill(item))
        ):
            continue
        exec_ep_id_raw = str(item.get("episode_id") or "").strip()
        dossier_id_raw = str(item.get("dossier_id") or "").strip()
        hand_id_raw = str(item.get("hand_id") or "").strip()
        if not (exec_ep_id_raw and dossier_id_raw and hand_id_raw):
            continue
        try:
            exec_ep_id = seal.key(exec_ep_id_raw)
            dossier_id = seal.key(dossier_id_raw)
            hand_id = seal.key(hand_id_raw)
        except ValueError:
            continue
        dossier_dir = dossier_root / "dossiers" / dossier_id
        hand_dir = dossier_dir / "hands" / hand_id
        if not hand_dir.is_dir():
            continue

        link_rec = _read_json_mapping(hand_dir / "tracking" / "link.json")
        p5_ep_raw = item.get("p5_episode_id") or ((link_rec or {}).get("origin") or {}).get("dossier_episode_id")
        if require_v21_episode_dir and not p5_ep_raw:
            continue
        try:
            p5_ep_id = seal.key(str(p5_ep_raw or hand_id).strip())
        except ValueError:
            continue
        v21_episode_dir = dossier_dir / "episodes" / p5_ep_id
        if require_v21_episode_dir and not v21_episode_dir.is_dir():
            continue
        event_base_dir = v21_episode_dir if v21_episode_dir.is_dir() else hand_dir

        ledger_obj = item.get("ledger") if isinstance(item.get("ledger"), Mapping) else {}
        candidate_live_body = {
            "actual_exit_reason": item.get("actual_exit_reason"),
            "terminal_outcome": item.get("terminal_outcome"),
            "final_phase": item.get("phase"),
            "realized_pnl_btc": item.get("realized_pnl_btc"),
            "actual_fees_btc": item.get("actual_fees_btc"),
            "settlement_pnl_btc": item.get("settlement_pnl_btc"),
            "cashflow_btc": item.get("cashflow_btc"),
            "ep_filled_btc": item.get("ep_filled_btc"),
            "es_filled_btc": item.get("es_filled_btc"),
            "matched_qty_btc": item.get("matched_qty_btc"),
            "matched_net_credit_btc": item.get("matched_net_credit_btc"),
            "trades": list(ledger_obj.get("trades")) if isinstance(ledger_obj.get("trades"), list) else [],
            "two_stage_settlement": ledger_obj.get("two_stage_settlement"),
            "settled_at_ms": item.get("updated_at_ms"),
        }

        live_settle_path = hand_dir / "tracking" / "live_settlement.json"
        ev_id = f"live_archive_{exec_ep_id}"
        ev_path = event_base_dir / "events" / f"{seal.key(ev_id)}.json"
        settled_at_ms = item.get("updated_at_ms")
        eff_now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
        obs_ts = settled_at_ms if (type(settled_at_ms) is int and settled_at_ms <= eff_now_ms) else eff_now_ms

        wrote_live = False
        wrote_rev = False
        wrote_any = False
        try:
            with seal.hand_exclusive_lock(hand_dir, timeout_s=0.0):
                if live_settle_path.is_file():
                    cur_live = _read_json_mapping(live_settle_path)
                    if (
                        not isinstance(cur_live, Mapping)
                        or cur_live.get("schema") != "live_execution_archive@1"
                        or cur_live.get("exec_episode_id") != exec_ep_id_raw
                        or cur_live.get("dossier_id") != dossier_id
                        or cur_live.get("hand_id") != hand_id
                        or cur_live.get("p5_episode_id") != p5_ep_id
                    ):
                        continue
                if ev_path.is_file():
                    cur_ev = _read_json_mapping(ev_path)
                    if (
                        not isinstance(cur_ev, Mapping)
                        or (cur_ev.get("body") or {}).get("exec_episode_id") != exec_ep_id_raw
                    ):
                        continue

                eligible_items.append({
                    "dossier_id": dossier_id,
                    "hand_id": hand_id,
                    "p5_episode_id": p5_ep_id,
                    "hand_dir": hand_dir,
                    "link_rec": link_rec,
                })

                stale_arch = hand_dir / "tracking" / "admission_reject.json"
                if stale_arch.is_file():
                    stale_arch.unlink(missing_ok=True)
                    wrote_any = True

                do_live = not live_settle_path.is_file()
                cur_eff = effective_live_settlement(hand_dir) if live_settle_path.is_file() else None
                if cur_eff is not None and live_settle_path.is_file():
                    cur_base_sha = str(cur_eff.get("original_live_settlement_sha256") or "")
                    if cur_base_sha:
                        for rev_doc in _valid_revisions(hand_dir, cur_eff, cur_base_sha):
                            seq_i = int(rev_doc["revision_seq"])
                            miss_ev_id = f"live_rev_{exec_ep_id}_{seq_i:04d}"
                            rev_at_i = int(rev_doc["revised_at_ms"])
                            rev_obs_ts = (
                                settled_at_ms
                                if (type(settled_at_ms) is int and settled_at_ms <= rev_at_i)
                                else rev_at_i
                            )
                            if _write_live_event_if_absent(
                                event_base_dir,
                                event_id=miss_ev_id,
                                kind="LIVE_EXECUTION_REVISED",
                                p5_ep_id=p5_ep_id,
                                body={
                                    "revision_id": rev_doc.get("revision_id"),
                                    "revision_seq": seq_i,
                                    "exec_episode_id": exec_ep_id_raw,
                                    "changed_fields": list(rev_doc.get("changed_fields") or []),
                                    "actual_exit_reason": rev_doc.get("actual_exit_reason"),
                                    "terminal_outcome": rev_doc.get("terminal_outcome"),
                                    "realized_pnl_btc": rev_doc.get("realized_pnl_btc"),
                                    "actual_fees_btc": rev_doc.get("actual_fees_btc"),
                                    "settlement_pnl_btc": rev_doc.get("settlement_pnl_btc"),
                                    "cashflow_btc": rev_doc.get("cashflow_btc"),
                                },
                                observed_at_ms=rev_obs_ts,
                                available_at_ms=rev_at_i,
                            ):
                                wrote_any = True

                cur_diffs = live_revision_diffs(cur_eff, candidate_live_body) if cur_eff is not None else {}
                do_rev = bool(cur_diffs) and live_settle_path.is_file()

                if do_live:
                    live_payload = {
                        "schema": "live_execution_archive@1",
                        "exec_episode_id": exec_ep_id_raw,
                        "dossier_id": dossier_id,
                        "hand_id": hand_id,
                        "p5_episode_id": p5_ep_id,
                        "mode": item.get("mode"),
                        **candidate_live_body,
                        "archived_at_ms": eff_now_ms,
                    }
                    seal.atomic_write_bytes(live_settle_path, seal.encode(live_payload))
                    wrote_live = True
                    wrote_any = True

                if _write_live_event_if_absent(
                    event_base_dir,
                    event_id=ev_id,
                    kind="LIVE_EXECUTION_ARCHIVED",
                    p5_ep_id=p5_ep_id,
                    body={
                        "exec_episode_id": exec_ep_id_raw,
                        "actual_exit_reason": item.get("actual_exit_reason"),
                        "terminal_outcome": item.get("terminal_outcome"),
                        "realized_pnl_btc": item.get("realized_pnl_btc"),
                        "actual_fees_btc": item.get("actual_fees_btc"),
                        "settlement_pnl_btc": item.get("settlement_pnl_btc"),
                        "cashflow_btc": item.get("cashflow_btc"),
                    },
                    observed_at_ms=obs_ts,
                    available_at_ms=eff_now_ms,
                ):
                    wrote_any = True

                if do_rev and cur_eff is not None:
                    base_sha = str(
                        cur_eff.get("original_live_settlement_sha256")
                        or seal.sha(live_settle_path.read_bytes())
                    )
                    prev_seq = int(cur_eff.get("revision_seq") or cur_eff.get("revision_count") or 0)
                    next_seq = prev_seq + 1
                    rev_id = seal.identity("lrev", exec_ep_id_raw, base_sha, next_seq, candidate_live_body)
                    rev_payload = {
                        "schema": "live_execution_archive_revision@1",
                        "revision_id": rev_id,
                        "revision_seq": next_seq,
                        "exec_episode_id": exec_ep_id_raw,
                        "dossier_id": dossier_id,
                        "hand_id": hand_id,
                        "p5_episode_id": p5_ep_id,
                        "base_live_settlement_sha256": base_sha,
                        "previous_revision_id": cur_eff.get("revision_id"),
                        "changed_fields": sorted(cur_diffs.keys()),
                        "diffs": cur_diffs,
                        **candidate_live_body,
                        "revised_at_ms": eff_now_ms,
                    }
                    rev_file = hand_dir / "tracking" / "live_settlement_revisions" / f"rev_{next_seq:04d}_{rev_id}.json"
                    seal.atomic_write_bytes(rev_file, seal.encode(rev_payload))
                    rev_ev_id = f"live_rev_{exec_ep_id}_{next_seq:04d}"
                    _write_live_event_if_absent(
                        event_base_dir,
                        event_id=rev_ev_id,
                        kind="LIVE_EXECUTION_REVISED",
                        p5_ep_id=p5_ep_id,
                        body={
                            "revision_id": rev_id,
                            "revision_seq": next_seq,
                            "exec_episode_id": exec_ep_id_raw,
                            "changed_fields": sorted(cur_diffs.keys()),
                            "actual_exit_reason": item.get("actual_exit_reason"),
                            "terminal_outcome": item.get("terminal_outcome"),
                            "realized_pnl_btc": item.get("realized_pnl_btc"),
                            "actual_fees_btc": item.get("actual_fees_btc"),
                            "settlement_pnl_btc": item.get("settlement_pnl_btc"),
                            "cashflow_btc": item.get("cashflow_btc"),
                        },
                        observed_at_ms=obs_ts,
                        available_at_ms=eff_now_ms,
                    )
                    wrote_rev = True
                    wrote_any = True

                manifest_doc = _read_json_mapping(dossier_dir / "manifest.json") or {}
                expected_rev_count = int((cur_eff or {}).get("revision_count") or 0) + (1 if wrote_rev else 0)
                manifest_has_hand = hand_id in (manifest_doc.get("live_archived_hands") or [])
                manifest_rev_count = int((manifest_doc.get("live_archived_revisions") or {}).get(hand_id) or 0)
                if wrote_any or not manifest_has_hand or (manifest_rev_count != expected_rev_count):
                    exp_doc = _read_json_mapping(hand_dir / "expected.json")
                    if isinstance(exp_doc, Mapping) and type(exp_doc.get("expiry_ms")) is int:
                        summary_expiries[dossier_id] = int(exp_doc["expiry_ms"])
        except BlockingIOError:
            continue

        if wrote_live:
            archived_live += 1
        elif wrote_rev:
            revised_live += 1
        if wrote_any:
            rows.append({
                "state": "LIVE_EXECUTION_REVISED" if (wrote_rev and not wrote_live) else "LIVE_EXECUTION_ARCHIVED",
                "dossier_id": dossier_id,
                "hand_id": hand_id,
                "p5_episode_id": p5_ep_id,
                "exec_episode_id": exec_ep_id_raw,
                "actual_exit_reason": item.get("actual_exit_reason"),
                "terminal_outcome": item.get("terminal_outcome"),
                "realized_pnl_btc": item.get("realized_pnl_btc"),
            })

    if summary_expiries:
        try:
            try:
                from . import astra_player_dossier_v1 as dossier_mod
            except ImportError:
                import astra_player_dossier_v1 as dossier_mod
            d_obj = dossier_mod.Dossiers(dossier_root, summary_clock) if summary_clock else dossier_mod.Dossiers(dossier_root)
            for expiry_ms in summary_expiries.values():
                try:
                    d_obj.summary(expiry_ms)
                except Exception:
                    continue
        except Exception:
            pass

    return {
        "archived_live": archived_live,
        "revised_live": revised_live,
        "rows": rows,
        "eligible_items": eligible_items,
        "error": None,
    }


def _opt_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return num


def _inverse_breakeven_usd(side: str | None, short_strike: float | None, credit_per_btc: float | None) -> float | None:
    if short_strike is None or short_strike <= 0 or credit_per_btc is None or credit_per_btc <= 0:
        return None
    s = str(side or "").strip().lower()
    if s == "call":
        denom = 1.0 - credit_per_btc
        return round(short_strike / denom, 2) if denom > 0 else None
    if s == "put":
        return round(short_strike / (1.0 + credit_per_btc), 2)
    return None


def _read_last_jsonl_mapping(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        lines = path.read_bytes().decode("utf-8", errors="replace").splitlines()
        for line in reversed(lines):
            txt = line.strip()
            if not txt:
                continue
            doc = json.loads(txt)
            if isinstance(doc, Mapping):
                return dict(doc)
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    return None


def _extract_entry_source_ref(hand_dir: Path, side: str | None) -> dict[str, Any]:
    src = _read_json_mapping(hand_dir / "evidence" / "source.json")
    if not isinstance(src, Mapping):
        return {}
    out: dict[str, Any] = {}
    cases = src.get("cases") if isinstance(src.get("cases"), list) else []
    target_side = str(side or "").strip().lower()
    chosen_case = None
    for c in cases:
        if isinstance(c, Mapping):
            cs = str(c.get("side") or (c.get("contract") or {}).get("side") or "").strip().lower()
            if target_side and cs == target_side:
                chosen_case = c
                break
    if chosen_case is None and cases and isinstance(cases[0], Mapping):
        chosen_case = cases[0]
    if isinstance(chosen_case, Mapping):
        mkt = chosen_case.get("market") if isinstance(chosen_case.get("market"), Mapping) else {}
        if _opt_float(mkt.get("index_usd")) is not None:
            out["frozen_index_usd"] = _opt_float(mkt.get("index_usd"))
        entries = chosen_case.get("entries") if isinstance(chosen_case.get("entries"), list) else []
        for item in entries:
            if not isinstance(item, Mapping):
                continue
            eid = str(item.get("id") or "")
            vals = item.get("values") if isinstance(item.get("values"), Mapping) else {}
            if eid in {"L0.market", "L0.clock"} and out.get("frozen_index_usd") is None:
                px = _opt_float(vals.get("index_usd") or vals.get("spot_usd") or vals.get("price_usd"))
                if px is not None:
                    out["frozen_index_usd"] = px
            elif eid == "L2.scale":
                em = _opt_float(vals.get("expected_move_usd"))
                if em is not None:
                    out["expected_move_usd"] = em
            elif eid == "L2.quote":
                cb = _opt_float(vals.get("credit_btc") or vals.get("net_credit_btc"))
                if cb is not None:
                    out["frozen_credit_per_btc"] = cb
    band = src.get("band_snapshot") if isinstance(src.get("band_snapshot"), Mapping) else {}
    fs = band.get("factor_snapshot") if isinstance(band.get("factor_snapshot"), Mapping) else {}
    flow = fs.get("flow") if isinstance(fs.get("flow"), Mapping) else {}
    if flow:
        out["frozen_flow_4h_delta"] = _opt_float(flow.get("spot_delta_4h") or flow.get("delta_4h_usd"))
        out["frozen_flow_12h_delta"] = _opt_float(flow.get("spot_delta_12h") or flow.get("delta_12h_usd"))
    return {k: v for k, v in out.items() if v is not None}


def archive_m1_and_objective_evidence(
    dossier_root: Path,
    *,
    exec_status_path: Path,
    settled_ledger_path: Path | None = None,
    snapshots_jsonl: Path | None = None,
    current_map_path: Path | None = None,
    evidence_cadence_ms: int = 900_000,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Sync Coordinator 0o644 M1 grid history and record objective post-entry evidence into hands/<id>/tracking/.

    Never writes CONDITION_TRIGGERED to events/ (avoids Coordinator event-scan self-triggering),
    makes zero Deribit/LLM API calls, and stops evidence sampling once short_liability_cleared
    (with one final settlement row on cashflow_settled).
    """
    eff_now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    exec_dir = exec_status_path.parent
    m1_dir = exec_dir / "m1_history"
    pub = _read_json_mapping(exec_status_path) or {}
    settled_doc = _read_json_mapping(settled_ledger_path or (exec_dir / "settled_ledger.json")) or {}

    synced_m1 = 0
    appended_evidence = 0

    def _hand_dir_for(did: Any, hid: Any) -> Path | None:
        if not isinstance(did, str) or not did.strip() or not isinstance(hid, str) or not hid.strip():
            return None
        cand = dossier_root / "dossiers" / did.strip() / "hands" / hid.strip()
        return cand if cand.is_dir() else None

    # 1. Sync compact M1 grid histories from /var/lib/xxproject/execution/m1_history/*.json
    if m1_dir.is_dir():
        for src_p in sorted(m1_dir.glob("*.json")):
            doc = _read_json_mapping(src_p)
            if not isinstance(doc, Mapping):
                continue
            hdir = _hand_dir_for(doc.get("dossier_id"), doc.get("hand_id"))
            if hdir is None:
                continue
            try:
                with seal.hand_exclusive_lock(hdir, timeout_s=0.0):
                    tdir = hdir / "tracking"
                    dst_p = tdir / "m1_grid_checks.json"
                    existing = _read_json_mapping(dst_p)
                    new_sig = (
                        doc.get("updated_at_ms"),
                        len(doc.get("checks") or ()),
                        int(doc.get("bar_count") or 0),
                        ((doc.get("grid_stats") or {}).get("stopped_reason") if isinstance(doc.get("grid_stats"), Mapping) else None),
                    )
                    old_sig = (
                        (
                            existing.get("updated_at_ms"),
                            len(existing.get("checks") or ()),
                            int(existing.get("bar_count") or 0),
                            ((existing.get("grid_stats") or {}).get("stopped_reason") if isinstance(existing.get("grid_stats"), Mapping) else None),
                        )
                        if isinstance(existing, Mapping)
                        else None
                    )
                    if old_sig != new_sig:
                        tdir.mkdir(parents=True, exist_ok=True)
                        raw = json.dumps(dict(doc), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                        seal.atomic_write_bytes(dst_p, raw)
                        synced_m1 += 1
            except BlockingIOError:
                continue
            except OSError:
                continue

    # 2. Optional local FMZ/MAP context (zero network calls; omitted if absent/unreadable)
    local_ctx: dict[str, Any] = {}
    if snapshots_jsonl is not None and snapshots_jsonl.is_file():
        fmz_last = _read_last_jsonl_mapping(snapshots_jsonl)
        if isinstance(fmz_last, Mapping):
            fmz_ts = fmz_last.get("ts_ms") or fmz_last.get("timestamp_ms") or fmz_last.get("exported_at_ms")
            if isinstance(fmz_ts, int) and 0 <= (eff_now_ms - fmz_ts) <= 3_600_000:
                px_usdt = _opt_float(
                    fmz_last.get("price")
                    or fmz_last.get("spot_price")
                    or (
                        (fmz_last.get("market") or {}).get("price")
                        if isinstance(fmz_last.get("market"), Mapping)
                        else None
                    )
                )
                if px_usdt is not None and px_usdt > 0:
                    local_ctx["fmz_btcusdt_price"] = px_usdt
                    local_ctx["fmz_asof_ms"] = fmz_ts
    if current_map_path is not None and current_map_path.is_file():
        map_doc = _read_json_mapping(current_map_path)
        if isinstance(map_doc, Mapping):
            m_ts = map_doc.get("generated_at_ms") or map_doc.get("asof_ms")
            cm = map_doc.get("current_market") if isinstance(map_doc.get("current_market"), Mapping) else {}
            if isinstance(m_ts, int) and 0 <= (eff_now_ms - m_ts) <= 3_600_000:
                local_ctx["map_asof_ms"] = m_ts
                if _opt_float(cm.get("price_usd")) is not None:
                    local_ctx["map_index_usd"] = _opt_float(cm.get("price_usd"))

    # 3. Record pure-fact objective evidence sample for active episode (stop after short_liability_cleared)
    active = pub.get("active_episode") if isinstance(pub.get("active_episode"), Mapping) else None
    if isinstance(active, Mapping):
        hdir = _hand_dir_for(active.get("dossier_id"), active.get("hand_id"))
        if hdir is not None:
            ledger = active.get("ledger") if isinstance(active.get("ledger"), Mapping) else {}
            entry_blk = ledger.get("entry") if isinstance(ledger.get("entry"), Mapping) else {}
            acct_blk = ledger.get("accounting") if isinstance(ledger.get("accounting"), Mapping) else {}
            val_blk = ledger.get("valuation") if isinstance(ledger.get("valuation"), Mapping) else {}
            m1_blk = active.get("m1_status") if isinstance(active.get("m1_status"), Mapping) else {}
            tp_blk = active.get("tp") if isinstance(active.get("tp"), Mapping) else {}
            ep_id = str(active.get("episode_id") or "")
            side = str(active.get("side") or "").strip().lower()
            phase = str(active.get("phase") or "")
            slc = bool(active.get("short_liability_cleared"))
            settled = bool(active.get("cashflow_settled"))
            m1_trig = m1_blk.get("triggered_at_ms")
            exit_latched = bool((active.get("revoke") or {}).get("exit_latched")) if isinstance(active.get("revoke"), Mapping) else False
            tp_status = str(tp_blk.get("order_status") or tp_blk.get("substate") or "")
            m1_health = str(m1_blk.get("health") or "")
            spot = _opt_float(val_blk.get("spot_usd")) or _opt_float((pub.get("account") or {}).get("spot_usd") if isinstance(pub.get("account"), Mapping) else None)
            entry_spot = _opt_float(active.get("entry_spot_usd")) or _opt_float(m1_blk.get("entry_index_usd"))
            short_k = _opt_float(active.get("short_strike_usd"))
            long_k = _opt_float(active.get("long_strike_usd"))
            matched_qty = _opt_float(entry_blk.get("matched_qty_btc"))
            matched_credit = _opt_float(entry_blk.get("matched_net_credit_btc"))
            credit_per_btc = (matched_credit / matched_qty) if (matched_qty and matched_qty > 0 and matched_credit is not None) else None
            be_usd = _inverse_breakeven_usd(side, short_k, credit_per_btc)
            buf_usd = round(((spot - short_k) if side == "put" else (short_k - spot)), 2) if (spot is not None and short_k is not None) else None
            entry_buf_usd = round(((entry_spot - short_k) if side == "put" else (short_k - entry_spot)), 2) if (entry_spot is not None and short_k is not None) else None
            sample_ts = int(val_blk.get("valuation_asof_ms") or pub.get("updated_at_ms") or eff_now_ms)

            try:
                with seal.hand_exclusive_lock(hdir, timeout_s=0.0):
                    tdir = hdir / "tracking"
                    ev_path = tdir / "objective_evidence.jsonl"
                    last_row = _read_last_jsonl_mapping(ev_path)
                    # Stop condition: once settled, never append; once short_liability_cleared, only append on settlement.
                    should_stop = False
                    if isinstance(last_row, Mapping):
                        if last_row.get("cashflow_settled") is True:
                            should_stop = True
                        elif last_row.get("short_liability_cleared") is True and not settled:
                            should_stop = True
                    if not should_stop:
                        trigger_kind: str | None = None
                        if last_row is None:
                            trigger_kind = (
                                "CASHFLOW_SETTLED" if settled
                                else "SHORT_LIABILITY_CLEARED" if slc
                                else "M1_TRIGGERED" if m1_trig is not None
                                else "ENTRY_MILESTONE"
                            )
                        elif settled and not last_row.get("cashflow_settled"):
                            trigger_kind = "CASHFLOW_SETTLED"
                        elif slc and not last_row.get("short_liability_cleared"):
                            trigger_kind = "SHORT_LIABILITY_CLEARED"
                        elif m1_trig is not None and last_row.get("m1_triggered_at_ms") is None:
                            trigger_kind = "M1_TRIGGERED"
                        elif exit_latched and not last_row.get("exit_latched"):
                            trigger_kind = "EXIT_LATCHED"
                        elif phase != str(last_row.get("phase") or "") or tp_status != str(last_row.get("tp_status") or "") or m1_health != str(last_row.get("m1_health") or ""):
                            trigger_kind = "STATE_CHANGE"
                        else:
                            last_spot = _opt_float(last_row.get("spot_usd"))
                            last_ts = last_row.get("ts_ms") if isinstance(last_row.get("ts_ms"), int) else 0
                            move_pct = abs(spot - last_spot) / last_spot * 100.0 if (spot is not None and last_spot and last_spot > 0) else 0.0
                            if move_pct >= 0.35:
                                trigger_kind = "SIGNIFICANT_MOVE"
                            elif (sample_ts - last_ts) >= max(60_000, int(evidence_cadence_ms)):
                                trigger_kind = "GRID_CADENCE"
                        if trigger_kind is not None:
                            entry_ref = _extract_entry_source_ref(hdir, side)
                            row: dict[str, Any] = {
                                "schema": "astra_objective_evidence_sample@1.0.0",
                                "ts_ms": sample_ts,
                                "recorded_at_ms": eff_now_ms,
                                "trigger_kind": trigger_kind,
                                "episode_id": ep_id,
                                "phase": phase,
                                "side": side,
                                "short_liability_cleared": slc,
                                "cashflow_settled": settled,
                                "exit_latched": exit_latched,
                                "m1_triggered_at_ms": m1_trig,
                                "tp_status": tp_status,
                                "spot_usd": spot,
                                "entry_spot_usd": entry_spot,
                                "spot_delta_usd": round(spot - entry_spot, 2) if (spot is not None and entry_spot is not None) else None,
                                "spot_delta_pct": round((spot - entry_spot) / entry_spot * 100.0, 4) if (spot is not None and entry_spot and entry_spot > 0) else None,
                                "short_strike_usd": short_k,
                                "long_strike_usd": long_k,
                                "buffer_usd": buf_usd,
                                "entry_buffer_usd": entry_buf_usd,
                                "buffer_delta_usd": round(buf_usd - entry_buf_usd, 2) if (buf_usd is not None and entry_buf_usd is not None) else None,
                                "breakeven_usd": be_usd,
                                "short_mark_btc": val_blk.get("short_mark_btc"),
                                "short_bid_btc": val_blk.get("short_bid_btc"),
                                "short_ask_btc": val_blk.get("short_ask_btc"),
                                "long_mark_btc": val_blk.get("long_mark_btc"),
                                "long_bid_btc": val_blk.get("long_bid_btc"),
                                "long_ask_btc": val_blk.get("long_ask_btc"),
                                "long_bid_empty": val_blk.get("long_bid_empty"),
                                "executable_quote_state": val_blk.get("executable_quote_state"),
                                "realized_closed_pnl_btc": acct_blk.get("realized_closed_pnl_btc"),
                                "unrealized_mark_pnl_btc": acct_blk.get("unrealized_mark_pnl_btc"),
                                "unrealized_executable_pnl_btc": acct_blk.get("unrealized_executable_pnl_btc"),
                                "total_mtm_mark_pnl_btc": acct_blk.get("total_mtm_mark_pnl_btc"),
                                "total_mtm_executable_pnl_btc": acct_blk.get("total_mtm_executable_pnl_btc"),
                                "actual_fees_btc": acct_blk.get("actual_fees_btc"),
                                "m1_health": m1_health,
                                "m1_grid_stats": m1_blk.get("grid_stats") if isinstance(m1_blk.get("grid_stats"), Mapping) else None,
                                "alerts": list(active.get("alerts") or ()) if isinstance(active.get("alerts"), list) else [],
                            }
                            if entry_ref:
                                row["entry_ref"] = entry_ref
                            if local_ctx:
                                row["local_context"] = dict(local_ctx)
                            tdir.mkdir(parents=True, exist_ok=True)
                            prev_bytes = ev_path.read_bytes() if ev_path.is_file() else b""
                            line_bytes = (json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
                            seal.atomic_write_bytes(ev_path, prev_bytes + line_bytes)
                            appended_evidence += 1
                    # Also seed minimal m1_grid_checks.json from public_status if m1_history file was absent.
                    dst_m1 = tdir / "m1_grid_checks.json"
                    if not dst_m1.is_file() and m1_blk and isinstance(m1_blk.get("grid_stats"), Mapping):
                        seed_doc = {
                            "schema": "astra_m1_grid_history@1.0.0",
                            "source": "public_status_m1_status",
                            "episode_id": ep_id,
                            "hand_id": active.get("hand_id"),
                            "dossier_id": active.get("dossier_id"),
                            "side": side,
                            "short_strike_usd": active.get("short_strike_usd"),
                            "long_strike_usd": active.get("long_strike_usd"),
                            "expiry_ms": active.get("expiry_ms"),
                            "invalidation": m1_blk.get("invalidation"),
                            "check_interval_ms": m1_blk.get("check_interval_ms"),
                            "entry_at_ms": m1_blk.get("entry_at_ms"),
                            "entry_index_usd": m1_blk.get("entry_index_usd"),
                            "last_checked_at_ms": m1_blk.get("last_checked_at_ms"),
                            "triggered_at_ms": m1_blk.get("triggered_at_ms"),
                            "short_liability_cleared": slc,
                            "cashflow_settled": settled,
                            "updated_at_ms": sample_ts,
                            "grid_stats": dict(m1_blk["grid_stats"]),
                            "had_historical_uncheckable": bool(m1_blk.get("had_historical_uncheckable")),
                            "checks": [],
                            "bars": [],
                            "conflicts": [],
                        }
                        tdir.mkdir(parents=True, exist_ok=True)
                        seal.atomic_write_bytes(
                            dst_m1,
                            json.dumps(seed_doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
                        )
                        synced_m1 += 1
            except (BlockingIOError, OSError):
                pass

    # 4. Append final settlement closure row if an existing objective_evidence.jsonl has not recorded cashflow_settled yet
    settled_items = settled_doc.get("episodes") if isinstance(settled_doc.get("episodes"), list) else []
    for s_item in settled_items:
        if not isinstance(s_item, Mapping) or s_item.get("cashflow_settled") is not True:
            continue
        hdir = _hand_dir_for(s_item.get("dossier_id"), s_item.get("hand_id"))
        if hdir is None:
            continue
        ev_path = hdir / "tracking" / "objective_evidence.jsonl"
        if not ev_path.is_file():
            continue
        try:
            with seal.hand_exclusive_lock(hdir, timeout_s=0.0):
                last_row = _read_last_jsonl_mapping(ev_path)
                if isinstance(last_row, Mapping) and last_row.get("cashflow_settled") is True:
                    continue
                close_row = {
                    "schema": "astra_objective_evidence_sample@1.0.0",
                    "ts_ms": int(s_item.get("updated_at_ms") or eff_now_ms),
                    "recorded_at_ms": eff_now_ms,
                    "trigger_kind": "CASHFLOW_SETTLED",
                    "episode_id": str(s_item.get("episode_id") or ""),
                    "phase": str(s_item.get("phase") or "SETTLED"),
                    "side": str(s_item.get("side") or "").strip().lower(),
                    "short_liability_cleared": True,
                    "cashflow_settled": True,
                    "actual_exit_reason": s_item.get("actual_exit_reason"),
                    "terminal_outcome": s_item.get("terminal_outcome"),
                    "realized_closed_pnl_btc": (
                        s_item.get("realized_closed_pnl_btc")
                        if s_item.get("realized_closed_pnl_btc") is not None
                        else s_item.get("realized_pnl_btc")
                    ),
                    "realized_pnl_btc": s_item.get("realized_pnl_btc"),
                    "settlement_pnl_btc": s_item.get("settlement_pnl_btc"),
                    "actual_fees_btc": s_item.get("actual_fees_btc"),
                    "cashflow_btc": s_item.get("cashflow_btc"),
                    "m1_summary": s_item.get("m1_summary"),
                }
                prev_bytes = ev_path.read_bytes()
                line_bytes = (json.dumps(close_row, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
                seal.atomic_write_bytes(ev_path, prev_bytes + line_bytes)
                appended_evidence += 1
        except (BlockingIOError, OSError):
            continue

    return {
        "synced_m1": synced_m1,
        "appended_evidence": appended_evidence,
        "error": None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="xxproject V2.3 isolated dossier maintenance sidecar")
    parser.add_argument("--root", required=True)
    parser.add_argument("--exec-status", required=True)
    parser.add_argument("--settled-ledger", default=None)
    parser.add_argument("--rejects-path", default=None)
    parser.add_argument("--snapshots-jsonl", default=None)
    parser.add_argument("--current-map-path", default=None)
    parser.add_argument("--evidence-cadence-ms", type=int, default=900_000)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if args.dry_run:
        print(json.dumps({"status": "DRY_RUN", "root": args.root, "exec_status": args.exec_status}, ensure_ascii=False))
        return 0

    dossier_root = Path(args.root)
    exec_status_path = Path(args.exec_status)
    rej_res = archive_hand_admission_rejects(
        dossier_root,
        exec_status_path=exec_status_path,
        rejects_path=Path(args.rejects_path) if args.rejects_path else None,
        settled_ledger_path=Path(args.settled_ledger) if args.settled_ledger else None,
    )
    live_res = archive_settled_live_executions(
        dossier_root,
        exec_status_path=exec_status_path,
        settled_ledger_path=Path(args.settled_ledger) if args.settled_ledger else None,
    )
    ev_res = archive_m1_and_objective_evidence(
        dossier_root,
        exec_status_path=exec_status_path,
        settled_ledger_path=Path(args.settled_ledger) if args.settled_ledger else None,
        snapshots_jsonl=Path(args.snapshots_jsonl) if args.snapshots_jsonl else None,
        current_map_path=Path(args.current_map_path) if args.current_map_path else None,
        evidence_cadence_ms=int(args.evidence_cadence_ms),
    )
    out = {
        "archived_rejects": int(rej_res.get("archived") or 0),
        "archived_live": int(live_res.get("archived_live") or 0),
        "revised_live": int(live_res.get("revised_live") or 0),
        "synced_m1": int(ev_res.get("synced_m1") or 0),
        "appended_evidence": int(ev_res.get("appended_evidence") or 0),
        "archived": int(rej_res.get("archived") or 0) + int(live_res.get("archived_live") or 0) + int(live_res.get("revised_live") or 0),
        "error": rej_res.get("error") or live_res.get("error") or ev_res.get("error"),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

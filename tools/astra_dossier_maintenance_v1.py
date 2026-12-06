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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="xxproject V2.2 isolated dossier maintenance sidecar")
    parser.add_argument("--root", required=True)
    parser.add_argument("--exec-status", required=True)
    parser.add_argument("--settled-ledger", default=None)
    parser.add_argument("--rejects-path", default=None)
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
    out = {
        "archived_rejects": int(rej_res.get("archived") or 0),
        "archived_live": int(live_res.get("archived_live") or 0),
        "revised_live": int(live_res.get("revised_live") or 0),
        "archived": int(rej_res.get("archived") or 0) + int(live_res.get("archived_live") or 0) + int(live_res.get("revised_live") or 0),
        "error": rej_res.get("error") or live_res.get("error"),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

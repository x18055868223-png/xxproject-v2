"""G5 Closure comprehensive robustness tests covering BLOCKER-1..4 and Section 6.1..6.4."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import importlib.util
import inspect
import json
from pathlib import Path
import sys
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from tools import astra_exec_contracts_v1 as contracts
from tools import astra_exec_policy_v1 as policy
from tools import astra_exec_store_v1 as store_mod
from tools import astra_execution_coordinator_v1 as coord_mod
from tools import astra_locked_candidate_store_v1 as locked_store
from tools import astra_player_dossier_v1 as dossier
from tools import astra_player_review_v1 as review
from tools import astra_player_tracking_v13 as tracking
from tools import astra_workbench_v20 as workbench
from tools import xxproject_server_health_v1 as health_mod
import test_astra_exec_p2_integration as p2_int
import test_astra_locked_followup as t_lock
import test_astra_player_tracking_v13 as t_trk
import test_p5_exec_unified_joint as joint
from tests import test_player_e2e_robustness_matrix as p5_e2e


D = Decimal
M = dossier.MINUTE
DAY = 86_400_000


def _load_script(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_settled_ep_payload(
    hand: Path,
    ep_dir: Path,
    *,
    exec_ep_id: str,
    now_ms: int,
    exit_reason: str = "NATURAL_EXPIRY_SETTLED",
    terminal_outcome: str = "EXPIRY_SETTLED",
    realized_pnl: str = "0.0012",
    actual_fees: str = "0.0001",
    settlement_pnl: str = "0",
    cashflow: str = "0.0012",
    ep_filled: str = "0.1",
    es_filled: str = "0.1",
    matched_qty: str = "0.1",
    trades: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "episode_id": exec_ep_id,
        "hand_id": hand.name,
        "dossier_id": hand.parent.parent.name,
        "p5_episode_id": ep_dir.name,
        "mode": "LIVE",
        "actual_exit_reason": exit_reason,
        "terminal_outcome": terminal_outcome,
        "phase": "CASHFLOW_SETTLED",
        "realized_pnl_btc": realized_pnl,
        "actual_fees_btc": actual_fees,
        "settlement_pnl_btc": settlement_pnl,
        "cashflow_btc": cashflow,
        "ep_filled_btc": ep_filled,
        "es_filled_btc": es_filled,
        "matched_qty_btc": matched_qty,
        "matched_net_credit_btc": "0.0025",
        "trades_missing_tx_log_count": 0,
        "short_liability_cleared": True,
        "inventory_cleared": True,
        "cashflow_settled": True,
        "updated_at_ms": now_ms,
        "ledger": {
            "trades": trades if trades is not None else [{"trade_id": "t_ep", "purpose": "EP", "qty_btc": ep_filled}],
            "two_stage_settlement": {"stage": 2},
        },
        "commands": [],
    }


def _wrap_settled_ledger(episodes: list[dict[str, Any]], now_ms: int) -> dict[str, Any]:
    return {
        "schema": "astra_exec_settled_ledger@1.0.0",
        "mode": "LIVE",
        "generated_at_ms": now_ms,
        "episodes": episodes,
    }


def test_blocker1_plan_identity_compatibility_and_forward_v5_natural_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """BLOCKER-1: v3 restored byte-for-byte, conflicts caught upfront across prewarm/health/deploy, & v5 flows end-to-end with inherited daily_r16@3."""
    deploy_dir = ROOT / "deploy" / "player_dossier"
    v3_path = deploy_dir / "plan.daily_r16.v3_p5.json"
    v5_path = deploy_dir / "plan.daily_r16.v5_p5_native_types.json"
    v3_lf_sha = hashlib.sha256(v3_path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    assert v3_lf_sha == "7aebdfe5de1c169c2821bf02ebedbd038dbce1c47b9788b9998e1a98a64b6dca"

    v3_plan = json.loads(v3_path.read_text(encoding="utf-8"))
    v5_plan = json.loads(v5_path.read_text(encoding="utf-8"))
    assert v3_plan["plan_id"] == "daily_r16@3"
    assert v3_plan["prompt_version"] == review.P5_CANDIDATE_INITIAL_SYSTEM_PROMPT_VERSION
    assert v5_plan["plan_id"] == "daily_r16@5"
    assert v5_plan["supersedes"] == "daily_r16@3"
    assert v5_plan["prompt_version"] == review.P5_NATIVE_TYPES_INITIAL_SYSTEM_PROMPT_VERSION
    assert v5_plan["effective_at_ms"] == 1796227200000  # 2026-12-02T16:00:00Z

    # Seed isolated shadow_dossiers inheriting historical daily_r16@3 (@1.2)
    dos_root = tmp_path / "shadow_dossiers"
    arch_dir = tmp_path / "archive"
    for d_name in ("cases", "levels", "structure", "band_snapshots"):
        (arch_dir / d_name).mkdir(parents=True, exist_ok=True)
    dossier.write(dos_root / "plans" / "daily_r16@3.json", dossier.encode(v3_plan))
    v3_hist_sha = hashlib.sha256((dos_root / "plans" / "daily_r16@3.json").read_bytes()).hexdigest()

    # 1. Conflict detection on mutated daily_r16@3 upfront across all consumers + rich auto_deal error (no bare "ValueError")
    mutated_v3 = {**v3_plan, "prompt_version": review.P5_NATIVE_TYPES_INITIAL_SYSTEM_PROMPT_VERSION}
    mutated_v3_path = tmp_path / "mutated_v3.json"
    mutated_v3_path.write_bytes(dossier.encode(mutated_v3))
    dec02_1550 = 1796226600000
    dec02_1600 = 1796227200000
    dec03_exp = dec02_1600 + v5_plan["expiry_offset_ms"]

    compat_bad = dossier.check_plan_compatibility(dos_root, mutated_v3, now_ms=dec02_1550)
    assert compat_bad["ok"] is False and compat_bad["reason"] == "immutable_plan_conflict"
    assert "daily_r16@3.json" in compat_bad["detail"]

    hp_bad = health_mod._check_player_plan(mutated_v3_path, dossier_root=dos_root, now_ms=dec02_1550)
    assert hp_bad["ok"] is False and hp_bad["reason"] == "player_plan_immutable_plan_conflict"

    monkeypatch.setenv("LLM_API_KEY", "k-prewarm")
    warm_bad = tracking.prewarm(
        mutated_v3,
        arch_dir,
        lambda *_: {"enabled": True, "ready_for_deal": True, "readiness_status": "SOURCE_READY", "cases": {"put": {}, "call": {}}},
        root=dos_root,
        clock=lambda: dec02_1550,
        public=lambda *a, **k: [{"expiration_timestamp": dec03_exp, "settlement_currency": "BTC", "is_active": True}],
    )
    assert warm_bad["plan_compatibility"]["ok"] is False
    assert warm_bad["business_readiness"]["status"] == "PLAN_COMPATIBILITY_CONFLICT"
    assert warm_bad["business_readiness"]["ready_for_deal"] is False

    # Mutated plan on auto_deal reports concrete conflict message rather than bare "ValueError"
    d_bad = dossier.Dossiers(dos_root, clock=lambda: dec02_1600 + 2 * M)
    deal_bad = tracking.auto_deal(d_bad, mutated_v3, arch_dir, lambda *_: {})
    assert len(deal_bad) >= 1 and all(r["status"] == "DEAL_BLOCKED" for r in deal_bad)
    assert all("immutable object conflict: daily_r16@3.json" in r["reason"] for r in deal_bad)

    # 2. v5_plan passes health, prewarm BEFORE effective_at_ms (15:50Z), & full natural auto_deal -> Coordinator chain without backfilling Dec 1 16:00Z
    hp_v5 = health_mod._check_player_plan(v5_path, dossier_root=dos_root, now_ms=dec02_1550)
    assert hp_v5["ok"] is True and hp_v5["plan_id"] == "daily_r16@5"
    warm_v5 = tracking.prewarm(
        v5_plan,
        arch_dir,
        lambda *_: {"enabled": True, "ready_for_deal": True, "readiness_status": "SOURCE_READY", "cases": {"put": {}, "call": {}}},
        root=dos_root,
        clock=lambda: dec02_1550,
        public=lambda *a, **k: [{"expiration_timestamp": dec03_exp, "settlement_currency": "BTC", "is_active": True}],
    )
    assert warm_v5["state"] == "PREWARM" and warm_v5["plan_compatibility"]["ok"] is True

    orig_chain = p5_e2e._nov26_27nov26_chain
    def _dec02_chain():
        _s, _e, spot_c, rows_c, call_deltas_c = orig_chain()
        new_rows = [
            {**r, "instrument_name": r["instrument_name"].replace("27NOV26", "3DEC26"), "expiration_timestamp": dec03_exp}
            for r in rows_c
        ]
        return dec02_1600, dec03_exp, spot_c, new_rows, call_deltas_c

    monkeypatch.setattr(p5_e2e, "_nov26_27nov26_chain", _dec02_chain)
    clk = [dec02_1600 + 2 * M]
    wb, arch_v5, _unused_dos, _unused_plan, _, _, _, sync_fn = p5_e2e._setup_nov26_workbench_and_archive(
        tmp_path / "wb_v5", monkeypatch, clock=clk
    )
    wb.config = replace(wb.config, shadow_dossier_root=dos_root)
    sync_fn()
    if isinstance(wb._expiry_gamma, dict) and isinstance(wb._expiry_gamma.get("expiries"), dict):
        nov27_g = wb._expiry_gamma["expiries"].get("27NOV26")
        if isinstance(nov27_g, dict):
            wb._expiry_gamma["expiries"]["3DEC26"] = {**nov27_g, "expiry": "3DEC26", "expiry_ms": dec03_exp}
    wb.refresh(now_ms=clk[0], record_daily=False)
    d_v5 = dossier.Dossiers(dos_root, clock=lambda: clk[0], require_reply_provenance=True)
    accept_txt = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000, require_outside_at_t0=True)
    spot_v5 = float((wb._current_view or {}).get("spot_usd") or 60_476.0)
    with t_trk.serving(wb) as base_url, p5_e2e._sse_mock_server(
        lambda _i, _b: {"status": 200, "text": accept_txt, "finish_reason": "stop"}
    ) as (llm_ep, _calls):
        svc = t_trk.post(base_url, wb)
        dealt = tracking.auto_deal(d_v5, v5_plan, arch_v5, svc, llm_config={"api_key": "k-v5", "model": "deepseek-v4-pro", "endpoint": llm_ep})
    assert len(dealt) == 1 and dealt[0]["status"] == "VALID" and dealt[0]["decision"] == "Accept"
    hand_id = dealt[0]["hand_id"]
    cond = json.loads((dos_root / "dossiers" / "Deribit_BTC_20261203T080000Z" / "episodes" / dealt[0]["link"]["origin"]["dossier_episode_id"] / "condition.json").read_text(encoding="utf-8"))["contract"]
    venue = joint._new_venue_from_p5_contract(cond, now_ms=clk[0], spot_usd=spot_v5)
    st, _, coord = joint._new_live_armed_coord(tmp_path / "exec_v5", venue, dos_root, qty_btc="0.2", slice_btc="0.2")
    p2_int._drive(coord, venue, cond["short_instrument"], cond["long_instrument"], n=6, dt_ms=500)
    ep = st.get_latest_episode()
    assert ep is not None and ep.hand_id == hand_id
    st.close()
    assert hashlib.sha256((dos_root / "plans" / "daily_r16@3.json").read_bytes()).hexdigest() == v3_hist_sha
    assert not (dos_root / "dossiers" / "Deribit_BTC_20261202T080000Z").exists()

    # 3. Build/Deploy compatibility guard blocks conflicting plan on inherited prefix
    deployer = _load_script("g5c_deployer", ROOT / "deploy" / "xxproject_server" / "deploy_release.py")
    builder = _load_script("g5c_builder", ROOT / "deploy" / "xxproject_server" / "build_release.py")
    pkg = tmp_path / "rel.tar.gz"
    builder.build_release(ROOT, pkg, source_commit="c" * 40, allow_dirty=True)
    bad_prefix = tmp_path / "bad_prefix"
    bad_plans = bad_prefix / "var" / "lib" / "xxproject" / "workbench" / "shadow_dossiers" / "plans"
    bad_plans.mkdir(parents=True, exist_ok=True)
    dossier.write(bad_plans / "daily_r16@5.json", dossier.encode({**v5_plan, "prompt_version": "player_initial_system@1.0"}))
    with pytest.raises(RuntimeError, match="PLAYER_PLAN_INCOMPATIBLE: immutable_plan_conflict"):
        deployer.cmd_preflight(pkg, bad_prefix)


def test_blocker2_cold_history_exempt_hot_budget_preserved_and_export_complete(tmp_path: Path) -> None:
    """BLOCKER-2: Cold-archived history exits max_samples working budget while hot limits still enforce and export never silently thins."""
    wb, _, clk, first = t_lock.setup(tmp_path / "b2_wb")
    wb.config.locked_max_samples = 6
    pt = wb._lockable_points[first["snapshot_id"]]
    store = locked_store.LockedCandidateStore(wb.config.state_dir / "locked_candidates", max_samples=6, max_episodes=64)
    wb.locked_candidates = store

    # 1. Episode 1 reaches 6 samples (paused on 7th!) -> hot budget enforced cleanly
    ep1 = store.lock({**pt, "recorded_at_ms": clk[0]}, request_key="rk1", now_ms=clk[0])["episode"]["episode_id"]
    series_rows = []
    for k in range(1, 6):
        tk = clk[0] + k * 60_000
        ap = store.append(ep1, {**pt, "recorded_at_ms": tk}, now_ms=tk)
        assert ap["status"] == "active"
        series_rows.append({"point_id": ap["point_id"], "step": None, "recorded_at_ms": tk, "metrics": {"metrics_version": 1}})
    paused = store.append(ep1, {**pt, "recorded_at_ms": clk[0] + 6 * 60_000}, now_ms=clk[0] + 6 * 60_000)
    assert paused["status"] == "paused" and paused["last_gap_reason"] == "sample_budget_exhausted"
    with pytest.raises(locked_store.LockedCandidateError) as exc_hot:
        store.lock({**pt, "recorded_at_ms": clk[0] + 7 * 60_000}, request_key="rk_blocked", now_ms=clk[0] + 7 * 60_000)
    assert exc_hot.value.code == "sample_budget_exhausted"

    # Seal & cold-archive Episode 1 -> working sample budget drops back to 0!
    t0_pid = store.detail(ep1)["episode"]["t0_baseline_point_id"]
    series_rows.insert(0, {"point_id": t0_pid, "step": 0, "recorded_at_ms": clk[0], "metrics": {"metrics_version": 1}})
    store.append_series(ep1, series_rows)
    store.stop(ep1, now_ms=clk[0] + 8 * 60_000, stop_reason="done")
    comp = store.compact(clk[0] + 9 * 60_000)
    assert comp["cold_archived"] == 1

    # Locking and appending a new hot episode now succeeds despite 6 retained cold points!
    ep2 = store.lock({**pt, "recorded_at_ms": clk[0] + 10 * 60_000}, request_key="rk2", now_ms=clk[0] + 10 * 60_000)["episode"]["episode_id"]
    for k in range(1, 4):
        tk = clk[0] + (10 + k) * 60_000
        assert store.append(ep2, {**pt, "recorded_at_ms": tk}, now_ms=tk)["status"] == "active"

    # 2. shadow_tracking("export") on episode whose point_count > locked_max_samples never thins!
    wb2, d2, hand2, clk2, _ = t_trk.sample(tmp_path / "b2_exp", "Accept / Call")
    wb2.config.locked_max_samples = 5
    with t_trk.serving(wb2) as base2:
        rec2 = tracking.link(d2, hand2, t_trk.post(base2, wb2), t_trk.RULE)
    ep2_id = rec2["t0"]["tracker_episode_id"]
    pt2 = wb2.locked_candidates.read_point(wb2.locked_candidates.detail(ep2_id)["episode"]["t0_baseline_point_id"])
    for k in range(1, 9):
        tk = clk2[0] + k * 60_000
        wb2.locked_candidates.append(ep2_id, {**pt2, "recorded_at_ms": tk}, now_ms=tk)
    exp_out = wb2.shadow_tracking("export", {"dossier_id": hand2.parent.parent.name, "hand_id": hand2.name})
    assert exp_out["thinned"] is False and len(exp_out["points"]) == 9


def test_blocker3_all_permutations_recovery_and_6_2_revisions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """BLOCKER-3 & 6.2: Official-before-archive race, protection-only fills, missing/corrupt status, settled>200, ABORTED_ZERO_FILL, upgrade recovery, & late TX revision."""
    slot_0, _, spot, _, _ = p5_e2e._nov26_27nov26_chain()

    # Permutation 1: LIVE settled -> OFFICIAL outcome lands BEFORE archive_settled_live_executions -> compact_locked must NOT misclassify
    accept_put = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000, require_outside_at_t0=True)
    wb, d_obj, _, dos_root, hand_dir, ep_dir, cond, clk, _, _ = joint._make_real_p5_accept(
        tmp_path / "p1", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="p1"
    )
    short_i, long_i = cond["short_instrument"], cond["long_instrument"]
    venue = joint._new_venue_from_p5_contract(cond, now_ms=clk[0], spot_usd=62_000.0)
    st, _, coord = joint._new_live_armed_coord(tmp_path / "p1_exec", venue, dos_root, qty_btc="0.2", slice_btc="0.2")
    p2_int._drive(coord, venue, short_i, long_i, n=6, dt_ms=500)
    exp_ms = int(cond["expiry_ms"])
    venue._now_ms = exp_ms + 10_000
    venue.set_spot_usd("62100")
    venue.expire_at_settlement("62100")
    p2_int._drive(coord, venue, short_i, long_i, n=6, dt_ms=1000)
    exec_ep = st.get_latest_episode()
    assert exec_ep is not None and exec_ep.cashflow_settled is True
    st.close()

    clk[0] = exp_ms + 6 * M
    day_iso = datetime.fromtimestamp(exp_ms / 1000, tz=timezone.utc).date().isoformat()
    monkeypatch.setattr(dossier, "public", lambda method, **params: {"data": [{"date": day_iso, "delivery_price": 62_100.0}]})
    monkeypatch.setattr(dossier.archive.Deribit, "index_path", lambda _s: [[exp_ms - M, 62_050.0], [exp_ms, 62_100.0]])
    list(d_obj.settle_due())
    lce_id = next(r["episode_id"] for r in wb.locked_candidates.list() if (r.get("ai_shadow") or {}).get("hand_id") == hand_dir.name)
    wb.locked_candidates.record_gap(lce_id, now_ms=exp_ms + 6 * M, reason="expired", expired=True)
    # Check both fail-closed when exec_status_path is None AND when exec_status_path IS wired cleanly
    wb.clock_ms = lambda: exp_ms + 6 * M + 5_000  # type: ignore[method-assign]
    wb.compact_locked(exp_ms + 6 * M + 5_000)
    assert not (hand_dir / "tracking" / "trajectory_archive.json").exists()
    wb.config.exec_status_path = tmp_path / "p1_exec" / "public_status.json"
    st_json = json.loads((tmp_path / "p1_exec" / "public_status.json").read_text(encoding="utf-8"))
    st_json["generated_at_ms"] = exp_ms + 6 * M + 5_000
    (tmp_path / "p1_exec" / "public_status.json").write_text(json.dumps(st_json), encoding="utf-8")
    wb.compact_locked(exp_ms + 6 * M + 5_000)
    assert not (hand_dir / "tracking" / "trajectory_archive.json").exists()
    assert next(r for r in wb.locked_candidates.list() if r["episode_id"] == lce_id).get("cold_archived_at_ms") is None

    # Now sync archives live_settlement.json & seals LIVE_EXECUTION_SETTLED
    clk[0] = exp_ms + 10 * M
    with t_trk.serving(wb) as base_url:
        rows = tracking.archive_settled_live_executions(d_obj, tmp_path / "p1_exec" / "settled_ledger.json", service=t_trk.post(base_url, wb))
    assert len(rows) == 1
    assert json.loads((hand_dir / "tracking" / "trajectory_archive.json").read_text(encoding="utf-8"))["archive_basis"] == "LIVE_EXECUTION_SETTLED"
    assert tracking.ensure_terminal_archive(dos_root, next(r for r in wb.locked_candidates.list() if r["episode_id"] == lce_id)) is True

    # Permutations 2-6: protection-leg-only fill, corrupt/missing status, >200 history (via settled_ledger only), & ABORTED_ZERO_FILL
    wb_m, d_m, hand_prot, clk_m, exp_m = t_trk.sample(tmp_path / "perm_multi", "Accept / Call")
    with t_trk.serving(wb_m) as base_m:
        svc_m = t_trk.post(base_m, wb_m)
        rec_prot = tracking.link(d_m, hand_prot, svc_m, t_trk.RULE)
    assert rec_prot["state"] == "SHADOW_LOCK_CREATED", rec_prot
    ep_prot = hand_prot.parent.parent / "episodes" / rec_prot["origin"]["dossier_episode_id"]
    dossier.publish(hand_prot.parent.parent / "outcomes" / "outcome_m", {"outcome.json": dossier.encode({"classification": "OFFICIAL", "expiry_ms": exp_m, "recorded_at_ms": exp_m + 6 * M, "delivery": 100000.0})})

    # Clean 2nd hand (truly ABORTED_ZERO_FILL) with distinct hand_id on its own clean workbench
    wb_z, d_z, hand_z_seed, clk_z, exp_z = t_trk.sample(tmp_path / "perm_zero", "Accept / Call")
    hand_z = d_z.expect(exp_z, "AD_HOC", reference="ZERO_FILL_UNIQUE")
    assert hand_z.name != hand_prot.name
    d_z.deal(hand_z, dossier.read(hand_z_seed / "evidence" / "source.json"))
    dec_z_seed = dossier.read(hand_z_seed / "decision.json")
    raw_z_seed = (hand_z_seed / "responses" / dossier.key(dec_z_seed["attempt_id"]) / "response.raw").read_bytes()
    d_z.respond(hand_z, "rz_unique", "RECEIVED", raw_z_seed, t_trk.EXCERPTS, model="m1", requested=clk_z[0], decided=clk_z[0])
    with t_trk.serving(wb_z) as base_z:
        rec_z = tracking.link(d_z, hand_z, t_trk.post(base_z, wb_z), t_trk.RULE)
    assert rec_z["state"] == "SHADOW_LOCK_CREATED", rec_z
    ep_z = hand_z.parent.parent / "episodes" / rec_z["origin"]["dossier_episode_id"]
    dossier.publish(hand_z.parent.parent / "outcomes" / "outcome_z", {"outcome.json": dossier.encode({"classification": "OFFICIAL", "expiry_ms": exp_z, "recorded_at_ms": exp_z + 6 * M, "delivery": 100000.0})})

    lce_prot = rec_prot["t0"]["tracker_episode_id"]
    lce_z = rec_z["t0"]["tracker_episode_id"]
    wb_m.locked_candidates.record_gap(lce_prot, now_ms=exp_m + 1_000, reason="expired", expired=True)
    wb_z.locked_candidates.record_gap(lce_z, now_ms=exp_z + 1_000, reason="expired", expired=True)

    exec_m_dir = tmp_path / "perm_exec"
    exec_m_dir.mkdir(parents=True, exist_ok=True)
    status_m = exec_m_dir / "public_status.json"
    ledger_m = exec_m_dir / "settled_ledger.json"
    t_comb = max(exp_m, exp_z) + 2 * M
    wb_m.config.exec_status_path = status_m
    wb_z.config.exec_status_path = status_m
    wb_m.clock_ms = lambda: t_comb  # type: ignore[method-assign]
    wb_z.clock_ms = lambda: t_comb  # type: ignore[method-assign]

    # Missing/corrupt status -> must defer UNENTERED_EXPIRED_OFFICIAL fail-closed
    status_m.write_text("{corrupt", encoding="utf-8")
    wb_m.compact_locked(t_comb)
    wb_z.compact_locked(t_comb)
    assert not (hand_prot / "tracking" / "trajectory_archive.json").exists()
    assert not (hand_z / "tracking" / "trajectory_archive.json").exists()

    # Valid status (empty history_episodes) + settled_ledger holding BOTH hand_prot (protection-only fill!) and hand_z (ABORTED_ZERO_FILL)
    status_m.write_text(json.dumps({"generated_at_ms": t_comb, "mode": "LIVE", "health": "OK", "active_episode": None, "history_episodes": []}), encoding="utf-8")
    prot_ep = _make_settled_ep_payload(
        hand_prot, ep_prot, exec_ep_id="ex_prot", now_ms=exp_m + M,
        exit_reason="LONG_ONLY_ABORT_EXIT", terminal_outcome="EARLY_FLAT_SETTLED",
        realized_pnl="-0.0002", actual_fees="0.00003", ep_filled="0.1", es_filled="0", matched_qty="0",
        trades=[{"trade_id": "tp1", "purpose": "EP", "qty_btc": "0.1"}],
    )
    z_ep = _make_settled_ep_payload(
        hand_z, ep_z, exec_ep_id="ex_z", now_ms=exp_z + M,
        exit_reason="ENTRY_WINDOW_EXPIRED", terminal_outcome="ABORTED_ZERO_FILL",
        realized_pnl="0", actual_fees="0", cashflow="0", ep_filled="0", es_filled="0", matched_qty="0", trades=[],
    )
    ledger_m.write_text(json.dumps(_wrap_settled_ledger([prot_ep, z_ep], t_comb)), encoding="utf-8")

    wb_m.compact_locked(t_comb)
    wb_z.compact_locked(t_comb)
    # hand_prot MUST be protected (not UNENTERED_EXPIRED_OFFICIAL), while hand_z (ABORTED_ZERO_FILL) cleanly seals UNENTERED_EXPIRED_OFFICIAL!
    assert not (hand_prot / "tracking" / "trajectory_archive.json").exists()
    assert json.loads((hand_z / "tracking" / "trajectory_archive.json").read_text(encoding="utf-8"))["archive_basis"] == "UNENTERED_EXPIRED_OFFICIAL"

    # archive_settled_live_executions archives hand_prot ONLY (skips ABORTED_ZERO_FILL!), and NB-2 summary links archive for hand_z
    with t_trk.serving(wb_m) as base_m:
        arch_rows_m = tracking.archive_settled_live_executions(d_m, ledger_m, service=t_trk.post(base_m, wb_m))
    assert [r["hand_id"] for r in arch_rows_m] == [hand_prot.name]
    assert json.loads((hand_prot / "tracking" / "trajectory_archive.json").read_text(encoding="utf-8"))["archive_basis"] == "LIVE_EXECUTION_SETTLED"
    with t_trk.serving(wb_z) as base_z:
        arch_rows_z = tracking.archive_settled_live_executions(d_z, ledger_m, service=t_trk.post(base_z, wb_z))
    assert arch_rows_z == [] and not (hand_z / "tracking" / "live_settlement.json").exists()
    d_z.clock = lambda: exp_z + 3 * M  # type: ignore[method-assign]
    sum_md = d_z.summary(exp_z).read_text(encoding="utf-8")
    assert "[未入场轨迹归档身份]" in sum_md and f"/#lock-{lce_z}" not in sum_md

    # Permutation 7 & Section 6.2 Half B: Upgrade misclassified UNENTERED_EXPIRED_OFFICIAL -> LIVE_EXECUTION_SETTLED + late revision
    # Simulate legacy misclassified UNENTERED_EXPIRED_OFFICIAL on a hand with live_settlement
    wb_u, d_u, hand_u, clk_u, exp_u = t_trk.sample(tmp_path / "u", "Accept / Call")
    with t_trk.serving(wb_u) as base_u:
        rec_u = tracking.link(d_u, hand_u, t_trk.post(base_u, wb_u), t_trk.RULE)
    ep_u = hand_u.parent.parent / "episodes" / rec_u["origin"]["dossier_episode_id"]
    lce_u = rec_u["t0"]["tracker_episode_id"]
    wb_u.locked_candidates.stop(lce_u, now_ms=clk_u[0] + 1_000, stop_reason="done")
    exported_u = wb_u.shadow_tracking("export", {"dossier_id": hand_u.parent.parent.name, "hand_id": hand_u.name})
    wrong_ptr = tracking.publish_non_shadow_trajectory_archive(d_u, hand_u, exported_u, archive_basis="UNENTERED_EXPIRED_OFFICIAL", now_ms=clk_u[0] + 1_000)
    old_exp_dir = hand_u / "tracking" / "exports" / wrong_ptr["export_id"]
    assert old_exp_dir.is_dir() and tracking.ensure_terminal_archive(d_u.root, wb_u.locked_candidates.detail(lce_u)["episode"]) is False

    ledger_u = tmp_path / "ledger_u.json"
    ep_u_pay = _make_settled_ep_payload(hand_u, ep_u, exec_ep_id="ex_u", now_ms=clk_u[0] + 2_000, realized_pnl="0.0010", actual_fees="0.0001")
    ledger_u.write_text(json.dumps(_wrap_settled_ledger([ep_u_pay], clk_u[0] + 2_000)), encoding="utf-8")
    with t_trk.serving(wb_u) as base_u:
        tracking.archive_settled_live_executions(d_u, ledger_u, service=t_trk.post(base_u, wb_u))
    new_ptr = json.loads((hand_u / "tracking" / "trajectory_archive.json").read_text(encoding="utf-8"))
    assert new_ptr["archive_basis"] == "LIVE_EXECUTION_SETTLED"
    assert new_ptr["supersedes_archive_basis"] == "UNENTERED_EXPIRED_OFFICIAL"
    assert new_ptr["supersedes_export_id"] == wrong_ptr["export_id"]
    assert old_exp_dir.is_dir()  # Old immutable export preserved
    assert tracking.ensure_terminal_archive(d_u.root, wb_u.locked_candidates.detail(lce_u)["episode"]) is True

    # Late fee/settlement adjustment -> original live_settlement.json SHA-256 preserved, revision appended & surfaced by audit_record()
    live_sha_orig = hashlib.sha256((hand_u / "tracking" / "live_settlement.json").read_bytes()).hexdigest()
    ep_u_rev = _make_settled_ep_payload(hand_u, ep_u, exec_ep_id="ex_u", now_ms=clk_u[0] + 5_000, realized_pnl="0.00095", actual_fees="0.00015", settlement_pnl="-0.00005", cashflow="0.00095")
    ledger_u.write_text(json.dumps(_wrap_settled_ledger([ep_u_rev], clk_u[0] + 5_000)), encoding="utf-8")
    d_u.clock = lambda: clk_u[0] + 5_000  # type: ignore[method-assign]
    with t_trk.serving(wb_u) as base_u:
        rev_rows = tracking.archive_settled_live_executions(d_u, ledger_u, service=t_trk.post(base_u, wb_u))
    assert len(rev_rows) == 1 and rev_rows[0]["state"] == "LIVE_EXECUTION_REVISED"
    assert hashlib.sha256((hand_u / "tracking" / "live_settlement.json").read_bytes()).hexdigest() == live_sha_orig
    aud_rev = tracking.audit_record(hand_u, clk_u[0] + 6_000, {}, detail=True)
    assert aud_rev["live_execution_archive"]["realized_pnl_btc"] == "0.00095"
    assert aud_rev["live_execution_archive"]["revision_count"] == 1
    assert tracking.episode_management_summary(d_u.root, hand_u.parent.parent.name, hand_u.name)["live_execution_archive"]["realized_pnl_btc"] == "0.00095"

    # Section 6.2 Half A: Post-settlement bounded late TX_LOG discovery during IDLE (0 option book fetches!)
    venue_tx = p2_int._setup_venue()
    st_tx, adp_tx, coord_tx, dos_tx = p2_int._new_coord(tmp_path / "late_tx_coord", venue_tx, mode="TESTNET")
    try:
        p2_int._build_p5_dossier(dos_tx, expiry_ms=venue_tx.server_time_ms + 60_000_000)
        p2_int._drive(coord_tx, venue_tx, "BTC-25NOV26-62000-P", "BTC-25NOV26-60000-P", n=4, dt_ms=50)
        ep_tx = st_tx.get_active_episode()
        assert ep_tx is not None
        venue_tx.set_server_time(ep_tx.expiry_ms + 10_000)
        venue_tx.set_spot_usd("62500")
        venue_tx.expire_at_settlement("62500")
        p2_int._drive(coord_tx, venue_tx, "BTC-25NOV26-62000-P", "BTC-25NOV26-60000-P", n=6, dt_ms=1000)
        ep_tx_done = st_tx.get_episode(ep_tx.episode_id)
        assert ep_tx_done is not None and ep_tx_done.cashflow_settled is True
        books_before_idle = adp_tx.book_fetch_calls
        # Inject a late fee adjustment TX_LOG post-settlement linked via known trade_id (e.g. fee rebate -0.00002 -> +0.00002 cashflow)
        first_trade_id = st_tx.rebuild_episode_ledger(ep_tx_done.episode_id)["trades"][0]["trade_id"]
        venue_tx.advance_time(16 * 60_000)
        released_tx = venue_tx.settle_delayed_tx_log(
            entry_type="settlement",
            instrument_name=ep_tx.short_instrument,
            cashflow="0.00002",
            commission="-0.00002",
            trade_id=first_trade_id,
        )
        coord_tx.run_tick(now_ms=venue_tx.server_time_ms)
        assert adp_tx.book_fetch_calls == books_before_idle  # Spec 5.2 D-9: zero expired book polls!
        events_after = st_tx.get_venue_events(ep_tx.episode_id)
        injected_tx_id = released_tx[0].id
        assert any(ev["tx_log_id"] == injected_tx_id or ev["raw"].get("id") == injected_tx_id for ev in events_after)
    finally:
        st_tx.close()


def test_blocker4_160_rejects_unbounded_restart_outage_60d_cleanup_and_6_3_6_4(tmp_path: Path) -> None:
    """BLOCKER-4, 6.3, 6.4: >128 rejects lossless via 0o644 projection + dossier archive + 60d cleanup; SHADOW_ONLY startup_init; NB-4."""
    # 6.3 SHADOW_ONLY startup_init emits public_status.json immediately
    st_sh_dir = tmp_path / "sh_exec"
    sh_status = st_sh_dir / "public_status.json"
    st_sh = store_mod.ExecutionStore(st_sh_dir / "exec_store.sqlite")
    coord_sh = coord_mod.ExecutionCoordinator(
        mode="SHADOW_ONLY",
        store=st_sh,
        adapter=p2_int.SimExchangeAdapter(p2_int._setup_venue()),
        status_path=sh_status,
        dossier_root=tmp_path / "sh_dos",
    )
    coord_sh.startup_init(now_ms=1_800_000_000_000)
    assert sh_status.is_file() and json.loads(sh_status.read_text(encoding="utf-8"))["health"] == "SHADOW_IDLE"
    assert (st_sh_dir / "hand_admission_rejects.json").is_file()
    st_sh.close()

    # 6.4 NB-4: 2-tuple annotation verified
    ret_ann = str(inspect.signature(policy._reconcile_commands).return_annotation)
    assert "PolicyAction" not in ret_ann

    # BLOCKER-4: >150 rejects persisted, idle-cached, archived via sync_open Phase 0, & survive restart + outage + 60d cleanup
    wb_b4, _, clk_b4, first_b4 = t_lock.setup(tmp_path / "wb_b4")
    t_now = int(clk_b4[0])
    exp_ms = int(first_b4["contract"]["expiry_ms"])
    venue = p2_int._setup_venue(t0=t_now, expiry_ms=exp_ms)
    dos_root = tmp_path / "dos_160"
    exec_dir = tmp_path / "exec_160"
    wb_b4.config.shadow_dossier_root = dos_root
    status_path = exec_dir / "public_status.json"
    wb_b4.config.exec_status_path = status_path
    st = store_mod.ExecutionStore(exec_dir / "exec_store.sqlite")
    adp = p2_int.SimExchangeAdapter(venue)
    coord = coord_mod.ExecutionCoordinator(
        mode="TESTNET", env_tag="tn", subaccount_id="sub-tn",
        store=st, adapter=adp, status_path=status_path, dossier_root=dos_root,
    )
    coord.startup_init(initial_entry_armed=True, initial_budget_cap_btc=D("0.50"), initial_max_qty_btc=D("0.1"), now_ms=t_now)

    did = "Deribit_BTC_20261124T080000Z"
    hand_ids: list[str] = []
    # Seed 160 terminal/out-of-window hands (>128 cap) directly with valid P5 accept contracts
    for i in range(160):
        hid = f"hand_{i:024x}"
        hand_ids.append(hid)
        hd = p2_int._build_p5_dossier(
            dos_root, dossier_id=did, hand_id=hid, ep_id=f"ep_{i:04d}",
            expiry_ms=exp_ms, decided_at_ms=t_now - (i + 1) * 10_000,
        )
        exp_doc = json.loads((hd / "expected.json").read_text(encoding="utf-8"))
        exp_doc.update({"dossier_id": did, "hand_id": hid, "sample": "AD_HOC", "scheduled_at_ms": None})
        (hd / "expected.json").write_text(json.dumps(exp_doc, sort_keys=True), encoding="utf-8")
        link_doc = json.loads((hd / "tracking" / "link.json").read_text(encoding="utf-8"))
        link_doc.setdefault("t0", {})["tracker_episode_id"] = f"lce_b4_{i:04d}"
        (hd / "tracking" / "link.json").write_text(json.dumps(link_doc, sort_keys=True), encoding="utf-8")
    # Tight budget -> oldest >180s get DECISION_TIMESTAMP_OUT_OF_WINDOW (TERMINAL), newest get BUDGET (TRANSIENT)
    coord.handle_capital_policy({"entry_armed": True, "budget_cap_btc": "0.0010", "max_qty_btc": "0.1", "operator": "op"}, now_ms=t_now, run_tick_after=False)
    pub = coord.run_tick(now_ms=t_now)
    assert len(pub["hand_admission_rejects"]) == 128

    proj_path = exec_dir / "hand_admission_rejects.json"
    proj_doc = json.loads(proj_path.read_text(encoding="utf-8"))
    assert proj_doc["count"] == 160 and len(proj_doc["rejects"]) == 160

    earliest_hand = dos_root / "dossiers" / did / "hands" / hand_ids[-1]
    newest_hand = dos_root / "dossiers" / did / "hands" / hand_ids[0]

    # While hand_ids[0] is still an in-window TRANSIENT reject at t_now, Phase 0 MUST NOT archive it yet, while TERMINAL rejects archive
    d_inwin = dossier.Dossiers(dos_root, clock=lambda: t_now)
    arch_inwin = tracking.archive_hand_admission_rejects(d_inwin, exec_status_path=status_path)
    assert len(arch_inwin) > 0 and not (newest_hand / "tracking" / "admission_reject.json").exists()
    assert (earliest_hand / "tracking" / "admission_reject.json").is_file()

    # Workbench _locked_unfilled_hands reads hand_admission_rejects.json for earliest dropped hand (not in public_status 128-cap!)
    pt_b4 = wb_b4._lockable_points[first_b4["snapshot_id"]]
    earliest_hid = hand_ids[-1]
    assert earliest_hid not in pub["hand_admission_rejects"]
    res_lk_b4 = wb_b4.locked_candidates.lock(
        pt_b4, request_key="rk_b4_earliest", now_ms=t_now,
        shadow_origin={"dossier_id": did, "hand_id": earliest_hid, "dossier_episode_id": "ep_0159", "request_key": "rk_b4_earliest", "decided_at_ms": t_now - 160 * 10_000},
    )
    wb_b4.locked_candidates.stop(res_lk_b4["episode"]["episode_id"], now_ms=t_now + 1000, stop_reason="test")
    unfilled_proj = wb_b4._locked_unfilled_hands(pub, {}, {}, now_ms=t_now + 2000)
    by_hid_proj = {u["hand_id"]: u for u in unfilled_proj}
    assert by_hid_proj[earliest_hid].get("admission_reject") is not None

    # Settle all remaining within-window hands to terminal OUT_OF_WINDOW, then verify idle tick writes 0 bytes
    t_stable = t_now + 200_000
    venue.set_server_time(t_stable)
    coord.run_tick(now_ms=t_stable)
    mtime_before = proj_path.stat().st_mtime_ns
    venue.set_server_time(t_stable + 5_000)
    coord.run_tick(now_ms=t_stable + 5_000)
    assert proj_path.stat().st_mtime_ns == mtime_before
    st.close()

    # Archive all 160 via sync_open Phase 0 (all 160 now TERMINAL / TTL-expired)
    d_arch = dossier.Dossiers(dos_root, clock=lambda: exp_ms + 5 * M)
    archived = tracking.archive_hand_admission_rejects(d_arch, exec_status_path=status_path)
    assert (newest_hand / "tracking" / "admission_reject.json").is_file()
    assert len(list(dos_root.glob("dossiers/*/hands/*/tracking/admission_reject.json"))) == 160 and len(archived) > 0

    # Remove public_status.json AND hand_admission_rejects.json to simulate outage/60d cleanup -> dossier archive STILL serves audit_record & Workbench!
    status_path.unlink()
    proj_path.unlink()
    unfilled_arch = wb_b4._locked_unfilled_hands({}, {}, {}, now_ms=t_now + 2000)
    assert {u["hand_id"]: u for u in unfilled_arch}[earliest_hid].get("admission_reject") is not None
    for target_hand in (earliest_hand, newest_hand):
        aud = tracking.audit_record(target_hand, exp_ms + 5 * M, {}, exec_status_path=status_path)
        assert aud.get("admission_reject") is not None
        assert aud["admission_reject"]["final_unentered"] is True
        assert aud["admission_reject"]["source"] == "dossier_archive"

"""Phase 3 tests: LIVE official research settle, F3 64-cap separation, F6 archival/attribution, F7 per-hand rejects & audit separation."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path

import pytest

from tools import astra_exec_contracts_v1 as contracts
from tools import astra_exec_store_v1 as store_mod
from tools import astra_execution_coordinator_v1 as coord_mod
from tools import astra_locked_candidate_store_v1 as locked_store
from tools import astra_player_dossier_v1 as dossier
from tools import astra_player_tracking_v13 as tracking
from tools import astra_workbench_v20 as workbench
import test_astra_exec_p2_integration as p2_int
import test_astra_locked_followup as t_lock
import test_astra_player_tracking_v13 as t_trk


DAY = 86_400_000
M = dossier.MINUTE


def _make_settled_ledger(hand: Path, ep_dir: Path, *, exec_ep_id: str, exit_reason: str = "NATURAL_EXPIRY_SETTLED", now_ms: int) -> dict:
    return {
        "schema": "astra_exec_settled_ledger@1.0.0",
        "generated_at_ms": now_ms,
        "episodes": [
            {
                "episode_id": exec_ep_id,
                "hand_id": hand.name,
                "dossier_id": hand.parent.parent.name,
                "p5_episode_id": ep_dir.name,
                "mode": "LIVE",
                "actual_exit_reason": exit_reason,
                "terminal_outcome": "EXPIRY_SETTLED",
                "phase": "CASHFLOW_SETTLED",
                "realized_pnl_btc": "0.0012",
                "actual_fees_btc": "0.0001",
                "settlement_pnl_btc": "0",
                "cashflow_btc": "0.0012",
                "ep_filled_btc": "0.1",
                "es_filled_btc": "0.1",
                "matched_qty_btc": "0.1",
                "matched_net_credit_btc": "0.0025",
                "trades_missing_tx_log_count": 0,
                "short_liability_cleared": True,
                "inventory_cleared": True,
                "cashflow_settled": True,
                "updated_at_ms": now_ms - 500,
                "ledger": {"trades": [{"trade_id": "t_ep", "purpose": "EP", "qty_btc": "0.1"}], "two_stage_settlement": {"stage": 2}},
                "commands": [],
            }
        ],
    }


def test_official_research_settle_covers_decision_types_and_preserves_live_settlement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Dossiers.settle_due() settles Accept/Reject/Unknown/PARSE_FAILED research outcomes without mutating live_settlement.json or enabling shadow settle."""
    assert os.environ.get("ASTRA_SHADOW_SETTLEMENT_ENABLED", "0") == "0"

    wb, d, hand_accept, clock, expiry = t_trk.sample(tmp_path / "settle_cases", "Accept / Call")
    # Hand 2: Reject
    hand_reject = d.expect(expiry, "AD_HOC", reference="CASE_REJECT")
    cases = [wb.case_file(c["snapshot"]["snapshot_id"]) for c in wb._current_view["candidates"]]
    pts = [[t, 100_000] for t in range(clock[0] - dossier.DAY, clock[0] + 1, M)]
    cards = []
    native = []
    for cs in cases:
        read = cs["build"]["built_at_ms"]
        walls = dict(expiry_ms=expiry, walls={"pin": 99_000}, top={"oi_put": [{"strike": 98_000}], "oi_call": [{"strike": 102_000}]})
        dossier.player.entry(cs, "L3.expiry_walls").update(values=walls, asof_ms=read, quality="ok")
        contract = dossier.player.values(cs, "L1.contract")
        cards.append(dossier.levels.build_card(expiry_ms=expiry, rnd="r2", side=contract["side"], read_at_ms=read, walls=walls, points=pts, case=cs, contract=contract, snapshots=[]))
        for leg in ("short_instrument", "long_instrument"):
            native.append(dict(instrument_name=contract[leg], expiration_timestamp=expiry, settlement_currency="BTC", is_active=True))
    path = dict(schema="index_path@0.1", index_name="btc_usd", expiry_ms=expiry, points=pts, fetched_at_ms=clock[0])
    for h_extra, tag, raw_bytes in (
        (hand_reject, "rej", b"## Reject\nSpread premium insufficient.\n"),
        (d.expect(expiry, "AD_HOC", reference="CASE_UNKNOWN"), "unk", b"## Unknown\nNo clear structural edge.\n"),
        (d.expect(expiry, "AD_HOC", reference="CASE_BAD"), "bad", b"unstructured broken reply without heading\n"),
    ):
        d.deal(h_extra, dossier.seal_source(cases, cards, path, [], native, received_at_ms=clock[0], source="TEST_FROZEN"))
        if tag == "bad":
            d.respond(h_extra, f"r_{tag}", "RECEIVED", raw_bytes, {}, model="m1", requested=clock[0], decided=clock[0])
        else:
            d.respond(h_extra, f"r_{tag}", "RECEIVED", raw_bytes, t_trk.EXCERPTS, model="m1", requested=clock[0], decided=clock[0])

    # Place authentic live_settlement.json on hand_accept and snapshot SHA-256
    live_path = hand_accept / "tracking" / "live_settlement.json"
    dossier.write(live_path, dossier.encode({
        "schema": "live_execution_archive@1",
        "exec_episode_id": "exec_real_01",
        "dossier_id": hand_accept.parent.parent.name,
        "hand_id": hand_accept.name,
        "p5_episode_id": "episode_01",
        "mode": "LIVE",
        "actual_exit_reason": "NATURAL_EXPIRY_SETTLED",
        "realized_pnl_btc": "0.0011",
    }))
    live_sha_before = hashlib.sha256(live_path.read_bytes()).hexdigest()

    # Verify LIVE sync still suppresses shadow settlement & terminal.json
    clock[0] = expiry + 5 * M
    day_iso = datetime.fromtimestamp(expiry / 1000, tz=timezone.utc).date().isoformat()
    monkeypatch.setattr(dossier, "public", lambda method, **params: {"data": [{"date": day_iso, "delivery_price": 100_500.0}]})
    monkeypatch.setattr(dossier.archive.Deribit, "index_path", lambda _: [[expiry - M, 100_200.0], [expiry, 100_500.0]])

    errs: list[dict] = []
    settled = list(d.settle_due(errors=errs))
    assert errs == [] and len(settled) == 1
    # 2nd settle_due is a pure no-op
    assert list(d.settle_due(errors=errs)) == [] and errs == []
    assert hashlib.sha256(live_path.read_bytes()).hexdigest() == live_sha_before

    outcomes = list((d.path(expiry) / "outcomes").glob("outcome_*/outcome.json"))
    assert len(outcomes) == 1
    out_doc = dossier.read(outcomes[0])
    assert out_doc["classification"] == "OFFICIAL"
    assert out_doc["delivery"] == 100_500.0
    by_hand = {h["hand_id"]: h for h in out_doc["hands"]}
    assert set(by_hand) >= {hand_accept.name, hand_reject.name}
    assert not (hand_accept / "tracking" / "terminal.json").exists()


def test_f3_cold_archival_breaks_64_cap_90d_keeps_retention_and_protects_active_live(tmp_path: Path) -> None:
    """Hot/cold separation clears 180 locks across 90 days (max_episodes=64, 60d retention) without forging terminal.json or dropping unsettled LIVE hands."""
    wb, _, clock, first = t_lock.setup(tmp_path / "wb")
    t_base = clock[0]
    pt = wb._lockable_points[first["snapshot_id"]]
    expiry = int(first["contract"]["expiry_ms"])

    wb.config.locked_max_episodes = 64
    wb.config.shadow_experiment = True
    wb.config.shadow_dossier_root = tmp_path / "dos"
    wb.config.shadow_service_token = "tok"
    wb.locked_candidates = locked_store.LockedCandidateStore(wb.config.state_dir / "locked_candidates", max_episodes=64, max_active=4)
    exec_status_path = tmp_path / "exec" / "public_status.json"
    exec_status_path.parent.mkdir(parents=True, exist_ok=True)
    wb.config.exec_status_path = exec_status_path

    # 1. Verify active unsettled LIVE hand (expired in tracker, still open in coordinator) is NOT cold-archived
    did_open = "Deribit_BTC_20260926T080000Z"
    hid_open = "hand_" + ("a" * 24)
    hand_open = wb.config.shadow_dossier_root / "dossiers" / did_open / "hands" / hid_open
    dossier.publish(wb.config.shadow_dossier_root / "dossiers" / did_open / "outcomes" / "outcome_open", {"outcome.json": dossier.encode({"classification": "OFFICIAL", "expiry_ms": expiry})})
    dossier.write(hand_open / "expected.json", dossier.encode({"dossier_id": did_open, "hand_id": hid_open, "sample": "AD_HOC", "expiry_ms": expiry, "scheduled_at_ms": None, "recorded_at_ms": clock[0]}))
    open_origin = {"dossier_id": did_open, "hand_id": hid_open, "dossier_episode_id": "ep_open", "request_key": "rk_open_live", "decided_at_ms": clock[0] - 1000, "decision_index_usd": 100_000.0}
    res_open = wb.locked_candidates.lock(pt, request_key="rk_open_live", now_ms=clock[0], shadow_origin=open_origin)
    t0_open = wb.locked_candidates.read_point(res_open["episode"]["t0_baseline_point_id"])
    t0_open_bytes = dossier.encode(t0_open)
    dossier.write(hand_open / "tracking" / "t0" / "point.json", t0_open_bytes)
    dossier.write(hand_open / "tracking" / "link.json", dossier.encode({"state": "SHADOW_LOCK_CREATED", "execution_allowed": False, "recorded_at_ms": clock[0], "t0_sha256": dossier.sha(t0_open_bytes), "t0": tracking.tracker_t0(open_origin, res_open["episode"], t0_open), "origin": open_origin}), replace=True)
    wb.locked_candidates.record_gap(res_open["episode"]["episode_id"], now_ms=expiry + 1000, reason="expired", expired=True)
    exec_status_path.write_text(json.dumps({
        "generated_at_ms": clock[0],
        "mode": "LIVE",
        "active_episode": {
            "episode_id": "exec_open_1",
            "dossier_id": did_open,
            "hand_id": hid_open,
            "p5_episode_id": "ep_open",
            "mode": "LIVE",
            "phase": "EXIT_LATCHED",
            "cashflow_settled": False,
        },
        "history_episodes": [],
    }), encoding="utf-8")
    wb.compact_locked(clock[0] + DAY // 3)
    open_summary = wb.locked_candidates.list()[0]
    assert open_summary.get("cold_archived_at_ms") is None
    assert not (hand_open / "tracking" / "trajectory_archive.json").exists()
    assert not (hand_open / "tracking" / "terminal.json").exists()

    # Now settle that hand on disk via live_settlement.json & clear active_episode -> becomes eligible for cold archive without drop (<60d)
    exec_status_path.write_text(json.dumps({"generated_at_ms": clock[0] + 2000, "mode": "LIVE", "active_episode": None, "history_episodes": []}), encoding="utf-8")
    dossier.write(hand_open / "tracking" / "live_settlement.json", dossier.encode({
        "schema": "live_execution_archive@1", "exec_episode_id": "exec_open_1", "dossier_id": did_open,
        "hand_id": hid_open, "p5_episode_id": "ep_open", "mode": "LIVE", "actual_exit_reason": "NATURAL_EXPIRY_SETTLED",
        "realized_pnl_btc": "0.0004", "settled_at_ms": clock[0] + 2000,
    }))
    rep_cold = wb.compact_locked(clock[0] + DAY // 3)
    assert rep_cold.get("cold_archived", 0) >= 1
    assert rep_cold.get("dropped_episodes") == []
    assert not (hand_open / "tracking" / "terminal.json").exists()
    assert (hand_open / "tracking" / "trajectory_archive.json").is_file()
    readiness = wb.shadow_tracking("readiness", {})
    assert readiness["hot_episodes"] == 0 and readiness["cold_archived_episodes"] == 1

    # 2. Run 180 locks across 90 days (2/day) mixing LIVE-settled, unentered-expired, and manual USER locks
    peak_hot = 0
    peak_total = 0
    sample_hands: list[Path] = []
    for idx in range(180):
        clock[0] = t_base + (idx + 1) * (DAY // 2)
        exec_status_path.write_text(json.dumps({"generated_at_ms": clock[0], "mode": "LIVE", "active_episode": None, "history_episodes": []}), encoding="utf-8")
        day_ts = t_base + ((idx // 2) + 2) * DAY
        did = f"Deribit_BTC_{datetime.fromtimestamp(day_ts / 1000, tz=timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
        hid = f"hand_{idx:024x}"
        hand = wb.config.shadow_dossier_root / "dossiers" / did / "hands" / hid
        out_dir = wb.config.shadow_dossier_root / "dossiers" / did / "outcomes" / "outcome_sim"
        if not out_dir.exists():
            dossier.publish(out_dir, {"outcome.json": dossier.encode({"classification": "OFFICIAL", "expiry_ms": expiry})})
        dossier.write(hand / "expected.json", dossier.encode({"dossier_id": did, "hand_id": hid, "sample": "AD_HOC", "expiry_ms": expiry, "scheduled_at_ms": None, "recorded_at_ms": clock[0]}))
        is_manual = (idx % 3 == 2)
        origin = None if is_manual else {"dossier_id": did, "hand_id": hid, "dossier_episode_id": f"ep_{idx:03d}", "request_key": f"rk_90d_{idx:03d}", "decided_at_ms": clock[0] - 1000, "decision_index_usd": 100_000.0}
        res = wb.locked_candidates.lock(pt, request_key=f"rk_90d_{idx:03d}", now_ms=clock[0], shadow_origin=origin)
        ep_id = res["episode"]["episode_id"]
        if not is_manual:
            sample_hands.append(hand)
            t0_pt = wb.locked_candidates.read_point(res["episode"]["t0_baseline_point_id"])
            t0_b = dossier.encode(t0_pt)
            dossier.write(hand / "tracking" / "t0" / "point.json", t0_b)
            dossier.write(hand / "tracking" / "link.json", dossier.encode({"state": "SHADOW_LOCK_CREATED", "execution_allowed": False, "recorded_at_ms": clock[0], "t0_sha256": dossier.sha(t0_b), "t0": tracking.tracker_t0(origin, res["episode"], t0_pt), "origin": origin}), replace=True)
        if idx % 3 == 0:
            dossier.write(hand / "tracking" / "live_settlement.json", dossier.encode({"schema": "live_execution_archive@1", "exec_episode_id": f"ex_{idx}", "dossier_id": did, "hand_id": hid, "p5_episode_id": f"ep_{idx:03d}", "mode": "LIVE", "actual_exit_reason": "NATURAL_EXPIRY_SETTLED", "realized_pnl_btc": "0.0005", "settled_at_ms": clock[0] + 1000}))
            wb.locked_candidates.stop(ep_id, now_ms=clock[0] + 1000, stop_reason="live_episode_settled")
        elif idx % 3 == 1:
            wb.locked_candidates.record_gap(ep_id, now_ms=max(expiry + 1000, clock[0] + 1000), reason="expired", expired=True)
        else:
            wb.locked_candidates.stop(ep_id, now_ms=clock[0] + 1000, stop_reason="user_stopped")
        wb.compact_locked(clock[0] + DAY // 3)
        cur = wb.locked_candidates.list()
        peak_hot = max(peak_hot, sum(1 for r in cur if not isinstance(r.get("cold_archived_at_ms"), int)))
        peak_total = max(peak_total, len(cur))

    assert peak_hot <= 64
    assert peak_total > 64  # proves 60d retention kept >64 historical episodes without hitting 64-cap
    # Early hands dropped from 60d native store still have verified trajectory readable via terminal_trajectory() without terminal.json
    meta_early, traj_early_bytes = tracking.terminal_trajectory(sample_hands[0])
    traj_early = json.loads(traj_early_bytes)
    assert meta_early["complete_native_series"] is True and traj_early["actual_execution"] is None
    assert not (sample_hands[0] / "tracking" / "terminal.json").exists()


def test_f6_partial_archive_recovery_and_exit_reason_matrix(tmp_path: Path) -> None:
    """Partial crash recovery recovers missing event/manifest/live_settlement, skips conflicts, and accurately classifies 0-RX latched exits."""
    # Case A: live_settlement.json exists, LIVE_EXECUTION_ARCHIVED event & manifest missing -> recovered cleanly
    wb1, d1, hand1, clock1, _ = t_trk.sample(tmp_path / "case_a", "Accept / Call")
    with t_trk.serving(wb1) as base1:
        rec1 = tracking.link(d1, hand1, t_trk.post(base1, wb1), t_trk.RULE)
    ep1 = hand1.parent.parent / "episodes" / rec1["origin"]["dossier_episode_id"]
    ledger1 = _make_settled_ledger(hand1, ep1, exec_ep_id="ep_case_a", now_ms=clock1[0])
    lp1 = tmp_path / "ledger_a.json"
    lp1.write_text(json.dumps(ledger1), encoding="utf-8")
    live_f1 = hand1 / "tracking" / "live_settlement.json"
    dossier.write(live_f1, dossier.encode({
        "schema": "live_execution_archive@1", "exec_episode_id": "ep_case_a",
        "dossier_id": hand1.parent.parent.name, "hand_id": hand1.name,
        "p5_episode_id": ep1.name, "mode": "LIVE", "actual_exit_reason": "NATURAL_EXPIRY_SETTLED",
        "terminal_outcome": "EXPIRY_SETTLED", "realized_pnl_btc": "0.0012",
    }))
    live_f1_bytes = live_f1.read_bytes()
    rows_a = tracking.archive_settled_live_executions(d1, lp1)
    assert len(rows_a) == 1
    assert (ep1 / "events" / "live_archive_ep_case_a.json").is_file()
    assert live_f1.read_bytes() == live_f1_bytes
    exp_ms1 = dossier.read(hand1 / "expected.json")["expiry_ms"]
    assert hand1.name in (dossier.read(d1.path(exp_ms1) / "manifest.json").get("live_archived_hands") or [])
    assert tracking.archive_settled_live_executions(d1, lp1) == []

    # Case B: LIVE_EXECUTION_ARCHIVED event exists, live_settlement.json missing -> recovered cleanly
    wb2, d2, hand2, clock2, _ = t_trk.sample(tmp_path / "case_b", "Accept / Call")
    with t_trk.serving(wb2) as base2:
        rec2 = tracking.link(d2, hand2, t_trk.post(base2, wb2), t_trk.RULE)
    ep2 = hand2.parent.parent / "episodes" / rec2["origin"]["dossier_episode_id"]
    ledger2 = _make_settled_ledger(hand2, ep2, exec_ep_id="ep_case_b", now_ms=clock2[0])
    lp2 = tmp_path / "ledger_b.json"
    lp2.write_text(json.dumps(ledger2), encoding="utf-8")
    with tracking._short_writer(d2):
        d2.event(ep2, "live_archive_ep_case_b", "LIVE_EXECUTION_ARCHIVED", {"exec_episode_id": "ep_case_b"}, observed=clock2[0] - 1000, available=clock2[0])
    rows_b = tracking.archive_settled_live_executions(d2, lp2)
    assert len(rows_b) == 1
    assert (hand2 / "tracking" / "live_settlement.json").is_file()
    assert tracking.archive_settled_live_executions(d2, lp2) == []

    # Case C: conflicting exec_episode_id on disk -> skipped without overwrite
    wb3, d3, hand3, clock3, _ = t_trk.sample(tmp_path / "case_c", "Accept / Call")
    with t_trk.serving(wb3) as base3:
        rec3 = tracking.link(d3, hand3, t_trk.post(base3, wb3), t_trk.RULE)
    ep3 = hand3.parent.parent / "episodes" / rec3["origin"]["dossier_episode_id"]
    lp3 = tmp_path / "ledger_c.json"
    lp3.write_text(json.dumps(_make_settled_ledger(hand3, ep3, exec_ep_id="ep_new", now_ms=clock3[0])), encoding="utf-8")
    conflict_file = hand3 / "tracking" / "live_settlement.json"
    dossier.write(conflict_file, dossier.encode({
        "schema": "live_execution_archive@1", "exec_episode_id": "ep_other_existing",
        "dossier_id": hand3.parent.parent.name, "hand_id": hand3.name, "p5_episode_id": ep3.name, "mode": "LIVE",
    }))
    conflict_before = conflict_file.read_bytes()
    assert tracking.archive_settled_live_executions(d3, lp3) == []
    assert conflict_file.read_bytes() == conflict_before

    # Exit reason attribution matrix
    def _ep(**kw) -> contracts.EpisodeState:
        base = dict(
            episode_id="ep_m", env="prod", subaccount_id="1", dossier_id="d1", hand_id="h1", p5_episode_id="p1",
            side="put", short_instrument="S", long_instrument="L", short_strike_usd=Decimal("60000"),
            long_strike_usd=Decimal("58000"), expiry_ms=1_800_000_000_000, contract_hash="ch",
            phase=contracts.LifecyclePhase.CASHFLOW_SETTLED, created_at_ms=1_799_900_000_000, cashflow_settled=True,
        )
        base.update(kw)
        return contracts.EpisodeState(**base)

    base_entry = {"ep_filled_btc": "0.1", "es_filled_btc": "0.1"}
    # AI_REVOKE w/ 0 RX + EXPIRY_SETTLED -> NATURAL_EXPIRY_SETTLED
    assert coord_mod.derive_actual_exit_reason(_ep(exit_latched=True, exit_latch_reason="AI_REVOKE", terminal_outcome="EXPIRY_SETTLED"), {"entry": base_entry, "trades": [{"purpose": "EP", "qty_btc": "0.1"}]}) == "NATURAL_EXPIRY_SETTLED"
    # AI_REVOKE w/ qty_btc=="0" RX trade + TP -> TP_FILLED_EARLY_EXIT
    assert coord_mod.derive_actual_exit_reason(_ep(exit_latched=True, exit_latch_reason="AI_REVOKE", terminal_outcome="EARLY_FLAT_SETTLED"), {"entry": base_entry, "trades": [{"purpose": "RX", "qty_btc": "0"}, {"purpose": "TP", "qty_btc": "0.1"}]}) == "TP_FILLED_EARLY_EXIT"
    # AI_REVOKE w/ real RX > 0 -> AI_REVOKE_EXIT
    assert coord_mod.derive_actual_exit_reason(_ep(exit_latched=True, exit_latch_reason="AI_REVOKE", terminal_outcome="EARLY_FLAT_SETTLED"), {"entry": base_entry, "trades": [{"purpose": "RX", "qty_btc": "0.1"}]}) == "AI_REVOKE_EXIT"
    # LONG_ONLY_ABORT takes priority over AI_REVOKE latch
    assert coord_mod.derive_actual_exit_reason(_ep(exit_latched=True, exit_latch_reason="AI_REVOKE", entry_closure_reason="LONG_ONLY_ABORT_NO_ES"), {"entry": {"ep_filled_btc": "0.1", "es_filled_btc": "0"}, "trades": [{"purpose": "EP", "qty_btc": "0.1"}]}) == "LONG_ONLY_ABORT_EXIT"
    # M1_MECHANICAL w/ 0 RX -> TP_FILLED_AND_EXPIRY_SETTLED; w/ RX > 0 -> M1_MECHANICAL_EXIT
    assert coord_mod.derive_actual_exit_reason(_ep(exit_latched=True, exit_latch_reason="M1_MECHANICAL", terminal_outcome="EXPIRY_SETTLED"), {"entry": base_entry, "trades": [{"purpose": "TP", "qty_btc": "0.1"}]}) == "TP_FILLED_AND_EXPIRY_SETTLED"
    assert coord_mod.derive_actual_exit_reason(_ep(exit_latched=True, exit_latch_reason="M1_MECHANICAL", terminal_outcome="EARLY_FLAT_SETTLED"), {"entry": base_entry, "trades": [{"purpose": "RX", "qty_btc": "0.1"}]}) == "M1_MECHANICAL_EXIT"
    # OPERATOR_EXIT_ALL w/ 0 RX/LX -> NATURAL_EXPIRY_SETTLED; w/ LX > 0 -> OPERATOR_EXIT_ALL
    assert coord_mod.derive_actual_exit_reason(_ep(operator_exit_all=True, exit_latched=True, exit_latch_reason="OPERATOR_EXIT_ALL", terminal_outcome="EXPIRY_SETTLED"), {"entry": base_entry, "trades": []}) == "NATURAL_EXPIRY_SETTLED"
    assert coord_mod.derive_actual_exit_reason(_ep(operator_exit_all=True, exit_latched=True, exit_latch_reason="OPERATOR_EXIT_ALL", terminal_outcome="EARLY_FLAT_SETTLED"), {"entry": base_entry, "trades": [{"purpose": "LX", "qty_btc": "0.1"}]}) == "OPERATOR_EXIT_ALL"


def test_f7_persisted_per_hand_rejects_workbench_unfilled_no_smear_and_audit_separation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Per-hand rejects persist in SQLite across restart, transition TRANSIENT->TERMINAL without cross-hand smear, and audit_record separates live archive from counterfactual outcome."""
    t_now = 1_795_450_340_000
    exp_ms = t_now + 24 * 60 * M
    venue = p2_int._setup_venue(t0=t_now, expiry_ms=exp_ms)
    # Give enough balance for normal min-cash or tighten min_cash below test balance so hand1 rejects
    st, _, coord, dos_root = p2_int._new_coord(tmp_path / "coord_f7", venue)
    db_path = st.db_path
    status_path = coord.status_path
    try:
        # Force effective budget / min-cash failure cleanly on hand1
        coord.handle_capital_policy(
            {"entry_armed": True, "budget_cap_btc": "0.0010", "max_qty_btc": "0.1", "operator": "op"},
            now_ms=t_now,
            run_tick_after=False,
        )
        p2_int._build_p5_dossier(
            dos_root, dossier_id="Deribit_BTC_20261124T080000Z", hand_id="hand_a" + "0" * 19,
            ep_id="ep_f7_1", expiry_ms=exp_ms, decided_at_ms=t_now - 10_000,
        )
        res1 = coord.run_tick(now_ms=t_now)
        hid1 = "hand_a" + "0" * 19
        rej1 = res1["hand_admission_rejects"][hid1]
        assert rej1["kind"] == "TRANSIENT"
        assert rej1["last_transient_reason"] == rej1["reason"]

        # Advance past 180s window while budget recovers -> transitions TRANSIENT -> TERMINAL preserving last_transient_reason
        coord.handle_capital_policy(
            {"entry_armed": True, "budget_cap_btc": "0.5000", "max_qty_btc": "0.1", "operator": "op"},
            now_ms=t_now + 1000,
            run_tick_after=False,
        )
        t_late = t_now + 200_000
        venue.set_server_time(t_late)
        res2 = coord.run_tick(now_ms=t_late)
        rej1_term = res2["hand_admission_rejects"][hid1]
        assert rej1_term["reason"] == "DECISION_TIMESTAMP_OUT_OF_WINDOW"
        assert rej1_term["kind"] == "TERMINAL"
        assert rej1_term["last_transient_reason"] == rej1["reason"]

        # Add a fresh 2nd hand rejected under tight budget -> hand1 stays preserved, separate per-hand entry for hand2
        coord.handle_capital_policy(
            {"entry_armed": True, "budget_cap_btc": "0.0010", "max_qty_btc": "0.1", "operator": "op"},
            now_ms=t_late,
            run_tick_after=False,
        )
        hid2 = "hand_b" + "0" * 19
        p2_int._build_p5_dossier(
            dos_root, dossier_id="Deribit_BTC_20261125T080000Z", hand_id=hid2,
            ep_id="ep_f7_2", expiry_ms=exp_ms, decided_at_ms=t_late - 5_000,
        )
        res3 = coord.run_tick(now_ms=t_late + 1_000)
        assert res3["capital_policy"]["last_reject_reason"] is not None
        assert res3["hand_admission_rejects"][hid1]["reason"] == "DECISION_TIMESTAMP_OUT_OF_WINDOW"
        assert res3["hand_admission_rejects"][hid2]["reason"] == res3["capital_policy"]["last_reject_reason"]
        assert res3["hand_admission_rejects"][hid2]["kind"] == "TRANSIENT"
    finally:
        st.close()

    # Restart coordinator on same SQLite DB -> hand_admission_rejects reloaded from SQLite meta
    st_re = store_mod.ExecutionStore(db_path)
    try:
        persisted = st_re.get_hand_admission_rejects()
        assert hid1 in persisted and hid2 in persisted
        coord_re = coord_mod.ExecutionCoordinator(
            store=st_re, adapter=coord.adapter, status_path=status_path, dossier_root=dos_root,
            mode=coord.mode, env_tag=coord.env_tag, subaccount_id=coord.subaccount_id,
            allow_main_account=coord.allow_main_account,
        )
        coord_re.startup_init(now_ms=t_late + 1_500)
        assert coord_re._hand_rejects[hid1]["last_transient_reason"] == rej1["reason"]
        # Restoring budget admits hid2 and clears hid2's reject while keeping hid1's terminal reject
        coord_re.handle_capital_policy(
            {"entry_armed": True, "budget_cap_btc": "0.5000", "max_qty_btc": "0.1", "operator": "op"},
            now_ms=t_late + 2_000,
            run_tick_after=False,
        )
        res_admit = coord_re.run_tick(now_ms=t_late + 3_000)
        assert st_re.get_active_episode() is not None and st_re.get_active_episode().hand_id == hid2
        assert hid2 not in res_admit["hand_admission_rejects"]
        assert res_admit["hand_admission_rejects"][hid1]["reason"] == "DECISION_TIMESTAMP_OUT_OF_WINDOW"
        assert hid2 not in st_re.get_hand_admission_rejects()
    finally:
        st_re.close()

    # Workbench _locked_unfilled_hands: no smear of global last_reject_reason onto unrelated/historical hands
    wb, _, wb_clk, _ = t_lock.setup(tmp_path / "wb_f7")
    pts_by_hand = [
        (hid1, wb._lockable_points[wb._current_view["candidates"][0]["snapshot"]["snapshot_id"]]),
        ("hand_c" + "0" * 19, wb._lockable_points[wb._current_view["candidates"][1]["snapshot"]["snapshot_id"]]),
    ]
    hid_known = hid1
    hid_hist = "hand_c" + "0" * 19
    for hid_i, pt_i in pts_by_hand:
        wb.locked_candidates.lock(
            pt_i,
            request_key=f"rk_{hid_i}",
            now_ms=wb_clk[0],
            shadow_origin={
                "dossier_id": "Deribit_BTC_20261125T080000Z",
                "hand_id": hid_i,
                "dossier_episode_id": f"ep_{hid_i}",
                "request_key": f"rk_{hid_i}",
                "decided_at_ms": wb_clk[0] - 500_000,
                "decision_index_usd": 100_000.0,
            },
        )
    # Write status with global last_reject_reason="SOME_UNRELATED_HAND_ERR" and per-hand reject ONLY for hid_known
    wb.config.exec_status_path = status_path
    status_path.write_text(json.dumps({
        "generated_at_ms": wb_clk[0],
        "mode": "LIVE",
        "writes_enabled": True,
        "slot_occupancy": {"occupied": False},
        "capital_policy": {"entry_armed": True, "entry_paused": False, "last_reject_reason": "SOME_UNRELATED_HAND_ERR"},
        "hand_admission_rejects": {hid_known: persisted[hid1]},
        "active_episode": None,
        "history_episodes": [],
    }), encoding="utf-8")
    wb_clk[0] += 1_000
    unfilled = {row["hand_id"]: row for row in wb.execution_live_status()["locked_unfilled_hands"]}
    assert unfilled[hid_known]["stage_label"] == "执行准入未放行"
    assert "DECISION_TIMESTAMP_OUT_OF_WINDOW" in unfilled[hid_known]["reason_text"]
    assert unfilled[hid_known]["admission_reject"]["last_transient_reason"] == rej1["reason"]
    assert unfilled[hid_hist]["stage_label"] == "已过 180 秒接单窗（未记录逐手拒因）"
    assert "SOME_UNRELATED_HAND_ERR" not in unfilled[hid_hist]["reason_text"]
    assert "admission_reject" not in unfilled[hid_hist]

    # audit_record separation: ARCHIVED live_execution_archive stays separate from counterfactual outcome
    wb_au, d_au, hand_au, clk_au, exp_au = t_trk.sample(tmp_path / "au_sep", "Accept / Call")
    with t_trk.serving(wb_au) as base_au:
        rec_au = tracking.link(d_au, hand_au, t_trk.post(base_au, wb_au), t_trk.RULE)
    ep_au = hand_au.parent.parent / "episodes" / rec_au["origin"]["dossier_episode_id"]
    lp_au = tmp_path / "ledger_au.json"
    lp_au.write_text(json.dumps(_make_settled_ledger(hand_au, ep_au, exec_ep_id="exec_au_1", now_ms=clk_au[0])), encoding="utf-8")
    tracking.archive_settled_live_executions(d_au, lp_au)
    day_iso = datetime.fromtimestamp(exp_au / 1000, tz=timezone.utc).date().isoformat()
    clk_au[0] = exp_au + 5 * M
    monkeypatch.setattr(dossier, "public", lambda method, **params: {"data": [{"date": day_iso, "delivery_price": 100_100.0}]})
    monkeypatch.setattr(dossier.archive.Deribit, "index_path", lambda _: [[exp_au, 100_100.0]])
    d_au.official(exp_au)
    rec_view = tracking.audit_record(hand_au, clk_au[0], {}, detail=True)
    assert rec_view["tracking_state"] == "ARCHIVED"
    assert rec_view["stage"] == "ARCHIVED"
    assert rec_view["live_execution_archive"]["exec_episode_id"] == "exec_au_1"
    assert rec_view["live_execution_archive"]["realized_pnl_btc"] == "0.0012"
    assert rec_view["outcome"]["classification"] == "OFFICIAL" and rec_view["outcome"]["delivery"] == 100_100.0

"""Targeted V2.0.1 regression tests: Deribit 429 pacing, Workbench perf caches, V1/V2 UI era rules, and deploy metadata."""
from __future__ import annotations

from decimal import Decimal
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import astra_chain_audit_v1 as chain_audit
import astra_deribit_cooldown_v1 as deribit_cooldown
import astra_exec_contracts_v1 as exec_contracts
import astra_exec_policy_v1 as exec_policy
import astra_player_tracking_v13 as player_tracking
import astra_release_identity_v1 as release_identity
import astra_research_archive_v1 as research_archive
import astra_underwriting_fact_context_v20 as fact_context
import astra_underwriting_public_quote_v20 as public_quote
import astra_underwriting_store_v20 as uw_store
import astra_workbench_v20 as workbench_v20


def test_deribit_reserve_slot_spaces_calls_and_fails_open(tmp_path):
    cd_file = tmp_path / "deribit_cooldown.json"
    waits: list[float] = []
    assert deribit_cooldown.reserve_slot(cd_file, min_interval_s=1.0, now_ms=10_000, sleep=waits.append) == 0.0
    w = deribit_cooldown.reserve_slot(cd_file, min_interval_s=1.0, now_ms=10_200, sleep=waits.append)
    assert abs(w - 0.8) < 1e-6 and len(waits) == 1
    assert deribit_cooldown.reserve_slot(None, min_interval_s=1.0, now_ms=10_200, sleep=waits.append) == 0.0


def test_research_archive_deribit_paces_all_public_calls_and_stops_on_429(tmp_path, monkeypatch):
    cd_file = tmp_path / "deribit_cooldown.json"
    monkeypatch.setenv(deribit_cooldown.ENV_KEY, str(cd_file))
    calls: list[str] = []

    def fake_transport(path, params):
        calls.append(path)
        if path == "public/get_book_summary_by_currency":
            raise ValueError("DERIBIT_HTTP_429 on public/get_book_summary_by_currency")
        return {"trades": [], "has_more": False}

    client = research_archive.Deribit(transport=fake_transport, min_book_interval_s=0.0)
    assert client.last_trades(1000, 2000, 10) == {"trades": [], "has_more": False}
    try:
        client.book_summary()
        assert False, "expected 429 error"
    except ValueError as exc:
        assert "429" in str(exc)
    assert deribit_cooldown.remaining_ms(cd_file) > 0
    # Second call during cooldown must not hit transport.
    try:
        client.index_path()
        assert False, "expected cooldown rejection"
    except ValueError as exc:
        assert "cooldown active" in str(exc)
    assert calls == ["public/get_last_trades_by_currency_and_time", "public/get_book_summary_by_currency"]


def test_public_quote_does_not_retry_immediately_on_429():
    seen = []

    def fetch(path, params):
        seen.append(params["instrument_name"])
        raise ValueError("DERIBIT_HTTP_429 rate limited")

    try:
        public_quote._read_book_pair(fetch, lambda: 1000, (("short", "A"), ("long", "B")), False)
        assert False, "expected 429"
    except ValueError as exc:
        assert "429" in str(exc)
    assert seen == ["A"]


def test_research_archive_timers_offset_off_zero_minute():
    for rel in (
        "deploy/research_archive/astra-research-archive.timer",
        "deploy/xxproject_server/systemd_units_unified/astra-research-archive.timer",
    ):
        txt = (ROOT / rel).read_text(encoding="utf-8")
        assert "OnCalendar=*-*-* 00..15,17..23:03/10:00 UTC" in txt
        assert "OnCalendar=*-*-* 16:33,43,53:00 UTC" in txt
        assert "OnCalendar=UTC " not in txt
        assert "OnCalendar=*:03/10" not in txt


def test_fact_context_latest_from_jsonl_stat_cache_and_replay_safety(tmp_path):
    p = tmp_path / "snapshots.jsonl"
    row1 = {"schema_name": "EvaluationSnapshot", "decision": {"ts_ms": 1_000_000, "verdict": "Observe"},
            "identity": {"strategy_version": "2.0.7"}}
    row2 = {"schema_name": "EvaluationSnapshot", "decision": {"ts_ms": 2_000_000, "verdict": "Observe"},
            "identity": {"strategy_version": "2.0.7"}}
    p.write_text(json.dumps(row1) + "\n" + json.dumps(row2) + "\n", encoding="utf-8")
    r_latest = fact_context.latest_from_jsonl(p, 2_001_000)
    r_cached = fact_context.latest_from_jsonl(p, 2_002_000)
    assert r_latest["snapshot_ts_ms"] == 2_000_000
    assert r_cached["snapshot_ts_ms"] == 2_000_000
    assert r_cached["source_hash"] == r_latest["source_hash"]
    # Historical valuation_ts_ms < max_seen_ts must still select row1 accurately.
    r_hist = fact_context.latest_from_jsonl(p, 1_500_000)
    assert r_hist["snapshot_ts_ms"] == 1_000_000


def test_chain_audit_index_caches_unchanged_files(tmp_path, monkeypatch):
    log = chain_audit.ChainAuditLog(tmp_path / "ca", interval_ms=60_000)
    log.event("test_evt", 1_796_200_000_000, {"ok": True})
    verify_calls = 0
    orig_verify = chain_audit.verify_rows

    def counting_verify(rows):
        nonlocal verify_calls
        verify_calls += 1
        return orig_verify(rows)

    monkeypatch.setattr(chain_audit, "verify_rows", counting_verify)
    idx1 = log.index()
    idx2 = log.index()
    assert idx1["files"][0]["chain_ok"] is True
    assert idx2["files"][0]["records"] == idx1["files"][0]["records"]
    assert verify_calls == 1
    log.event("test_evt_2", 1_796_200_060_000, {"ok": True})
    idx3 = log.index()
    assert idx3["files"][0]["records"] == idx1["files"][0]["records"] + 1
    assert verify_calls == 2


def test_underwriting_ledger_review_index_keeps_only_reviewed_snapshots(tmp_path):
    ledger_path = tmp_path / "underwriting.jsonl"
    rows = [
        {"schema": uw_store.EVENT_SCHEMA, "event_type": uw_store.SNAPSHOT_EVENT, "event_id": "e1",
         "recorded_ts_ms": 1000, "snapshot": {"snapshot_id": "snap_unreviewed", "candidate_id": "c1", "big": "x" * 2048}},
        {"schema": uw_store.EVENT_SCHEMA, "event_type": uw_store.SNAPSHOT_EVENT, "event_id": "e2",
         "recorded_ts_ms": 2000, "snapshot": {"snapshot_id": "snap_reviewed", "candidate_id": "c2", "contract": {"side": "put"}}},
        {"schema": uw_store.EVENT_SCHEMA, "event_type": uw_store.REVIEW_EVENT, "event_id": "e3",
         "recorded_ts_ms": 3000, "snapshot_id": "snap_reviewed", "review_hash": "abc", "review": {"verdict": "ok"}},
    ]
    ledger_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    ledger = uw_store.UnderwritingLedger(ledger_path)
    idx = ledger.review_index()
    assert list(idx.keys()) == ["snap_reviewed"]
    assert idx["snap_reviewed"]["snapshot"]["contract"] == {"side": "put"}
    assert idx["snap_reviewed"]["review"]["review"] == {"verdict": "ok"}


def test_pick_current_scheduled_excludes_expired_hands():
    cards = [
        {"dossier_id": "Deribit_BTC_20261201T080000Z", "hand_id": "hand_old", "sample": "SCHEDULED",
         "scheduled_at_ms": 1796054400000, "expiry_ms": 1796112000000},
    ]
    assert player_tracking._pick_current_scheduled(cards, 1796112000001) is None
    assert player_tracking._pick_current_scheduled(cards, 1796060000000)["hand_id"] == "hand_old"


def test_workbench_episode_era_classification():
    assert workbench_v20.AstraWorkbench._episode_era(
        {"status": "stopped", "created_at_ms": 1795968484721, "live_execution": {"cashflow_settled": True}}
    ) == "v1"
    assert workbench_v20.AstraWorkbench._episode_era(
        {"status": "stopped", "created_at_ms": 1795968484721, "live_execution": {"cashflow_settled": False}}
    ) == "v2"
    assert workbench_v20.AstraWorkbench._episode_era(
        {"status": "stopped", "created_at_ms": 1796227300000, "ai_shadow": {"plan_id": "daily_r16@5"}}
    ) == "v2"


def test_runtime_release_info_uses_true_deploy_time_only(tmp_path):
    app_root = tmp_path / "opt_xxproject"
    rel_dir = app_root / "releases" / "xxproject-server-abc123456789-deadbeef"
    rel_dir.mkdir(parents=True)
    (rel_dir / "RELEASE_MANIFEST.json").write_text(json.dumps({
        "release_id": "xxproject-server-abc123456789-deadbeef",
        "release_tag": "v2.0.1-abc12345",
        "source_commit": "abc1234567890fedcba9876543210",
    }), encoding="utf-8")
    # Without pointers or deployments.jsonl -> deployed_at_ms MUST stay None (never faked).
    info0 = release_identity.runtime_release_info(rel_dir)
    assert info0["version"] == "V2.0.1"
    assert info0["short_sha"] == "abc1234"
    assert info0["deployed_at_ms"] is None

    # Fallback to deployments.jsonl when pointers lacks deployed_at_ms.
    (app_root / "deployments.jsonl").write_text(json.dumps({
        "action": "install", "ok": True, "at_ms": 1796223382429,
        "release_id": "xxproject-server-abc123456789-deadbeef",
    }) + "\n", encoding="utf-8")
    info1 = release_identity.runtime_release_info(rel_dir)
    assert info1["deployed_at_ms"] == 1796223382429

    # release_pointers.json takes precedence when matching current release_id.
    (app_root / "release_pointers.json").write_text(json.dumps({
        "current": "xxproject-server-abc123456789-deadbeef",
        "previous": None,
        "deployed_at_ms": 1796299999000,
        "action": "install",
    }), encoding="utf-8")
    info2 = release_identity.runtime_release_info(rel_dir)
    assert info2["deployed_at_ms"] == 1796299999000
    assert info2["deploy_action"] == "install"


def test_deribit_reserve_slot_foreground_never_queues_behind_background(tmp_path):
    cd_file = tmp_path / "deribit_cooldown.json"
    bg_waits: list[float] = []
    fg_waits: list[float] = []
    # Simulate 10 queued background calls (e.g. signal_producer 32-ticker + research_archive)
    # pushing bg_next_ms 10+ seconds into the future.
    for _ in range(10):
        deribit_cooldown.reserve_slot(
            cd_file, min_interval_s=1.05, priority="background", now_ms=50_000, sleep=bg_waits.append
        )
    # Formal foreground two-leg quote (min_interval_s=0.0) must NOT wait behind background queue!
    w_quote1 = deribit_cooldown.reserve_slot(
        cd_file, min_interval_s=0.0, priority="foreground", yield_bg_ms=2_500, now_ms=50_100, sleep=fg_waits.append
    )
    w_quote2 = deribit_cooldown.reserve_slot(
        cd_file, min_interval_s=0.0, priority="foreground", yield_bg_ms=2_500, now_ms=50_150, sleep=fg_waits.append
    )
    assert w_quote1 == 0.0 and w_quote2 == 0.0 and fg_waits == []
    # Once the 2-token A1 permanent foreground reserve is exhausted in front of 10 queued BG slots,
    # a 3rd A1 foreground call strictly respects bucket capacity instead of overdrawing!
    w_overdraft = deribit_cooldown.reserve_slot(
        cd_file, min_interval_s=0.08, priority="foreground", yield_bg_ms=2_000, now_ms=50_200, sleep=fg_waits.append
    )
    assert w_overdraft > 0.0
    # When A1 tokens are available, foreground calls only enforce 0.08s spacing (never BG queue).
    cd_file_fg = tmp_path / "deribit_cooldown_fg.json"
    w_inst1 = deribit_cooldown.reserve_slot(
        cd_file_fg, min_interval_s=0.08, priority="foreground", yield_bg_ms=2_000, now_ms=50_200, sleep=fg_waits.append
    )
    w_inst2 = deribit_cooldown.reserve_slot(
        cd_file_fg, min_interval_s=0.08, priority="foreground", yield_bg_ms=2_000, now_ms=50_210, sleep=fg_waits.append
    )
    assert w_inst1 == 0.0
    assert abs(w_inst2 - 0.07) < 1e-6
    # A fresh background caller arriving after foreground yields at least yield_bg_ms.
    cd_file2 = tmp_path / "deribit_cooldown_2.json"
    assert deribit_cooldown.reserve_slot(
        cd_file2, min_interval_s=0.0, priority="foreground", yield_bg_ms=2_500, now_ms=80_000, sleep=fg_waits.append
    ) == 0.0
    bg_after_fg = deribit_cooldown.reserve_slot(
        cd_file2, min_interval_s=1.05, priority="background", now_ms=80_100, sleep=bg_waits.append
    )
    assert abs(bg_after_fg - 2.4) < 1e-6


def test_current_scheduled_uses_active_tracker_ids_no_false_unavailable(tmp_path):
    root = tmp_path / "shadow_dossiers"
    dossier_id = "Deribit_BTC_20261203T080000Z"
    hand_id = "hand_0690a8f36dd72ad8eeb500c9"
    ep_id = "lce_a4bdd2ed7360457d512d25fc"
    hand_dir = root / "dossiers" / dossier_id / "hands" / hand_id
    (hand_dir / "tracking").mkdir(parents=True)
    (hand_dir / "expected.json").write_text(json.dumps({
        "schema": "player_expected@1",
        "dossier_id": dossier_id,
        "hand_id": hand_id,
        "sample": "SCHEDULED",
        "scheduled_at_ms": 1796227200000,
        "expiry_ms": 1796284800000,
        "plan": {"plan_id": "daily_r16@5"},
        "recorded_at_ms": 1796227200000,
    }), encoding="utf-8")
    (hand_dir / "decision.json").write_text(json.dumps({
        "schema": "player_decision@1",
        "dossier_id": dossier_id,
        "hand_id": hand_id,
        "decided_at_ms": 1796227550542,
        "recorded_at_ms": 1796227550631,
        "model": "deepseek-v4-pro",
        "judgment": {"action": "Accept", "side": "put"},
    }), encoding="utf-8")
    (hand_dir / "tracking" / "link.json").write_text(json.dumps({
        "schema": "player_link@1",
        "dossier_id": dossier_id,
        "hand_id": hand_id,
        "t0": {"tracker_episode_id": ep_id},
        "lock_mode": "IMMEDIATE_LOCK",
        "delayed_lock": False,
        "recorded_at_ms": 1796227558054,
    }), encoding="utf-8")
    (hand_dir / "tracking" / "admission_reject.json").write_text(json.dumps({
        "schema": "hand_admission_reject_archive@1",
        "dossier_id": dossier_id,
        "hand_id": hand_id,
        "kind": "TERMINAL",
        "reason": "DECISION_TIMESTAMP_OUT_OF_WINDOW",
        "last_transient_reason": "RISK_DEMAND_EXCEEDS_EFFECTIVE_BUDGET",
        "first_rejected_at_ms": 1796227559598,
        "updated_at_ms": 1796227760705,
        "archived_at_ms": 1796227800774,
        "archived_basis": "COORDINATOR_TERMINAL_REJECT",
        "final_unentered": True,
    }), encoding="utf-8")

    now_active = 1796236800000  # 2026-12-02T18:40:00Z (< expiry 2026-12-03T08:00:00Z)
    card_with_ids = player_tracking.current_scheduled(root, now_active, active_ids={ep_id: "active"})
    assert card_with_ids is not None
    assert card_with_ids["tracking_state"] == "TRACKING"
    assert card_with_ids["tracker_episode_id"] == ep_id
    assert card_with_ids["tracker_status"] == "active"
    assert card_with_ids["admission_reject"]["last_transient_reason"] == "RISK_DEMAND_EXCEEDS_EFFECTIVE_BUDGET"


def test_dec03_real_incident_replay_proves_timely_handoff_and_v202_admission_policy():
    """Replay the real 2026-12-03 formal Put hand under V2.0.2 simplified capital admission.

    Proves:
    1. Decision (16:05:50.542Z) -> Link (16:05:58.054Z) -> Coordinator evaluation (16:05:59.598Z)
       arrives in +9.06s (170.94s inside 180s TTL).
    2. Under V2.0.2, independent budget_cap_btc / effective_budget_btc (even 0 BTC or depleted by
       historical realized losses) no longer rejects valid trades, and PM initial margin uses the
       defined-risk -15% Put spread scenario + protection outlay (~0.00403 BTC) instead of the
       retired -30% x 1.25 formula (~0.00609 BTC). Thus Dec 3's exact real account (0.00604875 BTC
       available funds) is ADMITTED cleanly while nonlinear -30% stress_loss (0.00479543 BTC) is
       preserved for risk observation & research.
    3. Real account underfunding, liquidation buffer breach, disarmed switch, and expired TTL
       all continue to block admission strictly.
    """
    cfg = exec_contracts.ExecConfig()
    decided_at = 1796227550542
    linked_at = 1796227558054
    t_eval = 1796227559598  # +9.056s after decision (exact xx-eu first_rejected_at_ms)
    expiry_ms = 1796284800000

    p5c = exec_contracts.P5DecisionContract(
        dossier_id="Deribit_BTC_20261203T080000Z",
        hand_id="hand_0690a8f36dd72ad8eeb500c9",
        episode_id="lce_a4bdd2ed7360457d512d25fc",
        decision_id="auto_c07b18ae35a14fb6ab4c11ee",
        decision="Accept",
        side="put",
        short_instrument="BTC-3DEC26-59000-P",
        long_instrument="BTC-3DEC26-57000-P",
        short_strike_usd=Decimal("59000"),
        long_strike_usd=Decimal("57000"),
        expiry_ms=expiry_ms,
        decided_at_ms=decided_at,
        link_recorded_at_ms=linked_at,
        link_state="SHADOW_LOCK_CREATED",
        decision_sha256="f769d805938e74ca954130673e9eedf350edcb762bb3dc322e35d171bcde4b80",
        condition_sha256="e3e94cedd7c2f0cc2c98bee0cf3685aa233ca71ac5a0b7f2dce1aae7e8f0ac0d",
        input_sha256="0" * 64,
        raw_sha256="0" * 64,
    )
    # Even with budget_cap_btc=0 and effective_budget_btc=0 (simulating depleted legacy cap / losses),
    # check_new_exposure_permission("ADMIT") passes when entry_armed=True.
    auth_zero_cap = exec_contracts.CapitalAuthorization(
        entry_armed=True,
        budget_cap_btc=Decimal("0"),
        max_qty_btc=Decimal("0.1"),
        grant_baseline_pnl_btc=Decimal("0"),
        auth_epoch=7,
    )
    perm = exec_policy.check_new_exposure_permission(
        purpose="ADMIT",
        p5_contract=p5c,
        episode=None,
        capital_auth=auth_zero_cap,
        effective_budget_btc=Decimal("0"),
        writes_permitted=True,
        dcod_confirmed=True,
        now_ms=t_eval,
        venue_now_ms=t_eval,
        config=cfg,
    )
    assert perm.allowed is True, f"expected timely V2.0.2 ADMIT permission at +9.06s, got {perm}"

    # Disarmed switch & expired TTL MUST still block strictly.
    perm_disarmed = exec_policy.check_new_exposure_permission(
        purpose="ADMIT", p5_contract=p5c, episode=None,
        capital_auth=exec_contracts.CapitalAuthorization(entry_armed=False, max_qty_btc=Decimal("0.1")),
        effective_budget_btc=Decimal("0"), writes_permitted=True, dcod_confirmed=True,
        now_ms=t_eval, venue_now_ms=t_eval, config=cfg,
    )
    assert perm_disarmed.allowed is False and perm_disarmed.reason == "OPERATOR_PAUSE_ENTRY"
    perm_ttl = exec_policy.check_new_exposure_permission(
        purpose="ADMIT", p5_contract=p5c, episode=None, capital_auth=auth_zero_cap,
        effective_budget_btc=Decimal("0"), writes_permitted=True, dcod_confirmed=True,
        now_ms=decided_at + 185_000, venue_now_ms=decided_at + 185_000, config=cfg,
    )
    assert perm_ttl.allowed is False and perm_ttl.reason == "DECISION_TIMESTAMP_OUT_OF_WINDOW"

    short_spec = exec_contracts.InstrumentSpec(
        instrument_name="BTC-3DEC26-59000-P", kind="option", settlement_period="day",
        strike_usd=Decimal("59000"), option_type="put", expiry_ms=expiry_ms,
        tick_size=Decimal("0.0001"), min_trade_amount=Decimal("0.1"),
    )
    long_spec = exec_contracts.InstrumentSpec(
        instrument_name="BTC-3DEC26-57000-P", kind="option", settlement_period="day",
        strike_usd=Decimal("57000"), option_type="put", expiry_ms=expiry_ms,
        tick_size=Decimal("0.0001"), min_trade_amount=Decimal("0.1"),
    )
    short_book = exec_contracts.BookQuote(
        instrument_name="BTC-3DEC26-59000-P", bid_price=Decimal("0.0039"), bid_amount=Decimal("5"),
        ask_price=Decimal("0.0041"), ask_amount=Decimal("5"), mark_price=Decimal("0.0040"),
        min_price=Decimal("0.0001"), max_price=Decimal("0.1"), timestamp_ms=t_eval, status=exec_contracts.BookStatus.OK,
    )
    long_book = exec_contracts.BookQuote(
        instrument_name="BTC-3DEC26-57000-P", bid_price=Decimal("0.0006"), bid_amount=Decimal("5"),
        ask_price=Decimal("0.0007"), ask_amount=Decimal("5"), mark_price=Decimal("0.00065"),
        min_price=Decimal("0.0001"), max_price=Decimal("0.1"), timestamp_ms=t_eval, status=exec_contracts.BookStatus.OK,
    )
    # Exact Dec 3 real account balance (0.00604875 BTC) on S:PM
    facts_dec03 = exec_contracts.ExchangeFacts(
        asof_ms=t_eval, server_time_ms=t_eval, spot_usd=Decimal("59580.58"),
        equity_btc=Decimal("0.00604875"), available_funds_btc=Decimal("0.00604875"),
        initial_margin_btc=exec_contracts.ZERO, maintenance_margin_btc=exec_contracts.ZERO,
        positions=(), open_orders=(), open_orders_complete=True, history_complete=True,
        recent_orders_by_label={}, recent_trades=(), tx_logs=(), tx_logs_complete=True,
        short_book=short_book, long_book=long_book, short_spec=short_spec, long_spec=long_spec,
        portfolio_margining_enabled=True, margin_model="segregated_pm",
    )
    temp_ep = exec_contracts.EpisodeState(
        episode_id="cand", env="prod", subaccount_id="main",
        dossier_id=p5c.dossier_id, hand_id=p5c.hand_id, p5_episode_id=p5c.episode_id,
        side=p5c.side, short_instrument=p5c.short_instrument, long_instrument=p5c.long_instrument,
        short_strike_usd=p5c.short_strike_usd, long_strike_usd=p5c.long_strike_usd,
        expiry_ms=expiry_ms, contract_hash="", phase=exec_contracts.LifecyclePhase.ENTRY,
        created_at_ms=t_eval, target_qty_btc=Decimal("0.1"),
    )
    unpaid_prot = exec_contracts.conservative_split_buy_outlay_btc(Decimal("0.0007"), Decimal("0.1"), long_spec)
    stress, m_req, _ = exec_contracts.compute_margin_and_cash_requirements(
        side="put", short_strike_usd=Decimal("59000"), long_strike_usd=Decimal("57000"),
        spot_usd=Decimal("59580.58"), qty_btc=Decimal("0.1"), unpaid_prot_cost_btc=unpaid_prot,
        short_mark_btc=Decimal("0.0040"), portfolio_margining_enabled=True,
        put_stress_spot_factor=cfg.put_stress_spot_factor, apply_fixed_candidate_min_cash=False,
    )
    # 1. Nonlinear -30% Put stress preserved for observation (0.00479543 BTC); PM m_req uses -15% (~0.00403 BTC).
    assert stress == Decimal("0.00479543")
    assert Decimal("0.00395") < m_req < Decimal("0.00410")
    # 2. Exact Dec 3 real account (0.00604875 BTC) + depleted effective_budget (0 BTC) -> ADMITTED cleanly!
    ok_dec03, reason_dec03 = exec_policy._entry_capital_and_margin_ok(
        episode=temp_ep, facts=facts_dec03, target_qty_btc=Decimal("0.1"),
        paid_ep_outlay_btc=exec_contracts.ZERO, paid_unmatched_ep_outlay_btc=exec_contracts.ZERO,
        unpaid_prot_cost_btc=unpaid_prot, effective_budget_btc=Decimal("0"),
        config=cfg, apply_fixed_candidate_min_cash=False,
    )
    assert ok_dec03 is True and reason_dec03 is None
    # EP max buy price must also NOT be choked by effective_budget_btc=0!
    ep_cap = exec_contracts.compute_ep_max_price(
        slice_qty=Decimal("0.1"), short_bid_sweep=Decimal("0.0039"),
        ep_qty=exec_contracts.ZERO, ep_gross=exec_contracts.ZERO, ep_fee=exec_contracts.ZERO,
        es_qty=exec_contracts.ZERO, es_gross=exec_contracts.ZERO, es_fee=exec_contracts.ZERO,
        min_net_credit_per_btc=cfg.min_net_credit_per_btc,
        max_zero_rec_ep_unit_btc=cfg.max_zero_rec_ep_unit_btc,
        effective_budget_btc=Decimal("0"), long_spec=long_spec, short_spec=short_spec,
    )
    assert ep_cap >= Decimal("0.0007")
    # 3. Genuine underfunding (available_funds_btc=0.0030 < m_req ~0.00403) MUST still reject!
    facts_underfunded = exec_contracts.ExchangeFacts(
        asof_ms=t_eval, server_time_ms=t_eval, spot_usd=Decimal("59580.58"),
        equity_btc=Decimal("0.0030"), available_funds_btc=Decimal("0.0030"),
        initial_margin_btc=exec_contracts.ZERO, maintenance_margin_btc=exec_contracts.ZERO,
        positions=(), open_orders=(), open_orders_complete=True, history_complete=True,
        recent_orders_by_label={}, recent_trades=(), tx_logs=(), tx_logs_complete=True,
        short_book=short_book, long_book=long_book, short_spec=short_spec, long_spec=long_spec,
        portfolio_margining_enabled=True, margin_model="segregated_pm",
    )
    ok_low, reason_low = exec_policy._entry_capital_and_margin_ok(
        episode=temp_ep, facts=facts_underfunded, target_qty_btc=Decimal("0.1"),
        paid_ep_outlay_btc=exec_contracts.ZERO, paid_unmatched_ep_outlay_btc=exec_contracts.ZERO,
        unpaid_prot_cost_btc=unpaid_prot, effective_budget_btc=Decimal("0"),
        config=cfg, apply_fixed_candidate_min_cash=False,
    )
    assert ok_low is False and reason_low == "AVAILABLE_FUNDS_BELOW_INITIAL_MARGIN_REQ"
    # 4. Liquidation risk (MM buffer < 2.5x) MUST still reject!
    facts_mm = exec_contracts.ExchangeFacts(
        asof_ms=t_eval, server_time_ms=t_eval, spot_usd=Decimal("59580.58"),
        equity_btc=Decimal("0.0060"), available_funds_btc=Decimal("0.0050"),
        initial_margin_btc=Decimal("0.0030"), maintenance_margin_btc=Decimal("0.0030"),
        positions=(), open_orders=(), open_orders_complete=True, history_complete=True,
        recent_orders_by_label={}, recent_trades=(), tx_logs=(), tx_logs_complete=True,
        short_book=short_book, long_book=long_book, short_spec=short_spec, long_spec=long_spec,
        portfolio_margining_enabled=True, margin_model="segregated_pm",
    )
    ok_mm, reason_mm = exec_policy._entry_capital_and_margin_ok(
        episode=temp_ep, facts=facts_mm, target_qty_btc=Decimal("0.1"),
        paid_ep_outlay_btc=exec_contracts.ZERO, paid_unmatched_ep_outlay_btc=exec_contracts.ZERO,
        unpaid_prot_cost_btc=unpaid_prot, effective_budget_btc=Decimal("0"),
        config=cfg, apply_fixed_candidate_min_cash=False,
    )
    assert ok_mm is False and reason_mm == "MARGIN_BUFFER_BELOW_MINIMUM"


def test_dec03_end_to_end_coordinator_admits_with_real_balance_and_ignores_historical_loss_throttle(tmp_path):
    """Full ExecutionCoordinator E2E replay of Dec 3 Put 59000/57000 @ 0.1 BTC with real 0.00604875 BTC balance."""
    import test_astra_exec_p2_integration as p2

    v_ok, adp_ok, _ws_ok = p2._make_live_spm_wire_adapter(
        balance_btc=Decimal("0.00604875"), subaccount_id="284895"
    )
    t0 = v_ok.server_time_ms  # Replay at exact +9.056s after decision with 16h DTE
    decided_at_ms = t0 - 9_056
    exp_ms = t0 + 16 * 3_600_000
    # Re-seed exact Dec 3 Put 59000/57000 contract & spot 59580.58 on the simulated S:PM venue
    v_ok.spot_usd = Decimal("59580.58")
    v_ok._specs["BTC-3DEC26-59000-P"] = exec_contracts.InstrumentSpec(
        instrument_name="BTC-3DEC26-59000-P", kind="option", settlement_period="day",
        strike_usd=Decimal("59000"), option_type="put", expiry_ms=exp_ms,
        tick_size=Decimal("0.0001"), min_trade_amount=Decimal("0.1"),
    )
    v_ok._specs["BTC-3DEC26-57000-P"] = exec_contracts.InstrumentSpec(
        instrument_name="BTC-3DEC26-57000-P", kind="option", settlement_period="day",
        strike_usd=Decimal("57000"), option_type="put", expiry_ms=exp_ms,
        tick_size=Decimal("0.0001"), min_trade_amount=Decimal("0.1"),
    )
    v_ok.set_book("BTC-3DEC26-59000-P", bid=Decimal("0.0039"), bid_amount=Decimal("5"), ask=Decimal("0.0041"), ask_amount=Decimal("5"), mark_price=Decimal("0.0040"))
    v_ok.set_book("BTC-3DEC26-57000-P", bid=Decimal("0.0006"), bid_amount=Decimal("5"), ask=Decimal("0.0007"), ask_amount=Decimal("5"), mark_price=Decimal("0.00065"))
    dos = tmp_path / "dos_dec03"
    dos.mkdir(parents=True)
    p2._build_p5_dossier(
        dos,
        dossier_id="Deribit_BTC_20261203T080000Z",
        short_inst="BTC-3DEC26-59000-P",
        long_inst="BTC-3DEC26-57000-P",
        short_strike=59000,
        long_strike=57000,
        expiry_ms=exp_ms,
        decided_at_ms=decided_at_ms,
        credit_btc=Decimal("0.0032"),
    )
    st = p2.store.ExecutionStore(tmp_path / "dec03.sqlite3")
    try:
        # Even with legacy budget_cap_btc=0.004 and heavy historical realized losses (-0.010 BTC -> legacy B_eff=0),
        # V2.0.2 Coordinator MUST NOT throttle admission when real account balance (0.00604875 BTC) covers PM margin!
        st.set_capital_policy(entry_armed=True, budget_cap_btc=Decimal("0.004"), max_qty_btc=Decimal("0.1"), operator="op", now_ms=t0 - 10_000)
        st.get_settled_pnl_btc = lambda: Decimal("-0.01000000")
        coord = p2.coord_mod.ExecutionCoordinator(
            mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True,
            store=st, adapter=adp_ok, status_path=tmp_path / "dec03_status.json", dossier_root=dos,
        )
        coord.startup_init(now_ms=t0)
        pub = coord.run_tick(now_ms=t0)
        ep = st.get_latest_episode()
        assert ep is not None, f"expected admission, reject={pub['capital_policy'].get('last_reject_reason')}"
        assert ep.phase == exec_contracts.LifecyclePhase.TP_MANAGED
        assert [c.purpose for c in st.get_commands(ep.episode_id)] == ["EP", "ES", "TP"]
        assert pub["capital_policy"]["budget_gate_enabled"] is False
        assert pub["capital_policy"]["budget_cap_btc"] is None
        assert pub["capital_policy"]["effective_budget_btc"] is None
        assert pub["capital_policy"]["pnl_settled_btc"] == "-0.01"
    finally:
        st.close()


def test_current_hand_banner_displays_primary_transient_reject_reason():
    js_path = (ROOT / "deploy" / "astra_workbench_v3" / "current-hand.js").as_posix()
    script = f"""
const box = {{ hidden: true, textContent: '', dataset: {{}} }};
globalThis.document = {{ getElementById: (id) => id === 'current-hand' ? box : null }};
globalThis.window = {{}};
globalThis.location = {{ protocol: 'http:', search: '' }};
globalThis.fetch = async () => ({{
  ok: true, status: 200,
  text: async () => JSON.stringify({{
    hand: {{
      state: 'Accept', side: 'put', expiry_ms: 1796284800000, last_update_ms: 1796227800774,
      tracking_state: 'TRACKING', tracker_status: 'active',
      admission_reject: {{
        kind: 'TERMINAL',
        reason: 'DECISION_TIMESTAMP_OUT_OF_WINDOW',
        last_transient_reason: 'RISK_DEMAND_EXCEEDS_EFFECTIVE_BUDGET'
      }}
    }}
  }})
}});
const mod = await import('file:///{js_path}');
mod.setSession(true);
await new Promise(r => setTimeout(r, 30));
console.log(box.textContent);
"""
    res = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, encoding="utf-8", check=True)
    out = res.stdout.strip()
    assert "已关联锁定追踪（观察中）" in out
    assert "决策时钟已过 180 秒接单窗" in out
    assert "主因：风险占用超出有效风险预算" in out

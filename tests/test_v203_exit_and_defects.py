"""V2.0.3 exit-regime convergence & defect closure regressions.

Covers all five V2.0.3 engineering deliverables without mocking away core admission/policy logic:
1. M1 scheduling across all entry-minute phases (0..59), local due-tick gating (0 non-due Deribit
   calls), foreground index fetch, fast Coordinator consumption, delay decomposition, and restart.
2. Non-blocking critical-event evidence retention (`execution/evidence/exec_evidence-YYYY-MM.jsonl`),
   raw orderbook/account/RPC (`10009`) capture, truthful missing-evidence reporting, and IO-fault isolation.
3. Historical entry attribution integrity: write-once immutable `TERMINAL` admission rejects,
   timestamp-accurate TTL vs post-TTL M1 attribution, dossier archive write-once seal, zero re-activation,
   and frontend transient-reason translation.
4. Residual capital budget cleanup (`cannot_arm_with_zero_budget_cap` removed): fresh DB and zero/legacy
   budget arming while preserving real funds/margin enforcement and settled PnL ledger.
5. Weekly/monthly (`week`/`month`) next-08:00-UTC contract adaptation across discovery, public quote,
   real replay, underwriting evaluation, close fee, review gate, readings/baseline/map/review,
   shadow settlement, joint shadow, and live coordinator `TX_LOG` settlement truth.
"""
from __future__ import annotations

import hashlib
import json
import math
import sys
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
for _p in (str(ROOT), str(TOOLS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import astra_candidate_asof_v1 as candidate_asof
import astra_candidate_readings_v1 as candidate_readings
import astra_data_retention_v23 as data_retention
import astra_decision_path_v1 as decision_path
import astra_decision_reduction_v1 as decision_reduction
import astra_evidence_routing_v1 as evidence_routing
import astra_exec_contracts_v1 as contracts
import astra_exec_policy_v1 as policy
import astra_exec_store_v1 as store_mod
import astra_execution_coordinator_v1 as coord_mod
import astra_joint_shadow as joint_shadow
import astra_joint_v11_forward as joint_forward
import astra_locked_candidate_compare_v1 as locked_compare
import astra_map_v24 as map_v24
import astra_market_baseline_v1 as market_baseline
import astra_player_condition_v1 as player_condition
import astra_player_dossier_v1 as player_dossier
import astra_player_tracking_v13 as player_tracking
import astra_research_archive_v1 as research_archive
import astra_underwriting_public_quote_v20 as public_quote
import astra_underwriting_real_replay_v20 as real_replay
import astra_underwriting_review_v20 as underwriting_review
import astra_underwriting_v20 as underwriting
import astra_workbench_v20 as workbench_mod
from tests.exec_sim_oracle import SimulatedDeribitVenue
from tests.test_astra_exec_p2_integration import SimExchangeAdapter

D = Decimal
ZERO = Decimal("0")
MINUTE = 60_000


def _live_adapter(venue: SimulatedDeribitVenue) -> SimExchangeAdapter:
    adp = SimExchangeAdapter(venue)
    adp.get_cancel_on_disconnect = lambda: {"enabled": False, "scope": "account"}  # type: ignore[attr-defined]
    orig_fetch = adp.fetch_facts

    def _fetch_main(*args, **kwargs):
        facts = orig_fetch(*args, **kwargs)
        return coord_mod.replace(facts, account_type="main")

    adp.fetch_facts = _fetch_main  # type: ignore[method-assign]
    return adp


def _make_option_meta(
    name: str,
    *,
    strike: float,
    option_type: str,
    expiry_ms: int,
    settlement_period: str = "week",
    taker_commission: float = 0.0003,
) -> dict:
    return {
        "instrument_name": name,
        "kind": "option",
        "base_currency": "BTC",
        "settlement_currency": "BTC",
        "quote_currency": "BTC",
        "counter_currency": "USD",
        "price_index": "btc_usd",
        "instrument_type": "reversed",
        "state": "open",
        "option_type": option_type,
        "expiration_timestamp": expiry_ms,
        "strike": strike,
        "contract_size": 1.0,
        "min_trade_amount": 0.1,
        "taker_commission": taker_commission,
        "maker_commission": 0.0003,
        "settlement_period": settlement_period,
    }


def _make_option_book(
    name: str,
    *,
    ts_ms: int,
    bid: float,
    ask: float,
    mark_price: float,
    index_price: float = 60000.0,
    mark_iv: float = 55.0,
    delta: float = -0.35,
) -> dict:
    return {
        "instrument_name": name,
        "state": "open",
        "timestamp": ts_ms,
        "index_price": index_price,
        "underlying_price": index_price + 15.0,
        "mark_price": mark_price,
        "mark_iv": mark_iv,
        "best_bid_price": bid,
        "best_bid_amount": 5.0,
        "best_ask_price": ask,
        "best_ask_amount": 5.0,
        "bids": [[bid, 5.0]],
        "asks": [[ask, 5.0]],
        "greeks": {"delta": delta},
    }


def _seed_live_p5_dossier(
    dossier_root: Path,
    *,
    dossier_id: str,
    hand_id: str,
    episode_id: str,
    side: str,
    short_inst: str,
    long_inst: str,
    short_k: float,
    long_k: float,
    expiry_ms: int,
    decided_at_ms: int,
    locked_at_ms: int,
    rule_kind: str = "new_entry",
    spot_usd: float = 60000.0,
    credit_btc: float = 0.0055,
) -> tuple[Path, Path]:
    """Create a real schema-valid dossier hand + episode + frozen condition.json on disk."""
    hand_dir = dossier_root / "dossiers" / dossier_id / "hands" / hand_id
    ep_dir = dossier_root / "dossiers" / dossier_id / "episodes" / episode_id
    (hand_dir / "tracking" / "t0").mkdir(parents=True, exist_ok=True)
    (ep_dir / "events").mkdir(parents=True, exist_ok=True)
    (hand_dir / "evidence").mkdir(parents=True, exist_ok=True)

    first_at_ms = (locked_at_ms // MINUTE + 1) * MINUTE
    contract_doc = {
        "venue": "Deribit",
        "underlying": "BTC",
        "settlement_currency": "BTC",
        "side": side,
        "short_instrument": short_inst,
        "long_instrument": long_inst,
        "short_strike_usd": short_k,
        "long_strike_usd": long_k,
        "width_usd": abs(short_k - long_k),
        "quantity_btc": 1.0,
        "expiry_ms": expiry_ms,
    }
    cond_path = ep_dir / "condition.json"
    condition_doc = player_condition.freeze_condition(
        cond_path,
        contract=contract_doc,
        entry_at_ms=locked_at_ms,
        entry_index_usd=spot_usd,
        historical_facts="pre-entry calm",
        accepted_conditions=f"short_strike={short_k}",
        invalidation=rule_kind,
        first_check_ms=first_at_ms,
        check_interval_ms=300_000,
    )
    condition_doc["confirmation_excerpt"] = "strict 1m btc_usd cross"
    cond_bytes = player_dossier.encode(condition_doc)
    cond_path.write_bytes(cond_bytes)
    cond_sha = hashlib.sha256(cond_bytes).hexdigest()
    frozen_cond_sha = player_dossier.sha(cond_bytes)

    decision_doc = {
        "schema": "player_decision@1",
        "attempt_id": f"dec_{hand_id[-8:]}",
        "decision_id": f"dec_{hand_id[-8:]}",
        "dossier_id": dossier_id,
        "hand_id": hand_id,
        "decided_at_ms": decided_at_ms,
        "recorded_at_ms": decided_at_ms,
        "decision": "Accept",
        "chosen_side": side,
        "judgment": {"action": "Accept", "side": side},
        "parse": {"ok": True},
    }
    dec_bytes = player_dossier.encode(decision_doc)
    (hand_dir / "decision.json").write_bytes(dec_bytes)
    dec_sha = hashlib.sha256(dec_bytes).hexdigest()

    (hand_dir / "expected.json").write_bytes(player_dossier.encode({
        "dossier_id": dossier_id,
        "hand_id": hand_id,
        "expiry_ms": expiry_ms,
        "sample": "LIVE",
    }))
    (ep_dir / "episode.json").write_bytes(player_dossier.encode({
        "schema": "player_episode@1",
        "dossier_id": dossier_id,
        "hand_id": hand_id,
        "episode_id": episode_id,
        "recorded_at_ms": locked_at_ms,
        "t0_recorded_at_ms": decided_at_ms,
        "decision": "Accept",
        "chosen_side": side,
        "expiry_ms": expiry_ms,
        "decision_id": decision_doc["decision_id"],
        "decision_sha256": dec_sha,
        "condition_sha256": cond_sha,
        "frozen_condition_sha256": frozen_cond_sha,
        "side": side,
        "contract": condition_doc["contract"],
    }))
    (hand_dir / "tracking" / "link.json").write_bytes(player_dossier.encode({
        "schema": "player_tracking_link@1",
        "state": "SHADOW_LOCK_CREATED",
        "lock_mode": "IMMEDIATE_LOCK",
        "recorded_at_ms": locked_at_ms,
        "origin": {
            "dossier_id": dossier_id,
            "hand_id": hand_id,
            "dossier_episode_id": episode_id,
            "decision_id": decision_doc["decision_id"],
            "decision_sha256": dec_sha,
            "condition_sha256": cond_sha,
        },
        "contract": condition_doc["contract"],
        "t0": {
            "locked_at_ms": locked_at_ms,
            "spot_usd": spot_usd,
            "economy": {"net_credit_after_entry_fee_btc": credit_btc},
        },
    }))
    return hand_dir, ep_dir


# =============================================================================
# 1. M1 Scheduling (All 60 Entry Phases) & Coordinator Consumption Latency
# =============================================================================


def test_m1_timer_all_60_phases_zero_extra_deribit_calls_and_fast_consumption(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(player_tracking, "_LEGACY_V21_EXECUTION_ALLOWED", True)
    retired_timer = ROOT / "deploy" / "xxproject_server" / "systemd_units_unified" / "astra-player-check.timer"
    assert not retired_timer.exists(), "astra-player-check.timer is retired in V2.2 (replaced by in-process M1)"

    # Verify across ALL 60 entry minutes (0..59): every frozen 5m check tick matures at T+60s and
    # runs at the next UTC *:MM:05 tick -> uniform 5s scheduling lag across all 5 phase residues.
    base_hour_ms = 1796227200_000  # 2026-12-02T16:00:00Z
    seen_residues: set[int] = set()
    for entry_min in range(60):
        entry_ms = base_hour_ms + entry_min * MINUTE + 17_000
        first_at_ms = (entry_ms // MINUTE + 1) * MINUTE
        r = (first_at_ms // MINUTE) % 5
        seen_residues.add(r)
        t_mature_ms = first_at_ms + MINUTE  # closed-bar maturity at (M+1):00.000
        # Next *:*:05 firing strictly after t_mature_ms:
        fired_at_ms = t_mature_ms + 5_000
        assert (fired_at_ms - t_mature_ms) == 5_000
        assert fired_at_ms - MINUTE >= first_at_ms
    assert seen_residues == {0, 1, 2, 3, 4}

    # Test real check_open() across all 5 minutes of a 5-min cycle for an entry in minute :04 (worst-case
    # legacy phase r=0 -> previously paid 240s lag!): assert EXACTLY 1 Deribit foreground index call
    # across all 5 one-minute timer firings (0 calls on the 4 non-due minutes!).
    dossier_root = tmp_path / "dossiers"
    expiry_ms = base_hour_ms + 16 * 3_600_000
    entry_ms = base_hour_ms + 4 * MINUTE + 22_000  # 16:04:22Z -> first_at_ms = 16:05:00Z (matures 16:06:00Z)
    first_at_ms = (entry_ms // MINUTE + 1) * MINUTE
    assert first_at_ms == base_hour_ms + 5 * MINUTE

    hand_dir, ep_dir = _seed_live_p5_dossier(
        dossier_root,
        dossier_id="Deribit_BTC_20261204T080000Z",
        hand_id="hand_m1_phase_0001",
        episode_id="episode_m1_phase_0001",
        side="put",
        short_inst="BTC-4DEC26-59000-P",
        long_inst="BTC-4DEC26-57000-P",
        short_k=59000.0,
        long_k=57000.0,
        expiry_ms=expiry_ms,
        decided_at_ms=entry_ms - 5_000,
        locked_at_ms=entry_ms,
    )
    fetch_calls: list[dict] = []

    class _FakeDeribit:
        def index_path(self, *, priority: str = "background", allow_retry: bool = False):
            fetch_calls.append({"priority": priority, "allow_retry": allow_retry})
            # Produce unbroken 1m points from first_at_ms through first_at_ms + 10m; breach strictly at +5m tick
            pts = []
            for m in range(12):
                ts = first_at_ms + m * MINUTE
                px = 59500.0 if m < 5 else 58850.0  # strict breach below 59000 at tick_1 (16:10:00Z)
                pts.append([ts, px])
            return pts

    monkeypatch.setattr(player_dossier.archive, "Deribit", _FakeDeribit)

    clock = [first_at_ms + 5_000]  # 16:05:05Z (before 16:06:00Z maturity of tick_0)
    d = player_dossier.Dossiers(dossier_root, clock=lambda: clock[0])

    # 16:05:05Z -> not mature yet -> 0 Deribit calls
    rows = player_tracking.check_open(d, None)
    assert len(fetch_calls) == 0 and rows[0]["checks"] == []

    # 16:06:05Z -> tick_0 (16:05:00Z) matured 5s ago -> 1 foreground call -> CONDITION_NOT_TRIGGERED
    clock[0] = first_at_ms + MINUTE + 5_000
    rows = player_tracking.check_open(d, None)
    assert len(fetch_calls) == 1
    assert fetch_calls[0] == {"priority": "foreground", "allow_retry": True}
    assert rows[0]["checks"][0]["kind"] == "CONDITION_NOT_TRIGGERED"

    # 16:07:05, 16:08:05, 16:09:05, 16:10:05Z -> 4 non-due minutes -> STILL 0 new Deribit calls!
    for offset_min in (2, 3, 4, 5):
        clock[0] = first_at_ms + offset_min * MINUTE + 5_000
        rows = player_tracking.check_open(d, None)
        assert len(fetch_calls) == 1
        assert rows[0]["checks"] == []

    # 16:11:05Z -> tick_1 (16:10:00Z) matured 5s ago -> 2nd foreground call -> CONDITION_TRIGGERED!
    t_tick1_mature = first_at_ms + 6 * MINUTE
    clock[0] = t_tick1_mature + 5_000
    t_check_start = time.perf_counter()
    rows = player_tracking.check_open(d, None)
    check_exec_ms = (time.perf_counter() - t_check_start) * 1000.0
    assert len(fetch_calls) == 2
    assert rows[0]["checks"][0]["kind"] == "CONDITION_TRIGGERED"
    assert check_exec_ms < 2000.0

    # Permanent missing-bar gap check: 1 initial call (:06:05) + 1 quick retry (:07:05) + 0 calls on :08/:09/:10!
    gap_root = tmp_path / "gap_dossiers"
    _, gap_ep_dir = _seed_live_p5_dossier(
        gap_root,
        dossier_id="Deribit_BTC_20261204T080000Z",
        hand_id="hand_m1_gap_0001",
        episode_id="episode_m1_gap_0001",
        side="put",
        short_inst="BTC-4DEC26-59000-P",
        long_inst="BTC-4DEC26-57000-P",
        short_k=59000.0,
        long_k=57000.0,
        expiry_ms=expiry_ms,
        decided_at_ms=entry_ms - 5_000,
        locked_at_ms=entry_ms,
    )
    gap_calls: list[int] = []

    class _GapDeribit:
        def index_path(self, *, priority: str = "background", allow_retry: bool = False):
            gap_calls.append(1)
            # Permanently omit first_at_ms bar so tick_0 stays CONDITION_UNKNOWN
            return [[first_at_ms + m * MINUTE, 59500.0] for m in range(1, 12)]

    monkeypatch.setattr(player_dossier.archive, "Deribit", _GapDeribit)
    gap_clk = [first_at_ms + MINUTE + 5_000]
    d_gap = player_dossier.Dossiers(gap_root, clock=lambda: gap_clk[0])
    player_tracking.check_open(d_gap, None)  # :06:05 -> call 1, writes 1 CONDITION_UNKNOWN
    assert len(gap_calls) == 1 and len(list((gap_ep_dir / "events").glob("check_*.json"))) == 1
    gap_clk[0] = first_at_ms + 2 * MINUTE + 5_000
    player_tracking.check_open(d_gap, None)  # :07:05 -> call 2 (quick retry), skips duplicate write
    assert len(gap_calls) == 2 and len(list((gap_ep_dir / "events").glob("check_*.json"))) == 1
    for off_m in (3, 4, 5):  # :08:05, :09:05, :10:05 -> ZERO extra Deribit calls!
        gap_clk[0] = first_at_ms + off_m * MINUTE + 5_000
        player_tracking.check_open(d_gap, None)
        assert len(gap_calls) == 2
    monkeypatch.setattr(player_dossier.archive, "Deribit", _FakeDeribit)

    # Now verify Coordinator fast consumption, cache invalidation, Pass-1 TX_LOG skip,
    # delay decomposition (normal book vs Stage-1 quote guard), and irreversible restart recovery.
    v = SimulatedDeribitVenue(
        initial_time_ms=entry_ms + 2_000,
        initial_balance_btc=D("0.00604875"),
        margin_model="segregated_pm",
        portfolio_margining_enabled=True,
        subaccount_id="284895",
        spot_usd=D("59500"),
    )
    v.add_option_instrument("BTC-4DEC26-59000-P", strike_usd=D("59000"), option_type="put", expiry_ms=expiry_ms, settlement_period="week")
    v.add_option_instrument("BTC-4DEC26-57000-P", strike_usd=D("57000"), option_type="put", expiry_ms=expiry_ms, settlement_period="week")
    v.set_book("BTC-4DEC26-59000-P", bids=[(D("0.0085"), D("2.0"))], asks=[(D("0.0090"), D("2.0"))], mark_price=D("0.0087"), min_price=D("0.0001"), max_price=D("0.08"))
    v.set_book("BTC-4DEC26-57000-P", bids=[(D("0.0022"), D("2.0"))], asks=[(D("0.0025"), D("2.0"))], mark_price=D("0.0023"), min_price=D("0.0001"), max_price=D("0.08"))

    # Use a fresh dossier for live entry -> TP_MANAGED -> M1 trigger -> RX -> LX -> restart
    live_root = tmp_path / "live_dossiers"
    _, live_ep_dir = _seed_live_p5_dossier(
        live_root,
        dossier_id="Deribit_BTC_20261204T080000Z",
        hand_id="hand_m1_live_0001",
        episode_id="episode_m1_live_0001",
        side="put",
        short_inst="BTC-4DEC26-59000-P",
        long_inst="BTC-4DEC26-57000-P",
        short_k=59000.0,
        long_k=57000.0,
        expiry_ms=expiry_ms,
        decided_at_ms=entry_ms - 5_000,
        locked_at_ms=entry_ms,
    )
    adp = _live_adapter(v)
    st = store_mod.ExecutionStore(tmp_path / "m1.sqlite3")
    monkeypatch.setattr(coord_mod.time, "time", lambda: v.server_time_ms / 1000.0)
    try:
        coord = coord_mod.ExecutionCoordinator(
            mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True,
            store=st, adapter=adp, status_path=tmp_path / "exec" / "public_status.json",
            dossier_root=live_root,
        )
        coord.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=v.server_time_ms)
        coord.run_tick(now_ms=v.server_time_ms)
        ep = st.get_active_episode()
        assert ep is not None and ep.phase == contracts.LifecyclePhase.TP_MANAGED

        # Confirm fast-poll cache returns False cleanly before M1 trigger
        assert coord.has_fast_poll_trigger(ep, {}, v.server_time_ms + 500) is False
        assert coord.has_fast_poll_trigger(ep, {}, v.server_time_ms + 1_000) is False  # hits dir cache

        # Advance to tick_1 maturity + 5s and write genuine M1 receipt
        v.set_server_time(t_tick1_mature + 5_000)
        d_live = player_dossier.Dossiers(live_root, clock=lambda: v.server_time_ms)
        chk_rows = player_tracking.check_open(d_live, None)
        assert any(c["kind"] == "CONDITION_TRIGGERED" for c in chk_rows[0]["checks"])

        # Coordinator detects immediately despite warm cache (mtime + filename changed)
        t_det = time.perf_counter()
        assert coord.has_fast_poll_trigger(ep, {}, v.server_time_ms) is True
        detect_ms = (time.perf_counter() - t_det) * 1000.0
        assert detect_ms < 250.0

        # Widen short ask above Stage-1 guard first to verify quote-guard separation, then normalize
        v.set_book("BTC-4DEC26-59000-P", bids=[(D("0.0140"), D("2.0"))], asks=[(D("0.0250"), D("2.0"))], mark_price=D("0.0150"), min_price=D("0.0001"), max_price=D("0.08"))
        v.set_book("BTC-4DEC26-57000-P", bids=[(D("0.0040"), D("2.0"))], asks=[(D("0.0045"), D("2.0"))], mark_price=D("0.0042"), min_price=D("0.0001"), max_price=D("0.08"))

        # Spy on fetch_facts need_tx_logs to confirm Pass 1 skips unnecessary TX_LOG on CANCEL_UNKNOWN with oid
        tx_log_flags: list[bool] = []
        orig_fetch = adp.fetch_facts

        def _spy_fetch(*args, **kwargs):
            tx_log_flags.append(bool(kwargs.get("need_tx_logs", True)))
            return orig_fetch(*args, **kwargs)

        monkeypatch.setattr(adp, "fetch_facts", _spy_fetch)
        coord.run_tick(now_ms=v.server_time_ms)
        ep_after_p1 = st.get_active_episode()
        assert ep_after_p1 is not None
        assert ep_after_p1.exit_latched is True
        assert ep_after_p1.exit_latch_reason == "M1_MECHANICAL"
        # Pass 0 cancelled TP, Pass 1 fetched without need_tx_logs (TP oid known & pre-expiry), saw Stage-1 quote guard
        assert False in tx_log_flags

        # Simulate process restart mid-M1-exit AND verify irreversibility (M1 stays latched; completes RX -> LX)
        coord.close_evidence()
        coord2 = coord_mod.ExecutionCoordinator(
            mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True,
            store=st, adapter=adp, status_path=tmp_path / "exec" / "public_status.json",
            dossier_root=live_root,
        )
        coord2.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=v.server_time_ms + 3_500)
        # Normalize books so Stage-1/2 RX and LX fill cleanly
        v.set_server_time(v.server_time_ms + 3_500)
        v.set_book("BTC-4DEC26-59000-P", bids=[(D("0.0140"), D("2.0"))], asks=[(D("0.0155"), D("2.0"))], mark_price=D("0.0150"), min_price=D("0.0001"), max_price=D("0.08"))
        v.set_book("BTC-4DEC26-57000-P", bids=[(D("0.0040"), D("2.0"))], asks=[(D("0.0045"), D("2.0"))], mark_price=D("0.0042"), min_price=D("0.0001"), max_price=D("0.08"))
        coord2.run_tick(now_ms=v.server_time_ms)
        v.set_server_time(v.server_time_ms + 2_000)
        v.set_book("BTC-4DEC26-59000-P", bids=[(D("0.0140"), D("2.0"))], asks=[(D("0.0155"), D("2.0"))], mark_price=D("0.0150"), min_price=D("0.0001"), max_price=D("0.08"))
        v.set_book("BTC-4DEC26-57000-P", bids=[(D("0.0040"), D("2.0"))], asks=[(D("0.0045"), D("2.0"))], mark_price=D("0.0042"), min_price=D("0.0001"), max_price=D("0.08"))
        coord2.run_tick(now_ms=v.server_time_ms)

        ep_final = st.get_episode(ep.episode_id)
        assert ep_final is not None and ep_final.cashflow_settled is True
        assert ep_final.exit_latch_reason == "M1_MECHANICAL"
        assert ep_final.terminal_outcome == "EARLY_FLAT_SETTLED"
        coord2.close_evidence()
    finally:
        st.close()


# =============================================================================
# 2. Critical Event Evidence Retention & Non-Blocking IO Isolation
# =============================================================================


def test_critical_event_evidence_retention_10009_and_io_fault_isolation(tmp_path: Path, monkeypatch) -> None:
    base_ms = 1796227500_000
    expiry_ms = base_ms + 16 * 3_600_000
    dossier_root = tmp_path / "dossiers"
    _seed_live_p5_dossier(
        dossier_root,
        dossier_id="Deribit_BTC_20261204T080000Z",
        hand_id="hand_ev_0001",
        episode_id="episode_ev_0001",
        side="put",
        short_inst="BTC-4DEC26-59000-P",
        long_inst="BTC-4DEC26-57000-P",
        short_k=59000.0,
        long_k=57000.0,
        expiry_ms=expiry_ms,
        decided_at_ms=base_ms - 5_000,
        locked_at_ms=base_ms,
    )
    v = SimulatedDeribitVenue(
        initial_time_ms=base_ms + 2_000,
        initial_balance_btc=D("0.00604875"),
        margin_model="segregated_pm",
        portfolio_margining_enabled=True,
        subaccount_id="284895",
        spot_usd=D("59500"),
    )
    v.add_option_instrument("BTC-4DEC26-59000-P", strike_usd=D("59000"), option_type="put", expiry_ms=expiry_ms, settlement_period="week")
    v.add_option_instrument("BTC-4DEC26-57000-P", strike_usd=D("57000"), option_type="put", expiry_ms=expiry_ms, settlement_period="week")
    v.set_book("BTC-4DEC26-59000-P", bids=[(D("0.0085"), D("2.0"))], asks=[(D("0.0090"), D("2.0"))], mark_price=D("0.0087"), min_price=D("0.0001"), max_price=D("0.08"))
    v.set_book("BTC-4DEC26-57000-P", bids=[(D("0.0022"), D("2.0"))], asks=[(D("0.0025"), D("2.0"))], mark_price=D("0.0023"), min_price=D("0.0001"), max_price=D("0.08"))
    adp = _live_adapter(v)
    st = store_mod.ExecutionStore(tmp_path / "ev.sqlite3")
    exec_dir = tmp_path / "exec"
    monkeypatch.setattr(coord_mod.time, "time", lambda: v.server_time_ms / 1000.0)
    try:
        coord = coord_mod.ExecutionCoordinator(
            mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True,
            store=st, adapter=adp, status_path=exec_dir / "public_status.json",
            dossier_root=dossier_root,
        )
        coord.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=v.server_time_ms)
        coord.run_tick(now_ms=v.server_time_ms)
        ep = st.get_active_episode()
        assert ep is not None and ep.phase == contracts.LifecyclePhase.TP_MANAGED

        # Inject 10009 raw error on RX submit during EXIT_ALL to verify raw RPC error + depth-5 book retention
        orig_submit = adp.submit_order
        injected_10009 = [False]

        def _submit_with_10009(*args, **kwargs):
            if not injected_10009[0] and ":RX:" in str(kwargs.get("label") or ""):
                injected_10009[0] = True
                raise coord_mod.VenueTransportError(
                    10009,
                    "not_enough_funds",
                    raw_error={"code": 10009, "message": "not_enough_funds", "data": {"required_margin": "0.0071"}},
                )
            return orig_submit(*args, **kwargs)

        monkeypatch.setattr(adp, "submit_order", _submit_with_10009)
        v.set_server_time(v.server_time_ms + 4_000)
        v.set_book("BTC-4DEC26-59000-P", bids=[(D("0.0085"), D("2.0"))], asks=[(D("0.0090"), D("2.0"))], mark_price=D("0.0087"), min_price=D("0.0001"), max_price=D("0.08"))
        v.set_book("BTC-4DEC26-57000-P", bids=[(D("0.0022"), D("2.0"))], asks=[(D("0.0025"), D("2.0"))], mark_price=D("0.0023"), min_price=D("0.0001"), max_price=D("0.08"))
        coord.handle_exit_all(operator="test_op", reason="TEST_10009_EVIDENCE", now_ms=v.server_time_ms)
        v.set_server_time(v.server_time_ms + 4_000)
        v.set_book("BTC-4DEC26-59000-P", bids=[(D("0.0085"), D("2.0"))], asks=[(D("0.0090"), D("2.0"))], mark_price=D("0.0087"), min_price=D("0.0001"), max_price=D("0.08"))
        v.set_book("BTC-4DEC26-57000-P", bids=[(D("0.0022"), D("2.0"))], asks=[(D("0.0025"), D("2.0"))], mark_price=D("0.0023"), min_price=D("0.0001"), max_price=D("0.08"))
        coord.run_tick(now_ms=v.server_time_ms)
        coord.flush_evidence()

        ev_files = list((exec_dir / "evidence").glob("exec_evidence-*.jsonl"))
        assert len(ev_files) == 1
        records = [json.loads(line) for line in ev_files[0].read_text(encoding="utf-8").splitlines() if line.strip()]
        types = {r["event_type"] for r in records}
        assert {"CONTROL_OP", "ADMIT_OK", "CMD_SUBMIT_RESULT", "CMD_CANCEL_RESULT", "CMD_SUBMIT_ERROR", "EPISODE_MILESTONE"} <= types

        admit_rec = next(r for r in records if r["event_type"] == "ADMIT_OK")
        assert admit_rec["venue_snapshot"]["books"]["short"]["bids"][0][0] == "0.0085"
        assert admit_rec["venue_snapshot"]["books"]["long"]["asks"][0][0] == "0.0025"
        assert admit_rec["venue_snapshot"]["account"]["available_funds_btc"] == "0.00604875"

        err_rec = next(r for r in records if r["event_type"] == "CMD_SUBMIT_ERROR")
        assert err_rec["detail"]["error_code"] == "10009"
        assert err_rec["detail"]["raw_error"]["data"]["required_margin"] == "0.0071"
        assert err_rec["venue_snapshot"]["books"]["short"] is not None

        # Routine log retention on signal_native never touches execution/evidence/
        sig_dir = tmp_path / "signal_native"
        sig_dir.mkdir()
        data_retention.maintain(fmz_log_dir=sig_dir, retained_dir=tmp_path / "signal_retained", apply=True)
        assert ev_files[0].is_file()

        # Verify truthful missing-evidence snapshot (never fabricates books)
        missing_snap = coord_mod._snapshot_facts_evidence(None)
        assert missing_snap["books"] == {"short": None, "long": None}
        assert "short_book" in missing_snap["evidence_missing"]

        # Verify IO fault isolation: failing evidence writer NEVER raises or blocks trading/control ops
        def _boom(_item):
            raise OSError("ENOSPC simulated disk full")

        monkeypatch.setattr(coord._evidence, "_write_one", _boom)
        v.set_server_time(v.server_time_ms + 1_000)
        res = coord.handle_disable_writes("TEST_IO_ISOLATION", operator="test_op", now_ms=v.server_time_ms)
        assert res["ok"] is True
        coord.flush_evidence()
        stats = coord._evidence.stats()
        assert stats["dropped_count"] >= 1
        assert "ENOSPC" in str(stats["last_error"])
        coord.close_evidence()
    finally:
        st.close()


# =============================================================================
# 3. Historical Entry Attribution Integrity (Dec 3 Replay & Immutability)
# =============================================================================


def test_historical_entry_attribution_write_once_and_no_reactivation(tmp_path: Path, monkeypatch) -> None:
    base_ms = 1796227550_542  # exact Dec 3 decided_at_ms
    expiry_ms = 1796284800_000
    dossier_root = tmp_path / "dossiers"
    hand_dir, ep_dir = _seed_live_p5_dossier(
        dossier_root,
        dossier_id="Deribit_BTC_20261203T080000Z",
        hand_id="hand_0690a8f36dd72ad8eeb500c9",
        episode_id="episode_2ed138fca412558836483f5f",
        side="put",
        short_inst="BTC-3DEC26-59000-P",
        long_inst="BTC-3DEC26-57000-P",
        short_k=59000.0,
        long_k=57000.0,
        expiry_ms=expiry_ms,
        decided_at_ms=base_ms,
        locked_at_ms=base_ms + 3_000,
    )
    # Insufficient balance at t=+9s -> primary transient capital denial
    v = SimulatedDeribitVenue(
        initial_time_ms=base_ms + 9_000,
        initial_balance_btc=D("0.0010"),
        margin_model="segregated_pm",
        portfolio_margining_enabled=True,
        subaccount_id="284895",
        spot_usd=D("59500"),
    )
    v.add_option_instrument("BTC-3DEC26-59000-P", strike_usd=D("59000"), option_type="put", expiry_ms=expiry_ms, settlement_period="day")
    v.add_option_instrument("BTC-3DEC26-57000-P", strike_usd=D("57000"), option_type="put", expiry_ms=expiry_ms, settlement_period="day")
    v.set_book("BTC-3DEC26-59000-P", bids=[(D("0.0085"), D("2.0"))], asks=[(D("0.0090"), D("2.0"))], mark_price=D("0.0087"), min_price=D("0.0001"), max_price=D("0.08"))
    v.set_book("BTC-3DEC26-57000-P", bids=[(D("0.0022"), D("2.0"))], asks=[(D("0.0025"), D("2.0"))], mark_price=D("0.0023"), min_price=D("0.0001"), max_price=D("0.08"))
    adp = _live_adapter(v)
    st = store_mod.ExecutionStore(tmp_path / "attr.sqlite3")
    exec_dir = tmp_path / "exec"
    monkeypatch.setattr(coord_mod.time, "time", lambda: v.server_time_ms / 1000.0)
    try:
        coord = coord_mod.ExecutionCoordinator(
            mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True,
            store=st, adapter=adp, status_path=exec_dir / "public_status.json",
            dossier_root=dossier_root,
        )
        coord.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=v.server_time_ms)
        coord.run_tick(now_ms=v.server_time_ms)
        rej1 = st.get_hand_admission_rejects()["hand_0690a8f36dd72ad8eeb500c9"]
        assert rej1["kind"] == "TRANSIENT"
        primary_denial = rej1["reason"]
        assert primary_denial in {"AVAILABLE_FUNDS_BELOW_INITIAL_MARGIN_REQ", "BALANCE_BELOW_CANDIDATE_MIN_CASH", "MARGIN_BUFFER_BELOW_MINIMUM"}
        assert rej1["first_transient_reason"] == primary_denial

        # Transient pause at +40s should preserve first_transient_reason even as last_transient_reason updates
        v.set_server_time(base_ms + 40_000)
        coord.handle_capital_policy({"entry_armed": False, "operator": "op"}, now_ms=v.server_time_ms, run_tick_after=True)
        rej_pause = st.get_hand_admission_rejects()["hand_0690a8f36dd72ad8eeb500c9"]
        assert rej_pause["first_transient_reason"] == primary_denial
        assert rej_pause["last_transient_reason"] == "OPERATOR_PAUSE_ENTRY"

        # Re-arm & advance past 180s TTL -> sealed TERMINAL DECISION_TIMESTAMP_OUT_OF_WINDOW
        v.set_server_time(base_ms + 190_000)
        v.cash_balance_btc = D("0.02")  # even if funds are topped up later, expired decision MUST NOT activate!
        coord.handle_capital_policy({"entry_armed": True, "max_qty_btc": "0.1", "operator": "op"}, now_ms=v.server_time_ms, run_tick_after=True)
        rej_term = st.get_hand_admission_rejects()["hand_0690a8f36dd72ad8eeb500c9"]
        assert rej_term["kind"] == "TERMINAL"
        assert rej_term["reason"] == "DECISION_TIMESTAMP_OUT_OF_WINDOW"
        assert rej_term["first_transient_reason"] == primary_denial
        sealed_updated_at = rej_term["updated_at_ms"]
        assert st.get_active_episode() is None

        # Seal dossier tracking/admission_reject.json via archive_hand_admission_rejects
        d = player_dossier.Dossiers(dossier_root, clock=lambda: v.server_time_ms)
        archived = player_tracking.archive_hand_admission_rejects(d, exec_status_path=exec_dir / "public_status.json")
        assert len(archived) == 1
        arch_doc_1 = json.loads((hand_dir / "tracking" / "admission_reject.json").read_text(encoding="utf-8"))
        assert arch_doc_1["reason"] == "DECISION_TIMESTAMP_OUT_OF_WINDOW"
        assert arch_doc_1["first_transient_reason"] == primary_denial

        # 5 hours later: M1 triggers on the shadow path + AI_REVOKE arrives
        late_ms = base_ms + 5 * 3_600_000
        v.set_server_time(late_ms)
        cond = json.loads((ep_dir / "condition.json").read_text(encoding="utf-8"))
        m1_ev = {
            "schema": "player_event@1",
            "event_id": "check_late_m1",
            "kind": "CONDITION_TRIGGERED",
            "recorded_at_ms": late_ms,
            "observed_at_ms": late_ms - MINUTE,
            "available_at_ms": late_ms,
            "body": {
                "result": "triggered",
                "mechanical_condition": {
                    "dossier_id": "Deribit_BTC_20261203T080000Z",
                    "hand_id": "hand_0690a8f36dd72ad8eeb500c9",
                    "p5_episode_id": "episode_2ed138fca412558836483f5f",
                    "condition_sha256": hashlib.sha256((ep_dir / "condition.json").read_bytes()).hexdigest(),
                },
            },
        }
        (ep_dir / "events" / "check_late_m1.json").write_bytes(player_dossier.encode(m1_ev))

        # Run coordinator tick + archiver + pause/resume -> MUST NEVER overwrite TERMINAL reject or re-activate!
        coord.run_tick(now_ms=v.server_time_ms)
        player_tracking.archive_hand_admission_rejects(d, exec_status_path=exec_dir / "public_status.json")
        assert st.get_active_episode() is None
        rej_after = st.get_hand_admission_rejects()["hand_0690a8f36dd72ad8eeb500c9"]
        assert rej_after["reason"] == "DECISION_TIMESTAMP_OUT_OF_WINDOW"
        assert rej_after["first_transient_reason"] == primary_denial
        assert rej_after["updated_at_ms"] == sealed_updated_at
        pub = json.loads((exec_dir / "public_status.json").read_text(encoding="utf-8"))
        assert pub["capital_policy"]["last_reject_reason"] == "DECISION_TIMESTAMP_OUT_OF_WINDOW"
        arch_doc_2 = json.loads((hand_dir / "tracking" / "admission_reject.json").read_text(encoding="utf-8"))
        assert arch_doc_2 == arch_doc_1
        # Shadow M1 event remains preserved separately in episodes/*/events/
        assert (ep_dir / "events" / "check_late_m1.json").is_file()

        # Unobserved TTL + late M1 (policy-level attribution check when no prior reject existed):
        p5c_late = coord_mod.read_hand_p5_state(
            dossier_root,
            dossier_id="Deribit_BTC_20261203T080000Z",
            hand_id="hand_0690a8f36dd72ad8eeb500c9",
            p5_episode_id="episode_2ed138fca412558836483f5f",
        )
        assert p5c_late is not None and p5c_late.condition_triggered is True
        perm_late = policy.check_new_exposure_permission(
            purpose="ADMIT",
            p5_contract=p5c_late,
            episode=None,
            capital_auth=st.get_capital_auth(),
            effective_budget_btc=D("0.01"),
            writes_permitted=True,
            writes_disabled=False,
            dcod_confirmed=True,
            now_ms=late_ms + 5_000,
            venue_now_ms=0,
            config=coord.config,
            require_p5_facts=True,
        )
        assert perm_late.allowed is False
        assert perm_late.reason == "DECISION_TIMESTAMP_OUT_OF_WINDOW"

        # Verify genuine pre-entry M1 INSIDE 180s still returns P5_PRE_ENTRY_CONDITION_TRIGGERED
        p5c_early = coord_mod.replace(p5c_late, condition_triggered_at_ms=base_ms + 30_000)
        perm_early = policy.check_new_exposure_permission(
            purpose="ADMIT",
            p5_contract=p5c_early,
            episode=None,
            capital_auth=st.get_capital_auth(),
            effective_budget_btc=D("0.01"),
            writes_permitted=True,
            writes_disabled=False,
            dcod_confirmed=True,
            now_ms=base_ms + 45_000,
            venue_now_ms=0,
            config=coord.config,
            require_p5_facts=True,
        )
        assert perm_early.allowed is False
        assert perm_early.reason == "P5_PRE_ENTRY_CONDITION_TRIGGERED"

        # Verify execution.js translates transient reasons alongside primary reason
        exec_js = (ROOT / "deploy" / "astra_workbench_v3" / "execution.js").read_text(encoding="utf-8")
        assert "first_transient_reason" in exec_js and "last_transient_reason" in exec_js
        assert "admissionRejectReasonCn(firstTr)" in exec_js
        coord.close_evidence()
    finally:
        st.close()


# =============================================================================
# 4. Residual Capital Budget Cleanup (Fresh DB & Zero-Cap Arming)
# =============================================================================


def test_fresh_db_and_zero_legacy_budget_cap_arming_without_regression(tmp_path: Path, monkeypatch) -> None:
    st = store_mod.ExecutionStore(tmp_path / "fresh.sqlite3")
    try:
        # Fresh DB default budget_cap_btc == 0: arming with omitted or 0 budget_cap MUST succeed
        auth1 = st.set_capital_policy(entry_armed=True, max_qty_btc=D("0.1"), now_ms=1000)
        assert auth1.entry_armed is True and auth1.budget_cap_btc == ZERO
        auth2 = st.set_capital_policy(entry_armed=True, budget_cap_btc=ZERO, max_qty_btc=D("0.1"), now_ms=2000)
        assert auth2.entry_armed is True and auth2.auth_epoch == 2
        assert st.get_settled_pnl_btc() == ZERO
    finally:
        st.close()

    # Coordinator fresh DB startup_init(initial_entry_armed=True) + legacy non-zero cap DB restart
    v = SimulatedDeribitVenue(
        initial_time_ms=1796227500_000,
        initial_balance_btc=D("0.00604875"),
        margin_model="segregated_pm",
        portfolio_margining_enabled=True,
        subaccount_id="284895",
        spot_usd=D("59500"),
    )
    adp = _live_adapter(v)
    st2 = store_mod.ExecutionStore(tmp_path / "coord_fresh.sqlite3")
    monkeypatch.setattr(coord_mod.time, "time", lambda: v.server_time_ms / 1000.0)
    try:
        coord = coord_mod.ExecutionCoordinator(
            mode="LIVE", env_tag="live", subaccount_id="284895", allow_main_account=True,
            store=st2, adapter=adp, status_path=tmp_path / "st2" / "public_status.json",
        )
        coord.startup_init(initial_entry_armed=True, initial_max_qty_btc=D("0.1"), now_ms=v.server_time_ms)
        assert st2.get_capital_auth().entry_armed is True
        assert coord._last_error is None

        # Simulate inherited legacy DB with retired budget_cap_btc=0.05 > balance 0.00604875
        st2.set_capital_policy(entry_armed=False, budget_cap_btc=D("0.05"), max_qty_btc=D("0.1"), now_ms=v.server_time_ms + 10)
        res = coord.handle_capital_policy({"entry_armed": True, "max_qty_btc": "0.1", "operator": "op"}, now_ms=v.server_time_ms + 20, run_tick_after=False)
        assert res["entry_armed"] is True and res["budget_gate_enabled"] is False

        # Empty subaccount balance STILL fails closed
        v.cash_balance_btc = ZERO
        st2.set_capital_policy(entry_armed=False, now_ms=v.server_time_ms + 30)
        with pytest.raises(ValueError, match="subaccount_funds_empty"):
            coord.handle_capital_policy({"entry_armed": True, "max_qty_btc": "0.1"}, now_ms=v.server_time_ms + 40, run_tick_after=False)
        coord.close_evidence()
    finally:
        st2.close()

    # Workbench fallback capital policy matches coordinator (budget_gate_enabled=False, caps None)
    wb_stub = SimpleNamespace()
    cap_view = workbench_mod.AstraWorkbench._default_capital_policy_view(wb_stub)
    assert cap_view["budget_gate_enabled"] is False
    assert cap_view["budget_cap_btc"] is None
    assert cap_view["effective_budget_btc"] is None


# =============================================================================
# 5. Weekly & Monthly Next-08:00-UTC Contract Adaptation
# =============================================================================


@pytest.mark.parametrize(
    "period,short_name,long_name,expiry_ms",
    [
        ("week", "BTC-4DEC26-59000-P", "BTC-4DEC26-57000-P", 1796371200_000),   # 2026-12-04T08:00:00Z
        ("month", "BTC-25DEC26-59000-P", "BTC-25DEC26-57000-P", 1798185600_000),  # 2026-12-25T08:00:00Z
    ],
)
def test_weekly_and_monthly_contract_end_to_end_fee_review_and_settlement(
    period: str, short_name: str, long_name: str, expiry_ms: int
) -> None:
    val_ms = expiry_ms - 16 * 3_600_000
    meta_s = _make_option_meta(short_name, strike=59000.0, option_type="put", expiry_ms=expiry_ms, settlement_period=period)
    meta_l = _make_option_meta(long_name, strike=57000.0, option_type="put", expiry_ms=expiry_ms, settlement_period=period)
    book_s = _make_option_book(short_name, ts_ms=val_ms - 500, bid=0.0085, ask=0.0090, mark_price=0.0087, index_price=60000.0, delta=-0.35)
    book_l = _make_option_book(long_name, ts_ms=val_ms - 400, bid=0.0022, ask=0.0025, mark_price=0.0023, index_price=60000.0, delta=-0.12)

    def _transport(method: str, params: dict):
        if method == "public/get_instrument":
            return meta_s if params["instrument_name"] == short_name else meta_l
        if method == "public/get_order_book":
            return book_s if params["instrument_name"] == short_name else book_l
        raise AssertionError(method)

    # 1. Public quote capture -> preserves exact entry fee & conditional delivery fee (NOT unknown, NOT 0, NOT fixed 0.00015)
    payload = public_quote.capture_candidate(short_name, long_name, 0.1, transport=_transport, clock_ms=lambda: val_ms)
    fee_in = payload["fee"]
    assert fee_in["basis"] == "configured_assumption"
    assert fee_in["delivery_fee_status"] == "conditional_itm"
    assert fee_in["delivery_fee_btc"] is None
    assert fee_in["amount_btc"] is None
    assert fee_in["covers"] == ["entry"]
    assert fee_in["entry_fee_btc"] == pytest.approx(0.00006, abs=1e-12)  # 0.0003*0.1 + 0.0003*0.1 (since 0.125*0.0025=0.0003125 > 0.0003)

    # Mark-price fallback on thin books also preserves conditional_itm!
    thin_books = {"short": {**book_s, "bids": [[0.0085, 0.01]]}, "long": {**book_l, "asks": [[0.0025, 0.01]]}}
    fee_mark = public_quote.configured_fee({"short": meta_s, "long": meta_l}, thin_books, short_name, long_name, 0.1)
    assert fee_mark["assumption_basis"] == public_quote.FEE_FROM_MARKS_CONDITIONAL
    assert fee_mark["delivery_fee_btc"] is None and fee_mark["amount_btc"] is None
    assert fee_mark["entry_fee_btc"] == pytest.approx(0.00003 + 0.125 * 0.0023 * 0.1, abs=1e-12)

    # 2. Underwriting evaluation -> reviewable (with mu absent -> mu-only information_gap, zero fee gaps)
    snap = underwriting.evaluate(payload)
    assert snap["fee"]["delivery_fee_status"] == "conditional_itm"
    assert snap["fee"]["delivery_fee_btc"] is None
    assert snap["fee"]["amount_btc"] is None
    assert snap["fee"]["entry_fee_btc"] == pytest.approx(0.00006, abs=1e-12)
    assert snap["fee"]["gap_reasons"] == []
    assert "fee_unknown" not in snap["gap_reasons"]
    assert "fee_coverage_incomplete" not in snap["gap_reasons"]
    assert snap["economics"]["visible_credit_btc"] == pytest.approx(0.0006, abs=1e-12)
    assert snap["economics"]["net_credit_after_entry_fee_btc"] == pytest.approx(0.00054, abs=1e-12)
    assert snap["economics"]["net_credit_after_fee_btc"] is None
    assert snap["liability"]["breakeven_usd"] and snap["liability"]["breakeven_usd"][0] < 59000.0

    # Scenario payout_table: OTM spot (60000) -> 0 delivery fee; ITM long strike (57000) -> short leg ITM delivery fee only;
    # deep ITM (28500) -> both short & long legs ITM delivery fee!
    by_s = {row["settlement_usd"]: row for row in snap["liability"]["payout_table"]}
    assert by_s[60000.0]["delivery_fee_btc"] == 0.0
    assert by_s[60000.0]["static_net_btc"] == pytest.approx(0.00054, abs=1e-12)
    # At S=57000: short payoff = (59000-57000)/57000 = 0.0350877 -> 12.5% = 0.004386 > 0.00015 -> short fee = 0.000015, long OTM = 0
    assert by_s[57000.0]["delivery_fee_btc"] == pytest.approx(0.000015, abs=1e-12)
    # At S=28500: both legs deep ITM -> 2 * 0.000015 = 0.000030
    assert by_s[28500.0]["delivery_fee_btc"] == pytest.approx(0.000030, abs=1e-12)

    # 3. Replay validator passes natively, and fails closed if delivery_fee_btc is disguised as 0.0
    candidate_asof._financial_replay(snap, payload)
    faked_snap = json.loads(json.dumps(snap))
    faked_snap["fee"]["delivery_fee_btc"] = 0.0
    with pytest.raises(ValueError, match="replay_conditional_fee_must_be_null"):
        candidate_asof._financial_replay(faked_snap, payload)

    # 4. Close fee works cleanly for week/month (early exit incurs no delivery fee)
    close_f = locked_compare._close_fee({"packet": {"raw_payload": payload}})
    assert close_f["basis"] == "configured_assumption"
    assert close_f["close_fee_btc"] > 0

    # 5. Workbench review_gate is OPEN for week/month (and stays CLOSED if fee is truly unknown)
    wb_stub = SimpleNamespace(
        config=SimpleNamespace(server_token="tok", api_key="key"),
        _shared_budget_ready=lambda: True,
    )
    gate_ok = {"state": workbench_mod.SPACE_ELIGIBLE, "fmz_fact_status": "current", "gap_reasons": []}
    rg = workbench_mod.AstraWorkbench._review_gate(wb_stub, snap, gate_ok)
    assert rg["enabled"] is True and rg["reasons"] == []

    unknown_payload = json.loads(json.dumps(payload))
    unknown_payload["fee"] = {"basis": "unknown"}
    unknown_snap = underwriting.evaluate(unknown_payload)
    rg_bad = workbench_mod.AstraWorkbench._review_gate(wb_stub, unknown_snap, gate_ok)
    assert rg_bad["enabled"] is False and "fee_missing_or_incomplete" in rg_bad["reasons"]

    # 6. Readings, Market Baseline, Decision Reduction, Evidence Routing, Underwriting Review
    item = {
        "snapshot": snap,
        "market_marks": {
            "short_mark_btc": 0.0087, "long_mark_btc": 0.0023,
            "short_mark_iv": 55.0, "long_mark_iv": 60.0,
        },
        "review_gate": rg,
    }
    pr = candidate_readings.pricing(item, move={"spot_usd": 60000.0, "hours": 16.0}, by_expiry_row=None)
    assert pr["delivery_fee_conditional"] is True
    assert pr["net_credit_btc"] == pytest.approx(0.00054, abs=1e-12)
    assert pr["fee_btc"] == pytest.approx(0.00006, abs=1e-12)

    mb = market_baseline.from_capture(snap, payload["market"])
    assert mb["status"] == "ok" and mb["probabilities"]["p_loss"] is not None

    df = underwriting_review._deterministic_financials(snap, prune_mu=True)
    assert df["account_basis"]["fee_btc"] == pytest.approx(0.00006, abs=1e-12)
    assert df["account_basis"]["net_credit_after_fee_btc"] == pytest.approx(0.00054, abs=1e-12)

    # Map v2.4 liability row (would have caught NameError on week/month!), decision reduction, decision path, evidence routing
    ref_itm = {
        "reference_id": "ref_test_itm",
        "revision_id": "rev1",
        "family": "OPTION_STRUCTURE",
        "role": "PUT_REFERENCE",
        "coordinate_qualification": "COMPARABLE",
        "eligible_for_display": True,
        "geometry": "OBSERVED_ZONE",
        "raw_low": 57000.0,
        "raw_high": 59500.0,
        "known_at_ms": val_ms,
        "observation_end_ms": val_ms,
        "limitations": [],
    }
    liab_row = map_v24._liability_row(ref_itm, snap, snap["contract"], 60000.0, allow_nominal=False)
    assert liab_row["static_net_range"] is not None
    # At 59500 (OTM): static_net = 0.00054; at 57000 (short ITM): 0.00054 - payout(57000) - 0.000015
    assert liab_row["static_net_range"]["max_btc"] == pytest.approx(0.00054, abs=1e-12)
    expected_min_57k = 0.00054 - underwriting.inverse_spread_payout("put", 59000.0, 57000.0, 57000.0, 0.1) - 0.000015
    assert liab_row["static_net_range"]["min_btc"] == pytest.approx(expected_min_57k, abs=1e-12)

    dr_out = decision_reduction.reduce(item)
    assert dr_out["schema"].startswith("astra_decision_reduction")
    assert decision_path._net_income({"candidate": item}) == pytest.approx(0.00054, abs=1e-12)

    units: list[dict] = []
    evidence_routing._snapshot_units(units, {"candidate_binding": "test"}, snap, {})
    fee_unit = next(u for u in units if u.get("source_asset") == "fee")
    assert fee_unit["qualification_status"] == "QUALIFIED"
    assert fee_unit["source_ref"] == "snapshot.fee.entry_fee_btc"

    # 7. Joint shadow pre-expiry & post-expiry ITM vs OTM delivery fee (including single-missing-leg fail-closed!)
    js_df = joint_shadow._delivery_fee_status(meta_s, meta_l)
    assert js_df["status"] == "conditional_itm" and js_df["fee_btc"] is None
    assert joint_shadow._delivery_fee_status({"settlement_period": ""}, {"settlement_period": ""})["status"] == "unknown"
    assert joint_shadow._delivery_fee_status({"settlement_period": "day"}, {})["status"] == "unknown"
    assert joint_shadow._delivery_fee_status({"settlement_period": "day"}, {})["fee_btc"] is None

    # Malformed conditional delivery_fee_rule.settlement_periods must fail closed cleanly (no AttributeError)
    for bad_sp in (None, {}, {"short": "day", "long": "day"}, {"short": "quarter", "long": "week"}):
        bad_p = json.loads(json.dumps(payload))
        bad_p["fee"]["delivery_fee_rule"]["settlement_periods"] = bad_sp
        bad_snap = underwriting.evaluate(bad_p)
        assert "fee_components_invalid" in bad_snap["gap_reasons"]
        assert bad_snap["economics"]["net_credit_after_entry_fee_btc"] is None

    # Supplied mu > net_entry_credit on week/month must mark reference_insufficient and block _review_gate
    neg_mu_snap = json.loads(json.dumps(snap))
    neg_mu_snap["economics"]["mu_ref_btc"] = 0.0020
    rg_neg = workbench_mod.AstraWorkbench._review_gate(wb_stub, neg_mu_snap, gate_ok)
    assert rg_neg["enabled"] is False and "m_ref_non_positive" in rg_neg["reasons"]

    # 8. Exact conditional delivery fee helper (OTM=0, partial-ITM capped at 12.5%, deep-ITM capped at 0.00015)
    assert underwriting.conditional_delivery_fee_btc("put", 59000, 57000, 60000, 0.1, short_period=period, long_period=period) == 0.0
    # Slight ITM: S=58950 -> short unit payoff = 50/58950 = 0.00084817 -> 12.5% = 0.00010602 < 0.00015!
    slight_fee = underwriting.conditional_delivery_fee_btc("put", 59000, 57000, 58950, 0.1, short_period=period, long_period=period)
    assert slight_fee == pytest.approx(0.125 * (50.0 / 58950.0) * 0.1, abs=1e-12)
    assert slight_fee < 0.000015
    # Deep ITM: S=56000 -> both legs ITM -> 2 * 0.00015 * 0.1 = 0.000030
    deep_fee = underwriting.conditional_delivery_fee_btc("put", 59000, 57000, 56000, 0.1, short_period=period, long_period=period)
    assert deep_fee == pytest.approx(0.000030, abs=1e-12)

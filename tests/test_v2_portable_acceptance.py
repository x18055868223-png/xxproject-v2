"""Self-contained portable acceptance suite for Final Closure Check (Areas 1-5).

Zero dependency on local scratch artifacts or other test modules; safe to port directly to V2.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from deploy.xxproject_server import build_release, deploy_release  # noqa: E402
from tools import astra_exec_contracts_v1 as contracts  # noqa: E402
from tools import astra_exec_store_v1 as store_mod  # noqa: E402
from tools import astra_execution_coordinator_v1 as coord_mod  # noqa: E402
from tools import astra_locked_candidate_store_v1 as locked_store  # noqa: E402
from tools import astra_player_dossier_v1 as dossier  # noqa: E402
from tools import astra_player_review_v1 as review  # noqa: E402
from tools import astra_player_tracking_v13 as tracking  # noqa: E402
from tools import astra_underwriting_discovery_v20 as discovery  # noqa: E402
from tools import astra_underwriting_public_quote_v20 as public_quote  # noqa: E402
from tools import astra_workbench_v20 as workbench  # noqa: E402

D = Decimal
T0 = 1_796_083_200_000  # 2026-12-01T00:00:00Z
MINUTE = 60_000
DAY = 86_400_000


class _PortableStubAdapter:
    """Minimal deterministic ExchangeAdapter stub implementing coordinator reads cleanly."""

    def __init__(self, *, now_ms: int = T0, tx_logs_complete: bool = True) -> None:
        self.now_ms = int(now_ms)
        self.tx_logs_complete = tx_logs_complete
        self.tx_logs: list[contracts.TxLogEntry] = []
        self.positions: tuple[contracts.ExchangePosition, ...] = ()
        self.open_orders: tuple[contracts.ExchangeOrder, ...] = ()
        self.short_book: contracts.BookQuote | None = None
        self.long_book: contracts.BookQuote | None = None
        self.short_spec: contracts.InstrumentSpec | None = None
        self.long_spec: contracts.InstrumentSpec | None = None
        self.fetch_calls: list[dict[str, Any]] = []
        self.dcod_disabled = False

    def disable_cancel_on_disconnect(self) -> None:
        self.dcod_disabled = True

    def get_cancel_on_disconnect(self) -> dict[str, Any]:
        return {"scope": "account", "enabled": False}

    def fetch_facts(
        self,
        short_instrument: str,
        long_instrument: str,
        *,
        need_tx_logs: bool = False,
        episode_start_ms: int | None = None,
    ) -> contracts.ExchangeFacts:
        self.fetch_calls.append(
            {
                "short": short_instrument,
                "long": long_instrument,
                "now_ms": self.now_ms,
                "need_tx_logs": need_tx_logs,
                "episode_start_ms": episode_start_ms,
            }
        )
        tx = tuple(self.tx_logs) if need_tx_logs else ()
        return contracts.ExchangeFacts(
            asof_ms=self.now_ms,
            server_time_ms=self.now_ms,
            spot_usd=D("100000"),
            equity_btc=D("1.0"),
            available_funds_btc=D("0.9"),
            initial_margin_btc=D("0.05"),
            maintenance_margin_btc=D("0.03"),
            positions=self.positions,
            open_orders=self.open_orders,
            open_orders_complete=True,
            history_complete=True,
            recent_orders_by_label={},
            recent_trades=(),
            tx_logs=tx,
            tx_logs_complete=self.tx_logs_complete if need_tx_logs else False,
            short_book=self.short_book,
            long_book=self.long_book,
            short_spec=self.short_spec,
            long_spec=self.long_spec,
            subaccount_id="sub-v2",
            portfolio_margining_enabled=False,
            margin_model="SM",
            balance_btc=D("1.0"),
        )


def _seed_settled_episode(
    st: store_mod.ExecutionStore,
    *,
    ep_id: str,
    hand_id: str,
    created_ms: int,
    settled_ms: int,
    terminal_outcome: str,
    with_ep_fill: bool,
    held_to_expiry: bool = False,
    dossier_id: str = "Deribit_BTC_20261202T080000Z",
) -> contracts.EpisodeState:
    ep = contracts.EpisodeState(
        episode_id=ep_id,
        env="live",
        subaccount_id="sub-v2",
        dossier_id=dossier_id,
        hand_id=hand_id,
        p5_episode_id=f"p5_{ep_id}",
        side="put",
        short_instrument="BTC-2DEC26-97000-P",
        long_instrument="BTC-2DEC26-95000-P",
        short_strike_usd=D("97000"),
        long_strike_usd=D("95000"),
        expiry_ms=(settled_ms - 500) if held_to_expiry else (created_ms + 3_600_000),
        contract_hash=f"ch_{ep_id}",
        phase=contracts.LifecyclePhase.ENTRY,
        created_at_ms=created_ms,
        decided_at_ms=created_ms - 10_000,
        link_recorded_at_ms=created_ms - 5_000,
    )
    st.create_episode(ep)
    if with_ep_fill:
        trades = [
            contracts.VenueTrade(
                trade_id=f"tr_ep_{ep_id}",
                order_id=f"ord_ep_{ep_id}",
                label=contracts.make_order_label("live", ep_id, "EP", 1),
                instrument_name=ep.long_instrument,
                direction="buy",
                amount=D("0.1"),
                price=D("0.0020"),
                fee=D("0.000003"),
                fee_currency="BTC",
                timestamp_ms=created_ms + 1_000,
                liquidity="T",
            ),
        ]
        txs = [
            contracts.TxLogEntry(
                id=int(hashlib.sha256(f"{ep_id}:ep".encode()).hexdigest()[:8], 16),
                type="trade",
                instrument_name=ep.long_instrument,
                timestamp_ms=created_ms + 1_050,
                amount=D("0.1"),
                price=D("0.0020"),
                cashflow=D("-0.0002"),
                change=D("-0.000203"),
                commission=D("0.000003"),
                currency="BTC",
                trade_id=f"tr_ep_{ep_id}",
                order_id=f"ord_ep_{ep_id}",
            ),
        ]
        if held_to_expiry:
            trades.append(
                contracts.VenueTrade(
                    trade_id=f"tr_es_{ep_id}",
                    order_id=f"ord_es_{ep_id}",
                    label=contracts.make_order_label("live", ep_id, "ES", 2),
                    instrument_name=ep.short_instrument,
                    direction="sell",
                    amount=D("0.1"),
                    price=D("0.0070"),
                    fee=D("0.000003"),
                    fee_currency="BTC",
                    timestamp_ms=created_ms + 2_000,
                    liquidity="T",
                )
            )
            txs.append(
                contracts.TxLogEntry(
                    id=int(hashlib.sha256(f"{ep_id}:es".encode()).hexdigest()[:8], 16),
                    type="trade",
                    instrument_name=ep.short_instrument,
                    timestamp_ms=created_ms + 2_050,
                    amount=D("0.1"),
                    price=D("0.0070"),
                    cashflow=D("0.0007"),
                    change=D("0.000697"),
                    commission=D("0.000003"),
                    currency="BTC",
                    trade_id=f"tr_es_{ep_id}",
                    order_id=f"ord_es_{ep_id}",
                )
            )
        else:
            trades.append(
                contracts.VenueTrade(
                    trade_id=f"tr_lx_{ep_id}",
                    order_id=f"ord_lx_{ep_id}",
                    label=contracts.make_order_label("live", ep_id, "LX", 2),
                    instrument_name=ep.long_instrument,
                    direction="sell",
                    amount=D("0.1"),
                    price=D("0.0025"),
                    fee=D("0.000003"),
                    fee_currency="BTC",
                    timestamp_ms=created_ms + 2_000,
                    liquidity="T",
                )
            )
            txs.append(
                contracts.TxLogEntry(
                    id=int(hashlib.sha256(f"{ep_id}:lx".encode()).hexdigest()[:8], 16),
                    type="trade",
                    instrument_name=ep.long_instrument,
                    timestamp_ms=created_ms + 2_050,
                    amount=D("0.1"),
                    price=D("0.0025"),
                    cashflow=D("0.00025"),
                    change=D("0.000247"),
                    commission=D("0.000003"),
                    currency="BTC",
                    trade_id=f"tr_lx_{ep_id}",
                    order_id=f"ord_lx_{ep_id}",
                )
            )
        st.ingest_order_trades(ep, trades, subaccount_id="sub-v2", now_ms=created_ms + 2_000)
        st.ingest_facts_events(
            ep,
            contracts.ExchangeFacts(
                asof_ms=created_ms + 2_500,
                server_time_ms=created_ms + 2_500,
                spot_usd=D("100000"),
                equity_btc=D("1"),
                available_funds_btc=D("1"),
                initial_margin_btc=D("0"),
                maintenance_margin_btc=D("0"),
                positions=(),
                open_orders=(),
                open_orders_complete=True,
                history_complete=True,
                recent_orders_by_label={},
                recent_trades=(),
                tx_logs=tuple(txs),
                short_book=None,
                long_book=None,
                short_spec=None,
                long_spec=None,
                subaccount_id="sub-v2",
                tx_logs_complete=True,
            ),
            now_ms=created_ms + 2_500,
        )
    ep2 = st.get_episode(ep_id)
    assert ep2 is not None
    st.apply_episode_patch(
        ep_id,
        replace(
            ep2,
            phase=contracts.LifecyclePhase.CASHFLOW_SETTLED,
            short_liability_cleared=True,
            inventory_cleared=True,
            cashflow_settled=True,
            terminal_outcome=terminal_outcome,
        ),
        now_ms=settled_ms,
    )
    out = st.get_episode(ep_id)
    assert out is not None
    return out


def _make_standalone_workbench(tmp_path: Path, now_ms: int = 1_790_323_200_000) -> tuple[workbench.AstraWorkbench, dict[str, Any], list[int]]:
    clk = [now_ms]
    exp_ts = now_ms + DAY

    def _inst(name: str, side: str, strike: int) -> dict[str, Any]:
        return {
            "instrument_name": name,
            "kind": "option",
            "base_currency": "BTC",
            "settlement_currency": "BTC",
            "quote_currency": "BTC",
            "counter_currency": "USD",
            "price_index": "btc_usd",
            "instrument_type": "reversed",
            "option_type": side,
            "state": "open",
            "expiration_timestamp": exp_ts,
            "contract_size": 1,
            "strike": strike,
            "min_trade_amount": 0.1,
            "settlement_period": "day",
            "taker_commission": 0.0,
            "greeks": {"delta": -0.35 if side == "put" else 0.35},
            "delta_observed_at_ms": clk[0] - 1000,
        }

    day_lbl = datetime.fromtimestamp(exp_ts / 1000, tz=timezone.utc).strftime("%d%b%y").upper().lstrip("0")
    insts = [
        _inst(f"BTC-{day_lbl}-97000-P", "put", 97_000),
        _inst(f"BTC-{day_lbl}-95000-P", "put", 95_000),
        _inst(f"BTC-{day_lbl}-103000-C", "call", 103_000),
        _inst(f"BTC-{day_lbl}-105000-C", "call", 105_000),
    ]

    def _disc(*, now_ms: int) -> dict[str, Any]:
        return discovery.discover(insts, 100_000, now_ms, quantity_btc=1.0, width_usd=2000.0)

    def _qcap(s_inst: str, l_inst: str, qty: float, *, now_ms: int) -> dict[str, Any]:
        metas = {r["instrument_name"]: r for r in insts}

        def fetch(path: str, params: dict[str, Any]) -> dict[str, Any]:
            nm = params["instrument_name"]
            if path == "public/get_instrument":
                return dict(metas[nm])
            bid, ask = (0.007, 0.008) if nm == s_inst else (0.002, 0.003)
            return {
                "instrument_name": nm,
                "state": "open",
                "timestamp": now_ms,
                "index_price": 100_000,
                "bids": [[bid, 1.0]],
                "asks": [[ask, 1.0]],
            }

        return public_quote.capture_candidate(s_inst, l_inst, qty, transport=fetch, clock_ms=lambda: now_ms)

    snap_path = tmp_path / "fmz.jsonl"
    fmz_row = {
        "schema_name": "EvaluationSnapshot",
        "schema_version": "1.6.2",
        "decision": {
            "ts_ms": now_ms - 1000,
            "demo_version": "2.0.0",
            "symbol": "BTC",
            "runtime_facts": {
                "runtime_mode": "live_public_read_only",
                "current_price": 100_000,
                "current_price_source": "binance_spot",
                "current_price_observed_ms": now_ms - 1500,
            },
        },
        "factor_snapshot": {
            "anchor": {"effective_flip_point": 99_000, "anchor_gravity_ref_score": 70},
            "flow": {"direction": "NEUTRAL", "tmv_blend": 0.0},
            "gamma_regime": {"regime": "POSITIVE_GAMMA_PINNING", "net_gamma_notional": 1.0},
            "neutral_repair_signal": {"state": "IDLE", "is_active": False},
            "space_gate": {
                "state": "STRUCTURE_ELIGIBLE",
                "observed_at_ms": now_ms - 1000,
                "since_ts_ms": now_ms - 60_000,
                "previous_state": "STRUCTURE_BLOCKED",
                "last_transition_ts_ms": now_ms - 60_000,
                "reason_codes": [],
                "anchor": {"state": "Valid", "ok": True, "score": 70.0, "source": "anchor"},
                "net_gamma": {
                    "ok": True,
                    "valid": True,
                    "transition": False,
                    "conflict": False,
                    "value": 123.0,
                    "unit": "USD",
                    "sign": "POSITIVE",
                    "source": "gex",
                    "source_ts_ms": now_ms - 500,
                },
            },
        },
    }
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    snap_path.write_text(json.dumps(fmz_row) + "\n", encoding="utf-8")
    cfg = workbench.WorkbenchConfig(
        snapshots_jsonl=snap_path,
        state_dir=tmp_path / "wb_state",
        server_token="v2-tok",
    )
    wb = workbench.AstraWorkbench(
        cfg,
        discovery_capture=_disc,
        quote_capture=_qcap,
        clock_ms=lambda: clk[0],
    )
    view = wb.refresh(now_ms=clk[0], record_daily=False)
    snap0 = view["candidates"][0]["snapshot"]
    pt0 = wb._lockable_points[snap0["snapshot_id"]]
    return wb, pt0, clk


def _distinct_points_across_waves(tmp_path: Path, count: int = 4) -> tuple[workbench.AstraWorkbench, list[dict[str, Any]], int]:
    """Capture `count` distinct contract-key points (PUT+CALL across staggered days) without bypassing packet replay."""
    base_wb, pt0, clk = _make_standalone_workbench(tmp_path / "base")
    pts: list[dict[str, Any]] = []
    # Base wb has 2 distinct contract keys (put + call) for day 0; generate extra waves for distinct expiry dates
    view0 = base_wb.refresh(now_ms=clk[0], record_daily=False)
    for cand in view0["candidates"]:
        snap = cand["snapshot"]
        if isinstance(snap, dict):
            pts.append(base_wb._lockable_points[snap["snapshot_id"]])
    wave = 1
    while len(pts) < count:
        w_wb, _, w_clk = _make_standalone_workbench(tmp_path / f"w_{wave}", now_ms=clk[0] + wave * DAY)
        vw = w_wb.refresh(now_ms=w_clk[0], record_daily=False)
        for cand in vw["candidates"]:
            snap = cand["snapshot"]
            if isinstance(snap, dict):
                pts.append(w_wb._lockable_points[snap["snapshot_id"]])
        wave += 1
    return base_wb, pts[:count], clk[0]


# ---------------------------------------------------------------------------
# Area 1: Late Economic TX_LOG Boundaries
# ---------------------------------------------------------------------------

def test_area1_aborted_zero_fill_does_not_shadow_filled_settled_late_tx(tmp_path: Path) -> None:
    st = store_mod.ExecutionStore(tmp_path / "exec.sqlite3")
    adp = _PortableStubAdapter(now_ms=T0)
    dos_root = tmp_path / "dos"
    coord = coord_mod.ExecutionCoordinator(
        mode="LIVE",
        env_tag="live",
        subaccount_id="sub-v2",
        store=st,
        adapter=adp,
        status_path=tmp_path / "public_status.json",
        dossier_root=dos_root,
    )
    coord.startup_init(now_ms=T0)

    filled_ep = _seed_settled_episode(
        st, ep_id="ep_filled_1", hand_id="hand_" + "a" * 20, created_ms=T0 + 1_000,
        settled_ms=T0 + 10_000, terminal_outcome="EXPIRY_SETTLED", with_ep_fill=True, held_to_expiry=True,
    )
    _seed_settled_episode(
        st, ep_id="ep_zero_2", hand_id="hand_" + "b" * 20, created_ms=T0 + 20_000,
        settled_ms=T0 + 30_000, terminal_outcome="ABORTED_ZERO_FILL", with_ep_fill=False,
    )

    adp.tx_logs.append(
        contracts.TxLogEntry(
            id=9901,
            type="expiry",
            instrument_name=filled_ep.long_instrument,
            timestamp_ms=T0 + 11_000,
            amount=D("0.1"),
            price=None,
            cashflow=D("0.0008"),
            change=D("0.00079"),
            commission=D("0.00001"),
            currency="BTC",
        )
    )
    adp.now_ms = T0 + 120_000
    coord.run_tick(now_ms=T0 + 120_000)
    evs = st.get_venue_events(filled_ep.episode_id)
    assert any(ev["event_type"] == "TX_LOG" and ev["tx_log_id"] == 9901 for ev in evs)
    st.close()


def test_area1_downtime_over_2h_catchup_once_with_persisted_state(tmp_path: Path) -> None:
    st = store_mod.ExecutionStore(tmp_path / "exec.sqlite3")
    adp = _PortableStubAdapter(now_ms=T0)
    coord = coord_mod.ExecutionCoordinator(
        mode="LIVE",
        env_tag="live",
        subaccount_id="sub-v2",
        store=st,
        adapter=adp,
        status_path=tmp_path / "public_status.json",
        dossier_root=tmp_path / "dos",
    )
    coord.startup_init(now_ms=T0)
    ep = _seed_settled_episode(
        st, ep_id="ep_down", hand_id="hand_" + "c" * 20, created_ms=T0 + 1_000,
        settled_ms=T0 + 10_000, terminal_outcome="EXPIRY_SETTLED", with_ep_fill=True, held_to_expiry=True,
    )
    st.close()

    # Simulate process down across the entire 2h window -> restart at settled_ms + 3h (< 48h lookback)
    t_resume = T0 + 10_000 + 3 * 3_600_000
    st2 = store_mod.ExecutionStore(tmp_path / "exec.sqlite3")
    adp2 = _PortableStubAdapter(now_ms=t_resume)
    adp2.tx_logs.append(
        contracts.TxLogEntry(
            id=9902,
            type="delivery",
            instrument_name="BTC-2DEC26",
            timestamp_ms=T0 + 10_000 + 2 * 3_600_000 + 120_000,
            amount=D("0.1"),
            price=None,
            cashflow=D("0.0011"),
            change=D("0.00109"),
            commission=D("0.00001"),
            currency="BTC",
        )
    )
    coord2 = coord_mod.ExecutionCoordinator(
        mode="LIVE",
        env_tag="live",
        subaccount_id="sub-v2",
        store=st2,
        adapter=adp2,
        status_path=tmp_path / "public_status.json",
        dossier_root=tmp_path / "dos",
    )
    coord2.startup_init(now_ms=t_resume)
    coord2.run_tick(now_ms=t_resume)
    assert any(c["need_tx_logs"] for c in adp2.fetch_calls)
    assert any(ev["tx_log_id"] == 9902 for ev in st2.get_venue_events(ep.episode_id))
    assert st2.get_post_settle_tx_reconciled_ms()[ep.episode_id] == t_resume

    # Subsequent tick and subsequent restart MUST NOT re-poll TX logs redundantly
    adp2.fetch_calls.clear()
    coord2.run_tick(now_ms=t_resume + 60_000)
    assert all(not c["need_tx_logs"] for c in adp2.fetch_calls)
    st2.close()


def test_area1_active_overlapping_episode_ingests_prev_settled_late_tx(tmp_path: Path) -> None:
    st = store_mod.ExecutionStore(tmp_path / "exec.sqlite3")
    prev_ep = _seed_settled_episode(
        st, ep_id="ep_prev", hand_id="hand_" + "d" * 20, created_ms=T0 + 1_000,
        settled_ms=T0 + 10_000, terminal_outcome="EXPIRY_SETTLED", with_ep_fill=True, held_to_expiry=True,
    )
    active_ep = contracts.EpisodeState(
        episode_id="ep_act",
        env="live",
        subaccount_id="sub-v2",
        dossier_id="Deribit_BTC_20261202T080000Z",
        hand_id="hand_" + "e" * 20,
        p5_episode_id="p5_act",
        side="put",
        short_instrument="BTC-3DEC26-97000-P",
        long_instrument="BTC-3DEC26-95000-P",
        short_strike_usd=D("97000"),
        long_strike_usd=D("95000"),
        expiry_ms=T0 + DAY,
        contract_hash="ch_act",
        phase=contracts.LifecyclePhase.ENTRY,
        created_at_ms=T0 + 20_000,
        decided_at_ms=T0 + 15_000,
        link_recorded_at_ms=T0 + 18_000,
    )
    st.create_episode(active_ep)
    # Minimal hand P5 dossier files so coordinator evaluate_step sees active hand cleanly
    hand_dir = tmp_path / "dos" / "dossiers" / active_ep.dossier_id / "hands" / active_ep.hand_id
    ep_dir = tmp_path / "dos" / "dossiers" / active_ep.dossier_id / "episodes" / active_ep.p5_episode_id
    (hand_dir / "tracking").mkdir(parents=True, exist_ok=True)
    ep_dir.mkdir(parents=True, exist_ok=True)

    adp = _PortableStubAdapter(now_ms=T0 + 120_000)
    adp.tx_logs.append(
        contracts.TxLogEntry(
            id=9903,
            type="delivery",
            instrument_name="BTC-2DEC26",
            timestamp_ms=T0 + 11_000,
            amount=D("0.1"),
            price=None,
            cashflow=D("-0.0004"),
            change=D("-0.00041"),
            commission=D("0.00001"),
            currency="BTC",
        )
    )
    coord = coord_mod.ExecutionCoordinator(
        mode="LIVE",
        env_tag="live",
        subaccount_id="sub-v2",
        store=st,
        adapter=adp,
        status_path=tmp_path / "public_status.json",
        dossier_root=tmp_path / "dos",
    )
    safe_starts: list[int | None] = []
    orig_safe = coord._fetch_facts_safe

    def _spy_safe(*a, **kw):
        safe_starts.append(kw.get("episode_start_ms"))
        return orig_safe(*a, **kw)

    coord._fetch_facts_safe = _spy_safe  # type: ignore[method-assign]
    coord.startup_init(now_ms=T0 + 120_000)
    coord.run_tick(now_ms=T0 + 120_000)
    assert any(c["need_tx_logs"] for c in adp.fetch_calls)
    assert any(s is not None and s <= prev_ep.created_at_ms for s in safe_starts)
    assert any(ev["tx_log_id"] == 9903 for ev in st.get_venue_events(prev_ep.episode_id))
    st.close()


def test_area1_noop_ingest_does_not_bump_settled_state_version(tmp_path: Path) -> None:
    st = store_mod.ExecutionStore(tmp_path / "exec.sqlite3")
    ep = _seed_settled_episode(
        st, ep_id="ep_noop", hand_id="hand_" + "f" * 20, created_ms=T0 + 1_000,
        settled_ms=T0 + 10_000, terminal_outcome="EXPIRY_SETTLED", with_ep_fill=True,
    )
    v_before = st.settled_state_version()
    noop_facts = _PortableStubAdapter(now_ms=T0 + 20_000).fetch_facts(
        ep.short_instrument, ep.long_instrument, need_tx_logs=True
    )
    inserted = st.ingest_facts_events(ep, noop_facts, now_ms=T0 + 20_000)
    assert inserted == 0
    assert st.settled_state_version() == v_before
    st.close()


# ---------------------------------------------------------------------------
# Area 2: Overlap Capacity, Pre-Compact Peak & Consumer Outage Recovery
# ---------------------------------------------------------------------------

def test_area2_four_way_overlap_and_consumer_outage_precompact_peaks_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "fsync", lambda _fd: None)
    wb, pts_4, t_wb = _distinct_points_across_waves(tmp_path, count=4)
    wb.config.locked_max_active = 4
    wb.config.locked_max_episodes = 64
    wb.config.locked_max_samples = 3000
    wb.config.shadow_dossier_root = tmp_path / "dos"
    wb.config.exec_status_path = tmp_path / "public_status.json"
    wb.locked_candidates = locked_store.LockedCandidateStore(
        wb.config.state_dir / "locked_candidates",
        max_active=4,
        max_episodes=64,
        max_samples=3000,
    )

    ep_ids: list[str] = []
    hand_dirs: list[Path] = []
    did = "Deribit_BTC_20260926T080000Z"
    exp_ts = t_wb + DAY
    lock_now = t_wb + 2 * DAY
    wb.clock_ms = lambda: lock_now  # type: ignore[method-assign]
    for i in range(4):
        pt_i = pts_4[i]
        hid = f"hand_{i:024x}"
        hand = wb.config.shadow_dossier_root / "dossiers" / did / "hands" / hid
        origin = {
            "dossier_id": did,
            "hand_id": hid,
            "dossier_episode_id": f"ep_{i}",
            "request_key": f"rk_ov_{i}",
            "decided_at_ms": lock_now - 1000,
            "decision_index_usd": 100_000.0,
        }
        res = wb.locked_candidates.lock(
            {**pt_i, "recorded_at_ms": lock_now}, request_key=f"rk_ov_{i}", now_ms=lock_now, shadow_origin=origin
        )
        ep_id = res["episode"]["episode_id"]
        ep_ids.append(ep_id)
        hand_dirs.append(hand)
        t0_pt = wb.locked_candidates.read_point(res["episode"]["t0_baseline_point_id"])
        t0_b = dossier.encode(t0_pt)
        dossier.write(hand / "expected.json", dossier.encode({"dossier_id": did, "hand_id": hid, "sample": "SCHEDULED", "expiry_ms": exp_ts, "scheduled_at_ms": lock_now, "recorded_at_ms": lock_now}))
        dossier.write(hand / "tracking" / "t0" / "point.json", t0_b)
        dossier.write(
            hand / "tracking" / "link.json",
            dossier.encode(
                {
                    "state": "SHADOW_LOCK_CREATED",
                    "execution_allowed": False,
                    "recorded_at_ms": lock_now,
                    "t0_sha256": dossier.sha(t0_b),
                    "t0": tracking.tracker_t0(origin, res["episode"], t0_pt),
                    "origin": origin,
                }
            ),
            replace=True,
        )

    # Bulk-fill 390 pts/ep (1564 total) with real .json.gz disk writes + exact incremental byte tracking, then measure unpatched >1500pt tail
    store_obj = wb.locked_candidates
    base_bytes = store_obj._total_bytes()
    added_bytes = [0]
    mem_state = [store_obj._read_state_unlocked()]
    series_rows_by_ep: dict[str, list[dict[str, Any]]] = {ep_id: [] for ep_id in ep_ids}
    orig_total = store_obj._total_bytes
    orig_read = store_obj._read_state_unlocked
    orig_save = store_obj._save_state_with_budget_unlocked
    orig_ensure = store_obj._ensure_point_file
    monkeypatch.setattr(store_obj, "_total_bytes", lambda: base_bytes + added_bytes[0])
    monkeypatch.setattr(store_obj, "_read_state_unlocked", lambda: mem_state[0])

    def _fast_save(state_arg, *, extra_point_bytes):
        store_obj._check_total_budget(locked_store._state_bytes(state_arg), extra_point_bytes)
        mem_state[0] = dict(state_arg)

    def _fast_ensure(checked, write_plan=None):
        p = store_obj._point_path(checked["point_id"])
        if p.exists():
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        gz = (write_plan or {}).get("gz") or checked["gz"]
        p.write_bytes(gz)
        added_bytes[0] += len(gz)

    orig_replay = locked_store.packets.replay_packet
    _rp_cache: dict[str, dict[str, Any]] = {}

    def _fast_replay(pkt):
        k = pkt.get("packet_hash") or id(pkt)
        if k not in _rp_cache:
            _rp_cache[k] = orig_replay(pkt)
        return _rp_cache[k]

    monkeypatch.setattr(locked_store.packets, "replay_packet", _fast_replay)
    monkeypatch.setattr(store_obj, "_save_state_with_budget_unlocked", _fast_save)
    monkeypatch.setattr(store_obj, "_ensure_point_file", _fast_ensure)
    try:
        for step in range(1, 391):
            ts = lock_now + step * 60_000
            for idx, ep_id in enumerate(ep_ids):
                ap = store_obj.append(ep_id, {**pts_4[idx], "recorded_at_ms": ts}, now_ms=ts)
                assert ap["status"] == locked_store.ACTIVE
                series_rows_by_ep[ep_id].append({
                    "point_id": ap["point_id"], "step": None, "recorded_at_ms": ts,
                    "metrics": {"metrics_version": workbench.locked_compare.SERIES_METRICS_VERSION},
                })
    finally:
        monkeypatch.setattr(locked_store.packets, "replay_packet", orig_replay)
        monkeypatch.setattr(store_obj, "_total_bytes", orig_total)
        monkeypatch.setattr(store_obj, "_read_state_unlocked", orig_read)
        monkeypatch.setattr(store_obj, "_save_state_with_budget_unlocked", orig_save)
        monkeypatch.setattr(store_obj, "_ensure_point_file", orig_ensure)
        locked_store._atomic_write_bytes(store_obj.index_path, locked_store._state_bytes(mem_state[0]))

    for ep_id, rows in series_rows_by_ep.items():
        store_obj.append_series(ep_id, rows)

    # Real completely UNPATCHED appends while >1,500 points sit hot on disk
    for step in range(391, 401):
        ts = lock_now + step * 60_000
        for idx, ep_id in enumerate(ep_ids):
            t_ap0 = time.perf_counter()
            ap = store_obj.append(ep_id, {**pts_4[idx], "recorded_at_ms": ts}, now_ms=ts)
            dt_ms = (time.perf_counter() - t_ap0) * 1000.0
            assert ap["status"] == locked_store.ACTIVE
            assert dt_ms < 2500.0
            store_obj.append_series(
                ep_id,
                [{"point_id": ap["point_id"], "step": None, "recorded_at_ms": ts, "metrics": {"metrics_version": workbench.locked_compare.SERIES_METRICS_VERSION}}],
            )

    pre_state = wb.locked_candidates._read_state()
    pre_hot_pts = wb.locked_candidates._point_count(pre_state, include_cold=False)
    pre_hot_eps = sum(1 for r in wb.locked_candidates.list() if not isinstance(r.get("cold_archived_at_ms"), int))
    assert pre_hot_eps == 4
    assert pre_hot_pts > 1500

    # End 3 of 4 episodes without archiving (consumer outage!): compact MUST NOT lose unarchived trajectories
    for idx in range(3):
        wb.locked_candidates.stop(ep_ids[idx], now_ms=lock_now + 500 * 60_000, stop_reason="consumer_outage_test")
    t_compact = lock_now + 500 * 60_000
    wb.clock_ms = lambda: t_compact  # type: ignore[method-assign]
    wb.config.exec_status_path.write_text(json.dumps({"generated_at_ms": t_compact, "facts_asof_ms": t_compact, "health": "OK", "mode": "LIVE", "active_episode": None, "history_episodes": []}), encoding="utf-8")
    wb.compact_locked(t_compact)
    mid_eps = {r["episode_id"]: r for r in wb.locked_candidates.list()}
    for idx in range(3):
        assert mid_eps[ep_ids[idx]].get("cold_archived_at_ms") is None

    # Consumer recovers -> real live_settlement archive lands -> compact now seals & cold-archives cleanly with 100% trajectory preserved
    t_rec = lock_now + 600 * 60_000
    wb.clock_ms = lambda: t_rec  # type: ignore[method-assign]
    wb.config.exec_status_path.write_text(json.dumps({"generated_at_ms": t_rec, "facts_asof_ms": t_rec, "health": "OK", "mode": "LIVE", "active_episode": None, "history_episodes": []}), encoding="utf-8")
    for idx in range(3):
        dossier.write(hand_dirs[idx] / "tracking" / "live_settlement.json", dossier.encode({
            "schema": "live_execution_archive@1", "exec_episode_id": f"exec_ov_{idx}", "dossier_id": did,
            "hand_id": f"hand_{idx:024x}", "p5_episode_id": f"ep_{idx}", "mode": "LIVE",
            "actual_exit_reason": "NATURAL_EXPIRY_SETTLED", "realized_pnl_btc": "0.0005", "settled_at_ms": t_rec,
        }))
    wb.compact_locked(t_rec)
    post_eps = {r["episode_id"]: r for r in wb.locked_candidates.list()}
    assert all(isinstance(post_eps[ep_ids[idx]].get("cold_archived_at_ms"), int) for idx in range(3))
    assert post_eps[ep_ids[3]].get("cold_archived_at_ms") is None


# ---------------------------------------------------------------------------
# Area 3: Revision Crash-Recovery, Summary/Trade Consistency & Non-Union Rejects
# ---------------------------------------------------------------------------

def test_area3_revision_partial_crash_recovers_missing_events_and_manifest(tmp_path: Path) -> None:
    d = dossier.Dossiers(tmp_path / "dos", clock=lambda: T0 + 20_000)
    exp_ms = T0 + DAY
    folder = d.path(exp_ms)
    hid = "hand_" + "1" * 24
    hand = folder / "hands" / hid
    ep_dir = folder / "episodes" / "episode_0001"
    (hand / "tracking").mkdir(parents=True, exist_ok=True)
    (ep_dir / "events").mkdir(parents=True, exist_ok=True)
    exp_doc = {"dossier_id": folder.name, "hand_id": hid, "sample": "SCHEDULED", "expiry_ms": exp_ms, "plan": None, "scheduled_at_ms": T0, "reference": T0}
    dossier.write(hand / "expected.json", dossier.encode(exp_doc))
    dossier.write(ep_dir / "episode.json", dossier.encode({"episode_id": ep_dir.name, "hand_id": hid, "recorded_at_ms": T0}))
    dossier.write(ep_dir / "condition.json", dossier.encode({"condition": "ok", "entry_at_ms": T0, "expiry_ms": exp_ms}))
    dossier.write(hand / "tracking" / "link.json", dossier.encode({
        "state": "SHADOW_LOCK_CREATED", "execution_allowed": False, "recorded_at_ms": T0,
        "t0": {"tracker_episode_id": "lce_1"}, "origin": {"dossier_id": folder.name, "hand_id": hid, "dossier_episode_id": ep_dir.name},
    }))

    ledger_path = tmp_path / "settled_ledger.json"
    ep_item_v1 = {
        "episode_id": "ep_exec_rev", "hand_id": hid, "dossier_id": folder.name, "p5_episode_id": ep_dir.name,
        "mode": "LIVE", "actual_exit_reason": "NATURAL_EXPIRY_SETTLED", "terminal_outcome": "EXPIRY_SETTLED",
        "phase": "CASHFLOW_SETTLED", "realized_pnl_btc": "0.0010", "actual_fees_btc": "0.0001",
        "settlement_pnl_btc": "0", "cashflow_btc": "0.0010", "ep_filled_btc": "0.1", "es_filled_btc": "0.1",
        "matched_qty_btc": "0.1", "matched_net_credit_btc": "0.0020", "trades_missing_tx_log_count": 0,
        "short_liability_cleared": True, "inventory_cleared": True, "cashflow_settled": True, "updated_at_ms": T0 + 5_000,
        "ledger": {"trades": [{"trade_id": "t1"}], "two_stage_settlement": {"stage": 1}},
    }
    ledger_path.write_text(json.dumps({"schema": "astra_exec_settled_ledger@1.0.0", "episodes": [ep_item_v1]}), encoding="utf-8")
    tracking.archive_settled_live_executions(d, ledger_path)

    # Apply a late revision, then simulate partial crash by deleting ONLY the revision event & stale manifest/summary
    ep_item_v2 = {**ep_item_v1, "realized_pnl_btc": "0.0014", "settlement_pnl_btc": "0.0004", "cashflow_btc": "0.0014", "updated_at_ms": T0 + 15_000}
    ledger_path.write_text(json.dumps({"schema": "astra_exec_settled_ledger@1.0.0", "episodes": [ep_item_v2]}), encoding="utf-8")
    tracking.archive_settled_live_executions(d, ledger_path)
    rev_ev = ep_dir / "events" / "live_rev_ep_exec_rev_0001.json"
    assert rev_ev.is_file()
    rev_ev.unlink()
    man = dossier.read(folder / "manifest.json")
    man.pop("live_archived_revisions", None)
    dossier.write(folder / "manifest.json", dossier.encode(man), replace=True)

    # Next run with same pending_diffs == {} MUST recover both missing event & manifest['live_archived_revisions']
    tracking.archive_settled_live_executions(d, ledger_path)
    assert rev_ev.is_file()
    man2 = dossier.read(folder / "manifest.json")
    assert man2["live_archived_revisions"][hid] == 1


def test_area3_build_settled_summary_and_detail_trades_and_tampered_revision(tmp_path: Path) -> None:
    st = store_mod.ExecutionStore(tmp_path / "exec.sqlite3")
    ep = _seed_settled_episode(
        st, ep_id="ep_sum", hand_id="hand_" + "2" * 20, created_ms=T0, settled_ms=T0 + 10_000,
        terminal_outcome="EXPIRY_SETTLED", with_ep_fill=True,
    )
    ledger = st.rebuild_episode_ledger(ep.episode_id)
    summary = coord_mod._build_settled_summary(ep, ledger, mode="LIVE", updated_at_ms=T0 + 10_000)
    assert summary["unmatched_prot_qty_btc"] == ledger["entry"]["unmatched_prot_qty_btc"]
    assert summary["unmatched_prot_cost_btc"] == ledger["entry"]["unmatched_prot_cost_btc"]
    st.close()

    wb, pt0, clk = _make_standalone_workbench(tmp_path)
    exec_ep = {
        "episode_id": "ep_tr_1", "hand_id": "hand_" + "3" * 20, "dossier_id": "Deribit_BTC_20260926T080000Z",
        "mode": "LIVE", "cashflow_settled": True, "ep_filled_btc": "0.1", "has_real_fill": True,
        "ledger": {"trades": [{"trade_id": "tr_from_ledger", "purpose": "EP"}], "two_stage_settlement": {"stage": 2}},
    }
    (tmp_path / "public_status.json").write_text(
        json.dumps({"generated_at_ms": clk[0], "facts_asof_ms": clk[0], "health": "OK", "mode": "LIVE", "active_episode": None, "history_episodes": [exec_ep]}),
        encoding="utf-8",
    )
    (tmp_path / "settled_ledger.json").write_text(
        json.dumps({"schema": "astra_exec_settled_ledger@1.0.0", "episodes": [exec_ep]}), encoding="utf-8"
    )
    wb.config.exec_status_path = tmp_path / "public_status.json"
    # 1) Synthesized episode (only in settled_ledger / public_status, not in locked_candidates) extracts ledger.trades
    synth_list = wb.locked_candidate_list()["episodes"]
    synth_id = next(e["episode_id"] for e in synth_list if e.get("synthesized"))
    detail_synth = wb._locked_candidate_reading(synth_id)
    assert detail_synth["trades"] == [{"trade_id": "tr_from_ledger", "purpose": "EP"}]
    # 2) Non-synthesized native locked episode paired with LIVE execution ALSO extracts ledger.trades
    res_lock = wb.locked_candidates.lock(
        pt0, request_key="rk_tr_real", now_ms=clk[0],
        shadow_origin={"dossier_id": exec_ep["dossier_id"], "hand_id": exec_ep["hand_id"], "dossier_episode_id": "ep_r", "request_key": "rk_tr_real"},
    )
    detail_live = wb._locked_candidate_reading(res_lock["episode"]["episode_id"])
    assert detail_live["trades"] == [{"trade_id": "tr_from_ledger", "purpose": "EP"}]

    # Tampered revision file (wrong base_live_settlement_sha256) must be ignored by Dossiers.summary()
    d = dossier.Dossiers(tmp_path / "dos", clock=lambda: T0 + 1000)
    exp_ms = T0 + DAY
    folder = d.path(exp_ms)
    hid = "hand_" + "4" * 24
    hand = folder / "hands" / hid
    (hand / "tracking" / "live_settlement_revisions").mkdir(parents=True, exist_ok=True)
    dossier.write(hand / "expected.json", dossier.encode({"dossier_id": folder.name, "hand_id": hid, "sample": "SCHEDULED", "expiry_ms": exp_ms, "plan": None, "scheduled_at_ms": T0, "reference": T0}))
    dossier.write(hand / "tracking" / "link.json", dossier.encode({"state": "SHADOW_LOCK_CREATED", "t0": {"tracker_episode_id": "lce_x"}}))
    dossier.write(hand / "tracking" / "live_settlement.json", dossier.encode({
        "schema": "live_execution_archive@1", "exec_episode_id": "ex_1", "dossier_id": folder.name,
        "hand_id": hid, "p5_episode_id": "ep_1", "actual_exit_reason": "LEGIT", "realized_pnl_btc": "0.0010",
    }))
    dossier.write(hand / "tracking" / "live_settlement_revisions" / "rev_0001_bad.json", dossier.encode({
        "schema": "live_execution_archive_revision@1", "revision_seq": 1, "revised_at_ms": T0 + 500,
        "exec_episode_id": "ex_1", "dossier_id": folder.name, "hand_id": hid, "p5_episode_id": "ep_1",
        "base_live_settlement_sha256": "0" * 64, "realized_pnl_btc": "9.9999",
    }))
    sum_md = d.summary(exp_ms).read_text(encoding="utf-8")
    assert "0.0010" in sum_md and "9.9999" not in sum_md


def test_area3_transient_reject_cleared_atomically_and_non_union_projection(tmp_path: Path) -> None:
    hid = "hand_" + "5" * 24
    dos_root = tmp_path / "dos"
    d = dossier.Dossiers(dos_root, clock=lambda: T0 + 250_000)
    exp_ms = T0 + DAY
    folder = d.path(exp_ms)
    hand = folder / "hands" / hid
    (hand / "tracking").mkdir(parents=True, exist_ok=True)
    dossier.write(hand / "expected.json", dossier.encode({"dossier_id": folder.name, "hand_id": hid, "sample": "SCHEDULED", "expiry_ms": exp_ms, "plan": None, "scheduled_at_ms": T0, "reference": T0}))
    # Write a stale admission_reject.json on disk for a hand that is now active/admitted
    dossier.write(hand / "tracking" / "admission_reject.json", dossier.encode({
        "schema": "hand_admission_reject_archive@1", "dossier_id": folder.name, "hand_id": hid,
        "kind": "TRANSIENT", "reason": "INSUFFICIENT_FREE_CASH",
    }))

    st = store_mod.ExecutionStore(tmp_path / "exec.sqlite3")
    st.set_hand_admission_rejects({hid: {"dossier_id": folder.name, "hand_id": hid, "kind": "TRANSIENT", "reason": "INSUFFICIENT_FREE_CASH", "decided_at_ms": T0, "updated_at_ms": T0}})
    assert hid in st.get_hand_admission_rejects()
    ep = _seed_settled_episode(
        st, ep_id="ep_clr", hand_id=hid, created_ms=T0 + 5_000, settled_ms=T0 + 10_000,
        terminal_outcome="EXPIRY_SETTLED", with_ep_fill=True, dossier_id=folder.name,
    )
    assert hid not in st.get_hand_admission_rejects()  # atomically cleared by create_episode!
    st.close()

    # Non-union projection: hand_admission_rejects.json is empty {}, even if public_status still has inline stale key
    status_p = tmp_path / "public_status.json"
    rej_p = tmp_path / "hand_admission_rejects.json"
    rej_p.write_text(json.dumps({"schema": "astra_exec_hand_admission_rejects@1.0.0", "rejects": {}}), encoding="utf-8")
    status_p.write_text(json.dumps({
        "generated_at_ms": T0 + 20_000, "mode": "LIVE",
        "hand_admission_rejects": {hid: {"dossier_id": folder.name, "hand_id": hid, "reason": "STALE_INLINE"}},
        "active_episode": {"episode_id": ep.episode_id, "dossier_id": folder.name, "hand_id": hid, "cashflow_settled": False},
    }), encoding="utf-8")
    assert tracking._read_hand_admission_rejects_projection(exec_status_path=status_p) == {}

    # audit_record & archive_hand_admission_rejects suppress & remove stale admission_reject.json for live hand
    rec_before = tracking.audit_record(hand, T0 + 250_000, {}, exec_status_path=status_p)
    assert "admission_reject" not in rec_before
    tracking.archive_hand_admission_rejects(d, exec_status_path=status_p)
    assert not (hand / "tracking" / "admission_reject.json").is_file()


def test_area3_revalidated_hand_30s_grace_and_audit_index_hoist(tmp_path: Path) -> None:
    dos_root = tmp_path / "dos"
    now_ms = T0 + 190_000
    d = dossier.Dossiers(dos_root, clock=lambda: now_ms)
    exp_ms = T0 + DAY
    folder = d.path(exp_ms)
    hid = "hand_" + "6" * 24
    hand = folder / "hands" / hid
    (hand / "tracking").mkdir(parents=True, exist_ok=True)
    dossier.write(hand / "expected.json", dossier.encode({"dossier_id": folder.name, "hand_id": hid, "sample": "SCHEDULED", "expiry_ms": exp_ms, "plan": None, "scheduled_at_ms": T0, "reference": T0}))

    status_p = tmp_path / "public_status.json"
    rej_p = tmp_path / "hand_admission_rejects.json"
    # Decided at T0 (190s ago > 180s), BUT revalidated 20s ago -> MUST NOT archive yet!
    rej_p.write_text(json.dumps({
        "schema": "astra_exec_hand_admission_rejects@1.0.0",
        "rejects": {
            hid: {
                "dossier_id": folder.name, "hand_id": hid, "kind": "TRANSIENT",
                "reason": "NON_ZERO_EXISTING_VENUE_POSITIONS", "decided_at_ms": T0,
                "entry_revalidated_at_ms": now_ms - 20_000, "updated_at_ms": now_ms - 10_000,
            }
        },
    }), encoding="utf-8")
    status_p.write_text(json.dumps({"generated_at_ms": now_ms, "mode": "LIVE"}), encoding="utf-8")
    assert tracking.archive_hand_admission_rejects(d, exec_status_path=status_p) == []

    idx = tracking.audit_index(dos_root, now_ms, {}, exec_status_path=status_p)
    assert idx["hands"][0]["admission_reject"]["reason"] == "NON_ZERO_EXISTING_VENUE_POSITIONS"


# ---------------------------------------------------------------------------
# Area 4: Single Plan Authority, Crosschecks, Isolated Subprocess & No Backfill
# ---------------------------------------------------------------------------

def test_area4_build_and_deploy_enforce_single_plan_and_isolate_tools(tmp_path: Path) -> None:
    rel_dir = tmp_path / "rel"
    (rel_dir / "deploy" / "player_dossier").mkdir(parents=True)
    (rel_dir / "deploy" / "xxproject_server" / "systemd_units_unified").mkdir(parents=True)
    (rel_dir / "deploy" / "xxproject_server" / "systemd_units_execution").mkdir(parents=True)
    (rel_dir / "tools").mkdir(parents=True)
    (rel_dir / "signal_core").mkdir(parents=True)

    plan_name = dossier.ACTIVE_PLAYER_PLAN_FILENAME
    plan_obj = json.loads((ROOT / "deploy" / "player_dossier" / plan_name).read_text(encoding="utf-8-sig"))
    legacy_v3 = json.loads((ROOT / "deploy" / "player_dossier" / "plan.daily_r16.v3_p5.json").read_text(encoding="utf-8-sig"))
    (rel_dir / "deploy" / "player_dossier" / "plan.daily_r16.v3_p5.json").write_text(json.dumps(legacy_v3), encoding="utf-8")

    # _resolve_active_player_plan MUST fail instead of silently falling back to v3 when ACTIVE_PLAYER_PLAN_FILENAME is declared
    dossier_py = (ROOT / "tools" / "astra_player_dossier_v1.py").read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="PLAYER_PLAN_MISSING"):
        deploy_release._resolve_active_player_plan(
            {"plan.daily_r16.v3_p5.json": legacy_v3},
            dossier_source_text=dossier_py,
        )

    # Manifest mismatch & unit mismatch must fail loudly
    with pytest.raises(ValueError, match="PLAYER_PLAN_MANIFEST_MISMATCH"):
        deploy_release._resolve_active_player_plan(
            {plan_name: plan_obj},
            manifest={"module_versions": {"player_plan": "wrong_id"}},
            dossier_source_text=dossier_py,
        )
    with pytest.raises(ValueError, match="SYSTEMD_PLAYER_PLAN_MISMATCH"):
        deploy_release._resolve_active_player_plan(
            {plan_name: plan_obj},
            dossier_source_text=dossier_py,
            unit_texts={"astra-player-prewarm.service": "ExecStart=prewarm --plan plan.daily_r16.v3_p5.json"},
        )

    # build_release hard-fails when ACTIVE_PLAYER_PLAN_FILENAME plan or declaration is missing (no silent v3/v2 fallback)
    repo_copy = tmp_path / "repo_copy"
    for sub in ("demo/最新交付物", "demo/shared", "tools", "05_GEX监控API_数据增强接口", "deploy/player_dossier", "deploy/cognitive", "deploy/xxproject_server",
                "deploy/signal_producer", "deploy/astra_map_data", "deploy/kpf_light", "deploy/research_archive",
                "deploy/eu_nginx", "deploy/astra_workbench_v3", "signal_audit"):
        src_p = ROOT / sub
        if src_p.exists():
            shutil.copytree(src_p, repo_copy / sub, dirs_exist_ok=True)
    for rel_extra in build_release.SIGNAL_AUDIT_WHITELIST:
        if (ROOT / rel_extra).is_file():
            dst_p = repo_copy / rel_extra
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / rel_extra, dst_p)
    missing_plan_file = repo_copy / "deploy" / "player_dossier" / plan_name
    if missing_plan_file.exists():
        missing_plan_file.unlink()
    with pytest.raises(ValueError, match="PLAYER_PLAN_MISSING"):
        build_release._collect_entries(repo_copy)

    # Isolated tools import: fake staged dossier module differing from already-imported host module MUST govern compat
    fake_tools = tmp_path / "staged_rel" / "tools"
    fake_tools.mkdir(parents=True)
    (fake_tools / "astra_player_dossier_v1.py").write_text(
        "def check_plan_compatibility(root, plan, *, now_ms=None):\n"
        "    return {'ok': False, 'reason': 'staged_isolated_marker', 'plan_id': plan.get('plan_id')}\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="staged_isolated_marker"):
        deploy_release._check_plan_compatibility_against_prefix(plan_obj, tmp_path / "prefix", release_dir=tmp_path / "staged_rel")


def test_area4_post_effective_schedule_never_backfills_missed_slots() -> None:
    plan_path = ROOT / "deploy" / "player_dossier" / dossier.ACTIVE_PLAYER_PLAN_FILENAME
    plan = json.loads(plan_path.read_text(encoding="utf-8-sig"))
    eff = int(plan["effective_at_ms"])
    slots = dossier.schedule(plan, eff + 2 * DAY + 3_600_000)
    assert all(s >= eff for s in slots)
    assert len(slots) > 0


# ---------------------------------------------------------------------------
# Area 5: Production Permissions, UNENTERED Archival & Health Guards
# ---------------------------------------------------------------------------

def test_area5_unentered_expired_archived_in_sync_open_while_workbench_ro(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "fsync", lambda _fd: None)
    wb, pt0, clk = _make_standalone_workbench(tmp_path)
    t_wb = clk[0]
    dos_root = tmp_path / "dos"
    wb.config.shadow_dossier_root = dos_root
    wb.config.exec_status_path = tmp_path / "public_status.json"

    exp_ts = t_wb + 3_600_000
    d = dossier.Dossiers(dos_root, clock=lambda: exp_ts + 5 * MINUTE)
    folder = d.path(exp_ts)
    hid = "hand_" + "7" * 24
    hand = folder / "hands" / hid
    origin = {
        "dossier_id": folder.name, "hand_id": hid, "dossier_episode_id": "ep_unent",
        "request_key": "rk_unent", "decided_at_ms": t_wb - 1000, "decision_index_usd": 100_000.0,
    }
    res = wb.locked_candidates.lock(pt0, request_key="rk_unent", now_ms=t_wb, shadow_origin=origin)
    ep_id = res["episode"]["episode_id"]
    ap = wb.locked_candidates.append(ep_id, {**pt0, "recorded_at_ms": t_wb + 60_000}, now_ms=t_wb + 60_000)
    wb.locked_candidates.append_series(
        ep_id,
        [{"point_id": ap["point_id"], "step": None, "recorded_at_ms": t_wb + 60_000, "metrics": {"metrics_version": workbench.locked_compare.SERIES_METRICS_VERSION}}],
    )
    t0_pt = wb.locked_candidates.read_point(res["episode"]["t0_baseline_point_id"])
    t0_b = dossier.encode(t0_pt)
    dossier.write(hand / "expected.json", dossier.encode({"dossier_id": folder.name, "hand_id": hid, "sample": "SCHEDULED", "expiry_ms": exp_ts, "plan": None, "scheduled_at_ms": t_wb, "reference": t_wb}))
    dossier.write(hand / "tracking" / "t0" / "point.json", t0_b)
    dossier.write(hand / "tracking" / "link.json", dossier.encode({
        "state": "SHADOW_LOCK_CREATED", "execution_allowed": False, "recorded_at_ms": t_wb,
        "t0_sha256": dossier.sha(t0_b), "t0": tracking.tracker_t0(origin, res["episode"], t0_pt), "origin": origin,
    }))
    dossier.publish(folder / "outcomes" / "outcome_01", {"outcome.json": dossier.encode({
        "classification": "OFFICIAL", "expiry_ms": exp_ts, "recorded_at_ms": exp_ts + 60_000, "delivery": 100_000.0,
    })})
    wb.locked_candidates.record_gap(ep_id, now_ms=exp_ts + 1000, reason="expired", expired=True)
    clk[0] = exp_ts + 5 * MINUTE
    wb.config.exec_status_path.write_text(json.dumps({
        "generated_at_ms": clk[0], "facts_asof_ms": clk[0], "health": "OK",
        "mode": "LIVE", "active_episode": None, "history_episodes": [],
    }), encoding="utf-8")

    # Simulate read-only shadow_dossiers PermissionError on workbench compact_locked
    def _ro_pub(*_a, **_kw):
        raise PermissionError("read-only shadow_dossiers for astra-workbench")

    monkeypatch.setattr(tracking, "publish_non_shadow_trajectory_archive", _ro_pub)
    rep_ro = wb.compact_locked(exp_ts + 5 * MINUTE)
    assert rep_ro.get("non_shadow_archive_skipped_ro") == 1
    assert not rep_ro.get("non_shadow_archive_errors")

    # Now bitnami sync_open Phase 0 runs with real service export and archives UNENTERED_EXPIRED_OFFICIAL
    monkeypatch.undo()
    monkeypatch.setattr(os, "fsync", lambda _fd: None)

    def _svc(action: str, body: dict[str, Any]) -> dict[str, Any]:
        assert action == "export"
        series = wb.locked_candidate_series(ep_id, max_points=3000)
        return {
            "state": "ALREADY_LINKED",
            "episode": series["episode"],
            "point": t0_pt,
            "t0": tracking.tracker_t0(origin, series["episode"], t0_pt),
            "points": series["points"],
            "gaps": series["gaps"],
            "thinned": series["thinned"],
            "unreadable_points": series["unreadable_points"],
            "settlement": series.get("settlement"),
        }

    out = tracking.sync_open(d, _svc, exec_status_path=wb.config.exec_status_path)
    assert any(r.get("state") == "UNENTERED_EXPIRED_TRAJECTORY_ARCHIVED" and r.get("hand_id") == hid for r in out)
    assert tracking.classify_sync_open_batch(out)["batch_status"] == "ALL_OK"
    traj = dossier.read(hand / "tracking" / "trajectory_archive.json")
    assert traj["archive_basis"] == "UNENTERED_EXPIRED_OFFICIAL"

    # After bitnami archives, workbench compact_locked sees terminal/archive and cold-archives cleanly
    rep_done = wb.compact_locked(exp_ts + 6 * MINUTE)
    assert not rep_done.get("non_shadow_archive_errors")
    assert any(r["episode_id"] == ep_id and isinstance(r.get("cold_archived_at_ms"), int) for r in wb.locked_candidates.list())


def test_area5_shadow_only_startup_refreshes_stale_status_and_compat_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import inspect

    st = store_mod.ExecutionStore(tmp_path / "exec.sqlite3")
    adp = _PortableStubAdapter(now_ms=T0)
    status_p = tmp_path / "public_status.json"
    status_p.write_text(json.dumps({"mode": "LIVE", "writes_enabled": True, "generated_at_ms": T0 - 10_000}), encoding="utf-8")
    coord = coord_mod.ExecutionCoordinator(
        mode="SHADOW_ONLY", env_tag="shadow", subaccount_id="",
        store=st, adapter=adp, status_path=status_p, dossier_root=tmp_path / "dos",
    )
    coord.startup_init(now_ms=T0)
    refreshed = json.loads(status_p.read_text(encoding="utf-8"))
    assert refreshed["mode"] == "SHADOW_ONLY"
    assert refreshed["writes_enabled"] is False
    st.close()

    # check_plan_compatibility returns structured plan_file_unreadable on OSError
    plan = json.loads((ROOT / "deploy" / "player_dossier" / dossier.ACTIVE_PLAYER_PLAN_FILENAME).read_text(encoding="utf-8-sig"))
    (tmp_path / "dos" / "plans").mkdir(parents=True, exist_ok=True)
    orig_is_file = Path.is_file

    def _deny_plan_is_file(self: Path) -> bool:
        if self.name == f"{dossier.key(plan['plan_id'])}.json":
            raise PermissionError("denied")
        return orig_is_file(self)

    monkeypatch.setattr(Path, "is_file", _deny_plan_is_file)
    compat = dossier.check_plan_compatibility(tmp_path / "dos", plan)
    assert compat["ok"] is False and compat["reason"] == "plan_file_unreadable"

    sig = inspect.signature(deploy_release._restart_managed_daemons)
    assert sig.parameters["settle_timeout_s"].default == 15.0


def test_area4_tarball_preflight_uses_bundle_tools_not_host(tmp_path: Path) -> None:
    import hashlib
    import io
    import tarfile

    plan_name = dossier.ACTIVE_PLAYER_PLAN_FILENAME
    plan_bytes = (ROOT / "deploy" / "player_dossier" / plan_name).read_bytes()
    dossier_bytes = (ROOT / "tools" / "astra_player_dossier_v1.py").read_text(encoding="utf-8")
    patched_dossier = (
        dossier_bytes
        + "\n_ORIG_COMPAT = check_plan_compatibility\n"
        + "def check_plan_compatibility(root, plan, *, now_ms=None):\n"
        + "    res = _ORIG_COMPAT(root, plan, now_ms=now_ms)\n"
        + "    res['from_tarball_tools_marker'] = True\n"
        + "    return res\n"
    ).encode("utf-8")
    bundle_files = {
        f"deploy/player_dossier/{plan_name}": plan_bytes,
        "deploy/player_dossier/initial_prompt.json": (ROOT / "deploy" / "player_dossier" / "initial_prompt.json").read_bytes(),
        "signal_core/neutral_regulation_demo_fmz.py": b'CONFIG = {"read_only_demo": True}\n',
    }
    for py_path in sorted((ROOT / "tools").glob("*.py")):
        bundle_files[f"tools/{py_path.name}"] = py_path.read_bytes()
    bundle_files["tools/astra_player_dossier_v1.py"] = patched_dossier
    manifest = {
        "schema": deploy_release.RELEASE_SCHEMA,
        "release_id": "rel_tar_compat_test",
        "source_commit": "0" * 40,
        "worktree_state": "clean",
        "file_count": len(bundle_files),
        "module_versions": {"player_plan": json.loads(plan_bytes.decode("utf-8-sig"))["plan_id"]},
        "security_invariants": {
            "fmz_robot_bundled": False,
            "fmz_execution_bundled": False,
            "signal_core_read_only_demo": True,
            "ai_player_mode": "SHADOW_ONLY",
            "ai_player_execution_allowed": False,
            "execution_default_mode": "SHADOW_ONLY",
            "execution_live_writes_enabled": False,
            "secrets_or_runtime_data_bundled": False,
        },
        "files": {
            rel: {"sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}
            for rel, raw in bundle_files.items()
        },
    }
    tar_path = tmp_path / "bundle.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        for rel, raw in {**bundle_files, "RELEASE_MANIFEST.json": json.dumps(manifest).encode("utf-8")}.items():
            ti = tarfile.TarInfo(rel)
            ti.size = len(raw)
            tf.addfile(ti, io.BytesIO(raw))

    res = deploy_release.cmd_preflight(tar_path, tmp_path / "prefix")
    assert res["ok"] is True
    assert res["player_plan_compatibility"].get("from_tarball_tools_marker") is True


def test_area5_stopped_unentered_fail_closed_and_health_perm_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from tools import xxproject_server_health_v1 as health_mod

    monkeypatch.setattr(os, "fsync", lambda _fd: None)
    wb, pt0, clk = _make_standalone_workbench(tmp_path)
    t_wb = clk[0]
    dos_root = tmp_path / "dos"
    wb.config.shadow_dossier_root = dos_root
    wb.config.exec_status_path = tmp_path / "public_status.json"

    exp_ts = t_wb + 3_600_000
    d = dossier.Dossiers(dos_root, clock=lambda: exp_ts + 5 * MINUTE)
    folder = d.path(exp_ts)
    hid = "hand_" + "8" * 24
    hand = folder / "hands" / hid
    origin = {
        "dossier_id": folder.name, "hand_id": hid, "dossier_episode_id": "ep_stopped_unent",
        "request_key": "rk_stopped_unent", "decided_at_ms": t_wb - 1000, "decision_index_usd": 100_000.0,
    }
    res = wb.locked_candidates.lock(pt0, request_key="rk_stopped_unent", now_ms=t_wb, shadow_origin=origin)
    ep_id = res["episode"]["episode_id"]
    ap = wb.locked_candidates.append(ep_id, {**pt0, "recorded_at_ms": t_wb + 60_000}, now_ms=t_wb + 60_000)
    wb.locked_candidates.append_series(
        ep_id,
        [{"point_id": ap["point_id"], "step": None, "recorded_at_ms": t_wb + 60_000, "metrics": {"metrics_version": workbench.locked_compare.SERIES_METRICS_VERSION}}],
    )
    wb.locked_candidates.stop(ep_id, now_ms=t_wb + 2 * MINUTE, stop_reason="shadow_exited")
    t0_pt = wb.locked_candidates.read_point(res["episode"]["t0_baseline_point_id"])
    t0_b = dossier.encode(t0_pt)
    dossier.write(hand / "expected.json", dossier.encode({"dossier_id": folder.name, "hand_id": hid, "sample": "SCHEDULED", "expiry_ms": exp_ts, "plan": None, "scheduled_at_ms": t_wb, "reference": t_wb}))
    dossier.write(hand / "tracking" / "t0" / "point.json", t0_b)
    dossier.write(hand / "tracking" / "link.json", dossier.encode({
        "state": "SHADOW_LOCK_CREATED", "execution_allowed": False, "recorded_at_ms": t_wb,
        "t0_sha256": dossier.sha(t0_b), "t0": tracking.tracker_t0(origin, res["episode"], t0_pt), "origin": origin,
    }))
    dossier.publish(folder / "outcomes" / "outcome_01", {"outcome.json": dossier.encode({
        "classification": "OFFICIAL", "expiry_ms": exp_ts, "recorded_at_ms": exp_ts + 60_000, "delivery": 100_000.0,
    })})

    # Fail-closed guard: corrupt settled_ledger.json prevents archiving UNENTERED_EXPIRED_OFFICIAL
    (tmp_path / "settled_ledger.json").write_text("{corrupt", encoding="utf-8")
    wb.config.exec_status_path.write_text(json.dumps({
        "generated_at_ms": exp_ts + 5 * MINUTE, "facts_asof_ms": exp_ts + 5 * MINUTE, "health": "OK",
        "mode": "LIVE", "active_episode": None, "history_episodes": [],
    }), encoding="utf-8")

    def _svc(action: str, body: dict[str, Any]) -> dict[str, Any]:
        assert action == "export"
        series = wb.locked_candidate_series(ep_id, max_points=3000)
        return {
            "state": "ALREADY_LINKED", "episode": series["episode"], "point": t0_pt,
            "t0": tracking.tracker_t0(origin, series["episode"], t0_pt),
            "points": series["points"], "gaps": series["gaps"], "thinned": series["thinned"],
            "unreadable_points": series["unreadable_points"], "settlement": series.get("settlement"),
        }

    assert tracking.archive_unentered_expired_trajectories(d, _svc, exec_status_path=wb.config.exec_status_path) == []
    assert not (hand / "tracking" / "trajectory_archive.json").exists()

    # Valid settled_ledger allows archiving stopped expired unentered hand + workbench compact_locked cold-archives it
    (tmp_path / "settled_ledger.json").write_text(json.dumps({"episodes": []}), encoding="utf-8")
    archived = tracking.archive_unentered_expired_trajectories(d, _svc, exec_status_path=wb.config.exec_status_path)
    assert len(archived) == 1 and archived[0]["hand_id"] == hid
    ep_summary = next(r for r in wb.locked_candidates.list() if r["episode_id"] == ep_id)
    assert tracking.ensure_terminal_archive(dos_root, ep_summary) is True
    wb.compact_locked(exp_ts + 6 * MINUTE)
    assert any(r["episode_id"] == ep_id and isinstance(r.get("cold_archived_at_ms"), int) for r in wb.locked_candidates.list())

    # _check_systemd_units distinguishes PermissionError on /proc/<pid>/cwd
    def _fake_subproc(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["systemctl", "is-active"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="active\n")
        if cmd[:2] == ["systemctl", "show"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="4242\n")
        return subprocess.CompletedProcess(cmd, 1, stdout="")

    orig_resolve = Path.resolve

    def _perm_resolve(self: Path, strict: bool = False) -> Path:
        if "4242" in str(self) and "cwd" in str(self):
            raise PermissionError("proc cwd requires root")
        return orig_resolve(self, strict=strict)

    rel_dir = tmp_path / "rel"
    rel_dir.mkdir(parents=True)
    monkeypatch.setattr(health_mod.os, "name", "posix")
    monkeypatch.setattr(health_mod.subprocess, "run", _fake_subproc)
    monkeypatch.setattr(Path, "resolve", _perm_resolve)
    sys_res = health_mod._check_systemd_units(rel_dir, include_execution=False)
    assert sys_res["ok"] is False
    assert any(f.startswith("daemon_cwd_permission_denied_requires_root:") for f in sys_res["failures"])
    assert not any(f.startswith("daemon_release_mismatch:") for f in sys_res["failures"])


def test_d1_c3a_shadow_only_does_not_hijack_terminal_into_unentered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-1 / C3a regression: SHADOW_ONLY must never write UNENTERED_EXPIRED_OFFICIAL or block terminal.json."""
    from tests import test_astra_player_tracking_v13 as t_trk

    monkeypatch.setattr(os, "fsync", lambda _fd: None)
    wb, d_obj, hand_s, clk, exp_s = t_trk.sample(tmp_path / "d1_c3a", "Accept / Call")
    sh_status = tmp_path / "d1_c3a" / "public_status.json"
    wb.config.exec_status_path = sh_status

    with t_trk.serving(wb) as base_url:
        svc = t_trk.post(base_url, wb)
        rec_s = tracking.link(d_obj, hand_s, svc, t_trk.RULE)
        ep_s_id = rec_s["t0"]["tracker_episode_id"]
        wb.locked_candidates.record_gap(ep_s_id, now_ms=exp_s + 1000, reason="expired", expired=True)
        wb.delivery_price_fetch = lambda _exp: {"delivery_price_usd": 100_000.0, "date": "2026-11-26"}
        wb._settle_expired_locks(exp_s + 3 * MINUTE)
        dossier.publish(hand_s.parent.parent / "outcomes" / "outcome_off", {"outcome.json": dossier.encode({
            "classification": "OFFICIAL", "expiry_ms": exp_s, "recorded_at_ms": exp_s + 6 * MINUTE, "delivery": 100_000.0,
        })})
        clk[0] = exp_s + 7 * MINUTE
        sh_status.write_text(json.dumps({
            "generated_at_ms": clk[0], "mode": "SHADOW_ONLY", "health": "SHADOW_IDLE",
            "active_episode": None, "history_episodes": [],
        }), encoding="utf-8")
        d_obj.clock = lambda: clk[0]  # type: ignore[method-assign]

        assert tracking.archive_unentered_expired_trajectories(d_obj, svc, exec_status_path=sh_status) == []
        wb.compact_locked(clk[0])
        assert not (hand_s / "tracking" / "trajectory_archive.json").exists()

        out_sh = tracking.sync_open(d_obj, svc, exec_status_path=sh_status)
        assert (hand_s / "tracking" / "terminal.json").is_file()
        assert not (hand_s / "tracking" / "trajectory_archive.json").exists()
        assert not any(r.get("state") == "UNENTERED_EXPIRED_TRAJECTORY_ARCHIVED" for r in out_sh)


def test_d2_c3b_unentered_archive_fail_closed_on_missing_stale_disconnected_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-2 / C3b regression: missing, stale, or DISCONNECTED public_status.json fails closed across sync_open and compact_locked."""
    from tests import test_astra_player_tracking_v13 as t_trk

    monkeypatch.setattr(os, "fsync", lambda _fd: None)
    wb, d_obj, hand_m, clk, exp_m = t_trk.sample(tmp_path / "d2_c3b", "Accept / Call")
    status_path = tmp_path / "d2_c3b" / "public_status.json"
    wb.config.exec_status_path = status_path

    with t_trk.serving(wb) as base_url:
        svc = t_trk.post(base_url, wb)
        rec_m = tracking.link(d_obj, hand_m, svc, t_trk.RULE)
        ep_m_id = rec_m["t0"]["tracker_episode_id"]
        wb.locked_candidates.record_gap(ep_m_id, now_ms=exp_m + 1000, reason="expired", expired=True)
        dossier.publish(hand_m.parent.parent / "outcomes" / "outcome_off", {"outcome.json": dossier.encode({
            "classification": "OFFICIAL", "expiry_ms": exp_m, "recorded_at_ms": exp_m + 6 * MINUTE, "delivery": 100_000.0,
        })})
        clk[0] = exp_m + 7 * MINUTE
        d_obj.clock = lambda: clk[0]  # type: ignore[method-assign]

        # 1. Missing public_status.json
        assert tracking.archive_unentered_expired_trajectories(d_obj, svc, exec_status_path=status_path) == []
        wb.compact_locked(clk[0])
        assert not (hand_m / "tracking" / "trajectory_archive.json").exists()

        # 2. Stale / DISCONNECTED / last_error public_status.json
        for bad_payload in (
            {"generated_at_ms": clk[0] - 120_000, "mode": "LIVE", "health": "OK", "active_episode": None, "history_episodes": []},
            {"generated_at_ms": clk[0], "mode": "LIVE", "stale": True, "health": "OK", "active_episode": None, "history_episodes": []},
            {"generated_at_ms": clk[0], "mode": "LIVE", "health": "DISCONNECTED", "last_error": "api_down", "active_episode": None, "history_episodes": []},
        ):
            status_path.write_text(json.dumps(bad_payload), encoding="utf-8")
            assert tracking.archive_unentered_expired_trajectories(d_obj, svc, exec_status_path=status_path) == []
            wb.compact_locked(clk[0])
            assert not (hand_m / "tracking" / "trajectory_archive.json").exists()

        # 3. Restored fresh healthy LIVE status -> unentered archival succeeds cleanly
        status_path.write_text(json.dumps({
            "generated_at_ms": clk[0], "facts_asof_ms": clk[0], "mode": "LIVE", "health": "OK",
            "active_episode": None, "history_episodes": [],
        }), encoding="utf-8")
        archived = tracking.archive_unentered_expired_trajectories(d_obj, svc, exec_status_path=status_path)
        assert len(archived) == 1 and archived[0]["hand_id"] == hand_m.name
        assert json.loads((hand_m / "tracking" / "trajectory_archive.json").read_text(encoding="utf-8"))["archive_basis"] == "UNENTERED_EXPIRED_OFFICIAL"

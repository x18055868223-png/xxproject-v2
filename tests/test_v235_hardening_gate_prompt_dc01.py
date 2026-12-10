"""V2.3.5 minimal hardening tests: 1.15 vol gate, @1.5 symmetric-good prompt, and DC-01 Stage-2 RX cap."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from pathlib import Path
import sys
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from tools import astra_deal_runner_v1 as deal_runner  # noqa: E402
from tools import astra_exec_contracts_v1 as contracts  # noqa: E402
from tools import astra_exec_policy_v1 as policy  # noqa: E402
from tools import astra_market_snapshot_v1 as market_snap  # noqa: E402
from tools import astra_player_input_v1 as player_input  # noqa: E402
from tools.cognitive import default_v1  # noqa: E402
from tests import test_cce_r1_evidence_integrity as cce1  # noqa: E402
from tests import test_v233_barrier_gate_and_input_depoison as v233  # noqa: E402

D = contracts.D
ZERO = contracts.ZERO
HOUR = 3_600_000
BASE_NOW = 1_795_460_000_000
EXPIRY_MS = 1_795_507_200_000


def _option_spec(inst: str, *, side: str, strike: Decimal) -> contracts.InstrumentSpec:
    return contracts.InstrumentSpec(
        instrument_name=inst,
        kind="option",
        settlement_period="day",
        strike_usd=strike,
        option_type=side,
        expiry_ms=EXPIRY_MS,
        tick_size=D("0.0001"),
        min_trade_amount=D("0.1"),
        tick_size_steps=(contracts.TickStep(above_price=D("0.0050"), tick_size=D("0.0005")),),
    )


def _book(
    inst: str,
    *,
    bid_price: Decimal | None,
    bid_amount: Decimal,
    ask_price: Decimal | None,
    ask_amount: Decimal,
    mark_price: Decimal | None,
    max_price: Decimal = D("0.5000"),
    fetched_at_ms: int = BASE_NOW,
) -> contracts.BookQuote:
    bids = ((bid_price, bid_amount),) if (bid_price is not None and bid_price > ZERO and bid_amount > ZERO) else ()
    asks = ((ask_price, ask_amount),) if (ask_price is not None and ask_price > ZERO and ask_amount > ZERO) else ()
    return contracts.BookQuote(
        instrument_name=inst,
        bid_price=bid_price,
        bid_amount=bid_amount,
        ask_price=ask_price,
        ask_amount=ask_amount,
        mark_price=mark_price,
        min_price=D("0.0001"),
        max_price=max_price,
        timestamp_ms=fetched_at_ms,
        fetched_at_ms=fetched_at_ms,
        status=contracts.BookStatus.OK,
        bids=bids,
        asks=asks,
    )


def _stage2_rx_setup(
    *,
    side: str,
    short_strike: Decimal,
    long_strike: Decimal,
    spot_usd: Decimal,
    short_qty: Decimal = D("0.2"),
    prot_qty: Decimal = D("0.2"),
    short_ask: Decimal,
    short_mark: Decimal,
    short_max: Decimal = D("0.5000"),
    long_bid: Decimal | None,
    long_bid_amount: Decimal = D("1.0"),
    long_fetched_at_ms: int = BASE_NOW,
    dt_ms: int = 5_000,
    rx_quote_samples: int = 2,
    operator_exit_all: bool = False,
) -> tuple[
    contracts.EpisodeState,
    tuple[contracts.ExecCommand, ...],
    contracts.ExchangeFacts,
    contracts.ExecConfig,
    contracts.CapitalAuthorization,
]:
    tag = "C" if side == "call" else "P"
    s_inst = f"BTC-25NOV26-{int(short_strike)}-{tag}"
    l_inst = f"BTC-25NOV26-{int(long_strike)}-{tag}"
    s_spec = _option_spec(s_inst, side=side, strike=short_strike)
    l_spec = _option_spec(l_inst, side=side, strike=long_strike)

    ep = contracts.EpisodeState(
        episode_id=f"ep_dc01_{side}",
        env="tn",
        subaccount_id="sub-tn-1",
        dossier_id="D_DC01",
        hand_id="H_DC01",
        p5_episode_id="P5_DC01",
        side=side,
        short_instrument=s_inst,
        long_instrument=l_inst,
        short_strike_usd=short_strike,
        long_strike_usd=long_strike,
        expiry_ms=EXPIRY_MS,
        contract_hash="",
        phase=contracts.LifecyclePhase.EXIT_LATCHED,
        created_at_ms=BASE_NOW - 600_000,
        target_qty_btc=short_qty,
        entry_closed=True,
        entry_closure_reason="FULL_TARGET_FILLED",
        exit_latched=True,
        exit_latch_reason="M1_MECHANICAL",
        exit_started_at_ms=BASE_NOW - dt_ms,
        rx_quote_samples=rx_quote_samples,
        operator_exit_all=operator_exit_all,
    )
    cmds_list: list[contracts.ExecCommand] = []
    trades_list: list[contracts.VenueTrade] = []
    positions: list[contracts.ExchangePosition] = [
        contracts.ExchangePosition(s_inst, "option", -short_qty, D("0.0050"), short_mark)
    ]
    if prot_qty > ZERO:
        positions.append(
            contracts.ExchangePosition(l_inst, "option", prot_qty, D("0.0015"), long_bid or D("0.0015"))
        )
        cmds_list.append(
            contracts.ExecCommand(
                cmd_id=f"cmd_ep_{side}",
                episode_id=ep.episode_id,
                purpose="EP",
                label=f"lbl-ep-{side}",
                instrument_name=l_inst,
                direction="buy",
                amount=prot_qty,
                limit_price=D("0.0015"),
                time_in_force="IOC",
                reduce_only=False,
                post_only=False,
                reject_post_only=False,
                valid_until_ms=BASE_NOW - 590_000,
                created_at_ms=BASE_NOW - 599_000,
                status=contracts.CommandStatus.FILLED,
                filled_amount=prot_qty,
                updated_at_ms=BASE_NOW - 598_000,
            )
        )
        trades_list.append(
            contracts.VenueTrade(
                trade_id=f"tr_ep_{side}",
                order_id=f"oid_ep_{side}",
                label=f"lbl-ep-{side}",
                instrument_name=l_inst,
                direction="buy",
                amount=prot_qty,
                price=D("0.0015"),
                fee=D("0.0000375"),
                fee_currency="BTC",
                timestamp_ms=BASE_NOW - 598_000,
                liquidity="T",
            )
        )
    cmds_list.append(
        contracts.ExecCommand(
            cmd_id=f"cmd_es_{side}",
            episode_id=ep.episode_id,
            purpose="ES",
            label=f"lbl-es-{side}",
            instrument_name=s_inst,
            direction="sell",
            amount=short_qty,
            limit_price=D("0.0050"),
            time_in_force="IOC",
            reduce_only=False,
            post_only=False,
            reject_post_only=False,
            valid_until_ms=BASE_NOW - 589_000,
            created_at_ms=BASE_NOW - 597_000,
            status=contracts.CommandStatus.FILLED,
            filled_amount=short_qty,
            updated_at_ms=BASE_NOW - 596_000,
        )
    )
    trades_list.append(
        contracts.VenueTrade(
            trade_id=f"tr_es_{side}",
            order_id=f"oid_es_{side}",
            label=f"lbl-es-{side}",
            instrument_name=s_inst,
            direction="sell",
            amount=short_qty,
            price=D("0.0050"),
            fee=D("0.00006"),
            fee_currency="BTC",
            timestamp_ms=BASE_NOW - 596_000,
            liquidity="T",
        )
    )

    sb = _book(
        s_inst,
        bid_price=max(D("0.0001"), short_mark - D("0.0005")),
        bid_amount=D("2.0"),
        ask_price=short_ask,
        ask_amount=D("2.0"),
        mark_price=short_mark,
        max_price=short_max,
        fetched_at_ms=BASE_NOW,
    )
    lb = _book(
        l_inst,
        bid_price=long_bid,
        bid_amount=long_bid_amount,
        ask_price=(long_bid + D("0.0005")) if long_bid is not None else D("0.0100"),
        ask_amount=D("2.0"),
        mark_price=long_bid or D("0.0010"),
        fetched_at_ms=long_fetched_at_ms,
    )
    facts = contracts.ExchangeFacts(
        asof_ms=BASE_NOW,
        server_time_ms=BASE_NOW,
        spot_usd=spot_usd,
        equity_btc=D("0.50"),
        available_funds_btc=D("0.40"),
        initial_margin_btc=ZERO,
        maintenance_margin_btc=ZERO,
        positions=tuple(positions),
        open_orders=(),
        open_orders_complete=True,
        history_complete=True,
        recent_orders_by_label={},
        recent_trades=tuple(trades_list),
        tx_logs=(),
        tx_logs_complete=False,
        short_book=sb,
        long_book=lb,
        short_spec=s_spec,
        long_spec=l_spec,
        subaccount_id="sub-tn-1",
    )
    cfg = contracts.ExecConfig(initial_qty_btc=short_qty, max_entry_slice_btc=short_qty)
    auth = contracts.CapitalAuthorization(entry_armed=True, budget_cap_btc=D("0.50"), max_qty_btc=short_qty)
    return ep, tuple(cmds_list), facts, cfg, auth


# ---------------------------------------------------------------------------
# 1. Turbulence Gate 1.15 & Locked Invariants
# ---------------------------------------------------------------------------


def test_vol_regime_threshold_1_15_and_locked_invariants() -> None:
    assert market_snap.DEFAULT_VOL_REGIME_RATIO_THRESHOLD == 1.15
    assert deal_runner.VOL_REGIME_RATIO_THRESHOLD == 1.15

    g_pass = market_snap.evaluate_vol_regime_ratio(rv_4h_pct=50.0 * 1.149, dvol_pct=50.0)
    assert g_pass["status"] == "ok" and g_pass["threshold"] == 1.15

    g_block = market_snap.evaluate_vol_regime_ratio(rv_4h_pct=50.0 * 1.150, dvol_pct=50.0)
    assert g_block["status"] == "blocked_vol_regime"
    assert g_block["reason"] == "HAND_NOT_DEALT_VOL_REGIME"
    assert g_block["threshold"] == 1.15

    # Locked barrier threshold & linear eff_vol_denom (NO artificial floor!)
    assert deal_runner.DEFAULT_TABLE_EFFECTIVE_BARRIER_MIN == 0.76
    src_doc, _, _ = v233._build_src_for_barriers(
        spot_usd=50_000.0, dvol_pct=70.0, tau_hours=16.0, put_d_nominal=0.50, call_d_nominal=0.50
    )
    bg = deal_runner.evaluate_table_effective_barrier_gate(
        src_doc, {"status": "ok", "dvol_pct": 70.0, "rv_4h_dvol_ratio": 0.20}
    )
    assert bg["status"] == "ok"
    assert abs(bg["eff_vol_denom"] - 0.60) < 1e-6  # 0.5 + 0.5 * 0.20 == 0.60
    assert abs(bg["d_eff_table"] - (0.50 / 0.60)) < 1e-5

    # Locked ExecConfig defaults untouched
    cfg = contracts.ExecConfig()
    assert cfg.entry_max_slippage_ticks == 1
    assert cfg.reentry_mark_band_ticks == 2
    assert cfg.m1_expiry_silence_ms == 3_600_000
    assert cfg.tp_enabled is False
    assert cfg.put_stress_spot_factor == D("0.70")


# ---------------------------------------------------------------------------
# 2. Prompt @1.5 Symmetric-Good Anti-False-Reject & Legacy Parity
# ---------------------------------------------------------------------------


def test_player_input_v15_symmetric_good_rule_and_compat() -> None:
    assert player_input.RENDER_VERSION == "player_input_p0_strict@1.5"
    assert default_v1.DefaultCognitivePlugin.render_version == "player_input_p0_strict@1.5"
    assert default_v1.DefaultCognitivePlugin.version == "player_initial_system@1.7-underwriting+render-1.5"

    now_ms = int(dt.datetime(2026, 12, 11, 16, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
    expiry_ms = now_ms + 16 * HOUR
    put_case = cce1._make_rich_p0_case(
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
    )
    call_case = cce1._make_rich_p0_case(
        side="call",
        short_inst="BTC-TEST-66000-C",
        long_inst="BTC-TEST-68000-C",
        short_strike=66_000,
        long_strike=68_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
    )
    put_card = {
        "schema": "level_card@0.1",
        "case_id": put_case["case_id"],
        "contract_key": "BTC-TEST-58000-P|BTC-TEST-56000-P",
        "side": "put",
        "expiry_ms": expiry_ms,
        "read_at_ms": put_case["build"]["built_at_ms"],
        "index_usd": 62_000.0,
        "levels": [],
    }
    call_card = {
        "schema": "level_card@0.1",
        "case_id": call_case["case_id"],
        "contract_key": "BTC-TEST-66000-C|BTC-TEST-68000-C",
        "side": "call",
        "expiry_ms": expiry_ms,
        "read_at_ms": call_case["build"]["built_at_ms"],
        "index_usd": 62_000.0,
        "levels": [],
    }

    p0_ard = player_input.build_input(put_case, call_case, put_card, call_card, input_profile="p0_strict@1")
    # Removed false-reject trigger & retained V2.3.3 toxic-phrase bans
    assert "缺乏可证实净优势" not in p0_ard
    assert "因平局弃权" not in p0_ard
    assert "仍作有条件的Accept选择" not in p0_ard
    assert "必须Accept" not in p0_ard
    # New @1.5 symmetric-good rules present
    assert "仅当Put和Call各自均存在足以排除其承担条件的具体不利事实（含双侧各自均面临朝短腿推进的活跃反向压力）时，输出Reject" in p0_ard
    assert "若双侧各自均满足可承担条件且优劣接近，如实说明双侧条件相近并择短腿余量或路径结构略优一侧输出Accept（双侧均可承担不构成Reject理由）" in p0_ard
    assert "严禁为维持发牌而编造优势或强行Accept" in p0_ard

    # Non-ARD strict branch also drops "缺乏可证实净优势" and keeps no "必须Accept"
    p0_no_ard = player_input.build_input(
        put_case, call_case, put_card, call_card, include_ard=False, input_profile="p0_strict@1"
    )
    assert "缺乏可证实净优势" not in p0_no_ard
    assert "必须Accept" not in p0_no_ard
    assert "仅当两侧各自均存在足以排除承担条件的具体不利事实时才输出Reject" in p0_no_ard

    # Legacy v1 branch stays untouched
    legacy = player_input.build_input(put_case, call_case, put_card, call_card, input_profile="legacy_v1")
    assert "至少一侧责任路径条件可接受时，必须Accept并选侧" in legacy
    assert "不编造优势或因平局弃权" in legacy
    assert "双侧均可承担不构成Reject理由" not in legacy

    # Single-side branch stays untouched
    single = player_input.build_input(
        put_case, None, put_card, None, absent_sides={"call": {"reason": "no_call"}}, input_profile="p0_strict@1"
    )
    assert "必须输出 Accept/Put" in single


# ---------------------------------------------------------------------------
# 3. DC-01: Stage-2 RX Fee-Inclusive Spread Dominance Cap & Exemptions
# ---------------------------------------------------------------------------


def test_dc01_stage2_rx_call_and_put_dominance_cap_and_lx_stays_locked() -> None:
    # (A) Call spread: 50,000-C / 52,000-C (width=$2,000), spot=$51,000, qty=0.2
    # stress_loss_total = ceil_1e8(0.2 * 2000 / 52000) = 0.00769231 BTC
    # long_bid = 0.0100 -> long_rec_total = 0.2 * 0.0100 - 2 * 0.00003 = 0.00194000 BTC
    # outlay_ceil = 0.00963231 -> u_gross = 0.04816155 -> minus fee 0.0003 -> p_dom_tick = 0.0475
    ep_c, cmds_c, facts_c_high, cfg_c, auth_c = _stage2_rx_setup(
        side="call",
        short_strike=D("50000"),
        long_strike=D("52000"),
        spot_usd=D("51000"),
        short_ask=D("0.0700"),  # ~1.5x max-loss vacuum ask!
        short_mark=D("0.0300"),
        long_bid=D("0.0100"),
    )
    res_block_c = policy.evaluate_step(
        episode=ep_c,
        commands=cmds_c,
        venue_events=(),
        facts=facts_c_high,
        capital_auth=auth_c,
        p5_contract=None,
        now_ms=BASE_NOW,
        config=cfg_c,
        require_p5_facts=False,
        dcod_confirmed=True,
    )
    assert res_block_c.actions == ()  # No RX and NO early LX!
    assert "RX_STAGE2_SPREAD_DOMINANCE_WAIT" in res_block_c.notes
    assert "RX_STAGE1_GUARD_WAIT" not in res_block_c.notes

    # Fee-inclusive boundary check: 0.0480 ex-fee (0.00960) <= ceil (0.00963231),
    # but fee-inclusive outlay (0.00966) > ceil -> MUST still block!
    ep_cfee, cmds_cfee, facts_cfee, cfg_cfee, auth_cfee = _stage2_rx_setup(
        side="call",
        short_strike=D("50000"),
        long_strike=D("52000"),
        spot_usd=D("51000"),
        short_ask=D("0.0480"),
        short_mark=D("0.0300"),
        long_bid=D("0.0100"),
    )
    res_cfee = policy.evaluate_step(
        episode=ep_cfee,
        commands=cmds_cfee,
        venue_events=(),
        facts=facts_cfee,
        capital_auth=auth_cfee,
        p5_contract=None,
        now_ms=BASE_NOW,
        config=cfg_cfee,
        require_p5_facts=False,
        dcod_confirmed=True,
    )
    assert res_cfee.actions == ()
    assert "RX_STAGE2_SPREAD_DOMINANCE_WAIT" in res_cfee.notes

    # When Call ask drops to 0.0475 (<= p_dom), RX submits IOC buy with fee-inclusive outlay <= ceil!
    ep_c2, cmds_c2, facts_c_ok, cfg_c2, auth_c2 = _stage2_rx_setup(
        side="call",
        short_strike=D("50000"),
        long_strike=D("52000"),
        spot_usd=D("51000"),
        short_ask=D("0.0475"),
        short_mark=D("0.0300"),
        long_bid=D("0.0100"),
    )
    res_ok_c = policy.evaluate_step(
        episode=ep_c2,
        commands=cmds_c2,
        venue_events=(),
        facts=facts_c_ok,
        capital_auth=auth_c2,
        p5_contract=None,
        now_ms=BASE_NOW,
        config=cfg_c2,
        require_p5_facts=False,
        dcod_confirmed=True,
    )
    assert len(res_ok_c.actions) == 1
    act_c = res_ok_c.actions[0]
    assert act_c.purpose == "RX" and act_c.direction == "buy" and act_c.time_in_force == "IOC"
    assert act_c.limit_price == D("0.0475")
    stress_c = contracts.spread_stress_loss_btc(
        side="call", short_strike_usd=D("50000"), long_strike_usd=D("52000"), spot_usd=D("51000"), qty_btc=D("0.2")
    )
    long_rec_c = contracts.conservative_split_sell_proceeds_btc(D("0.0100"), D("0.2"), facts_c_ok.long_spec)
    assert contracts.conservative_split_buy_outlay_btc(act_c.limit_price, D("0.2"), facts_c_ok.short_spec) <= (
        stress_c + long_rec_c
    )

    # (B) Put spread: 47,000-P / 45,000-P (width=$2,000), spot=$46,000 (s_stress = 32,200), qty=0.2
    # stress_loss_total = ceil_1e8(0.2 * 2000 / 32200) = 0.01242237 -> per BTC ~0.06211; + long_rec ~0.0097 -> p_dom ~0.0715
    ep_p, cmds_p, facts_p_high, cfg_p, auth_p = _stage2_rx_setup(
        side="put",
        short_strike=D("47000"),
        long_strike=D("45000"),
        spot_usd=D("46000"),
        short_ask=D("0.1100"),  # vacuum spike > 1.5x stress!
        short_mark=D("0.0400"),
        long_bid=D("0.0100"),
    )
    res_block_p = policy.evaluate_step(
        episode=ep_p,
        commands=cmds_p,
        venue_events=(),
        facts=facts_p_high,
        capital_auth=auth_p,
        p5_contract=None,
        now_ms=BASE_NOW,
        config=cfg_p,
        require_p5_facts=False,
        dcod_confirmed=True,
    )
    assert res_block_p.actions == ()
    assert "RX_STAGE2_SPREAD_DOMINANCE_WAIT" in res_block_p.notes

    ep_p2, cmds_p2, facts_p_ok, cfg_p2, auth_p2 = _stage2_rx_setup(
        side="put",
        short_strike=D("47000"),
        long_strike=D("45000"),
        spot_usd=D("46000"),
        short_ask=D("0.0700"),
        short_mark=D("0.0400"),
        long_bid=D("0.0100"),
    )
    res_ok_p = policy.evaluate_step(
        episode=ep_p2,
        commands=cmds_p2,
        venue_events=(),
        facts=facts_p_ok,
        capital_auth=auth_p2,
        p5_contract=None,
        now_ms=BASE_NOW,
        config=cfg_p2,
        require_p5_facts=False,
        dcod_confirmed=True,
    )
    assert len(res_ok_p.actions) == 1
    assert res_ok_p.actions[0].purpose == "RX" and res_ok_p.actions[0].limit_price == D("0.0700")


def test_dc01_exemptions_operator_exit_naked_short_and_degraded_long_book() -> None:
    # (1) operator_exit_all=True bypasses DC-01 up to sb.max_price
    ep_op, cmds_op, facts_op, cfg_op, auth_op = _stage2_rx_setup(
        side="call",
        short_strike=D("50000"),
        long_strike=D("52000"),
        spot_usd=D("51000"),
        short_ask=D("0.1200"),
        short_mark=D("0.0300"),
        short_max=D("0.2000"),
        long_bid=D("0.0100"),
        operator_exit_all=True,
    )
    res_op = policy.evaluate_step(
        episode=ep_op,
        commands=cmds_op,
        venue_events=(),
        facts=facts_op,
        capital_auth=auth_op,
        p5_contract=None,
        now_ms=BASE_NOW,
        config=cfg_op,
        require_p5_facts=False,
        dcod_confirmed=True,
    )
    assert len(res_op.actions) == 1
    assert res_op.actions[0].purpose == "RX" and res_op.actions[0].limit_price == D("0.1200")

    # (2) Naked / under-covered short (prot_pos == 0 or prot_pos < buy_qty) bypasses DC-01 immediately
    for prot_q in (ZERO, D("0.1")):
        ep_nk, cmds_nk, facts_nk, cfg_nk, auth_nk = _stage2_rx_setup(
            side="call",
            short_strike=D("50000"),
            long_strike=D("52000"),
            spot_usd=D("51000"),
            short_qty=D("0.2"),
            prot_qty=prot_q,
            short_ask=D("0.1200"),
            short_mark=D("0.0300"),
            short_max=D("0.2000"),
            long_bid=D("0.0100"),
        )
        res_nk = policy.evaluate_step(
            episode=ep_nk,
            commands=cmds_nk,
            venue_events=(),
            facts=facts_nk,
            capital_auth=auth_nk,
            p5_contract=None,
            now_ms=BASE_NOW,
            config=cfg_nk,
            require_p5_facts=False,
            dcod_confirmed=True,
        )
        assert len(res_nk.actions) == 1
        assert res_nk.actions[0].purpose == "RX" and res_nk.actions[0].limit_price == D("0.1200")

    # (3) Stale long_book OR missing long bid degrades long_rec_total safely to ZERO without raising
    # Pure stress_loss for Call 50,000/52,000 (qty=0.2) = 0.00769231 -> u_gross = 0.03846155 -> p_dom_tick = 0.0380
    for stale_ts, l_bid in ((BASE_NOW - 10_000, D("0.0100")), (BASE_NOW, None)):
        # Ask at 0.0420 (would pass with long_rec=0.0100, but MUST block when long_book degraded -> long_rec=0)
        ep_deg, cmds_deg, facts_deg, cfg_deg, auth_deg = _stage2_rx_setup(
            side="call",
            short_strike=D("50000"),
            long_strike=D("52000"),
            spot_usd=D("51000"),
            short_ask=D("0.0420"),
            short_mark=D("0.0300"),
            long_bid=l_bid,
            long_fetched_at_ms=stale_ts,
        )
        res_deg = policy.evaluate_step(
            episode=ep_deg,
            commands=cmds_deg,
            venue_events=(),
            facts=facts_deg,
            capital_auth=auth_deg,
            p5_contract=None,
            now_ms=BASE_NOW,
            config=cfg_deg,
            require_p5_facts=False,
            dcod_confirmed=True,
        )
        assert res_deg.actions == ()
        assert "RX_STAGE2_SPREAD_DOMINANCE_WAIT" in res_deg.notes

        # Ask at 0.0380 (<= pure stress p_dom) passes cleanly even with degraded long_book
        ep_deg_ok, cmds_deg_ok, facts_deg_ok, cfg_deg_ok, auth_deg_ok = _stage2_rx_setup(
            side="call",
            short_strike=D("50000"),
            long_strike=D("52000"),
            spot_usd=D("51000"),
            short_ask=D("0.0380"),
            short_mark=D("0.0300"),
            long_bid=l_bid,
            long_fetched_at_ms=stale_ts,
        )
        res_deg_ok = policy.evaluate_step(
            episode=ep_deg_ok,
            commands=cmds_deg_ok,
            venue_events=(),
            facts=facts_deg_ok,
            capital_auth=auth_deg_ok,
            p5_contract=None,
            now_ms=BASE_NOW,
            config=cfg_deg_ok,
            require_p5_facts=False,
            dcod_confirmed=True,
        )
        assert len(res_deg_ok.actions) == 1
        assert res_deg_ok.actions[0].purpose == "RX" and res_deg_ok.actions[0].limit_price == D("0.0380")

    # (4) Stage-1 still emits RX_STAGE1_GUARD_WAIT (never RX_STAGE2_SPREAD_DOMINANCE_WAIT)
    ep_s1, cmds_s1, facts_s1, cfg_s1, auth_s1 = _stage2_rx_setup(
        side="call",
        short_strike=D("50000"),
        long_strike=D("52000"),
        spot_usd=D("51000"),
        short_ask=D("0.0450"),
        short_mark=D("0.0300"),
        long_bid=D("0.0100"),
        dt_ms=500,  # Stage-1 (< 3000ms)
        rx_quote_samples=0,
    )
    res_s1 = policy.evaluate_step(
        episode=ep_s1,
        commands=cmds_s1,
        venue_events=(),
        facts=facts_s1,
        capital_auth=auth_s1,
        p5_contract=None,
        now_ms=BASE_NOW,
        config=cfg_s1,
        require_p5_facts=False,
        dcod_confirmed=True,
    )
    assert res_s1.actions == ()
    assert "RX_STAGE1_GUARD_WAIT" in res_s1.notes
    assert "RX_STAGE2_SPREAD_DOMINANCE_WAIT" not in res_s1.notes

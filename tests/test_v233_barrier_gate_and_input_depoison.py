from __future__ import annotations

import copy
import datetime as dt
import json
import math
from pathlib import Path
from typing import Any

import pytest

from tools import astra_deal_runner_v1 as deal_runner
from tools import astra_decision_seal_v1 as seal
from tools import astra_player_input_v1 as player_input
from tools.cognitive import default_v1
from tests import test_runtime_fault_isolation as rfi
from tests import test_v22_e2e_pipeline as e2e
from tests import test_v232_tp_off_vol_gate_m1_silence as v232

MINUTE = 60_000
HOUR = 3_600_000


def _build_src_for_barriers(
    *,
    spot_usd: float,
    dvol_pct: float,
    tau_hours: float,
    put_d_nominal: float | None,
    call_d_nominal: float | None,
) -> tuple[dict[str, Any], int, int]:
    """Build a minimal valid src_doc whose Put/Call strikes match exact target nominal barrier multiples."""
    read_ms = int(dt.datetime(2026, 12, 11, 16, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
    # e2e._make_case_and_card sets card["read_at_ms"] = now_ms, so pass now_ms=read_ms for exact tau_hours.
    expiry_ms = read_ms + int(round(tau_hours * HOUR))
    tau_years = (expiry_ms - read_ms) / (365.0 * 86_400_000.0)
    em_usd = spot_usd * (dvol_pct / 100.0) * math.sqrt(tau_years)
    cases: list[dict[str, Any]] = []
    cards: list[dict[str, Any]] = []
    if put_d_nominal is not None:
        ks_p = spot_usd - put_d_nominal * em_usd
        kl_p = ks_p - 2_000.0
        c_p, card_p = e2e._make_case_and_card(
            side="put",
            short_inst=f"BTC-12DEC26-{int(round(ks_p))}-P",
            long_inst=f"BTC-12DEC26-{int(round(kl_p))}-P",
            short_strike=ks_p,
            long_strike=kl_p,
            expiry_ms=expiry_ms,
            now_ms=read_ms,
            spot_usd=spot_usd,
        )
        card_p["read_at_ms"] = read_ms
        card_p["index_usd"] = spot_usd
        cases.append(c_p)
        cards.append(card_p)
    if call_d_nominal is not None:
        ks_c = spot_usd + call_d_nominal * em_usd
        kl_c = ks_c + 2_000.0
        c_c, card_c = e2e._make_case_and_card(
            side="call",
            short_inst=f"BTC-12DEC26-{int(round(ks_c))}-C",
            long_inst=f"BTC-12DEC26-{int(round(kl_c))}-C",
            short_strike=ks_c,
            long_strike=kl_c,
            expiry_ms=expiry_ms,
            now_ms=read_ms,
            spot_usd=spot_usd,
        )
        card_c["read_at_ms"] = read_ms
        card_c["index_usd"] = spot_usd
        cases.append(c_c)
        cards.append(card_c)
    return {"cases": cases, "cards": cards}, read_ms, expiry_ms


def _make_custom_strike_deribit_fixture(
    *,
    expiry_ms: int,
    now_ms: int,
    spot_usd: float,
    put_short_strike: int,
    call_short_strike: int,
    dvol_pct: float,
    rv_4h_pct: float,
    slot_ms: int,
) -> dict[str, Any]:
    """Build a full mock Deribit fixture whose 0.24-delta strikes land on exact chosen put/call strikes."""
    d_utc = dt.datetime.fromtimestamp(expiry_ms / 1000.0, tz=dt.timezone.utc)
    code = f"{d_utc.day}{d_utc.strftime('%b').upper()}{str(d_utc.year)[-2:]}"
    put_short = f"BTC-{code}-{put_short_strike}-P"
    put_long = f"BTC-{code}-{put_short_strike - 2000}-P"
    call_short = f"BTC-{code}-{call_short_strike}-C"
    call_long = f"BTC-{code}-{call_short_strike + 2000}-C"

    def _inst(name: str, strike: float, otype: str, delta: float, bid: float, ask: float) -> dict[str, Any]:
        return {
            "instrument_name": name,
            "kind": "option",
            "base_currency": "BTC",
            "settlement_currency": "BTC",
            "quote_currency": "BTC",
            "counter_currency": "USD",
            "price_index": "btc_usd",
            "instrument_type": "reversed",
            "option_type": otype,
            "strike": float(strike),
            "expiration_timestamp": expiry_ms,
            "settlement_period": "day",
            "is_active": True,
            "state": "open",
            "min_trade_amount": 0.1,
            "contract_size": 1.0,
            "tick_size": 0.0001,
            "taker_commission": 0.0,
            "maker_commission": 0.0,
            "greeks": {"delta": delta},
            "delta_observed_at_ms": now_ms - 1_000,
            "bid_price": bid,
            "ask_price": ask,
            "mark_price": round((bid + ask) / 2.0, 5),
        }

    instruments = [
        _inst(put_short, put_short_strike, "put", -0.24, 0.0080, 0.0082),
        _inst(put_long, put_short_strike - 2000, "put", -0.10, 0.0020, 0.0022),
        _inst(call_short, call_short_strike, "call", 0.24, 0.0080, 0.0082),
        _inst(call_long, call_short_strike + 2000, "call", 0.10, 0.0020, 0.0022),
    ]
    by_name = {i["instrument_name"]: i for i in instruments}

    def _ob(name: str, delta: float, bid: float, ask: float) -> dict[str, Any]:
        return {
            "instrument_name": name,
            "state": "open",
            "timestamp": now_ms - 1_000,
            "index_price": spot_usd,
            "mark_price": round((bid + ask) / 2.0, 5),
            "mark_iv": dvol_pct,
            "greeks": {"delta": delta, "gamma": 0.0001, "vega": 10.0, "theta": -50.0},
            "bids": [[bid, 2.5]],
            "asks": [[ask, 2.5]],
        }

    order_books = {
        put_short: _ob(put_short, -0.24, 0.0080, 0.0082),
        put_long: _ob(put_long, -0.10, 0.0020, 0.0022),
        call_short: _ob(call_short, 0.24, 0.0080, 0.0082),
        call_long: _ob(call_long, 0.10, 0.0020, 0.0022),
    }
    book_summary = [
        {"instrument_name": put_short, "underlying_price": spot_usd, "mark_iv": dvol_pct, "open_interest": 500.0},
        {"instrument_name": put_long, "underlying_price": spot_usd, "mark_iv": dvol_pct, "open_interest": 300.0},
        {"instrument_name": call_short, "underlying_price": spot_usd, "mark_iv": dvol_pct, "open_interest": 500.0},
        {"instrument_name": call_long, "underlying_price": spot_usd, "mark_iv": dvol_pct, "open_interest": 300.0},
        {"instrument_name": f"BTC-{code}-{int(round(spot_usd / 1000.0) * 1000)}-C", "underlying_price": spot_usd, "mark_iv": dvol_pct, "open_interest": 900.0},
    ]
    last_min = (now_ms // MINUTE) * MINUTE
    index_points = [[last_min - i * MINUTE, spot_usd] for i in range(30 * 60, -1, -1)]
    last_hr = ((now_ms - HOUR) // HOUR) * HOUR
    tv_ticks = [last_hr - i * HOUR for i in range(40, -1, -1)]
    tv_close = [spot_usd * (1.0 + (0.002 if i % 2 == 0 else -0.002)) for i in range(len(tv_ticks))]
    return {
        "instruments": instruments,
        "by_name": by_name,
        "order_books": order_books,
        "book_summary": book_summary,
        "index_points": index_points,
        "tv_chart": {"status": "ok", "ticks": tv_ticks, "close": tv_close},
        "tv_chart_1m": v232._make_1m_chart_for_target_rv(slot_ms, target_rv_pct=rv_4h_pct, spot_usd=spot_usd),
        "dvol_data": v232._make_dvol_payload(slot_ms, dvol_pct),
        "spot_usd": spot_usd,
        "book_ts_ms": now_ms - 1_000,
    }


def test_barrier_gate_collapse_vs_vrp_calm_vs_asymmetric_and_invalid_geometry() -> None:
    assert deal_runner.DEFAULT_TABLE_EFFECTIVE_BARRIER_MIN == 0.76

    # 1. Bilateral inward-rounding collapse: d_P=0.65, d_C=0.68, rv/dvol=1.00 -> d_eff_table=0.68 < 0.76
    src_col, _, _ = _build_src_for_barriers(
        spot_usd=50_000.0, dvol_pct=70.0, tau_hours=16.0, put_d_nominal=0.65, call_d_nominal=0.68
    )
    vol_100 = {"status": "ok", "dvol_pct": 70.0, "rv_4h_dvol_ratio": 1.00}
    res_col = deal_runner.evaluate_table_effective_barrier_gate(src_col, vol_100)
    assert res_col["status"] == "blocked_barrier_collapse"
    assert res_col["reason"] == "HAND_NOT_DEALT_BARRIER_COLLAPSE"
    assert res_col["schema"] == "table_barrier_gate@1.0.0"
    assert abs(res_col["d_eff_table"] - 0.68) < 1e-5
    assert abs(res_col["sides"]["put"]["d_eff"] - 0.65) < 1e-5
    assert abs(res_col["sides"]["call"]["d_eff"] - 0.68) < 1e-5

    # Exact threshold tolerance check: 0.76 passes, 0.7599 blocks
    src_eq, _, _ = _build_src_for_barriers(
        spot_usd=50_000.0, dvol_pct=70.0, tau_hours=16.0, put_d_nominal=0.76, call_d_nominal=0.60
    )
    res_eq = deal_runner.evaluate_table_effective_barrier_gate(src_eq, vol_100)
    assert res_eq["status"] == "ok" and abs(res_eq["d_eff_table"] - 0.76) < 1e-5

    src_below, _, _ = _build_src_for_barriers(
        spot_usd=50_000.0, dvol_pct=70.0, tau_hours=16.0, put_d_nominal=0.7599, call_d_nominal=0.60
    )
    res_below = deal_runner.evaluate_table_effective_barrier_gate(src_below, vol_100)
    assert res_below["status"] == "blocked_barrier_collapse" and abs(res_below["d_eff_table"] - 0.7599) < 1e-5

    # 2. High positive VRP calm period protection: d_P=0.62, d_C=0.64, rv/dvol=0.50 -> denom=0.75, d_eff_table=0.8533 >= 0.76
    src_vrp, _, _ = _build_src_for_barriers(
        spot_usd=50_000.0, dvol_pct=70.0, tau_hours=16.0, put_d_nominal=0.62, call_d_nominal=0.64
    )
    vol_calm = {"status": "ok", "dvol_pct": 70.0, "rv_4h_dvol_ratio": 0.50}
    res_vrp = deal_runner.evaluate_table_effective_barrier_gate(src_vrp, vol_calm)
    assert res_vrp["status"] == "ok"
    assert res_vrp["eff_vol_denom"] == 0.75
    assert abs(res_vrp["d_eff_table"] - (0.64 / 0.75)) < 1e-5

    # 3. Asymmetric whole-table retention: d_eff_put=0.88 >= 0.76, d_eff_call=0.61 < 0.76 -> passes WITHOUT dropping call!
    src_asym, _, _ = _build_src_for_barriers(
        spot_usd=50_000.0, dvol_pct=70.0, tau_hours=16.0, put_d_nominal=0.88, call_d_nominal=0.61
    )
    before_cases = copy.deepcopy(src_asym["cases"])
    before_cards = copy.deepcopy(src_asym["cards"])
    res_asym = deal_runner.evaluate_table_effective_barrier_gate(src_asym, vol_100)
    assert res_asym["status"] == "ok"
    assert abs(res_asym["d_eff_table"] - 0.88) < 1e-5
    assert abs(res_asym["sides"]["call"]["d_eff"] - 0.61) < 1e-5
    assert src_asym["cases"] == before_cases and src_asym["cards"] == before_cards

    # 4. Single-side table works cleanly
    src_one, _, _ = _build_src_for_barriers(
        spot_usd=50_000.0, dvol_pct=70.0, tau_hours=16.0, put_d_nominal=0.82, call_d_nominal=None
    )
    res_one = deal_runner.evaluate_table_effective_barrier_gate(src_one, vol_100)
    assert res_one["status"] == "ok" and list(res_one["sides"].keys()) == ["put"]

    # 5. Invalid inputs & non-strict OTM geometry -> DATA_BLOCKED (never passes, never mislabels as collapse)
    src_bad_put = copy.deepcopy(src_asym)
    src_bad_put["cards"][0]["index_usd"] = src_bad_put["cases"][0]["layers"]["L1"][0]["values"]["short_strike_usd"]  # S_0 == K_put
    res_bad_p = deal_runner.evaluate_table_effective_barrier_gate(src_bad_put, vol_100)
    assert res_bad_p["status"] == "data_blocked" and res_bad_p["reason"] == "barrier_gate_invalid_candidate_geometry"

    src_bad_call = copy.deepcopy(src_asym)
    src_bad_call["cards"][1]["index_usd"] = src_bad_call["cases"][1]["layers"]["L1"][0]["values"]["short_strike_usd"] + 10.0  # S_0 > K_call
    res_bad_c = deal_runner.evaluate_table_effective_barrier_gate(src_bad_call, vol_100)
    assert res_bad_c["status"] == "data_blocked" and res_bad_c["reason"] == "barrier_gate_invalid_candidate_geometry"

    res_dec_dvol = deal_runner.evaluate_table_effective_barrier_gate(src_asym, {"status": "ok", "dvol_pct": 0.70, "rv_4h_dvol_ratio": 1.0})
    assert res_dec_dvol["status"] == "data_blocked" and res_dec_dvol["reason"] == "barrier_gate_invalid_dvol_pct"

    res_hi_dvol = deal_runner.evaluate_table_effective_barrier_gate(src_asym, {"status": "ok", "dvol_pct": 360.0, "rv_4h_dvol_ratio": 1.0})
    assert res_hi_dvol["status"] == "data_blocked" and res_hi_dvol["reason"] == "barrier_gate_invalid_dvol_pct"

    res_neg_rv = deal_runner.evaluate_table_effective_barrier_gate(src_asym, {"status": "ok", "dvol_pct": 70.0, "rv_4h_dvol_ratio": -0.1})
    assert res_neg_rv["status"] == "data_blocked" and res_neg_rv["reason"] == "barrier_gate_invalid_rv_ratio"

    res_bool_dvol = deal_runner.evaluate_table_effective_barrier_gate(src_asym, {"status": "ok", "dvol_pct": True, "rv_4h_dvol_ratio": 1.0})
    assert res_bool_dvol["status"] == "data_blocked" and res_bool_dvol["reason"] == "barrier_gate_invalid_vol_inputs"

    res_nan_thr = deal_runner.evaluate_table_effective_barrier_gate(src_asym, vol_100, threshold=float("nan"))
    assert res_nan_thr["status"] == "data_blocked" and res_nan_thr["reason"] == "barrier_gate_invalid_threshold"


def test_deal_runner_barrier_collapse_latch_idempotency_and_cross_day_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Day 1: 2026-12-11 16:00 UTC -> expiry 2026-12-12 08:00 UTC (non-event date)
    slot1 = int(dt.datetime(2026, 12, 11, 16, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
    exp1 = slot1 + 16 * HOUR
    t1_1601 = slot1 + 60_000
    t1_1606 = slot1 + 6 * MINUTE
    fake_now = [t1_1601]
    monkeypatch.setattr(deal_runner.time, "time", lambda: fake_now[0] / 1000.0)

    # At spot=50_000, dvol=75%, tau=16h -> em_dvol ≈ 1602.7 USD.
    # Choose strikes 49_000-P (d=0.624) & 51_000-C (d=0.624) with rv/dvol=1.0 -> d_eff_table ≈ 0.624 < 0.76!
    plan1 = rfi._write_plan_for_slot(tmp_path, "plan_d1.json", slot1, expiry_offset_ms=exp1 - slot1)
    state = _make_custom_strike_deribit_fixture(
        expiry_ms=exp1,
        now_ms=t1_1601,
        spot_usd=50_000.0,
        put_short_strike=49_000,
        call_short_strike=51_000,
        dvol_pct=75.0,
        rv_4h_pct=75.0,
        slot_ms=slot1,
    )

    with rfi._full_deribit_http_server(state) as d_url:
        monkeypatch.setenv("ASTRA_DERIBIT_PUBLIC_URL", d_url)
        dos_root = tmp_path / "dos_bar"
        cd_file = tmp_path / "cd_bar.json"
        with rfi._responses_server(lambda body: rfi._script(body, side="put", rule="new_entry")) as (ep_url, posted):
            monkeypatch.setenv("LLM_API_KEY", "test-key")
            monkeypatch.setenv("LLM_BASE_URL", ep_url)
            monkeypatch.setenv("LLM_MODEL", "gpt-test")

            # Run 1 (16:01 UTC): collapses -> HAND_NOT_DEALT_BARRIER_COLLAPSE, writes barrier_skips latch, 0 hand_dir, 0 LLM
            rc1 = deal_runner.main([
                "--root", str(dos_root),
                "--archive", str(tmp_path / "no_arch"),
                "--snapshots-jsonl", str(tmp_path / "no_snap.jsonl"),
                "--current-map-path", str(tmp_path / "no_map.json"),
                "--cooldown-file", str(cd_file),
                "--cognitive-spec", str(rfi.OFFICIAL_COG_SPEC),
                "--plan", str(plan1),
            ])
            assert rc1 == 0
            out1 = json.loads(capsys.readouterr().out.strip())
            r1 = out1["results"][0]
            assert r1["status"] == "HAND_NOT_DEALT_BARRIER_COLLAPSE"
            assert r1["latched"] is False
            assert r1["barrier_gate"]["d_eff_table"] < 0.76
            assert len(posted) == 0
            assert not (dos_root / "dossiers").exists()
            latch_files = list((dos_root / "barrier_skips").glob("*.json"))
            assert len(latch_files) == 1

            # Run 2 (16:06 UTC): latch short-circuits with ZERO Deribit requests & ZERO LLM calls!
            fake_now[0] = t1_1606
            monkeypatch.setenv("ASTRA_DERIBIT_PUBLIC_URL", "http://127.0.0.1:1")  # unreachable if any network call tried!
            rc2 = deal_runner.main([
                "--root", str(dos_root),
                "--archive", str(tmp_path / "no_arch"),
                "--snapshots-jsonl", str(tmp_path / "no_snap.jsonl"),
                "--current-map-path", str(tmp_path / "no_map.json"),
                "--cooldown-file", str(cd_file),
                "--cognitive-spec", str(rfi.OFFICIAL_COG_SPEC),
                "--plan", str(plan1),
            ])
            assert rc2 == 0
            out2 = json.loads(capsys.readouterr().out.strip())
            r2 = out2["results"][0]
            assert r2["status"] == "HAND_NOT_DEALT_BARRIER_COLLAPSE"
            assert r2["latched"] is True
            assert len(posted) == 0
            assert not (dos_root / "dossiers").exists()

            # Day 2 (2026-12-12 16:01 UTC): new slot_ms/hand_id is completely isolated from Day 1 latch -> deals cleanly!
            slot2 = slot1 + 24 * HOUR
            exp2 = slot2 + 16 * HOUR
            t2_1601 = slot2 + 60_000
            fake_now[0] = t2_1601
            plan2 = rfi._write_plan_for_slot(tmp_path, "plan_d2.json", slot2, expiry_offset_ms=exp2 - slot2)
            state2 = _make_custom_strike_deribit_fixture(
                expiry_ms=exp2,
                now_ms=t2_1601,
                spot_usd=50_000.0,
                put_short_strike=48_000,   # d_eff ≈ 1.25 >= 0.76
                call_short_strike=52_000,  # d_eff ≈ 1.25 >= 0.76
                dvol_pct=75.0,
                rv_4h_pct=75.0,
                slot_ms=slot2,
            )
            with rfi._full_deribit_http_server(state2) as d_url2:
                monkeypatch.setenv("ASTRA_DERIBIT_PUBLIC_URL", d_url2)
                rc3 = deal_runner.main([
                    "--root", str(dos_root),
                    "--archive", str(tmp_path / "no_arch"),
                    "--snapshots-jsonl", str(tmp_path / "no_snap.jsonl"),
                    "--current-map-path", str(tmp_path / "no_map.json"),
                    "--cooldown-file", str(cd_file),
                    "--cognitive-spec", str(rfi.OFFICIAL_COG_SPEC),
                    "--plan", str(plan2),
                ])
                assert rc3 == 0
                assert len(posted) == 1
                assert len(list((dos_root / "dossiers").glob("Deribit_BTC_20261213T080000Z/hands/hand_*/decision.json"))) == 1


def test_deal_runner_asymmetric_table_retains_both_sides_and_hides_barrier_gate_from_input_md(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    slot_ms = int(dt.datetime(2026, 12, 11, 16, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
    expiry_ms = slot_ms + 16 * HOUR
    t_1601 = slot_ms + 60_000
    monkeypatch.setattr(deal_runner.time, "time", lambda: t_1601 / 1000.0)

    # At spot=50_000, dvol=75%, rv=75% (denom=1.0), em_dvol ≈ 1602.7:
    # Put 48_500 -> d_eff ≈ 0.936 >= 0.76; Call 51_000 -> d_eff ≈ 0.624 < 0.76.
    plan_file = rfi._write_plan_for_slot(tmp_path, "plan_asym.json", slot_ms, expiry_offset_ms=expiry_ms - slot_ms)
    state = _make_custom_strike_deribit_fixture(
        expiry_ms=expiry_ms,
        now_ms=t_1601,
        spot_usd=50_000.0,
        put_short_strike=48_500,
        call_short_strike=51_000,
        dvol_pct=75.0,
        rv_4h_pct=75.0,
        slot_ms=slot_ms,
    )

    with rfi._full_deribit_http_server(state) as d_url:
        monkeypatch.setenv("ASTRA_DERIBIT_PUBLIC_URL", d_url)
        dos_root = tmp_path / "dos_asym"
        cd_file = tmp_path / "cd_asym.json"
        with rfi._responses_server(lambda body: rfi._script(body, side="put", rule="new_entry")) as (ep_url, posted):
            monkeypatch.setenv("LLM_API_KEY", "test-key")
            monkeypatch.setenv("LLM_BASE_URL", ep_url)
            monkeypatch.setenv("LLM_MODEL", "gpt-test")

            rc = deal_runner.main([
                "--root", str(dos_root),
                "--archive", str(tmp_path / "no_arch"),
                "--snapshots-jsonl", str(tmp_path / "no_snap.jsonl"),
                "--current-map-path", str(tmp_path / "no_map.json"),
                "--cooldown-file", str(cd_file),
                "--cognitive-spec", str(rfi.OFFICIAL_COG_SPEC),
                "--plan", str(plan_file),
            ])
            assert rc == 0
            assert len(posted) == 1
            hand_dirs = list((dos_root / "dossiers").glob("Deribit_BTC_*/hands/hand_*"))
            assert len(hand_dirs) == 1
            hdir = hand_dirs[0]

            # Seal verification passes 100% with barrier_gate persisted in source.json
            verified = seal.verify_sealed_hand_decision(hdir)
            assert verified["decision_sha256"] and verified["decision"]["judgment"]["action"] == "Accept"

            src_doc = json.loads((hdir / "evidence" / "source.json").read_text(encoding="utf-8"))
            assert src_doc["barrier_gate"]["status"] == "ok"
            assert src_doc["barrier_gate"]["d_eff_table"] >= 0.76
            assert src_doc["barrier_gate"]["sides"]["put"]["d_eff"] >= 0.76
            assert src_doc["barrier_gate"]["sides"]["call"]["d_eff"] < 0.76
            # Whole-table preservation iron law: BOTH put and call remain intact!
            assert len(src_doc["cases"]) == 2 and len(src_doc["cards"]) == 2
            assert {c["side"] for c in src_doc["cards"]} == {"put", "call"}

            # input.md contains both candidates and NEVER leaks barrier_gate or d_eff internal fields!
            input_md = (hdir / "evidence" / "input.md").read_text(encoding="utf-8")
            assert "48,500" in input_md and "46,500" in input_md
            assert "51,000" in input_md and "53,000" in input_md
            assert "barrier_gate" not in input_md
            assert "d_eff" not in input_md
            assert "d_eff_table" not in input_md


def test_player_input_depoisoning_strict_profile_and_legacy_parity() -> None:
    assert player_input.RENDER_VERSION == "player_input_p0_strict@1.5"
    assert default_v1.DefaultCognitivePlugin.render_version == "player_input_p0_strict@1.5"
    assert default_v1.DefaultCognitivePlugin.version == "player_initial_system@1.7-underwriting+render-1.5"

    from tests import test_cce_r1_evidence_integrity as cce1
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

    p0_text = player_input.build_input(
        put_case, call_case, put_card, call_card, input_profile="p0_strict@1"
    )
    # Removed toxic phrases must NOT appear in strict profile
    assert "因平局弃权" not in p0_text
    assert "仍作有条件的Accept选择" not in p0_text
    assert "距离、OI、穿越次数不单独决定选侧" not in p0_text
    assert "至少一侧责任路径条件可接受时，必须Accept" not in p0_text
    assert "至少一侧可接受就必须Accept" not in p0_text
    assert "也须纳入该侧最强反证审查" not in p0_text
    # New depoisoned clauses must appear
    assert "存在责任路径条件清晰可接受的一侧时，输出Accept并择优选侧" in p0_text
    assert "在本期预期波动尺度下的短腿余量是一阶基础边界" in p0_text
    assert "严禁为维持发牌而编造优势或强行Accept" in p0_text
    assert "严格区分价格顺势位移脱离旧成交区所留下的历史越界痕迹" in p0_text
    assert "亦不构成逆势转向另一侧的反证" in p0_text

    # Non-ARD branch also removes forced "必须Accept"
    p0_no_ard = player_input.build_input(
        put_case, call_case, put_card, call_card, include_ard=False, input_profile="p0_strict@1"
    )
    assert "必须Accept" not in p0_no_ard
    assert "存在清晰可接受一侧时输出Accept并选侧" in p0_no_ard

    # Legacy v1 profile remains untouched for historical parity
    legacy_text = player_input.build_input(
        put_case, call_case, put_card, call_card, input_profile="legacy_v1"
    )
    assert "至少一侧责任路径条件可接受时，必须Accept并选侧" in legacy_text
    assert "不编造优势或因平局弃权" in legacy_text
    assert "也须纳入该侧最强反证审查" in legacy_text


def test_deal_runner_barrier_gate_data_blocked_does_not_write_latch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    slot_ms = int(dt.datetime(2026, 12, 11, 16, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
    expiry_ms = slot_ms + 16 * HOUR
    t_1601 = slot_ms + 60_000
    monkeypatch.setattr(deal_runner.time, "time", lambda: t_1601 / 1000.0)

    plan_file = rfi._write_plan_for_slot(tmp_path, "plan_db.json", slot_ms, expiry_offset_ms=expiry_ms - slot_ms)
    state = _make_custom_strike_deribit_fixture(
        expiry_ms=expiry_ms,
        now_ms=t_1601,
        spot_usd=50_000.0,
        put_short_strike=48_500,
        call_short_strike=51_500,
        dvol_pct=75.0,
        rv_4h_pct=75.0,
        slot_ms=slot_ms,
    )
    # Inject invalid DVOL into vol_gate (e.g., corrupted out-of-range 500.0%) to trigger data_blocked
    orig_vol_gate = deal_runner.market_snap.capture_vol_regime_gate

    def _bad_dvol_vol_gate(*args, **kwargs):
        res = orig_vol_gate(*args, **kwargs)
        res["dvol_pct"] = 500.0
        return res

    monkeypatch.setattr(deal_runner.market_snap, "capture_vol_regime_gate", _bad_dvol_vol_gate)

    with rfi._full_deribit_http_server(state) as d_url:
        monkeypatch.setenv("ASTRA_DERIBIT_PUBLIC_URL", d_url)
        dos_root = tmp_path / "dos_db"
        cd_file = tmp_path / "cd_db.json"
        with rfi._responses_server(lambda body: rfi._script(body, side="put", rule="new_entry")) as (ep_url, posted):
            monkeypatch.setenv("LLM_API_KEY", "test-key")
            monkeypatch.setenv("LLM_BASE_URL", ep_url)
            monkeypatch.setenv("LLM_MODEL", "gpt-test")

            rc = deal_runner.main([
                "--root", str(dos_root),
                "--archive", str(tmp_path / "no_arch"),
                "--snapshots-jsonl", str(tmp_path / "no_snap.jsonl"),
                "--current-map-path", str(tmp_path / "no_map.json"),
                "--cooldown-file", str(cd_file),
                "--cognitive-spec", str(rfi.OFFICIAL_COG_SPEC),
                "--plan", str(plan_file),
            ])
            assert rc == 0
            out = json.loads(capsys.readouterr().out)
            res = out["results"][0]
            assert res["status"] == "DATA_BLOCKED"
            assert res["barrier_gate"]["reason"] == "barrier_gate_invalid_dvol_pct"
            assert len(posted) == 0
            assert not (dos_root / "barrier_skips").exists()
            assert not (dos_root / "dossiers").exists()

            # Corrupted latch file with non-int slot_ms safely returns None instead of raising
            bad_latch = deal_runner._barrier_skip_latch_path(dos_root, "D1", "H1")
            bad_latch.parent.mkdir(parents=True, exist_ok=True)
            bad_latch.write_text(json.dumps({
                "status": "HAND_NOT_DEALT_BARRIER_COLLAPSE",
                "dossier_id": "D1",
                "hand_id": "H1",
                "slot_ms": "corrupted",
            }), encoding="utf-8")
            assert deal_runner._read_barrier_skip_latch(dos_root, "D1", "H1", slot_ms) is None


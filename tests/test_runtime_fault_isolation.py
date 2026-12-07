"""Runtime Fault-Domain Isolation & Core Priority Verification Suite (V2.3.1).

End-to-end adversarial & functional proofs that formal financial execution
(`deal_runner`, `ExecutionCoordinator`, `hold_reviewer`, `settle`) runs to
completion with Workbench stopped, KPF/MAP/GEX/archive degraded or absent,
background cooldown/lock storms active, and strict fail-closed financial gates intact.
"""
from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from tools import astra_deal_runner_v1 as deal_runner
from tools import astra_decision_seal_v1 as seal
from tools import astra_deribit_cooldown_v1 as deribit_cooldown
from tools import astra_deribit_public_v1 as deribit_pub
from tools import astra_exec_contracts_v1 as contracts
from tools import astra_exec_store_v1 as store_mod
from tools import astra_execution_coordinator_v1 as coord_mod
from tools import astra_expiry_gamma_v1 as expiry_gamma
from tools import astra_hold_reviewer_v1 as hold_reviewer
from tools import astra_map_data_server_v24 as map_data
from tools import astra_market_snapshot_v1 as market_snap
from tools import astra_player_dossier_v1 as player_dossier
from tools import astra_workbench_v20 as workbench
from tools import xxproject_server_health_v1 as health_v1
from tests import test_astra_exec_p2_integration as exec_p2
from tests import test_astra_workbench_v20 as wb_test
from tests import test_p5_exec_unified_joint as joint
from tests.test_v21_instruction_joint import _responses_server, _script
from tests.test_v22_inprocess_m1 import _ChartMockAdapter
from tests.test_v222_migration_integrity import (
    OFFICIAL_COG_SPEC,
    OFFICIAL_PLAN_PATH,
    _install_hold_direct_evidence,
    _make_p0_case,
    _write_hold_snapshots_jsonl,
    _write_plan_for_slot,
)
from tests.test_v224_closure_adversarial import _hold_sse_response


ROOT = Path(__file__).resolve().parents[1]
MINUTE = 60_000
HOUR = 3_600_000


def _exp_code(expiry_ms: int) -> str:
    return expiry_gamma.expiry_code(expiry_ms)


def _next_daily_08_utc_ms(now_ms: int) -> int:
    d = dt.datetime.fromtimestamp(now_ms / 1000.0, tz=dt.timezone.utc).replace(hour=8, minute=0, second=0, microsecond=0)
    while int(d.timestamp() * 1000) - now_ms < 14 * HOUR:
        d += dt.timedelta(days=1)
    return int(d.timestamp() * 1000)


def _live_deribit_fixture(expiry_ms: int, now_ms: int, *, include_call: bool = True, spot_usd: float = 62_000.0):
    code = _exp_code(expiry_ms)
    put_short = f"BTC-{code}-58000-P"
    put_long = f"BTC-{code}-56000-P"
    call_short = f"BTC-{code}-66000-C"
    call_long = f"BTC-{code}-68000-C"

    def _opt(name: str, side: str, strike: int, delta: float, bid: float, ask: float, mark: float) -> dict[str, Any]:
        return {
            "instrument_name": name,
            "expiration_timestamp": expiry_ms,
            "settlement_currency": "BTC",
            "base_currency": "BTC",
            "quote_currency": "BTC",
            "counter_currency": "USD",
            "price_index": "btc_usd",
            "instrument_type": "reversed",
            "settlement_period": "day",
            "contract_size": 1,
            "min_trade_amount": 0.1,
            "taker_commission": 0.0,
            "kind": "option",
            "option_type": side,
            "strike": strike,
            "is_active": True,
            "state": "open",
            "greeks": {"delta": delta},
            "delta_observed_at_ms": now_ms - 1_000,
            "bid_price": bid,
            "ask_price": ask,
            "mark_price": mark,
        }

    instruments: list[dict[str, Any]] = [
        _opt(put_short, "put", 58_000, -0.24, 0.0110, 0.0115, 0.0112),
        _opt(put_long, "put", 56_000, -0.14, 0.0055, 0.0060, 0.0057),
    ]
    if include_call:
        instruments.extend([
            _opt(call_short, "call", 66_000, 0.24, 0.0105, 0.0110, 0.0107),
            _opt(call_long, "call", 68_000, 0.14, 0.0050, 0.0055, 0.0052),
        ])
    else:
        instruments.extend([
            _opt(f"BTC-{code}-62500-C", "call", 62_500, 0.60, 0.0250, 0.0260, 0.0255),
            _opt(f"BTC-{code}-64500-C", "call", 64_500, 0.35, 0.0140, 0.0150, 0.0145),
        ])

    by_name = {r["instrument_name"]: r for r in instruments}
    order_books: dict[str, dict[str, Any]] = {}
    book_summary: list[dict[str, Any]] = []
    for name, row in by_name.items():
        order_books[name] = {
            "instrument_name": name,
            "state": "open",
            "timestamp": now_ms - 1_000,
            "index_price": spot_usd,
            "mark_price": row["mark_price"],
            "greeks": dict(row["greeks"]),
            "bids": [[row["bid_price"], 5.0]],
            "asks": [[row["ask_price"], 5.0]],
        }
        book_summary.append({
            "instrument_name": name,
            "underlying_price": spot_usd,
            "mark_iv": 55.0,
            "open_interest": 800.0 if row["strike"] == 58_000 else 150.0,
        })
    # Include ATM options in book_summary so expiry_gamma computes a non-None expected-move pin
    book_summary.extend([
        {"instrument_name": f"BTC-{code}-{int(spot_usd)}-P", "underlying_price": spot_usd, "mark_iv": 55.0, "open_interest": 900.0},
        {"instrument_name": f"BTC-{code}-{int(spot_usd)}-C", "underlying_price": spot_usd, "mark_iv": 55.0, "open_interest": 900.0},
    ])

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
        "put_short": put_short,
        "put_long": put_long,
        "call_short": call_short,
        "call_long": call_long,
    }


@contextmanager
def _full_deribit_http_server(state: dict[str, Any]):
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args):
            return

        def _send_result(self, result: Any, status: int = 200):
            body = json.dumps({"jsonrpc": "2.0", "result": result}).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            method = parsed.path.split("/api/v2/", 1)[-1] if "/api/v2/" in parsed.path else parsed.path.lstrip("/")
            if method == "public/get_index_price":
                self._send_result({"index_price": float(state["spot_usd"])})
            elif method == "public/get_index_chart_data":
                self._send_result({"data": state["index_points"]})
            elif method == "public/get_instruments":
                self._send_result(state["instruments"])
            elif method == "public/get_instrument":
                iname = (qs.get("instrument_name") or [""])[0]
                row = state["by_name"].get(iname)
                if row is None:
                    self._send_result({"error": f"unknown:{iname}"}, status=404)
                else:
                    self._send_result(row)
            elif method == "public/get_order_book":
                iname = (qs.get("instrument_name") or [""])[0]
                ob = dict(state["order_books"][iname])
                ob["timestamp"] = int(state.get("book_ts_ms", ob["timestamp"]))
                ob["index_price"] = float(state["spot_usd"])
                self._send_result(ob)
            elif method == "public/get_book_summary_by_currency":
                self._send_result(state["book_summary"])
            elif method == "public/get_tradingview_chart_data":
                self._send_result(state["tv_chart"])
            elif method == "public/get_delivery_prices":
                self._send_result({"data": list(state.get("delivery_prices") or []), "records_total": len(state.get("delivery_prices") or [])})
            else:
                self._send_result({"error": f"unsupported:{method}"}, status=404)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_scenario1_workbench_stopped_and_sidecars_absent_full_core_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Scenario 1: With Workbench stopped and KPF/MAP/snapshots absent, formal deal -> EP/ES -> P5 -> exit settles cleanly."""
    now_ms = int(time.time() * 1000)
    slot_ms = now_ms - 30_000
    expiry_ms = _next_daily_08_utc_ms(now_ms)
    plan_file = _write_plan_for_slot(tmp_path, "plan.json", slot_ms, expiry_offset_ms=expiry_ms - slot_ms)
    plan_doc = json.loads(plan_file.read_text(encoding="utf-8"))
    fx = _live_deribit_fixture(expiry_ms, now_ms, include_call=True, spot_usd=62_000.0)
    state = {**fx, "spot_usd": 62_000.0, "book_ts_ms": now_ms - 1_000}

    with _full_deribit_http_server(state) as d_url:
        monkeypatch.setenv("ASTRA_DERIBIT_PUBLIC_URL", d_url)
        dos_root = tmp_path / "dos_dual"
        cd_file = tmp_path / "cd_dual.json"
        with _responses_server(lambda body: _script(body, side="put", rule="new_entry")) as (ep_url, posted):
            monkeypatch.setenv("LLM_API_KEY", "test-key")
            monkeypatch.setenv("LLM_BASE_URL", ep_url)
            monkeypatch.setenv("LLM_MODEL", "gpt-test")
            rc = deal_runner.main([
                "--root", str(dos_root),
                "--archive", str(tmp_path / "missing_archive"),
                "--snapshots-jsonl", str(tmp_path / "missing_snapshots.jsonl"),
                "--current-map-path", str(tmp_path / "missing_current_map.json"),
                "--cooldown-file", str(cd_file),
                "--cognitive-spec", str(OFFICIAL_COG_SPEC),
                "--plan", str(plan_file),
            ])
            assert rc == 0
            assert len(posted) == 1
        capsys.readouterr()

        decs = list((dos_root / "dossiers").glob("Deribit_BTC_*/hands/hand_*/decision.json"))
        assert len(decs) == 1
        hand_dir = decs[0].parent
        src_doc = json.loads((hand_dir / "evidence" / "source.json").read_text(encoding="utf-8"))
        assert src_doc["readiness_status"] == "SOURCE_READY" and len(src_doc["cases"]) == 2
        assert "0.24" in str(seal.extract_case_entry(src_doc["cases"][0], "L2.selection")["values"]["short_delta_target_abs"])

        # Direct admission -> EP -> ES -> TP_MANAGED -> post-ES P5 Hold Review with direct Deribit pin/RV -> REVOKE -> Settle
        dec_doc = json.loads(decs[0].read_text(encoding="utf-8"))
        sealed = seal.verify_sealed_hand_decision(hand_dir)
        _, frozen_c_ids = seal.extract_frozen_c_ids((sealed["condition_plan"] or {}).get("accepted_conditions"))
        coord_start = int(dec_doc["decided_at_ms"]) + 100
        venue = joint._new_venue_from_p5_contract(
            {
                "side": "put",
                "short_instrument": fx["put_short"],
                "long_instrument": fx["put_long"],
                "short_strike_usd": 58_000,
                "long_strike_usd": 56_000,
                "expiry_ms": expiry_ms,
            },
            now_ms=coord_start,
            spot_usd=62_000,
        )
        exec_dir = tmp_path / "exec_dual"
        exec_dir.mkdir(parents=True, exist_ok=True)
        status_path = exec_dir / "public_status.json"
        st = store_mod.ExecutionStore(exec_dir / "exec_store.sqlite")
        adp = _ChartMockAdapter(venue)
        coord = coord_mod.ExecutionCoordinator(
            mode="TESTNET",
            env_tag="tn",
            subaccount_id="sub-tn-1",
            store=st,
            adapter=adp,
            status_path=status_path,
            dossier_root=dos_root,
            config=contracts.ExecConfig(initial_qty_btc=contracts.D("0.1"), max_entry_slice_btc=contracts.D("0.1")),
        )
        try:
            coord.startup_init(now_ms=coord_start)
            coord.handle_capital_policy(
                {"entry_armed": True, "budget_cap_btc": "0.50", "max_qty_btc": "0.1", "operator": "rfi"},
                now_ms=coord_start,
                run_tick_after=False,
            )
            exec_p2._drive(coord, venue, fx["put_short"], fx["put_long"], n=8, dt_ms=5)
            ep = st.get_active_episode()
            assert ep is not None and ep.phase == contracts.LifecyclePhase.TP_MANAGED
            es_ts = ep.m1_entry_at_ms or ep.entry_closed_at_ms
            assert es_ts is not None
            while int(time.time() * 1000) < es_ts + 40:
                time.sleep(0.01)
            wall_now = int(time.time() * 1000)
            touch_ts = es_ts + 10
            state["spot_usd"] = 58_000.0
            state["index_points"] = [[touch_ts - 60_000, 62_000.0], [touch_ts, 58_000.0], [wall_now, 58_000.0]]
            fake_eg_now = max(((wall_now // HOUR) * HOUR) + 5_000, es_ts + 5_000)
            last_hr = (fake_eg_now // HOUR) * HOUR - HOUR
            state["tv_chart"] = {
                "status": "ok",
                "ticks": [last_hr - i * HOUR for i in range(40, -1, -1)],
                "close": [58_000.0 * (1.0 + (0.002 if i % 2 == 0 else -0.002)) for i in range(41)],
            }
            orig_collect_eg = hold_reviewer.market_snap.collect_direct_expiry_gamma
            with monkeypatch.context() as mc_eg:
                mc_eg.setattr(
                    hold_reviewer.market_snap,
                    "collect_direct_expiry_gamma",
                    lambda pub_client, *, expiry_ms, now_ms, clock_ms=None: orig_collect_eg(
                        pub_client, expiry_ms=expiry_ms, now_ms=max(now_ms, es_ts + 25), clock_ms=lambda: max(wall_now, es_ts + 30)
                    ),
                )
                # Direct Deribit pin & RV24 only (no Workbench, no snapshots.jsonl!)
                with _responses_server(
                    _hold_sse_response(
                        "REVOKE",
                        c_ids=list(frozen_c_ids or ["C1"]),
                        c_basis="post-ES gamma pin confirmed [E_GAMMA_PIN]",
                    )
                ) as (hold_url, hold_posted):
                    monkeypatch.setenv("LLM_BASE_URL", hold_url)
                    rc_h = hold_reviewer.main([
                        "--exec-status", str(status_path),
                        "--dossier-root", str(dos_root),
                        "--cooldown-file", str(cd_file),
                        "--deribit-base-url", d_url,
                        "--snapshots-jsonl", str(tmp_path / "missing_snapshots.jsonl"),
                    ])
                    assert rc_h == 0
                    out_h = json.loads(capsys.readouterr().out.strip())
                    assert out_h["status"] == "AI_REVOKE_AUTHORIZED", out_h
                    assert len(hold_posted) == 1
            exec_p2._drive(coord, venue, fx["put_short"], fx["put_long"], n=8, dt_ms=5_000)
            ep_done = st.get_episode(ep.episode_id)
            assert ep_done is not None and ep_done.exit_latched and ep_done.cashflow_settled is True

            # Verify Dossiers.official() settles cleanly via DeribitPublicClient even when astra_research_archive_v1 is unavailable
            exp_day_str = dt.datetime.fromtimestamp(expiry_ms / 1000.0, tz=dt.timezone.utc).date().isoformat()
            state["delivery_prices"] = [{"date": exp_day_str, "delivery_price": 62_100.0}]
            state["index_points"] = [[expiry_ms - 120_000, 62_000.0], [expiry_ms - 60_000, 62_050.0], [expiry_ms, 62_100.0]]
            with monkeypatch.context() as mc_arch:
                mc_arch.setattr(player_dossier, "archive", None)
                mc_arch.setenv("ASTRA_DERIBIT_COOLDOWN_FILE", str(cd_file))
                out_dir = player_dossier.Dossiers(dos_root, lambda: expiry_ms + 5_000).official(expiry_ms)
                outcome = json.loads((out_dir / "outcome.json").read_text(encoding="utf-8"))
                assert outcome["classification"] == "OFFICIAL" and outcome["delivery"] == 62_100.0
        finally:
            st.close()

    # Single-side MARKET_SINGLE_SIDE_ONLY deals cleanly with Workbench & sidecars completely stopped
    fx_single = _live_deribit_fixture(expiry_ms, now_ms, include_call=False, spot_usd=62_000.0)
    state_s = {**fx_single, "spot_usd": 62_000.0, "book_ts_ms": now_ms - 1_000}
    with _full_deribit_http_server(state_s) as d_url_s:
        monkeypatch.setenv("ASTRA_DERIBIT_PUBLIC_URL", d_url_s)
        dos_single = tmp_path / "dos_single"
        with _responses_server(lambda body: _script(body, side="put", rule="new_entry")) as (ep_url, posted_s):
            monkeypatch.setenv("LLM_API_KEY", "test-key")
            monkeypatch.setenv("LLM_BASE_URL", ep_url)
            monkeypatch.setenv("LLM_MODEL", "gpt-test")
            assert deal_runner.main([
                "--root", str(dos_single),
                "--archive", str(tmp_path / "missing_archive_2"),
                "--snapshots-jsonl", str(tmp_path / "missing_snapshots_2.jsonl"),
                "--current-map-path", str(tmp_path / "missing_map_2.json"),
                "--cooldown-file", str(tmp_path / "cd_single.json"),
                "--cognitive-spec", str(OFFICIAL_COG_SPEC),
                "--plan", str(plan_file),
            ]) == 0
            assert len(posted_s) == 1
            src_s = json.loads(
                list((dos_single / "dossiers").glob("Deribit_BTC_*/hands/hand_*/evidence/source.json"))[0].read_text(encoding="utf-8")
            )
            assert src_s["readiness_status"] == "MARKET_SINGLE_SIDE_ONLY"
            assert "call" in src_s["absent_sides"] and len(src_s["cases"]) == 1
    assert plan_doc["plan_id"] == "daily_r16@8"


def test_scenario2_nonessential_module_failures_and_tiered_health_deploy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario 2: Missing/stale KPF/MAP/GEX, Workbench map failures, & sidecar degradation never block core."""
    now_ms = int(time.time() * 1000)
    slot_ms = now_ms - 30_000
    expiry_ms = _next_daily_08_utc_ms(now_ms)
    plan_doc = dict(json.loads(OFFICIAL_PLAN_PATH.read_text(encoding="utf-8")), expiry_offset_ms=expiry_ms - slot_ms)
    fx = _live_deribit_fixture(expiry_ms, now_ms, include_call=True, spot_usd=62_000.0)
    state = {**fx, "spot_usd": 62_000.0, "book_ts_ms": now_ms - 1_000}

    corrupt_map = tmp_path / "corrupt_map.json"
    corrupt_map.write_text("{bad json", encoding="utf-8")
    stale_map = tmp_path / "stale_map.json"
    stale_map.write_text(json.dumps({"btc_map": {"cutoff_at_ms": now_ms - 5 * 86_400_000, "reference_pool": []}}), encoding="utf-8")
    valid_map = tmp_path / "valid_map.json"
    valid_map.write_text(
        json.dumps({
            "btc_map": {
                "cutoff_at_ms": now_ms - 60_000,
                "reference_pool": [
                    {
                        "role": "KPF_BASIN",
                        "quality": "OK",
                        "coordinate_qualification": "COMPARABLE",
                        "usage_decision": {"can_use": True},
                        "observation_end_ms": now_ms - 30_000,
                        "id": "b1",
                        "low": 59_000,
                        "high": 60_500,
                    },
                    {"role": "OTHER_NOISE", "id": "n1"},
                ],
                "presentation": {"note": "ok"},
                "co_location": {"ok": True},
            }
        }),
        encoding="utf-8",
    )

    assert market_snap.load_optional_kpf_basin_references(corrupt_map, now_ms=now_ms)[0] is None
    assert market_snap.load_optional_kpf_basin_references(stale_map, now_ms=now_ms) == (None, "map_stale")
    ref_ok, st_ok = market_snap.load_optional_kpf_basin_references(valid_map, now_ms=now_ms)
    assert st_ok == "ok" and ref_ok is not None and len(ref_ok["reference_pool"]) == 1

    # Degraded gex_info in snapshots.jsonl never fails snapshot evaluation or direct capture
    snap_degraded = _write_hold_snapshots_jsonl(tmp_path / "snap_gex_stale.jsonl", flow_end_ms=now_ms - 5_000, spot_usd=62_000.0)
    row = json.loads(snap_degraded.read_text(encoding="utf-8"))
    row["factor_snapshot"]["gex_info"] = {"quality": "STALE", "data_state": "lkgv_cache", "stale": True}
    snap_degraded.write_text(json.dumps(row) + "\n", encoding="utf-8")

    with _full_deribit_http_server(state) as d_url:
        cap_miss = market_snap.capture_foreground_deal_cases(
            target_expiry_ms=expiry_ms,
            slot_ms=slot_ms,
            now_ms=now_ms,
            plan_doc=plan_doc,
            deribit_base_url=d_url,
            cooldown_path=tmp_path / "cd_m.json",
            snapshots_jsonl=snap_degraded,
            current_map_path=corrupt_map,
        )
        assert set(cap_miss["cases_by_side"]) == {"put", "call"}
        l3_miss = seal.extract_case_entry(cap_miss["cases_by_side"]["put"], "L3.map.references") or {}
        assert not (l3_miss.get("values") or {}).get("reference_pool")

        cap_kpf = market_snap.capture_foreground_deal_cases(
            target_expiry_ms=expiry_ms,
            slot_ms=slot_ms,
            now_ms=now_ms,
            plan_doc=plan_doc,
            deribit_base_url=d_url,
            cooldown_path=tmp_path / "cd_k.json",
            snapshots_jsonl=snap_degraded,
            current_map_path=valid_map,
        )
        l3_kpf = seal.extract_case_entry(cap_kpf["cases_by_side"]["put"], "L3.map.references") or {}
        assert [r["id"] for r in (l3_kpf.get("values") or {}).get("reference_pool", [])] == ["b1"]

    # Workbench refresh() runs candidate capture BEFORE MAP projection, survives MAP failure, and case_file() does not block
    wb, snaps = wb_test.make_workbench(tmp_path / "wb_s2", api_key=None)
    wb_test.write_fmz(snaps, wb_test.native_gate())
    call_order: list[str] = []
    orig_disc = wb.discovery_capture
    wb.discovery_capture = lambda *, now_ms: (call_order.append("discovery"), orig_disc(now_ms=now_ms))[1]  # type: ignore[method-assign]
    wb._build_btc_map_projection = lambda *_a, **_kw: (call_order.append("map"), (_ for _ in ()).throw(RuntimeError("map_boom")))[1]  # type: ignore[method-assign]
    view = wb.refresh(now_ms=wb_test.T)
    assert call_order[:2] == ["discovery", "map"]
    assert len(view["candidates"]) == 2 and "btc_map_projection_error" in (view.get("gaps") or [])

    # Holding _refresh_lock does not block case_file(), and case_file() never invokes cached_view()
    wb.cached_view = lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("case_file must never trigger cached_view"))  # type: ignore[method-assign]
    sid = view["candidates"][0]["snapshot"]["snapshot_id"]
    assert sid in wb._lockable_points
    assert wb._refresh_lock.acquire(timeout=1.0)
    try:
        cf_doc = wb.case_file(sid)
        assert cf_doc["schema"] == "case_file@0.1" and cf_doc["case_id"] == f"cf_{sid[:24]}"
    finally:
        wb._refresh_lock.release()

    # Tiered health check & deploy_release resilience
    from tests.test_xxproject_server_release import BUILD_SCRIPT, DEPLOY_SCRIPT, _load_script
    sig_logs = tmp_path / "sig" / "logs"
    sig_state = tmp_path / "sig" / "state"
    sig_logs.mkdir(parents=True, exist_ok=True)
    sig_state.mkdir(parents=True, exist_ok=True)
    _write_hold_snapshots_jsonl(sig_logs / "snapshots.jsonl", flow_end_ms=now_ms - 5_000)
    (sig_state / "producer_health.json").write_text(
        json.dumps({
            "schema": health_v1.PRODUCER_HEALTH_SCHEMA,
            "updated_at_ms": now_ms - 2_000,
            "fmz_platform_used": False,
            "read_only_demo": True,
            "state": "running",
            "core_version": "2.0.7",
        }),
        encoding="utf-8",
    )
    bad_plan = json.loads(OFFICIAL_PLAN_PATH.read_text(encoding="utf-8"))
    plan_copy = tmp_path / "plan_ok.json"
    plan_copy.write_text(json.dumps(bad_plan), encoding="utf-8")
    wb_env = tmp_path / "wb.env"
    wb_env.write_text("ASTRA_WORKBENCH_TOKEN=tok\n", encoding="utf-8")
    exec_state = {"allow": False}

    def _mock_http(url: str, **_kw):
        if ":8895" in url:
            if exec_state["allow"]:
                if url.endswith("/session"):
                    return (200, {"ok": True})
                return (
                    200,
                    {
                        "market_context": {"status": "current"},
                        "discovery": {"candidates": {"put": {"execution_allowed": True}}},
                    },
                )
            raise OSError("workbench_down")
        raise OSError("gex_down")

    tiered_miss = health_v1.run_health_check(
        signal_logs_dir=sig_logs,
        signal_state_dir=sig_state,
        gex_url="http://127.0.0.1:8000",
        workbench_url="http://127.0.0.1:8895",
        workbench_env=wb_env,
        map_current=tmp_path / "missing_map.json",
        kpf_current=tmp_path / "missing_kpf.json",
        archive_root=tmp_path / "missing_arch",
        player_plan=plan_copy,
        release_dir=None,
        skip_network=False,
        require_workbench_auth=True,
        now_ms=now_ms,
        http_get=_mock_http,
    )
    assert tiered_miss["core_ok"] is True and tiered_miss["ok"] is True and tiered_miss["observation_ok"] is False
    assert health_v1.run_health_check(
        signal_logs_dir=sig_logs,
        signal_state_dir=sig_state,
        gex_url="http://127.0.0.1:8000",
        workbench_url="http://127.0.0.1:8895",
        workbench_env=wb_env,
        map_current=tmp_path / "missing_map.json",
        kpf_current=tmp_path / "missing_kpf.json",
        archive_root=tmp_path / "missing_arch",
        player_plan=plan_copy,
        release_dir=None,
        skip_network=False,
        require_workbench_auth=True,
        require_observation=True,
        now_ms=now_ms,
        http_get=_mock_http,
    )["ok"] is False

    exec_state["allow"] = True
    tiered_bad_wb = health_v1.run_health_check(
        signal_logs_dir=sig_logs,
        signal_state_dir=sig_state,
        gex_url="http://127.0.0.1:8000",
        workbench_url="http://127.0.0.1:8895",
        workbench_env=wb_env,
        map_current=tmp_path / "missing_map.json",
        kpf_current=tmp_path / "missing_kpf.json",
        archive_root=tmp_path / "missing_arch",
        player_plan=plan_copy,
        release_dir=None,
        skip_network=False,
        require_workbench_auth=True,
        now_ms=now_ms,
        http_get=_mock_http,
    )
    assert tiered_bad_wb["core_ok"] is False and tiered_bad_wb["ok"] is False

    deployer = _load_script("rfi_deployer", DEPLOY_SCRIPT)
    builder = _load_script("rfi_builder", BUILD_SCRIPT)
    pkg = tmp_path / "pkg.tar.gz"
    r_built = builder.build_release(ROOT, pkg, source_commit="e" * 40, release_tag="rfi", allow_dirty=True)
    host_prefix = tmp_path / "host"
    deployer.cmd_install(pkg, host_prefix, apply_units=False, no_systemd=True)
    rel_dir = host_prefix / "opt" / "xxproject" / "releases" / r_built["release_id"]
    restart_seq: list[str] = []

    class _FakeSubRes:
        def __init__(self, stdout: str = "", returncode: int = 0):
            self.stdout = stdout
            self.returncode = returncode

    orig_resolve = Path.resolve
    with monkeypatch.context() as mc:
        mc.setattr(
            deployer.Path,
            "resolve",
            lambda self, strict=False: rel_dir if "/proc/" in str(self).replace("\\", "/") else orig_resolve(self, strict=strict),
        )

        def _fake_sub(cmd, **_kw):
            if cmd[:2] == ["systemctl", "enable"]:
                return _FakeSubRes()
            if cmd[:2] == ["systemctl", "restart"]:
                restart_seq.append(cmd[2])
                if cmd[2] == "astra-workbench-v20.service":
                    raise subprocess.CalledProcessError(1, cmd)
                return _FakeSubRes()
            if cmd[:2] == ["systemctl", "is-active"]:
                return _FakeSubRes("active\n")
            if cmd[:2] == ["systemctl", "show"]:
                return _FakeSubRes("4242\n")
            return _FakeSubRes()

        mc.setattr(deployer.subprocess, "run", _fake_sub)
        warn_list: list[str] = []
        restarted, _ = deployer._restart_managed_daemons(
            host_prefix / "opt" / "xxproject",
            r_built["release_id"],
            prefix=host_prefix,
            strict_observation=False,
            warnings=warn_list,
        )
        assert restart_seq[0] == "astra-signal-producer.service"
        assert "astra-signal-producer.service" in restarted
        assert any("SKIPPED_OBSERVATION_DAEMON:gexmonitorapi.service" in w for w in warn_list)
        assert any("OBSERVATION_DAEMON_RESTART_DEGRADED:astra-workbench-v20.service" in w for w in warn_list)
        with pytest.raises((subprocess.CalledProcessError, RuntimeError)):
            deployer._restart_managed_daemons(
                host_prefix / "opt" / "xxproject",
                r_built["release_id"],
                prefix=host_prefix,
                strict_observation=True,
                warnings=[],
            )

    # Verify _migrate_exec_shared_permissions keeps .deribit_cooldown.json.pacer writable by bitnami:research (0o664), not 0o640
    wb_perm_dir = host_prefix / "var" / "lib" / "xxproject" / "workbench"
    wb_perm_dir.mkdir(parents=True, exist_ok=True)
    (wb_perm_dir / "deribit_cooldown.json").write_text("{}", encoding="utf-8")
    (wb_perm_dir / ".deribit_cooldown.json.pacer").write_text("0 0 0\n", encoding="utf-8")
    chmod_records: list[tuple[str, int]] = []
    with monkeypatch.context() as mc_p:
        mc_p.setattr(deployer, "_chown_safe", lambda *_a, **_kw: None)
        mc_p.setattr(deployer, "_chmod_posix", lambda p, mode: chmod_records.append((Path(p).name, mode)))
        deployer._migrate_exec_shared_permissions(host_prefix)
    assert ("deribit_cooldown.json", 0o664) in chmod_records
    assert (".deribit_cooldown.json.pacer", 0o664) in chmod_records
    assert (".deribit_cooldown.json.pacer", 0o640) not in chmod_records


def test_scenario3_cooldown_lane_and_lock_contention_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario 3: Background 429s do not block foreground, while foreground marks background yields (including map_data)."""
    cd_file = tmp_path / "cd.json"
    t0 = 1_795_000_000_000
    deribit_cooldown.record_cooldown(
        cd_file, cooldown_until_ms=t0 + 60_000, source="astra_workbench_discovery", now_ms=t0, lane="background"
    )
    assert deribit_cooldown.remaining_ms(cd_file, now_ms=t0 + 500, lane="foreground") == 0
    assert deribit_cooldown.remaining_ms(cd_file, now_ms=t0 + 500, lane="background") > 50_000

    # Foreground DeribitPublicClient runs cleanly even with active background cooldown
    with _full_deribit_http_server({"spot_usd": 62_000.0}) as d_url:
        fg = deribit_pub.DeribitPublicClient(base_url=d_url, cooldown_path=str(cd_file))
        assert fg.get_index_price("btc_usd") == Decimal("62000.0")

    # reserve_slot(priority="foreground") sets foreground_active(), and map_data skips Deribit index fetch while active
    deribit_cooldown.reserve_slot(cd_file, min_interval_s=0.0, max_wait_s=0.5, priority="foreground", now_ms=t0 + 1_000)
    assert deribit_cooldown.foreground_active(cd_file, now_ms=t0 + 1_200) is True
    assert deribit_cooldown.foreground_active(cd_file, now_ms=t0 + 10_000) is False

    slept: list[float] = []
    fake_t = [t0 + 1_000]
    with monkeypatch.context() as mc:
        mc.setattr(deribit_cooldown.time, "sleep", lambda s: (slept.append(s), fake_t.__setitem__(0, fake_t[0] + int(s * 1000))))
        deribit_cooldown.reserve_slot(
            cd_file,
            min_interval_s=0.05,
            max_wait_s=0.5,
            priority="background",
            yield_bg_ms=400,
            now_ms=fake_t[0],
            sleep=lambda s: (slept.append(s), fake_t.__setitem__(0, fake_t[0] + int(s * 1000))),
        )
    assert any(s > 0.0 for s in slept)

    # map_data_server checks foreground_active() when transport is None and skips Deribit HTTP ticker call
    map_cfg_dir = tmp_path / "map_srv"
    map_cfg_dir.mkdir(parents=True, exist_ok=True)
    snap_p = _write_hold_snapshots_jsonl(tmp_path / "map_snap.jsonl", flow_end_ms=t0 - 2_000)
    kpf_manifest = tmp_path / "kpf_m.json"
    kpf_manifest.write_text(json.dumps({"generated_at_ms": t0 - 2_000, "zones": []}), encoding="utf-8")
    with monkeypatch.context() as mc:
        mc.setattr(map_data.sources, "collect_sources", lambda *_a, **_kw: [])
        mc.setattr(map_data.deribit_cooldown, "remaining_ms", lambda **_kw: 0)
        mc.setattr(map_data.deribit_cooldown, "foreground_active", lambda **_kw: True)
        mc.setattr(
            map_data.sources,
            "_get_json",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("map_data must skip Deribit when foreground_active")),
        )
        view = map_data.collect(
            {
                "state_dir": str(map_cfg_dir),
                "snapshots_jsonl": str(snap_p),
                "kpf_manifest_path": str(kpf_manifest),
                "min_free_bytes": 1,
                "index_enabled": True,
            },
            now_ms=t0,
            transport=None,
        )
        assert view["current_market"]["can_use"] is False


def test_scenario4_hold_reviewer_channel_isolation_and_pin_expiry_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario 4: Corrupted snapshots.jsonl preserves Deribit E_GAMMA_PIN/E_RV24; failing Deribit preserves E_FLOW_4H; expiry_gamma_view keeps held expiry."""
    now_ms = ((int(time.time() * 1000) // HOUR) * HOUR) + 5_000
    es_ms = now_ms - 15_000
    expiry_ms = _next_daily_08_utc_ms(now_ms)
    fx = _live_deribit_fixture(expiry_ms, now_ms, include_call=True, spot_usd=62_000.0)
    state = {**fx, "spot_usd": 62_000.0, "book_ts_ms": now_ms - 1_000}

    bad_snap = tmp_path / "corrupt_snapshots.jsonl"
    bad_snap.write_text("{corrupt\n", encoding="utf-8")
    good_snap = _write_hold_snapshots_jsonl(tmp_path / "good_snapshots.jsonl", flow_end_ms=es_ms + 2_000)

    class _FakePub:
        def expiry_gamma_get_json(self, url: str, params: dict[str, Any]):
            if "get_book_summary_by_currency" in url:
                return {"result": state["book_summary"]}
            if "get_tradingview_chart_data" in url:
                return {"result": state["tv_chart"]}
            raise AssertionError(url)

    items_a, diag_a = hold_reviewer._fetch_incremental_market_context_detailed(
        snapshots_jsonl=bad_snap,
        public_client=_FakePub(),
        es_fill_at_ms=es_ms,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        clock_ms=lambda: now_ms,
    )
    assert {"E_GAMMA_PIN", "E_RV24"}.issubset({it["ref_id"] for it in items_a}), diag_a
    assert "spot_flow" in (diag_a.get("source_errors") or {})

    class _BoomPub:
        def expiry_gamma_get_json(self, *_a, **_kw):
            raise OSError("deribit_eg_down")

    items_b, diag_b = hold_reviewer._fetch_incremental_market_context_detailed(
        snapshots_jsonl=good_snap,
        public_client=_BoomPub(),
        es_fill_at_ms=es_ms,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
    )
    assert [it["ref_id"] for it in items_b] == ["E_FLOW_4H"]
    assert "expiry_gamma" in (diag_b.get("source_errors") or {})

    # pin_expiry_missing regression: Workbench expiry_gamma_view keeps ALL expiries (not just active candidates)
    wb, _ = wb_test.make_workbench(tmp_path / "wb_s4", api_key=None)
    exp_held = wb_test.T + 4 * HOUR
    exp_cand = wb_test.T + 24 * HOUR
    held_code = _exp_code(exp_held)
    cand_code = _exp_code(exp_cand)
    wb._expiry_gamma = {
        "schema": expiry_gamma.SCHEMA,
        "status": "ok",
        "computed_at_ms": wb_test.T - 5_000,
        "available_at_ms": wb_test.T - 4_000,
        "expiries": {
            held_code: {
                "expiry": held_code,
                "expiry_ms": exp_held,
                "hours_to_expiry": 4.0,
                "forward_usd": 62_000.0,
                "atm_strike": 62_000,
                "atm_iv_pct": 55.0,
                "expected_move_usd": 1200.0,
                "pin_status": "ok",
                "pin_method": expiry_gamma.PIN_METHOD,
                "pin_source": expiry_gamma.PIN_SOURCE,
                "walls": {"pin": 58_000},
                "top": {},
                "totals": {},
            },
            cand_code: {
                "expiry": cand_code,
                "expiry_ms": exp_cand,
                "hours_to_expiry": 24.0,
                "forward_usd": 62_000.0,
                "atm_strike": 62_000,
                "atm_iv_pct": 55.0,
                "expected_move_usd": 2200.0,
                "pin_status": "ok",
                "pin_method": expiry_gamma.PIN_METHOD,
                "pin_source": expiry_gamma.PIN_SOURCE,
                "walls": {"pin": 62_000},
                "top": {},
                "totals": {},
            },
        },
        "realized_vol": {"status": "ok", "rv_24h_pct": 50.0, "rv_7d_pct": 49.0},
    }
    # View only mentions exp_cand in candidates, yet exp_held remains in by_expiry + available_at_ms present
    view_eg = wb.expiry_gamma_view([{"snapshot": {"contract": {"expiry_ms": exp_cand}}}], wb_test.T)
    assert held_code in view_eg["by_expiry"] and cand_code in view_eg["by_expiry"]
    assert view_eg["available_at_ms"] == wb_test.T - 4_000


def test_scenario5_negative_fail_closed_financial_gates_preserved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Scenario 5: Strict fail-closed gates remain enforced across capture, deal_runner, hold_reviewer & health_v1."""
    now_ms = int(time.time() * 1000)
    slot_ms = now_ms - 30_000
    expiry_ms = slot_ms + 57_600_000
    plan_file = _write_plan_for_slot(tmp_path, "plan.json", slot_ms)
    plan_doc = json.loads(plan_file.read_text(encoding="utf-8"))

    # 1) Unexplained single side (absent_sides empty) or missing L4 stays blocked with 0 LLM POSTs
    put_ok = _make_p0_case(
        side="put", short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
        short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms, now_ms=now_ms, include_l4=False,
    )
    qual_unexp = market_snap.qualify_foreground_deal_pair(
        {"put": put_ok}, absent_sides={}, target_expiry_ms=expiry_ms, slot_ms=slot_ms, now_ms=now_ms, allow_single_side=True, plan=plan_doc
    )
    assert qual_unexp["ready"] is False

    with _responses_server(lambda body: _script(body, side="put", rule="new_entry")) as (ep_url, posted):
        monkeypatch.setenv("LLM_API_KEY", "k")
        monkeypatch.setenv("LLM_BASE_URL", ep_url)
        monkeypatch.setenv("LLM_MODEL", "m")
        with monkeypatch.context() as mc:
            mc.setattr(
                deal_runner.market_snap,
                "capture_foreground_deal_cases",
                lambda **_kw: {"cases_by_side": {"put": put_ok}, "absent_sides": {}, "diagnostics": {}},
            )
            assert deal_runner.main([
                "--root", str(tmp_path / "dos_neg"),
                "--archive", str(tmp_path / "no_arch"),
                "--cognitive-spec", str(OFFICIAL_COG_SPEC),
                "--plan", str(plan_file),
            ]) == 0
            assert len(posted) == 0

    # 2) Pre-ES direct evidence fails P5 qualification (no qualified post-ES items)
    es_ms = now_ms - 5_000
    snap_pre = _write_hold_snapshots_jsonl(tmp_path / "snap_pre.jsonl", flow_end_ms=es_ms - 30_000)
    with monkeypatch.context() as mc:
        _install_hold_direct_evidence(
            mc, snap_pre, now_ms=now_ms, flow_end_ms=es_ms - 30_000, expiry_ms=expiry_ms, pin_computed_ms=es_ms - 30_000
        )
        items_pre, diag_pre = hold_reviewer._fetch_incremental_market_context_detailed(
            snapshots_jsonl=snap_pre,
            public_client=object(),
            es_fill_at_ms=es_ms,
            expiry_ms=expiry_ms,
            now_ms=now_ms,
        )
    assert items_pre == [] and diag_pre["qualified_count"] == 0

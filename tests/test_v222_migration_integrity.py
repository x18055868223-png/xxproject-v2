"""V2.2.2 Migration Integrity & End-to-End Falsification Suite.

Covers Sections 4, 5, 6, and 10 of the V2.2.2 closure specification:
1. Authoritative Plan (`daily_r16@8`, `p0_strict@1`) inheritance through formal Deal Runner CLI:
   - L4 realized_vol missing / unaligned blocked; strict P0 passes; parity with V2.1 `qualify_deal_case_pair`.
   - Proven `MARKET_SINGLE_SIDE_ONLY` via read-only `/api/workbench?view=full` deals cleanly (archive absent).
   - Unexplained missing side, upstream capture error, stale/pre-slot view, wrong expiry, out-of-window -> 0 POSTs.
2. Crash-consistent evidence freeze lifecycle & REAL multi-process concurrency:
   - Interruptions after input.md / source.json / identity.json (before expected.json) never POST;
     auto-recover inside valid window; expired incomplete hands never recreate.
   - Two independent OS subprocesses racing on the exact same scheduled slot yield 1 HTTP POST and 1 decision.
3. P5 Hold Reviewer pre-POST applicability & independent C-clause dual-proof gate:
   - Snapshot going stale (>45s), episode switch, or TP/M1 exit latch during Deribit fetch aborts BEFORE POST (0 calls).
   - CONFIRMED_TOUCHED without independent C-clause evidence never authorizes AI_REVOKE (stays AI_REVOKE_UNVERIFIED).
4. Complete single-chain business closure:
   Official Plan -> Formal Deal Runner CLI -> P0 Evidence -> Atomic Freeze -> Single SSE POST -> Sealed decision.json
   -> Coordinator Direct Admission -> Simulated Venue EP/ES -> TP_MANAGED -> In-Process M1 + P5 -> Exit & Settlement.
"""
from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
from decimal import Decimal
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from tools import astra_deal_runner_v1 as deal_runner
from tools import astra_decision_seal_v1 as seal
from tools import astra_evidence_qual_v1 as evidence_qual
from tools import astra_exec_contracts_v1 as contracts
from tools import astra_exec_store_v1 as store_mod
from tools import astra_execution_coordinator_v1 as coord_mod
from tools import astra_market_snapshot_v1 as market_snap
from tools import astra_underwriting_fact_context_v20 as fact_context
from tests import test_astra_exec_p2_integration as exec_p2
from tests import test_p5_exec_unified_joint as joint
from tests.test_v21_instruction_joint import _done, _response_event, _responses_server, _script
from tests.test_v22_direct_admission import _make_case_and_card
from tests.test_v22_inprocess_m1 import _ChartMockAdapter, _step_m1_sync


ROOT = Path(__file__).resolve().parents[1]
OFFICIAL_PLAN_PATH = ROOT / "deploy" / "player_dossier" / "plan.daily_r16.v8_financial_instruction.json"
OFFICIAL_COG_SPEC = ROOT / "deploy" / "cognitive" / "active.json"
D = contracts.D


def _make_p0_case(
    *,
    side: str,
    short_inst: str,
    long_inst: str,
    short_strike: int,
    long_strike: int,
    expiry_ms: int,
    now_ms: int,
    spot_usd: int = 62_000,
    include_l4: bool = True,
    l4_aligned: bool = True,
    asof_offset_ms: int = -5_000,
) -> dict[str, Any]:
    case_obj, _ = _make_case_and_card(
        side=side,
        short_inst=short_inst,
        long_inst=long_inst,
        short_strike=short_strike,
        long_strike=long_strike,
        expiry_ms=expiry_ms,
        now_ms=now_ms + 5_000,
        spot_usd=spot_usd,
    )
    asof_ms = now_ms + asof_offset_ms
    built_ms = asof_ms + 1_000
    case_obj["schema"] = "case_file@0.1"
    case_obj["case_id"] = f"cf_v222_{side}_{short_strike}_{long_strike}"
    case_obj["asof_ms"] = asof_ms
    case_obj["build"] = {"built_at_ms": built_ms}
    case_obj["index_usd"] = spot_usd
    case_obj["layers"]["L1"][0]["values"]["quantity_btc"] = 0.1
    for row in case_obj["layers"]["L1"]:
        row["asof_ms"] = asof_ms
        row["available_at_ms"] = built_ms
    case_obj["refs"]["L2.quote"] = {"layer": "L2", "index": 0}
    case_obj["refs"]["L2.selection"] = {"layer": "L2", "index": 1}
    case_obj["refs"]["L3.expiry_walls"] = {"layer": "L3", "index": 0}
    case_obj["layers"]["L2"] = [{
        "ref": "L2.quote",
        "quality": "ok",
        "asof_ms": asof_ms,
        "available_at_ms": built_ms,
        "values": {
            "credit_btc": 0.0055,
            "index_usd": spot_usd,
            "valuation_ts_ms": asof_ms,
        },
    }, {
        "ref": "L2.selection",
        "quality": "ok",
        "asof_ms": asof_ms,
        "available_at_ms": built_ms,
        "values": {"short_delta_target_abs": 0.24},
    }]
    case_obj["layers"]["L3"] = [{
        "ref": "L3.expiry_walls",
        "quality": "ok",
        "asof_ms": asof_ms,
        "available_at_ms": built_ms,
        "values": {
            "expiry_ms": expiry_ms,
            "stale": False,
            "walls": {"pin": spot_usd},
            "expected_move_usd": 2500.0,
            "atm_iv_pct": 55.0,
            "computed_at_ms": asof_ms,
            "pin_source": "deribit_public/get_book_summary_by_currency",
            "pin_method": "astra_expiry_gamma_v1@1.0.0:profile.expected_move_max_unsigned_gamma",
            "pin_status": "ok",
        },
    }]
    if include_l4:
        case_obj["refs"]["L4.expiry_vol"] = {"layer": "L4", "index": 0}
        rv = {
            "status": "ok" if l4_aligned else "fetch_failed",
            "symbol": "BTC-PERPETUAL" if l4_aligned else "ETH-PERPETUAL",
            "bar": "1h close-to-close",
            "rv_24h_pct": 52.0,
            "rv_7d_pct": 48.0,
            "last_bar_end_ms": asof_ms - 600_000,
            "rv_computed_at_ms": asof_ms - 5_000,
            "rv_available_at_ms": asof_ms - 3_000,
            "cached_fallback": False if l4_aligned else True,
        }
        case_obj["layers"]["L4"] = [{
            "ref": "L4.expiry_vol",
            "quality": "ok" if l4_aligned else "stale",
            "asof_ms": asof_ms,
            "available_at_ms": built_ms,
            "values": {"realized_vol": rv},
        }]
    case_obj["build"]["content_sha256"] = evidence_qual.canonical_case_content_sha256(case_obj)
    return case_obj


def _write_archive_case(archive_root: Path, slot_ms: int, side: str, case_obj: dict[str, Any]) -> None:
    slot_dt = dt.datetime.fromtimestamp(slot_ms / 1000.0, tz=dt.timezone.utc)
    cdir = archive_root / "cases" / slot_dt.date().isoformat()
    cdir.mkdir(parents=True, exist_ok=True)
    with gzip.open(cdir / f"{slot_dt:%H}_{side}_{case_obj['case_id']}.json.gz", "wt", encoding="utf-8") as gf:
        json.dump(case_obj, gf)


def _write_plan_for_slot(tmp_path: Path, name: str, slot_ms: int, *, expiry_offset_ms: int = 57_600_000, deal_grace_ms: int = 1_800_000) -> Path:
    base = json.loads(OFFICIAL_PLAN_PATH.read_text(encoding="utf-8"))
    base["effective_at_ms"] = slot_ms
    base["expiry_offset_ms"] = expiry_offset_ms
    base["deal_grace_ms"] = deal_grace_ms
    p = tmp_path / name
    p.write_text(json.dumps(base, ensure_ascii=False), encoding="utf-8")
    return p


def _write_hold_snapshots_jsonl(
    path: Path,
    *,
    flow_end_ms: int,
    spot_usd: float = 62_000.0,
    flow_gap: bool = False,
    flow_bar_complete: bool = True,
    asof_ms: int | None = None,
) -> Path:
    ts = int(asof_ms if asof_ms is not None else flow_end_ms)
    row = {
        "schema_name": "EvaluationSnapshot",
        "schema_version": "2.0.0",
        "decision": {
            "ts_ms": ts,
            "demo_version": fact_context.REQUIRED_FMZ_VERSION,
            "symbol": "BTC",
            "runtime_facts": {
                "runtime_mode": "live_public_read_only",
                "current_price": spot_usd,
                "current_price_source": "deribit_public_index",
                "current_price_observed_ms": ts,
                "source_quality": {"identity": "live_public", "production_eligible": True},
            },
        },
        "factor_snapshot": {
            "flow": {
                "micro_flow": {
                    "fast_4h": {
                        "data_ready": True,
                        "symbol": "BTCUSDT",
                        "source": "binance_spot_aggtrades",
                        "cvd_unit": "BTC",
                        "cvd_sum": -420.5,
                        "momentum_return_pct": -2.15,
                        "bar_complete": flow_bar_complete,
                        "gap": flow_gap,
                        "window_start_ms": flow_end_ms - 4 * 3_600_000,
                        "end_ts_ms": flow_end_ms,
                        "available_at_ms": flow_end_ms,
                    }
                }
            }
        },
    }
    path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def _install_hold_direct_evidence(
    mc: pytest.MonkeyPatch,
    snap_path: Path,
    *,
    now_ms: int,
    flow_end_ms: int,
    expiry_ms: int,
    pin_computed_ms: int,
    pin_stale: bool = False,
    flow_gap: bool = False,
    flow_bar_complete: bool = True,
) -> Path:
    _write_hold_snapshots_jsonl(
        snap_path,
        flow_end_ms=flow_end_ms,
        flow_gap=flow_gap,
        flow_bar_complete=flow_bar_complete,
    )
    eg_view = _make_wb_view(
        now_ms=now_ms,
        flow_end_ms=flow_end_ms,
        expiry_ms=expiry_ms,
        pin_computed_ms=pin_computed_ms,
        pin_stale=pin_stale,
        flow_gap=flow_gap,
        flow_bar_complete=flow_bar_complete,
    )["expiry_gamma"]
    mc.setattr(market_snap, "collect_direct_expiry_gamma", lambda *_a, **_kw: (eg_view, None))
    return snap_path


def test_section4_p0_strict_l4_and_proven_single_side_via_formal_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Formal Deal Runner CLI enforces official Plan p0_strict@1 (L4 RV24) & proven MARKET_SINGLE_SIDE_ONLY."""
    now_ms = int(time.time() * 1000)
    slot_ms = now_ms - 30_000
    expiry_ms = slot_ms + 57_600_000
    plan_file = _write_plan_for_slot(tmp_path, "plan_active.json", slot_ms)
    plan_doc = json.loads(plan_file.read_text(encoding="utf-8"))
    assert plan_doc["plan_id"] == "daily_r16@8" and plan_doc["input_profile"] == "p0_strict@1"

    put_no_l4 = _make_p0_case(
        side="put", short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
        short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms, now_ms=now_ms, include_l4=False,
    )
    call_no_l4 = _make_p0_case(
        side="call", short_inst="BTC-TEST-66000-C", long_inst="BTC-TEST-68000-C",
        short_strike=66_000, long_strike=68_000, expiry_ms=expiry_ms, now_ms=now_ms, include_l4=False,
    )
    put_bad_l4 = _make_p0_case(
        side="put", short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
        short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms, now_ms=now_ms, include_l4=True, l4_aligned=False,
    )
    put_ok = _make_p0_case(
        side="put", short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
        short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms, now_ms=now_ms, include_l4=True, l4_aligned=True,
    )
    call_ok = _make_p0_case(
        side="call", short_inst="BTC-TEST-66000-C", long_inst="BTC-TEST-68000-C",
        short_strike=66_000, long_strike=68_000, expiry_ms=expiry_ms, now_ms=now_ms, include_l4=True, l4_aligned=True,
    )

    # Parity check between V2.1 qualify_deal_case_pair(p0_strict@1) and V2.2 qualify_foreground_deal_pair(plan)
    for pair_cases, expected_ok in (
        ({"put": put_no_l4, "call": call_no_l4}, False),
        ({"put": put_bad_l4, "call": call_ok}, False),
        ({"put": put_ok, "call": call_ok}, True),
    ):
        v21 = evidence_qual.qualify_deal_case_pair(
            pair_cases["put"], pair_cases["call"],
            target_expiry_ms=expiry_ms, now_ms=now_ms, slot_ms=slot_ms, input_profile="p0_strict@1",
        )
        v22 = market_snap.qualify_foreground_deal_pair(
            pair_cases, target_expiry_ms=expiry_ms, slot_ms=slot_ms, now_ms=now_ms, plan=plan_doc,
        )
        assert v21["ok"] is expected_ok and v22["ready"] is expected_ok

    with _responses_server(lambda body: _script(body, side="put", rule="new_entry")) as (ep_url, posted):
        monkeypatch.setenv("LLM_API_KEY", "test-key")
        monkeypatch.setenv("LLM_BASE_URL", ep_url)
        monkeypatch.setenv("LLM_MODEL", "gpt-test")

        # 1) L4 missing -> NO DEAL (0 POSTs)
        arch_no_l4 = tmp_path / "arch_no_l4"
        _write_archive_case(arch_no_l4, slot_ms, "put", put_no_l4)
        _write_archive_case(arch_no_l4, slot_ms, "call", call_no_l4)
        assert deal_runner.main([
            "--root", str(tmp_path / "dos_no_l4"), "--archive", str(arch_no_l4),
            "--no-live-capture", "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
        ]) == 0
        assert len(posted) == 0

        # 2) L4 unaligned -> NO DEAL (0 POSTs)
        arch_bad_l4 = tmp_path / "arch_bad_l4"
        _write_archive_case(arch_bad_l4, slot_ms, "put", put_bad_l4)
        _write_archive_case(arch_bad_l4, slot_ms, "call", call_ok)
        assert deal_runner.main([
            "--root", str(tmp_path / "dos_bad_l4"), "--archive", str(arch_bad_l4),
            "--no-live-capture", "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
        ]) == 0
        assert len(posted) == 0

        # 3) Unexplained single side (missing call, no proof) -> NO DEAL (0 POSTs)
        arch_unexp = tmp_path / "arch_unexp"
        _write_archive_case(arch_unexp, slot_ms, "put", put_ok)
        assert deal_runner.main([
            "--root", str(tmp_path / "dos_unexp"), "--archive", str(arch_unexp),
            "--no-live-capture", "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
        ]) == 0
        assert len(posted) == 0

        # 4) Stale / wrong-expiry / out-of-window -> NO DEAL (0 POSTs)
        arch_stale = tmp_path / "arch_stale"
        put_stale = _make_p0_case(
            side="put", short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
            short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms, now_ms=now_ms, asof_offset_ms=-300_000,
        )
        call_wrong_exp = _make_p0_case(
            side="call", short_inst="BTC-TEST-66000-C", long_inst="BTC-TEST-68000-C",
            short_strike=66_000, long_strike=68_000, expiry_ms=expiry_ms + 86_400_000, now_ms=now_ms,
        )
        _write_archive_case(arch_stale, slot_ms, "put", put_stale)
        _write_archive_case(arch_stale, slot_ms, "call", call_wrong_exp)
        assert deal_runner.main([
            "--root", str(tmp_path / "dos_stale"), "--archive", str(arch_stale),
            "--no-live-capture", "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
        ]) == 0
        assert len(posted) == 0

        old_plan = _write_plan_for_slot(tmp_path, "plan_expired.json", now_ms - 3_600_000, deal_grace_ms=1_800_000)
        assert deal_runner.main([
            "--root", str(tmp_path / "dos_outwin"), "--archive", str(arch_unexp),
            "--no-live-capture", "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(old_plan),
        ]) == 0
        assert len(posted) == 0

        # 5) Full strict P0 two-sided -> DEALS CLEANLY (1 POST)
        arch_ok = tmp_path / "arch_ok"
        _write_archive_case(arch_ok, slot_ms, "put", put_ok)
        _write_archive_case(arch_ok, slot_ms, "call", call_ok)
        dos_ok = tmp_path / "dos_ok"
        max_r = max(int(put_ok["build"]["built_at_ms"]), int(call_ok["build"]["built_at_ms"]))
        mock_pts = [[max_r - 180_000, 62_000.0], [max_r - 120_000, 62_000.0], [max_r - 60_000, 62_000.0]]
        mock_inst = [
            {"instrument_name": n, "expiration_timestamp": expiry_ms, "settlement_currency": "BTC", "base_currency": "BTC", "kind": "option", "option_type": ("put" if n.endswith("-P") else "call"), "strike": float(n.split("-")[2]), "is_active": True}
            for n in ("BTC-TEST-58000-P", "BTC-TEST-56000-P", "BTC-TEST-66000-C", "BTC-TEST-68000-C")
        ]
        with _mock_deribit_http_server(62_000.0, mock_pts, instruments=mock_inst) as d_url:
            monkeypatch.setenv("ASTRA_DERIBIT_PUBLIC_URL", d_url)
            assert deal_runner.main([
                "--root", str(dos_ok), "--archive", str(arch_ok),
                "--no-live-capture", "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
            ]) == 0
        assert len(posted) == 1
        exp_files = list((dos_ok / "dossiers").glob("Deribit_BTC_*/hands/hand_*/expected.json"))
        assert len(exp_files) == 1
        assert json.loads(exp_files[0].read_text(encoding="utf-8"))["plan"]["plan_id"] == "daily_r16@8"

        # 6) Archive UNAVAILABLE + read-only Workbench proves MARKET_SINGLE_SIDE_ONLY (call absent with complete delta_population)
        view_single = {
            "updated_at_ms": now_ms - 2_000,
            "discovery_status": {"capture_state": "COMPLETE", "upstream_code": None},
            "discovery": {
                "capture_state": "COMPLETE",
                "selected_expiry_ms": expiry_ms,
                "short_delta_target_abs": 0.24,
                "candidates": {
                    "put": {"status": "candidate", "expiry_ms": expiry_ms, "short_delta_target_abs": 0.24},
                    "call": {
                        "status": "gap",
                        "expiry_ms": expiry_ms,
                        "short_delta_target_abs": 0.24,
                        "gap_reasons": ["no_strike_in_delta_band"],
                        "delta_population": {"complete": True, "verified_eligible": 0, "total_qualified": 0},
                    },
                },
            },
            "candidates": [
                {
                    "side": "put",
                    "status": "candidate",
                    "formal_evidence_eligible": True,
                    "live_lock_eligible": True,
                    "discovery": {"short_delta_target_abs": 0.24},
                    "snapshot": {
                        "snapshot_id": "snap_put_1",
                        "contract": {"expiry_ms": expiry_ms},
                        "market": {"quote": {"credit_btc": 0.0055, "valuation_ts_ms": now_ms - 5_000}},
                    },
                },
                {
                    "side": "call",
                    "status": "gap",
                    "formal_evidence_eligible": False,
                    "live_lock_eligible": False,
                    "discovery": {"short_delta_target_abs": 0.24},
                    "discovery_status": {"delta_population": {"complete": True, "verified_eligible": 0, "total_qualified": 0}},
                },
            ],
        }
        with _mock_deribit_http_server(62_000.0, mock_pts, instruments=mock_inst) as d_url:
            monkeypatch.setenv("ASTRA_DERIBIT_PUBLIC_URL", d_url)
            absent_single = market_snap.extract_proven_absent_sides_from_discovery(
                view_single["discovery"],
                candidate_items=view_single["candidates"],
                target_expiry_ms=expiry_ms,
                slot_ms=slot_ms,
                now_ms=now_ms,
                expected_short_delta_target_abs=0.24,
            )
            with monkeypatch.context() as mc:
                mc.setattr(
                    deal_runner.market_snap,
                    "capture_foreground_deal_cases",
                    lambda **_kw: {
                        "cases_by_side": {"put": put_ok},
                        "absent_sides": absent_single,
                        "diagnostics": {},
                    },
                )
                dos_single = tmp_path / "dos_single"
                assert deal_runner.main([
                    "--root", str(dos_single),
                    "--archive", str(tmp_path / "missing_archive"),
                    "--cognitive-spec", str(OFFICIAL_COG_SPEC),
                    "--plan", str(plan_file),
                ]) == 0
                assert len(posted) == 2
                src_files = list((dos_single / "dossiers").glob("Deribit_BTC_*/hands/hand_*/evidence/source.json"))
                assert len(src_files) == 1
                src_doc = json.loads(src_files[0].read_text(encoding="utf-8"))
                assert src_doc["readiness_status"] == "MARKET_SINGLE_SIDE_ONLY"
                assert "call" in src_doc["absent_sides"] and len(src_doc["cases"]) == 1

        # 7) Upstream capture error masquerading as missing side -> BLOCKED (0 extra POSTs)
        view_err = json.loads(json.dumps(view_single))
        view_err["discovery"]["capture_state"] = "PARTIAL"
        view_err["discovery_status"]["capture_state"] = "PARTIAL"
        view_err["discovery_status"]["upstream_code"] = 429
        view_err["candidates"][1]["capture_gaps"] = ["delta_population_capture_incomplete"]
        absent_err = market_snap.extract_proven_absent_sides_from_discovery(
            view_err["discovery"],
            candidate_items=view_err["candidates"],
            target_expiry_ms=expiry_ms,
            slot_ms=slot_ms,
            now_ms=now_ms,
            expected_short_delta_target_abs=0.24,
        )
        assert absent_err == {}
        with monkeypatch.context() as mc:
            mc.setattr(
                deal_runner.market_snap,
                "capture_foreground_deal_cases",
                lambda **_kw: {
                    "cases_by_side": {"put": put_ok},
                    "absent_sides": absent_err,
                    "diagnostics": {},
                },
            )
            assert deal_runner.main([
                "--root", str(tmp_path / "dos_err"),
                "--archive", str(tmp_path / "missing_archive"),
                "--cognitive-spec", str(OFFICIAL_COG_SPEC),
                "--plan", str(plan_file),
            ]) == 0
            assert len(posted) == 2


def test_sec5_freeze_crash_and_mp_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Crash at any freeze step never POSTs; recovers in-window; expired never recreates; 2 OS procs -> 1 POST."""
    now_ms = int(time.time() * 1000)
    slot_ms = now_ms - 20_000
    expiry_ms = slot_ms + 57_600_000
    plan_file = _write_plan_for_slot(tmp_path, "p.json", slot_ms)
    exp_dt = dt.datetime.fromtimestamp(expiry_ms / 1000.0, tz=dt.timezone.utc)
    did = f"Deribit_BTC_{exp_dt:%Y%m%dT%H%M%SZ}"
    hid = seal.identity("hand", "Deribit", "BTC", expiry_ms, "SCHEDULED", slot_ms)

    put_ok = _make_p0_case(
        side="put", short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
        short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms, now_ms=now_ms,
    )
    call_ok = _make_p0_case(
        side="call", short_inst="BTC-TEST-66000-C", long_inst="BTC-TEST-68000-C",
        short_strike=66_000, long_strike=68_000, expiry_ms=expiry_ms, now_ms=now_ms,
    )
    arch = tmp_path / "a"
    _write_archive_case(arch, slot_ms, "put", put_ok)
    _write_archive_case(arch, slot_ms, "call", call_ok)

    # Simulate partial crashes:
    # (a) input.md only -> PARTIAL_CORRUPT (0 overwrites, 0 POSTs)
    # (b) input.md + source.json only -> PARTIAL_CORRUPT (0 overwrites, 0 POSTs)
    # (c) input.md + source.json + matching identity.json -> PARTIAL_RECOVERABLE (byte-preserving recovery)
    from tests.test_v22_direct_admission import _make_case_and_card

    _, card_put = _make_case_and_card(
        side="put", short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
        short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms, now_ms=now_ms, spot_usd=62_000,
    )
    _, card_call = _make_case_and_card(
        side="call", short_inst="BTC-TEST-66000-C", long_inst="BTC-TEST-68000-C",
        short_strike=66_000, long_strike=68_000, expiry_ms=expiry_ms, now_ms=now_ms, spot_usd=62_000,
    )
    card_put["case_id"] = put_ok["case_id"]
    card_call["case_id"] = call_ok["case_id"]
    in_b = b"# partial hand\n"
    src_b = seal.encode({"cases": [put_ok, call_ok], "cards": [card_put, card_call]})
    id_b = seal.encode({"input_sha256": seal.sha(in_b), "source_sha256": seal.sha(src_b), "hand_frozen_at_ms": now_ms})

    for tag, stage in (("d1", "after_input"), ("d2", "after_source"), ("d3", "after_identity")):
        dos_c = tmp_path / tag
        hdir = dos_c / "dossiers" / did / "hands" / hid
        ev_dir = hdir / "evidence"
        ev_dir.mkdir(parents=True, exist_ok=True)
        (ev_dir / "input.md").write_bytes(in_b)
        if stage in {"after_source", "after_identity"}:
            (ev_dir / "source.json").write_bytes(src_b)
        if stage == "after_identity":
            (ev_dir / "identity.json").write_bytes(id_b)
            assert deal_runner._freeze_state(hdir, expected_expiry_ms=expiry_ms) == "PARTIAL_RECOVERABLE"
            expected_adv = "INCOMPLETE_FROZEN_EVIDENCE"
        else:
            assert deal_runner._freeze_state(hdir, expected_expiry_ms=expiry_ms) == "PARTIAL_CORRUPT"
            expected_adv = "PARTIAL_FREEZE_CORRUPT"
        assert deal_runner._is_hand_freeze_complete(hdir) is False
        assert deal_runner._find_pending_hands(dos_c) == []
        adv = deal_runner.advance_hand(
            hdir,
            llm_config={"endpoint": "http://127.0.0.1:9/v1", "api_key": "k", "model": "gpt-test"},
            prompt_spec={"prompt_version": "v22", "system_prompt": "test"},
            clock=lambda: now_ms + 1_000,
        )
        assert adv["status"] == expected_adv

    # PARTIAL_CORRUPT (d1/d2) fails closed in deal_runner.main() with 0 overwrites & 0 POSTs;
    # PARTIAL_RECOVERABLE (d3) recovers byte-preservingly inside valid window via formal CLI!
    dos_recover = tmp_path / "d3"
    with _responses_server(lambda body: _script(body, side="put", rule="new_entry")) as (ep_url, posted):
        monkeypatch.setenv("LLM_API_KEY", "test-key")
        monkeypatch.setenv("LLM_BASE_URL", ep_url)
        monkeypatch.setenv("LLM_MODEL", "gpt-test")
        for corrupt_tag in ("d1", "d2"):
            assert deal_runner.main([
                "--root", str(tmp_path / corrupt_tag), "--archive", str(arch), "--no-live-capture",
                "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
            ]) == 0
            h_cor = tmp_path / corrupt_tag / "dossiers" / did / "hands" / hid
            assert not (h_cor / "expected.json").exists()
            assert (h_cor / "evidence" / "input.md").read_bytes() == in_b
            assert len(posted) == 0

        rc = deal_runner.main([
            "--root", str(dos_recover), "--archive", str(arch), "--no-live-capture",
            "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
        ])
        assert rc == 0 and len(posted) == 1
        hdir_rec = dos_recover / "dossiers" / did / "hands" / hid
        assert (hdir_rec / "evidence" / "input.md").read_bytes() == in_b
        assert (hdir_rec / "evidence" / "source.json").read_bytes() == src_b
        assert (hdir_rec / "evidence" / "identity.json").read_bytes() == id_b
        assert deal_runner._is_hand_freeze_complete(hdir_rec) is True
        assert (hdir_rec / "decision.json").is_file()

        # Expired half-frozen hand is NEVER recreated or sent to LLM
        expired_slot = now_ms - 3_600_000
        exp_plan = _write_plan_for_slot(tmp_path, "pe.json", expired_slot, deal_grace_ms=1_800_000)
        dos_exp = tmp_path / "de"
        h_exp = dos_exp / "dossiers" / did / "hands" / seal.identity("hand", "Deribit", "BTC", expired_slot + 57_600_000, "SCHEDULED", expired_slot)
        (h_exp / "evidence").mkdir(parents=True, exist_ok=True)
        (h_exp / "evidence" / "identity.json").write_bytes(seal.encode({"input_sha256": "a", "source_sha256": "b"}))
        rc_exp = deal_runner.main([
            "--root", str(dos_exp), "--archive", str(arch), "--no-live-capture",
            "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(exp_plan),
        ])
        assert rc_exp == 0 and len(posted) == 1
        assert not (h_exp / "decision.json").exists()

    # REAL independent multi-process race (2 OS subprocesses) on the exact same scheduled slot -> 1 POST, 1 decision
    def _slow_script(body):
        time.sleep(0.35)
        return _script(body, side="put", rule="new_entry")

    max_r = max(int(put_ok["build"]["built_at_ms"]), int(call_ok["build"]["built_at_ms"]))
    mock_pts = [[max_r - 180_000, 62_000.0], [max_r - 120_000, 62_000.0], [max_r - 60_000, 62_000.0]]
    mock_inst = [
        {"instrument_name": n, "expiration_timestamp": expiry_ms, "settlement_currency": "BTC", "base_currency": "BTC", "kind": "option", "option_type": ("put" if n.endswith("-P") else "call"), "strike": float(n.split("-")[2]), "is_active": True}
        for n in ("BTC-TEST-58000-P", "BTC-TEST-56000-P", "BTC-TEST-66000-C", "BTC-TEST-68000-C")
    ]
    with _mock_deribit_http_server(62_000.0, mock_pts, instruments=mock_inst) as d_url:
        with _responses_server(_slow_script) as (mp_url, mp_posted):
            dos_mp = tmp_path / "mp"
            env = dict(os.environ)
            env.update({
                "LLM_API_KEY": "test-key",
                "LLM_BASE_URL": mp_url,
                "LLM_MODEL": "gpt-test",
                "ASTRA_DERIBIT_PUBLIC_URL": d_url,
                "PYTHONPATH": str(ROOT),
            })
            cmd = [
                sys.executable,
                str(ROOT / "tools" / "astra_deal_runner_v1.py"),
                "--root", str(dos_mp),
                "--archive", str(arch),
                "--no-live-capture",
                "--cognitive-spec", str(OFFICIAL_COG_SPEC),
                "--plan", str(plan_file),
            ]
            p1 = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
            p2 = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
            out1, err1 = p1.communicate(timeout=30)
            out2, err2 = p2.communicate(timeout=30)
            assert p1.returncode == 0, f"p1 failed: {out1} {err1}"
            assert p2.returncode == 0, f"p2 failed: {out2} {err2}"
            assert len(mp_posted) == 1, f"expected 1 POST across 2 OS processes, got {len(mp_posted)}"
            decs = list((dos_mp / "dossiers").glob("Deribit_BTC_*/hands/hand_*/decision.json"))
            assert len(decs) == 1
            assert seal.verify_sealed_hand_decision(decs[0].parent)["decision"]["attempt_id"]


def test_sec5_post_commit_freeze_corruption_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Committed freeze (expected.json exists) with missing/tampered evidence MUST fail closed with 0 overwrites/POSTs."""
    from tools import cognitive

    now_ms = int(time.time() * 1000)
    slot_ms = now_ms - 20_000
    expiry_ms = slot_ms + 57_600_000
    plan_file = _write_plan_for_slot(tmp_path, "pc.json", slot_ms)
    exp_dt = dt.datetime.fromtimestamp(expiry_ms / 1000.0, tz=dt.timezone.utc)
    did = f"Deribit_BTC_{exp_dt:%Y%m%dT%H%M%SZ}"
    hid = seal.identity("hand", "Deribit", "BTC", expiry_ms, "SCHEDULED", slot_ms)

    put_ok = _make_p0_case(
        side="put", short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
        short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms, now_ms=now_ms,
    )
    call_ok = _make_p0_case(
        side="call", short_inst="BTC-TEST-66000-C", long_inst="BTC-TEST-68000-C",
        short_strike=66_000, long_strike=68_000, expiry_ms=expiry_ms, now_ms=now_ms,
    )
    arch = tmp_path / "ac"
    _write_archive_case(arch, slot_ms, "put", put_ok)
    _write_archive_case(arch, slot_ms, "call", call_ok)
    from tests.test_v22_direct_admission import _make_case_and_card

    _, card_put = _make_case_and_card(
        side="put", short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
        short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms, now_ms=now_ms, spot_usd=62_000,
    )
    _, card_call = _make_case_and_card(
        side="call", short_inst="BTC-TEST-66000-C", long_inst="BTC-TEST-68000-C",
        short_strike=66_000, long_strike=68_000, expiry_ms=expiry_ms, now_ms=now_ms, spot_usd=62_000,
    )
    card_put["case_id"] = put_ok["case_id"]
    card_call["case_id"] = call_ok["case_id"]
    card_put["read_at_ms"] = int(put_ok["build"]["built_at_ms"])
    card_call["read_at_ms"] = int(call_ok["build"]["built_at_ms"])
    card_put["levels"] = []
    card_call["levels"] = []
    max_r = max(card_put["read_at_ms"], card_call["read_at_ms"])
    plugin = cognitive.get_plugin("default_v1")
    source_doc = {
        "cases": [put_ok, call_ok],
        "cards": [card_put, card_call],
        "index_path": {
            "schema": "index_path@0.1",
            "index_name": "btc_usd",
            "expiry_ms": expiry_ms,
            "fetched_at_ms": max_r,
            "timestamp_semantics": "unverified_minute_label",
            "points": [[max_r - 120_000, 62_000.0], [max_r - 60_000, 62_000.0]],
        },
        "history": [],
        "received_at_ms": now_ms,
    }

    def _snapshot_tree(root_dir: Path) -> dict[str, bytes]:
        return {
            str(p.relative_to(root_dir)): p.read_bytes()
            for p in sorted(root_dir.rglob("*"))
            if p.is_file() and p.name != seal.HAND_LOCK_FILENAME
        }

    with _responses_server(lambda body: _script(body, side="put", rule="new_entry")) as (ep_url, posted):
        monkeypatch.setenv("LLM_API_KEY", "test-key")
        monkeypatch.setenv("LLM_BASE_URL", ep_url)
        monkeypatch.setenv("LLM_MODEL", "gpt-test")
        cfg = {"endpoint": ep_url, "api_key": "test-key", "model": "gpt-test", "timeout_s": 5}
        prompt_spec = {"prompt_version": "v22", "system_prompt": "test"}

        # Case A: expected.json exists, input.md bytes corrupted post-commit
        dos_a = tmp_path / "da"
        h_a = deal_runner._frozen_evidence_dir_write(
            dos_a, dossier_id=did, hand_id=hid, expiry_ms=expiry_ms, source=source_doc,
            plugin=plugin, now_ms=now_ms, slot_ms=slot_ms, plan_doc=json.loads(plan_file.read_text(encoding="utf-8")),
        )
        assert deal_runner._freeze_state(h_a) == "COMMITTED_VALID"
        (h_a / "evidence" / "input.md").write_bytes(b"TAMPERED_INPUT")
        snap_a = _snapshot_tree(h_a)

        assert deal_runner._freeze_state(h_a) == "COMMITTED_CORRUPT"
        assert deal_runner._is_hand_freeze_complete(h_a) is False
        assert deal_runner._find_pending_hands(dos_a) == []
        assert deal_runner.advance_hand(h_a, llm_config=cfg, prompt_spec=prompt_spec, clock=lambda: now_ms + 500)["status"] == "FROZEN_EVIDENCE_CORRUPT"
        assert deal_runner.freeze_and_advance_hand(
            dos_a, dossier_id=did, hand_id=hid, expiry_ms=expiry_ms, source=source_doc,
            plugin=plugin, llm_config=cfg, clock=lambda: now_ms + 500, slot_ms=slot_ms,
        )["status"] == "FROZEN_EVIDENCE_CORRUPT"
        assert deal_runner.main([
            "--root", str(dos_a), "--archive", str(arch), "--no-live-capture",
            "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
        ]) == 0
        assert _snapshot_tree(h_a) == snap_a
        assert not (h_a / "decision.json").exists()
        assert len(posted) == 0

        # Case B: expected.json exists, source.json deleted post-commit
        dos_b = tmp_path / "db"
        h_b = deal_runner._frozen_evidence_dir_write(
            dos_b, dossier_id=did, hand_id=hid, expiry_ms=expiry_ms, source=source_doc,
            plugin=plugin, now_ms=now_ms, slot_ms=slot_ms, plan_doc=json.loads(plan_file.read_text(encoding="utf-8")),
        )
        (h_b / "evidence" / "source.json").unlink()
        snap_b = _snapshot_tree(h_b)

        assert deal_runner._freeze_state(h_b) == "COMMITTED_CORRUPT"
        assert deal_runner.main([
            "--root", str(dos_b), "--archive", str(arch), "--no-live-capture",
            "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
        ]) == 0
        assert _snapshot_tree(h_b) == snap_b
        assert not (h_b / "decision.json").exists()
        assert len(posted) == 0


def _make_wb_view(
    *,
    now_ms: int,
    flow_end_ms: int,
    expiry_ms: int,
    pin_computed_ms: int,
    pin_stale: bool = False,
    flow_gap: bool = False,
    flow_bar_complete: bool = True,
) -> dict[str, Any]:
    return {
        "updated_at_ms": now_ms,
        "market_context": {
            "market_facts": {
                "volume_price": {
                    "micro_flow": {
                        "fast_4h": {
                            "data_ready": True,
                            "symbol": "BTCUSDT",
                            "source": "binance_spot_aggtrades",
                            "cvd_unit": "BTC",
                            "cvd_sum": -420.5,
                            "momentum_return_pct": -2.15,
                            "bar_complete": flow_bar_complete,
                            "gap": flow_gap,
                            "window_start_ms": flow_end_ms - 4 * 3_600_000,
                            "end_ts_ms": flow_end_ms,
                            "available_at_ms": flow_end_ms,
                        }
                    }
                }
            }
        },
        "expiry_gamma": {
            "status": "ok",
            "computed_at_ms": pin_computed_ms,
            "available_at_ms": pin_computed_ms,
            "by_expiry": {
                "TESTEXP": {
                    "expiry_ms": expiry_ms,
                    "stale": pin_stale,
                    "walls": {"pin": 58_000},
                    "expected_move_usd": 2200.0,
                    "atm_iv_pct": 58.0,
                    "computed_at_ms": pin_computed_ms,
                    "pin_source": evidence_qual.PIN_SOURCE,
                    "pin_method": evidence_qual.PIN_METHOD,
                    "pin_status": "ok",
                }
            },
        },
    }


def test_section6_p5_pre_post_recheck_and_independent_c_clause_gate(tmp_path: Path) -> None:
    """V2.3.1: active P5 hold reviewer retired; verify absence of runtime module."""
    _ = tmp_path
    assert not (Path(__file__).resolve().parents[1] / "tools" / "astra_hold_reviewer_v1.py").exists()
    return
    from tests.test_v22_direct_admission import _build_direct_sealed_hand

    now_ms = int(time.time() * 1000)
    expiry_ms = now_ms + 8 * 3_600_000
    dos_root = tmp_path / "dos_p5"
    hand_dir = _build_direct_sealed_hand(
        dos_root, dossier_id="D_P5_V222", hand_id="hand_p5_v222", side="put",
        short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
        short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms,
        decided_at_ms=now_ms - 5_000, spot_usd=62_000,
    )
    es_fill_ms = now_ms - 1_000

    def _mk_ep(ep_id: str = "ep_1", *, exit_latched: bool = False, exit_reason: str | None = None, matched: str = "0.1"):
        return contracts.EpisodeState(
            episode_id=ep_id, env="LIVE", subaccount_id="sub-1", dossier_id="D_P5_V222",
            hand_id="hand_p5_v222", p5_episode_id="p5_1", side="put",
            short_instrument="BTC-TEST-58000-P", long_instrument="BTC-TEST-56000-P",
            short_strike_usd=D("58000"), long_strike_usd=D("56000"), expiry_ms=expiry_ms,
            contract_hash="", phase=contracts.LifecyclePhase.TP_MANAGED,
            created_at_ms=now_ms - 2_000, decided_at_ms=now_ms - 5_000, link_recorded_at_ms=0,
            auth_epoch=1, target_qty_btc=D("0.1"), entry_spot_usd=D("62000"),
            entry_closed=True, entry_closed_at_ms=es_fill_ms, matched_qty_btc=D(matched),
            exit_latched=exit_latched, exit_latch_reason=exit_reason,
            m1_invalidation="new_entry", m1_check_interval_ms=300_000, m1_entry_at_ms=es_fill_ms,
        )

    ep = _mk_ep()
    reply_cfg = {"c_ids": ["C1"], "c_basis": "C1 broken [E_FLOW_4H]"}

    def _revoke_script(body):
        args = json.dumps({
            "verdict": "REVOKE",
            "affected_conditions": list(reply_cfg["c_ids"]),
            "key_facts": {"min_buffer_usd": "0", "path_summary": "touched 58000", "c_basis": str(reply_cfg["c_basis"])},
            "public_reply": "revoke requested",
        })
        item = {
            "type": "function_call", "id": "fc_h1", "status": "completed", "call_id": "call_h1",
            "name": "deliver_hold_verdict", "arguments": args,
        }
        return [_response_event("response.created", body), _done(item, 0), _response_event("response.completed", body, [item])]

    def _read_revoke_event(hdir: Path, rev_id: str) -> dict[str, Any]:
        matches = list((hdir / "events").glob(f"revoke_{rev_id}_*.json"))
        assert len(matches) == 1
        return json.loads(matches[0].read_text(encoding="utf-8"))

    with _responses_server(_revoke_script) as (ep_url, posted):
        cfg = {"endpoint": ep_url, "api_key": "k", "model": "gpt-test", "timeout_s": 5}

        # 1) Stale status right before POST -> 0 LLM calls
        r_stale = hold_reviewer.review_active_episode(
            episode=ep, hand_dir=hand_dir, index_points=[(now_ms, 58_000)],
            llm_config=cfg, spot_usd=D("58000"),
            clock=lambda: now_ms + 100,
            recheck_episode=lambda: (_ for _ in ()).throw(hold_reviewer.StaleExecStatusError("status_expired")),
        )
        assert r_stale["status"] == "HOLD_REVIEW_FAILED" and r_stale["stage"] == "stale_exec_status"

        # 2) Episode switched during Deribit fetch -> 0 LLM calls
        r_sw = hold_reviewer.review_active_episode(
            episode=ep, hand_dir=hand_dir, index_points=[(now_ms, 58_000)],
            llm_config=cfg, spot_usd=D("58000"),
            clock=lambda: now_ms + 200,
            recheck_episode=lambda: _mk_ep(ep_id="ep_2"),
        )
        assert r_sw["status"] == "HOLD_REVIEW_FAILED" and r_sw["stage"] == "pre_post_status_changed"

        # 3) TP/M1 exit latched or cleared during Deribit fetch -> 0 LLM calls
        r_ex = hold_reviewer.review_active_episode(
            episode=ep, hand_dir=hand_dir, index_points=[(now_ms, 58_000)],
            llm_config=cfg, spot_usd=D("58000"),
            clock=lambda: now_ms + 300,
            recheck_episode=lambda: _mk_ep(exit_latched=True, exit_reason="M1_MECHANICAL"),
        )
        assert r_ex["status"] == "HOLD_REVIEW_FAILED" and r_ex["stage"] == "pre_post_status_changed"

        r_clr = hold_reviewer.review_active_episode(
            episode=ep, hand_dir=hand_dir, index_points=[(now_ms, 58_000)],
            llm_config=cfg, spot_usd=D("58000"),
            clock=lambda: now_ms + 400,
            recheck_episode=lambda: None,
        )
        assert r_clr["status"] == "HOLD_REVIEW_FAILED" and r_clr["stage"] == "pre_post_status_changed"
        assert len(posted) == 0

        # 4a) CONFIRMED_TOUCHED + raw unverified extra_evidence_summary string (no qualified_evidence) -> UNVERIFIED
        r_raw = hold_reviewer.review_active_episode(
            episode=ep, hand_dir=hand_dir, index_points=[(now_ms, 58_000)],
            llm_config=cfg, spot_usd=D("58000"),
            extra_evidence_summary="unverified raw string pretending to be C evidence",
            clock=lambda: now_ms + 500,
            recheck_episode=lambda: _mk_ep(),
        )
        assert r_raw["status"] == "AI_REVOKE_UNVERIFIED"
        assert len(posted) == 1
        unver_doc = _read_revoke_event(hand_dir, r_raw["review_id"])
        assert unver_doc["body"]["shadow_action"] == "REVOKE_UNVERIFIED_ATTRIBUTION"
        assert unver_doc["body"]["unverified_reason"] == "missing_qualified_c_clause_evidence"
        assert "revoke_authorization" not in unver_doc["body"]

        # 4b) Stale / degraded / pre-ES Workbench view -> rejected by evidence_qual -> AI_REVOKE_UNVERIFIED
        bad_views = (
            _make_wb_view(now_ms=now_ms + 600, flow_end_ms=now_ms - 65 * 60_000, expiry_ms=expiry_ms, pin_computed_ms=now_ms - 25 * 60_000),  # stale (>60m flow, >20m pin)
            _make_wb_view(now_ms=now_ms + 600, flow_end_ms=now_ms, expiry_ms=expiry_ms, pin_computed_ms=now_ms - 25 * 60_000, flow_gap=True),  # degraded gap
            _make_wb_view(now_ms=now_ms + 600, flow_end_ms=es_fill_ms - 5_000, expiry_ms=expiry_ms, pin_computed_ms=es_fill_ms - 5_000),  # pre-ES!
            _make_wb_view(now_ms=now_ms + 600, flow_end_ms=es_fill_ms, expiry_ms=expiry_ms + 86_400_000, pin_computed_ms=now_ms, flow_bar_complete=False),  # incomplete bar + wrong expiry
        )
        for bad_view in bad_views:
            r_bad_v = hold_reviewer.review_active_episode(
                episode=ep, hand_dir=hand_dir, index_points=[(now_ms, 58_000)],
                llm_config=cfg, spot_usd=D("58000"),
                qualified_evidence=bad_view,
                clock=lambda: now_ms + 600,
                recheck_episode=lambda: _mk_ep(),
            )
            assert r_bad_v["status"] == "AI_REVOKE_UNVERIFIED"
            bad_doc = _read_revoke_event(hand_dir, r_bad_v["review_id"])
            assert bad_doc["body"]["unverified_reason"] == "missing_qualified_c_clause_evidence"
            assert "revoke_authorization" not in bad_doc["body"]

        # 4c) Valid qualified Workbench view + invalid C ID ["C99"] -> affected_condition_not_in_frozen_c
        valid_view = _make_wb_view(
            now_ms=now_ms + 700, flow_end_ms=now_ms + 500, expiry_ms=expiry_ms, pin_computed_ms=now_ms + 600,
        )
        reply_cfg["c_ids"] = ["C99"]
        reply_cfg["c_basis"] = "claiming C99 broken [E_FLOW_4H]"
        r_bad_c = hold_reviewer.review_active_episode(
            episode=ep, hand_dir=hand_dir, index_points=[(now_ms, 58_000)],
            llm_config=cfg, spot_usd=D("58000"),
            qualified_evidence=valid_view,
            clock=lambda: now_ms + 700,
            recheck_episode=lambda: _mk_ep(),
        )
        assert r_bad_c["status"] == "AI_REVOKE_UNVERIFIED"
        assert _read_revoke_event(hand_dir, r_bad_c["review_id"])["body"]["unverified_reason"] == "affected_condition_not_in_frozen_c"

        # 4d) Valid qualified Workbench view + C1 + c_basis missing qualified ref ID -> c_basis_missing_qualified_ref
        reply_cfg["c_ids"] = ["C1"]
        reply_cfg["c_basis"] = "generic prose without citing manifest ref"
        r_no_ref = hold_reviewer.review_active_episode(
            episode=ep, hand_dir=hand_dir, index_points=[(now_ms, 58_000)],
            llm_config=cfg, spot_usd=D("58000"),
            qualified_evidence=valid_view,
            clock=lambda: now_ms + 750,
            recheck_episode=lambda: _mk_ep(),
        )
        assert r_no_ref["status"] == "AI_REVOKE_UNVERIFIED"
        assert _read_revoke_event(hand_dir, r_no_ref["review_id"])["body"]["unverified_reason"] == "c_basis_missing_qualified_ref"

        # 5) CONFIRMED_TOUCHED + qualified post-ES Workbench evidence + valid C1 + cited E_FLOW_4H -> AI_REVOKE_AUTHORIZED
        reply_cfg["c_ids"] = ["C1"]
        reply_cfg["c_basis"] = "spot taker CVD turned negative [E_FLOW_4H], short leg pin confirmed [E_GAMMA_PIN]"
        r_ok = hold_reviewer.review_active_episode(
            episode=ep, hand_dir=hand_dir, index_points=[(now_ms, 58_000)],
            llm_config=cfg, spot_usd=D("58000"),
            qualified_evidence=valid_view,
            clock=lambda: now_ms + 800,
            recheck_episode=lambda: _mk_ep(),
        )
        assert r_ok["status"] == "AI_REVOKE_AUTHORIZED"
        ok_doc = _read_revoke_event(hand_dir, r_ok["review_id"])
        assert ok_doc["body"]["revoke_authorization"]["c_ids"] == ["C1"]
        assert ok_doc["body"]["revoke_authorization"]["qualified_evidence_refs"] == ["E_FLOW_4H", "E_GAMMA_PIN"]


def test_section10_full_single_chain_official_plan_to_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Single continuous business chain: Official Plan -> Deal CLI -> Freeze -> Seal -> Coordinator -> EP/ES -> TP -> M1 -> Settle."""
    now_ms = int(time.time() * 1000)
    slot_ms = now_ms - 15_000
    expiry_ms = slot_ms + 57_600_000
    plan_file = _write_plan_for_slot(tmp_path, "plan_chain.json", slot_ms)
    dos_root = tmp_path / "dos_chain"
    arch_root = tmp_path / "arch_chain"

    put_ok = _make_p0_case(
        side="put", short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
        short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms, now_ms=now_ms, spot_usd=62_000,
    )
    call_ok = _make_p0_case(
        side="call", short_inst="BTC-TEST-66000-C", long_inst="BTC-TEST-68000-C",
        short_strike=66_000, long_strike=68_000, expiry_ms=expiry_ms, now_ms=now_ms, spot_usd=62_000,
    )
    _write_archive_case(arch_root, slot_ms, "put", put_ok)
    _write_archive_case(arch_root, slot_ms, "call", call_ok)

    # 1. Formal Deal Runner CLI runs official Plan -> freezes evidence -> 1 SSE POST -> seals decision.json
    max_r = max(int(put_ok["build"]["built_at_ms"]), int(call_ok["build"]["built_at_ms"]))
    mock_pts = [[max_r - 180_000, 62_000.0], [max_r - 120_000, 62_000.0], [max_r - 60_000, 62_000.0]]
    mock_inst = [
        {"instrument_name": n, "expiration_timestamp": expiry_ms, "settlement_currency": "BTC", "base_currency": "BTC", "kind": "option", "option_type": ("put" if n.endswith("-P") else "call"), "strike": float(n.split("-")[2]), "is_active": True}
        for n in ("BTC-TEST-58000-P", "BTC-TEST-56000-P", "BTC-TEST-66000-C", "BTC-TEST-68000-C")
    ]
    with _mock_deribit_http_server(62_000.0, mock_pts, instruments=mock_inst) as d_url:
        monkeypatch.setenv("ASTRA_DERIBIT_PUBLIC_URL", d_url)
        with _responses_server(lambda body: _script(body, side="put", rule="new_entry")) as (ep_url, posted):
            monkeypatch.setenv("LLM_API_KEY", "test-key")
            monkeypatch.setenv("LLM_BASE_URL", ep_url)
            monkeypatch.setenv("LLM_MODEL", "gpt-test")
            rc = deal_runner.main([
                "--root", str(dos_root), "--archive", str(arch_root), "--no-live-capture",
                "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
            ])
            assert rc == 0 and len(posted) == 1

    decs = list((dos_root / "dossiers").glob("Deribit_BTC_*/hands/hand_*/decision.json"))
    assert len(decs) == 1
    hand_dir = decs[0].parent
    dec_doc = json.loads(decs[0].read_text(encoding="utf-8"))
    decided_ms = int(dec_doc["decided_at_ms"])

    # 2. Coordinator directly admits sealed decision.json -> EP + ES simulated fills -> TP_MANAGED
    venue = joint._new_venue_from_p5_contract(
        {
            "side": "put",
            "short_instrument": "BTC-TEST-58000-P",
            "long_instrument": "BTC-TEST-56000-P",
            "short_strike_usd": 58_000,
            "long_strike_usd": 56_000,
            "expiry_ms": expiry_ms,
        },
        now_ms=decided_ms + 2_000,
        spot_usd=62_000,
    )
    exec_dir = tmp_path / "exec_chain"
    exec_dir.mkdir(parents=True, exist_ok=True)
    st = store_mod.ExecutionStore(exec_dir / "exec_store.sqlite")
    adp = _ChartMockAdapter(venue)
    status_path = exec_dir / "public_status.json"
    coord = coord_mod.ExecutionCoordinator(
        mode="TESTNET", env_tag="tn", subaccount_id="sub-tn-1",
        store=st, adapter=adp, status_path=status_path, dossier_root=dos_root,
        config=contracts.ExecConfig(initial_qty_btc=D("0.1"), max_entry_slice_btc=D("0.1")),
    )
    try:
        coord.startup_init(now_ms=decided_ms + 2_000)
        coord.handle_capital_policy(
            {"entry_armed": True, "budget_cap_btc": "0.50", "max_qty_btc": "0.1", "operator": "chain"},
            now_ms=decided_ms + 2_000, run_tick_after=False,
        )
        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=8, dt_ms=50)
        ep = st.get_active_episode()
        assert ep is not None and ep.phase == contracts.LifecyclePhase.TP_MANAGED
        assert ep.hand_id == hand_dir.name and ep.matched_qty_btc == D("0.1")

        # 3. public_status.json flushed synchronously (P5 Hold Reviewer retired in V2.3.1)
        pub_doc = json.loads(status_path.read_text(encoding="utf-8"))
        assert pub_doc["active_episode"]["episode_id"] == ep.episode_id

        # 4. In-process M1 check at first checkpoint (+120s finalization) -> then breach at cp2 (+180s carry-forward grace)
        first_cp = (ep.m1_entry_at_ms // 60_000 + 1) * 60_000  # type: ignore[operator]
        adp.chart_points = [(first_cp, D("60500"))]
        venue.set_server_time(first_cp + 120_000)
        _step_m1_sync(coord, ep.episode_id, first_cp + 120_000)
        assert st.get_episode(ep.episode_id).m1_last_checked_at_ms == first_cp  # type: ignore[union-attr]

        cp2 = first_cp + 300_000
        adp.chart_points = [
            (first_cp + i * 60_000, D(str(px)))
            for i, px in enumerate((60_500, 57_800, 59_500, 59_500, 59_500, 59_500))
        ]
        venue.set_server_time(cp2 + 180_000)
        _step_m1_sync(coord, ep.episode_id, cp2 + 180_000)
        ep_m1 = st.get_episode(ep.episode_id)
        assert ep_m1 is not None and ep_m1.exit_latched is True and ep_m1.exit_latch_reason == "M1_MECHANICAL"

        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=8, dt_ms=5_000)
        ep_final = st.get_episode(ep.episode_id)
        assert ep_final is not None and ep_final.short_liability_cleared is True
        # Historical evidence & sealed decision remain intact after exit
        assert seal.verify_sealed_hand_decision(hand_dir)["decision"]["attempt_id"] == dec_doc["attempt_id"]
    finally:
        st.close()


@contextmanager
def _mock_deribit_http_server(
    spot_price: float,
    chart_points: list[list[float]],
    *,
    instruments: list[dict[str, Any]] | None = None,
):
    class _DHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args):
            return

        def do_GET(self):
            if self.path.startswith("/api/v2/public/get_index_price"):
                body = json.dumps({"result": {"index_price": spot_price}}).encode("utf-8")
            elif self.path.startswith("/api/v2/public/get_index_chart_data"):
                body = json.dumps({"result": {"data": chart_points}}).encode("utf-8")
            elif self.path.startswith("/api/v2/public/get_instruments") and instruments is not None:
                body = json.dumps({"result": instruments}).encode("utf-8")
            elif self.path.startswith("/api/v2/public/get_tradingview_chart_data"):
                from urllib.parse import parse_qs, urlparse
                qs = parse_qs(urlparse(self.path).query)
                end_ts = int((qs.get("end_timestamp") or [int(time.time() * 1000)])[0])
                anchor = (end_ts // 60_000) * 60_000
                ticks = [anchor - i * 60_000 for i in range(250, 0, -1)]
                closes = [spot_price * (1.0 + (0.0002 if i % 2 == 0 else -0.0002)) for i in range(len(ticks))]
                body = json.dumps({"result": {"status": "ok", "ticks": ticks, "close": closes}}).encode("utf-8")
            elif self.path.startswith("/api/v2/public/get_volatility_index_data"):
                from urllib.parse import parse_qs, urlparse
                qs = parse_qs(urlparse(self.path).query)
                end_ts = int((qs.get("end_timestamp") or [int(time.time() * 1000)])[0])
                anchor = (end_ts // 60_000) * 60_000
                rows = [[anchor - i * 60_000, 55.0, 55.1, 54.9, 55.0] for i in range(15, 0, -1)]
                body = json.dumps({"result": {"data": rows, "continuation": None}}).encode("utf-8")
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _DHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_section10b_full_cli_p5_hold_reviewer_revoke_to_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """V2.3.1: active P5 hold reviewer CLI retired; verify absence of module & systemd units."""
    _ = (tmp_path, monkeypatch, capsys)
    root = Path(__file__).resolve().parents[1]
    assert not (root / "tools" / "astra_hold_reviewer_v1.py").exists()
    assert not (root / "deploy" / "xxproject_server" / "systemd_units_unified" / "astra-hold-reviewer.service").exists()
    return
    t_base = int(time.time() * 1000)
    slot_ms = t_base - 25_000
    case_now = t_base - 20_000
    expiry_ms = slot_ms + 57_600_000
    plan_file = _write_plan_for_slot(tmp_path, "pcli.json", slot_ms)
    dos_root = tmp_path / "dc"
    arch_root = tmp_path / "ac"

    put_ok = _make_p0_case(
        side="put", short_inst="BTC-TEST-58000-P", long_inst="BTC-TEST-56000-P",
        short_strike=58_000, long_strike=56_000, expiry_ms=expiry_ms, now_ms=case_now, spot_usd=62_000,
    )
    call_ok = _make_p0_case(
        side="call", short_inst="BTC-TEST-66000-C", long_inst="BTC-TEST-68000-C",
        short_strike=66_000, long_strike=68_000, expiry_ms=expiry_ms, now_ms=case_now, spot_usd=62_000,
    )
    _write_archive_case(arch_root, slot_ms, "put", put_ok)
    _write_archive_case(arch_root, slot_ms, "call", call_ok)

    def _dual_sse_router(body):
        tools = body.get("tools") or []
        tname = tools[0]["name"] if tools else ""
        created = _response_event("response.created", body)
        if tname == "deliver_verdict":
            return _script(body, side="put", rule="new_entry")
        item = {
            "type": "function_call",
            "id": "fc_cli_hold",
            "call_id": "call_cli_hold",
            "name": "deliver_hold_verdict",
            "status": "completed",
            "arguments": json.dumps(
                {
                    "verdict": "REVOKE",
                    "affected_conditions": ["C1"],
                    "key_facts": {
                        "min_buffer_usd": "0",
                        "path_summary": "short leg 58000 touched after ES",
                        "c_basis": "post-ES taker flow negative [E_FLOW_4H] and pin confirmed [E_GAMMA_PIN]",
                    },
                    "public_reply": "cli dual-proof revoke",
                },
                ensure_ascii=False,
            ),
        }
        return [created, _done(item, 0), _response_event("response.completed", body, [item])]

    max_r = max(int(put_ok["build"]["built_at_ms"]), int(call_ok["build"]["built_at_ms"]))
    mock_pts = [[max_r - 180_000, 62_000.0], [max_r - 120_000, 62_000.0], [max_r - 60_000, 62_000.0]]
    mock_inst = [
        {"instrument_name": n, "expiration_timestamp": expiry_ms, "settlement_currency": "BTC", "base_currency": "BTC", "kind": "option", "option_type": ("put" if n.endswith("-P") else "call"), "strike": float(n.split("-")[2]), "is_active": True}
        for n in ("BTC-TEST-58000-P", "BTC-TEST-56000-P", "BTC-TEST-66000-C", "BTC-TEST-68000-C")
    ]
    with _responses_server(_dual_sse_router) as (ep_url, posted):
        monkeypatch.setenv("LLM_API_KEY", "test-key")
        monkeypatch.setenv("LLM_BASE_URL", ep_url)
        monkeypatch.setenv("LLM_MODEL", "gpt-test")
        with _mock_deribit_http_server(62_000.0, mock_pts, instruments=mock_inst) as d_url:
            monkeypatch.setenv("ASTRA_DERIBIT_PUBLIC_URL", d_url)
            assert deal_runner.main([
                "--root", str(dos_root), "--archive", str(arch_root), "--no-live-capture",
                "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
            ]) == 0
        monkeypatch.delenv("ASTRA_DERIBIT_PUBLIC_URL", raising=False)
        capsys.readouterr()
        assert len(posted) == 1

        decs = list((dos_root / "dossiers").glob("Deribit_BTC_*/hands/hand_*/decision.json"))
        assert len(decs) == 1
        hand_dir = decs[0].parent
        dec_doc = json.loads(decs[0].read_text(encoding="utf-8"))
        decided_ms = int(dec_doc["decided_at_ms"])
        coord_start_ms = decided_ms + 100

        venue = joint._new_venue_from_p5_contract(
            {
                "side": "put",
                "short_instrument": "BTC-TEST-58000-P",
                "long_instrument": "BTC-TEST-56000-P",
                "short_strike_usd": 58_000,
                "long_strike_usd": 56_000,
                "expiry_ms": expiry_ms,
            },
            now_ms=coord_start_ms,
            spot_usd=62_000,
        )
        exec_dir = tmp_path / "ec"
        exec_dir.mkdir(parents=True, exist_ok=True)
        st = store_mod.ExecutionStore(exec_dir / "exec_store.sqlite")
        adp = _ChartMockAdapter(venue)
        status_path = exec_dir / "public_status.json"
        coord = coord_mod.ExecutionCoordinator(
            mode="TESTNET", env_tag="tn", subaccount_id="sub-tn-1",
            store=st, adapter=adp, status_path=status_path, dossier_root=dos_root,
            config=contracts.ExecConfig(initial_qty_btc=D("0.1"), max_entry_slice_btc=D("0.1")),
        )
        try:
            coord.startup_init(now_ms=coord_start_ms)
            coord.handle_capital_policy(
                {"entry_armed": True, "budget_cap_btc": "0.50", "max_qty_btc": "0.1", "operator": "cli"},
                now_ms=coord_start_ms, run_tick_after=False,
            )
            exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=8, dt_ms=5)
            ep = st.get_active_episode()
            assert ep is not None and ep.phase == contracts.LifecyclePhase.TP_MANAGED
            es_ts = ep.m1_entry_at_ms or ep.entry_closed_at_ms
            assert es_ts is not None
            # Advance real wall clock slightly past venue fill so post-ES timestamps satisfy > es_ts and <= wall_now
            while int(time.time() * 1000) < es_ts + 40:
                time.sleep(0.01)
            wall_now = int(time.time() * 1000)
            touch_ts = es_ts + 10
            stale_view = _make_wb_view(
                now_ms=wall_now, flow_end_ms=es_ts - 60_000, expiry_ms=expiry_ms, pin_computed_ms=es_ts - 60_000,
            )
            fresh_view = _make_wb_view(
                now_ms=wall_now,
                flow_end_ms=es_ts + 20,
                expiry_ms=expiry_ms,
                pin_computed_ms=es_ts + 25,
            )
            cd_file = tmp_path / "cd.json"

            with _mock_deribit_http_server(58_000.0, [[touch_ts, 58_000.0]]) as deribit_url:
                # Negative CLI run: pre-ES direct objective market data -> AI_REVOKE_UNVERIFIED -> Coordinator ignores exit!
                with monkeypatch.context() as mc:
                    snap_stale = _install_hold_direct_evidence(
                        mc,
                        tmp_path / "snap_stale.jsonl",
                        now_ms=wall_now,
                        flow_end_ms=es_ts - 60_000,
                        expiry_ms=expiry_ms,
                        pin_computed_ms=es_ts - 60_000,
                    )
                    assert hold_reviewer.main([
                        "--exec-status", str(status_path),
                        "--dossier-root", str(dos_root),
                        "--cooldown-file", str(cd_file),
                        "--deribit-base-url", deribit_url,
                        "--snapshots-jsonl", str(snap_stale),
                    ]) == 0
                    res_unver = json.loads(capsys.readouterr().out.strip())
                    assert res_unver["status"] == "AI_REVOKE_UNVERIFIED"
                exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=1, dt_ms=100)
                ep_mid = st.get_episode(ep.episode_id)
                assert ep_mid is not None and ep_mid.exit_latched is False
                assert any("P5_UNVERIFIED_REVOKE_IGNORED" in a for a in ep_mid.alerts)

                # Positive CLI run: qualified post-ES snapshots.jsonl flow + direct pin -> AI_REVOKE_AUTHORIZED -> RX/LX -> Settled!
                with monkeypatch.context() as mc:
                    snap_fresh = _install_hold_direct_evidence(
                        mc,
                        tmp_path / "snap_fresh.jsonl",
                        now_ms=wall_now,
                        flow_end_ms=es_ts + 20,
                        expiry_ms=expiry_ms,
                        pin_computed_ms=es_ts + 25,
                    )
                    assert hold_reviewer.main([
                        "--exec-status", str(status_path),
                        "--dossier-root", str(dos_root),
                        "--cooldown-file", str(cd_file),
                        "--deribit-base-url", deribit_url,
                        "--snapshots-jsonl", str(snap_fresh),
                    ]) == 0
                    res_auth = json.loads(capsys.readouterr().out.strip())
                    assert res_auth["status"] == "AI_REVOKE_AUTHORIZED"

            exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=8, dt_ms=5_000)
            ep_done = st.get_episode(ep.episode_id)
            assert ep_done is not None
            assert ep_done.exit_latched is True and ep_done.exit_latch_reason == "AI_REVOKE"
            assert ep_done.cashflow_settled is True
            assert seal.verify_sealed_hand_decision(hand_dir)["decision"]["attempt_id"] == dec_doc["attempt_id"]
        finally:
            st.close()

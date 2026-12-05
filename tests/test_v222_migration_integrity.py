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
from tools import astra_hold_reviewer_v1 as hold_reviewer
from tools import astra_market_snapshot_v1 as market_snap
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


@contextmanager
def _readonly_workbench_server(view_payload: dict[str, Any], case_files: dict[str, dict[str, Any]]):
    class _H(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args):
            return

        def do_GET(self):
            if self.path.startswith("/api/workbench/case-file/"):
                sid = self.path.split("/api/workbench/case-file/", 1)[1].split("?", 1)[0]
                doc = case_files.get(sid)
                if doc is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps(doc).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/api/workbench"):
                body = json.dumps(view_payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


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
            "--workbench-url", "none", "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
        ]) == 0
        assert len(posted) == 0

        # 2) L4 unaligned -> NO DEAL (0 POSTs)
        arch_bad_l4 = tmp_path / "arch_bad_l4"
        _write_archive_case(arch_bad_l4, slot_ms, "put", put_bad_l4)
        _write_archive_case(arch_bad_l4, slot_ms, "call", call_ok)
        assert deal_runner.main([
            "--root", str(tmp_path / "dos_bad_l4"), "--archive", str(arch_bad_l4),
            "--workbench-url", "none", "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
        ]) == 0
        assert len(posted) == 0

        # 3) Unexplained single side (missing call, no proof) -> NO DEAL (0 POSTs)
        arch_unexp = tmp_path / "arch_unexp"
        _write_archive_case(arch_unexp, slot_ms, "put", put_ok)
        assert deal_runner.main([
            "--root", str(tmp_path / "dos_unexp"), "--archive", str(arch_unexp),
            "--workbench-url", "none", "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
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
            "--workbench-url", "none", "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
        ]) == 0
        assert len(posted) == 0

        old_plan = _write_plan_for_slot(tmp_path, "plan_expired.json", now_ms - 3_600_000, deal_grace_ms=1_800_000)
        assert deal_runner.main([
            "--root", str(tmp_path / "dos_outwin"), "--archive", str(arch_unexp),
            "--workbench-url", "none", "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(old_plan),
        ]) == 0
        assert len(posted) == 0

        # 5) Full strict P0 two-sided -> DEALS CLEANLY (1 POST)
        arch_ok = tmp_path / "arch_ok"
        _write_archive_case(arch_ok, slot_ms, "put", put_ok)
        _write_archive_case(arch_ok, slot_ms, "call", call_ok)
        dos_ok = tmp_path / "dos_ok"
        assert deal_runner.main([
            "--root", str(dos_ok), "--archive", str(arch_ok),
            "--workbench-url", "none", "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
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
                "candidates": {
                    "put": {"status": "candidate", "expiry_ms": expiry_ms},
                    "call": {
                        "status": "gap",
                        "expiry_ms": expiry_ms,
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
                    "discovery_status": {"delta_population": {"complete": True, "verified_eligible": 0, "total_qualified": 0}},
                },
            ],
        }
        with _readonly_workbench_server(view_single, {"snap_put_1": put_ok}) as wb_url:
            dos_single = tmp_path / "dos_single"
            assert deal_runner.main([
                "--root", str(dos_single),
                "--archive", str(tmp_path / "missing_archive"),
                "--workbench-url", wb_url,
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
        view_err["discovery_status"]["capture_state"] = "PARTIAL"
        view_err["discovery_status"]["upstream_code"] = 429
        view_err["candidates"][1]["capture_gaps"] = ["delta_population_capture_incomplete"]
        with _readonly_workbench_server(view_err, {"snap_put_1": put_ok}) as wb_url_err:
            assert deal_runner.main([
                "--root", str(tmp_path / "dos_err"),
                "--archive", str(tmp_path / "missing_archive"),
                "--workbench-url", wb_url_err,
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

    # Simulate partial crashes: (a) input.md only, (b) +source.json, (c) +identity.json (before expected.json!)
    for tag, stage in (("d1", "after_input"), ("d2", "after_source"), ("d3", "after_identity")):
        dos_c = tmp_path / tag
        hdir = dos_c / "dossiers" / did / "hands" / hid
        ev_dir = hdir / "evidence"
        ev_dir.mkdir(parents=True, exist_ok=True)
        in_b = b"# partial hand\n"
        src_b = seal.encode({"cases": [], "cards": []})
        (ev_dir / "input.md").write_bytes(in_b)
        if stage in {"after_source", "after_identity"}:
            (ev_dir / "source.json").write_bytes(src_b)
        if stage == "after_identity":
            (ev_dir / "identity.json").write_bytes(
                seal.encode({"input_sha256": seal.sha(in_b), "source_sha256": seal.sha(src_b), "hand_frozen_at_ms": now_ms})
            )
        assert deal_runner._is_hand_freeze_complete(hdir) is False
        assert deal_runner._find_pending_hands(dos_c) == []
        adv = deal_runner.advance_hand(
            hdir,
            llm_config={"endpoint": "http://127.0.0.1:9/v1", "api_key": "k", "model": "gpt-test"},
            prompt_spec={"prompt_version": "v22", "system_prompt": "test"},
            clock=lambda: now_ms + 1_000,
        )
        assert adv["status"] == "INCOMPLETE_FROZEN_EVIDENCE"

    # Half-frozen hand after identity.json INSIDE valid window recovers cleanly via formal CLI!
    dos_recover = tmp_path / "d3"
    with _responses_server(lambda body: _script(body, side="put", rule="new_entry")) as (ep_url, posted):
        monkeypatch.setenv("LLM_API_KEY", "test-key")
        monkeypatch.setenv("LLM_BASE_URL", ep_url)
        monkeypatch.setenv("LLM_MODEL", "gpt-test")
        rc = deal_runner.main([
            "--root", str(dos_recover), "--archive", str(arch), "--workbench-url", "none",
            "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(plan_file),
        ])
        assert rc == 0 and len(posted) == 1
        hdir_rec = dos_recover / "dossiers" / did / "hands" / hid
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
            "--root", str(dos_exp), "--archive", str(arch), "--workbench-url", "none",
            "--cognitive-spec", str(OFFICIAL_COG_SPEC), "--plan", str(exp_plan),
        ])
        assert rc_exp == 0 and len(posted) == 1
        assert not (h_exp / "decision.json").exists()

    # REAL independent multi-process race (2 OS subprocesses) on the exact same scheduled slot -> 1 POST, 1 decision
    def _slow_script(body):
        time.sleep(0.35)
        return _script(body, side="put", rule="new_entry")

    with _responses_server(_slow_script) as (mp_url, mp_posted):
        dos_mp = tmp_path / "mp"
        env = dict(os.environ)
        env.update({
            "LLM_API_KEY": "test-key",
            "LLM_BASE_URL": mp_url,
            "LLM_MODEL": "gpt-test",
            "PYTHONPATH": str(ROOT),
        })
        cmd = [
            sys.executable,
            str(ROOT / "tools" / "astra_deal_runner_v1.py"),
            "--root", str(dos_mp),
            "--archive", str(arch),
            "--workbench-url", "none",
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


def test_section6_p5_pre_post_recheck_and_independent_c_clause_gate(tmp_path: Path) -> None:
    """Pre-POST staleness/switch/exit aborts with 0 LLM calls; CONFIRMED_TOUCHED alone cannot authorize REVOKE."""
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

    def _mk_ep(ep_id: str = "ep_1", *, exit_latched: bool = False, exit_reason: str | None = None, matched: str = "0.1"):
        return contracts.EpisodeState(
            episode_id=ep_id, env="LIVE", subaccount_id="sub-1", dossier_id="D_P5_V222",
            hand_id="hand_p5_v222", p5_episode_id="p5_1", side="put",
            short_instrument="BTC-TEST-58000-P", long_instrument="BTC-TEST-56000-P",
            short_strike_usd=D("58000"), long_strike_usd=D("56000"), expiry_ms=expiry_ms,
            contract_hash="", phase=contracts.LifecyclePhase.TP_MANAGED,
            created_at_ms=now_ms - 2_000, decided_at_ms=now_ms - 5_000, link_recorded_at_ms=0,
            auth_epoch=1, target_qty_btc=D("0.1"), entry_spot_usd=D("62000"),
            entry_closed=True, entry_closed_at_ms=now_ms - 1_000, matched_qty_btc=D(matched),
            exit_latched=exit_latched, exit_latch_reason=exit_reason,
            m1_invalidation="new_entry", m1_check_interval_ms=300_000, m1_entry_at_ms=now_ms - 1_000,
        )

    ep = _mk_ep()

    def _revoke_script(body):
        args = json.dumps({
            "verdict": "REVOKE",
            "affected_conditions": ["C1"],
            "key_facts": {"min_buffer_usd": "0", "path_summary": "touched 58000", "c_basis": "C1 broken"},
            "public_reply": "revoke requested",
        })
        item = {
            "type": "function_call", "id": "fc_h1", "status": "completed", "call_id": "call_h1",
            "name": "deliver_hold_verdict", "arguments": args,
        }
        return [_response_event("response.created", body), _done(item, 0), _response_event("response.completed", body, [item])]

    with _responses_server(_revoke_script) as (ep_url, posted):
        cfg = {"endpoint": ep_url, "api_key": "k", "model": "gpt-test", "timeout_s": 5}

        # 1) Stale status right before POST -> 0 LLM calls
        r_stale = hold_reviewer.review_active_episode(
            episode=ep, hand_dir=hand_dir, index_points=[(now_ms, 58_000)],
            llm_config=cfg, spot_usd=D("58000"), extra_evidence_summary="flow negative",
            clock=lambda: now_ms + 100,
            recheck_episode=lambda: (_ for _ in ()).throw(hold_reviewer.StaleExecStatusError("status_expired")),
        )
        assert r_stale["status"] == "HOLD_REVIEW_FAILED" and r_stale["stage"] == "stale_exec_status"

        # 2) Episode switched during Deribit fetch -> 0 LLM calls
        r_sw = hold_reviewer.review_active_episode(
            episode=ep, hand_dir=hand_dir, index_points=[(now_ms, 58_000)],
            llm_config=cfg, spot_usd=D("58000"), extra_evidence_summary="flow negative",
            clock=lambda: now_ms + 200,
            recheck_episode=lambda: _mk_ep(ep_id="ep_2"),
        )
        assert r_sw["status"] == "HOLD_REVIEW_FAILED" and r_sw["stage"] == "pre_post_status_changed"

        # 3) TP/M1 exit latched or cleared during Deribit fetch -> 0 LLM calls
        r_ex = hold_reviewer.review_active_episode(
            episode=ep, hand_dir=hand_dir, index_points=[(now_ms, 58_000)],
            llm_config=cfg, spot_usd=D("58000"), extra_evidence_summary="flow negative",
            clock=lambda: now_ms + 300,
            recheck_episode=lambda: _mk_ep(exit_latched=True, exit_reason="M1_MECHANICAL"),
        )
        assert r_ex["status"] == "HOLD_REVIEW_FAILED" and r_ex["stage"] == "pre_post_status_changed"

        r_clr = hold_reviewer.review_active_episode(
            episode=ep, hand_dir=hand_dir, index_points=[(now_ms, 58_000)],
            llm_config=cfg, spot_usd=D("58000"), extra_evidence_summary="flow negative",
            clock=lambda: now_ms + 400,
            recheck_episode=lambda: None,
        )
        assert r_clr["status"] == "HOLD_REVIEW_FAILED" and r_clr["stage"] == "pre_post_status_changed"
        assert len(posted) == 0

        # 4) CONFIRMED_TOUCHED WITHOUT independent C-clause evidence -> downgraded to AI_REVOKE_UNVERIFIED!
        r_no_c = hold_reviewer.review_active_episode(
            episode=ep, hand_dir=hand_dir, index_points=[(now_ms, 58_000)],
            llm_config=cfg, spot_usd=D("58000"), extra_evidence_summary="",
            clock=lambda: now_ms + 500,
            recheck_episode=lambda: _mk_ep(),
        )
        assert r_no_c["status"] == "AI_REVOKE_UNVERIFIED"
        assert len(posted) == 1
        unver_ev = sorted((hand_dir / "events").glob("revoke_*.json"))[-1]
        unver_doc = json.loads(unver_ev.read_text(encoding="utf-8"))
        assert unver_doc["body"]["shadow_action"] == "REVOKE_UNVERIFIED_ATTRIBUTION"
        assert unver_doc["body"]["unverified_reason"] == "missing_independent_c_clause_evidence"
        assert "revoke_authorization" not in unver_doc["body"]

        # 5) CONFIRMED_TOUCHED WITH independent C-clause evidence -> AI_REVOKE_AUTHORIZED
        r_ok = hold_reviewer.review_active_episode(
            episode=ep, hand_dir=hand_dir, index_points=[(now_ms, 58_000)],
            llm_config=cfg, spot_usd=D("58000"),
            extra_evidence_summary="4h/12h spot taker CVD turned strongly negative across support.",
            clock=lambda: now_ms + 600,
            recheck_episode=lambda: _mk_ep(),
        )
        assert r_ok["status"] == "AI_REVOKE_AUTHORIZED"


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
    with _responses_server(lambda body: _script(body, side="put", rule="new_entry")) as (ep_url, posted):
        monkeypatch.setenv("LLM_API_KEY", "test-key")
        monkeypatch.setenv("LLM_BASE_URL", ep_url)
        monkeypatch.setenv("LLM_MODEL", "gpt-test")
        rc = deal_runner.main([
            "--root", str(dos_root), "--archive", str(arch_root), "--workbench-url", "none",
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

        # 3. public_status.json flushed synchronously & P5 Hold Reviewer reads it cleanly
        ep_pub = hold_reviewer._episode_from_public_status(status_path, now_ms=venue.server_time_ms)
        assert ep_pub is not None and ep_pub.episode_id == ep.episode_id

        # 4. In-process M1 check at first checkpoint (safe) -> then breach at cp2 -> M1_MECHANICAL -> RX/LX -> CASHFLOW_SETTLED
        first_cp = (ep.m1_entry_at_ms // 60_000 + 1) * 60_000  # type: ignore[operator]
        adp.chart_points = [(first_cp, D("60500"))]
        venue.set_server_time(first_cp + 5_000)
        _step_m1_sync(coord, ep.episode_id, first_cp + 5_000)
        assert st.get_episode(ep.episode_id).m1_last_checked_at_ms == first_cp  # type: ignore[union-attr]

        cp2 = first_cp + 300_000
        adp.chart_points = [
            (first_cp + i * 60_000, D(str(px)))
            for i, px in enumerate((60_500, 57_800, 59_500, 59_500, 59_500, 59_500))
        ]
        venue.set_server_time(cp2 + 5_000)
        _step_m1_sync(coord, ep.episode_id, cp2 + 5_000)
        ep_m1 = st.get_episode(ep.episode_id)
        assert ep_m1 is not None and ep_m1.exit_latched is True and ep_m1.exit_latch_reason == "M1_MECHANICAL"

        exec_p2._drive(coord, venue, "BTC-TEST-58000-P", "BTC-TEST-56000-P", n=8, dt_ms=5_000)
        ep_final = st.get_episode(ep.episode_id)
        assert ep_final is not None and ep_final.short_liability_cleared is True
        # Historical evidence & sealed decision remain intact after exit
        assert seal.verify_sealed_hand_decision(hand_dir)["decision"]["attempt_id"] == dec_doc["attempt_id"]
    finally:
        st.close()

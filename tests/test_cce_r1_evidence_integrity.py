"""CCE-R1 End-to-End Objective Evidence Integrity & Financial Semantics Contract Tests.

Covers GOAL sections 3-9 without weakening any existing safety invariant:
1. Full Deal Runner -> Freeze -> Request -> HTTP Wire Body objective evidence continuity
   (`index_path`, `history`, `band_snapshot`, `instruments`, native & built `level_card@0.1`,
   boundary-bucket anti-lookahead `双as-of核验`).
2. Proven `MARKET_SINGLE_SIDE_ONLY` single-side evidence & absence handling (never literal `"None"`).
3. Strict 4-way distinction:
   (A) Legitimate absence (`history=[]`, `band_snapshot=None`) -> rendered explicitly, not blocked;
   (B) Engineering drop / missing required evidence / failed Deribit public read -> fail closed, 0 raw JSON fallback, 0 POSTs;
   (C) Render exception -> fail closed, 0 raw JSON fallback, 0 POSTs;
   (D) Identity / expiry / time-travel conflict -> fail closed.
4. P0-2 `p0_strict@1` financial exit semantics clarity while keeping `legacy_v1` unchanged.
5. Baseline version identity, `configuration_id` isolation, saved-reply recovery preservation,
   and historical frozen hand immutability.
6. Wire body SHA-256 mismatch fail-closed fencing (`DELIVERY_UNKNOWN`).
7. Mixed archive + Workbench >60s skew automatic full-Workbench recovery.
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
import time
from pathlib import Path
from typing import Any

import pytest

from tools import astra_deal_runner_v1 as deal_runner
from tools import astra_decision_seal_v1 as seal
from tools import astra_evidence_qual_v1 as evidence_qual
from tools import astra_financial_instruction as instruction
from tools import astra_level_behaviour_v1 as levels
from tools import astra_player_input_v1 as player_input
from tools.cognitive import default_v1
from tests.test_v21_instruction_joint import _responses_server, _script
from tests.test_v222_migration_integrity import (
    OFFICIAL_COG_SPEC,
    OFFICIAL_PLAN_PATH,
    _make_p0_case,
    _readonly_workbench_server,
    _write_archive_case,
    _write_plan_for_slot,
)


HOUR = 3_600_000
MINUTE = 60_000


class _FakeDeribitPublicClient:
    def __init__(self, *, instruments: list[dict[str, Any]], index_points: list[tuple[int, float]]) -> None:
        self._instruments = instruments
        self._index_points = tuple((int(t), float(p)) for t, p in index_points)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get_instruments(self, *, currency: str = "BTC", kind: str = "option", expired: bool = False) -> list[dict[str, Any]]:
        self.calls.append(("get_instruments", {"currency": currency, "kind": kind, "expired": expired}))
        return list(self._instruments)

    def get_index_chart_data(self, index_name: str = "btc_usd", range_name: str = "1d") -> tuple[tuple[int, float], ...]:
        self.calls.append(("get_index_chart_data", {"index_name": index_name, "range_name": range_name}))
        return self._index_points


def _make_rich_p0_case(
    *,
    side: str,
    short_inst: str,
    long_inst: str,
    short_strike: int,
    long_strike: int,
    expiry_ms: int,
    now_ms: int,
    spot_usd: float = 62_000.0,
    pin_usd: float = 61_500.0,
    asof_offset_ms: int = -5_000,
) -> dict[str, Any]:
    case_obj = _make_p0_case(
        side=side,
        short_inst=short_inst,
        long_inst=long_inst,
        short_strike=short_strike,
        long_strike=long_strike,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=int(spot_usd),
        include_l4=True,
        l4_aligned=True,
        asof_offset_ms=asof_offset_ms,
    )
    asof_ms = int(case_obj["asof_ms"])
    built_ms = int(case_obj["build"]["built_at_ms"])
    case_obj["index_usd"] = spot_usd
    case_obj["layers"]["L3"][0]["values"].update(
        {
            "walls": {"pin": pin_usd, "call_wall": 66_000, "put_wall": 58_000},
            "top": {
                "oi_call": [{"strike": 64_000, "oi": 250.0}, {"strike": 66_000, "oi": 500.0}],
                "oi_put": [{"strike": 60_000, "oi": 220.0}, {"strike": 58_000, "oi": 480.0}],
                "gamma_call": [{"strike": 64_000, "gamma": 10.0}],
                "gamma_put": [{"strike": 60_000, "gamma": 12.0}],
            },
        }
    )
    case_obj["refs"]["L7.events"] = {"layer": "L7", "index": 0}
    case_obj["layers"]["L7"] = [
        {
            "ref": "L7.events",
            "quality": "ok",
            "asof_ms": asof_ms,
            "available_at_ms": built_ms,
            "values": {"events": [], "blocking_event": False},
        }
    ]
    case_obj["build"]["content_sha256"] = evidence_qual.canonical_case_content_sha256(case_obj)
    return case_obj


def _make_minute_points(
    end_ms: int,
    *,
    hours: int = 30,
    base_price: float = 62_000.0,
    step_delta: float = 0.0,
    last_price: float | None = None,
) -> list[tuple[int, float]]:
    last_min = (end_ms // MINUTE) * MINUTE
    count = hours * 60 + 1
    start_min = last_min - (count - 1) * MINUTE
    pts: list[tuple[int, float]] = []
    for idx in range(count):
        t = start_min + idx * MINUTE
        px = base_price + (idx % 7) * step_delta
        if idx == count - 1 and last_price is not None:
            px = last_price
        pts.append((t, float(px)))
    return pts


def _make_instruments(expiry_ms: int) -> list[dict[str, Any]]:
    names = [
        "BTC-TEST-58000-P",
        "BTC-TEST-56000-P",
        "BTC-TEST-66000-C",
        "BTC-TEST-68000-C",
    ]
    return [
        {
            "instrument_name": name,
            "expiration_timestamp": expiry_ms,
            "settlement_currency": "BTC",
            "is_active": True,
        }
        for name in names
    ]


def _seed_full_archive_metadata(
    archive_root: Path,
    *,
    expiry_ms: int,
    min_read: int,
    max_read: int,
    pin_usd: float = 61_500.0,
) -> dict[str, Any]:
    exp_day = dt.datetime.fromtimestamp(expiry_ms / 1000.0, tz=dt.timezone.utc).date().isoformat()
    # 1) structure/<expiry_day>.jsonl (native clocked rows + 1 legacy unclocked row)
    struct_dir = archive_root / "structure"
    struct_dir.mkdir(parents=True, exist_ok=True)
    struct_file = struct_dir / f"{exp_day}.jsonl"
    strikes = [
        {"k": k, "c_oi": 200.0 + i * 10, "p_oi": 180.0 + i * 12}
        for i, k in enumerate((56_000, 58_000, 60_000, 61_500, 64_000, 66_000, 68_000))
    ]
    srows: list[dict[str, Any]] = []
    start_4h = min_read - 4 * HOUR
    # Ensure coverage at t - 24h and across the 4h ARD window, step 30m
    for k_ts in range(min_read - 25 * HOUR, min_read, 30 * MINUTE):
        srows.append(
            {
                "schema": "structure_snapshot@0.1",
                "expiry_ms": expiry_ms,
                "at_ms": k_ts,
                "available_at_ms": k_ts + 2_000,
                "pin_source": "deribit_public/get_book_summary_by_currency",
                "pin_method": "astra_expiry_gamma_v1@1.0.0:profile.expected_move_max_unsigned_gamma",
                "pin_status": "ok",
                "strikes": strikes,
                "profile": {"walls": {"pin": pin_usd, "call_wall": 66_000, "put_wall": 58_000}},
            }
        )
    # Add one legacy unclocked row (no available_at_ms) inside 4h window that p0_strict strict_asof skips
    srows.append(
        {
            "schema": "structure_snapshot@0.1",
            "expiry_ms": expiry_ms,
            "at_ms": start_4h + 15 * MINUTE,
            "strikes": strikes,
            "profile": {"walls": {"pin": 61_999.0}},
        }
    )
    struct_file.write_text("\n".join(json.dumps(r) for r in srows) + "\n", encoding="utf-8")

    # 2) band_snapshots/<utc_day>.jsonl (stale row + valid row before start + invalid future row after start)
    band_dir = archive_root / "band_snapshots"
    band_dir.mkdir(parents=True, exist_ok=True)
    band_day = dt.datetime.fromtimestamp(start_4h / 1000.0, tz=dt.timezone.utc).date().isoformat()
    valid_band_ts = start_4h - 5 * MINUTE
    stale_band_ts = start_4h - 50 * MINUTE
    future_band_ts = start_4h + 5 * MINUTE
    valid_band = {
        "snapshot_exported_ms": valid_band_ts,
        "source_available_at_ms": valid_band_ts + 1_000,
        "factor_snapshot": {
            "anchor": {
                "gex_source_ts_ms": valid_band_ts - 10_000,
                "band_half": 350.0,
                "band_clamped": False,
                "ready": True,
                "freshness": "FRESH",
            }
        },
    }
    stale_band = {
        "snapshot_exported_ms": stale_band_ts,
        "source_available_at_ms": stale_band_ts + 1_000,
        "factor_snapshot": {
            "anchor": {
                "gex_source_ts_ms": stale_band_ts - 10_000,
                "band_half": 999.0,
                "band_clamped": False,
                "ready": True,
                "freshness": "FRESH",
            }
        },
    }
    future_band = {
        "snapshot_exported_ms": future_band_ts,
        "source_available_at_ms": future_band_ts + 1_000,
        "factor_snapshot": {
            "anchor": {
                "gex_source_ts_ms": future_band_ts - 10_000,
                "band_half": 777.0,
                "band_clamped": False,
                "ready": True,
                "freshness": "FRESH",
            }
        },
    }
    # Deliberately place stale first, valid middle, future last so reverse-scan skips future & picks valid!
    (band_dir / f"{band_day}.jsonl").write_text(
        "\n".join(json.dumps(r) for r in (stale_band, valid_band, future_band)) + "\n",
        encoding="utf-8",
    )

    # 3) flow/<expiry_day>.jsonl covering 24h window cleanly
    flow_dir = archive_root / "flow"
    flow_dir.mkdir(parents=True, exist_ok=True)
    frows: list[dict[str, Any]] = []
    f_start = max_read - 25 * HOUR
    while f_start < max_read:
        f_end = min(f_start + 15 * MINUTE, max_read - 1_000)
        if f_end <= f_start:
            break
        frows.append(
            {
                "schema": "strike_flow@0.1",
                "from_ms": f_start,
                "to_ms": f_end,
                "expiry_ms": expiry_ms,
                "truncated": False,
                "gap_from_ms": None,
                "rows": [
                    {"k": 58_000, "kind": "put", "buy_btc": 0.5, "sell_btc": 1.5, "n": 2},
                    {"k": 66_000, "kind": "call", "buy_btc": 1.2, "sell_btc": 0.4, "n": 2},
                ],
            }
        )
        f_start = f_end
    (flow_dir / f"{exp_day}.jsonl").write_text("\n".join(json.dumps(r) for r in frows) + "\n", encoding="utf-8")
    return {
        "exp_day": exp_day,
        "structure_rows": srows,
        "valid_band": valid_band,
        "flow_rows": frows,
        "strikes": [s["k"] for s in strikes],
    }


def _seed_native_level_card(
    archive_root: Path,
    *,
    exp_day: str,
    case_obj: dict[str, Any],
    points: list[tuple[int, float]],
    structure_rows: list[dict[str, Any]],
    flow_rows: list[dict[str, Any]],
    strikes: list[float],
    rnd: str = "r16",
) -> dict[str, Any]:
    l1_c = seal.extract_case_entry(case_obj, "L1.contract")["values"]
    walls = seal.extract_case_entry(case_obj, "L3.expiry_walls")["values"]
    tick = int(case_obj["build"]["built_at_ms"])
    cut = [p for p in points if p[0] <= tick]
    snaps = [r for r in structure_rows if isinstance(r.get("available_at_ms"), int) and r["available_at_ms"] <= tick]
    frows = [r for r in flow_rows if r["to_ms"] <= tick]
    # Deliberately build native card with minute_close semantics (or boundary index_usd matching last bucket)
    # so Path A verifies boundary-bucket anti-lookahead replacement (`双as-of核验`) fires inside build_input().
    card = levels.build_card(
        expiry_ms=int(l1_c["expiry_ms"]),
        rnd=rnd,
        side=str(l1_c["side"]),
        read_at_ms=tick,
        walls=walls,
        points=cut,
        case=case_obj,
        contract=l1_c,
        strikes=strikes,
        snapshots=snaps,
        flow_rows=frows,
        timestamp_semantics="minute_close",
    )
    lvl_dir = archive_root / "levels"
    lvl_dir.mkdir(parents=True, exist_ok=True)
    lvl_file = lvl_dir / f"{exp_day}.jsonl"
    with lvl_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(card, ensure_ascii=False) + "\n")
    return card


def test_p0_1_deal_runner_collects_and_seals_full_objective_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Path A (archive native card -> boundary replacement) & Path B (workbench fallback -> full built card)."""
    # Anchor to the previous completed UTC minute (+15s) so built_at_ms is strictly < real wall clock
    # AND a boundary minute bucket exists cleanly in (built_at_ms - 60s, built_at_ms].
    now_sec = int(time.time())
    minute_floor_ms = ((now_sec // 60) - 1) * 60 * 1000
    now_ms = minute_floor_ms + 15_000
    slot_ms = now_ms - 120_000
    expiry_ms = slot_ms + 57_600_000

    put_case = _make_rich_p0_case(
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=62_111.0,
        asof_offset_ms=-5_000,
    )
    call_case = _make_rich_p0_case(
        side="call",
        short_inst="BTC-TEST-66000-C",
        long_inst="BTC-TEST-68000-C",
        short_strike=66_000,
        long_strike=68_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=62_111.0,
        asof_offset_ms=-4_000,
    )
    max_read = max(int(put_case["build"]["built_at_ms"]), int(call_case["build"]["built_at_ms"]))
    min_read = min(int(put_case["build"]["built_at_ms"]), int(call_case["build"]["built_at_ms"]))
    points = _make_minute_points(max_read + 120_000, hours=30, base_price=62_000.0, step_delta=15.0)
    # Force exact boundary bucket at minute_floor_ms to distinct value 62_111.0 vs prior eligible minute 62_045.0
    points = [
        (t, 62_111.0 if t == minute_floor_ms else (62_045.0 if t == minute_floor_ms - MINUTE else p))
        for t, p in points
    ]
    fake_pub = _FakeDeribitPublicClient(instruments=_make_instruments(expiry_ms), index_points=points)
    monkeypatch.setattr(deal_runner, "_get_deribit_public_client", lambda: fake_pub)

    plan_file = _write_plan_for_slot(tmp_path, "plan.json", slot_ms)

    # Path A: Put from archive with native level card (whose index_usd matches boundary bucket 62_111.0)
    # + Call from archive with native level card.
    arch_a = tmp_path / "arch_a"
    _write_archive_case(arch_a, slot_ms, "put", put_case)
    _write_archive_case(arch_a, slot_ms, "call", call_case)
    meta_a = _seed_full_archive_metadata(arch_a, expiry_ms=expiry_ms, min_read=min_read, max_read=max_read)
    _seed_native_level_card(
        arch_a,
        exp_day=meta_a["exp_day"],
        case_obj=put_case,
        points=[p for p in points if p[0] <= max_read],
        structure_rows=meta_a["structure_rows"],
        flow_rows=meta_a["flow_rows"],
        strikes=meta_a["strikes"],
    )
    _seed_native_level_card(
        arch_a,
        exp_day=meta_a["exp_day"],
        case_obj=call_case,
        points=[p for p in points if p[0] <= max_read],
        structure_rows=meta_a["structure_rows"],
        flow_rows=meta_a["flow_rows"],
        strikes=meta_a["strikes"],
    )

    with _responses_server(lambda body: _script(body, side="put", rule="new_entry")) as (ep_url, posted):
        monkeypatch.setenv("LLM_API_KEY", "test-key")
        monkeypatch.setenv("LLM_BASE_URL", ep_url)
        monkeypatch.setenv("LLM_MODEL", "gpt-test")

        dos_a = tmp_path / "dos_a"
        assert (
            deal_runner.main(
                [
                    "--root", str(dos_a),
                    "--archive", str(arch_a),
                    "--workbench-url", "none",
                    "--cognitive-spec", str(OFFICIAL_COG_SPEC),
                    "--plan", str(plan_file),
                ]
            )
            == 0
        )
        assert len(posted) == 1
        _, wire_body = posted[0]

        hand_dirs = list((dos_a / "dossiers").glob("Deribit_BTC_*/hands/hand_*"))
        assert len(hand_dirs) == 1
        hand_a = hand_dirs[0]

        # Check range="2d" used on Deribit public call
        assert ("get_index_chart_data", {"index_name": "btc_usd", "range_name": "2d"}) in fake_pub.calls

        src_bytes = (hand_a / "evidence" / "source.json").read_bytes()
        src_doc = json.loads(src_bytes.decode("utf-8"))
        inp_bytes = (hand_a / "evidence" / "input.md").read_bytes()
        inp_text = inp_bytes.decode("utf-8")
        id_doc = json.loads((hand_a / "evidence" / "identity.json").read_text(encoding="utf-8"))
        exp_doc = json.loads((hand_a / "expected.json").read_text(encoding="utf-8"))
        req_files = list((hand_a / "responses").glob("*/request.json"))
        assert len(req_files) == 1
        req_doc = json.loads(req_files[0].read_text(encoding="utf-8"))

        # Source completeness & anti-lookahead cuts
        assert src_doc["index_path"]["schema"] == "index_path@0.1"
        assert src_doc["index_path"]["timestamp_semantics"] == "unverified_minute_label"
        assert all(t <= max_read for t, _ in src_doc["index_path"]["points"])
        assert any(r.get("compat_backfill_applied") is True for r in src_doc["history"])
        assert src_doc["band_snapshot"] == meta_a["valid_band"]
        assert len(src_doc["instruments"]) == 4
        assert all(isinstance(c.get("levels"), list) and len(c["levels"]) > 0 for c in src_doc["cards"])

        # Rendered objective evidence (no degraded fallback prose, anti-lookahead fired!)
        assert not inp_text.startswith("# Hand Evidence (")
        assert "缺可按当时可用时间对齐的本期Pin历史" not in inp_text
        assert "短腿历史覆盖不足" not in inp_text
        assert "240个分钟样本" in inp_text
        assert "半宽固定为窗前已知的350 USD" in inp_text
        assert "有效采样停留率" in inp_text
        assert "Call/Put OI 未提供/未提供" not in inp_text
        assert "近5分钟指数从" in inp_text
        assert "双as-of核验" in inp_text
        assert "合格图表末点" in inp_text

        # End-to-end consistency source.json -> identity.json -> expected.json -> request.json -> HTTP wire body
        assert seal.sha(src_bytes) == id_doc["source_sha256"] == exp_doc["evidence_source_sha256"]
        assert req_doc["metadata"]["source_sha256"] == id_doc["source_sha256"]
        assert seal.sha(inp_bytes) == id_doc["input_sha256"] == exp_doc["evidence_input_sha256"]
        assert req_doc["packet_hash"] == req_doc["user_sha256"] == id_doc["input_sha256"]
        assert req_doc["messages"][1]["content"] == inp_text
        assert wire_body["input"] == inp_text
        assert req_doc["system_sha256"] == seal.sha(wire_body["instructions"].encode("utf-8"))
        assert req_doc["messages_sha256"] == instruction.digest(req_doc["messages"])
        assert req_doc["body_sha256"] == req_doc["provider_body_sha256"] == instruction.digest(wire_body)

        # Path B: Workbench-only cases (no cases/ or levels/ on disk, only structure/ + band_snapshots/ + flow/)
        arch_b = tmp_path / "arch_b"
        _seed_full_archive_metadata(arch_b, expiry_ms=expiry_ms, min_read=min_read, max_read=max_read)
        view_b = {
            "updated_at_ms": now_ms,
            "discovery_status": {
                "capture_state": "COMPLETE",
                "side_status": {
                    "put": {"delta_population": {"complete": True, "verified_eligible": 1, "total_qualified": 1}},
                    "call": {"delta_population": {"complete": True, "verified_eligible": 1, "total_qualified": 1}},
                },
            },
            "candidates": [
                {
                    "side": "put",
                    "status": "candidate",
                    "formal_evidence_eligible": True,
                    "snapshot": {
                        "snapshot_id": put_case["case_id"],
                        "contract": {"expiry_ms": expiry_ms},
                        "market": {"quote": {"credit_btc": 0.0055, "valuation_ts_ms": put_case["asof_ms"]}},
                    },
                },
                {
                    "side": "call",
                    "status": "candidate",
                    "formal_evidence_eligible": True,
                    "snapshot": {
                        "snapshot_id": call_case["case_id"],
                        "contract": {"expiry_ms": expiry_ms},
                        "market": {"quote": {"credit_btc": 0.0055, "valuation_ts_ms": call_case["asof_ms"]}},
                    },
                },
            ],
        }
        dos_b = tmp_path / "dos_b"
        with _readonly_workbench_server(
            view_b, {put_case["case_id"]: put_case, call_case["case_id"]: call_case}
        ) as wb_url:
            assert (
                deal_runner.main(
                    [
                        "--root", str(dos_b),
                        "--archive", str(arch_b),
                        "--workbench-url", wb_url,
                        "--cognitive-spec", str(OFFICIAL_COG_SPEC),
                        "--plan", str(plan_file),
                    ]
                )
                == 0
            )
        assert len(posted) == 2
        hand_b = list((dos_b / "dossiers").glob("Deribit_BTC_*/hands/hand_*"))[0]
        src_b = json.loads((hand_b / "evidence" / "source.json").read_text(encoding="utf-8"))
        inp_b = (hand_b / "evidence" / "input.md").read_text(encoding="utf-8")
        # Built level card excludes boundary minute 62_111.0 and uses eligible 62_045.0 with real OI/flow
        assert all(c["index_usd"] == 62_045.0 for c in src_b["cards"])
        assert all("targeted_backfill_card_from_native_case" in c.get("data_gaps", []) for c in src_b["cards"])
        assert "240个分钟样本" in inp_b
        assert "Call/Put OI 未提供/未提供" not in inp_b


def test_p0_1_dual_side_and_proven_single_side_evidence_and_absent_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_sec = int(time.time())
    now_ms = ((now_sec // 60) - 1) * 60 * 1000 + 15_000
    slot_ms = now_ms - 60_000
    expiry_ms = slot_ms + 57_600_000
    put_case = _make_rich_p0_case(
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        spot_usd=62_000.0,
    )
    read_ms = int(put_case["build"]["built_at_ms"])
    points = _make_minute_points(read_ms, hours=30, base_price=62_000.0)
    fake_pub = _FakeDeribitPublicClient(instruments=_make_instruments(expiry_ms)[:2], index_points=points)
    monkeypatch.setattr(deal_runner, "_get_deribit_public_client", lambda: fake_pub)

    arch = tmp_path / "arch"
    meta = _seed_full_archive_metadata(arch, expiry_ms=expiry_ms, min_read=read_ms, max_read=read_ms)
    plan_file = _write_plan_for_slot(tmp_path, "plan.json", slot_ms)
    view_single = {
        "updated_at_ms": now_ms,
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
                "snapshot": {
                    "snapshot_id": put_case["case_id"],
                    "contract": {"expiry_ms": expiry_ms},
                    "market": {"quote": {"credit_btc": 0.0055, "valuation_ts_ms": put_case["asof_ms"]}},
                },
            },
            {
                "side": "call",
                "status": "gap",
                "formal_evidence_eligible": False,
                "discovery_status": {"delta_population": {"complete": True, "verified_eligible": 0, "total_qualified": 0}},
            },
        ],
    }

    dos = tmp_path / "dos"
    with _responses_server(lambda body: _script(body, side="put", rule="new_entry")) as (ep_url, posted):
        monkeypatch.setenv("LLM_API_KEY", "test-key")
        monkeypatch.setenv("LLM_BASE_URL", ep_url)
        monkeypatch.setenv("LLM_MODEL", "gpt-test")
        with _readonly_workbench_server(view_single, {put_case["case_id"]: put_case}) as wb_url:
            assert (
                deal_runner.main(
                    [
                        "--root", str(dos),
                        "--archive", str(arch),
                        "--workbench-url", wb_url,
                        "--cognitive-spec", str(OFFICIAL_COG_SPEC),
                        "--plan", str(plan_file),
                    ]
                )
                == 0
            )
    assert len(posted) == 1
    hand = list((dos / "dossiers").glob("Deribit_BTC_*/hands/hand_*"))[0]
    src = json.loads((hand / "evidence" / "source.json").read_text(encoding="utf-8"))
    inp = (hand / "evidence" / "input.md").read_text(encoding="utf-8")
    assert src["readiness_status"] == "MARKET_SINGLE_SIDE_ONLY"
    assert "call" in src["absent_sides"]
    assert "240个分钟样本" in inp
    assert "禁止输出 Accept/Call" in inp
    assert "（None）" not in inp

    # Direct build_input with empty/None absent_sides entry must never emit literal "(None)"
    direct_md = player_input.build_input(
        put_case,
        None,
        src["cards"][0],
        None,
        index_path=src["index_path"],
        ard_history=src["history"],
        ard_band_snapshot=meta["valid_band"],
        input_profile="p0_strict@1",
        absent_sides={"call": None},
    )
    assert "（None）" not in direct_md
    assert "完整市场发现确认无合格价差候选" in direct_md

    # DefaultCognitivePlugin rejects single-side source missing matching absent_sides
    plug = default_v1.DefaultCognitivePlugin()
    bad_single = {k: v for k, v in src.items() if k != "absent_sides"}
    with pytest.raises(ValueError, match="absent_sides"):
        plug.render_evidence(bad_single, {"dossier_id": hand.parent.parent.name, "hand_id": hand.name})


def test_p0_1_distinguish_legitimate_absence_vs_drop_render_error_and_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_sec = int(time.time())
    now_ms = ((now_sec // 60) - 1) * 60 * 1000 + 15_000
    slot_ms = now_ms - 60_000
    expiry_ms = slot_ms + 57_600_000
    put_case = _make_rich_p0_case(
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
    )
    call_case = _make_rich_p0_case(
        side="call",
        short_inst="BTC-TEST-66000-C",
        long_inst="BTC-TEST-68000-C",
        short_strike=66_000,
        long_strike=68_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
    )
    max_read = max(int(put_case["build"]["built_at_ms"]), int(call_case["build"]["built_at_ms"]))
    points = _make_minute_points(max_read - MINUTE, hours=30, base_price=62_000.0)
    card_put = {
        "schema": "level_card@0.1",
        "case_id": put_case["case_id"],
        "side": "put",
        "expiry_ms": expiry_ms,
        "contract_key": "BTC-TEST-58000-P|BTC-TEST-56000-P",
        "read_at_ms": int(put_case["build"]["built_at_ms"]),
        "index_usd": 62_000.0,
        "levels": [],
    }
    card_call = {
        "schema": "level_card@0.1",
        "case_id": call_case["case_id"],
        "side": "call",
        "expiry_ms": expiry_ms,
        "contract_key": "BTC-TEST-66000-C|BTC-TEST-68000-C",
        "read_at_ms": int(call_case["build"]["built_at_ms"]),
        "index_usd": 62_000.0,
        "levels": [],
    }
    valid_ip = {
        "schema": "index_path@0.1",
        "index_name": "btc_usd",
        "expiry_ms": expiry_ms,
        "fetched_at_ms": max_read,
        "timestamp_semantics": "unverified_minute_label",
        "points": points,
    }
    plug = default_v1.DefaultCognitivePlugin()
    ctx = {"dossier_id": "D_CAT", "hand_id": "h_cat", "expiry_ms": expiry_ms}

    # Category A: Legitimate empty history=[] and band_snapshot=None -> renders cleanly with explicit gaps
    legit_src = {
        "cases": [put_case, call_case],
        "cards": [card_put, card_call],
        "index_path": valid_ip,
        "history": [],
        "band_snapshot": None,
    }
    md_a = plug.render_evidence(legit_src, ctx)
    assert md_a.startswith("# AI牌手完整输入")
    assert "缺可按当时可用时间对齐的本期Pin历史" in md_a

    # Category B: Engineering drops (missing index_path / history / levels) -> fail closed, 0 raw JSON
    for dropped_key in ("index_path", "history"):
        dropped = {k: v for k, v in legit_src.items() if k != dropped_key}
        with pytest.raises(ValueError, match=dropped_key):
            plug.render_evidence(dropped, ctx)
    stub_src = {
        **legit_src,
        "cards": [{k: v for k, v in card_put.items() if k != "levels"}, card_call],
    }
    with pytest.raises(ValueError, match="levels"):
        plug.render_evidence(stub_src, ctx)

    # Category B2: Deribit public outage / stale index_path / unverified instrument / duplicate conflicting card
    plan_doc = json.loads(OFFICIAL_PLAN_PATH.read_text(encoding="utf-8"))
    arch_fail = tmp_path / "arch_fail"
    _write_archive_case(arch_fail, slot_ms, "put", put_case)
    _write_archive_case(arch_fail, slot_ms, "call", call_case)

    class _BoomPub:
        def get_instruments(self, **_kw):
            raise RuntimeError("deribit_timeout")

    diag_b2: dict[str, Any] = {}
    assert (
        deal_runner._collect_scheduled_market_cases(
            slot_ms=slot_ms,
            expiry_ms=expiry_ms,
            now_ms=now_ms,
            archive_root=arch_fail,
            workbench_url="none",
            plan_doc=plan_doc,
            diagnostics=diag_b2,
            public_client=_BoomPub(),
        )
        is None
    )
    assert "instruments_error" in diag_b2

    stale_pub = _FakeDeribitPublicClient(
        instruments=_make_instruments(expiry_ms),
        index_points=_make_minute_points(max_read - 20 * MINUTE, hours=24),
    )
    diag_stale: dict[str, Any] = {}
    assert (
        deal_runner._collect_scheduled_market_cases(
            slot_ms=slot_ms,
            expiry_ms=expiry_ms,
            now_ms=now_ms,
            archive_root=arch_fail,
            workbench_url="none",
            plan_doc=plan_doc,
            diagnostics=diag_stale,
            public_client=stale_pub,
        )
        is None
    )
    assert "index_path_error" in diag_stale

    # Category C: Render exception propagates (never swallowed into raw JSON dump; zero freeze residue)
    monkeypatch.setattr(player_input, "build_input", lambda *_a, **_kw: (_ for _ in ()).throw(KeyError("boom")))
    with pytest.raises(KeyError, match="boom"):
        plug.render_evidence(legit_src, ctx)
    dos_c = tmp_path / "dos_c"
    with pytest.raises(KeyError, match="boom"):
        deal_runner._frozen_evidence_dir_write(
            dos_c, dossier_id="D_C", hand_id="h_c", expiry_ms=expiry_ms, source=legit_src, plugin=plug, now_ms=now_ms
        )
    assert not (dos_c / "dossiers" / "D_C" / "hands" / "h_c").exists()
    monkeypatch.undo()

    # Category D: Identity / expiry / time-travel conflicts fail closed
    bad_exp_ip = {**legit_src, "index_path": {**valid_ip, "expiry_ms": expiry_ms + HOUR}}
    with pytest.raises(ValueError, match="index_path"):
        plug.render_evidence(bad_exp_ip, ctx)
    bad_name_ip = {**legit_src, "index_path": {**valid_ip, "index_name": "eth_usd"}}
    with pytest.raises(ValueError, match="index_path"):
        plug.render_evidence(bad_name_ip, ctx)
    fut_ip = {**legit_src, "index_path": {**valid_ip, "points": [*points, [max_read + 60_000, 62_500.0]]}}
    with pytest.raises(ValueError, match="index_path"):
        plug.render_evidence(fut_ip, ctx)
    fut_hist = {
        **legit_src,
        "history": [
            {
                "schema": "structure_snapshot@0.1",
                "expiry_ms": expiry_ms,
                "at_ms": max_read + 1_000,
                "available_at_ms": max_read + 1_000,
            }
        ],
    }
    with pytest.raises(ValueError, match="history"):
        plug.render_evidence(fut_hist, ctx)
    fut_band = {
        **legit_src,
        "band_snapshot": {
            "snapshot_exported_ms": max_read + 1_000,
            "source_available_at_ms": max_read + 1_000,
            "factor_snapshot": {"anchor": {"gex_source_ts_ms": max_read}},
        },
    }
    with pytest.raises(ValueError, match="band_snapshot"):
        plug.render_evidence(fut_band, ctx)
    conflict_hist = {**legit_src, "ard_history": [{"schema": "structure_snapshot@0.1"}]}
    with pytest.raises(ValueError, match="conflicting_history_keys"):
        plug.render_evidence(conflict_hist, ctx)


def test_p0_2_financial_semantics_p0_strict_vs_legacy_parity() -> None:
    now_ms = int(time.time() * 1000)
    expiry_ms = now_ms + 57_600_000
    put_case = _make_rich_p0_case(
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
    )
    call_case = _make_rich_p0_case(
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
        "side": "put",
        "expiry_ms": expiry_ms,
        "contract_key": "BTC-TEST-58000-P|BTC-TEST-56000-P",
        "read_at_ms": int(put_case["build"]["built_at_ms"]),
        "index_usd": 62_000.0,
        "levels": [],
    }
    call_card = {
        "schema": "level_card@0.1",
        "case_id": call_case["case_id"],
        "side": "call",
        "expiry_ms": expiry_ms,
        "contract_key": "BTC-TEST-66000-C|BTC-TEST-68000-C",
        "read_at_ms": int(call_case["build"]["built_at_ms"]),
        "index_usd": 62_000.0,
        "levels": [],
    }
    p0_text = player_input.build_input(put_case, call_case, put_card, call_card, input_profile="p0_strict@1")
    assert "并不必等到机械越界才退出" not in p0_text
    assert "机械M1独立触发且不等待模型确认" in p0_text
    assert "P5虽不必等待M1触发" in p0_text
    assert "入场后触腿事实与合格C条款破坏证据" in p0_text
    assert "不构成实际退出权限" in p0_text

    legacy_text = player_input.build_input(put_case, call_case, put_card, call_card, input_profile="legacy_v1")
    assert "并不必等到机械越界才退出" in legacy_text


def test_baseline_identity_retry_recovery_and_historical_immutability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_ms = int(time.time() * 1000)
    slot_ms = now_ms - 60_000
    expiry_ms = slot_ms + 57_600_000
    put_case = _make_rich_p0_case(
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
    )
    call_case = _make_rich_p0_case(
        side="call",
        short_inst="BTC-TEST-66000-C",
        long_inst="BTC-TEST-68000-C",
        short_strike=66_000,
        long_strike=68_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
    )
    max_read = max(int(put_case["build"]["built_at_ms"]), int(call_case["build"]["built_at_ms"]))
    points = _make_minute_points(max_read - MINUTE, hours=30, base_price=62_000.0)
    src_new = {
        "cases": [put_case, call_case],
        "cards": [
            {
                "schema": "level_card@0.1",
                "case_id": put_case["case_id"],
                "side": "put",
                "expiry_ms": expiry_ms,
                "contract_key": "BTC-TEST-58000-P|BTC-TEST-56000-P",
                "read_at_ms": int(put_case["build"]["built_at_ms"]),
                "index_usd": 62_000.0,
                "levels": [],
            },
            {
                "schema": "level_card@0.1",
                "case_id": call_case["case_id"],
                "side": "call",
                "expiry_ms": expiry_ms,
                "contract_key": "BTC-TEST-66000-C|BTC-TEST-68000-C",
                "read_at_ms": int(call_case["build"]["built_at_ms"]),
                "index_usd": 62_000.0,
                "levels": [],
            },
        ],
        "index_path": {
            "schema": "index_path@0.1",
            "index_name": "btc_usd",
            "expiry_ms": expiry_ms,
            "fetched_at_ms": max_read,
            "timestamp_semantics": "unverified_minute_label",
            "points": points,
        },
        "history": [],
        "received_at_ms": max_read + 100,
    }
    plug = default_v1.DefaultCognitivePlugin()
    dos = tmp_path / "dos"
    plan_doc = json.loads(OFFICIAL_PLAN_PATH.read_text(encoding="utf-8"))
    with _responses_server(lambda body: _script(body, side="put", rule="new_entry")) as (ep_url, _posted):
        res_new = deal_runner.freeze_and_advance_hand(
            dos,
            dossier_id="Deribit_BTC_NEW",
            hand_id="hand_new_001",
            expiry_ms=expiry_ms,
            source=src_new,
            plugin=plug,
            llm_config={"endpoint": ep_url, "api_key": "k", "model": "deepseek-v4-pro"},
            clock=lambda: now_ms + 1_000,
            slot_ms=slot_ms,
            plan_doc=plan_doc,
        )
    assert res_new["status"] == "DECIDED"
    h_new = dos / "dossiers" / "Deribit_BTC_NEW" / "hands" / "hand_new_001"
    id_new = json.loads((h_new / "evidence" / "identity.json").read_text(encoding="utf-8"))
    att_new = json.loads(next((h_new / "responses").glob("*/attempt.json")).read_text(encoding="utf-8"))
    assert id_new["render_version"] == "player_input_p0_strict@1.1"
    assert isinstance(id_new.get("rules_sha256"), str) and len(id_new["rules_sha256"]) == 64
    assert isinstance(id_new.get("generator"), dict) and "astra_player_input_v1.py" in id_new["generator"]
    assert id_new["source_bundle_available_at_ms"] == max_read + 100
    assert att_new["configuration_id"] != seal.identity("cfg", "player_initial_system@1.6-underwriting", "deepseek-v4-pro")

    # Saved-reply recovery & pending retry on historical pre-CCE-R1 hand preserves original baseline identity & bytes
    h_old = dos / "dossiers" / "Deribit_BTC_OLD" / "hands" / "hand_old_001"
    ev_old = h_old / "evidence"
    ev_old.mkdir(parents=True, exist_ok=True)
    old_src_bytes = seal.encode(
        {
            "cases": [put_case, call_case],
            "cards": [
                {
                    "schema": "level_card@0.1",
                    "case_id": put_case["case_id"],
                    "side": "put",
                    "expiry_ms": expiry_ms,
                    "contract_key": "BTC-TEST-58000-P|BTC-TEST-56000-P",
                    "read_at_ms": int(put_case["build"]["built_at_ms"]),
                    "index_usd": 62_000.0,
                },
                {
                    "schema": "level_card@0.1",
                    "case_id": call_case["case_id"],
                    "side": "call",
                    "expiry_ms": expiry_ms,
                    "contract_key": "BTC-TEST-66000-C|BTC-TEST-68000-C",
                    "read_at_ms": int(call_case["build"]["built_at_ms"]),
                    "index_usd": 62_000.0,
                },
            ],
        }
    )
    old_inp_bytes = b"# Legacy Frozen Input\n"
    (ev_old / "source.json").write_bytes(old_src_bytes)
    (ev_old / "input.md").write_bytes(old_inp_bytes)
    (ev_old / "identity.json").write_bytes(
        seal.encode(
            {
                "input_sha256": seal.sha(old_inp_bytes),
                "source_sha256": seal.sha(old_src_bytes),
                "hand_frozen_at_ms": now_ms - 5_000,
                "cognitive_plugin": "default_v1",
                "cognitive_version": "player_initial_system@1.6-underwriting",
            }
        )
    )
    (h_old / "expected.json").write_bytes(
        seal.encode(
            {
                "dossier_id": "Deribit_BTC_OLD",
                "hand_id": "hand_old_001",
                "expiry_ms": expiry_ms,
                "verdict_seal": seal.VERDICT_SEAL,
                "evidence_input_sha256": seal.sha(old_inp_bytes),
                "evidence_source_sha256": seal.sha(old_src_bytes),
                "plan": {"plan_id": "daily_r16@8", "verdict_interface": instruction.INTERFACE},
            }
        )
    )
    call_old = h_old / "api_calls" / f"att_001_{now_ms - 4_000}"
    call_old.mkdir(parents=True, exist_ok=True)
    old_req = {
        "verdict_seal": seal.VERDICT_SEAL,
        "verdict_interface": instruction.INTERFACE,
        "packet_hash": seal.sha(old_inp_bytes),
        "model": "deepseek-v4-pro",
        "parameters": {"reasoning_effort": "high", "max_tokens": 32768},
        "messages": [{"role": "system", "content": "old sys"}, {"role": "user", "content": "# Legacy Frozen Input\n"}],
        "metadata": {
            "initial_context": {"dossier_id": "Deribit_BTC_OLD", "hand_id": "hand_old_001", "attempt_id": call_old.name},
            "contract_pair": {
                "put": seal.extract_source_contract(json.loads(old_src_bytes), "put")[0],
                "call": seal.extract_source_contract(json.loads(old_src_bytes), "call")[0],
            },
            "prompt_version": "player_initial_system@1.6-underwriting",
        },
    }
    (call_old / "request.json").write_bytes(seal.encode(old_req))
    # Construct valid saved SSE terminal reply matching old_req's put candidate
    cat_old = instruction.candidates(old_req["metadata"]["contract_pair"], seal.sha(old_inp_bytes), "hand_old_001")
    put_cid = next(cid for cid in cat_old if cid.startswith("put-"))
    saved_term = {
        "id": "resp_old",
        "object": "response",
        "status": "completed",
        "output": [
            {
                "type": "function_call",
                "name": "deliver_verdict",
                "status": "completed",
                "arguments": json.dumps(
                    {
                        "verdict": {
                            "action": "Accept",
                            "candidate": put_cid,
                            "m1": "new_entry",
                            "ard": {"depends": False},
                            "conditions": "old C1",
                            "strongest_counter": "old counter",
                            "rationale": "old rationale",
                            "cognitive_notes": "old notes",
                        }
                    },
                    ensure_ascii=False,
                ),
            }
        ],
    }
    (call_old / "reply.json").write_bytes(
        seal.encode({"model": "deepseek-v4-pro", "received_at_ms": now_ms - 1_000, "text": json.dumps(saved_term)})
    )

    rec = deal_runner.advance_hand(
        h_old,
        llm_config={"endpoint": "http://127.0.0.1:9/v1", "model": "deepseek-v4-pro"},
        prompt_spec={"prompt_version": plug.version, "system_prompt": plug.system_prompt({})},
        clock=lambda: now_ms,
    )
    assert rec["status"] == "RECOVERED_FROM_SAVED_REPLY"
    att_old = json.loads((h_old / "responses" / call_old.name / "attempt.json").read_text(encoding="utf-8"))
    assert att_old["prompt_version"] == "player_initial_system@1.6-underwriting"
    assert att_old["configuration_id"] == seal.identity("cfg", "player_initial_system@1.6-underwriting", "deepseek-v4-pro")
    assert (ev_old / "input.md").read_bytes() == old_inp_bytes
    assert (ev_old / "source.json").read_bytes() == old_src_bytes
    dec_bytes_before = (h_old / "decision.json").read_bytes()
    again = deal_runner.advance_hand(
        h_old,
        llm_config={"endpoint": "http://127.0.0.1:9/v1", "model": "deepseek-v4-pro"},
        prompt_spec={"prompt_version": plug.version, "system_prompt": plug.system_prompt({})},
        clock=lambda: now_ms + 500,
    )
    assert again["status"] == "ALREADY_DECIDED"
    assert (h_old / "decision.json").read_bytes() == dec_bytes_before


def test_wire_body_digest_mismatch_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now_ms = int(time.time() * 1000)
    slot_ms = now_ms - 60_000
    expiry_ms = slot_ms + 57_600_000
    put_case = _make_rich_p0_case(
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
    )
    call_case = _make_rich_p0_case(
        side="call",
        short_inst="BTC-TEST-66000-C",
        long_inst="BTC-TEST-68000-C",
        short_strike=66_000,
        long_strike=68_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
    )
    max_read = max(int(put_case["build"]["built_at_ms"]), int(call_case["build"]["built_at_ms"]))
    src_doc = {
        "cases": [put_case, call_case],
        "cards": [
            {
                "schema": "level_card@0.1",
                "case_id": put_case["case_id"],
                "side": "put",
                "expiry_ms": expiry_ms,
                "contract_key": "BTC-TEST-58000-P|BTC-TEST-56000-P",
                "read_at_ms": int(put_case["build"]["built_at_ms"]),
                "index_usd": 62_000.0,
                "levels": [],
            },
            {
                "schema": "level_card@0.1",
                "case_id": call_case["case_id"],
                "side": "call",
                "expiry_ms": expiry_ms,
                "contract_key": "BTC-TEST-66000-C|BTC-TEST-68000-C",
                "read_at_ms": int(call_case["build"]["built_at_ms"]),
                "index_usd": 62_000.0,
                "levels": [],
            },
        ],
        "index_path": {
            "schema": "index_path@0.1",
            "index_name": "btc_usd",
            "expiry_ms": expiry_ms,
            "fetched_at_ms": max_read,
            "timestamp_semantics": "unverified_minute_label",
            "points": _make_minute_points(max_read - MINUTE, hours=30, base_price=62_000.0),
        },
        "history": [],
    }
    monkeypatch.setattr(
        instruction,
        "post_response",
        lambda *_a, **_kw: {
            "model": "gpt-test",
            "received_at_ms": now_ms,
            "text": "{}",
            "request_body_sha256": "0" * 64,
        },
    )
    dos = tmp_path / "dos"
    res = deal_runner.freeze_and_advance_hand(
        dos,
        dossier_id="Deribit_BTC_WIRE",
        hand_id="hand_wire_001",
        expiry_ms=expiry_ms,
        source=src_doc,
        plugin=default_v1.DefaultCognitivePlugin(),
        llm_config={"endpoint": "http://127.0.0.1:9/v1", "api_key": "k", "model": "gpt-test"},
        clock=lambda: now_ms + 1_000,
        slot_ms=slot_ms,
    )
    assert res["status"] == "DELIVERY_UNKNOWN"
    assert res["delivery_state"] == "DELIVERY_UNKNOWN"
    hand_dir = dos / "dossiers" / "Deribit_BTC_WIRE" / "hands" / "hand_wire_001"
    assert not (hand_dir / "decision.json").exists()


def test_mixed_archive_workbench_skew_recovers_with_full_workbench_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_sec = int(time.time())
    now_ms = ((now_sec // 60) - 1) * 60 * 1000 + 15_000
    slot_ms = now_ms - 120_000
    expiry_ms = slot_ms + 57_600_000
    plan_doc = json.loads(OFFICIAL_PLAN_PATH.read_text(encoding="utf-8"))

    # Archive put is 90s older than Workbench call (>60s skew), while Workbench ALSO has a fresh put
    arch_put = _make_rich_p0_case(
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        asof_offset_ms=-95_000,
    )
    wb_put = _make_rich_p0_case(
        side="put",
        short_inst="BTC-TEST-58000-P",
        long_inst="BTC-TEST-56000-P",
        short_strike=58_000,
        long_strike=56_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        asof_offset_ms=-4_000,
    )
    wb_put["case_id"] = "cf_wb_fresh_put"
    wb_put["build"]["content_sha256"] = evidence_qual.canonical_case_content_sha256(wb_put)
    wb_call = _make_rich_p0_case(
        side="call",
        short_inst="BTC-TEST-66000-C",
        long_inst="BTC-TEST-68000-C",
        short_strike=66_000,
        long_strike=68_000,
        expiry_ms=expiry_ms,
        now_ms=now_ms,
        asof_offset_ms=-3_000,
    )
    arch = tmp_path / "arch"
    _write_archive_case(arch, slot_ms, "put", arch_put)
    read_ms = int(wb_call["build"]["built_at_ms"])
    points = _make_minute_points(read_ms, hours=30, base_price=62_000.0)
    fake_pub = _FakeDeribitPublicClient(instruments=_make_instruments(expiry_ms), index_points=points)
    monkeypatch.setattr(deal_runner, "_get_deribit_public_client", lambda: fake_pub)

    view = {
        "updated_at_ms": now_ms,
        "discovery_status": {"capture_state": "COMPLETE"},
        "candidates": [
            {
                "side": "put",
                "status": "candidate",
                "formal_evidence_eligible": True,
                "snapshot": {
                    "snapshot_id": wb_put["case_id"],
                    "contract": {"expiry_ms": expiry_ms},
                    "market": {"quote": {"credit_btc": 0.0055, "valuation_ts_ms": wb_put["asof_ms"]}},
                },
            },
            {
                "side": "call",
                "status": "candidate",
                "formal_evidence_eligible": True,
                "snapshot": {
                    "snapshot_id": wb_call["case_id"],
                    "contract": {"expiry_ms": expiry_ms},
                    "market": {"quote": {"credit_btc": 0.0055, "valuation_ts_ms": wb_call["asof_ms"]}},
                },
            },
        ],
    }
    diag: dict[str, Any] = {}
    with _readonly_workbench_server(view, {wb_put["case_id"]: wb_put, wb_call["case_id"]: wb_call}) as wb_url:
        out = deal_runner._collect_scheduled_market_cases(
            slot_ms=slot_ms,
            expiry_ms=expiry_ms,
            now_ms=now_ms,
            archive_root=arch,
            workbench_url=wb_url,
            plan_doc=plan_doc,
            diagnostics=diag,
        )
    assert out is not None, diag
    assert [c["case_id"] for c in out["cases"]] == [wb_put["case_id"], wb_call["case_id"]]

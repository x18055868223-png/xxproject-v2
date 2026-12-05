"""Production-entry regressions reduced from the December 5 independent audits."""

import gzip
import json
from types import SimpleNamespace

import pytest

from tests import test_p5_exec_unified_joint as joint
from tests.test_v21_instruction_joint import _llm_config, _responses_server, _script, run_board
from tools import astra_player_dossier_v1 as dossier
from tools import astra_player_tracking_v13 as tracking


@pytest.fixture(autouse=True)
def _allow_legacy_v21_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools import astra_workbench_v20 as wb_mod

    monkeypatch.setattr(tracking, "_LEGACY_V21_EXECUTION_ALLOWED", True)
    monkeypatch.setattr(wb_mod, "_LEGACY_V21_EXECUTION_ALLOWED", True)


def _assert_sim_fill(d, hand, spot, now, tmp_path):
    link = dossier.read(hand / "tracking/link.json")
    condition = dossier.read(hand.parent.parent / "episodes" / link["origin"]["dossier_episode_id"] / "condition.json")
    c = condition["contract"]
    venue = joint._new_venue_from_p5_contract(c, now_ms=now, spot_usd=spot)
    store, _, coordinator = joint._new_armed_coord(
        tmp_path / "execution", venue, d.root, qty_btc="0.1", slice_btc="0.1",
    )
    try:
        joint.exec_p2._drive(coordinator, venue, c["short_instrument"], c["long_instrument"], n=4, dt_ms=50)
        assert store.get_active_episode().phase.value == "TP_MANAGED", coordinator._last_reject_reason
        assert joint._venue_pos_map(venue) == {c["short_instrument"]: joint.D("-0.1"), c["long_instrument"]: joint.D("0.1")}
    finally:
        store.close()


@pytest.mark.parametrize("resume", ["deal", "sync", "after_expiry"])
def test_formal_continuation_keeps_original_market_window(run_board, monkeypatch, tmp_path, resume):
    wb, archive, d, plan, now, expiry, spot, _ = run_board
    start = now[0]
    decided = start + 110_000
    market_ready = decided + (181_000 if resume == "after_expiry" else 100_000)
    real_time = tracking.time
    monkeypatch.setattr(tracking, "time", SimpleNamespace(
        monotonic=lambda: (now[0] - start) / 1000, time=real_time.time,
        sleep=lambda sec: now.__setitem__(0, now[0] + round(sec * 1000)),
    ))
    def response(body):
        now[0] = decided
        # Review-display failures and cache reads are outside the quote handoff.
        monkeypatch.setattr(wb, "_apply_current_review_availability", lambda *_: pytest.fail("display on lock path"))
        return _script(body)

    attempts = []
    with joint.serving(wb) as url, _responses_server(response) as (endpoint, posted):
        official = joint.post(url, wb)
        def service(action, body, **kwargs):
            if action == "refresh_quote":
                attempts.append(now[0])
                if now[0] < market_ready:
                    return {"state": "QUOTE_UNAVAILABLE", "error": "tracking_quote_stale_or_unsynced"}
            if action == "lock" and now[0] < market_ready:
                raise tracking.Blocked("tracking_quote_stale_or_unsynced")
            return official(action, body, **kwargs)
        cfg = _llm_config(endpoint)
        if resume == "sync":
            cfg["service_deadline_mono"] = 125
        result, = tracking.auto_deal(d, plan, archive, service, llm_config=cfg)
        hand = d.path(expiry) / "hands" / result["hand_id"]
        decision = dossier.read(hand / "decision.json")
        assert decision["decided_at_ms"] == decided
        if resume == "sync":
            assert not (hand / "tracking/link.json").exists()
            now[0] = decided + 70_000  # The real sync timer phase in the audit.
            d = dossier.Dossiers(d.root, clock=lambda: now[0], require_reply_provenance=True)
            tracking.sync_open(d, service, check_due=False, archive_root=archive)
        assert len(posted) == 1
        assert max(attempts) < decided + 180_000
        if resume == "after_expiry":
            assert not (hand / "tracking/link.json").exists()
            now[0] = market_ready
            tracking.sync_open(d, service, check_due=False, archive_root=archive)
            assert len(posted) == 1
    if resume == "after_expiry":
        assert (hand / "tracking/link.json").is_file()  # late shadow evidence, no live admission
        c = tracking.accepted(hand)["contract"]
        venue = joint._new_venue_from_p5_contract(c, now_ms=now[0], spot_usd=spot)
        store, _, coordinator = joint._new_armed_coord(
            tmp_path / "expired-execution", venue, d.root, qty_btc="0.1", slice_btc="0.1",
        )
        try:
            joint.exec_p2._drive(coordinator, venue, c["short_instrument"], c["long_instrument"], n=4, dt_ms=50)
            assert coordinator._last_reject_reason == "DECISION_TIMESTAMP_OUT_OF_WINDOW"
            assert store.get_latest_episode() is None and not venue.get_order_history()["orders"]
        finally:
            store.close()
        return
    assert market_ready <= now[0] < decided + 180_000
    assert dossier.read(hand / "decision.json") == decision
    _assert_sim_fill(d, hand, spot, now[0], tmp_path)


def test_current_qualified_pair_and_formal_lock_survive_research_contention(run_board, monkeypatch, tmp_path):
    wb, archive, d, plan, now, expiry, spot, _ = run_board
    slot = expiry - plan["expiry_offset_ms"]
    request = {"target_expiry_ms": expiry, "slot_ms": slot, "candidate_round": "r16",
               "allow_refresh": True, "input_profile": "p0_strict@1"}
    with joint.serving(wb) as url, _responses_server(_script) as (endpoint, posted):
        official = joint.post(url, wb)
        first = official("prepare_deal", request)
        assert first["ready_for_deal"]
        now[0] += 60_000
        wb.refresh(now_ms=now[0], record_daily=False)
        second = official("prepare_deal", request)
        assert second["ready_for_deal"]
        current = second["cases"]
        assert first["cases"]["put"]["case_id"] != current["put"]["case_id"]
        folder = archive / "cases" / dossier.utc(slot).date().isoformat()
        folder.mkdir(parents=True, exist_ok=True)
        hour = dossier.utc(slot).strftime("%H")
        for side, case in [("put", first["cases"]["put"]), ("put", current["put"]), ("call", current["call"])]:
            with gzip.open(folder / f"{hour}_{side}_{case['case_id']}.json.gz", "wt", encoding="utf-8") as f:
                json.dump(case, f, ensure_ascii=False)
        monkeypatch.setattr(dossier.archive, "backfill_slot_cases",
                            lambda *_a, **_kw: pytest.fail("research archive on current source path"))
        observer = wb.locked_candidates
        observer.max_active = observer.max_episodes = observer.max_samples = 1
        point = next(iter(wb._lockable_points.values()))
        old = observer.lock(point, request_key="manual-observation", now_ms=now[0])
        observer.max_bytes = observer._total_bytes() + observer._control_reserve_bytes + 100
        result, = tracking.auto_deal(d, plan, archive, official, llm_config=_llm_config(endpoint))
        assert result["status"] == "VALID" and len(posted) == 1, result
        hand = d.path(expiry) / "hands" / result["hand_id"]
        source = dossier.read(hand / "evidence/source.json")
        assert {c["case_id"] for c in source["cases"]} == {c["case_id"] for c in current.values()}
        assert observer.detail(old["episode"]["episode_id"])["episode"]["status"] == "active"
        assert dossier.read(hand / "tracking/t0/point.json")["packet"]["raw_payload"]["market"]["short_book"]
    _assert_sim_fill(d, hand, spot, now[0], tmp_path)


def test_quote_cache_cannot_replace_native_lock_evidence(run_board, monkeypatch):
    wb, archive, d, plan, now, expiry, _, _ = run_board
    start = now[0]
    real_time = tracking.time
    monkeypatch.setattr(tracking, "time", SimpleNamespace(
        monotonic=lambda: (now[0] - start) / 1000, time=real_time.time,
        sleep=lambda sec: now.__setitem__(0, now[0] + round(sec * 1000)),
    ))
    capture = wb._capture_candidate
    def without_raw(*args, **kwargs):
        item = capture(*args, **kwargs)
        if kwargs.get("financial_quote"):
            kwargs["sink"].clear()
        return item
    def response(body):
        now[0] += 110_000
        monkeypatch.setattr(wb, "_capture_candidate", without_raw)
        return _script(body)

    with joint.serving(wb) as url, _responses_server(response) as (endpoint, posted):
        service = joint.post(url, wb)
        cfg = dict(_llm_config(endpoint), service_deadline_mono=120)
        result, = tracking.auto_deal(d, plan, archive, service, llm_config=cfg)
        assert result["status"] == "VALID"
        hand = d.path(expiry) / "hands" / result["hand_id"]
        assert not (hand / "tracking/link.json").exists()
        pending = dossier.read(hand / "tracking/pending_lock.json")
        assert pending["last_failure_reason"] == "tracking_quote_evidence_missing"
        monkeypatch.setattr(wb, "_capture_candidate", capture)
        tracking.sync_open(d, service, archive_root=archive)
        assert len(posted) == 1
        assert dossier.read(hand / "tracking/t0/point.json")["packet"]["raw_payload"]["metadata_received_ts_ms"]

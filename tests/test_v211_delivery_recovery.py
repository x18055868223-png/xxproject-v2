"""Initial delivery recovery through scheduled dispatch, real SSE and workbench HTTP."""
import pytest

from tools import astra_player_dossier_v1 as dossier
from tools import astra_player_tracking_v13 as tracking
from tests import test_p5_exec_unified_joint as joint
from tests.test_v21_instruction_joint import (
    run_board, _responses_server, _response_event, _done, _script, _llm_config, _offered,
)
from tests.test_v21_local_reduction import _call, _accept, RATIONALE


@pytest.fixture(autouse=True)
def _allow_legacy_v21_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools import astra_workbench_v20 as wb_mod

    monkeypatch.setattr(tracking, "_LEGACY_V21_EXECUTION_ALLOWED", True)
    monkeypatch.setattr(wb_mod, "_LEGACY_V21_EXECUTION_ALLOWED", True)


@pytest.mark.parametrize(("receipt_offset", "recovery_offset", "timely"), [
    (-20_000, 1_000, True),
    (0, 1_000, False),
    (-20_000, 181_000, True),
])
def test_restart_uses_archived_receipt_clock(run_board, tmp_path, monkeypatch, receipt_offset, recovery_offset, timely):
    wb, archive, d, plan, now, expiry, spot, _ = run_board
    for name in ("ASTRA_WORKBENCH_LLM_API_KEY", "LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    with joint.serving(wb) as url:
        service = joint.post(url, wb)
        waiting, = tracking.auto_deal(d, plan, archive, service, llm_config={"fallback_enabled": False})
        assert waiting["status"] == "LLM_NOT_CONFIGURED"
        hand = d.path(expiry) / "hands" / waiting["hand_id"]
        cutoff = d.reply_deadline(dossier.read(hand / "expected.json"), d.verify_evidence(hand))
        now[0] = cutoff - 300_000

        def provider(body):
            now[0] = cutoff + receipt_offset
            return _script(body)

        original_publish = dossier.publish
        original_remember = tracking._remember_reply

        def crash_after_receipt(folder, files):
            if folder.parent.name == "responses":
                raise OSError("test process exit after receipt")
            return original_publish(folder, files)

        def delay_receipt_archive(folder, store, reply, **kwargs):
            now[0] = cutoff + 500
            return original_remember(folder, store, reply, **kwargs)

        with _responses_server(provider) as (endpoint, posted):
            with monkeypatch.context() as crash:
                crash.setattr(dossier, "publish", crash_after_receipt)
                crash.setattr(tracking, "_remember_reply", delay_receipt_archive)
                stopped, = tracking.auto_deal(d, plan, archive, service, llm_config=_llm_config(endpoint))
            assert stopped["status"] == "DEAL_BLOCKED"
            now[0] = cutoff + recovery_offset
            fresh = dossier.Dossiers(d.root, clock=lambda: now[0], require_reply_provenance=True)
            recovered, = tracking.recover_initial(fresh, service)
            record, = [dossier.read(path) for path in dossier.attempts(hand)]
            assert record["decided_at_ms"] == cutoff + receipt_offset
            assert record["recorded_at_ms"] >= cutoff + recovery_offset
            assert len(posted) == 1
            if not timely:
                assert record["status"] == "LATE"
                assert recovered["status"] == "REPLY_WINDOW_CLOSED"
                assert not (hand / "decision.json").exists()
                return
            assert record["status"] == "VALID"
            contract = tracking.accepted(hand)["contract"]
            venue = joint._new_venue_from_p5_contract(contract, now_ms=now[0], spot_usd=spot)
            store, _, coordinator = joint._new_armed_coord(tmp_path / "exec", venue, fresh.root, qty_btc="0.1", slice_btc="0.1")
            try:
                short, long = contract["short_instrument"], contract["long_instrument"]
                joint.exec_p2._drive(coordinator, venue, short, long, n=4, dt_ms=50)
                if recovery_offset > 180_000:
                    assert store.get_latest_episode() is None
                    assert not joint._venue_pos_map(venue)
                else:
                    assert (hand / "tracking/link.json").is_file(), recovered
                    active = store.get_latest_episode()
                    assert active is not None and active.phase == joint.contracts.LifecyclePhase.TP_MANAGED
                    assert joint._venue_pos_map(venue) == {short: joint.D("-0.1"), long: joint.D("0.1")}
            finally:
                store.close()


@pytest.mark.parametrize("case", ["incomplete_after_reject", "incomplete_after_conflict", "eof_after_reject"])
def test_completed_financial_evidence_fences_new_dispatch(run_board, case):
    wb, archive, d, plan, now, expiry, _, _ = run_board

    def provider(body):
        completed = [_call({"verdict": {"action": "Reject", "rationale": RATIONALE}})]
        if case == "incomplete_after_conflict":
            completed.append(_call({"verdict": _accept(_offered(body, "put"))}, 2))
        history = [_response_event("response.created", body),
                   *[_done(item, index) for index, item in enumerate(completed)]]
        if case != "eof_after_reject":
            unfinished = _call('{"verdict":', len(completed) + 1, status="in_progress")
            history.append(_response_event("response.incomplete", body, [*completed, unfinished]))
        return history

    with joint.serving(wb) as url, _responses_server(provider) as (endpoint, posted):
        cfg = _llm_config(endpoint)
        service = joint.post(url, wb)
        first, = tracking.auto_deal(d, plan, archive, service, llm_config=cfg)
        hand = d.path(expiry) / "hands" / first["hand_id"]
        call, = (hand / "api_calls").iterdir()
        record, = [dossier.read(path) for path in dossier.attempts(hand)]
        assert dossier.read(call / "partial_reply.json")["completed_financial_item"] is True
        if case == "incomplete_after_conflict":
            assert record["error_code"] == "CONFLICTING_FINANCIAL_INSTRUCTIONS"
        now[0] += 300_000
        tracking.auto_deal(d, plan, archive, service, llm_config=cfg)
        restarted = dossier.Dossiers(d.root, clock=lambda: now[0], require_reply_provenance=True)
        tracking.recover_initial(restarted, service, llm_config=cfg, allow_post_window_retry=True)
        assert len(posted) == 1
        assert not (hand / "decision.json").exists()
        assert not (hand / "tracking" / "link.json").exists()


@pytest.mark.parametrize("reply_time_remaining", [25_000, 0])
def test_sync_reissues_empty_delivery_with_original_cognitive_request(run_board, reply_time_remaining):
    wb, archive, d, plan, now, expiry, _, set_prompt = run_board
    requests = []

    def provider(body):
        requests.append(body)
        if len(requests) == 1:
            return 429, {"Retry-After": "30"}, []
        return _script(body, case="reject")

    with joint.serving(wb) as url, _responses_server(provider) as (endpoint, posted):
        cfg = _llm_config(endpoint)
        service = joint.post(url, wb)
        first, = tracking.auto_deal(d, plan, archive, service, llm_config=cfg)
        assert first["status"] == "REQUEST_FAILED"
        set_prompt("new-active-prompt@2", "不同的认知设置。")
        hand = d.path(expiry) / "hands" / first["hand_id"]
        cutoff = d.reply_deadline(dossier.read(hand / "expected.json"), d.verify_evidence(hand))
        now[0] = cutoff - reply_time_remaining
        restarted = dossier.Dossiers(d.root, clock=lambda: now[0], require_reply_provenance=True)
        recovered = tracking.recover_initial(restarted, service,
                                             llm_config=dict(cfg, model="other-model", reasoning_effort="low"),
                                             allow_post_window_retry=True)
        if reply_time_remaining == 0:
            assert recovered == [] and len(posted) == 1
            assert not (hand / "decision.json").exists()
            return
        retry, = recovered
        assert retry["status"] == "VALID" and retry["decision"] == "Reject", retry
        original, reissued = requests
        assert dict(reissued, user=original["user"]) == original
        assert original["user"] != reissued["user"]
        tracking.recover_initial(restarted, service, llm_config=cfg, allow_post_window_retry=True)
        assert len(posted) == 2
        assert not (hand / "tracking/link.json").exists()

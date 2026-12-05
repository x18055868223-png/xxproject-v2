"""V2.1.1 P5 directives through scheduled review and the simulated live coordinator."""
import json

import pytest

from tests import test_p5_exec_unified_joint as joint
from tools import astra_player_dossier_v1 as dossier
from tools import astra_player_review_v1 as review
from tools import astra_player_tracking_v13 as tracking


@pytest.fixture(autouse=True)
def _allow_legacy_v21_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools import astra_workbench_v20 as wb_mod

    monkeypatch.setattr(tracking, "_LEGACY_V21_EXECUTION_ALLOWED", True)
    monkeypatch.setattr(wb_mod, "_LEGACY_V21_EXECUTION_ALLOWED", True)


def hold_block(verdict, *, reference="E1", counter_ref="K2", remark="条件复核"):
    decision = dict(verdict=verdict, affected_conditions=["C1"], public_reply=remark,
                    key_facts={"new_refs": [reference], "counter_refs": [counter_ref]})
    return f"<HOLD_REVIEW_JSON>{json.dumps(decision, ensure_ascii=False)}</HOLD_REVIEW_JSON>"


@pytest.mark.parametrize(
    "case", ["equivalent", "recovered", "hold", "conflict", "reversed", "reference_conflict", "unqualified", "malformed"],
)
def test_p5_instruction_to_simulated_position_management(tmp_path, monkeypatch, case):
    monkeypatch.setenv("ASTRA_PLAYER_EXECUTION_MODE", "LIVE")
    monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(tmp_path / "shadow-usage.json"))
    slot, _, spot, _, _ = joint.p5_e2e._nov26_27nov26_chain()
    text = joint.p5_e2e._strict_p5_reply_text(
        "## Accept / Put", short_strike=60_000, long_strike=58_000, require_outside_at_t0=True,
    )
    wb, d, archive, root, hand, episode, contract, clock, sync_market, _ = joint._make_real_p5_accept(
        tmp_path / "deal", monkeypatch, slot_0=slot, accept_put=text, tag="v211-p5",
    )
    venue = joint._new_venue_from_p5_contract(contract, now_ms=clock[0] + 2_000, spot_usd=spot)
    st, _, coord = joint._new_live_armed_coord(tmp_path / "exec", venue, root, qty_btc="0.1", slice_btc="0.1")
    short, long = contract["short_instrument"], contract["long_instrument"]
    try:
        joint.exec_p2._drive(coord, venue, short, long, n=4, dt_ms=50)
        opening = st.get_latest_episode()
        assert opening is not None and opening.phase == joint.contracts.LifecyclePhase.TP_MANAGED
        original_positions = {short: joint.D("-0.1"), long: joint.D("0.1")}
        assert joint._venue_pos_map(venue) == original_positions

        # An exact short-strike touch qualifies P5 but does not trigger strict M1 entry.
        touch = (venue.server_time_ms // joint.M + 1) * joint.M
        clock[0] = touch + 5_000
        index_path = {"index_name": "btc_usd", "expiry_ms": contract["expiry_ms"],
                      "points": [[touch, contract["short_strike_usd"]]]}
        monkeypatch.setattr(tracking, "_merge_index_points", lambda *_: index_path)
        sync_market()
        wb.refresh(now_ms=clock[0], record_daily=False)
        venue.set_server_time(clock[0])
        joint.exec_p2._refresh_books(venue, short, long)
        coord.run_tick(now_ms=clock[0])

        hold, revoke = hold_block("HOLD"), hold_block("REVOKE")
        equivalents = [revoke, hold_block("REVOKE", reference=" E1 ", counter_ref=" K2 ", remark="补充不同的复核论证")]
        unqualified = hold_block("REVOKE", reference="E_UNKNOWN")
        conflicts = {"conflict", "reversed", "reference_conflict"}
        blocks = {
            "equivalent": equivalents, "recovered": equivalents,
            "hold": ['<HOLD_REVIEW_JSON>{"verdict":"HOLD"}</HOLD_REVIEW_JSON>'],
            "conflict": [hold, revoke], "reversed": [revoke, hold],
            "reference_conflict": [unqualified, revoke], "unqualified": [unqualified],
            "malformed": [hold_block("REVOKE", reference=" ")],
        }[case]
        raw = "## HOLD\n一项继续持有的理由。\n## REVOKE\n讨论退出。\n" + "\n".join(blocks)
        with joint.serving(wb) as url, joint.p5_e2e._sse_mock_server(
            lambda *_: {"status": 200, "text": raw, "finish_reason": "stop"},
        ) as (endpoint, calls):
            service = joint.post(url, wb)
            config = {"api_key": "fixture", "model": "deepseek-v4-pro", "endpoint": endpoint}
            opts = dict(check_due=False, archive_root=archive, run_review=True, llm_config=config,
                        exec_status_path=tmp_path / "exec" / "public_status.json",
                        live_budget_path=tmp_path / "live-usage.json")
            if case == "recovered":
                publish = dossier.publish

                def fail_before_review_seal(path, files):
                    if path.parent == episode / "reviews" and "decision.json" in files:
                        raise OSError("fixture interruption before review seal")
                    return publish(path, files)

                with monkeypatch.context() as failure:
                    failure.setattr(dossier, "publish", fail_before_review_seal)
                    interrupted = tracking.sync_open(d, service, **opts)
                interrupted_review = next(row["hold_review"] for row in interrupted if "hold_review" in row)
                assert interrupted_review["action"] == "RECOVERY_PENDING"
                assert not list((episode / "reviews").glob("*/decision.json"))
                assert len(calls) == 1
                d = dossier.Dossiers(root, clock=lambda: clock[0], require_reply_provenance=True)
            rows = tracking.sync_open(d, service, **opts)
            result = next(row["hold_review"] for row in rows if "hold_review" in row)
            assert len(calls) == 1
            decision_files = list((episode / "reviews").glob("*/decision.json"))
            if case in conflicts | {"malformed"}:
                assert result["action"] == "FAILED"
                reason = "new_refs must be a list of non-empty references" if case == "malformed" else "conflicting hold instructions"
                assert reason in result["error"]
                assert not decision_files
                assert not dossier.read(episode / "trigger_state.json")["pending"]
            else:
                decision_file, = decision_files
                assert decision_file.with_name("response.raw").read_bytes() == raw.encode()
                snapshot = dossier.read(decision_file.with_name("review_snapshot.json"))
                assert snapshot["touch_status"] == "CONFIRMED_TOUCHED"
                assert snapshot["mechanical_condition_state"] != "TRIGGERED"
                if case == "hold":
                    assert result["verdict"] == "HOLD"
                    assert not result.get("live_revoke_emitted")
                elif case == "unqualified":
                    assert not result["revoke_authorization"]["authorized"]
                    assert not result.get("live_revoke_emitted")
                else:
                    persisted = dossier.read(decision_file)
                    assert persisted["revoke_authorization"]["authorized"] is True
                    assert persisted["revoke_authorization"]["scope"] == "POST_ES_POSITION"
                    assert any(dossier.read(path)["kind"] == "AI_REVOKE" for path in (episode / "events").glob("*.json"))
            if case not in {"equivalent", "recovered"}:
                joint.exec_p2._drive(coord, venue, short, long, n=4, dt_ms=50)
                assert not st.get_episode(opening.episode_id).exit_latched
                assert joint._venue_pos_map(venue) == original_positions
                assert not [order for order in st.get_commands(opening.episode_id) if order.purpose in {"RX", "LX"}]
                if case in conflicts:
                    # After processing the same rejected delivery, a restart must not ask
                    # the model for a different answer to the same post-ES touch.
                    clock[0] += review.RETRY_BACKOFF_MS + joint.M
                    joint.exec_p2._refresh_books(venue, short, long)
                    venue.set_server_time(clock[0])
                    coord.run_tick(now_ms=clock[0])
                    reopened = dossier.Dossiers(root, clock=lambda: clock[0], require_reply_provenance=True)
                    tracking.sync_open(reopened, service, **opts)
                    assert len(calls) == 1
                return
        joint.exec_p2._drive(coord, venue, short, long, n=10, dt_ms=1_500)
        closed = st.get_episode(opening.episode_id)
        assert closed.phase == joint.contracts.LifecyclePhase.CASHFLOW_SETTLED
        assert closed.exit_latch_reason == "AI_REVOKE"
        assert not joint._venue_pos_map(venue)
        assert [order.purpose for order in st.get_commands(opening.episode_id)].count("RX") == 1
        assert [order.purpose for order in st.get_commands(opening.episode_id)].count("LX") == 1
    finally:
        st.close()

"""Unified P5 + Execution End-to-End Joint Verification Suite.

Drives authentic P5 runtime entrypoints (`tracking.prewarm`, `tracking.auto_deal`,
`tracking.recover_initial(..., allow_post_window_retry=True)`, `tracking.sync_open(..., run_review=True)`,
`tracking.main(['sync-open', ...])`, `d.event`, `d.settle_due`) directly into `ExecutionCoordinator`
(`scan_p5_dossier_root`, `read_hand_p5_state`, `check_new_exposure_permission`, `run_tick`,
`ExecutionStore`, `SimExchangeAdapter`, `IndependentSettlementOracle`).

Also verifies all three formal merge landings from `P5接手包.md`:
  1. Single `sync_open()` CLI/direct parity with `--exec-status-path` & `--live-budget-path`;
  2. Bad-dossier sorting fault isolation in `_open_hand_sync_priority_key` (`DEGRADED`, exit code 2,
     while healthy open hands still complete hold review and emit `AI_REVOKE`);
  3. Zero-short-liability residual hold (`SHORT_LIABILITY_CLEARED` / `INVENTORY_CLEARED` /
     `short_pos=0, prot_pos>0` / `stale` / `SHADOW_ONLY`) never consumes live hold-review quota,
     while active `TP_MANAGED` (`short_pos>0`) routes cleanly to the isolated 60/day live ledger.
"""
from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(ROOT / "tests"), str(ROOT / "tools"), str(ROOT / "deploy" / "xxproject_server")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tools import astra_exec_contracts_v1 as contracts  # noqa: E402
from tools import astra_exec_policy_v1 as policy  # noqa: E402
from tools import astra_exec_store_v1 as store  # noqa: E402
from tools import astra_execution_coordinator_v1 as coord_mod  # noqa: E402
from tools import astra_player_dossier_v1 as dossier  # noqa: E402
from tools import astra_player_review_v1 as review  # noqa: E402
from tools import astra_player_tracking_v13 as tracking  # noqa: E402
from tools import signal_llm_review  # noqa: E402
from tests import exec_sim_oracle as sim  # noqa: E402
from tests import test_astra_exec_p2_integration as exec_p2  # noqa: E402
from tests import test_player_e2e_robustness_matrix as p5_e2e  # noqa: E402
from test_astra_player_tracking_v13 import M, post, serving  # noqa: E402

D = contracts.D
ZERO = contracts.ZERO

REVOKE_REPLY_TEXT = (
    "## REVOKE\n\n卖出短腿60,000已被跌破且确认触发M1，立即撤销。\n"
    '<HOLD_REVIEW_JSON>{"verdict":"REVOKE","affected_conditions":["M1"],'
    '"public_reply":"确认触发M1撤销","key_facts":["跌破60000"]}</HOLD_REVIEW_JSON>'
)

HOLD_REPLY_TEXT = (
    "## HOLD\n\n缓冲仍在可承受范围，维持观察。\n"
    '<HOLD_REVIEW_JSON>{"verdict":"HOLD","affected_conditions":[],'
    '"public_reply":"维持观察","key_facts":["余量尚存"]}</HOLD_REVIEW_JSON>'
)

HOLD_UNKNOWN_REPLY_TEXT = (
    "## UNKNOWN\n\n短时采样噪声，维持观察但结论暂不确定。\n"
    '<HOLD_REVIEW_JSON>{"verdict":"UNKNOWN","affected_conditions":[],'
    '"public_reply":"暂维持观察","key_facts":["采样不足"]}</HOLD_REVIEW_JSON>'
)


def _venue_pos_map(venue: sim.SimulatedDeribitVenue) -> dict[str, Decimal]:
    return {p.instrument_name: D(p.size) for p in venue.get_positions() if D(p.size) != ZERO}


def _reject_reason_from_tick(out: dict[str, Any], coord: coord_mod.ExecutionCoordinator) -> str | None:
    p5b = out.get("p5_bridge")
    if isinstance(p5b, dict) and p5b.get("last_reject_reason"):
        return str(p5b["last_reject_reason"])
    return coord._last_reject_reason


def _new_venue_from_p5_contract(cond_contract: dict[str, Any], *, now_ms: int, spot_usd: float) -> sim.SimulatedDeribitVenue:
    short_inst = str(cond_contract["short_instrument"])
    long_inst = str(cond_contract["long_instrument"])
    venue = exec_p2._setup_venue(
        t0=now_ms,
        expiry_ms=int(cond_contract["expiry_ms"]),
        short_inst=short_inst,
        long_inst=long_inst,
        short_strike=int(cond_contract["short_strike_usd"]),
        long_strike=int(cond_contract["long_strike_usd"]),
        option_type=str(cond_contract["side"]).lower(),
    )
    venue.set_spot_usd(str(spot_usd))
    return venue


def _new_armed_coord(
    base_dir: Path,
    venue: sim.SimulatedDeribitVenue,
    dossier_root: Path,
    *,
    armed: bool = True,
    qty_btc: str = "0.2",
    slice_btc: str = "0.2",
    budget_btc: str = "0.50",
) -> tuple[store.ExecutionStore, exec_p2.SimExchangeAdapter, coord_mod.ExecutionCoordinator]:
    base_dir.mkdir(parents=True, exist_ok=True)
    st = store.ExecutionStore(base_dir / "exec.sqlite3")
    adp = exec_p2.SimExchangeAdapter(venue)
    coord = coord_mod.ExecutionCoordinator(
        mode="TESTNET",
        env_tag="tn",
        subaccount_id="sub-tn-1",
        store=st,
        adapter=adp,
        status_path=base_dir / "public_status.json",
        dossier_root=dossier_root,
        config=contracts.ExecConfig(initial_qty_btc=D(qty_btc), max_entry_slice_btc=D(slice_btc), tp_enabled=True),
    )
    coord.startup_init(now_ms=venue.server_time_ms)
    if armed:
        coord.handle_capital_policy(
            {"entry_armed": True, "budget_cap_btc": budget_btc, "max_qty_btc": qty_btc, "operator": "joint_e2e"},
            now_ms=venue.server_time_ms,
            run_tick_after=False,
        )
    return st, adp, coord


def _make_real_p5_accept(
    base_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    slot_0: int,
    accept_put: str,
    tag: str,
) -> tuple[Any, dossier.Dossiers, Path, Path, Path, Path, dict[str, Any], list[int], Any, str]:
    clk = [slot_0 + 2 * M]
    wb, arch, dos, plan, _sm, exp_ms, _wc, sync_fn = p5_e2e._setup_nov26_workbench_and_archive(
        base_dir, monkeypatch, clock=clk
    )
    with serving(wb) as wb_url, p5_e2e._sse_mock_server(
        lambda _i, _b: {"status": 200, "text": accept_put, "finish_reason": "stop"}
    ) as (llm_ep, _calls):
        svc = post(wb_url, wb)
        d_obj = dossier.Dossiers(dos, clock=lambda: clk[0], require_reply_provenance=True)
        res, = tracking.auto_deal(
            d_obj,
            plan,
            arch,
            svc,
            llm_config={
                "api_key": f"k-{tag}",
                "model": "deepseek-reasoner",
                "endpoint": llm_ep,
                "prompt_version": review.P5_CANDIDATE_INITIAL_SYSTEM_PROMPT_VERSION,
                "input_profile": "p0_strict@1",
            },
        )
        assert res["status"] == "VALID" and res["decision"] == "Accept"
    hand_id = str(res["hand_id"])
    ep_id = str(res["link"]["origin"]["dossier_episode_id"])
    dos_dir = d_obj.path(exp_ms)
    hand_dir = dos_dir / "hands" / hand_id
    ep_dir = dos_dir / "episodes" / ep_id
    cond = json.loads((ep_dir / "condition.json").read_text(encoding="utf-8"))["contract"]
    return wb, d_obj, arch, dos, hand_dir, ep_dir, cond, clk, sync_fn, hand_id


def _emit_native_m1(d, ep_dir, at_ms):
    frozen = dossier.read(ep_dir / "condition.json")
    tick = frozen["check_clock"]["first_at_ms"]
    assert tick <= at_ms
    contract = frozen["contract"]
    price = contract["short_strike_usd"] + (-1 if contract["side"] == "put" else 1)
    path = {"expiry_ms": contract["expiry_ms"], "index_name": "btc_usd",
            "points": [[t, price] for t in range((frozen["entry_at_ms"] // 60_000 + 1) * 60_000, tick + 1, 60_000)]}
    ev = d.check(ep_dir, path, tick, available=at_ms)
    assert ev["kind"] == "CONDITION_TRIGGERED"
    return ev


def _seed_m1_trigger(wb: Any, d: dossier.Dossiers, ep_dir: Path, clock: list[int], sync_aux: Any) -> None:
    sync_aux()
    wb.refresh(now_ms=clock[0], record_daily=False)
    _emit_native_m1(d, ep_dir, clock[0])
    if (ep_dir / "trigger_state.json").is_file():
        ts_doc = dossier.read(ep_dir / "trigger_state.json")
        ts_doc["dispatched_signatures"] = {}
        ts_doc["cooldown_until_ms"] = None
        dossier.write(ep_dir / "trigger_state.json", dossier.encode(ts_doc), replace=True)


def _emit_real_p5_sync_open_review(
    wb: Any,
    d: dossier.Dossiers,
    ep_dir: Path,
    arch_root: Path,
    clock: list[int],
    sync_aux: Any,
    *,
    reply_text: str = REVOKE_REPLY_TEXT,
    exec_status_path: Path | None = None,
    live_budget_path: Path | None = None,
) -> list[dict[str, Any]]:
    _seed_m1_trigger(wb, d, ep_dir, clock, sync_aux)
    with serving(wb) as wb_url, p5_e2e._sse_mock_server(
        lambda _idx, _body: {"status": 200, "text": reply_text, "finish_reason": "stop"}
    ) as (llm_ep, llm_calls):
        svc = post(wb_url, wb)
        rows = tracking.sync_open(
            d,
            svc,
            check_due=False,
            archive_root=arch_root,
            run_review=True,
            llm_config={"api_key": "k-joint-hold", "model": "deepseek-v4-pro", "endpoint": llm_ep},
            exec_status_path=exec_status_path,
            live_budget_path=live_budget_path,
        )
        assert len(llm_calls) >= 1
    return rows


def _run_tracking_cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    argv: list[str],
    clock_box: list[int],
) -> tuple[int, Any, str]:
    orig_dossiers = dossier.Dossiers

    class _ClockedDossiers(orig_dossiers):
        def __init__(self, root_p: Path, clock: Any = None, **kwargs: Any) -> None:
            kwargs.setdefault("require_reply_provenance", True)
            super().__init__(root_p, clock=(clock or (lambda: clock_box[0])), **kwargs)

    capsys.readouterr()
    rc = 0
    with monkeypatch.context() as mp:
        mp.setattr(dossier, "Dossiers", _ClockedDossiers)
        try:
            tracking.main(argv)
        except SystemExit as exc:
            rc = int(exc.code) if isinstance(exc.code, int) else 1
    cap = capsys.readouterr()
    parsed = json.loads(cap.out) if cap.out.strip().startswith(("{", "[")) else cap.out
    return rc, parsed, cap.err


# ---------------------------------------------------------------------------
# U1: Normal Lifecycle (`prewarm -> auto_deal -> TP -> LX` & `16:40Z` Deferred Recovery -> Expiry)
# ---------------------------------------------------------------------------


def test_u1_normal_and_deferred_recovery_real_p5_to_exec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "k-u1-env")
    monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(tmp_path / "u1.json"))
    slot_0, _expiry_ms, spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
    accept_put = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000, require_outside_at_t0=True)

    # U1a: prewarm -> auto_deal Accept -> EP -> ES -> TP -> LX -> EARLY_FLAT_SETTLED
    clk_a = [slot_0 - 8 * M]
    wb_a, arch_a, dos_a, plan_a, slot_ms, exp_a, _, sync_a = p5_e2e._setup_nov26_workbench_and_archive(
        tmp_path / "a", monkeypatch, clock=clk_a
    )
    with serving(wb_a) as wb_url_a, p5_e2e._sse_mock_server(
        lambda _i, _b: {"status": 200, "text": accept_put, "finish_reason": "stop"}
    ) as (llm_ep_a, llm_calls_a):
        svc_a = post(wb_url_a, wb_a)
        rep_pre = tracking.prewarm(plan_a, arch_a, svc_a, clock=lambda: clk_a[0], public=dossier.public)
        assert rep_pre["business_readiness"]["ready_for_deal"] is True

        clk_a[0] = slot_ms + 2 * M
        sync_a()
        wb_a.refresh(now_ms=clk_a[0], record_daily=False)
        d_a = dossier.Dossiers(dos_a, clock=lambda: clk_a[0], require_reply_provenance=True)
        res_a, = tracking.auto_deal(
            d_a,
            plan_a,
            arch_a,
            svc_a,
            llm_config={
                "api_key": "k-u1a",
                "model": "deepseek-reasoner",
                "endpoint": llm_ep_a,
                "prompt_version": review.P5_CANDIDATE_INITIAL_SYSTEM_PROMPT_VERSION,
                "input_profile": "p0_strict@1",
            },
        )
        assert res_a["status"] == "VALID" and res_a["decision"] == "Accept" and len(llm_calls_a) == 1

    ep_dir_a = d_a.path(exp_a) / "episodes" / str(res_a["link"]["origin"]["dossier_episode_id"])
    cond_a = json.loads((ep_dir_a / "condition.json").read_text(encoding="utf-8"))["contract"]
    short_inst, long_inst = str(cond_a["short_instrument"]), str(cond_a["long_instrument"])

    venue_a = _new_venue_from_p5_contract(cond_a, now_ms=clk_a[0] + 2_000, spot_usd=spot)
    st_a, _adp_a, coord_a = _new_armed_coord(tmp_path / "ax", venue_a, dos_a, qty_btc="0.2", slice_btc="0.2")
    try:
        exec_p2._drive(coord_a, venue_a, short_inst, long_inst, n=4, dt_ms=50)
        ep_a = st_a.get_latest_episode()
        assert ep_a is not None and ep_a.phase == contracts.LifecyclePhase.TP_MANAGED
        assert _venue_pos_map(venue_a) == {short_inst: D("-0.2"), long_inst: D("0.2")}

        tp_cmd = next(c for c in st_a.get_commands(ep_a.episode_id) if c.purpose == "TP" and c.status == contracts.CommandStatus.OPEN)
        venue_a.fill_resting_order(tp_cmd.label, D("0.2"), price=tp_cmd.limit_price, liquidity="M")
        exec_p2._drive(coord_a, venue_a, short_inst, long_inst, n=6, dt_ms=500)

        ep_a_end = st_a.get_episode(ep_a.episode_id)
        assert ep_a_end is not None and ep_a_end.phase == contracts.LifecyclePhase.CASHFLOW_SETTLED
        assert ep_a_end.terminal_outcome == "EARLY_FLAT_SETTLED"
        oracle_a = sim.IndependentSettlementOracle(initial_balance_btc=D("1.0"), trades=venue_a.export_raw_trades())
        assert D(st_a.rebuild_episode_ledger(ep_a.episode_id)["accounting"]["episode_total_realized_pnl_btc"]) == oracle_a.expected_episode_realized_pnl_btc
    finally:
        st_a.close()

    # U1b: 16:27Z deferred -> 16:40Z recover_initial(allow_post_window_retry=True) -> Expiry two-stage + P5 settle_due
    clk_b = [slot_0 + 27 * M]
    wb_b, arch_b, dos_b, plan_b, _, exp_b, _, sync_b = p5_e2e._setup_nov26_workbench_and_archive(
        tmp_path / "b", monkeypatch, clock=clk_b
    )
    fake_mono, call_idx = [1_000.0], [0]

    def _deferred_then_valid(_k: Any, _m: Any, _b: Any, timeout_s: float, endpoint: Any = None) -> dict[str, Any]:
        del timeout_s, endpoint
        call_idx[0] += 1
        if call_idx[0] == 1:
            clk_b[0] = slot_0 + 36 * M + 30_000
            fake_mono[0] += 630.0
            sync_b()
            return {"choices": [{"finish_reason": "length", "message": {"content": "## Accept / Put\n截断"}}]}
        sync_b()
        wb_b.refresh(now_ms=clk_b[0], record_daily=False)
        return {"choices": [{"finish_reason": "stop", "message": {"content": accept_put}}]}

    with serving(wb_b) as wb_url_b:
        svc_b = post(wb_url_b, wb_b)
        d_b = dossier.Dossiers(dos_b, clock=lambda: clk_b[0], require_reply_provenance=True)
        monkeypatch.setattr(tracking.time, "monotonic", lambda: fake_mono[0])
        cfg_b = {
            "api_key": "k-u1b",
            "model": "deepseek-v4-pro",
            "transport": _deferred_then_valid,
            "service_budget_s": 810.0,
            "prompt_version": review.P5_CANDIDATE_INITIAL_SYSTEM_PROMPT_VERSION,
            "input_profile": "p0_strict@1",
        }
        assert tracking.auto_deal(d_b, plan_b, arch_b, svc_b, llm_config=cfg_b)[0]["status"] == "PARSE_FAILED"
        fake_mono[0] = 5_000.0
        clk_b[0] = slot_0 + 40 * M
        rec_b = tracking.recover_initial(d_b, svc_b, llm_config=cfg_b, allow_post_window_retry=True)
        assert len(rec_b) == 1 and rec_b[0]["status"] == "VALID" and rec_b[0]["link"]["state"] == "SHADOW_LOCK_CREATED"

    cond_b = json.loads((d_b.path(exp_b) / "episodes" / str(rec_b[0]["link"]["origin"]["dossier_episode_id"]) / "condition.json").read_text(encoding="utf-8"))["contract"]
    venue_b = _new_venue_from_p5_contract(cond_b, now_ms=clk_b[0] + 5_000, spot_usd=spot)
    st_b, _adp_b, coord_b = _new_armed_coord(tmp_path / "bx", venue_b, dos_b, qty_btc="0.1", slice_btc="0.1")
    try:
        exec_p2._drive(coord_b, venue_b, short_inst, long_inst, n=4, dt_ms=50)
        ep_b = st_b.get_latest_episode()
        assert ep_b is not None and ep_b.phase == contracts.LifecyclePhase.TP_MANAGED
        venue_b.set_server_time(ep_b.expiry_ms + 1_000)
        venue_b.inject_delayed_tx_log(True)
        venue_b.expire_at_settlement(D("63000"))
        exec_p2._drive(coord_b, venue_b, short_inst, long_inst, n=2, dt_ms=100)
        assert st_b.get_episode(ep_b.episode_id).phase == contracts.LifecyclePhase.INVENTORY_CLEARED  # type: ignore[union-attr]
        venue_b.settle_delayed_tx_log(flush_pending=True)
        exec_p2._drive(coord_b, venue_b, short_inst, long_inst, n=2, dt_ms=100)
        ep_b_done = st_b.get_episode(ep_b.episode_id)
        assert ep_b_done is not None and ep_b_done.phase == contracts.LifecyclePhase.CASHFLOW_SETTLED and ep_b_done.terminal_outcome == "EXPIRY_SETTLED"
        clk_b[0] = exp_b + 5 * M
        assert len(list(d_b.settle_due())) == 1
    finally:
        st_b.close()


# ---------------------------------------------------------------------------
# U2: Landing 1 — Single `sync_open()` CLI/Direct Parity with `--exec-status-path` & `--live-budget-path`
# ---------------------------------------------------------------------------


def test_u2_landing1_sync_open_cli_and_direct_parity_with_live_context_and_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    slot_0, _exp_ms, spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
    accept_put = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000, require_outside_at_t0=True)

    results_by_mode: dict[str, dict[str, Any]] = {}
    for mode in ("direct", "cli"):
        base = tmp_path / mode
        shadow_ledger = base / "sh.json"
        live_ledger = base / "lv.json"
        monkeypatch.setenv("LLM_API_KEY", f"k-u2-{mode}")
        monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(shadow_ledger))
        monkeypatch.setenv("ASTRA_PLAYER_DAILY_HTTP_LIMIT", "15")
        monkeypatch.setenv("ASTRA_PLAYER_LIVE_DAILY_HTTP_LIMIT", "60")

        wb, d, arch, dos, hand_dir, ep_dir, cond, clk, sync_fn, hand_id = _make_real_p5_accept(
            base / "p5", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag=f"u2_{mode}"
        )
        short_inst, long_inst = str(cond["short_instrument"]), str(cond["long_instrument"])
        venue = _new_venue_from_p5_contract(cond, now_ms=clk[0] + 5_000, spot_usd=spot)
        st, _adp, coord = _new_armed_coord(base / "ex", venue, dos, qty_btc="0.1", slice_btc="0.1")
        try:
            exec_p2._drive(coord, venue, short_inst, long_inst, n=4, dt_ms=50)
            ep_tp = st.get_latest_episode()
            assert ep_tp is not None and ep_tp.phase == contracts.LifecyclePhase.TP_MANAGED
            st_path = base / "ex" / "public_status.json"

            # Exhaust shared shadow budget completely (15/15) so ONLY live isolated 60/day ledger can succeed!
            sh_budget = signal_llm_review.DailyHttpBudget(shadow_ledger, limit=15)
            for _ in range(15 - sh_budget.snapshot()["http_calls_used"]):
                sh_budget.reserve(1, role="exhaust_shadow_test")
            assert sh_budget.snapshot()["http_calls_used"] == 15

            clk[0] = max(venue.server_time_ms + 30_000, dossier.read(ep_dir / "condition.json")["check_clock"]["first_at_ms"] + 60_000)
            venue.set_server_time(clk[0])
            exec_p2._refresh_books(venue, short_inst, long_inst)
            coord.run_tick(now_ms=venue.server_time_ms)
            coord.handle_health_fresh(now_ms=venue.server_time_ms)
            _seed_m1_trigger(wb, d, ep_dir, clk, sync_fn)

            with serving(wb) as wb_url, p5_e2e._sse_mock_server(
                lambda _i, _b: {"status": 200, "text": REVOKE_REPLY_TEXT, "finish_reason": "stop"}
            ) as (llm_ep, llm_calls):
                monkeypatch.setenv("ASTRA_AI_SHADOW_LOCK_TOKEN", str(wb.config.shadow_service_token))
                monkeypatch.setenv("LLM_MODEL", "deepseek-v4-pro")
                monkeypatch.setenv("LLM_BASE_URL", llm_ep)
                if mode == "direct":
                    svc = post(wb_url, wb)
                    rows = tracking.sync_open(
                        d,
                        svc,
                        check_due=True,
                        archive_root=arch,
                        run_review=True,
                        exec_status_path=st_path,
                        live_budget_path=live_ledger,
                    )
                    rc = 0 if tracking.classify_sync_open_batch(rows)["batch_status"] == "ALL_OK" else 2
                else:
                    rc, rows, err = _run_tracking_cli(
                        monkeypatch,
                        capsys,
                        argv=[
                            "--url", wb_url, "sync-open",
                            "--root", str(dos),
                            "--archive", str(arch),
                            "--check-due", "--review",
                            "--exec-status-path", str(st_path),
                            "--live-budget-path", str(live_ledger),
                        ],
                        clock_box=clk,
                    )
                    assert err == ""
                assert rc == 0 and len(llm_calls) == 1

            # Verify live_execution_active kept tracker running, isolated live ledger incremented, shadow untouched,
            # and ExecutionCoordinator unwinds cleanly to CASHFLOW_SETTLED!
            sx_doc = json.loads((hand_dir / "tracking" / "shadow_exit.json").read_text(encoding="utf-8"))
            assert sx_doc["tracker_stopped"] is False
            lv_snap = signal_llm_review.DailyHttpBudget(live_ledger, limit=60).snapshot()
            assert lv_snap["http_calls_used"] == 1
            assert lv_snap["events"][-1]["role"] == "astra_player_live_hold_review"
            assert sh_budget.snapshot()["http_calls_used"] == 15

            exec_p2._drive(coord, venue, short_inst, long_inst, n=8, dt_ms=500)
            ep_done = st.get_episode(ep_tp.episode_id)
            assert ep_done is not None and ep_done.phase == contracts.LifecyclePhase.CASHFLOW_SETTLED
            assert ep_done.exit_latch_reason == "M1_MECHANICAL"

            hr = rows[0]["hold_review"]
            results_by_mode[mode] = {
                "rc": rc,
                "row_count": len(rows),
                "state": rows[0]["state"],
                "verdict": hr["verdict"],
                "live_execution_active": hr["live_execution_active"],
                "live_calls": lv_snap["http_calls_used"],
                "live_role": lv_snap["events"][-1]["role"],
                "tracker_stopped": sx_doc["tracker_stopped"],
            }
        finally:
            st.close()

    assert results_by_mode["cli"] == results_by_mode["direct"]


# ---------------------------------------------------------------------------
# U3: Landing 2 — Bad-Dossier Sorting Isolation in `sync-open` + Execution Isolation
# ---------------------------------------------------------------------------


def test_u3_landing2_corrupt_sibling_sorting_isolation_in_sync_open_and_exec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "k-u3-env")
    monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(tmp_path / "u3.json"))
    slot_0, exp_ms, spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
    accept_put = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000, require_outside_at_t0=True)

    wb, d, arch, dos_root, hand_dir, ep_dir, cond, clk, sync_fn, hand_id = _make_real_p5_accept(
        tmp_path / "p5", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="u3"
    )
    dos_cur_dir = d.path(exp_ms)
    short_inst, long_inst = str(cond["short_instrument"]), str(cond["long_instrument"])

    # Seed 1: Legacy D-2 dossier with `NOTE` timestamp = "unavailable"
    exec_p2._build_p5_dossier(
        dos_root,
        dossier_id="Deribit_BTC_20261125T080000Z",
        hand_id="hand_legacy_bad_note",
        ep_id="episode_legacy_bad_note",
        expiry_ms=exp_ms - 2 * 86_400_000,
        decided_at_ms=clk[0] - 2 * 86_400_000,
    )
    (dos_root / "dossiers" / "Deribit_BTC_20261125T080000Z" / "episodes" / "episode_legacy_bad_note" / "events" / "note_unavail.json").write_text(
        json.dumps({"kind": "NOTE", "recorded_at_ms": "unavailable", "observed_at_ms": "unavailable", "body": {}}),
        encoding="utf-8",
    )

    # Seed 2: Corrupt sibling hands covering ALL 3 `_open_hand_sync_priority_key` fault files:
    #   (a) truncated UTF-8 `events/000_trunc.json` + invalid UTF-8 `decision.json`
    #   (b) malformed JSON `expected.json`
    #   (c) malformed JSON `link.json`
    sib_a = dos_cur_dir / "hands" / "hand_bad_ev_001"
    sib_a_ep = dos_cur_dir / "episodes" / "episode_bad_ev_001"
    (sib_a / "tracking").mkdir(parents=True, exist_ok=True)
    (sib_a_ep / "events").mkdir(parents=True, exist_ok=True)
    (sib_a / "decision.json").write_bytes(b"\xff\xfe\x00bad")
    (sib_a / "expected.json").write_text(json.dumps({"expiry_ms": exp_ms}), encoding="utf-8")
    (sib_a / "tracking" / "link.json").write_text(
        json.dumps(
            {
                "state": "SHADOW_LOCK_CREATED",
                "recorded_at_ms": clk[0] - 5_000,
                "origin": {"dossier_id": dos_cur_dir.name, "hand_id": "hand_bad_ev_001", "dossier_episode_id": "episode_bad_ev_001"},
            }
        ),
        encoding="utf-8",
    )
    (sib_a_ep / "events" / "000_trunc.json").write_bytes(b'{"kind": "OBSERVATION", \x80')

    sib_b = dos_cur_dir / "hands" / "hand_bad_exp_002"
    (sib_b / "tracking").mkdir(parents=True, exist_ok=True)
    (sib_b / "expected.json").write_bytes(b"{not-valid-json")
    (sib_b / "tracking" / "link.json").write_text(
        json.dumps({"state": "SHADOW_LOCK_CREATED", "recorded_at_ms": clk[0] - 6_000, "origin": {"dossier_episode_id": "ep_missing"}}),
        encoding="utf-8",
    )

    sib_c = dos_cur_dir / "hands" / "hand_bad_link_003"
    (sib_c / "tracking").mkdir(parents=True, exist_ok=True)
    (sib_c / "expected.json").write_text(json.dumps({"expiry_ms": exp_ms}), encoding="utf-8")
    (sib_c / "tracking" / "link.json").write_bytes(b"\xff\xfecorrupt_link")

    # (d) valid JSON `link.json` with non-dict truthy `origin` + (e) corrupt `trigger_state.json`
    sib_d = dos_cur_dir / "hands" / "hand_bad_origin_004"
    (sib_d / "tracking").mkdir(parents=True, exist_ok=True)
    (sib_d / "expected.json").write_text(json.dumps({"expiry_ms": exp_ms}), encoding="utf-8")
    (sib_d / "tracking" / "link.json").write_text(json.dumps({"state": "SHADOW_LOCK_CREATED", "origin": "corrupt_str"}), encoding="utf-8")

    sib_e = dos_cur_dir / "hands" / "hand_bad_trig_005"
    sib_e_ep = dos_cur_dir / "episodes" / "episode_bad_trig_005"
    (sib_e / "tracking").mkdir(parents=True, exist_ok=True)
    sib_e_ep.mkdir(parents=True, exist_ok=True)
    (sib_e / "expected.json").write_text(json.dumps({"expiry_ms": exp_ms}), encoding="utf-8")
    (sib_e / "tracking" / "link.json").write_text(
        json.dumps({"state": "SHADOW_LOCK_CREATED", "origin": {"dossier_episode_id": "episode_bad_trig_005"}}),
        encoding="utf-8",
    )
    (sib_e_ep / "trigger_state.json").write_bytes(b"\xff{bad_trigger_state")

    # Open a real Execution position on the healthy hand AND verify unarmed coordinator cannot open from cache
    venue = _new_venue_from_p5_contract(cond, now_ms=clk[0] + 5_000, spot_usd=spot)
    st, _adp, coord = _new_armed_coord(tmp_path / "ex_open", venue, dos_root, qty_btc="0.1", slice_btc="0.1")
    st_empty, _adp_empty, coord_empty = _new_armed_coord(tmp_path / "ex_empty", venue, dos_root, armed=False)
    try:
        exec_p2._drive(coord, venue, short_inst, long_inst, n=4, dt_ms=50)
        ep_open = st.get_latest_episode()
        assert ep_open is not None and ep_open.phase == contracts.LifecyclePhase.TP_MANAGED
        coord_empty.run_tick(now_ms=venue.server_time_ms)
        assert not hasattr(coord_empty, "_cached_contracts")

        # Run real P5 CLI `sync-open --check-due --review` WITH all 3 corrupt siblings present!
        clk[0] = max(venue.server_time_ms + 30_000, dossier.read(ep_dir / "condition.json")["check_clock"]["first_at_ms"] + 60_000)
        venue.set_server_time(clk[0])
        exec_p2._refresh_books(venue, short_inst, long_inst)
        _seed_m1_trigger(wb, d, ep_dir, clk, sync_fn)
        with serving(wb) as wb_url, p5_e2e._sse_mock_server(
            lambda _i, _b: {"status": 200, "text": REVOKE_REPLY_TEXT, "finish_reason": "stop"}
        ) as (llm_ep, llm_calls):
            monkeypatch.setenv("ASTRA_AI_SHADOW_LOCK_TOKEN", str(wb.config.shadow_service_token))
            monkeypatch.setenv("LLM_MODEL", "deepseek-v4-pro")
            monkeypatch.setenv("LLM_BASE_URL", llm_ep)
            rc, rows, err = _run_tracking_cli(
                monkeypatch,
                capsys,
                argv=[
                    "--url", wb_url, "sync-open",
                    "--root", str(dos_root),
                    "--archive", str(arch),
                    "--check-due", "--review",
                ],
                clock_box=clk,
            )
            assert len(llm_calls) == 1

        # Healthy open hand STILL completed REVOKE; corrupt siblings recorded TRACKER_EXPORT_UNAVAILABLE; batch=DEGRADED, rc=2!
        assert rc == 2
        batch_err = json.loads(err.strip().splitlines()[-1])
        assert batch_err["batch_status"] == "DEGRADED"
        assert batch_err["ok_count"] >= 1 and batch_err["failed_count"] >= 5
        assert any((r.get("hold_review") or {}).get("verdict") == "REVOKE" for r in rows if isinstance(r, dict))
        failed_ids = {r.get("hand_id") for r in rows if isinstance(r, dict) and r.get("state") == "TRACKER_EXPORT_UNAVAILABLE"}
        assert {"hand_bad_ev_001", "hand_bad_exp_002", "hand_bad_link_003", "hand_bad_origin_004", "hand_bad_trig_005"}.issubset(failed_ids)

        # Open execution position unwinds via AI_REVOKE; empty unarmed->armed coordinator refuses to open!
        exec_p2._drive(coord, venue, short_inst, long_inst, n=8, dt_ms=500)
        ep_done = st.get_episode(ep_open.episode_id)
        assert ep_done is not None and ep_done.phase == contracts.LifecyclePhase.CASHFLOW_SETTLED and ep_done.exit_latch_reason == "M1_MECHANICAL"

        coord_empty.handle_capital_policy(
            {"entry_armed": True, "budget_cap_btc": "0.50", "max_qty_btc": "0.2", "operator": "u3_op"},
            now_ms=venue.server_time_ms,
            run_tick_after=False,
        )
        out_empty = coord_empty.run_tick(now_ms=venue.server_time_ms)
        assert _reject_reason_from_tick(out_empty, coord_empty) == "P5_ALREADY_REVOKED"
        assert st_empty.get_latest_episode() is None
    finally:
        st.close()
        st_empty.close()


# ---------------------------------------------------------------------------
# U4: Landing 3 — Zero-Short-Liability Residual Hold Budget Ownership
# ---------------------------------------------------------------------------


def test_u4_landing3_zero_short_liability_residual_hold_never_consumes_live_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slot_0, _exp_ms, spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
    accept_put = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000, require_outside_at_t0=True)

    # 1) Direct unit matrix on `_resolve_live_execution_context_for_hand` across all status shapes
    hand_id_unit = "hand_66a598b4790172fa3fd56276"

    def _write_status(name: str, payload: dict[str, Any]) -> Path:
        p = tmp_path / f"{name}.json"
        p.write_text(json.dumps(payload), encoding="utf-8")
        return p

    base_ep = {
        "episode_id": "ep_test_01",
        "hand_id": hand_id_unit,
        "cashflow_settled": False,
        "short_liability_cleared": False,
        "phase": "TP_MANAGED",
        "matched_qty_btc": "0.1",
        "short_pos_btc": "-0.1",
        "prot_pos_btc": "0.1",
        "entry_started_at_ms": 1_795_700_000_000,
        "entry_spot_usd": "63500",
        "matched_net_credit_btc": "0.0003",
    }
    # Positive controls: active TP_MANAGED (short_pos > 0) for TESTNET and LIVE, ENTRY (even when short_liability_cleared=True before ES!),
    # cold-restart TP_MANAGED (`facts_asof_ms=None`, `matched_qty > 0`), and malformed entry_ms does NOT raise.
    ref_now = 1_795_700_006_000
    assert tracking._resolve_live_execution_context_for_hand(
        _write_status("ok_tp", {"mode": "TESTNET", "stale": False, "generated_at_ms": 1_795_700_005_000, "stale_after_ms": 15_000, "facts_asof_ms": 1_795_700_005_000, "active_episode": dict(base_ep)}),
        hand_id_unit,
        now_ms=ref_now,
    ) is not None
    assert tracking._resolve_live_execution_context_for_hand(
        _write_status("ok_live", {"mode": "LIVE", "stale": False, "generated_at_ms": 1_795_700_005_000, "stale_after_ms": 15_000, "facts_asof_ms": 1_795_700_005_000, "active_episode": dict(base_ep)}),
        hand_id_unit,
        now_ms=ref_now,
    ) is not None
    assert tracking._resolve_live_execution_context_for_hand(
        _write_status("ok_entry", {"mode": "TESTNET", "stale": False, "generated_at_ms": 1_795_700_005_000, "stale_after_ms": 15_000, "facts_asof_ms": 1_795_700_005_000, "active_episode": {**base_ep, "phase": "ENTRY", "short_liability_cleared": True, "short_pos_btc": "0", "matched_qty_btc": "0", "prot_pos_btc": "0.1"}}),
        hand_id_unit,
        now_ms=ref_now,
    ) is not None
    assert tracking._resolve_live_execution_context_for_hand(
        _write_status("ok_cold_restart", {"mode": "TESTNET", "stale": False, "generated_at_ms": 1_795_700_005_000, "stale_after_ms": 15_000, "facts_asof_ms": None, "active_episode": {**base_ep, "phase": "TP_MANAGED", "short_pos_btc": "0", "matched_qty_btc": "0.1"}}),
        hand_id_unit,
        now_ms=ref_now,
    ) is not None
    ctx_bad_ts = tracking._resolve_live_execution_context_for_hand(
        _write_status("ok_bad_ts", {"mode": "TESTNET", "stale": False, "generated_at_ms": 1_795_700_005_000, "stale_after_ms": 15_000, "facts_asof_ms": 1_795_700_005_000, "active_episode": {**base_ep, "entry_started_at_ms": "not_an_int"}}),
        hand_id_unit,
        now_ms=ref_now,
    )
    assert ctx_bad_ts is not None and "actual_entry_at_ms" not in ctx_bad_ts

    # Negative controls: residual hold / zero short liability / stale flag / expired TTL (even stale=False!) / SHADOW_ONLY -> MUST return None
    neg_cases = {
        "short_liability_cleared_phase": {"mode": "TESTNET", "stale": False, "generated_at_ms": 1_795_700_005_000, "stale_after_ms": 15_000, "facts_asof_ms": 1_795_700_005_000, "active_episode": {**base_ep, "phase": "SHORT_LIABILITY_CLEARED", "short_liability_cleared": True, "short_pos_btc": "0", "prot_pos_btc": "0.1"}},
        "inventory_cleared_phase": {"mode": "TESTNET", "stale": False, "generated_at_ms": 1_795_700_005_000, "stale_after_ms": 15_000, "facts_asof_ms": 1_795_700_005_000, "active_episode": {**base_ep, "phase": "INVENTORY_CLEARED", "short_liability_cleared": True, "short_pos_btc": "0", "prot_pos_btc": "0"}},
        "zero_short_only_prot_tp": {"mode": "TESTNET", "stale": False, "generated_at_ms": 1_795_700_005_000, "stale_after_ms": 15_000, "facts_asof_ms": 1_795_700_005_000, "active_episode": {**base_ep, "phase": "TP_MANAGED", "short_liability_cleared": False, "short_pos_btc": "0", "prot_pos_btc": "0.1"}},
        "stale_status": {"mode": "TESTNET", "stale": True, "generated_at_ms": 1_795_700_005_000, "stale_after_ms": 15_000, "facts_asof_ms": 1_795_700_005_000, "active_episode": dict(base_ep)},
        "expired_ttl_live": {"mode": "LIVE", "stale": False, "generated_at_ms": 1_795_700_005_000, "stale_after_ms": 15_000, "facts_asof_ms": 1_795_700_005_000, "active_episode": dict(base_ep)},
        "shadow_only_mode": {"mode": "SHADOW_ONLY", "stale": False, "generated_at_ms": 1_795_700_005_000, "stale_after_ms": 15_000, "facts_asof_ms": 1_795_700_005_000, "active_episode": dict(base_ep)},
    }
    for cname, payload in neg_cases.items():
        case_now = (1_795_700_005_000 + 20_000) if cname == "expired_ttl_live" else ref_now
        assert tracking._resolve_live_execution_context_for_hand(_write_status(cname, payload), hand_id_unit, now_ms=case_now) is None, cname

    # 2) Real ExecutionCoordinator produces a genuine `SHORT_LIABILITY_CLEARED` (`RESIDUAL_HOLD`) `public_status.json`
    #    after partial EP + dust bid -> `sync_open --review` uses shadow ledger and leaves live ledger at 0!
    shadow_ledger = tmp_path / "u4_sh.json"
    live_ledger = tmp_path / "u4_lv.json"
    monkeypatch.setenv("LLM_API_KEY", "k-u4-env")
    monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(shadow_ledger))
    monkeypatch.setenv("ASTRA_PLAYER_DAILY_HTTP_LIMIT", "15")
    monkeypatch.setenv("ASTRA_PLAYER_LIVE_DAILY_HTTP_LIMIT", "60")

    wb, d, arch, dos, _hand_dir, ep_dir, cond, clk, sync_fn, hand_id = _make_real_p5_accept(
        tmp_path / "p5_res", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="u4"
    )
    short_inst, long_inst = str(cond["short_instrument"]), str(cond["long_instrument"])
    venue = _new_venue_from_p5_contract(cond, now_ms=clk[0] + 5_000, spot_usd=spot)
    st, adp, coord = _new_armed_coord(tmp_path / "ex_res", venue, dos, qty_btc="0.2", slice_btc="0.2")
    try:
        # Partial EP fill (0.1 BTC) + dust bid (0.0001) + operator_exit_all -> genuine SHORT_LIABILITY_CLEARED (prot=0.1, short=0)
        venue.inject_partial_fill_cap(long_inst, D("0.1"))
        orig_sub = adp.submit_order
        tripped = {"done": False}

        def _part_ep_then_dust(**kw: Any) -> contracts.ExchangeOrder:
            vo = orig_sub(**kw)
            if not tripped["done"] and ":EP:" in str(kw.get("label") or ""):
                tripped["done"] = True
                venue.inject_partial_fill_cap(long_inst, None)
                venue.set_book(long_inst, bid="0.0001", bid_size="5.0", ask="0.0003", ask_size="5.0", mark_price="0.0002", min_price="0.0001", max_price="0.05")
                venue.set_book(short_inst, bid=None, bid_size="0", ask="0.0046", ask_size="5.0", mark_price="0.0045", min_price="0.0001", max_price="0.05")
            return vo

        monkeypatch.setattr(adp, "submit_order", _part_ep_then_dust)
        coord.run_tick(now_ms=venue.server_time_ms)

        # Mid-ENTRY (real coordinator output: phase="ENTRY", short_liability_cleared=True, prot=0.1, short=0)
        # MUST STILL resolve live_ctx so urgent AI_REVOKE during ENTRY stays on isolated live budget!
        st_path = tmp_path / "ex_res" / "public_status.json"
        pub_entry = json.loads(st_path.read_text(encoding="utf-8"))
        assert pub_entry["active_episode"]["phase"] == "ENTRY"
        assert pub_entry["active_episode"]["short_liability_cleared"] is True
        assert tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=venue.server_time_ms) is not None

        coord.handle_exit_all(operator="u4_op", reason="OPERATOR_EXIT_ALL", now_ms=venue.server_time_ms)
        exec_p2._drive(coord, venue, short_inst, long_inst, n=3, dt_ms=100)

        ep_res = st.get_latest_episode()
        assert ep_res is not None and ep_res.phase == contracts.LifecyclePhase.SHORT_LIABILITY_CLEARED
        assert ep_res.short_liability_cleared is True and ep_res.inventory_cleared is False
        pub = json.loads(st_path.read_text(encoding="utf-8"))
        assert pub["active_episode"]["phase"] == "SHORT_LIABILITY_CLEARED"
        assert D(pub["active_episode"]["prot_pos_btc"]) == D("0.1") and D(pub["active_episode"]["short_pos_btc"]) == ZERO
        assert tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=venue.server_time_ms) is None

        # Trigger a hold review via `sync_open(..., exec_status_path=st_path, live_budget_path=live_ledger)`:
        # Must NOT touch `live_ledger` (0 calls); runs on shadow ledger instead!
        clk[0] = max(venue.server_time_ms + 30_000, dossier.read(ep_dir / "condition.json")["check_clock"]["first_at_ms"] + 60_000)
        venue.set_server_time(clk[0])
        rows = _emit_real_p5_sync_open_review(
            wb, d, ep_dir, arch, clk, sync_fn,
            reply_text=HOLD_REPLY_TEXT,
            exec_status_path=st_path,
            live_budget_path=live_ledger,
        )
        assert any((r.get("hold_review") or {}).get("verdict") == "HOLD" for r in rows)
        assert not live_ledger.exists() or signal_llm_review.DailyHttpBudget(live_ledger, limit=60).snapshot()["http_calls_used"] == 0
        sh_snap = signal_llm_review.DailyHttpBudget(shadow_ledger, limit=15).snapshot()
        assert sh_snap["http_calls_used"] >= 1 and sh_snap["events"][-1]["role"] == "astra_player_hold_review"
    finally:
        st.close()


# ---------------------------------------------------------------------------
# U5: Revoke & `>180s` Blocking at Slow Query & Send Boundary + `EP` Filled Revoke Convergence
# ---------------------------------------------------------------------------


def test_u5_revoke_expiry_blocking_and_ep_filled_convergence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "k-u5-env")
    monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(tmp_path / "u5.json"))
    slot_0, _exp_ms, spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
    accept_put = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000, require_outside_at_t0=True)

    # U5a: Mid-slow-query real P5 `sync_open` `AI_REVOKE` -> 0 orders
    wb_1, d_1, arch_1, dos_1, _h1, ep_1, cond_1, clk_1, sync_1, _hid1 = _make_real_p5_accept(
        tmp_path / "c1", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="u5a"
    )
    venue_1 = _new_venue_from_p5_contract(cond_1, now_ms=clk_1[0] + 10_000, spot_usd=spot)
    st_1, adp_1, coord_1 = _new_armed_coord(tmp_path / "x1", venue_1, dos_1)
    try:
        orig_f1, done_1 = adp_1.fetch_facts, {"v": False}

        def _slow_f1(si: str, li: str, *, need_tx_logs: bool = True) -> contracts.ExchangeFacts:
            if si and li and not done_1["v"]:
                done_1["v"] = True
                clk_1[0] = dossier.read(ep_1 / "condition.json")["check_clock"]["first_at_ms"] + 60_000
                venue_1.set_server_time(clk_1[0])
                exec_p2._refresh_books(venue_1, si, li)
                _emit_real_p5_sync_open_review(wb_1, d_1, ep_1, arch_1, clk_1, sync_1)
            return orig_f1(si, li, need_tx_logs=need_tx_logs)

        monkeypatch.setattr(adp_1, "fetch_facts", _slow_f1)
        out_1 = coord_1.run_tick(now_ms=venue_1.server_time_ms)
        assert _reject_reason_from_tick(out_1, coord_1) == "P5_ALREADY_REVOKED"
        assert st_1.get_latest_episode() is None and venue_1.export_raw_trades() == []
    finally:
        st_1.close()

    # U5b: Slow query crosses 179.5s -> 182.0s (>180s) -> 0 orders
    _wb_2, d_2, _a2, dos_2, h2, _e2, cond_2, _c2, _s2, _hid2 = _make_real_p5_accept(
        tmp_path / "c2", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="u5b"
    )
    dec_ms_2 = json.loads((h2 / "decision.json").read_text(encoding="utf-8"))["decided_at_ms"]
    venue_2 = _new_venue_from_p5_contract(cond_2, now_ms=int(dec_ms_2) + 179_500, spot_usd=spot)
    st_2, adp_2, coord_2 = _new_armed_coord(tmp_path / "x2", venue_2, dos_2)
    try:
        orig_f2, done_2 = adp_2.fetch_facts, {"v": False}

        def _slow_f2(si: str, li: str, *, need_tx_logs: bool = True) -> contracts.ExchangeFacts:
            if si and li and not done_2["v"]:
                done_2["v"] = True
                venue_2.advance_time(2_500)
                exec_p2._refresh_books(venue_2, si, li)
            return orig_f2(si, li, need_tx_logs=need_tx_logs)

        monkeypatch.setattr(adp_2, "fetch_facts", _slow_f2)
        out_2 = coord_2.run_tick(now_ms=venue_2.server_time_ms)
        assert _reject_reason_from_tick(out_2, coord_2) == "DECISION_TIMESTAMP_OUT_OF_WINDOW"
        assert st_2.get_latest_episode() is None and venue_2.export_raw_trades() == []
    finally:
        st_2.close()

    # U5c: Send-boundary (`_execute_actions`) blocks `EP` when real P5 `sync_open` `AI_REVOKE` lands AFTER `evaluate_step`
    wb_3, d_3, arch_3, dos_3, _h3, ep_3, cond_3, clk_3, sync_3, _hid3 = _make_real_p5_accept(
        tmp_path / "c3", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="u5c"
    )
    venue_3 = _new_venue_from_p5_contract(cond_3, now_ms=dossier.read(ep_3 / "condition.json")["check_clock"]["first_at_ms"] + 60_000, spot_usd=spot)
    st_3, _adp_3, coord_3 = _new_armed_coord(tmp_path / "x3", venue_3, dos_3)
    try:
        orig_p3, done_3 = st_3.apply_episode_patch, {"v": False}

        def _patch_then_rev(episode_id: str, patch: Any, **kw: Any) -> Any:
            r = orig_p3(episode_id, patch, **kw)
            ph = patch.get("phase") if isinstance(patch, dict) else getattr(patch, "phase", None)
            if not done_3["v"] and ph == contracts.LifecyclePhase.ENTRY:
                done_3["v"] = True
                clk_3[0] = venue_3.server_time_ms
                _emit_real_p5_sync_open_review(wb_3, d_3, ep_3, arch_3, clk_3, sync_3)
            return r

        monkeypatch.setattr(st_3, "apply_episode_patch", _patch_then_rev)
        coord_3.run_tick(now_ms=venue_3.server_time_ms)
        ep_3_out = st_3.get_latest_episode()
        assert ep_3_out is not None and st_3.get_commands(ep_3_out.episode_id) == []
        assert venue_3.export_raw_trades() == [] and ep_3_out.terminal_outcome == "ABORTED_ZERO_FILL"
    finally:
        st_3.close()

    # U5d: `EP` already filled (0.2 BTC) when real P5 `sync_open` emits `AI_REVOKE` before `ES` -> `["EP", "LX"]`, 0 `ES`, exact Oracle PnL
    wb_4, d_4, arch_4, dos_4, _h4, ep_4, cond_4, clk_4, sync_4, _hid4 = _make_real_p5_accept(
        tmp_path / "c4", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="u5d"
    )
    short_inst, long_inst = str(cond_4["short_instrument"]), str(cond_4["long_instrument"])
    venue_4 = _new_venue_from_p5_contract(cond_4, now_ms=dossier.read(ep_4 / "condition.json")["check_clock"]["first_at_ms"] + 60_000, spot_usd=spot)
    st_4, adp_4, coord_4 = _new_armed_coord(tmp_path / "x4", venue_4, dos_4, qty_btc="0.2", slice_btc="0.2")
    try:
        orig_s4, done_4 = adp_4.submit_order, {"v": False}

        def _ep_then_rev(**kw: Any) -> contracts.ExchangeOrder:
            vo = orig_s4(**kw)
            if not done_4["v"] and ":EP:" in str(kw.get("label") or ""):
                done_4["v"] = True
                clk_4[0] = venue_4.server_time_ms
                _emit_real_p5_sync_open_review(wb_4, d_4, ep_4, arch_4, clk_4, sync_4)
            return vo

        monkeypatch.setattr(adp_4, "submit_order", _ep_then_rev)
        exec_p2._drive(coord_4, venue_4, short_inst, long_inst, n=6, dt_ms=500)
        ep_4_done = st_4.get_latest_episode()
        assert ep_4_done is not None and ep_4_done.phase == contracts.LifecyclePhase.CASHFLOW_SETTLED
        assert ep_4_done.terminal_outcome == "EARLY_FLAT_SETTLED"
        assert [c.purpose for c in st_4.get_commands(ep_4_done.episode_id)] == ["EP", "LX"]
        assert not venue_4.get_positions()
        oracle_4 = sim.IndependentSettlementOracle(initial_balance_btc=D("1.0"), trades=venue_4.export_raw_trades())
        assert D(st_4.rebuild_episode_ledger(ep_4_done.episode_id)["accounting"]["episode_total_realized_pnl_btc"]) == oracle_4.expected_episode_realized_pnl_btc
    finally:
        st_4.close()


# ---------------------------------------------------------------------------
# U6: Entry Re-Evaluation Bridge for Stale (>180s) Original Contract
# ---------------------------------------------------------------------------


def test_u6_entry_revalidation_bridge_preserves_identity_and_security(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "k-u6-env")
    monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(tmp_path / "u6.json"))
    slot_0, _exp_ms, spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
    accept_put = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000, require_outside_at_t0=True)

    wb, d_obj, arch, dos, hand_dir, ep_dir, cond, clk, sync_fn, hand_id = _make_real_p5_accept(
        tmp_path / "p5", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="u6"
    )
    short_inst, long_inst = str(cond["short_instrument"]), str(cond["long_instrument"])
    orig_dec = json.loads((hand_dir / "decision.json").read_text(encoding="utf-8"))
    orig_link = json.loads((hand_dir / "tracking" / "link.json").read_text(encoding="utf-8"))
    orig_decided_ms = int(orig_dec["decided_at_ms"])
    orig_link_ms = int(orig_link["recorded_at_ms"])

    # Advance 45 minutes (> 180s global TTL) while spot remains outside short strike ($60,000)
    stale_now = orig_link_ms + 45 * M
    clk[0] = stale_now
    sync_fn()
    wb.refresh(now_ms=stale_now, record_daily=False)
    # Provide an offline minute-grid index_path up to stale_now so revalidate_entry runs without network
    entry_at_ms = int(json.loads((ep_dir / "condition.json").read_text(encoding="utf-8"))["entry_at_ms"])
    idx_pts = [
        [t, float(spot)]
        for t in range((entry_at_ms // M + 1) * M, stale_now + 1, M)
    ]
    idx_path = {"index_name": "btc_usd", "expiry_ms": int(cond["expiry_ms"]), "points": idx_pts}

    # 1) Stale hand WITHOUT ENTRY_REVALIDATED is rejected
    venue_1 = _new_venue_from_p5_contract(cond, now_ms=stale_now, spot_usd=spot)
    st_1, _adp_1, coord_1 = _new_armed_coord(tmp_path / "e1", venue_1, dos, qty_btc="0.1", slice_btc="0.1")
    try:
        out_1 = coord_1.run_tick(now_ms=venue_1.server_time_ms)
        assert _reject_reason_from_tick(out_1, coord_1) in {"DECISION_TIMESTAMP_OUT_OF_WINDOW", "LINK_TIMESTAMP_OUT_OF_WINDOW"}
        assert st_1.get_latest_episode() is None and venue_1.export_raw_trades() == []
    finally:
        st_1.close()

    # 2) Formal revalidate_entry appends ENTRY_REVALIDATED without mutating original decision/link timestamps,
    #    then coordinator admits via formal ADMIT -> EP -> ES -> TP_MANAGED, and disarming entry_armed=False keeps TP/REVOKE intact.
    with serving(wb) as wb_url:
        svc = post(wb_url, wb)
        reval = tracking.revalidate_entry(d_obj, hand_dir, svc, archive_root=arch, index_path=idx_path)
    assert reval["ok"] is True and reval["state"] == "ENTRY_REVALIDATED"
    assert json.loads((hand_dir / "decision.json").read_text(encoding="utf-8"))["decided_at_ms"] == orig_decided_ms
    assert json.loads((hand_dir / "tracking" / "link.json").read_text(encoding="utf-8"))["recorded_at_ms"] == orig_link_ms

    p5_parsed = coord_mod.read_hand_p5_state(
        dos, dossier_id=hand_dir.parent.parent.name, hand_id=hand_id, p5_episode_id=ep_dir.name
    )
    assert p5_parsed is not None
    assert p5_parsed.entry_revalidated_at_ms == stale_now
    assert p5_parsed.entry_revalidated_hand_id == hand_id

    # Mismatched contract / hand identity on P5DecisionContract must fail freshness bridge
    bad_hand_c = contracts.P5DecisionContract(
        **{**p5_parsed.__dict__, "entry_revalidated_hand_id": "hand_other"}
    )
    assert policy.check_new_exposure_permission(
        purpose="ADMIT",
        p5_contract=bad_hand_c,
        episode=None,
        capital_auth=contracts.CapitalAuthorization(entry_armed=True, budget_cap_btc=D("0.5"), max_qty_btc=D("0.1")),
        effective_budget_btc=D("0.5"),
        writes_permitted=True,
        now_ms=stale_now + 5_000,
        config=contracts.ExecConfig(),
        require_p5_facts=True,
    ).allowed is False

    bad_leg_c = contracts.P5DecisionContract(
        **{**p5_parsed.__dict__, "short_instrument": "BTC-29NOV26-59000-P"}
    )
    assert policy.check_new_exposure_permission(
        purpose="ADMIT",
        p5_contract=bad_leg_c,
        episode=None,
        capital_auth=contracts.CapitalAuthorization(entry_armed=True, budget_cap_btc=D("0.5"), max_qty_btc=D("0.1")),
        effective_budget_btc=D("0.5"),
        writes_permitted=True,
        now_ms=stale_now + 5_000,
        config=contracts.ExecConfig(),
        require_p5_facts=True,
    ).allowed is False

    # Revalidation itself expired (>180s) at ADMIT -> rejected
    assert policy.check_new_exposure_permission(
        purpose="ADMIT",
        p5_contract=p5_parsed,
        episode=None,
        capital_auth=contracts.CapitalAuthorization(entry_armed=True, budget_cap_btc=D("0.5"), max_qty_btc=D("0.1")),
        effective_budget_btc=D("0.5"),
        writes_permitted=True,
        now_ms=stale_now + 185_000,
        config=contracts.ExecConfig(),
        require_p5_facts=True,
    ).allowed is False

    # Revalidation expiring between ADMIT and EP pre-send check -> EP halted, 0 orders
    venue_exp = _new_venue_from_p5_contract(cond, now_ms=stale_now + 179_000, spot_usd=spot)
    st_exp, _adp_exp, coord_exp = _new_armed_coord(tmp_path / "e_exp", venue_exp, dos, qty_btc="0.1", slice_btc="0.1")
    try:
        orig_create = st_exp.create_episode
        slipped = {"done": False}

        def _slip_after_admit(ep_obj: Any) -> Any:
            r = orig_create(ep_obj)
            if not slipped["done"]:
                slipped["done"] = True
                venue_exp.advance_time(3_000)
                exec_p2._refresh_books(venue_exp, short_inst, long_inst)
            return r

        monkeypatch.setattr(st_exp, "create_episode", _slip_after_admit)
        monkeypatch.setattr(coord_exp, "_refresh_now_ms", lambda _cur, **_kw: venue_exp.server_time_ms)
        coord_exp.run_tick(now_ms=venue_exp.server_time_ms)
        coord_exp.run_tick(now_ms=venue_exp.server_time_ms)
        ep_exp = st_exp.get_latest_episode()
        assert ep_exp is not None and ep_exp.entry_halted is True and ep_exp.entry_closed is True
        assert ep_exp.entry_halt_reason in {"DECISION_TIMESTAMP_OUT_OF_WINDOW", "LINK_TIMESTAMP_OUT_OF_WINDOW"}
        assert ep_exp.entry_closure_reason == f"ABORTED_ZERO_FILL:{ep_exp.entry_halt_reason}"
        assert st_exp.get_commands(ep_exp.episode_id) == []
        assert venue_exp.export_raw_trades() == []
    finally:
        st_exp.close()

    # Happy path with fresh ENTRY_REVALIDATED -> EP -> ES -> TP_MANAGED, then disarm prevents replay/spillover while keeping TP alive
    venue_2 = _new_venue_from_p5_contract(cond, now_ms=stale_now + 5_000, spot_usd=spot)
    st_2, _adp_2, coord_2 = _new_armed_coord(tmp_path / "e2", venue_2, dos, qty_btc="0.1", slice_btc="0.1")
    try:
        exec_p2._drive(coord_2, venue_2, short_inst, long_inst, n=4, dt_ms=50)
        ep_2 = st_2.get_latest_episode()
        assert ep_2 is not None and ep_2.phase == contracts.LifecyclePhase.TP_MANAGED
        assert ep_2.entry_closure_reason == "FULL_TARGET_FILLED"
        assert [c.purpose for c in st_2.get_commands(ep_2.episode_id)] == ["EP", "ES", "TP"]
        assert st_2.has_consumed_hand(hand_id) is True

        # Disarm entry_armed=False after entry_closed=True -> resting TP remains OPEN and no new hand can enter
        disarm_res = coord_2.handle_capital_policy(
            {"entry_armed": False, "budget_cap_btc": "0.50", "max_qty_btc": "0.1", "operator": "u6_disarm"},
            now_ms=venue_2.server_time_ms,
        )
        assert disarm_res["entry_armed"] is False
        assert any(c.purpose == "TP" and c.status == contracts.CommandStatus.OPEN for c in st_2.get_commands(ep_2.episode_id))

        # Re-arming NEVER re-opens already-consumed hand even with ENTRY_REVALIDATED
        tp_cmd = next(c for c in st_2.get_commands(ep_2.episode_id) if c.purpose == "TP" and c.status == contracts.CommandStatus.OPEN)
        venue_2.fill_resting_order(tp_cmd.label, D("0.1"), price=tp_cmd.limit_price, liquidity="M")
        exec_p2._drive(coord_2, venue_2, short_inst, long_inst, n=4, dt_ms=200)
        assert st_2.get_episode(ep_2.episode_id).phase == contracts.LifecyclePhase.CASHFLOW_SETTLED
        coord_2.handle_capital_policy(
            {"entry_armed": True, "budget_cap_btc": "0.50", "max_qty_btc": "0.1", "operator": "u6_rearm"},
            now_ms=venue_2.server_time_ms,
            run_tick_after=True,
        )
        assert len(st_2.conn.execute("SELECT episode_id FROM episodes").fetchall()) == 1
    finally:
        st_2.close()

    # 3) CONDITION_TRIGGERED / AI_REVOKE must reject revalidate_entry AND block ADMIT even with prior ENTRY_REVALIDATED
    _seed_m1_trigger(wb, d_obj, ep_dir, clk, sync_fn)
    with serving(wb) as wb_url:
        svc = post(wb_url, wb)
        reval_trig = tracking.revalidate_entry(d_obj, hand_dir, svc, archive_root=arch, index_path=idx_path)
    assert reval_trig["ok"] is False and reval_trig["state"] == "REVALIDATE_REJECTED"
    assert reval_trig["reason"] == "condition_triggered"

    venue_3 = _new_venue_from_p5_contract(cond, now_ms=stale_now + 10_000, spot_usd=spot)
    st_3, _adp_3, coord_3 = _new_armed_coord(tmp_path / "e3", venue_3, dos, qty_btc="0.1", slice_btc="0.1")
    try:
        out_3 = coord_3.run_tick(now_ms=venue_3.server_time_ms)
        assert _reject_reason_from_tick(out_3, coord_3) == "P5_PRE_ENTRY_CONDITION_TRIGGERED"
        assert st_3.get_latest_episode() is None and venue_3.export_raw_trades() == []
    finally:
        st_3.close()

    _emit_real_p5_sync_open_review(wb, d_obj, ep_dir, arch, clk, sync_fn, reply_text=REVOKE_REPLY_TEXT)
    venue_4 = _new_venue_from_p5_contract(cond, now_ms=stale_now + 12_000, spot_usd=spot)
    st_4, _adp_4, coord_4 = _new_armed_coord(tmp_path / "e4", venue_4, dos, qty_btc="0.1", slice_btc="0.1")
    try:
        out_4 = coord_4.run_tick(now_ms=venue_4.server_time_ms)
        assert _reject_reason_from_tick(out_4, coord_4) == "P5_ALREADY_REVOKED"
        assert st_4.get_latest_episode() is None and venue_4.export_raw_trades() == []
    finally:
        st_4.close()


def test_u6_cli_revalidate_entry_smoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("LLM_API_KEY", "k-u6cli")
    monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(tmp_path / "u6cli.json"))
    slot_0, _exp_ms, spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
    accept_put = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000, require_outside_at_t0=True)
    wb, _d, arch, dos, hand_dir, ep_dir, cond, clk, sync_fn, hand_id = _make_real_p5_accept(
        tmp_path / "cli", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="u6cli"
    )
    stale_now = clk[0] + 20 * M
    clk[0] = stale_now
    sync_fn()
    wb.refresh(now_ms=stale_now, record_daily=False)
    entry_at_ms = int(json.loads((ep_dir / "condition.json").read_text(encoding="utf-8"))["entry_at_ms"])
    idx_pts = [[t, float(spot)] for t in range((entry_at_ms // M + 1) * M, stale_now + 1, M)]
    monkeypatch.setattr(dossier.archive.Deribit, "index_path", lambda _self: idx_pts)
    monkeypatch.setenv("ASTRA_AI_SHADOW_LOCK_TOKEN", wb.config.shadow_service_token)
    with serving(wb) as wb_url:
        rc, out, _err = _run_tracking_cli(
            monkeypatch,
            capsys,
            argv=[
                "--url", wb_url,
                "revalidate-entry",
                "--root", str(dos),
                "--dossier", hand_dir.parent.parent.name,
                "--hand", hand_id,
                "--archive", str(arch),
            ],
            clock_box=clk,
        )
    assert rc == 0 and isinstance(out, dict) and out["ok"] is True and out["state"] == "ENTRY_REVALIDATED"


def _ensure_settled_ledger_for_test(
    st_path: Path, st: store.ExecutionStore, ep_id: str, *, mode: str = "LIVE"
) -> Path:
    """Assert coordinator natively emitted settled_ledger.json containing the settled episode."""
    ledger_path = st_path.parent / "settled_ledger.json"
    assert ledger_path.is_file(), f"missing coordinator settled_ledger.json at {ledger_path}"
    doc = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert doc.get("schema") == "astra_exec_settled_ledger@1.0.0"
    matched = [e for e in (doc.get("episodes") or []) if e.get("episode_id") == ep_id]
    assert matched, f"episode {ep_id} missing from {ledger_path}"
    assert str(matched[0].get("mode") or "").upper() == mode.upper()
    return ledger_path


def _new_live_armed_coord(
    base_dir: Path,
    venue: sim.SimulatedDeribitVenue,
    dossier_root: Path,
    *,
    qty_btc: str = "0.2",
    slice_btc: str = "0.2",
) -> tuple[store.ExecutionStore, exec_p2.SimExchangeAdapter, coord_mod.ExecutionCoordinator]:
    base_dir.mkdir(parents=True, exist_ok=True)
    venue.subaccount_id = "sub-live-1"
    st = store.ExecutionStore(base_dir / "exec.sqlite3")
    adp = exec_p2.SimExchangeAdapter(venue)
    if not hasattr(adp, "get_cancel_on_disconnect"):
        adp.get_cancel_on_disconnect = lambda: {"scope": "account", "enabled": False}  # type: ignore[attr-defined]
    coord = coord_mod.ExecutionCoordinator(
        mode="LIVE",
        env_tag="live",
        subaccount_id="sub-live-1",
        store=st,
        adapter=adp,
        status_path=base_dir / "public_status.json",
        dossier_root=dossier_root,
        config=contracts.ExecConfig(initial_qty_btc=D(qty_btc), max_entry_slice_btc=D(slice_btc), tp_enabled=True),
    )
    coord.startup_init(now_ms=venue.server_time_ms)
    coord.handle_capital_policy(
        {"entry_armed": True, "budget_cap_btc": "0.50", "max_qty_btc": qty_btc, "operator": "u7_live"},
        now_ms=venue.server_time_ms,
        run_tick_after=False,
    )
    return st, adp, coord


def test_u7_live_cutover_revoke_unwind_and_once_only_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "k-u7-rev")
    monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(tmp_path / "u7_sh.json"))
    monkeypatch.setenv("ASTRA_PLAYER_EXECUTION_MODE", "LIVE")
    live_ledger = tmp_path / "u7_lv.json"

    slot_0, _exp_ms, spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
    accept_put = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000, require_outside_at_t0=True)
    wb, d_obj, arch, dos, hand_dir, ep_dir, cond, clk, sync_fn, hand_id = _make_real_p5_accept(
        tmp_path / "p5", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="u7rev"
    )
    short_inst, long_inst = str(cond["short_instrument"]), str(cond["long_instrument"])
    venue = _new_venue_from_p5_contract(cond, now_ms=clk[0] + 2_000, spot_usd=spot)
    st, _adp, coord = _new_live_armed_coord(tmp_path / "ex", venue, dos, qty_btc="0.2", slice_btc="0.2")
    st_path = tmp_path / "ex" / "public_status.json"
    try:
        exec_p2._drive(coord, venue, short_inst, long_inst, n=4, dt_ms=50)
        ep = st.get_latest_episode()
        assert ep is not None and ep.phase == contracts.LifecyclePhase.TP_MANAGED
        assert _venue_pos_map(venue) == {short_inst: D("-0.2"), long_inst: D("0.2")}

        # Emit LIVE AI_REVOKE: ZERO SIMULATED_ORDER, SHADOW_ACTION, SHADOW_EXITED, shadow_exit.json, terminal.json, revoke_quote.json
        clk[0] = max(venue.server_time_ms + 5_000, dossier.read(ep_dir / "condition.json")["check_clock"]["first_at_ms"] + 60_000)
        venue.set_server_time(clk[0])
        exec_p2._refresh_books(venue, short_inst, long_inst)
        coord.run_tick(now_ms=venue.server_time_ms)
        rows_rev = _emit_real_p5_sync_open_review(
            wb, d_obj, ep_dir, arch, clk, sync_fn,
            reply_text=REVOKE_REPLY_TEXT,
            exec_status_path=st_path,
            live_budget_path=live_ledger,
        )
        rev_row = next(r for r in rows_rev if isinstance(r.get("hold_review"), dict))
        hr = rev_row["hold_review"]
        assert hr["verdict"] == "REVOKE"
        assert hr["live_revoke_emitted"] is True
        assert hr["shadow_exit_suppressed"] is True
        assert hr["shadow_action"] in {"REVOKE_ALIGNED", "REVOKE_DISCRETIONARY"}
        assert not (hand_dir / "tracking" / "shadow_exit.json").exists()
        assert not (hand_dir / "tracking" / "terminal.json").exists()
        assert not list((ep_dir / "reviews").glob("rev_*/revoke_quote.json"))
        ev_kinds = {dossier.read(p)["kind"] for p in (ep_dir / "events").glob("*.json")}
        assert "AI_REVOKE" in ev_kinds
        assert ev_kinds.isdisjoint({"SIMULATED_ORDER", "SHADOW_ACTION", "SHADOW_EXITED"})

        # Repeated sync_open while unwinding stays in LIVE_REVOKED_EXITING with zero shadow artifacts
        with serving(wb) as wb_url:
            rows_mid = tracking.sync_open(
                d_obj, post(wb_url, wb), check_due=False, archive_root=arch,
                run_review=True, exec_status_path=st_path, live_budget_path=live_ledger,
            )
        assert any(r.get("state") == "LIVE_REVOKED_EXITING" for r in rows_mid)
        assert not (hand_dir / "tracking" / "shadow_exit.json").exists()
        assert not (hand_dir / "tracking" / "terminal.json").exists()

        # Native M1 unwinds TP -> RX -> LX -> CASHFLOW_SETTLED
        exec_p2._drive(coord, venue, short_inst, long_inst, n=10, dt_ms=1_500)
        ep_end = st.get_episode(ep.episode_id)
        assert ep_end is not None and ep_end.phase == contracts.LifecyclePhase.CASHFLOW_SETTLED
        assert ep_end.exit_latched is True and _venue_pos_map(venue) == {}

        _ensure_settled_ledger_for_test(st_path, st, ep.episode_id, mode="LIVE")
        clk[0] = venue.server_time_ms + 2_000
        stop_calls: list[dict[str, Any]] = []
        with serving(wb) as wb_url:
            base_svc = post(wb_url, wb)

            def _spy_svc(action: str, body: dict[str, Any]) -> Any:
                if action == "stop":
                    stop_calls.append(dict(body))
                return base_svc(action, body)

            rows_arch1 = tracking.sync_open(
                d_obj, _spy_svc, check_due=False, archive_root=arch,
                run_review=False, exec_status_path=st_path, live_budget_path=live_ledger,
            )
            live_file = hand_dir / "tracking" / "live_settlement.json"
            assert any(r.get("state") == "LIVE_EXECUTION_ARCHIVED" for r in rows_arch1)
            assert live_file.is_file()
            live_rec = dossier.read(live_file)
            assert live_rec["schema"] == "live_execution_archive@1"
            assert live_rec["exec_episode_id"] == ep.episode_id
            assert live_rec["actual_exit_reason"] == "M1_MECHANICAL_EXIT"
            assert len(stop_calls) == 1

            mgmt_sum = tracking.episode_management_summary(dos, hand_dir.parent.parent.name, hand_id)
            assert mgmt_sum is not None and mgmt_sum["live_execution_archive"]["exec_episode_id"] == ep.episode_id
            arch_ev = dossier.read(ep_dir / "events" / f"live_archive_{ep.episode_id}.json")
            assert arch_ev["kind"] == "LIVE_EXECUTION_ARCHIVED"
            assert arch_ev["body"]["actual_exit_reason"] == "M1_MECHANICAL_EXIT"
            assert "实盘执行归档" in tracking._event_projection(arch_ev)["summary"]

            # Second sync_open is strictly once-only (no duplicate archive writes, no extra stop)
            raw_before = live_file.read_bytes()
            rows_arch2 = tracking.sync_open(
                d_obj, _spy_svc, check_due=False, archive_root=arch,
                run_review=False, exec_status_path=st_path, live_budget_path=live_ledger,
            )
            assert not any(r.get("state") == "LIVE_EXECUTION_ARCHIVED" for r in rows_arch2)
            assert live_file.read_bytes() == raw_before
            assert len(stop_calls) == 1
            assert len(list((ep_dir / "events").glob("live_archive_*.json"))) == 1
    finally:
        st.close()


def test_u7_live_tp_fill_expiry_and_skip_historical_hands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "k-u7-tp")
    monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(tmp_path / "u7_tp_sh.json"))
    monkeypatch.setenv("ASTRA_PLAYER_EXECUTION_MODE", "LIVE")

    slot_0, _exp_ms, spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
    accept_put = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000, require_outside_at_t0=True)

    # Case A: TP fill -> EARLY_FLAT_SETTLED -> once-only archive + historical/unfilled hand skipped
    wb_a, d_a, arch_a, dos_a, hand_a, ep_a, cond_a, clk_a, _sync_a, _hid_a = _make_real_p5_accept(
        tmp_path / "case_tp", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="u7tp"
    )
    short_a, long_a = str(cond_a["short_instrument"]), str(cond_a["long_instrument"])
    venue_a = _new_venue_from_p5_contract(cond_a, now_ms=clk_a[0] + 2_000, spot_usd=spot)
    st_a, _adp_a, coord_a = _new_live_armed_coord(tmp_path / "ex_tp", venue_a, dos_a, qty_btc="0.2", slice_btc="0.2")
    st_path_a = tmp_path / "ex_tp" / "public_status.json"
    try:
        exec_p2._drive(coord_a, venue_a, short_a, long_a, n=4, dt_ms=50)
        ep_row_a = st_a.get_latest_episode()
        assert ep_row_a is not None and ep_row_a.phase == contracts.LifecyclePhase.TP_MANAGED
        tp_cmd = next(c for c in st_a.get_commands(ep_row_a.episode_id) if c.purpose == "TP" and c.status == contracts.CommandStatus.OPEN)
        venue_a.fill_resting_order(tp_cmd.label, D("0.2"), price=tp_cmd.limit_price, liquidity="M")
        exec_p2._drive(coord_a, venue_a, short_a, long_a, n=6, dt_ms=500)
        ep_done_a = st_a.get_episode(ep_row_a.episode_id)
        assert ep_done_a is not None and ep_done_a.terminal_outcome == "EARLY_FLAT_SETTLED"

        _ensure_settled_ledger_for_test(st_path_a, st_a, ep_row_a.episode_id, mode="LIVE")
        clk_a[0] = venue_a.server_time_ms + 1_000
        with serving(wb_a) as wb_url_a:
            rows_a = tracking.sync_open(d_a, post(wb_url_a, wb_a), check_due=False, archive_root=arch_a, exec_status_path=st_path_a)
        assert len([r for r in rows_a if r.get("state") == "LIVE_EXECUTION_ARCHIVED"]) == 1
        ls_a = dossier.read(hand_a / "tracking" / "live_settlement.json")
        assert ls_a["terminal_outcome"] == "EARLY_FLAT_SETTLED"
        assert ls_a["realized_pnl_btc"] == st_a.rebuild_episode_ledger(ep_row_a.episode_id)["accounting"]["episode_total_realized_pnl_btc"]
    finally:
        st_a.close()

    # Case B: Natural expiry settlement -> EXPIRY_SETTLED -> once-only archive
    wb_b, d_b, arch_b, dos_b, hand_b, ep_b, cond_b, clk_b, _sync_b, _hid_b = _make_real_p5_accept(
        tmp_path / "case_exp", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="u7exp"
    )
    short_b, long_b = str(cond_b["short_instrument"]), str(cond_b["long_instrument"])
    venue_b = _new_venue_from_p5_contract(cond_b, now_ms=clk_b[0] + 2_000, spot_usd=spot)
    st_b, _adp_b, coord_b = _new_live_armed_coord(tmp_path / "ex_exp", venue_b, dos_b, qty_btc="0.2", slice_btc="0.2")
    st_path_b = tmp_path / "ex_exp" / "public_status.json"
    try:
        exec_p2._drive(coord_b, venue_b, short_b, long_b, n=4, dt_ms=50)
        ep_row_b = st_b.get_latest_episode()
        assert ep_row_b is not None and ep_row_b.phase == contracts.LifecyclePhase.TP_MANAGED
        venue_b.set_server_time(int(cond_b["expiry_ms"]) + 5_000)
        venue_b.expire_at_settlement(D(str(spot)))
        exec_p2._drive(coord_b, venue_b, short_b, long_b, n=6, dt_ms=1_000)
        ep_done_b = st_b.get_episode(ep_row_b.episode_id)
        assert ep_done_b is not None and ep_done_b.terminal_outcome == "EXPIRY_SETTLED"

        _ensure_settled_ledger_for_test(st_path_b, st_b, ep_row_b.episode_id, mode="LIVE")
        clk_b[0] = venue_b.server_time_ms + 1_000
        with serving(wb_b) as wb_url_b:
            rows_b1 = tracking.sync_open(d_b, post(wb_url_b, wb_b), check_due=False, archive_root=arch_b, exec_status_path=st_path_b)
            rows_b2 = tracking.sync_open(d_b, post(wb_url_b, wb_b), check_due=False, archive_root=arch_b, exec_status_path=st_path_b)
        assert len([r for r in rows_b1 if r.get("state") == "LIVE_EXECUTION_ARCHIVED"]) == 1
        assert rows_b2 == []
        ls_b = dossier.read(hand_b / "tracking" / "live_settlement.json")
        assert ls_b["terminal_outcome"] == "EXPIRY_SETTLED"
        assert not (hand_b / "tracking" / "terminal.json").exists()
    finally:
        st_b.close()

    # Case C: Unfilled / historical hand past 210s fresh window with live_ctx=None is skipped cleanly in LIVE mode
    wb_c, d_c, arch_c, dos_c, hand_c, _ep_c, _cond_c, clk_c, _sync_c, _hid_c = _make_real_p5_accept(
        tmp_path / "case_hist", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="u7hist"
    )
    clk_c[0] += 300_000  # > 210s since decide/link, no live_ctx
    export_calls = []
    with serving(wb_c) as wb_url_c:
        base_c = post(wb_url_c, wb_c)

        def _spy_export(action: str, body: dict[str, Any]) -> Any:
            if action == "export":
                export_calls.append(dict(body))
            return base_c(action, body)

        rows_c = tracking.sync_open(d_c, _spy_export, check_due=True, archive_root=arch_c, run_review=True)
    assert rows_c == []
    assert export_calls == []
    assert not (hand_c / "tracking" / "terminal.json").exists()


@pytest.mark.parametrize(("container", "tail", "should_accept"), [
    ("tag", "", True),
    ("tag", "附注：上方结构化记录仅包含本手合同。", True),
    ("tag", "Reject", False),
    ("tag", "最终结论：Reject", False),
    ("fence", "Accept / Call", False),
], ids=["original", "harmless-control", "bare-reject", "labeled-reject", "fenced-opposite-side"])
def test_real_december_incident_to_coordinator(tmp_path, monkeypatch, container, tail, should_accept):
    import hashlib
    import os
    import shutil

    fixture_dir = os.environ.get("XXPROJECT_P5_INCIDENT_FIXTURE") or str(Path(__file__).resolve().parent / "fixtures" / "dec01_incident_fixture")
    fixture = Path(fixture_dir)
    if not fixture.is_dir():
        pytest.skip("dec01_incident_fixture not found")
    raw = (fixture / "responses/response.full.raw").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == "39b26db4af1cc6a1db40c8c6d53a32f2ba727a77982f6661d631cf8388255dc2"
    exp = dossier.read(fixture / "evidence/expected.json")
    receipt = dossier.read(fixture / "api_calls/reply.json")
    request = dossier.read(fixture / "api_calls/request.json")
    assert receipt["text"].encode() == raw
    attempt = dossier.read(fixture / "responses/attempt.json")
    assert attempt["status"] == "PARSE_FAILED"
    src = dossier.read(fixture / "evidence/source.json")
    clk = [request["requested_at_ms"]]
    slot, expiry, spot = exp["scheduled_at_ms"], exp["expiry_ms"], 58_859.0
    monkeypatch.setattr(p5_e2e, "_nov26_27nov26_chain",
                        lambda: (slot, expiry, spot, src["instruments"], {59_500: 0.34, 61_500: 0.10}))
    wb, arch, dos, _, _, _, _, sync_market = p5_e2e._setup_nov26_workbench_and_archive(
        tmp_path, monkeypatch, clock=clk,
    )
    d = dossier.Dossiers(dos, clock=lambda: clk[0], require_reply_provenance=True)
    dos_dir = d.path(expiry)
    hand = dos_dir / "hands" / exp["hand_id"]
    (hand / "evidence").mkdir(parents=True)
    for name in ("input.md", "identity.json", "source.json"):
        shutil.copyfile(fixture / "evidence" / name, hand / "evidence" / name)
    shutil.copyfile(fixture / "manifest.json", dos_dir / "manifest.json")
    # Exercise the terminal failed production receipt in a separate expired clone.
    past = dossier.Dossiers(tmp_path / "expired-copy", clock=lambda: expiry + M, require_reply_provenance=True)
    past_root = past.path(expiry)
    past_hand = past_root / "hands" / hand.name
    shutil.copytree(hand / "evidence", past_hand / "evidence")
    shutil.copyfile(fixture / "manifest.json", past_root / "manifest.json")
    shutil.copyfile(fixture / "evidence/expected.json", past_hand / "expected.json")
    old_id = attempt["attempt_id"]
    shutil.copytree(fixture / "api_calls", past_hand / "api_calls" / old_id)
    shutil.copytree(fixture / "responses", past_hand / "responses" / old_id)
    saved_attempt = past_hand / "responses" / old_id / "attempt.json"
    before = saved_attempt.read_bytes()
    stopped = tracking._deal_hand(past, past_hand, None, {}, recover_only=True)
    assert stopped["status"] == "REPLY_WINDOW_CLOSED"
    assert saved_attempt.read_bytes() == before
    assert not (past_hand / "decision.json").exists()
    assert not (past_hand / "tracking/request.json").exists()
    historical = review.parse_initial_reply(receipt, request)
    assert historical["contract_validation"]["status"] == "PASSED"
    assert len(historical["lossless_repairs"]) == 2
    plan = dict(exp["plan"], prompt_version=review.P5_NATIVE_TYPES_INITIAL_SYSTEM_PROMPT_VERSION)
    (hand / "expected.json").write_bytes(dossier.encode({**exp, "plan": plan}))
    text = raw.decode()
    if container == "fence":
        text = text.replace("<ANNOTATION_JSON>", "```json").replace("</ANNOTATION_JSON>", "```")
    if tail:
        text = text.rstrip() + "\n" + tail + "\n"
    with serving(wb) as wb_url, p5_e2e._sse_mock_server(
        lambda _i, _b: {"status": 200, "text": text, "finish_reason": "stop"}
    ) as (llm_ep, calls):
        svc = post(wb_url, wb)
        config = {
            "api_key": "local-mock", "model": "fixture", "endpoint": llm_ep, "stream": True,
        }
        result = tracking._deal_hand(d, hand, svc, config)
        saved = list((hand / "responses").glob("*/response.full.raw"))
        assert len(calls) == 1 and len(saved) == 1 and saved[0].read_bytes() == text.encode()
        persisted = dossier.read(saved[0].with_name("attempt.json"))
        if not should_accept:
            assert result["status"] == "PARSE_FAILED", result
            assert persisted["error_code"] == "CONTRACT_VALIDATION_FAILED"
            assert persisted["contract_validation"]["layer1_deterministic"]["blocking_errors"] == [
                "invalid_initial_annotation_json",
            ]
            tracking._deal_hand(d, hand, svc, config)
            tracking.recover_initial(d, svc, llm_config=config, allow_post_window_retry=True)
            assert len(calls) == 1 and saved[0].read_bytes() == text.encode()
            assert not (hand / "decision.json").exists()
            assert not (hand / "tracking/request.json").exists()
            assert not (hand / "tracking/link.json").exists()
            assert not list(dos_dir.glob("episodes/*/condition.json"))
            pair = request["metadata"]["contract_pair"]
            venue = _new_venue_from_p5_contract({**pair["put"], "side": "put"}, now_ms=clk[0], spot_usd=spot)
            st, _adp, coordinator = _new_armed_coord(tmp_path / "exec", venue, dos, qty_btc="0.1", slice_btc="0.1")
            try:
                coordinator.run_tick(now_ms=clk[0])
                assert st.get_latest_episode() is None
                assert not venue.get_order_history()["orders"]
            finally:
                st.close()
            return
        assert result["status"] == "VALID" and result["decision"] == "Accept", result
        assert result["link"]["state"] in {"SHADOW_LOCK_CREATED", "SHADOW_LOCK_EXISTING"}, result
        assert persisted["prompt_version"] == plan["prompt_version"]
        assert persisted["contract_validation"]["status"] == "PASSED"
        tail_repairs = [{"kind": "trailing_text_after_annotation_tag_ignored"}] if tail else []
        assert persisted["contract_validation"]["lossless_repairs"] == tail_repairs + historical["lossless_repairs"]
        assert tracking._deal_hand(d, hand, svc, {}, recover_only=True)["status"] == "ALREADY_DECIDED"
        assert len(calls) == 1 and saved[0].read_bytes() == text.encode()
        link = dossier.read(hand / "tracking/link.json")
        ep = dos_dir / "episodes" / link["origin"]["dossier_episode_id"]
        frozen = dossier.read(ep / "condition.json")
        assert frozen["check_clock"]["interval_ms"] == 300_000
        assert frozen["prompt_version"] == plan["prompt_version"]
        clk[0] = link["recorded_at_ms"] + 10 * M
        sync_market()
        wb.refresh(now_ms=clk[0], record_daily=False)
        index_path = {"index_name": "btc_usd", "expiry_ms": expiry,
                      "points": [[t, spot] for t in range((frozen["entry_at_ms"] // M + 1) * M, clk[0], M)]}
        reval = tracking.revalidate_entry(d, hand, svc, archive_root=arch, index_path=index_path)
        assert reval["state"] == "ENTRY_REVALIDATED", reval
    venue = _new_venue_from_p5_contract(frozen["contract"], now_ms=clk[0], spot_usd=spot)
    st, _adp, coordinator = _new_armed_coord(tmp_path / "exec", venue, dos, qty_btc="0.1", slice_btc="0.1")
    try:
        coordinator.run_tick(now_ms=clk[0])
        assert st.get_latest_episode() is not None, coordinator._last_reject_reason
        assert st.get_latest_episode().hand_id == hand.name
    finally:
        st.close()


@pytest.mark.parametrize(("action", "side", "rule"), [
    ("Accept", "put", "new_entry"), ("Accept", "call", "entry_not_returned"),
    ("Reject", None, None), ("Unknown", None, None),
])
def test_financial_verdict_deal_to_coordinator(tmp_path, monkeypatch, action, side, rule):
    slot, _, spot, _, _ = p5_e2e._nov26_27nov26_chain()
    clk = [slot + 2 * M]
    wb, archive, root, _, _, expiry, _, sync_market = p5_e2e._setup_nov26_workbench_and_archive(
        tmp_path, monkeypatch, clock=clk,
    )
    template = dossier.read(ROOT / "deploy/player_dossier" / "plan.daily_r16.v7_financial_interface.json")
    plan = dict(template, effective_at_ms=slot, plan_id="isolated-slot@107")
    version, current_prompt = review.active_initial_prompt()
    evolved_prompt = current_prompt + "\n以你认为清晰的方式组织分析，不改变金融判断。"
    evolved_version = version + "-isolated-cognitive-change"
    prompt_file = tmp_path / "initial_prompt.json"
    prompt_file.write_text(json.dumps(dict(prompt_version=evolved_version, system_prompt=evolved_prompt),
                                      ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(review, "ACTIVE_INITIAL_PROMPT", prompt_file)
    sync_market()
    wb.refresh(now_ms=clk[0], record_daily=False)
    d = dossier.Dossiers(root, clock=lambda: clk[0], require_reply_provenance=True)
    payload = {"action": action}
    if side:
        uses_ard = side == "call"
        payload.update(action=" Accept ", side=side.title(), depends_on_ard="true" if uses_ard else "false",
                       comparison="所选侧到短腿前留有可观测余量。",
                       condition_plan={"historical_facts": "冻结窗口内回到中轴。",
                                       "accepted_conditions": "承担短暂背离；同源流持续扩大且余量耗尽时复核。",
                                       "invalidation": rule, "confirmation_excerpt": "每小时检查。"})
        payload[side + "_counter"] = "余量已经收窄。"
        if uses_ard:
            payload["condition_plan"].update(ard_responsibility_meaning="Pin 迁移与短腿间余量有关。",
                                             ard_review_on="本期 Pin 向短腿迁移时复核。")
    text = "审计附注。\n<ANNOTATION_JSON>" + json.dumps(payload, ensure_ascii=False) + "</ANNOTATION_JSON>"
    parsed = []
    parse = review.parse_initial_reply

    def count_initial_interpretation(*args, **kwargs):
        parsed.append(1)
        return parse(*args, **kwargs)

    monkeypatch.setattr(review, "parse_initial_reply", count_initial_interpretation)
    with serving(wb) as url, p5_e2e._sse_mock_server(
        lambda *_: {"status": 200, "text": text, "finish_reason": "stop"}
    ) as (endpoint, calls):
        result, = tracking.auto_deal(d, plan, archive, post(url, wb),
                                     llm_config={"api_key": "mock", "model": "fixture", "endpoint": endpoint})
        assert len(calls) == 1 and parsed == [1]
        assert calls[0]["body"]["messages"][0]["content"] == evolved_prompt
        assert result["status"] == "VALID" and result["decision"] == action, result
    hand = d.path(expiry) / "hands" / result["hand_id"]
    saved, attempt, raw = tracking.selected(hand)
    if side == "put":
        folder = hand / "responses" / saved["attempt_id"]
        request = dossier.read(folder / "request.json")
        request["input_profile"] = "legacy_v1"
        bad = d.respond(hand, "conflicting-receipt", "RECEIVED", raw + b"\n", saved["judgment"],
                        requested=attempt["requested_at_ms"], decided=attempt["decided_at_ms"],
                        model=attempt["model"], request_payload=request,
                        condition_plan=dossier.read(folder / "condition_plan.json"))
        assert bad["status"] == "PARSE_FAILED"
        assert d.select(hand) == saved
    assert raw == text.encode() and saved["judgment"]["side"] == side
    if not side:
        assert not (hand / "tracking/request.json").exists()
        persisted = dossier.read(hand / "responses" / saved["attempt_id"] / "request.json")
        empty_selection = json.dumps({"action": action, "side": "N/A", "condition_plan": {}})
        assert review.parse_initial_reply({"text": empty_selection}, persisted)["decision"]["action"] == action
        return
    episode = d.path(expiry) / "episodes" / result["link"]["origin"]["dossier_episode_id"]
    frozen = dossier.read(episode / "condition.json")
    attempt_dir = hand / "responses" / saved["attempt_id"]
    assert (attempt_dir / "response.full.raw").read_bytes() == raw
    request = dossier.read(attempt_dir / "request.json")
    assert request["prompt_version"] == evolved_version and evolved_version not in review.INITIAL_SYSTEM_PROMPTS
    assert request["verdict_interface"] == template["verdict_interface"]
    prompt_file.write_text(json.dumps(dict(prompt_version=version, system_prompt=current_prompt),
                                      ensure_ascii=False), encoding="utf-8")
    native_text = json.dumps(dict(payload, depends_on_ard=uses_ard), ensure_ascii=False)
    native = review.parse_initial_reply({"text": native_text}, request)
    proof, lock_request = tracking.request_proof(hand)
    assert native["decision"] == saved["judgment"]
    assert native["condition_plan"] == lock_request["condition"]
    assert native["lossless_repairs"] == []
    assert attempt["contract_validation"]["lossless_repairs"] == [{
        "kind": "exact_json_scalar_representation", "field": "depends_on_ard",
        "protocol_version": "p5_initial_scalar_repairs@1",
        "original_value": payload["depends_on_ard"], "original_type": "str",
        "normalized_value": uses_ard, "normalized_type": "bool",
    }]
    native_proof = dict(proof, raw=native_text)
    snapshot = {"market": {"reference_price_usd": frozen["entry_index_usd"]}}
    native_frozen = tracking.condition_at_t0(native_proof, native["condition_plan"], snapshot, frozen["entry_at_ms"])
    assert dossier.encode(native_frozen) == dossier.encode(frozen)
    assert ("ard_basis" in frozen) is uses_ard
    manual = d.respond(hand, "manual-verdict", "RECEIVED", raw + b"\n\n", saved["judgment"],
                       requested=attempt["requested_at_ms"], decided=attempt["decided_at_ms"],
                       model=attempt["model"], prompt_version=attempt["prompt_version"],
                       condition_plan=native["condition_plan"])
    assert manual["status"] == "PARSE_FAILED"
    assert "provenance differs" in manual["error"]
    assert d.select(hand) == saved
    assert frozen["confirmation_excerpt"] == dossier.condition.canonical_confirmation_text(frozen["contract"], rule)
    assert frozen["accepted_conditions"] == payload["condition_plan"]["accepted_conditions"]
    assert frozen["require_outside_at_t0"] is True and frozen["check_clock"]["interval_ms"] == 300_000
    contract = frozen["contract"]
    venue = _new_venue_from_p5_contract(contract, now_ms=clk[0], spot_usd=spot)
    st, _, coord = _new_armed_coord(tmp_path / "exec", venue, root, qty_btc="0.1", slice_btc="0.1")
    try:
        exec_p2._drive(coord, venue, contract["short_instrument"], contract["long_instrument"], n=4, dt_ms=50)
        assert st.get_latest_episode().phase == contracts.LifecyclePhase.TP_MANAGED
        assert _venue_pos_map(venue) == {contract["short_instrument"]: D("-0.1"), contract["long_instrument"]: D("0.1")}
    finally:
        st.close()


def test_structured_verdict_fails_closed_on_financial_conflicts(monkeypatch):
    fixture = ROOT / "tests/fixtures/dec01_incident_fixture/api_calls"
    req = dossier.read(fixture / "request.json")
    pair = req["metadata"]["contract_pair"]
    # Same instructions under a different release label are compatible.
    monkeypatch.setitem(review.INITIAL_SYSTEM_PROMPTS, "compatible-alias", review.FINANCIAL_VERDICT_PROMPT)
    request = review.build_initial_request_payload("test", contract_pair=pair, prompt_version="compatible-alias")
    request["expected_prompt_version"] = review.FINANCIAL_VERDICT_PROMPT_VERSION
    with pytest.raises(review.ContractValidationError, match="prompt_version_system_mismatch"):
        review.parse_initial_reply({"text": '{"action":"Reject"}'}, dict(request, messages=[]))

    def parse(text):
        return review.parse_initial_reply({"text": text}, request, frozen_representation=True)["decision"]
    assert parse('{"action":"Unknown"}')["action"] == "Unknown"
    for raw in ('{"action":"Reject","action":"Accept"}', '{"action":"Accept"}',
                '{"action":"Reject","side":"call"}', '{"action":"Accept","side":"put","depends_on_ard":false}',
                '{"action":"Accept"}<ANNOTATION_JSON>{"action":"Reject"}</ANNOTATION_JSON>',
                '<ANNOTATION_JSON>{"action":"Reject"}</ANNOTATION_JSON><ANNOTATION_JSON>{"action":"Accept"}</ANNOTATION_JSON>'):
        with pytest.raises(review.ContractValidationError):
            parse(raw)
    real = dossier.read(fixture / "reply.json")
    _, annotation = review._split_tagged_json(real["text"], "ANNOTATION_JSON")
    historical = review.parse_initial_reply(real, req)
    selected = historical["decision"]["side"]
    financial = dict(annotation, action="Accept", side=selected)
    normalized = parse(json.dumps(financial))
    assert normalized[selected + "_counter"] == historical["decision"][selected + "_counter"]
    missing_ard = {k: v for k, v in financial.items() if k != "depends_on_ard"}
    for invalid in (missing_ard, *(dict(financial, depends_on_ard=v) for v in (None, 0, 1, "yes", "TRUE", [], {}))):
        with pytest.raises(review.ContractValidationError, match="Accept requires depends_on_ard"):
            parse(json.dumps(invalid))
    for missing in ("accepted_conditions", "historical_facts", "invalidation"):
        plan = dict(financial["condition_plan"])
        del plan[missing]
        with pytest.raises(review.ContractValidationError):
            parse(json.dumps(dict(financial, condition_plan=plan)))
    with pytest.raises(review.ContractValidationError):
        parse(json.dumps(dict(financial, depends_on_ard="true", condition_plan={
            k: v for k, v in financial["condition_plan"].items() if not k.startswith("ard_")
        })))
    with pytest.raises(review.ContractValidationError):
        review.parse_initial_reply({"text": json.dumps(financial)}, request,
                                   contracts={s: c for s, c in pair.items() if s != selected})


@pytest.mark.parametrize(("label", "side", "request_hash", "reply_hash"), [
    ("sample-1", "call", "5d2c1ee3387a8239aa3dc198f34852f8b2b929115b11e27bb0d5fa064ad5708f",
     "3d2d5b4b75f35e7735ab3f9c48763d59ecb77a9295a26df2a99a7ce3db74c483"),
    ("sample-2", "put", "5fb91f592681bc2015f9063f7ec7d56c5d175e6f42821231474613139e81d2f4",
     "c49a2f88ce5a17d2201be1333b66d7eec7a088b5914a1eeb789bd72de4a260dd"),
])
@pytest.mark.parametrize("expression", ["original", "equivalent", "fresh"])
def test_original_financial_incidents_through_workbench_and_simulated_fills(
    tmp_path, monkeypatch, label, side, request_hash, reply_hash, expression,
):
    _run_frozen_reply_simulation(tmp_path, monkeypatch, label, side, request_hash, reply_hash, expression)


def test_v205_provider_receipt_with_ard_dependence(tmp_path, monkeypatch):
    _run_frozen_reply_simulation(
        tmp_path, monkeypatch, "sample-1", "call",
        "59d4730fabddff954dc49821ba6aeb9d7149388e489a57cbbef7dc2a44e9fbf3",
        "94c94db9fc2d68c0eeabb8234bc5a400269077da3576fa228de8868714253a15", "v205",
    )


def _run_frozen_reply_simulation(tmp_path, monkeypatch, label, side, request_hash, reply_hash, expression):
    import gzip

    from test_astra_workbench_v20 import make_workbench, native_gate, option_meta, write_fmz
    from tools import astra_underwriting_public_quote_v20 as public_quote

    fixture = ROOT / "tests" / "fixtures" / "financial_verdict_incidents" / label
    v205 = expression == "v205"
    fresh = expression in ("fresh", "v205")
    if expression == "fresh":
        request_hash, reply_hash = {
            "sample-1": ("602ff9710243c5af4bc90278b11e41fde0a05860c38a2243b954c5e5d0276f1a",
                         "c7f873cfec5ed58da3e3e52dcfde4f6731938af0036275515032f268e1c89d35"),
            "sample-2": ("1e44bb8b429b2f239c70fd79a9ac93a63533be940b1474ae69abb1b0dc64aca4",
                         "8ca7b12c2d54cfe70cd4b95e1dbbf45927864bf74bfeecfbfff2cf579038691e"),
        }[label]
    prefix = "v205_" if v205 else "fresh_" if fresh else ""
    request_bytes = (fixture / f"{prefix}request.json").read_bytes()
    reply_bytes = (fixture / f"{prefix}reply.json").read_bytes()
    assert dossier.sha(request_bytes) == request_hash
    assert dossier.sha(reply_bytes) == reply_hash
    original = json.loads(request_bytes)
    reply = json.loads(reply_bytes)
    review.verify_financial_request(original)
    if not fresh:
        assert reply["request_body"]["messages"] == original["messages"]
        assert reply["request_body"]["model"] == original["model"]
    assert reply["http_status"] == 200 and reply["finish_reason"] == "stop"
    original_result = review.parse_initial_reply(reply, original)
    assert (original_result["decision"]["action"], original_result["decision"]["side"]) == ("Accept", side)
    body = review._strip_code_fence(reply["text"].strip())
    raw_verdict = json.loads(body) if body.startswith("{") else review._split_tagged_json(body, "ANNOTATION_JSON")[1]
    original_terms = raw_verdict["condition_plan"]
    assert original_result["condition_plan"]["invalidation"] == "new_entry"
    assert original_result["condition_plan"]["check_interval_ms"] == 300_000
    if fresh:
        assert json.loads(original_result["condition_plan"]["accepted_conditions"]) == original_terms["accepted_conditions"]
        assert json.loads(original_result["condition_plan"]["historical_facts"]) == raw_verdict["historical_facts"]
        assert original_result["decision"][side + "_counter"]
    elif side == "call":
        for key in ("historical_facts", "accepted_conditions"):
            assert original_result["condition_plan"][key] == "\n".join(original_terms[key])
    else:
        assert original_terms["invalidation"]["type"] == "new_entry"

    # The original reply remains byte-for-byte untouched. An isolated receipt is bound
    # to the original frozen input and candidates, with a simulated quote and clock.
    frozen_hand = json.loads(gzip.decompress((fixture / "frozen_hand.json.gz").read_bytes()))
    receipt, expected, source = (frozen_hand[key] for key in ("receipt", "expected", "source"))
    if v205:
        source.update(json.loads(gzip.decompress((fixture / "v205_ard_evidence.json.gz").read_bytes())))
        assert original_result["decision"]["depends_on_ard"] is True
    expiry, slot = expected["expiry_ms"], expected["scheduled_at_ms"]
    now = [receipt["hand_frozen_at_ms"] + 1_001]
    wb, snapshots = make_workbench(tmp_path / "workbench", api_key=None, clock=lambda: now[0])
    wb.config.shadow_experiment = True
    wb.config.shadow_dossier_root = tmp_path / "dossiers"
    wb.config.shadow_service_token = "fixture-service-token"
    wb.config.expiry_gamma_enabled = False
    write_fmz(snapshots, native_gate(ts=now[0] - 1_000), now=now[0])
    d = dossier.Dossiers(wb.config.shadow_dossier_root, clock=lambda: now[0], require_reply_provenance=True)
    plan = dossier.read(ROOT / "deploy" / "player_dossier" / "plan.daily_r16.v7_financial_interface.json")
    hand = d.expect(expiry, "SCHEDULED", plan=dict(plan, effective_at_ms=slot), slot=slot)
    md = frozen_hand["input"].encode("utf-8")
    assert dossier.sha(md) == receipt["input_sha256"]
    source_bytes = dossier.encode(source)
    dossier.publish(hand / "evidence", {
        "input.md": md, "source.json": source_bytes,
        "identity.json": dossier.encode(dict(receipt, source_sha256=dossier.sha(source_bytes))),
    })
    pair = dossier.hand_contract_pair(hand)
    candidate = pair[side]
    spot = next(card["index_usd"] for card in source["cards"] if card["side"] == side)

    # Simulate only public quote transport. The Workbench builds and locks the actual
    # historical legs through HTTP using its regular request proof and t0 checks.
    metas = {}
    for leg in ("short", "long"):
        name = candidate[f"{leg}_instrument"]
        metas[name] = dict(option_meta(name, side, candidate[f"{leg}_strike_usd"]), expiration_timestamp=expiry)

    def quote_capture(short, long, qty, *, now_ms, **_kwargs):
        def fetch(method, params):
            name = params["instrument_name"]
            if method == "public/get_instrument":
                return metas[name]
            bid = 0.010 if name == short else 0.001
            return dict(instrument_name=name, state="open", timestamp=now_ms, index_price=spot,
                        bids=[[bid, 1.0]], asks=[[bid + 0.001, 1.0]])
        return public_quote.capture_candidate(short, long, qty, transport=fetch, clock_ms=lambda: now_ms)

    wb.quote_capture = quote_capture
    monkeypatch.setattr(review, "active_initial_prompt", lambda: (
        original["prompt_version"], original["messages"][0]["content"],
    ))
    attempt = "original-deepseek-verdict"

    def make_receipt(name, candidates=None, hand_id=None):
        return review.build_initial_request_payload(
            md.decode("utf-8"), contract_pair=pair if candidates is None else candidates,
            model=original["model"], verdict_interface=plan["verdict_interface"],
            packet_hash=receipt["input_sha256"], requested_at_ms=now[0] - 100,
            metadata={"initial_context": {"dossier_id": hand.parent.parent.name,
                                          "hand_id": hand.name if hand_id is None else hand_id, "attempt_id": name}},
        )

    if fresh and side == "put":
        expected_path = hand / "expected.json"
        pre_v205 = dossier.read(expected_path)
        pre_v205.pop("verdict_seal")
        expected_path.write_bytes(dossier.encode(pre_v205))

    request = make_receipt(attempt)
    assert request["messages"] == original["messages"]
    raw = reply["text"].encode("utf-8")
    if expression == "equivalent":
        terms = dict(original_terms)
        for field in ("historical_facts", "accepted_conditions"):
            value = terms[field]
            terms[field] = "\n".join(value) if isinstance(value, list) else [value]
        terms.pop("invalidation")
        variant = dict(raw_verdict, condition_plan=terms, depends_on_ard="false",
                       M1={"choice": "new_entry"} if side == "call" else "new_entry",
                       comparison=[raw_verdict["comparison"]])
        terms["counterevidence"] = variant.pop(side + "_counter")
        raw = json.dumps(variant, ensure_ascii=False).encode("utf-8")
        converted = review.parse_initial_reply({"text": raw.decode("utf-8")}, dict(request))
        assert converted["decision"] == original_result["decision"]
        assert converted["condition_plan"] == original_result["condition_plan"]

        absent = {key: value for key, value in variant.items() if key != "comparison"}
        absent = dict(absent, condition_plan={key: value for key, value in terms.items() if key != "historical_facts"})
        structured_c = {"持续条件": original_result["condition_plan"]["accepted_conditions"]}
        absent["condition_plan"]["accepted_conditions"] = structured_c
        optional = review.parse_initial_reply({"text": json.dumps(absent)}, dict(request))
        assert optional["decision"]["side"] == side and "comparison" not in optional["decision"]
        assert json.loads(optional["condition_plan"]["accepted_conditions"]) == structured_c
        assert str(candidate["short_strike_usd"]) in optional["condition_plan"]["historical_facts"]
        extra_c = "同源现货失衡持续时核查原承保条件。"
        merged = review.parse_initial_reply({"text": json.dumps(dict(absent, accepted_conditions=extra_c))}, dict(request))
        assert merged["condition_plan"]["accepted_conditions"] == optional["condition_plan"]["accepted_conditions"] + "\n" + extra_c
        other_side = "put" if side == "call" else "call"
        wrong_counter = dict(absent, condition_plan=dict(absent["condition_plan"],
                             counterevidence={"side": other_side, "evidence": "反证属于另一侧"}))
        with pytest.raises(review.ContractValidationError, match="missing selected counterevidence"):
            review.parse_initial_reply({"text": json.dumps(wrong_counter)}, dict(request))
        for bad_c in ("未提供", ["N/A", None], {"value": False}):
            absent["condition_plan"]["accepted_conditions"] = bad_c
            with pytest.raises(review.ContractValidationError, match="missing condition_plan.accepted_conditions"):
                review.parse_initial_reply({"text": json.dumps(absent)}, dict(request))
        absent["condition_plan"]["accepted_conditions"] = structured_c
        absent["condition_plan"]["depends_on_ard"] = True
        with pytest.raises(review.ContractValidationError, match="conflicting ARD dependence"):
            review.parse_initial_reply({"text": json.dumps(absent)}, dict(request))
        del absent["condition_plan"]["depends_on_ard"]
        absent["condition_plan"].update(invalidation={"type": "new_entry", "mode": "entry_not_returned"})
        with pytest.raises(review.ContractValidationError, match="conflicting M1 selections"):
            review.parse_initial_reply({"text": json.dumps(absent)}, dict(request))

    for name, bad_request in (
        ("wrong-hand", make_receipt("wrong-hand", hand_id="hand_different")),
        ("wrong-candidate", make_receipt("wrong-candidate", candidates={
            **pair, side: dict(candidate, short_instrument="different-frozen-instrument"),
        })),
        ("wrong-interface", dict(make_receipt("wrong-interface"), verdict_interface="future@999")),
    ):
        rejected = d.respond(hand, name, "RECEIVED", raw, request_payload=bad_request,
                             model=reply["model"], requested=now[0] - 100, decided=now[0])
        assert rejected["status"] == "PARSE_FAILED", rejected
    assert d.select(hand) is None
    def normalize_once(*args, **kwargs):
        seen.append(1)
        return parse(*args, **kwargs)

    parse, seen = review.parse_initial_reply, []
    monkeypatch.setattr(review, "parse_initial_reply", normalize_once)
    if fresh:
        call = hand / "api_calls" / attempt
        dossier.publish(call, {"request.json": dossier.encode(review.sanitize_model_request(request)),
                               "reply.json": dossier.encode(dict(reply, decided_at_ms=now[0]))})
        if side == "call":
            publish = dossier.publish

            def interrupted(folder, files):
                if folder == hand / "responses" / attempt:
                    raise OSError("interrupted before publishing")
                return publish(folder, files)

            with monkeypatch.context() as crash:
                crash.setattr(dossier, "publish", interrupted)
                with pytest.raises(OSError, match="interrupted"):
                    tracking._reconcile_unfinished_initial_calls(d, hand)
            assert not (hand / "decision.json").exists()
            assert not (hand / "responses" / attempt).exists()
            seen.clear()
        selected, = tracking._reconcile_unfinished_initial_calls(d, hand)
    else:
        selected = d.respond(hand, attempt, "RECEIVED", raw, request_payload=request, full_raw=raw,
                             model=reply["model"], requested=now[0] - 100, decided=now[0])
    assert seen == [1]
    assert selected["status"] == "VALID", selected["error"]
    assert selected["judgment"] == original_result["decision"]
    assert selected["parser"] == dossier.VERDICT_SEAL
    decision_path = hand / "decision.json"
    saved_projection = decision_path.read_bytes()
    decision_path.unlink()  # Restart after atomic attempt publication and before projection.
    def parser_unavailable(*_args, **_kwargs):
        pytest.fail("committed verdict must never be reinterpreted")
    for name in ("parse_initial_reply", "financial_verdict", "bind_financial_plan"):
        monkeypatch.setattr(review, name, parser_unavailable)
    monkeypatch.setattr(dossier, "parse", parser_unavailable)
    monkeypatch.setattr(review, "active_initial_prompt", lambda: ("post-freeze-cognitive-edit", "New cognitive text."))
    d = dossier.Dossiers(d.root, clock=lambda: now[0], require_reply_provenance=True)
    assert tracking._reconcile_unfinished_initial_calls(d, hand) == []
    assert d.select(hand)["judgment"] == original_result["decision"]
    assert decision_path.read_bytes() == saved_projection
    late_name = "receipt-after-commit"
    late = d.respond(hand, late_name, "RECEIVED", raw, request_payload=make_receipt(late_name), full_raw=raw,
                     model=reply["model"], requested=now[0] - 100, decided=now[0])
    assert late["status"] == "LATE" and late["error"] == "verdict_already_selected"
    wb, _ = make_workbench(tmp_path / "workbench", api_key=None, clock=lambda: now[0])
    wb.config.shadow_experiment = True
    wb.config.shadow_dossier_root = d.root
    wb.config.shadow_service_token = "fixture-service-token"
    wb.config.expiry_gamma_enabled = False
    wb.quote_capture = quote_capture
    position_plan = original_result["condition_plan"]
    with serving(wb) as base:
        service = post(base, wb)
        link = tracking._link_with_fresh_quote(d, hand, service, position_plan)
        assert link["state"] == "SHADOW_LOCK_CREATED", link
        assert tracking._link_with_fresh_quote(d, hand, service, position_plan) == link
    episode = d.path(expiry) / "episodes" / link["origin"]["dossier_episode_id"]
    condition = dossier.read(episode / "condition.json")
    assert condition["contract"] == tracking.contract_fields(candidate)
    assert condition["accepted_conditions"] == position_plan["accepted_conditions"]
    assert condition["invalidation"] == "new_entry"
    assert condition["check_clock"]["interval_ms"] == 300_000
    if v205:
        assert condition["ard_basis"]["responsibility_meaning"] == position_plan["ard_responsibility_meaning"]
        assert condition["ard_basis"]["review_on"] == position_plan["ard_review_on"]
    if expression == "original" and side == "call":
        plan_path = hand / "responses" / attempt / "condition_plan.json"
        canonical_bytes = plan_path.read_bytes()
        plan_path.write_bytes(dossier.encode(dict(position_plan, accepted_conditions="Changed after lock.")))
        blocked_venue = _new_venue_from_p5_contract(condition["contract"], now_ms=now[0], spot_usd=spot)
        blocked_store, _, blocked_coord = _new_armed_coord(
            tmp_path / "blocked-exec", blocked_venue, d.root, qty_btc="0.1", slice_btc="0.1",
        )
        try:
            exec_p2._drive(blocked_coord, blocked_venue, candidate["short_instrument"], candidate["long_instrument"],
                           n=4, dt_ms=50)
            assert blocked_store.get_latest_episode() is None
            assert _venue_pos_map(blocked_venue) == {}
        finally:
            blocked_store.close()
            plan_path.write_bytes(canonical_bytes)
    venue = _new_venue_from_p5_contract(condition["contract"], now_ms=now[0], spot_usd=spot)
    st, _, coord = _new_armed_coord(tmp_path / "exec", venue, d.root, qty_btc="0.1", slice_btc="0.1")
    try:
        exec_p2._drive(coord, venue, candidate["short_instrument"], candidate["long_instrument"], n=4, dt_ms=50)
        live = st.get_latest_episode()
        assert live is not None and live.phase == contracts.LifecyclePhase.TP_MANAGED, coord._last_reject_reason
        assert _venue_pos_map(venue) == {candidate["short_instrument"]: D("-0.1"), candidate["long_instrument"]: D("0.1")}
    finally:
        st.close()

    saved_path = hand / "responses" / attempt / "response.raw"
    saved_path.write_bytes(raw + b" ")
    with pytest.raises(tracking.Blocked, match="reply_identity_mismatch"):
        tracking.accepted(hand)
    saved_path.write_bytes(raw)
    attempt_path = saved_path.with_name("attempt.json")
    for path, change in (
        (saved_path.with_name("condition_plan.json"), lambda obj: dict(obj, accepted_conditions="Changed.")),
        (saved_path.with_name("request.json"), lambda obj: dict(obj, requested_at_ms=1)),
        (decision_path, lambda obj: dict(obj, judgment=dict(obj["judgment"], side="wrong"))),
    ):
        saved = path.read_bytes()
        path.write_bytes(dossier.encode(change(json.loads(saved))))
        with pytest.raises(tracking.Blocked, match="integrity_mismatch|identity_mismatch"):
            tracking.accepted(hand)
        path.write_bytes(saved)

    # Altering both verdict projections or deleting the seal must still fail closed.
    archived = attempt_path.read_bytes()
    corrupted = json.loads(archived)
    corrupted["judgment"][side + "_counter"] = "changed in both copies"
    attempt_path.write_bytes(dossier.encode(corrupted))
    decision_path.write_bytes(dossier.encode(dossier.decision_projection(corrupted)))
    with pytest.raises(tracking.Blocked, match="frozen_verdict_integrity_mismatch"):
        tracking.accepted(hand)
    corrupted.pop("verdict_sha256")
    corrupted["parser"] = "financial-verdict@1"
    attempt_path.write_bytes(dossier.encode(corrupted))
    decision_path.write_bytes(dossier.encode(dossier.decision_projection(corrupted)))
    with pytest.raises(tracking.Blocked, match="frozen_verdict_integrity_mismatch"):
        tracking.accepted(hand)
    attempt_path.write_bytes(archived)
    decision_path.write_bytes(saved_projection)
    assert tracking.accepted(hand)["decision"]["judgment"] == original_result["decision"]


@pytest.mark.parametrize(("first_reply", "classification", "attempts"), [
    ({"text": '{"action":', "finish_reason": "length"}, "OUTPUT_TRUNCATED", 2),
    ({"text": '{"action":', "finish_reason": "stop"}, "CONTRACT_VALIDATION_FAILED", 1),
    ({"text": '{"action":"Accept","side":"put","depends_on_ard":false,"M1":"new_entry",'
              '"put_counter":"价格接近短腿","condition_plan":{"M1":"entry_not_returned",'
              '"accepted_conditions":"留存足够余量"}}', "finish_reason": "length"}, "CONTRACT_VALIDATION_FAILED", 1),
    ({"text": '{"action":"Reject","condition_plan":{"side":"put","M1":"new_entry"}}',
      "finish_reason": "length"}, None, 1),
    ({"text": '{"action":"Unknown","analysis":{"call":"等待确认"}}', "finish_reason": "stop"}, None, 1),
    ({"status": 502}, None, 1),
    ({"status": 429, "retry_after": "0"}, None, 2),
])
def test_financial_verdict_retries_only_confirmed_recoverable_delivery(tmp_path, monkeypatch, first_reply,
                                                                classification, attempts):
    slot, _, _, _, _ = p5_e2e._nov26_27nov26_chain()
    now = [slot + 2 * M]
    wb, archive, root, _, _, expiry, _, sync_market = p5_e2e._setup_nov26_workbench_and_archive(
        tmp_path, monkeypatch, clock=now,
    )
    plan = dossier.read(ROOT / "deploy/player_dossier" / "plan.daily_r16.v7_financial_interface.json")
    plan = dict(plan, effective_at_ms=slot, plan_id="isolated-verdict-retry")
    sync_market()
    wb.refresh(now_ms=now[0], record_daily=False)
    d = dossier.Dossiers(root, clock=lambda: now[0], require_reply_provenance=True)
    with serving(wb) as url, p5_e2e._sse_mock_server(
        lambda idx, _: first_reply if idx == 0 else {"text": '{"action":"Reject"}'}
    ) as (endpoint, calls):
        service = post(url, wb)
        cfg = {"api_key": "mock", "model": "fixture", "endpoint": endpoint, "max_initial_attempts": 2}
        first, = tracking.auto_deal(d, plan, archive, service, llm_config=cfg)
        hand = d.path(expiry) / "hands" / first["hand_id"]
        first_attempt = dossier.read(dossier.attempts(hand)[0])
        assert first_attempt.get("error_code") == classification
        for _ in range(2):
            now[0] += 5_000
            tracking._deal_hand(d, hand, service, tracking._llm_settings(cfg))
        assert len(calls) == attempts
        if attempts == 2:
            assert tracking.selected(hand)[0]["judgment"]["action"] == "Reject"
        assert not (hand / "tracking/request.json").exists()

    attempt = first_attempt
    if classification == "OUTPUT_TRUNCATED":
        for maximum, window, recover in ((1, 60_000, False), (2, 44_000, False), (2, 60_000, True)):
            assert not tracking._initial_retry_decision(
                hand, [attempt], now_ms=now[0], deadline_ms=now[0] + window,
                max_attempts=maximum, recover_only=recover,
            )["can_retry"]

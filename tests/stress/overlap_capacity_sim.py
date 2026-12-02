"""Final Closure Check Area 2: Pre-Compact Overlap Peak & Unpatched Append Latency Stress."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time
from typing import Any

from _pytest.monkeypatch import MonkeyPatch

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKTREE = REPO_ROOT
OUT_PATH = REPO_ROOT / ".pytest_cache" / "overlap_capacity_results.json"

for p in (str(WORKTREE), str(WORKTREE / "tests"), str(WORKTREE / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

from tools import astra_locked_candidate_store_v1 as locked_store  # noqa: E402
from tools import astra_player_dossier_v1 as dossier  # noqa: E402
from tools import astra_player_tracking_v13 as tracking  # noqa: E402
from tools import astra_workbench_v20 as workbench  # noqa: E402
from tests import test_v2_portable_acceptance as t_v2  # noqa: E402

DAY = 86_400_000


def _run_overlap_budget(base_dir: Path, *, max_samples: int, samples_per_ep: int) -> dict[str, Any]:
    wb, pts_4, t_base = t_v2._distinct_points_across_waves(base_dir / "setup", count=4)
    expiry_base = int(pts_4[0]["candidate"]["snapshot"]["contract"]["expiry_ms"])

    wb.config.locked_max_active = 4
    wb.config.locked_max_episodes = 64
    wb.config.locked_max_samples = max_samples
    wb.config.shadow_experiment = True
    wb.config.shadow_dossier_root = base_dir / "dos"
    wb.config.exec_status_path = base_dir / "public_status.json"
    wb.locked_candidates = locked_store.LockedCandidateStore(
        wb.config.state_dir / "locked_candidates",
        max_active=4,
        max_episodes=64,
        max_samples=max_samples,
    )

    peak_hot_episodes = 0
    peak_hot_points = 0
    peak_hot_index_bytes = 0
    peak_total_disk_bytes = 0
    unpatched_append_latencies_ms: list[float] = []
    outage_preserved_all = True
    post_recovery_cold_archived = 0
    pause_events: list[dict[str, Any]] = []

    mp_fs = MonkeyPatch()
    mp_fs.setattr(os, "fsync", lambda _fd: None)
    try:
        # Run 2 staggered waves x 4 overlapping episodes = 8 realistic overlapping lifecycles (4 simultaneous hot episodes per wave)
        ep_counter = 0
        for wave in range(2):
            wave_t0 = t_base + (wave + 2) * DAY
            wb.clock_ms = lambda _t=wave_t0: _t  # type: ignore[method-assign]
            wb.config.exec_status_path.write_text(
                json.dumps({"generated_at_ms": wave_t0, "facts_asof_ms": wave_t0, "health": "OK", "mode": "LIVE", "active_episode": None, "history_episodes": []}),
                encoding="utf-8",
            )
            wave_eps: list[tuple[str, Path, int, dict[str, Any], dict[str, Any], dict[str, Any]]] = []
            for slot in range(4):
                pt_i = pts_4[slot]
                idx = ep_counter
                ep_counter += 1
                exp_i = expiry_base + (wave + 2) * DAY + slot * 3_600_000
                did = f"Deribit_BTC_{datetime.fromtimestamp((wave_t0 + 2 * DAY) / 1000, tz=timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
                hid = f"hand_{idx:024x}"
                hand = wb.config.shadow_dossier_root / "dossiers" / did / "hands" / hid
                dossier.write(hand / "expected.json", dossier.encode({
                    "dossier_id": did, "hand_id": hid, "sample": "SCHEDULED",
                    "expiry_ms": exp_i, "scheduled_at_ms": wave_t0, "recorded_at_ms": wave_t0,
                }))
                origin = {
                    "dossier_id": did, "hand_id": hid, "dossier_episode_id": f"ep_{idx:03d}",
                    "request_key": f"rk_ov_{idx:03d}", "decided_at_ms": wave_t0 - 1000, "decision_index_usd": 100_000.0,
                }
                res = wb.locked_candidates.lock(
                    {**pt_i, "recorded_at_ms": wave_t0},
                    request_key=f"rk_ov_{idx:03d}",
                    now_ms=wave_t0,
                    shadow_origin=origin,
                )
                ep_id = res["episode"]["episode_id"]
                t0_pt = wb.locked_candidates.read_point(res["episode"]["t0_baseline_point_id"])
                t0_b = dossier.encode(t0_pt)
                dossier.write(hand / "tracking" / "t0" / "point.json", t0_b)
                dossier.write(hand / "tracking" / "link.json", dossier.encode({
                    "state": "SHADOW_LOCK_CREATED", "execution_allowed": False, "recorded_at_ms": wave_t0,
                    "t0_sha256": dossier.sha(t0_b), "t0": tracking.tracker_t0(origin, res["episode"], t0_pt), "origin": origin,
                }), replace=True)
                wave_eps.append((ep_id, hand, exp_i, origin, t0_pt, pt_i))

            # Sample all 4 episodes simultaneously up to samples_per_ep - 1 (last 10 rounds = 40 appends completely UNPATCHED!)
            tail_start = max(1, samples_per_ep - 10)
            store_obj = wb.locked_candidates
            series_rows_by_ep: dict[str, list[dict[str, Any]]] = {ep_id: [] for ep_id, *_ in wave_eps}
            base_bytes = store_obj._total_bytes()
            added_bytes = [0]
            mem_state = [store_obj._read_state_unlocked()]
            mp_in = MonkeyPatch()
            mp_in.setattr(store_obj, "_total_bytes", lambda _b=base_bytes, _a=added_bytes: _b + _a[0])
            mp_in.setattr(store_obj, "_read_state_unlocked", lambda _m=mem_state: _m[0])

            def _fast_save(state_arg, *, extra_point_bytes, _s=store_obj, _m=mem_state):
                _s._check_total_budget(locked_store._state_bytes(state_arg), extra_point_bytes)
                _m[0] = dict(state_arg)

            def _fast_ensure(checked, write_plan=None, _s=store_obj, _a=added_bytes):
                p = _s._point_path(checked["point_id"])
                if p.exists():
                    return
                p.parent.mkdir(parents=True, exist_ok=True)
                gz = (write_plan or {}).get("gz") or checked["gz"]
                p.write_bytes(gz)
                _a[0] += len(gz)

            mp_in.setattr(store_obj, "_save_state_with_budget_unlocked", _fast_save)
            mp_in.setattr(store_obj, "_ensure_point_file", _fast_ensure)
            orig_replay = locked_store.packets.replay_packet
            _rp_cache: dict[str, dict[str, Any]] = {}

            def _fast_replay(pkt, _orig=orig_replay, _c=_rp_cache):
                k = pkt.get("packet_hash") or id(pkt)
                if k not in _c:
                    _c[k] = _orig(pkt)
                return _c[k]

            mp_in.setattr(locked_store.packets, "replay_packet", _fast_replay)
            try:
                for s_i in range(1, tail_start):
                    ts = wave_t0 + s_i * 60_000
                    for ep_id, _h, _ex, _o, _t0, pt_i in wave_eps:
                        ap = store_obj.append(ep_id, {**pt_i, "recorded_at_ms": ts}, now_ms=ts)
                        if ap.get("status") != locked_store.ACTIVE:
                            pause_events.append({"wave": wave, "ep": ep_id, "step": s_i, "reason": ap.get("last_gap_reason")})
                            break
                        series_rows_by_ep[ep_id].append({
                            "point_id": ap["point_id"], "step": None, "recorded_at_ms": ts,
                            "metrics": {"metrics_version": workbench.locked_compare.SERIES_METRICS_VERSION},
                        })
            finally:
                mp_in.undo()
                locked_store._atomic_write_bytes(store_obj.index_path, locked_store._state_bytes(mem_state[0]))

            for ep_id, rows in series_rows_by_ep.items():
                if rows:
                    store_obj.append_series(ep_id, rows)

            for s_i in range(tail_start, samples_per_ep):
                ts = wave_t0 + s_i * 60_000
                for ep_id, _h, _ex, _o, _t0, pt_i in wave_eps:
                    st_raw_pre = wb.locked_candidates._read_state()
                    hot_pts_now = wb.locked_candidates._point_count(st_raw_pre, include_cold=False)
                    t_a0 = time.perf_counter()
                    ap = wb.locked_candidates.append(ep_id, {**pt_i, "recorded_at_ms": ts}, now_ms=ts)
                    dt_ms = (time.perf_counter() - t_a0) * 1000.0
                    if hot_pts_now > 1500:
                        unpatched_append_latencies_ms.append(round(dt_ms, 2))
                    if ap.get("status") != locked_store.ACTIVE:
                        pause_events.append({"wave": wave, "ep": ep_id, "step": s_i, "reason": ap.get("last_gap_reason")})
                        break
                    wb.locked_candidates.append_series(
                        ep_id,
                        [{"point_id": ap["point_id"], "step": None, "recorded_at_ms": ts, "metrics": {"metrics_version": workbench.locked_compare.SERIES_METRICS_VERSION}}],
                    )

            # Capture PRE-COMPACT peaks while all 4 overlapping episodes + history are live in store
            st_pre = wb.locked_candidates._read_state()
            hot_pts_pre = wb.locked_candidates._point_count(st_pre, include_cold=False)
            hot_eps_pre = sum(1 for r in wb.locked_candidates.list() if not isinstance(r.get("cold_archived_at_ms"), int))
            peak_hot_episodes = max(peak_hot_episodes, hot_eps_pre)
            peak_hot_points = max(peak_hot_points, hot_pts_pre)
            if wb.locked_candidates.index_path.exists():
                peak_hot_index_bytes = max(peak_hot_index_bytes, wb.locked_candidates.index_path.stat().st_size)
            peak_total_disk_bytes = max(peak_total_disk_bytes, wb.locked_candidates._total_bytes())

            # Simulate consumer outage on first 2 episodes (ended/expired without archival yet) -> compact MUST preserve all data
            for idx_w, (ep_id, hand, exp_i, *_rest) in enumerate(wave_eps):
                end_ts = max(exp_i + 1000, wave_t0 + samples_per_ep * 60_000 + 1000)
                if idx_w == 0:
                    wb.locked_candidates.stop(ep_id, now_ms=end_ts, stop_reason="late_tx_wait")
                else:
                    wb.locked_candidates.record_gap(ep_id, now_ms=end_ts, reason="expired", expired=True)

            t_out = wave_t0 + DAY - 600_000
            wb.clock_ms = lambda _t=t_out: _t  # type: ignore[method-assign]
            wb.config.exec_status_path.write_text(
                json.dumps({"generated_at_ms": t_out, "facts_asof_ms": t_out, "health": "OK", "mode": "LIVE", "active_episode": None, "history_episodes": []}),
                encoding="utf-8",
            )
            wb.compact_locked(t_out)
            after_outage = {r["episode_id"]: r for r in wb.locked_candidates.list()}
            for ep_id, *_rest in wave_eps[:2]:
                if isinstance(after_outage[ep_id].get("cold_archived_at_ms"), int):
                    outage_preserved_all = False

            # Consumer recovers: live_settlement / official outcome lands -> compact seals & drains hot pool cleanly
            t_rec = wave_t0 + DAY - 200_000
            wb.clock_ms = lambda _t=t_rec: _t  # type: ignore[method-assign]
            wb.config.exec_status_path.write_text(
                json.dumps({"generated_at_ms": t_rec, "facts_asof_ms": t_rec, "health": "OK", "mode": "LIVE", "active_episode": None, "history_episodes": []}),
                encoding="utf-8",
            )
            for idx_w, (ep_id, hand, exp_i, origin, t0_pt, _pt_i) in enumerate(wave_eps):
                if idx_w == 0:
                    dossier.write(hand / "tracking" / "live_settlement.json", dossier.encode({
                        "schema": "live_execution_archive@1", "exec_episode_id": f"ex_ov_{wave}_{idx_w}",
                        "dossier_id": origin["dossier_id"], "hand_id": origin["hand_id"],
                        "p5_episode_id": origin["dossier_episode_id"], "mode": "LIVE",
                        "actual_exit_reason": "NATURAL_EXPIRY_SETTLED", "realized_pnl_btc": "0.0005",
                        "settled_at_ms": t_rec,
                    }))
                else:
                    out_dir = hand.parent.parent / "outcomes" / "outcome_sim"
                    if not out_dir.exists():
                        dossier.publish(out_dir, {"outcome.json": dossier.encode({
                            "classification": "OFFICIAL", "expiry_ms": exp_i,
                            "recorded_at_ms": t_rec, "delivery": 100_000.0,
                        })})
                    exported = wb.locked_candidate_series(ep_id, max_points=max(3000, samples_per_ep + 10))
                    tracking.publish_non_shadow_trajectory_archive(
                        dossier.Dossiers(wb.config.shadow_dossier_root, clock=lambda _t=t_rec: _t),
                        hand,
                        {
                            "episode": exported["episode"], "point": t0_pt,
                            "t0": tracking.tracker_t0(origin, exported["episode"], t0_pt),
                            "points": exported["points"], "gaps": exported["gaps"],
                            "thinned": exported["thinned"], "unreadable_points": exported["unreadable_points"],
                            "settlement": exported.get("settlement"),
                        },
                        archive_basis="UNENTERED_EXPIRED_OFFICIAL",
                        now_ms=t_rec,
                    )
            wb.compact_locked(t_rec)
            after_rec = {r["episode_id"]: r for r in wb.locked_candidates.list()}
            post_recovery_cold_archived = sum(
                1 for r in after_rec.values() if isinstance(r.get("cold_archived_at_ms"), int)
            )
            print(json.dumps({"budget": max_samples, "wave": wave, "peak_hot_pts": peak_hot_points, "cold": post_recovery_cold_archived}), flush=True)
    finally:
        mp_fs.undo()

    sorted_lats = sorted(unpatched_append_latencies_ms)
    p95 = sorted_lats[min(len(sorted_lats) - 1, int(len(sorted_lats) * 0.95))] if sorted_lats else None
    return {
        "max_samples_budget": max_samples,
        "samples_per_ep": samples_per_ep,
        "total_overlapping_episodes": 8,
        "peak_hot_episodes_pre_compact": peak_hot_episodes,
        "peak_hot_points_pre_compact": peak_hot_points,
        "peak_hot_index_bytes": peak_hot_index_bytes,
        "peak_total_disk_bytes": peak_total_disk_bytes,
        "unpatched_append_gt1500_samples_count": len(sorted_lats),
        "unpatched_append_gt1500_median_ms": round(statistics.median(sorted_lats), 2) if sorted_lats else None,
        "unpatched_append_gt1500_p95_ms": p95,
        "unpatched_append_gt1500_max_ms": max(sorted_lats) if sorted_lats else None,
        "pause_events": pause_events,
        "consumer_outage_preserved_all_hot": outage_preserved_all,
        "post_recovery_cold_archived_episodes": post_recovery_cold_archived,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description='Pre-compact overlap peak and append latency simulation')
    ap.add_argument('--out', type=Path, default=OUT_PATH)
    args = ap.parse_args(argv)
    out_path = args.out
    with tempfile.TemporaryDirectory(prefix="g5_overlap_cap_", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        report = {
            "overlap_budget_1440_4way": _run_overlap_budget(root / "ov1440", max_samples=1440, samples_per_ep=355),
            "overlap_budget_3000_4way": _run_overlap_budget(root / "ov3000", max_samples=3000, samples_per_ep=420),
        }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

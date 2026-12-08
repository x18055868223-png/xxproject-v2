"""End-to-end backend-to-frontend compatibility tests for deploy/astra_workbench_v3."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal as D
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
FRONT = ROOT / "deploy" / "astra_workbench_v3"
for _p in (str(ROOT), str(ROOT / "tools"), str(ROOT / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tools import astra_exec_contracts_v1 as exec_contracts  # noqa: E402
from tools import astra_exec_store_v1 as exec_store  # noqa: E402
from tools import astra_execution_coordinator_v1 as coord_mod  # noqa: E402
from tools import astra_locked_candidate_store_v1 as locked_store  # noqa: E402
from tools import astra_player_dossier_v1 as dossier  # noqa: E402
from tools import astra_player_review_v1 as review  # noqa: E402
from tools import astra_player_tracking_v13 as tracking  # noqa: E402
from tools import astra_workbench_v20 as workbench  # noqa: E402
from tests import test_astra_exec_p2_integration as p2  # noqa: E402
from tests import test_v2_portable_acceptance as v2_acc  # noqa: E402

DAY = dossier.DAY
MINUTE = dossier.MINUTE

SHIM = r"""
class T { constructor(t) { this.text = String(t); } get textContent() { return this.text; } }
class CList {
  constructor(n) { this.n = n; }
  _parts() { return String(this.n.className || "").split(/\s+/).filter(Boolean); }
  add(...cs) { const s = new Set(this._parts()); cs.forEach((c) => s.add(c)); this.n.className = [...s].join(" "); }
  remove(...cs) { const r = new Set(cs); this.n.className = this._parts().filter((c) => !r.has(c)).join(" "); }
  contains(c) { return this._parts().includes(c); }
  toggle(c, force) { const on = force !== undefined ? Boolean(force) : !this.contains(c); if (on) this.add(c); else this.remove(c); return on; }
}
class N {
  constructor(tag) {
    this.tagName = tag; this.childNodes = []; this.attrs = {}; this.className = "";
    this.dataset = {}; this.style = {}; this.listeners = {}; this.classList = new CList(this);
    this.isConnected = true; this.value = ""; this.hidden = false;
  }
  append(...cs) { for (const c of cs) if (c != null) this.childNodes.push(c); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  remove() {}
  focus() {}
  select() {}
  setSelectionRange() {}
  querySelectorAll() { return []; }
  set textContent(v) { this.childNodes = [new T(v)]; }
  get textContent() { return this.childNodes.map((c) => c.textContent).join(""); }
}
globalThis.Node = N;
globalThis.document = {
  body: new N("body"),
  _byId: {},
  createElement: (t) => new N(t),
  createElementNS: (_, t) => new N(t),
  createTextNode: (t) => new T(t),
  getElementById: (id) => globalThis.document._byId[id] || null,
  execCommand: () => false,
};
const walk = (n, out = []) => { if (n && n.attrs) { out.push(n); for (const c of n.childNodes) walk(c, out); } return out; };
"""


def _node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available")
    return node


def _run_node(body: str, payload: dict[str, Any]) -> Any:
    node = _node()
    imports = "\n".join([
        'import fs from "node:fs";',
        f'const F = await import("{(FRONT / "format.js").as_uri()}");',
        f'const M = await import("{(FRONT / "model.js").as_uri()}");',
        f'const E = await import("{(FRONT / "execution.js").as_uri()}");',
        f'const L = await import("{(FRONT / "locks.js").as_uri()}");',
        f'const C = await import("{(FRONT / "current-hand.js").as_uri()}");',
        f'const P = await import("{(FRONT / "player-audit.js").as_uri()}");',
        f'const API = (await import("{(FRONT / "api.js").as_uri()}")).api;',
        'const p = JSON.parse(fs.readFileSync(0, "utf8"));',
    ])
    script = (
        SHIM
        + "\n"
        + imports
        + "\nconst out = await (async () => {\n"
        + body
        + "\n})();\nconsole.log(JSON.stringify(out));\n"
    )
    res = subprocess.run(
        [node, "--input-type=module", "-e", script],
        input=json.dumps(payload),
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
        cwd=ROOT,
    )
    assert res.returncode == 0, res.stderr or res.stdout
    return json.loads(res.stdout)


def _overlay_live_js_snippet() -> str:
    app_src = (FRONT / "app.js").read_text(encoding="utf-8")
    start = app_src.index("function overlayLiveExecution(")
    end = app_src.index("function liveTrackerList()", start)
    return app_src[start:end]


def _make_wb_and_point(tmp_path: Path) -> tuple[workbench.AstraWorkbench, dict[str, Any], dict[str, Any], int]:
    wb, pt0, clk = v2_acc._make_standalone_workbench(tmp_path)
    view = wb.refresh(now_ms=clk[0], record_daily=False)
    contract = view["candidates"][0]["snapshot"]["contract"]
    dos_root = tmp_path / "shadow_dossiers"
    dos_root.mkdir(parents=True, exist_ok=True)
    wb.config.shadow_dossier_root = dos_root
    wb.config.exec_status_path = tmp_path / "public_status.json"
    return wb, pt0, contract, clk[0]


def _seed_locked_live_hand(
    dos_root: Path,
    *,
    did: str,
    hid: str,
    decided_at_ms: int,
    expiry_ms: int,
    ep_id: str,
) -> Path:
    d = dossier.Dossiers(dos_root, clock=lambda: decided_at_ms)
    folder = d.root / "dossiers" / did
    hand = folder / "hands" / hid
    if not (hand / "expected.json").is_file():
        dossier.write(hand / "expected.json", dossier.encode({
            "dossier_id": did,
            "hand_id": hid,
            "sample": "SCHEDULED",
            "expiry_ms": expiry_ms,
            "scheduled_at_ms": decided_at_ms - 5 * MINUTE,
            "reference": decided_at_ms - 5 * MINUTE,
            "plan": {"plan_id": "daily_r16@5", "reply_grace_ms": 20 * MINUTE},
        }))
    read_at_ms = decided_at_ms - 65_000
    in_md = "## 本局牌面\n- 1. 测试牌面\n## 读完后另写\n".encode("utf-8")
    case_put = {
        "schema": "case_file@0.1",
        "case_id": f"case_{hid}_put",
        "build": {"built_at_ms": read_at_ms},
        "refs": {
            "L1.contract": {"layer": "L1", "index": 0},
            "L2.quote": {"layer": "L2", "index": 0},
        },
        "layers": {
            "L1": [{
                "ref": "L1.contract",
                "asof_ms": read_at_ms,
                "quality": "ok",
                "values": {
                    "side": "put",
                    "short_instrument": "BTC-25NOV26-62000-P",
                    "long_instrument": "BTC-25NOV26-60000-P",
                    "short_strike_usd": 62000,
                    "long_strike_usd": 60000,
                    "quantity_btc": 0.1,
                    "expiry_ms": expiry_ms,
                    "underlying": "BTC",
                    "settlement_currency": "BTC",
                    "venue": "Deribit",
                },
            }],
            "L2": [{
                "ref": "L2.quote",
                "asof_ms": read_at_ms,
                "quality": "ok",
                "values": {
                    "kind": "sequential_leg_book_estimate",
                    "credit_btc": 0.0031,
                    "valuation_ts_ms": read_at_ms,
                },
            }],
        },
    }
    card_put = {
        "schema": "level_card@0.1",
        "case_id": f"case_{hid}_put",
        "read_at_ms": read_at_ms,
        "side": "put",
        "expiry_ms": expiry_ms,
        "contract_key": "BTC-25NOV26-62000-P|BTC-25NOV26-60000-P",
        "index_usd": 60500.0,
    }
    src_obj = {
        "source": "bundle",
        "index_path": {
            "index_name": "BTC-USD",
            "fetched_at_ms": read_at_ms,
            "points": [{"ts_ms": read_at_ms, "usd": 60500.0}],
        },
        "history": [{"ts_ms": read_at_ms}],
        "cases": [case_put],
        "cards": [card_put],
        "candidates": [
            {
                "side": "put",
                "index_usd": 60500.0,
                "read_at_ms": read_at_ms,
                "contract": {
                    "side": "put",
                    "short_instrument": "BTC-25NOV26-62000-P",
                    "long_instrument": "BTC-25NOV26-60000-P",
                    "short_strike_usd": 62000,
                    "long_strike_usd": 60000,
                    "quantity_btc": 0.1,
                    "expiry_ms": expiry_ms,
                },
                "quote": {"visible_credit_btc": 0.0033, "net_credit_after_fee_btc": 0.0031},
            }
        ],
    }
    src_b = dossier.encode(src_obj)
    in_sha = dossier.sha(in_md)
    src_sha = dossier.sha(src_b)
    if not (hand / "evidence" / "identity.json").is_file():
        dossier.publish(hand / "evidence", {
            "input.md": in_md,
            "source.json": src_b,
            "identity.json": dossier.encode({
                "research": dossier.RESEARCH,
                "input_sha256": in_sha,
                "source_sha256": src_sha,
                "rules_sha256": "c" * 64,
                "generator": "v3_compat_test",
                "frozen_at_ms": decided_at_ms - 60_000,
                "hand_frozen_at_ms": decided_at_ms - 60_000,
            }),
        })
    if not (hand / "decision.json").is_file():
        excerpts = dict(
            put="Put path",
            call="Call path",
            comparison="Both compared",
            put_counter="Put counter",
            call_counter="Call counter",
        )
        raw_resp_b = ("**Accept / Put。**\n" + "\n".join(excerpts.values())).encode("utf-8")
        d_seed = dossier.Dossiers(dos_root, clock=lambda: decided_at_ms + 500)
        d_seed.respond(
            hand,
            "att_1",
            "RECEIVED",
            raw_resp_b,
            excerpts,
            model="deepseek-v4-pro",
            configuration={"reasoning_effort": "high"},
            requested=decided_at_ms - 60_000,
            decided=decided_at_ms,
            channel="MANUAL_IMPORT",
        )
        d_seed.select(hand)
    if not (hand / "request.json").is_file():
        req_doc = {
            "model": "deepseek-v4-pro",
            "reasoning_effort": "high",
            "requested_at_ms": decided_at_ms - 60_000,
            "source_sha256": src_sha,
            "input_sha256": in_sha,
            "rules_sha256": "c" * 64,
            "source": {"name": "bundle", "points": 20, "pin_records": 3},
            "contracts": src_obj["candidates"],
        }
        dossier.write(hand / "request.json", dossier.encode(req_doc))
        dossier.write(hand / "parsed.json", dossier.encode({
            "state": "Accept",
            "side": "put",
            "decided_at_ms": decided_at_ms,
            "raw_sha256": "d" * 64,
            "judgment": {
                "action": "Accept",
                "side": "put",
                "depends_on_ard": False,
                "comparison": "Put spread yields positive net credit.",
                "put": "Accept put spread.",
                "put_counter": "Gap below 60k",
                "call": "Neutral.",
                "call_counter": "Breakout above 64k",
            },
        }))
        cond = {
            "invalidation_rule": {"type": "entry_not_returned", "value": 62000},
            "invalidation": "entry_not_returned",
            "invalidation_meaning": "spot <= 62000",
            "accepted_conditions": "spot stays above 62000",
            "historical_facts": "quiet range",
            "check_clock": {"first_at_ms": decided_at_ms + 5 * MINUTE, "interval_ms": 5 * MINUTE},
        }
        dossier.write(hand / "tracking" / "request.json", dossier.encode({
            "condition": cond,
            "origin": {
                "dossier_id": did,
                "hand_id": hid,
                "dossier_episode_id": ep_id,
                "request_key": f"rk_{hid}",
                "decided_at_ms": decided_at_ms,
                "decision_index_usd": 60500.0,
            },
            "requested_at_ms": decided_at_ms + 1000,
            "deadline_ms": decided_at_ms + 180_000,
        }))
    t0_pt = {
        "schema": "locked_candidate_point@1",
        "snapshot_id": "snap_1",
        "candidate_id": "cand_put",
        "point_id": "pt_t0",
        "recorded_at_ms": decided_at_ms + 5_000,
        "decision_asof_ms": decided_at_ms + 5_000,
        "contract": {
            "side": "put",
            "short_instrument": "BTC-25NOV26-62000-P",
            "long_instrument": "BTC-25NOV26-60000-P",
            "short_strike_usd": 62000,
            "long_strike_usd": 60000,
            "quantity_btc": 0.1,
            "expiry_ms": expiry_ms,
        },
        "market": {"reference_price_usd": 60500.0, "quote": {"short_bid_btc": 0.0044, "long_ask_btc": 0.0012}},
        "economics": {"net_credit_after_fee_btc": 0.0031},
    }
    t0_b = dossier.encode(t0_pt)
    if not (hand / "tracking" / "t0" / "point.json").is_file():
        dossier.write(hand / "tracking" / "t0" / "point.json", t0_b)
    if not (hand / "tracking" / "link.json").is_file():
        dossier.write(hand / "tracking" / "link.json", dossier.encode({
            "state": "SHADOW_LOCK_CREATED",
            "recorded_at_ms": decided_at_ms + 5_000,
            "t0_sha256": dossier.sha(t0_b),
            "origin": {
                "dossier_id": did,
                "hand_id": hid,
                "dossier_episode_id": ep_id,
                "request_key": f"rk_{hid}",
                "decided_at_ms": decided_at_ms,
                "decision_index_usd": 60500.0,
            },
            "t0": {
                "tracker_episode_id": ep_id,
                "tracking_asof_ms": decided_at_ms + 5_000,
                "locked_at_ms": decided_at_ms + 5_000,
                "index_usd": 60500.0,
                "economy": {"net_credit_after_fee_btc": 0.0031},
            },
        }))
    ep_dir = folder / "episodes" / ep_id
    if not (ep_dir / "episode.json").is_file():
        dossier.write(ep_dir / "episode.json", dossier.encode({
            "episode_id": ep_id,
            "hand_id": hid,
            "side": "put",
            "recorded_at_ms": decided_at_ms + 5_000,
        }))
    if not (ep_dir / "condition.json").is_file():
        cond_doc = {
            "invalidation_rule": {"type": "entry_not_returned", "value": 62000},
            "invalidation": "entry_not_returned",
            "invalidation_meaning": "spot <= 62000",
            "accepted_conditions": "spot stays above 62000",
            "historical_facts": "quiet range",
            "entry_at_ms": decided_at_ms + 5_000,
            "check_clock": {"first_at_ms": decided_at_ms + 5 * MINUTE, "interval_ms": 5 * MINUTE},
        }
        dossier.write(ep_dir / "condition.json", dossier.encode(cond_doc))
    return hand


def test_v3_js_syntax_and_exports_integrity() -> None:
    node = _node()
    js_files = sorted(FRONT.glob("*.js"))
    assert len(js_files) == 17
    for js_path in js_files:
        chk = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True, check=False)
        assert chk.returncode == 0, f"{js_path.name}: {chk.stderr}"

    exports = _run_node(
        """
        return {
          num_str: F.numOrNull("0.00095"),
          num_bool: F.numOrNull(true),
          num_blank: F.numOrNull("   "),
          exit_nat: E.actualExitCn("NATURAL_EXPIRY_SETTLED"),
          exit_long: E.actualExitCn("LONG_ONLY_ABORT_EXIT"),
          exit_early_flat: E.actualExitCn("EARLY_FLAT_SETTLED"),
          rej_win: E.admissionRejectReasonCn("DECISION_TIMESTAMP_OUT_OF_WINDOW"),
          rej_venue: E.admissionRejectReasonCn("VENUE_FACTS_UNAVAILABLE:bad_quote"),
          budget_cn: M.reasonCn("episode_budget_exhausted"),
          has_rev_label: C.LABELS.LIVE_EXECUTION_REVISED,
          has_arch_label: C.LABELS.LIVE_EXECUTION_ARCHIVED,
        };
        """,
        {},
    )
    assert exports["num_str"] == 0.00095
    assert exports["num_bool"] is None
    assert exports["num_blank"] is None
    assert exports["exit_nat"] == "到期"
    assert exports["exit_long"] == "建仓中止"
    assert exports["exit_early_flat"] == "提前平仓"
    assert "180" in exports["rej_win"]
    assert exports["rej_venue"] == "交易所盘口或账户事实暂不可读"
    assert "64" in exports["budget_cn"]
    assert exports["has_rev_label"] == "实盘结算已修订"
    assert exports["has_arch_label"] == "实盘执行已归档"


def test_v3_real_coordinator_entry_tp_rx0_revoke_expiry_and_zero_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("os.fsync", lambda _fd: None)

    # 1. Drive REAL coordinator -> AI_REVOKE active latch + RX=0 -> NATURAL_EXPIRY_SETTLED
    venue = p2._setup_venue()
    dos_root = tmp_path / "dos"
    dos_root.mkdir()
    p2._build_p5_dossier(dos_root, decided_at_ms=venue.server_time_ms - 5_000)

    st_path = tmp_path / "public_status.json"
    st = exec_store.ExecutionStore(tmp_path / "exec.sqlite3")
    adp = p2.SimExchangeAdapter(venue)
    adp.get_cancel_on_disconnect = lambda: {"enabled": False, "scope": "account"}  # type: ignore[attr-defined]
    coord = coord_mod.ExecutionCoordinator(
        mode="LIVE",
        env_tag="mainnet",
        subaccount_id="sub-tn-1",
        store=st,
        adapter=adp,
        status_path=st_path,
        dossier_root=dos_root,
        config=exec_contracts.ExecConfig(initial_qty_btc=D("0.1"), max_entry_slice_btc=D("0.1")),
    )
    try:
        coord.startup_init(now_ms=venue.server_time_ms)
        coord.handle_capital_policy(
            {"entry_armed": True, "budget_cap_btc": "0.20", "max_qty_btc": "0.1", "operator": "cfg"},
            now_ms=venue.server_time_ms,
            run_tick_after=False,
        )
        st_hold = p2._drive(coord, venue, "BTC-25NOV26-62000-P", "BTC-25NOV26-60000-P", n=5, dt_ms=50)
        ep_hold = st_hold["active_episode"]
        assert ep_hold is not None and ep_hold["phase"] in {"TP_MANAGED", "ENTRY_CLOSED"}, (
            st_hold.get("last_error"),
            st_hold.get("hand_admission_rejects"),
            st_hold.get("capital_policy"),
        )

        # V2.3.1: Live AI_REVOKE is retired (does NOT latch). Verify ignored, then seed a pre-existing
        # persisted historical AI_REVOKE latch in SQLite to verify read-only UI backward compatibility!
        coord_ep = st.get_episode(ep_hold["episode_id"])
        assert coord_ep is not None
        p2._write_p5_event(dos_root, ep_id=coord_ep.p5_episode_id, position=coord_ep, kind="AI_REVOKE", ts_ms=venue.server_time_ms)
        venue.set_book("BTC-25NOV26-62000-P", bid="0.0001", bid_size="0", ask="0.05", ask_size="0.0", mark_price="0.0045", min_price="0.0001", max_price="0.05")
        st_ignored = p2._drive(coord, venue, "BTC-25NOV26-62000-P", "BTC-25NOV26-60000-P", n=1, dt_ms=100)
        assert st_ignored["active_episode"]["revoke"]["exit_latched"] is False
        st.conn.execute(
            "UPDATE episodes SET exit_latched=1, exit_latch_reason='AI_REVOKE', exit_started_at_ms=? WHERE episode_id=?",
            (venue.server_time_ms, coord_ep.episode_id),
        )
        st.conn.commit()
        st_active_revoke = p2._drive(coord, venue, "BTC-25NOV26-62000-P", "BTC-25NOV26-60000-P", n=2, dt_ms=200)
        assert st_active_revoke["active_episode"]["revoke"]["exit_latched"] is True

        # Overlay active revoke onto synthesized workbench row -> locks.js MUST show "REVOKE 退出中" (not "实盘追踪中")
        wb_ep_base = {
            "episode_id": f"exec_{coord_ep.episode_id}",
            "synthesized": True,
            "contract": {
                "side": "put",
                "short_strike_usd": 62000,
                "long_strike_usd": 60000,
                "width_usd": 2000,
                "quantity_btc": 0.1,
                "expiry_ms": coord_ep.expiry_ms,
            },
            "status": "active",
            "ai_shadow": {"dossier_id": coord_ep.dossier_id, "hand_id": coord_ep.hand_id, "model": "deepseek-v4-pro"},
            "live_execution": {
                "exec_episode_id": coord_ep.episode_id,
                "mode": "LIVE",
                "ep_filled_btc": 0.1,
                "es_filled_btc": 0.1,
                "matched_qty_btc": 0.1,
                "cashflow_settled": False,
                "phase": "TP_MANAGED",
                "short_pos_btc": -0.1,
                "short_liability_cleared": False,
                "exit_latched": False,
            },
            "outcome": {"basis": "live_unrealized_mark", "pnl_btc": 0.0001},
            "created_at_ms": coord_ep.created_at_ms,
            "latest_decision_asof_ms": st_active_revoke["generated_at_ms"],
        }

        # Advance past expiry with RX=0 & settle -> real coordinator sets actual_exit_reason=NATURAL_EXPIRY_SETTLED despite AI_REVOKE
        venue.set_server_time(coord_ep.expiry_ms + 1_000)
        venue.expire_at_settlement(D("63000"))
        st_rx0_settled = coord.run_tick(now_ms=venue.server_time_ms)
        hist0 = st_rx0_settled["history_episodes"][0]
        assert hist0["exit_latch_reason"] == "AI_REVOKE"
        assert hist0["actual_exit_reason"] == "NATURAL_EXPIRY_SETTLED"

        # 2. Separate real zero-fill abort episode -> coordinator emits ABORTED_ZERO_FILL with has_real_fill=False
        venue_zf = p2._setup_venue()
        venue_zf.set_book("BTC-25NOV26-60000-P", bid="0.0011", bid_size="5.0", ask="0.0050", ask_size="0.0", mark_price="0.0012", min_price="0.0001", max_price="0.05")
        st_zf = exec_store.ExecutionStore(tmp_path / "exec_zf.sqlite3")
        dos_zf = tmp_path / "dos_zf"
        dos_zf.mkdir()
        p2._build_p5_dossier(dos_zf, decided_at_ms=venue_zf.server_time_ms - 5_000)
        adp_zf = p2.SimExchangeAdapter(venue_zf)
        adp_zf.get_cancel_on_disconnect = lambda: {"enabled": False, "scope": "account"}  # type: ignore[attr-defined]
        coord_zf = coord_mod.ExecutionCoordinator(
            mode="LIVE",
            env_tag="mainnet",
            subaccount_id="sub-tn-1",
            store=st_zf,
            adapter=adp_zf,
            status_path=tmp_path / "public_status_zf.json",
            dossier_root=dos_zf,
            config=exec_contracts.ExecConfig(initial_qty_btc=D("0.1"), max_entry_slice_btc=D("0.1")),
        )
        coord_zf.startup_init(now_ms=venue_zf.server_time_ms)
        coord_zf.handle_capital_policy(
            {"entry_armed": True, "budget_cap_btc": "0.20", "max_qty_btc": "0.1", "operator": "cfg"},
            now_ms=venue_zf.server_time_ms,
            run_tick_after=False,
        )
        st_zf_idle = p2._drive(coord_zf, venue_zf, "BTC-25NOV26-62000-P", "BTC-25NOV26-60000-P", n=4, dt_ms=100_000)
        assert st_zf_idle["history_episodes"][0]["terminal_outcome"] == "ABORTED_ZERO_FILL"
        assert st_zf_idle["history_episodes"][0]["has_real_fill"] is False
        st_zf.close()

        # Run Node ESM assertions against actual coordinator payloads
        settled_locked_row = {
            **wb_ep_base,
            "status": "expired",
            "live_execution": {
                **wb_ep_base["live_execution"],
                "cashflow_settled": True,
                "phase": "CASHFLOW_SETTLED",
                "short_pos_btc": 0.0,
                "short_liability_cleared": True,
                "exit_latched": True,
                "exit_latch_reason": hist0["exit_latch_reason"],
                "actual_exit_reason": hist0["actual_exit_reason"],
                "terminal_outcome": hist0["terminal_outcome"],
                "realized_pnl_btc": hist0["realized_pnl_btc"],
                "actual_fees_btc": hist0["actual_fees_btc"],
                "settlement_pnl_btc": hist0["settlement_pnl_btc"],
                "cashflow_btc": hist0["cashflow_btc"],
                "updated_at_ms": hist0["updated_at_ms"],
            },
            "outcome": {"basis": "live_realized", "pnl_btc": hist0["realized_pnl_btc"]},
        }
        settled_detail = {
            "synthesized": True,
            "episode": settled_locked_row,
            "live_execution": settled_locked_row["live_execution"],
            "fixed_contract": settled_locked_row["contract"],
            "baseline": {"asof_ms": coord_ep.created_at_ms},
            "latest": {"asof_ms": hist0["updated_at_ms"]},
            "overview": {"remaining_to_expiry_ms": 0, "reference_result": {}, "path_now": None},
            "rows": [],
            "process": {"observed_count": 0, "gaps": []},
        }

        out = _run_node(
            _overlay_live_js_snippet()
            + """
            const overlaid = overlayLiveExecution(p.wb_ep_base, p.st_active_revoke);
            const activeTbl = L.lockList([overlaid], { renderDetail: () => document.createElement("div") }).textContent;

            const rx0Tbl = L.lockList([p.settled_locked_row], { renderDetail: () => document.createElement("div") }).textContent;
            const rx0Det = L.lockDetail(p.settled_detail, { session: false }).textContent;
            const tpRow = Object.assign({}, p.settled_locked_row, {
              episode_id: "exec_tp_1",
              live_execution: Object.assign({}, p.settled_locked_row.live_execution, {
                actual_exit_reason: "TP_FILLED_EARLY_EXIT", terminal_outcome: "EARLY_FLAT_SETTLED", exit_latch_reason: null,
              }),
            });
            const longOnlyRow = Object.assign({}, p.settled_locked_row, {
              episode_id: "exec_lo_1",
              live_execution: Object.assign({}, p.settled_locked_row.live_execution, {
                actual_exit_reason: "LONG_ONLY_ABORT_EXIT", terminal_outcome: "EARLY_FLAT_SETTLED", exit_latch_reason: "AI_REVOKE",
              }),
            });
            const tpExecSt = Object.assign({}, p.st_rx0_settled, {
              history_episodes: [Object.assign({}, p.hist0, {
                actual_exit_reason: "TP_FILLED_EARLY_EXIT", terminal_outcome: "EARLY_FLAT_SETTLED", exit_latch_reason: null,
              })],
            });
            const extraLockTbl = L.lockList([tpRow, longOnlyRow], { renderDetail: () => document.createElement("div") }).textContent;
            const tpExecBox = document.createElement("div");
            E.renderExecution(tpExecBox, { status: tpExecSt }, { nowMs: tpExecSt.generated_at_ms });

            const execIdleBox = document.createElement("div");
            E.renderExecution(execIdleBox, { status: p.st_rx0_settled }, { nowMs: p.st_rx0_settled.generated_at_ms });

            const execActiveRevBox = document.createElement("div");
            const activeSettledTest = JSON.parse(JSON.stringify(p.st_rx0_settled));
            activeSettledTest.active_episode = Object.assign({}, p.hist0, {
              exit_latched: true,
              cashflow_settled: true,
              short_liability_cleared: true,
              inventory_cleared: true,
            });
            E.renderExecution(execActiveRevBox, { status: activeSettledTest }, { nowMs: activeSettledTest.generated_at_ms });

            const zfBox = document.createElement("div");
            E.renderExecution(zfBox, { status: p.st_zf_idle }, { nowMs: p.st_zf_idle.generated_at_ms });
            const zfLocked = L.isLiveFilledEpisode({ live_execution: p.st_zf_idle.history_episodes[0] });

            return {
              activeTbl,
              rx0Tbl,
              rx0Det,
              extraLockTbl,
              tpExecText: tpExecBox.textContent,
              execIdle: execIdleBox.textContent,
              execSettledEp: execActiveRevBox.textContent,
              zfText: zfBox.textContent,
              zfLocked,
            };
            """,
            {
                "wb_ep_base": wb_ep_base,
                "st_active_revoke": st_active_revoke,
                "settled_locked_row": settled_locked_row,
                "settled_detail": settled_detail,
                "st_rx0_settled": st_rx0_settled,
                "hist0": hist0,
                "st_zf_idle": st_zf_idle,
            },
        )
        assert "REVOKE 退出中" in out["activeTbl"]
        assert "已结清 · 到期" in out["rx0Tbl"] and "已结清 · REVOKE" not in out["rx0Tbl"]
        assert "已结清 · 止盈" in out["extraLockTbl"]
        assert "已结清 · 建仓中止" in out["extraLockTbl"] and "已结清 · REVOKE" not in out["extraLockTbl"]
        assert "提前平仓结清 · 止盈" in out["tpExecText"]
        assert "退出方式：到期（AI 曾发 REVOKE，未买回短腿）" in out["rx0Det"]
        assert "到期交割结清 · 自然到期" in out["execIdle"] and "AI 曾发 REVOKE，未买回短腿" in out["execIdle"]
        assert "实盘实际结束方式：到期（REVOKE 未买回短腿）" in out["execSettledEp"]
        assert "零成交未入场" in out["zfText"] and "已实现 0" not in out["zfText"]
        assert out["zfLocked"] is False
    finally:
        st.close()


def test_v3_real_admission_rejects_and_unentered_expired_official(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("os.fsync", lambda _fd: None)
    wb, pt0, contract, t0 = _make_wb_and_point(tmp_path)
    dos_root = wb.config.shadow_dossier_root
    exp_ts = contract["expiry_ms"]
    did = datetime.fromtimestamp(exp_ts / 1000, tz=timezone.utc).strftime("Deribit_BTC_%Y%m%dT%H%M%SZ")
    hid_term = "hand_" + "a" * 24
    origin_term = {
        "dossier_id": did,
        "hand_id": hid_term,
        "dossier_episode_id": "ep_rej_1",
        "request_key": f"rk_{hid_term}",
        "decided_at_ms": t0 - 5_000,
        "decision_index_usd": 100_000.0,
    }
    _seed_locked_live_hand(dos_root, did=did, hid=hid_term, decided_at_ms=t0 - 5_000, expiry_ms=exp_ts, ep_id="ep_rej_1")

    res_rej_lock = wb.locked_candidates.lock(pt0, request_key=origin_term["request_key"], now_ms=t0, shadow_origin=origin_term)
    hand_term_path = tracking.hand_path(dos_root, did, hid_term)
    t0_pt_term = wb.locked_candidates.read_point(res_rej_lock["episode"]["t0_baseline_point_id"])
    t0_b_term = dossier.encode(t0_pt_term)
    dossier.write(hand_term_path / "tracking" / "t0" / "point.json", t0_b_term, replace=True)
    dossier.write(hand_term_path / "tracking" / "link.json", dossier.encode({
        "state": "SHADOW_LOCK_CREATED", "execution_allowed": False, "recorded_at_ms": t0,
        "t0_sha256": dossier.sha(t0_b_term),
        "t0": tracking.tracker_t0(origin_term, res_rej_lock["episode"], t0_pt_term),
        "origin": origin_term,
    }), replace=True)
    # Also seed an in-window TRANSIENT reject on a distinct Call contract hand to verify bad vs warn badge distinction
    call_cand = next(c for c in wb.refresh(now_ms=t0, record_daily=False)["candidates"] if c["snapshot"]["contract"]["side"] == "call")
    pt_tr = wb._lockable_points[call_cand["snapshot"]["snapshot_id"]]
    hid_tr = "hand_" + "c" * 24
    origin_tr = {
        "dossier_id": did,
        "hand_id": hid_tr,
        "dossier_episode_id": "ep_rej_tr",
        "request_key": f"rk_{hid_tr}",
        "decided_at_ms": t0 + 180_000,
        "decision_index_usd": 100_000.0,
    }
    _seed_locked_live_hand(dos_root, did=did, hid=hid_tr, decided_at_ms=t0 + 180_000, expiry_ms=exp_ts, ep_id="ep_rej_tr")
    wb.locked_candidates.lock(pt_tr, request_key=origin_tr["request_key"], now_ms=t0 + 182_000, shadow_origin=origin_tr)

    # Seed real hand_admission_rejects.json + archive_hand_admission_rejects onto dossier + public_status
    rej_ledger = tmp_path / "hand_admission_rejects.json"
    rej_entry = {
        "dossier_id": did,
        "hand_id": hid_term,
        "reason": "ENTRY_WINDOW_EXPIRED",
        "kind": "TERMINAL",
        "last_transient_reason": "MARGIN_BUFFER_BELOW_MINIMUM",
        "decided_at_ms": t0 - 5_000,
        "entry_revalidated_at_ms": None,
        "first_rejected_at_ms": t0 - 2_000,
        "updated_at_ms": t0 + 185_000,
    }
    tr_entry = {
        "dossier_id": did,
        "hand_id": hid_tr,
        "reason": "EFFECTIVE_BUDGET_EXHAUSTED",
        "kind": "TRANSIENT",
        "last_transient_reason": None,
        "decided_at_ms": t0 + 180_000,
        "entry_revalidated_at_ms": None,
        "first_rejected_at_ms": t0 + 182_000,
        "updated_at_ms": t0 + 185_000,
    }
    rej_ledger.write_text(json.dumps({
        "schema": "hand_admission_rejects@1",
        "updated_at_ms": t0 + 185_000,
        "rejects": [rej_entry, tr_entry],
    }), encoding="utf-8")
    wb.config.exec_status_path.write_text(json.dumps({
        "schema": "astra_exec_status@1",
        "generated_at_ms": t0 + 185_000,
        "facts_asof_ms": t0 + 185_000,
        "mode": "LIVE",
        "health": "OK",
        "writes_enabled": True,
        "capital_policy": {"entry_armed": True, "budget_cap_btc": "0.20", "effective_budget_btc": "0.20"},
        "hand_admission_rejects": {hid_term: rej_entry, hid_tr: tr_entry},
        "history_episodes": [],
    }), encoding="utf-8")
    (tmp_path / "settled_ledger.json").write_text(json.dumps({"episodes": []}), encoding="utf-8")

    # Archive reject (in-window at t0+185s: TERMINAL hid_term archived, in-window TRANSIENT hid_tr stays projection)
    d_rej = dossier.Dossiers(dos_root, clock=lambda: t0 + 185_000)
    arch_rows = tracking.archive_hand_admission_rejects(d_rej, exec_status_path=wb.config.exec_status_path)
    assert len(arch_rows) == 1 and arch_rows[0]["hand_id"] == hid_term
    d = dossier.Dossiers(dos_root, clock=lambda: exp_ts + 5 * MINUTE)
    wb.config.exec_status_path.write_text(json.dumps({
        "schema": "astra_exec_status@1",
        "generated_at_ms": exp_ts + 5 * MINUTE,
        "facts_asof_ms": exp_ts + 5 * MINUTE,
        "mode": "LIVE",
        "health": "OK",
        "writes_enabled": True,
        "capital_policy": {"entry_armed": True, "budget_cap_btc": "0.20", "effective_budget_btc": "0.20"},
        "hand_admission_rejects": {hid_term: rej_entry, hid_tr: tr_entry},
        "history_episodes": [],
    }), encoding="utf-8")

    # Seed UNENTERED_EXPIRED_OFFICIAL trajectory archive on same hand after expiry
    dossier.publish(d.root / "dossiers" / did / "outcomes" / "outcome_01", {"outcome.json": dossier.encode({
        "classification": "OFFICIAL",
        "expiry_ms": exp_ts,
        "recorded_at_ms": exp_ts + 60_000,
        "delivery": 61_000.0,
        "hands": [{
            "hand_id": hid_term,
            "sides": {"put": {"delivery_payout_btc": 0.0}, "call": {"delivery_payout_btc": 0.0}},
            "t0_net_credit_after_entry_fee_btc": 0.0031,
            "hold_to_expiry_shadow_net_btc": 0.0031,
        }],
    })})
    tracking.archive_unentered_expired_trajectories(
        d,
        lambda _act, _b: {
            "state": "ALREADY_LINKED",
            "episode": {
                "episode_id": res_rej_lock["episode"]["episode_id"], "status": "expired", "stopped_at_ms": exp_ts,
                "t0_baseline_point_id": res_rej_lock["episode"]["t0_baseline_point_id"],
                "latest_point_id": res_rej_lock["episode"]["latest_point_id"], "point_count": 1,
                "ai_shadow": origin_term, "candidate_id": res_rej_lock["episode"]["candidate_id"],
                "baseline_snapshot_id": res_rej_lock["episode"]["baseline_snapshot_id"],
                "contract": contract, "created_at_ms": t0,
            },
            "point": wb.locked_candidates.read_point(res_rej_lock["episode"]["t0_baseline_point_id"]),
            "points": [],
            "gaps": [],
            "thinned": False,
            "unreadable_points": 0,
            "settlement": None,
        },
        exec_status_path=wb.config.exec_status_path,
    )

    wb.clock_ms = lambda: t0 + 185_000  # inside unexpired view for locked_unfilled_hands
    exec_live = wb.execution_live_status()
    assert len(exec_live["locked_unfilled_hands"]) == 2
    hand_term = tracking.hand_path(dos_root, did, hid_term)
    card_detail = tracking.audit_record(hand_term, exp_ts + 5 * MINUTE, None, detail=True, exec_status_path=wb.config.exec_status_path)
    assert card_detail["admission_reject"]["kind"] == "TERMINAL"
    assert card_detail["archive"]["archive_basis"] == "UNENTERED_EXPIRED_OFFICIAL"

    out = _run_node(
        """
        const execBox = document.createElement("div");
        E.renderExecution(execBox, { status: p.exec_live }, { nowMs: p.exec_live.generated_at_ms });
        const auditBox = document.createElement("div");
        P.renderPlayerAudit(auditBox, {
          cards: [p.card_detail],
          detail: p.card_detail,
          ref: P.playerRef(p.card_detail),
          currentRef: P.playerRef(p.card_detail),
          expanded: new Set(["source"]),
        }, {
          authenticated: true,
          modelInputUrl: (did, hid, file) => `/api/workbench/player-audit/${did}/${hid}/${file}`,
        });
        globalThis.document._byId["current-hand"] = document.createElement("div");
        API.currentHand = async () => ({ hand: p.card_detail });
        C.setSession(true);
        await new Promise((r) => setTimeout(r, 15));
        const curText = globalThis.document._byId["current-hand"].textContent;
        const links = walk(auditBox).filter((x) => x.tagName === "a").map((x) => x.attrs.href);
        return { execText: execBox.textContent, auditText: auditBox.textContent, curText, links };
        """,
        {"exec_live": exec_live, "card_detail": card_detail},
    )
    assert "终局未入场" in out["execText"] and "已过 60 秒建仓窗" in out["execText"]
    assert "暂态拦截" in out["execText"] and "有效风险预算耗尽" in out["execText"]
    assert "hand_admission_rejects" in out["execText"]
    assert "执行器准入未放行记录" in out["auditText"]
    assert "终局未入场 · TERMINAL" in out["auditText"]
    assert "维持保证金缓冲低于最低要求" in out["auditText"]
    assert "未入场到期归档" in out["auditText"]
    assert any(lnk.endswith(f"/player-audit/{did}/{hid_term}/trajectory") for lnk in out["links"])
    assert "执行拦截：终局未入场" in out["curText"]


def test_v3_real_live_settlement_revisions_counterfactual_separation_and_cold_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("os.fsync", lambda _fd: None)
    wb, pt0, contract, t0 = _make_wb_and_point(tmp_path)
    dos_root = wb.config.shadow_dossier_root
    exp_ts = contract["expiry_ms"]
    did = datetime.fromtimestamp(exp_ts / 1000, tz=timezone.utc).strftime("Deribit_BTC_%Y%m%dT%H%M%SZ")
    hid = "hand_" + "b" * 24
    origin_rev = {
        "dossier_id": did,
        "hand_id": hid,
        "dossier_episode_id": "ep_rev_1",
        "request_key": f"rk_{hid}",
        "decided_at_ms": t0 - 5_000,
        "decision_index_usd": 100_000.0,
    }
    _seed_locked_live_hand(dos_root, did=did, hid=hid, decided_at_ms=t0 - 5_000, expiry_ms=exp_ts, ep_id="ep_rev_1")

    res_lock = wb.locked_candidates.lock(
        pt0, request_key=origin_rev["request_key"], now_ms=t0, shadow_origin=origin_rev
    )
    lce_id = res_lock["episode"]["episode_id"]
    hand_rev_path = tracking.hand_path(dos_root, did, hid)
    t0_pt_rev = wb.locked_candidates.read_point(res_lock["episode"]["t0_baseline_point_id"])
    t0_b_rev = dossier.encode(t0_pt_rev)
    dossier.write(hand_rev_path / "tracking" / "t0" / "point.json", t0_b_rev, replace=True)
    dossier.write(hand_rev_path / "tracking" / "link.json", dossier.encode({
        "state": "SHADOW_LOCK_CREATED", "execution_allowed": False, "recorded_at_ms": t0,
        "t0_sha256": dossier.sha(t0_b_rev),
        "t0": tracking.tracker_t0(origin_rev, res_lock["episode"], t0_pt_rev),
        "origin": origin_rev,
    }), replace=True)
    ap = wb.locked_candidates.append(lce_id, {**pt0, "recorded_at_ms": t0 + 60_000}, now_ms=t0 + 60_000)
    wb.locked_candidates.append_series(lce_id, [{
        "point_id": ap["point_id"], "step": None, "recorded_at_ms": t0 + 60_000,
        "metrics": {"metrics_version": workbench.locked_compare.SERIES_METRICS_VERSION},
    }])

    # Seed LIVE settled ledger entry -> archive base -> update settlement -> generate real LIVE_EXECUTION_REVISED
    t_set = exp_ts + 2 * MINUTE
    settled_ep = {
        "episode_id": "exec_rev_live_1",
        "hand_id": hid,
        "dossier_id": did,
        "p5_episode_id": "ep_rev_1",
        "mode": "LIVE",
        "env": "MAINNET",
        "phase": "CASHFLOW_SETTLED",
        "cashflow_settled": True,
        "inventory_cleared": True,
        "short_liability_cleared": True,
        "has_real_fill": True,
        "actual_exit_reason": "NATURAL_EXPIRY_SETTLED",
        "terminal_outcome": "EXPIRY_SETTLED",
        "realized_pnl_btc": "0.00290000",
        "actual_fees_btc": "0.00020000",
        "settlement_pnl_btc": "0.00000000",
        "cashflow_btc": "0.00290000",
        "ep_filled_btc": "0.1",
        "es_filled_btc": "0.1",
        "matched_qty_btc": "0.1",
        "matched_net_credit_btc": "0.00310000",
        "decided_at_ms": t0 - 5_000,
        "updated_at_ms": t_set,
        "ledger": {
            "entry": {"ep_filled_btc": "0.1", "es_filled_btc": "0.1", "matched_qty_btc": "0.1", "matched_net_credit_btc": "0.00310000"},
            "trades": [{"trade_id": "tr_1", "purpose": "ES"}],
            "two_stage_settlement": {"has_itm": False, "crosscheck": {"settlement_price_usd": 61250.0}},
        },
        "contract": contract,
    }
    (tmp_path / "settled_ledger.json").write_text(
        json.dumps({"schema": "astra_exec_settled_ledger@1.0.0", "episodes": [settled_ep]}), encoding="utf-8"
    )
    wb.config.exec_status_path.write_text(json.dumps({
        "schema": "astra_exec_status@1",
        "generated_at_ms": t_set + 10_000,
        "facts_asof_ms": t_set + 10_000,
        "mode": "LIVE",
        "health": "OK",
        "writes_enabled": True,
        "history_episodes": [settled_ep],
    }), encoding="utf-8")

    d = dossier.Dossiers(dos_root, clock=lambda: t_set + 5_000)
    dossier.publish(d.root / "dossiers" / did / "outcomes" / "outcome_01", {"outcome.json": dossier.encode({
        "classification": "OFFICIAL",
        "expiry_ms": exp_ts,
        "recorded_at_ms": t_set,
        "delivery": 61250.0,
        "hands": [{
            "hand_id": hid,
            "sides": {"put": {"delivery_payout_btc": 0.0}, "call": {"delivery_payout_btc": 0.0}},
            "t0_net_credit_after_entry_fee_btc": 0.0031,
            "hold_to_expiry_shadow_net_btc": 0.0031,
        }],
    })})

    def _svc(action: str, _b: dict[str, Any]) -> dict[str, Any]:
        if action == "stop":
            wb.locked_candidates.stop(lce_id, now_ms=t_set, stop_reason="live_episode_settled")
        series = wb.locked_candidate_series(lce_id, max_points=3000)
        return {
            "state": "LIVE_STOPPED" if action == "stop" else "ALREADY_LINKED",
            "episode": series["episode"],
            "point": wb.locked_candidates.read_point(res_lock["episode"]["t0_baseline_point_id"]),
            "points": series["points"],
            "gaps": series["gaps"],
            "thinned": series["thinned"],
            "unreadable_points": series["unreadable_points"],
            "settlement": series.get("settlement"),
        }

    tracking.archive_settled_live_executions(d, exec_status_path=wb.config.exec_status_path, service=_svc)

    # Apply late TX_LOG settlement revision -> creates live_settlement_revisions/rev_0001_* & LIVE_EXECUTION_REVISED event
    settled_ep_rev = json.loads(json.dumps(settled_ep))
    settled_ep_rev["realized_pnl_btc"] = "0.00285000"
    settled_ep_rev["actual_fees_btc"] = "0.00025000"
    settled_ep_rev["updated_at_ms"] = t_set + 600_000
    (tmp_path / "settled_ledger.json").write_text(
        json.dumps({"schema": "astra_exec_settled_ledger@1.0.0", "episodes": [settled_ep_rev]}), encoding="utf-8"
    )
    d2 = dossier.Dossiers(dos_root, clock=lambda: t_set + 605_000)
    rev_res = tracking.archive_settled_live_executions(d2, exec_status_path=wb.config.exec_status_path, service=_svc)
    assert any(r.get("state") == "LIVE_EXECUTION_REVISED" for r in rev_res)

    # Compact to stamp cold_archived_at_ms -> real backend cold archive state
    wb.clock_ms = lambda: t_set + 605_000
    wb.config.exec_status_path.write_text(json.dumps({
        "schema": "astra_exec_status@1",
        "generated_at_ms": t_set + 605_000,
        "facts_asof_ms": t_set + 605_000,
        "mode": "LIVE",
        "health": "OK",
        "writes_enabled": True,
        "history_episodes": [settled_ep_rev],
    }), encoding="utf-8")
    wb.compact_locked(t_set + 605_000)

    lock_list_payload = wb.locked_candidate_list()
    lock_detail_payload = wb.locked_candidate_detail(lce_id, include_raw=False)
    assert isinstance(lock_detail_payload["episode"].get("cold_archived_at_ms"), int)
    assert isinstance(lock_detail_payload.get("live_execution"), dict)
    assert lock_detail_payload["ai_dossier_management"]["live_execution_archive"]["revision_count"] == 1
    hand_rev = tracking.hand_path(dos_root, did, hid)
    audit_det = tracking.audit_record(hand_rev, t_set + 605_000, None, detail=True, exec_status_path=wb.config.exec_status_path)
    assert audit_det["live_execution_archive"]["revision_count"] == 1

    out = _run_node(
        """
        const auditBox = document.createElement("div");
        P.renderPlayerAudit(auditBox, {
          cards: [p.audit_det],
          detail: p.audit_det,
          ref: P.playerRef(p.audit_det),
          currentRef: P.playerRef(p.audit_det),
          expanded: new Set(["source"]),
        }, {
          authenticated: true,
          modelInputUrl: (did, hid, file) => `/api/workbench/player-audit/${did}/${hid}/${file}`,
        });
        const links = walk(auditBox).filter((x) => x.tagName === "a").map((x) => x.attrs.href);
        const lockTbl = L.lockList(p.lock_list.episodes, { renderDetail: () => document.createElement("div") }).textContent;
        const lockDet = L.lockDetail(p.lock_detail, { session: false }).textContent;
        const lockDetEmptyTrades = L.lockDetail({ ...p.lock_detail, trades: [] }, { session: false }).textContent;
        const superAuditBox = document.createElement("div");
        const superAudit = {
          ...p.audit_det,
          archive: { ...(p.audit_det.archive || {}), supersedes_archive_basis: "UNENTERED_EXPIRED_OFFICIAL", supersedes_export_id: "exp_old" },
          live_execution_archive: { ...p.audit_det.live_execution_archive, actual_exit_reason: null, terminal_outcome: "EARLY_FLAT_SETTLED" },
          events: [
            ...(p.audit_det.events || []),
            { kind: "ENTRY_REVALIDATED", recorded_at_ms: 1_796_200_000_000, summary: "ok" },
            { kind: "LIVE_EXECUTION_ARCHIVED", recorded_at_ms: 1_796_200_010_000, summary: "arch" },
            { kind: "CORRECTION", recorded_at_ms: 1_796_200_020_000, summary: "corr" },
          ],
        };
        P.renderPlayerAudit(superAuditBox, {
          cards: [superAudit], detail: superAudit, ref: P.playerRef(superAudit), currentRef: P.playerRef(superAudit), expanded: new Set(),
        }, { authenticated: true, modelInputUrl: (did, hid, file) => `/api/workbench/player-audit/${did}/${hid}/${file}` });
        const nativeEps = p.lock_list.episodes.filter((e) => !e?.synthesized);
        const coldCount = nativeEps.filter((e) => F.isNum(e?.cold_archived_at_ms)).length;
        const hotCount = nativeEps.length - coldCount;
        const capHint = coldCount > 0 ? `（本地追踪存储：热态 ${hotCount} 条 / 冷归档 ${coldCount} 条）` : "";
        return {
          auditText: auditBox.textContent,
          links,
          lockTbl,
          lockDet,
          lockDetEmptyTrades,
          superAuditText: superAuditBox.textContent,
          capHint,
        };
        """,
        {"audit_det": audit_det, "lock_list": lock_list_payload, "lock_detail": lock_detail_payload},
    )
    assert "实盘执行结算归档" in out["auditText"]
    assert "+0.002850 BTC" in out["auditText"]
    assert "已修订 1 次 · 第 1 版" in out["auditText"]
    assert "实盘结算已修订" in out["auditText"]
    assert "到期机械判卷（研究反事实对照 · 非实盘盈亏）" in out["auditText"]
    assert "若该局为历史纯影子记录（未在主网成交）" not in out["auditText"]
    assert "live_settlement_revisions/" in out["auditText"]
    assert not any("live_settlement_revisions" in (href or "") for href in out["links"])
    assert "冷归档" in out["lockTbl"]
    assert "转入冷归档（不占用热槽位与热样本预算" in out["lockDet"]
    assert "已修订 1 次（第 1 版" in out["lockDet"]
    assert "实际成交 1 笔" in out["lockDetEmptyTrades"]
    assert "已从 未入场到期归档 升级覆盖（原导出 exp_old）" in out["superAuditText"]
    assert "入场前再核验通过" in out["superAuditText"]
    assert "实盘执行已归档" in out["superAuditText"]
    assert "事后修订记录" in out["superAuditText"]
    assert "实际退出方式提前平仓" in out["superAuditText"]
    assert "热态 0 条 / 冷归档 1 条" in out["capHint"]


def test_v3_historical_production_dossiers_1129_1130_1201_and_legacy_compat(tmp_path: Path) -> None:
    copy_src = Path(__file__).resolve().parent / "fixtures" / "historical_dossiers_20261129_1201"
    dos_root = tmp_path / "hist_dos"
    target_dids = ("Deribit_BTC_20261129T080000Z", "Deribit_BTC_20261130T080000Z", "Deribit_BTC_20261201T080000Z")
    if copy_src.is_dir() and all((copy_src / did).is_dir() for did in target_dids):
        for did in target_dids:
            shutil.copytree(copy_src / did, dos_root / "dossiers" / did)
    else:
        for idx, did in enumerate(target_dids):
            t_dec = 1_795_968_000_000 + idx * DAY
            exp_ts = t_dec + 16 * 3_600_000
            hid = f"hand_{idx + 1:024x}"
            _seed_locked_live_hand(dos_root, did=did, hid=hid, decided_at_ms=t_dec, expiry_ms=exp_ts, ep_id=f"ep_h_{idx}")

    d = dossier.Dossiers(dos_root, clock=lambda: 1_796_250_000_000)
    idx_res = tracking.audit_index(dos_root, d.clock(), set())
    assert idx_res["hands"]
    details = [
        tracking.audit_record(tracking.hand_path(dos_root, card["dossier_id"], card["hand_id"]), d.clock(), None, detail=True)
        for card in idx_res["hands"]
    ]

    # Add a synthetic pre-G1 legacy live locked row (no actual_exit_reason, no revision, no cold_archived_at_ms)
    legacy_row = {
        "episode_id": "exec_legacy_1",
        "synthesized": True,
        "status": "expired",
        "contract": {"side": "put", "short_strike_usd": 90000, "long_strike_usd": 88000, "width_usd": 2000, "quantity_btc": 0.1, "expiry_ms": 1_795_000_000_000},
        "live_execution": {
            "exec_episode_id": "ep_legacy_1",
            "mode": "LIVE",
            "ep_filled_btc": 0.1,
            "es_filled_btc": 0.1,
            "matched_qty_btc": 0.1,
            "cashflow_settled": True,
            "exit_latch_reason": "M1_MECHANICAL",
            "terminal_outcome": "EARLY_FLAT_SETTLED",
            "realized_pnl_btc": 0.00012,
        },
        "outcome": {"basis": "live_realized", "pnl_btc": 0.00012},
    }

    out = _run_node(
        """
        const audits = p.details.map((det) => {
          const box = document.createElement("div");
          P.renderPlayerAudit(box, {
            cards: p.cards,
            detail: det,
            ref: P.playerRef(det),
            currentRef: p.cards[0] ? P.playerRef(p.cards[0]) : null,
            expanded: new Set(),
          }, {
            authenticated: true,
            modelInputUrl: (did, hid, file) => `/api/workbench/player-audit/${did}/${hid}/${file}`,
          });
          for (const el of walk(box)) { if (el.tagName === "pre") el.textContent = ""; }
          return box.textContent;
        });
        const legTbl = L.lockList([p.legacy_row], { renderDetail: () => document.createElement("div") }).textContent;
        return { audits, legTbl };
        """,
        {"cards": idx_res["hands"], "details": details, "legacy_row": legacy_row},
    )
    for txt in out["audits"]:
        assert "undefined" not in txt and "NaN" not in txt and "null" not in txt
    assert "已结清 · M1 机械退出" in out["legTbl"]

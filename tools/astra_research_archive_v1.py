"""Research archive E0: frozen samples for the long-horizon researcher (docs/opus/08, 2026-10-20).

One tick (every 10 minutes from a systemd timer) does what is due, in this order:

- cases:    once per UTC hour per side, the displayed candidate's frozen case file
- ledger:   for every contract seen since it first appeared until expiry, one compact row
            every 30 minutes, plus a row on a material change, plus every tick in the
            last 3 hours before expiry
- outcomes: after expiry, the delivery price, the payout, each frozen case's result, and
            the 1-minute index path statistics from first sighting to expiry
- structure / flow: every expiry within 56 hours, each strike's open interest and quotes, and the
            trades since the last tick summed per strike (docs/opus/32 step 1)
- inquiry:  at the scheduled hours (UTC 02, 14), the inquirer's output for that hour's case
            (last, so a slow model call never costs the ledger or outcomes their tick)
- inbox:    researcher submissions are validated, stamped and registered (E2)

Everything is append-only. Each written file or line is recorded in chain.jsonl with its
sha256 and the previous entry's hash; verify() re-walks the chain and every recorded line.
A sample is one contract (two legs + expiry) from first sighting to expiry; contracts of
one expiry share the delivery price, so statistics should cluster by expiry day.
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import importlib
import json
import math
import os
import re
import time
import urllib.parse
import zlib
from contextlib import contextmanager
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

if __package__:
    from . import astra_case_file_v1 as case_file_core
    from . import astra_deribit_cooldown_v1 as deribit_cooldown
    from . import astra_evidence_qual_v1 as evidence_qual
    from . import astra_commercial_math_v17 as commercial_math
    from . import astra_underwriting_v20 as underwriting_core
    from . import astra_inquiry_v1 as inquiry
    from . import astra_market_baseline_v1 as market_baseline
    from . import astra_research_inbox_v1 as research_inbox
    from . import astra_research_validation_v1 as research_validation
    from . import astra_research_promotion_v1 as research_promotion
    from . import astra_research_scorecards_v1 as research_scorecards
    from . import astra_event_calendar_v1 as event_calendar
    from . import astra_session_clock_v1 as session_clock
    from . import astra_expiry_structure_v1 as expiry_structure
    from . import astra_level_behaviour_v1 as level_behaviour
    from . import astra_player_v1 as player
    from . import astra_underwriting_discovery_v20 as discovery
else:
    import astra_case_file_v1 as case_file_core
    import astra_deribit_cooldown_v1 as deribit_cooldown
    import astra_evidence_qual_v1 as evidence_qual
    import astra_commercial_math_v17 as commercial_math
    import astra_underwriting_v20 as underwriting_core
    import astra_inquiry_v1 as inquiry
    import astra_market_baseline_v1 as market_baseline
    import astra_research_inbox_v1 as research_inbox
    import astra_research_validation_v1 as research_validation
    import astra_research_promotion_v1 as research_promotion
    import astra_research_scorecards_v1 as research_scorecards
    import astra_event_calendar_v1 as event_calendar
    import astra_session_clock_v1 as session_clock
    import astra_expiry_structure_v1 as expiry_structure
    import astra_level_behaviour_v1 as level_behaviour
    import astra_player_v1 as player
    import astra_underwriting_discovery_v20 as discovery

SCHEMA_ROW = "ledger_row@0.1"
# research fields added to ledger rows (user-approved 2026-10-20, Cici's pp-ledger-fields); additive
LEDGER_FIELDS = "ledger_research_fields@0.4"   # 0.2: session clock and entry warnings; 0.3: busy-window note
# 0.4: the page card's vetoes and cautions (astra_unsuitable_v1.card; docs/opus/28 G10)
# components the user may register by hand (protocol-register): the research protocol and the rules
# of the selection game (docs/opus/27, 28); code versions are observed, never registered by hand
REGISTRABLE = ("research_protocol", "scoring_rules", "inquirer_prompt", "rulebook", "player_prompt", "selection_scorecard")
TAKER_FEE_BTC = 0.0003            # Deribit BTC option taker fee per contract, capped at 12.5% of the price
TAKER_FEE_PRICE_CAP = 0.125
EVENT_LOOKAHEAD_MS = 7 * 24 * 3_600_000
SCHEMA_OUTCOME = "episode_outcome@0.1"
SCHEMA_CHAIN = "archive_chain@0.1"
SCHEMA_DECISION = "decision_event@0.2"   # 0.2: actor, expiry, round, case, action (docs/opus/34 §2.4)
SCHEMA_INDEX = "episode_index@0.1"
SCHEMA_PROTOCOL = "protocol_version@0.1"
HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
YEAR_MS = 365.0 * 24 * HOUR_MS
BASE_INTERVAL_MS = 30 * 60_000
NEAR_EXPIRY_MS = 3 * HOUR_MS
DISTANCE_TRIGGER_PP = 0.25
TRIGGER_STATES = ("space_gate", "m_die_level", "gamma_regime")
INQUIRY_HOURS_UTC = (2, 14)
INQUIRY_WINDOW_MS = 45 * 60_000
INQUIRY_TIMEOUT_S = 240
PLAYER_TIMEOUT_S = 300
STALE_PLAYER_RUNNING_MS = 1800_000
NEW_CONTRACT_INQUIRY_MS = 2 * HOUR_MS   # a contract with no questions yet gets them in its first hours
NEW_CONTRACT_INQUIRY_DAILY_MAX = 8       # unscheduled runs per UTC day, both sides together
OUTCOME_DELAY_MS = 10 * 60_000
OUTCOME_GIVE_UP_MS = 12 * HOUR_MS
VALIDATION_AT_UTC = (9, 30)   # after the 08:00 settlement and its outcomes
INDEX_KEEP_CLOSED_MS = 3 * 24 * HOUR_MS
LINE_KINDS = {"ledger", "outcome", "submission", "submission_rejected", "decision", "protocol", "validation",
              "promotion", "structure", "flow", "level", "band_snapshot"}
FILE_KINDS = {"case", "inquiry", "legacy", "path"}
PUBLIC = "https://www.deribit.com/api/v2/"
PUBLIC_PATHS = frozenset({"public/get_order_book", "public/get_delivery_prices", "public/get_index_chart_data",
                          "public/get_book_summary_by_currency", "public/get_last_trades_by_currency_and_time"})
COLLECT_PATHS = frozenset({"public/get_book_summary_by_currency", "public/get_last_trades_by_currency_and_time"})


def _utc(ms: int) -> dt.datetime:
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc)


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


class Archive:
    """Append-only files under root, each file or line recorded in a sha256 hash chain."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.state_path = self.root / "_state" / "state.json"
        self.head_path = self.root / "_state" / "chain_head"
        self.chain_path = self.root / "chain.jsonl"

    def load_state(self) -> dict[str, Any]:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        return {"contracts": {}, "cases": {}, "inquiry": {}, "outcomes_done": []}

    def save_state(self, state: Mapping[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_name("state.json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def _scan_head(self) -> str:
        last = None
        if self.chain_path.exists():
            with self.chain_path.open("rb") as handle:
                for line in handle:
                    if line.strip():
                        last = line
        return json.loads(last)["entry_sha256"] if last else "0" * 64

    def _last_chain_hash(self) -> str:
        # the head file is a cache of the chain's last entry; the chain itself stays authoritative
        if self.head_path.exists() and self.chain_path.exists():
            head = self.head_path.read_text(encoding="utf-8").split()
            if len(head) == 2 and head[1] == str(self.chain_path.stat().st_size):
                return head[0]
        return self._scan_head()

    def _chain(self, rel: str, content_sha: str, at_ms: int, kind: str) -> None:
        prev = self._last_chain_hash()
        entry = {"schema": SCHEMA_CHAIN, "at_ms": at_ms, "kind": kind, "path": rel,
                 "content_sha256": content_sha, "prev_sha256": prev}
        entry["entry_sha256"] = hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()
        self.chain_path.parent.mkdir(parents=True, exist_ok=True)
        with self.chain_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
        self.head_path.parent.mkdir(parents=True, exist_ok=True)
        self.head_path.write_text(f"{entry['entry_sha256']} {self.chain_path.stat().st_size}", encoding="utf-8")

    def _chained_paths(self) -> set[str]:
        if not self.chain_path.exists():
            return set()
        return {json.loads(l)["path"] for l in self.chain_path.read_text(encoding="utf-8").splitlines() if l.strip()}

    def write_new(self, rel: str, data: bytes, *, at_ms: int, kind: str) -> str:
        """Write a new file; an existing path is never overwritten. A file left unchained by a
        crash between write and chain is adopted only when its bytes are identical."""
        path = self.root / rel
        sha = hashlib.sha256(data).hexdigest()
        if path.exists():
            if hashlib.sha256(path.read_bytes()).hexdigest() == sha and rel not in self._chained_paths():
                self._chain(rel, sha, at_ms, kind)
                return sha
            raise FileExistsError(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        os.chmod(path, 0o640)
        self._chain(rel, sha, at_ms, kind)
        return sha

    def append_line(self, rel: str, row: Mapping[str, Any], *, at_ms: int, kind: str) -> str:
        line = (json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        with path.open("ab") as handle:
            handle.write(line)
        if new:
            os.chmod(path, 0o640)
        sha = hashlib.sha256(line).hexdigest()
        self._chain(rel, sha, at_ms, kind)
        return sha

    def verify(self) -> dict[str, Any]:
        """Re-walk the chain: links, entry hashes, whole files, and every appended line in order."""
        prev, count, bad = "0" * 64, 0, []
        if not self.chain_path.exists():
            return {"ok": True, "entries": 0, "problems": []}
        expected_lines: dict[str, list[str]] = {}
        for line in self.chain_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            body = {k: v for k, v in entry.items() if k != "entry_sha256"}
            if entry.get("prev_sha256") != prev:
                bad.append({"path": entry.get("path"), "problem": "broken_link"})
            if hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest() != entry.get("entry_sha256"):
                bad.append({"path": entry.get("path"), "problem": "entry_hash"})
            if entry.get("kind") in FILE_KINDS:
                path = self.root / entry["path"]
                if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != entry["content_sha256"]:
                    bad.append({"path": entry["path"], "problem": "content_changed_or_missing"})
            elif entry.get("kind") in LINE_KINDS:
                expected_lines.setdefault(entry["path"], []).append(entry["content_sha256"])
            prev = entry.get("entry_sha256")
            count += 1
        for rel, hashes in expected_lines.items():
            path = self.root / rel
            lines = path.read_bytes().splitlines(keepends=True) if path.exists() else []
            for i, expected in enumerate(hashes):
                if i >= len(lines) or hashlib.sha256(lines[i]).hexdigest() != expected:
                    bad.append({"path": rel, "line": i, "problem": "line_changed_or_missing"})
                    break
            if len(lines) > len(hashes):
                bad.append({"path": rel, "problem": "unchained_extra_lines", "count": len(lines) - len(hashes)})
        return {"ok": not bad, "entries": count, "problems": bad}


def contract_key(contract: Mapping[str, Any]) -> str:
    return f"{contract.get('short_instrument')}|{contract.get('long_instrument')}"


def _valid_contract(contract: Mapping[str, Any]) -> bool:
    return (contract.get("side") in {"put", "call"} and _num(contract.get("short_strike_usd"))
            and _num(contract.get("long_strike_usd")) and isinstance(contract.get("expiry_ms"), int)
            and bool(contract.get("short_instrument")) and bool(contract.get("long_instrument")))


def _program_states(view: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if view is None:
        return None
    facts = ((view.get("market_context") or {}).get("market_facts")) or {}
    gex = ((facts.get("space_context") or {}).get("gex_info")) or {}
    vp = facts.get("volume_price") or {}
    gate = view.get("space_gate") or {}
    return {"space_gate": gate.get("producer_state") or gate.get("state"),
            "m_die_level": (facts.get("m_die") or {}).get("level"),
            "gamma_regime": (facts.get("gamma_regime") or {}).get("regime"),
            "gex_market_state": gex.get("market_state"), "flip_usd": _num(gex.get("flip_point")),
            "tmv_24h": (vp.get("tmvf_24h") or {}).get("final_state"),
            "tmv_48h": (vp.get("tmvf_48h") or {}).get("final_state"),
            "micro_flow": vp.get("micro_flow_effect") or (facts.get("flow") or {}).get("micro_flow_effect")}


def ledger_row(record: Mapping[str, Any], short_book: Mapping[str, Any], long_book: Mapping[str, Any],
               states: Mapping[str, Any] | None, *, now_ms: int, displayed: bool | None,
               locked: bool | None = None) -> dict[str, Any]:
    side, ks, kl = record["side"], float(record["short_strike_usd"]), float(record["long_strike_usd"])
    index = _num(short_book.get("index_price")) or _num(long_book.get("index_price"))
    forward = _num(short_book.get("underlying_price")) or _num(long_book.get("underlying_price"))
    bid, ask = _num(short_book.get("best_bid_price")), _num(long_book.get("best_ask_price"))
    credit = bid - ask if bid is not None and ask is not None else None
    sm, lm = _num(short_book.get("mark_price")), _num(long_book.get("mark_price"))
    base = market_baseline.baseline(
        side=side, short_strike=ks, long_strike=kl, forward_usd=forward, valuation_ms=now_ms,
        expiry_ms=int(record["expiry_ms"]), short_iv_pct=short_book.get("mark_iv"), long_iv_pct=long_book.get("mark_iv"),
        short_delta=(short_book.get("greeks") or {}).get("delta"), long_delta=(long_book.get("greeks") or {}).get("delta"),
        short_mark_btc=sm, long_mark_btc=lm, net_credit_btc=credit if credit and credit > 0 else None,
        width_usd=abs(ks - kl))
    probs = base.get("probabilities") or {}
    boundaries = probs.get("loss_boundaries_usd") or []
    pct = (lambda k: (k / index - 1.0) * 100.0 if index and k else None)
    leg = lambda b: {k: b.get(k) for k in ("best_bid_price", "best_ask_price", "mark_price", "mark_iv")} | {
        "delta": (b.get("greeks") or {}).get("delta"), "timestamp": b.get("timestamp")}
    return {
        "schema": SCHEMA_ROW, "at_ms": now_ms, "contract_key": record["key"], "side": side,
        "expiry_ms": record["expiry_ms"], "displayed": displayed, "locked": locked,
        "short": leg(short_book), "long": leg(long_book),
        "credit_bid_ask_btc": credit, "mark_spread_btc": (sm - lm) if sm is not None and lm is not None else None,
        "index_usd": index, "forward_usd": forward,
        "short_from_index_pct": pct(ks), "long_from_index_pct": pct(kl),
        "breakeven_from_index_pct": pct(boundaries[0]) if boundaries else None,
        "baseline_status": base.get("status"),
        "p_itm_short": probs.get("p_itm_short"), "p_touch_short": probs.get("p_touch_short"),
        "p_loss": probs.get("p_loss"), "p_max_loss": probs.get("p_max_loss"),
        "states": dict(states) if states is not None else None,
        "view_available": states is not None,
    }


def _m(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def market_context(view: Mapping[str, Any] | None, index_points: Any, *, now_ms: int | None = None) -> dict[str, Any]:
    """View-level inputs shared by every contract's research fields in one tick; tolerant of
    any shape (a malformed input only leaves its fields None)."""
    view = _m(view)
    facts = _m(_m(view.get("market_context")).get("market_facts"))
    gex = _m(_m(facts.get("space_context")).get("gex_info"))
    expiry_gamma = _m(view.get("expiry_gamma"))
    by_expiry = {}
    for row in _m(expiry_gamma.get("by_expiry")).values():
        if isinstance(row, Mapping) and isinstance(row.get("expiry_ms"), int):
            by_expiry[row["expiry_ms"]] = row
    points = []
    for point in index_points if isinstance(index_points, list) else []:
        if isinstance(point, (list, tuple)) and len(point) == 2 and _num(point[0]) is not None and _num(point[1]):
            points.append((int(point[0]), float(point[1])))
    warnings, cards = {}, {}
    for item in view.get("candidates") or []:
        contract = _m(_m(_m(item).get("snapshot")).get("contract"))
        if contract.get("short_instrument") and contract.get("long_instrument"):
            key = f"{contract['short_instrument']}|{contract['long_instrument']}"
            warnings[key] = _m(item).get("entry_warnings")
            cards[key] = _m(item).get("unsuitable")
    upcoming = [e for e in event_calendar.events() if now_ms is None or e["at_ms"] > now_ms]
    return {"by_expiry": by_expiry, "realized_vol": _m(expiry_gamma.get("realized_vol")), "gex": gex,
            "index_points": sorted(points), "upcoming_events": upcoming, "warnings": warnings, "unsuitable": cards,
            "calendar_complete_7d": not event_calendar.coverage_gaps(now_ms + EVENT_LOOKAHEAD_MS, now_ms)
            if now_ms is not None else False}


def _index_change(points: list[tuple[int, float]], now_ms: int, back_ms: int, current: float | None) -> float | None:
    """Percent change of the index from back_ms ago to now; None without a point within 5 minutes."""
    target = now_ms - back_ms
    best = None
    for t, p in points:
        if abs(t - target) <= 5 * 60_000 and (best is None or abs(t - target) < abs(best[0] - target)):
            best = (t, p)
    return (current / best[1] - 1.0) * 100.0 if best and current else None


def research_fields(record: Mapping[str, Any], row: Mapping[str, Any], ctx: Mapping[str, Any], *,
                    now_ms: int) -> dict[str, Any]:
    """Mechanism fields for hypotheses (σ distance, IV vs RV, compensation after fee, this
    expiry's walls, macro events, recent index moves), all from data the tick already holds.
    A field without its inputs is None."""
    side, ks = record["side"], float(record["short_strike_usd"])
    expiry = int(record["expiry_ms"])
    adverse = 1.0 if side == "call" else -1.0
    hours = (expiry - now_ms) / HOUR_MS
    pct = row.get("short_from_index_pct")
    cushion = adverse * pct if pct is not None else None          # > 0: the short leg is still out of the money
    erow = ctx["by_expiry"].get(expiry) or {}
    atm = _num(erow.get("atm_iv_pct"))
    move = atm * math.sqrt(hours / 8760.0) if atm and hours > 0 else None
    rv = ctx["realized_vol"]
    rv24, rv7 = _num(rv.get("rv_24h_pct")), _num(rv.get("rv_7d_pct"))
    gex = ctx["gex"]
    label = case_file_core.expiry_label(expiry)
    rr = next((_num(r.get("rr")) for r in gex.get("rr_skew") or []
               if isinstance(r, Mapping) and label and r.get("expiry") == label), None)
    short, long = row.get("short") or {}, row.get("long") or {}
    bid, ask = _num(short.get("best_bid_price")), _num(long.get("best_ask_price"))
    fee = (min(TAKER_FEE_BTC, TAKER_FEE_PRICE_CAP * bid) + min(TAKER_FEE_BTC, TAKER_FEE_PRICE_CAP * ask)) \
        if bid is not None and ask is not None else None
    credit, spread = row.get("credit_bid_ask_btc"), row.get("mark_spread_btc")
    after_fee = credit - fee if credit is not None and fee is not None else None
    # the case file's L2.compensation is only defined for a positive credit
    ratio = after_fee / spread if after_fee is not None and after_fee > 0 and spread and spread > 0 else None
    tier = None if ratio is None else "rich" if ratio >= market_baseline.COMPENSATION_RICH_AT else \
        "thin" if ratio < market_baseline.COMPENSATION_THIN_BELOW else "fair"
    walls = erow.get("walls") or {}
    wall = _num(walls.get("gamma_call" if side == "call" else "gamma_put"))
    pin, index = _num(walls.get("pin")), row.get("index_usd")
    upcoming = [e for e in ctx.get("upcoming_events") or [] if e["at_ms"] > now_ms]
    nxt = upcoming[0] if upcoming and upcoming[0]["at_ms"] - now_ms <= EVENT_LOOKAHEAD_MS else None
    # nothing within 7 days of a complete calendar is a value (capped at 168 h, kind "none"), not missing
    quiet = nxt is None and ctx.get("calendar_complete_7d")
    gaps_to_expiry = event_calendar.coverage_gaps(expiry, now_ms)
    return {
        "fields_version": LEDGER_FIELDS,
        "expiry_atm_iv_pct": atm, "expected_move_pct": move, "short_cushion_pct": cushion,
        "distance_in_moves": cushion / move if cushion is not None and move else None,
        "rv_24h_pct": rv24, "rv_7d_pct": rv7,
        "iv_minus_rv_24h": atm - rv24 if atm is not None and rv24 is not None else None,
        "dvol": _num(gex.get("dvol")), "iv_percentile": _num(gex.get("iv_percentile")), "rr_25d_expiry": rr,
        "entry_fee_btc": fee, "credit_after_fee_btc": after_fee, "comp_ratio_after_fee": ratio, "comp_tier": tier,
        "gamma_wall_usd": wall,
        "gamma_wall_vs_short_pct": adverse * (wall - ks) / ks * 100.0 if wall else None,
        "pin_from_index_pct": (pin / index - 1.0) * 100.0 if pin and index else None,
        "hours_to_next_event": (nxt["at_ms"] - now_ms) / HOUR_MS if nxt else EVENT_LOOKAHEAD_MS / HOUR_MS if quiet else None,
        "next_event_kind": nxt["kind"] if nxt else "none" if quiet else None,
        "event_before_expiry": None if gaps_to_expiry else any(now_ms < e["at_ms"] < expiry for e in upcoming),
        "index_chg_1h_pct": _index_change(ctx["index_points"], now_ms, HOUR_MS, index),
        "index_chg_4h_pct": _index_change(ctx["index_points"], now_ms, 4 * HOUR_MS, index),
        **_session_fields(now_ms, expiry),
        **_warning_fields((ctx.get("warnings") or {}).get(record.get("key"))),
        **_veto_fields((ctx.get("unsuitable") or {}).get(record.get("key"))),
    }


def _veto_fields(card: Any) -> dict[str, Any]:
    """The displayed candidate's page card (astra_unsuitable_v1.card): its veto and caution codes.
    Contracts not on the page, and a failed card, get nulls. The frozen case's `selection` is the
    Decision Path's V (a wider data check); this is the page card, recorded on every row."""
    if not isinstance(card, Mapping) or card.get("error_type") or not isinstance(card.get("items"), list):
        return {"veto_any": None, "veto_codes": None, "caution_codes": None, "veto_rules": None}
    items = [i for i in card["items"] if isinstance(i, Mapping)]
    vetoes = [str(i.get("code")) for i in items if i.get("kind") == "veto"]
    return {"veto_any": bool(vetoes), "veto_codes": vetoes,
            "caution_codes": [str(i.get("code")) for i in items if i.get("kind") == "caution"],
            "veto_rules": card.get("schema")}


def _session_fields(now_ms: int, expiry: int) -> dict[str, Any]:
    try:
        clock = session_clock.reading(now_ms, expiry)
        return {"session_phase": clock["phase"]["code"], "remaining_clock_factor": clock["remaining_clock_factor"],
                "session_clock": session_clock.SCHEMA}
    except Exception:
        return {"session_phase": None, "remaining_clock_factor": None, "session_clock": None}


def _warning_fields(block: Any) -> dict[str, Any]:
    """The displayed candidate's entry warnings (docs/opus/13), copied from the read view;
    contracts not on the page get nulls. warning_any counts the vetoes only: the busy window
    is a holding note from entry_warnings@0.2 (docs/opus/22), recorded as note_busy_window;
    warning_busy_window keeps the @0.1 veto and is null under @0.2."""
    out = {"warning_any": None, "warning_term_inversion": None, "warning_premium_thickening": None,
           "warning_busy_window": None, "warning_rules": None, "note_busy_window": None}
    if not isinstance(block, Mapping) or not isinstance(block.get("warnings"), list):
        return out
    out["warning_rules"] = block.get("rules")   # threshold versions stay separable in later validation
    by_code = {w.get("code"): w.get("triggered") for w in block["warnings"] if isinstance(w, Mapping)}
    out.update({"warning_term_inversion": by_code.get("term_inversion"),
                "warning_premium_thickening": by_code.get("premium_thickening"),
                "warning_busy_window": by_code.get("busy_window_thin_cushion")})
    if block.get("rules") != "entry_warnings@0.1":   # from @0.2 the busy window is a note, not a veto
        by_code.pop("busy_window_thin_cushion", None)
    note = next((n for n in block.get("notes") or [] if isinstance(n, Mapping) and n.get("code") == "busy_window"), None)
    out["note_busy_window"] = note.get("active") if note is not None else None
    known = [v for v in by_code.values() if v is not None]
    out["warning_any"] = True if any(known) else (False if len(known) == len(by_code) and by_code else None)
    return out


def _crossed(prev: float | None, cur: float | None) -> bool:
    return prev is not None and cur is not None and (prev > 0) != (cur > 0)


def change_detail(last: Mapping[str, Any] | None, row: Mapping[str, Any]) -> list[str]:
    """What changed since the last written row: crossed_<leg>, distance, state:<name>,
    displayed, locked. Empty when nothing material changed."""
    if last is None:
        return []
    detail = []
    for key, name in (("short_from_index_pct", "crossed_short"), ("breakeven_from_index_pct", "crossed_breakeven"),
                      ("long_from_index_pct", "crossed_long")):
        if _crossed(last.get(key), row.get(key)):
            detail.append(name)
    a, b = last.get("short_from_index_pct"), row.get("short_from_index_pct")
    if a is not None and b is not None and abs(a - b) > DISTANCE_TRIGGER_PP:
        detail.append("distance")
    # program states and display only compare when both sides read the view
    if last.get("states") is not None and row.get("states") is not None:
        detail += [f"state:{k}" for k in TRIGGER_STATES if last["states"].get(k) != row["states"].get(k)]
        if last.get("displayed") is not None and row.get("displayed") is not None \
                and last["displayed"] != row["displayed"]:
            detail.append("displayed")
    if last.get("locked") is not None and row.get("locked") is not None and last["locked"] != row["locked"]:
        detail.append("locked")
    return detail


def row_trigger(last: Mapping[str, Any] | None, row: Mapping[str, Any], *, now_ms: int) -> str | None:
    if last is None:
        return "first"
    if int(row["expiry_ms"]) - now_ms <= NEAR_EXPIRY_MS:
        return "near_expiry"
    if now_ms - int(last["at_ms"]) >= BASE_INTERVAL_MS:
        return "base"
    return "change" if change_detail(last, row) else None


def path_stats(record: Mapping[str, Any], points: list[list[float]], delivery: float) -> dict[str, Any]:
    """Index from first sighting to expiry: touch, closest approach, adverse excursion, RV."""
    start, end = int(record["first_seen_ms"]), int(record["expiry_ms"])
    series = sorted((int(t), float(p)) for t, p in points if start <= int(t) <= end and p)
    if len(series) < 2:
        return {"status": "insufficient_path", "points": len(series)}
    ks, kl, side = float(record["short_strike_usd"]), float(record["long_strike_usd"]), record["side"]
    prices = [p for _, p in series]
    adverse = (lambda p: (ks - p) / ks * 100.0) if side == "put" else (lambda p: (p - ks) / ks * 100.0)
    beyond = (lambda p, k: p <= k) if side == "put" else (lambda p, k: p >= k)
    steps = [(b[0] - a[0], a, b) for a, b in zip(series, series[1:])]
    touched = [t for t, p in series if beyond(p, ks)]
    rets = [(math.log(b[1] / a[1]), d) for d, a, b in steps if a[1] > 0 and b[1] > 0 and d > 0]
    span = sum(d for _, d in rets)
    rv = math.sqrt(sum(r * r for r, _ in rets) / (span / YEAR_MS)) if rets and span else None
    dts = sorted(d for d, _, _ in steps)
    gap = series[0][0] - start
    return {"status": "ok", "points": len(series), "start_ms": series[0][0], "end_ms": series[-1][0],
            "median_step_ms": dts[len(dts) // 2], "coverage_gap_ms": gap,
            "path_complete": gap <= 2 * dts[len(dts) // 2] and end - series[-1][0] <= 2 * dts[len(dts) // 2],
            "min_usd": min(prices), "max_usd": max(prices),
            "touched_short": bool(touched), "first_touch_ms": touched[0] if touched else None,
            "ms_beyond_short": sum(d for d, a, _ in steps if beyond(a[1], ks)),
            "touched_long": any(beyond(p, kl) for p in prices),
            "max_adverse_vs_short_pct": max(adverse(p) for p in prices),
            "settle_vs_short_pct": adverse(delivery), "realized_vol_annual": rv}


class Deribit:
    def __init__(
        self,
        transport: Callable[[str, dict[str, Any]], Any] | None = None,
        *,
        min_book_interval_s: float = 1.05,
        max_rate_limit_waits: int = 1,
        max_cooldown_wait_s: float = 15.0,
        cooldown_default_s: float = 10.0,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._live_transport = transport is None
        self.transport = transport or self._get
        self.min_book_interval_s = max(0.0, float(min_book_interval_s)) if self._live_transport else 0.0
        self.max_rate_limit_waits = max(0, int(max_rate_limit_waits))
        self.max_cooldown_wait_s = max(0.0, float(max_cooldown_wait_s))
        self.cooldown_default_s = max(1.0, float(cooldown_default_s))
        self._monotonic = monotonic
        self._sleep = sleep
        self._last_book_mono: float | None = None
        self._rate_limited_until_mono: float = 0.0
        self._rate_limit_waits_used: int = 0

    @staticmethod
    def _get(path: str, params: dict[str, Any]) -> Any:
        if path not in PUBLIC_PATHS:
            raise ValueError("only audited public read endpoints")
        url = PUBLIC + path + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        timeout = expiry_structure.REQUEST_TIMEOUT_S if path in COLLECT_PATHS else 15
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                body = json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise ValueError(f"DERIBIT_HTTP_429 on {path}") from exc
            raise
        if isinstance(body, dict) and isinstance(body.get("error"), Mapping):
            err = body["error"]
            if err.get("code") == 10028 or err.get("message") == "too_many_requests":
                raise ValueError(f"DERIBIT_HTTP_429 on {path}")
        if not isinstance(body, dict) or body.get("error") or "result" not in body:
            raise ValueError("deribit public " + path + " invalid result")
        return body["result"]

    def _call_public(
        self,
        path: str,
        params: dict[str, Any],
        *,
        allow_retry: bool = False,
        priority: str = "background",
    ) -> Any:
        is_fg = str(priority or "background").lower() in {"foreground", "high", "formal", "quote"}
        req_lane = "foreground" if is_fg else "background"
        if self._live_transport:
            rem_ms = deribit_cooldown.remaining_ms(lane=req_lane)
            if rem_ms > 0:
                max_wait_ms = int(self.max_cooldown_wait_s * 1000)
                if allow_retry and (is_fg or self.min_book_interval_s > 0) and max_wait_ms > 0 and rem_ms <= max_wait_ms:
                    self._sleep((rem_ms / 1000.0) + 0.25)
                    rem_ms = deribit_cooldown.remaining_ms(lane=req_lane)
                if rem_ms > 0:
                    raise ValueError("DERIBIT_HTTP_429 cooldown active")
        attempts = 2 if allow_retry else 1
        for attempt in range(attempts):
            now_m = self._monotonic()
            if self._rate_limited_until_mono > now_m:
                if allow_retry and (is_fg or self.min_book_interval_s > 0) and self._rate_limit_waits_used < self.max_rate_limit_waits:
                    wait_cd = self._rate_limited_until_mono - now_m
                    self._rate_limit_waits_used += 1
                    self._sleep(wait_cd)
                    self._rate_limited_until_mono = 0.0
                    now_m = self._monotonic()
                else:
                    raise ValueError("DERIBIT_HTTP_429 cooldown active")
            if self.min_book_interval_s > 0:
                if self._live_transport:
                    req_bucket = deribit_cooldown.bucket_for_method(path)
                    slot_interval = 0.05 if req_bucket == "general" else (0.15 if is_fg else self.min_book_interval_s)
                    try:
                        deribit_cooldown.reserve_slot(
                            min_interval_s=slot_interval,
                            priority="foreground" if is_fg else "background",
                            bucket=req_bucket,
                            sleep=self._sleep,
                        )
                    except deribit_cooldown.DeribitBudgetYieldError as exc:
                        raise ValueError(f"DERIBIT_BUDGET_YIELD:{exc.wait_ms}ms") from exc
                    if deribit_cooldown.remaining_ms(lane=req_lane) > 0:
                        raise ValueError("DERIBIT_HTTP_429 cooldown active")
                if not is_fg and self._last_book_mono is not None:
                    wait_s = self._last_book_mono + self.min_book_interval_s - self._monotonic()
                    if wait_s > 0:
                        self._sleep(wait_s)
            self._last_book_mono = self._monotonic()
            try:
                return self.transport(path, params)
            except Exception as exc:
                if "DERIBIT_HTTP_429" in str(exc) or getattr(exc, "code", None) in {429, "DERIBIT_HTTP_429"}:
                    self._rate_limited_until_mono = self._monotonic() + self.cooldown_default_s
                    now_cd_ms = int(time.time() * 1000)
                    deribit_cooldown.record_cooldown(
                        cooldown_until_ms=now_cd_ms + int(self.cooldown_default_s * 1000),
                        source="astra_research_archive",
                        reason="DERIBIT_HTTP_429",
                        now_ms=now_cd_ms,
                        lane=req_lane,
                    )
                    if (allow_retry and attempt == 0 and (is_fg or self.min_book_interval_s > 0)
                            and self._rate_limit_waits_used < self.max_rate_limit_waits):
                        self._rate_limit_waits_used += 1
                        self._sleep(self.cooldown_default_s)
                        self._rate_limited_until_mono = 0.0
                        continue
                raise

    def book(self, name: str) -> dict[str, Any]:
        book = self._call_public("public/get_order_book", {"instrument_name": name, "depth": 1}, allow_retry=True)
        if not isinstance(book, dict) or book.get("instrument_name") != name:
            raise ValueError("book mismatch " + name)
        return book

    def delivery(self, expiry_ms: int) -> float | None:
        day = _utc(expiry_ms).strftime("%Y-%m-%d")
        for row in (self._call_public("public/get_delivery_prices", {"index_name": "btc_usd", "count": 10}) or {}).get("data") or []:
            if row.get("date") == day and _num(row.get("delivery_price")):
                return float(row["delivery_price"])
        return None

    def index_path(self, *, priority: str = "background", allow_retry: bool = False) -> list[list[float]]:
        return list(
            self._call_public(
                "public/get_index_chart_data",
                {"index_name": "btc_usd", "range": "2d"},
                allow_retry=allow_retry,
                priority=priority,
            )
            or []
        )

    def book_summary(self) -> list[dict[str, Any]]:
        rows = self._call_public("public/get_book_summary_by_currency", {"currency": "BTC", "kind": "option"})
        if not isinstance(rows, list):
            raise ValueError("book summary malformed")
        return [r for r in rows if isinstance(r, dict)]

    def last_trades(self, start_ms: int, end_ms: int, count: int) -> Any:
        return self._call_public("public/get_last_trades_by_currency_and_time", {
            "currency": "BTC", "kind": "option", "start_timestamp": start_ms, "end_timestamp": end_ms,
            "count": count, "sorting": "asc"})


def instrument_key(contract: Mapping[str, Any]) -> str | None:
    short, long = contract.get("short_instrument"), contract.get("long_instrument")
    return f"{short}|{long}" if short and long else None


def collect_decisions(locked_episodes: list[Mapping[str, Any]], dp_records: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Decision events from workbench: locks (human or ai_shadow) and Decision Path rows."""
    events: list[dict[str, Any]] = []
    human = {"actor": "human", "round": None, "case_id": None, "action": None}
    for ep in locked_episodes:
        contract = ep.get("contract") or {}
        key = instrument_key(contract)
        if not key or not ep.get("episode_id"):
            continue
        shadow = ep.get("ai_shadow")
        is_shadow = isinstance(shadow, Mapping) and bool(shadow)
        actor_meta = {
            "actor": "ai_shadow" if is_shadow else "human",
            "round": None,
            "case_id": None,
            "action": None,
        }
        shadow_detail = (
            {
                k: shadow.get(k)
                for k in ("plan_id", "hand_id", "dossier_id", "decision_id", "lock_mode")
                if shadow.get(k) is not None
            }
            if is_shadow
            else {}
        )
        base = {**actor_meta, "source": "lock", "contract_key": key, "side": contract.get("side"),
                "expiry_ms": contract.get("expiry_ms"), "ref_id": ep["episode_id"]}
        if isinstance(ep.get("created_at_ms"), int):
            events.append({**base, "event": "lock_created", "at_ms": ep["created_at_ms"],
                           "detail": {"candidate_id": ep.get("candidate_id"),
                                      "source_episode_id": ep.get("source_episode_id"),
                                      **shadow_detail}})
        if ep.get("status") != "active" and isinstance(ep.get("stopped_at_ms"), int):
            events.append({**base, "event": "lock_stopped", "at_ms": ep["stopped_at_ms"],
                           "detail": {"status": ep.get("status"), "stop_reason": ep.get("stop_reason"),
                                      **shadow_detail}})
    for row in dp_records:
        contract = row.get("contract") or {}
        key = instrument_key(contract)
        if not key or not row.get("verification_id") or not isinstance(row.get("at_ms"), int):
            continue
        detail = {k: row.get(k) for k in ("conclusion", "verdicts_start", "verdicts_now", "q1_items", "marks",
                                          "settled_after", "entry_after_fee_btc", "outcome", "path_version",
                                          "au_mode", "step_context", "v_items", "limit", "plan")
                  if row.get(k) is not None}
        events.append({**human, "source": "decision_path", "contract_key": key, "side": contract.get("side"),
                       "expiry_ms": contract.get("expiry_ms"), "ref_id": row["verification_id"], "event": row.get("event"), "at_ms": row["at_ms"],
                       "detail": detail})
    return sorted(events, key=lambda e: (e["at_ms"], e["source"], e["ref_id"], e["event"] or ""))


# backfill covers the two rounds only: from 20:00 UTC the day before expiry the candidate (and so every
# frozen case) is already on the next expiry, so the late looks have no structure before collection
BACKFILL_ROUND_HOURS = {"r1": 30, "r2": 18}


def _merged_path(root: Path, expiry_ms: int) -> list[list[float]]:
    """The minute index path of this expiry joined with the previous day's: each file holds the two
    days before its own expiry, and round 1's 24 hours before the reading reach 54 hours back."""
    points: dict[int, float] = {}
    for e in (expiry_ms - DAY_MS, expiry_ms):
        p = root / "paths" / f"{_utc(e).strftime('%Y-%m-%d')}.json.gz"
        if p.exists():
            try:
                for t, v in json.loads(gzip.decompress(p.read_bytes()))["points"]:
                    if v:
                        points[int(t)] = float(v)
            except Exception:
                continue
    return [[t, points[t]] for t in sorted(points)]


LEVEL_ROUND_HOURS = {"r1": 30, "r2": 18, "r16": 16, "late4h": 4, "late1h": 1}
LEVEL_WRITE_MS = 60 * 60_000   # a card is written within an hour of its round; later only the backfill fills it


def _expiry_rows(root: Path, folder: str, expiry_ms: int, field: str) -> list[dict[str, Any]]:
    sel = research_scorecards.selection
    rows = [r for r in sel._lines(root / folder / f"{_utc(expiry_ms).strftime('%Y-%m-%d')}.jsonl")
            if isinstance(r.get(field), int) and r.get("expiry_ms") == expiry_ms]
    return sorted(rows, key=lambda r: r[field])


def write_level_cards(archive: "Archive", *, now_ms: int, points_fn: Callable[[], list[list[float]] | None],
                      errors: list[dict[str, Any]] | None = None) -> int:
    """Level cards at their rounds (docs/opus/34 §4). A round card waits for its side's case, frozen
    within 40 minutes of the round hour, and reads at the freeze instant; when the tolerance runs out
    with no case of this expiry it reads now, with the structure snapshot's walls and no contract.
    A late look (4 h and 1 h before expiry) reads now from the latest snapshot. Data are cut to the
    reading; one card per (expiry, round, side), never rewritten. With no index point within 10 minutes
    before the reading (a failed fetch) the card waits for the next tick inside its hour: a chained card
    is permanent. One card failing never stops the others; its error goes to `errors`."""
    root, sel = archive.root, research_scorecards.selection
    written = 0
    day0 = now_ms // DAY_MS * DAY_MS
    expiries = [e for e in (day0 + d * DAY_MS + 8 * HOUR_MS for d in range(3)) if now_ms < e <= now_ms + 31 * HOUR_MS]
    for expiry in expiries:
        rel = f"levels/{_utc(expiry).strftime('%Y-%m-%d')}.jsonl"
        done = {(r.get("round"), r.get("side")) for r in sel._lines(root / rel)
                if r.get("schema") == level_behaviour.CARD_SCHEMA}
        cache: dict[str, Any] = {}
        for rnd, hours in LEVEL_ROUND_HOURS.items():
            slot = expiry - hours * HOUR_MS
            if not slot <= now_ms < slot + LEVEL_WRITE_MS:
                continue
            for side in (("put", "call") if rnd in ("r1", "r2", "r16") else ("structure",)):
                if (rnd, side) in done:
                    continue
                try:
                    written += _write_level_card(archive, rel, expiry, rnd, side, slot, now_ms, points_fn, cache)
                    done.add((rnd, side))
                except _CardNotDue:
                    continue
                except Exception as exc:
                    if errors is not None:
                        errors.append({"step": "levels", "round": rnd, "side": side,
                                       "error": type(exc).__name__, "detail": str(exc)[:160]})
    return written


class _CardNotDue(Exception):
    """The card waits: its case may still be frozen, or the index path is not there yet."""


def _write_level_card(archive: "Archive", rel: str, expiry: int, rnd: str, side: str, slot: int, now_ms: int,
                      points_fn: Callable[[], list[list[float]] | None], cache: dict[str, Any]) -> int:
    root, sel = archive.root, research_scorecards.selection
    if "snapshots" not in cache:
        cache["snapshots"] = _expiry_rows(root, "structure", expiry, "at_ms")
        cache["flow"] = _expiry_rows(root, "flow", expiry, "to_ms")
    if "points" not in cache:
        cache["points"] = points_fn() or []   # the 2-day index path, fetched only when a card is due
    snapshots, flow_rows, points = cache["snapshots"], cache["flow"], cache["points"]
    case = contract = None
    if side != "structure":
        found = sel._slot_case(root, slot, side, expected_short_delta_target_abs=discovery.DEFAULT_SHORT_DELTA_TARGET_ABS)
        walls = case_entry(found, "L3.expiry_walls") if found else None
        built = ((found or {}).get("build") or {}).get("built_at_ms")
        if (isinstance(walls, Mapping) and walls.get("expiry_ms") == expiry and isinstance(built, int)
                and slot <= built <= slot + research_scorecards.ENTRY_LOOKBACK_MS):
            case, contract, read = found, case_entry(found, "L1.contract"), built
        elif now_ms < slot + research_scorecards.ENTRY_LOOKBACK_MS:
            raise _CardNotDue()   # the side's case may still be frozen in this hour
    if case is None:
        read = now_ms
        snap = expiry_structure._at_or_before(snapshots, read)
        walls = ({**(snap.get("profile") or {}), "expected_move_usd": snap.get("expected_move_usd"),
                  "expiry_ms": expiry} if snap else {})
    cut = [p for p in points if p[0] <= read]
    if not cut or read - cut[-1][0] > level_behaviour.PATH_EDGE_MS:
        raise _CardNotDue()   # no index at the reading: retry next tick, never a permanent gap
    snaps = [s for s in snapshots if s["at_ms"] <= read]
    grid = (snaps[-1].get("strikes") or []) if snaps else []
    card = level_behaviour.build_card(
        expiry_ms=expiry, rnd=rnd, side=side, read_at_ms=read, walls=walls,
        points=cut, case=case, contract=contract,
        strikes=[g["k"] for g in grid if isinstance(g, Mapping) and g.get("k") is not None],
        snapshots=snaps, flow_rows=[r for r in flow_rows if r["to_ms"] <= read])
    archive.append_line(rel, card, at_ms=now_ms, kind="level")
    return 1


def backfill_levels(archive: "Archive", *, now_ms: int, since_ms: int | None = None) -> dict[str, Any]:
    """Level cards and their expiry reviews written after the fact for settled expiries (docs/opus/34
    §3.3), rows marked backfilled. The structure comes from the round's frozen case (L3.expiry_walls,
    same expiry only); open interest, flow and the strike grid (controls) come from structure/ and
    flow/ when collection already covered the reading, cut to the reading; otherwise they are absent
    and data_gaps says before_collection. Written once per (expiry, round, side); a card whose review
    is missing (a crash in between) gets its review from the stored card, late looks included. The
    tick runs it over the last days (since_ms) to write the reviews of the cards it wrote live."""
    root = archive.root
    sel = research_scorecards.selection
    since_day = _utc(since_ms).strftime("%Y-%m-%d") if since_ms is not None else ""
    outcomes = [o for p in sorted((root / "outcomes").glob("*.jsonl")) if p.stem >= since_day for o in sel._lines(p)]
    settled = {}
    for o in outcomes:
        if (o.get("status") == "settled" and isinstance(o.get("expiry_ms"), int) and o["expiry_ms"] <= now_ms
                and (since_ms is None or o["expiry_ms"] >= since_ms)):
            settled.setdefault(o["expiry_ms"], {})[o.get("contract_key")] = o
    report: dict[str, Any] = {"cards": 0, "reviews": 0, "skipped": 0, "no_case": 0, "errors": []}
    for expiry in sorted(settled):
        day = _utc(expiry).strftime("%Y-%m-%d")
        rel = f"levels/{day}.jsonl"
        stored = sel._lines(root / rel)
        cards = {(r.get("round"), r.get("side")): r for r in stored if r.get("schema") == level_behaviour.CARD_SCHEMA}
        reviewed = {(r.get("round"), r.get("side")) for r in stored if r.get("schema") == level_behaviour.REVIEW_SCHEMA}
        if all((rnd, side) in cards for rnd in BACKFILL_ROUND_HOURS for side in ("put", "call")) and set(cards) <= reviewed:
            report["skipped"] += len(cards)   # everything written: nothing to load
            continue
        points = _merged_path(root, expiry)
        snapshots = sorted((r for r in sel._lines(root / "structure" / f"{day}.jsonl") if isinstance(r.get("at_ms"), int)),
                           key=lambda r: r["at_ms"])
        flow_rows = [r for r in sel._lines(root / "flow" / f"{day}.jsonl") if isinstance(r.get("to_ms"), int)]
        delivery = next((o.get("delivery_price_usd") for o in settled[expiry].values()), None)
        for rnd, hours in BACKFILL_ROUND_HOURS.items():
            for side in ("put", "call"):
                key = (rnd, side)
                if key in cards and key in reviewed:
                    report["skipped"] += 1
                    continue
                try:
                    card = cards.get(key)
                    if card is None:
                        slot = expiry - hours * HOUR_MS
                        case = sel._slot_case(root, slot, side, expected_short_delta_target_abs=discovery.DEFAULT_SHORT_DELTA_TARGET_ABS)
                        walls = case_entry(case, "L3.expiry_walls") if case else None
                        if not isinstance(walls, Mapping) or walls.get("expiry_ms") != expiry:
                            case, report["no_case"] = None, report["no_case"] + 1
                            # as the live writer: the structure snapshot's walls when one is near the slot
                            snap = expiry_structure._at_or_before(snapshots, slot + research_scorecards.ENTRY_LOOKBACK_MS)
                            walls = ({**(snap.get("profile") or {}), "expected_move_usd": snap.get("expected_move_usd"),
                                      "expiry_ms": expiry} if snap else {})
                        contract = case_entry(case, "L1.contract") if case else None
                        built = ((case or {}).get("build") or {}).get("built_at_ms")
                        # no case: read where the live writer would, when the 40-minute tolerance ran out
                        read = int(built if isinstance(built, int) else (case or {}).get("asof_ms")
                                   or slot + research_scorecards.ENTRY_LOOKBACK_MS)
                        snaps = [r for r in snapshots if r["at_ms"] <= read]
                        grid = next((r for r in reversed(snaps)), {}).get("strikes") or []
                        card = level_behaviour.build_card(
                            expiry_ms=expiry, rnd=rnd, side=side, read_at_ms=read, walls=walls,
                            points=[p for p in points if p[0] <= read], case=case, contract=contract,
                            strikes=[g["k"] for g in grid if isinstance(g, Mapping) and g.get("k") is not None],
                            snapshots=snaps, flow_rows=[r for r in flow_rows if r["to_ms"] <= read],
                            backfilled=True, extra_gaps=[] if snaps else ["before_collection"])
                        archive.append_line(rel, card, at_ms=now_ms, kind="level")
                        report["cards"] += 1
                    outcome = settled[expiry].get(card["contract_key"]) if card.get("contract_key") else None
                    review = level_behaviour.build_review(card, points, delivery_price_usd=delivery,
                                                          payout_btc=(outcome or {}).get("payout_btc"),
                                                          snapshots=snapshots, flow_rows=flow_rows)
                    archive.append_line(rel, review, at_ms=now_ms, kind="level")
                    report["reviews"] += 1
                except Exception as exc:
                    report["errors"].append({"expiry": day, "round": rnd, "side": side,
                                             "error": type(exc).__name__, "detail": str(exc)[:160]})
        for key, card in cards.items():   # the other stored cards (late looks) still without a review
            if key in reviewed or key[0] in BACKFILL_ROUND_HOURS:
                continue
            try:
                review = level_behaviour.build_review(card, points, delivery_price_usd=delivery,
                                                      snapshots=snapshots, flow_rows=flow_rows)
                archive.append_line(rel, review, at_ms=now_ms, kind="level")
                report["reviews"] += 1
            except Exception as exc:
                report["errors"].append({"expiry": day, "round": key[0], "side": key[1],
                                         "error": type(exc).__name__, "detail": str(exc)[:160]})
    return report


PLAYER_ROUND_HOURS = {"r1": 30, "r2": 18}
PLAYER_ROUND_TOLERANCE_MS = HOUR_MS     # the case's hours to expiry must be within an hour of 30 / 18


def _player_row(decisions_dir: Path, expiry_ms: int, side: str, rnd: str) -> dict[str, Any] | None:
    """The player's stored decision for (expiry, side, round), from decisions/ (latest wins)."""
    sel = research_scorecards.selection
    found = None
    for path in sorted(decisions_dir.glob("*.jsonl"))[-5:]:
        for r in sel._lines(path):
            if (r.get("actor") == "player" and r.get("expiry_ms") == expiry_ms and r.get("side") == side
                    and r.get("round") == rnd):
                found = r
    return found


def _player_slot_blocked(done: Mapping[str, Any], state: Mapping[str, Any], slot_key: str, now_ms: int) -> bool:
    """Return True if slot is finished or has an active non-stale 'running' marker."""
    if slot_key not in done:
        return False
    entry = done.get(slot_key)
    if entry == "running":
        started_at = state.get("last_tick_ms")
        return (
            isinstance(started_at, int)
            and not isinstance(started_at, bool)
            and 0 <= now_ms - started_at < STALE_PLAYER_RUNNING_MS
        )
    if isinstance(entry, Mapping) and entry.get("status") == "running":
        started_at = entry.get("started_at_ms")
        return (
            isinstance(started_at, int)
            and not isinstance(started_at, bool)
            and 0 <= now_ms - started_at < STALE_PLAYER_RUNNING_MS
        )
    return True


def run_players(archive: "Archive", state: dict[str, Any], *, now_ms: int,
                run_player: Callable[[Mapping[str, Any], str, Mapping[str, Any] | None], Mapping[str, Any] | None],
                report: dict[str, Any]) -> int:
    """The AI player on this round hour's frozen cases (docs/opus/35 §4): only cases the hard rules
    let through (selection.eligible), at round 1 (02:00 UTC, about 30 h left) or round 2 (14:00 UTC,
    about 18 h left); one call per case, marked running before the call; in round 2 not after a
    round-1 accept of the same expiry and side. Each decision is one decision_event@0.2 row,
    actor player, source shadow. A slot left over by a slow tick or stale running marker is taken
    by the next tick inside the 45-minute window."""
    if not (_utc(now_ms).hour in INQUIRY_HOURS_UTC and now_ms % HOUR_MS < INQUIRY_WINDOW_MS):
        return 0
    done = state.setdefault("player", {})
    hour = _utc(now_ms).strftime("%Y-%m-%dT%H")
    written = 0
    for slot_key, info in sorted(state.get("cases", {}).items()):
        if not slot_key.startswith(hour + "|") or _player_slot_blocked(done, state, slot_key, now_ms):
            continue
        side = slot_key.split("|")[1]
        rel_path = info.get("path") if isinstance(info, Mapping) else None
        try:
            if not isinstance(rel_path, str) or not rel_path:
                raise ValueError("missing case path")
            case = json.loads(gzip.decompress((archive.root / rel_path).read_bytes()))
            if not isinstance(case, Mapping):
                raise ValueError("case payload is not an object")
        except (OSError, EOFError, zlib.error, ValueError, TypeError, UnicodeError) as exc:
            report.setdefault("errors", []).append({
                "step": "player_case_read",
                "slot_key": slot_key,
                "path": rel_path,
                "error": type(exc).__name__,
                "detail": str(exc)[:160],
            })
            done[slot_key] = "corrupt_case"
            archive.save_state(state)
            continue
        sel = case.get("selection") if isinstance(case.get("selection"), Mapping) else {}
        contract = case_entry(case, "L1.contract") or {}
        expiry, built = contract.get("expiry_ms"), (case.get("build") or {}).get("built_at_ms")
        if sel.get("eligible") is not True:
            done[slot_key] = "not_eligible"       # vetoed or undetermined: never sent to the model
            continue
        if not isinstance(expiry, int) or not isinstance(built, int):
            done[slot_key] = "no_contract"
            continue
        rnd = "r1" if (expiry - built) >= 24 * HOUR_MS else "r2"
        current = (sel.get("round") or {}).get("current")
        asof = case.get("asof_ms")
        # the same checks as the selection scorecard: a case it would drop is never played
        off_round = abs((expiry - built) - PLAYER_ROUND_HOURS[rnd] * HOUR_MS) > PLAYER_ROUND_TOLERANCE_MS
        if off_round or (current is not None and f"r{current}" != rnd):
            done[slot_key] = "not_a_round"         # e.g. a non-daily candidate at this hour
            continue
        if not isinstance(asof, int) or built - asof > research_scorecards.selection.QUOTE_STALE_MS:
            done[slot_key] = "stale_quote"
            continue
        if slot_key in done:
            existing_row = _player_row(archive.root / "decisions", expiry, side, rnd)
            if existing_row is not None and existing_row.get("case_id") == case.get("case_id"):
                done[slot_key] = ((existing_row.get("detail") or {}).get("status") or "OK")
                archive.save_state(state)
                continue
        previous = None
        if rnd == "r2":
            first = _player_row(archive.root / "decisions", expiry, side, "r1")
            if first is not None:
                previous = {"action": first.get("action"), "contract_key": first.get("contract_key"),
                            "next_round_needs": ((first.get("detail") or {}).get("decision") or {}).get("next_round_needs")}
                if first.get("action") == "accept":
                    done[slot_key] = "accepted_in_round_1"
                    continue
        done[slot_key] = {"status": "running", "started_at_ms": now_ms}
        archive.save_state(state)
        try:
            result = run_player(case, rnd, previous)
        except Exception as exc:
            result = {"status": "ERROR", "issues": [{"code": "exception", "detail": type(exc).__name__}],
                      "rulebook": player.RULEBOOK_VERSION, "prompt_version": player.PROMPT_VERSION}
        if result is None:          # no key: the whole step is skipped, the slot stays open
            done.pop(slot_key, None)
            archive.save_state(state)
            return written
        decision = result.get("decision") if isinstance(result.get("decision"), Mapping) else {}
        status = result.get("status")
        action = decision.get("action") if status == "OK" else "invalid" if status == "INVALID" else "missing"
        reason_types = (list(decision.get("deviation_types") or []) if action == "accept"
                        else [decision.get("reject_reason")] if action == "reject" and decision.get("reject_reason") else [])
        row = {"schema": SCHEMA_DECISION, "at_ms": now_ms, "source": "shadow", "actor": "player", "event": action,
               "contract_key": f"{contract.get('short_instrument')}|{contract.get('long_instrument')}",
               "side": side, "expiry_ms": expiry, "round": rnd, "case_id": case.get("case_id"), "action": action,
               "reason_types": reason_types,
               "rule_versions": {"rulebook": result.get("rulebook"), "selection": sel.get("path_version")},
               "model": ((result.get("attempt") or {}).get("response_model") or result.get("requested_model")),
               "prompt_version": result.get("prompt_version"), "ref_id": f"player:{case.get('case_id')}",
               "detail": {"status": status, "decision": result.get("decision"), "issues": result.get("issues"),
                          "usage": (result.get("attempt") or {}).get("usage"), "effort": result.get("effort"),
                          "requested_model": result.get("requested_model")}}
        archive.append_line(f"decisions/{_utc(now_ms).strftime('%Y-%m-%d')}.jsonl", row, at_ms=now_ms, kind="decision")
        done[slot_key] = status or "unknown"
        archive.save_state(state)
        written += 1
    return written


def player_canary(root: Path, *, limit: int, run_player: Callable[[Mapping[str, Any], str, None], Mapping[str, Any]],
                  out: Path) -> dict[str, Any]:
    """The isolation test (docs/opus/35 §5): the player on the latest eligible cases, results written
    to `out` only, never to the archive. Round-hour cases come first; other hours fill up the set
    (their round is read from the hours left; their 本轮 block has no pass cost), alternating sides."""
    eligible: list[tuple[int, Path, str, str]] = []
    for path in sorted((root / "cases").glob("*/*.json.gz"), reverse=True):
        try:
            case = json.loads(gzip.decompress(path.read_bytes()))
            if not isinstance(case, Mapping):
                continue
        except (OSError, EOFError, zlib.error, ValueError, TypeError, UnicodeError):
            continue
        if ((case.get("selection") or {}).get("eligible")) is not True:
            continue
        expiry = (case_entry(case, "L1.contract") or {}).get("expiry_ms")
        built = (case.get("build") or {}).get("built_at_ms") or case.get("asof_ms")
        if not isinstance(expiry, int) or not isinstance(built, int) or expiry <= built:
            continue
        rnd = "r1" if expiry - built >= 24 * HOUR_MS else "r2"
        priority = 0 if path.name[:2] in ("02", "14") else 1
        eligible.append((priority, path, rnd, path.name.split("_")[1]))
        if len(eligible) >= 4 * limit:
            break
    eligible.sort(key=lambda x: x[0])
    picked, sides = [], {"put": 0, "call": 0}
    for item in eligible:      # alternate sides so neither dominates the set
        if len(picked) < limit and sides.get(item[3], 0) <= min(sides.values()) + 1:
            picked.append(item)
            sides[item[3]] = sides.get(item[3], 0) + 1
    results = []
    for priority, path, rnd, _ in picked:
        try:   # one bad case never loses the others
            case = json.loads(gzip.decompress(path.read_bytes()))
            result = dict(run_player(case, rnd, None) or {})
        except Exception as exc:
            result = {"status": "ERROR", "issues": [{"code": "exception", "detail": type(exc).__name__}]}
        result["case_path"] = str(path.relative_to(root))
        result["off_round"] = bool(priority)      # not a round-hour case: no pass cost in its 本轮 block
        results.append(result)
    body = {"schema": "player_canary@0.1", "cases": len(results), "metrics": player.metrics(results), "results": results}
    out.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
    return body["metrics"]


def active_locked_keys(locked_episodes: list[Mapping[str, Any]]) -> set[str]:
    return {k for ep in locked_episodes if ep.get("status") == "active"
            for k in [instrument_key(ep.get("contract") or {})] if k}


def observed_versions() -> dict[str, str]:
    """Versions that the code in force carries; recorded whenever one changes."""
    return {"inquirer_prompt": inquiry.PROMPT_VERSION,
            "inquirer_reading_view": f"{inquiry.reading.VERSION}+terms:{inquiry.reading.terms_digest()}",
            "inquiry_lens": f"{research_scorecards.lens_core.VERSION}+cards:{research_scorecards.lens_core.cards_digest()}",
            "case_file_builder": case_file_core.BUILDER_VERSION,
            "ledger_row": SCHEMA_ROW, "episode_outcome": SCHEMA_OUTCOME,
            "submission_schemas": ",".join(sorted(research_inbox.SCHEMAS)),
            "scoring_rules": research_validation.SCORING_RULES,
            "scorecard_rules": research_scorecards.SCORECARD_RULES,
            "ledger_fields": LEDGER_FIELDS,
            "entry_warnings": _entry_warnings_rules(), "session_clock": session_clock.SCHEMA,
            "unsuitable": _module_attr("astra_unsuitable_v1", "SCHEMA"),
            "decision_path": _module_attr("astra_decision_path_v1", "PATH_VERSION"),
            "round_info": _module_attr("astra_round_info_v1", "SCHEMA"),
            # the selection scorecard's rules; registered by the user as component selection_scorecard
            "selection_rules": research_scorecards.selection.RULES,
            "level_rules": level_behaviour.RULES,
            # the AI player's rulebook and prompt (docs/opus/35); registered by the user before scoring
            "rulebook": player.RULEBOOK_VERSION, "player_prompt": player.PROMPT_VERSION,
            "short_delta_target_abs": str(_module_attr("astra_underwriting_discovery_v20", "DEFAULT_SHORT_DELTA_TARGET_ABS")),
            "expiry_structure": f"{expiry_structure.SNAPSHOT_SCHEMA}+{expiry_structure.FLOW_SCHEMA}"}


def _module_attr(name: str, attr: str) -> str | None:
    """A version constant of a workbench module, None when it cannot be imported here."""
    try:
        if __package__:
            module = importlib.import_module(f"{__package__}.{name}")
        else:
            module = importlib.import_module(name)
        return str(getattr(module, attr))
    except Exception:
        return None


def _entry_warnings_rules() -> str | None:
    try:
        if __package__:
            from . import astra_entry_warnings_v1 as warnings_core
        else:
            import astra_entry_warnings_v1 as warnings_core
        return warnings_core.RULES
    except ImportError:
        return None


def _episode_summary(record: Mapping[str, Any], status: str, outcome_path: str | None = None) -> dict[str, Any]:
    return {"contract_key": record["key"], "side": record["side"],
            "short_strike_usd": record["short_strike_usd"], "long_strike_usd": record["long_strike_usd"],
            "expiry_ms": record["expiry_ms"], "first_seen_ms": record["first_seen_ms"], "status": status,
            "cases": [{k: c.get(k) for k in ("case_id", "path", "asof_ms")} for c in record.get("cases") or []],
            "inquiry": list(record.get("inquiry") or []), "ledger_rows": record.get("ledger_rows", 0),
            "last_row_at_ms": record.get("last_row_at_ms"), "locked": record.get("locked"),
            "decisions": list(record.get("decisions") or []),
            "outcome": {"path": outcome_path, "status": status} if outcome_path else None}


def reconcile_state(archive: Archive) -> dict[str, Any]:
    """Recount ledger rows and relink inquiry files for the open contracts from the chained
    files (counters that started after a contract was first seen lag behind). Idempotent."""
    state = archive.load_state()
    contracts = state.get("contracts") or {}
    rows: dict[str, int] = {}
    last_at: dict[str, int] = {}
    for path in sorted((archive.root / "ledger").glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line) if line.strip() else None
                key, at = (row.get("contract_key"), int(row["at_ms"])) if isinstance(row, dict) else (None, 0)
            except (ValueError, KeyError, TypeError):
                continue
            if key in contracts:
                rows[key] = rows.get(key, 0) + 1
                last_at[key] = max(last_at.get(key, 0), at)
    case_to_key = {c["case_id"]: c["contract_key"] for c in (state.get("cases") or {}).values()
                   if c.get("case_id") and c.get("contract_key")}
    for record in contracts.values():
        for case in record.get("cases") or []:
            case_to_key.setdefault(case.get("case_id"), record["key"])
    links: dict[str, list[str]] = {}
    for path in sorted((archive.root / "inquiry").glob("*/*.json")):
        case_id = "cf_" + path.stem.rsplit("_cf_", 1)[-1] if "_cf_" in path.stem else None
        key = case_to_key.get(case_id)
        if key in contracts:
            links.setdefault(key, []).append(str(path.relative_to(archive.root)).replace("\\", "/"))
    changed = 0
    for key, record in contracts.items():
        new = {"ledger_rows": rows.get(key, 0), "inquiry": links.get(key, [])}
        if key in last_at:
            new["last_row_at_ms"] = last_at[key]
        if any(record.get(k) != v for k, v in new.items()):
            record.update(new)
            changed += 1
    archive.save_state(state)
    return {"contracts": len(contracts), "changed": changed}


def write_index(archive: Archive, state: Mapping[str, Any], *, now_ms: int) -> None:
    """Derived per-expiry-day index; rebuilt while a day has open or recently closed contracts.
    Not chained: it can always be rebuilt from the chained files."""
    by_day: dict[str, list[dict[str, Any]]] = {}
    for record in state["contracts"].values():
        by_day.setdefault(_utc(int(record["expiry_ms"])).strftime("%Y-%m-%d"), []).append(_episode_summary(record, "open"))
    for summary in (state.get("closed_recent") or {}).values():
        by_day.setdefault(_utc(int(summary["expiry_ms"])).strftime("%Y-%m-%d"), []).append(summary)
    chain_lines = 0
    if archive.chain_path.exists():
        with archive.chain_path.open("rb") as handle:
            chain_lines = sum(1 for line in handle if line.strip())
    for day, episodes in by_day.items():
        path = archive.root / "index" / "episodes" / f"{day}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        body = {"schema": SCHEMA_INDEX, "expiry_day": day, "built_at_ms": now_ms, "chain_lines": chain_lines,
                "derived": True, "episodes": sorted(episodes, key=lambda e: (e["first_seen_ms"], e["contract_key"]))}
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(body, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        os.chmod(tmp, 0o640)
        os.replace(tmp, path)


def collect_structure(archive: Archive, state: dict[str, Any], deribit: Deribit, now_ms: int) -> tuple[int, list[str]]:
    """Structure snapshots of the expiries within 56 hours that are due; (lines written, instrument names)."""
    rows = deribit.book_summary()
    names = [str(r.get("instrument_name")) for r in rows]
    last = state.setdefault("structure_last_ms", {})
    written = 0
    for expiry in expiry_structure.expiries_in_window(names, now_ms):
        if not expiry_structure.snapshot_due(last.get(str(expiry)), expiry, now_ms):
            continue
        snap = expiry_structure.snapshot(rows, expiry_ms=expiry, now_ms=now_ms)
        if snap is None:
            continue
        # The archive tick starts before this snapshot is ready.
        snap["available_at_ms"] = int(time.time() * 1000)
        archive.append_line(f"structure/{_utc(expiry).strftime('%Y-%m-%d')}.jsonl", snap, at_ms=now_ms, kind="structure")
        last[str(expiry)] = now_ms
        written += 1
    for key in [k for k in last if int(k) <= now_ms]:
        del last[key]
    archive.save_state(state)
    return written, names


def collect_flow(archive: Archive, state: dict[str, Any], deribit: Deribit, now_ms: int, names: list[str]) -> int:
    """Trades since the cursor, one strike_flow row per expiry (empty rows too), for every expiry after
    the cursor and within 56 hours: one that settled since the last tick still gets its last minutes,
    its row ending at expiry. The first run only sets the cursor: no history is fetched back. Each
    expiry's written end is saved with its line, so a crash in between never writes a window twice."""
    cursor = state.get("flow_cursor_ms")
    if not isinstance(cursor, int):
        state["flow_cursor_ms"], state["flow_recent_ids"], state["flow_written"] = now_ms, [], {}
        archive.save_state(state)
        return 0
    written = state.setdefault("flow_written", {})
    start, gap_from = expiry_structure.flow_window(cursor, now_ms)
    seen = state.get("flow_recent_ids") or []
    got = expiry_structure.fetch_trades(deribit.last_trades, start, now_ms, seen)
    covered = got["covered_to_ms"]
    if covered <= cursor:
        raise RuntimeError("flow cursor did not advance")   # reported every tick until it moves
    expiries = sorted(set(expiry_structure.expiries_in_window(
        names + [t["instrument_name"] for t in got["trades"]], now_ms, after_ms=cursor))
        | {int(e) for e in written if cursor < int(e) <= now_ms + expiry_structure.WINDOW_MS})
    lines = 0
    for expiry in expiries:
        frm, to = max(cursor, written.get(str(expiry), cursor)), min(covered, expiry)
        if to <= frm:
            continue
        # after a crash this expiry's line may already reach past the cursor: only what follows it counts
        trades = [t for t in got["trades"] if t["timestamp"] <= to and (frm == cursor or t["timestamp"] > frm)]
        archive.append_line(f"flow/{_utc(expiry).strftime('%Y-%m-%d')}.jsonl", expiry_structure.flow_row(
            expiry, expiry_structure.aggregate(trades, [expiry])[expiry], from_ms=frm, to_ms=to, truncated=got["truncated"],
            gap_from_ms=gap_from, skipped=got["skipped"]), at_ms=now_ms, kind="flow")
        written[str(expiry)] = to
        archive.save_state(state)
        lines += 1
    state["flow_cursor_ms"] = covered
    # ids the next fetch re-reads in its overlap; old ones are kept only if this fetch did not reach them
    state["flow_recent_ids"] = sorted(set(got["tail_ids"]) | (set(seen) if covered - expiry_structure.OVERLAP_MS < start
                                                               else set()))
    for key in [k for k in written if int(k) <= covered]:
        del written[key]
    archive.save_state(state)
    return lines


def archive_band_snapshots(archive: Archive, snapshots_path: Path | None, *, now_ms: int | None = None) -> int:
    """Persist compact FMZ anchor/flow snapshots to band_snapshots/<YYYY-MM-DD>.jsonl, deduplicated by snapshot_exported_ms."""
    if snapshots_path is None:
        return 0
    src = Path(snapshots_path)
    if not src.is_file():
        return 0
    by_rel: dict[str, dict[int, dict[str, Any]]] = {}
    for line in src.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, Mapping):
            continue
        exported = row.get("snapshot_exported_ms")
        available = row.get("source_available_at_ms")
        fs = row.get("factor_snapshot")
        if (not isinstance(exported, int) or isinstance(exported, bool)
                or not isinstance(available, int) or isinstance(available, bool)
                or not isinstance(fs, Mapping) or not isinstance(fs.get("anchor"), Mapping)):
            continue
        compact_fs: dict[str, Any] = {"anchor": dict(fs["anchor"])}
        if "flow" in fs and fs["flow"] is not None:
            compact_fs["flow"] = fs["flow"]
        compact: dict[str, Any] = {
            "snapshot_exported_ms": exported,
            "source_available_at_ms": available,
            "factor_snapshot": compact_fs,
        }
        for key in ("ingested_at_ms", "snapshot_exported_utc8"):
            if row.get(key) is not None:
                compact[key] = row[key]
        rel = f"band_snapshots/{_utc(exported).strftime('%Y-%m-%d')}.jsonl"
        by_rel.setdefault(rel, {})[exported] = compact
    appended = 0
    for rel in sorted(by_rel):
        dest = archive.root / rel
        seen: set[int] = set()
        if dest.exists():
            for line in dest.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    existing = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(existing, Mapping):
                    ts = existing.get("snapshot_exported_ms")
                    if isinstance(ts, int) and not isinstance(ts, bool):
                        seen.add(ts)
        for exported in sorted(by_rel[rel]):
            if exported in seen:
                continue
            archive.append_line(rel, by_rel[rel][exported],
                                at_ms=now_ms if now_ms is not None else exported, kind="band_snapshot")
            seen.add(exported)
            appended += 1
    return appended


def tick(archive: Archive, *, now_ms: int, view: Mapping[str, Any] | None,
         fetch_case: Callable[[str], Mapping[str, Any]], deribit: Deribit,
         run_inquiry: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
         inbox: tuple[Path, Path] | None = None,
         decision_source: Callable[[], tuple[list[Any], list[Any]]] | None = None,
         run_player: Callable[[Mapping[str, Any], str, Mapping[str, Any] | None], Mapping[str, Any] | None] | None = None,
         snapshots_path: Path | None = None
         ) -> dict[str, Any]:
    state = archive.load_state()
    state.setdefault("closed_recent", {})
    state.setdefault("decisions_seen", [])
    state.setdefault("protocol_versions", {})
    done = set(state.get("outcomes_done") or [])
    report: dict[str, Any] = {"cases": 0, "inquiry": 0, "rows": 0, "outcomes": 0, "decisions": 0, "errors": []}

    for component, version in observed_versions().items():
        if version is None:
            continue   # a module this process cannot import: nothing observed, nothing recorded
        if state["protocol_versions"].get(component) != version:
            archive.append_line("protocols/versions.jsonl", {
                "schema": SCHEMA_PROTOCOL, "at_ms": now_ms, "component": component, "version": version,
                "source": "observed_in_code", "previous": state["protocol_versions"].get(component),
                "note_cn": "运行中的代码所带版本；研究协议与评分规则的版本由用户批准后登记"}, at_ms=now_ms, kind="protocol")
            state["protocol_versions"][component] = version
    archive.save_state(state)
    displayed: dict[str, dict[str, Any]] = {}
    for item in (view or {}).get("candidates") or []:
        snap = item.get("snapshot") if isinstance(item, Mapping) else None
        contract = (snap or {}).get("contract") or {}
        if not _valid_contract(contract):
            continue
        key = contract_key(contract)
        if key in done or contract["expiry_ms"] <= now_ms:
            continue   # never re-open a settled or expired contract
        displayed[key] = item
        state["contracts"].setdefault(key, {
            "key": key, "side": contract["side"], "short_instrument": contract["short_instrument"],
            "long_instrument": contract["long_instrument"], "short_strike_usd": contract["short_strike_usd"],
            "long_strike_usd": contract["long_strike_usd"], "expiry_ms": contract["expiry_ms"],
            "first_seen_ms": now_ms, "cases": [], "last_row": None})

    locked_keys: set[str] | None = None
    if decision_source is not None:
        try:
            locked_episodes, dp_records = decision_source()
            locked_keys = active_locked_keys(locked_episodes)
            seen = set(state["decisions_seen"])
            for event in collect_decisions(locked_episodes, dp_records):
                ident = f"{event['source']}|{event['ref_id']}|{event['event']}|{event['at_ms']}"
                if ident in seen:
                    continue
                archive.append_line(f"decisions/{_utc(event['at_ms']).strftime('%Y-%m-%d')}.jsonl",
                                    {"schema": SCHEMA_DECISION, **event}, at_ms=now_ms, kind="decision")
                state["decisions_seen"].append(ident)
                seen.add(ident)
                record = state["contracts"].get(event["contract_key"])
                if record is not None:
                    record.setdefault("decisions", []).append(
                        {k: event[k] for k in ("source", "event", "at_ms", "ref_id", "actor")})
                report["decisions"] += 1
            archive.save_state(state)
        except Exception as exc:
            report["errors"].append({"step": "decisions", "error": type(exc).__name__})

    hour = _utc(now_ms).strftime("%Y-%m-%dT%H")
    day = hour[:10]
    new_cases: list[tuple[str, Mapping[str, Any]]] = []
    # Defer early-hour (<15m) single-side case freeze across PARTIAL, COMPLETE single-side, or
    # single-side fetch_case errors so a recovering partner inside <15m preserves <=60s pair skew.
    def _case_target_delta(case_obj: Mapping[str, Any] | None) -> float | None:
        sel = case_entry(case_obj, "L2.selection") if isinstance(case_obj, Mapping) else None
        raw = sel.get("short_delta_target_abs") if isinstance(sel, Mapping) else None
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)):
            return round(float(raw), 6)
        return None

    def _same_delta_target(a: Any, b: Any) -> bool:
        if isinstance(a, bool) or isinstance(b, bool) or not isinstance(a, (int, float)) or not isinstance(b, (int, float)):
            return False
        return abs(float(a) - float(b)) <= 1e-6

    def _slot_already_frozen(slot_key: str, cur_target: Any) -> bool:
        prev_entry = state["cases"].get(slot_key)
        if not isinstance(prev_entry, Mapping):
            return False
        if cur_target is None or isinstance(cur_target, bool) or not isinstance(cur_target, (int, float)):
            return True
        prev_target = prev_entry.get("short_delta_target_abs")
        if prev_target is None and isinstance(prev_entry.get("path"), str):
            try:
                p_path = archive.root / prev_entry["path"]
                if p_path.is_file():
                    prev_doc = json.loads(gzip.decompress(p_path.read_bytes()).decode("utf-8"))
                    prev_target = _case_target_delta(prev_doc)
                    if prev_target is not None and isinstance(prev_entry, dict):
                        prev_entry["short_delta_target_abs"] = prev_target
            except Exception:
                prev_target = None
        if prev_target is None:
            return False
        return _same_delta_target(prev_target, cur_target)

    existing_hour_sides: set[str] = set()
    fetched_ok: list[tuple[str, str | None, Mapping[str, Any]]] = []
    fetch_errors: list[tuple[str | None, Exception]] = []
    for key, item in displayed.items():
        side, snap = item.get("side"), item["snapshot"]
        slot_key = f"{hour}|{side}"
        cur_target = (item.get("discovery") or {}).get("short_delta_target_abs")
        if (
            bool(item.get("held_capture"))
            or item.get("formal_evidence_eligible") is False
            or not _same_delta_target(cur_target, discovery.DEFAULT_SHORT_DELTA_TARGET_ABS)
        ):
            continue
        if _slot_already_frozen(slot_key, cur_target):
            if side in {"put", "call"}:
                existing_hour_sides.add(side)
            continue
        try:
            fetched_ok.append((key, side, fetch_case(snap["snapshot_id"])))
        except Exception as exc:
            fetch_errors.append((side, exc))
    ready_sides = existing_hour_sides | {side for _, side, _ in fetched_ok if side in {"put", "call"}}
    pair_aware_view = (
        isinstance((view or {}).get("discovery_status"), Mapping)
        or isinstance((view or {}).get("discovery"), Mapping)
        or len((view or {}).get("candidates") or []) >= 2
        or bool(fetch_errors)
        or bool(existing_hour_sides)
    )
    if not (pair_aware_view and len(ready_sides) < 2 and (now_ms % HOUR_MS) < 15 * 60_000):
        for key, side, case in fetched_ok:
            slot_key = f"{hour}|{side}"
            data = _gzip_json(case)
            rel = f"cases/{day}/{hour[11:]}_{side}_{case['case_id']}.json.gz"
            archive.write_new(rel, data, at_ms=now_ms, kind="case")
            econ_c = case_entry(case, "L1.economics") or {}
            fee_c = case_entry(case, "L2.fee") or {}
            credit = econ_c.get("net_credit_after_fee_btc")
            if credit is None and fee_c.get("delivery_fee_status") == "conditional_itm":
                credit = econ_c.get("net_credit_after_entry_fee_btc")
                if isinstance(fee_c.get("delivery_fee_rule"), Mapping):
                    state["contracts"][key]["delivery_fee_rule"] = dict(fee_c["delivery_fee_rule"])
            case_delta = _case_target_delta(case)
            state["cases"][slot_key] = {
                "case_id": case["case_id"], "path": rel, "contract_key": key,
                **({"short_delta_target_abs": case_delta} if case_delta is not None else {}),
            }
            state["contracts"][key]["cases"].append({"case_id": case["case_id"], "asof_ms": case.get("asof_ms"),
                                                     "net_credit_after_fee_btc": credit, "path": rel,
                                                     **({"short_delta_target_abs": case_delta} if case_delta is not None else {})})
            new_cases.append((side, case))
            report["cases"] += 1
        for side, exc in fetch_errors:
            report["errors"].append({"step": "case", "side": side, "error": type(exc).__name__, "detail": str(exc)[:160]})
        archive.save_state(state)

    states = _program_states(view)
    index_points: list[list[float]] | None = None
    if any(int(r["expiry_ms"]) > now_ms for r in state["contracts"].values()):
        try:
            index_points = deribit.index_path()
        except Exception as exc:
            report["errors"].append({"step": "index_path", "error": type(exc).__name__})
    try:
        ctx = market_context(view, index_points, now_ms=now_ms)
    except Exception as exc:
        report["errors"].append({"step": "ledger_context", "error": type(exc).__name__})
        ctx = market_context(None, None)
    if deribit.min_book_interval_s > 0 and isinstance(view, Mapping):
        next_retry = (view.get("discovery_status") or {}).get("next_retry_at_ms")
        if isinstance(next_retry, int) and now_ms < next_retry <= now_ms + 12_000:
            deribit._sleep(min(12.0, (next_retry - now_ms) / 1000.0 + 0.5))
    tick_books: dict[str, dict[str, Any]] = {}
    max_book_calls_per_tick = 16
    book_calls_used = [0]

    class _ArchiveBookBudgetExceeded(RuntimeError):
        pass

    def _cached_book(name: str) -> dict[str, Any]:
        cached = tick_books.get(name)
        if cached is not None:
            return cached
        if deribit._live_transport:
            if deribit_cooldown.foreground_active() or deribit_cooldown.bucket_available() < 2.2:
                raise _ArchiveBookBudgetExceeded("foreground_priority_yield")
            if book_calls_used[0] >= max_book_calls_per_tick:
                raise _ArchiveBookBudgetExceeded("archive_tick_book_budget_exhausted")
        book_calls_used[0] += 1
        fresh = deribit.book(name)
        tick_books[name] = fresh
        return fresh

    for key, record in list(state["contracts"].items()):
        if int(record["expiry_ms"]) <= now_ms:
            continue
        try:
            row = ledger_row(record, _cached_book(record["short_instrument"]), _cached_book(record["long_instrument"]),
                             states, now_ms=now_ms, displayed=(key in displayed) if view is not None else None,
                             locked=(key in locked_keys) if locked_keys is not None else None)
        except _ArchiveBookBudgetExceeded:
            break
        except Exception as exc:
            report["errors"].append({"step": "ledger", "contract": key, "error": type(exc).__name__})
            continue
        try:
            row.update(research_fields(record, row, ctx, now_ms=now_ms))
        except Exception as exc:   # the row is still written with its original fields
            report["errors"].append({"step": "ledger_fields", "contract": key, "error": type(exc).__name__})
        trigger = row_trigger(record.get("last_row"), row, now_ms=now_ms)
        if trigger:
            row["trigger"] = trigger
            row["trigger_detail"] = change_detail(record.get("last_row"), row)
            archive.append_line(f"ledger/{_utc(now_ms).strftime('%Y-%m-%d')}.jsonl", row, at_ms=now_ms, kind="ledger")
            record["last_row"] = {k: row.get(k) for k in ("at_ms", "expiry_ms", "short_from_index_pct",
                                                          "breakeven_from_index_pct", "long_from_index_pct",
                                                          "states", "displayed", "locked")}
            record["ledger_rows"] = record.get("ledger_rows", 0) + 1
            record["last_row_at_ms"] = now_ms
            if row.get("locked") is not None:
                record["locked"] = row["locked"]
            archive.save_state(state)   # a crash right after never re-appends this row
            report["rows"] += 1

    # the same 2-day path fetched for the ledger serves the outcomes of this tick
    path_cache: list[list[float]] | None = index_points if isinstance(index_points, list) and len(index_points) >= 2 else None
    delivery_cache: dict[int, float | None] = {}
    for key, record in list(state["contracts"].items()):
        expiry = int(record["expiry_ms"])
        if now_ms < expiry + OUTCOME_DELAY_MS:
            continue
        rel = f"outcomes/{_utc(expiry).strftime('%Y-%m-%d')}.jsonl"
        try:
            if expiry not in delivery_cache:
                delivery_cache[expiry] = deribit.delivery(expiry)
            delivery = delivery_cache[expiry]
            if delivery is None:
                raise LookupError("delivery price not published")
            if path_cache is None:
                path_cache = deribit.index_path()
                if len(path_cache) < 2:
                    path_cache = None
                    raise LookupError("index path empty")
            path_rel = f"paths/{_utc(expiry).strftime('%Y-%m-%d')}.json.gz"
            if not (archive.root / path_rel).exists():
                # the minute index path is kept so outcomes after any entry time can be recomputed (E3)
                archive.write_new(path_rel, gzip.compress(json.dumps(
                    {"schema": "index_path@0.1", "index_name": "btc_usd", "expiry_ms": expiry,
                     "fetched_at_ms": now_ms, "points": path_cache}, separators=(",", ":")).encode(), mtime=0),
                    at_ms=now_ms, kind="path")
            payout = commercial_math.inverse_spread_payout(
                record["side"], float(record["short_strike_usd"]), float(record["long_strike_usd"]), delivery, 1.0)
            df_rule = record.get("delivery_fee_rule") if isinstance(record.get("delivery_fee_rule"), Mapping) else None
            delivery_fee = 0.0
            if df_rule is not None:
                sp_map = df_rule.get("settlement_periods") if isinstance(df_rule.get("settlement_periods"), Mapping) else {}
                delivery_fee = underwriting_core.conditional_delivery_fee_btc(
                    record["side"], float(record["short_strike_usd"]), float(record["long_strike_usd"]),
                    delivery, 1.0,
                    short_period=sp_map.get("short"),
                    long_period=sp_map.get("long"),
                    rate_btc_per_unit=float(df_rule.get("rate_btc_per_unit") or underwriting_core.DEFAULT_DELIVERY_FEE_RATE_BTC),
                    cap_payoff_ratio=float(df_rule.get("cap_payoff_ratio") or underwriting_core.DEFAULT_DELIVERY_FEE_CAP_RATIO),
                )
            cases = [{**c, "delivery_fee_btc": delivery_fee if df_rule is not None else 0.0,
                      "result_btc": (c["net_credit_after_fee_btc"] - payout - delivery_fee)
                      if _num(c.get("net_credit_after_fee_btc")) is not None else None} for c in record["cases"]]
            outcome = {"schema": SCHEMA_OUTCOME, "contract_key": key, "status": "settled", "side": record["side"],
                       "short_strike_usd": record["short_strike_usd"], "long_strike_usd": record["long_strike_usd"],
                       "expiry_ms": expiry, "first_seen_ms": record["first_seen_ms"],
                       "delivery_price_usd": delivery, "payout_btc": payout,
                       "delivery_fee_btc": delivery_fee, "cases": cases,
                       "path": path_stats(record, path_cache, delivery),
                       "meaning_cn": (
                           "到期静态结果：各冻结点扣入场费后净信用 − 到期赔付 − 实值条件性交割费（币本位；虚值为 0）；不是实际成交"
                           if df_rule is not None else
                           "到期静态结果：各冻结点扣费后净信用 − 到期赔付（币本位）；不是实际成交"
                       )}
        except Exception as exc:
            if now_ms <= expiry + OUTCOME_GIVE_UP_MS:
                continue   # retry on a later tick
            outcome = {"schema": SCHEMA_OUTCOME, "contract_key": key, "status": "outcome_unavailable",
                       "reason": type(exc).__name__, "expiry_ms": expiry, "first_seen_ms": record["first_seen_ms"]}
        archive.append_line(rel, outcome, at_ms=now_ms, kind="outcome")
        state["outcomes_done"].append(key)
        state["closed_recent"][key] = _episode_summary(record, outcome["status"], rel)
        del state["contracts"][key]
        archive.save_state(state)   # a crash right after never writes a second outcome
        if outcome["status"] == "settled":
            report["outcomes"] += 1

    # this expiry's structure and per-strike trades until expiry (docs/opus/32 step 1); each part on
    # its own, a failure is only reported and never costs the ledger or the outcomes their tick
    names: list[str] = []
    try:
        report["structure"], names = collect_structure(archive, state, deribit, now_ms)
    except Exception as exc:
        report["errors"].append({"step": "structure", "error": type(exc).__name__, "detail": str(exc)[:160]})
    try:
        report["flow"] = collect_flow(archive, state, deribit, now_ms, names)
    except Exception as exc:
        report["errors"].append({"step": "flow", "error": type(exc).__name__, "detail": str(exc)[:160]})
    if snapshots_path is not None:
        try:
            report["band_snapshots"] = archive_band_snapshots(archive, snapshots_path, now_ms=now_ms)
        except Exception as exc:
            report["errors"].append({"step": "band_snapshots", "error": type(exc).__name__, "detail": str(exc)[:160]})
    # level cards at their rounds, then the reviews of settled expiries (docs/opus/34 §4); on its own
    try:
        report["levels"] = write_level_cards(
            archive, now_ms=now_ms, points_fn=lambda: path_cache if path_cache is not None else deribit.index_path(),
            errors=report["errors"])
    except Exception as exc:
        report["errors"].append({"step": "levels", "error": type(exc).__name__, "detail": str(exc)[:160]})
    try:
        filled = backfill_levels(archive, now_ms=now_ms, since_ms=now_ms - 3 * DAY_MS)
        report["level_reviews"] = filled["reviews"]
        for err in filled["errors"]:
            report["errors"].append({"step": "level_reviews", **err})
    except Exception as exc:
        report["errors"].append({"step": "level_reviews", "error": type(exc).__name__, "detail": str(exc)[:160]})

    scheduled = _utc(now_ms).hour in INQUIRY_HOURS_UTC and now_ms % HOUR_MS < INQUIRY_WINDOW_MS
    if run_inquiry:
        for side, case in new_cases:
            ikey = f"{hour}|{side}"
            if ikey in state["inquiry"]:
                continue
            ckey = next((c["contract_key"] for c in state["cases"].values() if c.get("case_id") == case["case_id"]), None)
            record = state["contracts"].get(ckey) or {}
            fresh = not record.get("inquiry") and now_ms - int(record.get("first_seen_ms") or 0) <= NEW_CONTRACT_INQUIRY_MS
            fresh_runs = state.setdefault("inquiry_fresh", {})
            if not scheduled:
                if not fresh or fresh_runs.get(day, 0) >= NEW_CONTRACT_INQUIRY_DAILY_MAX:
                    continue
                fresh_runs[day] = fresh_runs.get(day, 0) + 1
                for old in sorted(fresh_runs)[:-7]:
                    del fresh_runs[old]
            # recorded before the call: a slow or failed run is never repeated within the slot
            state["inquiry"][ikey] = "running"
            archive.save_state(state)
            try:
                result = dict(run_inquiry(case_file_core.for_inquirer(case)))
            except Exception as exc:
                result = {"schema": inquiry.SCHEMA, "status": "ERROR", "error": type(exc).__name__,
                          "prompt_version": inquiry.PROMPT_VERSION}
            try:
                irel = f"inquiry/{day}/{hour[11:]}_{side}_{case['case_id']}.json"
                archive.write_new(irel, json.dumps({"case_id": case["case_id"], "asof_ms": case.get("asof_ms"),
                                                    "trigger": "scheduled" if scheduled else "new_contract", **result},
                                                   ensure_ascii=False, sort_keys=True).encode("utf-8"),
                                  at_ms=now_ms, kind="inquiry")
                ckey = next((c["contract_key"] for c in state["cases"].values() if c.get("case_id") == case["case_id"]), None)
                if ckey in state["contracts"]:
                    state["contracts"][ckey].setdefault("inquiry", []).append(irel)
                report["inquiry"] += 1
            except Exception as exc:
                report["errors"].append({"step": "inquiry_write", "side": side, "error": type(exc).__name__})
            state["inquiry"][ikey] = result.get("status")
            archive.save_state(state)

    # the AI player's shadow track at the round hours (docs/opus/35); on its own like the inquirer
    if run_player is not None:
        try:
            report["player"] = run_players(archive, state, now_ms=now_ms, run_player=run_player, report=report)
        except Exception as exc:
            report["errors"].append({"step": "player", "error": type(exc).__name__, "detail": str(exc)[:160]})

    if inbox is not None:
        try:
            report["inbox"] = research_inbox.ingest(
                archive, inbox[0], inbox[1], now_ms=now_ms,
                open_contracts={k: int(r["expiry_ms"]) for k, r in state["contracts"].items()})
        except Exception as exc:
            report["errors"].append({"step": "inbox", "error": type(exc).__name__})

    moment = _utc(now_ms)
    today = moment.strftime("%Y-%m-%d")
    if (moment.hour, moment.minute) >= VALIDATION_AT_UTC and state.get("validation_day") != today:
        try:
            report["validation"] = research_validation.run(archive, now_ms=now_ms)
            state["validation_day"] = today   # set at once: a later failure never repeats validation
            archive.save_state(state)
        except Exception as exc:
            report["errors"].append({"step": "validation", "error": type(exc).__name__, "detail": str(exc)[:160]})
        try:
            report["promotion_candidates"] = research_promotion.write_candidates(archive.root, now_ms=now_ms)
        except Exception as exc:
            report["errors"].append({"step": "promotion_candidates", "error": type(exc).__name__})
    if (moment.hour, moment.minute) >= VALIDATION_AT_UTC and state.get("scorecard_day") != today:
        state["scorecard_day"] = today   # once a day; a failure waits for the next day or the CLI
        archive.save_state(state)
        try:
            report["scorecards"] = research_scorecards.run(archive.root, now_ms=now_ms)
        except Exception as exc:
            report["errors"].append({"step": "scorecards", "error": type(exc).__name__, "detail": str(exc)[:160]})

    state["outcomes_done"] = state["outcomes_done"][-2000:]
    # decisions_seen is never trimmed: the workbench hands over every past decision each tick, so a
    # trimmed set would rewrite the oldest ones forever (decisions are few: tens a month)
    for name in ("cases", "inquiry"):   # slot keys sort by hour; keep the recent ones
        state[name] = dict(sorted(state[name].items())[-500:])
    if isinstance(state.get("player"), Mapping):
        state["player"] = dict(sorted(state["player"].items())[-1500:])
    state["closed_recent"] = {k: v for k, v in state["closed_recent"].items()
                              if now_ms - int(v["expiry_ms"]) <= INDEX_KEEP_CLOSED_MS}
    state["last_tick_ms"] = now_ms
    state["last_tick_summary"] = {
        "at_ms": now_ms,
        "rows": int(report.get("rows", 0)),
        "outcomes": int(report.get("outcomes", 0)),
        "errors_count": len(report.get("errors") or []),
        "error_steps": [str(e.get("step")) for e in (report.get("errors") or [])[:10] if isinstance(e, Mapping)],
    }
    archive.save_state(state)
    try:
        write_index(archive, state, now_ms=now_ms)
    except Exception as exc:
        report["errors"].append({"step": "index", "error": type(exc).__name__})
    return report


LEGACY_SOURCES = (
    ("locked_candidates/index.json", "legacy/locked_candidates/index.json"),
    ("locked_settlements.json", "legacy/locked_settlements.json"),
    ("decision_path/records.jsonl", "legacy/decision_path_records.jsonl"),
    ("underwriting.jsonl", "legacy/underwriting.jsonl"),
)
LEGACY_NOTE = """# legacy/（存档上线前的历史，一次性导入）

导入时间见 chain.jsonl 中 kind=legacy 的记录。这些数据产生于 2026-10-20 研究存档上线之前：
- 格式与现行案卷、账本不同，冻结程度也不同（每日快照不含信号层市场事实；锁定点含完整冻结包）；
- 只用于熟悉问题域、形成假设；**不能用于前向验证**（前向验证只使用假设登记之后冻结的样本）。

内容：locked_candidates/（锁定库索引与冻结点）、locked_settlements.json（锁定到期静态结果）、
decision_path_records.jsonl（旧人读核验路径记录）、underwriting.jsonl、daily_snapshots/（每日快照与归档）。
"""


def backfill_legacy(archive: Archive, workbench_dir: str | Path, *, now_ms: int) -> dict[str, Any]:
    """One-time import of pre-archive history into legacy/, each file chained (kind legacy)."""
    src = Path(workbench_dir)
    if (archive.root / "legacy").exists():
        return {"skipped": "legacy_exists"}
    written = 0

    def put(rel: str, data: bytes) -> None:
        nonlocal written
        archive.write_new(rel, data, at_ms=now_ms, kind="legacy")
        written += 1

    put("legacy/README.md", LEGACY_NOTE.encode("utf-8"))
    for source, rel in LEGACY_SOURCES:
        path = src / source
        if path.exists():
            put(rel + ".gz", gzip.compress(path.read_bytes(), mtime=0))
    points = src / "locked_candidates" / "points"
    if points.is_dir():
        for path in sorted(points.iterdir()):
            if path.is_file():
                data = path.read_bytes()
                put(f"legacy/locked_candidates/points/{path.name}" + ("" if path.suffix == ".gz" else ".gz"),
                    data if path.suffix == ".gz" else gzip.compress(data, mtime=0))
    for path in sorted(src.glob("daily_snapshots*.jsonl*")):
        if path.name.endswith(".lock"):
            continue
        data = path.read_bytes()
        put(f"legacy/daily_snapshots/{path.name}" + ("" if path.suffix == ".gz" else ".gz"),
            data if path.suffix == ".gz" else gzip.compress(data, mtime=0))
    return {"legacy_files": written}


def case_entry(case: Mapping[str, Any], ref: str) -> Any:
    at = (case.get("refs") or {}).get(ref)
    if not at:
        return None
    return case["layers"][at["layer"]][at["index"]].get("values")


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _gzip_json(payload: Mapping[str, Any]) -> bytes:
    return gzip.compress(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"), mtime=0)


def _canonical_case_content_sha256(case: Mapping[str, Any]) -> str:
    return evidence_qual.canonical_case_content_sha256(case)


@contextmanager
def _file_lock(lock_path: Path | str):
    lock = Path(lock_path)
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_RDWR)
    except (FileExistsError, PermissionError) as exc:
        raise BlockingIOError("tick.lock busy") from exc
    try:
        yield
    finally:
        try:
            os.close(fd)
        finally:
            lock.unlink(missing_ok=True)


@contextmanager
def _acquire_lock_with_retry(lock_path: Path, *, timeout_s: float = 2.0, poll_s: float = 0.1):
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    step = max(0.01, float(poll_s))
    while True:
        try:
            cm = _file_lock(lock_path)
            cm.__enter__()
            break
        except (BlockingIOError, PermissionError, FileExistsError):
            if time.monotonic() >= deadline:
                yield False
                return
            time.sleep(min(step, max(0.0, deadline - time.monotonic())))
    try:
        yield True
    finally:
        cm.__exit__(None, None, None)


def backfill_slot_cases(
    archive_root: Path | str,
    cases_by_side: Mapping[str, Mapping[str, Any]],
    *,
    slot_ms: int,
    target_expiry_ms: int,
    now_ms: int | None = None,
    lock_timeout_s: float = 2.0,
    lock_poll_s: float = 0.1,
    input_profile: str = "legacy_v1",
    allow_single_side: bool = False,
    expected_short_delta_target_abs: float | None = discovery.DEFAULT_SHORT_DELTA_TARGET_ABS,
    require_short_delta_target: bool = True,
) -> dict[str, Any]:
    """Idempotently persist verified Put/Call (or confirmed single-side) native case(s) for a UTC hour slot."""
    if not _is_strict_int(slot_ms) or not _is_strict_int(target_expiry_ms):
        raise ValueError("slot_ms and target_expiry_ms must be integers")
    if now_ms is not None and not _is_strict_int(now_ms):
        raise ValueError("now_ms must be an integer when provided")
    eff_now = int(time.time() * 1000) if now_ms is None else now_ms
    provided_sides = (
        [s for s in ("put", "call") if isinstance(cases_by_side.get(s), Mapping)]
        if isinstance(cases_by_side, Mapping)
        else []
    )
    if allow_single_side:
        if not provided_sides:
            raise ValueError("cases_by_side must contain at least one 'put' or 'call' case mapping")
    elif len(provided_sides) != 2:
        raise ValueError("cases_by_side must contain both 'put' and 'call' case mappings")

    copied_cases = {s: dict(cases_by_side[s]) for s in provided_sides}
    qual = evidence_qual.qualify_deal_case_pair(
        copied_cases.get("put"),
        copied_cases.get("call"),
        target_expiry_ms=target_expiry_ms,
        now_ms=eff_now,
        slot_ms=slot_ms,
        require_in_slot=True,
        require_live_fresh=True,
        require_content_sha256=True,
        require_l3=True,
        input_profile=input_profile or "legacy_v1",
        allow_single_side=allow_single_side,
        expected_short_delta_target_abs=expected_short_delta_target_abs,
        require_short_delta_target=require_short_delta_target,
    )
    if not qual["ok"]:
        raise ValueError(qual["error"])
    validated = copied_cases
    built_by_side = qual["built_by_side"]
    val_ts_by_side = qual["valuation_ts_by_side"]
    contracts_by_side = qual["contracts_by_side"]

    slot_dt = _utc(slot_ms)
    day = slot_dt.strftime("%Y-%m-%d")
    hh = slot_dt.strftime("%H")
    root = Path(archive_root)
    lock_path = root / "_state" / "tick.lock"

    with _acquire_lock_with_retry(lock_path, timeout_s=lock_timeout_s, poll_s=lock_poll_s) as acquired:
        if not acquired:
            return {
                "ok": True,
                "persisted": False,
                "lock_busy": True,
                "cases": [dict(validated[s]) for s in provided_sides],
            }
        archive = Archive(root)
        state = archive.load_state()
        state.setdefault("cases", {})
        case_dir = root / "cases" / day
        existing_by_side: dict[str, tuple[dict[str, Any], str, Mapping[str, Any], int, int] | None] = {}
        def _case_target(cobj: Mapping[str, Any] | None) -> float | None:
            sel = case_entry(cobj, "L2.selection") if isinstance(cobj, Mapping) else None
            raw = sel.get("short_delta_target_abs") if isinstance(sel, Mapping) else None
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)):
                return round(float(raw), 6)
            return None

        for side in provided_sides:
            raw_matches = sorted(case_dir.glob(f"{hh}_{side}_*.json.gz")) if case_dir.is_dir() else []
            inc_target = _case_target(validated[side])
            parsed_matches: list[tuple[Path, dict[str, Any], float | None]] = []
            for mp in raw_matches:
                try:
                    dc = json.loads(gzip.decompress(mp.read_bytes()).decode("utf-8"))
                except Exception as exc:
                    raise ValueError(f"corrupt existing {side} case on disk") from exc
                if not isinstance(dc, dict):
                    raise ValueError(f"corrupt existing {side} case on disk")
                parsed_matches.append((mp, dc, _case_target(dc)))
            if inc_target is not None:
                regime_matches = [m for m in parsed_matches if m[2] is not None and abs(m[2] - inc_target) <= 1e-6]
            else:
                regime_matches = [m for m in parsed_matches if m[2] is None]
            if len(regime_matches) > 1:
                raise ValueError(f"multiple existing {side} cases on disk for {day}T{hh}")
            if len(regime_matches) == 1:
                disk_path, disk_case, _ = regime_matches[0]
                disk_rel = disk_path.relative_to(root).as_posix()
                disk_contract = case_entry(disk_case, "L1.contract")
                if not isinstance(disk_contract, Mapping):
                    raise ValueError(f"existing {side} case missing L1.contract")
                if disk_contract.get("side") != side:
                    raise ValueError(f"existing {side} case side mismatch")
                if not _is_strict_int(disk_contract.get("expiry_ms")) or disk_contract["expiry_ms"] != target_expiry_ms:
                    raise ValueError(f"existing {side} case expiry_ms mismatch")
                if not disk_contract.get("short_instrument") or not disk_contract.get("long_instrument"):
                    raise ValueError(f"existing {side} case missing instruments")
                disk_built = (disk_case.get("build") or {}).get("built_at_ms")
                if not _is_strict_int(disk_built) or not (slot_ms <= disk_built <= eff_now):
                    raise ValueError(f"existing {side} case built_at_ms outside [slot_ms, now_ms]")
                disk_quote = case_entry(disk_case, "L2.quote")
                disk_val_ts = (
                    disk_quote.get("valuation_ts_ms")
                    if isinstance(disk_quote, Mapping) and _is_strict_int(disk_quote.get("valuation_ts_ms"))
                    else disk_case.get("asof_ms")
                )
                if not _is_strict_int(disk_val_ts) or not (0 <= (disk_built - disk_val_ts) <= 180_000) or disk_val_ts < (slot_ms - 180_000):
                    raise ValueError(f"existing {side} case valuation_ts_ms stale or outside slot window")
                if input_profile == "p0_strict@1":
                    existing_qual = evidence_qual.qualify_deal_case_pair(
                        disk_case if side == "put" else None,
                        disk_case if side == "call" else None,
                        target_expiry_ms=target_expiry_ms,
                        now_ms=eff_now,
                        slot_ms=slot_ms,
                        require_in_slot=True,
                        require_live_fresh=False,
                        require_content_sha256=False,
                        require_l3=True,
                        input_profile="p0_strict@1",
                        allow_single_side=True,
                        expected_short_delta_target_abs=expected_short_delta_target_abs,
                        require_short_delta_target=require_short_delta_target,
                    )
                    if not existing_qual["ok"]:
                        raise ValueError(f"existing {side} case unqualified: {existing_qual['error']}")
                existing_by_side[side] = (disk_case, disk_rel, disk_contract, disk_built, disk_val_ts)
            else:
                existing_by_side[side] = None

        if len(provided_sides) == 2:
            final_put_built = existing_by_side["put"][3] if existing_by_side["put"] else built_by_side["put"]
            final_call_built = existing_by_side["call"][3] if existing_by_side["call"] else built_by_side["call"]
            if abs(final_put_built - final_call_built) > 60_000:
                raise ValueError("final pair built_at_ms skew with existing disk case exceeds 60s")
            final_put_val = existing_by_side["put"][4] if existing_by_side["put"] else val_ts_by_side["put"]
            final_call_val = existing_by_side["call"][4] if existing_by_side["call"] else val_ts_by_side["call"]
            if abs(final_put_val - final_call_val) > 60_000:
                raise ValueError("final pair valuation_ts_ms skew with existing disk case exceeds 60s")

        wrote_sides: list[str] = []
        final_cases: dict[str, dict[str, Any]] = {}
        state_dirty = False
        for side in provided_sides:
            slot_key = f"{day}T{hh}|{side}"
            side_inc_target = _case_target(validated[side])
            existing_entry = existing_by_side[side]
            if existing_entry is not None:
                disk_case, disk_rel, disk_contract, _, _ = existing_entry
                final_cases[side] = disk_case
                if slot_key not in state["cases"] or (side_inc_target is not None and (state["cases"][slot_key] or {}).get("short_delta_target_abs") != side_inc_target):
                    state["cases"][slot_key] = {
                        "case_id": disk_case["case_id"],
                        "contract_key": f"{disk_contract['short_instrument']}|{disk_contract['long_instrument']}",
                        "path": disk_rel,
                        **({"short_delta_target_abs": _case_target(disk_case)} if _case_target(disk_case) is not None else {}),
                    }
                    state_dirty = True
                continue
            case = validated[side]
            inc_target = side_inc_target
            c = contracts_by_side[side]
            ckey = f"{c['short_instrument']}|{c['long_instrument']}"
            rel = f"cases/{day}/{hh}_{side}_{case['case_id']}.json.gz"
            archive.write_new(rel, _gzip_json(case), at_ms=eff_now, kind="case")
            state["cases"][slot_key] = {
                "case_id": case["case_id"],
                "contract_key": ckey,
                "path": rel,
                **({"short_delta_target_abs": inc_target} if inc_target is not None else {}),
            }
            if ckey in (state.get("contracts") or {}):
                rec_cases = state["contracts"][ckey].setdefault("cases", [])
                if not any(rc.get("case_id") == case["case_id"] for rc in rec_cases if isinstance(rc, Mapping)):
                    econ_c = case_entry(case, "L1.economics") or {}
                    fee_c = case_entry(case, "L2.fee") or {}
                    credit = econ_c.get("net_credit_after_fee_btc")
                    if credit is None and fee_c.get("delivery_fee_status") == "conditional_itm":
                        credit = econ_c.get("net_credit_after_entry_fee_btc")
                        if isinstance(fee_c.get("delivery_fee_rule"), Mapping):
                            state["contracts"][ckey]["delivery_fee_rule"] = dict(fee_c["delivery_fee_rule"])
                    rec_cases.append({
                        "case_id": case["case_id"],
                        "asof_ms": case.get("asof_ms"),
                        "net_credit_after_fee_btc": credit,
                        "path": rel,
                        **({"short_delta_target_abs": inc_target} if inc_target is not None else {}),
                    })
            wrote_sides.append(side)
            final_cases[side] = case
            state_dirty = True
        if wrote_sides or state_dirty:
            archive.save_state(state)
        return {
            "ok": True,
            "persisted": True,
            "lock_busy": False,
            "wrote_sides": wrote_sides,
            "cases": [final_cases[s] for s in provided_sides],
        }


def _workbench_decisions(workbench_dir: Path) -> tuple[list[Any], list[Any]]:
    """Lock episodes and Decision Path rows, read from the workbench state the archiver can read."""
    index = json.loads((workbench_dir / "locked_candidates" / "index.json").read_text(encoding="utf-8"))
    episodes = index.get("episodes") or []
    episodes = list(episodes.values()) if isinstance(episodes, Mapping) else list(episodes)
    records_path = workbench_dir / "decision_path" / "records.jsonl"
    records = [json.loads(line) for line in records_path.read_text(encoding="utf-8").splitlines() if line.strip()] \
        if records_path.exists() else []
    return episodes, records


def _http_json(url: str, token: str | None = None, timeout: int = 180) -> Any:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as response:
        return json.load(response)


def main() -> None:
    parser = argparse.ArgumentParser(description="research archive tick")
    parser.add_argument("command", choices=["tick", "verify", "backfill-legacy", "protocol-register",
                                            "promote", "retire", "readings", "scorecards", "reconcile-state",
                                            "backfill-levels", "player-canary"])
    parser.add_argument("--hypothesis")
    parser.add_argument("--reading")
    parser.add_argument("--label", default="")
    parser.add_argument("--approval", default="", help="what the user approved, in their words")
    parser.add_argument("--allow-provisional", action="store_true")
    parser.add_argument("--workbench-dir", default=os.environ.get("ASTRA_WORKBENCH_STATE_DIR", "/var/lib/xxproject/workbench"))
    parser.add_argument("--component")
    parser.add_argument("--version")
    parser.add_argument("--note", default="")
    parser.add_argument("--limit", type=int, default=12)
    parser.add_argument("--out", default="/tmp/player_canary.json")
    parser.add_argument("--root", default=os.environ.get("ASTRA_RESEARCH_ARCHIVE", "/var/lib/xxproject/research_archive"))
    parser.add_argument("--inbox", default=os.environ.get("ASTRA_RESEARCH_INBOX", "/var/lib/xxproject/research_inbox"))
    parser.add_argument("--receipts", default=os.environ.get("ASTRA_RESEARCH_RECEIPTS",
                                                             "/var/lib/xxproject/research_archive/receipts"))
    parser.add_argument("--workbench", default="http://127.0.0.1:8895")
    args = parser.parse_args()
    archive = Archive(args.root)
    if args.command == "verify":
        print(json.dumps(archive.verify(), ensure_ascii=False))
        return
    if args.command == "player-canary":
        # reads the archive, writes only --out; never chained, never scored (docs/opus/33 §6), so it runs
        # outside the operator lock and never holds up the timer's ticks
        key = os.environ.get("LLM_API_KEY") or os.environ.get("ASTRA_WORKBENCH_LLM_API_KEY")
        model = os.environ.get("ASTRA_WORKBENCH_LLM_MODEL") or "deepseek-flash"
        if not key:
            raise SystemExit("no LLM key in the environment")
        print(json.dumps(player_canary(archive.root, limit=args.limit, out=Path(args.out), run_player=lambda case, rnd, prev:
              player.run(case, rnd=rnd, previous=prev, api_key=key, model=model, timeout=PLAYER_TIMEOUT_S)),
              ensure_ascii=False))
        return
    if args.command != "tick":
        # operator commands write the same state and chain as the timer tick: never alongside it
        with operator_lock(archive):
            return _operator(args, archive)
    _tick_main(args, archive)


@contextmanager
def operator_lock(archive: Archive):
    lock = archive.root / "_state" / "tick.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise SystemExit("a tick or another command is running (_state/tick.lock); retry after it finishes")
    os.close(fd)
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def _operator(args: argparse.Namespace, archive: Archive) -> None:
    if args.command == "backfill-legacy":
        print(json.dumps(backfill_legacy(archive, args.workbench_dir, now_ms=int(time.time() * 1000))))
        return
    if args.command == "promote":
        print(json.dumps(research_promotion.promote(
            archive, args.hypothesis, now_ms=int(time.time() * 1000), label_cn=args.label,
            approval_cn=args.approval, allow_provisional=args.allow_provisional), ensure_ascii=False))
        return
    if args.command == "retire":
        print(json.dumps(research_promotion.retire(
            archive, args.reading, now_ms=int(time.time() * 1000), reason_cn=args.note), ensure_ascii=False))
        return
    if args.command == "reconcile-state":
        print(json.dumps(reconcile_state(archive), ensure_ascii=False))
        return
    if args.command == "backfill-levels":
        print(json.dumps(backfill_levels(archive, now_ms=int(time.time() * 1000)), ensure_ascii=False))
        return
    if args.command == "scorecards":
        print(json.dumps(research_scorecards.run(archive.root, now_ms=int(time.time() * 1000)), ensure_ascii=False))
        return
    if args.command == "readings":
        print(json.dumps(research_promotion.active_readings(archive.root), ensure_ascii=False, indent=1))
        return
    if args.command == "protocol-register":
        if args.component not in REGISTRABLE or not args.version:
            raise SystemExit(f"--component {'|'.join(REGISTRABLE)} and --version are required")
        now = int(time.time() * 1000)
        archive.append_line("protocols/versions.jsonl", {
            "schema": SCHEMA_PROTOCOL, "at_ms": now, "component": args.component, "version": args.version,
            "source": "approved_by_user", "note_cn": args.note}, at_ms=now, kind="protocol")
        print("registered")
        return
    raise SystemExit(f"unknown command {args.command}")


def _tick_main(args: argparse.Namespace, archive: Archive) -> None:
    token = os.environ.get("ASTRA_WORKBENCH_TOKEN")
    key = os.environ.get("LLM_API_KEY") or os.environ.get("ASTRA_WORKBENCH_LLM_API_KEY")
    model = os.environ.get("ASTRA_WORKBENCH_LLM_MODEL") or "deepseek-flash"
    snapshots_env = (os.environ.get("ASTRA_WORKBENCH_SNAPSHOTS_JSONL") or "").strip()
    snapshots_path = Path(snapshots_env) if snapshots_env else None
    lock = archive.root / "_state" / "tick.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            stale = time.time() - lock.stat().st_mtime >= 1_200
        except FileNotFoundError:
            stale = True
        if not stale:
            print(json.dumps({"skipped": "previous_tick_running"}))
            return
        lock.unlink(missing_ok=True)
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        os.close(fd)
        try:
            view = _http_json(args.workbench + "/api/workbench")
        except Exception as exc:
            view = None
            print(json.dumps({"view_error": type(exc).__name__}))
        report = tick(archive, now_ms=int(time.time() * 1000), view=view,
                      fetch_case=lambda sid: _http_json(
                          args.workbench + "/api/workbench/case-file/" + urllib.parse.quote(sid, safe=""), token),
                      deribit=Deribit(),
                      run_inquiry=(lambda case: inquiry.run(case, api_key=key, model=model, timeout=INQUIRY_TIMEOUT_S))
                      if key and os.environ.get("ASTRA_RESEARCH_INQUIRY_ENABLED") == "1" else None,
                      inbox=(Path(args.inbox), Path(args.receipts)),
                      decision_source=lambda: _workbench_decisions(Path(args.workbench_dir)),
                      run_player=(lambda case, rnd, prev: player.run(case, rnd=rnd, previous=prev, api_key=key,
                                                                     model=model, timeout=PLAYER_TIMEOUT_S))
                      # the shadow track starts only when the user has seen the isolation test (docs/opus/35 §5)
                      if key and os.environ.get("ASTRA_PLAYER_ENABLED") == "1"
                      and os.environ.get("ASTRA_AI_SHADOW_EXPERIMENT") != "1" else None,
                      snapshots_path=snapshots_path)
        print(json.dumps(report, ensure_ascii=False))
    finally:
        lock.unlink(missing_ok=True)


if __name__ == "__main__":
    main()

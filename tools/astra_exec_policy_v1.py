"""Pure deterministic execution policy engine (zero I/O, zero globals, live-exec-behavior@1.3.0)."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal, ROUND_DOWN
from typing import Any, Collection, Mapping, Sequence

if __package__:
    from .astra_exec_contracts_v1 import (
        D,
        ONE,
        SAT,
        ZERO,
        ActionType,
        BookQuote,
        BookStatus,
        CapitalAuthorization,
        CommandStatus,
        EpisodePatch,
        EpisodeState,
        ExecCommand,
        ExecConfig,
        ExchangeFacts,
        ExchangeOrder,
        ExposurePermission,
        InstrumentSpec,
        LifecyclePhase,
        P5DecisionContract,
        PolicyAction,
        StepResult,
        ask_slippage_cap_price,
        available_ask_within_ticks,
        available_bid_within_ticks,
        bid_slippage_floor_price,
        ceil_1e8,
        collect_episode_venue_ledgers,
        compute_contract_hash,
        contract_hash_for_contract,
        compute_ep_max_price,
        compute_episode_expiry_settlement,
        compute_es_floor_price,
        compute_margin_and_cash_requirements,
        compute_tp_plan,
        conservative_split_buy_outlay_btc,
        conservative_split_sell_proceeds_btc,
        dec_str,
        explain_ep_max_price,
        facts_clock_skew_ms,
        matches_episode_future,
        option_trade_fee_btc,
        quant_qty,
        round_tick_down,
        round_tick_up,
        short_mark_from_book,
        spread_stress_loss_btc,
        step_tick_down,
        sweep_ask_price,
        sweep_bid_price,
        trade_purpose_for_episode,
    )
else:
    from astra_exec_contracts_v1 import (
        D,
        ONE,
        SAT,
        ZERO,
        ActionType,
        BookQuote,
        BookStatus,
        CapitalAuthorization,
        CommandStatus,
        EpisodePatch,
        EpisodeState,
        ExecCommand,
        ExecConfig,
        ExchangeFacts,
        ExchangeOrder,
        ExposurePermission,
        InstrumentSpec,
        LifecyclePhase,
        P5DecisionContract,
        PolicyAction,
        StepResult,
        ask_slippage_cap_price,
        available_ask_within_ticks,
        available_bid_within_ticks,
        bid_slippage_floor_price,
        ceil_1e8,
        collect_episode_venue_ledgers,
        compute_contract_hash,
        contract_hash_for_contract,
        compute_ep_max_price,
        compute_episode_expiry_settlement,
        compute_es_floor_price,
        compute_margin_and_cash_requirements,
        compute_tp_plan,
        conservative_split_buy_outlay_btc,
        conservative_split_sell_proceeds_btc,
        dec_str,
        explain_ep_max_price,
        facts_clock_skew_ms,
        matches_episode_future,
        option_trade_fee_btc,
        quant_qty,
        round_tick_down,
        round_tick_up,
        short_mark_from_book,
        spread_stress_loss_btc,
        step_tick_down,
        sweep_ask_price,
        sweep_bid_price,
        trade_purpose_for_episode,
    )

_VERIFIED_REVOKE_ACTIONS = {"REVOKE_ALIGNED", "REVOKE_DISCRETIONARY"}
_VALID_LINK_STATES = {"SHADOW_LOCK_CREATED", "ALREADY_LINKED", "DIRECT_SEALED"}
_TERMINAL_VENUE_ORDER_STATES = {"filled", "cancelled", "rejected"}


def _matches_frozen_condition(episode, contract, digest):
    if (not digest or not episode.contract_hash or contract.hand_id != episode.hand_id
            or contract.dossier_id != episode.dossier_id or contract.episode_id != episode.p5_episode_id):
        return False
    return episode.contract_hash == compute_contract_hash(
        dossier_id=episode.dossier_id, hand_id=episode.hand_id, p5_episode_id=episode.p5_episode_id,
        decision_sha256=episode.decision_sha256 or contract.decision_sha256, condition_sha256=digest,
        short_instrument=episode.short_instrument, long_instrument=episode.long_instrument, expiry_ms=episode.expiry_ms,
    )


def mechanical_condition_active(
    episode,
    contract,
    now_ms,
    *,
    m1_expiry_silence_ms: int = ExecConfig.m1_expiry_silence_ms,
):
    if episode.entry_halt_reason == "M1_MECHANICAL" or episode.m1_triggered_at_ms is not None:
        return True
    cutoff_ms = episode.expiry_ms - max(0, int(m1_expiry_silence_ms or 0))
    return contract is not None and any(
        episode.created_at_ms <= recorded <= now_ms
        and 0 < observed <= recorded and observed >= episode.decided_at_ms and observed < cutoff_ms
        and _matches_frozen_condition(episode, contract, digest)
        for digest, observed, recorded in contract.mechanical_checks
    )


def classify_p5_revoke_for_episode(
    p5_contract: P5DecisionContract | None,
    episode: EpisodeState | None,
    *,
    p5_condition_triggered: bool = False,
) -> tuple[str, str | None]:
    """Retired in V2.3.1: AI hold review & AI_REVOKE carry zero live exit or halt authority.

    Historical settled SQLite episodes with exit_latch_reason='AI_REVOKE' remain readable
    via episode.exit_latched and derive_actual_exit_reason().
    """
    _ = (p5_contract, episode, p5_condition_triggered)
    return ("NONE", None)


def check_new_exposure_permission(
    *,
    purpose: str,
    p5_contract: P5DecisionContract | None,
    episode: EpisodeState | None,
    capital_auth: CapitalAuthorization,
    effective_budget_btc: Decimal | None,
    writes_permitted: bool,
    writes_disabled: bool = False,
    dcod_confirmed: bool = True,
    now_ms: int,
    venue_now_ms: int = 0,
    config: ExecConfig,
    require_p5_facts: bool = False,
    p5_condition_triggered: bool = False,
    last_ep_fill_at_ms: int | None = None,
    available_prot_btc: Decimal = ZERO,
    reserved_short_btc: Decimal = ZERO,
    slice_qty_btc: Decimal = ZERO,
    clock_skew_high: bool = False,
    has_external_pos: bool = False,
    live_spot_usd: Decimal | None = None,
) -> ExposurePermission:
    """Single authoritative gate deciding whether the current hand may open or add exposure (ADMIT / EP / ES)."""
    if purpose not in {"ADMIT", "EP", "ES"}:
        raise ValueError(f"invalid_new_exposure_purpose:{purpose}")

    if writes_disabled:
        return ExposurePermission(False, "WRITES_DISABLED", halt_entry=(episode is not None))
    if not writes_permitted:
        return ExposurePermission(False, "WRITES_NOT_PERMITTED", halt_entry=False)
    if not dcod_confirmed:
        return ExposurePermission(False, "DCOD_UNCONFIRMED", halt_entry=False)
    if not capital_auth.entry_armed:
        return ExposurePermission(
            False,
            "OPERATOR_PAUSE_ENTRY",
            halt_entry=(episode is not None and not episode.entry_closed),
        )

    if episode is not None:
        if episode.cashflow_settled or episode.entry_closed:
            return ExposurePermission(False, "ENTRY_CLOSED", halt_entry=True)
        if episode.exit_latched or episode.operator_exit_all:
            return ExposurePermission(False, episode.exit_latch_reason or "EXIT_LATCHED", halt_entry=True)
        if episode.entry_halted:
            return ExposurePermission(False, episode.entry_halt_reason or "ENTRY_HALTED", halt_entry=True)

    # Current valid P5 fact requirement: fail-closed when missing or unreadable
    revoke_kind, revoke_reason = classify_p5_revoke_for_episode(
        p5_contract,
        episode,
        p5_condition_triggered=p5_condition_triggered,
    )
    if revoke_kind == "EXIT":
        return ExposurePermission(
            False,
            revoke_reason or ("AI_REVOKE" if episode is not None else "P5_ALREADY_REVOKED"),
            halt_entry=True,
        )
    if revoke_kind == "HALT_ENTRY_ONLY":
        return ExposurePermission(
            False,
            revoke_reason or ("P5_UNVERIFIED_REVOKE_HALT" if episode is not None else "P5_ALREADY_REVOKED"),
            halt_entry=True,
        )
    if require_p5_facts and (p5_contract is None or not p5_contract.facts_readable):
        return ExposurePermission(False, "P5_FACTS_UNREADABLE", halt_entry=True)
    if p5_contract is not None:
        if not p5_contract.facts_readable:
            return ExposurePermission(False, "P5_FACTS_UNREADABLE", halt_entry=True)
        if episode is not None:
            expected_hash = contract_hash_for_contract(p5_contract)
            if (
                p5_contract.hand_id != episode.hand_id
                or p5_contract.dossier_id != episode.dossier_id
                or p5_contract.episode_id != episode.p5_episode_id
                or p5_contract.side != episode.side
                or p5_contract.short_instrument != episode.short_instrument
                or p5_contract.long_instrument != episode.long_instrument
                or p5_contract.expiry_ms != episode.expiry_ms
                or (episode.contract_hash and expected_hash != episode.contract_hash)
            ):
                return ExposurePermission(False, "P5_HAND_IDENTITY_MISMATCH", halt_entry=True)
        if p5_contract.decision != "Accept":
            return ExposurePermission(False, "P5_NOT_ACCEPT", halt_entry=True)
        if p5_contract.link_state not in _VALID_LINK_STATES:
            return ExposurePermission(False, f"INVALID_LINK_STATE:{p5_contract.link_state}", halt_entry=True)

    # Freshness & expiry time gates evaluated BEFORE post-window M1 attribution so an unentered hand
    # whose 180s window already expired is never misattributed to a later shadow M1 trigger.
    freshness_denied_reason: str | None = None
    entry_deadline_ms: int | None = None
    if purpose in {"ADMIT", "EP"} and p5_contract is not None:
        if p5_contract.decided_at_ms <= 0:
            freshness_denied_reason = "DECISION_TIMESTAMP_OUT_OF_WINDOW"
        elif not p5_contract.direct_sealed and p5_contract.link_recorded_at_ms <= 0:
            freshness_denied_reason = "LINK_TIMESTAMP_OUT_OF_WINDOW"
        else:
            dec_age = now_ms - p5_contract.decided_at_ms
            orig_dec_ok = -5_000 <= dec_age <= config.max_decision_age_ms
            if p5_contract.direct_sealed:
                orig_link_ok = True
                anchor_ms = p5_contract.decided_at_ms
                reval_min_ms = p5_contract.decided_at_ms
            else:
                link_age = now_ms - p5_contract.link_recorded_at_ms
                orig_link_ok = -5_000 <= link_age <= config.max_decision_age_ms
                anchor_ms = min(p5_contract.decided_at_ms, p5_contract.link_recorded_at_ms)
                reval_min_ms = max(p5_contract.decided_at_ms, p5_contract.link_recorded_at_ms)
            entry_deadline_ms = anchor_ms + config.max_decision_age_ms
            if not (orig_dec_ok and orig_link_ok):
                expected_chash = contract_hash_for_contract(p5_contract)
                reval_ts = p5_contract.entry_revalidated_at_ms
                reval_age = (now_ms - reval_ts) if reval_ts is not None else None
                reval_valid_identity = bool(
                    reval_ts is not None
                    and reval_ts > 0
                    and reval_ts >= reval_min_ms
                    and p5_contract.entry_revalidated_hand_id == p5_contract.hand_id
                    and p5_contract.entry_revalidated_contract_hash == expected_chash
                    and (
                        episode is None
                        or not episode.contract_hash
                        or p5_contract.entry_revalidated_contract_hash == episode.contract_hash
                    )
                )
                if reval_valid_identity and reval_ts is not None:
                    entry_deadline_ms = max(entry_deadline_ms, reval_ts + config.max_decision_age_ms)
                reval_ok = bool(
                    reval_valid_identity
                    and reval_age is not None
                    and (-5_000 <= reval_age <= config.max_decision_age_ms)
                )
                if not reval_ok:
                    freshness_denied_reason = (
                        "DECISION_TIMESTAMP_OUT_OF_WINDOW" if not orig_dec_ok else "LINK_TIMESTAMP_OUT_OF_WINDOW"
                    )

    if p5_contract is not None and p5_contract.condition_triggered:
        trig_ms = p5_contract.condition_triggered_at_ms
        if (
            episode is None
            and freshness_denied_reason is not None
            and (entry_deadline_ms is None or trig_ms is None or trig_ms > entry_deadline_ms)
        ):
            return ExposurePermission(False, freshness_denied_reason, halt_entry=False)
        return ExposurePermission(
            False,
            "P5_CONDITION_TRIGGERED" if episode is not None else "P5_PRE_ENTRY_CONDITION_TRIGGERED",
            halt_entry=True,
        )
    if p5_condition_triggered:
        if episode is None and freshness_denied_reason is not None:
            return ExposurePermission(False, freshness_denied_reason, halt_entry=False)
        return ExposurePermission(
            False,
            "P5_CONDITION_TRIGGERED" if episode is not None else "P5_PRE_ENTRY_CONDITION_TRIGGERED",
            halt_entry=True,
        )

    if purpose in {"ADMIT", "EP"} and p5_contract is not None:
        if p5_contract.shadow_terminal_excluded:
            return ExposurePermission(False, "SHADOW_TERMINAL_HAND_EXCLUDED", halt_entry=(episode is not None))
        if freshness_denied_reason is not None:
            return ExposurePermission(False, freshness_denied_reason, halt_entry=(episode is not None))
        if (
            live_spot_usd is not None
            and p5_contract.require_outside_at_t0
            and (purpose == "ADMIT" or (purpose == "EP" and episode is not None and episode.entry_started_at_ms is None))
        ):
            if live_spot_usd <= ZERO:
                return ExposurePermission(False, "SPOT_INDEX_UNAVAILABLE", halt_entry=False)
            strict_outside = (
                live_spot_usd > p5_contract.short_strike_usd
                if p5_contract.side == "put"
                else live_spot_usd < p5_contract.short_strike_usd
            )
            if not strict_outside:
                return ExposurePermission(False, "SPOT_NOT_STRICTLY_OUTSIDE_SHORT", halt_entry=False)

    if purpose == "ADMIT":
        if p5_contract is None:
            return ExposurePermission(False, "P5_FACTS_UNREADABLE", halt_entry=False)
        if (p5_contract.expiry_ms - now_ms) < config.min_entry_dte_ms:
            return ExposurePermission(False, "DTE_BELOW_30M", halt_entry=False)
        if venue_now_ms > 0 and (p5_contract.expiry_ms - venue_now_ms) < config.min_entry_dte_ms:
            return ExposurePermission(False, "DTE_BELOW_30M", halt_entry=False)
    elif episode is not None:
        eff_venue_ms = venue_now_ms if venue_now_ms > 0 else now_ms
        if (now_ms - episode.created_at_ms) >= config.entry_window_ms:
            return ExposurePermission(False, "ENTRY_WINDOW_EXPIRED", halt_entry=True)
        if purpose == "EP":
            if eff_venue_ms >= (episode.expiry_ms - config.min_entry_dte_ms):
                return ExposurePermission(False, "EP_PRE_EXPIRY_CUTOFF", halt_entry=True)
        elif purpose == "ES":
            if eff_venue_ms >= (episode.expiry_ms - config.es_submit_cutoff_ms):
                return ExposurePermission(False, "ES_PRE_EXPIRY_CUTOFF", halt_entry=True)
            if last_ep_fill_at_ms is not None and (now_ms - last_ep_fill_at_ms) >= config.es_rescue_window_ms:
                return ExposurePermission(False, "ES_RESCUE_WINDOW_EXPIRED", halt_entry=True)
            if slice_qty_btc > ZERO and (reserved_short_btc + slice_qty_btc) > available_prot_btc:
                return ExposurePermission(False, "INSUFFICIENT_PROTECTION_COVERAGE", halt_entry=False)

    if clock_skew_high:
        return ExposurePermission(
            False,
            "CLOCK_SKEW_HIGH" if episode is None else "RUNTIME_ANOMALY_HALT",
            halt_entry=(episode is not None),
        )
    if has_external_pos:
        return ExposurePermission(
            False,
            "NON_ZERO_EXISTING_VENUE_POSITIONS" if episode is None else "RUNTIME_ANOMALY_HALT",
            halt_entry=(episode is not None),
        )
    return ExposurePermission(True, None, halt_entry=False)


def _book_fresh_ok(book: BookQuote | None, now_ms: int, max_age_ms: int) -> bool:
    if book is None or book.status == BookStatus.DATA_GAP or book.fetched_at_ms <= 0:
        return False
    age_ms = now_ms - book.fetched_at_ms
    return -500 <= age_ms <= max_age_ms


def _entry_capital_and_margin_ok(
    *,
    episode: EpisodeState,
    facts: ExchangeFacts,
    target_qty_btc: Decimal,
    paid_ep_outlay_btc: Decimal,
    paid_unmatched_ep_outlay_btc: Decimal,
    unpaid_prot_cost_btc: Decimal,
    config: ExecConfig,
    effective_budget_btc: Decimal | None = None,
    apply_fixed_candidate_min_cash: bool = True,
) -> tuple[bool, str | None]:
    """Hard safety pre-check for real account funds, SM/PM initial margin, operational cash, and MM buffer."""
    if facts.spot_usd <= ZERO:
        return False, "SPOT_INDEX_UNAVAILABLE"

    short_mark = short_mark_from_book(facts.short_book)
    if not facts.portfolio_margining_enabled and short_mark <= ZERO:
        return False, "SHORT_MARK_UNAVAILABLE_FOR_SM"

    _stress_loss, m_req, min_cash = compute_margin_and_cash_requirements(
        side=episode.side,
        short_strike_usd=episode.short_strike_usd,
        long_strike_usd=episode.long_strike_usd,
        spot_usd=facts.spot_usd,
        qty_btc=target_qty_btc,
        unpaid_prot_cost_btc=unpaid_prot_cost_btc,
        short_mark_btc=short_mark,
        portfolio_margining_enabled=facts.portfolio_margining_enabled,
        put_stress_spot_factor=config.put_stress_spot_factor,
        candidate_min_cash_pm_per_btc=config.candidate_min_cash_pm_per_btc,
        candidate_min_cash_sm_per_btc=config.candidate_min_cash_sm_per_btc,
        apply_fixed_candidate_min_cash=apply_fixed_candidate_min_cash,
    )
    if facts.available_funds_btc < m_req:
        return False, "AVAILABLE_FUNDS_BELOW_INITIAL_MARGIN_REQ"
    balance_val = facts.balance_btc if facts.balance_btc is not None else facts.equity_btc
    if (balance_val + paid_unmatched_ep_outlay_btc) < min_cash:
        return False, "BALANCE_BELOW_CANDIDATE_MIN_CASH"
    if (
        facts.maintenance_margin_btc > ZERO
        and facts.equity_btc < (facts.maintenance_margin_btc * config.min_margin_buffer_ratio)
    ):
        return False, "MARGIN_BUFFER_BELOW_MINIMUM"
    return True, None


def _collect_episode_trade_and_stage1_ledgers(
    episode: EpisodeState,
    commands: Sequence[ExecCommand],
    venue_events: Sequence[Mapping[str, Any]],
    facts: ExchangeFacts,
    *,
    foreign_event_uids: Collection[str],
    foreign_order_ids: Collection[str],
) -> tuple[
    dict[str, list[dict[str, Any]]],
    dict[str, list[dict[str, Any]]],
    dict[str, Decimal],
    dict[str, Decimal],
]:
    """Build deduplicated episode-attributed trade maps & Stage-1 expiry totals for UNKNOWN verification."""
    ledgers = collect_episode_venue_ledgers(
        episode,
        commands,
        venue_events,
        facts=facts,
        foreign_event_uids=foreign_event_uids,
        foreign_order_ids=foreign_order_ids,
        assume_open_at_expiry=True,
    )
    return (
        ledgers["trades_by_lbl"],
        ledgers["trades_by_oid"],
        ledgers["ep_net_signed"],
        ledgers["stage1_abs_by_inst"],
    )


def _reconcile_commands(
    episode: EpisodeState,
    commands: Sequence[ExecCommand],
    venue_events: Sequence[Mapping[str, Any]],
    facts: ExchangeFacts,
    now_ms: int,
    config: ExecConfig,
    alerts: list[str],
    *,
    foreign_event_uids: Collection[str],
    foreign_order_ids: Collection[str],
) -> tuple[list[ExecCommand], dict[str, tuple[CommandStatus, Decimal, str | None]]]:
    """Complete-evidence UNKNOWN & OPEN order reconciliation (Spec 5.3 & Task Doc 3.4)."""
    open_by_oid: dict[str, ExchangeOrder] = {}
    open_by_lbl: dict[str, list[ExchangeOrder]] = {}
    for o in facts.open_orders:
        open_by_oid[o.order_id] = o
        if o.label:
            open_by_lbl.setdefault(o.label, []).append(o)

    trades_by_lbl, trades_by_oid, ep_net_signed, stage1_abs_by_inst = _collect_episode_trade_and_stage1_ledgers(
        episode,
        commands,
        venue_events,
        facts,
        foreign_event_uids=foreign_event_uids,
        foreign_order_ids=foreign_order_ids,
    )

    resolved: list[ExecCommand] = []
    resolutions: dict[str, tuple[CommandStatus, Decimal, str | None]] = {}

    for cmd in commands:
        if not cmd.is_open_or_unknown:
            resolved.append(cmd)
            continue

        probe = facts.order_probes.get(cmd.cmd_id)
        lbl_open_list = open_by_lbl.get(cmd.label, [])
        hist_lbl_list = list(facts.recent_orders_by_label.get(cmd.label, ()))
        probe_matches = list(probe.matched_orders) if probe is not None else []

        all_candidates: list[ExchangeOrder] = []
        if cmd.venue_order_id and cmd.venue_order_id in open_by_oid:
            all_candidates.append(open_by_oid[cmd.venue_order_id])
        all_candidates.extend(lbl_open_list)
        all_candidates.extend(hist_lbl_list)
        all_candidates.extend(probe_matches)

        distinct_oids = {o.order_id for o in all_candidates if o.order_id}
        dup_label_conflict = bool(
            (probe is not None and probe.duplicate_label_conflict)
            or len(distinct_oids) > 1
            or (cmd.venue_order_id is not None and any(oid != cmd.venue_order_id for oid in distinct_oids))
        )
        identity_conflict = any(
            o.instrument_name != cmd.instrument_name or o.direction.lower() != cmd.direction.lower()
            for o in all_candidates
        )
        open_match = (
            open_by_oid.get(cmd.venue_order_id)
            if cmd.venue_order_id
            else (lbl_open_list[0] if len(lbl_open_list) == 1 else None)
        )
        terminal_candidates = [o for o in all_candidates if o.order_state in _TERMINAL_VENUE_ORDER_STATES]
        state_contradiction = bool(
            (probe is not None and probe.endpoint_contradiction)
            or (open_match is not None and len(terminal_candidates) > 0)
            or len({o.order_state for o in terminal_candidates}) > 1
        )

        if dup_label_conflict or identity_conflict or state_contradiction:
            if dup_label_conflict:
                alerts.append(f"ORDER_RECONCILE_CONFLICT_DUPLICATE_LABEL:{cmd.label}")
            if identity_conflict:
                alerts.append(f"ORDER_RECONCILE_CONFLICT_IDENTITY:{cmd.label}")
            if state_contradiction:
                alerts.append(f"ORDER_RECONCILE_CONFLICT_STATE:{cmd.label}")
            resolved.append(cmd)
            continue

        # Aggregate confirmed trade fills for this command
        tmap: dict[str, dict[str, Any]] = {}
        for t in trades_by_lbl.get(cmd.label, ()):
            tmap[str(t["trade_id"])] = t
        if cmd.venue_order_id:
            for t in trades_by_oid.get(cmd.venue_order_id, ()):
                tmap[str(t["trade_id"])] = t
        for cand_o in all_candidates:
            for t in trades_by_oid.get(cand_o.order_id, ()):
                tmap[str(t["trade_id"])] = t
        trades_filled = sum((D(t["amount"]) for t in tmap.values()), ZERO)

        obs_oid = cmd.venue_order_id
        if obs_oid is None:
            if open_match is not None:
                obs_oid = open_match.order_id
            elif terminal_candidates:
                obs_oid = terminal_candidates[-1].order_id
            elif tmap:
                first_oid = str(next(iter(tmap.values())).get("order_id") or "")
                obs_oid = first_oid or None

        obs_filled = max(
            [cmd.filled_amount, trades_filled]
            + [o.filled_amount for o in all_candidates]
        )
        new_status = cmd.status

        if open_match is not None:
            if cmd.status in {CommandStatus.PREPARED_UNKNOWN, CommandStatus.SUBMIT_UNKNOWN}:
                new_status = CommandStatus.OPEN
            elif cmd.status == CommandStatus.CANCEL_UNKNOWN:
                if cmd.cancel_requested_at_ms and (now_ms - cmd.cancel_requested_at_ms) >= config.cancel_slow_warn_ms:
                    alerts.append(f"CANCEL_SLOW_ALERT:{cmd.purpose}:{cmd.label}")
        elif not facts.open_orders_complete:
            pass
        elif terminal_candidates:
            vo = terminal_candidates[-1]
            trades_for_vo = sum((D(t["amount"]) for t in trades_by_oid.get(vo.order_id, ())), ZERO)
            if trades_for_vo > vo.filled_amount:
                alerts.append(f"ORDER_TRADES_EXCEED_ORDER_FILLED:{cmd.label}")
            elif bool(facts.trades_complete) and trades_for_vo == vo.filled_amount:
                obs_oid = vo.order_id
                obs_filled = vo.filled_amount
                if vo.order_state == "filled" or (cmd.amount > ZERO and obs_filled >= cmd.amount):
                    new_status = CommandStatus.FILLED
                elif vo.order_state == "rejected" and obs_filled == ZERO:
                    new_status = CommandStatus.REJECTED
                else:
                    new_status = CommandStatus.CANCELLED
        else:
            # No open_match and no positive terminal order record found yet.
            if obs_oid is not None or cmd.status == CommandStatus.OPEN or trades_filled > ZERO:
                # Known order ID, previously OPEN order, or trade already observed: MUST get positive terminal vo!
                if cmd.status == CommandStatus.CANCEL_UNKNOWN and cmd.cancel_requested_at_ms and (
                    now_ms - cmd.cancel_requested_at_ms
                ) >= config.cancel_slow_warn_ms:
                    alerts.append(f"CANCEL_SLOW_ALERT:{cmd.purpose}:{cmd.label}")
            else:
                # Unknown venue_order_id (PREPARED_UNKNOWN / SUBMIT_UNKNOWN / precautionary CANCEL_UNKNOWN):
                # Enforce all 5 conjunctive negative-evidence proofs (Spec 5.3.2 & Task Doc 3.4).
                cmd_age_ms = max(0, now_ms - cmd.created_at_ms)
                if probe is None:
                    pass
                elif cmd_age_ms >= config.label_hot_cache_limit_ms or probe.label_query_status == "EXPIRED_HOT_CACHE":
                    # Task Doc 3.4: Past 25m label hot-cache window without positive vo -> NEVER fake EMPTY_CONFIRMED!
                    alerts.append(f"UNKNOWN_UNVERIFIABLE_PAST_HOT_CACHE:{cmd.purpose}:{cmd.label}")
                else:
                    fresh_srv = probe.fresh_est_server_ms
                    cond_a = (
                        fresh_srv is not None
                        and facts.clock_rtt_ok
                        and fresh_srv > (cmd.valid_until_ms + config.clock_safety_margin_ms)
                    )
                    cond_b = facts.open_orders_complete and open_match is None
                    cond_c = probe.label_query_status == "EMPTY_CONFIRMED"
                    cond_d = (
                        probe.inst_history_recent_complete
                        and (cmd_age_ms < config.archive_history_threshold_ms or probe.inst_history_archive_complete)
                        and len(probe.matched_orders) == 0
                    )
                    cond_e = False
                    if bool(facts.trades_complete) and facts.positions_complete and fresh_srv is not None:
                        inst = cmd.instrument_name
                        ep_net = ep_net_signed.get(inst, ZERO)
                        venue_pos = sum((p.size for p in facts.positions if p.instrument_name == inst), ZERO)
                        if fresh_srv < episode.expiry_ms:
                            cond_e = ep_net == venue_pos
                        else:
                            pre_exp_abs = abs(ep_net)
                            st1_abs = stage1_abs_by_inst.get(inst, ZERO)
                            cond_e = (
                                bool(facts.tx_logs_complete)
                                and venue_pos == ZERO
                                and (
                                    (pre_exp_abs > ZERO and st1_abs == pre_exp_abs)
                                    or (pre_exp_abs == ZERO and st1_abs == ZERO and fresh_srv >= episode.expiry_ms + 5_000)
                                )
                            )
                    if cond_a and cond_b and cond_c and cond_d and cond_e:
                        new_status = CommandStatus.EXPIRED_UNFILLED

        if new_status != cmd.status or obs_filled != cmd.filled_amount or obs_oid != cmd.venue_order_id:
            resolutions[cmd.cmd_id] = (new_status, obs_filled, obs_oid)
            resolved.append(replace(cmd, status=new_status, filled_amount=obs_filled, venue_order_id=obs_oid))
        else:
            resolved.append(cmd)

    return resolved, resolutions


def _aggregate_episode_fills(
    episode: EpisodeState,
    commands: Sequence[ExecCommand],
    venue_events: Sequence[Mapping[str, Any]],
    facts: ExchangeFacts,
    *,
    foreign_event_uids: Collection[str] = (),
    foreign_order_ids: Collection[str] = (),
) -> dict[str, Any]:
    ledgers = collect_episode_venue_ledgers(
        episode,
        commands,
        venue_events,
        facts=facts,
        foreign_event_uids=foreign_event_uids,
        foreign_order_ids=foreign_order_ids,
    )
    cmd_by_lbl = ledgers["cmd_by_lbl"]
    cmd_by_oid = ledgers["cmd_by_oid"]
    user_trades = ledgers["user_trades"]
    tx_trade = ledgers["tx_trade"]
    stage1_rows = ledgers["stage1_rows"]
    stage2_rows = ledgers["stage2_rows"]

    totals: dict[str, Any] = {
        "ep_qty": ZERO,
        "ep_gross": ZERO,
        "ep_fee": ZERO,
        "es_qty": ZERO,
        "es_gross": ZERO,
        "es_fee": ZERO,
        "tp_qty": ZERO,
        "tp_gross": ZERO,
        "tp_fee": ZERO,
        "rx_qty": ZERO,
        "rx_gross": ZERO,
        "rx_fee": ZERO,
        "lx_qty": ZERO,
        "lx_gross": ZERO,
        "lx_fee": ZERO,
        "missing_tx_count": 0,
        "latest_ep_trade_ms": ledgers["latest_ep_trade_ms"],
        "earliest_es_trade_ms": ledgers["earliest_es_trade_ms"],
    }
    for tid in sorted(set(user_trades) | set(tx_trade)):
        tr = user_trades.get(tid) or {}
        tx = tx_trade.get(tid)
        if tx is None:
            totals["missing_tx_count"] += 1
        qty = D(tr["amount"]) if "amount" in tr else D(tx["amount"])
        price = D(tr["price"]) if tr.get("price") is not None else D(tx["price"])
        fee = D(tx["commission"]) if tx is not None else D(tr["fee"])
        purpose = trade_purpose_for_episode(
            tr, episode=episode, cmd_by_label=cmd_by_lbl, cmd_by_order_id=cmd_by_oid, tx_or_raw=tx
        )
        gross = qty * price
        k = purpose.lower()
        if f"{k}_qty" in totals:
            totals[f"{k}_qty"] += qty
            totals[f"{k}_gross"] += gross
            totals[f"{k}_fee"] += fee

    close_short_qty = totals["tp_qty"] + totals["rx_qty"]
    _, _, exp_complete = compute_episode_expiry_settlement(
        short_instrument=episode.short_instrument,
        long_instrument=episode.long_instrument,
        es_qty=totals["es_qty"],
        close_short_qty=close_short_qty,
        ep_qty=totals["ep_qty"],
        lx_qty=totals["lx_qty"],
        stage1_rows=stage1_rows,
        stage2_rows=stage2_rows,
        positions=facts.positions,
        expiry_ms=episode.expiry_ms,
        server_time_ms=facts.server_time_ms,
    )
    totals["stage1_count"] = len(stage1_rows)
    totals["stage2_count"] = len(stage2_rows)
    totals["expiry_settlement_complete"] = exp_complete
    return totals


def _freeze_entry_closure(
    *,
    close_reason: str,
    fills: Mapping[str, Any],
    exit_latched: bool,
    now_ms: int,
    config: ExecConfig,
    short_spec: InstrumentSpec | None,
    alerts: list[str],
) -> dict[str, Any]:
    ep_filled = fills["ep_qty"]
    es_filled = fills["es_qty"]
    matched_qty = min(ep_filled, es_filled)
    if ep_filled > ZERO and matched_qty > ZERO:
        matched_prot_ex_fee = ceil_1e8(fills["ep_gross"] * matched_qty / ep_filled)
        matched_ep_fee = ceil_1e8(fills["ep_fee"] * matched_qty / ep_filled)
    else:
        matched_prot_ex_fee = ZERO
        matched_ep_fee = ZERO
    if es_filled > ZERO and matched_qty > ZERO:
        matched_short_proceeds = (fills["es_gross"] * matched_qty / es_filled).quantize(SAT)
        matched_es_fee = ceil_1e8(fills["es_fee"] * matched_qty / es_filled)
    else:
        matched_short_proceeds = ZERO
        matched_es_fee = ZERO
    matched_entry_fees = matched_ep_fee + matched_es_fee
    matched_net_credit = matched_short_proceeds - matched_prot_ex_fee - matched_entry_fees
    unmatched_prot_qty = max(ZERO, ep_filled - matched_qty)
    unmatched_prot_cost = (fills["ep_gross"] + fills["ep_fee"]) - (matched_prot_ex_fee + matched_ep_fee)

    tp_budget_total = ZERO
    tp_cap_init = ZERO
    tp_target_capture_ratio: Decimal | None = None
    tp_substate: str | None = None
    if matched_qty > ZERO and not exit_latched and short_spec is not None:
        if not config.tp_enabled:
            tp_substate = "TP_DISABLED"
            tp_target_capture_ratio = None
        else:
            plan = compute_tp_plan(
                matched_net_credit_btc=matched_net_credit,
                short_qty_btc=matched_qty,
                short_spec=short_spec,
                tp_spent_btc=ZERO,
                profit_capture_ratio=config.tp_profit_capture_ratio,
            )
            tp_budget_total = plan.budget_total_btc
            tp_cap_init = plan.limit_price_btc
            tp_target_capture_ratio = plan.target_capture_ratio
            tp_substate = plan.substate
            if plan.alert:
                alerts.append(plan.alert)

    return {
        "entry_closed": True,
        "entry_closed_at_ms": now_ms,
        "entry_closure_reason": close_reason,
        "matched_qty": matched_qty,
        "matched_short_proceeds": matched_short_proceeds,
        "matched_prot_ex_fee": matched_prot_ex_fee,
        "matched_entry_fees": matched_entry_fees,
        "matched_net_credit": matched_net_credit,
        "unmatched_prot_qty": unmatched_prot_qty,
        "unmatched_prot_cost": unmatched_prot_cost,
        "tp_budget_total": tp_budget_total,
        "tp_cap_init": tp_cap_init,
        "tp_target_capture_ratio": tp_target_capture_ratio,
        "tp_substate": tp_substate,
    }


def evaluate_step(
    episode: EpisodeState,
    capital_auth: CapitalAuthorization,
    commands: Sequence[ExecCommand],
    venue_events: Sequence[Mapping[str, Any]],
    facts: ExchangeFacts,
    now_ms: int,
    config: ExecConfig,
    *,
    effective_budget_btc: Decimal | None = None,
    p5_contract: P5DecisionContract | None = None,
    p5_condition_triggered: bool = False,
    writes_disabled: bool = False,
    require_p5_facts: bool = False,
    dcod_confirmed: bool = True,
    apply_fixed_candidate_min_cash: bool = True,
    foreign_event_uids: Collection[str] = (),
    foreign_order_ids: Collection[str] = (),
) -> StepResult:
    """Single deterministic control-step transition (live-exec-behavior@1.3.0)."""
    alerts: list[str] = list(episode.alerts)
    notes: list[str] = []
    entry_wait_diag: dict[str, Any] | None = None

    def _dedup_alerts(xs: list[str]) -> tuple[str, ...]:
        seen: set[str] = set()
        out: list[str] = []
        for x in xs:
            if x not in seen:
                seen.add(x)
                out.append(x)
        return tuple(out[-24:])

    b_eff = effective_budget_btc if effective_budget_btc is not None else episode.effective_budget_at_entry_btc

    # 1. Reconcile active/unknown commands first via complete-evidence rules
    eff_cmds, resolutions = _reconcile_commands(
        episode,
        commands,
        venue_events,
        facts,
        now_ms,
        config,
        alerts,
        foreign_event_uids=foreign_event_uids,
        foreign_order_ids=foreign_order_ids,
    )
    fills = _aggregate_episode_fills(
        episode,
        eff_cmds,
        venue_events,
        facts,
        foreign_event_uids=foreign_event_uids,
        foreign_order_ids=foreign_order_ids,
    )

    ep_filled = fills["ep_qty"]
    es_filled = fills["es_qty"]
    close_short_filled = fills["tp_qty"] + fills["rx_qty"]
    lx_filled = fills["lx_qty"]

    # 2. Venue positions & anomalies
    short_pos = ZERO
    prot_pos = ZERO
    ext_opt_pos = ZERO
    ext_fut_pos = ZERO
    stage2_fut_pos = ZERO
    for p in facts.positions:
        if p.instrument_name == episode.short_instrument:
            short_pos += p.size
        elif p.instrument_name == episode.long_instrument:
            prot_pos += p.size
        elif matches_episode_future(p.instrument_name, episode.short_instrument):
            if facts.server_time_ms >= episode.expiry_ms:
                stage2_fut_pos += p.size
            else:
                ext_fut_pos += p.size
        else:
            if p.kind == "future":
                ext_fut_pos += p.size
            else:
                ext_opt_pos += p.size

    short_qty = max(ZERO, -short_pos)
    if short_pos > ZERO:
        alerts.append("UNEXPECTED_LONG_IN_SHORT_LEG")
    if prot_pos < ZERO:
        alerts.append("UNEXPECTED_SHORT_IN_LONG_LEG")
    if ext_opt_pos != ZERO or ext_fut_pos != ZERO:
        alerts.append("EXTERNAL_UNATTRIBUTED_POSITION")
    if stage2_fut_pos != ZERO:
        alerts.append("STAGE2_DELIVERY_FUTURE_PENDING")

    naked_breach = facts.api_error is None and facts.positions_complete and (prot_pos < short_qty)
    if naked_breach:
        alerts.append("NAKED_SHORT_BREACH")

    clock_skew_high = facts_clock_skew_ms(facts, now_ms) > config.max_clock_skew_ms
    if clock_skew_high:
        alerts.append("CLOCK_SKEW_HIGH")
    venue_now_ms = facts.server_time_ms if facts.server_time_ms > 0 else now_ms

    # 3. Unknowns and active reservations
    ep_cmds = [c for c in eff_cmds if c.purpose == "EP"]
    es_cmds = [c for c in eff_cmds if c.purpose == "ES"]
    tp_cmds = [c for c in eff_cmds if c.purpose == "TP"]
    rx_cmds = [c for c in eff_cmds if c.purpose == "RX"]
    lx_cmds = [c for c in eff_cmds if c.purpose == "LX"]

    entry_cmds_open_or_unknown = [c for c in (*ep_cmds, *es_cmds) if c.is_open_or_unknown]
    any_unknown = any(c.is_blocking_unknown for c in eff_cmds)
    has_unknown_ep = any(c.is_blocking_unknown for c in ep_cmds)
    has_unknown_tp = any(c.is_blocking_unknown for c in tp_cmds)
    has_unknown_rx = any(c.is_blocking_unknown for c in rx_cmds)
    has_unknown_lx = any(c.is_blocking_unknown for c in lx_cmds)

    reserved_es_rem = sum((c.reserved_remaining for c in es_cmds if c.is_open_or_unknown), ZERO)
    pending_ep_rem = sum((c.reserved_remaining for c in ep_cmds if c.is_open_or_unknown), ZERO)
    pending_lx_rem = sum((c.reserved_remaining for c in lx_cmds if c.is_open_or_unknown), ZERO)
    pending_rx_rem = sum((c.reserved_remaining for c in rx_cmds if c.is_open_or_unknown), ZERO)

    ep_cmd_filled = sum((c.filled_amount for c in ep_cmds), ZERO)
    es_cmd_filled = sum((c.filled_amount for c in es_cmds), ZERO)
    close_cmd_filled = sum((c.filled_amount for c in (*tp_cmds, *rx_cmds)), ZERO)
    lx_cmd_filled = sum((c.filled_amount for c in lx_cmds), ZERO)
    ep_trades_lagging = ep_cmd_filled > ep_filled
    es_trades_lagging = es_cmd_filled > es_filled
    close_trades_lagging = close_cmd_filled > close_short_filled
    lx_trades_lagging = lx_cmd_filled > lx_filled
    pre_expiry = venue_now_ms < episode.expiry_ms
    exp_prot_from_fills = max(ZERO, ep_filled - lx_filled)
    exp_short_from_fills = max(ZERO, es_filled - close_short_filled)
    prot_pos_lagging = pre_expiry and (prot_pos < exp_prot_from_fills)
    short_pos_lagging = pre_expiry and (short_qty < exp_short_from_fills)
    entry_sync_lagging = ep_trades_lagging or es_trades_lagging or prot_pos_lagging or short_pos_lagging
    close_sync_lagging = close_trades_lagging or lx_trades_lagging
    any_sync_lagging = entry_sync_lagging or close_sync_lagging
    eff_short_for_res = max(short_qty, exp_short_from_fills, max(ZERO, es_cmd_filled - close_short_filled))

    reserved_short = eff_short_for_res + reserved_es_rem
    available_prot = max(ZERO, prot_pos - pending_lx_rem)

    entry_started_at_ms = episode.entry_started_at_ms
    if entry_started_at_ms is None and (ep_cmds or ep_filled > ZERO or es_filled > ZERO):
        entry_started_at_ms = min([c.created_at_ms for c in (*ep_cmds, *es_cmds)] + [now_ms])

    entry_spot_usd = episode.entry_spot_usd
    if entry_spot_usd is None and facts.spot_usd > ZERO and (ep_filled > ZERO or es_filled > ZERO):
        entry_spot_usd = facts.spot_usd

    last_ep_fill_at_ms = episode.last_ep_fill_at_ms
    if ep_filled > ZERO:
        filled_ep_cmd_ms = max(
            [c.updated_at_ms or c.created_at_ms for c in ep_cmds if c.filled_amount > ZERO] + [0]
        )
        cand_ep_ms = max(fills["latest_ep_trade_ms"] or 0, filled_ep_cmd_ms)
        if last_ep_fill_at_ms is None:
            last_ep_fill_at_ms = cand_ep_ms if cand_ep_ms > 0 else now_ms
        elif cand_ep_ms > last_ep_fill_at_ms:
            last_ep_fill_at_ms = cand_ep_ms

    # Anchor ES first-fill timestamp unconditionally on es_filled > 0 for M1 grid phase.
    m1_entry_at_ms = episode.m1_entry_at_ms
    m1_entry_index_usd = episode.m1_entry_index_usd
    if m1_entry_at_ms is None and es_filled > ZERO:
        earliest_es_tr_ms = int(fills.get("earliest_es_trade_ms") or 0)
        cmd_ts_cands = [
            c.updated_at_ms or c.created_at_ms
            for c in es_cmds
            if c.filled_amount > ZERO and (c.updated_at_ms or c.created_at_ms) > 0
        ]
        filled_es_cmd_ms = min(cmd_ts_cands) if cmd_ts_cands else 0
        m1_entry_at_ms = (
            earliest_es_tr_ms
            if earliest_es_tr_ms > 0
            else (filled_es_cmd_ms if filled_es_cmd_ms > 0 else now_ms)
        )
        m1_entry_index_usd = facts.spot_usd if facts.spot_usd > ZERO else episode.entry_spot_usd

    # 4. Alerts, Irreversible Exit Latch & Entry Halt triggers (P5 AI hold review retired in V2.3.1)
    if require_p5_facts and (p5_contract is None or not p5_contract.facts_readable):
        alerts.append("P5_FACTS_UNREADABLE")
    # Clear any stale V2.2/V2.3.0 hold-review alerts (and stale TP_UNATTAINABLE_ALERT when TP is disabled).
    alerts = [
        a for a in alerts
        if a not in {"HOLD_REVIEW_LLM_UNAVAILABLE", "HOLD_REVIEW_EVIDENCE_UNAVAILABLE"}
        and (config.tp_enabled or a != "TP_UNATTAINABLE_ALERT")
    ]

    m1_active = mechanical_condition_active(
        episode, p5_contract, now_ms, m1_expiry_silence_ms=config.m1_expiry_silence_ms
    )
    if p5_contract and p5_contract.revoked and not m1_active:
        notes.append("AI_REVOKE_RETIRED_IGNORED")

    operator_exit_all = episode.operator_exit_all
    exit_latched = episode.exit_latched
    exit_latch_reason = episode.exit_latch_reason
    exit_started_at_ms = episode.exit_started_at_ms

    own_short_remaining = max(es_filled, es_cmd_filled, episode.matched_qty_btc) - max(close_short_filled, close_cmd_filled)
    if not exit_latched:
        if operator_exit_all:
            exit_latched = True
            exit_latch_reason = "OPERATOR_EXIT_ALL"
            exit_started_at_ms = exit_started_at_ms if exit_started_at_ms is not None else now_ms
        elif naked_breach:
            exit_latched = True
            exit_latch_reason = "NAKED_SHORT_BREACH"
            exit_started_at_ms = exit_started_at_ms if exit_started_at_ms is not None else now_ms
        elif m1_active and own_short_remaining > ZERO:
            exit_latched = True
            exit_latch_reason = "M1_MECHANICAL"
            exit_started_at_ms = now_ms
    else:
        if operator_exit_all and exit_latch_reason != "OPERATOR_EXIT_ALL":
            exit_latch_reason = "OPERATOR_EXIT_ALL"
        elif naked_breach and exit_latch_reason != "OPERATOR_EXIT_ALL":
            exit_latch_reason = "NAKED_SHORT_BREACH"

    entry_halted = (
        episode.entry_halted
        or exit_latched
        or writes_disabled
        or (not capital_auth.entry_armed)
        or m1_active
    )
    entry_halt_reason = episode.entry_halt_reason
    if m1_active and not episode.exit_latched and not episode.entry_closed and not entry_halt_reason:
        # Persist the verified condition even while an ES cancel / fill is unresolved,
        # without overwriting an earlier entry halt reason or closed entry attribution.
        entry_halt_reason = "M1_MECHANICAL"
    elif exit_latched and not entry_halt_reason:
        entry_halt_reason = exit_latch_reason
    elif writes_disabled and not entry_halt_reason:
        entry_halt_reason = "WRITES_DISABLED"
    elif not capital_auth.entry_armed and not episode.entry_closed and not entry_halt_reason:
        entry_halt_reason = "OPERATOR_PAUSE_ENTRY"

    short_spec = facts.short_spec
    long_spec = facts.long_spec
    min_s = short_spec.min_trade_amount if short_spec is not None else Decimal("0.1")
    min_l = long_spec.min_trade_amount if long_spec is not None else Decimal("0.1")
    target_qty = episode.target_qty_btc
    uncovered_prot = quant_qty(available_prot - reserved_short, min_s)
    need_short = quant_qty(target_qty - es_filled - reserved_es_rem, min_s)
    need_prot = quant_qty(target_qty - ep_filled - pending_ep_rem, min_l)
    has_external_pos = ext_opt_pos != ZERO or ext_fut_pos != ZERO

    next_entry_purpose: str | None = None
    if uncovered_prot >= min_s and need_short >= min_s:
        next_entry_purpose = "ES"
    elif need_prot >= min_l:
        next_entry_purpose = "EP"

    entry_perm = ExposurePermission(False, "ENTRY_CLOSED", halt_entry=True)
    if not episode.entry_closed and not entry_halted:
        # While an entry order is already in flight or syncing fills, check episode-wide exposure validity ("ES");
        # once ready to decide the next leg, enforce that leg's exact freshness & DTE window as well.
        probe_purpose = (
            "ES"
            if (entry_cmds_open_or_unknown or entry_sync_lagging or next_entry_purpose is None)
            else next_entry_purpose
        )
        probe_slice = (
            min(uncovered_prot, need_short, config.max_entry_slice_btc)
            if probe_purpose == "ES" and uncovered_prot >= min_s and need_short >= min_s
            else ZERO
        )
        probe_ep = replace(
            episode,
            entry_halted=entry_halted,
            entry_halt_reason=entry_halt_reason,
            exit_latched=exit_latched,
            exit_latch_reason=exit_latch_reason,
            operator_exit_all=operator_exit_all,
        )
        entry_perm = check_new_exposure_permission(
            purpose=probe_purpose,
            p5_contract=p5_contract,
            episode=probe_ep,
            capital_auth=capital_auth,
            effective_budget_btc=b_eff,
            writes_permitted=not writes_disabled,
            writes_disabled=writes_disabled,
            dcod_confirmed=dcod_confirmed,
            now_ms=now_ms,
            venue_now_ms=venue_now_ms,
            config=config,
            require_p5_facts=require_p5_facts,
            p5_condition_triggered=p5_condition_triggered,
            last_ep_fill_at_ms=last_ep_fill_at_ms if probe_purpose == "ES" else None,
            available_prot_btc=available_prot,
            reserved_short_btc=reserved_short,
            slice_qty_btc=probe_slice,
            clock_skew_high=clock_skew_high,
            has_external_pos=has_external_pos,
            live_spot_usd=facts.spot_usd if probe_purpose == "EP" and episode.entry_started_at_ms is None else None,
        )
        if not entry_perm.allowed and entry_perm.halt_entry:
            entry_halted = True
            entry_halt_reason = entry_perm.reason
            if entry_perm.reason in {"P5_FACTS_UNREADABLE", "P5_HAND_IDENTITY_MISMATCH"}:
                alerts.append(f"{entry_perm.reason}_ENTRY_HALTED")

    # 5. Formal Irreversible entry_closed
    entry_closed = episode.entry_closed
    entry_closed_at_ms = episode.entry_closed_at_ms
    entry_closure_reason = episode.entry_closure_reason
    matched_qty = episode.matched_qty_btc
    matched_short_proceeds = episode.matched_short_proceeds_btc
    matched_prot_ex_fee = episode.matched_prot_cost_ex_fee_btc
    matched_entry_fees = episode.matched_entry_fees_btc
    matched_net_credit = episode.matched_net_credit_btc
    unmatched_prot_qty = episode.unmatched_prot_qty_btc
    unmatched_prot_cost = episode.unmatched_prot_cost_btc
    tp_budget_total = episode.tp_budget_total_btc
    tp_cap_init = episode.tp_cap_init_btc
    tp_target_capture_ratio = episode.tp_target_capture_ratio
    tp_substate = episode.tp_substate
    estimated_abort_loss_at_ep = episode.estimated_abort_loss_at_ep_btc

    if (
        not entry_closed
        and facts.api_error is None
        and not entry_cmds_open_or_unknown
        and not entry_sync_lagging
        and (es_filled == ZERO or exit_latched or short_spec is not None)
    ):
        close_reason: str | None = None
        if es_filled >= target_qty:
            close_reason = "FULL_TARGET_FILLED"
        elif exit_latched:
            close_reason = f"PREEMPTED_BY_{exit_latch_reason or 'EXIT'}"
        elif entry_halted:
            if es_filled > ZERO:
                close_reason = f"PARTIAL_SHRUNK_ENTRY:{entry_halt_reason or 'HALTED'}"
            elif ep_filled > ZERO:
                close_reason = f"LONG_ONLY_ABORT:{entry_halt_reason or 'HALTED'}"
            else:
                close_reason = f"ABORTED_ZERO_FILL:{entry_halt_reason or 'HALTED'}"

        if close_reason is not None:
            frozen_ep = _freeze_entry_closure(
                close_reason=close_reason,
                fills=fills,
                exit_latched=exit_latched,
                now_ms=now_ms,
                config=config,
                short_spec=short_spec,
                alerts=alerts,
            )
            entry_closed = True
            entry_closed_at_ms = frozen_ep["entry_closed_at_ms"]
            entry_closure_reason = frozen_ep["entry_closure_reason"]
            entry_halted = True
            matched_qty = frozen_ep["matched_qty"]
            matched_short_proceeds = frozen_ep["matched_short_proceeds"]
            matched_prot_ex_fee = frozen_ep["matched_prot_ex_fee"]
            matched_entry_fees = frozen_ep["matched_entry_fees"]
            matched_net_credit = frozen_ep["matched_net_credit"]
            unmatched_prot_qty = frozen_ep["unmatched_prot_qty"]
            unmatched_prot_cost = frozen_ep["unmatched_prot_cost"]
            tp_budget_total = frozen_ep["tp_budget_total"]
            tp_cap_init = frozen_ep["tp_cap_init"]
            tp_target_capture_ratio = frozen_ep["tp_target_capture_ratio"]
            tp_substate = frozen_ep["tp_substate"]

    # Track 10009 cash wall state from commands & episode
    rx_cash_wall_10009 = episode.rx_cash_wall_10009
    if rx_cmds:
        last_rx = rx_cmds[-1]
        if last_rx.status == CommandStatus.REJECTED and last_rx.last_error and (
            "10009" in last_rx.last_error or "not_enough_funds" in last_rx.last_error.lower()
        ):
            rx_cash_wall_10009 = True
        elif last_rx.status == CommandStatus.FILLED:
            rx_cash_wall_10009 = False
    if short_qty == ZERO:
        rx_cash_wall_10009 = False
    if exit_latched and rx_cash_wall_10009 and short_qty > ZERO:
        alerts.append("RX_MARGIN_OR_CASH_EXHAUSTED_SPREAD_HEDGED_MANUAL_DECISION")

    rx_quote_samples = episode.rx_quote_samples

    # Shared milestone predicate (Spec 2.1): reused by Branch 3 (LX) and Section 7
    short_liability_cleared = (
        facts.api_error is None
        and facts.positions_complete
        and facts.open_orders_complete
        and short_qty == ZERO
        and not es_trades_lagging
        and not close_trades_lagging
        and not short_pos_lagging
        and not any(c.purpose in {"ES", "TP", "RX"} and c.is_open_or_unknown for c in eff_cmds)
    )

    # 6. Action Selection
    actions: list[PolicyAction] = []
    if writes_disabled:
        if any(c.is_open_or_unknown for c in eff_cmds) or short_qty > ZERO or prot_pos > ZERO:
            alerts.append("WRITES_DISABLED_OPEN_ORDERS_OR_RISK_MANUAL_TAKEOVER")
    elif facts.api_error is not None or (
        facts.rate_limited_until_ms is not None and now_ms < facts.rate_limited_until_ms
    ):
        alerts.append(f"VENUE_DEGRADED:{facts.api_error or 'RATE_LIMITED'}")
    else:

        def _cancel_retry_ready(c: ExecCommand) -> bool:
            if c.status == CommandStatus.OPEN:
                return True
            return c.cancel_requested_at_ms is None or (now_ms - c.cancel_requested_at_ms) >= 2_000

        # Cancel any entry orders if entry halted or exit latched
        if entry_halted or exit_latched:
            for c in entry_cmds_open_or_unknown:
                if (
                    c.status in {CommandStatus.OPEN, CommandStatus.CANCEL_UNKNOWN}
                    or (
                        c.status in {CommandStatus.PREPARED_UNKNOWN, CommandStatus.SUBMIT_UNKNOWN}
                        and venue_now_ms <= (c.valid_until_ms + config.clock_safety_margin_ms)
                    )
                ) and _cancel_retry_ready(c):
                    actions.append(
                        PolicyAction(
                            action_type=ActionType.CANCEL_BY_LABEL,
                            target_cmd_id=c.cmd_id,
                            target_label=c.label,
                            reason=exit_latch_reason or entry_halt_reason or "HALT_ENTRY",
                        )
                    )

        # Branch 1: Irreversible Exit Path (Spec 3.2 RX: exact boolean complement + 10009 hedged backoff)
        if exit_latched:
            for c in tp_cmds:
                if c.is_open_or_unknown and _cancel_retry_ready(c):
                    actions.append(
                        PolicyAction(
                            action_type=ActionType.CANCEL_BY_LABEL,
                            target_cmd_id=c.cmd_id,
                            target_label=c.label,
                            reason=exit_latch_reason or "EXIT_LATCHED",
                        )
                    )

            sb = facts.short_book
            sb_fresh = _book_fresh_ok(sb, now_ms, config.max_book_fetch_age_ms)
            if (
                short_qty > ZERO
                and sb_fresh
                and sb is not None
                and sb.ask_price is not None
                and sb.ask_price > ZERO
                and sb.max_price is not None
                and sb.max_price > ZERO
            ):
                rx_quote_samples += 1

            can_submit_rx = (
                short_spec is not None
                and short_qty > ZERO
                and not entry_cmds_open_or_unknown
                and not close_trades_lagging
                and not any(c.is_open_or_unknown for c in tp_cmds)
                and pending_rx_rem == ZERO
                and not has_unknown_rx
                and venue_now_ms < (episode.expiry_ms - config.rx_submit_cutoff_ms)
            )
            if can_submit_rx and short_spec is not None:
                wait_ms = 0
                if rx_cash_wall_10009 and episode.last_rx_attempt_ms > 0:
                    wait_ms = config.rx_cash_wall_backoff_ms
                elif episode.rx_attempts > 0 and episode.last_rx_attempt_ms > 0:
                    sched = config.rx_retry_schedule_ms
                    idx = min(episode.rx_attempts - 1, len(sched) - 1)
                    wait_ms = sched[idx]
                if wait_ms == 0 or (now_ms - episode.last_rx_attempt_ms) >= wait_ms:
                    eff_rx_short_qty = (
                        min(short_qty, exp_short_from_fills)
                        if (close_short_filled > ZERO and not es_trades_lagging and not close_trades_lagging)
                        else short_qty
                    )
                    if exit_latch_reason == "M1_MECHANICAL":
                        eff_rx_short_qty = min(eff_rx_short_qty, max(ZERO, own_short_remaining))
                    buy_qty = quant_qty(eff_rx_short_qty - pending_rx_rem, short_spec.min_trade_amount)
                    if buy_qty >= short_spec.min_trade_amount:
                        if (
                            not sb_fresh
                            or sb is None
                            or sb.ask_price is None
                            or sb.ask_price <= ZERO
                            or sb.max_price is None
                            or sb.max_price <= ZERO
                        ):
                            alerts.append("QUOTE_UNAVAILABLE_AT_REVOKE")
                        else:
                            dt_ms = max(0, now_ms - (exit_started_at_ms if exit_started_at_ms is not None else now_ms))
                            is_stage2 = bool(
                                operator_exit_all
                                or (dt_ms >= config.rx_stage1_window_ms and rx_quote_samples >= config.rx_stage1_min_samples)
                            )
                            p_cap: Decimal | None = None
                            if is_stage2:
                                p_cap = sb.max_price
                                if sb.mark_price is None or sb.mark_price <= ZERO:
                                    alerts.append("MARK_MISSING_AT_REVOKE")
                                if (
                                    not operator_exit_all
                                    and prot_pos >= buy_qty
                                    and episode.short_strike_usd > ZERO
                                    and episode.long_strike_usd > ZERO
                                    and facts.spot_usd > ZERO
                                ):
                                    stress_loss_total = spread_stress_loss_btc(
                                        side=episode.side,
                                        short_strike_usd=episode.short_strike_usd,
                                        long_strike_usd=episode.long_strike_usd,
                                        spot_usd=facts.spot_usd,
                                        qty_btc=buy_qty,
                                        put_stress_spot_factor=config.put_stress_spot_factor,
                                    )
                                    lb_rx = facts.long_book
                                    long_rec_total = ZERO
                                    if (
                                        _book_fresh_ok(lb_rx, now_ms, config.max_book_fetch_age_ms)
                                        and long_spec is not None
                                        and lb_rx is not None
                                        and lb_rx.bid_price is not None
                                        and lb_rx.bid_price.is_finite()
                                        and lb_rx.bid_price > ZERO
                                        and lb_rx.bid_amount.is_finite()
                                        and lb_rx.bid_amount > ZERO
                                    ):
                                        lb_bid_sweep = sweep_bid_price(lb_rx, buy_qty)
                                        if lb_bid_sweep is not None and lb_bid_sweep.is_finite() and lb_bid_sweep > ZERO:
                                            lb_unit_bid = min(lb_rx.bid_price, lb_bid_sweep)
                                            long_rec_total = max(
                                                ZERO,
                                                conservative_split_sell_proceeds_btc(lb_unit_bid, buy_qty, long_spec),
                                            )
                                    outlay_ceil_btc = stress_loss_total + long_rec_total
                                    u_gross = outlay_ceil_btc / buy_qty
                                    u_fee = min(short_spec.taker_commission, short_spec.fee_cap_ratio * u_gross)
                                    p_dom = max(ZERO, u_gross - u_fee)
                                    p_dom_tick = round_tick_down(p_dom, short_spec)
                                    if (
                                        p_dom_tick > ZERO
                                        and conservative_split_buy_outlay_btc(p_dom_tick, buy_qty, short_spec)
                                        > outlay_ceil_btc
                                    ):
                                        p_dom = step_tick_down(p_dom_tick, short_spec)
                                    else:
                                        p_dom = p_dom_tick
                                    p_cap = min(sb.max_price, p_dom)
                            else:
                                # Exact boolean complement: Stage 1 requires valid mark_price > 0
                                if sb.mark_price is None or sb.mark_price <= ZERO:
                                    alerts.append("QUOTE_UNAVAILABLE_AT_REVOKE")
                                else:
                                    mark_guard = max(
                                        config.rx_stage1_mark_mult * sb.mark_price,
                                        sb.mark_price + config.rx_stage1_mark_add_btc,
                                    )
                                    p_cap = min(sb.max_price, mark_guard)

                            if p_cap is not None:
                                cap_tick = round_tick_down(p_cap, short_spec)
                                ask_sweep = sweep_ask_price(sb, buy_qty)
                                if ask_sweep is None:
                                    alerts.append("QUOTE_UNAVAILABLE_AT_REVOKE")
                                else:
                                    ask_ref = sb.ask_price if (sb.ask_price is not None and sb.ask_price > ZERO and sb.ask_amount > ZERO) else ask_sweep
                                    ask_tick = round_tick_down(ask_ref, short_spec)
                                    if ask_tick <= cap_tick and cap_tick >= short_spec.tick_size:
                                        limit_cand = round_tick_down(min(max(ask_sweep, ask_ref), p_cap), short_spec)
                                        if sb.min_price is not None and limit_cand < sb.min_price:
                                            alerts.append("EXIT_PRICE_BELOW_EXCHANGE_MIN_BAND")
                                        elif limit_cand >= short_spec.tick_size:
                                            actions.append(
                                                PolicyAction(
                                                    action_type=ActionType.SUBMIT,
                                                    purpose="RX",
                                                    instrument_name=episode.short_instrument,
                                                    direction="buy",
                                                    amount=buy_qty,
                                                    limit_price=limit_cand,
                                                    time_in_force="IOC",
                                                    reduce_only=True,
                                                    post_only=False,
                                                    reject_post_only=False,
                                                    reason=exit_latch_reason or "EXIT_LATCHED",
                                                )
                                            )
                                    else:
                                        notes.append(
                                            "RX_STAGE2_SPREAD_DOMINANCE_WAIT" if is_stage2 else "RX_STAGE1_GUARD_WAIT"
                                        )

        # Branch 2: Sole Resting 85% GTC TP (disabled by default; when off, cancel any legacy resting TP)
        elif entry_closed and short_qty > ZERO and short_spec is not None:
            if not config.tp_enabled:
                tp_substate = "TP_DISABLED"
                tp_target_capture_ratio = None
                for c in tp_cmds:
                    if c.is_open_or_unknown and _cancel_retry_ready(c):
                        actions.append(
                            PolicyAction(
                                action_type=ActionType.CANCEL_BY_LABEL,
                                target_cmd_id=c.cmd_id,
                                target_label=c.label,
                                reason="TP_DISABLED",
                            )
                        )
            else:
                tp_spent = fills["tp_gross"] + fills["tp_fee"]
                plan = compute_tp_plan(
                    matched_net_credit_btc=matched_net_credit,
                    short_qty_btc=short_qty,
                    short_spec=short_spec,
                    tp_spent_btc=tp_spent,
                    tp_budget_total_btc=tp_budget_total,
                    tp_cap_init_btc=tp_cap_init if tp_cap_init > ZERO else None,
                    profit_capture_ratio=config.tp_profit_capture_ratio,
                )
                tp_target_capture_ratio = plan.target_capture_ratio
                open_by_label = {o.label for o in facts.open_orders if o.label}
                active_tp = [c for c in tp_cmds if c.is_open_or_unknown]
                if active_tp:
                    for idx, c in enumerate(active_tp):
                        stale_cancel_retry = (
                            c.status == CommandStatus.CANCEL_UNKNOWN
                            and c.label in open_by_label
                            and (c.cancel_requested_at_ms is None or (now_ms - c.cancel_requested_at_ms) >= 2_000)
                        )
                        if idx > 0 or (c.status == CommandStatus.OPEN and c.reserved_remaining != short_qty) or stale_cancel_retry:
                            actions.append(
                                PolicyAction(
                                    action_type=ActionType.CANCEL_BY_LABEL,
                                    target_cmd_id=c.cmd_id,
                                    target_label=c.label,
                                    reason="TP_QTY_MISMATCH_RESYNC",
                                )
                            )
                elif not has_unknown_tp:
                    if plan.limit_price_btc < short_spec.tick_size:
                        tp_substate = plan.substate
                        if plan.alert:
                            alerts.append(plan.alert)
                    else:
                        p_cap = plan.limit_price_btc
                        sb = facts.short_book
                        if sb is not None and sb.min_price is not None and p_cap < sb.min_price:
                            tp_substate = "TP_DEFERRED_EXCHANGE_BAND"
                        elif venue_now_ms < (episode.expiry_ms - config.tp_submit_cutoff_ms):
                            if sb is not None and sb.max_price is not None and sb.max_price > ZERO:
                                p_cap = min(p_cap, round_tick_down(sb.max_price, short_spec))
                            p_cap = round_tick_down(p_cap, short_spec)
                            if p_cap >= short_spec.tick_size:
                                tp_substate = (
                                    "TP_CLAMPED_TO_MIN_TICK"
                                    if plan.substate == "TP_CLAMPED_TO_MIN_TICK"
                                    else "TP_ACTIVE"
                                )
                                consec_tp_rej = 0
                                last_tp_rej_ms = 0
                                for c in reversed(tp_cmds):
                                    if (
                                        c.status == CommandStatus.REJECTED
                                        and c.amount == short_qty
                                        and c.limit_price == p_cap
                                    ):
                                        consec_tp_rej += 1
                                        if last_tp_rej_ms == 0:
                                            last_tp_rej_ms = int(c.updated_at_ms or c.created_at_ms)
                                    else:
                                        break
                                tp_backoff_wait = False
                                if consec_tp_rej > 0 and config.tp_reject_backoff_schedule_ms:
                                    sched = config.tp_reject_backoff_schedule_ms
                                    wait_ms = sched[min(consec_tp_rej - 1, len(sched) - 1)]
                                    if last_tp_rej_ms > 0 and (now_ms - last_tp_rej_ms) < wait_ms:
                                        tp_backoff_wait = True
                                if tp_backoff_wait:
                                    notes.append("TP_REJECT_BACKOFF_WAIT")
                                else:
                                    actions.append(
                                        PolicyAction(
                                            action_type=ActionType.SUBMIT,
                                            purpose="TP",
                                            instrument_name=episode.short_instrument,
                                            direction="buy",
                                            amount=short_qty,
                                            limit_price=p_cap,
                                            time_in_force="GTC",
                                            reduce_only=True,
                                            post_only=False,
                                            reject_post_only=False,
                                            reason=tp_substate,
                                        )
                                    )

        # Branch 3: Unified Protection Residual Disposal (Spec 1.2.4 & 3.2: floor_px >= 0.0002, DTE > 15s)
        can_consider_lx = (
            long_spec is not None
            and (entry_closed or exit_latched)
            and not naked_breach
            and not ep_trades_lagging
            and not es_trades_lagging
            and not close_trades_lagging
            and not short_pos_lagging
            and not lx_trades_lagging
            and (not exit_latched or short_liability_cleared)
            and (short_qty > ZERO or short_liability_cleared)
            and not has_unknown_ep
            and not any(c.is_open_or_unknown for c in ep_cmds)
            and not has_unknown_lx
            and not any(c.is_open_or_unknown for c in lx_cmds)
            and venue_now_ms < (episode.expiry_ms - config.lx_submit_cutoff_ms)
        )
        if can_consider_lx and long_spec is not None:
            protected_floor = reserved_short if short_qty == ZERO else max(reserved_short, matched_qty)
            excess_prot = quant_qty(available_prot - protected_floor, long_spec.min_trade_amount)
            lx_cooldown_ok = (
                episode.last_lx_attempt_ms == 0
                or (now_ms - episode.last_lx_attempt_ms) >= config.lx_retry_interval_ms
            )
            if excess_prot >= long_spec.min_trade_amount and lx_cooldown_ok:
                lb = facts.long_book
                if _book_fresh_ok(lb, now_ms, config.max_book_fetch_age_ms) and lb is not None:
                    floor_px = max(
                        round_tick_up(config.min_residual_bid_btc, long_spec),
                        round_tick_up(lb.min_price or ZERO, long_spec),
                    )
                    band_ok = lb.max_price is None or floor_px <= lb.max_price
                    if band_ok and lb.bid_price is not None and lb.bid_price >= floor_px:
                        actions.append(
                            PolicyAction(
                                action_type=ActionType.SUBMIT,
                                purpose="LX",
                                instrument_name=episode.long_instrument,
                                direction="sell",
                                amount=excess_prot,
                                limit_price=floor_px,
                                time_in_force="IOC",
                                reduce_only=True,
                                post_only=False,
                                reject_post_only=False,
                                reason="UNIFIED_RESIDUAL_RECOVERY",
                            )
                        )
                    else:
                        notes.append("RESIDUAL_HOLD")
                else:
                    notes.append("RESIDUAL_HOLD")

        # Branch 4: Pure Limit IOC Legged Entry (gated solely by unified entry_perm + live book/margin checks)
        if entry_sync_lagging and not entry_closed:
            notes.append("WAIT_ENTRY_FILL_SYNC")
        if (
            not entry_closed
            and entry_perm.allowed
            and not any_unknown
            and not entry_cmds_open_or_unknown
            and not entry_sync_lagging
            and short_spec is not None
            and long_spec is not None
        ):
            sb = facts.short_book
            lb = facts.long_book
            sb_fresh = _book_fresh_ok(sb, now_ms, config.max_book_fetch_age_ms)
            lb_fresh = _book_fresh_ok(lb, now_ms, config.max_book_fetch_age_ms)
            paid_ep_outlay = fills["ep_gross"] + fills["ep_fee"]
            prior_unmatched_qty = max(ZERO, ep_filled - es_filled)
            paid_unmatched_outlay = (
                ceil_1e8(paid_ep_outlay * prior_unmatched_qty / ep_filled)
                if (ep_filled > ZERO and prior_unmatched_qty > ZERO)
                else ZERO
            )

            if uncovered_prot >= min_s and need_short >= min_s:
                # Priority 1: ES against confirmed protection coverage (same-tick ready after EP fill!)
                if venue_now_ms < (episode.expiry_ms - config.es_submit_cutoff_ms):
                    if not sb_fresh or sb is None:
                        notes.append("ES_WAIT_BOOK_FRESHNESS")
                        entry_wait_diag = {
                            "reason": "ES_WAIT_BOOK_FRESHNESS",
                            "binding_constraint": "book_freshness",
                            "observed_at_ms": now_ms,
                        }
                    elif sb.bid_price is None or sb.bid_price <= ZERO or sweep_bid_price(sb, min_s) is None:
                        notes.append("ES_WAIT_SHORT_BID")
                        entry_wait_diag = {
                            "reason": "ES_WAIT_SHORT_BID",
                            "binding_constraint": "two_sided_book",
                            "observed_at_ms": now_ms,
                        }
                    else:
                        avail_s_1t = available_bid_within_ticks(sb, short_spec, config.entry_max_slippage_ticks)
                        raw_es_qty = min(uncovered_prot, need_short, config.max_entry_slice_btc, avail_s_1t)
                        slice_qty = quant_qty(raw_es_qty, min_s)
                        if slice_qty < min_s:
                            notes.append("ES_WAIT_LIQUIDITY_WITHIN_SLIPPAGE")
                            entry_wait_diag = {
                                "reason": "ES_WAIT_LIQUIDITY_WITHIN_SLIPPAGE",
                                "binding_constraint": "short_liquidity_within_slippage",
                                "market_metric": "short_bid_depth_1tick_btc",
                                "market_value_btc": dec_str(avail_s_1t),
                                "allowed_metric": "min_trade_amount_btc",
                                "allowed_value_btc": dec_str(min_s),
                                "observed_at_ms": now_ms,
                            }
                        else:
                            margin_ok, margin_reason = _entry_capital_and_margin_ok(
                                episode=episode,
                                facts=facts,
                                target_qty_btc=reserved_short + slice_qty,
                                paid_ep_outlay_btc=paid_ep_outlay,
                                paid_unmatched_ep_outlay_btc=paid_unmatched_outlay,
                                unpaid_prot_cost_btc=ZERO,
                                effective_budget_btc=b_eff,
                                config=config,
                                apply_fixed_candidate_min_cash=apply_fixed_candidate_min_cash,
                            )
                            if not margin_ok:
                                alerts.append(f"ENTRY_GATE_WAIT:{margin_reason}")
                                notes.append(f"ES_WAIT_{margin_reason}")
                                entry_wait_diag = {
                                    "reason": f"ES_WAIT_{margin_reason}",
                                    "binding_constraint": str(margin_reason or "margin_gate").lower(),
                                    "market_metric": "available_funds_btc",
                                    "market_value_btc": dec_str(facts.available_funds_btc),
                                    "observed_at_ms": now_ms,
                                }
                            else:
                                p_es_floor = compute_es_floor_price(
                                    slice_qty=slice_qty,
                                    ep_qty=ep_filled,
                                    ep_gross=fills["ep_gross"],
                                    ep_fee=fills["ep_fee"],
                                    es_qty=es_filled,
                                    es_gross=fills["es_gross"],
                                    es_fee=fills["es_fee"],
                                    min_net_credit_per_btc=episode.min_net_credit_per_btc,
                                    short_spec=short_spec,
                                )
                                best_bid_s = next(
                                    (
                                        px
                                        for px, sz in sb.bids
                                        if px is not None
                                        and px.is_finite()
                                        and px > ZERO
                                        and sz is not None
                                        and sz.is_finite()
                                        and sz > ZERO
                                    ),
                                    sb.bid_price,
                                )
                                p_bid_band = bid_slippage_floor_price(
                                    best_bid_s, short_spec, config.entry_max_slippage_ticks
                                )
                                limit_es = max(
                                    p_es_floor, p_bid_band, round_tick_up(sb.min_price or ZERO, short_spec)
                                )
                                p_s_sweep = sweep_bid_price(sb, slice_qty)
                                bid_tick = (
                                    round_tick_down(p_s_sweep, short_spec)
                                    if (p_s_sweep is not None and p_s_sweep > ZERO)
                                    else ZERO
                                )
                                max_band_ok = sb.max_price is None or limit_es <= sb.max_price
                                if (
                                    p_s_sweep is not None
                                    and bid_tick >= limit_es
                                    and max_band_ok
                                    and (reserved_short + slice_qty) <= available_prot
                                ):
                                    actions.append(
                                        PolicyAction(
                                            action_type=ActionType.SUBMIT,
                                            purpose="ES",
                                            instrument_name=episode.short_instrument,
                                            direction="sell",
                                            amount=slice_qty,
                                            limit_price=limit_es,
                                            time_in_force="IOC",
                                            reduce_only=False,
                                            post_only=False,
                                            reject_post_only=False,
                                            reason="SELL_SHORT_AGAINST_CONFIRMED_PROTECTION",
                                        )
                                    )
                                else:
                                    notes.append("ES_WAIT_BID_ABOVE_FLOOR")
                                    entry_wait_diag = {
                                        "reason": "ES_WAIT_BID_ABOVE_FLOOR",
                                        "binding_constraint": "min_net_credit_floor",
                                        "market_metric": "short_bid_btc",
                                        "market_value_btc": dec_str(bid_tick),
                                        "allowed_metric": "es_min_sell_price_btc",
                                        "allowed_value_btc": dec_str(limit_es),
                                        "min_net_credit_per_btc": dec_str(episode.min_net_credit_per_btc),
                                        "observed_at_ms": now_ms,
                                    }
            elif need_prot >= min_l and venue_now_ms < (episode.expiry_ms - config.min_entry_dte_ms):
                # Priority 2: EP buy protection leg first (dual budget: C_min=0.0008 + U_ep_max=0.0100)
                skew_ok = (
                    sb is not None
                    and lb is not None
                    and abs(sb.fetched_at_ms - lb.fetched_at_ms) <= config.max_leg_fetch_skew_ms
                )
                if not (sb_fresh and lb_fresh and skew_ok) or sb is None or lb is None:
                    notes.append("EP_WAIT_BOOK_FRESHNESS")
                    entry_wait_diag = {
                        "reason": "EP_WAIT_BOOK_FRESHNESS",
                        "binding_constraint": "book_freshness",
                        "observed_at_ms": now_ms,
                    }
                else:
                    min_ask_sweep = sweep_ask_price(lb, min_l)
                    min_bid_sweep = sweep_bid_price(sb, min_s)
                    if min_ask_sweep is None or min_ask_sweep <= ZERO or min_bid_sweep is None or min_bid_sweep <= ZERO:
                        notes.append("EP_WAIT_TWO_SIDED_BOOK")
                        entry_wait_diag = {
                            "reason": "EP_WAIT_TWO_SIDED_BOOK",
                            "binding_constraint": "two_sided_book",
                            "observed_at_ms": now_ms,
                        }
                    else:
                        best_ask_l = next(
                            (
                                px
                                for px, sz in lb.asks
                                if px is not None
                                and px.is_finite()
                                and px > ZERO
                                and sz is not None
                                and sz.is_finite()
                                and sz > ZERO
                            ),
                            lb.ask_price
                            if (lb.ask_price is not None and lb.ask_price.is_finite() and lb.ask_price > ZERO)
                            else min_ask_sweep,
                        )
                        best_bid_s = next(
                            (
                                px
                                for px, sz in sb.bids
                                if px is not None
                                and px.is_finite()
                                and px > ZERO
                                and sz is not None
                                and sz.is_finite()
                                and sz > ZERO
                            ),
                            sb.bid_price
                            if (sb.bid_price is not None and sb.bid_price.is_finite() and sb.bid_price > ZERO)
                            else min_bid_sweep,
                        )
                        reentry_band_breached = ep_filled > ZERO and (
                            (
                                lb.mark_price is not None
                                and lb.mark_price.is_finite()
                                and lb.mark_price > ZERO
                                and best_ask_l > ask_slippage_cap_price(lb.mark_price, long_spec, config.reentry_mark_band_ticks)
                            )
                            or (
                                sb.mark_price is not None
                                and sb.mark_price.is_finite()
                                and sb.mark_price > ZERO
                                and best_bid_s < bid_slippage_floor_price(sb.mark_price, short_spec, config.reentry_mark_band_ticks)
                            )
                        )
                        if reentry_band_breached:
                            notes.append("EP_WAIT_LIQUIDITY_WITHIN_SLIPPAGE")
                            entry_wait_diag = {
                                "reason": "EP_WAIT_LIQUIDITY_WITHIN_SLIPPAGE",
                                "binding_constraint": "reentry_l1_replenishment_band",
                                "long_ask_btc": dec_str(best_ask_l),
                                "long_mark_btc": dec_str(lb.mark_price) if lb.mark_price is not None else None,
                                "short_bid_btc": dec_str(best_bid_s),
                                "short_mark_btc": dec_str(sb.mark_price) if sb.mark_price is not None else None,
                                "reentry_mark_band_ticks": int(config.reentry_mark_band_ticks),
                                "observed_at_ms": now_ms,
                            }
                        else:
                            avail_l_1t = available_ask_within_ticks(lb, long_spec, config.entry_max_slippage_ticks)
                            avail_s_1t = available_bid_within_ticks(sb, short_spec, config.entry_max_slippage_ticks)
                            raw_ep_qty = min(need_prot, config.max_entry_slice_btc, avail_l_1t, avail_s_1t)
                            slice_qty = quant_qty(raw_ep_qty, min_l)
                            if slice_qty < min_l:
                                notes.append("EP_WAIT_LIQUIDITY_WITHIN_SLIPPAGE")
                                entry_wait_diag = {
                                    "reason": "EP_WAIT_LIQUIDITY_WITHIN_SLIPPAGE",
                                    "binding_constraint": "liquidity_within_slippage",
                                    "market_metric": "paired_1tick_depth_btc",
                                    "market_value_btc": dec_str(min(avail_l_1t, avail_s_1t)),
                                    "allowed_metric": "min_trade_amount_btc",
                                    "allowed_value_btc": dec_str(min_l),
                                    "observed_at_ms": now_ms,
                                }
                            else:
                                p_ask_sweep = sweep_ask_price(lb, slice_qty)
                                p_s_bid_sweep = sweep_bid_price(sb, slice_qty)
                                if (
                                    p_ask_sweep is None
                                    or p_ask_sweep <= ZERO
                                    or p_s_bid_sweep is None
                                    or p_s_bid_sweep <= ZERO
                                ):
                                    notes.append("EP_WAIT_TWO_SIDED_BOOK")
                                    entry_wait_diag = {
                                        "reason": "EP_WAIT_TWO_SIDED_BOOK",
                                        "binding_constraint": "two_sided_book",
                                        "observed_at_ms": now_ms,
                                    }
                                else:
                                    rem_prot_qty = max(ZERO, target_qty - ep_filled)
                                    unpaid_prot_est = conservative_split_buy_outlay_btc(
                                        p_ask_sweep, rem_prot_qty, long_spec
                                    )
                                    margin_ok, margin_reason = _entry_capital_and_margin_ok(
                                        episode=episode,
                                        facts=facts,
                                        target_qty_btc=target_qty,
                                        paid_ep_outlay_btc=paid_ep_outlay,
                                        paid_unmatched_ep_outlay_btc=paid_unmatched_outlay,
                                        unpaid_prot_cost_btc=unpaid_prot_est,
                                        effective_budget_btc=b_eff,
                                        config=config,
                                        apply_fixed_candidate_min_cash=apply_fixed_candidate_min_cash,
                                    )
                                    if not margin_ok:
                                        alerts.append(f"ENTRY_GATE_WAIT:{margin_reason}")
                                        notes.append(f"EP_WAIT_{margin_reason}")
                                        entry_wait_diag = {
                                            "reason": f"EP_WAIT_{margin_reason}",
                                            "binding_constraint": str(margin_reason or "margin_gate").lower(),
                                            "market_metric": "available_funds_btc",
                                            "market_value_btc": dec_str(facts.available_funds_btc),
                                            "observed_at_ms": now_ms,
                                        }
                                    else:
                                        ep_zero_rec_unit = (
                                            (episode.max_zero_rec_ep_outlay_btc / target_qty).quantize(
                                                SAT, rounding=ROUND_DOWN
                                            )
                                            if (target_qty > ZERO and episode.max_zero_rec_ep_outlay_btc > ZERO)
                                            else config.max_zero_rec_ep_unit_btc
                                        )
                                        exp = explain_ep_max_price(
                                            slice_qty=slice_qty,
                                            short_bid_sweep=p_s_bid_sweep,
                                            ep_qty=ep_filled,
                                            ep_gross=fills["ep_gross"],
                                            ep_fee=fills["ep_fee"],
                                            es_qty=es_filled,
                                            es_gross=fills["es_gross"],
                                            es_fee=fills["es_fee"],
                                            min_net_credit_per_btc=episode.min_net_credit_per_btc,
                                            max_zero_rec_ep_unit_btc=ep_zero_rec_unit,
                                            effective_budget_btc=b_eff,
                                            long_spec=long_spec,
                                            short_spec=short_spec,
                                        )
                                        p_ep_cap = exp["max_buy_price_btc"]
                                        p_ask_band = ask_slippage_cap_price(
                                            best_ask_l, long_spec, config.entry_max_slippage_ticks
                                        )
                                        ask_tick = round_tick_down(p_ask_sweep, long_spec)
                                        if (
                                            p_ep_cap >= long_spec.tick_size
                                            and p_ask_sweep <= p_ep_cap
                                            and p_ask_sweep <= p_ask_band
                                        ):
                                            raw_lim = min(p_ask_sweep, p_ask_band, p_ep_cap)
                                            if lb.max_price is not None and lb.max_price > ZERO:
                                                raw_lim = min(raw_lim, lb.max_price)
                                            limit_ep = round_tick_down(raw_lim, long_spec)
                                            min_ep = max(long_spec.tick_size, lb.min_price or ZERO)
                                            if limit_ep >= min_ep:
                                                # Compute non-blocking abort-loss observation (Spec 1.1 & 4.3)
                                                ep_slice_outlay = conservative_split_buy_outlay_btc(
                                                    limit_ep, slice_qty, long_spec
                                                )
                                                unm_after = prior_unmatched_qty + slice_qty
                                                unm_cost_after = paid_unmatched_outlay + ep_slice_outlay
                                                liq_qty = min(unm_after, max(ZERO, lb.bid_amount))
                                                bid_liq_val = (
                                                    (lb.bid_price * liq_qty)
                                                    - option_trade_fee_btc(lb.bid_price, liq_qty, long_spec)
                                                    if (
                                                        lb.bid_price is not None
                                                        and lb.bid_price > ZERO
                                                        and liq_qty > ZERO
                                                    )
                                                    else ZERO
                                                )
                                                est_abort_obs = max(
                                                    ZERO, unm_cost_after - max(ZERO, bid_liq_val)
                                                ).quantize(SAT)
                                                if estimated_abort_loss_at_ep is None:
                                                    estimated_abort_loss_at_ep = est_abort_obs
                                                actions.append(
                                                    PolicyAction(
                                                        action_type=ActionType.SUBMIT,
                                                        purpose="EP",
                                                        instrument_name=episode.long_instrument,
                                                        direction="buy",
                                                        amount=slice_qty,
                                                        limit_price=limit_ep,
                                                        time_in_force="IOC",
                                                        reduce_only=False,
                                                        post_only=False,
                                                        reject_post_only=False,
                                                        reason="BUY_PROTECTION_LEG_FIRST",
                                                        estimated_abort_loss_btc=est_abort_obs,
                                                    )
                                                )
                                            else:
                                                notes.append("EP_WAIT_EXCHANGE_MIN_BAND")
                                                entry_wait_diag = {
                                                    "reason": "EP_WAIT_EXCHANGE_MIN_BAND",
                                                    "binding_constraint": "exchange_min_price_band",
                                                    "market_metric": "limit_ep_btc",
                                                    "market_value_btc": dec_str(limit_ep),
                                                    "allowed_metric": "exchange_min_price_btc",
                                                    "allowed_value_btc": dec_str(min_ep),
                                                    "observed_at_ms": now_ms,
                                                }
                                        else:
                                            notes.append("EP_WAIT_PRICE_WITHIN_CAP")
                                            entry_wait_diag = {
                                                "reason": "EP_WAIT_PRICE_WITHIN_CAP",
                                                "binding_constraint": exp["binding_constraint"],
                                                "market_metric": "long_ask_btc",
                                                "market_value_btc": dec_str(ask_tick),
                                                "allowed_metric": "ep_max_buy_price_btc",
                                                "allowed_value_btc": dec_str(p_ep_cap),
                                                "short_bid_btc": dec_str(p_s_bid_sweep),
                                                "slice_qty_btc": dec_str(slice_qty),
                                                "est_outlay_incl_fee_btc": dec_str(
                                                    conservative_split_buy_outlay_btc(ask_tick, slice_qty, long_spec)
                                                ),
                                                "b_zero_rec_btc": dec_str(exp["b_zero_rec_btc"]),
                                                "b_credit_btc": dec_str(exp["b_credit_btc"]),
                                                "max_zero_rec_ep_unit_btc": dec_str(ep_zero_rec_unit),
                                                "min_net_credit_per_btc": dec_str(episode.min_net_credit_per_btc),
                                                "observed_at_ms": now_ms,
                                            }

    # 7. Independent Milestones & 6 Lifecycle Phases (Spec 2.1; short_liability_cleared shared above)
    inventory_cleared = (
        short_liability_cleared
        and prot_pos == ZERO
        and not any_sync_lagging
        and stage2_fut_pos == ZERO
        and ext_opt_pos == ZERO
        and ext_fut_pos == ZERO
        and not any(c.purpose in {"EP", "LX"} and c.is_open_or_unknown for c in eff_cmds)
    )

    cashflow_settled = episode.cashflow_settled
    terminal_outcome = episode.terminal_outcome
    if (
        not cashflow_settled
        and inventory_cleared
        and not any_unknown
        and fills["missing_tx_count"] == 0
        and facts.tx_logs_complete
    ):
        rem_short_at_exp = max(ZERO, es_filled - close_short_filled)
        rem_long_at_exp = max(ZERO, ep_filled - lx_filled)
        if entry_closed and ep_filled == ZERO and es_filled == ZERO:
            cashflow_settled = True
            terminal_outcome = "ABORTED_ZERO_FILL"
        elif (ep_filled > ZERO or es_filled > ZERO) and rem_short_at_exp == ZERO and rem_long_at_exp == ZERO:
            cashflow_settled = True
            terminal_outcome = "EARLY_FLAT_SETTLED" if facts.server_time_ms < episode.expiry_ms else "EXPIRY_SETTLED"
        elif facts.server_time_ms >= episode.expiry_ms and fills["expiry_settlement_complete"]:
            cashflow_settled = True
            terminal_outcome = "EXPIRY_SETTLED"

    if cashflow_settled:
        phase = LifecyclePhase.CASHFLOW_SETTLED
    elif inventory_cleared and (entry_closed or exit_latched):
        phase = LifecyclePhase.INVENTORY_CLEARED
    elif short_liability_cleared and (entry_closed or exit_latched) and (es_filled > ZERO or ep_filled > ZERO):
        phase = LifecyclePhase.SHORT_LIABILITY_CLEARED
    elif exit_latched:
        phase = LifecyclePhase.EXIT_LATCHED
    elif entry_closed:
        phase = LifecyclePhase.TP_MANAGED
    else:
        phase = LifecyclePhase.ENTRY

    patch = EpisodePatch(
        phase=phase,
        entry_started_at_ms=entry_started_at_ms,
        last_ep_fill_at_ms=last_ep_fill_at_ms,
        entry_spot_usd=entry_spot_usd,
        estimated_abort_loss_at_ep_btc=estimated_abort_loss_at_ep,
        entry_halted=entry_halted,
        entry_halt_reason=entry_halt_reason,
        entry_closed=entry_closed,
        entry_closed_at_ms=entry_closed_at_ms,
        entry_closure_reason=entry_closure_reason,
        matched_qty_btc=matched_qty,
        matched_short_proceeds_btc=matched_short_proceeds,
        matched_prot_cost_ex_fee_btc=matched_prot_ex_fee,
        matched_entry_fees_btc=matched_entry_fees,
        matched_net_credit_btc=matched_net_credit,
        unmatched_prot_qty_btc=unmatched_prot_qty,
        unmatched_prot_cost_btc=unmatched_prot_cost,
        tp_budget_total_btc=tp_budget_total,
        tp_cap_init_btc=tp_cap_init,
        tp_target_capture_ratio=tp_target_capture_ratio,
        tp_substate=tp_substate,
        exit_latched=exit_latched,
        exit_latch_reason=exit_latch_reason,
        exit_started_at_ms=exit_started_at_ms,
        operator_exit_all=operator_exit_all,
        rx_quote_samples=rx_quote_samples,
        rx_cash_wall_10009=rx_cash_wall_10009,
        short_liability_cleared=short_liability_cleared,
        inventory_cleared=inventory_cleared,
        cashflow_settled=cashflow_settled,
        terminal_outcome=terminal_outcome,
        alerts=_dedup_alerts(alerts),
        m1_entry_at_ms=m1_entry_at_ms,
        m1_entry_index_usd=m1_entry_index_usd,
        m1_last_checked_at_ms=episode.m1_last_checked_at_ms,
        m1_triggered_at_ms=episode.m1_triggered_at_ms,
    )

    return StepResult(
        episode_patch=patch,
        actions=tuple(actions),
        command_resolutions=resolutions,
        alerts=patch.alerts,
        notes=tuple(notes),
        entry_wait_diag=entry_wait_diag,
    )

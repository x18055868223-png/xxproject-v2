"""Join the daily dossier to the workbench's existing shadow observations."""

from contextlib import ExitStack, contextmanager
import copy
from pathlib import Path
from typing import Any, Mapping, Sequence
import argparse
import inspect
import json
import os
import re
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler

try:
    from . import astra_decision_seal_v1 as seal
    from . import astra_evidence_qual_v1 as evidence_qual
    from . import astra_exec_contracts_v1 as exec_contracts
    from . import astra_locked_candidate_compare_v1 as locked_compare
    from . import astra_locked_candidate_store_v1 as store
    from . import astra_player_dossier_v1 as dossier
    from . import astra_player_review_v1 as review
    from . import astra_underwriting_v20 as underwriting
    from . import signal_llm_review
except ImportError:
    import astra_decision_seal_v1 as seal
    import astra_evidence_qual_v1 as evidence_qual
    import astra_exec_contracts_v1 as exec_contracts
    import astra_locked_candidate_compare_v1 as locked_compare
    import astra_locked_candidate_store_v1 as store
    import astra_player_dossier_v1 as dossier
    import astra_player_review_v1 as review
    import astra_underwriting_v20 as underwriting
    import signal_llm_review


AUDIT_PATH = '/api/workbench/player-audit'
SERVICE_PATH = '/api/workbench/shadow-tracking'
# Retry/handoff validity is anchored at AI decision time: at most 60 minutes, and never past
# option expiry or an explicitly declared decision/plan validity limit.
HANDOFF_MS = 60 * 60_000
LEGACY_HANDOFF_MS = (120_000, 15 * 60_000)
MAX_BYTES = 32_000_000
CONTRACT_FIELDS = dossier.condition.CONTRACT_FIELDS
DOSSIER_ID = r'Deribit_BTC_\d{8}T\d{6}Z'
HAND_ID = r'hand_[0-9a-f]{24}'
TRACKER_ID = r'lce_[0-9a-f]{24}'
REVIEW_ID = r'rev_[0-9a-f]{24}'
SHADOW_EXIT_SCHEMA = 'shadow_exit_snapshot@1'
VALUATION_TIERS = ('EXECUTABLE_TWO_LEG_QUOTE', 'INDICATIVE_MARK_ONLY', 'UNPRICED')
INDICATIVE_MARK_MAX_AGE_MS = 30_000
PRE_REVOKE_REF_MAX_AGE_MS = 10 * 60_000
RETIRED_V22_COMMANDS = frozenset({'auto-deal', 'prewarm', 'check-open', 'sync-open', 'sync', 'link', 'revalidate-entry'})
_LEGACY_V21_EXECUTION_ALLOWED = False


def _require_legacy_v21_allowed(entrypoint):
    if not _LEGACY_V21_EXECUTION_ALLOWED:
        raise Blocked(f'v22_legacy_path_retired:{entrypoint}')


class Blocked(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


_WRITER_STATE = threading.local()


@contextmanager
def _short_writer(d, timeout_s=60.0):
    """Acquire dossier writer lock only around brief disk mutations (never across LLM HTTP I/O)."""
    active = getattr(_WRITER_STATE, 'roots', None)
    if active is None:
        active = set()
        _WRITER_STATE.roots = active
    root_key = str(Path(d.root).resolve())
    if root_key in active:
        yield
        return
    active.add(root_key)
    try:
        with dossier.writer(d.root, timeout_s=timeout_s):
            yield
    finally:
        active.discard(root_key)


def bounded(path, limit=MAX_BYTES):
    # Dossier/storage paths are owned by the service user. Do not follow links
    # from archive attachments or accept client-specified filesystem paths.
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise Blocked('evidence_path_invalid')
    with path.open('rb') as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise Blocked('evidence_too_large')
    return data


def load(path):
    return json.loads(bounded(path))


def optional(path):
    try:
        return load(path)
    except FileNotFoundError:
        return None


def hand_path(root, dossier_id, hand_id):
    if not re.fullmatch(DOSSIER_ID, str(dossier_id)) or not re.fullmatch(HAND_ID, str(hand_id)):
        raise Blocked('invalid_hand_identity')
    return Path(root) / 'dossiers' / dossier_id / 'hands' / hand_id


def _selected_bundle(hand):
    """Verify original bytes, first valid choice and case association without writing."""
    saved = optional(hand / 'decision.json')
    if saved is None:
        return None, None, None, None
    attempt_id = dossier.key(saved['attempt_id'])
    original = hand / 'responses' / attempt_id
    attempts = [load(p) for p in original.parent.glob('*/attempt.json') if not p.parent.name.startswith('.')]
    first = min((x for x in attempts if x['status'] == 'VALID'), key=lambda x: x['ordinal'], default=None)
    raw = bounded(original / 'response.raw')
    if (not first or first['hand_id'] != hand.name or not seal.sha_matches(raw, first['raw_sha256'])
            or saved != dossier.decision_projection(first)):
        raise Blocked('reply_identity_mismatch')
    try:
        frozen_plan = dossier.verify_frozen_verdict(hand, first, raw)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise Blocked('frozen_verdict_integrity_mismatch') from exc
    return saved, first, raw, frozen_plan


def selected(hand):
    return _selected_bundle(hand)[:3]


def evidence(hand):
    bundle = hand / 'evidence'
    identity = load(bundle / 'identity.json')
    raw, source_bytes = bounded(bundle / 'input.md'), bounded(bundle / 'source.json')
    if (identity.get('research') not in (None, dossier.RESEARCH) or not seal.sha_matches(raw, identity['input_sha256'])
            or not seal.sha_matches(source_bytes, identity['source_sha256'])):
        raise Blocked('hand_identity_mismatch')
    return identity, raw, json.loads(source_bytes)


def contract_fields(contract):
    return {key: contract.get(key) for key in CONTRACT_FIELDS}


def _lock_deadline_ms(expected, decision, decided, expiry):
    cap = min(expiry, decided + HANDOFF_MS)
    judgment = decision.get('judgment') if isinstance(decision.get('judgment'), dict) else {}
    for src, key in (
        (decision, 'valid_until_ms'),
        (decision, 'decision_valid_until_ms'),
        (judgment, 'valid_until_ms'),
        (expected, 'decision_valid_until_ms'),
        (expected, 'lock_deadline_ms'),
    ):
        val = src.get(key) if isinstance(src, dict) else None
        if type(val) is int and val > 0:
            cap = min(cap, val)
    plan = expected.get('plan') if isinstance(expected.get('plan'), dict) else {}
    for key in ('decision_valid_ms', 'lock_valid_ms'):
        val = plan.get(key)
        if type(val) is int and val > 0:
            cap = min(cap, decided + val)
    return cap


def accepted(hand):
    expected = load(hand / 'expected.json')
    decision, attempt, raw, sealed_plan = _selected_bundle(hand)
    if not decision or decision['judgment']['action'] != 'Accept':
        raise Blocked('no_valid_accept')
    if expected['sample'] not in {'SCHEDULED', 'STARTUP_AD_HOC', 'AD_HOC'}:
        raise Blocked('non_forward_hand')
    meta, _, source = evidence(hand)
    model = attempt['model']
    frozen, decided, recorded = (meta['hand_frozen_at_ms'], attempt['decided_at_ms'], attempt['recorded_at_ms'])
    raw_req = attempt.get('requested_at_ms')
    requested = raw_req if isinstance(raw_req, int) and not isinstance(raw_req, bool) else decided
    deadline = dossier.Dossiers.reply_deadline(expected, meta)
    if (not dossier.model_identity(model)
            or any(type(t) is not int for t in (frozen, requested, decided, recorded, deadline))
            or not frozen <= requested <= decided <= recorded
            or dossier.reply_arrival_ms(attempt, recorded) >= deadline
            or not isinstance(attempt['channel'], str) or not attempt['channel'].strip()
            or meta['input_sha256'] != attempt['input_sha256']):
        raise Blocked('missing_or_invalid_reply_provenance')
    expiry = expected['expiry_ms']
    side = decision['judgment']['side']
    case, card = next((case, card) for case, card in zip(source['cases'], source['cards']) if card['side'] == side)
    contract = dossier.player.bind(case, card, side)
    if (expected['hand_id'] != hand.name or expected['dossier_id'] != hand.parent.parent.name
            or contract['expiry_ms'] != expiry):
        raise Blocked('hand_contract_mismatch')
    quote = dossier.player.values(case, 'L2.quote')
    exact = contract_fields(contract)
    decision_sha = dossier.sha(dossier.encode(decision))
    plan = (expected.get('plan') or {}).get('plan_id')
    request_key = dossier.identity('shadow', plan, expected['scheduled_at_ms'], hand.name,
                                   decision_sha, exact)
    origin = dict(dossier_id=expected['dossier_id'], hand_id=hand.name,
                  dossier_episode_id=dossier.identity('episode', hand.name, decision['attempt_id'], contract),
                  decision_id=decision['attempt_id'], decision_sha256=decision_sha,
                  raw_sha256=decision['raw_sha256'], input_sha256=meta['input_sha256'],
                  configuration_id=decision['configuration_id'], model=model, research=dossier.RESEARCH,
                  plan_id=plan, scheduled_at_ms=expected['scheduled_at_ms'],
                  hand_frozen_at_ms=frozen, counter_excerpt=decision['judgment'][side + '_counter'][:140],
                  decided_at_ms=decided, decision_recorded_at_ms=recorded,
                  decision_asof_ms=card['read_at_ms'], decision_index_usd=card['index_usd'],
                  decision_quote=quote_reference(quote), request_key=request_key)
    contracts_map = {}
    for c_case, c_card in zip(source['cases'], source['cards']):
        c_side = c_card.get('side')
        if c_side in {'put', 'call'}:
            contracts_map[c_side] = dossier.player.bind(c_case, c_card, c_side)
    plan_cfg = expected.get('plan') or {}
    verdict_interface = plan_cfg.get('verdict_interface')
    if verdict_interface != attempt.get('verdict_interface'):
        raise Blocked('verdict_interface_mismatch')
    plan_pv = plan_cfg.get('prompt_version')
    if attempt['parser'] == dossier.VERDICT_SEAL:
        # The selected bundle already verified the original exact request and immutable evidence.
        pv = attempt.get('prompt_version')
    elif verdict_interface is not None:
        try:
            req_saved = dossier.saved_financial_request(hand, attempt, contracts_map, verdict_interface)
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise Blocked('request_identity_mismatch') from exc
        if meta.get('input_profile') != req_saved['input_profile']:
            raise Blocked('request_input_profile_mismatch')
        pv = req_saved['prompt_version']
    else:
        req_saved = optional(hand / 'responses' / dossier.key(attempt['attempt_id']) / 'request.json')
        req_pv = req_saved.get('prompt_version') if isinstance(req_saved, dict) else None
        att_pv = attempt.get('prompt_version')
        if req_pv is not None and att_pv is not None and not review.same_initial_prompt(req_pv, att_pv):
            raise Blocked('prompt_version_mismatch')
        pv = req_pv or att_pv
        p0_profile = getattr(dossier.player, 'INPUT_PROFILE_P0_STRICT', 'p0_strict@1')
        if plan_pv is not None and not review.same_initial_prompt(pv, plan_pv):
            raise Blocked('prompt_version_mismatch')
        if meta.get('input_profile') == p0_profile and (not pv or review.same_initial_prompt(pv, review.INITIAL_SYSTEM_PROMPT_VERSION)):
            raise Blocked('prompt_version_mismatch')
    lock_deadline = _lock_deadline_ms(expected, decision, decided, expiry)
    att_dir = hand / 'responses' / dossier.key(attempt['attempt_id'])
    if attempt['parser'] != dossier.VERDICT_SEAL and attempt.get('contract_validation_status') == 'PASSED':
        sealed_plan = optional(att_dir / 'condition_plan.json')
    out = dict(origin=origin, contract=contract, contracts=contracts_map, source=source, decision=decision,
               raw=raw.decode('utf-8'), deadline_ms=lock_deadline, reply_deadline_ms=deadline)
    if isinstance(sealed_plan, dict):
        out['sealed_contract_plan'] = sealed_plan
    out['verdict_parser'] = attempt['parser']
    if verdict_interface is not None:
        out['verdict_interface'] = verdict_interface
    if pv is not None:
        out['prompt_version'] = pv
    if plan_pv is not None:
        out['plan_prompt_version'] = plan_pv
    if meta.get('input_profile') is not None:
        out['input_profile'] = meta['input_profile']
    return out


def quote_reference(quote):
    if not isinstance(quote, dict):
        return {}
    return {k: quote[k] for k in ('kind', 'credit_btc', 'valuation_ts_ms', 'exchange_times_ms',
                                  'received_ts_ms', 'leg_received_ts_ms', 'source_book_hash') if k in quote}


def confirm_quote(snapshot, now):
    market = snapshot['market']
    quote = market.get('quote') or {}
    asof = market.get('valuation_ts_ms')
    exchanges = quote.get('exchange_times_ms') or {}
    arrivals = quote.get('leg_received_ts_ms') or {}
    if (quote.get('kind') != 'sequential_leg_book_estimate' or not quote.get('source_book_hash')
            or quote.get('gap_reasons') or quote.get('quote_gap_reasons')
            or quote.get('executable_or_filled') is not False or type(asof) is not int
            or quote.get('valuation_ts_ms') != asof or not 0 <= now - asof <= underwriting.MAX_BOOK_AGE_MS
            or type(quote.get('received_ts_ms')) is not int or not 0 < quote['received_ts_ms'] <= asof
            or set(exchanges) != {'short', 'long'} or set(arrivals) != {'short', 'long'}
            or any(type(exchanges[k]) is not int or type(arrivals[k]) is not int
                   or not 0 < exchanges[k] <= arrivals[k] <= quote['received_ts_ms']
                   or now - exchanges[k] > underwriting.MAX_BOOK_AGE_MS for k in ('short', 'long'))
            or abs(exchanges['short'] - exchanges['long']) > underwriting.MAX_BOOK_SKEW_MS):
        raise Blocked('tracking_quote_stale_or_unsynced')
    return quote_reference(quote)


def _is_candidate_proof(proof):
    if proof.get('verdict_interface') is not None:
        return review.uses_financial_verdict(verdict_interface=proof['verdict_interface'])
    p0_profile = getattr(dossier.player, 'INPUT_PROFILE_P0_STRICT', 'p0_strict@1')
    pv = proof.get('prompt_version')
    ip = proof.get('input_profile')
    plan_pv = proof.get('plan_prompt_version')
    if ip == p0_profile and not pv:
        raise Blocked('missing_prompt_version')
    if pv is not None and pv not in review.INITIAL_SYSTEM_PROMPTS:
        raise Blocked('unknown_prompt_version')
    if plan_pv is not None and not review.same_initial_prompt(pv, plan_pv):
        raise Blocked('prompt_version_mismatch')
    if ip == p0_profile and review.same_initial_prompt(pv, review.INITIAL_SYSTEM_PROMPT_VERSION):
        raise Blocked('prompt_version_mismatch')
    return (review.uses_candidate_contract(pv)) or (
        ip == p0_profile and not review.same_initial_prompt(pv, review.INITIAL_SYSTEM_PROMPT_VERSION)
    )


def condition_plan(proof, plan):
    if proof.get('verdict_parser') in (dossier.VERDICT_SEAL, 'financial-verdict@1') or proof.get('verdict_interface'):
        bound = proof.get('sealed_contract_plan')
        selected = proof['decision']['judgment']
        if (not isinstance(bound, dict)
                or bound.get('invalidation') not in dossier.condition.RULES
                or bound.get('check_interval_ms') != 300_000
                or bound.get('require_outside_at_t0') is not True
                or not all(bound.get(k) for k in ('accepted_conditions', 'historical_facts', 'confirmation_excerpt'))
                or (selected['depends_on_ard'] and not all(bound.get(k) for k in
                    ('ard_responsibility_meaning', 'ard_review_on')))):
            raise Blocked('condition_plan_differs_from_authoritative_reply')
        if plan != bound:
            raise Blocked('condition_plan_missing_or_unverifiable')
        return bound
    required = ('historical_facts', 'accepted_conditions', 'confirmation_excerpt')
    sealed = proof.get('sealed_contract_plan')
    if (not isinstance(plan, dict) or any(not plan.get(k) for k in required)
            or type(plan.get('check_interval_ms')) is not int
            or not 0 < plan['check_interval_ms'] <= dossier.DAY
            or plan['check_interval_ms'] % dossier.MINUTE
            or plan.get('invalidation') not in dossier.condition.RULES):
        raise Blocked('condition_plan_missing_or_unverifiable')
    depends = proof['decision']['judgment']['depends_on_ard']
    keys = ('ard_responsibility_meaning', 'ard_review_on')
    if depends and any(not plan.get(k) for k in keys):
        raise Blocked('ard_condition_excerpt_missing')
    is_candidate = _is_candidate_proof(proof)
    strict_mode = bool(is_candidate or proof.get('strict_contract'))
    is_p5_strict = review.uses_p5_contract(proof.get('prompt_version'))
    if strict_mode:
        if 'require_outside_at_t0' in plan:
            if plan.get('require_outside_at_t0') is not True:
                raise Blocked('condition_contract_validation_failed')
        elif is_p5_strict or proof.get('strict_contract'):
            raise Blocked('condition_contract_validation_failed')
        if plan['check_interval_ms'] != 300_000:
            raise Blocked('condition_contract_validation_failed')
        outside = True
    else:
        outside = plan.get('require_outside_at_t0', False)
        if not isinstance(outside, bool):
            raise Blocked('condition_plan_missing_or_unverifiable')
    out_plan = {**{k: plan[k] for k in (*required, 'check_interval_ms', 'invalidation', *(keys if depends else ()))},
                'require_outside_at_t0': outside}
    if isinstance(sealed, dict):
        if any(sealed.get(k) != out_plan[k] for k in out_plan if k != 'require_outside_at_t0') or (
            sealed.get('require_outside_at_t0', outside) is not outside
            or (is_p5_strict and sealed.get('require_outside_at_t0') is not True)
        ):
            raise Blocked('condition_plan_missing_or_unverifiable')
        return out_plan
    # Some early records have no persisted conditions. Keep their original proof path.
    if any(not dossier.excerpt_in_text(plan.get(k), proof['raw']) for k in required):
        raise Blocked('condition_plan_missing_or_unverifiable')
    if depends and any(not dossier.excerpt_in_text(plan.get(k), proof['raw']) for k in keys):
        raise Blocked('ard_condition_excerpt_missing')
    if strict_mode:
        check_res = review.validate_initial_reply_contract(
            {'raw_text': proof['raw'], 'decision': proof['decision']['judgment'], 'condition_plan': out_plan},
            proof.get('contracts') or proof['contract'],
            strict_clock_5m=True, check_excerpt_completeness=True, require_outside_at_t0=True,
        )
        if check_res.get('status') != 'PASSED':
            raise Blocked('condition_contract_validation_failed')
    return out_plan


def condition_at_t0(proof, plan, snapshot, locked_at):
    plan = condition_plan(proof, plan)
    is_candidate = _is_candidate_proof(proof)
    strict_mode = bool(is_candidate or proof.get('strict_contract'))
    expiry = proof['contract']['expiry_ms']
    first = (locked_at // dossier.MINUTE + 1) * dossier.MINUTE
    invalidation = plan['invalidation']
    index = snapshot['market']['reference_price_usd']
    if strict_mode:
        if not dossier._is_strictly_outside(index, proof['contract']):
            raise Blocked('t0_outside_condition_no_longer_holds')
    elif plan['require_outside_at_t0'] and not dossier._is_strictly_outside(index, proof['contract']):
        raise Blocked('t0_outside_condition_no_longer_holds')
    frozen = dict(contract=contract_fields(proof['contract']), entry_at_ms=locked_at,
                  entry_index_usd=index,
                  historical_facts=plan['historical_facts'], accepted_conditions=plan['accepted_conditions'],
                  invalidation=invalidation, invalidation_meaning=dossier.condition.RULES[invalidation],
                  check_clock=dict(first_at_ms=first, interval_ms=plan['check_interval_ms']),
                  sampling=dossier.condition.SAMPLING, confirmation_excerpt=plan['confirmation_excerpt'])
    if strict_mode:
        frozen['require_outside_at_t0'] = True
        frozen['mechanical_contract_version'] = getattr(dossier.condition, 'MECHANICAL_CONTRACT_VERSION', 'p2_strict@1')
        if proof.get('prompt_version'):
            frozen['prompt_version'] = proof['prompt_version']
    if proof['decision']['judgment']['depends_on_ard']:
        s = proof['source']
        cutoff_ms = min(c['read_at_ms'] for c in s['cards'])
        p0_profile = getattr(dossier.player, 'INPUT_PROFILE_P0_STRICT', 'p0_strict@1')
        if proof.get('input_profile') == p0_profile:
            facts = dossier.player.ard_facts_for_evidence(
                s['history'],
                s['index_path'],
                expiry_ms=expiry,
                cutoff_ms=cutoff_ms,
                band_snapshot=s.get('band_snapshot'),
                input_profile=p0_profile,
            )
        else:
            ard_index_path = s['index_path']
            if isinstance(ard_index_path, dict) and dossier.player._chart_semantics(ard_index_path) in dossier.player._CHART_DELAY_SEMANTICS:
                ard_pts = dossier.player.chart_points_audit(ard_index_path, expiry, cutoff_ms)['eligible']
                ard_index_path = dict(ard_index_path, points=[[t, p] for t, p in ard_pts])
            facts = dossier.player.ard.analyze(s['history'], ard_index_path, expiry_ms=expiry,
                cutoff_ms=cutoff_ms, band_snapshot=s.get('band_snapshot'))
        frozen['ard_basis'] = dict(facts=facts, responsibility_meaning=plan['ard_responsibility_meaning'],
                                   review_on=plan['ard_review_on'])
    try:
        dossier.condition.validate(frozen)
    except (ValueError, TypeError, KeyError) as exc:
        raise Blocked('condition_uncheckable_at_t0') from exc
    return frozen


def request_proof(hand, *, _proof=None):
    proof = copy.deepcopy(_proof) if _proof is not None else accepted(hand)
    request = load(hand / 'tracking' / 'request.json')
    proof['origin']['condition_sha256'] = dossier.sha(dossier.encode(condition_plan(proof, request['condition'])))
    # Previously frozen hands used 2-minute or 15-minute (or reply_deadline-capped) handoffs.
    # Replay the recorded limit only when it exactly matches a known prior policy; never extend an old request.
    reply_deadline = proof.get('reply_deadline_ms') or proof['deadline_ms']
    legacy_deadlines = {
        min(cap, proof['origin']['decided_at_ms'] + span)
        for span in LEGACY_HANDOFF_MS
        for cap in (reply_deadline, proof['contract']['expiry_ms'], proof['deadline_ms'])
    }
    if request['deadline_ms'] in legacy_deadlines:
        proof['deadline_ms'] = request['deadline_ms']
    if (request['origin'] != proof['origin']
            or request['deadline_ms'] != proof['deadline_ms']
            or not proof['origin']['decision_recorded_at_ms'] <= request['requested_at_ms'] < proof['deadline_ms']):
        raise Blocked('lock_request_identity_mismatch')
    return proof, request


def tracker_t0(origin, episode, point):
    checked = store.validate_point(point)
    snap = checked['snapshot']
    if (episode.get('ai_shadow') != origin or episode['t0_baseline_point_id'] != checked['point_id']
            or episode['baseline_snapshot_id'] != checked['snapshot_id']
            or episode['candidate_id'] != checked['candidate_id']
            or contract_fields(episode['contract']) != contract_fields(checked['contract'])):
        raise Blocked('tracker_t0_identity_mismatch')
    return dict(tracker_episode_id=episode['episode_id'], candidate_id=checked['candidate_id'],
                snapshot_id=checked['snapshot_id'], point_id=checked['point_id'],
                tracking_asof_ms=checked['decision_asof_ms'], tracking_point_recorded_at_ms=checked['recorded_at_ms'],
                locked_at_ms=episode['created_at_ms'], index_usd=snap['market']['reference_price_usd'],
                quote=quote_reference(snap['market'].get('quote')), economy=snap.get('economics'),
                offset_from_decision_ms=episode['created_at_ms'] - origin['decided_at_ms'],
                index_change_usd=round(snap['market']['reference_price_usd'] - origin['decision_index_usd'], 8))


def _has_official_outcome(dossier_dir: Path) -> bool:
    outcomes_dir = dossier_dir / 'outcomes'
    if not outcomes_dir.is_dir():
        return False
    for path in outcomes_dir.glob('outcome_*/outcome.json'):
        doc, _ = _optional_tolerant(path)
        if isinstance(doc, dict) and doc.get('classification') == 'OFFICIAL':
            return True
    return False


def _valid_live_settlement(hand: Path) -> dict | None:
    doc, _ = _optional_tolerant(hand / 'tracking' / 'live_settlement.json')
    if (isinstance(doc, dict)
            and doc.get('schema') == 'live_execution_archive@1'
            and doc.get('hand_id') == hand.name
            and doc.get('dossier_id') == hand.parent.parent.name
            and isinstance(doc.get('exec_episode_id'), str)
            and bool(doc.get('exec_episode_id').strip())):
        return doc
    return None


def _has_real_live_fill(item: Mapping[str, Any]) -> bool:
    """Single authority deciding whether a LIVE execution item incurred real exchange fills."""
    if not isinstance(item, Mapping):
        return False
    if item.get('has_real_fill') is True:
        return True
    ledger = item.get('ledger') if isinstance(item.get('ledger'), Mapping) else {}
    entry = ledger.get('entry') if isinstance(ledger.get('entry'), Mapping) else {}
    for src in (item, entry):
        for key_name in ('ep_filled_btc', 'es_filled_btc', 'matched_qty_btc'):
            raw = src.get(key_name)
            if isinstance(raw, bool) or raw is None:
                continue
            try:
                if Decimal(str(raw).strip()) > Decimal('0'):
                    return True
            except Exception:
                continue
    trades = ledger.get('trades') if isinstance(ledger.get('trades'), list) else item.get('trades')
    return isinstance(trades, list) and len(trades) > 0


_LIVE_ECO_SCALAR_KEYS = (
    'actual_exit_reason',
    'terminal_outcome',
    'final_phase',
    'realized_pnl_btc',
    'actual_fees_btc',
    'settlement_pnl_btc',
    'cashflow_btc',
    'ep_filled_btc',
    'es_filled_btc',
    'matched_qty_btc',
    'matched_net_credit_btc',
)
_LIVE_ECO_NUMERIC_KEYS = frozenset({
    'realized_pnl_btc',
    'actual_fees_btc',
    'settlement_pnl_btc',
    'cashflow_btc',
    'ep_filled_btc',
    'es_filled_btc',
    'matched_qty_btc',
    'matched_net_credit_btc',
})


def _norm_eco_val(key_name: str, value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if key_name in _LIVE_ECO_NUMERIC_KEYS:
        try:
            dval = Decimal(str(value).strip())
            if dval.is_finite():
                return exec_contracts.dec_str(dval)
        except Exception:
            pass
    return value


def _live_revision_diffs(current_doc: Mapping[str, Any], candidate_doc: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    diffs: dict[str, dict[str, Any]] = {}
    for k in _LIVE_ECO_SCALAR_KEYS:
        if k not in current_doc:
            continue
        cur_v = _norm_eco_val(k, current_doc.get(k))
        cand_v = _norm_eco_val(k, candidate_doc.get(k))
        if cur_v != cand_v:
            diffs[k] = {'before': current_doc.get(k), 'after': candidate_doc.get(k)}
    for k in ('trades', 'two_stage_settlement'):
        if k not in current_doc:
            continue
        cur_v = current_doc.get(k)
        cand_v = candidate_doc.get(k)
        if cur_v != cand_v:
            diffs[k] = {'before': cur_v, 'after': cand_v}
    return diffs


def _effective_live_settlement(hand: Path) -> dict | None:
    live_path = hand / 'tracking' / 'live_settlement.json'
    if not live_path.is_file():
        return None
    try:
        raw = live_path.read_bytes()
        base_sha = dossier.sha(raw)
        base_rec = json.loads(raw.decode('utf-8'))
    except (OSError, ValueError, TypeError, Blocked):
        return None
    if not (isinstance(base_rec, dict)
            and base_rec.get('schema') == 'live_execution_archive@1'
            and base_rec.get('hand_id') == hand.name
            and base_rec.get('dossier_id') == hand.parent.parent.name
            and isinstance(base_rec.get('exec_episode_id'), str)
            and bool(base_rec.get('exec_episode_id').strip())):
        return None
    revs = dossier.valid_live_settlement_revisions(hand, base_rec, base_sha)
    if not revs:
        return {**base_rec, 'revision_count': 0, 'original_live_settlement_sha256': base_sha}
    latest = revs[-1]
    merged = dict(base_rec)
    for k in (
        'actual_exit_reason', 'terminal_outcome', 'final_phase',
        'realized_pnl_btc', 'actual_fees_btc', 'settlement_pnl_btc', 'cashflow_btc',
        'ep_filled_btc', 'es_filled_btc', 'matched_qty_btc', 'matched_net_credit_btc',
        'trades', 'two_stage_settlement', 'settled_at_ms',
    ):
        if k in latest:
            merged[k] = latest[k]
    merged['original_live_settlement_sha256'] = base_sha
    merged['revision_count'] = len(revs)
    merged['revision_id'] = latest.get('revision_id')
    merged['revision_seq'] = latest.get('revision_seq')
    merged['revised_at_ms'] = latest.get('revised_at_ms')
    merged['latest_revision_path'] = latest.get('_relpath')
    return merged


def _needs_live_trajectory_archive(hand: Path, link_rec: Any) -> bool:
    if link_rec is None:
        return False
    traj_path = hand / 'tracking' / 'trajectory_archive.json'
    if not traj_path.is_file():
        return True
    traj_doc, err = _optional_tolerant(traj_path)
    if err is not None or not isinstance(traj_doc, dict):
        return True
    if traj_doc.get('archive_basis') != 'LIVE_EXECUTION_SETTLED' or traj_doc.get('full_series') is not True:
        return True
    export_id = traj_doc.get('export_id')
    if not isinstance(export_id, str) or not export_id:
        return True
    try:
        man_path = hand / 'tracking' / 'exports' / dossier.key(export_id) / 'manifest.json'
    except ValueError:
        return True
    return not man_path.is_file()


def _read_hand_admission_rejects_projection(exec_status_path=None, rejects_path=None) -> dict[str, dict[str, Any]]:
    """Read authoritative per-hand reject projection (0o644), falling back to public_status only when absent/corrupt."""
    rej_file = Path(rejects_path) if rejects_path else None
    if rej_file is None:
        cand_env = os.environ.get('ASTRA_EXEC_REJECTS_PATH')
        if cand_env:
            rej_file = Path(cand_env)
    status_ref = exec_status_path or os.environ.get('ASTRA_EXEC_STATUS_PATH')
    if rej_file is None and status_ref:
        rej_file = Path(status_ref).parent / 'hand_admission_rejects.json'
    if rej_file is None:
        default_rej = Path('/var/lib/xxproject/execution/hand_admission_rejects.json')
        if default_rej.is_file():
            rej_file = default_rej
    if rej_file is not None and rej_file.is_file():
        try:
            doc = json.loads(rej_file.read_text(encoding='utf-8'))
            if isinstance(doc, dict) and isinstance(doc.get('rejects'), dict):
                return {str(k): dict(v) for k, v in doc['rejects'].items() if isinstance(k, str) and isinstance(v, dict)}
        except (OSError, ValueError, TypeError):
            pass
    status_candidate = Path(status_ref) if status_ref else Path('/var/lib/xxproject/execution/public_status.json')
    if status_candidate.is_file():
        try:
            st_doc = json.loads(status_candidate.read_text(encoding='utf-8'))
            if isinstance(st_doc, dict) and isinstance(st_doc.get('hand_admission_rejects'), dict):
                return {
                    str(k): dict(v)
                    for k, v in st_doc['hand_admission_rejects'].items()
                    if isinstance(k, str) and isinstance(v, dict)
                }
        except (OSError, ValueError, TypeError):
            pass
    return {}


def _valid_admission_reject_archive(hand: Path) -> dict | None:
    doc, _ = _optional_tolerant(hand / 'tracking' / 'admission_reject.json')
    if (isinstance(doc, dict)
            and doc.get('schema') == 'hand_admission_reject_archive@1'
            and doc.get('hand_id') == hand.name
            and doc.get('dossier_id') == hand.parent.parent.name
            and isinstance(doc.get('reason'), str)
            and bool(doc.get('reason').strip())):
        return doc
    return None


def _active_or_filled_live_hand_keys_checked(
    exec_status_path=None,
    *,
    now_ms: int | None = None,
    require_healthy_status: bool = False,
) -> tuple[set[Any], bool]:
    """Return (hand keys holding/settled real LIVE responsibility, projection_read_ok)."""
    keys: set[Any] = set()
    ok = True
    status_ref = exec_status_path or os.environ.get('ASTRA_EXEC_STATUS_PATH')
    base_dir = Path(status_ref).parent if status_ref else Path('/var/lib/xxproject/execution')
    settled_file = base_dir / 'settled_ledger.json'
    if settled_file.is_file():
        try:
            sdoc = json.loads(settled_file.read_text(encoding='utf-8'))
            if not isinstance(sdoc, dict) or not isinstance(sdoc.get('episodes'), list):
                ok = False
            else:
                for ep in sdoc['episodes']:
                    if isinstance(ep, dict) and ep.get('hand_id') and _has_real_live_fill(ep):
                        keys.add(ep['hand_id'])
                        if ep.get('dossier_id'):
                            keys.add((ep['dossier_id'], ep['hand_id']))
        except (OSError, ValueError, TypeError):
            ok = False
    status_file = Path(status_ref) if status_ref else (base_dir / 'public_status.json')
    if status_file.is_file():
        try:
            pdoc = json.loads(status_file.read_text(encoding='utf-8'))
            if not isinstance(pdoc, dict):
                ok = False
            else:
                if require_healthy_status and not exec_contracts.is_healthy_live_exec_status(pdoc, now_ms=now_ms):
                    ok = False
                for ep in ([pdoc.get('active_episode')] + list(pdoc.get('history_episodes') or [])):
                    if not isinstance(ep, dict) or not ep.get('hand_id'):
                        continue
                    if ep.get('cashflow_settled') is not True or _has_real_live_fill(ep):
                        keys.add(ep['hand_id'])
                        if ep.get('dossier_id'):
                            keys.add((ep['dossier_id'], ep['hand_id']))
        except (OSError, ValueError, TypeError):
            ok = False
    elif require_healthy_status:
        ok = False
    return keys, ok


def _active_or_filled_live_hand_keys(exec_status_path=None) -> set[Any]:
    """Return hand keys that currently hold or settled real LIVE execution responsibility."""
    return _active_or_filled_live_hand_keys_checked(exec_status_path=exec_status_path)[0]


def archive_hand_admission_rejects(d, *, exec_status_path=None, rejects_path=None):
    """Idempotently archive permanent unentered admission rejects and clear stale reject archives for live hands."""
    live_keys = _active_or_filled_live_hand_keys(exec_status_path=exec_status_path)
    stale_live_paths: list[Path] = []
    for key_item in live_keys:
        if isinstance(key_item, tuple) and len(key_item) == 2 and all(isinstance(x, str) for x in key_item):
            try:
                did_k = dossier.key(key_item[0].strip())
                hid_k = dossier.key(key_item[1].strip())
            except ValueError:
                continue
            arch_p = d.root / 'dossiers' / did_k / 'hands' / hid_k / 'tracking' / 'admission_reject.json'
            if arch_p.is_file():
                stale_live_paths.append(arch_p)
    if stale_live_paths:
        with _short_writer(d):
            for arch_p in stale_live_paths:
                arch_p.unlink(missing_ok=True)

    rejects = _read_hand_admission_rejects_projection(exec_status_path=exec_status_path, rejects_path=rejects_path)
    if not rejects:
        return []
    now_ms = d.clock()
    archived_rows = []
    for raw_hid, entry in sorted(rejects.items()):
        if not isinstance(entry, dict):
            continue
        raw_did = entry.get('dossier_id')
        if not isinstance(raw_did, str) or not raw_did.strip():
            continue
        try:
            dossier_id = dossier.key(raw_did.strip())
            hand_id = dossier.key(str(entry.get('hand_id') or raw_hid).strip())
        except ValueError:
            continue
        hand = d.root / 'dossiers' / dossier_id / 'hands' / hand_id
        if not hand.is_dir():
            continue
        if _valid_live_settlement(hand) is not None or hand_id in live_keys or (dossier_id, hand_id) in live_keys:
            stale_arch = hand / 'tracking' / 'admission_reject.json'
            if stale_arch.is_file():
                with _short_writer(d):
                    stale_arch.unlink(missing_ok=True)
            continue
        raw_kind = str(entry.get('kind') or '').strip().upper()
        raw_reason = str(entry.get('reason') or '').strip()
        decided_ms = entry.get('decided_at_ms')
        if raw_kind == 'TERMINAL' and raw_reason:
            eff_kind = 'TERMINAL'
            eff_reason = raw_reason
            last_transient = entry.get('last_transient_reason')
            basis = 'COORDINATOR_TERMINAL_REJECT'
        else:
            exp_doc, _ = _optional_tolerant(hand / 'expected.json')
            expiry_ms = exp_doc.get('expiry_ms') if isinstance(exp_doc, dict) and type(exp_doc.get('expiry_ms')) is int else None
            reval_ms = entry.get('entry_revalidated_at_ms')
            anchor_ms = max((t for t in (decided_ms, reval_ms) if type(t) is int), default=None)
            updated_ms = entry.get('updated_at_ms') if type(entry.get('updated_at_ms')) is int else 0
            if (
                raw_kind == 'TRANSIENT'
                and raw_reason
                and (
                    (anchor_ms is not None and now_ms > max(anchor_ms + 180_000, updated_ms + 30_000))
                    or (type(expiry_ms) is int and now_ms >= expiry_ms)
                )
            ):
                eff_kind = 'TERMINAL'
                eff_reason = 'DECISION_TIMESTAMP_OUT_OF_WINDOW'
                last_transient = entry.get('last_transient_reason') or raw_reason
                basis = 'TRANSIENT_TTL_EXPIRED'
            else:
                continue
        arch_path = hand / 'tracking' / 'admission_reject.json'
        existing = _valid_admission_reject_archive(hand)
        # Write-once seal: once a hand has an archived TERMINAL admission reject (and no real live fill),
        # never overwrite its primary terminal attribution with later post-TTL shadow events (e.g. M1/REVOKE).
        if isinstance(existing, dict) and existing.get('kind') == 'TERMINAL':
            continue
        first_transient = entry.get('first_transient_reason') or last_transient
        payload = {
            'schema': 'hand_admission_reject_archive@1',
            'dossier_id': dossier_id,
            'hand_id': hand_id,
            'kind': eff_kind,
            'reason': eff_reason,
            'first_transient_reason': first_transient,
            'last_transient_reason': last_transient,
            'final_unentered': True,
            'archived_basis': basis,
            'decided_at_ms': decided_ms,
            'first_rejected_at_ms': entry.get('first_rejected_at_ms'),
            'updated_at_ms': entry.get('updated_at_ms'),
            'archived_at_ms': now_ms,
        }
        same_material = (
            isinstance(existing, dict)
            and existing.get('kind') == eff_kind
            and existing.get('reason') == eff_reason
            and existing.get('last_transient_reason') == last_transient
            and existing.get('updated_at_ms') == entry.get('updated_at_ms')
        )
        if same_material:
            continue
        with _short_writer(d):
            if _valid_live_settlement(hand) is not None:
                continue
            dossier.write(arch_path, dossier.encode(payload), replace=arch_path.exists())
        archived_rows.append(dict(
            state='ADMISSION_REJECT_ARCHIVED',
            dossier_id=dossier_id,
            hand_id=hand_id,
            reason=eff_reason,
            last_transient_reason=last_transient,
        ))
    return archived_rows


def publish_non_shadow_trajectory_archive(d, hand, exported, *, archive_basis: str, now_ms: int | None = None):
    """Publish verified non-shadow trajectory archive + exports/ without forging terminal.json."""
    if archive_basis == 'LIVE_EXECUTION_SETTLED':
        settlement_state = 'live_settled'
    elif archive_basis == 'UNENTERED_EXPIRED_OFFICIAL':
        settlement_state = 'unentered_expired_official'
    else:
        raise Blocked('invalid_non_shadow_archive_basis')
    root = hand / 'tracking'
    link_record = load(root / 'link.json')
    ep, point = exported['episode'], exported['point']
    if tracker_t0(link_record['origin'], ep, point) != link_record['t0'] or (
            't0' in exported and exported['t0'] != link_record['t0']):
        raise Blocked('tracking_export_identity_mismatch')
    point_bytes = dossier.encode(point)
    if dossier.sha(point_bytes) != link_record['t0_sha256'] or point_bytes != bounded(root / 't0' / 'point.json'):
        raise Blocked('t0_hash_mismatch')
    if ep.get('status') not in {'stopped', 'expired'}:
        raise Blocked('trajectory_archive_requires_ended_episode')
    completed = (not exported.get('thinned') and not exported.get('unreadable_points')
                 and len(exported.get('points') or []) == ep['point_count'])
    body = dict(episode=ep, points=exported.get('points') or [], gaps=exported.get('gaps') or [],
                thinned=bool(exported.get('thinned')), unreadable_points=int(exported.get('unreadable_points') or 0),
                valuation_basis='MARK_TO_MARKET_REFERENCE', terminal_valuation=exported.get('settlement'),
                terminal_basis=archive_basis, actual_execution=None)
    archive_id = dossier.identity('track', body)
    at = int(now_ms) if isinstance(now_ms, int) else d.clock()
    with _short_writer(d):
        existing, _ = _optional_tolerant(root / 'trajectory_archive.json')
        if (isinstance(existing, dict) and existing.get('export_id') == archive_id
                and existing.get('archive_basis') == archive_basis
                and (root / 'exports' / dossier.key(archive_id) / 'manifest.json').is_file()):
            return existing
        data = dossier.encode(body)
        seal = dict(export_id=archive_id, tracker_episode_id=ep['episode_id'],
                    t0_point_id=ep['t0_baseline_point_id'], t0_sha256=link_record['t0_sha256'],
                    last_point_id=ep['latest_point_id'], trajectory_sha256=dossier.sha(data),
                    status=ep['status'], stopped_at_ms=ep['stopped_at_ms'], recorded_at_ms=at,
                    complete_native_series=completed, settlement_state=settlement_state,
                    archive_basis=archive_basis)
        folder = root / 'exports' / archive_id
        if not folder.exists():
            dossier.publish(folder, {'manifest.json': dossier.encode(seal), 'trajectory.json': data})
        pointer = dict(schema='trajectory_archive@1', export_id=archive_id,
                       full_series=completed, archive_basis=archive_basis, recorded_at_ms=at)
        if isinstance(existing, dict) and existing.get('export_id') and existing.get('export_id') != archive_id:
            pointer['supersedes_export_id'] = existing.get('export_id')
            if existing.get('archive_basis') is not None:
                pointer['supersedes_archive_basis'] = existing.get('archive_basis')
        dossier.write(root / 'trajectory_archive.json', dossier.encode(pointer), replace=existing is not None or (root / 'trajectory_archive.json').exists())
    return pointer


def terminal_trajectory(hand):
    root = hand / 'tracking'
    if (root / 'terminal.json').is_file():
        version = load(root / 'terminal.json')['export_id']
    elif (root / 'trajectory_archive.json').is_file():
        version = load(root / 'trajectory_archive.json')['export_id']
    else:
        version = load(root / 'terminal.json')['export_id']
    folder = root / 'exports' / dossier.key(version)
    meta = load(folder / 'manifest.json')
    data = bounded(folder / 'trajectory.json')
    if (meta['trajectory_sha256'] != dossier.sha(data)
            or meta['t0_sha256'] != dossier.sha(bounded(root / 't0' / 'point.json'))):
        raise Blocked('terminal_evidence_hash_mismatch')
    return meta, data


def ensure_terminal_archive(root, episode):
    """Native cleanup / cold archival may proceed only after verified sealed trajectory export."""
    try:
        origin = episode['ai_shadow']
        hand = hand_path(root, origin['dossier_id'], origin['hand_id'])
        meta, _ = terminal_trajectory(hand)
        if not (meta['tracker_episode_id'] == episode['episode_id']
                and meta['t0_point_id'] == episode['t0_baseline_point_id']
                and meta['last_point_id'] == episode['latest_point_id']
                and meta['status'] == episode['status']
                and meta['stopped_at_ms'] == episode['stopped_at_ms']
                and meta['complete_native_series'] is True):
            return False
        settlement_state = meta.get('settlement_state')
        if (hand / 'tracking' / 'terminal.json').is_file() and settlement_state == 'settled':
            return True
        if settlement_state == 'live_settled' and _valid_live_settlement(hand) is not None:
            return True
        if (settlement_state == 'unentered_expired_official'
                and episode.get('status') in {'expired', 'stopped'}
                and _valid_live_settlement(hand) is None
                and _has_official_outcome(hand.parent.parent)):
            return True
        return False
    except (OSError, ValueError, KeyError, TypeError):
        return False


class LocalOnly(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        # Never forward the shadow-service credential even to a configured proxy.
        return None


PREPARE_DEAL_HTTP_TIMEOUT_S = 90.0
DEFAULT_SERVICE_HTTP_TIMEOUT_S = 30.0
READINESS_HTTP_TIMEOUT_S = 10.0


def local_service(base, token):
    url = urlsplit(base)
    if (url.scheme != 'http' or url.hostname not in {'127.0.0.1', '::1'} or url.username or url.password
            or url.path not in {'', '/'} or url.query or url.fragment or not token):
        raise Blocked('shadow_service_requires_loopback_credential')
    opener = build_opener(ProxyHandler({}), LocalOnly)

    def post(action, body, *, timeout_s=None):
        if timeout_s is None:
            if action == 'prepare_deal' and isinstance(body, dict) and body.get('allow_refresh'):
                timeout_s = PREPARE_DEAL_HTTP_TIMEOUT_S
            elif action == 'readiness':
                timeout_s = READINESS_HTTP_TIMEOUT_S
            else:
                timeout_s = DEFAULT_SERVICE_HTTP_TIMEOUT_S
        request = Request(base.rstrip('/') + SERVICE_PATH + '/' + action, data=dossier.encode(body),
                          headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
        try:
            with opener.open(request, timeout=float(timeout_s)) as response:
                encoded = response.read(MAX_BYTES + 1)
        except HTTPError as exc:
            # 5xx/timeouts are ambiguous after a mutation. Only a confirmed
            # gate or validation failure is safe to archive as definitive.
            if not 400 <= exc.code < 500 or exc.code in {408, 429}:
                raise
            with exc:
                error = json.loads(exc.read(4096))
            raise Blocked(error.get('code', 'shadow_service_denied')) from exc
        if len(encoded) > MAX_BYTES:
            raise OSError('shadow response size limit')
        return json.loads(encoded)

    return post


def _normalize_usage(raw_usage):
    if not isinstance(raw_usage, dict):
        return None
    out = {}
    for k in ('prompt_tokens', 'completion_tokens', 'total_tokens', 'prompt_cache_hit_tokens', 'prompt_cache_miss_tokens'):
        v = raw_usage.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            out[k] = v
    if not out:
        return None
    if 'total_tokens' not in out and 'prompt_tokens' in out and 'completion_tokens' in out:
        out['total_tokens'] = out['prompt_tokens'] + out['completion_tokens']
    return out


def _source_entry_context(hand, *, side=None, expiry_ms=None):
    """Read-only extraction of L3.expiry_walls expected_move_usd and entry_pin_snapshot from source.json."""
    src = optional(hand / 'evidence' / 'source.json')
    if not isinstance(src, dict):
        return {'expected_move_usd': None, 'entry_pin_snapshot': None}
    cases = src.get('cases') if isinstance(src.get('cases'), list) else []
    ordered_cases = []
    for case in cases:
        if not isinstance(case, dict):
            continue
        c_side = (dossier.player.values(case, 'L1.contract') or {}).get('side')
        if side and c_side == side:
            ordered_cases.insert(0, case)
        else:
            ordered_cases.append(case)
    expected_move = None
    entry_pin = None
    history = src.get('history') if isinstance(src.get('history'), list) else []
    default_source = dossier.archive.expiry_structure.PIN_SOURCE
    default_method = dossier.archive.expiry_structure.PIN_METHOD

    for case in ordered_cases:
        try:
            ew_entry = dossier.player.entry(case, 'L3.expiry_walls')
        except Exception:
            continue
        if not isinstance(ew_entry, dict):
            continue
        ew = ew_entry.get('values') if isinstance(ew_entry.get('values'), dict) else {}
        ew_exp = ew.get('expiry_ms')
        if expiry_ms is not None and ew_exp is not None and ew_exp != expiry_ms:
            continue
        if expected_move is None:
            em_val = dossier.player.number(ew.get('expected_move_usd'))
            if em_val is not None and em_val > 0:
                expected_move = float(em_val)
        if entry_pin is None and not ew.get('stale'):
            walls = ew.get('walls') if isinstance(ew.get('walls'), dict) else {}
            pin_val = dossier.player.number(walls.get('pin'))
            pin_status = ew.get('pin_status')
            if pin_val is not None and pin_val > 0 and pin_status in (None, 'ok'):
                at_ms = ew.get('computed_at_ms') or ew_entry.get('asof_ms') or (case.get('build') or {}).get('built_at_ms')
                hist_match = next(
                    (
                        r for r in reversed(history)
                        if isinstance(r, dict)
                        and (expiry_ms is None or r.get('expiry_ms') == expiry_ms)
                        and r.get('pin_status') in (None, 'ok')
                        and (not isinstance(at_ms, int) or not isinstance(r.get('at_ms'), int) or r['at_ms'] <= at_ms)
                    ),
                    None,
                )
                pin_method = ew.get('pin_method') or (hist_match or {}).get('pin_method') or default_method
                pin_source = ew.get('pin_source') or (hist_match or {}).get('pin_source') or default_source
                band_half = None
                band_snap = src.get('band_snapshot') if isinstance(src.get('band_snapshot'), dict) else None
                if band_snap is not None:
                    read_cutoff = (case.get('build') or {}).get('built_at_ms') or at_ms
                    if isinstance(read_cutoff, int) and not isinstance(read_cutoff, bool):
                        fb = dossier.player.ard.frozen_band(band_snap, read_cutoff - 4 * 3_600_000)
                        if fb is None:
                            fb = dossier.player.ard.frozen_band(band_snap, read_cutoff)
                        if fb is not None:
                            band_half = fb.get('half_width_usd')
                entry_pin = {
                    'expiry_ms': expiry_ms if expiry_ms is not None else ew_exp,
                    'pin': float(pin_val),
                    'at_ms': at_ms if isinstance(at_ms, int) else None,
                    'ready_at_ms': ew_entry.get('asof_ms') if isinstance(ew_entry.get('asof_ms'), int) else at_ms,
                    'pin_method': pin_method,
                    'pin_source': pin_source,
                    'pin_status': pin_status or 'ok',
                    'source': 'shadow_dossier.evidence.source.L3.expiry_walls',
                    **({'band_half': float(band_half)} if dossier.player.number(band_half) is not None else {}),
                }
        if expected_move is not None and entry_pin is not None:
            break
    return {'expected_move_usd': expected_move, 'entry_pin_snapshot': entry_pin}


def _pending_lock_path(hand):
    return hand / 'tracking' / 'pending_lock.json'


def _record_pending_attempt(d, hand, proof, request, *, reason, detail=None, terminal=False):
    root = hand / 'tracking'
    path = _pending_lock_path(hand)
    now = d.clock()
    prior = optional(path)
    attempts = list((prior or {}).get('attempts') or [])
    entry = dict(at_ms=now, outcome=('TERMINATED' if terminal else 'RETRYABLE_FAILURE'), reason=reason)
    if detail and detail != reason:
        entry['detail'] = str(detail)[:200]
    attempts.append(entry)
    if len(attempts) > 240:
        attempts = attempts[-240:]
    record = dict(
        schema='shadow_pending_lock@0.1',
        state='TERMINATED' if terminal else 'PENDING_LOCK',
        dossier_id=proof['origin']['dossier_id'],
        hand_id=proof['origin']['hand_id'],
        decision_id=proof['origin']['decision_id'],
        decision_sha256=proof['origin']['decision_sha256'],
        decided_at_ms=proof['origin']['decided_at_ms'],
        side=proof['contract']['side'],
        contract=contract_fields(proof['contract']),
        deadline_ms=request['deadline_ms'],
        created_at_ms=(prior or {}).get('created_at_ms') or now,
        updated_at_ms=now,
        last_failure_reason=reason,
        terminal_reason=reason if terminal else None,
        locked_at_ms=None,
        delayed_lock=False,
        attempts=attempts,
    )
    dossier.write(path, dossier.encode(record), replace=True)
    return record


def save_link(d, hand, proof, request, result):
    origin = proof['origin']
    if result.get('execution_allowed') is not False:
        raise Blocked('tracking_authority_mismatch')
    point, ep = result['point'], result['episode']
    t0 = tracker_t0(origin, ep, point)
    snapshot = point['candidate']['snapshot']
    if (t0 != result['t0'] or t0['locked_at_ms'] > d.clock()
            or not request['requested_at_ms'] <= t0['locked_at_ms'] < proof['deadline_ms']
            or contract_fields(snapshot['contract']) != contract_fields(proof['contract'])):
        raise Blocked('tracking_receipt_mismatch')
    confirm_quote(snapshot, t0['locked_at_ms'])
    frozen = condition_at_t0(proof, request['condition'], snapshot, t0['locked_at_ms'])
    root = hand / 'tracking'
    t0_files = {'point.json': dossier.encode(point), 'identity.json': dossier.encode(t0)}
    if (root / 't0').exists():
        if any(bounded(root / 't0' / name) != data for name, data in t0_files.items()):
            raise Blocked('tracking_t0_archive_mismatch')
    else:
        dossier.publish(root / 't0', t0_files)
    episode = d.episode(
        hand,
        frozen,
        tracking=(origin, ep, point),
        _verified_request_proof=(proof, request),
    )
    if episode.name != origin['dossier_episode_id']:
        raise Blocked('dossier_episode_identity_mismatch')
    source_ctx = _source_entry_context(
        hand, side=proof['contract'].get('side'), expiry_ms=proof['contract'].get('expiry_ms')
    )
    ep_meta_path = episode / 'episode.json'
    ep_meta = optional(ep_meta_path)
    if isinstance(ep_meta, dict):
        changed = False
        if source_ctx.get('entry_pin_snapshot') and not ep_meta.get('entry_pin_snapshot'):
            ep_meta['entry_pin_snapshot'] = source_ctx['entry_pin_snapshot']
            changed = True
        if source_ctx.get('expected_move_usd') is not None and ep_meta.get('entry_expected_move_usd') is None:
            ep_meta['entry_expected_move_usd'] = source_ctx['expected_move_usd']
            changed = True
        if changed:
            dossier.write(ep_meta_path, dossier.encode(ep_meta), replace=True)
    pending_path = _pending_lock_path(hand)
    pending = optional(pending_path)
    retry_history = list((pending or {}).get('attempts') or [])
    is_delayed = bool(retry_history)
    now_rec = d.clock()
    if isinstance(pending, dict):
        updated_pending = {
            **pending,
            'state': 'LOCKED',
            'updated_at_ms': now_rec,
            'terminal_reason': None,
            'locked_at_ms': t0['locked_at_ms'],
            'delayed_lock': is_delayed,
            'lock_mode': 'DELAYED_LOCK' if is_delayed else 'IMMEDIATE_LOCK',
        }
        dossier.write(pending_path, dossier.encode(updated_pending), replace=True)
    link = dict(state=result['state'], origin=origin, t0=t0, recorded_at_ms=now_rec,
                t0_sha256=dossier.sha(t0_files['point.json']), execution_allowed=False,
                lock_mode='DELAYED_LOCK' if is_delayed else 'IMMEDIATE_LOCK',
                delayed_lock=is_delayed, retry_history=retry_history)
    dossier.write(root / 'link.json', dossier.encode(link))
    return link


_RETRYABLE_LOCK_ERRORS = {
    'tracking_quote_stale_or_unsynced', 'tracking_snapshot_rotated',
    'tracking_quote_evidence_missing',
    'exact_current_contract_not_found', 'original_contract_not_found',
    'quote_held_not_current', 'lock_snapshot_not_retained',
    'DERIBIT_HTTP_429', 'deribit_rate_limited', 'candidate_temporarily_unavailable',
    'quote_unavailable', 'public_quote_stale', 'TimeoutError', 'URLError',
    'ConnectionError', 'OSError',
}


def _link_blocked(root):
    blocked = optional(root / 'final_block.json') or optional(root / 'blocked.json')
    return blocked if blocked and blocked.get('reason') not in _RETRYABLE_LOCK_ERRORS else None


def _resolve_lock_failure_reason(code, failure_hint):
    if code != 'exact_current_contract_not_found' or not failure_hint:
        return code
    hint = str(failure_hint).strip()
    if hint in _RETRYABLE_LOCK_ERRORS:
        return hint
    low = hint.lower()
    if '429' in low or 'rate_limit' in low or 'cooldown' in low:
        return 'DERIBIT_HTTP_429'
    if 'instrument_not_found' in low or 'no_such_instrument' in low or 'not_found' in low:
        return 'original_contract_not_found'
    if hint.startswith(('short_', 'long_', 'leg_', 'local_receipt_')):
        return 'tracking_quote_stale_or_unsynced'
    if 'timeouterror' in low or 'timed out' in low:
        return 'TimeoutError'
    if 'urlerror' in low:
        return 'URLError'
    if 'connectionerror' in low:
        return 'ConnectionError'
    if 'oserror' in low:
        return 'OSError'
    return 'quote_unavailable'


def _link_with_fresh_quote(d, hand, service, plan=None, *, wait_lock_s=3.0, retry_immediately=True):
    root = hand / 'tracking'
    saved = optional(root / 'link.json') or _link_blocked(root)
    if saved:
        return saved
    root.mkdir(parents=True, exist_ok=True)
    with dossier.writer(root, timeout_s=wait_lock_s):
        saved = optional(root / 'link.json') or _link_blocked(root)
        if saved:
            return saved
        proof_cache = {}
        pending = optional(root / 'request.json')
        if not pending and plan and not (root / 'link.json').exists() and not _link_blocked(root):
            try:
                cached = accepted(hand)
                proof_cache['proof'] = copy.deepcopy(cached)
                expired = d.clock() >= cached['deadline_ms']
            except Blocked:
                expired = True
            if expired:
                return link(d, hand, service, plan, _proof_cache=proof_cache)
        if pending and d.clock() >= pending['deadline_ms']:
            return link(d, hand, service, plan, _proof_cache=proof_cache)
        body = dict(dossier_id=hand.parent.parent.name, hand_id=hand.name)
        for attempt in range(2 if retry_immediately else 1):
            ref_err = None
            try:
                ref = service('refresh_quote', body)
                if isinstance(ref, dict) and ref.get('state') == 'QUOTE_UNAVAILABLE':
                    ref_err = ref.get('detail') or ref.get('error') or 'quote_unavailable'
            except (Blocked, OSError, ValueError, KeyError, TypeError) as exc:
                ref_err = _service_failure_reason(exc)
            result = link(d, hand, service, plan, _failure_hint=ref_err, _proof_cache=proof_cache)
            if (attempt or not retry_immediately or result.get('state') != 'LINK_UNVERIFIED'
                    or ref_err in {'shadow_handoff_expired', 'contract_expired'}
                    or result.get('reason') in {'DERIBIT_HTTP_429', 'deribit_rate_limited', 'original_contract_not_found'}):
                return result
            time.sleep(0.5)


def _service_failure_reason(exc):
    if isinstance(exc, Blocked):
        return exc.code
    if isinstance(exc, HTTPError) and exc.code == 429:
        return 'DERIBIT_HTTP_429'
    return type(exc).__name__


def _link_deal_accept(d, hand, service, plan=None, service_deadline_mono=None, *, wait_lock_s=3.0):
    expected = load(hand / 'expected.json')
    if ((expected.get('plan') or {}).get('verdict_interface') != review.instruction.INTERFACE
            or expected.get('sample') != 'SCHEDULED'):
        return _link_with_fresh_quote(d, hand, service, plan, wait_lock_s=wait_lock_s)
    decision = load(hand / 'decision.json')
    live_until = min(
        _lock_deadline_ms(expected, decision, decision['decided_at_ms'], expected['expiry_ms']),
        decision['decided_at_ms'] + exec_contracts.ExecConfig().max_decision_age_ms,
    )
    if d.clock() >= live_until:
        # Existing late shadow/reconciliation behavior. The Coordinator still checks the original live window.
        return _link_with_fresh_quote(d, hand, service, plan, wait_lock_s=wait_lock_s, retry_immediately=False)

    mono_until = time.monotonic() + (live_until - d.clock()) / 1000.0
    if service_deadline_mono is not None:
        mono_until = min(mono_until, service_deadline_mono)

    def remaining_s():
        return min((live_until - d.clock()) / 1000.0, mono_until - time.monotonic())

    def timed_service(action, body):
        seconds = remaining_s()
        if seconds <= 0:
            raise TimeoutError('entry continuation window closed')
        return _call_with_supported_kwargs(service, action, body,
                                           timeout_s=min(DEFAULT_SERVICE_HTTP_TIMEOUT_S, seconds))

    result = dict(state='LINK_UNVERIFIED', reason='entry_continuation_budget_exhausted')
    # No model dispatch here. The same sealed hand may wait for public quotes
    # until its original admission window or the enclosing service budget ends.
    delay_s = 0.5
    while remaining_s() > 0:
        result = _link_with_fresh_quote(d, hand, timed_service, plan,
                                        wait_lock_s=min(wait_lock_s, max(0.0, remaining_s())),
                                        retry_immediately=False)
        reason = result.get('reason')
        if result.get('state') != 'LINK_UNVERIFIED' or reason not in _RETRYABLE_LOCK_ERRORS | {'native_commit_unconfirmed'}:
            break
        if reason in {'DERIBIT_HTTP_429', 'deribit_rate_limited'}:
            delay_s = max(delay_s, 15.0)
            if remaining_s() <= delay_s:
                break
        remaining = remaining_s()
        if remaining <= 0:
            break
        # Leave a last chance in the remaining window, even when the next normal poll would fall after it.
        time.sleep(min(delay_s, max(0.5, remaining - 1.0)))
        delay_s = 10.0
    return result


def _seal_terminal_block(d, hand, reason, *, terminal=True):
    root = hand / 'tracking'
    existing = optional(root / 'link.json') or _link_blocked(root)
    if existing:
        return existing
    blocked = dict(state='LOCK_BLOCKED', reason=reason, recorded_at_ms=d.clock())
    if terminal:
        blocked['terminal'] = True
    target = 'final_block.json' if (reason == 'shadow_handoff_expired' or (root / 'blocked.json').exists()) else 'blocked.json'
    if not (root / target).exists():
        dossier.write(root / target, dossier.encode(blocked))
    d.note(hand, 'LOCK_BLOCKED', reason)
    return dict(state='LOCK_BLOCKED', reason=reason)


def link(d, hand, service, plan=None, *, _failure_hint=None, _proof_cache=None):
    root = hand / 'tracking'
    saved = optional(root / 'link.json') or _link_blocked(root)
    if saved:
        return saved
    local_proof = copy.deepcopy(_proof_cache['proof']) if isinstance(_proof_cache, dict) and 'proof' in _proof_cache else None
    request = optional(root / 'request.json')
    if request is None:
        try:
            if local_proof is None:
                local_proof = accepted(hand)
                if isinstance(_proof_cache, dict):
                    _proof_cache['proof'] = copy.deepcopy(local_proof)
            proof = copy.deepcopy(local_proof)
            issued = d.clock()
            if issued >= proof['deadline_ms']:
                raise Blocked('shadow_handoff_expired')
            frozen_plan = condition_plan(proof, plan)
            proof['origin']['condition_sha256'] = dossier.sha(dossier.encode(frozen_plan))
            if (hand.parent.parent / 'episodes' / proof['origin']['dossier_episode_id']).exists():
                raise Blocked('existing_unlinked_dossier_episode')
        except Blocked as exc:
            if exc.code in {'no_valid_accept', 'non_forward_hand'}:
                return dict(state='NO_TRACKING_REQUEST', reason=exc.code)
            # Failure before any transport attempt remains visible in the dossier.
            with _short_writer(d):
                if exc.code not in _RETRYABLE_LOCK_ERRORS and exc.code != 'condition_plan_missing_or_unverifiable':
                    return _seal_terminal_block(
                        d, hand, exc.code, terminal=(exc.code != 'shadow_handoff_expired')
                    )
                d.note(hand, 'LOCK_BLOCKED', exc.code)
            return dict(state='LOCK_BLOCKED', reason=exc.code)
        request = dict(state='SHADOW_LOCK_REQUESTED', accepted_at_ms=proof['origin']['decided_at_ms'],
                       requested_at_ms=issued, deadline_ms=proof['deadline_ms'], origin=proof['origin'],
                       condition=frozen_plan)
        with _short_writer(d):
            if not (root / 'request.json').exists():
                dossier.write(root / 'request.json', dossier.encode(request))
                d.note(hand, 'AI_ACCEPTED', proof['origin']['decision_id'])
    try:
        if local_proof is None:
            local_proof = accepted(hand)
            if isinstance(_proof_cache, dict):
                _proof_cache['proof'] = copy.deepcopy(local_proof)
        proof, request = request_proof(hand, _proof=local_proof)
    except Blocked as exc:
        if exc.code in {'no_valid_accept', 'non_forward_hand'}:
            return dict(state='NO_TRACKING_REQUEST', reason=exc.code)
        if exc.code not in _RETRYABLE_LOCK_ERRORS:
            with _short_writer(d):
                return _seal_terminal_block(
                    d, hand, exc.code, terminal=(exc.code != 'shadow_handoff_expired')
                )
        raise
    action = 'lock' if d.clock() < proof['deadline_ms'] else 'recover'
    try:
        result = service(action, dict(dossier_id=hand.parent.parent.name, hand_id=hand.name))
        reason = 'native_commit_unconfirmed'
    except Blocked as exc:
        if action == 'lock' and exc.code not in _RETRYABLE_LOCK_ERRORS:
            blocked = dict(state='LOCK_BLOCKED', reason=exc.code, recorded_at_ms=d.clock())
            with _short_writer(d):
                existing = optional(root / 'link.json') or _link_blocked(root)
                if existing:
                    return existing
                _record_pending_attempt(d, hand, proof, request, reason=exc.code, detail=_failure_hint, terminal=True)
                receipt = 'final_block.json' if (root / 'blocked.json').exists() else 'blocked.json'
                dossier.write(root / receipt, dossier.encode(blocked))
                d.note(hand, 'LOCK_BLOCKED', exc.code)
            return blocked
        reason = _resolve_lock_failure_reason(exc.code, _failure_hint)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        reason = _service_failure_reason(exc)
    else:
        if result['state'] in {'SHADOW_LOCK_CREATED', 'ALREADY_LINKED'}:
            try:
                with _short_writer(d):
                    return optional(root / 'link.json') or save_link(d, hand, proof, request, result)
            except (OSError, ValueError, KeyError, TypeError, store.LockedCandidateError) as exc:
                reason = exc.code if isinstance(exc, Blocked) else type(exc).__name__
    if action == 'recover' and d.clock() >= proof['deadline_ms']:
        blocked = dict(state='LOCK_BLOCKED', reason='shadow_handoff_expired', recorded_at_ms=d.clock())
        with _short_writer(d):
            existing = optional(root / 'link.json') or _link_blocked(root)
            if existing:
                return existing
            _record_pending_attempt(d, hand, proof, request, reason='shadow_handoff_expired',
                                    detail=_failure_hint or reason, terminal=True)
            if not (root / 'final_block.json').exists():
                dossier.write(root / 'final_block.json', dossier.encode(blocked))
            d.note(hand, 'LOCK_BLOCKED', 'shadow_handoff_expired')
        return blocked
    with _short_writer(d):
        existing = optional(root / 'link.json') or _link_blocked(root)
        if existing:
            return existing
        _record_pending_attempt(d, hand, proof, request, reason=reason, detail=_failure_hint, terminal=False)
        d.note(hand, 'LINK_UNVERIFIED', reason)
    return dict(state='LINK_UNVERIFIED', reason=reason)


def _merge_index_points(archive_root, expiry_ms, at, *, public_fn=None,
                        priority: str = 'background', allow_retry: bool = False):
    by_ts = {}
    closed_limit = min(at - dossier.MINUTE, expiry_ms)
    if archive_root is not None:
        root = Path(archive_root)
        for day_ms in (expiry_ms - dossier.DAY, expiry_ms):
            p = root / 'paths' / f'{dossier.utc(day_ms).date().isoformat()}.json.gz'
            if p.is_file():
                try:
                    import gzip
                    data = json.loads(gzip.decompress(p.read_bytes()))
                    if (data.get('schema') != 'index_path@0.1' or data.get('index_name') != 'btc_usd'
                            or data.get('expiry_ms') != day_ms):
                        continue
                    for t, v in data.get('points') or ():
                        if isinstance(t, int) and t <= closed_limit and dossier.player.number(v) and v > 0:
                            by_ts[t] = float(v)
                except Exception:
                    pass
    try:
        if public_fn is not None:
            points = public_fn()
        else:
            client = dossier.archive.Deribit()
            points = _call_with_supported_kwargs(client.index_path, priority=priority, allow_retry=allow_retry)
        for item in points or ():
            if isinstance(item, (list, tuple)) and len(item) == 2:
                t, v = item
                if isinstance(t, int) and t <= closed_limit and dossier.player.number(v) and v > 0:
                    by_ts[t] = float(v)
    except Exception:
        pass
    return dict(index_name='btc_usd', expiry_ms=expiry_ms,
                timestamp_semantics='unverified_minute_label',
                points=[[t, by_ts[t]] for t in sorted(by_ts)])


def _collect_live_pin_rows(series_rows, latest_point, *, expiry, tick, win_ms):
    """Extract and qualify live 5m Pin snapshots from series_rows and latest_point."""
    candidates = []
    for row in series_rows or ():
        if not isinstance(row, dict):
            continue
        metrics = row.get('metrics') if isinstance(row.get('metrics'), dict) else row
        if isinstance(metrics.get('levels'), dict):
            candidates.append(metrics['levels'])
        cand = row.get('candidate') if isinstance(row.get('candidate'), dict) else {}
        if isinstance(cand.get('expiry_levels'), dict):
            candidates.append(cand['expiry_levels'])
    if isinstance(latest_point, dict):
        cand = latest_point.get('candidate') if isinstance(latest_point.get('candidate'), dict) else {}
        if isinstance(cand.get('expiry_levels'), dict):
            candidates.append(cand['expiry_levels'])
        metrics = latest_point.get('metrics') if isinstance(latest_point.get('metrics'), dict) else {}
        if isinstance(metrics.get('levels'), dict):
            candidates.append(metrics['levels'])

    live_rows = []
    attempts = []
    hist_max_age = max(win_ms, 4 * 3_600_000) + dossier.archive.expiry_structure.GAP_MS
    pin_keys = {'pin', 'pin_status', 'pin_method', 'pin_source', 'expiry_ms', 'computed_at_ms'}
    for lev in candidates:
        if not any(k in lev and lev[k] is not None for k in pin_keys):
            continue
        q_live = evidence_qual.qualify_live_pin(lev, expiry_ms=expiry, cutoff_ms=tick)
        attempts.append(q_live)
        q_use = None
        if q_live['status'] == evidence_qual.QUAL_ALIGNED:
            q_use = q_live
        elif q_live['status'] == evidence_qual.QUAL_STALE and lev.get('stale') is not True:
            q_hist = evidence_qual.qualify_live_pin(
                lev, expiry_ms=expiry, cutoff_ms=tick, max_age_ms=hist_max_age,
            )
            if q_hist['status'] == evidence_qual.QUAL_ALIGNED:
                q_use = q_hist
        if q_use is not None:
            live_rows.append({
                'schema': dossier.archive.expiry_structure.SNAPSHOT_SCHEMA,
                'expiry_ms': expiry,
                'at_ms': q_use['computed_at_ms'],
                'available_at_ms': q_use['available_at_ms'],
                'pin_source': q_use['pin_source'],
                'pin_method': q_use['pin_method'],
                'pin_status': q_use['pin_status'],
                'pin_lineage': 'live_5m',
                'profile': {'walls': {'pin': q_use['pin']}},
            })
    return live_rows, attempts


def _merge_pin_history(live_rows, archive_rows, *, tick, strict_ard_asof):
    """Merge live 5m and archive 30m snapshots, preferring live_5m and forbidding rollback."""
    by_at = {}
    for r in archive_rows:
        r_at = r.get('at_ms')
        if not isinstance(r_at, int) or r_at > tick:
            continue
        r_avail = r.get('available_at_ms')
        if strict_ard_asof and (not isinstance(r_avail, int) or r.get('compat_backfill_applied') is True):
            continue
        if isinstance(r_avail, int) and r_avail > tick:
            continue
        prev = by_at.get(r_at)
        if prev is None or (prev.get('compat_backfill_applied') is True and r.get('compat_backfill_applied') is not True):
            by_at[r_at] = r
    for r in live_rows:
        r_at = r.get('at_ms')
        if not isinstance(r_at, int) or r_at > tick:
            continue
        r_avail = r.get('available_at_ms')
        if isinstance(r_avail, int) and r_avail > tick:
            continue
        prev = by_at.get(r_at)
        if prev is None or prev.get('pin_lineage') != 'live_5m':
            by_at[r_at] = r
    candidates = sorted(
        by_at.values(),
        key=lambda r: (
            r['available_at_ms'] if isinstance(r.get('available_at_ms'), int) else (r.get('at_ms') or 0),
            r.get('at_ms') or 0,
        ),
    )
    ordered = []
    for r in candidates:
        if ordered and r['at_ms'] < ordered[-1]['at_ms']:
            continue
        ordered.append(r)
    return ordered


def _episode_ard_state(frozen, episode, archive_root, index_path, tick, *, entry_pin_snapshot=None,
                       series_rows=None, latest_point=None):
    """Build current ARD facts + strict 20m Pin SLA comparison at a check_clock tick.

    Merges live 5m `expiry_levels` (`pin_lineage='live_5m'`) with `structure/*.jsonl`
    (`pin_lineage='archive_30m'`), forbids rollback by late older archive rows, and
    classifies into `'same_measure_ard'`, `'position_only'`, or `'STALE'|'UNALIGNED'|'UNKNOWN'`.
    """
    expiry = frozen['contract']['expiry_ms']
    has_ard_basis = bool(frozen.get('ard_basis'))
    ep_meta = optional(episode / 'episode.json') if episode is not None else None
    ev_src = None
    if isinstance(ep_meta, dict) and ep_meta.get('hand_id') and episode is not None:
        hand_dir = episode.parent.parent / 'hands' / dossier.key(ep_meta['hand_id'])
        ev_src = optional(hand_dir / 'evidence' / 'source.json')
    else:
        hand_dir = None

    pin_snap = entry_pin_snapshot
    if not has_ard_basis:
        if not isinstance(pin_snap, dict) and isinstance(ep_meta, dict):
            pin_snap = ep_meta.get('entry_pin_snapshot')
        if not isinstance(pin_snap, dict) and hand_dir is not None:
            pin_snap = _source_entry_context(
                hand_dir, side=(frozen.get('contract') or {}).get('side'), expiry_ms=expiry
            ).get('entry_pin_snapshot')
        if not isinstance(pin_snap, dict):
            return None
        snap_exp = pin_snap.get('expiry_ms')
        snap_pin = dossier.player.number(pin_snap.get('pin'))
        snap_method = pin_snap.get('pin_method')
        snap_source = pin_snap.get('pin_source')
        if (snap_pin is None or snap_pin <= 0 or not snap_method or not snap_source
                or (snap_exp is not None and snap_exp != expiry)):
            return None
    else:
        old_obs = ((frozen['ard_basis'].get('facts') or {}).get('observations') or [])
        orig_anchor = old_obs[-1] if old_obs else {}
        snap_pin = dossier.player.number(orig_anchor.get('pin'))
        snap_method = orig_anchor.get('method')
        snap_source = orig_anchor.get('source')

    old_start = (frozen['ard_basis'].get('facts') or {}).get('start_ms') if has_ard_basis else None
    band_snap = ev_src.get('band_snapshot') if isinstance(ev_src, dict) else None
    if band_snap is None and archive_root is not None:
        if isinstance(old_start, int):
            band_cutoff = old_start + 4 * 3_600_000
        elif isinstance(frozen.get('entry_at_ms'), int):
            band_cutoff = frozen['entry_at_ms']
        else:
            band_cutoff = tick
        band_snap = dossier._resolve_band_snapshot(archive_root, band_cutoff)
    if isinstance(old_start, int) and tick > old_start:
        win_ms = tick - old_start
    elif isinstance(frozen.get('entry_at_ms'), int) and tick > frozen['entry_at_ms']:
        win_ms = max(4 * 3_600_000, tick - frozen['entry_at_ms'])
    else:
        win_ms = 4 * 3_600_000
    p0_profile = getattr(dossier.player, 'INPUT_PROFILE_P0_STRICT', 'p0_strict@1')
    hand_ident = optional(hand_dir / 'evidence' / 'identity.json') if hand_dir is not None else None
    strict_ard_asof = bool(
        (isinstance(hand_ident, dict) and hand_ident.get('input_profile') == p0_profile)
        or frozen.get('mechanical_contract_version') == getattr(dossier.condition, 'MECHANICAL_CONTRACT_VERSION', 'p2_strict@1')
    )

    struct_path = (
        Path(archive_root) / 'structure' / f'{dossier.utc(expiry).date().isoformat()}.jsonl'
        if archive_root is not None else None
    )
    archive_rows = []
    if struct_path is not None and struct_path.is_file():
        for r in dossier.rows(struct_path):
            if r.get('expiry_ms') == expiry and isinstance(r.get('at_ms'), int) and r['at_ms'] <= tick:
                norm = dossier._normalize_legacy_structure_row(r)
                norm['pin_lineage'] = 'archive_30m'
                archive_rows.append(norm)
    live_rows, live_attempts = _collect_live_pin_rows(
        series_rows, latest_point, expiry=expiry, tick=tick, win_ms=win_ms,
    )
    if not archive_rows and not live_rows and not live_attempts and archive_root is not None and not (struct_path and struct_path.is_file()) and series_rows is None and latest_point is None:
        return None

    history = _merge_pin_history(live_rows, archive_rows, tick=tick, strict_ard_asof=strict_ard_asof)
    row_by_key = {
        (r['at_ms'], r.get('available_at_ms') if isinstance(r.get('available_at_ms'), int) else r['at_ms']): r
        for r in history
    }
    try:
        current = dossier.player.ard.analyze(history, index_path, expiry_ms=expiry, cutoff_ms=tick,
                                            band_snapshot=band_snap, window_ms=win_ms, strict_asof=strict_ard_asof)
        latest = current['observations'][-1] if current.get('observations') else None
        latest_row = row_by_key.get((latest['at'], latest['ready'])) if latest else None
        pin_lineage = latest_row.get('pin_lineage') if latest_row else ('live_5m' if live_attempts else ('archive_30m' if archive_rows else None))
        pin_status = (latest_row.get('pin_status') if latest_row else None) or next(
            (r.get('pin_status') for r in reversed(history)
             if r.get('available_at_ms') is not None and r['available_at_ms'] <= tick and r.get('pin_status')),
            None,
        )
        pin_computed_at_ms = latest.get('at') if latest else None
        pin_age_ms = (tick - pin_computed_at_ms) if (isinstance(pin_computed_at_ms, int) and not isinstance(pin_computed_at_ms, bool)) else None
        within_20m = isinstance(pin_age_ms, int) and 0 <= pin_age_ms <= 20 * dossier.MINUTE

        latest_att = live_attempts[-1] if live_attempts else None
        qual_reasons = []
        if latest_att is not None and latest_att.get('status') != evidence_qual.QUAL_ALIGNED:
            for rc in latest_att.get('reason_codes') or ():
                if rc not in qual_reasons:
                    qual_reasons.append(rc)

        if has_ard_basis:
            comparison = dossier.condition.compare_ard_basis(episode / 'condition.json', current, tick)
            if 'frozen_anchor' not in comparison and snap_pin is not None:
                comparison['frozen_anchor'] = dict(pin=float(snap_pin), method=snap_method, source=snap_source)
            if comparison.get('old_pin') is None and isinstance(comparison.get('frozen_anchor'), dict):
                comparison['old_pin'] = comparison['frozen_anchor'].get('pin')
            if comparison.get('new_pin') is None and isinstance(comparison.get('current_anchor'), dict):
                comparison['new_pin'] = comparison['current_anchor'].get('pin')
            if comparison.get('check_at_ms') is None:
                comparison['check_at_ms'] = tick
            if pin_status:
                comparison['pin_status'] = pin_status

            old_pin_val = dossier.player.number(comparison.get('old_pin'))
            new_pin_val = dossier.player.number(latest.get('pin')) if (latest and latest.get('pin') is not None and pin_status in (None, 'ok')) else None
            comparable = bool(snap_method and snap_source and latest and (snap_method, snap_source) == (latest.get('method'), latest.get('source')))
            if latest and new_pin_val is not None and within_20m and comparable:
                if comparison.get('pin_eval_mode') == 'same_measure_ard':
                    mode = 'same_measure_ard'
                    comparison['same_measure'] = True
                else:
                    mode = 'position_only'
                    comparison['same_measure'] = False
                    comparison['new_neighborhood_events'] = None
                if pin_lineage == 'live_5m':
                    qual_reasons = []
                comparison['pin_eval_mode'] = mode
                comparison['current_sample_available'] = True
                comparison['pin_price_changed'] = (new_pin_val != old_pin_val) if old_pin_val is not None else None
                comparison['new_pin'] = float(new_pin_val)
                comparison['source_method_comparable'] = True
            else:
                if latest and new_pin_val is not None and not within_20m:
                    mode = 'STALE'
                    if f'pin_age_exceeds_20m:{pin_age_ms}' not in qual_reasons:
                        qual_reasons.append(f'pin_age_exceeds_20m:{pin_age_ms}')
                elif latest and not comparable:
                    mode = 'UNALIGNED'
                    if 'pin_source_or_method_mismatch' not in qual_reasons:
                        qual_reasons.append('pin_source_or_method_mismatch')
                elif (
                    (latest_att is not None and latest_att.get('status') == evidence_qual.QUAL_UNALIGNED)
                    or (latest_att is None and any(a.get('status') == evidence_qual.QUAL_UNALIGNED for a in live_attempts))
                    or (current.get('unclocked_rows') or 0) > 0
                ):
                    mode = 'UNALIGNED'
                elif (
                    (latest_att is not None and latest_att.get('status') == evidence_qual.QUAL_STALE)
                    or (latest_att is None and any(a.get('status') == evidence_qual.QUAL_STALE for a in live_attempts))
                ):
                    mode = 'STALE'
                    last_stale = latest_att if (latest_att and latest_att.get('status') == evidence_qual.QUAL_STALE) else next((a for a in reversed(live_attempts) if a.get('status') == evidence_qual.QUAL_STALE), {})
                    if pin_computed_at_ms is None:
                        pin_computed_at_ms = last_stale.get('computed_at_ms')
                    if pin_age_ms is None:
                        pin_age_ms = last_stale.get('age_ms')
                else:
                    mode = 'UNKNOWN'
                comparison['pin_eval_mode'] = mode
                comparison['same_measure'] = False
                comparison['current_sample_available'] = False
                comparison['pin_price_changed'] = None
                comparison['new_neighborhood_events'] = None
                if mode in ('UNALIGNED', 'UNKNOWN'):
                    comparison['new_pin'] = None
                if not pin_status:
                    comparison['pin_status'] = 'stale' if mode == 'STALE' else 'unavailable'
            comparison['pin_lineage'] = pin_lineage
            comparison['pin_age_ms'] = pin_age_ms
            comparison['pin_computed_at_ms'] = pin_computed_at_ms
            comparison['pin_qualification_reasons'] = qual_reasons
            return dict(facts=current, comparison=comparison)

        old_pin = float(snap_pin)
        new_pin = float(latest['pin']) if (latest and latest.get('pin') is not None and pin_status in (None, 'ok')) else None
        comparable = bool(
            snap_method and snap_source and latest
            and (snap_method, snap_source) == (latest.get('method'), latest.get('source'))
        )
        if latest and new_pin is not None and within_20m and comparable:
            pin_eval_mode = 'position_only'
            sample_avail = True
            pin_changed = (new_pin != old_pin)
            effective_pin_status = pin_status or 'ok'
            if pin_lineage == 'live_5m':
                qual_reasons = []
        else:
            if latest and new_pin is not None and not within_20m:
                pin_eval_mode = 'STALE'
                if f'pin_age_exceeds_20m:{pin_age_ms}' not in qual_reasons:
                    qual_reasons.append(f'pin_age_exceeds_20m:{pin_age_ms}')
            elif latest and not comparable:
                pin_eval_mode = 'UNALIGNED'
                new_pin = None
                if 'pin_source_or_method_mismatch' not in qual_reasons:
                    qual_reasons.append('pin_source_or_method_mismatch')
            elif (
                (latest_att is not None and latest_att.get('status') == evidence_qual.QUAL_UNALIGNED)
                or (latest_att is None and any(a.get('status') == evidence_qual.QUAL_UNALIGNED for a in live_attempts))
                or (current.get('unclocked_rows') or 0) > 0
            ):
                pin_eval_mode = 'UNALIGNED'
                new_pin = None
            elif (
                (latest_att is not None and latest_att.get('status') == evidence_qual.QUAL_STALE)
                or (latest_att is None and any(a.get('status') == evidence_qual.QUAL_STALE for a in live_attempts))
            ):
                pin_eval_mode = 'STALE'
                last_stale = latest_att if (latest_att and latest_att.get('status') == evidence_qual.QUAL_STALE) else next((a for a in reversed(live_attempts) if a.get('status') == evidence_qual.QUAL_STALE), {})
                if pin_computed_at_ms is None:
                    pin_computed_at_ms = last_stale.get('computed_at_ms')
                if pin_age_ms is None:
                    pin_age_ms = last_stale.get('age_ms')
            else:
                pin_eval_mode = 'UNKNOWN'
                new_pin = None
            sample_avail = False
            pin_changed = None
            effective_pin_status = pin_status or ('stale' if pin_eval_mode == 'STALE' else 'unavailable')

        band_half = ((current.get('band') or {}).get('half_width_usd')
                     if isinstance(current.get('band'), dict) else None)
        if band_half is None and isinstance(pin_snap, dict):
            band_half = dossier.player.number(pin_snap.get('band_half'))
        comparison = dict(
            mode='READ_ONLY_ENTRY_PIN',
            frozen_anchor=dict(
                pin=old_pin,
                at=pin_snap.get('at_ms'),
                ready=pin_snap.get('ready_at_ms') or pin_snap.get('at_ms'),
                method=snap_method,
                source=snap_source,
            ),
            current_anchor=latest,
            old_pin=old_pin,
            new_pin=new_pin,
            band_half=band_half,
            check_at_ms=tick,
            current_sample_available=sample_avail,
            pin_price_changed=pin_changed,
            same_measure=False,
            pin_eval_mode=pin_eval_mode,
            pin_lineage=pin_lineage,
            pin_age_ms=pin_age_ms,
            pin_computed_at_ms=pin_computed_at_ms,
            pin_qualification_reasons=qual_reasons,
            pin_status=effective_pin_status,
            source_method_comparable=comparable,
            new_neighborhood_events=None,
            note='入场未依赖ARD；以入场L3有效Pin作同口径只读对比，不事后新增ARD承担条件或改写原冻结规则。',
        )
        return dict(facts=current, comparison=comparison)
    except Exception:
        return None


def _scan_check_tick_state(episode):
    """Return (done_ticks, unknown_state) from existing events/check_*.json files.

    `unknown_state[tick]` tracks `(count, latest_available_ms, max_points_len)` so transient
    bar-publish lag retries once after 60s while permanent chart gaps throttle to the 5m grid
    and avoid duplicate CONDITION_UNKNOWN file spam.
    """
    done_ticks: set[int] = set()
    unknown_state: dict[int, tuple[int, int, int]] = {}
    for p in (episode / 'events').glob('check_*.json'):
        ev = optional(p)
        if not isinstance(ev, dict):
            continue
        tick = ev.get('observed_at_ms')
        if not isinstance(tick, int):
            continue
        kind = ev.get('kind')
        if kind in {'CONDITION_TRIGGERED', 'CONDITION_NOT_TRIGGERED'}:
            done_ticks.add(tick)
        elif kind == 'CONDITION_UNKNOWN':
            avail = ev.get('available_at_ms') if isinstance(ev.get('available_at_ms'), int) else (
                ev.get('recorded_at_ms') if isinstance(ev.get('recorded_at_ms'), int) else 0
            )
            pts = ((ev.get('body') or {}).get('path_used') or {}).get('points')
            n_pts = len(pts) if isinstance(pts, list) else 0
            prev = unknown_state.get(tick)
            if prev is None:
                unknown_state[tick] = (1, avail, n_pts)
            else:
                unknown_state[tick] = (prev[0] + 1, max(prev[1], avail), max(prev[2], n_pts))
    return done_ticks, unknown_state


def _tick_retry_due(tick: int, at: int, unknown_state: Mapping[int, tuple[int, int, int]], interval_ms: int) -> bool:
    info = unknown_state.get(tick)
    if info is None:
        return True
    count, last_avail, _max_pts = info
    if (at - last_avail) < dossier.MINUTE:
        return False
    # One quick 60s retry only within the first 3m after tick (transient bar-publish lag).
    if count == 1 and (at - tick) < 3 * dossier.MINUTE:
        return True
    # Thereafter retry strictly on the episode's 5m grid minute (0 extra Deribit calls on non-due minutes).
    step_min = max(5, interval_ms // dossier.MINUTE)
    elapsed_min = ((at - dossier.MINUTE) // dossier.MINUTE) - (tick // dossier.MINUTE)
    return elapsed_min >= step_min and (elapsed_min % step_min) == 0


def _episode_has_unchecked_due_tick(episode, at, *, respect_shadow_exit=True, throttle_unknown=False):
    """Pure local check for whether an episode has at least one matured, due 5m grid tick."""
    if respect_shadow_exit and _episode_has_shadow_exit(episode):
        return False
    frozen = optional(episode / 'condition.json')
    if not isinstance(frozen, dict):
        return False
    contract = frozen.get('contract')
    clock_cfg = frozen.get('check_clock')
    if not isinstance(contract, dict) or not isinstance(clock_cfg, dict):
        return False
    expiry_ms = contract.get('expiry_ms')
    first_at_ms = clock_cfg.get('first_at_ms')
    interval_ms = clock_cfg.get('interval_ms')
    if not (isinstance(expiry_ms, int) and isinstance(first_at_ms, int) and isinstance(interval_ms, int) and interval_ms > 0):
        return False
    limit = min(at - dossier.MINUTE, expiry_ms - 1)
    if limit < first_at_ms:
        return False
    done_ticks, unknown_state = _scan_check_tick_state(episode)
    return any(
        tick not in done_ticks and (not throttle_unknown or _tick_retry_due(tick, at, unknown_state, interval_ms))
        for tick in range(first_at_ms, limit + 1, interval_ms)
    )


def _run_due_checks(d, episode, at, *, index_path=None, check_due=False, archive_root=None,
                    series_rows=None, latest_point=None, respect_shadow_exit=True, throttle_unknown=False):
    """Run due grid condition checks idempotently without duplicating existing ticks."""
    if respect_shadow_exit and _episode_has_shadow_exit(episode):
        return [], None
    if index_path is None and not check_due:
        return None, None
    frozen = optional(episode / 'condition.json')
    if frozen is None:
        return [], None
    if not _episode_has_unchecked_due_tick(
        episode, at, respect_shadow_exit=respect_shadow_exit, throttle_unknown=throttle_unknown
    ):
        return [], None
    if index_path is None:
        try:
            expiry = frozen['contract']['expiry_ms']
            index_path = _merge_index_points(
                archive_root, expiry, at, priority='foreground', allow_retry=True)
            if not index_path['points']:
                return [], 'index_path_unavailable'
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return [], type(exc).__name__
    clock_cfg = frozen['check_clock']
    limit = min(at - dossier.MINUTE, frozen['contract']['expiry_ms'] - 1)
    try:
        # Only check writers share this lock. Review and deal workers use the dossier-root lock.
        with dossier.writer(episode):
            if respect_shadow_exit and _episode_has_shadow_exit(episode):
                return [], None
            done_ticks, unknown_state = _scan_check_tick_state(episode)
            checked_events = []
            need_ard = bool(frozen.get('ard_basis'))
            entry_ms = frozen.get('entry_at_ms')
            raw_pts = index_path.get('points') if isinstance(index_path, dict) else []
            for tick in range(clock_cfg['first_at_ms'], limit + 1, clock_cfg['interval_ms']):
                if tick in done_ticks:
                    continue
                if throttle_unknown and not _tick_retry_due(tick, at, unknown_state, clock_cfg['interval_ms']):
                    continue
                unk_info = unknown_state.get(tick)
                if unk_info is not None and isinstance(entry_ms, int) and isinstance(raw_pts, list):
                    cur_pts_cnt = sum(1 for pt in raw_pts if isinstance(pt, (list, tuple)) and len(pt) == 2 and isinstance(pt[0], int) and entry_ms < pt[0] <= tick)
                    # If a prior CONDITION_UNKNOWN already observed >= cur_pts_cnt points, no missing bar arrived: skip writing duplicate file.
                    if cur_pts_cnt <= unk_info[2]:
                        continue
                ard_state = (
                    _episode_ard_state(
                        frozen, episode, archive_root, index_path, tick,
                        series_rows=series_rows, latest_point=latest_point,
                    )
                    if need_ard else None
                )
                ev = d.check(episode, index_path, tick, available=at,
                             ard=(ard_state['facts'] if need_ard and ard_state and ard_state['comparison'].get('same_measure') else None))
                checked_events.append(dict(event_id=ev['event_id'], kind=ev['kind'], observed_at_ms=tick))
            return checked_events, None
    except BlockingIOError:
        return [], 'condition_checker_already_running'


def check_open(d, archive_root, *, exec_status_path=None):
    """Publish native checks from frozen dossiers without exporting UI data or running reviews."""
    _require_legacy_v21_allowed('check_open')
    at = d.clock()
    mode = exec_contracts.resolve_runtime_exec_mode(exec_status_path=exec_status_path, now_ms=at) or ''
    # A missing coordinator snapshot cannot make an old shadow marker authoritative for a real hand.
    respect_shadow_exit = mode in exec_contracts.SHADOW_MODES
    paths = {}
    rows = []
    for link_file in sorted((d.root / 'dossiers').glob('*/hands/hand_*/tracking/link.json')):
        hand = link_file.parent.parent
        try:
            if (link_file.parent / 'live_settlement.json').is_file():
                continue
            if respect_shadow_exit and (link_file.parent / 'terminal.json').is_file():
                continue
            expected = load(hand / 'expected.json')
            expiry = expected['expiry_ms']
            if at >= expiry:
                continue
            origin = load(link_file)['origin']
            if origin['hand_id'] != hand.name or origin['dossier_id'] != hand.parent.parent.name:
                raise Blocked('condition_check_link_identity_mismatch')
            episode = hand.parent.parent / 'episodes' / dossier.key(origin['dossier_episode_id'])
            if not _episode_has_unchecked_due_tick(
                episode, at, respect_shadow_exit=respect_shadow_exit, throttle_unknown=True
            ):
                rows.append(dict(hand_id=hand.name, checks=[], error=None))
                continue
            if expiry not in paths:
                paths[expiry] = _merge_index_points(
                    archive_root, expiry, at, priority='foreground', allow_retry=True)
            checks, error = _run_due_checks(
                d, episode, at, index_path=paths[expiry], archive_root=archive_root,
                respect_shadow_exit=respect_shadow_exit, throttle_unknown=True)
            rows.append(dict(hand_id=hand.name, checks=checks, error=error))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            rows.append(dict(hand_id=hand.name, checks=[], error=getattr(exc, 'code', type(exc).__name__)))
    return rows


def _call_with_supported_kwargs(fn, *args, **kwargs):
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    return fn(*args, **{k: v for k, v in kwargs.items() if k in params})


def _env_str(name):
    val = os.environ.get(name)
    return val.strip() if isinstance(val, str) and val.strip() else None


def _stream_enabled(cfg):
    if isinstance(cfg, dict) and 'stream' in cfg and cfg['stream'] is not None:
        return bool(cfg['stream'])
    if isinstance(cfg, dict) and cfg.get('transport') is not None:
        return False
    raw = _env_str('ASTRA_PLAYER_STREAM')
    if raw is None:
        return True
    return raw.lower() not in {'0', 'false', 'no', 'off'}


def _llm_settings(llm_config=None):
    cfg = dict(llm_config or {})
    api_key = cfg.get('api_key') or os.environ.get('ASTRA_WORKBENCH_LLM_API_KEY') or os.environ.get('LLM_API_KEY')
    model = cfg.get('model') or os.environ.get('ASTRA_PLAYER_MODEL') or os.environ.get('ASTRA_WORKBENCH_LLM_MODEL') or os.environ.get('LLM_MODEL') or 'deepseek-flash'
    endpoint = cfg.get('endpoint') or os.environ.get('LLM_BASE_URL') or os.environ.get('ASTRA_WORKBENCH_LLM_ENDPOINT')
    is_heavy_model = ('pro' in str(model).lower() or 'reasoner' in str(model).lower())
    default_timeout = 600 if is_heavy_model else 300
    cfg_timeout = cfg.get('timeout_s')
    player_timeout_env = _env_str('ASTRA_PLAYER_TIMEOUT_SEC')
    generic_timeout_env = _env_str('LLM_TIMEOUT_SEC')
    raw_timeout = cfg_timeout if cfg_timeout is not None else (player_timeout_env or generic_timeout_env)
    timeout_s = float(raw_timeout) if raw_timeout is not None else float(default_timeout)
    timeout_explicit = (cfg_timeout is not None) or (player_timeout_env is not None)
    initial_timeout_s = max(timeout_s, 600.0) if (not timeout_explicit and is_heavy_model) else timeout_s
    hold_timeout_env = _env_str('ASTRA_PLAYER_HOLD_TIMEOUT_SEC')
    if cfg_timeout is not None:
        hold_timeout_s = float(cfg_timeout)
    elif hold_timeout_env is not None:
        hold_timeout_s = float(hold_timeout_env)
    elif player_timeout_env is not None:
        hold_timeout_s = timeout_s
    elif is_heavy_model:
        hold_timeout_s = max(timeout_s, 600.0)
    else:
        hold_timeout_s = min(timeout_s, 360.0)
    effort = cfg.get('reasoning_effort') or os.environ.get('ASTRA_PLAYER_REASONING_EFFORT') or os.environ.get('LLM_RECON_EFFORT')
    env_retries = os.environ.get('ASTRA_PLAYER_LLM_RETRIES')
    if 'retries' in cfg and cfg['retries'] is not None:
        retries = int(cfg['retries'])
    elif env_retries is not None and env_retries.strip():
        retries = int(env_retries)
    else:
        retries = 0 if timeout_s >= 300 else 1
    budget = cfg.get('budget')
    if budget is None and cfg.get('transport') is None:
        ledger_path = os.environ.get('ASTRA_PLAYER_USAGE_LEDGER') or os.environ.get('ASTRA_WORKBENCH_USAGE_LEDGER')
        if ledger_path:
            daily_limit = int(
                os.environ.get('ASTRA_PLAYER_DAILY_HTTP_LIMIT')
                or os.environ.get('ASTRA_WORKBENCH_DAILY_HTTP_LIMIT')
                or os.environ.get('LLM_DAILY_HTTP_CAP')
                or signal_llm_review.DEFAULT_DAILY_HTTP_LIMIT
            )
            budget = signal_llm_review.DailyHttpBudget(ledger_path, limit=daily_limit)
    if 'fallback_enabled' in cfg and cfg['fallback_enabled'] is not None:
        fallback_enabled = bool(cfg['fallback_enabled'])
    else:
        fb_env = _env_str('ASTRA_PLAYER_FALLBACK_ENABLED')
        fallback_enabled = bool(fb_env and fb_env.lower() in {'1', 'true', 'yes', 'on'})
    raw_fb_model = cfg.get('fallback_model') or _env_str('ASTRA_PLAYER_FALLBACK_MODEL')
    fallback_model = str(raw_fb_model).strip() if isinstance(raw_fb_model, str) and raw_fb_model.strip() else None
    fallback_endpoint = cfg.get('fallback_endpoint') or _env_str('ASTRA_PLAYER_FALLBACK_ENDPOINT') or endpoint
    fallback_api_key = cfg.get('fallback_api_key') or _env_str('ASTRA_PLAYER_FALLBACK_API_KEY') or api_key
    fallback_effort = cfg.get('fallback_reasoning_effort') or _env_str('ASTRA_PLAYER_FALLBACK_REASONING_EFFORT') or effort
    raw_fb_timeout = (
        cfg.get('fallback_timeout_s')
        if cfg.get('fallback_timeout_s') is not None
        else _env_str('ASTRA_PLAYER_FALLBACK_TIMEOUT_SEC')
    )
    fallback_timeout_explicit = raw_fb_timeout is not None
    if raw_fb_timeout is not None:
        fallback_timeout_s = float(raw_fb_timeout)
    elif cfg_timeout is not None:
        fallback_timeout_s = float(cfg_timeout)
    else:
        fb_heavy = bool(fallback_model and ('pro' in fallback_model.lower() or 'reasoner' in fallback_model.lower()))
        fallback_timeout_s = 600.0 if fb_heavy else 300.0
    raw_sb = (
        cfg.get('service_budget_s')
        if cfg.get('service_budget_s') is not None
        else _env_str('ASTRA_PLAYER_SERVICE_BUDGET_SEC')
    )
    service_budget_s = float(raw_sb) if raw_sb is not None else 810.0
    out = dict(
        api_key=api_key, model=model, endpoint=endpoint, timeout_s=timeout_s,
        initial_timeout_s=initial_timeout_s, hold_timeout_s=hold_timeout_s,
        timeout_explicit=bool(timeout_explicit),
        reasoning_effort=effort, retries=retries, budget=budget, transport=cfg.get('transport'),
        fallback_enabled=fallback_enabled, fallback_model=fallback_model,
        fallback_endpoint=fallback_endpoint, fallback_api_key=fallback_api_key,
        fallback_reasoning_effort=fallback_effort, fallback_timeout_s=fallback_timeout_s,
        fallback_timeout_explicit=fallback_timeout_explicit,
        service_budget_s=service_budget_s,
    )
    if cfg.get('fallback_transport') is not None:
        out['fallback_transport'] = cfg['fallback_transport']
    if cfg.get('service_deadline_mono') is not None:
        out['service_deadline_mono'] = float(cfg['service_deadline_mono'])
    if 'stream' in cfg and cfg['stream'] is not None:
        out['stream'] = bool(cfg['stream'])
    if isinstance(cfg.get('max_initial_attempts'), int) and cfg['max_initial_attempts'] >= 1:
        out['max_initial_attempts'] = cfg['max_initial_attempts']
    return out


def _record_revoke_shadow_action(d, episode, frozen, quote, at, *, review_id):
    """Record SIMULATED_ORDER(BUY_BACK_SHORT) from real short_book asks, else REVOKE_RECORDED_NO_QUOTE."""
    c = frozen['contract']
    quote = quote or {
        'short_buyback_ask_btc': None, 'short_buyback_fee_btc': None,
        'short_buyback_total_btc': None, 'short_quote_asof_ms': None,
        'short_buyback_gaps': ['latest_point_unavailable'],
    }
    gaps = list(quote.get('short_buyback_gaps') or [])
    q_ts = quote.get('short_quote_asof_ms')
    if q_ts is None or not (0 <= at - q_ts <= underwriting.MAX_BOOK_AGE_MS):
        if 'short_quote_stale_at_revoke' not in gaps:
            gaps.append('short_quote_stale_at_revoke')
    ask_btc = quote.get('short_buyback_ask_btc')
    fee_btc = quote.get('short_buyback_fee_btc') or 0.0
    if ask_btc is not None and not gaps:
        body = dict(
            action='BUY_BACK_SHORT',
            instrument=c['short_instrument'],
            long_instrument=c['long_instrument'],
            long_retained=True,
            quantity_btc=c['quantity_btc'],
            cost_btc=ask_btc,
            fee_btc=fee_btc,
            total_cost_btc=quote.get('short_buyback_total_btc') or (ask_btc + fee_btc),
            quoted_at_ms=quote.get('short_quote_asof_ms') or at,
            review_id=review_id,
            simulated=True,
            execution_allowed=False,
            assumption='ask_depth_fill_short_only_hold_long_to_expiry',
        )
        ev_id = dossier.identity('sim_buyback', review_id)
        return d.event(episode, ev_id, 'SIMULATED_ORDER', body, observed=quote.get('short_quote_asof_ms') or at, available=at)
    body = dict(
        action='REVOKE_RECORDED_NO_QUOTE',
        revoked_at_ms=at,
        short_instrument=c['short_instrument'],
        long_instrument=c['long_instrument'],
        long_retained=True,
        quote_gap_reasons=gaps or ['short_buyback_quote_unavailable'],
        review_id=review_id,
        simulated=True,
        execution_allowed=False,
    )
    ev_id = dossier.identity('revoke_no_quote', review_id)
    return d.event(episode, ev_id, 'SHADOW_ACTION', body, observed=at, available=at)


def _is_verified_revoke(record):
    """Return True iff a review decision or AI_REVOKE event represents a verified revoke (positive check)."""
    if not isinstance(record, dict):
        return False
    body = record.get('body') if isinstance(record.get('body'), dict) else record
    is_revoke = (record.get('kind') == 'AI_REVOKE') or (body.get('verdict') == 'REVOKE')
    if not is_revoke:
        return False
    if (body.get('protocol_status') == 'DISCRETIONARY_REVOKE_UNVERIFIED'
            or body.get('shadow_action') == 'REVOKE_UNVERIFIED_ATTRIBUTION'
            or body.get('discretionary_revoke_attribution') == 'UNVERIFIED'):
        return False
    auth = body.get('revoke_authorization')
    if isinstance(auth, dict) and auth.get('authorized') is not True:
        return False
    act = body.get('shadow_action')
    if act is not None and act not in {'REVOKE_ALIGNED', 'REVOKE_DISCRETIONARY', 'REVOKE_PRE_ES_ENTRY'}:
        return False
    return True


def _can_auto_shadow_exit(link_record, episode_meta, decision):
    """Strictly allow automatic SHADOW_EXITED transition only for verified shadow revokes."""
    if not _is_verified_revoke(decision):
        return False
    body = decision.get('body') if isinstance(decision.get('body'), dict) else decision
    if decision.get('status') not in (None, 'VALID') or body.get('status') not in (None, 'VALID'):
        return False
    if not (isinstance(link_record, dict) and link_record.get('execution_allowed') is False):
        return False
    if not (isinstance(episode_meta, dict)
            and episode_meta.get('mode') == 'SHADOW_DECISION'
            and episode_meta.get('actual_execution') is None):
        return False
    return True


def has_verified_shadow_revoke(hand):
    """Return True iff the shadow hand has a verified AI REVOKE within strict shadow boundaries."""
    link_record = optional(hand / 'tracking' / 'link.json')
    if not isinstance(link_record, dict):
        return False
    ep_id = (link_record.get('origin') or {}).get('dossier_episode_id')
    if not ep_id:
        return False
    ep_dir = hand.parent.parent / 'episodes' / dossier.key(ep_id)
    if not ep_dir.is_dir():
        return False
    episode_meta = optional(ep_dir / 'episode.json')
    prior_reviews, _ = _load_prior_reviews_and_context(ep_dir)
    for rev in reversed(prior_reviews):
        if _can_auto_shadow_exit(link_record, episode_meta, rev):
            return True
    if (ep_dir / 'events').is_dir():
        ev_items = []
        for p in (ep_dir / 'events').glob('ai_rev_*.json'):
            ev = optional(p)
            if isinstance(ev, dict):
                ev_items.append(ev)
        ev_items.sort(key=lambda e: (e.get('recorded_at_ms') or 0, str(e.get('event_id') or '')), reverse=True)
        for ev in ev_items:
            if _can_auto_shadow_exit(link_record, episode_meta, ev):
                return True
    return False


def _episode_has_shadow_exit(episode, link_record=None):
    """Return True if the episode has SHADOW_EXITED or an active verified shadow revoke."""
    if episode is None or not episode.is_dir():
        return False
    events_dir = episode / 'events'
    if events_dir.is_dir():
        for p in events_dir.glob('*.json'):
            ev = optional(p)
            if isinstance(ev, dict) and ev.get('kind') == 'SHADOW_EXITED':
                return True
    ep_meta = optional(episode / 'episode.json')
    if not isinstance(ep_meta, dict):
        return False
    if link_record is None and ep_meta.get('hand_id'):
        try:
            hand_link = episode.parent.parent / 'hands' / dossier.key(ep_meta['hand_id']) / 'tracking' / 'link.json'
            link_record = optional(hand_link)
        except ValueError:
            link_record = None
    if not (ep_meta.get('mode') == 'SHADOW_DECISION'
            and ep_meta.get('actual_execution') is None
            and isinstance(link_record, dict)
            and link_record.get('execution_allowed') is False):
        return False
    if events_dir.is_dir():
        for p in events_dir.glob('*.json'):
            ev = optional(p)
            if isinstance(ev, dict) and ev.get('kind') == 'AI_REVOKE' and _is_verified_revoke(ev):
                return True
    reviews_dir = episode / 'reviews'
    if reviews_dir.is_dir():
        for p in reviews_dir.glob('rev_*/decision.json'):
            dec = optional(p)
            if isinstance(dec, dict) and dec.get('status') in (None, 'VALID') and _is_verified_revoke(dec):
                return True
    return False


def _compact_close_quote_dict(close_q):
    if not isinstance(close_q, dict):
        return None
    out = {
        'kind': close_q.get('kind'),
        'side': close_q.get('side'),
        'short_buy_btc': close_q.get('short_buy_btc'),
        'long_sale_btc': close_q.get('long_sale_btc'),
        'debit_btc': close_q.get('debit_btc'),
        'close_debit_btc': close_q.get('debit_btc'),
        'close_fee_btc': close_q.get('close_fee_btc'),
        'close_fee_basis': close_q.get('close_fee_basis'),
        'net_debit_after_close_fee_btc': close_q.get('net_debit_after_close_fee_btc'),
        'available_depth_btc': close_q.get('available_depth_btc'),
        'exchange_times_ms': close_q.get('exchange_times_ms'),
        'valuation_ts_ms': close_q.get('valuation_ts_ms'),
        'gap_reasons': list(close_q.get('gap_reasons') or []),
    }
    if isinstance(close_q.get('upper_bound'), dict):
        out['upper_bound'] = close_q['upper_bound']
    return out


def build_shadow_exit_snapshot(
    frozen,
    link_record,
    decision,
    *,
    revoke_at_ms,
    quote_pt=None,
    t0_point=None,
    series_rows=None,
    saved_revoke_quote=None,
    review_snapshot=None,
    historical_compat=False,
):
    """Freeze an immutable 3-tier shadow exit snapshot at revoke_at_ms without post-revoke hindsight."""
    contract_src = dict((frozen or {}).get('contract') or {})
    contract = {
        k: contract_src.get(k)
        for k in (*CONTRACT_FIELDS, 'short_strike_usd', 'long_strike_usd', 'width_usd')
        if k in contract_src
    }
    contract['contract_multiplier'] = 1.0
    expiry_ms = contract.get('expiry_ms')
    quantity = locked_compare._number(contract.get('quantity_btc'))
    revoke_ts = int(revoke_at_ms)

    t0 = (link_record or {}).get('t0') or {}
    economy = t0.get('economy') or {}
    t0_snap = locked_compare._point_snapshot(t0_point) if isinstance(t0_point, dict) else {}
    t0_econ = t0_snap.get('economics') or {}
    t0_quote = (t0_snap.get('market') or {}).get('quote') or {}

    entry_visible_credit_btc = locked_compare._number(economy.get('visible_credit_btc'))
    if entry_visible_credit_btc is None:
        entry_visible_credit_btc = (
            locked_compare._number(t0_econ.get('visible_credit_btc'))
            or locked_compare._number(t0_quote.get('credit_btc'))
        )
    entry_fee_btc = locked_compare._number(economy.get('theoretical_two_leg_fee_btc'))
    if entry_fee_btc is None:
        entry_fee_btc = locked_compare._number(t0_econ.get('theoretical_two_leg_fee_btc'))
    entry_after_fee_btc = locked_compare._number(economy.get('net_credit_after_entry_fee_btc'))
    if entry_after_fee_btc is None:
        entry_after_fee_btc = locked_compare._number(t0_econ.get('net_credit_after_entry_fee_btc'))
        if entry_after_fee_btc is None and entry_visible_credit_btc is not None and entry_fee_btc is not None:
            entry_after_fee_btc = entry_visible_credit_btc - entry_fee_btc
    entry_short_btc = locked_compare._number(economy.get('short_premium_btc'))
    if entry_short_btc is None:
        entry_short_btc = (
            locked_compare._number(t0_econ.get('short_premium_btc'))
            or locked_compare._number(t0_quote.get('short_sale_btc'))
        )
    entry_long_btc = locked_compare._number(economy.get('long_premium_btc'))
    if entry_long_btc is None:
        entry_long_btc = (
            locked_compare._number(t0_econ.get('long_premium_btc'))
            or locked_compare._number(t0_quote.get('long_purchase_btc'))
        )
    entry_spot_usd = (
        locked_compare._number(economy.get('valuation_spot_usd'))
        or locked_compare._number(t0.get('index_usd'))
        or locked_compare._number(t0_econ.get('valuation_spot_usd'))
        or locked_compare._number((t0_snap.get('market') or {}).get('reference_price_usd'))
    )

    quote_snap = locked_compare._point_snapshot(quote_pt) if isinstance(quote_pt, dict) else {}
    rev_spot = locked_compare._number((review_snapshot or {}).get('spot_usd'))
    exit_spot_usd = (locked_compare._spot(quote_snap) if quote_snap else None) or rev_spot

    close_q = None
    marks = {'short': None, 'long': None}
    mark_asof_ms = None
    gap_reasons = []
    valuation_tier = 'UNPRICED'
    exit_pnl_btc = None
    exit_pnl_usd = None
    indicative_exit_pnl_btc = None
    indicative_exit_pnl_usd = None

    before_expiry = (expiry_ms is None) or (revoke_ts < int(expiry_ms))
    if not before_expiry:
        gap_reasons.append('revoked_at_or_after_expiry')
    if quantity is None or quantity <= 0:
        gap_reasons.append('quantity_invalid_or_missing')

    if isinstance(quote_pt, dict) and before_expiry and quantity is not None and quantity > 0:
        close_q = locked_compare._close_quote(quote_pt)
        raw_market = (((quote_pt.get('packet') or {}).get('raw_payload') or {}).get('market') or {})
        short_book = raw_market.get('short_book') if isinstance(raw_market.get('short_book'), dict) else {}
        long_book = raw_market.get('long_book') if isinstance(raw_market.get('long_book'), dict) else {}
        short_ts = locked_compare._int(short_book.get('timestamp'))
        if short_ts is None:
            short_ts = locked_compare._int((close_q.get('exchange_times_ms') or {}).get('short'))
        long_ts = locked_compare._int(long_book.get('timestamp'))
        if long_ts is None:
            long_ts = locked_compare._int((close_q.get('exchange_times_ms') or {}).get('long'))

        short_fresh = short_ts is not None and 0 <= revoke_ts - short_ts <= underwriting.MAX_BOOK_AGE_MS
        long_fresh = long_ts is not None and 0 <= revoke_ts - long_ts <= underwriting.MAX_BOOK_AGE_MS
        skew_ok = (short_ts is not None and long_ts is not None
                   and abs(short_ts - long_ts) <= underwriting.MAX_BOOK_SKEW_MS)

        debit_btc = locked_compare._number(close_q.get('debit_btc'))
        close_fee_btc = locked_compare._number(close_q.get('close_fee_btc'))

        if (not close_q.get('gap_reasons')
                and debit_btc is not None
                and close_fee_btc is not None
                and short_fresh
                and long_fresh
                and skew_ok
                and entry_after_fee_btc is not None):
            valuation_tier = 'EXECUTABLE_TWO_LEG_QUOTE'
            exit_pnl_btc = round(entry_after_fee_btc - debit_btc - close_fee_btc, 8)
            if exit_spot_usd is not None:
                exit_pnl_usd = round(exit_pnl_btc * exit_spot_usd, 2)
        else:
            gap_reasons.extend(list(close_q.get('gap_reasons') or []))
            if not long_book:
                gap_reasons.append('long_leg_quote_missing_at_revoke')
            if not short_fresh:
                gap_reasons.append('short_quote_stale_at_revoke')
            if not long_fresh:
                gap_reasons.append('long_quote_stale_at_revoke')
            if short_ts is not None and long_ts is not None and not skew_ok:
                gap_reasons.append('leg_book_time_skew')
            if entry_after_fee_btc is None:
                gap_reasons.append('entry_after_fee_missing')

            marks = locked_compare._leg_marks(quote_pt)
            mark_asof_ms = locked_compare._point_asof(quote_pt, quote_snap) or locked_compare._point_recorded(quote_pt)
            mark_fresh = mark_asof_ms is not None and 0 <= revoke_ts - mark_asof_ms <= INDICATIVE_MARK_MAX_AGE_MS
            if marks['short'] is not None and marks['long'] is not None and mark_fresh:
                ind_val = None
                if isinstance(t0_point, dict):
                    flt = locked_compare.floating_pnl(quote_pt, t0_point)
                    ind_val = locked_compare._number(flt.get('float_pnl_btc'))
                if ind_val is None and entry_short_btc is not None and entry_long_btc is not None:
                    ind_val = (entry_short_btc - entry_long_btc) - (marks['short'] - marks['long']) * quantity
                if ind_val is None and entry_visible_credit_btc is not None:
                    ind_val = entry_visible_credit_btc - (marks['short'] - marks['long']) * quantity
                if ind_val is not None:
                    valuation_tier = 'INDICATIVE_MARK_ONLY'
                    indicative_exit_pnl_btc = round(float(ind_val), 8)
                    if exit_spot_usd is not None:
                        indicative_exit_pnl_usd = round(indicative_exit_pnl_btc * exit_spot_usd, 2)
                else:
                    gap_reasons.append('entry_credit_missing_for_mark')
            else:
                if marks['short'] is None or marks['long'] is None:
                    gap_reasons.append('leg_mark_missing')
                else:
                    gap_reasons.append('indicative_mark_stale_at_revoke')
    else:
        if quote_pt is None:
            gap_reasons.append('quote_point_missing_at_revoke')
        saved_gaps = ((saved_revoke_quote or {}).get('quote') or {}).get('short_buyback_gaps')
        if isinstance(saved_gaps, list):
            gap_reasons.extend(str(g) for g in saved_gaps if g)
        if historical_compat and quote_pt is None and (saved_revoke_quote or {}).get('quote'):
            gap_reasons.append('long_leg_quote_missing_at_revoke')

    # Strictly as-of pre-revoke series lookup (never include any row with row_asof > revoke_ts)
    last_indicative_reference = None
    best_asof = None
    best_metrics = None
    for row in series_rows or ():
        if not isinstance(row, dict):
            continue
        m = row.get('metrics') if isinstance(row.get('metrics'), dict) else row
        row_asof = (
            locked_compare._int(m.get('asof_ms'))
            or locked_compare._int(row.get('asof_ms'))
            or locked_compare._int(row.get('recorded_at_ms'))
        )
        if row_asof is None or not (0 <= revoke_ts - row_asof <= PRE_REVOKE_REF_MAX_AGE_MS):
            continue
        has_float = locked_compare._number(m.get('float_pnl_btc')) is not None
        has_marks = (locked_compare._number(m.get('short_mark_btc')) is not None
                     and locked_compare._number(m.get('long_mark_btc')) is not None)
        if not (has_float or has_marks):
            continue
        if best_asof is None or row_asof >= best_asof:
            best_asof = row_asof
            best_metrics = m
    if best_asof is not None and best_metrics is not None:
        last_indicative_reference = dict(
            asof_ms=best_asof,
            age_ms=revoke_ts - best_asof,
            float_pnl_btc=locked_compare._number(best_metrics.get('float_pnl_btc')),
            short_mark_btc=locked_compare._number(best_metrics.get('short_mark_btc')),
            long_mark_btc=locked_compare._number(best_metrics.get('long_mark_btc')),
            spot_usd=locked_compare._number(best_metrics.get('spot_usd')),
            basis='pre_revoke_asof_series_reference_not_exit_fill',
        )

    short_buyback_ref = (saved_revoke_quote or {}).get('quote')
    if short_buyback_ref is None and isinstance(quote_pt, dict):
        short_buyback_ref = locked_compare.short_buyback_quote(quote_pt)

    dec_body = decision.get('body') if isinstance(decision, dict) and isinstance(decision.get('body'), dict) else (decision or {})
    compact_cq = _compact_close_quote_dict(close_q)
    core = dict(
        schema=SHADOW_EXIT_SCHEMA,
        exit_state='SHADOW_EXITED',
        terminal=True,
        exit_terminal=True,
        active_monitoring_stopped=True,
        exit_reason='AI_REVOKE',
        simulated=True,
        execution_allowed=False,
        actual_execution=None,
        actual_trade_pnl_recorded=False,
        historical_compat=bool(historical_compat),
        historical_compat_closure=bool(historical_compat),
        review_id=dec_body.get('review_id'),
        shadow_exit_at_ms=revoke_ts,
        valuation_tier=valuation_tier,
        contract=contract,
        spot_usd=exit_spot_usd,
        entry=dict(
            visible_credit_btc=entry_visible_credit_btc,
            entry_fee_btc=entry_fee_btc,
            net_credit_after_entry_fee_btc=entry_after_fee_btc,
            short_premium_btc=entry_short_btc,
            long_premium_btc=entry_long_btc,
            spot_usd=entry_spot_usd,
        ),
        close_quote=compact_cq,
        exit_quote=compact_cq,
        short_buyback_quote=short_buyback_ref,
        exit_pnl_btc=exit_pnl_btc,
        exit_pnl_usd=exit_pnl_usd,
        indicative_exit_pnl_btc=indicative_exit_pnl_btc,
        indicative_exit_pnl_usd=indicative_exit_pnl_usd,
        indicative_marks=(
            dict(short_mark_btc=marks['short'], long_mark_btc=marks['long'], asof_ms=mark_asof_ms)
            if (marks['short'] is not None and marks['long'] is not None)
            else None
        ),
        quote_gap_reasons=[] if valuation_tier == 'EXECUTABLE_TWO_LEG_QUOTE' else sorted(set(gap_reasons)),
        last_indicative_reference=last_indicative_reference,
        source_decision_review_id=dec_body.get('review_id'),
        source_decision_protocol_status=dec_body.get('protocol_status'),
        source_decision_shadow_action=dec_body.get('shadow_action'),
        source_decision_raw_sha256=dec_body.get('raw_sha256'),
        source_input_sha256=dec_body.get('input_sha256'),
    )
    core['snapshot_sha256'] = dossier.sha(dossier.encode(core))
    return core


def _ensure_shadow_exit_terminal(
    d,
    hand,
    episode,
    frozen,
    link_record,
    decision,
    *,
    service=None,
    series_rows=None,
    review_snapshot=None,
    historical_compat=False,
    live_execution_active=False,
):
    """Idempotently emit immutable SHADOW_EXITED event + tracking/shadow_exit.json and stop native tracker."""
    episode_meta = optional(episode / 'episode.json')
    if not _can_auto_shadow_exit(link_record, episode_meta, decision):
        return None
    review_id = dossier.key(decision['review_id'])
    sx_ev_id = dossier.identity('shadow_exit', review_id)
    ev_path = episode / 'events' / f'{sx_ev_id}.json'
    tracking_sx_path = hand / 'tracking' / 'shadow_exit.json'
    with _short_writer(d):
        existing_ev = optional(ev_path)
        existing_tracking_sx = optional(tracking_sx_path)
        if isinstance(existing_ev, dict) and isinstance(existing_ev.get('body'), dict):
            snapshot = existing_ev['body']
        else:
            saved = optional(episode / 'reviews' / review_id / 'revoke_quote.json') or {}
            saved_snap = saved.get('shadow_exit_snapshot')
            if (isinstance(saved_snap, dict)
                    and saved_snap.get('review_id') == review_id
                    and saved_snap.get('snapshot_sha256')):
                snapshot = saved_snap
            else:
                revoke_at_ms = (
                    saved.get('captured_at_ms')
                    or decision.get('decided_at_ms')
                    or decision.get('recorded_at_ms')
                    or d.clock()
                )
                t0_point = optional(hand / 'tracking' / 't0' / 'point.json')
                rev_snap = review_snapshot or optional(episode / 'reviews' / review_id / 'review_snapshot.json')
                snapshot = build_shadow_exit_snapshot(
                    frozen,
                    link_record,
                    decision,
                    revoke_at_ms=revoke_at_ms,
                    quote_pt=None,
                    t0_point=t0_point,
                    series_rows=series_rows,
                    saved_revoke_quote=saved,
                    review_snapshot=rev_snap,
                    historical_compat=historical_compat,
                )
            obs_at = int(snapshot['shadow_exit_at_ms'])
            avail_at = max(obs_at, d.clock())
            d.event(
                episode,
                sx_ev_id,
                'SHADOW_EXITED',
                snapshot,
                observed=obs_at,
                available=avail_at,
            )
        if isinstance(existing_tracking_sx, dict) and isinstance(existing_tracking_sx.get('snapshot'), dict):
            tracking_rec = dict(existing_tracking_sx)
        else:
            tracking_rec = dict(
                schema='shadow_exit_tracking@1',
                exit_state='SHADOW_EXITED',
                exit_terminal=True,
                execution_allowed=False,
                dossier_id=hand.parent.parent.name,
                hand_id=hand.name,
                dossier_episode_id=episode.name,
                tracker_episode_id=((link_record.get('t0') or {}).get('tracker_episode_id')),
                review_id=review_id,
                event_id=sx_ev_id,
                valuation_tier=snapshot.get('valuation_tier'),
                shadow_exit_at_ms=snapshot.get('shadow_exit_at_ms'),
                snapshot_sha256=snapshot.get('snapshot_sha256'),
                tracker_stopped=False,
                tracker_stopped_at_ms=None,
                snapshot=snapshot,
            )
            dossier.write(tracking_sx_path, dossier.encode(tracking_rec), replace=False)

    if service is not None and not tracking_rec.get('tracker_stopped') and not live_execution_active:
        try:
            stop_res = service('stop', dict(dossier_id=hand.parent.parent.name, hand_id=hand.name))
        except Exception:
            stop_res = None
        if isinstance(stop_res, dict) and (
            stop_res.get('state') == 'SHADOW_STOPPED'
            or ((stop_res.get('episode') or {}).get('status') in {'stopped', 'expired'})
        ):
            with _short_writer(d):
                cur_rec = optional(tracking_sx_path)
                base_rec = dict(cur_rec) if isinstance(cur_rec, dict) else dict(tracking_rec)
                if not base_rec.get('tracker_stopped'):
                    base_rec['tracker_stopped'] = True
                    base_rec['tracker_stopped_at_ms'] = d.clock()
                    dossier.write(tracking_sx_path, dossier.encode(base_rec), replace=True)
                tracking_rec = base_rec
    return tracking_rec


def reconcile_historical_shadow_exit(d, hand, *, service=None, series_rows=None):
    """Idempotently seal SHADOW_EXITED & tracking/shadow_exit.json for historical verified revokes."""
    root = hand / 'tracking'
    link_record = optional(root / 'link.json')
    if not isinstance(link_record, dict):
        raise Blocked('tracking_link_missing')
    ep_id = (link_record.get('origin') or {}).get('dossier_episode_id')
    if not ep_id:
        raise Blocked('dossier_episode_identity_mismatch')
    episode = hand.parent.parent / 'episodes' / dossier.key(ep_id)
    episode_meta = optional(episode / 'episode.json')
    frozen = load(episode / 'condition.json')
    prior_reviews, _ = _load_prior_reviews_and_context(episode)
    verified_revoke = next((r for r in reversed(prior_reviews) if _is_verified_revoke(r)), None)
    if verified_revoke is None and (episode / 'events').is_dir():
        rev_evs = []
        for p in (episode / 'events').glob('ai_rev_*.json'):
            ev = optional(p)
            if isinstance(ev, dict) and _is_verified_revoke(ev):
                rev_evs.append(ev)
        rev_evs.sort(key=lambda e: (e.get('recorded_at_ms') or 0, str(e.get('event_id') or '')))
        if rev_evs:
            ev = rev_evs[-1]
            b = ev.get('body') or {}
            verified_revoke = dict(
                b,
                status='VALID',
                verdict='REVOKE',
                requested_at_ms=ev.get('observed_at_ms'),
                decided_at_ms=ev.get('decided_at_ms') or ev.get('available_at_ms') or ev.get('recorded_at_ms'),
                recorded_at_ms=ev.get('recorded_at_ms'),
            )
    if verified_revoke is None or not _can_auto_shadow_exit(link_record, episode_meta, verified_revoke):
        return dict(
            state='NO_VERIFIED_SHADOW_REVOKE',
            dossier_id=hand.parent.parent.name,
            hand_id=hand.name,
            reconciled=False,
        )
    if series_rows is None:
        terminal = optional(root / 'terminal.json')
        if isinstance(terminal, dict) and terminal.get('export_id'):
            traj = optional(root / 'exports' / dossier.key(terminal['export_id']) / 'trajectory.json')
            if isinstance(traj, dict) and isinstance(traj.get('points'), list):
                series_rows = traj['points']
        if series_rows is None and service is not None:
            try:
                exported = service('export', dict(dossier_id=hand.parent.parent.name, hand_id=hand.name))
                if isinstance(exported, dict) and isinstance(exported.get('points'), list):
                    series_rows = exported['points']
            except Exception:
                pass
    with _short_writer(d):
        _resume_revoke_action(d, episode, frozen, verified_revoke)
    sx_rec = _ensure_shadow_exit_terminal(
        d,
        hand,
        episode,
        frozen,
        link_record,
        verified_revoke,
        service=service,
        series_rows=series_rows,
        historical_compat=True,
    )
    snap = (sx_rec or {}).get('snapshot') or {}
    return dict(
        state='SHADOW_EXITED',
        dossier_id=hand.parent.parent.name,
        hand_id=hand.name,
        dossier_episode_id=episode.name,
        review_id=verified_revoke.get('review_id'),
        valuation_tier=snap.get('valuation_tier'),
        tracker_stopped=bool((sx_rec or {}).get('tracker_stopped')),
        snapshot_sha256=(sx_rec or {}).get('snapshot_sha256'),
        historical_compat=bool(snap.get('historical_compat')),
        reconciled=True,
    )


def _record_review_event(d, episode, decision):
    review_id = decision['review_id']
    event_id = dossier.identity('ai_rev', review_id)
    previous = optional(episode / 'events' / f'{event_id}.json')
    if previous is not None:
        return previous
    verdict = decision['verdict']
    kind = 'AI_HOLD' if verdict == 'HOLD' else 'AI_REVOKE' if verdict == 'REVOKE' else 'AI_HOLD_UNKNOWN'
    body = {k: decision.get(k) for k in (
        'review_id', 'verdict', 'ai_management_verdict', 'mechanical_condition_state',
        'protocol_status', 'shadow_action', 'trigger_categories', 'affected_conditions',
        'discretionary_mapped_condition_ids', 'discretionary_revoke_attribution',
        'condition_id_mapping_status', 'revoke_authorization', 'public_reply', 'model',
        'reasoning_effort', 'usage', 'input_sha256', 'raw_sha256') if decision.get(k) is not None or k in (
        'review_id', 'verdict', 'ai_management_verdict', 'mechanical_condition_state',
        'protocol_status', 'shadow_action', 'trigger_categories', 'affected_conditions',
        'discretionary_mapped_condition_ids', 'discretionary_revoke_attribution',
        'condition_id_mapping_status', 'public_reply', 'model', 'reasoning_effort',
        'usage', 'input_sha256', 'raw_sha256')}
    if decision.get('review_channel') is not None:
        body['review_channel'] = decision['review_channel']
    if decision.get('new_qualified_data_present') is not None:
        body['new_qualified_data_present'] = decision['new_qualified_data_present']
    body['triggers'] = _compact_triggers(decision.get('triggers'), keys=('category', 'code', 'summary_cn', 'observed_at_ms'))
    decided = decision['decided_at_ms']
    return d.event(episode, event_id, kind, body, observed=decision['requested_at_ms'], available=decided, decided=decided)


def _recover_live_revoke_event(d, episode, decision, scope, frozen, origin, exec_status_path):
    """Replay a committed LIVE intent from its original authorization, only if the event is absent."""
    review_id = dossier.key(decision['review_id'])
    event_path = episode / 'events' / (dossier.identity('ai_rev', review_id) + '.json')
    if event_path.is_file():
        event = load(event_path)
        body = event.get('body') or {}
        if (event.get('kind') != 'AI_REVOKE' or event.get('episode_id') != episode.name
                or body.get('review_id') != review_id
                or body.get('revoke_authorization') != decision.get('revoke_authorization')):
            raise Blocked('committed_revoke_event_mismatch')
        return True

    if scope.get('position_scope') == 'LIVE_UNKNOWN_SCOPE':
        return False
    auth = decision.get('revoke_authorization')
    context_ref = f'reviews/{review_id}/auth_context.json'
    context = optional(episode / context_ref)
    now = d.clock()
    req, decided = decision.get('requested_at_ms'), decision.get('decided_at_ms')
    expiry = frozen['contract']['expiry_ms']
    if (not isinstance(auth, dict) or auth.get('authorized') is not True
            or auth.get('version') != 'live_revoke_auth@1' or auth.get('auth_context_ref') != context_ref
            or not isinstance(context, dict) or context.get('schema') != 'live_auth_context@1'
            or context.get('live_gate_enforced') is not True or context.get('recovery_valid') is not True
            or (type(req) is not int or type(decided) is not int or not 0 < req <= decided <= now < expiry)
            or auth.get('dossier_id') != origin['dossier_id']
            or auth.get('hand_id') != origin['hand_id'] or auth.get('p5_episode_id') != episode.name
            or auth.get('condition_sha256') != origin.get('condition_sha256')):
        return False
    pre_es_scopes = {'PRE_ENTRY_NO_ES', 'PRE_ES_CONFIRMED', 'PRE_ES_INFLIGHT'}
    is_pre_es_halt = auth['scope'] == 'PRE_ES_ENTRY'
    unbound_pre_es = is_pre_es_halt and auth.get('exec_episode_id') is None
    if unbound_pre_es:
        if context.get('position_scope') != 'PRE_ENTRY_NO_ES' or scope['position_scope'] not in pre_es_scopes:
            return False
    elif auth.get('exec_episode_id') != scope.get('exec_episode_id'):
        return False
    keys = ('review_id', 'dossier_id', 'hand_id', 'p5_episode_id', 'exec_episode_id',
            'input_sha256', 'condition_sha256', 'auth_context_ref', 'requested_at_ms', 'evidence_cutoff_ms')
    if (any(context.get(k) != auth.get(k) for k in keys)
            or context.get('requested_at_ms') != req
            or context.get('short_instrument') != frozen['contract']['short_instrument']
            or type(context.get('evidence_cutoff_ms')) is not int or context['evidence_cutoff_ms'] > req):
        return False
    if auth['scope'] == 'POST_ES_POSITION':
        touch, anchor = context.get('touch_evaluation'), context.get('es_fill_anchor')
        if (context.get('position_scope') != 'POST_ES_POSITION'
                or not isinstance(touch, dict) or not isinstance(anchor, dict)
                or touch.get('status') != auth.get('touch_status') or touch.get('witness_point') != auth.get('touch_witness')
                or anchor.get('first_es_fill_at_ms') != auth.get('es_fill_at_ms')):
            return False
    elif auth['scope'] == 'PRE_ES_ENTRY':
        if context.get('position_scope') not in pre_es_scopes:
            return False
    elif auth['scope'] != 'MECHANICAL_M1' or context.get('program_triggered') is not True:
        return False
    with _short_writer(d):
        # A writer can have waited behind another dossier update. Recheck the live identity at publication.
        now = d.clock()
        if now >= expiry or (unbound_pre_es and now - req > 180_000):
            return False
        fresh_scope = _resolve_real_exec_scope_and_es_anchor(
            exec_status_path, real_execution_context=None, dossier_id=origin['dossier_id'],
            hand_id=origin['hand_id'], p5_episode_id=episode.name,
            short_instrument=frozen['contract']['short_instrument'],
            now_ms=now, cutoff_ms=now, live_gate_enforced=True,
        )
        if is_pre_es_halt and scope['position_scope'] in pre_es_scopes:
            # Admission or ES submission may have advanced the entry phase while the writer was waiting.
            exec_id = scope.get('exec_episode_id')
            if (fresh_scope['position_scope'] not in pre_es_scopes
                    or (exec_id and fresh_scope.get('exec_episode_id') != exec_id)):
                return False
        elif (fresh_scope['position_scope'] != scope['position_scope']
                or fresh_scope.get('exec_episode_id') != scope.get('exec_episode_id')):
            return False
        hand_track = episode.parent.parent / 'hands' / dossier.key(origin['hand_id']) / 'tracking'
        if (hand_track / 'live_settlement.json').is_file():
            return False
        _record_review_event(d, episode, decision)
    return True


def _repair_pre_es_halt_after_fill(d, episode, prior_reviews, scope, frozen, origin, exec_status_path):
    if scope['position_scope'] != 'POST_ES_POSITION':
        return
    for decision in reversed(prior_reviews):
        auth = decision.get('revoke_authorization')
        if (isinstance(auth, dict) and auth.get('scope') == 'PRE_ES_ENTRY'
                and _is_active_position_revoke(
                    decision, post_es=True, live_gate_enforced=True, episode=episode,
                    origin=origin, scope=scope, now_ms=d.clock(), allow_pre_es_halt=True,
                )
                and _recover_live_revoke_event(d, episode, decision, scope, frozen, origin, exec_status_path)):
            return


def _resume_revoke_action(d, episode, frozen, decision):
    rev_id = dossier.key(decision['review_id'])
    for event_file in (episode / 'events').glob('*.json'):
        event = load(event_file)
        if (event['kind'] in {'SIMULATED_ORDER', 'SHADOW_ACTION'}
                and event['body'].get('review_id') == rev_id):
            return event
    rev_dir = episode / 'reviews' / rev_id
    if decision.get('requested_at_ms') is not None and decision.get('decided_at_ms') is not None:
        _record_review_event(d, episode, decision)
    saved = optional(rev_dir / 'revoke_quote.json') or {}
    at = saved.get('captured_at_ms') or decision['decided_at_ms']
    return _record_revoke_shadow_action(d, episode, frozen, saved.get('quote'), at, review_id=rev_id)


def _load_prior_reviews_and_context(episode):
    """Load prior valid hold reviews chronologically and build `last_review` incremental context."""
    items = []
    if episode is not None and (episode / 'reviews').is_dir():
        for folder in (episode / 'reviews').glob('rev_*'):
            dec = optional(folder / 'decision.json')
            if not isinstance(dec, dict) or dec.get('status') not in (None, 'VALID'):
                continue
            snap = optional(folder / 'review_snapshot.json')
            snap_dict = dict(snap) if isinstance(snap, dict) else {}
            snap_flow_ok = bool(
                isinstance(snap_dict.get('flow_window_basis'), dict)
                and isinstance(snap_dict.get('flow_asof_ms'), int)
                and snap_dict.get('flow_qualification_status') not in ('OBSERVED_UNALIGNED', 'STALE', 'UNKNOWN')
                and snap_dict.get('flow_fast_4h_ready') is not False
            )
            if snap_dict and not snap_flow_ok:
                for fkey in ('flow_asof_ms', 'flow_window_basis', 'flow_direction',
                             'flow_cvd_4h', 'flow_cvd_12h', 'flow_momentum_4h_pct', 'flow_momentum_12h_pct'):
                    snap_dict[fkey] = None
            merged = dict(snap_dict)
            merged.update(dec)
            for key in ('spot_usd', 'short_distance_pct', 'expected_move_usd', 'expected_move_ratio',
                        'flow_asof_ms', 'flow_window_basis', 'flow_direction', 'flow_cvd_4h', 'flow_cvd_12h',
                        'flow_momentum_4h_pct', 'flow_momentum_12h_pct', 'pin',
                        'evidence_asof_ms', 'cutoff_at_ms'):
                if merged.get(key) is None and snap_dict.get(key) is not None:
                    merged[key] = snap_dict[key]
            if not snap_flow_ok:
                for fkey in ('flow_asof_ms', 'flow_window_basis', 'flow_direction',
                             'flow_cvd_4h', 'flow_cvd_12h', 'flow_momentum_4h_pct', 'flow_momentum_12h_pct'):
                    merged[fkey] = None
            sort_ts = dec.get('decided_at_ms') or dec.get('requested_at_ms') or 0
            items.append((sort_ts, str(dec.get('review_id') or folder.name), merged, snap_dict))
    items.sort(key=lambda row: (row[0], row[1]))
    prior_reviews = [{**row[2], 'evidence_snapshot': row[3]} if row[3] else dict(row[2]) for row in items]
    if not items:
        return prior_reviews, None
    _, _, latest_dec, latest_snap = items[-1]
    latest_flow_ok = bool(
        isinstance(latest_snap.get('flow_window_basis'), dict)
        and isinstance(latest_snap.get('flow_asof_ms'), int)
        and latest_snap.get('flow_qualification_status') not in ('OBSERVED_UNALIGNED', 'STALE', 'UNKNOWN')
        and latest_snap.get('flow_fast_4h_ready') is not False
    )
    last_review = dict(
        review_id=latest_dec.get('review_id'),
        reviewed_at_ms=latest_dec.get('decided_at_ms') or latest_dec.get('requested_at_ms'),
        evidence_asof_ms=latest_snap.get('evidence_asof_ms') or latest_snap.get('cutoff_at_ms'),
        review_count=len(prior_reviews),
        verdict=latest_dec.get('verdict'),
        public_reply=latest_dec.get('public_reply'),
        key_facts=list(latest_dec.get('key_facts') or []),
        spot_usd=latest_snap.get('spot_usd'),
        short_distance_pct=latest_snap.get('short_distance_pct'),
        expected_move_usd=latest_snap.get('expected_move_usd'),
        expected_move_ratio=latest_snap.get('expected_move_ratio'),
        flow_asof_ms=latest_snap.get('flow_asof_ms') if latest_flow_ok else None,
        flow_window_basis=latest_snap.get('flow_window_basis') if latest_flow_ok else None,
        flow_qualification_status=latest_snap.get('flow_qualification_status'),
        flow_fast_4h_ready=latest_snap.get('flow_fast_4h_ready'),
        flow_direction=latest_snap.get('flow_direction') if latest_flow_ok else None,
        flow_cvd_4h=latest_snap.get('flow_cvd_4h') if latest_flow_ok else None,
        flow_cvd_12h=latest_snap.get('flow_cvd_12h') if latest_flow_ok else None,
        flow_momentum_4h_pct=latest_snap.get('flow_momentum_4h_pct') if latest_flow_ok else None,
        flow_momentum_12h_pct=latest_snap.get('flow_momentum_12h_pct') if latest_flow_ok else None,
        pin=latest_snap.get('pin'),
        mechanical_condition_state=latest_snap.get('mechanical_condition_state') or latest_dec.get('mechanical_condition_state'),
    )
    return prior_reviews, last_review


def _normalize_skip_info(raw_skip, at):
    if isinstance(raw_skip, dict):
        reason = str(raw_skip.get('reason') or raw_skip.get('code') or '').strip().upper()
        if not reason or reason in {'NO_TRIGGER', 'NONE'}:
            return None
        out = dict(raw_skip)
        out['reason'] = reason
        if not out.get('summary_cn') and out.get('reason_cn'):
            out['summary_cn'] = out['reason_cn']
        if not isinstance(out.get('at_ms'), int):
            out['at_ms'] = at
        return out
    if isinstance(raw_skip, str):
        reason = raw_skip.strip().upper()
        if not reason or reason in {'NO_TRIGGER', 'NONE'}:
            return None
        return dict(reason=reason, at_ms=at)
    return None


_ROUTINE_IDLE_SKIP_CODES = frozenset({'NO_TRIGGER', 'NONE', 'COALESCED'})
_MEANINGFUL_SKIP_CODES = frozenset({
    'COOLDOWN', 'BELOW_MATERIALITY', 'DUPLICATE_EVENT', 'BUDGET_DEFERRED',
    'DATA_UNVERIFIED', 'NO_NEW_EVIDENCE', 'BACKOFF',
})


def _resolve_hold_flow_qualification(latest_m, latest_pt, at):
    """Resolve current spot flow qualification and readiness strictly as-of `at`."""
    basis = latest_m.get('flow_window_basis')
    flow_asof = latest_m.get('flow_asof_ms')
    flow_ready = latest_m.get('flow_ready')
    fast_ready = latest_m.get('flow_fast_4h_ready')
    basis_ok = (
        isinstance(basis, dict)
        and evidence_qual.is_valid_provenance_token(basis.get('source'))
        and evidence_qual.is_valid_provenance_token(basis.get('symbol'))
        and isinstance(basis.get('start_ms'), int)
        and not isinstance(basis.get('start_ms'), bool)
        and isinstance(flow_asof, int)
        and not isinstance(flow_asof, bool)
        and 0 < basis['start_ms'] <= flow_asof
    )
    raw_q = None
    if isinstance(latest_pt, dict):
        snap = (
            (latest_pt.get('candidate') or {}).get('snapshot')
            or (latest_pt.get('packet') or {}).get('snapshot')
            or {}
        )
        vp = ((snap.get('fact_context') or {}).get('market_facts') or {}).get('volume_price') if isinstance(snap, dict) else None
        if isinstance(vp, dict) and isinstance(vp.get('micro_flow'), dict):
            fast_raw = vp['micro_flow'].get('fast_4h')
            if fast_ready is None and isinstance(fast_raw, dict) and 'data_ready' in fast_raw:
                fast_ready = fast_raw.get('data_ready')
            if latest_m.get('flow_qualification_status') is None:
                raw_q = evidence_qual.qualify_spot_window(
                    fast_raw,
                    cutoff_ms=at,
                    max_age_ms=60 * 60_000,
                    extra_scopes=(vp, vp['micro_flow']),
                    window_name='fast_4h',
                )

    reasons = list(latest_m.get('flow_qualification_reasons') or [])
    status = latest_m.get('flow_qualification_status')
    if status is None and raw_q is not None and (not basis_ok or raw_q.get('status') != evidence_qual.QUAL_ALIGNED):
        status = raw_q.get('status')
        if not reasons:
            reasons = list(raw_q.get('reason_codes') or [])
    if status is None:
        if flow_ready is False or fast_ready is False:
            status = evidence_qual.QUAL_UNKNOWN
            if not reasons:
                reasons = ['fast_4h_not_ready' if fast_ready is False else 'flow_not_ready']
        elif isinstance(flow_asof, int) and not isinstance(flow_asof, bool) and flow_asof > at:
            status = evidence_qual.QUAL_UNKNOWN
            if not reasons:
                reasons = ['future_clock_excluded']
        elif not basis_ok:
            status = (
                evidence_qual.QUAL_UNALIGNED
                if (flow_ready is True or latest_m.get('flow_cvd_4h') is not None)
                else evidence_qual.QUAL_UNKNOWN
            )
            if not reasons:
                reasons = ['missing_or_unaligned_flow_window_basis']
        elif at - flow_asof > 60 * 60_000:
            status = evidence_qual.QUAL_STALE
            if not reasons:
                reasons = ['flow_stale']
        else:
            status = evidence_qual.QUAL_ALIGNED
    elif status == evidence_qual.QUAL_ALIGNED:
        if flow_ready is False or fast_ready is False:
            status = evidence_qual.QUAL_UNKNOWN
            reasons = list(dict.fromkeys([*reasons, 'fast_4h_not_ready']))
        elif isinstance(flow_asof, int) and not isinstance(flow_asof, bool) and flow_asof > at:
            status = evidence_qual.QUAL_UNKNOWN
            reasons = list(dict.fromkeys([*reasons, 'future_clock_excluded']))
        elif not basis_ok:
            status = evidence_qual.QUAL_UNALIGNED
            reasons = list(dict.fromkeys([*reasons, 'missing_or_unaligned_flow_window_basis']))
        elif at - flow_asof > 60 * 60_000:
            status = evidence_qual.QUAL_STALE
            reasons = list(dict.fromkeys([*reasons, 'flow_stale']))

    cap_map = {
        evidence_qual.QUAL_ALIGNED: evidence_qual.CAP_ACTIVE,
        evidence_qual.QUAL_UNALIGNED: evidence_qual.CAP_BLIND_UNALIGNED,
        evidence_qual.QUAL_STALE: evidence_qual.CAP_BLIND_STALE,
    }
    cap = cap_map.get(status)
    if cap is None:
        cap = evidence_qual.CAP_WARMING_UP if (fast_ready is False or flow_ready is False) else evidence_qual.CAP_BLIND_MISSING
    spot_qual = {
        'schema': evidence_qual.SCHEMA,
        'channel': 'spot_flow',
        'status': status,
        'capability': cap,
        'reason_codes': reasons,
        'reason': '；'.join(reasons) if reasons else ('ok' if status == evidence_qual.QUAL_ALIGNED else status),
    }
    return basis_ok, fast_ready, status, reasons, spot_qual


def _pin_qual_from_comparison(ard_comparison):
    if not isinstance(ard_comparison, dict):
        return None, None
    mode = ard_comparison.get('pin_eval_mode')
    reasons = list(ard_comparison.get('pin_qualification_reasons') or ())
    if mode in ('same_measure_ard', 'position_only'):
        status = evidence_qual.QUAL_ALIGNED
        cap = evidence_qual.CAP_POSITION_ONLY if mode == 'position_only' else evidence_qual.CAP_ACTIVE
    elif mode == 'STALE':
        status = evidence_qual.QUAL_STALE
        cap = evidence_qual.CAP_BLIND_STALE
    elif mode == 'UNALIGNED':
        status = evidence_qual.QUAL_UNALIGNED
        cap = evidence_qual.CAP_BLIND_UNALIGNED
    elif mode == 'UNKNOWN':
        status = evidence_qual.QUAL_UNKNOWN
        cap = evidence_qual.CAP_BLIND_MISSING
    elif ard_comparison.get('same_measure') is True and ard_comparison.get('current_sample_available') is not False:
        status = evidence_qual.QUAL_ALIGNED
        cap = evidence_qual.CAP_ACTIVE
    else:
        status = evidence_qual.QUAL_UNKNOWN
        cap = evidence_qual.CAP_BLIND_MISSING
    return {
        'schema': evidence_qual.SCHEMA,
        'channel': 'pin_structure',
        'status': status,
        'capability': cap,
        'reason_codes': reasons,
        'reason': ard_comparison.get('note'),
    }, mode


def _update_skip_and_telemetry(prior_state, next_state, triggers, action, at):
    """Preserve or accumulate meaningful skip counts, recent skips, and telemetry counters on trigger_state."""
    prior_pending = bool(isinstance(prior_state, dict) and prior_state.get('pending'))
    prior_revoked = bool(isinstance(prior_state, dict) and prior_state.get('revoked'))
    skip_info = _normalize_skip_info(next_state.get('last_skip'), at)
    prior_skip = _normalize_skip_info(prior_state.get('last_skip'), at) if isinstance(prior_state, dict) else None
    idle_or_debounce = bool(
        skip_info is not None
        and (
            skip_info['reason'] in _ROUTINE_IDLE_SKIP_CODES
            or (
                skip_info['reason'] == 'NO_NEW_EVIDENCE'
                and (not triggers or prior_revoked)
                and not prior_pending
            )
        )
    )
    if idle_or_debounce:
        skip_info = None
        if prior_skip is not None:
            next_state['last_skip'] = prior_state.get('last_skip')
        else:
            next_state.pop('last_skip', None)

    is_new_skip = bool(
        skip_info is not None
        and (
            prior_skip is None
            or skip_info.get('at_ms') == at
            or skip_info.get('reason') != prior_skip.get('reason')
            or skip_info.get('signature') != prior_skip.get('signature')
        )
    )
    raw_prior_counts = prior_state.get('skip_counts') if isinstance(prior_state, dict) else None
    prior_counts = ({str(k): int(v) for k, v in raw_prior_counts.items()
                     if str(k) not in {'NO_TRIGGER', 'NONE', 'COALESCED', ''} and isinstance(v, int) and v > 0}
                    if isinstance(raw_prior_counts, dict) else {})
    if idle_or_debounce:
        skip_counts = prior_counts
    elif isinstance(next_state.get('skip_counts'), dict):
        skip_counts = {str(k): int(v) for k, v in next_state['skip_counts'].items()
                       if str(k) not in {'NO_TRIGGER', 'NONE', 'COALESCED', ''} and isinstance(v, int) and v > 0}
    else:
        skip_counts = dict(prior_counts)
        if is_new_skip:
            r = skip_info['reason']
            skip_counts[r] = int(skip_counts.get(r) or 0) + 1
    next_state['skip_counts'] = skip_counts

    if isinstance(next_state.get('recent_skips'), list):
        recent = [s for s in next_state['recent_skips']
                  if isinstance(s, dict) and str(s.get('reason') or s.get('code') or '').upper() not in {'NO_TRIGGER', 'NONE', 'COALESCED', ''}]
    else:
        raw_recent = prior_state.get('recent_skips') if isinstance(prior_state, dict) else None
        recent = ([dict(s) for s in raw_recent
                   if isinstance(s, dict) and str(s.get('reason') or s.get('code') or '').upper() not in {'NO_TRIGGER', 'NONE', 'COALESCED', ''}]
                  if isinstance(raw_recent, list) else [])
        if is_new_skip:
            compact = {k: skip_info.get(k) for k in ('reason', 'category', 'code', 'signature', 'at_ms', 'summary_cn', 'detail')
                       if skip_info.get(k) is not None}
            recent.append(compact)
    next_state['recent_skips'] = recent[-20:]

    raw_tel = next_state.get('telemetry') if isinstance(next_state.get('telemetry'), dict) else (
        prior_state.get('telemetry') if isinstance(prior_state, dict) and isinstance(prior_state.get('telemetry'), dict) else {}
    )
    tel = dict(raw_tel)
    tel['eval_count'] = int(tel.get('eval_count') or 0) + 1
    tel['candidate_triggers_seen'] = int(tel.get('candidate_triggers_seen') or 0) + len(triggers or ())
    if triggers and (not action or not action.get('should_call')) and next_state.get('pending'):
        tel['coalesced_debounce_count'] = int(tel.get('coalesced_debounce_count') or 0) + 1
    elif action and action.get('should_call') and len(action.get('triggers') or ()) > 1:
        tel['coalesced_debounce_count'] = int(tel.get('coalesced_debounce_count') or 0) + (len(action['triggers']) - 1)
    next_state['telemetry'] = tel
    return skip_info if (is_new_skip and skip_info['reason'] in _MEANINGFUL_SKIP_CODES) else None


def _hold_review_context(
    hand, episode, frozen, decision, link_record, t0_point, series_rows, latest_pt,
    ep_index, ard_comparison, last_review, t0_metrics, check_ev_list, cond_summary, batch, at,
    *, persist_entry_basis=True,
):
    prog_triggered = cond_summary['triggered'] > 0
    mech_state = cond_summary['mechanical_condition_state']
    latest_chk_ms = cond_summary['latest_at_ms']
    basis_path = episode / 'entry_basis.json'
    entry_basis = optional(basis_path)
    if entry_basis is None:
        entry_basis = review.build_entry_decision_basis(
            hand_id=hand.name,
            episode_id=episode.name,
            initial_decision=decision,
            frozen_condition=frozen,
            raw_sha256=decision.get('raw_sha256'),
        )
        if persist_entry_basis:
            dossier.write(basis_path, dossier.encode(entry_basis))

    post_spots = [(row.get('metrics') or row).get('spot_usd') for row in series_rows if isinstance(row, dict)]
    post_spots = [s for s in post_spots if dossier.player.number(s)]
    post_dists = [(row.get('metrics') or row).get('short_distance_pct') for row in series_rows if isinstance(row, dict)]
    post_dists = [x for x in post_dists if dossier.player.number(x)]
    latest_m = ((series_rows[-1].get('metrics') if isinstance(series_rows[-1].get('metrics'), dict) else series_rows[-1])
                if series_rows else {})
    quote_info = locked_compare.short_buyback_quote(latest_pt) if latest_pt else {'short_buyback_gaps': ['latest_point_unavailable']}

    has_m_trigger = bool(prog_triggered or any(isinstance(t, dict) and t.get('category') == 'A' for t in batch))
    has_c_trigger = bool(any(isinstance(t, dict) and t.get('category') in {'B', 'C', 'D'} for t in batch))
    if has_m_trigger and has_c_trigger:
        review_channel = 'MIXED'
    elif has_m_trigger:
        review_channel = 'MECHANICAL_M'
    elif has_c_trigger:
        review_channel = 'C_REVIEW_ONLY'
    else:
        review_channel = 'OBSERVE_ONLY'

    entry_ms = frozen['entry_at_ms']
    last_rev_ev_ms = (last_review or {}).get('evidence_asof_ms') or (last_review or {}).get('reviewed_at_ms')
    data_floor = max(entry_ms, last_rev_ev_ms) if isinstance(last_rev_ev_ms, int) else entry_ms
    has_new_tracker = any(
        isinstance(ts := review._row_ts(row), int)
        and data_floor < ts <= at
        and (
            dossier.player.number((row.get('metrics') if isinstance(row.get('metrics'), dict) else row).get('spot_usd')) is not None
            or dossier.player.number((row.get('metrics') if isinstance(row.get('metrics'), dict) else row).get('short_distance_pct')) is not None
        )
        for row in series_rows
    )
    chart_delay = (
        dossier.MINUTE
        if isinstance(ep_index, dict) and dossier.player._chart_semantics(ep_index) in dossier.player._CHART_DELAY_SEMANTICS
        else 0
    )
    has_new_index = any(
        isinstance(pt, (list, tuple)) and len(pt) == 2
        and isinstance(pt[0], int) and pt[0] > data_floor and pt[0] + chart_delay <= at
        and dossier.player.number(pt[1]) is not None and pt[1] > 0
        for pt in (ep_index.get('points') or () if isinstance(ep_index, dict) else ())
    )
    ard_new_obs = ard_comparison.get('newly_available_anchor_observations') if isinstance(ard_comparison, dict) else None
    ard_anchor_ready = (ard_comparison.get('current_anchor') or {}).get('ready') if isinstance(ard_comparison, dict) else None
    ard_mode_ok = isinstance(ard_comparison, dict) and (
        ard_comparison.get('same_measure') is True
        or ard_comparison.get('pin_eval_mode') in ('same_measure_ard', 'position_only')
    )
    has_new_ard = bool(
        isinstance(ard_comparison, dict)
        and (
            (isinstance(ard_new_obs, list) and any(isinstance(r, dict) and isinstance(r.get('ready'), int) and data_floor < r['ready'] <= at for r in ard_new_obs))
            or (
                ard_mode_ok
                and ard_comparison.get('current_sample_available') is True
                and isinstance(ard_anchor_ready, int)
                and data_floor < ard_anchor_ready <= at
            )
        )
    )
    flow_floor_candidates = [t for t in (entry_ms, t0_metrics.get('flow_asof_ms'), (last_review or {}).get('flow_asof_ms')) if isinstance(t, int)]
    flow_floor = max(flow_floor_candidates) if flow_floor_candidates else entry_ms
    flow_basis_ok, flow_fast_4h_ready, flow_qual_status, flow_qual_reasons, spot_qual = _resolve_hold_flow_qualification(
        latest_m, latest_pt, at,
    )
    flow_asof_val = latest_m.get('flow_asof_ms')
    has_new_flow = bool(
        latest_m.get('flow_ready') is True
        and flow_fast_4h_ready is not False
        and flow_basis_ok
        and flow_qual_status == evidence_qual.QUAL_ALIGNED
        and 0 <= at - flow_asof_val <= 60 * 60_000
        and flow_floor < flow_asof_val
    )
    new_qualified_data_present = bool(has_new_tracker or has_new_index or has_new_ard or has_new_flow)

    pin_qual, pin_mode_for_cap = _pin_qual_from_comparison(ard_comparison)
    channel_readiness = evidence_qual.summarize_channel_capabilities(
        spot_qual=spot_qual,
        pin_qual=pin_qual,
        pin_eval_mode=pin_mode_for_cap,
        spot_event_fired=any(isinstance(t, dict) and t.get('category') == 'D' for t in (batch or ())),
        pin_event_fired=any(isinstance(t, dict) and t.get('category') == 'C' for t in (batch or ())),
        include_rv24=False,
    )

    authoritative_m = None
    if frozen.get('invalidation') in dossier.condition.RULES and hasattr(dossier.condition, 'canonical_confirmation_text'):
        try:
            authoritative_m = dossier.condition.canonical_confirmation_text(
                dict(frozen['contract']),
                frozen['invalidation'],
                (frozen.get('check_clock') or {}).get('interval_ms') or 300_000,
            )
        except ValueError:
            authoritative_m = None

    cur_flow_qualified = bool(
        flow_qual_status == evidence_qual.QUAL_ALIGNED
        and flow_basis_ok
        and flow_fast_4h_ready is not False
        and latest_m.get('flow_ready') is not False
    )
    t0_flow_qualified = bool(
        str(t0_metrics.get('flow_qualification_status') or '').strip().upper()
        not in ('OBSERVED_UNALIGNED', 'STALE', 'UNKNOWN')
        and t0_metrics.get('flow_fast_4h_ready') is not False
        and t0_metrics.get('flow_ready') is not False
        and isinstance(t0_metrics.get('flow_window_basis'), dict)
        and isinstance(t0_metrics.get('flow_asof_ms'), int)
    )
    return dict(
        prog_triggered=prog_triggered,
        mech_state=mech_state,
        latest_chk_ms=latest_chk_ms,
        entry_basis=entry_basis,
        post_spots=post_spots,
        post_dists=post_dists,
        latest_m=latest_m,
        quote_info=quote_info,
        review_channel=review_channel,
        new_qualified_data_present=new_qualified_data_present,
        channel_readiness=channel_readiness,
        authoritative_m=authoritative_m,
        cur_flow_qualified=cur_flow_qualified,
        flow_fast_4h_ready=flow_fast_4h_ready,
        flow_qual_status=flow_qual_status,
        flow_qual_reasons=flow_qual_reasons,
        t0_flow_qualified=t0_flow_qualified,
    )


def _observed_hold_instruction(receipt):
    if not isinstance(receipt, dict):
        return False
    choices = receipt.get('choices')
    first = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    message = first.get('message') if isinstance(first.get('message'), dict) else {}
    return review.observed_hold_instruction(receipt.get('text') or message.get('content'))


def _can_retry_hold_delivery(state, receipt):
    return not state.get('consecutive_failures') and not _observed_hold_instruction(receipt)


def _build_hold_review_artifacts(
    *, frozen, ctx, batch, cats, review_reason, ard_comparison, t0_metrics,
    rev_id, raw_reply, actual_model, effort, usage_dict, http_status, req_ms, fin_ms, packet_hash,
    live_auth_context=None, touch_status=None,
):
    prog_triggered = ctx['prog_triggered']
    mech_state = ctx['mech_state']
    entry_basis = ctx['entry_basis']
    latest_m = ctx['latest_m']
    post_spots = ctx['post_spots']
    post_dists = ctx['post_dists']
    cur_flow_qualified = ctx['cur_flow_qualified']
    parsed = _call_with_supported_kwargs(
        review.parse_hold_review_response,
        raw_reply,
        frozen_condition=frozen,
        program_triggered=prog_triggered,
        mechanical_state=mech_state,
        valid_condition_ids=entry_basis.get('valid_condition_ids'),
        live_auth_context=live_auth_context,
    )
    raw_bytes = raw_reply.encode('utf-8')
    shadow_action = (
        'FROZEN_RULE_TRIGGERED_CONFLICT' if parsed['protocol_status'] == 'CONFLICT_WITH_FROZEN_INVALIDATION'
        else 'REVOKE_DISCRETIONARY' if parsed['protocol_status'] == 'DISCRETIONARY_REVOKE'
        else 'REVOKE_UNVERIFIED_ATTRIBUTION' if parsed['protocol_status'] == 'DISCRETIONARY_REVOKE_UNVERIFIED'
        else 'REVOKE_ALIGNED' if parsed['verdict'] == 'REVOKE'
        else 'HOLD_SHADOW_CONTINUE' if parsed['verdict'] == 'HOLD'
        else 'HOLD_UNKNOWN_OBSERVE'
    )
    verified_shadow_revoke = shadow_action in {'REVOKE_ALIGNED', 'REVOKE_DISCRETIONARY'}
    rev_decision = dict(
        review_id=rev_id,
        status='VALID',
        verdict=parsed['verdict'],
        ai_management_verdict=parsed['ai_management_verdict'],
        mechanical_condition_state=parsed['mechanical_condition_state'],
        protocol_status=parsed['protocol_status'],
        shadow_action=shadow_action,
        review_channel=ctx['review_channel'],
        new_qualified_data_present=ctx['new_qualified_data_present'],
        pin_eval_mode=(ard_comparison or {}).get('pin_eval_mode') if isinstance(ard_comparison, dict) else None,
        channel_readiness=ctx['channel_readiness'],
        trigger_categories=cats,
        triggers=batch,
        reason=review_reason,
        affected_conditions=parsed['affected_conditions'],
        mapped_condition_ids=parsed['mapped_condition_ids'],
        unmapped_condition_ids=parsed['unmapped_condition_ids'],
        discretionary_mapped_condition_ids=parsed.get('discretionary_mapped_condition_ids', []),
        discretionary_revoke_attribution=parsed.get('discretionary_revoke_attribution', 'NOT_APPLICABLE'),
        condition_id_mapping_status=parsed['condition_id_mapping_status'],
        public_reply=parsed['public_reply'],
        key_facts=parsed['key_facts'],
        notes=parsed.get('notes') or [],
        program_triggered=prog_triggered,
        model=actual_model,
        reasoning_effort=effort,
        usage=usage_dict,
        requested_at_ms=req_ms,
        decided_at_ms=fin_ms,
        input_sha256=packet_hash,
        raw_sha256=dossier.sha(raw_bytes),
    )
    if isinstance(parsed.get('revoke_authorization'), dict):
        rev_decision['revoke_authorization'] = parsed['revoke_authorization']
    attempt_rec = dict(
        review_id=rev_id, status='VALID', model=actual_model, reasoning_effort=effort,
        requested_at_ms=req_ms, decided_at_ms=fin_ms,
        usage=usage_dict, http_status=http_status,
    )
    snap_spot = latest_m.get('spot_usd') if dossier.player.number(latest_m.get('spot_usd')) is not None else (post_spots[-1] if post_spots else None)
    snap_dist = latest_m.get('short_distance_pct') if dossier.player.number(latest_m.get('short_distance_pct')) is not None else (post_dists[-1] if post_dists else None)
    snap_em = latest_m.get('expected_move_usd') if dossier.player.number(latest_m.get('expected_move_usd')) is not None else t0_metrics.get('expected_move_usd')
    short_k = dossier.player.number(frozen['contract'].get('short_strike_usd'))
    snap_em_ratio = (
        round(abs(float(snap_spot) - float(short_k)) / float(snap_em), 6)
        if (dossier.player.number(snap_spot) is not None and short_k is not None
            and dossier.player.number(snap_em) is not None and float(snap_em) > 0)
        else None
    )
    snap_pin = None
    if isinstance(ard_comparison, dict) and ard_comparison.get('pin_eval_mode') in ('same_measure_ard', 'position_only'):
        cand_pin = dossier.player.number(ard_comparison.get('new_pin'))
        if cand_pin is not None and cand_pin > 0:
            snap_pin = float(cand_pin)
    review_snapshot = dict(
        review_id=rev_id,
        reviewed_at_ms=fin_ms,
        evidence_asof_ms=latest_m.get('asof_ms') or fin_ms,
        cutoff_at_ms=latest_m.get('asof_ms') or fin_ms,
        verdict=parsed['verdict'],
        spot_usd=snap_spot,
        short_distance_pct=snap_dist,
        expected_move_usd=snap_em,
        expected_move_ratio=snap_em_ratio,
        flow_asof_ms=latest_m.get('flow_asof_ms') if cur_flow_qualified else None,
        flow_window_basis=latest_m.get('flow_window_basis') if cur_flow_qualified else None,
        flow_fast_4h_ready=ctx['flow_fast_4h_ready'],
        flow_qualification_status=ctx['flow_qual_status'],
        flow_qualification_reasons=ctx['flow_qual_reasons'],
        flow_direction=latest_m.get('flow_direction') if cur_flow_qualified else None,
        flow_cvd_4h=latest_m.get('flow_cvd_4h') if cur_flow_qualified else None,
        flow_cvd_12h=latest_m.get('flow_cvd_12h') if cur_flow_qualified else None,
        flow_momentum_4h_pct=latest_m.get('flow_momentum_4h_pct') if cur_flow_qualified else None,
        flow_momentum_12h_pct=latest_m.get('flow_momentum_12h_pct') if cur_flow_qualified else None,
        pin=snap_pin,
        pin_eval_mode=(ard_comparison or {}).get('pin_eval_mode') if isinstance(ard_comparison, dict) else None,
        channel_readiness=ctx['channel_readiness'],
        mechanical_condition_state=mech_state,
        trigger_categories=cats,
        touch_status=touch_status,
    )
    return parsed, raw_bytes, shadow_action, verified_shadow_revoke, rev_decision, attempt_rec, review_snapshot


def _is_active_position_revoke(
    record,
    *,
    post_es: bool,
    live_gate_enforced: bool = False,
    condition_triggered: bool | None = None,
    episode=None, origin=None, scope=None, now_ms=None, allow_pre_es_halt=False,
) -> bool:
    if not _is_verified_revoke(record):
        return False
    body = record.get('body') if isinstance(record.get('body'), dict) else record
    auth = body.get('revoke_authorization') if isinstance(body.get('revoke_authorization'), dict) else None
    act = body.get('shadow_action')
    if live_gate_enforced:
        if not episode or not origin or not scope or now_ms is None:
            return False
        if __package__:
            from . import astra_execution_coordinator_v1 as execution
        else:
            import astra_execution_coordinator_v1 as execution
        if not origin.get('hand_id') or not origin.get('condition_sha256'):
            return False
        ids = dict(dossier_id=episode.parent.parent.name, hand_id=origin['hand_id'],
                   p5_episode_id=episode.name, condition_sha256=origin['condition_sha256'])
        if act == 'REVOKE_ALIGNED':
            if not body.get('program_triggered') or not condition_triggered:
                return False
            checks = execution._scan_episode_events(episode / 'events', **ids)['mechanical_checks']
            decision_time = body.get('decided_at_ms') or record.get('recorded_at_ms') or 0
            condition_triggered = any(recorded <= min(decision_time, now_ms) for _, _, recorded in checks)
        ok, _, granted_scope, exec_id, _ = execution._authorize_revoke_event_for_hand(
            {'body': body}, cond_triggered=bool(condition_triggered), **ids)
        if not ok:
            return False
        if granted_scope != 'MECHANICAL_M1':
            if exec_id and exec_id != scope.get('exec_episode_id'):
                return False
            if granted_scope == 'PRE_ES_ENTRY':
                if allow_pre_es_halt and exec_id and scope['position_scope'] == 'POST_ES_POSITION':
                    return True
                return scope['position_scope'] in {'PRE_ENTRY_NO_ES', 'PRE_ES_CONFIRMED', 'PRE_ES_INFLIGHT'}
            return scope['position_scope'] == 'POST_ES_POSITION' and granted_scope == 'POST_ES_POSITION'
    if post_es and isinstance(auth, dict) and auth.get('scope') == 'PRE_ES_ENTRY':
        return False
    return True


def _build_live_auth_context_doc(
    *,
    review_id: str,
    dossier_id: str,
    hand_id: str,
    p5_episode_id: str,
    exec_episode_id: str | None,
    short_instrument: str,
    input_sha256: str,
    condition_sha256: str,
    evidence_cutoff_ms: int,
    requested_at_ms: int,
    exec_scope_info: Mapping[str, Any],
    touch_eval: Mapping[str, Any],
    evidence_manifest: Mapping[str, Any],
    program_triggered: bool,
    valid_c_ids: Sequence[str],
    live_gate_enforced: bool,
) -> dict[str, Any]:
    return {
        'schema': 'live_auth_context@1',
        'live_gate_enforced': bool(live_gate_enforced),
        'recovery_valid': True,
        'review_id': review_id,
        'auth_context_ref': f'reviews/{review_id}/auth_context.json',
        'dossier_id': dossier_id,
        'hand_id': hand_id,
        'p5_episode_id': p5_episode_id,
        'exec_episode_id': exec_episode_id,
        'short_instrument': short_instrument,
        'input_sha256': input_sha256,
        'condition_sha256': condition_sha256,
        'evidence_cutoff_ms': evidence_cutoff_ms,
        'requested_at_ms': requested_at_ms,
        'position_scope': exec_scope_info.get('position_scope'),
        'es_fill_anchor': dict(exec_scope_info.get('es_fill_anchor') or {}),
        'touch_evaluation': dict(touch_eval),
        'evidence_manifest': dict(evidence_manifest),
        'program_triggered': bool(program_triggered),
        'valid_c_ids': list(valid_c_ids),
    }


def _build_revoke_quote_files(*, frozen, link_record, ep_meta, rev_decision, revoke_at, quote_pt, t0_point, series_rows, review_snapshot):
    quote = (locked_compare.short_buyback_quote(quote_pt)
             if quote_pt and revoke_at < frozen['contract']['expiry_ms'] else None)
    sx_payload = dict(captured_at_ms=revoke_at, quote=quote)
    if _can_auto_shadow_exit(link_record, ep_meta, rev_decision):
        sx_payload['shadow_exit_snapshot'] = build_shadow_exit_snapshot(
            frozen,
            link_record,
            rev_decision,
            revoke_at_ms=revoke_at,
            quote_pt=quote_pt,
            t0_point=t0_point,
            series_rows=series_rows,
            saved_revoke_quote=sx_payload,
            review_snapshot=review_snapshot,
        )
    return {'revoke_quote.json': dossier.encode(sx_payload)}


def evaluate_hold_management(d, hand, exported, *, archive_root=None, index_path=None, service=None, llm_config=None,
                           debounce_ms=review.DEFAULT_DEBOUNCE_MS, cooldown_ms=review.DEFAULT_COOLDOWN_MS,
                           soft_budget=2, real_execution_context=None, live_budget_path=None, live_mode=None,
                           exec_status_path=None):
    """Detect A/B/C/D triggers, debounce/coalesce calls, run incremental HOLD/REVOKE/UNKNOWN review & shadow exit."""
    root = hand / 'tracking'
    link_record = load(root / 'link.json')
    origin = link_record['origin']
    episode = hand.parent.parent / 'episodes' / origin['dossier_episode_id']
    frozen = optional(episode / 'condition.json')
    decision = optional(hand / 'decision.json')
    if frozen is None or decision is None:
        return None
    at = d.clock()
    eff_live_mode = _resolve_eff_live_mode(live_mode, real_execution_context, exec_status_path=exec_status_path, now_ms=at)
    live_gate_enforced = _is_live_gate_enforced(live_mode, real_execution_context, exec_status_path=exec_status_path, now_ms=at)
    ep_meta = optional(episode / 'episode.json') or {}
    source_ctx = _source_entry_context(
        hand, side=frozen['contract'].get('side'), expiry_ms=frozen['contract'].get('expiry_ms')
    )
    entry_pin_snapshot = ep_meta.get('entry_pin_snapshot') if isinstance(ep_meta, dict) else None
    if not isinstance(entry_pin_snapshot, dict):
        entry_pin_snapshot = source_ctx.get('entry_pin_snapshot')
    elif entry_pin_snapshot.get('band_half') is None:
        src_eps = source_ctx.get('entry_pin_snapshot')
        if isinstance(src_eps, dict) and src_eps.get('band_half') is not None:
            entry_pin_snapshot = {**entry_pin_snapshot, 'band_half': src_eps['band_half']}
    fallback_em = (
        ep_meta.get('entry_expected_move_usd')
        if isinstance(ep_meta, dict) and dossier.player.number(ep_meta.get('entry_expected_move_usd')) is not None
        else source_ctx.get('expected_move_usd')
    )

    ep_events = sorted((load(p) for p in (episode / 'events').glob('*.json')),
                       key=lambda e: (e['recorded_at_ms'], e['event_id']))
    t0_point = optional(root / 't0' / 'point.json')
    series_rows = []
    for row in exported.get('points') or ():
        metrics = row.get('metrics') if isinstance(row.get('metrics'), dict) else row
        if metrics.get('metrics_version') and 'flow_window_basis' not in metrics:
            metrics = {**metrics, 'flow_asof_ms': None}
            row = {**row, 'metrics': metrics} if 'metrics' in row else metrics
        series_rows.append(row)
    t0_metrics = (locked_compare.point_metrics(t0_point, t0_point) if t0_point
                  else (dict(series_rows[0]) if series_rows else {}))
    if t0_metrics.get('expected_move_usd') is None and fallback_em is not None:
        t0_metrics = {**t0_metrics, 'expected_move_usd': fallback_em}

    exec_scope_info = _resolve_real_exec_scope_and_es_anchor(
        exec_status_path,
        real_execution_context=real_execution_context,
        dossier_id=hand.parent.parent.name,
        hand_id=hand.name,
        p5_episode_id=episode.name,
        short_instrument=str((frozen.get('contract') or {}).get('short_instrument') or ''),
        now_ms=at,
        cutoff_ms=at,
        live_gate_enforced=live_gate_enforced,
    )
    post_es_now = exec_scope_info.get('position_scope') == 'POST_ES_POSITION'
    cond_triggered_now = any(isinstance(e, dict) and e.get('kind') == 'CONDITION_TRIGGERED' for e in ep_events)
    prior_reviews, last_review = _load_prior_reviews_and_context(episode)
    if eff_live_mode:
        try:
            _repair_pre_es_halt_after_fill(d, episode, prior_reviews, exec_scope_info, frozen, origin, exec_status_path)
        except (OSError, ValueError, KeyError) as exc:
            return dict(action='RECOVERY_PENDING', error=type(exc).__name__)
    verified_prior_revoke = next(
        (
            r for r in reversed(prior_reviews)
            if _is_active_position_revoke(
                r,
                post_es=post_es_now,
                live_gate_enforced=live_gate_enforced,
                condition_triggered=cond_triggered_now,
                episode=episode, origin=origin, scope=exec_scope_info, now_ms=at,
            )
        ),
        None,
    )
    if verified_prior_revoke is not None and eff_live_mode:
        try:
            if not _recover_live_revoke_event(d, episode, verified_prior_revoke, exec_scope_info, frozen, origin, exec_status_path):
                verified_prior_revoke = None
        except (OSError, ValueError, KeyError) as exc:
            return dict(action='RECOVERY_PENDING', review_id=verified_prior_revoke['review_id'], error=type(exc).__name__)
    if verified_prior_revoke is not None:
        if not eff_live_mode and _can_auto_shadow_exit(link_record, ep_meta, verified_prior_revoke):
            with _short_writer(d):
                _resume_revoke_action(d, episode, frozen, verified_prior_revoke)
            _ensure_shadow_exit_terminal(
                d,
                hand,
                episode,
                frozen,
                link_record,
                verified_prior_revoke,
                service=service,
                series_rows=series_rows,
                live_execution_active=bool(real_execution_context),
            )
            return dict(
                action='ALREADY_REVOKED',
                review_id=verified_prior_revoke['review_id'],
                shadow_exited=True,
                live_execution_active=bool(real_execution_context),
            )
        if eff_live_mode:
            return dict(
                action='ALREADY_REVOKED',
                review_id=verified_prior_revoke['review_id'],
                live_mode=True,
                shadow_exit_suppressed=True,
                exit_intent_only=bool(isinstance(link_record, dict) and link_record.get('execution_allowed') is True),
            )
        return dict(
            action='ALREADY_REVOKED',
            review_id=verified_prior_revoke['review_id'],
            exit_intent_only=bool(isinstance(link_record, dict) and link_record.get('execution_allowed') is True),
        )
    latest_pt = exported.get('latest_point')
    ep_index = index_path or _merge_index_points(archive_root, frozen['contract']['expiry_ms'], at)
    cc = frozen['check_clock']
    cap = min(at, frozen['contract']['expiry_ms'] - 1)
    ard_state = None
    if cap >= cc['first_at_ms']:
        ard_tick = cc['first_at_ms'] + ((cap - cc['first_at_ms']) // cc['interval_ms']) * cc['interval_ms']
        ard_state = _episode_ard_state(
            frozen, episode, archive_root, ep_index, ard_tick,
            entry_pin_snapshot=entry_pin_snapshot,
            series_rows=series_rows,
            latest_point=latest_pt,
        )
    ard_comparison = ard_state['comparison'] if ard_state else None
    triggers = _call_with_supported_kwargs(
        review.detect_hold_triggers,
        frozen_condition=frozen,
        side=frozen['contract']['side'],
        short_strike_usd=frozen['contract']['short_strike_usd'],
        entry_at_ms=frozen['entry_at_ms'],
        t0_metrics=t0_metrics,
        series_rows=series_rows,
        condition_events=ep_events,
        ard_comparison=ard_comparison,
        now_ms=at,
        last_review=last_review,
        entry_pin_snapshot=entry_pin_snapshot,
        expected_move_usd=t0_metrics.get('expected_move_usd'),
    )
    if post_es_now:
        touch_eval = evaluate_post_es_touch(
            contract=frozen['contract'],
            es_fill_at_ms=(exec_scope_info.get('es_fill_anchor') or {}).get('first_es_fill_at_ms'),
            evidence_cutoff_ms=at,
            index_path=ep_index,
        )
    elif exec_scope_info.get('position_scope') in {'PRE_ENTRY_NO_ES', 'PRE_ES_CONFIRMED', 'PRE_ES_INFLIGHT'}:
        touch_eval = {'status': 'NOT_APPLICABLE_PRE_ES', 'qualified': False}
    elif not live_gate_enforced:
        touch_eval = {'status': 'SHADOW_ONLY', 'qualified': False}
    else:
        touch_eval = {
            'status': 'UNKNOWN',
            'qualified': False,
            'reason': (exec_scope_info.get('es_fill_anchor') or {}).get('reason') or 'live_scope_unknown',
        }
    post_touch_qualified = bool(live_gate_enforced and touch_eval.get('status') == 'CONFIRMED_TOUCHED')
    prior_touch_seen = any(r.get('touch_status') == 'CONFIRMED_TOUCHED' for r in prior_reviews)
    if post_touch_qualified and not prior_touch_seen and not any(isinstance(t, dict) and t.get('category') == 'A' for t in triggers):
        w_pt = touch_eval.get('witness_point') or {}
        w_ts = w_pt.get('timestamp_ms') or at
        w_px = w_pt.get('price_usd')
        triggers.append({
            'category': 'A',
            'code': 'SHORT_STRIKE_TOUCH',
            'signature': f'SHORT_STRIKE_TOUCH:{w_ts}',
            'severity': 3,
            'observed_at_ms': w_ts,
            'evidence_at_ms': w_ts,
            'facts': dict(w_pt),
            'summary_cn': f'实盘短腿成交后已确认触及短腿边界（{w_px} USD @ {review._utc(w_ts)}）。',
        })
    cond_file_sha = dossier.sha(bounded(episode / 'condition.json'))
    cond_sha = str(((link_record or {}).get('origin') or {}).get('condition_sha256') or cond_file_sha)
    cfg = _llm_settings(llm_config)
    live_ctx = real_execution_context if isinstance(real_execution_context, dict) else (
        dict(real_execution_context) if real_execution_context is not None else None
    )
    if live_ctx is not None:
        # R-06: isolate live hold-review quota ledger completely from shared shadow DailyHttpBudget.
        live_path = live_budget_path or os.environ.get('ASTRA_PLAYER_LIVE_USAGE_LEDGER')
        if not live_path and cfg.get('budget') is not None and getattr(cfg['budget'], 'state_path', None):
            sp_orig = Path(cfg['budget'].state_path)
            live_path = str(sp_orig.with_name(f'live_{sp_orig.name}'))
        if not live_path:
            live_path = str(d.root / 'live_hold_review_usage.json')
        live_limit = int(os.environ.get('ASTRA_PLAYER_LIVE_DAILY_HTTP_LIMIT') or 60)
        cfg['budget'] = signal_llm_review.DailyHttpBudget(live_path, limit=live_limit)
    budget_role = 'astra_player_live_hold_review' if live_ctx is not None else 'astra_player_hold_review'
    hold_timeout_s = float(cfg.get('hold_timeout_s') or float(cfg.get('timeout_s', 300)))
    hold_stream = _stream_enabled(cfg)
    stale_inflight_ms = max(8 * dossier.MINUTE, int(hold_timeout_s * 1000) + 60_000)
    eff_service_deadline = (
        float(cfg['service_deadline_mono'])
        if isinstance(cfg, dict) and cfg.get('service_deadline_mono') is not None
        else (
            time.monotonic() + float(cfg['service_budget_s'])
            if (isinstance(llm_config, dict) and llm_config.get('service_budget_s') is not None)
            or _env_str('ASTRA_PLAYER_SERVICE_BUDGET_SEC') is not None
            else None
        )
    )
    check_ev_list = [e for e in ep_events if str(e.get('kind', '')).startswith('CONDITION_')]
    cond_summary = _condition_check_summary(check_ev_list, asof_ms=at, check_clock=frozen['check_clock'],
                                            expiry_ms=frozen['contract']['expiry_ms'])
    state_path = episode / 'trigger_state.json'
    recovered_orphan_id = None
    recovered_orphan_revoke = None
    idle_result = None
    with _short_writer(d):
        prior_state = optional(state_path) or {}
        started = prior_state.get('inflight_started_at_ms')
        if prior_state.get('inflight') and isinstance(started, int):
            for req_file in sorted((episode / 'review_calls').glob('rev_*/request.json')):
                call_dir = req_file.parent
                orphan_rev_id = call_dir.name
                if (episode / 'reviews' / orphan_rev_id / 'decision.json').is_file():
                    continue
                req_doc = optional(req_file) or {}
                req_ts = req_doc.get('requested_at_ms')
                reply_doc = optional(call_dir / 'reply.json')
                if not isinstance(reply_doc, dict):
                    if (isinstance(req_ts, int) and req_ts >= started
                            and at - started >= stale_inflight_ms and (call_dir / 'dispatch.json').is_file()):
                        partial = optional(call_dir / 'partial_reply.json')
                        prior_state = _call_with_supported_kwargs(
                            review.complete_review_action, prior_state,
                            now_ms=at, success=False, cooldown_ms=cooldown_ms,
                            expected_inflight_started_at_ms=started,
                            failure_kind='HOLD_DELIVERY_INTERRUPTED',
                            retry_delivery=_can_retry_hold_delivery(prior_state, partial),
                        )
                        dossier.write(state_path, dossier.encode(prior_state), replace=True)
                        break
                    continue
                dec_ts = reply_doc.get('decided_at_ms')
                matched_orphan = (
                    req_ts >= started if isinstance(req_ts, int)
                    else (isinstance(dec_ts, int) and dec_ts >= started)
                )
                if not matched_orphan:
                    continue
                orphan_batch = [dict(t) for t in (prior_state.get('inflight_batch') or []) if isinstance(t, dict)]
                orphan_cats = sorted({t.get('category') for t in orphan_batch if t.get('category')})
                orphan_batch_triggers = _compact_triggers(orphan_batch, keys=('category', 'code', 'summary_cn', 'observed_at_ms'))
                orphan_req_ms = req_ts if isinstance(req_ts, int) and req_ts >= 0 else started
                orphan_fin_ms = dec_ts if isinstance(dec_ts, int) and dec_ts >= orphan_req_ms else at
                orphan_model = reply_doc.get('model') or req_doc.get('model') or cfg['model']
                orphan_effort = (
                    reply_doc.get('reasoning_effort')
                    or (req_doc.get('parameters') or {}).get('reasoning_effort')
                    or cfg.get('reasoning_effort')
                )
                orphan_usage = _normalize_usage(reply_doc.get('usage'))
                try:
                    orphan_input_bytes = bounded(call_dir / 'input.md')
                except (OSError, Blocked):
                    orphan_input_bytes = b''
                orphan_packet_hash = req_doc.get('packet_hash') or (dossier.sha(orphan_input_bytes) if orphan_input_bytes else None)
                orphan_ctx = _hold_review_context(
                    hand, episode, frozen, decision, link_record, t0_point, series_rows, latest_pt,
                    ep_index, ard_comparison, last_review, t0_metrics, check_ev_list, cond_summary,
                    orphan_batch, at, persist_entry_basis=True,
                )
                orphan_reason = (
                    'condition_triggered_priority_a'
                    if any(t.get('category') == 'A' for t in orphan_batch)
                    else 'coalesced_triggers'
                )
                orphan_auth_ctx = optional(call_dir / 'auth_context.json')
                if live_gate_enforced:
                    auth_ok = (
                        isinstance(orphan_auth_ctx, dict)
                        and orphan_auth_ctx.get('live_gate_enforced') is True
                        and orphan_auth_ctx.get('review_id') == orphan_rev_id
                        and orphan_auth_ctx.get('dossier_id') == hand.parent.parent.name
                        and orphan_auth_ctx.get('hand_id') == hand.name
                        and orphan_auth_ctx.get('p5_episode_id') == episode.name
                        and bool(orphan_packet_hash)
                        and orphan_auth_ctx.get('input_sha256') == orphan_packet_hash
                        and orphan_auth_ctx.get('condition_sha256') == cond_sha
                    )
                    if not auth_ok:
                        orphan_auth_ctx = {
                            'schema': 'live_auth_context@1',
                            'live_gate_enforced': True,
                            'recovery_valid': False,
                            'recovery_error': 'auth_context_unrecoverable_on_recovery',
                            'review_id': orphan_rev_id,
                            'auth_context_ref': f'reviews/{orphan_rev_id}/auth_context.json',
                            'dossier_id': hand.parent.parent.name,
                            'hand_id': hand.name,
                            'p5_episode_id': episode.name,
                            'exec_episode_id': None,
                            'input_sha256': orphan_packet_hash,
                            'condition_sha256': cond_sha,
                            'position_scope': 'LIVE_UNKNOWN_SCOPE',
                            'es_fill_anchor': {'status': 'UNKNOWN', 'reason': 'auth_context_unrecoverable_on_recovery'},
                            'touch_evaluation': {'status': 'UNKNOWN', 'reason': 'auth_context_unrecoverable_on_recovery'},
                            'evidence_manifest': {'evidence_refs': [], 'counter_refs': []},
                            'program_triggered': orphan_ctx['prog_triggered'],
                        }
                else:
                    orphan_auth_ctx = None
                orphan_touch_status = (
                    ((orphan_auth_ctx.get('touch_evaluation') or {}).get('status') if isinstance(orphan_auth_ctx, dict) else None)
                    or touch_eval.get('status')
                )
                orphan_post_touch = bool(
                    isinstance(orphan_auth_ctx, dict)
                    and orphan_auth_ctx.get('recovery_valid', True)
                    and ((orphan_auth_ctx.get('touch_evaluation') or {}).get('status') == 'CONFIRMED_TOUCHED')
                )
                try:
                    (
                        o_parsed, o_raw_bytes, _o_shadow, o_verified_revoke,
                        o_decision, o_attempt, o_snapshot,
                    ) = _build_hold_review_artifacts(
                        frozen=frozen, ctx=orphan_ctx, batch=orphan_batch, cats=orphan_cats,
                        review_reason=orphan_reason, ard_comparison=ard_comparison, t0_metrics=t0_metrics,
                        rev_id=orphan_rev_id, raw_reply=str(reply_doc.get('text') or ''),
                        actual_model=orphan_model, effort=orphan_effort, usage_dict=orphan_usage,
                        http_status=reply_doc.get('http_status'), req_ms=orphan_req_ms,
                        fin_ms=orphan_fin_ms, packet_hash=orphan_packet_hash,
                        live_auth_context=orphan_auth_ctx, touch_status=orphan_touch_status,
                    )
                except review.instruction.DeliveryError as parse_exc:
                    dossier.write(call_dir / 'parse_failed.json', dossier.encode(dict(
                        review_id=orphan_rev_id, error=type(parse_exc).__name__,
                        delivery_code=parse_exc.code,
                        detail=str(parse_exc)[:180], recorded_at_ms=at,
                    )), replace=True)
                    prior_state = _call_with_supported_kwargs(
                        review.complete_review_action,
                        prior_state,
                        now_ms=at,
                        success=False,
                        cooldown_ms=cooldown_ms,
                        retry_backoff_ms=review.RETRY_BACKOFF_MS,
                        expected_inflight_started_at_ms=started,
                        failure_kind='PARSE_FAILED',
                        retry_delivery=_can_retry_hold_delivery(prior_state, reply_doc),
                    )
                    err_id = dossier.identity('rev_fail', at, orphan_cats, type(parse_exc).__name__)
                    if not (episode / 'events' / f'{dossier.key(err_id)}.json').exists():
                        d.event(
                            episode, err_id, 'HOLD_REVIEW_FAILED',
                            dict(review_id=orphan_rev_id, error=type(parse_exc).__name__,
                                 detail=str(parse_exc)[:180], trigger_categories=orphan_cats,
                                 delivery_code=parse_exc.code,
                                 triggers=orphan_batch_triggers, model=orphan_model,
                                 reasoning_effort=orphan_effort, status='PARSE_FAILED',
                                 usage=orphan_usage, input_sha256=orphan_packet_hash),
                            observed=orphan_req_ms, available=at,
                        )
                    dossier.write(state_path, dossier.encode(prior_state), replace=True)
                else:
                    o_revoke_quote = {}
                    if o_verified_revoke and not eff_live_mode:
                        o_revoke_quote = _build_revoke_quote_files(
                            frozen=frozen, link_record=link_record, ep_meta=ep_meta,
                            rev_decision=o_decision, revoke_at=orphan_fin_ms, quote_pt=latest_pt,
                            t0_point=t0_point, series_rows=series_rows, review_snapshot=o_snapshot,
                        )
                    o_req_sanitized = review.sanitize_model_request(req_doc) if isinstance(req_doc, dict) else {}
                    o_auth_files = {'auth_context.json': dossier.encode(orphan_auth_ctx)} if isinstance(orphan_auth_ctx, dict) else {}
                    dossier.publish(episode / 'reviews' / orphan_rev_id, {
                        'input.md': orphan_input_bytes,
                        'request.json': dossier.encode(o_req_sanitized),
                        'response.raw': o_raw_bytes,
                        'attempt.json': dossier.encode(o_attempt),
                        'decision.json': dossier.encode(o_decision),
                        'review_snapshot.json': dossier.encode(o_snapshot),
                        **o_auth_files,
                        **o_revoke_quote,
                    })
                    _record_review_event(d, episode, o_decision)
                    o_disp = prior_state.setdefault('dispatched_signatures', {})
                    for o_item in orphan_batch:
                        if isinstance(o_item, dict) and o_item.get('category') and o_item.get('signature'):
                            o_sig_key = f"{o_item.get('category')}:{o_item.get('signature')}"
                            o_disp.setdefault(o_sig_key, {
                                'severity': int(o_item.get('severity') or 0),
                                'depth_step': o_item.get('depth_step') if isinstance(o_item.get('depth_step'), int) else None,
                                'at_ms': orphan_req_ms,
                                'evidence_at_ms': o_item.get('evidence_at_ms') if isinstance(o_item.get('evidence_at_ms'), int) else None,
                            })
                    o_active_revoke = _is_active_position_revoke(
                        o_decision,
                        post_es=post_es_now,
                        live_gate_enforced=live_gate_enforced,
                        condition_triggered=cond_triggered_now,
                        episode=episode, origin=origin, scope=exec_scope_info, now_ms=at,
                    )
                    o_eff_verdict = o_parsed['verdict'] if (o_active_revoke or o_parsed['verdict'] != 'REVOKE') else None
                    prior_state = _call_with_supported_kwargs(
                        review.complete_review_action,
                        prior_state,
                        now_ms=orphan_fin_ms,
                        success=True,
                        verdict=o_eff_verdict,
                        cooldown_ms=cooldown_ms,
                        expected_inflight_started_at_ms=started,
                        post_touch_qualified=orphan_post_touch,
                    )
                    dossier.write(state_path, dossier.encode(prior_state), replace=True)
                    prior_reviews.append(o_decision)
                    recovered_orphan_id = orphan_rev_id
                    if o_active_revoke:
                        recovered_orphan_revoke = (o_decision, o_snapshot)
                break
        if prior_state.get('inflight') and isinstance(started, int) and prior_reviews:
            completed = next(
                (r for r in reversed(prior_reviews)
                 if r.get('decided_at_ms') is not None and (
                     r['requested_at_ms'] >= started if isinstance(r.get('requested_at_ms'), int)
                     else r['decided_at_ms'] >= started
                 )),
                None,
            )
            if completed is not None:
                rec_verified_revoke = _is_active_position_revoke(
                    completed,
                    post_es=post_es_now,
                    live_gate_enforced=live_gate_enforced,
                    condition_triggered=cond_triggered_now,
                    episode=episode, origin=origin, scope=exec_scope_info, now_ms=at,
                )
                if not eff_live_mode or completed['verdict'] != 'REVOKE':
                    _record_review_event(d, episode, completed)
                elif rec_verified_revoke:
                    rec_verified_revoke = _recover_live_revoke_event(d, episode, completed, exec_scope_info, frozen, origin, exec_status_path)
                rec_verdict = completed['verdict'] if (rec_verified_revoke or completed['verdict'] != 'REVOKE') else None
                rec_post_touch = bool(completed.get('touch_status') == 'CONFIRMED_TOUCHED')
                prior_state = _call_with_supported_kwargs(
                    review.complete_review_action,
                    prior_state, now_ms=completed['decided_at_ms'], success=True,
                    verdict=rec_verdict, cooldown_ms=cooldown_ms,
                    expected_inflight_started_at_ms=started,
                    post_touch_qualified=rec_post_touch,
                )
        if post_es_now and verified_prior_revoke is None and prior_state.get('revoked'):
            # A prior PRE_ES_ENTRY revoke halts entry only when ES later fills; never deadlock post-ES reviews.
            prior_state = {**prior_state, 'revoked': False}
        next_state, action = _call_with_supported_kwargs(
            review.schedule_review_action,
            prior_state, triggers, now_ms=at, debounce_ms=debounce_ms,
            cooldown_ms=cooldown_ms, stale_inflight_ms=stale_inflight_ms,
            max_ordinary_reviews=soft_budget,
            post_touch_qualified=post_touch_qualified,
        )
        rem_hold_svc_s = (eff_service_deadline - time.monotonic()) if eff_service_deadline is not None else None
        deferred_hold_budget = False
        if (
            action
            and action.get('should_call')
            and (cfg.get('api_key') or cfg.get('transport') is not None)
            and rem_hold_svc_s is not None
            and rem_hold_svc_s < 45.0
        ):
            deferred_batch = [dict(t) for t in (action.get('triggers') or []) if isinstance(t, dict)]
            next_state = dict(next_state)
            recovered_pending_since = (
                next_state.get('pending_since_ms')
                if next_state.get('stale_inflight_recovered_at_ms') == at
                else None
            )
            next_state.pop('inflight_batch', None)
            next_state['inflight'] = False
            next_state['inflight_started_at_ms'] = None
            disp_clean = dict(next_state.get('dispatched_signatures') or {})
            for d_item in deferred_batch:
                if d_item.get('category') and d_item.get('signature'):
                    disp_clean.pop(f"{d_item.get('category')}:{d_item.get('signature')}", None)
            next_state['dispatched_signatures'] = disp_clean
            next_state['pending'] = deferred_batch
            next_state['pending_since_ms'] = (
                recovered_pending_since
                if isinstance(recovered_pending_since, int)
                else (prior_state.get('pending_since_ms') or at)
            )
            action = None
            deferred_hold_budget = True
        new_skip = _update_skip_and_telemetry(prior_state, next_state, triggers, action, at)
        dossier.write(state_path, dossier.encode(next_state), replace=True)
        dispatch_started_ms = next_state.get('inflight_started_at_ms')
        if next_state.get('stale_inflight_recovered_at_ms') == at:
            stale_trigs = next_state.get('pending') or (action.get('triggers') if action else None) or []
            stale_cats = sorted({t.get('category') for t in stale_trigs if isinstance(t, dict) and t.get('category')})
            stale_id = dossier.identity('rev_fail', at, 'inflight_stale_recovered')
            if not (episode / 'events' / f'{dossier.key(stale_id)}.json').exists():
                d.event(
                    episode, stale_id, 'HOLD_REVIEW_FAILED',
                    dict(error='inflight_stale_recovered', trigger_categories=stale_cats,
                         model=cfg.get('model'), reasoning_effort=cfg.get('reasoning_effort')),
                    observed=at, available=at,
                )
        if new_skip is not None and 'HOLD_REVIEW_SKIPPED' in getattr(dossier, 'EVENTS', set()):
            skip_sig = str(new_skip.get('signature') or new_skip.get('code') or new_skip['reason'])
            hour_bucket = at // 3_600_000
            skip_id = dossier.identity('rev_skip', hour_bucket, new_skip['reason'], skip_sig)
            if not (episode / 'events' / f'{dossier.key(skip_id)}.json').exists():
                skip_trigs = _compact_triggers(
                    triggers if isinstance(triggers, list) else [],
                    keys=('category', 'code', 'summary_cn', 'observed_at_ms'),
                )
                skip_cats = sorted({t.get('category') for t in skip_trigs if t.get('category')})
                skip_body = dict(
                    reason=new_skip['reason'],
                    signature=skip_sig,
                    trigger_categories=skip_cats,
                    triggers=skip_trigs,
                    summary_cn=new_skip.get('summary_cn') or new_skip.get('reason_cn') or new_skip.get('detail'),
                )
                skip_obs = new_skip.get('at_ms') if isinstance(new_skip.get('at_ms'), int) and new_skip['at_ms'] <= at else at
                d.event(episode, skip_id, 'HOLD_REVIEW_SKIPPED', skip_body, observed=skip_obs, available=at)
        if next_state.get('pending') and action is None:
            queued_cats = sorted({t.get('category') for t in next_state['pending'] if t.get('category')})
            q_body = dict(pending_since_ms=next_state.get('pending_since_ms'), trigger_categories=queued_cats,
                          triggers=[{k: t.get(k) for k in ('category', 'code', 'signature', 'observed_at_ms', 'summary_cn')}
                                    for t in next_state['pending']])
            q_id = dossier.identity('queued', next_state.get('pending_since_ms'), queued_cats)
            if not (episode / 'events' / f'{q_id}.json').exists():
                d.event(episode, q_id, 'HOLD_REVIEW_QUEUED', q_body, observed=at, available=at)
        if not action or not action.get('should_call'):
            if recovered_orphan_revoke is not None:
                if not eff_live_mode and _can_auto_shadow_exit(link_record, ep_meta, recovered_orphan_revoke[0]):
                    _resume_revoke_action(d, episode, frozen, recovered_orphan_revoke[0])
            else:
                out_idle = dict(triggers=triggers, action='QUEUED' if next_state.get('pending') else 'NO_TRIGGER',
                                pending=len(next_state.get('pending') or []))
                if deferred_hold_budget:
                    out_idle['deferred_reason'] = 'service_budget_deferred'
                if new_skip is not None:
                    out_idle['skip'] = new_skip
                if recovered_orphan_id is not None:
                    out_idle['recovered_review_id'] = recovered_orphan_id
                idle_result = out_idle
        else:
            batch = action['triggers']
            batch_triggers = _compact_triggers(batch, keys=('category', 'code', 'summary_cn', 'observed_at_ms'))
            cats = sorted({t.get('category') for t in batch if t.get('category')})
            if not cfg.get('api_key') and cfg.get('transport') is None:
                done_state = _call_with_supported_kwargs(
                    review.complete_review_action,
                    next_state, now_ms=at, success=False, cooldown_ms=cooldown_ms, retry_backoff_ms=30 * 60_000,
                    expected_inflight_started_at_ms=dispatch_started_ms, failure_kind='LLM_NOT_CONFIGURED',
                )
                dossier.write(state_path, dossier.encode(done_state), replace=True)
                err_id = dossier.identity('rev_fail', at, cats, 'llm_not_configured')
                d.event(episode, err_id, 'HOLD_REVIEW_FAILED',
                        dict(error='llm_not_configured', trigger_categories=cats, triggers=batch_triggers,
                             model=cfg.get('model'), reasoning_effort=cfg.get('reasoning_effort')),
                        observed=at, available=at)
                return dict(triggers=triggers, action='FAILED', error='llm_not_configured')

            ctx = _hold_review_context(
                hand, episode, frozen, decision, link_record, t0_point, series_rows, latest_pt,
                ep_index, ard_comparison, last_review, t0_metrics, check_ev_list, cond_summary,
                batch, at, persist_entry_basis=True,
            )

    if recovered_orphan_revoke is not None and idle_result is None:
        o_rev_dec, o_rev_snap = recovered_orphan_revoke
        if not eff_live_mode and _can_auto_shadow_exit(link_record, ep_meta, o_rev_dec):
            _ensure_shadow_exit_terminal(
                d, hand, episode, frozen, link_record, o_rev_dec,
                service=service, series_rows=series_rows, review_snapshot=o_rev_snap,
                live_execution_active=bool(real_execution_context),
            )
            return dict(
                action='ALREADY_REVOKED',
                recovered=True,
                review_id=o_rev_dec['review_id'],
                shadow_exited=True,
                live_execution_active=bool(real_execution_context),
            )
        if eff_live_mode:
            return dict(
                action='ALREADY_REVOKED',
                recovered=True,
                review_id=o_rev_dec['review_id'],
                live_mode=True,
                shadow_exit_suppressed=True,
                exit_intent_only=bool(isinstance(link_record, dict) and link_record.get('execution_allowed') is True),
            )
        return dict(
            action='ALREADY_REVOKED',
            recovered=True,
            review_id=o_rev_dec['review_id'],
            exit_intent_only=bool(isinstance(link_record, dict) and link_record.get('execution_allowed') is True),
        )
    if idle_result is not None:
        return idle_result

    prog_triggered = ctx['prog_triggered']
    mech_state = ctx['mech_state']
    latest_chk_ms = ctx['latest_chk_ms']
    entry_basis = ctx['entry_basis']
    post_spots = ctx['post_spots']
    post_dists = ctx['post_dists']
    latest_m = ctx['latest_m']
    quote_info = ctx['quote_info']
    review_channel = ctx['review_channel']
    new_qualified_data_present = ctx['new_qualified_data_present']
    channel_readiness = ctx['channel_readiness']
    authoritative_m = ctx['authoritative_m']
    cur_flow_qualified = ctx['cur_flow_qualified']
    flow_fast_4h_ready = ctx['flow_fast_4h_ready']
    flow_qual_status = ctx['flow_qual_status']
    flow_qual_reasons = ctx['flow_qual_reasons']
    t0_flow_qualified = ctx['t0_flow_qualified']

    real_t0_summary = dict(
        locked_at=frozen['entry_at_ms'],
        entry_index_usd=frozen.get('entry_index_usd'),
        short_distance_pct=t0_metrics.get('short_distance_pct'),
        expected_move_usd=t0_metrics.get('expected_move_usd'),
        flow_direction=t0_metrics.get('flow_direction') if t0_flow_qualified else None,
        flow_asof_ms=t0_metrics.get('flow_asof_ms') if t0_flow_qualified else None,
        flow_window_basis=t0_metrics.get('flow_window_basis') if t0_flow_qualified else None,
        flow_qualification_status=t0_metrics.get('flow_qualification_status'),
        flow_fast_4h_ready=t0_metrics.get('flow_fast_4h_ready'),
        flow_cvd_4h=t0_metrics.get('flow_cvd_4h') if t0_flow_qualified else None,
        flow_cvd_12h=t0_metrics.get('flow_cvd_12h') if t0_flow_qualified else None,
        net_credit_after_fee_btc=((link_record.get('t0') or {}).get('economy') or {}).get('net_credit_after_entry_fee_btc'),
    )
    if live_ctx is not None:
        if live_ctx.get('actual_entry_at_ms') is not None:
            real_t0_summary['actual_entry_at_ms'] = live_ctx['actual_entry_at_ms']
        if live_ctx.get('actual_spot_usd') is not None:
            real_t0_summary['entry_index_usd'] = live_ctx['actual_spot_usd']
            real_t0_summary['actual_spot_usd'] = live_ctx['actual_spot_usd']
        if live_ctx.get('actual_qty_btc') is not None:
            real_t0_summary['actual_qty_btc'] = live_ctx['actual_qty_btc']
        if live_ctx.get('actual_net_credit_per_btc') is not None:
            real_t0_summary['net_credit_after_fee_btc'] = live_ctx['actual_net_credit_per_btc']
            real_t0_summary['actual_net_credit_per_btc'] = live_ctx['actual_net_credit_per_btc']

    evidence_manifest = None
    live_clock_context = None
    if live_gate_enforced:
        evidence_manifest, live_clock_context = _build_hold_evidence_manifest(
            contract=frozen['contract'],
            frozen_entry_at_ms=frozen['entry_at_ms'],
            es_anchor=(exec_scope_info.get('es_fill_anchor') or {}),
            touch_eval=touch_eval,
            batch=batch,
            ctx=ctx,
            t0_metrics=t0_metrics,
            last_review=last_review,
            checks_count=len(check_ev_list),
            ep_events=ep_events,
            ard_comparison=ard_comparison,
            quote_info=quote_info,
            at=at,
        )

    input_md = _call_with_supported_kwargs(
        review.build_hold_review_input,
        contract=frozen['contract'],
        entry_at_ms=frozen['entry_at_ms'],
        initial_decision=decision,
        frozen_condition=frozen,
        triggers=batch,
        t0_summary=real_t0_summary,
        post_entry_summary=dict(
            sample_count=len(series_rows),
            latest_ts_ms=review._row_ts(series_rows[-1]) if series_rows else None,
            latest_spot_usd=post_spots[-1] if post_spots else None,
            min_short_distance_pct=min(post_dists) if post_dists else None,
            latest_short_distance_pct=post_dists[-1] if post_dists else None,
            expected_move_usd=latest_m.get('expected_move_usd'),
        ),
        condition_summary=dict(
            program_triggered=prog_triggered,
            mechanical_condition_state=mech_state,
            checks_count=len(check_ev_list),
            latest_check_at_ms=latest_chk_ms,
        ),
        ard_summary=ard_comparison or '未开启或无可比同口径 ARD 数据',
        flow_summary=dict(
            flow_ready=latest_m.get('flow_ready'),
            flow_fast_4h_ready=flow_fast_4h_ready,
            flow_asof_ms=(
                latest_m.get('flow_asof_ms')
                if (cur_flow_qualified or flow_qual_status == evidence_qual.QUAL_STALE)
                else None
            ),
            flow_window_basis=latest_m.get('flow_window_basis') if cur_flow_qualified else None,
            flow_qualification_status=flow_qual_status,
            flow_qualification_reasons=flow_qual_reasons,
            flow_direction=latest_m.get('flow_direction') if cur_flow_qualified else None,
            flow_fast_4h=latest_m.get('flow_fast_4h') if cur_flow_qualified else None,
            flow_slow_12h=latest_m.get('flow_slow_12h') if cur_flow_qualified else None,
            flow_cvd_4h=latest_m.get('flow_cvd_4h') if cur_flow_qualified else None,
            flow_cvd_12h=latest_m.get('flow_cvd_12h') if cur_flow_qualified else None,
            flow_momentum_4h_pct=latest_m.get('flow_momentum_4h_pct') if cur_flow_qualified else None,
            flow_momentum_12h_pct=latest_m.get('flow_momentum_12h_pct') if cur_flow_qualified else None,
        ),
        quote_summary=quote_info,
        prior_reviews=prior_reviews,
        entry_basis=entry_basis,
        entry_pin_snapshot=entry_pin_snapshot,
        last_review_context=last_review,
        authoritative_m=authoritative_m,
        review_channel=review_channel,
        new_qualified_data_present=new_qualified_data_present,
        channel_readiness=channel_readiness,
        live_mode=live_gate_enforced,
        live_clock_context=live_clock_context,
        evidence_manifest=evidence_manifest,
    )
    req_ms = d.clock()
    input_bytes = input_md.encode('utf-8')
    packet_hash = dossier.sha(input_bytes)
    rev_id = dossier.identity('rev', req_ms, cats, packet_hash)
    hold_req_payload = _call_with_supported_kwargs(
        review.build_hold_review_request_payload,
        input_md,
        model=cfg['model'],
        reasoning_effort=cfg.get('reasoning_effort'),
        stream=hold_stream,
        endpoint=review._normalize_endpoint(cfg.get('endpoint')),
        packet_hash=packet_hash,
        requested_at_ms=req_ms,
        fidelity='EXACT',
        live_mode=live_gate_enforced,
    )
    auth_context_doc = None
    if live_gate_enforced:
        c_dict = entry_basis.get('C') if isinstance(entry_basis.get('C'), Mapping) else {}
        valid_c_ids = [
            cid for cid, ctxt in c_dict.items()
            if str(cid).upper().startswith('C') and isinstance(ctxt, str) and ctxt.strip() and ctxt.strip() != 'NOT_RECORDED'
        ]
        auth_context_doc = _build_live_auth_context_doc(
            review_id=rev_id,
            dossier_id=hand.parent.parent.name,
            hand_id=hand.name,
            p5_episode_id=episode.name,
            exec_episode_id=exec_scope_info.get('exec_episode_id'),
            short_instrument=str((frozen.get('contract') or {}).get('short_instrument') or ''),
            input_sha256=packet_hash,
            condition_sha256=cond_sha,
            evidence_cutoff_ms=at,
            requested_at_ms=req_ms,
            exec_scope_info=exec_scope_info,
            touch_eval=touch_eval,
            evidence_manifest=evidence_manifest or {'evidence_refs': [], 'counter_refs': []},
            program_triggered=prog_triggered,
            valid_c_ids=valid_c_ids,
            live_gate_enforced=True,
        )
    eff_hold_timeout_s = hold_timeout_s
    if eff_service_deadline is not None:
        eff_hold_timeout_s = min(eff_hold_timeout_s, max(1.0, (eff_service_deadline - time.monotonic()) - 20.0))
    call = episode / 'review_calls' / rev_id
    call_files = {
        'input.md': input_bytes,
        'request.json': dossier.encode(review.sanitize_model_request(hold_req_payload)),
        'dispatch.json': dossier.encode(dict(started_at_ms=d.clock(), requested_at_ms=req_ms,
                                             model=cfg['model'], timeout_s=eff_hold_timeout_s)),
    }
    if auth_context_doc is not None:
        call_files['auth_context.json'] = dossier.encode(auth_context_doc)
    dossier.publish(call, call_files)
    try:
        llm_res = _call_with_supported_kwargs(
            review.call_chat_llm,
            hold_req_payload['messages'], api_key=cfg['api_key'] or 'test-key', model=cfg['model'],
            endpoint=cfg.get('endpoint'), timeout_s=eff_hold_timeout_s,
            retries=0,  # Decide any delivery recovery using the archived local state.
            reasoning_effort=cfg.get('reasoning_effort'),
            stream=hold_stream,
            budget=cfg.get('budget'),
            budget_role=budget_role,
            packet_hash=packet_hash,
            transport=cfg.get('transport'),
            on_partial=lambda partial: _remember_partial(call, d, partial),
            on_response=lambda reply: _remember_reply(call, d, reply),
        )
        if llm_res.get('endpoint'):
            hold_req_payload['endpoint'] = llm_res['endpoint']
        receipt = optional(call / 'reply.json') or llm_res
        raw_reply = receipt['text']
        actual_model = llm_res.get('model') or cfg['model']
        effort = llm_res.get('reasoning_effort') or cfg.get('reasoning_effort')
        usage_dict = _normalize_usage(llm_res.get('usage'))
        fin_ms = receipt.get('decided_at_ms') or d.clock()
        (
            parsed, raw_bytes, shadow_action, verified_shadow_revoke,
            rev_decision, attempt_rec, review_snapshot,
        ) = _build_hold_review_artifacts(
            frozen=frozen, ctx=ctx, batch=batch, cats=cats,
            review_reason=action['reason'], ard_comparison=ard_comparison, t0_metrics=t0_metrics,
            rev_id=rev_id, raw_reply=raw_reply, actual_model=actual_model, effort=effort,
            usage_dict=usage_dict, http_status=llm_res.get('http_status'), req_ms=req_ms,
            fin_ms=fin_ms, packet_hash=packet_hash,
            live_auth_context=auth_context_doc, touch_status=touch_eval.get('status'),
        )
        revoke_quote = {}
        if verified_shadow_revoke and not eff_live_mode:
            quote_pt = latest_pt
            if service is not None and d.clock() < frozen['contract']['expiry_ms']:
                try:
                    q_res = service('quote', dict(dossier_id=hand.parent.parent.name, hand_id=hand.name))
                    if isinstance(q_res, dict) and q_res.get('latest_point') is not None:
                        quote_pt = q_res['latest_point']
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            revoke_quote = _build_revoke_quote_files(
                frozen=frozen, link_record=link_record, ep_meta=ep_meta,
                rev_decision=rev_decision, revoke_at=d.clock(), quote_pt=quote_pt,
                t0_point=t0_point, series_rows=series_rows, review_snapshot=review_snapshot,
            )
        with _short_writer(d):
            fresh_state = optional(state_path) or next_state
            auth_pub = {'auth_context.json': dossier.encode(auth_context_doc)} if auth_context_doc is not None else {}
            dossier.publish(episode / 'reviews' / rev_id, {
                'input.md': input_bytes,
                'request.json': dossier.encode(review.sanitize_model_request(hold_req_payload)),
                'response.raw': raw_bytes,
                'attempt.json': dossier.encode(attempt_rec),
                'decision.json': dossier.encode(rev_decision),
                'review_snapshot.json': dossier.encode(review_snapshot),
                **auth_pub,
                **revoke_quote,
            })
            _record_review_event(d, episode, rev_decision)
            active_complete_revoke = _is_active_position_revoke(
                rev_decision,
                post_es=post_es_now,
                live_gate_enforced=live_gate_enforced,
                condition_triggered=prog_triggered,
                episode=episode, origin=origin, scope=exec_scope_info, now_ms=d.clock(),
            )
            effective_verdict = parsed['verdict'] if (active_complete_revoke or parsed['verdict'] != 'REVOKE') else None
            if fresh_state.get('inflight') and fresh_state.get('inflight_started_at_ms') == dispatch_started_ms:
                done_state = _call_with_supported_kwargs(
                    review.complete_review_action,
                    fresh_state, now_ms=fin_ms, success=True, verdict=effective_verdict,
                    cooldown_ms=cooldown_ms, expected_inflight_started_at_ms=dispatch_started_ms,
                    post_touch_qualified=post_touch_qualified,
                )
                dossier.write(state_path, dossier.encode(done_state), replace=True)
        result_out = dict(
            triggers=triggers, action='REVIEWED', review_id=rev_id, verdict=parsed['verdict'],
            mechanical_condition_state=parsed['mechanical_condition_state'],
            protocol_status=parsed['protocol_status'], shadow_action=shadow_action,
            review_channel=review_channel,
            new_qualified_data_present=new_qualified_data_present,
            touch_status=touch_eval.get('status'),
            usage=usage_dict,
        )
        if isinstance(parsed.get('revoke_authorization'), dict):
            result_out['revoke_authorization'] = parsed['revoke_authorization']
    except Exception as exc:
        if (episode / 'reviews' / rev_id / 'decision.json').is_file():
            return dict(triggers=triggers, action='RECOVERY_PENDING', review_id=rev_id, error=type(exc).__name__)
        fin_ms = d.clock()
        backoff_ms = 30 * 60_000 if isinstance(exc, signal_llm_review.DailyBudgetExceeded) else review.RETRY_BACKOFF_MS
        with _short_writer(d):
            if isinstance(exc, signal_llm_review.DailyBudgetExceeded):
                try:
                    dossier.write(call / 'not_sent.json', dossier.encode(dict(reason='DAILY_BUDGET_EXHAUSTED')))
                except (OSError, ValueError):
                    pass
            saved = optional(call / 'reply.json')
            if saved is not None and not isinstance(exc, review.instruction.DeliveryError) and _observed_hold_instruction(saved):
                return dict(triggers=triggers, action='RECOVERY_PENDING', review_id=rev_id, error=type(exc).__name__)
            err_partial = getattr(exc, 'partial_response', None)
            if not isinstance(err_partial, dict):
                err_partial = getattr(getattr(exc, 'reason', None), 'partial_response', None)
            disk_partial = optional(call / 'partial_reply.json')
            partial = err_partial if isinstance(err_partial, dict) else (disk_partial if isinstance(disk_partial, dict) else None)
            if isinstance(err_partial, dict):
                _remember_partial(call, d, err_partial)
            status = 'PARSE_FAILED' if saved is not None and not (episode / 'reviews' / rev_id).exists() else 'FAILED'
            if status == 'PARSE_FAILED':
                try:
                    dossier.write(call / 'parse_failed.json', dossier.encode(dict(
                        review_id=rev_id, error=type(exc).__name__,
                        delivery_code=getattr(exc, 'code', None),
                        detail=str(exc)[:180], recorded_at_ms=fin_ms,
                    )), replace=True)
                except (OSError, ValueError):
                    pass
            usage = _normalize_usage((saved or {}).get('usage'))
            fresh_state = optional(state_path) or next_state
            fail_kind = 'DAILY_BUDGET_EXHAUSTED' if isinstance(exc, signal_llm_review.DailyBudgetExceeded) else status
            if fresh_state.get('inflight') and fresh_state.get('inflight_started_at_ms') == dispatch_started_ms:
                done_state = _call_with_supported_kwargs(
                    review.complete_review_action,
                    fresh_state, now_ms=fin_ms, success=False, cooldown_ms=cooldown_ms,
                    retry_backoff_ms=backoff_ms, expected_inflight_started_at_ms=dispatch_started_ms,
                    failure_kind=fail_kind,
                    retry_delivery=(fail_kind == 'DAILY_BUDGET_EXHAUSTED'
                                    or _can_retry_hold_delivery(fresh_state, saved if saved is not None else partial)),
                )
                dossier.write(state_path, dossier.encode(done_state), replace=True)
            err_id = dossier.identity('rev_fail', fin_ms, cats, type(exc).__name__)
            err_body = dict(
                review_id=rev_id, error=type(exc).__name__, detail=str(exc)[:180], trigger_categories=cats,
                triggers=batch_triggers, model=cfg['model'], reasoning_effort=cfg.get('reasoning_effort'),
                status=status, usage=usage, input_sha256=packet_hash,
            )
            if isinstance(exc, review.instruction.DeliveryError):
                err_body['delivery_code'] = exc.code
            if saved is None and partial is not None:
                p_meta = _extract_partial_meta(partial)
                if 'partial_bytes' in p_meta:
                    err_body['partial_bytes'] = p_meta['partial_bytes']
                if 'partial_chunks' in p_meta:
                    err_body['partial_chunks'] = p_meta['partial_chunks']
                if 'partial_usage' in p_meta:
                    err_body['partial_usage'] = p_meta['partial_usage']
            d.event(episode, err_id, 'HOLD_REVIEW_FAILED', err_body, observed=req_ms, available=fin_ms)
        return dict(triggers=triggers, action='FAILED', review_id=rev_id, error=str(exc))

    if verified_shadow_revoke and eff_live_mode:
        result_out['live_revoke_emitted'] = True
        result_out['shadow_exit_suppressed'] = True
        result_out['exit_intent_only'] = bool(
            isinstance(link_record, dict) and link_record.get('execution_allowed') is True
        )
    elif verified_shadow_revoke and _can_auto_shadow_exit(link_record, ep_meta, rev_decision):
        try:
            with _short_writer(d):
                _resume_revoke_action(d, episode, frozen, rev_decision)
            sx_rec = _ensure_shadow_exit_terminal(
                d,
                hand,
                episode,
                frozen,
                link_record,
                rev_decision,
                service=service,
                series_rows=series_rows,
                review_snapshot=review_snapshot,
                live_execution_active=bool(real_execution_context),
            )
            result_out['shadow_exit'] = sx_rec
            result_out['active_monitoring_stopped'] = True
            result_out['live_execution_active'] = bool(real_execution_context)
        except Exception as exc:
            result_out['shadow_action_error'] = f'{type(exc).__name__}: {str(exc)[:180]}'
    else:
        result_out['exit_intent_only'] = bool(
            parsed.get('verdict') == 'REVOKE'
            and isinstance(link_record, dict)
            and link_record.get('execution_allowed') is True
        )
    return result_out


def _is_live_production_mode(exec_status_path=None, *, now_ms=None) -> bool:
    """Return True when production LIVE mainnet mode is configured via env or fresh coordinator public_status.json."""
    return (
        exec_contracts.resolve_runtime_exec_mode(exec_status_path=exec_status_path, now_ms=now_ms)
        in exec_contracts.LIVE_PRODUCTION_MODES
    )


def _resolve_eff_live_mode(live_mode, real_execution_context, *, exec_status_path=None, now_ms=None) -> bool:
    if isinstance(live_mode, bool):
        return live_mode
    ctx_mode = real_execution_context.get('mode') if isinstance(real_execution_context, dict) else None
    return (
        exec_contracts.resolve_runtime_exec_mode(
            context_mode=ctx_mode,
            exec_status_path=exec_status_path,
            now_ms=now_ms,
        )
        in exec_contracts.LIVE_PRODUCTION_MODES
    )


def archive_settled_live_executions(d, settled_ledger_path=None, *, exec_status_path=None, service=None):
    """Idempotently archive settled LIVE execution episodes from settled_ledger.json into original P5 dossiers once only."""
    cand = settled_ledger_path or os.environ.get('ASTRA_EXEC_SETTLED_LEDGER_PATH')
    if not cand:
        status_ref = exec_status_path or os.environ.get('ASTRA_EXEC_STATUS_PATH')
        if status_ref:
            cand = Path(status_ref).parent / 'settled_ledger.json'
        else:
            default_ledger = Path('/var/lib/xxproject/execution/settled_ledger.json')
            cand = default_ledger if default_ledger.is_file() else None
    if not cand:
        return []
    ledger_file = Path(cand)
    if not ledger_file.is_file():
        return []
    try:
        doc = json.loads(ledger_file.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return []
    if not isinstance(doc, dict) or doc.get('schema') != 'astra_exec_settled_ledger@1.0.0':
        return []
    episodes = doc.get('episodes')
    if not isinstance(episodes, list):
        return []

    archived_rows = []
    for item in episodes:
        if not isinstance(item, dict):
            continue
        if (
            str(item.get('mode') or '').strip().upper() not in {'LIVE', 'MAINNET'}
            or item.get('cashflow_settled') is not True
            or item.get('inventory_cleared') is not True
            or int(item.get('trades_missing_tx_log_count') or 0) != 0
            or (item.get('terminal_outcome') == 'ABORTED_ZERO_FILL' and not _has_real_live_fill(item))
        ):
            continue
        exec_ep_id_raw = str(item.get('episode_id') or '').strip()
        dossier_id_raw = str(item.get('dossier_id') or '').strip()
        hand_id_raw = str(item.get('hand_id') or '').strip()
        if not (exec_ep_id_raw and dossier_id_raw and hand_id_raw):
            continue
        try:
            exec_ep_id = dossier.key(exec_ep_id_raw)
            dossier_id = dossier.key(dossier_id_raw)
            hand_id = dossier.key(hand_id_raw)
        except ValueError:
            continue
        dossier_dir = d.root / 'dossiers' / dossier_id
        hand = dossier_dir / 'hands' / hand_id
        if not hand.is_dir():
            continue
        link_rec = optional(hand / 'tracking' / 'link.json')
        p5_ep_raw = item.get('p5_episode_id') or ((link_rec or {}).get('origin') or {}).get('dossier_episode_id')
        if not p5_ep_raw:
            continue
        try:
            p5_ep_id = dossier.key(str(p5_ep_raw))
        except ValueError:
            continue
        episode = dossier_dir / 'episodes' / p5_ep_id
        if not episode.is_dir():
            continue
        live_settle_path = hand / 'tracking' / 'live_settlement.json'
        ev_id = f'live_archive_{exec_ep_id}'
        ev_path = episode / 'events' / f'{ev_id}.json'

        existing_live = None
        if live_settle_path.is_file():
            existing_live, live_err = _optional_tolerant(live_settle_path)
            if (live_err is not None or not isinstance(existing_live, dict)
                    or existing_live.get('exec_episode_id') != exec_ep_id_raw
                    or existing_live.get('dossier_id') != dossier_id
                    or existing_live.get('hand_id') != hand_id
                    or existing_live.get('p5_episode_id') != p5_ep_id):
                continue
        existing_ev = None
        if ev_path.is_file():
            existing_ev, ev_err = _optional_tolerant(ev_path)
            if (ev_err is not None or not isinstance(existing_ev, dict)
                    or (existing_ev.get('body') or {}).get('exec_episode_id') != exec_ep_id_raw):
                continue

        manifest_doc, _ = _optional_tolerant(dossier_dir / 'manifest.json')
        manifest_has_hand = isinstance(manifest_doc, dict) and hand_id in (manifest_doc.get('live_archived_hands') or [])
        ledger_obj = item.get('ledger') if isinstance(item.get('ledger'), dict) else {}
        candidate_live_body = dict(
            actual_exit_reason=item.get('actual_exit_reason'),
            terminal_outcome=item.get('terminal_outcome'),
            final_phase=item.get('phase'),
            realized_pnl_btc=item.get('realized_pnl_btc'),
            actual_fees_btc=item.get('actual_fees_btc'),
            settlement_pnl_btc=item.get('settlement_pnl_btc'),
            cashflow_btc=item.get('cashflow_btc'),
            ep_filled_btc=item.get('ep_filled_btc'),
            es_filled_btc=item.get('es_filled_btc'),
            matched_qty_btc=item.get('matched_qty_btc'),
            matched_net_credit_btc=item.get('matched_net_credit_btc'),
            trades=ledger_obj.get('trades') if isinstance(ledger_obj.get('trades'), list) else [],
            two_stage_settlement=ledger_obj.get('two_stage_settlement'),
            settled_at_ms=item.get('updated_at_ms'),
        )
        effective_live = _effective_live_settlement(hand) if existing_live is not None else None
        existing_revs = (
            dossier.valid_live_settlement_revisions(
                hand, existing_live, str(effective_live.get('original_live_settlement_sha256') or '')
            )
            if (existing_live is not None and effective_live is not None)
            else []
        )
        missing_rev_events = [
            rev for rev in existing_revs
            if not (episode / 'events' / f"live_rev_{exec_ep_id}_{int(rev['revision_seq']):04d}.json").is_file()
        ]
        manifest_rev_count = (
            int(((manifest_doc or {}).get('live_archived_revisions') or {}).get(hand_id) or 0)
            if isinstance(manifest_doc, dict)
            else 0
        )
        cur_rev_count = int((effective_live or {}).get('revision_count') or 0)
        stale_adm_rej = (hand / 'tracking' / 'admission_reject.json').is_file()
        pending_diffs = _live_revision_diffs(effective_live, candidate_live_body) if effective_live is not None else {}
        need_live = existing_live is None
        need_ev = existing_ev is None
        need_rev = bool(pending_diffs)
        need_rev_events = bool(missing_rev_events)
        need_summary = need_live or need_ev or need_rev or need_rev_events or (not manifest_has_hand) or (manifest_rev_count != cur_rev_count)
        need_traj = _needs_live_trajectory_archive(hand, link_rec)

        if not (need_live or need_ev or need_rev or need_summary or stale_adm_rej):
            if service is not None and need_traj:
                try:
                    service('stop', {'dossier_id': dossier_id, 'hand_id': hand_id})
                except Exception:
                    pass
                try:
                    exported = service('export', {'dossier_id': dossier_id, 'hand_id': hand_id})
                    if (isinstance(exported, dict) and isinstance(exported.get('episode'), dict)
                            and exported['episode'].get('status') in {'stopped', 'expired'}):
                        publish_non_shadow_trajectory_archive(
                            d, hand, exported, archive_basis='LIVE_EXECUTION_SETTLED', now_ms=d.clock()
                        )
                except Exception:
                    pass
            continue

        settled_at_ms = item.get('updated_at_ms')
        wrote_any = False
        rev_written = False
        conflict_abort = False
        with _short_writer(d):
            if live_settle_path.is_file():
                cur_live, cur_live_err = _optional_tolerant(live_settle_path)
                if (cur_live_err is not None or not isinstance(cur_live, dict)
                        or cur_live.get('exec_episode_id') != exec_ep_id_raw
                        or cur_live.get('dossier_id') != dossier_id
                        or cur_live.get('hand_id') != hand_id
                        or cur_live.get('p5_episode_id') != p5_ep_id):
                    conflict_abort = True
            if not conflict_abort and ev_path.is_file():
                cur_ev, cur_ev_err = _optional_tolerant(ev_path)
                if (cur_ev_err is not None or not isinstance(cur_ev, dict)
                        or (cur_ev.get('body') or {}).get('exec_episode_id') != exec_ep_id_raw):
                    conflict_abort = True
            if not conflict_abort:
                stale_arch = hand / 'tracking' / 'admission_reject.json'
                if stale_arch.is_file():
                    stale_arch.unlink(missing_ok=True)
                    wrote_any = True
                cur_manifest, _ = _optional_tolerant(dossier_dir / 'manifest.json')
                cur_has_hand = isinstance(cur_manifest, dict) and hand_id in (cur_manifest.get('live_archived_hands') or [])
                cur_manifest_rev_count = (
                    int(((cur_manifest or {}).get('live_archived_revisions') or {}).get(hand_id) or 0)
                    if isinstance(cur_manifest, dict)
                    else 0
                )
                do_live = not live_settle_path.is_file()
                do_ev = not ev_path.is_file()
                cur_eff = _effective_live_settlement(hand) if live_settle_path.is_file() else None
                archived_at_ms = d.clock()
                obs_ts = settled_at_ms if (type(settled_at_ms) is int and settled_at_ms <= archived_at_ms) else archived_at_ms
                if cur_eff is not None and live_settle_path.is_file():
                    cur_base_sha = str(cur_eff.get('original_live_settlement_sha256') or '')
                    if cur_base_sha:
                        for rev_doc in dossier.valid_live_settlement_revisions(hand, cur_eff, cur_base_sha):
                            seq_i = int(rev_doc['revision_seq'])
                            miss_ev_id = f'live_rev_{exec_ep_id}_{seq_i:04d}'
                            if not (episode / 'events' / f'{miss_ev_id}.json').is_file():
                                rev_at_i = int(rev_doc['revised_at_ms'])
                                rev_obs_ts = settled_at_ms if (type(settled_at_ms) is int and settled_at_ms <= rev_at_i) else rev_at_i
                                rev_body_rec = dict(
                                    revision_id=rev_doc.get('revision_id'),
                                    revision_seq=seq_i,
                                    exec_episode_id=exec_ep_id_raw,
                                    changed_fields=list(rev_doc.get('changed_fields') or []),
                                    actual_exit_reason=rev_doc.get('actual_exit_reason'),
                                    terminal_outcome=rev_doc.get('terminal_outcome'),
                                    realized_pnl_btc=rev_doc.get('realized_pnl_btc'),
                                    actual_fees_btc=rev_doc.get('actual_fees_btc'),
                                    settlement_pnl_btc=rev_doc.get('settlement_pnl_btc'),
                                    cashflow_btc=rev_doc.get('cashflow_btc'),
                                )
                                d.event(episode, miss_ev_id, 'LIVE_EXECUTION_REVISED', rev_body_rec, observed=rev_obs_ts, available=rev_at_i)
                                wrote_any = True
                cur_diffs = _live_revision_diffs(cur_eff, candidate_live_body) if cur_eff is not None else {}
                do_rev = bool(cur_diffs) and live_settle_path.is_file()
                expected_rev_count = int((cur_eff or {}).get('revision_count') or 0) + (1 if do_rev else 0)
                do_summary = do_live or do_ev or do_rev or wrote_any or not cur_has_hand or (cur_manifest_rev_count != expected_rev_count)
                if do_live:
                    live_payload = dict(
                        schema='live_execution_archive@1',
                        exec_episode_id=exec_ep_id_raw,
                        dossier_id=dossier_id,
                        hand_id=hand_id,
                        p5_episode_id=p5_ep_id,
                        mode=item.get('mode'),
                        **candidate_live_body,
                        archived_at_ms=archived_at_ms,
                    )
                    dossier.write(live_settle_path, dossier.encode(live_payload), replace=False)
                    wrote_any = True
                if do_ev:
                    ev_body = dict(
                        exec_episode_id=exec_ep_id_raw,
                        actual_exit_reason=item.get('actual_exit_reason'),
                        terminal_outcome=item.get('terminal_outcome'),
                        realized_pnl_btc=item.get('realized_pnl_btc'),
                        actual_fees_btc=item.get('actual_fees_btc'),
                        settlement_pnl_btc=item.get('settlement_pnl_btc'),
                        cashflow_btc=item.get('cashflow_btc'),
                    )
                    d.event(episode, ev_id, 'LIVE_EXECUTION_ARCHIVED', ev_body, observed=obs_ts, available=archived_at_ms)
                    wrote_any = True
                if do_rev and cur_eff is not None:
                    base_sha = str(cur_eff.get('original_live_settlement_sha256') or dossier.sha(live_settle_path.read_bytes()))
                    prev_seq = int(cur_eff.get('revision_seq') or cur_eff.get('revision_count') or 0)
                    next_seq = prev_seq + 1
                    rev_id = dossier.identity('lrev', exec_ep_id_raw, base_sha, next_seq, candidate_live_body)
                    rev_payload = dict(
                        schema='live_execution_archive_revision@1',
                        revision_id=rev_id,
                        revision_seq=next_seq,
                        exec_episode_id=exec_ep_id_raw,
                        dossier_id=dossier_id,
                        hand_id=hand_id,
                        p5_episode_id=p5_ep_id,
                        base_live_settlement_sha256=base_sha,
                        previous_revision_id=cur_eff.get('revision_id'),
                        changed_fields=sorted(cur_diffs.keys()),
                        diffs=cur_diffs,
                        **candidate_live_body,
                        revised_at_ms=archived_at_ms,
                    )
                    rev_file = hand / 'tracking' / 'live_settlement_revisions' / f'rev_{next_seq:04d}_{rev_id}.json'
                    dossier.write(rev_file, dossier.encode(rev_payload), replace=False)
                    rev_ev_id = f'live_rev_{exec_ep_id}_{next_seq:04d}'
                    rev_ev_body = dict(
                        revision_id=rev_id,
                        revision_seq=next_seq,
                        exec_episode_id=exec_ep_id_raw,
                        changed_fields=sorted(cur_diffs.keys()),
                        actual_exit_reason=item.get('actual_exit_reason'),
                        terminal_outcome=item.get('terminal_outcome'),
                        realized_pnl_btc=item.get('realized_pnl_btc'),
                        actual_fees_btc=item.get('actual_fees_btc'),
                        settlement_pnl_btc=item.get('settlement_pnl_btc'),
                        cashflow_btc=item.get('cashflow_btc'),
                    )
                    d.event(episode, rev_ev_id, 'LIVE_EXECUTION_REVISED', rev_ev_body, observed=obs_ts, available=archived_at_ms)
                    wrote_any = True
                    rev_written = True
                if do_summary:
                    exp_doc = optional(hand / 'expected.json')
                    if isinstance(exp_doc, dict) and type(exp_doc.get('expiry_ms')) is int:
                        d.summary(exp_doc['expiry_ms'])
                        wrote_any = True
        if conflict_abort:
            continue

        if service is not None:
            try:
                service('stop', {'dossier_id': dossier_id, 'hand_id': hand_id})
            except Exception:
                pass
            if _needs_live_trajectory_archive(hand, link_rec):
                try:
                    exported = service('export', {'dossier_id': dossier_id, 'hand_id': hand_id})
                    if (isinstance(exported, dict) and isinstance(exported.get('episode'), dict)
                            and exported['episode'].get('status') in {'stopped', 'expired'}):
                        publish_non_shadow_trajectory_archive(
                            d, hand, exported, archive_basis='LIVE_EXECUTION_SETTLED', now_ms=d.clock()
                        )
                except Exception:
                    pass
        if not wrote_any:
            continue
        archived_rows.append(dict(
            state='LIVE_EXECUTION_REVISED' if (rev_written and not do_live) else 'LIVE_EXECUTION_ARCHIVED',
            dossier_id=dossier_id,
            hand_id=hand_id,
            p5_episode_id=p5_ep_id,
            exec_episode_id=exec_ep_id_raw,
            actual_exit_reason=item.get('actual_exit_reason'),
            terminal_outcome=item.get('terminal_outcome'),
            realized_pnl_btc=item.get('realized_pnl_btc'),
        ))
    return archived_rows


def _load_fresh_exec_status(exec_status_path, *, now_ms=None):
    """Read and validate coordinator public_status.json freshness without raising."""
    return exec_contracts.load_fresh_exec_status(exec_status_path, now_ms=now_ms)


def _is_live_gate_enforced(live_mode, real_execution_context, exec_status_path=None, *, now_ms=None) -> bool:
    """Return True whenever real execution gating (LIVE / MAINNET / TESTNET) applies."""
    if live_mode is True:
        return True
    ctx_mode = real_execution_context.get('mode') if isinstance(real_execution_context, dict) else None
    return (
        exec_contracts.resolve_runtime_exec_mode(
            context_mode=ctx_mode,
            exec_status_path=exec_status_path,
            now_ms=now_ms,
        )
        in exec_contracts.REAL_EXEC_GATE_MODES
    )


def _resolve_real_exec_scope_and_es_anchor(
    exec_status_path,
    *,
    real_execution_context,
    dossier_id: str,
    hand_id: str,
    p5_episode_id: str,
    short_instrument: str,
    now_ms: int,
    cutoff_ms: int,
    live_gate_enforced: bool,
) -> dict[str, Any]:
    """Resolve current execution episode scope and earliest confirmed real ES fill anchor from ledger.trades."""
    import math
    if not live_gate_enforced:
        return {
            'position_scope': 'SHADOW_ONLY',
            'es_fill_anchor': {'status': 'SHADOW_ONLY'},
            'exec_episode_id': None,
        }

    payload = _load_fresh_exec_status(exec_status_path, now_ms=now_ms)
    if not isinstance(payload, dict):
        return {
            'position_scope': 'LIVE_UNKNOWN_SCOPE',
            'es_fill_anchor': {'status': 'UNKNOWN', 'reason': 'exec_status_missing_or_stale'},
            'exec_episode_id': None,
        }
    st_mode = str(payload.get('mode') or '').strip().upper()
    if st_mode not in {'LIVE', 'MAINNET', 'TESTNET'}:
        return {
            'position_scope': 'LIVE_UNKNOWN_SCOPE',
            'es_fill_anchor': {'status': 'UNKNOWN', 'reason': f'exec_status_mode_invalid:{st_mode or "empty"}'},
            'exec_episode_id': None,
        }

    active = payload.get('active_episode')
    if isinstance(active, dict) and str(active.get('hand_id') or '') == str(hand_id):
        ep_id = str(active.get('episode_id') or '').strip()
        act_dos = str(active.get('dossier_id') or '').strip()
        act_p5_ep = str(active.get('p5_episode_id') or '').strip()
        act_short = str(active.get('short_instrument') or '').strip()
        if (
            (act_dos and act_dos != str(dossier_id))
            or (act_p5_ep and act_p5_ep != str(p5_episode_id))
            or (act_short and act_short != str(short_instrument))
            or not ep_id
            or active.get('cashflow_settled') is True
        ):
            return {
                'position_scope': 'LIVE_UNKNOWN_SCOPE',
                'es_fill_anchor': {'status': 'UNKNOWN', 'reason': 'exec_episode_identity_mismatch'},
                'exec_episode_id': ep_id or None,
            }

        ledger = active.get('ledger')
        trades = ledger.get('trades') if isinstance(ledger, dict) else None
        if not isinstance(trades, list):
            return {
                'position_scope': 'LIVE_UNKNOWN_SCOPE',
                'es_fill_anchor': {'status': 'UNKNOWN', 'reason': 'exec_ledger_trades_missing'},
                'exec_episode_id': ep_id,
            }

        valid_es_fills: list[tuple[int, float, str]] = []
        seen_tids: set[str] = set()
        for tr in trades:
            if not isinstance(tr, dict):
                return {
                    'position_scope': 'LIVE_UNKNOWN_SCOPE',
                    'es_fill_anchor': {'status': 'UNKNOWN', 'reason': 'malformed_trade_record'},
                    'exec_episode_id': ep_id,
                }
            if str(tr.get('purpose') or '').upper() != 'ES':
                continue
            tid = str(tr.get('trade_id') or '').strip()
            if tid and tid in seen_tids:
                continue
            direction = str(tr.get('direction') or '').lower()
            inst = str(tr.get('instrument_name') or '').strip()
            ts_ms = tr.get('timestamp_ms')
            raw_qty = tr.get('qty_btc')
            if isinstance(raw_qty, bool):
                qty_val = float('nan')
            else:
                try:
                    qty_val = float(raw_qty)
                except (ValueError, TypeError):
                    qty_val = float('nan')
            if (
                direction != 'sell'
                or inst != str(short_instrument)
                or not math.isfinite(qty_val)
                or qty_val <= 0.0
                or type(ts_ms) is not int
                or ts_ms <= 0
                or ts_ms > cutoff_ms
            ):
                return {
                    'position_scope': 'LIVE_UNKNOWN_SCOPE',
                    'es_fill_anchor': {'status': 'UNKNOWN', 'reason': 'invalid_or_future_es_trade_record'},
                    'exec_episode_id': ep_id,
                }
            if tid:
                seen_tids.add(tid)
            valid_es_fills.append((ts_ms, qty_val, tid))

        if valid_es_fills:
            first_es_ts = min(item[0] for item in valid_es_fills)
            total_qty = sum(item[1] for item in valid_es_fills)
            return {
                'position_scope': 'POST_ES_POSITION',
                'es_fill_anchor': {
                    'status': 'CONFIRMED',
                    'first_es_fill_at_ms': first_es_ts,
                    'es_qty_btc': round(total_qty, 8),
                    'short_instrument': short_instrument,
                    'exec_episode_id': ep_id,
                    'fill_count': len(valid_es_fills),
                },
                'exec_episode_id': ep_id,
            }

        try:
            es_filled_f = float(active.get('es_filled_btc') or 0.0)
            short_pos_f = abs(float(active.get('short_pos_btc') or 0.0))
            matched_f = float(active.get('matched_qty_btc') or 0.0)
        except (ValueError, TypeError):
            es_filled_f = short_pos_f = matched_f = float('nan')
        cmds = active.get('commands') if isinstance(active.get('commands'), list) else []
        es_cmd_has_fill = any(
            isinstance(c, dict)
            and str(c.get('purpose') or '').upper() == 'ES'
            and dossier.player.number(c.get('filled_amount') or 0) not in (None, 0.0)
            and float(c.get('filled_amount') or 0) > 0.0
            for c in cmds
        )
        es_inflight = any(
            isinstance(c, dict)
            and str(c.get('purpose') or '').upper() == 'ES'
            and str(c.get('status') or '') in {'PREPARED_UNKNOWN', 'SUBMIT_UNKNOWN', 'OPEN', 'CANCEL_UNKNOWN'}
            for c in cmds
        )
        if (
            str(active.get('phase') or '') == 'ENTRY'
            and payload.get('facts_asof_ms') is not None
            and math.isfinite(es_filled_f) and es_filled_f == 0.0
            and math.isfinite(short_pos_f) and short_pos_f == 0.0
            and math.isfinite(matched_f) and matched_f == 0.0
            and not es_cmd_has_fill
            and not bool(active.get('cashflow_settled'))
        ):
            return {
                'position_scope': 'PRE_ES_INFLIGHT' if es_inflight else 'PRE_ES_CONFIRMED',
                'es_fill_anchor': {
                    'status': 'NONE_CONFIRMED',
                    'short_instrument': short_instrument,
                    'exec_episode_id': ep_id,
                },
                'exec_episode_id': ep_id,
            }

        return {
            'position_scope': 'LIVE_UNKNOWN_SCOPE',
            'es_fill_anchor': {'status': 'UNKNOWN', 'reason': 'es_fill_anchor_unavailable_or_invalid'},
            'exec_episode_id': ep_id,
        }

    history = payload.get('history_episodes') if isinstance(payload.get('history_episodes'), list) else []
    for hist in history:
        if isinstance(hist, dict) and str(hist.get('hand_id') or '') == str(hand_id):
            return {
                'position_scope': 'LIVE_UNKNOWN_SCOPE',
                'es_fill_anchor': {'status': 'UNKNOWN', 'reason': 'hand_already_in_exec_history'},
                'exec_episode_id': str(hist.get('episode_id') or '').strip() or None,
            }

    return {
        'position_scope': 'PRE_ENTRY_NO_ES',
        'es_fill_anchor': {'status': 'NONE_CONFIRMED', 'short_instrument': short_instrument},
        'exec_episode_id': None,
    }


def evaluate_post_es_touch(*, contract, es_fill_at_ms, evidence_cutoff_ms, index_path) -> dict[str, Any]:
    """Evaluate short-strike touch strictly from post-ES closed eligible index_path samples up to evidence_cutoff_ms."""
    if not isinstance(contract, dict):
        return {'status': 'UNKNOWN', 'qualified': False, 'reason': 'invalid_contract'}
    side = str(contract.get('side') or '').strip().lower()
    strike = dossier.player.number(contract.get('short_strike_usd'))
    expiry_ms = contract.get('expiry_ms')
    if side not in {'put', 'call'} or strike is None or strike <= 0 or type(expiry_ms) is not int:
        return {'status': 'UNKNOWN', 'qualified': False, 'reason': 'invalid_contract'}
    if (
        type(es_fill_at_ms) is not int
        or es_fill_at_ms <= 0
        or es_fill_at_ms >= expiry_ms
        or type(evidence_cutoff_ms) is not int
        or es_fill_at_ms > evidence_cutoff_ms
    ):
        return {'status': 'UNKNOWN', 'qualified': False, 'reason': 'invalid_es_anchor_or_cutoff'}
    if (
        not isinstance(index_path, dict)
        or index_path.get('index_name') != 'btc_usd'
        or index_path.get('expiry_ms') != expiry_ms
        or not isinstance(index_path.get('points'), list)
    ):
        return {'status': 'UNKNOWN', 'qualified': False, 'reason': 'index_path_unavailable_or_mismatch'}

    try:
        semantics = dossier.player._chart_semantics(index_path)
    except ValueError:
        return {'status': 'UNKNOWN', 'qualified': False, 'reason': 'unsupported_index_timestamp_semantics'}
    chart_delay = dossier.MINUTE if semantics in dossier.player._CHART_DELAY_SEMANTICS else 0
    min_valid_ts = (es_fill_at_ms // dossier.MINUTE + 1) * dossier.MINUTE
    max_valid_ts = min(evidence_cutoff_ms - chart_delay, expiry_ms - 1)
    if max_valid_ts < min_valid_ts:
        return {
            'status': 'UNKNOWN',
            'qualified': False,
            'reason': 'no_post_es_eligible_minute_yet',
            'min_valid_ts': min_valid_ts,
            'max_valid_ts': max_valid_ts,
        }

    valid_by_ts: dict[int, float] = {}
    for row in index_path.get('points') or ():
        if not isinstance(row, (list, tuple)) or len(row) != 2:
            continue
        ts, px = row
        if type(ts) is not int:
            continue
        if ts < min_valid_ts or ts > max_valid_ts:
            continue
        p_val = dossier.player.number(px)
        if p_val is None or p_val <= 0:
            continue
        valid_by_ts[ts] = float(p_val)

    if not valid_by_ts:
        return {
            'status': 'UNKNOWN',
            'qualified': False,
            'reason': 'no_valid_post_es_index_samples',
            'min_valid_ts': min_valid_ts,
            'max_valid_ts': max_valid_ts,
        }

    ordered_pts = sorted(valid_by_ts.items())
    touch_pts = [
        (ts, px)
        for ts, px in ordered_pts
        if (px <= float(strike) if side == 'put' else px >= float(strike))
    ]
    worst_t, worst_p = (
        min(ordered_pts, key=lambda item: (item[1], item[0]))
        if side == 'put'
        else max(ordered_pts, key=lambda item: (item[1], -item[0]))
    )
    worst_margin_pct = round(
        ((worst_p - float(strike)) if side == 'put' else (float(strike) - worst_p)) / float(strike) * 100.0,
        4,
    )
    max_expected_min = (max_valid_ts // dossier.MINUTE) * dossier.MINUTE
    expected_minutes = list(range(min_valid_ts, max_expected_min + 1, dossier.MINUTE))
    covered_minutes = [m for m in expected_minutes if m in valid_by_ts]

    if touch_pts:
        wt, wp = touch_pts[0]
        return {
            'status': 'CONFIRMED_TOUCHED',
            'qualified': True,
            'witness_point': {'timestamp_ms': wt, 'price_usd': wp},
            'worst_post_es_point': {'timestamp_ms': worst_t, 'price_usd': worst_p},
            'post_es_min_margin_pct': worst_margin_pct,
            'covered_minutes': len(covered_minutes),
            'expected_minutes': len(expected_minutes),
            'min_valid_ts': min_valid_ts,
            'max_valid_ts': max_valid_ts,
            'semantics': semantics,
        }

    full_coverage = bool(expected_minutes) and (len(covered_minutes) == len(expected_minutes))
    if full_coverage:
        return {
            'status': 'NOT_OBSERVED_SUFFICIENT_COVERAGE',
            'qualified': False,
            'witness_point': None,
            'worst_post_es_point': {'timestamp_ms': worst_t, 'price_usd': worst_p},
            'post_es_min_margin_pct': worst_margin_pct,
            'covered_minutes': len(covered_minutes),
            'expected_minutes': len(expected_minutes),
            'min_valid_ts': min_valid_ts,
            'max_valid_ts': max_valid_ts,
            'semantics': semantics,
        }

    return {
        'status': 'UNKNOWN',
        'qualified': False,
        'reason': 'incomplete_post_es_minute_coverage',
        'witness_point': None,
        'worst_post_es_point': {'timestamp_ms': worst_t, 'price_usd': worst_p},
        'post_es_min_margin_pct': worst_margin_pct,
        'covered_minutes': len(covered_minutes),
        'expected_minutes': len(expected_minutes),
        'min_valid_ts': min_valid_ts,
        'max_valid_ts': max_valid_ts,
        'semantics': semantics,
    }


def _build_hold_evidence_manifest(
    *,
    contract,
    frozen_entry_at_ms: int,
    es_anchor: Mapping[str, Any],
    touch_eval: Mapping[str, Any],
    batch: Sequence[Mapping[str, Any]],
    ctx: Mapping[str, Any],
    t0_metrics: Mapping[str, Any] | None = None,
    last_review: Mapping[str, Any] | None = None,
    checks_count: int = 0,
    ep_events: Sequence[Mapping[str, Any]],
    ard_comparison: Mapping[str, Any] | None,
    quote_info: Mapping[str, Any] | None,
    at: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build compact channel-qualified evidence_manifest and live_clock_context bound to cutoff `at`."""
    ev_refs: list[dict[str, Any]] = []
    cnt_refs: list[dict[str, Any]] = []
    latest_m = ctx.get('latest_m') if isinstance(ctx.get('latest_m'), Mapping) else {}
    t0_m = t0_metrics if isinstance(t0_metrics, Mapping) else {}
    last_r = last_review if isinstance(last_review, Mapping) else {}
    post_spots = ctx.get('post_spots') or []
    post_dists = ctx.get('post_dists') or []
    latest_spot = post_spots[-1] if post_spots else latest_m.get('spot_usd')
    latest_dist = post_dists[-1] if post_dists else latest_m.get('short_distance_pct')
    latest_obs_ts = review._row_ts(latest_m) or (touch_eval.get('max_valid_ts') if isinstance(touch_eval.get('max_valid_ts'), int) else None)
    side = str(contract.get('side') or '').lower()
    strike = dossier.player.number(contract.get('short_strike_usd'))

    first_es_ts = es_anchor.get('first_es_fill_at_ms')
    anchor_floor = first_es_ts if isinstance(first_es_ts, int) and first_es_ts > 0 else frozen_entry_at_ms

    # E1: Post-ES path / margin observation (only if actual new observation after anchor_floor)
    worst_pt = touch_eval.get('worst_post_es_point') if isinstance(touch_eval.get('worst_post_es_point'), Mapping) else None
    if worst_pt is not None and isinstance(worst_pt.get('timestamp_ms'), int):
        w_ts = worst_pt['timestamp_ms']
        w_px = worst_pt.get('price_usd')
        e1_delay = dossier.MINUTE if touch_eval.get('semantics') in dossier.player._CHART_DELAY_SEMANTICS else 0
        ev_refs.append({
            'id': 'E1',
            'channel': 'index_path',
            'qualification': 'QUALIFIED_ACTIVE',
            'qualified': True,
            'is_new_info': True,
            'usable_for_revoke_new_ref': True,
            'observed_at_ms': w_ts,
            'available_at_ms': w_ts + e1_delay,
            'window': f"{dossier.utc(anchor_floor).strftime('%H:%M')}~{dossier.utc(at).strftime('%H:%M')}Z",
            'summary': (
                f"ES后最不利有效采样 {w_px:,.2f} USD（余量 {touch_eval.get('post_es_min_margin_pct')}%；"
                f"当前指数 {latest_spot:,.2f} / 余量 {latest_dist:.2f}%）"
                if dossier.player.number(latest_spot) is not None and dossier.player.number(latest_dist) is not None
                else f"ES后最不利有效采样 {w_px:,.2f} USD（余量 {touch_eval.get('post_es_min_margin_pct')}%）"
            ),
        })
    elif isinstance(latest_obs_ts, int) and latest_obs_ts <= at and dossier.player.number(latest_spot) is not None:
        is_new_track = latest_obs_ts > anchor_floor
        ev_refs.append({
            'id': 'E1',
            'channel': 'tracker_path',
            'qualification': 'QUALIFIED_ACTIVE' if is_new_track else 'BASELINE',
            'qualified': is_new_track,
            'is_new_info': is_new_track,
            'usable_for_revoke_new_ref': is_new_track,
            'observed_at_ms': latest_obs_ts,
            'available_at_ms': latest_obs_ts,
            'summary': f"追踪现价 {latest_spot:,.2f} USD，短腿余量 {latest_dist:.2f}%",
        })

    # E2: Spot flow channel (strictly qualified per channel; mark cross-entry rolling window truthfully)
    flow_qual_st = ctx.get('flow_qual_status') or 'UNKNOWN'
    cur_flow_ok = bool(ctx.get('cur_flow_qualified'))
    flow_asof = latest_m.get('flow_asof_ms') if isinstance(latest_m.get('flow_asof_ms'), int) else None
    flow_basis = latest_m.get('flow_window_basis') if isinstance(latest_m.get('flow_window_basis'), Mapping) else {}
    flow_start_ms = flow_basis.get('start_ms') if isinstance(flow_basis.get('start_ms'), int) else None
    flow_avail = flow_basis.get('available_at_ms') if isinstance(flow_basis.get('available_at_ms'), int) else flow_asof
    crosses_es = bool(isinstance(first_es_ts, int) and isinstance(flow_start_ms, int) and flow_start_ms < first_es_ts)
    if flow_asof is not None and flow_asof <= at and (flow_avail is None or flow_avail <= at):
        t0_flow_asof = t0_m.get('flow_asof_ms') if isinstance(t0_m.get('flow_asof_ms'), int) else 0
        last_rev_flow_asof = last_r.get('flow_asof_ms') if isinstance(last_r.get('flow_asof_ms'), int) else 0
        flow_baseline_ts = max(anchor_floor, t0_flow_asof, last_rev_flow_asof)
        prev_basis = last_r.get('flow_window_basis') if isinstance(last_r.get('flow_window_basis'), Mapping) else {}
        same_snapshot_vals = bool(
            last_r
            and last_r.get('flow_cvd_4h') is not None
            and latest_m.get('flow_cvd_4h') == last_r.get('flow_cvd_4h')
            and latest_m.get('flow_direction') == last_r.get('flow_direction')
            and flow_basis.get('last_bar_index') is not None
            and flow_basis.get('last_bar_index') == prev_basis.get('last_bar_index')
        )
        flow_new = bool(cur_flow_ok and flow_asof > flow_baseline_ts and not same_snapshot_vals)
        ev_refs.append({
            'id': 'E2',
            'channel': 'spot_flow',
            'qualification': str(flow_qual_st),
            'qualified': cur_flow_ok,
            'is_new_info': flow_new,
            'usable_for_revoke_new_ref': cur_flow_ok,
            'observed_at_ms': flow_asof,
            'available_at_ms': flow_avail or flow_asof,
            'window': (
                f"{dossier.utc(flow_start_ms).strftime('%H:%M')}~{dossier.utc(flow_asof).strftime('%H:%M')}Z"
                + (" [跨建仓滚动]" if crosses_es else "")
                if flow_start_ms else None
            ),
            'summary': (
                f"现货流 {latest_m.get('flow_direction')}（4h CVD {latest_m.get('flow_cvd_4h')}, 12h CVD {latest_m.get('flow_cvd_12h')}）"
                if cur_flow_ok else f"现货流资格 {flow_qual_st}（不可作新增流向依据）"
            ),
        })

    # E3: Pin / ARD comparison channel
    if isinstance(ard_comparison, Mapping):
        pm = str(ard_comparison.get('pin_eval_mode') or 'UNKNOWN')
        pin_ok = pm in {'same_measure_ard', 'position_only'} and ard_comparison.get('current_sample_available') is True
        pin_ts = ard_comparison.get('pin_computed_at_ms') or ard_comparison.get('check_at_ms')
        if isinstance(pin_ts, int) and pin_ts <= at:
            pin_changed = bool(ard_comparison.get('pin_price_changed'))
            pin_events = ard_comparison.get('new_neighborhood_events')
            pin_new = bool(pin_ok and (pin_changed or (isinstance(pin_events, list) and len(pin_events) > 0)))
            ev_refs.append({
                'id': 'E3',
                'channel': 'pin_structure',
                'qualification': f'OBSERVED_ALIGNED:{pm}' if pin_ok else pm,
                'qualified': pin_ok,
                'is_new_info': pin_new,
                'usable_for_revoke_new_ref': pin_ok,
                'observed_at_ms': pin_ts,
                'available_at_ms': pin_ts,
                'summary': (
                    f"Pin {ard_comparison.get('old_pin')} -> {ard_comparison.get('new_pin')}（模式 {pm}，迁移={pin_changed}）"
                    if pin_ok else f"Pin/ARD 状态 {pm}（不可用作有效迁移依据）"
                ),
            })

    # E4: Mechanical M1 status
    ev_refs.append({
        'id': 'E4',
        'channel': 'mechanical_m1',
        'qualification': 'PROGRAM_FACT',
        'qualified': True,
        'is_new_info': bool(ctx.get('prog_triggered')),
        'usable_for_revoke_new_ref': bool(ctx.get('prog_triggered')),
        'observed_at_ms': ctx.get('latest_chk_ms') if isinstance(ctx.get('latest_chk_ms'), int) else at,
        'available_at_ms': at,
        'summary': f"M1={ctx.get('mech_state')}（checks={int(checks_count)}）",
    })

    # Optional E5: Post-entry historical CORRECTION event if newly available after anchor_floor
    corr_evs = [
        ev for ev in ep_events
        if isinstance(ev, Mapping)
        and ev.get('kind') == 'CORRECTION'
        and isinstance(ev.get('recorded_at_ms'), int)
        and anchor_floor < ev['recorded_at_ms'] <= at
    ]
    if corr_evs:
        last_corr = corr_evs[-1]
        ev_refs.append({
            'id': 'E5',
            'channel': 'correction',
            'qualification': 'QUALIFIED_ACTIVE',
            'qualified': True,
            'is_new_info': True,
            'usable_for_revoke_new_ref': True,
            'observed_at_ms': last_corr.get('observed_at_ms') or last_corr['recorded_at_ms'],
            'available_at_ms': last_corr['recorded_at_ms'],
            'summary': f"持仓后更正事实：{str((last_corr.get('body') or {}).get('summary') or last_corr.get('event_id'))[:120]}",
        })

    # Optional E_OBS: quote summary is observe-only (cannot satisfy new_refs by itself)
    if isinstance(quote_info, Mapping) and quote_info.get('short_buyback_ask_btc') is not None:
        q_at = quote_info.get('short_quote_asof_ms') or at
        if isinstance(q_at, int) and q_at <= at:
            ev_refs.append({
                'id': 'E_OBS_QUOTE',
                'channel': 'observe_quote',
                'qualification': 'OBSERVE_ONLY',
                'qualified': False,
                'is_new_info': False,
                'usable_for_revoke_new_ref': False,
                'observed_at_ms': q_at,
                'available_at_ms': q_at,
                'summary': f"短腿买回参考Ask {quote_info.get('short_buyback_ask_btc')} BTC（仅供退出摩擦比较）",
            })

    # Explicit counterevidence candidates strictly from present card facts (program does not infer semantic sufficiency)
    if not ctx.get('prog_triggered') and ctx.get('mech_state') in {'INTACT', 'NOT_DUE'}:
        cnt_refs.append({'id': 'K1', 'channel': 'mechanical_m1', 'summary': f"M1={ctx.get('mech_state')}（尚未触发原机械破坏规则）"})
    spot_val = dossier.player.number(latest_spot)
    if spot_val is not None and strike is not None:
        outside_now = (spot_val > float(strike)) if side == 'put' else (spot_val < float(strike))
        if outside_now:
            cnt_refs.append({'id': 'K2', 'channel': 'index_spot', 'summary': f'当前现货/追踪指数 {spot_val:,.2f} 仍位于短腿 {strike:,.0f} 外侧'})
    if touch_eval.get('status') == 'NOT_OBSERVED_SUFFICIENT_COVERAGE':
        cnt_refs.append({'id': 'K3', 'channel': 'post_es_path', 'summary': 'ES成交后已覆盖分钟采样中暂未观测到触及短腿'})
    if cur_flow_ok:
        fdir = str(latest_m.get('flow_direction') or '').strip().lower()
        non_adverse = (fdir not in {'bearish', 'neutral_to_bearish'}) if side == 'put' else (fdir not in {'bullish', 'neutral_to_bullish'})
        if non_adverse and fdir:
            cnt_refs.append({'id': 'K4', 'channel': 'spot_flow', 'summary': f'当前对齐4h现货主动流为 {fdir}，非典型单边不利流'})
    if isinstance(ard_comparison, Mapping) and ard_comparison.get('pin_eval_mode') in {'same_measure_ard', 'position_only'} and ard_comparison.get('pin_price_changed') is False:
        cnt_refs.append({'id': 'K5', 'channel': 'pin_structure', 'summary': f'同口径参考 Pin 维持在 {ard_comparison.get("new_pin")} USD 未发生向短腿迁移'})

    b_trig = next((t for t in (batch or ()) if isinstance(t, Mapping) and t.get('category') == 'B'), None)
    b_margin = ((b_trig.get('facts') or {}).get('latest_short_distance_pct') if isinstance(b_trig, Mapping) else latest_dist)
    entry_reval_ev = next((e for e in reversed(ep_events) if isinstance(e, Mapping) and e.get('kind') == 'ENTRY_REVALIDATED'), None)
    reval_body = (entry_reval_ev.get('body') if isinstance(entry_reval_ev, Mapping) and isinstance(entry_reval_ev.get('body'), Mapping) else None)

    clock_ctx = {
        'frozen_entry_at_ms': frozen_entry_at_ms,
        'entry_revalidated': reval_body,
        'position_scope': 'POST_ES_POSITION' if es_anchor.get('status') == 'CONFIRMED' else es_anchor.get('status'),
        'es_fill_anchor': dict(es_anchor),
        'touch_evaluation': dict(touch_eval),
        'b_trigger_margin_pct': b_margin,
        'post_es_min_margin_pct': touch_eval.get('post_es_min_margin_pct'),
        'flow_crosses_es_entry': crosses_es,
        'flow_start_ms': flow_start_ms,
        'first_es_fill_at_ms': first_es_ts,
    }
    return {'evidence_refs': ev_refs, 'counter_refs': cnt_refs}, clock_ctx


def _resolve_live_execution_context_for_hand(exec_status_path, hand_name, now_ms=None):
    """Read coordinator public_status.json (read-only) and return normalized real_execution_context if hand is active and fresh."""
    import math
    payload = _load_fresh_exec_status(exec_status_path, now_ms=now_ms)
    if not isinstance(payload, dict):
        return None
    mode = str(payload.get('mode') or '').upper()
    if mode not in {'TESTNET', 'LIVE', 'MAINNET'}:
        return None
    active = payload.get('active_episode')
    if not isinstance(active, dict):
        return None
    if str(active.get('hand_id') or '') != str(hand_name) or bool(active.get('cashflow_settled')):
        return None
    phase = str(active.get('phase') or '')
    if phase in {'SHORT_LIABILITY_CLEARED', 'INVENTORY_CLEARED', 'CASHFLOW_SETTLED'} or (
        phase != 'ENTRY' and bool(active.get('short_liability_cleared'))
    ):
        return None
    if phase not in {'ENTRY', 'TP_MANAGED', 'EXIT_LATCHED'}:
        return None
    try:
        matched_qty = float(active.get('matched_qty_btc') or 0.0)
        short_pos = abs(float(active.get('short_pos_btc') or 0.0))
        prot_pos = abs(float(active.get('prot_pos_btc') or 0.0))
    except (ValueError, TypeError):
        return None
    if not (math.isfinite(matched_qty) and math.isfinite(short_pos) and math.isfinite(prot_pos)):
        return None
    # Residual long-only holdings with zero short obligation do not consume live hold-review budget.
    # On cold restart before first venue fetch (`facts_asof_ms is None`), preserve live context if `matched_qty > 0`.
    facts_known = payload.get('facts_asof_ms') is not None
    if phase != 'ENTRY' and short_pos <= 0.0 and (facts_known or matched_qty <= 0.0):
        return None
    ctx = {'live_episode_id': str(active.get('episode_id') or hand_name), 'mode': mode}
    entry_ms = active.get('entry_started_at_ms') or active.get('created_at_ms')
    if entry_ms is not None and not isinstance(entry_ms, bool):
        try:
            ctx['actual_entry_at_ms'] = int(entry_ms)
        except (ValueError, TypeError):
            pass
    if active.get('entry_spot_usd') is not None:
        try:
            spot_v = float(active['entry_spot_usd'])
            if math.isfinite(spot_v) and spot_v > 0:
                ctx['actual_spot_usd'] = spot_v
        except (ValueError, TypeError):
            pass
    qty_eff = matched_qty if matched_qty > 0.0 else short_pos
    if qty_eff > 0.0:
        ctx['actual_qty_btc'] = qty_eff
    if matched_qty > 0.0 and active.get('matched_net_credit_btc') is not None:
        try:
            net_c = float(active['matched_net_credit_btc']) / matched_qty
            if math.isfinite(net_c):
                ctx['actual_net_credit_per_btc'] = net_c
        except (ValueError, TypeError, ZeroDivisionError):
            pass
    return ctx


def sync(d, hand, service, *, index_path=None, check_due=False, archive_root=None,
         run_review=False, llm_config=None, debounce_ms=review.DEFAULT_DEBOUNCE_MS, cooldown_ms=review.DEFAULT_COOLDOWN_MS,
         soft_budget=2, real_execution_context=None, live_budget_path=None, live_mode=None, exec_status_path=None):
    """Copy the native tracker evidence; optionally run due fixed-clock checks and event-triggered hold reviews."""
    root = hand / 'tracking'
    link_record = load(root / 'link.json')
    episode = hand.parent.parent / 'episodes' / link_record['origin']['dossier_episode_id']
    episode_meta = optional(episode / 'episode.json')
    frozen = load(episode / 'condition.json')
    at_sync = d.clock()
    eff_live_mode = _resolve_eff_live_mode(live_mode, real_execution_context, exec_status_path=exec_status_path, now_ms=at_sync)
    live_gate_enforced = _is_live_gate_enforced(live_mode, real_execution_context, exec_status_path=exec_status_path, now_ms=at_sync)
    sync_scope = _resolve_real_exec_scope_and_es_anchor(
        exec_status_path,
        real_execution_context=real_execution_context,
        dossier_id=hand.parent.parent.name,
        hand_id=hand.name,
        p5_episode_id=episode.name,
        short_instrument=str((frozen.get('contract') or {}).get('short_instrument') or ''),
        now_ms=at_sync,
        cutoff_ms=at_sync,
        live_gate_enforced=live_gate_enforced,
    )
    ep_events_sync = sorted((load(p) for p in (episode / 'events').glob('*.json')),
                           key=lambda e: (e['recorded_at_ms'], e['event_id']))
    cond_triggered_sync = any(isinstance(e, dict) and e.get('kind') == 'CONDITION_TRIGGERED' for e in ep_events_sync)
    post_es_sync = sync_scope.get('position_scope') == 'POST_ES_POSITION'
    prior_reviews, _last_review = _load_prior_reviews_and_context(episode)
    if eff_live_mode:
        try:
            _repair_pre_es_halt_after_fill(d, episode, prior_reviews, sync_scope, frozen, link_record['origin'], exec_status_path)
        except (OSError, ValueError, KeyError) as exc:
            return dict(state='RECOVERY_PENDING', checks=[], error=type(exc).__name__)
    verified_prior_revoke = next(
        (
            r for r in reversed(prior_reviews)
            if _is_active_position_revoke(
                r,
                post_es=post_es_sync,
                live_gate_enforced=live_gate_enforced,
                condition_triggered=cond_triggered_sync,
                episode=episode, origin=link_record["origin"], scope=sync_scope, now_ms=at_sync,
            )
        ),
        None,
    )
    if verified_prior_revoke is not None and eff_live_mode:
        try:
            if not _recover_live_revoke_event(d, episode, verified_prior_revoke, sync_scope, frozen, link_record['origin'], exec_status_path):
                verified_prior_revoke = None
        except (OSError, ValueError, KeyError) as exc:
            return dict(state='RECOVERY_PENDING', checks=[],
                        hold_review=dict(action='RECOVERY_PENDING', review_id=verified_prior_revoke['review_id'],
                                         error=type(exc).__name__))
    if verified_prior_revoke is not None and eff_live_mode:
        return dict(
            state='LIVE_REVOKED_EXITING',
            checks=[],
            hold_review={
                'action': 'ALREADY_REVOKED',
                'review_id': verified_prior_revoke['review_id'],
                'live_mode': True,
                'shadow_exit_suppressed': True,
            },
        )
    if verified_prior_revoke is not None and isinstance(link_record, dict) and link_record.get('execution_allowed') is False:
        with _short_writer(d):
            _resume_revoke_action(d, episode, frozen, verified_prior_revoke)
    if verified_prior_revoke is not None and _can_auto_shadow_exit(link_record, episode_meta, verified_prior_revoke):
        sx_rec = _ensure_shadow_exit_terminal(
            d,
            hand,
            episode,
            frozen,
            link_record,
            verified_prior_revoke,
            service=service,
            live_execution_active=bool(real_execution_context),
        )
        expiry_ms = frozen['contract']['expiry_ms']
        if d.clock() < expiry_ms + 2 * dossier.MINUTE:
            out = dict(
                state='SHADOW_EXITED',
                active_monitoring_stopped=True,
                tracker_stopped=bool((sx_rec or {}).get('tracker_stopped')),
                valuation_tier=((sx_rec or {}).get('snapshot') or sx_rec or {}).get('valuation_tier'),
                settlement='pending',
            )
            if check_due or index_path is not None:
                out['checks'] = []
            if run_review:
                out['hold_review'] = dict(
                    action='ALREADY_REVOKED',
                    review_id=verified_prior_revoke['review_id'],
                    shadow_exited=True,
                )
            return out
        terminal = optional(root / 'terminal.json')
        if terminal is not None:
            meta, _ = terminal_trajectory(hand)
            if meta['settlement_state'] == 'settled':
                return terminal
            retry = optional(root / 'settlement_retry.json') or {}
            if d.clock() < retry.get('next_at_ms', 0):
                return terminal
            with _short_writer(d):
                dossier.write(root / 'settlement_retry.json', dossier.encode(dict(next_at_ms=d.clock() + 10 * 60_000)), replace=True)
        exported = service('export', dict(dossier_id=hand.parent.parent.name, hand_id=hand.name))
        ep, point = exported['episode'], exported['point']
        if tracker_t0(link_record['origin'], ep, point) != link_record['t0'] or exported['t0'] != link_record['t0']:
            raise Blocked('tracking_export_identity_mismatch')
        point_bytes = dossier.encode(point)
        if dossier.sha(point_bytes) != link_record['t0_sha256'] or point_bytes != bounded(root / 't0' / 'point.json'):
            raise Blocked('t0_hash_mismatch')
        settlement = exported.get('settlement')
        completed = (not exported['thinned'] and not exported['unreadable_points']
                     and len(exported['points']) == ep['point_count'])
        settlement_state = (settlement or {}).get('status', 'pending')
        body = dict(
            episode=ep,
            points=exported['points'],
            gaps=exported['gaps'],
            thinned=exported['thinned'],
            unreadable_points=exported['unreadable_points'],
            valuation_basis='MARK_TO_MARKET_REFERENCE',
            terminal_valuation=settlement,
            terminal_basis='SHADOW_EXITED_WITH_COUNTERFACTUAL_SETTLEMENT' if settlement_state == 'settled' else None,
            actual_execution=None,
        )
        archive_id = dossier.identity('track', body)
        at = d.clock()
        archived = ep['status'] in {'stopped', 'expired'}
        with _short_writer(d):
            if archived and (terminal is None or settlement_state == 'settled'):
                data = dossier.encode(body)
                seal = dict(
                    export_id=archive_id,
                    tracker_episode_id=ep['episode_id'],
                    t0_point_id=ep['t0_baseline_point_id'],
                    t0_sha256=link_record['t0_sha256'],
                    last_point_id=ep['latest_point_id'],
                    trajectory_sha256=dossier.sha(data),
                    status=ep['status'],
                    stopped_at_ms=ep['stopped_at_ms'],
                    recorded_at_ms=at,
                    complete_native_series=completed,
                    settlement_state=settlement_state,
                    shadow_exited=True,
                    terminal_basis=body['terminal_basis'],
                )
                folder = root / 'exports' / archive_id
                if not folder.exists():
                    dossier.publish(folder, {'manifest.json': dossier.encode(seal), 'trajectory.json': data})
        if archived and (settlement_state == 'settled' or (terminal is None and settlement_state == 'delivery_price_unavailable')):
            with _short_writer(d):
                current = optional(root / 'terminal.json')
                if current is None or (settlement_state == 'settled' and terminal_trajectory(hand)[0]['settlement_state'] != 'settled'):
                    dossier.write(root / 'terminal.json', dossier.encode(dict(export_id=archive_id, full_series=completed)), replace=current is not None)
        out = dict(
            state='SHADOW_EXITED',
            active_monitoring_stopped=True,
            tracker_stopped=bool((sx_rec or {}).get('tracker_stopped')) or (ep['status'] in {'stopped', 'expired'}),
            valuation_tier=((sx_rec or {}).get('snapshot') or sx_rec or {}).get('valuation_tier'),
            full_series=completed,
            settlement=settlement_state,
        )
        if check_due or index_path is not None:
            out['checks'] = []
        if run_review:
            out['hold_review'] = dict(
                action='ALREADY_REVOKED',
                review_id=verified_prior_revoke['review_id'],
                shadow_exited=True,
            )
        return out
    terminal = None if eff_live_mode else optional(root / 'terminal.json')
    if terminal is not None:
        meta, _ = terminal_trajectory(hand)
        if meta['settlement_state'] == 'settled':
            return terminal
        retry = optional(root / 'settlement_retry.json') or {}
        if d.clock() < retry.get('next_at_ms', 0):
            return terminal
        with _short_writer(d):
            dossier.write(root / 'settlement_retry.json', dossier.encode(dict(next_at_ms=d.clock() + 10 * 60_000)), replace=True)
    exported = service('export', dict(dossier_id=hand.parent.parent.name, hand_id=hand.name))
    ep, point = exported['episode'], exported['point']
    if tracker_t0(link_record['origin'], ep, point) != link_record['t0'] or exported['t0'] != link_record['t0']:
        raise Blocked('tracking_export_identity_mismatch')
    point_bytes = dossier.encode(point)
    if dossier.sha(point_bytes) != link_record['t0_sha256'] or point_bytes != bounded(root / 't0' / 'point.json'):
        raise Blocked('t0_hash_mismatch')
    settlement = exported.get('settlement')
    completed = (not exported['thinned'] and not exported['unreadable_points']
                 and len(exported['points']) == ep['point_count'])
    body = dict(episode=ep, points=exported['points'], gaps=exported['gaps'],
                thinned=exported['thinned'], unreadable_points=exported['unreadable_points'],
                valuation_basis='MARK_TO_MARKET_REFERENCE', terminal_valuation=settlement,
                terminal_basis='HOLD_TO_EXPIRY_SHADOW' if (settlement or {}).get('status') == 'settled' else None,
                actual_execution=None)
    archive_id = dossier.identity('track', body)
    at = d.clock()
    archived = ep['status'] in {'stopped', 'expired'}
    settlement_state = 'deferred_to_live_execution' if (eff_live_mode and archived) else (
        'pending' if eff_live_mode else (settlement or {}).get('status', 'pending')
    )
    ep_index = index_path
    if ep_index is None and check_due and terminal is None:
        ep_index = _merge_index_points(archive_root, ep['contract']['expiry_ms'], at)
    with _short_writer(d):
        if (not eff_live_mode) and archived and (terminal is None or settlement_state == 'settled'):
            data = dossier.encode(body)
            seal = dict(export_id=archive_id, tracker_episode_id=ep['episode_id'],
                        t0_point_id=ep['t0_baseline_point_id'], t0_sha256=link_record['t0_sha256'],
                        last_point_id=ep['latest_point_id'], trajectory_sha256=dossier.sha(data),
                        status=ep['status'], stopped_at_ms=ep['stopped_at_ms'], recorded_at_ms=at,
                        complete_native_series=completed, settlement_state=settlement_state)
            folder = root / 'exports' / archive_id
            if not folder.exists():
                dossier.publish(folder, {'manifest.json': dossier.encode(seal), 'trajectory.json': data})
        last = exported['points'][-1] if exported['points'] else None
        observations = dict(tracker_episode_id=ep['episode_id'], tracker_status=ep['status'],
                            t0=link_record['t0']['point_id'], last_point=last, gaps=ep['gap_count'],
                            gap_storage_truncated=ep['gap_storage_truncated'], last_gap=ep['last_gap'],
                            complete_native_series=completed, settlement=(None if eff_live_mode else settlement),
                            export_id=(None if eff_live_mode else (archive_id if archived else None)),
                            meaning='TRACKER_OBSERVATION')
        episode = hand.parent.parent / 'episodes' / link_record['origin']['dossier_episode_id']
        event_id = dossier.identity('observation', observations)
        previous = optional(episode / 'events' / (event_id + '.json'))
        event = previous or d.event(episode, event_id, 'OBSERVATION', observations,
            observed=max((t for t in (ep['latest_recorded_at_ms'], ep['stopped_at_ms'],
                                      (ep['last_gap'] or {}).get('recorded_at_ms'),
                                      (None if eff_live_mode else (settlement or {}).get('settled_at_ms'))) if t is not None), default=None),
            available=at)
    checks, check_error = (None, None) if terminal or not (check_due or index_path is not None) else _run_due_checks(
        d, episode, at, index_path=ep_index, check_due=check_due, archive_root=archive_root,
        series_rows=exported.get('points'), latest_point=exported.get('latest_point'),
        respect_shadow_exit=not eff_live_mode)
    review_result = None
    if run_review and not archived:
        review_result = evaluate_hold_management(
            d, hand, exported, archive_root=archive_root, index_path=ep_index,
            service=service, llm_config=llm_config, debounce_ms=debounce_ms, cooldown_ms=cooldown_ms,
            soft_budget=soft_budget, real_execution_context=real_execution_context,
            live_budget_path=live_budget_path, live_mode=eff_live_mode, exec_status_path=exec_status_path)
    if (not eff_live_mode) and archived and (settlement_state == 'settled' or (terminal is None and settlement_state == 'delivery_price_unavailable')):
        with _short_writer(d):
            current = optional(root / 'terminal.json')
            if current is None or (settlement_state == 'settled' and terminal_trajectory(hand)[0]['settlement_state'] != 'settled'):
                dossier.write(root / 'terminal.json', dossier.encode(dict(export_id=archive_id, full_series=completed)), replace=current is not None)
    out = dict(state=ep['status'], event_id=event['event_id'], full_series=completed, settlement=settlement_state)
    if checks is not None:
        out['checks'] = checks
    if check_error is not None:
        out['check_error'] = check_error
    if review_result is not None:
        out['hold_review'] = review_result
    return out


def _resolve_latest_spot_for_revalidation(ep_index, ep_events, at):
    """Return (spot_usd, spot_at_ms) from merged index points or fresh OBSERVATION fallback."""
    pts = (ep_index or {}).get('points') if isinstance(ep_index, dict) else None
    if isinstance(pts, list) and pts:
        valid_pts = [
            (int(p[0]), float(p[1]))
            for p in pts
            if isinstance(p, (list, tuple)) and len(p) == 2 and type(p[0]) is int
            and p[0] <= at and dossier.player.number(p[1]) is not None and float(p[1]) > 0
        ]
        if valid_pts:
            valid_pts.sort(key=lambda item: item[0])
            ts, px = valid_pts[-1]
            if (at - ts) <= 15 * dossier.MINUTE:
                return px, ts
    for ev in reversed(ep_events):
        if ev.get('kind') != 'OBSERVATION':
            continue
        last_pt = ((ev.get('body') or {}).get('last_point') if isinstance(ev.get('body'), dict) else None)
        if not isinstance(last_pt, dict):
            continue
        metrics = last_pt.get('metrics') if isinstance(last_pt.get('metrics'), dict) else last_pt
        px = dossier.player.number(
            metrics.get('spot_usd') or metrics.get('index_usd') or metrics.get('spot') or last_pt.get('index_usd')
        )
        obs_ts = (
            last_pt.get('asof_ms')
            or last_pt.get('recorded_at_ms')
            or last_pt.get('at_ms')
            or ev.get('observed_at_ms')
            or ev.get('recorded_at_ms')
        )
        if px is not None and px > 0 and isinstance(obs_ts, int) and (at - obs_ts) <= 15 * dossier.MINUTE:
            return float(px), obs_ts
    return None, None


def revalidate_entry(d, hand, service, *, archive_root=None, index_path=None, min_dte_ms=1_800_000):
    """Run formal current-validity re-evaluation on an existing accepted hand without mutating original decision/link timestamps."""
    dossier_id = hand.parent.parent.name
    hand_id = hand.name
    def _reject(reason):
        return dict(ok=False, state='REVALIDATE_REJECTED', reason=reason, hand_id=hand_id, dossier_id=dossier_id)

    link_record = optional(hand / 'tracking' / 'link.json')
    if not isinstance(link_record, dict):
        return _reject('missing_link_record')
    link_state = link_record.get('state')
    if link_state not in {'SHADOW_LOCK_CREATED', 'ALREADY_LINKED'}:
        return _reject(f'invalid_link_state:{link_state}')
    origin = link_record.get('origin') if isinstance(link_record.get('origin'), dict) else {}
    ep_id = origin.get('dossier_episode_id')
    if not ep_id or origin.get('dossier_id') != dossier_id or origin.get('hand_id') != hand_id:
        return _reject('link_origin_identity_mismatch')
    episode = hand.parent.parent / 'episodes' / dossier.key(ep_id)
    frozen = optional(episode / 'condition.json')
    dec = optional(hand / 'decision.json')
    ep_meta = optional(episode / 'episode.json')
    if not isinstance(frozen, dict) or not isinstance(dec, dict) or not isinstance(ep_meta, dict):
        return _reject('missing_contract_or_decision_files')
    contract = frozen.get('contract') if isinstance(frozen.get('contract'), dict) else {}
    side = str(contract.get('side') or '').lower()
    short_inst = str(contract.get('short_instrument') or '')
    long_inst = str(contract.get('long_instrument') or '')
    short_k = dossier.player.number(contract.get('short_strike_usd'))
    long_k = dossier.player.number(contract.get('long_strike_usd'))
    expiry_ms = contract.get('expiry_ms')
    if side not in {'put', 'call'} or not short_inst or not long_inst or short_k is None or short_k <= 0 or long_k is None or long_k <= 0 or type(expiry_ms) is not int:
        return _reject('invalid_frozen_contract')
    judgment = dec.get('judgment') if isinstance(dec.get('judgment'), dict) else {}
    action = str(judgment.get('action') or dec.get('action') or dec.get('decision') or '')
    if action != 'Accept':
        return _reject(f'decision_not_accept:{action}')
    orig_decided_at_ms = dec.get('decided_at_ms')
    orig_link_recorded_at_ms = link_record.get('recorded_at_ms')
    if type(orig_decided_at_ms) is not int or orig_decided_at_ms <= 0 or type(orig_link_recorded_at_ms) is not int or orig_link_recorded_at_ms <= 0:
        return _reject('invalid_original_timestamps')
    if (hand / 'tracking' / 'terminal.json').is_file():
        return _reject('hand_already_terminal')
    if _episode_has_shadow_exit(episode, link_record):
        return _reject('episode_shadow_exited_or_revoked')

    sync_out = sync(d, hand, service, index_path=index_path, check_due=True, archive_root=archive_root, run_review=False)
    if sync_out.get('state') != 'active':
        return _reject(f"tracker_not_active:{sync_out.get('state')}")
    if sync_out.get('check_error') is not None:
        return _reject(f"check_error:{sync_out.get('check_error')}")

    at = d.clock()
    if (expiry_ms - at) < min_dte_ms:
        return _reject('dte_below_minimum')

    ep_events = sorted((load(p) for p in (episode / 'events').glob('*.json')),
                       key=lambda e: (e['recorded_at_ms'], e['event_id']))
    prior_reviews, _ = _load_prior_reviews_and_context(episode)
    if any(r.get('verdict') == 'REVOKE' for r in prior_reviews):
        return _reject('prior_revoke_decision')
    if any(ev.get('kind') == 'AI_REVOKE' for ev in ep_events):
        return _reject('ai_revoke_event_present')
    if any(ev.get('kind') == 'CONDITION_TRIGGERED' for ev in ep_events):
        return _reject('condition_triggered')
    if any(ev.get('kind') == 'CONDITION_UNKNOWN' for ev in ep_events):
        return _reject('condition_unknown_present')

    check_ev_list = [e for e in ep_events if str(e.get('kind', '')).startswith('CONDITION_')]
    cond_summary = _condition_check_summary(
        check_ev_list, asof_ms=at, check_clock=frozen.get('check_clock'), expiry_ms=expiry_ms
    )
    mech_state = cond_summary.get('mechanical_condition_state')
    if mech_state not in {'INTACT', 'NOT_DUE'}:
        return _reject(f'mechanical_condition_not_intact:{mech_state}')

    ep_index = index_path if index_path is not None else _merge_index_points(archive_root, expiry_ms, at)
    if frozen.get('invalidation') == 'new_entry' and isinstance(ep_index, dict) and ep_index.get('points'):
        after_pts = [
            (t, p) for t, p in ep_index['points']
            if type(t) is int and frozen['entry_at_ms'] < t <= at and dossier.player.number(p) is not None and float(p) > 0
        ]
        if after_pts:
            trace = dossier.condition.responsibility_trace(
                [(frozen['entry_at_ms'], frozen['entry_index_usd']), *sorted(after_pts)],
                side,
                short_k,
            )
            if any(ep.get('entered_ms') is not None and ep['entered_ms'] > frozen['entry_at_ms'] for ep in trace['episodes']):
                return _reject('instantaneous_new_entry_breach')

    latest_spot, latest_spot_at_ms = _resolve_latest_spot_for_revalidation(ep_index, ep_events, at)
    if latest_spot is None or latest_spot <= 0:
        return _reject('latest_spot_unavailable')
    price_state = dossier.condition.classify_price_state(latest_spot, contract)
    if price_state.get('state') != 'OUTSIDE':
        return _reject(f"spot_not_outside_short_strike:{price_state.get('state')}")

    decision_sha256 = str(origin.get('decision_sha256') or dossier.sha((hand / 'decision.json').read_bytes()))
    condition_sha256 = str(origin.get('condition_sha256') or dossier.sha((episode / 'condition.json').read_bytes()))
    decision_id = str(origin.get('decision_id') or dec.get('attempt_id') or dec.get('decision_id') or '')
    body = dict(
        schema='entry_revalidated@1',
        verdict='VALID',
        dossier_id=dossier_id,
        hand_id=hand_id,
        episode_id=episode.name,
        decision_id=decision_id,
        decision_sha256=decision_sha256,
        condition_sha256=condition_sha256,
        side=side,
        short_instrument=short_inst,
        long_instrument=long_inst,
        short_strike_usd=short_k,
        long_strike_usd=long_k,
        expiry_ms=expiry_ms,
        original_decided_at_ms=orig_decided_at_ms,
        original_link_recorded_at_ms=orig_link_recorded_at_ms,
        revalidated_at_ms=at,
        remaining_dte_ms=expiry_ms - at,
        mechanical_condition_state=mech_state,
        latest_check_at_ms=cond_summary.get('latest_at_ms'),
        latest_spot_usd=latest_spot,
        latest_spot_at_ms=latest_spot_at_ms,
        price_state=price_state.get('state'),
        tracker_status=sync_out.get('state'),
        sync_event_id=sync_out.get('event_id'),
    )
    event_id = dossier.identity('entry_reval', hand_id, episode.name, at, condition_sha256, decision_sha256)
    with _short_writer(d):
        ev = d.event(episode, event_id, 'ENTRY_REVALIDATED', body, observed=at, available=at, decided=at)
    return dict(
        ok=True,
        state='ENTRY_REVALIDATED',
        event_id=ev['event_id'],
        dossier_id=dossier_id,
        hand_id=hand_id,
        episode_id=episode.name,
        decision_id=decision_id,
        short_instrument=short_inst,
        long_instrument=long_inst,
        revalidated_at_ms=at,
        remaining_dte_ms=expiry_ms - at,
        latest_spot_usd=latest_spot,
        mechanical_condition_state=mech_state,
    )


def _recover_condition_plan(hand, decision):
    att_id = decision.get('attempt_id') if isinstance(decision, dict) else None
    if att_id:
        plan = optional(hand / 'responses' / dossier.key(att_id) / 'condition_plan.json')
        if plan is not None:
            return plan
        if decision.get('parser') == dossier.VERDICT_SEAL:
            return None
    saved_plan = optional(hand / 'tracking' / 'condition_plan.json')
    if isinstance(saved_plan, dict) and saved_plan.get('invalidation'):
        return saved_plan
    if att_id:
        att = optional(hand / 'responses' / dossier.key(att_id) / 'attempt.json') or {}
        ann = att.get('annotation') if isinstance(att.get('annotation'), dict) else {}
        if ann.get('invalidation') in dossier.condition.RULES and isinstance(ann.get('check_interval_ms'), int):
            return {k: ann[k] for k in ('invalidation', 'check_interval_ms', 'historical_facts',
                                        'accepted_conditions', 'confirmation_excerpt', 'require_outside_at_t0')
                    if k in ann}
    return None


def auto_deal(d, plan, archive_root, service, *, llm_config=None, clock=dossier.now_ms):
    """Run scheduled initial deal -> AI decision -> shadow tracking link when Accept."""
    _require_legacy_v21_allowed('auto_deal')
    with ExitStack() as lease:
        try:
            lease.enter_context(dossier.writer(d.root / '.auto-deal'))
        except (BlockingIOError, PermissionError):
            return [dict(status='AUTO_IN_FLIGHT')]
        return _auto_deal(d, plan, archive_root, service, llm_config=llm_config)


def _remember_reply(folder, d, reply, *, received_at_ms=None):
    path = folder / 'reply.json'
    previous = optional(path)
    received = received_at_ms if received_at_ms is not None else d.clock()
    if previous is not None:
        received = previous['decided_at_ms']
    dossier.write(path, dossier.encode({**reply, 'decided_at_ms': received}))


def _remember_partial(folder, d, partial):
    if not isinstance(partial, dict):
        return
    try:
        dossier.write(folder / 'partial_reply.json', dossier.encode({**partial, 'partial': True, 'updated_at_ms': d.clock()}), replace=True)
    except (OSError, ValueError, TypeError) as exc:
        if partial.get('completed_financial_item') is True:
            raise review.instruction.DeliveryError(
                'DELIVERY_EVIDENCE_UNAVAILABLE', 'could not persist observed financial instruction evidence',
            ) from exc


def _extract_partial_meta(partial):
    if not isinstance(partial, dict):
        return {}
    p_text = partial.get('text')
    if p_text is None:
        p_text = partial.get('content')
    p_reasoning = partial.get('reasoning_content')
    if p_text is None or p_reasoning is None:
        choices = partial.get('choices')
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            msg = choices[0].get('message')
            if isinstance(msg, dict):
                if p_text is None:
                    p_text = msg.get('content')
                if p_reasoning is None:
                    p_reasoning = msg.get('reasoning_content')
    text_bytes = len(str(p_text or '').encode('utf-8'))
    reasoning_bytes = len(str(p_reasoning or '').encode('utf-8'))
    p_bytes = partial.get('partial_bytes')
    if not isinstance(p_bytes, int) or isinstance(p_bytes, bool):
        p_bytes = partial.get('bytes_received')
    if not isinstance(p_bytes, int) or isinstance(p_bytes, bool):
        p_bytes = partial.get('bytes')
    if not isinstance(p_bytes, int) or isinstance(p_bytes, bool):
        p_bytes = text_bytes + reasoning_bytes
    p_chunks = partial.get('partial_chunks')
    if not isinstance(p_chunks, int) or isinstance(p_chunks, bool):
        p_chunks = partial.get('chunks')
    if not isinstance(p_chunks, int) or isinstance(p_chunks, bool):
        p_chunks = partial.get('chunk_count')
    p_usage = _normalize_usage(partial.get('usage'))
    out = {'partial_bytes': max(0, int(p_bytes))}
    if isinstance(p_chunks, int) and not isinstance(p_chunks, bool) and p_chunks >= 0:
        out['partial_chunks'] = p_chunks
    if p_usage is not None:
        out['partial_usage'] = p_usage
    if partial.get('model'):
        out['partial_model'] = str(partial['model'])
    return out


def _hand_contracts_pair(hand, req=None):
    src = optional(hand / 'evidence' / 'source.json')
    if isinstance(src, dict) and isinstance(src.get('cases'), list) and isinstance(src.get('cards'), list):
        pair = {}
        for case, card in zip(src['cases'], src['cards']):
            side = card.get('side')
            if side in {'put', 'call'}:
                try:
                    pair[side] = contract_fields(dossier.player.bind(case, card, side))
                except (ValueError, KeyError, TypeError):
                    pass
        if pair:
            return pair
    if isinstance(req, dict):
        meta_pair = (req.get('metadata') or {}).get('contract_pair')
        if meta_pair:
            return meta_pair
    return None


def _sent_api_calls(hand):
    api_dir = hand / 'api_calls'
    if not api_dir.is_dir():
        return []
    calls = []
    for call in sorted(api_dir.iterdir(), key=lambda p: p.name):
        if not call.is_dir() or call.name.startswith('.'):
            continue
        if (call / 'not_sent.json').is_file():
            continue
        if (call / 'request.json').is_file() or (call / 'dispatch.json').is_file():
            calls.append(call)
    return calls


def _synthesized_call_request(d, hand, call):
    req_doc = optional(call / 'request.json')
    if isinstance(req_doc, dict) and isinstance(req_doc.get('requested_at_ms'), int) and req_doc.get('model'):
        return req_doc
    disp = optional(call / 'dispatch.json') or {}
    meta = optional(hand / 'evidence' / 'identity.json') or {}
    exp = optional(hand / 'expected.json') or {}
    plan_cfg = exp.get('plan') if isinstance(exp.get('plan'), dict) else {}
    frozen_at = meta.get('hand_frozen_at_ms')
    started_at = disp.get('started_at_ms')
    now = d.clock()
    req_ts = (
        started_at
        if isinstance(started_at, int)
        else (
            req_doc.get('requested_at_ms')
            if isinstance(req_doc, dict) and isinstance(req_doc.get('requested_at_ms'), int)
            else None
        )
        or (disp.get('requested_at_ms') if isinstance(disp.get('requested_at_ms'), int) else None)
        or (frozen_at if isinstance(frozen_at, int) else now)
    )
    if isinstance(frozen_at, int) and req_ts < frozen_at:
        req_ts = frozen_at
    if req_ts > now:
        req_ts = now
    base = dict(req_doc) if isinstance(req_doc, dict) else {}
    base.setdefault('model', disp.get('model') or 'unrecorded_dispatch_model')
    base['requested_at_ms'] = req_ts
    if plan_cfg.get('prompt_version') and not base.get('prompt_version'):
        base['prompt_version'] = plan_cfg['prompt_version']
    eff_prof = meta.get('input_profile') or plan_cfg.get('input_profile')
    if eff_prof and not base.get('input_profile'):
        base['input_profile'] = eff_prof
    if meta.get('input_sha256') and not base.get('packet_hash'):
        base['packet_hash'] = meta['input_sha256']
    return base


def _reconcile_unfinished_initial_calls(d, hand):
    reconciled = []
    for call in _sent_api_calls(hand):
        if not (hand / 'responses' / call.name / 'attempt.json').is_file():
            reconciled.append(_record_initial_reply(d, hand, call, _synthesized_call_request(d, hand, call)))
    return reconciled


def _auto_attempts(hand):
    resp_dir = hand / 'responses'
    if not resp_dir.is_dir():
        return []
    rows = []
    for p in resp_dir.glob('*/attempt.json'):
        if p.parent.name.startswith('.'):
            continue
        att = load(p)
        if att.get('channel') == 'API_AUTO':
            rows.append(att)
    rows.sort(key=lambda a: (int(a.get('ordinal') or 0), int(a.get('recorded_at_ms') or 0)))
    return rows


def _max_initial_attempts(cfg=None):
    raw_max = _env_str('ASTRA_PLAYER_INITIAL_MAX_ATTEMPTS')
    try:
        max_att = max(1, int(raw_max)) if raw_max else 2
    except ValueError:
        max_att = 2
    if isinstance(cfg, dict) and isinstance(cfg.get('max_initial_attempts'), int) and cfg['max_initial_attempts'] >= 1:
        max_att = cfg['max_initial_attempts']
    return max_att


def _record_initial_reply(d, hand, call, req, *, result=None, error=None):
    saved = optional(call / 'reply.json')
    structured = bool(req.get('verdict_interface'))
    partial = None
    if result is None and saved is None:
        err_partial = getattr(error, 'partial_response', None)
        if not isinstance(err_partial, dict):
            err_partial = getattr(getattr(error, 'reason', None), 'partial_response', None)
        if isinstance(err_partial, dict):
            _remember_partial(call, d, err_partial)
            partial = err_partial
        else:
            disk_partial = optional(call / 'partial_reply.json')
            if isinstance(disk_partial, dict):
                partial = disk_partial
    if not structured and result is None and saved is not None and not isinstance(error, review.ContractValidationError):
        contracts_pair = _hand_contracts_pair(hand, req)
        try:
            req_for_parse = dict(req)
            had_exp_pv = 'expected_prompt_version' in req_for_parse
            if not had_exp_pv:
                exp_json = optional(hand / 'expected.json')
                plan_pv = ((exp_json.get('plan') or {}).get('prompt_version')) if isinstance(exp_json, dict) else None
                if plan_pv is not None:
                    req_for_parse['expected_prompt_version'] = plan_pv
            result = _call_with_supported_kwargs(
                review.parse_initial_reply,
                saved,
                req_for_parse,
                contracts=contracts_pair,
            )
            if not had_exp_pv and isinstance(result, dict) and isinstance(result.get('request_payload'), dict):
                result['request_payload'].pop('expected_prompt_version', None)
            error = None
        except (review.ContractValidationError, ValueError, KeyError, TypeError) as exc:
            error = exc
    reply = (saved if isinstance(saved, dict) else None) or result or {}
    payload = dict((result or {}).get('request_payload') or req)
    payload.update(requested_at_ms=req['requested_at_ms'], endpoint=reply.get('endpoint') or payload.get('endpoint'))
    is_contract_err = isinstance(error, review.ContractValidationError)
    is_timeout = isinstance(error, TimeoutError) or 'timed out' in str(error).lower() or isinstance(getattr(error, 'reason', None), TimeoutError)
    status = (
        'RECEIVED' if (structured and isinstance(saved, dict)) or result is not None
        else 'PARSE_FAILED' if (saved is not None or is_contract_err)
        else 'TIMEOUT' if is_timeout
        else 'REQUEST_FAILED'
    )
    partial_meta = _extract_partial_meta(partial) if (result is None and saved is None and isinstance(partial, dict)) else {}
    has_partial = bool(partial is not None or partial_meta.get('partial_bytes', 0) > 0)
    raw_http = getattr(error, 'code', None) or getattr(error, 'status_code', None)
    http_error = raw_http if isinstance(raw_http, int) and not isinstance(raw_http, bool) else None
    if saved is not None or result is not None or is_contract_err:
        delivery = 'RECEIVED'
    elif has_partial or is_timeout:
        delivery = 'DELIVERY_UNKNOWN'
    elif http_error is not None and 400 <= http_error < 500 and http_error != 408:
        delivery = 'PROVIDER_REJECTED'
    elif http_error in {503, 529}:
        delivery = 'PROVIDER_UNAVAILABLE'
    else:
        delivery = 'DELIVERY_UNKNOWN'
    raw = (saved.get('text', '').encode('utf-8') if structured and isinstance(saved, dict)
           else (result or {}).get('raw_bytes'))
    detail = (f'{type(error).__name__}: {str(error)[:180]}' if error else
              'provider delivery unknown; no reply archived' if saved is None and result is None else None)
    cv_report = (result or {}).get('contract_validation') or (error.contract_validation if is_contract_err else None)
    err_code = 'CONTRACT_VALIDATION_FAILED' if is_contract_err else None
    if isinstance(error, review.instruction.DeliveryError):
        err_code = error.code
        delivery = error.code
    cfg_meta = dict(
        reasoning_effort=reply.get('reasoning_effort') or (req.get('parameters') or {}).get('reasoning_effort'),
        usage=reply.get('usage'),
        http_status=reply.get('http_status') or http_error,
        delivery_state=delivery,
    )
    import math
    raw_ra = getattr(error, 'retry_after', None)
    if raw_ra is None and hasattr(error, 'headers') and getattr(error, 'headers', None) is not None:
        try:
            hdr_ra = error.headers.get('Retry-After')
            raw_ra = float(hdr_ra) if hdr_ra is not None else None
        except (ValueError, TypeError, AttributeError):
            raw_ra = None
    if isinstance(raw_ra, (int, float)) and not isinstance(raw_ra, bool) and math.isfinite(float(raw_ra)) and float(raw_ra) >= 0:
        cfg_meta['retry_after_s'] = float(raw_ra)
    for pkey in ('partial_bytes', 'partial_chunks', 'partial_usage'):
        if pkey in partial_meta:
            cfg_meta[pkey] = partial_meta[pkey]
    if structured and reply.get('finish_reason') is not None:
        cfg_meta['finish_reason'] = reply['finish_reason']
    if err_code is not None:
        cfg_meta['error_code'] = err_code
    fb_ctx = req.get('fallback_context') if isinstance(req, dict) and isinstance(req.get('fallback_context'), dict) else None
    if fb_ctx is None and isinstance(req, dict) and isinstance(req.get('metadata'), dict):
        meta_fb = req['metadata'].get('fallback_context')
        if isinstance(meta_fb, dict):
            fb_ctx = meta_fb
    if fb_ctx is not None:
        payload['fallback_context'] = dict(fb_ctx)
        for fb_key in ('is_fallback', 'fallback_from_model', 'fallback_from_attempt_id', 'fallback_reason'):
            if fb_key in fb_ctx and fb_ctx[fb_key] is not None:
                cfg_meta[fb_key] = fb_ctx[fb_key]
    full_raw_bytes = (
        (saved.get('text') or '').encode('utf-8') if isinstance(saved, dict)
        else (error.parsed_reply.get('raw_bytes') if is_contract_err and isinstance(error.parsed_reply, dict) else None) or raw
    )
    return _call_with_supported_kwargs(
        d.respond, hand, call.name, status, raw, (result or {}).get('annotation'),
        model=reply.get('model') or partial_meta.get('partial_model') or req['model'],
        configuration=cfg_meta,
        requested=req['requested_at_ms'], decided=reply.get('decided_at_ms') or d.clock(), channel='API_AUTO',
        error=detail, request_payload=review.sanitize_model_request(payload),
        full_raw=full_raw_bytes,
        condition_plan=(result or {}).get('condition_plan'),
        prompt_version=payload.get('prompt_version'),
        system_sha256=payload.get('system_sha256'),
        input_profile=payload.get('input_profile'),
        contract_validation=cv_report,
        error_code=err_code,
    )


def _auto_deal(d, plan, archive_root, service, *, llm_config=None):
    results = []
    now = d.clock()
    prompt_version = plan.get('prompt_version')
    compat = dossier.check_plan_compatibility(None, plan, now_ms=now)
    if not compat['ok']:
        raise ValueError(compat['detail'])
    p0_profile = getattr(dossier.player, 'INPUT_PROFILE_P0_STRICT', 'p0_strict@1')
    legacy_profile = getattr(dossier.player, 'INPUT_PROFILE_LEGACY', 'legacy_v1')
    input_profile = plan.get('input_profile') or (
        p0_profile if review.uses_p5_contract(prompt_version) else legacy_profile
    )
    eff_cfg = _llm_settings(llm_config)
    cfg_service_budget_s = float(eff_cfg.get('service_budget_s') or 810.0)
    service_deadline_mono = (
        float(eff_cfg['service_deadline_mono'])
        if eff_cfg.get('service_deadline_mono') is not None
        else time.monotonic() + cfg_service_budget_s
    )
    cand_round = plan.get('candidate_round', 'r2')
    use_current_cases = plan.get('verdict_interface') == review.instruction.INTERFACE
    for slot in reversed(dossier.schedule(plan, now)):
        expiry = slot + plan['expiry_offset_ms']
        hand = None
        try:
            # A closed historical slot cannot acquire a new position. A missing
            # expected record or unsealed closed issuance still seals MISSED once.
            if expiry <= now:
                expected = d.path(expiry) / 'hands' / dossier.identity('hand', 'Deribit', 'BTC', expiry, 'SCHEDULED', slot)
                if (expected / 'expected.json').is_file():
                    if (expected / 'evidence').exists():
                        continue
                    old_exp = optional(expected / 'expected.json') or {}
                    if (old_exp.get('plan') or {}).get('plan_id') != plan.get('plan_id'):
                        continue
                    issuance_notes = [optional(p) or {} for p in (expected / 'issuance').glob('*.json')]
                    has_closed_marker = any(
                        n.get('state') == 'MISSED' or n.get('window_closed_at_ms') is not None
                        for n in issuance_notes if isinstance(n, dict)
                    )
                    if has_closed_marker:
                        continue
            with _short_writer(d):
                hand, = _call_with_supported_kwargs(d.tick, plan, slots=[slot], input_profile=input_profile)
            if expiry <= now:
                continue
            if not (hand / 'evidence').exists() and d.clock() < slot + plan['deal_grace_ms']:
                prep_diag = None
                backfill_attempted = False
                backfill_persisted = None
                try:
                    try:
                        source = _call_with_supported_kwargs(
                            dossier.collect,
                            archive_root,
                            expiry,
                            slot,
                            clock=d.clock,
                            candidate_round=cand_round,
                            input_profile=input_profile,
                        )
                        with _short_writer(d):
                            _call_with_supported_kwargs(d.deal, hand, source, input_profile=input_profile)
                    except (LookupError, OSError, ValueError) as collect_exc:
                        if isinstance(collect_exc, dossier.player.HandNotDealt) or (hand / 'evidence').exists():
                            raise
                        dealt_cases = None
                        rem_budget_s = service_deadline_mono - time.monotonic()
                        if service is not None and rem_budget_s >= 60.0:
                            backfill_attempted = True
                            prep_timeout_s = min(PREPARE_DEAL_HTTP_TIMEOUT_S, max(10.0, rem_budget_s - 45.0))
                            try:
                                prep_diag = _call_with_supported_kwargs(
                                    service,
                                    'prepare_deal',
                                    {
                                        'target_expiry_ms': expiry,
                                        'slot_ms': slot,
                                        'candidate_round': cand_round,
                                        'allow_refresh': True,
                                        'input_profile': input_profile,
                                    },
                                    timeout_s=prep_timeout_s,
                                )
                            except (Blocked, OSError, ValueError, KeyError, TypeError) as prep_exc:
                                prep_diag = {
                                    'readiness_status': 'PREPARE_DEAL_ERROR',
                                    'blockers': [getattr(prep_exc, 'code', None) or str(prep_exc)],
                                }
                            dealt_absent_sides = None
                            if (
                                isinstance(prep_diag, dict)
                                and prep_diag.get('ready_for_deal') is True
                                and prep_diag.get('readiness_status') in {'SOURCE_READY', 'MARKET_SINGLE_SIDE_ONLY'}
                                and isinstance(prep_diag.get('cases'), dict)
                            ):
                                is_single_side = prep_diag.get('readiness_status') == 'MARKET_SINGLE_SIDE_ONLY'
                                cand_cases = prep_diag['cases']
                                cand_sides = [s for s in ('put', 'call') if isinstance(cand_cases.get(s), dict)]
                                if (len(cand_sides) == 1 if is_single_side else len(cand_sides) == 2):
                                    dealt_cases = {s: cand_cases[s] for s in cand_sides}
                                    if is_single_side:
                                        missing_s = 'call' if cand_sides[0] == 'put' else 'put'
                                        abs_map = prep_diag.get('absent_sides') if isinstance(prep_diag.get('absent_sides'), dict) else {}
                                        abs_entry = abs_map.get(missing_s) if isinstance(abs_map.get(missing_s), dict) else {}
                                        if not abs_entry:
                                            s_meta = (prep_diag.get('sides') or {}).get(missing_s) if isinstance(prep_diag.get('sides'), dict) else {}
                                            s_gaps = [str(g) for g in ((s_meta or {}).get('gap_reasons') or ()) if g]
                                            abs_entry = {
                                                'status': (s_meta or {}).get('status'),
                                                'gap_reasons': s_gaps,
                                                'reason': '、'.join(s_gaps) if s_gaps else '完整市场发现确认无合格价差候选',
                                            }
                                        dealt_absent_sides = {missing_s: abs_entry}
                                    qual = evidence_qual.qualify_deal_case_pair(
                                        dealt_cases.get('put'),
                                        dealt_cases.get('call'),
                                        target_expiry_ms=expiry,
                                        now_ms=d.clock(),
                                        slot_ms=slot,
                                        require_in_slot=True,
                                        require_live_fresh=True,
                                        require_content_sha256=True,
                                        require_l3=True,
                                        input_profile=input_profile,
                                        allow_single_side=is_single_side,
                                    )
                                    if not qual['ok']:
                                        dealt_cases = None
                                        backfill_persisted = {
                                            'persisted': False,
                                            'validation_failed': True,
                                            'error': qual['error'],
                                        }
                                        collect_exc = LookupError(f"补建原生案卷校验失败: {qual['error']}")
                                    else:
                                        verified_pair = [dict(dealt_cases[s]) for s in cand_sides]
                                        backfill_fn = getattr(dossier.archive, 'backfill_slot_cases', None)
                                        if callable(backfill_fn) and not use_current_cases:
                                            try:
                                                bf_res = _call_with_supported_kwargs(
                                                    backfill_fn,
                                                    archive_root,
                                                    dealt_cases,
                                                    slot_ms=slot,
                                                    target_expiry_ms=expiry,
                                                    now_ms=d.clock(),
                                                    input_profile=input_profile,
                                                    allow_single_side=is_single_side,
                                                )
                                                if isinstance(bf_res, dict):
                                                    bf_cases = bf_res.get('cases')
                                                    if isinstance(bf_cases, (dict, list)):
                                                        bf_by_side = dossier._normalize_fallback_cases(bf_cases)
                                                        if evidence_qual.qualify_deal_case_pair(
                                                            bf_by_side.get('put'),
                                                            bf_by_side.get('call'),
                                                            target_expiry_ms=expiry,
                                                            now_ms=d.clock(),
                                                            slot_ms=slot,
                                                            require_in_slot=True,
                                                            require_live_fresh=False,
                                                            require_content_sha256=False,
                                                            require_l3=True,
                                                            input_profile=input_profile,
                                                            allow_single_side=is_single_side,
                                                        )['ok']:
                                                            dealt_cases = bf_cases
                                                        else:
                                                            dealt_cases = verified_pair
                                                    backfill_persisted = {k: v for k, v in bf_res.items() if k != 'cases'}
                                                else:
                                                    backfill_persisted = (
                                                        bf_res if isinstance(bf_res, (bool, list, str, int)) else True
                                                    )
                                            except (ValueError, KeyError, TypeError) as bf_val_exc:
                                                if 'existing' in str(bf_val_exc).lower():
                                                    dealt_cases = verified_pair
                                                    backfill_persisted = {
                                                        'persisted': False,
                                                        'disk_conflict': True,
                                                        'error': str(bf_val_exc),
                                                    }
                                                else:
                                                    dealt_cases = None
                                                    backfill_persisted = {
                                                        'persisted': False,
                                                        'validation_failed': True,
                                                        'error': str(bf_val_exc),
                                                    }
                                                    collect_exc = LookupError(f'补建原生案卷校验失败: {bf_val_exc}')
                                            except OSError as bf_os_exc:
                                                backfill_persisted = {'persisted': False, 'error': str(bf_os_exc)}
                            elif (
                                isinstance(prep_diag, dict)
                                and prep_diag.get('readiness_status') == 'MARKET_NO_ELIGIBLE_CANDIDATES'
                            ):
                                abs_map = prep_diag.get('absent_sides') if isinstance(prep_diag.get('absent_sides'), dict) else {}
                                detail_parts = [
                                    f"{s.title()}({(abs_map.get(s) or {}).get('reason') or '无合格价差'})"
                                    for s in ('put', 'call')
                                ]
                                collect_exc = LookupError(f"双侧市场发现均无合格价差候选: {'；'.join(detail_parts)}")
                        if dealt_cases is None:
                            raise collect_exc
                        source = _call_with_supported_kwargs(
                            dossier.collect,
                            archive_root,
                            expiry,
                            slot,
                            clock=d.clock,
                            candidate_round=cand_round,
                            fallback_cases=dealt_cases,
                            provenance_override='targeted workbench verified native case + Deribit public read',
                            input_profile=input_profile,
                            absent_sides=dealt_absent_sides,
                            prefer_current=use_current_cases,
                        )
                        with _short_writer(d):
                            _call_with_supported_kwargs(d.deal, hand, source, input_profile=input_profile)
                except (OSError, LookupError, ValueError) as exc:
                    p_dict = prep_diag if isinstance(prep_diag, dict) else {}
                    diag = {
                        'readiness_status': p_dict.get('readiness_status'),
                        'blockers': list(p_dict.get('blockers') or []),
                        'sides': p_dict.get('sides') if isinstance(p_dict.get('sides'), dict) else {},
                        'cooldown_remaining_ms': p_dict.get('deribit_cooldown_remaining_ms'),
                        'backfill_attempted': bool(backfill_attempted),
                        'backfill_persisted': backfill_persisted,
                    }
                    with _short_writer(d):
                        state = 'POLICY_BLOCKED' if isinstance(exc, dossier.player.HandNotDealt) else 'DATA_BLOCKED'
                        _call_with_supported_kwargs(d.note, hand, state, str(exc), diagnostics=diag)
            if not _LEGACY_V21_EXECUTION_ALLOWED:
                results.append(dict(hand_id=hand.name, status='PREPARED_ONLY_LEGACY_DEAL_RETIRED'))
                continue
            deal_res = _deal_hand(
                d, hand, service, eff_cfg,
                prompt_version=prompt_version, input_profile=input_profile,
                service_deadline_mono=service_deadline_mono,
            )
            typed = plan.get('verdict_interface') == review.instruction.INTERFACE
            if (
                isinstance(deal_res, dict)
                and (deal_res.get('status') in {'PARSE_FAILED', 'REQUEST_FAILED'}
                     or (typed and deal_res.get('status') == 'TIMEOUT'))
                and (typed or d.clock() >= slot + plan['deal_grace_ms'])
                and (hand / 'evidence' / 'identity.json').is_file()
            ):
                meta_post = d.verify_evidence(hand)
                exp_post = load(hand / 'expected.json')
                deadline_post = dossier.Dossiers.reply_deadline(exp_post, meta_post)
                existing_post = _auto_attempts(hand)
                max_att_post = _max_initial_attempts(eff_cfg)
                now_post = d.clock()
                r_post = _initial_retry_decision(
                    hand,
                    existing_post,
                    now_ms=now_post,
                    deadline_ms=deadline_post,
                    max_attempts=max_att_post,
                    recover_only=False,
                    ignore_retry_after=True,
                )
                rem_svc_post = service_deadline_mono - time.monotonic()
                rem_reply_s = ((deadline_post - now_post) / 1000.0) if deadline_post is not None else 600.0
                next_heavy_post = not typed and _next_initial_is_heavy(eff_cfg, existing_post)
                min_inline_svc_s = 0.0 if typed else (
                    min(320.0, max(90.0, rem_reply_s + 5.0))
                    if next_heavy_post
                    else 90.0
                )
                if (
                    r_post['can_retry']
                    and r_post['ra_ms'] <= 15_000
                    and rem_svc_post > min_inline_svc_s + r_post['ra_ms'] / 1000
                    and _initial_reply_window_open(now_post + r_post['ra_ms'], deadline_post, typed,
                                                   legacy_min_ms=90_000)
                ):
                    if r_post['ra_ms'] > 0 and eff_cfg.get('transport') is None:
                        time.sleep(r_post['ra_ms'] / 1000.0)
                    if d.clock() >= r_post['last_rec_ms'] + r_post['ra_ms']:
                        deal_res = _deal_hand(
                            d, hand, service, eff_cfg,
                            prompt_version=prompt_version, input_profile=input_profile,
                            service_deadline_mono=service_deadline_mono,
                        )
                elif (
                    r_post['can_retry']
                    and _initial_reply_window_open(now_post, deadline_post, typed, legacy_min_ms=90_000)
                ):
                    with _short_writer(d):
                        d.note(
                            hand,
                            'SERVICE_BUDGET_DEFERRED',
                            f'post_window_retry_deferred:rem_service_s={rem_svc_post:.1f},ra_ms={r_post["ra_ms"]}',
                        )
            results.append(deal_res)
        except (Blocked, OSError, ValueError, KeyError, TypeError) as exc:
            results.append(_hand_error(d, hand, exc, slot))
    return results


def _hand_error(d, hand, exc, slot=None):
    code = getattr(exc, 'code', None)
    detail = str(exc).strip()
    if code:
        reason = str(code)
    elif detail:
        reason = f'{type(exc).__name__}: {detail}'
    else:
        reason = type(exc).__name__
    if hand is not None:
        try:
            with _short_writer(d):
                d.note(
                    hand,
                    'DEAL_BLOCKED',
                    reason,
                    diagnostics={'error_type': type(exc).__name__, 'detail': detail or None},
                )
        except (OSError, ValueError):
            pass  # Preserve the failure in the scheduler journal if storage is unavailable.
    return dict(
        hand_id=hand.name if hand else None,
        scheduled_at_ms=slot,
        status='DEAL_BLOCKED',
        reason=reason,
        error_type=type(exc).__name__,
        detail=detail or None,
    )


def _safe_summary(d, expiry_ms):
    try:
        return d.summary(expiry_ms)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _standby_model_target(cfg):
    if not isinstance(cfg, dict) or not cfg.get('fallback_enabled'):
        return None
    fb_model = cfg.get('fallback_model')
    if not isinstance(fb_model, str) or not fb_model.strip() or not dossier.model_identity(fb_model):
        return None
    fb_model = fb_model.strip()
    prim_model = str(cfg.get('model') or '').strip()
    prim_ep = review._normalize_endpoint(cfg.get('endpoint'))
    fb_raw_ep = cfg.get('fallback_endpoint') if cfg.get('fallback_endpoint') is not None else cfg.get('endpoint')
    fb_ep = review._normalize_endpoint(fb_raw_ep)
    if (fb_model, fb_ep) == (prim_model, prim_ep):
        return None
    fb_key = cfg.get('fallback_api_key') or cfg.get('api_key')
    fb_transport = cfg.get('fallback_transport') or cfg.get('transport')
    if not fb_key and fb_transport is None:
        return None
    fb_effort = cfg.get('fallback_reasoning_effort') if cfg.get('fallback_reasoning_effort') is not None else cfg.get('reasoning_effort')
    fb_timeout = float(cfg.get('fallback_timeout_s') or cfg.get('initial_timeout_s') or cfg.get('timeout_s', 300))
    fb_heavy = ('pro' in fb_model.lower() or 'reasoner' in fb_model.lower())
    if not cfg.get('fallback_timeout_explicit') and not cfg.get('timeout_explicit') and fb_heavy:
        fb_timeout = max(fb_timeout, 600.0)
    return dict(
        model=fb_model,
        endpoint=fb_raw_ep,
        normalized_endpoint=fb_ep,
        api_key=fb_key,
        reasoning_effort=fb_effort,
        timeout_s=fb_timeout,
        transport=fb_transport,
    )


def _initial_reply_window_open(now_ms, deadline_ms, typed, *, legacy_min_ms=45_000):
    return deadline_ms is None or deadline_ms - now_ms >= (1 if typed else legacy_min_ms)


def _initial_retry_decision(
    hand,
    existing_auto,
    *,
    now_ms,
    deadline_ms,
    max_attempts,
    recover_only=False,
    ignore_retry_after=False,
):
    last_auto = existing_auto[-1] if existing_auto else None
    last_cfg = (
        last_auto.get('configuration')
        if isinstance(last_auto, dict) and isinstance(last_auto.get('configuration'), dict)
        else {}
    )
    has_partial = (
        ('partial_bytes' in last_cfg and last_cfg.get('partial_bytes') is not None)
        or bool(
            isinstance(last_auto, dict)
            and last_auto.get('attempt_id')
            and (hand / 'api_calls' / dossier.key(last_auto['attempt_id']) / 'partial_reply.json').is_file()
        )
    )
    verdict_interface = (load(hand / 'expected.json').get('plan') or {}).get('verdict_interface')
    typed = verdict_interface == review.instruction.INTERFACE
    reply_window_open = _initial_reply_window_open(now_ms, deadline_ms, typed)
    retry_precond = bool(
        not recover_only
        and last_auto is not None
        and len(existing_auto) < max_attempts
        and not any(attempt.get('status') == 'VALID' for attempt in existing_auto)
        and not (hand / 'decision.json').exists()
        and not (hand / 'tracking' / 'link.json').exists()
        and reply_window_open
    )
    is_contract_fail = bool(
        isinstance(last_auto, dict)
        and (
            last_auto.get('error_code') == 'CONTRACT_VALIDATION_FAILED'
            or last_cfg.get('error_code') == 'CONTRACT_VALIDATION_FAILED'
            or last_auto.get('contract_validation_status') == 'CONTRACT_FAILED'
        )
    )
    retry_parse_failed = bool(
        retry_precond
        and last_auto.get('status') == 'PARSE_FAILED'
        and last_cfg.get('delivery_state') == 'RECEIVED'
        and not is_contract_fail
        and (last_auto.get('error_code') == 'OUTPUT_TRUNCATED' and last_cfg.get('finish_reason') == 'length'
             or not verdict_interface)
    )
    raw_ra = last_cfg.get('retry_after_s')
    ra_ms = (
        int(float(raw_ra) * 1000)
        if isinstance(raw_ra, (int, float)) and not isinstance(raw_ra, bool) and raw_ra > 0
        else 0
    )
    last_rec_ms = int((last_auto or {}).get('recorded_at_ms') or (last_auto or {}).get('decided_at_ms') or 0)
    cooldown_ready = bool(ignore_retry_after or now_ms >= last_rec_ms + ra_ms)
    retry_provider_overload = bool(
        retry_precond
        and last_auto.get('status') == 'REQUEST_FAILED'
        and last_cfg.get('http_status') in {429, 503, 529}
        and not isinstance(last_cfg.get('http_status'), bool)
        and last_cfg.get('delivery_state') in {'PROVIDER_REJECTED', 'PROVIDER_UNAVAILABLE'}
        and not has_partial
        and cooldown_ready
    )
    if typed:
        empty_delivery = retry_precond and all(_empty_typed_delivery(hand, attempt) for attempt in existing_auto)
        retry_parse_failed = bool(empty_delivery and cooldown_ready and not retry_provider_overload)
        retry_provider_overload = bool(empty_delivery and retry_provider_overload)
    return dict(
        can_retry=bool(retry_parse_failed or retry_provider_overload),
        retry_parse_failed=retry_parse_failed,
        retry_provider_overload=retry_provider_overload,
        ra_ms=ra_ms,
        last_rec_ms=last_rec_ms,
        has_partial=has_partial,
        reply_window_open=reply_window_open,
    )


def _empty_typed_delivery(hand, attempt):
    """Check the locally recorded instruction inventory before recovering delivery."""
    attempt_id = dossier.key(attempt['attempt_id'])
    call = hand / 'api_calls' / attempt_id
    if not (call / 'request.json').is_file():
        return False
    partial = optional(call / 'partial_reply.json')
    if partial is not None and partial.get('completed_financial_item') is not False:
        return False  # Unknown old partial records and finalized items both need protection.
    cfg = attempt.get('configuration') or {}
    if cfg.get('delivery_state') == 'RECEIVED':
        if attempt.get('error_code') not in {'OUTPUT_TRUNCATED', 'PROVIDER_INCOMPLETE',
                                             'PROVIDER_FAILED', 'MISSING_FINANCIAL_INSTRUCTION'}:
            return False
        try:
            receipt = load(call / 'reply.json')
            response = review.instruction.decode(receipt['text'])['response']
            return not review.instruction.has_completed_financial_item(response)
        except (OSError, ValueError, KeyError, TypeError):
            return False
    return (
        attempt.get('status') in {'TIMEOUT', 'REQUEST_FAILED'}
        and (cfg.get('delivery_state') == 'DELIVERY_UNKNOWN'
             or (cfg.get('delivery_state') in {'PROVIDER_REJECTED', 'PROVIDER_UNAVAILABLE'}
                 and cfg.get('http_status') in {429, 503, 529}))
    )


def _next_initial_is_heavy(cfg, existing_auto):
    if not isinstance(cfg, dict):
        return False
    fb_target = _standby_model_target(cfg)
    used_fb = any((a.get('configuration') or {}).get('is_fallback') is True for a in (existing_auto or ()))
    uses_fb = bool(existing_auto and fb_target is not None and not used_fb)
    next_model = fb_target['model'] if uses_fb else cfg.get('model')
    timeout_explicit = bool(cfg.get('fallback_timeout_explicit') if uses_fb else cfg.get('timeout_explicit'))
    return bool(
        ('pro' in str(next_model or '').lower() or 'reasoner' in str(next_model or '').lower())
        and not timeout_explicit
    )


def _initial_dispatch_eligibility(
    hand,
    existing_auto,
    *,
    now_ms,
    deadline_ms,
    max_attempts,
    recover_only=False,
    ignore_retry_after=False,
):
    r_dec = _initial_retry_decision(
        hand,
        existing_auto,
        now_ms=now_ms,
        deadline_ms=deadline_ms,
        max_attempts=max_attempts,
        recover_only=recover_only,
        ignore_retry_after=ignore_retry_after,
    )
    has_sent_call = bool(_sent_api_calls(hand))
    can_first_dispatch = bool(
        not recover_only
        and not existing_auto
        and not has_sent_call
        and r_dec['reply_window_open']
    )
    return {
        **r_dec,
        'has_sent_call': has_sent_call,
        'can_first_dispatch': can_first_dispatch,
        'can_dispatch': bool(can_first_dispatch or r_dec['can_retry']),
    }


def _deal_hand(
    d,
    hand,
    service,
    cfg,
    *,
    recover_only=False,
    prompt_version=None,
    input_profile=None,
    service_deadline_mono=None,
    _inline_failover_used=False,
):
    eff_service_deadline = (
        service_deadline_mono
        if service_deadline_mono is not None
        else (
            float(cfg['service_deadline_mono'])
            if isinstance(cfg, dict) and cfg.get('service_deadline_mono') is not None
            else (
                time.monotonic() + float(cfg['service_budget_s'])
                if isinstance(cfg, dict) and cfg.get('service_budget_s') is not None
                else None
            )
        )
    )
    exp = load(hand / 'expected.json')
    plan_cfg = exp.get('plan') or {}
    verdict_interface = plan_cfg.get('verdict_interface')
    typed = verdict_interface == review.instruction.INTERFACE
    min_service_s = 0.0 if typed else 45.0
    link_todo = None
    llm_input = None
    retry_parse_failed = False
    retry_provider_overload = False
    pending_link_c_plan = None
    inline_retry_call = False
    with seal.hand_exclusive_lock(hand, timeout_s=60.0):
        with _short_writer(d):
            _reconcile_unfinished_initial_calls(d, hand)
            if not (hand / 'decision.json').is_file():
                d.select(hand)
            now = d.clock()
            if (hand / 'decision.json').is_file():
                decision = load(hand / 'decision.json')
                action = decision['judgment']['action']
                blocked_link = None
                if (
                    _LEGACY_V21_EXECUTION_ALLOWED
                    and action == 'Accept'
                    and now < exp['expiry_ms']
                    and not (hand / 'tracking' / 'link.json').is_file()
                    and not _link_blocked(hand / 'tracking')
                ):
                    req = optional(hand / 'tracking' / 'request.json')
                    c_plan = (req.get('condition') if isinstance(req, dict) else None) or _recover_condition_plan(hand, decision)
                    if c_plan:
                        link_todo = c_plan
                    else:
                        blocked_link = _seal_terminal_block(d, hand, 'condition_plan_missing', terminal=True)
                if link_todo is None:
                    result = dict(hand_id=hand.name, status='ALREADY_DECIDED', decision=action, link=blocked_link)
            elif not (hand / 'evidence' / 'input.md').is_file():
                issuance_notes = sorted(
                    (load(p) for p in (hand / 'issuance').glob('*.json')),
                    key=lambda n: (int(n.get('recorded_at_ms') or 0), str(n.get('state') or '')),
                )
                if issuance_notes:
                    last_note = issuance_notes[-1]
                    plan_cfg_n = exp.get('plan') if isinstance(exp.get('plan'), dict) else None
                    sched_ms = exp.get('scheduled_at_ms')
                    grace_ms = plan_cfg_n.get('deal_grace_ms') if isinstance(plan_cfg_n, dict) else None
                    win_closed = bool(
                        last_note.get('window_closed_at_ms')
                        or (type(sched_ms) is int and type(grace_ms) is int and now >= sched_ms + grace_ms)
                    )
                    result = dict(
                        hand_id=hand.name,
                        status='NO_EVIDENCE',
                        block_state=last_note.get('state'),
                        reason=last_note.get('reason'),
                        attempts=last_note.get('attempt_count', 1),
                        window_closed=win_closed,
                    )
                else:
                    result = dict(hand_id=hand.name, status='NO_EVIDENCE')
            else:
                meta = d.verify_evidence(hand)
                deadline = dossier.Dossiers.reply_deadline(exp, meta)
                existing_auto = _auto_attempts(hand)
                notes = [load(p) for p in (hand / 'issuance').glob('*.json')]
                bjt_today = (now + 8 * 3_600_000) // dossier.DAY
                max_initial_attempts = _max_initial_attempts(cfg)
                last_auto = existing_auto[-1] if existing_auto else None
                last_cfg = (last_auto.get('configuration') if isinstance(last_auto, dict) and isinstance(last_auto.get('configuration'), dict) else {})
                elig = _initial_dispatch_eligibility(
                    hand,
                    existing_auto,
                    now_ms=now,
                    deadline_ms=deadline,
                    max_attempts=max_initial_attempts,
                    recover_only=recover_only,
                )
                retry_parse_failed = elig['retry_parse_failed']
                retry_provider_overload = elig['retry_provider_overload']
                can_retry_initial = elig['can_retry']
                reply_window_open = elig['reply_window_open']
                budget_exhausted_today = any(
                    n.get('state') == 'DAILY_BUDGET_EXHAUSTED'
                    and ((n.get('recorded_at_ms') or 0) + 8 * 3_600_000) // dossier.DAY == bjt_today
                    for n in notes
                )
                rem_service_s = (eff_service_deadline - time.monotonic()) if eff_service_deadline is not None else None
                if deadline is not None and now >= deadline:
                    result = dict(hand_id=hand.name, status='REPLY_WINDOW_CLOSED')
                elif existing_auto and not can_retry_initial:
                    result = dict(hand_id=hand.name, status='AUTO_ATTEMPTED', last_status=existing_auto[-1].get('status'))
                elif budget_exhausted_today:
                    result = dict(hand_id=hand.name, status='DAILY_BUDGET_EXHAUSTED')
                elif recover_only:
                    return dict(hand_id=hand.name, status='NOT_DISPATCHED')
                elif not reply_window_open:
                    result = dict(hand_id=hand.name, status='REPLY_WINDOW_CLOSED')
                elif not cfg.get('api_key') and cfg.get('transport') is None:
                    d.note(hand, 'LLM_NOT_CONFIGURED', 'missing_api_key')
                    result = dict(hand_id=hand.name, status='LLM_NOT_CONFIGURED')
                elif not recover_only and not _LEGACY_V21_EXECUTION_ALLOWED:
                    result = dict(hand_id=hand.name, status='LEGACY_DEAL_RETIRED_IN_V22')
                elif rem_service_s is not None and rem_service_s <= min_service_s:
                    d.note(hand, 'SERVICE_BUDGET_DEFERRED', f'remaining_service_s={rem_service_s:.1f}')
                    result = dict(hand_id=hand.name, status='SERVICE_BUDGET_DEFERRED')
                else:
                    _, input_bytes, source = evidence(hand)
                    contracts_pair = [contract_fields(dossier.player.bind(case, card, card['side']))
                                      for case, card in zip(source['cases'], source['cards'])]
                    llm_input = (meta, input_bytes, contracts_pair)
        if link_todo is not None:
            pass
        elif llm_input is None:
            with _short_writer(d):
                _safe_summary(d, exp['expiry_ms'])
            return result
        else:
            meta, input_bytes, contracts_pair = llm_input
            req_ms = d.clock()
            if not _initial_reply_window_open(req_ms, deadline, typed):
                return dict(
                    hand_id=hand.name,
                    status='AUTO_ATTEMPTED' if existing_auto else 'REPLY_WINDOW_CLOSED',
                    **({'last_status': existing_auto[-1].get('status')} if existing_auto else {}),
                )
            rem_service_s = (eff_service_deadline - time.monotonic()) if eff_service_deadline is not None else None
            if rem_service_s is not None and rem_service_s <= min_service_s:
                with _short_writer(d):
                    d.note(hand, 'SERVICE_BUDGET_DEFERRED', f'remaining_service_s={rem_service_s:.1f}')
                    _safe_summary(d, exp['expiry_ms'])
                return dict(hand_id=hand.name, status='SERVICE_BUDGET_DEFERRED')
            p0_profile = getattr(dossier.player, 'INPUT_PROFILE_P0_STRICT', 'p0_strict@1')
            legacy_profile = getattr(dossier.player, 'INPUT_PROFILE_LEGACY', 'legacy_v1')
            retry_request = None
            if typed and existing_auto:
                first_attempt = dossier.key(existing_auto[0]['attempt_id'])
                retry_request = load(hand / 'api_calls' / first_attempt / 'request.json')
                # Keep recovery on the originally authorized provider route.
                endpoint = review.instruction.responses_endpoint(review._normalize_endpoint(cfg.get('endpoint')))
                if retry_request['endpoint'] != endpoint:
                    return dict(hand_id=hand.name, status='AUTO_ATTEMPTED', error='initial_retry_provider_changed')
            eff_prompt_version = prompt_version or plan_cfg.get('prompt_version')
            if verdict_interface is None and eff_prompt_version is None:
                eff_prompt_version = review.INITIAL_SYSTEM_PROMPT_VERSION
            eff_input_profile = input_profile or meta.get('input_profile') or plan_cfg.get('input_profile') or (
                p0_profile if review.uses_p5_contract(eff_prompt_version) else legacy_profile
            )
            req_input_profile = eff_input_profile if eff_input_profile != legacy_profile else None
            fb_target = None if typed else _standby_model_target(cfg)
            already_used_fallback = any((a.get('configuration') or {}).get('is_fallback') is True for a in existing_auto)
            use_fallback = bool(
                (retry_parse_failed or retry_provider_overload)
                and fb_target is not None
                and not already_used_fallback
            )
            if use_fallback:
                active_model = fb_target['model']
                active_endpoint = fb_target['endpoint']
                active_key = fb_target['api_key']
                active_effort = fb_target['reasoning_effort']
                active_transport = fb_target['transport']
                call_timeout_s = float(fb_target['timeout_s'])
                budget_role = 'astra_player_initial_fallback'
                fallback_context = {
                    'is_fallback': True,
                    'fallback_from_model': (last_auto or {}).get('model') or cfg.get('model'),
                    'fallback_from_attempt_id': (last_auto or {}).get('attempt_id'),
                    'fallback_reason': (f"HTTP_{last_cfg.get('http_status')}" if retry_provider_overload
                                        else (last_auto or {}).get('error_code') or 'PARSE_FAILED'),
                }
            else:
                active_model = retry_request['model'] if retry_request else cfg['model']
                active_endpoint = retry_request['endpoint'] if retry_request else cfg.get('endpoint')
                active_key = cfg.get('api_key')
                active_effort = retry_request['parameters']['reasoning_effort'] if retry_request else cfg.get('reasoning_effort')
                active_transport = cfg.get('transport')
                call_timeout_s = float(cfg.get('initial_timeout_s') or cfg.get('timeout_s', 300))
                is_heavy_model = ('pro' in str(active_model or '').lower() or 'reasoner' in str(active_model or '').lower())
                if not cfg.get('timeout_explicit') and is_heavy_model:
                    call_timeout_s = max(call_timeout_s, 600.0)
                budget_role = 'astra_player_initial'
                fallback_context = None
            call_timeout_s = min(call_timeout_s, 720.0)
            if rem_service_s is not None:
                call_timeout_s = min(call_timeout_s, rem_service_s if typed else rem_service_s - 20.0)
            if deadline is not None:
                remaining_reply_s = (deadline - req_ms) / 1000.0
                call_timeout_s = min(call_timeout_s, remaining_reply_s if typed else remaining_reply_s - 15.0)
            eff_stream = retry_request['parameters']['stream'] if retry_request else _stream_enabled(cfg)
            attempt_id = dossier.identity('auto', hand.name, req_ms, active_model, len(existing_auto))
            request_metadata = None
            if verdict_interface is not None:
                contracts_pair = dossier.hand_contract_pair(hand)
                request_metadata = dict(initial_context=dict(
                    dossier_id=exp['dossier_id'], hand_id=hand.name, attempt_id=attempt_id,
                ))
            if retry_request is not None:
                dossier.verify_financial_hand_request(hand, first_attempt, retry_request, contracts_pair, verdict_interface)
                req_payload = review.reissue_financial_request(retry_request, attempt_id, req_ms)
            else:
                req_payload = review.build_initial_request_payload(
                    input_bytes.decode('utf-8'),
                    contract_pair=contracts_pair,
                    model=active_model,
                    prompt_version=eff_prompt_version,
                    verdict_interface=verdict_interface,
                    input_profile=req_input_profile,
                    reasoning_effort=active_effort,
                    stream=eff_stream,
                    endpoint=review._normalize_endpoint(active_endpoint),
                    packet_hash=meta['input_sha256'],
                    requested_at_ms=req_ms,
                    fidelity='EXACT',
                    metadata=request_metadata,
                )
            if fallback_context is not None:
                req_payload['fallback_context'] = dict(fallback_context)
            call = hand / 'api_calls' / attempt_id
            dispatch_files = {
                'request.json': dossier.encode(review.sanitize_model_request(req_payload)),
                'dispatch.json': dossier.encode(dict(
                    started_at_ms=d.clock(),
                    requested_at_ms=req_ms,
                    model=active_model,
                    timeout_s=call_timeout_s,
                )),
            }
            if verdict_interface == review.instruction.INTERFACE:
                body = review.instruction.request_body(req_payload)
                dispatch_files['provider_request.json'] = review.instruction.canonical(body).encode('utf-8')
            dossier.publish(call, dispatch_files)
            attempt_start_mono = time.monotonic()
            try:
                ai_res = _call_with_supported_kwargs(
                    review.decide_initial_hand,
                    input_bytes.decode('utf-8'),
                    contract_pair=contracts_pair,
                    api_key=active_key or 'test-key',
                    model=active_model,
                    prompt_version=req_payload['prompt_version'],
                    request_payload=req_payload,
                    input_profile=req_input_profile,
                    endpoint=active_endpoint,
                    timeout_s=call_timeout_s,
                    retries=0,  # The dossier decides whether another delivery attempt is eligible.
                    reasoning_effort=active_effort,
                    stream=eff_stream,
                    budget=cfg.get('budget'),
                    budget_role=budget_role,
                    packet_hash=meta['input_sha256'],
                    transport=active_transport,
                    on_partial=lambda partial: _remember_partial(call, d, partial),
                    on_response=lambda reply: _remember_reply(call, d, reply,
                                                             received_at_ms=reply.get('received_at_ms') if typed else None),
                    receipt_only=verdict_interface is not None,
                    receipt_clock=d.clock if typed else None,
                )
            except signal_llm_review.DailyBudgetExceeded as exc:
                with _short_writer(d):
                    dossier.write(call / 'not_sent.json', dossier.encode(dict(reason='DAILY_BUDGET_EXHAUSTED')))
                    d.note(hand, 'DAILY_BUDGET_EXHAUSTED', str(exc)[:180])
                result = dict(hand_id=hand.name, status='DAILY_BUDGET_EXHAUSTED', error=str(exc))
            except Exception as exc:
                elapsed_s = time.monotonic() - attempt_start_mono
                with _short_writer(d):
                    att = _record_initial_reply(d, hand, call, req_payload, error=exc)
                result = dict(hand_id=hand.name, status=att['status'], error=att.get('error'))
                if att['status'] == 'VALID':
                    result['decision'] = att['judgment']['action']
                    with _short_writer(d):
                        d.note(hand, 'POST_RESPONSE_ERROR', type(exc).__name__)
                    if result['decision'] == 'Accept':
                        pending_link_c_plan = _recover_condition_plan(hand, load(hand / 'decision.json'))
                        if not pending_link_c_plan:
                            with _short_writer(d):
                                result['link'] = _seal_terminal_block(d, hand, 'condition_plan_missing', terminal=True)
                elif (
                    not _inline_failover_used
                    and len(existing_auto) == 0
                    and max_initial_attempts >= 2
                    and fb_target is not None
                    and elapsed_s < 30.0
                ):
                    now_after = d.clock()
                    fb_dec = _initial_retry_decision(
                        hand,
                        [att],
                        now_ms=now_after,
                        deadline_ms=deadline,
                        max_attempts=max_initial_attempts,
                        recover_only=False,
                        ignore_retry_after=True,
                    )
                    ra_val = fb_dec['ra_ms'] / 1000.0
                    fb_room_s = 65.0 + ra_val
                    rem_svc_after = (eff_service_deadline - time.monotonic()) if eff_service_deadline is not None else None
                    if (
                        fb_dec['retry_provider_overload']
                        and ra_val <= 5.0
                        and (rem_svc_after is None or rem_svc_after >= fb_room_s)
                        and (deadline is None or (deadline - now_after) >= int(fb_room_s * 1000))
                    ):
                        if 0 < ra_val <= 5.0 and fb_target['transport'] is None:
                            time.sleep(ra_val)
                        if d.clock() >= fb_dec['last_rec_ms'] + fb_dec['ra_ms']:
                            inline_retry_call = True
            else:
                with _short_writer(d):
                    att = _record_initial_reply(d, hand, call, req_payload, result=ai_res)
                    verdict = (att.get('judgment') or {}).get('action')
                link_res = None
                if att.get('status') == 'VALID' and verdict == 'Accept':
                    legacy_plan = ai_res.get('condition_plan') if att['parser'] != dossier.VERDICT_SEAL else None
                    pending_link_c_plan = legacy_plan or _recover_condition_plan(hand, load(hand / 'decision.json'))
                    if not pending_link_c_plan:
                        with _short_writer(d):
                            link_res = _seal_terminal_block(d, hand, 'condition_plan_missing', terminal=True)
                result = dict(hand_id=hand.name, status=att.get('status'), decision=verdict,
                              error=att.get('error'), link=link_res)
    if inline_retry_call:
        return _deal_hand(
            d, hand, service, cfg,
            recover_only=False,
            prompt_version=prompt_version,
            input_profile=input_profile,
            service_deadline_mono=eff_service_deadline,
            _inline_failover_used=True,
        )
    if link_todo is not None:
        link_res = _link_deal_accept(d, hand, service, link_todo, eff_service_deadline)
        result = dict(hand_id=hand.name, status='ALREADY_DECIDED', decision='Accept', link=link_res)
    elif pending_link_c_plan is not None:
        result['link'] = _link_deal_accept(d, hand, service, pending_link_c_plan, eff_service_deadline)
    with _short_writer(d):
        _safe_summary(d, exp['expiry_ms'])
    return result


def recover_initial(d, service, *, llm_config=None, allow_post_window_retry=False, service_deadline_mono=None):
    """Finish an existing frozen hand after the dispatch window.

    Default `allow_post_window_retry=False` is receipt-only and never calls the model.
    Review sync can continue a typed delivery inside the original reply window.
    Both recovery modes reconcile archived receipts under the deal lock first.
    """
    if allow_post_window_retry:
        _require_legacy_v21_allowed('recover_initial_post')
    out = []
    eff_cfg = _llm_settings(llm_config) if allow_post_window_retry else {}
    eff_service_deadline = service_deadline_mono
    if allow_post_window_retry and eff_service_deadline is None:
        cfg_service_budget_s = float(eff_cfg.get('service_budget_s') or 810.0)
        eff_service_deadline = (
            float(eff_cfg['service_deadline_mono'])
            if eff_cfg.get('service_deadline_mono') is not None
            else time.monotonic() + cfg_service_budget_s
        )
    with ExitStack() as lease:
        try:
            lease.enter_context(dossier.writer(d.root / '.auto-deal'))
        except (BlockingIOError, PermissionError):
            return out
        cutoff = d.path(d.clock()).name
        for folder in sorted((d.root / 'dossiers').glob('Deribit_BTC_*'), reverse=True):
            if folder.name < cutoff and not any(
                not (p.parent / 'not_sent.json').is_file()
                for p in (*folder.glob('hands/*/api_calls/*/dispatch.json'),
                          *folder.glob('hands/*/api_calls/*/request.json'))
            ):
                continue  # Old sealed dossiers predate this recovery journal.
            for hand in sorted((folder / 'hands').glob('hand_*'), key=lambda p: p.name):
                try:
                    exp = load(hand / 'expected.json')
                    if exp['sample'] != 'SCHEDULED':
                        continue
                    if (hand / 'tracking/request.json').exists() or (hand / 'tracking/link.json').exists():
                        continue  # sync-open already recovers native lock requests
                    plan_cfg = exp.get('plan') or {}
                    typed = plan_cfg.get('verdict_interface') == review.instruction.INTERFACE
                    decision = optional(hand / 'decision.json')
                    if decision and decision['judgment']['action'] != 'Accept':
                        continue
                    calls = _sent_api_calls(hand)
                    unfinished = any(not (hand / 'responses' / c.name / 'attempt.json').is_file() for c in calls)
                    saved_valid = any(load(p).get('status') == 'VALID' for p in dossier.attempts(hand))
                    now = d.clock()
                    if unfinished or (saved_valid and not decision) or (decision and now < exp['expiry_ms']):
                        if not _link_blocked(hand / 'tracking'):
                            can_continue = typed and allow_post_window_retry and now < exp['expiry_ms']
                            out.append(_deal_hand(
                                d, hand, service, eff_cfg if can_continue else {},
                                recover_only=not can_continue, service_deadline_mono=eff_service_deadline,
                            ))
                        continue
                    if (
                        allow_post_window_retry
                        and not decision
                        and not _link_blocked(hand / 'tracking')
                        and (hand / 'evidence' / 'identity.json').is_file()
                        and now < exp['expiry_ms']
                    ):
                        slot_ms = exp.get('scheduled_at_ms')
                        grace_ms = int(plan_cfg.get('deal_grace_ms') or 30 * dossier.MINUTE)
                        # Wait until strictly after the final 16:32:00Z (+15s AccuracySec) deal timer tick.
                        post_schedule_cutoff_ms = (
                            slot_ms + grace_ms + 3 * dossier.MINUTE
                            if type(slot_ms) is int
                            else None
                        )
                        if not typed and (post_schedule_cutoff_ms is None or now < post_schedule_cutoff_ms):
                            continue
                        meta = d.verify_evidence(hand)
                        deadline = dossier.Dossiers.reply_deadline(exp, meta)
                        if not _initial_reply_window_open(now, deadline, typed):
                            if now >= deadline:
                                with _short_writer(d):
                                    notes_exp = [load(p) for p in (hand / 'issuance').glob('*.json')]
                                    if not any(n.get('state') == 'REPLY_WINDOW_CLOSED' for n in notes_exp):
                                        d.note(hand, 'REPLY_WINDOW_CLOSED', '截止前没有有效回复，保留所有尝试')
                                        _safe_summary(d, exp['expiry_ms'])
                            continue
                        existing_auto = _auto_attempts(hand)
                        max_att = _max_initial_attempts(eff_cfg)
                        elig = _initial_dispatch_eligibility(
                            hand,
                            existing_auto,
                            now_ms=now,
                            deadline_ms=deadline,
                            max_attempts=max_att,
                            recover_only=False,
                        )
                        if elig['can_dispatch']:
                            rem_svc = (eff_service_deadline - time.monotonic()) if eff_service_deadline is not None else None
                            next_heavy = not typed and _next_initial_is_heavy(eff_cfg, existing_auto)
                            min_post_svc_s = 0.0 if typed else (
                                320.0
                                if next_heavy and (deadline is None or (deadline - now) >= 420_000)
                                else 45.0
                            )
                            if rem_svc is not None and rem_svc <= min_post_svc_s:
                                with _short_writer(d):
                                    d.note(
                                        hand,
                                        'SERVICE_BUDGET_DEFERRED',
                                        f'post_window_sync_deferred:rem_service_s={rem_svc:.1f}',
                                    )
                                    _safe_summary(d, exp['expiry_ms'])
                                out.append(dict(hand_id=hand.name, status='SERVICE_BUDGET_DEFERRED'))
                                continue
                            out.append(_deal_hand(
                                d,
                                hand,
                                service,
                                eff_cfg,
                                recover_only=False,
                                prompt_version=plan_cfg.get('prompt_version'),
                                input_profile=plan_cfg.get('input_profile'),
                                service_deadline_mono=eff_service_deadline,
                            ))
                except (Blocked, OSError, ValueError, KeyError, TypeError) as exc:
                    out.append(_hand_error(d, hand, exc))
    return out


def _compact_triggers(triggers, keys=('category', 'code', 'summary_cn')):
    if not isinstance(triggers, list):
        return []
    return [{k: t.get(k) for k in keys} for t in triggers if isinstance(t, dict)]


def _condition_check_summary(check_events, *, asof_ms=None, check_clock=None, expiry_ms=None):
    """Deduplicate grid checks per observed timestamp (preferring resolved checks over UNKNOWN)."""
    by_tick = {}
    for idx, ev in enumerate(check_events):
        kind = str(ev.get('kind', ''))
        if not kind.startswith('CONDITION_'):
            continue
        obs = ev.get('observed_at_ms')
        rec = ev.get('recorded_at_ms') or 0
        key = obs if isinstance(obs, int) else f'idx_{idx}_{ev.get("event_id")}'
        order_key = (obs if isinstance(obs, int) else rec, kind != 'CONDITION_UNKNOWN', rec, str(ev.get('event_id') or ''))
        prev = by_tick.get(key)
        if prev is None or order_key > prev[0]:
            by_tick[key] = (order_key, ev)
    ordered = [pair[1] for pair in sorted(by_tick.values(), key=lambda pair: pair[0])]
    triggered = sum(1 for e in ordered if e.get('kind') == 'CONDITION_TRIGGERED')
    not_triggered = sum(1 for e in ordered if e.get('kind') == 'CONDITION_NOT_TRIGGERED')
    unknown = sum(1 for e in ordered if e.get('kind') == 'CONDITION_UNKNOWN')
    latest = ordered[-1] if ordered else None
    first_at = (check_clock or {}).get('first_at_ms')
    interval = (check_clock or {}).get('interval_ms')
    closed_asof_ms = (asof_ms - dossier.MINUTE) if isinstance(asof_ms, int) else None
    not_due = not latest and isinstance(closed_asof_ms, int) and isinstance(first_at, int) and closed_asof_ms < first_at
    latest_at_ms = ((latest.get('observed_at_ms') or latest.get('recorded_at_ms')) if latest else None)
    due = None
    if isinstance(closed_asof_ms, int) and isinstance(first_at, int) and isinstance(interval, int) and interval > 0:
        limit = min(closed_asof_ms, expiry_ms - 1) if isinstance(expiry_ms, int) else closed_asof_ms
        if limit >= first_at:
            due = first_at + (limit - first_at) // interval * interval
    mech_state = ('TRIGGERED' if triggered
                  else 'NOT_DUE' if not_due
                  else 'DATA_GAP' if (not latest or latest.get('kind') == 'CONDITION_UNKNOWN'
                                      or (due is not None and (latest_at_ms or 0) < due))
                  else 'INTACT')
    return dict(
        total=len(ordered), triggered=triggered, not_triggered=not_triggered,
        unknown=unknown, latest_at_ms=latest_at_ms, mechanical_condition_state=mech_state,
    )


def _event_projection(ev):
    body = ev.get('body') if isinstance(ev.get('body'), dict) else {}
    kind = ev['kind']
    item = dict(event_id=ev.get('event_id'), kind=kind,
                observed_at_ms=ev.get('observed_at_ms'), recorded_at_ms=ev.get('recorded_at_ms'))
    if kind in {'AI_HOLD', 'AI_REVOKE', 'AI_HOLD_UNKNOWN'}:
        item.update(review_id=body.get('review_id'), verdict=body.get('verdict'),
                    trigger_categories=body.get('trigger_categories'),
                    triggers=_compact_triggers(body.get('triggers')),
                    model=body.get('model'),
                    reasoning_effort=body.get('reasoning_effort'),
                    usage=_normalize_usage(body.get('usage')),
                    protocol_status=body.get('protocol_status'),
                    shadow_action=body.get('shadow_action'),
                    summary=body.get('public_reply'))
    elif kind == 'HOLD_REVIEW_FAILED':
        item.update(review_id=body.get('review_id'), verdict='FAILED',
                    trigger_categories=body.get('trigger_categories'),
                    triggers=_compact_triggers(body.get('triggers')),
                    model=body.get('model'),
                    reasoning_effort=body.get('reasoning_effort'),
                    summary=body.get('detail') or body.get('error'))
    elif kind == 'HOLD_REVIEW_QUEUED':
        item.update(trigger_categories=body.get('trigger_categories'),
                    triggers=_compact_triggers(body.get('triggers')),
                    summary='等待去抖合并窗口完成')
    elif kind == 'HOLD_REVIEW_SKIPPED':
        item.update(reason=body.get('reason'),
                    trigger_categories=body.get('trigger_categories'),
                    triggers=_compact_triggers(body.get('triggers')),
                    summary=body.get('summary_cn') or body.get('detail') or body.get('reason'))
    elif kind == 'SIMULATED_ORDER':
        item.update(summary=f"买回 {body.get('instrument')} · 成本 {body.get('cost_btc')} BTC")
    elif kind == 'SHADOW_ACTION':
        item.update(summary=f"{body.get('action')} · {', '.join(body.get('quote_gap_reasons') or [])}")
    elif kind == 'SHADOW_EXITED':
        tier = body.get('valuation_tier')
        pnl = body.get('exit_pnl_btc')
        ind = body.get('indicative_exit_pnl_btc')
        summary = f"影子终局退出 · {tier or 'UNPRICED'}"
        if pnl is not None:
            summary += f" · 退出盈亏 {pnl} BTC"
        elif ind is not None:
            summary += f" · 指示性浮动 {ind} BTC"
        item.update(
            review_id=body.get('review_id'),
            valuation_tier=tier,
            exit_pnl_btc=pnl,
            indicative_exit_pnl_btc=ind,
            shadow_exit_at_ms=body.get('shadow_exit_at_ms'),
            snapshot_sha256=body.get('snapshot_sha256'),
            summary=summary,
        )
    elif kind == 'CONDITION_TRIGGERED':
        res = body.get('result') if isinstance(body.get('result'), dict) else {}
        item.update(summary=res.get('rule') or '原冻结条件已触发')
    elif kind == 'ENTRY_REVALIDATED':
        item.update(
            verdict=body.get('verdict'),
            revalidated_at_ms=body.get('revalidated_at_ms'),
            summary=f"入场有效性复核通过 · {body.get('short_instrument')}/{body.get('long_instrument')}",
        )
    elif kind in {'LIVE_EXECUTION_ARCHIVED', 'LIVE_EXECUTION_REVISED'}:
        reason = body.get('actual_exit_reason') or body.get('terminal_outcome') or 'SETTLED'
        pnl = body.get('realized_pnl_btc')
        prefix_lbl = "实盘结算修正" if kind == 'LIVE_EXECUTION_REVISED' else "实盘执行归档"
        summary = f"{prefix_lbl} · {reason}"
        if pnl is not None:
            summary += f" · 已实现盈亏 {pnl} BTC"
        item.update(
            exec_episode_id=body.get('exec_episode_id'),
            actual_exit_reason=body.get('actual_exit_reason'),
            terminal_outcome=body.get('terminal_outcome'),
            realized_pnl_btc=pnl,
            actual_fees_btc=body.get('actual_fees_btc'),
            settlement_pnl_btc=body.get('settlement_pnl_btc'),
            cashflow_btc=body.get('cashflow_btc'),
            revision_id=body.get('revision_id'),
            revision_seq=body.get('revision_seq'),
            changed_fields=body.get('changed_fields'),
            summary=summary,
        )
    return item


def _episode_management_data(ep, frozen, sorted_events, *, contract=None, include_reply=True):
    check_events = [e for e in sorted_events if str(e.get('kind', '')).startswith('CONDITION_')]
    trig_events = [e for e in sorted_events if e.get('kind') == 'CONDITION_TRIGGERED']
    rev_events = [e for e in sorted_events if e.get('kind') == 'AI_REVOKE']
    sx_events = [e for e in sorted_events if e.get('kind') == 'SHADOW_EXITED']
    buybacks = [e for e in sorted_events if e.get('kind') == 'SIMULATED_ORDER'
                and (e.get('body') or {}).get('action') == 'BUY_BACK_SHORT']
    no_quotes = [e for e in sorted_events if e.get('kind') == 'SHADOW_ACTION'
                 and (e.get('body') or {}).get('action') == 'REVOKE_RECORDED_NO_QUOTE']

    reviews = []
    seen_ids = set()
    if ep is not None and (ep / 'reviews').is_dir():
        for folder in sorted((ep / 'reviews').glob('rev_*')):
            dec = optional(folder / 'decision.json')
            if not dec:
                continue
            rev_id = dec.get('review_id') or folder.name
            seen_ids.add(rev_id)
            rec = {k: dec.get(k) for k in (
                'review_id', 'status', 'verdict', 'ai_management_verdict', 'mechanical_condition_state',
                'protocol_status', 'shadow_action', 'trigger_categories', 'affected_conditions',
                'mapped_condition_ids', 'unmapped_condition_ids', 'condition_id_mapping_status',
                'model', 'reasoning_effort', 'requested_at_ms', 'decided_at_ms', 'input_sha256', 'raw_sha256')}
            if dec.get('review_channel') is not None:
                rec['review_channel'] = dec['review_channel']
            if dec.get('new_qualified_data_present') is not None:
                rec['new_qualified_data_present'] = dec['new_qualified_data_present']
            rev_snap = optional(folder / 'review_snapshot.json')
            snap_dict = rev_snap if isinstance(rev_snap, dict) else {}
            pin_mode = dec.get('pin_eval_mode') if dec.get('pin_eval_mode') is not None else snap_dict.get('pin_eval_mode')
            ch_ready = dec.get('channel_readiness') if isinstance(dec.get('channel_readiness'), dict) else snap_dict.get('channel_readiness')
            if pin_mode is not None:
                rec['pin_eval_mode'] = pin_mode
            if isinstance(ch_ready, dict):
                rec['channel_readiness'] = ch_ready
            if snap_dict:
                rec['evidence_snapshot'] = {
                    k: snap_dict[k]
                    for k in ('reviewed_at_ms', 'evidence_asof_ms', 'pin', 'pin_eval_mode',
                              'channel_readiness', 'flow_qualification_status', 'flow_asof_ms')
                    if k in snap_dict and snap_dict[k] is not None
                }
            att_dec = optional(folder / 'attempt.json')
            if rec.get('reasoning_effort') is None and isinstance(att_dec, dict) and att_dec.get('reasoning_effort') is not None:
                rec['reasoning_effort'] = att_dec.get('reasoning_effort')
            rec['usage'] = _normalize_usage(dec.get('usage')) or _normalize_usage((att_dec or {}).get('usage'))
            rec['triggers'] = _compact_triggers(
                dec.get('triggers'), keys=('category', 'code', 'summary_cn', 'observed_at_ms'))
            if include_reply:
                rec['public_reply'] = dec.get('public_reply')
                in_path, raw_path = folder / 'input.md', folder / 'response.raw'
                rec['input_md'] = bounded(in_path).decode('utf-8') if in_path.is_file() else None
                rec['raw_reply'] = bounded(raw_path).decode('utf-8') if raw_path.is_file() else None
            reviews.append(rec)
    for ev in sorted_events:
        if ev.get('kind') == 'HOLD_REVIEW_FAILED':
            b = ev.get('body') or {}
            review_id = b.get('review_id') or ev.get('event_id')
            if review_id in seen_ids:
                continue
            rec = dict(
                review_id=review_id,
                status=b.get('status') or 'FAILED',
                verdict=None,
                trigger_categories=b.get('trigger_categories') or [],
                triggers=_compact_triggers(
                    b.get('triggers'), keys=('category', 'code', 'summary_cn', 'observed_at_ms')),
                model=b.get('model'),
                reasoning_effort=b.get('reasoning_effort'),
                requested_at_ms=ev.get('observed_at_ms') or ev.get('recorded_at_ms'),
                decided_at_ms=ev.get('recorded_at_ms'),
                error=b.get('detail') or b.get('error') or 'HOLD_REVIEW_FAILED',
                usage=b.get('usage'), input_sha256=b.get('input_sha256'),
            )
            if include_reply and ep is not None and re.fullmatch(REVIEW_ID, str(review_id)):
                call_dir = ep / 'review_calls' / review_id
                response = optional(call_dir / 'reply.json') or {}
                rec['raw_reply'] = response.get('text')
                if (call_dir / 'input.md').is_file():
                    rec['input_md'] = bounded(call_dir / 'input.md').decode('utf-8')
            reviews.append(rec)
    reviews.sort(key=lambda r: (r.get('decided_at_ms') or r.get('requested_at_ms') or 0, str(r.get('review_id') or '')), reverse=True)

    trig_state = optional(ep / 'trigger_state.json') if ep is not None else None
    trig_state = trig_state if isinstance(trig_state, dict) else {}
    skip_events = [e for e in sorted_events if e.get('kind') == 'HOLD_REVIEW_SKIPPED']
    by_reason = {}
    raw_counts = trig_state.get('skip_counts')
    if isinstance(raw_counts, dict):
        for k, v in raw_counts.items():
            rk = str(k).strip().upper()
            if rk and rk not in {'NO_TRIGGER', 'NONE'} and isinstance(v, int) and v > 0:
                by_reason[rk] = v
    ev_counts = {}
    ev_skips = []
    for ev in skip_events:
        b = ev.get('body') if isinstance(ev.get('body'), dict) else {}
        r = str(b.get('reason') or '').strip().upper()
        if not r or r in {'NO_TRIGGER', 'NONE'}:
            continue
        ev_counts[r] = ev_counts.get(r, 0) + 1
        ev_skips.append(dict(
            reason=r,
            signature=b.get('signature'),
            trigger_categories=b.get('trigger_categories') or [],
            at_ms=ev.get('observed_at_ms') or ev.get('recorded_at_ms'),
            recorded_at_ms=ev.get('recorded_at_ms'),
            summary_cn=b.get('summary_cn') or b.get('detail'),
        ))
    for r, cnt in ev_counts.items():
        if cnt > by_reason.get(r, 0):
            by_reason[r] = cnt

    state_recent = []
    if isinstance(trig_state.get('recent_skips'), list):
        for s in trig_state['recent_skips']:
            norm_s = _normalize_skip_info(s, s.get('at_ms') if isinstance(s, dict) else None)
            if norm_s is not None:
                state_recent.append(norm_s)
    state_last = _normalize_skip_info(trig_state.get('last_skip'), None)
    recent_skips = state_recent or ev_skips[-10:]
    if state_last is not None and not any(
        s.get('reason') == state_last.get('reason') and s.get('at_ms') == state_last.get('at_ms')
        for s in recent_skips
    ):
        recent_skips.append(state_last)
    recent_skips = sorted(recent_skips, key=lambda s: int(s.get('at_ms') or s.get('recorded_at_ms') or 0))[-10:]
    last_skip = None
    if ev_skips and state_last:
        ev_ts = int(ev_skips[-1].get('at_ms') or 0)
        st_ts = int(state_last.get('at_ms') or 0)
        last_skip = ev_skips[-1] if ev_ts >= st_ts else state_last
    else:
        last_skip = ev_skips[-1] if ev_skips else (state_last or (recent_skips[-1] if recent_skips else None))
    total_skips = sum(by_reason.values())
    hold_skip_summary = dict(
        total_skips=total_skips,
        by_reason=by_reason,
        last_skip=last_skip,
        recent_skips=recent_skips,
    )

    cond_summary = _condition_check_summary(
        check_events, asof_ms=max((e.get('recorded_at_ms') or 0 for e in sorted_events), default=None),
        check_clock=(frozen or {}).get('check_clock'), expiry_ms=((frozen or {}).get('contract') or {}).get('expiry_ms'))
    mech_state = cond_summary['mechanical_condition_state']
    latest_rev = reviews[0] if reviews else {}
    verified_rev_events = [e for e in rev_events if _is_verified_revoke(e)]
    protocol_status = latest_rev.get('protocol_status') or ('DISCRETIONARY_REVOKE' if (not trig_events and verified_rev_events) else 'ALIGNED')
    shadow_action = latest_rev.get('shadow_action') or ('REVOKE_DISCRETIONARY' if (not trig_events and verified_rev_events) else 'HOLD_SHADOW_CONTINUE' if latest_rev.get('verdict') == 'HOLD' else 'NONE')

    valid_reviews = [r for r in reviews if r.get('status') == 'VALID']
    failed_reviews = [r for r in reviews if r.get('status') == 'FAILED']
    queued_events = [e for e in sorted_events if e.get('kind') == 'HOLD_REVIEW_QUEUED']
    tel_raw = trig_state.get('telemetry') if isinstance(trig_state.get('telemetry'), dict) else {}
    coalesced_debounce_count = (
        int(tel_raw['coalesced_debounce_count'])
        if isinstance(tel_raw.get('coalesced_debounce_count'), int)
        else len(queued_events) + sum(max(0, len(r.get('triggers') or []) - 1) for r in valid_reviews)
    )
    candidate_trigger_count = (
        int(tel_raw['candidate_triggers_seen'])
        if isinstance(tel_raw.get('candidate_triggers_seen'), int)
        else max(len(valid_reviews) + len(failed_reviews) + total_skips,
                 len(queued_events) + sum(len(r.get('triggers') or []) for r in valid_reviews))
    )
    tok_totals = {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0}
    has_tokens = False
    for r in valid_reviews:
        u = r.get('usage')
        if isinstance(u, dict) and any(isinstance(u.get(k), int) for k in tok_totals):
            has_tokens = True
            pt = u.get('prompt_tokens') if isinstance(u.get('prompt_tokens'), int) else 0
            ct = u.get('completion_tokens') if isinstance(u.get('completion_tokens'), int) else 0
            tt = u.get('total_tokens') if isinstance(u.get('total_tokens'), int) else (pt + ct)
            tok_totals['prompt_tokens'] += pt
            tok_totals['completion_tokens'] += ct
            tok_totals['total_tokens'] += tt
    management_telemetry = dict(
        grid_check_count=cond_summary['total'],
        candidate_trigger_count=candidate_trigger_count,
        coalesced_debounce_count=coalesced_debounce_count,
        skip_count=total_skips,
        skip_and_debounce_count=total_skips + coalesced_debounce_count,
        ai_review_count=len(valid_reviews),
        ai_failed_count=len(failed_reviews),
        ai_call_count=len(valid_reviews) + len(failed_reviews),
        usage=tok_totals if has_tokens else None,
    )

    c = (frozen or {}).get('contract') or contract or {}
    ep_meta = optional(ep / 'episode.json') if ep is not None else None
    hand_dir = None
    if ep is not None and isinstance(ep_meta, dict) and ep_meta.get('hand_id'):
        try:
            hand_dir = ep.parent.parent / 'hands' / dossier.key(ep_meta['hand_id'])
        except ValueError:
            hand_dir = None
    link_rec_ro = optional(hand_dir / 'tracking' / 'link.json') if hand_dir is not None else None
    sx_snapshot = None
    exit_terminal = False
    exit_state = 'ACTIVE'
    active_monitoring_stopped = False
    if sx_events:
        sx_body = sx_events[-1].get('body')
        if isinstance(sx_body, dict):
            sx_snapshot = dict(sx_body)
            exit_terminal = True
            exit_state = 'SHADOW_EXITED'
            active_monitoring_stopped = True
    elif (ep is not None
          and isinstance(ep_meta, dict)
          and ep_meta.get('mode') == 'SHADOW_DECISION'
          and ep_meta.get('actual_execution') is None
          and isinstance(link_rec_ro, dict)
          and link_rec_ro.get('execution_allowed') is False
          and (verified_rev_events or any(_is_verified_revoke(r) and r.get('status') in (None, 'VALID') for r in reviews))):
        valid_rev_src = verified_rev_events[-1] if verified_rev_events else next(
            r for r in reviews if _is_verified_revoke(r) and r.get('status') in (None, 'VALID')
        )
        rev_body = valid_rev_src.get('body') if isinstance(valid_rev_src.get('body'), dict) else valid_rev_src
        rev_id_fb = rev_body.get('review_id')
        saved_rq = optional(ep / 'reviews' / dossier.key(rev_id_fb) / 'revoke_quote.json') if rev_id_fb else None
        if isinstance((saved_rq or {}).get('shadow_exit_snapshot'), dict):
            sx_snapshot = dict(saved_rq['shadow_exit_snapshot'])
        else:
            rev_snap = optional(ep / 'reviews' / dossier.key(rev_id_fb) / 'review_snapshot.json') if rev_id_fb else None
            rev_dec = optional(ep / 'reviews' / dossier.key(rev_id_fb) / 'decision.json') if rev_id_fb else None
            dec_fb = rev_dec if isinstance(rev_dec, dict) else dict(rev_body)
            revoke_at_fb = (
                (saved_rq or {}).get('captured_at_ms')
                or dec_fb.get('decided_at_ms')
                or valid_rev_src.get('decided_at_ms')
                or valid_rev_src.get('available_at_ms')
                or valid_rev_src.get('recorded_at_ms')
                or (frozen or {}).get('entry_at_ms')
                or 0
            )
            t0_pt_ro = optional(hand_dir / 'tracking' / 't0' / 'point.json') if hand_dir is not None else None
            sx_snapshot = build_shadow_exit_snapshot(
                frozen or {'contract': c},
                link_rec_ro or {},
                dec_fb,
                revoke_at_ms=revoke_at_fb,
                quote_pt=None,
                t0_point=t0_pt_ro,
                series_rows=None,
                saved_revoke_quote=saved_rq,
                review_snapshot=rev_snap,
                historical_compat=True,
            )

    valuation_tier = sx_snapshot.get('valuation_tier') if isinstance(sx_snapshot, dict) else None

    if buybacks:
        fill = buybacks[-1].get('body') or {}
        exit_status = 'SIMULATED_BUY_BACK_SHORT'
        shadow_mgmt = dict(
            mechanical_condition_state=mech_state,
            ai_management_verdict=latest_rev.get('verdict'),
            protocol_status=protocol_status,
            shadow_action=shadow_action,
            condition_triggered_at_ms=(trig_events[0].get('observed_at_ms') or trig_events[0].get('recorded_at_ms')) if trig_events else None,
            ai_revoked_at_ms=(verified_rev_events[-1].get('observed_at_ms') or verified_rev_events[-1].get('recorded_at_ms')) if verified_rev_events else None,
            exit_status=exit_status,
            buyback_cost_btc=fill.get('cost_btc'),
            buyback_fee_btc=fill.get('fee_btc'),
            buyback_quote_at_ms=fill.get('quoted_at_ms'),
            retained_long_instrument=fill.get('long_instrument') or c.get('long_instrument'),
            long_retained=True,
        )
    elif no_quotes or verified_rev_events:
        nq = (no_quotes[-1].get('body') or {}) if no_quotes else {}
        shadow_mgmt = dict(
            mechanical_condition_state=mech_state,
            ai_management_verdict=latest_rev.get('verdict'),
            protocol_status=protocol_status,
            shadow_action=shadow_action,
            condition_triggered_at_ms=(trig_events[0].get('observed_at_ms') or trig_events[0].get('recorded_at_ms')) if trig_events else None,
            ai_revoked_at_ms=(verified_rev_events[-1].get('observed_at_ms') or verified_rev_events[-1].get('recorded_at_ms')) if verified_rev_events else None,
            exit_status='REVOKE_NO_QUOTE',
            quote_gap_reasons=nq.get('quote_gap_reasons') or ['short_buyback_quote_unavailable'],
            retained_long_instrument=nq.get('long_instrument') or c.get('long_instrument'),
            long_retained=True,
        )
    elif sx_events:
        shadow_mgmt = dict(
            mechanical_condition_state=mech_state,
            ai_management_verdict=latest_rev.get('verdict') or 'REVOKE',
            protocol_status=protocol_status,
            shadow_action=shadow_action,
            condition_triggered_at_ms=(trig_events[0].get('observed_at_ms') or trig_events[0].get('recorded_at_ms')) if trig_events else None,
            ai_revoked_at_ms=(sx_snapshot or {}).get('shadow_exit_at_ms'),
            exit_status='SHADOW_EXITED',
            quote_gap_reasons=(sx_snapshot or {}).get('quote_gap_reasons'),
            retained_long_instrument=c.get('long_instrument'),
            long_retained=True,
        )
    else:
        shadow_mgmt = dict(
            mechanical_condition_state=mech_state,
            ai_management_verdict=latest_rev.get('verdict'),
            protocol_status=protocol_status,
            shadow_action=shadow_action,
            condition_triggered_at_ms=(trig_events[0].get('observed_at_ms') or trig_events[0].get('recorded_at_ms')) if trig_events else None,
            ai_revoked_at_ms=None,
            exit_status='NONE',
            retained_long_instrument=c.get('long_instrument'),
            long_retained=True,
        )
    shadow_mgmt.update(
        exit_terminal=exit_terminal,
        exit_state=exit_state,
        active_monitoring_stopped=active_monitoring_stopped,
        valuation_tier=valuation_tier,
        shadow_exit=sx_snapshot,
    )
    return dict(
        hold_reviews=reviews,
        shadow_management=shadow_mgmt,
        check_count=cond_summary['total'],
        grid_check_summary=cond_summary,
        hold_skip_summary=hold_skip_summary,
        management_telemetry=management_telemetry,
    )


def episode_management_summary(root, dossier_id, hand_id, dossier_episode_id=None, *, include_reply=False):
    """Lightweight read-only projection of dossier condition checks, AI hold reviews & shadow exit for locks view."""
    if not dossier_id or not hand_id:
        return None
    hand = hand_path(root, dossier_id, hand_id)
    link_rec = optional(hand / 'tracking' / 'link.json')
    ep_id = dossier_episode_id or ((link_rec or {}).get('origin') or {}).get('dossier_episode_id')
    if not ep_id:
        return None
    ep = hand.parent.parent / 'episodes' / dossier.key(ep_id)
    if not ep.is_dir():
        return None
    frozen = optional(ep / 'condition.json')
    sorted_events = sorted((load(p) for p in (ep / 'events').glob('*.json')),
                           key=lambda e: (e['recorded_at_ms'], e['event_id']))
    mgmt = _episode_management_data(ep, frozen, sorted_events, include_reply=include_reply)
    latest = mgmt['hold_reviews'][0] if mgmt['hold_reviews'] else None
    sm = mgmt['shadow_management']
    sx_summary = sm.get('shadow_exit')
    if isinstance(sx_summary, dict) and not include_reply:
        sx_summary = {
            k: v for k, v in sx_summary.items()
            if k not in {'source_decision_raw_sha256', 'source_input_sha256'}
        }
        sm = {**sm, 'shadow_exit': sx_summary}
    out = dict(
        frozen_check_count=mgmt['check_count'],
        mechanical_condition_state=sm['mechanical_condition_state'],
        protocol_status=sm['protocol_status'],
        shadow_action=sm['shadow_action'],
        condition_triggered=sm['condition_triggered_at_ms'] is not None,
        condition_triggered_at_ms=sm['condition_triggered_at_ms'],
        ai_revoked_at_ms=sm['ai_revoked_at_ms'],
        exit_status=sm['exit_status'],
        exit_terminal=sm.get('exit_terminal', False),
        exit_state=sm.get('exit_state', 'ACTIVE'),
        active_monitoring_stopped=sm.get('active_monitoring_stopped', False),
        valuation_tier=sm.get('valuation_tier'),
        shadow_exit=sx_summary,
        shadow_management=sm,
        review_count=len(mgmt['hold_reviews']),
        hold_skip_summary=mgmt.get('hold_skip_summary'),
        management_telemetry=mgmt.get('management_telemetry'),
    )
    if latest:
        out['latest_verdict'] = latest.get('verdict') or latest.get('status')
        out['latest_trigger_categories'] = latest.get('trigger_categories') or []
        out['latest_reviewed_at_ms'] = latest.get('decided_at_ms') or latest.get('requested_at_ms')
        if include_reply:
            latest_view = {k: latest.get(k) for k in (
                'review_id', 'verdict', 'ai_management_verdict', 'mechanical_condition_state',
                'protocol_status', 'shadow_action', 'status', 'trigger_categories', 'triggers',
                'model', 'usage', 'requested_at_ms', 'decided_at_ms', 'public_reply', 'affected_conditions',
                'unmapped_condition_ids', 'condition_id_mapping_status', 'error')}
            if latest.get('reasoning_effort') is not None:
                latest_view['reasoning_effort'] = latest.get('reasoning_effort')
            out['latest_review'] = latest_view
    live_arch = _effective_live_settlement(hand)
    out['live_execution_archive'] = live_arch if isinstance(live_arch, dict) else None
    return out


def _attempt_projection(attempt_rec):
    cfg = attempt_rec.get('configuration') if isinstance(attempt_rec.get('configuration'), dict) else {}
    err = attempt_rec.get('error')
    if not err and cfg.get('error'):
        err = f"{cfg['error']}: {cfg['detail']}" if cfg.get('detail') else cfg['error']
    proj = {
        'status': attempt_rec.get('status'),
        'model': attempt_rec.get('model'),
        'reasoning_effort': cfg.get('reasoning_effort') or attempt_rec.get('reasoning_effort'),
        'usage': _normalize_usage(cfg.get('usage')),
        'requested_at_ms': attempt_rec.get('requested_at_ms'),
        'decided_at_ms': attempt_rec.get('decided_at_ms'),
        'recorded_at_ms': attempt_rec.get('recorded_at_ms'),
        'error': err,
    }
    for pkey in (
        'partial_bytes', 'partial_chunks', 'partial_usage',
        'http_status', 'delivery_state', 'retry_after_s',
        'is_fallback', 'fallback_from_model', 'fallback_from_attempt_id', 'fallback_reason',
    ):
        if pkey in cfg and cfg[pkey] is not None:
            proj[pkey] = cfg[pkey]
    return proj


def _optional_tolerant(path):
    try:
        return optional(path), None
    except (OSError, ValueError, KeyError, TypeError, Blocked) as exc:
        return None, exc


def audit_record(hand, now, tracker_status, *, detail=False, exec_status_path=None,
                 admission_rejects_map=None, live_hand_keys=None):
    exp = load(hand / 'expected.json')
    if exp['hand_id'] != hand.name or exp['dossier_id'] != hand.parent.parent.name:
        raise Blocked('invalid_hand_identity')
    root = hand / 'tracking'
    decision, attempt, _ = selected(hand) if detail else (optional(hand / 'decision.json'), None, None)
    if not detail and decision and decision.get('attempt_id'):
        attempt = optional(hand / 'responses' / dossier.key(decision['attempt_id']) / 'attempt.json')
    frozen = optional(hand / 'evidence' / 'identity.json')
    req, req_err = _optional_tolerant(root / 'request.json')
    receipt, rec_err = _optional_tolerant(root / 'link.json')
    pending_lock, pend_err = _optional_tolerant(root / 'pending_lock.json')
    try:
        blocked = _link_blocked(root)
        blk_err = None
    except (OSError, ValueError, KeyError, TypeError, Blocked) as exc:
        blocked = None
        blk_err = exc
    notes = []
    note_err = None
    for p in (hand / 'issuance').glob('*.json'):
        try:
            row = load(p)
            if isinstance(row, dict) and isinstance(row.get('recorded_at_ms'), int):
                notes.append(row)
        except (OSError, ValueError, KeyError, TypeError, Blocked) as exc:
            if note_err is None:
                note_err = exc
    notes.sort(key=lambda p: p['recorded_at_ms'])
    tracking_read_error = rec_err or pend_err or req_err or blk_err or note_err
    deadline = dossier.Dossiers.reply_deadline(exp, frozen) if frozen else None
    attempts = sorted(
        (load(p) for p in (hand / 'responses').glob('*/attempt.json') if not p.parent.name.startswith('.')),
        key=lambda p: (p.get('ordinal') if isinstance(p.get('ordinal'), int) else 0, p.get('recorded_at_ms') or 0),
    )
    last_note_state = notes[-1].get('state') if notes else None
    pre_deadline_window = (deadline is None or now < deadline)
    state = (
        decision['judgment']['action']
        if decision
        else attempts[-1]['status']
        if attempts
        else last_note_state
        if last_note_state in {'DEAL_BLOCKED', 'LLM_NOT_CONFIGURED', 'DAILY_BUDGET_EXHAUSTED', 'POLICY_BLOCKED'}
        or (last_note_state == 'SERVICE_BUDGET_DEFERRED' and pre_deadline_window)
        else 'AWAITING_RESPONSE'
        if frozen and deadline is not None and now < deadline
        else 'NO_RESPONSE'
        if frozen
        else last_note_state
        if last_note_state
        else 'EXPECTED'
    )
    tracker = receipt['t0']['tracker_episode_id'] if isinstance(receipt, dict) and isinstance(receipt.get('t0'), dict) else None
    terminal, _ = _optional_tolerant(root / 'terminal.json') if receipt else (None, None)
    traj_arch, _ = _optional_tolerant(root / 'trajectory_archive.json') if receipt else (None, None)
    live_arch = _effective_live_settlement(hand)
    terminal_meta = None
    if isinstance(terminal, dict) and terminal.get('export_id'):
        terminal_meta, _ = _optional_tolerant(root / 'exports' / dossier.key(terminal['export_id']) / 'manifest.json')
    elif isinstance(traj_arch, dict) and traj_arch.get('export_id'):
        terminal_meta, _ = _optional_tolerant(root / 'exports' / dossier.key(traj_arch['export_id']) / 'manifest.json')
    if terminal_meta and detail:
        try:
            terminal_meta, _ = terminal_trajectory(hand)
        except (OSError, ValueError, KeyError, TypeError, Blocked):
            terminal_meta = None
    archived_live_or_traj = bool(terminal_meta) or (live_arch is not None)
    lock_deadline_ms = (
        (pending_lock or {}).get('deadline_ms')
        or (req or {}).get('deadline_ms')
        or (_lock_deadline_ms(exp, decision, decision['decided_at_ms'], exp['expiry_ms']) if decision and isinstance(decision.get('decided_at_ms'), int) else None)
    )
    is_pending_active = bool(
        not receipt and not blocked
        and isinstance(pending_lock, dict) and pending_lock.get('state') == 'PENDING_LOCK'
        and isinstance(lock_deadline_ms, int) and now < lock_deadline_ms
    )
    lkeys = live_hand_keys if live_hand_keys is not None else _active_or_filled_live_hand_keys(exec_status_path=exec_status_path)
    in_live_exec = hand.name in lkeys or (hand.parent.parent.name, hand.name) in lkeys
    plan_obj = exp.get('plan') if isinstance(exp.get('plan'), dict) else {}
    is_direct_sealed = bool(
        decision
        and not receipt
        and (exp.get('verdict_seal') == seal.VERDICT_SEAL or plan_obj.get('verdict_interface') == 'financial-instruction@2')
    )
    lock_state = ('TRACKING' if tracker in (tracker_status or {}) else 'ARCHIVED' if archived_live_or_traj else 'TRACKER_UNAVAILABLE'
                  if tracker else 'LOCK_BLOCKED' if blocked
                  else 'PENDING_LOCK' if is_pending_active
                  else 'LOCK_BLOCKED' if any(n['state'] == 'LOCK_BLOCKED' for n in notes)
                  else 'LINK_UNVERIFIED' if any(n['state'] == 'LINK_UNVERIFIED' for n in notes)
                  else req['state'] if isinstance(req, dict) and req.get('state')
                  else 'LINK_UNVERIFIED' if tracking_read_error is not None
                  else ('TRACKING' if in_live_exec else 'DIRECT_SEALED') if is_direct_sealed
                  else None)
    plan_id = plan_obj.get('plan_id') if isinstance(plan_obj.get('plan_id'), str) and plan_obj.get('plan_id').strip() else None
    sched_ms = exp.get('scheduled_at_ms') if type(exp.get('scheduled_at_ms')) is int else None
    era = (
        'v2'
        if (plan_id == 'daily_r16@5' or (sched_ms is not None and sched_ms >= 1796227200000))
        else 'v1'
    )
    initial_usage = _normalize_usage(((attempt or {}).get('configuration') or {}).get('usage'))
    result = dict(dossier_id=exp['dossier_id'], hand_id=hand.name, sample=exp.get('sample') or 'AD_HOC', state=state,
                  expiry_ms=exp['expiry_ms'], frozen_at_ms=(frozen or {}).get('hand_frozen_at_ms'),
                  scheduled_at_ms=exp.get('scheduled_at_ms'), plan_id=plan_id, era=era,
                  direct_sealed=is_direct_sealed,
                  side=(decision or {}).get('judgment', {}).get('side'),
                  model=(decision or {}).get('model') or (attempts[-1].get('model') if attempts else None),
                  usage=initial_usage,
                  tracker_episode_id=tracker if tracker in (tracker_status or {}) else None,
                  tracker_status=(tracker_status or {}).get(tracker),
                  tracking_state=lock_state)
    if receipt:
        result['lock_mode'] = receipt.get('lock_mode') or ('DELAYED_LOCK' if receipt.get('delayed_lock') else 'IMMEDIATE_LOCK')
        result['delayed_lock'] = bool(receipt.get('delayed_lock'))
    elif isinstance(pending_lock, dict):
        result['pending_lock'] = dict(
            state=pending_lock.get('state'),
            deadline_ms=pending_lock.get('deadline_ms'),
            attempts_count=len(pending_lock.get('attempts') or []),
            last_failure_reason=pending_lock.get('last_failure_reason'),
        )
    # The request is published before HTTP. Its existence alone cannot prove delivery.
    calls = [] if decision or attempts else _sent_api_calls(hand)

    def _call_sort_ts(c_dir):
        r_doc = optional(c_dir / 'request.json') or {}
        d_doc = optional(c_dir / 'dispatch.json') or {}
        return int(r_doc.get('requested_at_ms') or d_doc.get('requested_at_ms') or d_doc.get('started_at_ms') or d_doc.get('dispatched_at_ms') or 0)

    call = max(calls, key=_call_sort_ts, default=None)
    dispatch = optional(call / 'dispatch.json') if call else None
    sent = (optional(call / 'request.json') or (
        dict(
            requested_at_ms=dispatch.get('requested_at_ms') or dispatch.get('started_at_ms') or dispatch.get('dispatched_at_ms'),
            model=dispatch.get('model'),
        )
        if isinstance(dispatch, dict)
        else None
    )) if call else None
    reply = optional(call / 'reply.json') if call and not attempts else None
    last = attempts[-1] if attempts else {}
    note = notes[-1] if notes else {}
    updated = max((t for t in (exp.get('recorded_at_ms'), result['frozen_at_ms'],
                    (sent or {}).get('requested_at_ms'), (reply or {}).get('decided_at_ms'),
                    last.get('recorded_at_ms'), (decision or {}).get('recorded_at_ms'),
                    (req or {}).get('requested_at_ms'), (pending_lock or {}).get('updated_at_ms'),
                    (receipt or {}).get('recorded_at_ms'), note.get('recorded_at_ms'))
                   if isinstance(t, int)), default=None)
    stage = lock_state or state
    if receipt and tracker_status is None:
        stage = 'ARCHIVED' if archived_live_or_traj else 'LINK_CONFIRMED'
    tracking_err_reason = (
        (getattr(tracking_read_error, 'code', None) or type(tracking_read_error).__name__)
        if tracking_read_error is not None else None
    )
    reason = (
        (blocked or {}).get('reason')
        or last.get('error')
        or note.get('reason')
        or (pending_lock or {}).get('last_failure_reason')
        or tracking_err_reason
    )
    disp_start = (
        dispatch.get('started_at_ms') or dispatch.get('dispatched_at_ms') or dispatch.get('recorded_at_ms')
        if isinstance(dispatch, dict) else None
    )
    disp_timeout = (
        dispatch.get('timeout_s')
        if isinstance(dispatch, dict) and isinstance(dispatch.get('timeout_s'), (int, float))
        else 360.0
    )
    if not receipt and note.get('state') == 'DEAL_BLOCKED' and note.get('recorded_at_ms') == updated:
        stage = 'DEAL_BLOCKED'
    elif not decision and frozen and not attempts and (
        state in {'AWAITING_RESPONSE', 'NO_RESPONSE'}
        or (state in {'DAILY_BUDGET_EXHAUSTED', 'LLM_NOT_CONFIGURED'} and deadline and now >= deadline)
    ):
        if reply:
            stage = 'REPLY_SAVED'
        elif not sent:
            stage = 'DISPATCH_EXPIRED' if deadline and now >= deadline else 'AWAITING_DISPATCH'
        elif (deadline and now >= deadline) or (isinstance(disp_start, int) and now >= disp_start + disp_timeout * 1000):
            stage = 'DELIVERY_UNKNOWN'
        else:
            stage = 'REQUEST_IN_PROGRESS' if dispatch else 'DELIVERY_UNKNOWN'
    elif not decision and last.get('status') in {'TIMEOUT', 'REQUEST_FAILED'} and last.get('channel') == 'API_AUTO':
        stage = (last.get('configuration') or {}).get('delivery_state') or 'DELIVERY_UNKNOWN'
    elif not decision and last.get('status') == 'VALID':
        stage = 'DECISION_PENDING'
    elif decision and stage == 'Accept':
        if is_direct_sealed:
            stage = 'DIRECT_SEALED'
        else:
            handoff_cap = lock_deadline_ms if isinstance(lock_deadline_ms, int) else min(exp['expiry_ms'], decision['decided_at_ms'] + HANDOFF_MS)
            stage = 'HANDOFF_EXPIRED' if now >= handoff_cap else 'HANDOFF_PENDING'
    result.update(stage=stage, last_update_ms=updated, reply_deadline_ms=deadline, stage_reason=reason)
    if sent and not result['model']:
        result['model'] = sent.get('model')
    fb_src_cfg = ((attempt or (attempts[-1] if attempts else None) or {}).get('configuration') or {})
    if fb_src_cfg.get('is_fallback') is True:
        result['is_fallback'] = True
        for fb_k in ('fallback_from_model', 'fallback_from_attempt_id', 'fallback_reason'):
            if fb_src_cfg.get(fb_k) is not None:
                result[fb_k] = fb_src_cfg[fb_k]
    if live_arch is not None:
        live_archive_out = {
            k: live_arch.get(k)
            for k in (
                'schema', 'exec_episode_id', 'dossier_id', 'hand_id', 'p5_episode_id',
                'mode', 'actual_exit_reason', 'terminal_outcome', 'final_phase',
                'realized_pnl_btc', 'actual_fees_btc', 'settlement_pnl_btc', 'cashflow_btc',
                'ep_filled_btc', 'es_filled_btc', 'matched_qty_btc', 'matched_net_credit_btc',
                'settled_at_ms', 'archived_at_ms',
            )
        }
        if int(live_arch.get('revision_count') or 0) > 0:
            for rk in ('revision_count', 'revision_id', 'revision_seq', 'revised_at_ms',
                       'original_live_settlement_sha256', 'latest_revision_path'):
                if live_arch.get(rk) is not None:
                    live_archive_out[rk] = live_arch.get(rk)
        if detail:
            live_archive_out['trades'] = live_arch.get('trades') if isinstance(live_arch.get('trades'), list) else []
            live_archive_out['two_stage_settlement'] = live_arch.get('two_stage_settlement')
        result['live_execution_archive'] = live_archive_out
    else:
        if in_live_exec:
            pass
        else:
            arch_rej = _valid_admission_reject_archive(hand)
            if arch_rej is not None:
                result['admission_reject'] = {
                    **{
                        k: arch_rej.get(k)
                        for k in (
                            'schema', 'kind', 'reason', 'last_transient_reason',
                            'final_unentered', 'archived_basis', 'decided_at_ms',
                            'first_rejected_at_ms', 'updated_at_ms', 'archived_at_ms',
                        )
                        if arch_rej.get(k) is not None or k in {'last_transient_reason', 'final_unentered'}
                    },
                    'source': 'dossier_archive',
                }
            else:
                proj_rej_map = (
                    admission_rejects_map
                    if admission_rejects_map is not None
                    else _read_hand_admission_rejects_projection(exec_status_path=exec_status_path)
                )
                proj_rej = proj_rej_map.get(hand.name)
                if isinstance(proj_rej, dict) and proj_rej.get('dossier_id') in (None, hand.parent.parent.name):
                    rej_kind = str(proj_rej.get('kind') or '').strip().upper()
                    result['admission_reject'] = {
                        'kind': proj_rej.get('kind'),
                        'reason': proj_rej.get('reason'),
                        'last_transient_reason': proj_rej.get('last_transient_reason'),
                        'final_unentered': bool(rej_kind == 'TERMINAL'),
                        'decided_at_ms': proj_rej.get('decided_at_ms'),
                        'first_rejected_at_ms': proj_rej.get('first_rejected_at_ms'),
                        'updated_at_ms': proj_rej.get('updated_at_ms'),
                        'source': 'exec_projection',
                    }
    if not detail:
        return result
    if frozen:
        meta, raw, source = evidence(hand)
        raw_text = raw.decode('utf-8')
        if '## 本局牌面' in raw_text:
            board = raw_text.split('## 本局牌面', 1)[1].split('## 读完后另写', 1)[0].strip()
        else:
            board = raw_text.strip()
        proof = []
        for case, card in zip(source.get('cases') or (), source.get('cards') or ()):
            side = (card or {}).get('side')
            if side not in {'put', 'call'}:
                continue
            try:
                bound_c = contract_fields(dossier.player.bind(case, card, side))
            except Exception:
                c_dict, _ = seal.extract_source_contract({'cases': [case], 'cards': [card]}, side)
                bound_c = contract_fields(c_dict)
            q_vals = dossier.player.values(case, 'L2.quote')
            proof.append(dict(side=side, contract=bound_c,
                              case_id=case.get('case_id'), read_at_ms=card.get('read_at_ms'), index_usd=card.get('index_usd'),
                              quote=quote_reference(q_vals) if q_vals else None))
        path = source.get('index_path') if isinstance(source.get('index_path'), dict) else {}
        hist = source.get('history') if isinstance(source.get('history'), list) else []
        result.update(identity=meta, board=board, contracts=proof,
                      ard_line=next((line for line in board.splitlines() if line.startswith('**锚相对动态ARD')), None),
                      source=dict(name=source.get('source'), index_name=path.get('index_name'),
                                  fetched_at_ms=path.get('fetched_at_ms'), points=len(path.get('points') or []),
                                  pin_records=len(hist)))
    ep = hand.parent.parent / 'episodes' / receipt['origin']['dossier_episode_id'] if receipt else None
    if ep is None and decision and frozen:
        for ep_meta_p in (hand.parent.parent / 'episodes').glob('episode_*/episode.json'):
            ep_doc, ep_err = _optional_tolerant(ep_meta_p)
            if ep_err is None and isinstance(ep_doc, dict) and ep_doc.get('hand_id') == hand.name:
                ep = ep_meta_p.parent
                break
    sorted_events = []
    seen_ev_ids = set()
    event_dirs = []
    if ep is not None and (ep / 'events').is_dir():
        event_dirs.append(ep / 'events')
    if (hand / 'events').is_dir():
        event_dirs.append(hand / 'events')
    for ev_dir in event_dirs:
        for ev_p in ev_dir.glob('*.json'):
            ev_doc, ev_err = _optional_tolerant(ev_p)
            if (ev_err is None and isinstance(ev_doc, dict)
                    and isinstance(ev_doc.get('recorded_at_ms'), int) and ev_doc.get('event_id')
                    and ev_doc['event_id'] not in seen_ev_ids):
                seen_ev_ids.add(ev_doc['event_id'])
                sorted_events.append(ev_doc)
    sorted_events.sort(key=lambda e: (e['recorded_at_ms'], e['event_id']))
    _grid_obs_kinds = {'CONDITION_TRIGGERED', 'CONDITION_NOT_TRIGGERED', 'CONDITION_UNKNOWN', 'OBSERVATION'}
    lifecycle_events = [e for e in sorted_events if e.get('kind') not in _grid_obs_kinds]
    trig_evs = [e for e in sorted_events if e.get('kind') == 'CONDITION_TRIGGERED']
    not_trig_evs = [e for e in sorted_events if e.get('kind') == 'CONDITION_NOT_TRIGGERED']
    unk_evs = [e for e in sorted_events if e.get('kind') == 'CONDITION_UNKNOWN']
    obs_evs = [e for e in sorted_events if e.get('kind') == 'OBSERVATION']
    recent_map = {}
    for ev_item in [
        *lifecycle_events,
        *(trig_evs[:1] + trig_evs[-1:] if trig_evs else []),
        *(not_trig_evs[-1:] if not_trig_evs else []),
        *(unk_evs[-1:] if unk_evs else []),
        *(obs_evs[-1:] if obs_evs else []),
    ]:
        recent_map[ev_item['event_id']] = ev_item
    recent = sorted(recent_map.values(), key=lambda e: (e['recorded_at_ms'], e['event_id']))
    frozen_cond = optional(ep / 'condition.json') if ep else None
    mgmt = _episode_management_data(ep, frozen_cond, sorted_events, include_reply=True) if (ep or sorted_events) else None
    revoke_cutoff_ms = None
    if mgmt is not None:
        sm_info = mgmt.get('shadow_management') or {}
        sx_info = sm_info.get('shadow_exit') if isinstance(sm_info.get('shadow_exit'), dict) else {}
        revoke_cutoff_ms = sx_info.get('shadow_exit_at_ms')
        if revoke_cutoff_ms is None:
            revoke_cutoff_ms = sm_info.get('ai_revoked_at_ms')
        if revoke_cutoff_ms is None:
            for r in mgmt.get('hold_reviews') or ():
                if _is_verified_revoke(r) and r.get('status') in (None, 'VALID'):
                    revoke_cutoff_ms = r.get('decided_at_ms') or r.get('requested_at_ms')
                    break
    ticks_by_ms = {}
    for ev in sorted_events:
        if ev.get('kind') not in {'CONDITION_TRIGGERED', 'CONDITION_NOT_TRIGGERED', 'CONDITION_UNKNOWN'}:
            continue
        tick_ms = ev.get('observed_at_ms') if isinstance(ev.get('observed_at_ms'), int) else ev.get('recorded_at_ms')
        if not isinstance(tick_ms, int):
            continue
        res = (ev.get('body') or {}).get('result') if isinstance(ev.get('body'), dict) else {}
        ticks_by_ms[tick_ms] = dict(
            tick_ms=tick_ms,
            event_id=ev.get('event_id'),
            kind=ev.get('kind'),
            status=(res or {}).get('status'),
            rule=(res or {}).get('rule'),
            post_revoke=bool(isinstance(revoke_cutoff_ms, int) and tick_ms > revoke_cutoff_ms),
        )
    grid_check_history = [ticks_by_ms[t] for t in sorted(ticks_by_ms)]
    post_revoke_grid_check_count = sum(1 for row in grid_check_history if row['post_revoke'])
    entry_basis = optional(ep / 'entry_basis.json') if ep else None
    if entry_basis is None and decision and frozen_cond:
        entry_basis = review.build_entry_decision_basis(
            hand_id=hand.name,
            episode_id=ep.name if ep else None,
            initial_decision=decision,
            frozen_condition=frozen_cond,
            raw_sha256=decision.get('raw_sha256'),
        )
    top_cfg = ((attempt or (attempts[-1] if attempts else None) or {}).get('configuration') or {})
    note_lock_reason = next(
        (n.get('reason') for n in reversed(notes)
         if n.get('state') in {'LOCK_BLOCKED', 'LINK_UNVERIFIED'} and n.get('reason')),
        None,
    )
    result.update(decision=decision,
                  requested_at_ms=(attempt or {}).get('requested_at_ms') or (sent or {}).get('requested_at_ms'),
                  reasoning_effort=top_cfg.get('reasoning_effort'),
                  usage=initial_usage or _normalize_usage(top_cfg.get('usage')),
                  lock_requested_at_ms=(req or {}).get('requested_at_ms'), receipt=receipt and receipt['t0'],
                  condition=frozen_cond, entry_basis=entry_basis,
                  events=[_event_projection(e) for e in recent], archive=terminal_meta,
                  attempts=[_attempt_projection(a) for a in attempts[-8:]],
                  notes=notes[-8:],
                  lock_reason=(blocked or {}).get('reason') or note_lock_reason or (pending_lock or {}).get('last_failure_reason') or tracking_err_reason,
                  grid_check_history=grid_check_history,
                  post_revoke_grid_check_count=post_revoke_grid_check_count)
    if mgmt is not None:
        result['hold_reviews'] = mgmt['hold_reviews']
        result['shadow_management'] = mgmt['shadow_management']
        result['shadow_exit'] = (mgmt['shadow_management'] or {}).get('shadow_exit')
        result['grid_check_summary'] = mgmt.get('grid_check_summary')
        result['hold_skip_summary'] = mgmt.get('hold_skip_summary')
        result['management_telemetry'] = mgmt.get('management_telemetry')
    outcomes = []
    for path in (hand.parent.parent / 'outcomes').glob('outcome_*/outcome.json'):
        doc, _ = _optional_tolerant(path)
        if isinstance(doc, dict) and isinstance(doc.get('recorded_at_ms'), int):
            outcomes.append((path, doc))
    if outcomes:
        out = max(outcomes, key=lambda pair: pair[1]['recorded_at_ms'])[1]
        result['outcome'] = {k: out.get(k) for k in ('classification', 'delivery', 'verification_gap', 'recorded_at_ms')}
        grade = next((h for h in out['hands'] if h['hand_id'] == hand.name), None)
        if grade:
            result['outcome']['liability_btc'] = {
                side: row['delivery_payout_btc'] for side, row in grade['sides'].items()}
            for extra in ('t0_net_credit_after_entry_fee_btc', 'hold_to_expiry_shadow_net_btc', 'managed_cashflow'):
                if extra in grade:
                    result['outcome'][extra] = grade[extra]
    return result


def _dossier_expiry_ms(dossier_id):
    match = re.fullmatch(r'Deribit_BTC_(\d{8})T(\d{6})Z', str(dossier_id or ''))
    if not match:
        return None
    dt = dossier.datetime.strptime(match.group(1) + match.group(2), '%Y%m%d%H%M%S').replace(
        tzinfo=dossier.timezone.utc
    )
    return int(dt.timestamp() * 1000)


def _unreadable_audit_card(folder, hand, exc):
    reason = getattr(exc, 'code', None) or type(exc).__name__
    exp = None
    try:
        cand_exp = load(hand / 'expected.json')
        if (isinstance(cand_exp, dict) and cand_exp.get('hand_id') == hand.name
                and cand_exp.get('dossier_id') == folder.name):
            exp = cand_exp
    except (OSError, ValueError, KeyError, TypeError, Blocked):
        exp = None
    expiry_ms = exp.get('expiry_ms') if isinstance(exp, dict) else _dossier_expiry_ms(folder.name)
    sched_ms = exp.get('scheduled_at_ms') if isinstance(exp, dict) else None
    if type(sched_ms) is not int and type(expiry_ms) is int:
        sched_ms = expiry_ms - 18 * 60 * dossier.MINUTE
    return dict(
        dossier_id=folder.name,
        hand_id=hand.name,
        sample=(exp.get('sample') if isinstance(exp, dict) and exp.get('sample') else 'SCHEDULED'),
        state='EVIDENCE_UNAVAILABLE',
        stage='EVIDENCE_UNAVAILABLE',
        stage_reason=reason,
        expiry_ms=expiry_ms,
        scheduled_at_ms=sched_ms,
        frozen_at_ms=None,
        last_update_ms=sched_ms,
    )


def _pick_current_scheduled(cards, now):
    """Return the active (unexpired) due SCHEDULED formal hand, or None once all hands have expired."""
    due = [
        c for c in (cards or ())
        if isinstance(c, dict)
        and c.get('sample') == 'SCHEDULED'
        and type(c.get('scheduled_at_ms')) is int
        and c['scheduled_at_ms'] <= now
        and type(c.get('expiry_ms')) is int
        and now < c['expiry_ms']
    ]
    return max(due, key=lambda c: (c['scheduled_at_ms'], str(c.get('hand_id') or '')), default=None)


def current_scheduled(root, now, active_ids=None, *, exec_status_path=None):
    """Read the latest active (unexpired) due formal hand using the exact same round selection as audit_index."""
    folders = sorted((Path(root) / 'dossiers').glob('Deribit_BTC_*'), reverse=True)
    for folder in folders:
        candidates = []
        exp_ms = _dossier_expiry_ms(folder.name)
        if type(exp_ms) is int and now >= exp_ms:
            continue
        nominal_slot = (exp_ms - 18 * 60 * dossier.MINUTE) if type(exp_ms) is int else None
        for path in (folder / 'hands').glob('hand_*/expected.json'):
            hand = path.parent
            try:
                exp = load(path)
                hand_exp = exp.get('expiry_ms') if isinstance(exp, dict) else None
                if (isinstance(exp, dict) and exp.get('sample') == 'SCHEDULED'
                        and exp.get('hand_id') == hand.name and exp.get('dossier_id') == folder.name
                        and type(exp.get('scheduled_at_ms')) is int and exp['scheduled_at_ms'] <= now
                        and type(hand_exp) is int and now < hand_exp):
                    candidates.append((exp['scheduled_at_ms'], hand.name, hand, None))
            except PermissionError as exc:
                if type(nominal_slot) is int and nominal_slot <= now and (type(exp_ms) is not int or now < exp_ms):
                    candidates.append((nominal_slot, hand.name, hand, exc))
            except (OSError, ValueError, KeyError, TypeError, Blocked):
                continue
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        if candidates:
            _, _, hand, read_exc = candidates[0]
            if read_exc is not None:
                return _unreadable_audit_card(folder, hand, read_exc)
            try:
                return audit_record(hand, now, active_ids, exec_status_path=exec_status_path)
            except (OSError, ValueError, KeyError, TypeError, Blocked) as exc:
                return _unreadable_audit_card(folder, hand, exc)
    return None


def audit_index(root, now, active_ids, *, limit=200, exec_status_path=None):
    cap = max(1, int(limit))
    folders = sorted((Path(root) / 'dossiers').glob('Deribit_BTC_*'), reverse=True)[:cap]
    proj_rej_map = _read_hand_admission_rejects_projection(exec_status_path=exec_status_path)
    live_keys = _active_or_filled_live_hand_keys(exec_status_path=exec_status_path)
    cards = []
    for folder in folders:
        hands = sorted((folder / 'hands').glob('hand_*'),
                       key=lambda path: (path / 'expected.json').stat().st_mtime if (path / 'expected.json').is_file() else 0,
                       reverse=True)
        for hand in hands[:cap - len(cards)]:
            try:
                cards.append(audit_record(
                    hand, now, active_ids,
                    exec_status_path=exec_status_path,
                    admission_rejects_map=proj_rej_map,
                    live_hand_keys=live_keys,
                ))
            except (ValueError, OSError, KeyError, TypeError, Blocked) as exc:
                cards.append(_unreadable_audit_card(folder, hand, exc))
        if len(cards) >= cap:
            break
    cards.sort(
        key=lambda c: (
            c.get('scheduled_at_ms') if type(c.get('scheduled_at_ms')) is int else (c.get('frozen_at_ms') or c.get('expiry_ms') or 0),
            c.get('frozen_at_ms') or 0,
            c['hand_id'],
        ),
        reverse=True,
    )
    trimmed = cards[:cap]
    cur = _pick_current_scheduled(trimmed, now)
    return {
        'hands': trimmed,
        'current_ref': f"{cur['dossier_id']}/{cur['hand_id']}" if cur else None,
        'v2_cutoff_ms': 1796227200000,
    }


def _sanitize_partial_response(partial):
    if not isinstance(partial, dict):
        return None
    content = partial.get('text')
    if content is None:
        content = partial.get('content')
    if content is None and isinstance(partial.get('choices'), list) and partial['choices']:
        ch0 = partial['choices'][0]
        if isinstance(ch0, dict):
            msg = ch0.get('message') or ch0.get('delta')
            if isinstance(msg, dict) and msg.get('content') is not None:
                content = msg.get('content')
    meta = _extract_partial_meta(partial)
    chunk_count = partial.get('chunk_count')
    if not isinstance(chunk_count, int) or isinstance(chunk_count, bool):
        chunk_count = meta.get('partial_chunks')
    bytes_received = partial.get('bytes_received')
    if not isinstance(bytes_received, int) or isinstance(bytes_received, bool):
        bytes_received = meta.get('partial_bytes')
    raw_http = partial.get('http_status') or partial.get('_http_status')
    http_st = raw_http if isinstance(raw_http, int) and not isinstance(raw_http, bool) else None
    return {
        'content': str(content) if content is not None else '',
        'chunk_count': chunk_count,
        'bytes_received': bytes_received,
        'usage': meta.get('partial_usage') or _normalize_usage(partial.get('usage')),
        'http_status': http_st,
        'model': str(partial['model']) if partial.get('model') else None,
    }


def audit_originals(hand):
    hand = Path(hand)
    exp = load(hand / 'expected.json')
    if exp['hand_id'] != hand.name or exp['dossier_id'] != hand.parent.parent.name:
        raise Blocked('invalid_hand_identity')
    if (hand / 'evidence' / 'identity.json').is_file():
        _, input_bytes, _ = evidence(hand)
        input_text = input_bytes.decode('utf-8')
        evidence_available = True
    else:
        input_text = None
        evidence_available = False
    decision, attempt, response = selected(hand)
    candidates = [load(p) for p in (hand / 'responses').glob('*/attempt.json') if not p.parent.name.startswith('.')]
    if attempt is None:
        attempt = max(
            (a for a in candidates if a.get('raw_sha256') or a.get('full_raw_sha256')),
            key=lambda a: (int(a.get('ordinal') or 0), int(a.get('recorded_at_ms') or 0)),
            default=None,
        )
        if attempt is not None:
            failed_raw = attempt.get('full_raw_sha256') is not None
            filename = 'response.full.raw' if failed_raw else 'response.raw'
            response = bounded(hand / 'responses' / dossier.key(attempt['attempt_id']) / filename)
            if dossier.sha(response) != attempt.get('full_raw_sha256' if failed_raw else 'raw_sha256'):
                raise Blocked('reply_identity_mismatch')
        elif candidates:
            attempt = max(
                candidates,
                key=lambda a: (int(a.get('ordinal') or 0), int(a.get('recorded_at_ms') or 0)),
                default=None,
            )
    sanitized_partial = None
    if response is None:
        raw_partial = None
        if isinstance(attempt, dict) and attempt.get('attempt_id'):
            raw_partial = optional(hand / 'api_calls' / dossier.key(attempt['attempt_id']) / 'partial_reply.json')
        if raw_partial is None:
            partial_files = [
                p for p in (hand / 'api_calls').glob('*/partial_reply.json')
                if not (p.parent / 'not_sent.json').is_file()
            ]
            if partial_files:
                latest_pf = max(
                    partial_files,
                    key=lambda p: (int((optional(p) or {}).get('updated_at_ms') or 0), p.parent.name),
                )
                raw_partial = optional(latest_pf)
        sanitized_partial = _sanitize_partial_response(raw_partial)
    out = dict(
        input=input_text,
        evidence_available=evidence_available,
        response=response.decode('utf-8') if response is not None else None,
        selected=decision is not None,
        response_status=(attempt or {}).get('status'),
    )
    if not evidence_available:
        notes = sorted(
            (load(p) for p in (hand / 'issuance').glob('*.json')),
            key=lambda n: (int(n.get('recorded_at_ms') or 0), str(n.get('state') or '')),
        )
        out['issuance_notes'] = [
            {
                'state': n.get('state'),
                'reason': n.get('reason'),
                'recorded_at_ms': n.get('recorded_at_ms'),
                **({'attempt_count': n['attempt_count']} if 'attempt_count' in n else {}),
                **({'window_closed_at_ms': n['window_closed_at_ms']} if 'window_closed_at_ms' in n else {}),
            }
            for n in notes[-8:]
        ]
    if sanitized_partial is not None:
        out['partial_response'] = sanitized_partial
    return out


def export_model_input(hand, *, review_id=None):
    """Strictly read-only, leakage-free export of exact or reconstructed model input."""
    hand = Path(hand)
    exp = load(hand / 'expected.json')
    if exp['hand_id'] != hand.name or exp['dossier_id'] != hand.parent.parent.name:
        raise Blocked('invalid_hand_identity')

    if review_id is None:
        if not (hand / 'evidence' / 'identity.json').is_file():
            raise Blocked('evidence_not_dealt')
        meta, input_bytes, source = evidence(hand)
        _, selected_attempt, _ = selected(hand)
        attempt = selected_attempt
        if attempt is None:
            candidates = [
                load(p) for p in (hand / 'responses').glob('*/attempt.json')
                if not p.parent.name.startswith('.')
            ]
            attempt = max(
                candidates,
                key=lambda a: (int(a.get('ordinal') or 0), int(a.get('recorded_at_ms') or 0)),
                default=None,
            )
        precall_attempt = {}
        if isinstance(attempt, dict):
            cfg = attempt.get('configuration') if isinstance(attempt.get('configuration'), dict) else {}
            precall_attempt = {
                'attempt_id': attempt.get('attempt_id'),
                'model': attempt.get('model'),
                'channel': attempt.get('channel'),
                'requested_at_ms': attempt.get('requested_at_ms'),
                'reasoning_effort': cfg.get('reasoning_effort'),
            }
        precall_meta = {
            'dossier_id': exp['dossier_id'],
            'hand_id': hand.name,
            'sample': exp.get('sample'),
            'expiry_ms': exp.get('expiry_ms'),
            'frozen_at_ms': meta.get('hand_frozen_at_ms'),
            'input_sha256': meta.get('input_sha256'),
            'rules_sha256': meta.get('rules_sha256'),
            'generator': meta.get('generator'),
            'attempt_id': precall_attempt.get('attempt_id'),
            'channel': precall_attempt.get('channel'),
        }
        attempt_id = precall_attempt.get('attempt_id')
        req_path = (hand / 'responses' / dossier.key(attempt_id) / 'request.json') if attempt_id else None
        if req_path is None:
            dispatched = [p for p in (hand / 'api_calls').glob('*/request.json')
                          if not p.parent.name.startswith('.') and (p.parent / 'dispatch.json').is_file()]
            req_path = max(dispatched, key=lambda p: (load(p).get('requested_at_ms') or 0, p.parent.name),
                           default=None)
        elif not req_path.is_file():
            req_path = hand / 'api_calls' / dossier.key(attempt_id) / 'request.json'
        if req_path is not None and req_path.is_file():
            req_bytes = bounded(req_path)
            if isinstance(attempt, dict) and attempt.get('request_sha256') and dossier.sha(req_bytes) != attempt['request_sha256']:
                raise Blocked('request_identity_mismatch')
            req_payload = json.loads(req_bytes)
            if not isinstance(req_payload, dict):
                raise Blocked('request_payload_invalid')
            req_payload['fidelity'] = 'EXACT'
            req_payload['fidelity_reason'] = None
        else:
            contracts_pair = [
                contract_fields(dossier.player.bind(case, card, card['side']))
                for case, card in zip(source['cases'], source['cards'])
            ]
            reason = (
                '历史手牌未落盘原生 request.json，按冻结证据 evidence/input.md、候选合约对与固定初始系统提示词重建'
                if attempt_id else
                '手牌尚未产生实发请求快照 request.json，按冻结证据 evidence/input.md、候选合约对与固定初始系统提示词重建'
            )
            reconstructed_pv = (
                (attempt.get('prompt_version') if isinstance(attempt, dict) else None)
                or ((exp.get('plan') or {}).get('prompt_version') if isinstance(exp.get('plan'), dict) else None)
                or review.INITIAL_SYSTEM_PROMPT_VERSION
            )
            verdict_interface = (exp.get('plan') or {}).get('verdict_interface')
            if verdict_interface is not None:
                reason += '（当前认知 Prompt 仅用于重建，实际发送内容以请求快照为准）'
                reconstructed_pv = None
            elif reconstructed_pv not in review.INITIAL_SYSTEM_PROMPTS:
                reconstructed_pv = review.INITIAL_SYSTEM_PROMPT_VERSION
            req_payload = review.build_initial_request_payload(
                input_bytes.decode('utf-8'),
                contract_pair=contracts_pair,
                model=precall_attempt.get('model'),
                prompt_version=reconstructed_pv,
                verdict_interface=verdict_interface,
                input_profile=meta.get('input_profile'),
                reasoning_effort=precall_attempt.get('reasoning_effort'),
                endpoint=None,
                packet_hash=meta.get('input_sha256'),
                requested_at_ms=precall_attempt.get('requested_at_ms'),
                fidelity='RECONSTRUCTED',
                fidelity_reason=reason,
                metadata=precall_meta,
            )
        md_context = {
            **precall_meta,
            **({'requested_at_ms': precall_attempt['requested_at_ms']}
               if precall_attempt.get('requested_at_ms') is not None else {}),
        }
        filename_md = f'{hand.name}-model-input.md'
        filename_json = f'{hand.name}-request.json'
    else:
        rev_id = str(review_id)
        if not re.fullmatch(REVIEW_ID, rev_id):
            raise ValueError('invalid review id')
        link_rec = optional(hand / 'tracking' / 'link.json')
        ep_id = (link_rec.get('origin') or {}).get('dossier_episode_id') if isinstance(link_rec, dict) else None
        episode = (hand.parent.parent / 'episodes' / dossier.key(ep_id)) if ep_id else None
        if episode is not None and not episode.is_dir():
            episode = None
        if episode is None:
            episode = next(
                (p.parent for p in sorted((hand.parent.parent / 'episodes').glob('episode_*/episode.json'))
                 if load(p).get('hand_id') == hand.name),
                None,
            )
        if episode is None:
            raise FileNotFoundError(rev_id)
        rev_dir = episode / 'reviews' / dossier.key(rev_id)
        if not rev_dir.is_dir():
            rev_dir = episode / 'review_calls' / dossier.key(rev_id)
        if not rev_dir.is_dir():
            raise FileNotFoundError(str(rev_dir))
        rev_attempt = optional(rev_dir / 'attempt.json')
        precall_rev = {}
        if isinstance(rev_attempt, dict):
            precall_rev = {
                'review_id': rev_attempt.get('review_id') or rev_id,
                'model': rev_attempt.get('model'),
                'reasoning_effort': rev_attempt.get('reasoning_effort'),
                'requested_at_ms': rev_attempt.get('requested_at_ms'),
            }
        rev_meta = {
            'dossier_id': exp['dossier_id'],
            'hand_id': hand.name,
            'review_id': precall_rev.get('review_id') or rev_id,
            'sample': exp.get('sample'),
            'expiry_ms': exp.get('expiry_ms'),
        }
        rev_req_path = rev_dir / 'request.json'
        if rev_req_path.is_file():
            req_payload = json.loads(bounded(rev_req_path))
            if not isinstance(req_payload, dict):
                raise Blocked('request_payload_invalid')
            req_payload['fidelity'] = 'EXACT'
            req_payload['fidelity_reason'] = None
        else:
            rev_bytes = bounded(rev_dir / 'input.md')
            req_payload = review.build_hold_review_request_payload(
                rev_bytes.decode('utf-8'),
                model=precall_rev.get('model'),
                reasoning_effort=precall_rev.get('reasoning_effort'),
                endpoint=None,
                packet_hash=dossier.sha(rev_bytes),
                requested_at_ms=precall_rev.get('requested_at_ms'),
                fidelity='RECONSTRUCTED',
                fidelity_reason='历史持仓复核未落盘原生 request.json，按冻结复核牌面 reviews/<review_id>/input.md 与固定复核系统提示词重建',
                metadata=rev_meta,
            )
        md_context = {
            **rev_meta,
            **({'requested_at_ms': precall_rev['requested_at_ms']}
               if precall_rev.get('requested_at_ms') is not None else {}),
        }
        filename_md = f'{hand.name}-{rev_id}-model-input.md'
        filename_json = f'{hand.name}-{rev_id}-request.json'

    clean_req = review.sanitize_model_request(req_payload)
    full_model_input_md = review.format_model_input_markdown(clean_req, context=md_context)
    single_box_text = review.format_single_box_input(clean_req)
    return {
        'request': clean_req,
        'full_model_input_md': full_model_input_md,
        'single_box_text': single_box_text,
        'fidelity': clean_req['fidelity'],
        'fidelity_reason': clean_req.get('fidelity_reason'),
        'stage': clean_req['stage'],
        'filename_md': filename_md,
        'filename_json': filename_json,
    }


def _check_workbench_view_readiness(
    workbench_view,
    reasons,
    checks,
    *,
    now_ms=None,
    max_view_age_ms=120_000,
    max_discovery_age_ms=300_000,
    target_expiry_ms=None,
    slot_ms=None,
    input_profile=None,
):
    del slot_ms
    checks['workbench_view_checked'] = True
    check_age = type(now_ms) is int and now_ms > 0 and type(max_view_age_ms) is int and max_view_age_ms > 0
    disc_cap_valid = type(max_discovery_age_ms) is int and 0 < max_discovery_age_ms <= 600_000
    check_disc_age = type(now_ms) is int and now_ms > 0 and disc_cap_valid
    effective_disc_max_age = max_discovery_age_ms if disc_cap_valid else None
    check_target_exp = type(target_expiry_ms) is int and target_expiry_ms > 0
    p0_profile = getattr(dossier.player, 'INPUT_PROFILE_P0_STRICT', 'p0_strict@1')

    updated_at_ms = workbench_view.get('updated_at_ms')
    checks['workbench_view_updated_at_ms'] = updated_at_ms
    if check_age:
        if type(updated_at_ms) is not int or updated_at_ms <= 0:
            reasons.append('workbench_view_updated_at_invalid')
        elif updated_at_ms > now_ms:
            reasons.append('workbench_view_in_future')
        elif now_ms - updated_at_ms > max_view_age_ms:
            reasons.append('workbench_view_stale')

    data_health = workbench_view.get('data_health')
    dh_reasons = []
    if not isinstance(data_health, dict):
        dh_reasons.append('data_health_missing')
        checks['data_health_discovery_capture_state'] = None
        checks['data_health_discovery_status'] = None
    else:
        products = data_health.get('products')
        disc_prod = products.get('deribit.btc.discovery.current.v1') if isinstance(products, dict) else None
        if not isinstance(products, dict) or 'deribit.btc.discovery.current.v1' not in products or disc_prod is None:
            dh_reasons.append('data_health_discovery_missing')
            checks['data_health_discovery_capture_state'] = None
            checks['data_health_discovery_status'] = None
        elif not isinstance(disc_prod, dict):
            dh_reasons.append('data_health_discovery_invalid')
            checks['data_health_discovery_capture_state'] = None
            checks['data_health_discovery_status'] = None
        else:
            dh_cap = disc_prod.get('capture_state')
            dh_status = disc_prod.get('status')
            checks['data_health_discovery_capture_state'] = dh_cap
            checks['data_health_discovery_status'] = dh_status
            if dh_cap != 'COMPLETE':
                dh_reasons.append(
                    f"data_health_discovery_not_complete:{dh_cap if dh_cap is not None else 'missing'}"
                )
            if dh_status != 'OK':
                dh_reasons.append(
                    f"data_health_discovery_status:{dh_status if dh_status is not None else 'missing'}"
                )
            current = disc_prod.get('current')
            if isinstance(current, list) and current and isinstance(current[0], dict):
                entry = current[0]
                usage_decisions = entry.get('usage_decisions')
                usage = (
                    usage_decisions.get('default') if isinstance(usage_decisions, dict) else None
                ) or entry.get('usage_decision')
                if isinstance(usage, dict):
                    if usage.get('can_use') is False:
                        dh_reasons.append(f"data_health_discovery_unusable:{usage.get('status') or 'UNUSABLE'}")
                    ttl_ms = usage.get('ttl_ms')
                    if type(ttl_ms) is int and 0 < ttl_ms <= 600_000 and effective_disc_max_age is not None:
                        effective_disc_max_age = min(effective_disc_max_age, int(ttl_ms))
    checks['discovery_max_age_ms'] = effective_disc_max_age

    discovery_status = workbench_view.get('discovery_status')
    if not isinstance(discovery_status, dict):
        reasons.append('discovery_status_missing')
        checks['discovery_capture_state'] = None
        checks['upstream_code'] = None
        checks['discovery_observed_at_ms'] = None
    else:
        cap_state = discovery_status.get('capture_state')
        up_code = discovery_status.get('upstream_code')
        obs_ms = discovery_status.get('observed_at_ms')
        checks['discovery_capture_state'] = cap_state
        checks['upstream_code'] = up_code
        checks['discovery_observed_at_ms'] = obs_ms
        if cap_state != 'COMPLETE':
            reasons.append(f"discovery_capture_not_complete:{cap_state if cap_state is not None else 'missing'}")
        if up_code is not None:
            reasons.append(f'upstream_code:{up_code}')
        if check_disc_age and effective_disc_max_age is not None:
            if type(obs_ms) is not int or obs_ms <= 0:
                reasons.append('discovery_observed_at_invalid')
            elif obs_ms > now_ms:
                reasons.append('discovery_observed_in_future')
            elif now_ms - obs_ms > effective_disc_max_age:
                reasons.append('discovery_observed_stale')

    reasons.extend(dh_reasons)

    candidates = workbench_view.get('candidates')
    by_side_checks = {}
    live_lock_by_side = {'put': False, 'call': False}
    checks['candidates_by_side'] = by_side_checks
    checks['live_lock_eligible_by_side'] = live_lock_by_side
    if not isinstance(candidates, list):
        reasons.append('candidates_missing_or_invalid')
        return

    if any(not isinstance(it, dict) for it in candidates):
        reasons.append('candidate_item_invalid')

    side_timestamps = {}
    for side in ('put', 'call'):
        matches = [it for it in candidates if isinstance(it, dict) and it.get('side') == side]
        if not matches:
            reasons.append(f'candidate_missing:{side}')
            by_side_checks[side] = {'present': False}
            continue
        if len(matches) > 1:
            reasons.append(f'candidate_duplicate:{side}')
        item = matches[0]
        st = item.get('status')
        snap = item.get('snapshot')
        formal_ok = item.get('formal_evidence_eligible') is True
        live_ok = item.get('live_lock_eligible') is True
        held = bool(item.get('held_capture'))
        hist_summary = bool(item.get('is_historical_summary'))
        lvc = item.get('last_valid_candidate')
        item_disc = item.get('discovery_status')

        cand_contract = snap.get('contract') if isinstance(snap, dict) and isinstance(snap.get('contract'), dict) else {}
        cand_exp = cand_contract.get('expiry_ms')
        if cand_exp is None and isinstance(item.get('discovery'), dict):
            cand_exp = item['discovery'].get('expiry_ms')
        cand_ts = None
        if isinstance(snap, dict):
            snap_mkt = snap.get('market') if isinstance(snap.get('market'), dict) else {}
            for ts_cand in (
                snap_mkt.get('valuation_ts_ms'),
                snap.get('valuation_ts_ms'),
                snap.get('captured_ts_ms'),
                snap.get('built_at_ms'),
            ):
                if type(ts_cand) is int and ts_cand > 0:
                    cand_ts = ts_cand
                    break
        if cand_ts is not None:
            side_timestamps[side] = cand_ts

        live_lock_by_side[side] = live_ok
        side_info = {
            'present': True,
            'status': st,
            'has_snapshot': isinstance(snap, dict),
            'formal_evidence_eligible': formal_ok,
            'live_lock_eligible': live_ok,
            'held_capture': held,
            'is_historical_summary': hist_summary,
            'has_last_valid_candidate': lvc is not None,
        }
        if cand_exp is not None:
            side_info['expiry_ms'] = cand_exp
        if cand_ts is not None:
            side_info['valuation_ts_ms'] = cand_ts
        by_side_checks[side] = side_info

        if st != 'snapshot':
            reasons.append(f"candidate_{side}_not_snapshot:{st if st is not None else 'missing'}")
        if not isinstance(snap, dict):
            reasons.append(f'candidate_{side}_snapshot_missing')
        if not formal_ok:
            reasons.append(f'candidate_{side}_not_formal_evidence_eligible')
        if held:
            reasons.append(f'candidate_{side}_held_capture')
        if hist_summary:
            reasons.append(f'candidate_{side}_historical_summary')
        if lvc is not None and (st != 'snapshot' or not formal_ok or not isinstance(snap, dict)):
            reasons.append(f'candidate_{side}_last_valid_candidate_summary')

        no_eligible_strike = False
        if item_disc is None:
            reasons.append(f'candidate_{side}_discovery_status_missing')
        elif not isinstance(item_disc, dict):
            reasons.append(f'candidate_{side}_discovery_status_invalid')
        else:
            dp = item_disc.get('delta_population')
            dp_complete = isinstance(dp, dict) and dp.get('complete') is True
            dp_total = dp.get('total_qualified') if isinstance(dp, dict) else None
            ve = dp.get('verified_eligible') if isinstance(dp, dict) else None
            side_info['side_complete'] = item_disc.get('side_complete') is True
            side_info['capture_state'] = item_disc.get('capture_state')
            side_info['upstream_code'] = item_disc.get('upstream_code')
            side_info['delta_population_complete'] = dp_complete
            if type(ve) is int:
                side_info['verified_eligible'] = ve
            structural_no_spread = bool(
                isinstance(dp, dict)
                and type(dp_total) is int
                and dp_total == 0
                and not dp.get('unacquired')
                and not dp.get('delta_missing_or_invalid')
                and item_disc.get('upstream_code') is None
                and st == 'gap'
            )
            no_eligible_strike = bool(((dp_complete and type(ve) is int and ve == 0) or structural_no_spread) and st != 'error')
            side_info['structural_no_spread'] = structural_no_spread
            side_info['market_no_eligible_strike'] = no_eligible_strike
            if no_eligible_strike:
                reasons.append(f'candidate_{side}_no_verified_eligible_strike')
            if item_disc.get('side_complete') is not True:
                reasons.append(f'candidate_{side}_not_complete')
            if item_disc.get('capture_state') != 'COMPLETE':
                c_st = item_disc.get('capture_state')
                reasons.append(
                    f"candidate_{side}_capture_not_complete:{c_st if c_st is not None else 'missing'}"
                )
            if item_disc.get('upstream_code') is not None:
                reasons.append(f"candidate_{side}_upstream_code:{item_disc.get('upstream_code')}")
            if not dp_complete:
                reasons.append(f'candidate_{side}_delta_population_incomplete')
            if 'observed_at_ms' in item_disc and item_disc['observed_at_ms'] is not None:
                side_obs = item_disc['observed_at_ms']
                side_info['observed_at_ms'] = side_obs
                if check_disc_age and effective_disc_max_age is not None:
                    if type(side_obs) is not int or side_obs <= 0:
                        reasons.append(f'candidate_{side}_discovery_observed_at_invalid')
                    elif side_obs > now_ms:
                        reasons.append(f'candidate_{side}_discovery_observed_in_future')
                    elif now_ms - side_obs > effective_disc_max_age:
                        reasons.append(f'candidate_{side}_discovery_observed_stale')

        if check_target_exp:
            if cand_exp is not None and cand_exp != target_expiry_ms:
                reasons.append(f'candidate_{side}_expiry_mismatch:{cand_exp}')
            elif cand_exp is None and not no_eligible_strike:
                reasons.append(f'candidate_{side}_expiry_mismatch:missing')

    if 'put' in side_timestamps and 'call' in side_timestamps:
        skew_ms = abs(side_timestamps['put'] - side_timestamps['call'])
        checks['pair_skew_ms'] = skew_ms
        if skew_ms > 60_000:
            reasons.append('PAIR_SKEW_EXCEEDED')

    if input_profile == p0_profile and 'expiry_gamma' in workbench_view:
        eg = workbench_view.get('expiry_gamma')
        if not isinstance(eg, dict) or eg.get('status') != 'ok':
            reasons.append(f"expiry_gamma_not_ok:{eg.get('status') if isinstance(eg, dict) else 'invalid'}")
        else:
            by_exp = eg.get('by_expiry') if isinstance(eg.get('by_expiry'), dict) else eg.get('expiries')
            if isinstance(by_exp, dict):
                prof_rows = [r for r in by_exp.values() if isinstance(r, dict)]
                matched_prof = (
                    next((r for r in prof_rows if r.get('expiry_ms') == target_expiry_ms), None)
                    if check_target_exp
                    else (prof_rows[0] if prof_rows else None)
                )
                if matched_prof is None and (check_target_exp or not prof_rows):
                    reasons.append('expiry_gamma_walls_missing_for_target_expiry')
                elif matched_prof is not None:
                    prof_comp = matched_prof.get('computed_at_ms')
                    if prof_comp is None:
                        prof_comp = eg.get('computed_at_ms')
                    if matched_prof.get('stale') is True or (
                        type(prof_comp) is int and type(now_ms) is int and (now_ms - prof_comp) > 5 * 60_000
                    ):
                        reasons.append('expiry_gamma_walls_stale')
                    walls = matched_prof.get('walls')
                    if not isinstance(walls, dict) or dossier.player.number(walls.get('pin')) is None:
                        reasons.append('expiry_gamma_walls_invalid')
            elif check_target_exp:
                reasons.append('expiry_gamma_walls_missing_for_target_expiry')
            rv_obj = eg.get('realized_vol')
            rv_24h = dossier.player.number(rv_obj.get('rv_24h_pct')) if isinstance(rv_obj, dict) else None
            checks['expiry_gamma_rv_24h_pct'] = rv_24h
            if rv_24h is None or rv_24h <= 0:
                reasons.append('expiry_gamma_rv_24h_missing')
            elif isinstance(rv_obj, dict) and (
                rv_obj.get('cached_fallback') is True
                or rv_obj.get('status') in {'fetch_failed', 'duplicate_conflict', 'insufficient_bars'}
            ):
                reasons.append('expiry_gamma_rv_24h_stale')


def _check_source_bundle_readiness(
    source,
    now_ms,
    reasons,
    checks,
    *,
    target_expiry_ms=None,
    slot_ms=None,
    input_profile=None,
):
    checks['source_checked'] = True
    p0_profile = getattr(dossier.player, 'INPUT_PROFILE_P0_STRICT', 'p0_strict@1')
    raw_absent = source.get('absent_sides')
    absent_sides_map = (
        {s: raw_absent[s] for s in ('put', 'call') if s in raw_absent and isinstance(raw_absent[s], dict)}
        if isinstance(raw_absent, dict)
        else {}
    )
    expected_src_sides = {'put', 'call'} - set(absent_sides_map)
    if len(expected_src_sides) not in {1, 2}:
        expected_src_sides = {'put', 'call'}
        reasons.append('source_absent_sides_invalid')
    expected_leg_count = 2 * len(expected_src_sides)
    cards = source.get('cards')
    card_expiries = set()
    card_reads = {}
    card_sides = []
    if not isinstance(cards, list) or len(cards) != len(expected_src_sides) or any(not isinstance(c, dict) for c in cards):
        reasons.append('source_cards_invalid')
    if isinstance(cards, list):
        for idx, card in enumerate(cards):
            if not isinstance(card, dict):
                continue
            side = card.get('side')
            card_sides.append(side)
            label = side if side in {'put', 'call'} else f'idx_{idx}'
            exp = card.get('expiry_ms')
            if type(exp) is not int or exp <= 0:
                reasons.append(f'source_card_{label}_invalid_expiry_ms')
            else:
                card_expiries.add(exp)
            read_at = card.get('read_at_ms')
            if type(read_at) is not int or read_at <= 0:
                reasons.append(f'source_card_{label}_invalid_read_at_ms')
            else:
                if side in {'put', 'call'} and side not in card_reads:
                    card_reads[side] = read_at
                if type(now_ms) is int and read_at > now_ms:
                    reasons.append(f'source_card_{label}_read_at_in_future')
            if card.get('backfilled'):
                reasons.append(f'source_card_{label}_backfilled')
            gaps = card.get('data_gaps')
            if gaps is not None and not isinstance(gaps, list):
                reasons.append(f'source_card_{label}_invalid_data_gaps')
            elif gaps:
                reasons.append(f'source_card_{label}_data_gaps')
            ckey = card.get('contract_key')
            if not isinstance(ckey, str) or not ckey.strip():
                reasons.append(f'source_card_{label}_missing_contract_key')
        if len(card_sides) != len(expected_src_sides) or set(card_sides) != expected_src_sides:
            reasons.append('source_cards_sides_mismatch')
    if len(card_expiries) > 1:
        reasons.append('source_cards_expiry_mismatch')
    expiry_ms = next(iter(card_expiries)) if len(card_expiries) == 1 else None
    checks['source_expiry_ms'] = expiry_ms
    checks['source_card_sides'] = [s for s in card_sides if isinstance(s, str)]
    if type(target_expiry_ms) is int and target_expiry_ms > 0 and expiry_ms is not None and expiry_ms != target_expiry_ms:
        reasons.append('source_target_expiry_mismatch')
    if 'put' in card_reads and 'call' in card_reads:
        src_skew = abs(card_reads['put'] - card_reads['call'])
        checks['source_pair_skew_ms'] = src_skew
        if src_skew > 60_000:
            reasons.append('PAIR_SKEW_EXCEEDED')
    if type(slot_ms) is int and slot_ms > 0 and card_reads and min(card_reads.values()) < slot_ms:
        reasons.append('source_card_read_before_slot')

    received_at_ms = source.get('received_at_ms')
    checks['source_received_at_ms'] = received_at_ms
    if type(received_at_ms) is not int or received_at_ms <= 0:
        reasons.append('source_received_at_invalid')
    else:
        if card_reads and max(card_reads.values()) > received_at_ms:
            reasons.append('source_received_before_card_read')
        if type(now_ms) is int and received_at_ms > now_ms:
            reasons.append('source_received_at_in_future')

    cases = source.get('cases')
    case_sides = []
    wanted_instruments = set()
    has_valid_rv24 = False
    if not isinstance(cases, list) or len(cases) != len(expected_src_sides) or any(not isinstance(cs, dict) for cs in cases):
        reasons.append('source_cases_invalid')
    if isinstance(cases, list):
        case_expiries = set()
        for idx, case in enumerate(cases):
            if not isinstance(case, dict):
                continue
            l1 = dossier.player.values(case, 'L1.contract')
            c_side = l1.get('side')
            case_sides.append(c_side)
            c_label = c_side if c_side in {'put', 'call'} else f'idx_{idx}'
            short_inst = l1.get('short_instrument')
            long_inst = l1.get('long_instrument')
            if (not isinstance(short_inst, str) or not short_inst.strip()
                    or not isinstance(long_inst, str) or not long_inst.strip()):
                reasons.append(f'source_case_{c_label}_missing_instruments')
            else:
                wanted_instruments.update((short_inst, long_inst))
            c_exp = l1.get('expiry_ms')
            if type(c_exp) is not int or c_exp <= 0:
                reasons.append(f'source_case_{c_label}_invalid_expiry_ms')
            else:
                case_expiries.add(c_exp)
                if expiry_ms is not None and c_exp != expiry_ms:
                    reasons.append(f'source_case_{c_label}_expiry_mismatch')
            read_at = card_reads.get(c_side)
            for leg_key in ('short', 'long'):
                book = dossier.player.values(case, f'L2.book.{leg_key}')
                idx_p = dossier.player.number(book.get('index_price')) if isinstance(book, dict) else None
                ts = book.get('timestamp') if isinstance(book, dict) else None
                if (not isinstance(book, dict) or not book or idx_p is None or idx_p <= 0
                        or type(ts) is not int or ts <= 0):
                    reasons.append(f'source_case_{c_label}_missing_l2_book_{leg_key}')
                elif type(read_at) is int and ts > read_at:
                    reasons.append(f'source_case_{c_label}_l2_book_{leg_key}_after_read_at')
            l2_quote = dossier.player.values(case, 'L2.quote')
            if not isinstance(l2_quote, dict) or not l2_quote:
                reasons.append(f'source_case_{c_label}_missing_l2_quote')
            else:
                if dossier.player.number(l2_quote.get('credit_btc')) is None:
                    reasons.append(f'source_case_{c_label}_invalid_l2_quote_credit')
                val_ts = l2_quote.get('valuation_ts_ms')
                if type(val_ts) is not int or val_ts <= 0:
                    reasons.append(f'source_case_{c_label}_invalid_l2_quote_valuation_ts')
                elif type(read_at) is int and val_ts > read_at:
                    reasons.append(f'source_case_{c_label}_l2_quote_valuation_after_read_at')
                rec_ts = l2_quote.get('received_ts_ms')
                if type(rec_ts) is not int or rec_ts <= 0:
                    reasons.append(f'source_case_{c_label}_invalid_l2_quote_received_ts')
                elif type(read_at) is int and rec_ts > read_at:
                    reasons.append(f'source_case_{c_label}_l2_quote_received_after_read_at')
                exch_times = l2_quote.get('exchange_times_ms')
                leg_rec = l2_quote.get('leg_received_ts_ms')
                if (not isinstance(exch_times, dict) or set(exch_times) != {'short', 'long'}
                        or not isinstance(leg_rec, dict) or set(leg_rec) != {'short', 'long'}):
                    reasons.append(f'source_case_{c_label}_invalid_l2_quote_clocks')
                else:
                    clocks_bad = False
                    if type(val_ts) is int and val_ts > 0 and type(rec_ts) is int and rec_ts > 0 and rec_ts > val_ts:
                        clocks_bad = True
                    for leg_key in ('short', 'long'):
                        et = exch_times.get(leg_key)
                        lt = leg_rec.get(leg_key)
                        if type(et) is not int or et <= 0 or type(lt) is not int or lt <= 0:
                            clocks_bad = True
                            break
                        if type(read_at) is int and (et > read_at or lt > read_at):
                            clocks_bad = True
                            break
                        if et > lt or (type(rec_ts) is int and rec_ts > 0 and lt > rec_ts):
                            clocks_bad = True
                            break
                    if clocks_bad:
                        reasons.append(f'source_case_{c_label}_invalid_l2_quote_clocks')
                gap_r = l2_quote.get('gap_reasons')
                q_gap_r = l2_quote.get('quote_gap_reasons')
                if (gap_r is not None and not isinstance(gap_r, list)) or (q_gap_r is not None and not isinstance(q_gap_r, list)):
                    reasons.append(f'source_case_{c_label}_l2_quote_gaps')
                elif gap_r or q_gap_r:
                    reasons.append(f'source_case_{c_label}_l2_quote_gaps')
            if input_profile == p0_profile:
                l3_walls = dossier.player.values(case, 'L3.expiry_walls')
                expected_exp = target_expiry_ms if (type(target_expiry_ms) is int and target_expiry_ms > 0) else expiry_ms
                walls_map = l3_walls.get('walls') if isinstance(l3_walls, dict) else None
                pin_val = dossier.player.number(walls_map.get('pin')) if isinstance(walls_map, dict) else None
                if (
                    not isinstance(l3_walls, dict)
                    or l3_walls.get('stale') is True
                    or (expected_exp is not None and l3_walls.get('expiry_ms') != expected_exp)
                    or pin_val is None
                    or pin_val <= 0
                ):
                    reasons.append(f'source_case_{c_label}_invalid_l3_expiry_walls')
                l4_vol = dossier.player.values(case, 'L4.expiry_vol')
                rv_map = l4_vol.get('realized_vol') if isinstance(l4_vol, dict) else None
                rv_24h = dossier.player.number(rv_map.get('rv_24h_pct')) if isinstance(rv_map, dict) else None
                rv_degraded = bool(
                    isinstance(rv_map, dict)
                    and (
                        rv_map.get('cached_fallback') is True
                        or rv_map.get('status') in {'fetch_failed', 'duplicate_conflict', 'insufficient_bars'}
                    )
                )
                if rv_24h is not None and rv_24h > 0 and not rv_degraded:
                    has_valid_rv24 = True
        if input_profile == p0_profile and not has_valid_rv24:
            reasons.append('source_l4_rv_24h_missing')
        if len(case_sides) != len(expected_src_sides) or set(case_sides) != expected_src_sides:
            reasons.append('source_cases_sides_mismatch')
        if len(case_expiries) > 1:
            reasons.append('source_cases_expiry_mismatch')
    checks['source_case_sides'] = [s for s in case_sides if isinstance(s, str)]

    instruments = source.get('instruments')
    proven = set()
    if not isinstance(instruments, list):
        reasons.append('source_instruments_missing')
    else:
        proven = {
            r.get('instrument_name')
            for r in instruments
            if isinstance(r, dict)
            and expiry_ms is not None
            and r.get('expiration_timestamp') == expiry_ms
            and r.get('settlement_currency') == 'BTC'
            and r.get('is_active') is True
            and isinstance(r.get('instrument_name'), str)
            and r.get('instrument_name')
        }
        if len(wanted_instruments) != expected_leg_count or not (wanted_instruments <= proven):
            reasons.append('source_instruments_incomplete_or_inactive')
    checks['source_instruments_proven'] = len(wanted_instruments & proven) if wanted_instruments else 0

    band_snapshot = source.get('band_snapshot')
    has_band = isinstance(band_snapshot, dict) and bool(band_snapshot)
    checks['source_has_band_snapshot'] = has_band
    if not has_band:
        reasons.append('source_band_snapshot_missing')
        checks['source_band_freezable'] = False
    elif card_reads:
        band_start = min(card_reads.values()) - 4 * dossier.player.ard.HOUR
        band_ok = dossier.player.ard.frozen_band(band_snapshot, band_start) is not None
        checks['source_band_freezable'] = band_ok
        if not band_ok:
            reasons.append('source_band_snapshot_unfreezable')
    else:
        checks['source_band_freezable'] = None

    index_path = source.get('index_path')
    points = index_path.get('points') if isinstance(index_path, dict) else None
    valid_points_shape = isinstance(points, list) and all(
        isinstance(pt, (list, tuple)) and len(pt) == 2 for pt in points
    )
    checks['source_index_points_count'] = len(points) if isinstance(points, list) else 0
    if not valid_points_shape or not points:
        reasons.append('source_index_path_points_missing')
    if (isinstance(index_path, dict) and expiry_ms is not None
            and index_path.get('expiry_ms') is not None and index_path.get('expiry_ms') != expiry_ms):
        reasons.append('source_index_path_expiry_mismatch')

    history = source.get('history')
    checks['source_ard_strict_observations'] = None
    checks['source_ard_strict_unclocked'] = None
    if not isinstance(history, list) or any(not isinstance(r, dict) for r in history):
        reasons.append('source_history_missing_or_invalid')
    elif expiry_ms is not None and card_reads and valid_points_shape:
        ard_strict = dossier.player.ard.analyze(
            history,
            index_path,
            expiry_ms=expiry_ms,
            cutoff_ms=min(card_reads.values()),
            band_snapshot=band_snapshot if isinstance(band_snapshot, dict) else None,
            strict_asof=True,
        )
        obs_rows = ard_strict.get('observations') or []
        checks['source_ard_strict_observations'] = len(obs_rows)
        checks['source_ard_strict_unclocked'] = ard_strict.get('unclocked_rows', 0)
        expiry_rows = [r for r in history if r.get('expiry_ms') == expiry_ms]
        if expiry_rows and len(obs_rows) == 0:
            reasons.append('source_history_no_native_clocked_rows')


def _check_source_workbench_consistency(source, workbench_view, reasons):
    cases = source.get('cases')
    candidates = workbench_view.get('candidates')
    if not isinstance(cases, list) or not isinstance(candidates, list):
        return
    cases_by_side = {}
    for case in cases:
        if not isinstance(case, dict):
            continue
        l1 = dossier.player.values(case, 'L1.contract')
        c_side = l1.get('side') if isinstance(l1, dict) else None
        if c_side in {'put', 'call'} and c_side not in cases_by_side:
            cases_by_side[c_side] = l1
    for side in ('put', 'call'):
        src_l1 = cases_by_side.get(side)
        cand = next((it for it in candidates if isinstance(it, dict) and it.get('side') == side), None)
        if not isinstance(src_l1, dict) or not isinstance(cand, dict):
            continue
        snap = cand.get('snapshot')
        if not isinstance(snap, dict):
            continue
        wb_contract = snap.get('contract')
        if not isinstance(wb_contract, dict):
            continue
        wb_exp = wb_contract.get('expiry_ms')
        src_exp = src_l1.get('expiry_ms')
        if wb_exp is not None and src_exp is not None and wb_exp != src_exp:
            reasons.append('source_workbench_expiry_mismatch')
        wb_short = wb_contract.get('short_instrument')
        wb_long = wb_contract.get('long_instrument')
        wb_side = wb_contract.get('side')
        if (
            (wb_short is not None and wb_short != src_l1.get('short_instrument'))
            or (wb_long is not None and wb_long != src_l1.get('long_instrument'))
            or (wb_side is not None and wb_side != side)
        ):
            reasons.append(f'source_workbench_contract_mismatch:{side}')


def evaluate_source_readiness(
    source=None,
    *,
    workbench_view=None,
    now_ms=None,
    max_view_age_ms=120_000,
    max_discovery_age_ms=300_000,
    target_expiry_ms=None,
    slot_ms=None,
    input_profile=None,
):
    """Pure read-only readiness gate verifying upstream discovery/source completeness without network or disk I/O."""
    has_source = isinstance(source, dict)
    has_view = isinstance(workbench_view, dict)
    checks = {
        'workbench_view_checked': False,
        'source_checked': False,
        'live_lock_eligible_by_side': {},
        'accept_lock_ready': False,
    }
    if target_expiry_ms is not None:
        checks['target_expiry_ms'] = target_expiry_ms
    if slot_ms is not None:
        checks['slot_ms'] = slot_ms
    if input_profile is not None:
        checks['input_profile'] = input_profile
    if not has_source and not has_view:
        return {'status': 'UPSTREAM_BLOCKED', 'reasons': ['missing_input'], 'checks': checks}

    reasons = []
    if source is not None and not has_source:
        reasons.append('source_invalid_type')
    if workbench_view is not None and not has_view:
        reasons.append('workbench_view_invalid_type')
    if now_ms is not None and (type(now_ms) is not int or now_ms <= 0):
        reasons.append('invalid_now_ms')
    if type(max_view_age_ms) is not int or max_view_age_ms <= 0:
        reasons.append('invalid_max_view_age_ms')
    if type(max_discovery_age_ms) is not int or not 0 < max_discovery_age_ms <= 600_000:
        reasons.append('invalid_max_discovery_age_ms')
    if target_expiry_ms is not None and (type(target_expiry_ms) is not int or target_expiry_ms <= 0):
        reasons.append('invalid_target_expiry_ms')
    if slot_ms is not None and (type(slot_ms) is not int or slot_ms <= 0):
        reasons.append('invalid_slot_ms')
    supported_profiles = getattr(dossier.player, 'SUPPORTED_INPUT_PROFILES', ('legacy_v1', 'p0_strict@1'))
    if input_profile is not None and input_profile not in supported_profiles:
        reasons.append('invalid_input_profile')

    if has_view:
        _check_workbench_view_readiness(
            workbench_view,
            reasons,
            checks,
            now_ms=now_ms,
            max_view_age_ms=max_view_age_ms,
            max_discovery_age_ms=max_discovery_age_ms,
            target_expiry_ms=target_expiry_ms,
            slot_ms=slot_ms,
            input_profile=input_profile,
        )
    if has_source:
        _check_source_bundle_readiness(
            source,
            now_ms,
            reasons,
            checks,
            target_expiry_ms=target_expiry_ms,
            slot_ms=slot_ms,
            input_profile=input_profile,
        )
    if has_source and has_view:
        _check_source_workbench_consistency(source, workbench_view, reasons)

    deduped = list(dict.fromkeys(reasons))
    source_absent_keys = (
        {s for s in ('put', 'call') if isinstance(source.get('absent_sides'), dict) and isinstance(source['absent_sides'].get(s), dict)}
        if has_source
        else set()
    )
    by_side = checks.get('candidates_by_side') if isinstance(checks.get('candidates_by_side'), dict) else {}
    empty_sides = [
        s for s in ('put', 'call')
        if isinstance(by_side.get(s), dict) and by_side[s].get('market_no_eligible_strike') is True
    ]
    if not deduped:
        if len(source_absent_keys) == 1:
            status = 'MARKET_SINGLE_SIDE_ONLY'
        else:
            status = 'SOURCE_READY'
    else:
        allowed_empty_reasons = set()
        for s in empty_sides:
            st_lbl = by_side[s].get('status')
            allowed_empty_reasons.update({
                f"candidate_{s}_not_snapshot:{st_lbl if st_lbl is not None else 'missing'}",
                f'candidate_{s}_snapshot_missing',
                f'candidate_{s}_not_formal_evidence_eligible',
                f'candidate_{s}_last_valid_candidate_summary',
                f'candidate_{s}_no_verified_eligible_strike',
            })
            if by_side[s].get('structural_no_spread') is True and checks.get('upstream_code') is None:
                other = 'call' if s == 'put' else 'put'
                allowed_empty_reasons.update({
                    f'candidate_{s}_not_complete',
                    f'candidate_{s}_delta_population_incomplete',
                    f'candidate_{s}_capture_not_complete:PARTIAL',
                    f'candidate_{s}_capture_not_complete:INCOMPLETE',
                    f'candidate_{other}_capture_not_complete:PARTIAL',
                    f'candidate_{other}_capture_not_complete:INCOMPLETE',
                    'discovery_capture_not_complete:PARTIAL',
                    'discovery_capture_not_complete:INCOMPLETE',
                    'data_health_discovery_not_complete:PARTIAL',
                    'data_health_discovery_not_complete:INCOMPLETE',
                    'data_health_discovery_status:USAGE_LIMITED',
                    'data_health_discovery_unusable:PARTIAL',
                    'data_health_discovery_unusable:INCOMPLETE',
                })
        if has_view and empty_sides and all(r in allowed_empty_reasons for r in deduped):
            if len(empty_sides) == 2:
                status = 'MARKET_NO_ELIGIBLE_CANDIDATES'
            elif not has_source or len(source_absent_keys) == 1 or set(checks.get('source_case_sides') or ()) == ({'put', 'call'} - set(empty_sides)):
                status = 'MARKET_SINGLE_SIDE_ONLY'
            else:
                status = 'UPSTREAM_BLOCKED'
        else:
            status = 'UPSTREAM_BLOCKED'
    absent_union = source_absent_keys | set(empty_sides)
    if not absent_union and checks.get('source_case_sides'):
        absent_union = {'put', 'call'} - set(checks['source_case_sides'])
    active_lock_sides = (
        [s for s in ('put', 'call') if s not in absent_union]
        if status == 'MARKET_SINGLE_SIDE_ONLY'
        else ['put', 'call']
    )
    checks['accept_lock_ready'] = bool(
        status in {'SOURCE_READY', 'MARKET_SINGLE_SIDE_ONLY'}
        and has_view
        and active_lock_sides
        and all(checks['live_lock_eligible_by_side'].get(s) is True for s in active_lock_sides)
    )
    return {'status': status, 'reasons': deduped, 'checks': checks}


def _archive_hour_case_counts(archive_root, hour_ms):
    case_dir = Path(archive_root) / 'cases' / dossier.utc(hour_ms).date().isoformat()
    hh = f'{dossier.utc(hour_ms):%H}'
    if not case_dir.is_dir():
        return {'put': 0, 'call': 0}
    return {s: len(list(case_dir.glob(f'{hh}_{s}_*.json.gz'))) for s in ('put', 'call')}


def prewarm(plan, archive, service, *, root=None, clock=dossier.now_ms, public=dossier.public, dry_run=False):
    _require_legacy_v21_allowed('prewarm')
    verdict_interface = plan.get('verdict_interface')
    prompt_version = plan.get('prompt_version') or review.INITIAL_SYSTEM_PROMPT_VERSION
    if verdict_interface is not None:
        prompt_version, _ = review.active_initial_prompt()
    elif prompt_version not in review.INITIAL_SYSTEM_PROMPTS:
        raise ValueError(f'unsupported plan prompt_version: {prompt_version!r}')
    p0_profile = getattr(dossier.player, 'INPUT_PROFILE_P0_STRICT', 'p0_strict@1')
    legacy_profile = getattr(dossier.player, 'INPUT_PROFILE_LEGACY', 'legacy_v1')
    input_profile = plan.get('input_profile') or (
        p0_profile if review.uses_p5_contract(prompt_version) else legacy_profile
    )
    supported_profiles = getattr(dossier.player, 'SUPPORTED_INPUT_PROFILES', (legacy_profile, p0_profile))
    if input_profile not in supported_profiles:
        raise ValueError(f'unsupported plan input_profile: {input_profile!r}')
    mechanical_contract_version = (
        dossier.condition.MECHANICAL_CONTRACT_VERSION
        if verdict_interface is not None or review.uses_candidate_contract(prompt_version)
        else None
    )
    now = clock()
    slot_offset = plan['effective_at_ms'] % dossier.DAY
    slot = now - now % dossier.DAY + slot_offset
    if not dry_run:
        if not slot - 10 * dossier.MINUTE <= now < slot or slot not in dossier.schedule(plan, slot):
            raise Blocked('outside_plan_prewarm_window')
    else:
        if now >= slot:
            slot += dossier.DAY
        if slot < plan['effective_at_ms']:
            slot = plan['effective_at_ms']
        dossier.schedule(plan, slot)
    plan_compat = dossier.check_plan_compatibility(root, plan, now_ms=slot)
    expiry = slot + plan['expiry_offset_ms']
    cand_round = plan.get('candidate_round', 'r2')
    cfg = _llm_settings()
    archive = Path(archive)
    report = dict(state='PREWARM_DRY_RUN' if dry_run else 'PREWARM', plan_id=plan['plan_id'],
                  candidate_round=cand_round,
                  prompt_version=prompt_version,
                  verdict_interface=verdict_interface,
                  input_profile=input_profile,
                  mechanical_contract_version=mechanical_contract_version,
                  checked_at_ms=now, scheduled_at_ms=slot,
                  target_expiry_ms=expiry,
                  response_channel='API_AUTO' if cfg.get('api_key') else 'MANUAL_IMPORT',
                  llm_configured=bool(cfg.get('api_key')),
                  llm_model=cfg.get('model'),
                  archive_readable=(archive / 'cases').is_dir() and (archive / 'levels').is_dir(),
                  structure_readable=(archive / 'structure').is_dir(),
                  band_snapshots_readable=((archive / 'band_snapshots').is_dir()
                                           or bool(os.environ.get('ASTRA_WORKBENCH_SNAPSHOTS_JSONL'))),
                  plan_compatibility=plan_compat,
                  execution_allowed=False)
    if dry_run:
        report['dry_run'] = True
    try:
        instruments = public('get_instruments', currency='BTC', kind='option', expired='false')
        report['native_expiry_present'] = any(i.get('expiration_timestamp') == expiry
            and i.get('settlement_currency') == 'BTC' and i.get('is_active') for i in instruments)
    except (OSError, ValueError, KeyError, TypeError):
        report['native_expiry_present'] = None

    prep = None
    prep_exc_status = None
    prep_exc_blocker = None
    if service is None:
        report['tracking'] = {'state': 'UNAVAILABLE'}
    else:
        try:
            raw_prep = service('prepare_deal', {
                'target_expiry_ms': expiry,
                'slot_ms': slot,
                'candidate_round': cand_round,
                'allow_refresh': not dry_run,
                'input_profile': input_profile,
            })
            if isinstance(raw_prep, dict) and ('ready_for_deal' in raw_prep or 'readiness_status' in raw_prep):
                prep = raw_prep
                if isinstance(raw_prep.get('tracking'), dict):
                    report['tracking'] = raw_prep['tracking']
                else:
                    try:
                        report['tracking'] = service('readiness', {})
                    except (Blocked, OSError, ValueError, KeyError, TypeError):
                        report['tracking'] = {k: v for k, v in raw_prep.items() if k != 'cases'}
            elif isinstance(raw_prep, dict):
                report['tracking'] = raw_prep
            else:
                report['tracking'] = service('readiness', {})
        except (Blocked, OSError, ValueError, KeyError, TypeError) as exc:
            if isinstance(exc, Blocked):
                prep_exc_status = 'WORKBENCH_UNAVAILABLE'
                prep_exc_blocker = exc.code
            elif (
                isinstance(exc, TimeoutError)
                or isinstance(getattr(exc, 'reason', None), TimeoutError)
                or 'timed out' in str(exc).lower()
            ):
                prep_exc_status = 'PREPARE_DEAL_TIMEOUT'
                prep_exc_blocker = 'prepare_deal_timeout'
            else:
                prep_exc_status = 'PREPARE_DEAL_UNAVAILABLE'
                prep_exc_blocker = 'workbench_prepare_deal_failed'
            try:
                report['tracking'] = service('readiness', {})
            except (Blocked, OSError, ValueError, KeyError, TypeError):
                report['tracking'] = {'state': 'UNAVAILABLE'}

    hour_ms = 60 * dossier.MINUTE
    cur_hour_ms = now - (now % hour_ms)
    prev_hour_ms = cur_hour_ms - hour_ms
    archive_cases = {
        'slot_hour': _archive_hour_case_counts(archive, slot),
        'current_hour': _archive_hour_case_counts(archive, cur_hour_ms),
        'previous_hour': _archive_hour_case_counts(archive, prev_hour_ms),
    }

    blockers = []
    if not plan_compat.get('ok'):
        blockers.append(
            f"{plan_compat.get('reason') or 'plan_compatibility_conflict'}:{plan_compat.get('detail') or plan['plan_id']}"
        )
    if not report['archive_readable']:
        blockers.append('archive_unreadable')
    if not report['structure_readable']:
        blockers.append('structure_unreadable')
    if not report['band_snapshots_readable']:
        blockers.append('band_snapshots_unreadable')
    native_ok = report.get('native_expiry_present') is True
    if report.get('native_expiry_present') is False:
        blockers.append('native_expiry_missing')
    elif report.get('native_expiry_present') is None:
        blockers.append('native_expiry_unverified')
    llm_ok = bool(report.get('llm_configured'))
    if not llm_ok:
        blockers.append('llm_not_configured')

    if isinstance(prep, dict):
        prep_ready = bool(prep.get('ready_for_deal'))
        prep_status = prep.get('readiness_status') or ('SOURCE_READY' if prep_ready else 'UPSTREAM_BLOCKED')
        for b in (prep.get('blockers') or []):
            if b and str(b) not in blockers:
                blockers.append(str(b))
        sides_info = prep.get('sides') if isinstance(prep.get('sides'), dict) else {}
        if prep_ready:
            raw_cases = prep.get('cases')
            qual_now = max(now, clock())
            is_single_side = prep_status == 'MARKET_SINGLE_SIDE_ONLY'
            present_case_sides = [
                s for s in ('put', 'call')
                if isinstance(sides_info.get(s), dict) and isinstance(raw_cases, dict) and isinstance(raw_cases.get(s), dict)
            ]
            sides_ok = (len(present_case_sides) == 1) if is_single_side else (len(present_case_sides) == 2)
            cases_ok = (
                sides_ok
                and isinstance(raw_cases, dict)
                and evidence_qual.qualify_deal_case_pair(
                    raw_cases.get('put'),
                    raw_cases.get('call'),
                    target_expiry_ms=expiry,
                    now_ms=qual_now,
                    slot_ms=slot,
                    require_in_slot=(now >= slot),
                    require_live_fresh=True,
                    require_content_sha256=True,
                    require_l3=True,
                    input_profile=input_profile,
                    allow_single_side=is_single_side,
                )['ok']
            )
            if not cases_ok:
                prep_ready = False
                prep_status = 'SOURCE_CASES_UNVERIFIED'
                if 'prepare_deal_cases_missing_or_unqualified' not in blockers:
                    blockers.append('prepare_deal_cases_missing_or_unqualified')
        elif not (prep.get('blockers')):
            blockers.append(f'workbench_not_ready:{prep_status}')
        refresh_triggered = bool(prep.get('refresh_triggered'))
        cooldown_ms = int(prep.get('deribit_cooldown_remaining_ms') or 0)
    else:
        prep_ready = False
        trk = report.get('tracking')
        if isinstance(trk, dict) and trk.get('enabled') is False:
            prep_status = 'TRACKING_DISABLED'
            blockers.append('tracking_disabled')
        elif prep_exc_status is not None:
            prep_status = prep_exc_status
            if prep_exc_blocker and prep_exc_blocker not in blockers:
                blockers.append(prep_exc_blocker)
        elif not isinstance(trk, dict) or trk.get('state') == 'UNAVAILABLE':
            prep_status = 'WORKBENCH_UNAVAILABLE'
            blockers.append('workbench_service_unavailable')
        else:
            prep_status = 'PREPARE_DEAL_UNAVAILABLE'
            blockers.append('workbench_prepare_deal_failed')
        sides_info = {}
        refresh_triggered = False
        cooldown_ms = 0

    ready_for_deal = bool(
        plan_compat.get('ok')
        and native_ok
        and llm_ok
        and report['archive_readable']
        and report['structure_readable']
        and report['band_snapshots_readable']
        and prep_ready
        and not blockers
    )
    if ready_for_deal:
        br_status = 'READY_FOR_DEAL'
    elif not plan_compat.get('ok'):
        br_status = 'PLAN_COMPATIBILITY_CONFLICT'
    elif not native_ok or not llm_ok:
        br_status = 'CRITICAL_CONFIG_MISSING'
    elif not prep_ready:
        br_status = prep_status
    else:
        br_status = 'PREWARM_BLOCKED'
    alert_level = 'NONE' if ready_for_deal else ('CRITICAL' if (not plan_compat.get('ok') or not native_ok or not llm_ok) else 'WARN')
    report['business_readiness'] = dict(
        ready_for_deal=ready_for_deal,
        status=br_status,
        blockers=blockers,
        alert_level=alert_level,
        target_expiry_ms=expiry,
        scheduled_at_ms=slot,
        sides=sides_info,
        refresh_triggered=refresh_triggered,
        deribit_cooldown_remaining_ms=cooldown_ms,
        archive_cases=archive_cases,
    )
    if not dry_run and not ready_for_deal:
        import sys
        alert_line = dict(
            event='PREWARM_NOT_READY',
            plan_id=plan['plan_id'],
            checked_at_ms=now,
            scheduled_at_ms=slot,
            target_expiry_ms=expiry,
            alert_level=alert_level,
            status=br_status,
            blockers=blockers,
            refresh_triggered=refresh_triggered,
        )
        sys.stderr.write('PREWARM_ALERT ' + json.dumps(alert_line, ensure_ascii=False, sort_keys=True) + '\n')
    return report


def _open_hand_sync_priority_key(link_file):
    try:
        if (link_file.parent / 'terminal.json').is_file() or (link_file.parent / 'shadow_exit.json').is_file():
            return (2, 0, str(link_file))
        hand = link_file.parent.parent
        exp = optional(hand / 'expected.json')
        expiry_ms = int((exp or {}).get('expiry_ms') or 0) if isinstance(exp, dict) else 0
        link_rec = optional(link_file)
        origin = link_rec.get('origin') if isinstance(link_rec, dict) else None
        ep_id = origin.get('dossier_episode_id') if isinstance(origin, dict) else None
        has_urgent_trigger = False
        if ep_id:
            ep_dir = hand.parent.parent / 'episodes' / dossier.key(ep_id)
            t_state = optional(ep_dir / 'trigger_state.json')
            if isinstance(t_state, dict) and (t_state.get('pending') or t_state.get('inflight')):
                has_urgent_trigger = True
            elif (ep_dir / 'events').is_dir():
                for ev_p in (ep_dir / 'events').glob('*.json'):
                    try:
                        ev_doc = optional(ev_p)
                    except (Blocked, OSError, ValueError, KeyError, TypeError, AttributeError):
                        continue
                    if isinstance(ev_doc, dict) and ev_doc.get('kind') == 'CONDITION_TRIGGERED':
                        has_urgent_trigger = True
                        break
        return (0 if has_urgent_trigger else 1, expiry_ms, str(link_file))
    except (Blocked, OSError, ValueError, KeyError, TypeError, AttributeError):
        return (1, 0, str(link_file))


def archive_unentered_expired_trajectories(d, service, *, exec_status_path=None):
    """Idempotently archive UNENTERED_EXPIRED_OFFICIAL trajectories via writer owner (`bitnami` sync_open)."""
    if service is None:
        return []
    now_ms = d.clock()
    if not _is_live_production_mode(exec_status_path, now_ms=now_ms):
        return []
    live_keys, live_ok = _active_or_filled_live_hand_keys_checked(
        exec_status_path=exec_status_path,
        now_ms=now_ms,
        require_healthy_status=True,
    )
    if not live_ok:
        return []
    archived_rows = []
    for link_file in sorted((d.root / 'dossiers').glob('*/hands/hand_*/tracking/link.json')):
        hand = link_file.parent.parent
        dossier_dir = hand.parent.parent
        dossier_id = dossier_dir.name
        hand_id = hand.name
        try:
            if (link_file.parent / 'terminal.json').is_file() or _valid_live_settlement(hand) is not None:
                continue
            if hand_id in live_keys or (dossier_id, hand_id) in live_keys:
                continue
            exp_doc = optional(hand / 'expected.json')
            expiry_ms = exp_doc.get('expiry_ms') if isinstance(exp_doc, dict) and type(exp_doc.get('expiry_ms')) is int else None
            if expiry_ms is None or now_ms < expiry_ms:
                continue
            if not _has_official_outcome(dossier_dir):
                continue
            traj_arch = optional(link_file.parent / 'trajectory_archive.json')
            if (
                isinstance(traj_arch, dict)
                and traj_arch.get('archive_basis') == 'UNENTERED_EXPIRED_OFFICIAL'
                and isinstance(traj_arch.get('export_id'), str)
                and (link_file.parent / 'exports' / dossier.key(traj_arch['export_id']) / 'manifest.json').is_file()
            ):
                continue
            exported = service('export', {'dossier_id': dossier_id, 'hand_id': hand_id})
            if (isinstance(exported, dict) and isinstance(exported.get('episode'), dict)
                    and exported['episode'].get('status') in {'expired', 'stopped'}):
                publish_non_shadow_trajectory_archive(
                    d, hand, exported, archive_basis='UNENTERED_EXPIRED_OFFICIAL', now_ms=now_ms
                )
                with _short_writer(d):
                    d.summary(expiry_ms)
                archived_rows.append(dict(
                    state='UNENTERED_EXPIRED_TRAJECTORY_ARCHIVED',
                    dossier_id=dossier_id,
                    hand_id=hand_id,
                    expiry_ms=expiry_ms,
                ))
        except (Blocked, OSError, ValueError, KeyError, TypeError):
            continue
    return archived_rows


def sync_open(
    d,
    service,
    *,
    check_due=False,
    archive_root=None,
    run_review=False,
    llm_config=None,
    exec_status_path=None,
    live_budget_path=None,
):
    """Service open hands and current handoffs before historical maintenance."""
    _require_legacy_v21_allowed('sync_open')
    eff_cfg = _llm_settings(llm_config) if run_review else None
    service_deadline_mono = None
    if run_review and isinstance(eff_cfg, dict):
        cfg_service_budget_s = float(eff_cfg.get('service_budget_s') or 810.0)
        service_deadline_mono = (
            float(eff_cfg['service_deadline_mono'])
            if eff_cfg.get('service_deadline_mono') is not None
            else time.monotonic() + cfg_service_budget_s
        )
        eff_cfg = {**eff_cfg, 'service_deadline_mono': service_deadline_mono}

    live_mode = _is_live_production_mode(exec_status_path, now_ms=d.clock())
    out = []

    # Open positions and their hold reviews have priority.
    for link_file in sorted(
        (d.root / 'dossiers').glob('*/hands/hand_*/tracking/link.json'),
        key=_open_hand_sync_priority_key,
    ):
        hand = link_file.parent.parent
        try:
            if (link_file.parent / 'live_settlement.json').is_file():
                continue
            traj_arch_doc = optional(link_file.parent / 'trajectory_archive.json')
            if isinstance(traj_arch_doc, dict) and traj_arch_doc.get('archive_basis') == 'UNENTERED_EXPIRED_OFFICIAL':
                continue
            terminal = optional(link_file.parent / 'terminal.json')
            if terminal:
                meta = load(link_file.parent / 'exports' / dossier.key(terminal['export_id']) / 'manifest.json')
                if meta.get('settlement_state') == 'settled':
                    continue
            live_ctx = _resolve_live_execution_context_for_hand(exec_status_path, hand.name, now_ms=d.clock())
            sx = optional(link_file.parent / 'shadow_exit.json')
            if (live_ctx is None
                    and isinstance(sx, dict)
                    and (sx.get('exit_state') == 'SHADOW_EXITED' or sx.get('state') == 'SHADOW_EXITED')
                    and sx.get('tracker_stopped') is True
                    and d.clock() < load(hand / 'expected.json')['expiry_ms'] + 2 * dossier.MINUTE):
                continue
            if live_mode and live_ctx is None:
                link_doc = optional(link_file) or {}
                dec_doc = optional(hand / 'decision.json') or {}
                exp_doc = optional(hand / 'expected.json') or {}
                dec_ts = dec_doc.get('decided_at_ms')
                link_ts = link_doc.get('recorded_at_ms')
                anchor_ts = max(
                    (t for t in (dec_ts, link_ts) if type(t) is int),
                    default=None,
                )
                expiry_ms = exp_doc.get('expiry_ms')
                ep_id = (link_doc.get('origin') or {}).get('dossier_episode_id')
                ep_dir = None
                if ep_id:
                    try:
                        ep_dir = hand.parent.parent / 'episodes' / dossier.key(ep_id)
                    except ValueError:
                        ep_dir = None
                has_shadow_exited = bool(
                    terminal is not None
                    or isinstance(sx, dict)
                    or (
                        ep_dir is not None
                        and (ep_dir / 'events').is_dir()
                        and any(
                            (optional(p) or {}).get('kind') == 'SHADOW_EXITED'
                            for p in (ep_dir / 'events').glob('*.json')
                        )
                    )
                )
                in_fresh_window = (
                    anchor_ts is not None
                    and type(expiry_ms) is int
                    and (d.clock() - anchor_ts) <= 210_000
                    and d.clock() < expiry_ms
                    and not has_shadow_exited
                )
                if not in_fresh_window:
                    continue
            out.append(sync(
                d,
                hand,
                service,
                check_due=check_due,
                archive_root=archive_root,
                run_review=run_review,
                llm_config=eff_cfg,
                real_execution_context=live_ctx,
                live_budget_path=live_budget_path,
                live_mode=live_mode,
                exec_status_path=exec_status_path,
            ))
            with _short_writer(d):
                _safe_summary(d, load(hand / 'expected.json')['expiry_ms'])
        except (Blocked, OSError, ValueError, KeyError, TypeError) as exc:
            try:
                with _short_writer(d):
                    d.note(hand, 'TRACKER_EXPORT_UNAVAILABLE', getattr(exc, 'code', type(exc).__name__))
                    d.summary(load(hand / 'expected.json')['expiry_ms'])
            except Exception:
                pass
            out.append(dict(
                state='TRACKER_EXPORT_UNAVAILABLE',
                hand_id=hand.name,
                dossier_id=hand.parent.parent.name,
                phase='sync',
                error=type(exc).__name__,
                reason=getattr(exc, 'code', type(exc).__name__),
            ))

    # Receipt-only initial reconciliation also resumes a sealed handoff.
    phase1_rows = recover_initial(d, service, allow_post_window_retry=False,
                                  service_deadline_mono=service_deadline_mono)

    # Pending native lock handoffs left by earlier processes.
    for request_file in sorted((d.root / 'dossiers').glob('*/hands/hand_*/tracking/request.json')):
        hand = request_file.parent.parent
        try:
            if (request_file.parent / 'link.json').exists() or _link_blocked(request_file.parent):
                continue
            expiry = load(hand / 'expected.json')['expiry_ms']
            if d.clock() < expiry:
                link_res = _link_deal_accept(d, hand, service, service_deadline_mono=service_deadline_mono,
                                             wait_lock_s=0.0)
                if isinstance(link_res, dict) and 'hand_id' not in link_res:
                    link_res = {**link_res, 'hand_id': hand.name,
                                'dossier_id': hand.parent.parent.name, 'phase': 'request'}
                out.append(link_res)
                with _short_writer(d):
                    _safe_summary(d, expiry)
        except (BlockingIOError, PermissionError):
            continue
        except (Blocked, OSError, ValueError, KeyError, TypeError) as exc:
            out.append(dict(
                state='LINK_UNVERIFIED',
                hand_id=hand.name,
                dossier_id=hand.parent.parent.name,
                phase='request',
                error=type(exc).__name__,
                reason=getattr(exc, 'code', type(exc).__name__),
            ))

    # Post-window initial dispatch uses the same frozen receipts and budget.
    post_rows = []
    if run_review:
        post_rows = recover_initial(
            d,
            service,
            llm_config=eff_cfg,
            allow_post_window_retry=True,
            service_deadline_mono=service_deadline_mono,
        )
    superseded_hands = {r.get('hand_id') for r in post_rows if isinstance(r, dict) and r.get('hand_id')}
    kept_phase1 = [
        r for r in phase1_rows
        if not (isinstance(r, dict) and r.get('hand_id') in superseded_hands)
    ]
    # Maintenance runs after current hand work and must not discard its results.
    archived = []
    for task in (
        lambda: archive_settled_live_executions(d, exec_status_path=exec_status_path, service=service),
        lambda: archive_hand_admission_rejects(d, exec_status_path=exec_status_path),
        lambda: archive_unentered_expired_trajectories(d, service, exec_status_path=exec_status_path) if live_mode else [],
    ):
        try:
            archived.extend(task())
        except (OSError, ValueError, KeyError, TypeError) as exc:
            archived.append(dict(state='ARCHIVE_UNAVAILABLE', reason=getattr(exc, 'code', type(exc).__name__)))
    return [*kept_phase1, *archived, *out, *post_rows]


_SYNC_OPEN_FAILED_STATES = {'LINK_UNVERIFIED', 'LOCK_BLOCKED', 'TRACKER_EXPORT_UNAVAILABLE', 'RECOVERY_PENDING'}
_SYNC_OPEN_FAILED_STATUSES = {
    'DEAL_BLOCKED', 'NO_EVIDENCE', 'LLM_NOT_CONFIGURED', 'DAILY_BUDGET_EXHAUSTED',
    'TIMEOUT', 'REQUEST_FAILED', 'PARSE_FAILED', 'LATE', 'REPLY_WINDOW_CLOSED', 'ERROR',
}


def classify_sync_open_batch(rows):
    """Classify sync-open batch outcomes into ALL_OK / DEGRADED / FAILED without hiding per-hand errors."""
    items = [r for r in (rows or []) if isinstance(r, dict)]
    failed = []
    for row in items:
        link_row = row.get('link') if isinstance(row.get('link'), dict) else {}
        link_state = link_row.get('state')
        is_fail = (
            row.get('state') in _SYNC_OPEN_FAILED_STATES
            or row.get('status') in _SYNC_OPEN_FAILED_STATUSES
            or (row.get('status') == 'AUTO_ATTEMPTED' and row.get('last_status') != 'VALID')
            or link_state in _SYNC_OPEN_FAILED_STATES
            or row.get('action') == 'RECOVERY_PENDING'
            or bool(row.get('error'))
        )
        if is_fail:
            failed.append(dict(
                hand_id=row.get('hand_id'),
                dossier_id=row.get('dossier_id'),
                phase=row.get('phase'),
                state=(
                    row.get('state')
                    or (link_state if link_state in _SYNC_OPEN_FAILED_STATES else None)
                    or (row.get('last_status') if row.get('status') == 'AUTO_ATTEMPTED' and row.get('last_status') != 'VALID' else None)
                    or row.get('status')
                    or row.get('action')
                ),
                reason=row.get('reason') or link_row.get('reason') or row.get('error'),
            ))
    total = len(items)
    failed_count = len(failed)
    ok_count = total - failed_count
    if failed_count == 0:
        batch_status = 'ALL_OK'
    elif ok_count > 0:
        batch_status = 'DEGRADED'
    else:
        batch_status = 'FAILED'
    return dict(
        batch_status=batch_status,
        total=total,
        ok_count=ok_count,
        failed_count=failed_count,
        failed_hands=failed,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', default='http://127.0.0.1:8895', help='private loopback workbench listener')
    sub = parser.add_subparsers(dest='command', required=True)
    warm = sub.add_parser('prewarm')
    warm.add_argument('--plan', type=Path, required=True)
    warm.add_argument('--archive', type=Path, required=True)
    warm.add_argument('--root', type=Path, default=None)
    warm.add_argument('--dry-run', action='store_true')
    deal = sub.add_parser('auto-deal')
    deal.add_argument('--root', type=Path, required=True)
    deal.add_argument('--plan', type=Path, required=True)
    deal.add_argument('--archive', type=Path, required=True)
    for name in ('link', 'sync'):
        command = sub.add_parser(name)
        command.add_argument('--root', type=Path, required=True)
        command.add_argument('--dossier', required=True)
        command.add_argument('--hand', required=True)
        if name == 'link':
            command.add_argument('--condition', type=Path)
        else:
            command.add_argument('--check-due', action='store_true')
            command.add_argument('--review', action='store_true')
            command.add_argument('--archive', type=Path)
            command.add_argument('--exec-status-path', type=Path, default=None)
            command.add_argument('--live-budget-path', type=Path, default=None)
    grid = sub.add_parser('check-open')
    grid.add_argument('--root', type=Path, required=True)
    grid.add_argument('--archive', type=Path, required=True)
    grid.add_argument('--exec-status-path', type=Path, default=None)
    follow = sub.add_parser('sync-open')
    follow.add_argument('--root', type=Path, required=True)
    follow.add_argument('--check-due', action='store_true')
    follow.add_argument('--review', action='store_true')
    follow.add_argument('--archive', type=Path)
    follow.add_argument('--exec-status-path', type=Path, default=None)
    follow.add_argument('--live-budget-path', type=Path, default=None)
    rec_sx = sub.add_parser('reconcile-shadow-exit')
    rec_sx.add_argument('--root', type=Path, required=True)
    rec_sx.add_argument('--dossier', required=True)
    rec_sx.add_argument('--hand', required=True)
    rec_sx.add_argument('--series-jsonl', type=Path)
    reval = sub.add_parser('revalidate-entry')
    reval.add_argument('--root', type=Path, required=True)
    reval.add_argument('--dossier', required=True)
    reval.add_argument('--hand', required=True)
    reval.add_argument('--archive', type=Path, default=None)
    reval.add_argument('--min-dte-ms', type=int, default=1_800_000)
    args = parser.parse_args(argv)
    if args.command in RETIRED_V22_COMMANDS and not _LEGACY_V21_EXECUTION_ALLOWED:
        parser.exit(2, f'V22_LEGACY_PATH_RETIRED: {args.command} is retired in V2.2\n')
    if args.command == 'check-open':
        rows = check_open(dossier.Dossiers(args.root), args.archive, exec_status_path=args.exec_status_path)
        print(dossier.encode(rows).decode('utf-8'), end='')
        if any(row['error'] not in (None, 'condition_checker_already_running') for row in rows):
            parser.exit(2, 'condition_checks_degraded\n')
        return
    try:
        try:
            service = local_service(args.url, os.environ.get('ASTRA_AI_SHADOW_LOCK_TOKEN'))
        except Blocked as error:
            def service(_action, _body, blocked=error):
                raise blocked
        if args.command == 'prewarm':
            out = prewarm(dossier.read(args.plan), args.archive, service, root=args.root, dry_run=args.dry_run)
        else:
            d = dossier.Dossiers(args.root)
            if args.command == 'auto-deal':
                out = auto_deal(d, dossier.read(args.plan), args.archive, service)
            elif args.command == 'reconcile-shadow-exit':
                hand = hand_path(args.root, args.dossier, args.hand)
                s_rows = dossier.rows(args.series_jsonl) if args.series_jsonl is not None else None
                out = reconcile_historical_shadow_exit(d, hand, service=service, series_rows=s_rows)
                with _short_writer(d):
                    d.summary(load(hand / 'expected.json')['expiry_ms'])
            elif args.command == 'revalidate-entry':
                hand = hand_path(args.root, args.dossier, args.hand)
                out = revalidate_entry(
                    d,
                    hand,
                    service,
                    archive_root=args.archive,
                    min_dte_ms=args.min_dte_ms,
                )
                if out.get('ok'):
                    with _short_writer(d):
                        d.summary(load(hand / 'expected.json')['expiry_ms'])
            elif args.command == 'sync-open':
                out = sync_open(
                    d,
                    service,
                    check_due=args.check_due and os.environ.get('ASTRA_PLAYER_SEPARATE_M1_CHECKS') != '1',
                    archive_root=args.archive,
                    run_review=args.review,
                    exec_status_path=args.exec_status_path,
                    live_budget_path=args.live_budget_path,
                )
            else:
                hand = hand_path(args.root, args.dossier, args.hand)
                out = (_link_with_fresh_quote(d, hand, service, dossier.read(args.condition) if args.condition else None)
                       if args.command == 'link'
                       else sync(d, hand, service, check_due=args.check_due,
                                 archive_root=args.archive, run_review=args.review,
                                 real_execution_context=_resolve_live_execution_context_for_hand(
                                     args.exec_status_path, hand.name, now_ms=d.clock()),
                                 live_budget_path=args.live_budget_path,
                                 live_mode=_is_live_production_mode(args.exec_status_path, now_ms=d.clock()),
                                 exec_status_path=args.exec_status_path))
                with _short_writer(d):
                    d.summary(load(hand / 'expected.json')['expiry_ms'])
        print(dossier.encode(out).decode('utf-8'), end='')
    except (OSError, ValueError, KeyError) as exc:
        code = getattr(exc, 'code', None)
        msg = str(code) if code else (f'{type(exc).__name__}: {exc}' if str(exc).strip() else type(exc).__name__)
        parser.exit(2, f'{msg}\n')
    if args.command == 'prewarm' and isinstance(out, dict):
        compat = out.get('plan_compatibility') if isinstance(out.get('plan_compatibility'), dict) else {}
        if compat.get('ok') is False:
            parser.exit(2, f"{compat.get('reason')}: {compat.get('detail') or ''}\n")
    if args.command == 'sync-open' and isinstance(out, list):
        batch = classify_sync_open_batch(out)
        if batch['batch_status'] != 'ALL_OK':
            import sys
            sys.stderr.write(json.dumps(batch, ensure_ascii=False) + '\n')
            parser.exit(2)
    if args.command == 'auto-deal' and any(row.get('status') in {
        'DEAL_BLOCKED', 'NO_EVIDENCE', 'LLM_NOT_CONFIGURED', 'DAILY_BUDGET_EXHAUSTED',
        'TIMEOUT', 'REQUEST_FAILED', 'PARSE_FAILED', 'LATE', 'REPLY_WINDOW_CLOSED',
    } or (row.get('status') == 'AUTO_ATTEMPTED' and row.get('last_status') != 'VALID')
      or (row.get('link') or {}).get('state') in {'LOCK_BLOCKED', 'LINK_UNVERIFIED'} for row in out):
        parser.exit(2)
    if isinstance(out, dict) and out.get('state') in {'LOCK_BLOCKED', 'LINK_UNVERIFIED', 'NO_TRACKING_REQUEST', 'REVALIDATE_REJECTED'}:
        parser.exit(2)


if __name__ == '__main__':
    main()

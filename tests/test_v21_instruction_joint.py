"""Exercise V2.1 from a real request and SSE receipt through the isolated execution chain."""

from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from types import SimpleNamespace

import pytest

from tools import astra_execution_coordinator_v1 as execution
from tools import astra_financial_instruction as instruction
from tools import astra_player_condition_v1 as condition
from tools import astra_player_dossier_v1 as dossier
from tools import astra_player_review_v1 as review
from tools import astra_player_tracking_v13 as tracking
from tests import test_p5_exec_unified_joint as joint
from tests.test_v21_local_reduction import (
    ARD_RESPONSIBILITY, ARD_REVIEW, CONDITIONS, COUNTER, RATIONALE, _accept, _call,
)


MODEL = "local-responses-fixture"
PLAN_FILE = "plan.daily_r16.v8_financial_instruction.json"


@pytest.fixture(autouse=True)
def _allow_legacy_v21_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools import astra_workbench_v20 as wb_mod

    monkeypatch.setattr(tracking, "_LEGACY_V21_EXECUTION_ALLOWED", True)
    monkeypatch.setattr(wb_mod, "_LEGACY_V21_EXECUTION_ALLOWED", True)


def _event(event):
    return b"data: " + json.dumps(event, ensure_ascii=False).encode("utf-8") + b"\n\n"


@contextmanager
def _responses_server(script):
    """Use HTTP/SSE and the real transport parser. Only the loopback provider is simulated."""
    posted = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            posted.append((self.path, body))
            wire = script(body)
            status, headers, events = (200, {}, wire) if isinstance(wire, list) else wire
            data = b"".join(_event(event) for event in events)
            try:
                self.send_response(status)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionError):
                pass  # Local timeout controls can close before the withheld response.

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", posted
        finally:
            server.shutdown()
            thread.join(timeout=5)


def _offered(body, side):
    choice = next(branch for branch in body["tools"][0]["parameters"]["properties"]["verdict"]["anyOf"]
                  if branch["properties"]["action"]["enum"] == ["Accept"])
    return next(value for value in choice["properties"]["candidate"]["enum"] if value.startswith(side + "-"))


def _response_event(kind, body, output=None):
    response = dict(id="resp_joint_fixture", object="response", model=body["model"],
                    status="in_progress", output=output or [], error=None, incomplete_details=None)
    if kind == "response.completed":
        response["status"] = "completed"
    elif kind == "response.incomplete":
        response["status"] = "incomplete"
        response["incomplete_details"] = {"reason": "max_output_tokens"}
    return {"type": kind, "response": response}


def _done(item, index):
    return {"type": "response.output_item.done", "output_index": index, "item": item}


def _script(body, side="put", *, rule="new_entry", ard=False, case="equivalent"):
    selected = _offered(body, side)
    dependence = dict(depends=ard)
    if ard:
        dependence.update(responsibility=ARD_RESPONSIBILITY, review_on=ARD_REVIEW)
    terms = _accept(selected, m1=rule, ard=dependence)
    first = _call({"verdict": terms})
    prose = {"type": "message", "id": "msg_free", "status": "completed", "role": "assistant",
             "content": [{"type": "output_text", "text": "分析备选侧。这里无选边权限。", "annotations": []}]}
    created = _response_event("response.created", body)
    second = _call({"verdict": dict(terms, rationale="补充认知说明，责任条款保持。")}, 2)
    if case == "equivalent":
        # A repeated notification and out-of-order notifications are allowed. The
        # terminal inventory and each completed authoritative item must still agree.
        output = [first, prose, second]
        return [created, _done(second, 2), _done(first, 0), _done(first, 0),
                _response_event("response.completed", body, output)]
    if case == "conflict":
        second = _call({"verdict": dict(terms, m1="entry_not_returned")}, 2)
        return [created, _done(first, 0), _done(second, 1),
                _response_event("response.completed", body, [first, second])]
    if case == "dropped_completed":
        return [created, _done(first, 0), _done(second, 1),
                _response_event("response.completed", body, [first])]
    if case == "dropped_pending":
        pending = {**second, "status": "in_progress", "arguments": ""}
        added = {"type": "response.output_item.added", "output_index": 1, "item": pending}
        return [created, _done(first, 0), added, _response_event("response.incomplete", body, [first])]
    if case == "truncated":
        unfinished = {**first, "status": "in_progress", "arguments": '{"verdict":'}
        return [created, _response_event("response.incomplete", body, [unfinished])]
    if case == "invalid_args":
        malformed = _call({"verdict": dict(terms, m1={"type": "new_entry"})})
        return [created, _done(malformed, 0), _response_event("response.completed", body, [malformed])]
    if case == "reject":
        reject = _call({"verdict": {"action": "Reject", "rationale": RATIONALE}})
        return [created, _done(reject, 0), _response_event("response.completed", body, [reject])]
    if case == "wrong_response_id":
        terminal = _response_event("response.completed", body, [first])
        terminal["response"]["id"] = "resp_different"
        return [created, _done(first, 0), terminal]
    if case == "eof":
        return [created, _done(first, 0)]
    raise AssertionError(case)


@pytest.fixture
def run_board(tmp_path, monkeypatch):
    slot, _, spot, _, _ = joint.p5_e2e._nov26_27nov26_chain()
    now = [slot + 2 * joint.M]
    wb, archive, root, _, _, expiry, _, sync_market = joint.p5_e2e._setup_nov26_workbench_and_archive(
        tmp_path, monkeypatch, clock=now,
    )
    sync_market()
    wb.refresh(now_ms=now[0], record_daily=False)
    plan = dossier.read(joint.ROOT / "deploy/player_dossier" / PLAN_FILE)
    plan = dict(plan, effective_at_ms=slot, plan_id="typed-instruction-isolated@1")
    assert plan["verdict_interface"] == instruction.INTERFACE
    prompt_file = tmp_path / "cognitive_prompt.json"
    monkeypatch.setattr(review, "ACTIVE_INITIAL_PROMPT", prompt_file)
    for name in ("ASTRA_PLAYER_USAGE_LEDGER", "ASTRA_WORKBENCH_USAGE_LEDGER"):
        monkeypatch.delenv(name, raising=False)

    def set_prompt(version, content):
        prompt_file.write_text(json.dumps({"prompt_version": version, "system_prompt": content},
                                         ensure_ascii=False), encoding="utf-8")

    set_prompt("v21-isolated-prompt@1", "比较实际市场事实。认知说明由你决定写法。")
    d = dossier.Dossiers(root, clock=lambda: now[0], require_reply_provenance=True)
    return wb, archive, d, plan, now, expiry, spot, set_prompt


def _llm_config(endpoint):
    return {"api_key": "local-only", "model": MODEL, "reasoning_effort": "high",
            "stream": True, "endpoint": endpoint, "timeout_s": 5, "fallback_enabled": False}


@pytest.mark.parametrize(("side", "rule", "ard", "failure_point"), [
    ("put", "new_entry", False, "before_bundle"),
    ("call", "entry_not_returned", True, "before_projection"),
])
def test_typed_restart_preserves_the_formal_receipt_and_reaches_tp_managed(
    run_board, tmp_path, monkeypatch, side, rule, ard, failure_point,
):
    wb, archive, d, plan, now, expiry, spot, set_prompt = run_board
    sent_prompt = f"独立认知版本 {side}。\n说明可以自由组织，保持金融责任判断。"
    sent_version = f"v21-rotated-{side}@9"
    set_prompt(sent_version, sent_prompt)
    reducer = instruction.reduce_response
    parsed = []

    def count_reduction(*args, **kwargs):
        parsed.append(1)
        return reducer(*args, **kwargs)

    def forbidden_parser(*_args, **_kwargs):
        pytest.fail("the old semantic parser must never interpret a typed receipt")

    monkeypatch.setattr(instruction, "reduce_response", count_reduction)
    for name in ("parse_initial_reply", "financial_verdict", "bind_financial_plan"):
        monkeypatch.setattr(review, name, forbidden_parser)
    with joint.serving(wb) as url, _responses_server(
        lambda body: _script(body, side=side, rule=rule, ard=ard)
    ) as (endpoint, posted):
        cfg = _llm_config(endpoint)
        service = joint.post(url, wb)
        with monkeypatch.context() as crash:
            if failure_point == "before_bundle":
                publish = dossier.publish

                def interrupted(folder, files):
                    if folder.parent.name == "responses":
                        raise OSError("test crash before response bundle")
                    return publish(folder, files)

                crash.setattr(dossier, "publish", interrupted)
            else:
                write = dossier.write

                def interrupted(path, data, *args, **kwargs):
                    if path.name == "decision.json":
                        raise OSError("test crash before decision projection")
                    return write(path, data, *args, **kwargs)

                crash.setattr(dossier, "write", interrupted)
            started, = tracking.auto_deal(d, plan, archive, service, llm_config=cfg)
        assert started["status"] == "DEAL_BLOCKED" and "test crash" in started["reason"], started
        hand = d.path(expiry) / "hands" / started["hand_id"]
        path, wire_request = posted[0]
        assert path == "/v1/responses"
        assert wire_request["instructions"] == sent_prompt
        assert wire_request["reasoning"] == {"effort": "high"}
        assert wire_request["tool_choice"] == {"type": "function", "name": "deliver_verdict"}
        assert len(posted) == 1 and parsed == [1]
        assert not (hand / "decision.json").exists()
        pending, = (hand / "api_calls").iterdir()
        receipt = dossier.read(pending / "reply.json")
        archived_raw = receipt["text"].encode("utf-8")
        sent_bytes = (pending / "provider_request.json").read_bytes()
        assert json.loads(sent_bytes) == wire_request
        assert hashlib.sha256(sent_bytes).hexdigest() == receipt["request_body_sha256"]
        if failure_point == "before_bundle":
            assert not dossier.attempts(hand)
        else:
            assert len(dossier.attempts(hand)) == 1
        set_prompt("v21-cognitive-replaced@10", "晚于同一请求的认知变更。不能改写归档。")

        new_d = dossier.Dossiers(d.root, clock=lambda: now[0], require_reply_provenance=True)
        recovered, = tracking.recover_initial(new_d, service)
        assert recovered["decision"] == "Accept", recovered
        link = recovered["link"]
        assert link["state"] == "SHADOW_LOCK_CREATED", link
        assert tracking.recover_initial(new_d, service) == []
        assert len(posted) == 1
        assert len(parsed) == (2 if failure_point == "before_bundle" else 1)
        assert len(dossier.attempts(hand)) == 1

        # A second deal call must use the committed projection and never reinterpret it.
        monkeypatch.setattr(instruction, "reduce_response", forbidden_parser)
        second = tracking._deal_hand(new_d, hand, service, tracking._llm_settings(cfg))
        assert second["status"] == "ALREADY_DECIDED" and len(posted) == 1

    proof, lock_request = tracking.request_proof(hand)
    bundle = hand / "responses" / proof["decision"]["attempt_id"]
    request = dossier.read(bundle / "request.json")
    assert request["prompt_version"] == sent_version and request["messages"][0]["content"] == sent_prompt
    assert instruction.request_body(request) == wire_request
    assert request["provider_body_sha256"] == hashlib.sha256(sent_bytes).hexdigest()
    assert (pending / "provider_request.json").read_bytes() == sent_bytes
    assert (bundle / "response.raw").read_bytes() == archived_raw
    assert (bundle / "response.full.raw").read_bytes() == archived_raw
    monkeypatch.setattr(instruction, "request_body", forbidden_parser)
    monkeypatch.setattr(review, "_initial_user_content", forbidden_parser)

    episode = d.path(expiry) / "episodes" / link["origin"]["dossier_episode_id"]
    frozen = dossier.read(episode / "condition.json")
    assert proof["decision"]["judgment"]["side"] == side
    assert proof["decision"]["judgment"][side + "_counter"] == COUNTER
    assert lock_request["condition"]["accepted_conditions"] == frozen["accepted_conditions"] == CONDITIONS
    assert frozen["invalidation"] == rule and frozen["check_clock"]["interval_ms"] == 300_000
    assert frozen["confirmation_excerpt"] == condition.canonical_confirmation_text(frozen["contract"], rule)
    if ard:
        assert frozen["ard_basis"]["responsibility_meaning"] == ARD_RESPONSIBILITY
        assert frozen["ard_basis"]["review_on"] == ARD_REVIEW
    else:
        assert "ard_basis" not in frozen

    contract = frozen["contract"]
    if side == "put":
        # The condition must agree with the receipt/T0 even if both episode files
        # are internally consistent. Only these two temporary fixture files change.
        condition_path = episode / "condition.json"
        meta_path = episode / "episode.json"
        condition_bytes, meta_bytes = condition_path.read_bytes(), meta_path.read_bytes()
        changed = dossier.encode(dict(frozen, accepted_conditions="Unauthorised amendment."))
        condition_path.write_bytes(changed)
        meta_path.write_bytes(dossier.encode(dict(json.loads(meta_bytes), frozen_condition_sha256=dossier.sha(changed))))
        denied_venue = joint._new_venue_from_p5_contract(contract, now_ms=now[0], spot_usd=spot)
        denied_store, _, denied = joint._new_armed_coord(
            tmp_path / "deny-modified", denied_venue, new_d.root, qty_btc="0.1", slice_btc="0.1",
        )
        try:
            rejected = execution.read_hand_p5_state(
                new_d.root, dossier_id=hand.parent.parent.name, hand_id=hand.name, p5_episode_id=episode.name,
            )
            assert rejected is not None and not rejected.facts_readable
            assert "sealed responsibility" in rejected.read_error
            joint.exec_p2._drive(denied, denied_venue, contract["short_instrument"], contract["long_instrument"],
                                 n=4, dt_ms=50)
            assert denied_store.get_latest_episode() is None
            assert not joint._venue_pos_map(denied_venue)
        finally:
            denied_store.close()
            condition_path.write_bytes(condition_bytes)
            meta_path.write_bytes(meta_bytes)
    venue = joint._new_venue_from_p5_contract(contract, now_ms=now[0], spot_usd=spot)
    store, _, coordinator = joint._new_armed_coord(tmp_path / "exec", venue, new_d.root, qty_btc="0.1", slice_btc="0.1")
    try:
        short, long = contract["short_instrument"], contract["long_instrument"]
        joint.exec_p2._drive(coordinator, venue, short, long, n=4, dt_ms=50)
        active = store.get_latest_episode()
        assert active is not None and active.phase == joint.contracts.LifecyclePhase.TP_MANAGED, coordinator._last_reject_reason
        assert joint._venue_pos_map(venue) == {short: joint.D("-0.1"), long: joint.D("0.1")}
    finally:
        store.close()


@pytest.mark.parametrize("case", ["conflict", "dropped_completed", "dropped_pending", "wrong_response_id", "eof"])
def test_ambiguous_or_missing_terminal_authority_never_locks_or_resends(run_board, case):
    wb, archive, d, plan, now, expiry, _, _ = run_board
    with joint.serving(wb) as url, _responses_server(
        lambda body: _script(body, case=case)
    ) as (endpoint, posted):
        cfg = _llm_config(endpoint)
        service = joint.post(url, wb)
        result, = tracking.auto_deal(d, plan, archive, service, llm_config=cfg)
        assert result["status"] in {"PARSE_FAILED", "REQUEST_FAILED"}, result
        hand = d.path(expiry) / "hands" / result["hand_id"]
        attempt, = [dossier.read(path) for path in dossier.attempts(hand)]
        if case == "conflict":
            assert attempt["error_code"] == "CONFLICTING_FINANCIAL_INSTRUCTIONS"
        elif case == "eof":
            assert attempt["configuration"]["delivery_state"] == "DELIVERY_UNKNOWN"
        else:
            assert attempt.get("error_code") == "DELIVERY_PROTOCOL_ERROR", attempt
        assert not (hand / "decision.json").exists()
        assert not (hand / "tracking" / "request.json").exists()
        assert not (hand / "tracking" / "link.json").exists()
        now[0] += 5_000
        tracking._deal_hand(d, hand, service, tracking._llm_settings(cfg))
        assert len(posted) == 1




def test_manual_response_cannot_bypass_typed_transport_provenance(run_board):
    wb, archive, d, plan, now, expiry, _, _ = run_board
    with joint.serving(wb) as url, _responses_server(lambda body: _script(body, case="eof")) as (endpoint, posted):
        result, = tracking.auto_deal(d, plan, archive, joint.post(url, wb), llm_config=_llm_config(endpoint))
        assert result["status"] == "REQUEST_FAILED", result
        hand = d.path(expiry) / "hands" / result["hand_id"]
        hand_input = (hand / "evidence" / "input.md").read_bytes()
        attempt_id = "manual_fixture_receipt"
        req = review.build_initial_request_payload(
            hand_input.decode("utf-8"), contract_pair=dossier.hand_contract_pair(hand), model=MODEL,
            verdict_interface=plan["verdict_interface"], endpoint=endpoint, stream=True, reasoning_effort="high",
            packet_hash=dossier.sha(hand_input), requested_at_ms=now[0],
            metadata={"initial_context": {
                "dossier_id": hand.parent.parent.name, "hand_id": hand.name, "attempt_id": attempt_id,
            }},
        )
        terminal = _script(instruction.request_body(req))[-1]
        raw = json.dumps(terminal, ensure_ascii=False).encode("utf-8")
        result = d.respond(
            hand, attempt_id, "RECEIVED", raw, request_payload=req, full_raw=raw, model=MODEL,
            requested=now[0], decided=now[0], channel="MANUAL_IMPORT",
        )
        assert result["status"] == "PARSE_FAILED" and "typed receipt" in result["error"]
        assert not (hand / "decision.json").exists()
        assert not (hand / "tracking" / "request.json").exists()
        assert len(posted) == 1



@pytest.mark.parametrize(("case", "first_status", "code", "delivery", "retry"), [
    ("429", "REQUEST_FAILED", None, "PROVIDER_REJECTED", True),
    ("503", "REQUEST_FAILED", None, "PROVIDER_UNAVAILABLE", True),
    ("truncated", "PARSE_FAILED", "OUTPUT_TRUNCATED", "RECEIVED", True),
    ("local_timeout", "TIMEOUT", None, "DELIVERY_UNKNOWN", True),
    ("eof_without_instruction", "REQUEST_FAILED", "DELIVERY_UNKNOWN", "DELIVERY_UNKNOWN", True),
    ("no_instruction", "PARSE_FAILED", "MISSING_FINANCIAL_INSTRUCTION", "RECEIVED", True),
    ("invalid_args", "PARSE_FAILED", "DELIVERY_PROTOCOL_ERROR", "RECEIVED", False),
])
def test_typed_retry_depends_on_locally_received_instruction(
    run_board, case, first_status, code, delivery, retry,
):
    wb, archive, d, plan, now, expiry, _, _ = run_board
    received = []
    release_withheld_response = threading.Event()

    def script(body):
        received.append(body)
        if len(received) > 1:
            return _script(body, case="reject")
        if case in {"429", "503"}:
            return int(case), {"Retry-After": "7"}, []
        if case == "local_timeout":
            release_withheld_response.wait(5)
            return _script(body, case="reject")
        if case == "no_instruction":
            return [_response_event("response.created", body), _response_event("response.completed", body)]
        if case == "eof_without_instruction":
            return [_response_event("response.created", body)]
        return _script(body, case=case)

    with joint.serving(wb) as url, _responses_server(script) as (endpoint, posted):
        cfg = dict(_llm_config(endpoint), max_initial_attempts=2)
        if case == "local_timeout":
            cfg["timeout_s"] = 0.2
        service = joint.post(url, wb)
        try:
            first, = tracking.auto_deal(d, plan, archive, service, llm_config=cfg)
        finally:
            release_withheld_response.set()
        inline_retry = case in {"truncated", "local_timeout", "no_instruction", "eof_without_instruction"}
        assert first["status"] == ("VALID" if inline_retry else first_status), first
        hand = d.path(expiry) / "hands" / first["hand_id"]
        attempt, *other_attempts = [dossier.read(path) for path in dossier.attempts(hand)]
        assert attempt["status"] == first_status
        assert attempt.get("error_code") == code
        assert attempt["configuration"]["delivery_state"] == delivery
        if inline_retry:
            assert len(other_attempts) == 1 and first["decision"] == "Reject"
            assert dict(received[1], user=received[0]["user"]) == received[0]
            assert received[1]["user"] != received[0]["user"]
            assert tracking._deal_hand(d, hand, service, tracking._llm_settings(cfg))["status"] == "ALREADY_DECIDED"
            assert len(posted) == 2 and not (hand / "tracking" / "request.json").exists()
            return
        assert not (hand / "decision.json").exists() and len(posted) == 1
        if case in {"429", "503"}:
            assert attempt["configuration"]["retry_after_s"] == 7
            now[0] += 6_000
            tracking._deal_hand(d, hand, service, tracking._llm_settings(cfg))
            assert len(posted) == 1
            now[0] += 1_000
        else:
            now[0] += 7_000
        outcome = tracking._deal_hand(d, hand, service, tracking._llm_settings(cfg))
        if retry:
            assert outcome["status"] == "VALID" and outcome["decision"] == "Reject"
            assert received[0]["user"] != received[1]["user"]
            assert len(posted) == 2
        else:
            assert len(posted) == 1
            assert not (hand / "decision.json").exists()
        tracking._deal_hand(d, hand, service, tracking._llm_settings(cfg))
        assert len(posted) == (2 if retry else 1)
        assert not (hand / "tracking" / "request.json").exists()
        assert not (hand / "tracking" / "link.json").exists()



@pytest.mark.parametrize(("observed_action", "terminal_action"), [
    ("Reject", "Accept"), ("Accept", "Reject"), ("Accept", "Accept"),
])
def test_sse_finalized_arguments_are_bound_to_terminal_without_item_done(run_board, observed_action, terminal_action):
    wb, archive, d, plan, _, expiry, _, _ = run_board

    def script(body):
        accept = _accept(_offered(body, "put"))
        reject = {"action": "Reject", "rationale": RATIONALE}
        values = {"Accept": accept, "Reject": reject}
        observed = _call({"verdict": values[observed_action]})
        terminal = _call({"verdict": values[terminal_action]})
        return [
            _response_event("response.created", body),
            {"type": "response.function_call_arguments.done", "item_id": observed["id"],
             "output_index": 0, "arguments": observed["arguments"]},
            _response_event("response.completed", body, [terminal]),
        ]

    with joint.serving(wb) as url, _responses_server(script) as (endpoint, posted):
        service = joint.post(url, wb)
        cfg = _llm_config(endpoint)
        result, = tracking.auto_deal(d, plan, archive, service, llm_config=cfg)
        hand = d.path(expiry) / "hands" / result["hand_id"]
        attempt, = [dossier.read(path) for path in dossier.attempts(hand)]
        assert len(posted) == 1
        if observed_action == terminal_action:
            assert result["status"] == "VALID" and result["decision"] == "Accept", result
            assert result["link"]["state"] == "SHADOW_LOCK_CREATED"
            assert tracking.request_proof(hand)[0]["decision"]["judgment"]["side"] == "put"
        else:
            assert attempt["error_code"] == "DELIVERY_PROTOCOL_ERROR", attempt
            assert "finalized function arguments" in attempt["error"]
            assert not (hand / "decision.json").exists()
            assert not (hand / "tracking" / "request.json").exists()
            tracking._deal_hand(d, hand, service, tracking._llm_settings(cfg))
            assert len(posted) == 1



@pytest.mark.parametrize("dispatched", [False, True])
def test_typed_input_export_distinguishes_reconstruction_and_exact_dispatch(run_board, monkeypatch, dispatched):
    wb, archive, d, plan, _, _, _, set_prompt = run_board
    slot = plan["effective_at_ms"]
    revision, sent_prompt = review.active_initial_prompt()
    def pause_before_dispatch(_d, hand, *_args, **_kwargs):
        return {"hand_id": hand.name, "status": "NOT_DISPATCHED"}

    with monkeypatch.context() as paused:
        paused.setattr(tracking, "_deal_hand", pause_before_dispatch)
        with joint.serving(wb) as url:
            preparation, = tracking.auto_deal(d, plan, archive, joint.post(url, wb))
    hand = d.path(slot + plan["expiry_offset_ms"]) / "hands" / preparation["hand_id"]
    assert (hand / "evidence" / "input.md").is_file()
    assert not (hand / "api_calls").exists()
    archived_request = None

    if dispatched:
        def interrupt(*_args, **_kwargs):
            raise OSError("test stop before response persistence")

        monkeypatch.setattr(tracking, "_record_initial_reply", interrupt)
        with joint.serving(wb) as url, _responses_server(lambda body: _script(body, case="reject")) as (endpoint, posted):
            result, = tracking.auto_deal(d, plan, archive, joint.post(url, wb), llm_config=_llm_config(endpoint))
            assert result["status"] == "DEAL_BLOCKED" and "test stop" in result["reason"], result
            assert len(posted) == 1 and posted[0][1]["instructions"] == sent_prompt
        req_path, = (hand / "api_calls").glob("*/request.json")
        archived_request = dossier.read(req_path)
        assert not dossier.attempts(hand)
        assert not (hand / "decision.json").exists()
        set_prompt("v21-editor-only@2", "新的认知文本不得替换已经发送的请求。")

    def snapshot():
        return {path.relative_to(hand): (path.read_bytes(), path.stat().st_mtime_ns)
                for path in hand.rglob("*") if path.is_file()}

    before = snapshot()
    export = tracking.export_model_input(hand)
    assert snapshot() == before
    request = export["request"]
    assert request["prompt_version"] == revision
    assert request["messages"][0]["content"] == sent_prompt
    assert request["verdict_interface"] == instruction.INTERFACE
    if dispatched:
        assert export["fidelity"] == "EXACT" and export["fidelity_reason"] is None
        assert request == archived_request
    else:
        assert export["fidelity"] == "RECONSTRUCTED" and export["fidelity_reason"]
        assert "provider_body_sha256" not in request
        assert not (hand / "api_calls").exists()


@pytest.mark.parametrize("remaining_ms", [120_000, 10_000])
def test_december5_transient_quote_can_recover_only_within_original_live_window(run_board, monkeypatch, remaining_ms):
    wb, archive, d, plan, now, expiry, _, _ = run_board
    refreshes = []
    real_time = tracking.time
    market_ready = now[0] + (100_000 if remaining_ms > 15_000 else 181_000)

    def simulated_sleep(seconds):
        now[0] += int(seconds * 1000)

    monkeypatch.setattr(tracking, "time", SimpleNamespace(
        monotonic=real_time.monotonic, time=real_time.time, sleep=simulated_sleep,
    ))
    with joint.serving(wb) as url, _responses_server(lambda body: _script(body)) as (endpoint, posted):
        official = joint.post(url, wb)

        def service(action, body):
            if action == "refresh_quote":
                refreshes.append(now[0])
                if len(refreshes) == 1:
                    now[0] += 180_000 - remaining_ms
                if now[0] < market_ready:
                    return {"state": "QUOTE_UNAVAILABLE", "error": "tracking_quote_stale_or_unsynced"}
            if action == "lock" and now[0] < market_ready:
                raise tracking.Blocked("tracking_quote_stale_or_unsynced")
            return official(action, body)

        result, = tracking.auto_deal(d, plan, archive, service, llm_config=_llm_config(endpoint))
    assert len(posted) == 1
    hand = d.path(expiry) / "hands" / result["hand_id"]
    decision = dossier.read(hand / "decision.json")
    assert decision["judgment"]["action"] == "Accept"
    pending = dossier.read(hand / "tracking" / "pending_lock.json")
    assert len(pending["attempts"]) >= 2
    assert max(refreshes) < decision["decided_at_ms"] + 180_000
    if remaining_ms > 15_000:
        link = dossier.read(hand / "tracking" / "link.json")
        assert link["t0"]["locked_at_ms"] - decision["decided_at_ms"] < 180_000
        assert link["lock_mode"] == "DELAYED_LOCK"
    else:
        assert not (hand / "tracking" / "link.json").exists()

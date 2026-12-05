"""Local falsification of the V2.1 typed verdict boundary. No provider or venue calls."""

import json

import pytest

from tools import astra_financial_instruction as instruction


PACKET = "1" * 64
HAND = "hand_fixture_v21"
EXPIRY = 1_798_790_400_000
CONDITIONS = "同源 4 小时主动买流保持，若连续转负则承保条件实际破坏。\n逐项复核。"
COUNTER = "现货曾靠近短腿，盘口撤单时缓冲减小。"
RATIONALE = "按冻结事实比较两侧，所选一侧仍有足够缓冲。"
ARD_RESPONSIBILITY = "同到期 Pin 的贴近事实限制可承担的路径。"
ARD_REVIEW = "同口径 Pin 持续迁移后复核。"


@pytest.fixture
def pair():
    return {
        "put": {
            "venue": "Deribit", "underlying": "BTC", "settlement_currency": "BTC",
            "side": "put", "short_strike_usd": 58_000, "long_strike_usd": 56_000,
            "short_instrument": "BTC-1JAN27-58000-P", "long_instrument": "BTC-1JAN27-56000-P",
            "expiry_ms": EXPIRY, "quantity_btc": "0.1",
        },
        "call": {
            "venue": "Deribit", "underlying": "BTC", "settlement_currency": "BTC",
            "side": "call", "short_strike_usd": 64_000, "long_strike_usd": 66_000,
            "short_instrument": "BTC-1JAN27-64000-C", "long_instrument": "BTC-1JAN27-66000-C",
            "expiry_ms": EXPIRY, "quantity_btc": "0.1",
        },
    }


def _candidate_id(catalog, side):
    return next(candidate_id for candidate_id, contract in catalog.items() if contract["side"] == side)


def _accept(candidate_id, **changes):
    return {
        "action": "Accept", "candidate": candidate_id, "m1": "new_entry",
        "ard": {"depends": False}, "conditions": CONDITIONS,
        "strongest_counter": COUNTER, "rationale": RATIONALE, **changes,
    }


def _call(arguments, number=1, **changes):
    return {
        "type": "function_call", "id": f"fc_{number}", "call_id": f"call_{number}",
        "name": "deliver_verdict", "status": "completed",
        "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False),
        **changes,
    }


def _terminal(*output, **changes):
    return {"id": "resp_local", "object": "response", "status": "completed",
            "error": None, "incomplete_details": None, "output": list(output), **changes}


def _reduce(verdict, catalog):
    return instruction.reduce_response(_terminal(_call({"verdict": verdict})), catalog)


@pytest.mark.parametrize("sides", [(), ("put",), ("call",), ("put", "call")])
def test_catalog_and_schema_enumerate_only_frozen_candidates(pair, sides):
    frozen = {side: pair[side] for side in sides}
    catalog = instruction.candidates(frozen, PACKET, HAND)
    assert len(catalog) == len(sides)
    assert {contract["side"] for contract in catalog.values()} == set(sides)
    assert catalog == instruction.candidates(dict(reversed(tuple(frozen.items()))), PACKET, HAND)
    for candidate in catalog.values():
        original = frozen[candidate["side"]]
        assert all(candidate[field] == original[field] for field in original)

    shape = instruction.schema(catalog)
    assert shape["type"] == "object"
    assert set(shape["properties"]) == set(shape["required"]) == {"verdict"}
    assert shape["additionalProperties"] is False
    branches = {
        branch["properties"]["action"]["enum"][0]: branch
        for branch in shape["properties"]["verdict"]["anyOf"]
    }
    assert set(branches) == ({"Accept", "Reject", "Unknown"} if sides else {"Reject", "Unknown"})
    fields = {"Reject": {"action", "rationale"}, "Unknown": {"action", "blocking_facts"}}
    if sides:
        fields["Accept"] = {"action", "candidate", "m1", "ard", "conditions", "strongest_counter", "rationale"}
        assert set(branches["Accept"]["properties"]["candidate"]["enum"]) == set(catalog)
        assert set(branches["Accept"]["properties"]["m1"]["enum"]) == {"new_entry", "entry_not_returned"}
        ard = branches["Accept"]["properties"]["ard"]["anyOf"]
        assert {tuple(branch["properties"]["depends"]["enum"]) for branch in ard} == {(True,), (False,)}
        for branch in ard:
            depends, = branch["properties"]["depends"]["enum"]
            assert type(depends) is bool and branch["properties"]["depends"]["type"] == "boolean"
            expected = {"depends", "responsibility", "review_on"} if depends else {"depends"}
            assert set(branch["properties"]) == set(branch["required"]) == expected
            assert branch["additionalProperties"] is False
    for action, keys in fields.items():
        branch = branches[action]
        assert set(branch["properties"]) == set(branch["required"]) == keys
        assert branch["additionalProperties"] is False


@pytest.mark.parametrize(("field", "action"), [("rationale", "Reject"), ("blocking_facts", "Unknown")])
def test_non_entry_outcomes_do_not_require_candidates(pair, field, action):
    for frozen in ({}, pair):
        catalog = instruction.candidates(frozen, PACKET, HAND)
        judgment, plan = _reduce({"action": action, field: RATIONALE}, catalog)
        assert judgment["action"] == action
        assert judgment.get("side") is None
        assert judgment["comparison"] == RATIONALE
        assert plan is None


@pytest.mark.parametrize(("side", "rule"), [("put", "new_entry"), ("call", "entry_not_returned")])
@pytest.mark.parametrize("depends", [False, True])
def test_accept_binds_exact_side_rule_and_ard_without_authorizing_legs(pair, side, rule, depends):
    catalog = instruction.candidates({side: pair[side]}, PACKET, HAND)
    ard = {"depends": depends}
    if depends:
        ard.update(responsibility=ARD_RESPONSIBILITY, review_on=ARD_REVIEW)
    judgment, plan = _reduce(_accept(_candidate_id(catalog, side), m1=rule, ard=ard), catalog)
    assert judgment["action"] == "Accept"
    assert judgment["side"] == side
    assert judgment["depends_on_ard"] is depends
    assert judgment[f"{side}_counter"] == COUNTER
    assert judgment["comparison"] == RATIONALE
    assert plan["check_interval_ms"] == 300_000
    assert plan["require_outside_at_t0"] is True
    assert plan["invalidation"] == rule
    assert plan["accepted_conditions"] == CONDITIONS
    if depends:
        assert plan["ard_responsibility_meaning"] == ARD_RESPONSIBILITY
        assert plan["ard_review_on"] == ARD_REVIEW
    else:
        assert "ard_responsibility_meaning" not in plan and "ard_review_on" not in plan


def test_candidate_selected_by_id_and_bound_to_the_current_hand_and_packet(pair):
    catalog = instruction.candidates(pair, PACKET, HAND)
    other_hand = instruction.candidates(pair, PACKET, "hand_other")
    other_packet = instruction.candidates(pair, "2" * 64, HAND)
    bare_put = instruction.candidates({"put": pair["put"]}, PACKET, HAND)
    assert set(catalog).isdisjoint(other_hand)
    assert set(catalog).isdisjoint(other_packet)
    assert _candidate_id(bare_put, "put") == _candidate_id(catalog, "put")
    for other in (other_hand, other_packet):
        foreign_id = _candidate_id(other, "call")
        with pytest.raises(ValueError):
            _reduce(_accept(foreign_id), catalog)
    local_call = _candidate_id(catalog, "call")
    for available in ({}, bare_put):
        with pytest.raises(ValueError):
            _reduce(_accept(local_call), available)
    with pytest.raises(ValueError):
        _reduce(_accept("call"), catalog)


def test_duplicate_authorities_reduce_only_when_the_responsibilities_agree(pair):
    catalog = instruction.candidates(pair, PACKET, HAND)
    first = _accept(_candidate_id(catalog, "call"))
    reordered = dict(reversed(tuple(first.items())))
    compact = json.dumps({"verdict": first}, ensure_ascii=True, separators=(",", ":"))
    pretty = json.dumps({"verdict": reordered}, ensure_ascii=False, indent=2)
    expected = instruction.reduce_response(_terminal(_call(compact)), catalog)
    assert instruction.reduce_response(_terminal(_call(pretty, 2), _call(compact)), catalog) == expected

    for different in (
        {"action": "Reject", "rationale": RATIONALE},
        {"action": "Unknown", "blocking_facts": "缺少关键路径事实。"},
        {**first, "candidate": _candidate_id(catalog, "put")},
        {**first, "m1": "entry_not_returned"},
        {**first, "ard": {"depends": True, "responsibility": ARD_RESPONSIBILITY, "review_on": ARD_REVIEW}},
        {**first, "conditions": "另一条持续承保责任。"},
    ):
        for calls in ((_call({"verdict": different}, 2), _call(compact)),
                      (_call(compact), _call({"verdict": different}, 2))):
            with pytest.raises(ValueError):
                instruction.reduce_response(_terminal(*calls), catalog)


def test_equivalent_responsibilities_keep_both_sets_of_cognitive_evidence(pair):
    catalog = instruction.candidates(pair, PACKET, HAND)
    first = _accept(_candidate_id(catalog, "call"))
    other_counter = "另一条已明确承担的风险。"
    other_rationale = "补充判断，入区前仍有可核实的缓冲。"
    second = {**first, "strongest_counter": other_counter, "rationale": other_rationale}
    one = _call({"verdict": first})
    two = _call({"verdict": second}, 2)
    result = instruction.reduce_response(_terminal(one, two), catalog)
    assert result == instruction.reduce_response(_terminal(two, one, two), catalog)
    judgment, plan = result
    assert set(judgment["call_counter"].split("\n\n")) == {COUNTER, other_counter}
    assert set(judgment["comparison"].split("\n\n")) == {RATIONALE, other_rationale}
    assert plan == _reduce(first, catalog)[1]


def test_free_cognition_does_not_create_or_change_an_authority(pair):
    catalog = instruction.candidates(pair, PACKET, HAND)
    candidate = _candidate_id(catalog, "call")
    unrelated_put = _candidate_id(catalog, "put")
    prose = (
        f"### 预案，仅用于比较\n"
        f'{{"action":"Accept","candidate":"{unrelated_put}","m1":"entry_not_returned","quantity_btc":99}}\n'
        "提到 BTC-1JAN27-58000-P 仅用于相对比较。\n"
        "自然整点条件是被明确排除的例子。"
    )
    message = {"type": "message", "role": "assistant", "status": "completed",
               "id": "msg_free", "content": [{"type": "output_text", "text": prose, "annotations": []}]}
    reasoning = {"type": "reasoning", "id": "reason_free", "summary": []}
    terms = _accept(candidate, conditions=f"{CONDITIONS}\n{prose}", rationale=prose)
    from_tool = _reduce(terms, catalog)
    assert instruction.reduce_response(_terminal(reasoning, message, _call({"verdict": terms})), catalog) == from_tool
    assert from_tool[0]["side"] == "call"
    assert from_tool[1]["invalidation"] == "new_entry"
    assert from_tool[1]["accepted_conditions"] == terms["conditions"]
    with pytest.raises(ValueError):
        instruction.reduce_response(_terminal(reasoning, message), catalog)


@pytest.mark.parametrize("field", ["short_instrument", "long_instrument", "quantity_btc", "side", "check_interval_ms"])
def test_authoritative_arguments_cannot_supply_machine_execution_fields(pair, field):
    catalog = instruction.candidates(pair, PACKET, HAND)
    verdict = _accept(_candidate_id(catalog, "call"))
    clean = _call({"verdict": verdict})
    for payload in ({"verdict": {**verdict, field: "unexpected"}}, {"verdict": verdict, field: "unexpected"}):
        tainted = _call(payload, 2)
        with pytest.raises(ValueError):
            instruction.reduce_response(_terminal(tainted), catalog)
        with pytest.raises(ValueError):
            instruction.reduce_response(_terminal(clean, tainted), catalog)


@pytest.mark.parametrize("raw", [
    '{"verdict":{"action":"Reject","action":"Reject","rationale":"text"}}',
    '{"verdict":{"action":"Reject","action":"Unknown","rationale":"text"}}',
    '{"verdict":{"action":"Reject","rationale":"a"},"verdict":{"action":"Reject","rationale":"a"}}',
])
def test_duplicate_object_keys_are_rejected_before_decoding(raw, pair):
    catalog = instruction.candidates(pair, PACKET, HAND)
    with pytest.raises(ValueError):
        instruction.reduce_response(_terminal(_call(raw)), catalog)


def test_financial_evidence_must_be_losslessly_persistable_as_utf8(pair):
    catalog = instruction.candidates(pair, PACKET, HAND)
    evidence = "有效的 Unicode 字符 😀"
    judgment, plan = _reduce({"action": "Reject", "rationale": evidence}, catalog)
    assert judgment["comparison"] == evidence and plan is None

    damaged = r'{"verdict":{"action":"Reject","rationale":"\ud800"}}'
    with pytest.raises(instruction.DeliveryError) as exc:
        instruction.reduce_response(_terminal(_call(damaged)), catalog)
    assert exc.value.code == "DELIVERY_PROTOCOL_ERROR"


@pytest.mark.parametrize(("field", "value"), [
    ("action", 1), ("candidate", ["call"]), ("m1", {"type": "new_entry"}),
    ("m1", "next_hour"), ("conditions", ["文本"]), ("conditions", " \n "),
    ("strongest_counter", None), ("rationale", {"explanation": "解释"}),
    ("ard", False), ("ard", {"depends": "false"}), ("ard", {"depends": 0}),
    ("ard", {"depends": True, "responsibility": ARD_RESPONSIBILITY}),
    ("ard", {"depends": True, "responsibility": " ", "review_on": ARD_REVIEW}),
    ("ard", {"depends": False, "review_on": ARD_REVIEW}),
])
def test_closed_financial_fields_reject_bad_types_or_missing_ard_scope(pair, field, value):
    catalog = instruction.candidates(pair, PACKET, HAND)
    with pytest.raises(ValueError):
        _reduce(_accept(_candidate_id(catalog, "call"), **{field: value}), catalog)


@pytest.mark.parametrize("verdict", [
    {"action": "Reject"},
    {"action": "Unknown", "blocking_facts": False},
    {"action": "Reject", "rationale": RATIONALE, "candidate": "call"},
    {"action": "Unknown", "blocking_facts": RATIONALE, "m1": "new_entry"},
])
def test_non_entry_branch_cannot_carry_an_entry_choice(pair, verdict):
    catalog = instruction.candidates(pair, PACKET, HAND)
    with pytest.raises(ValueError):
        _reduce(verdict, catalog)


def test_only_complete_deliver_verdict_items_can_authorize(pair):
    catalog = instruction.candidates(pair, PACKET, HAND)
    arguments = {"verdict": _accept(_candidate_id(catalog, "call"))}
    for result in (
        _terminal(_call(arguments), status="failed", error={"code": "server_error"}),
        _terminal(_call(arguments, status="in_progress")),
        _terminal(_call(arguments, name="different_function")),
        _terminal(),
    ):
        with pytest.raises(ValueError):
            instruction.reduce_response(result, catalog)




def test_truncation_cannot_create_a_final_financial_instruction(pair):
    catalog = instruction.candidates(pair, PACKET, HAND)
    verdict = _accept(_candidate_id(catalog, "call"))
    arguments = {"verdict": verdict}
    incomplete = {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}
    unfinished = _call(arguments, 2, status="in_progress")
    for result in (_terminal(**incomplete), _terminal(unfinished, **incomplete),
                   _terminal(_call(arguments), unfinished, **incomplete)):
        with pytest.raises(instruction.DeliveryError) as exc:
            instruction.reduce_response(result, catalog)
        assert exc.value.code == "OUTPUT_TRUNCATED"

    prose = {"type": "message", "role": "assistant", "status": "incomplete",
             "id": "msg_truncated", "content": [{"type": "output_text", "text": "补充说明"}]}
    result = instruction.reduce_response(_terminal(_call(arguments), prose, **incomplete), catalog)
    assert result == _reduce(verdict, catalog)



def test_duplicate_responsibilities_can_differ_in_edge_whitespace_but_not_financial_text(pair):
    catalog = instruction.candidates(pair, PACKET, HAND)
    dependence = {"depends": True, "responsibility": ARD_RESPONSIBILITY, "review_on": ARD_REVIEW}
    first = _accept(_candidate_id(catalog, "call"), ard=dependence)
    second = dict(first, conditions="  " + CONDITIONS + "\n", ard={
        "depends": True, "responsibility": "\n" + ARD_RESPONSIBILITY + " ",
        "review_on": "\t" + ARD_REVIEW + "\u3000",
    })
    one = _call({"verdict": first})
    two = _call({"verdict": second}, 2)
    normalized = instruction.reduce_response(_terminal(one, two), catalog)
    assert normalized == instruction.reduce_response(_terminal(two, one), catalog)
    judgment, plan = normalized
    assert judgment["action"] == "Accept" and judgment["depends_on_ard"] is True
    assert plan["accepted_conditions"] in {first["conditions"], second["conditions"]}
    assert plan["accepted_conditions"].strip() == CONDITIONS
    assert plan["ard_responsibility_meaning"].strip() == ARD_RESPONSIBILITY
    assert plan["ard_review_on"].strip() == ARD_REVIEW

    for changed in (
        dict(second, conditions="  市场反转也继续承担。\n"),
        dict(second, ard=dict(dependence, responsibility="  Pin 迁移不再限制义务。\n")),
        dict(second, ard=dict(dependence, review_on="  Pin 不动才复核。\n")),
    ):
        with pytest.raises(instruction.DeliveryError) as exc:
            instruction.reduce_response(_terminal(one, _call({"verdict": changed}, 2)), catalog)
        assert exc.value.code == "CONFLICTING_FINANCIAL_INSTRUCTIONS"

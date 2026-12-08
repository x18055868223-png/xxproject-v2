"""Request-scoped financial instruction for initial deal verdicts (hold-instruction@1 retired in V2.3.1)."""
import json

try:
    from . import astra_llm_transport_v1 as transport
    from . import astra_player_condition_v1 as condition
except ImportError:
    import astra_llm_transport_v1 as transport
    import astra_player_condition_v1 as condition


INTERFACE = "financial-instruction@2"
FUNCTION = "deliver_verdict"
HOLD_INTERFACE = "hold-instruction@1"
HOLD_FUNCTION = "deliver_hold_verdict"
TERMINALS = transport.TERMINALS
DeliveryError = transport.DeliveryError
canonical = transport.canonical
digest = transport.digest
decode = transport.decode
responses_endpoint = transport.responses_endpoint
has_completed_financial_item = transport.has_completed_financial_item


def candidates(pair, packet_hash, hand_id):
    result = {}
    for side, contract in pair.items():
        if side not in ("put", "call") or contract.get("side", side) != side:
            raise ValueError("invalid frozen candidate side")
        bound = dict(contract, side=side)
        identity = {key: bound[key] for key in condition.CONTRACT_FIELDS}
        result[side + "-" + digest([hand_id, packet_hash, identity])] = bound
    return result


def _object(**properties):
    return dict(type="object", properties=properties, required=list(properties), additionalProperties=False)


def _enum(*values):
    return dict(type="string", enum=list(values))


def schema(catalog, *, include_cognitive_notes=False):
    text = {"type": "string"}
    extra = {"cognitive_notes": text} if include_cognitive_notes else {}
    branches = []
    if catalog:
        ard = {"anyOf": [
            _object(depends={"type": "boolean", "enum": [False]}),
            _object(depends={"type": "boolean", "enum": [True]}, responsibility=text, review_on=text),
        ]}
        m1 = dict(_enum(*sorted(condition.RULES)), description=" ".join(
            f"{rule}: {condition.RULES[rule]}" for rule in sorted(condition.RULES)))
        conditions = dict(text, description="独立承保条件 C（入场冻结并留痕，供客观证据对照与事后归因；持仓期间由 M1 机械止损与 TP 止盈接管，无 AI 盘中复核或主动退出）。")
        branches.append(_object(action=_enum("Accept"), candidate=_enum(*sorted(catalog)),
                                m1=m1, ard=ard, conditions=conditions,
                                strongest_counter=text, rationale=text, **extra))
    branches.extend([_object(action=_enum("Reject"), rationale=text, **extra),
                     _object(action=_enum("Unknown"), blocking_facts=text, **extra)])
    return _object(verdict={"anyOf": branches})


def _matches(value, spec):
    if "anyOf" in spec:
        return any(_matches(value, branch) for branch in spec["anyOf"])
    if spec["type"] == "object":
        props = spec["properties"]
        return type(value) is dict and value.keys() == props.keys() and all(
            _matches(value[key], child) for key, child in props.items())
    if spec["type"] == "array":
        min_items = int(spec.get("minItems", 0))
        return type(value) is list and len(value) >= min_items and all(
            _matches(elem, spec["items"]) for elem in value)
    if spec["type"] == "boolean":
        return type(value) is bool and value in spec["enum"]
    if spec["type"] == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return type(value) is str and bool(value.strip()) and ("enum" not in spec or value in spec["enum"])


def request_body(request):
    meta = request["metadata"]
    catalog = candidates(meta.get("contract_pair", {}), request["packet_hash"], meta["initial_context"]["hand_id"])
    include_cog = bool(meta.get("include_cognitive_notes"))
    return dict(model=request["model"], user=meta["initial_context"]["attempt_id"],
                instructions=request["messages"][0]["content"],
                input=request["messages"][1]["content"], reasoning={"effort":request["parameters"]["reasoning_effort"]},
                max_output_tokens=request["parameters"]["max_tokens"], stream=True,
                tools=[dict(type="function", name=FUNCTION, strict=True,
                            description="Deliver the final underwriting choice. The function records a decision only.",
                            parameters=schema(catalog, include_cognitive_notes=include_cog))],
                tool_choice=dict(type="function", name=FUNCTION))


def post_response(request, key, timeout, idle_timeout=None, on_partial=None, *, receipt_clock=None):
    """One POST. The provider's final snapshot contains the full reasoning and output inventory."""
    if request.get("verdict_interface") == HOLD_INTERFACE:
        raise DeliveryError(
            "HOLD_REVIEW_RETIRED",
            "P5 active AI hold review (hold-instruction@1) is retired; M1/TP manage open positions.",
        )
    body = request_body(request)
    return transport.stream_responses(
        endpoint=request["endpoint"],
        api_key=key,
        body=body,
        request_identity=request["body_sha256"],
        timeout=timeout,
        idle_timeout=transport.DEFAULT_IDLE_TIMEOUT_S if idle_timeout is None else idle_timeout,
        on_partial=on_partial,
        receipt_clock=receipt_clock,
    )


def unwrap_terminal_response(payload):
    if isinstance(payload, str):
        payload = json.loads(payload)
    if isinstance(payload, dict) and isinstance(payload.get("response"), dict) and payload.get("type") in TERMINALS:
        return payload["response"]
    return payload


def reduce_response(response, catalog):
    """Reduce all declared authority, independent of stream order and transport item IDs."""
    response = unwrap_terminal_response(response)
    status = response.get("status")
    if status == "completed" and (response.get("error") is not None or response.get("incomplete_details") is not None):
        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "contradictory provider terminal")
    items = response.get("output")
    if not isinstance(items, list) or any(not isinstance(i, dict) for i in items):
        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "invalid output inventory")
    if status == "failed":
        raise DeliveryError("PROVIDER_FAILED", "provider reported a failed response")
    if status not in ("completed", "incomplete"):
        raise DeliveryError("DELIVERY_UNKNOWN", "no authoritative delivery terminal")
    if any(i.get("type") not in ("reasoning", "message", "function_call") for i in items):
        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "unrequested output item")
    calls = [i for i in items if i["type"] == "function_call"]
    unfinished = any(item.get("status") != "completed" for item in calls)
    incomplete_delivery = status == "incomplete" and (not calls or unfinished)
    if not calls and not incomplete_delivery:
        raise DeliveryError("MISSING_FINANCIAL_INSTRUCTION", "completed response contains no financial instruction")
    base_spec = schema(catalog, include_cognitive_notes=False)
    cog_spec = schema(catalog, include_cognitive_notes=True)
    unique = {}
    has_cog = False
    for item in calls:
        if item.get("name") != FUNCTION:
            raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "unexpected financial item")
        if item.get("status") != "completed":
            if incomplete_delivery:
                continue
            raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "unfinished financial item")
        try:
            argument = item["arguments"]
            if type(argument) is not str:
                raise ValueError("function arguments must be JSON text")
            parsed = decode(argument)
            verdict_raw = parsed.get("verdict") if isinstance(parsed, dict) else None
            use_cog = isinstance(verdict_raw, dict) and "cognitive_notes" in verdict_raw
            if not _matches(parsed, cog_spec if use_cog else base_spec):
                raise ValueError("financial instruction violates the request schema or lacks required content")
            if use_cog:
                has_cog = True
            verdict = parsed["verdict"]
            fingerprint = canonical(verdict)
            fingerprint.encode("utf-8")
            unique[fingerprint] = verdict
        except (KeyError, TypeError, ValueError, RecursionError) as exc:
            raise DeliveryError("DELIVERY_PROTOCOL_ERROR", str(exc)) from exc
    verdicts = [unique[key] for key in sorted(unique)]
    # An inconsistent responsibility cannot be made equivalent by picking an item,
    # merging underwriting conditions or inferring the intended meaning from prose.
    def responsibility(verdict):
        if verdict["action"] != "Accept":
            return (verdict["action"],)
        ard = verdict["ard"]
        return (verdict["action"], verdict["candidate"], verdict["m1"], verdict["conditions"].strip(),
                ard["depends"], ard.get("responsibility", "").strip(), ard.get("review_on", "").strip())

    choices = {responsibility(verdict) for verdict in verdicts}
    if len(choices) > 1:
        raise DeliveryError("CONFLICTING_FINANCIAL_INSTRUCTIONS", "incompatible financial responsibilities")
    if incomplete_delivery:
        code = "OUTPUT_TRUNCATED" if (response.get("incomplete_details") or {}).get("reason") == "max_output_tokens" else "PROVIDER_INCOMPLETE"
        raise DeliveryError(code, "provider confirmed incomplete financial delivery")
    first = verdicts[0]
    action = first["action"]
    def evidence(field):
        return "\n\n".join(dict.fromkeys(v[field] for v in verdicts))
    judgment = dict(action=action, side=None, depends_on_ard=False,
                    comparison=evidence("blocking_facts" if action == "Unknown" else "rationale"))
    if has_cog and first.get("cognitive_notes"):
        judgment["cognitive_notes"] = first["cognitive_notes"]
    if action != "Accept":
        return judgment, None
    contract = catalog[first["candidate"]]
    side = contract["side"]
    ard = first["ard"]
    judgment.update(side=side, depends_on_ard=ard["depends"])
    judgment[side + "_counter"] = evidence("strongest_counter")
    rule = first["m1"]
    plan = dict(accepted_conditions=first["conditions"], invalidation=rule, check_interval_ms=300000,
                require_outside_at_t0=True, confirmation_excerpt=condition.canonical_confirmation_text(contract, rule),
                historical_facts=f"冻结候选：{contract['short_instrument']} / {contract['long_instrument']}")
    if ard["depends"]:
        plan.update(ard_responsibility_meaning=ard["responsibility"], ard_review_on=ard["review_on"])
    return judgment, plan


def hold_schema():
    text = {"type": "string"}
    key_facts = _object(min_buffer_usd=text, path_summary=text, c_basis=text)
    affected = {"type": "array", "items": text, "minItems": 0}
    return _object(
        verdict=_enum("HOLD", "REVOKE", "UNKNOWN"),
        affected_conditions=affected,
        key_facts=key_facts,
        public_reply=text,
    )


def hold_request_body(request):
    meta = request.get("metadata") or {}
    return dict(
        model=request["model"],
        user=str(meta.get("review_id") or request.get("review_id") or "hold_review"),
        instructions=request["messages"][0]["content"],
        input=request["messages"][1]["content"],
        reasoning={"effort": (request.get("parameters") or {}).get("reasoning_effort", "high")},
        max_output_tokens=(request.get("parameters") or {}).get("max_tokens", 32_768),
        stream=True,
        tools=[dict(
            type="function",
            name=HOLD_FUNCTION,
            strict=True,
            description="Deliver the position hold review verdict (HOLD, REVOKE, or UNKNOWN).",
            parameters=hold_schema(),
        )],
        tool_choice=dict(type="function", name=HOLD_FUNCTION),
    )


def reduce_hold_response(response):
    """Reduce typed P5 hold review instruction with the same completeness & conflict fences."""
    response = unwrap_terminal_response(response)
    status = response.get("status")
    if status == "completed" and (response.get("error") is not None or response.get("incomplete_details") is not None):
        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "contradictory provider terminal")
    items = response.get("output")
    if not isinstance(items, list) or any(not isinstance(i, dict) for i in items):
        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "invalid output inventory")
    if status == "failed":
        raise DeliveryError("PROVIDER_FAILED", "provider reported a failed response")
    if status not in ("completed", "incomplete"):
        raise DeliveryError("DELIVERY_UNKNOWN", "no authoritative delivery terminal")
    if any(i.get("type") not in ("reasoning", "message", "function_call") for i in items):
        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "unrequested output item")
    calls = [i for i in items if i["type"] == "function_call"]
    unfinished = any(item.get("status") != "completed" for item in calls)
    incomplete_delivery = status == "incomplete" and (not calls or unfinished)
    if not calls and not incomplete_delivery:
        raise DeliveryError("NO_HOLD_INSTRUCTION", "completed response contains no hold instruction")
    spec = hold_schema()
    unique = {}
    for item in calls:
        if item.get("name") != HOLD_FUNCTION:
            raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "unexpected hold instruction item")
        if item.get("status") != "completed":
            if incomplete_delivery:
                continue
            raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "unfinished hold instruction item")
        try:
            argument = item["arguments"]
            if type(argument) is not str:
                raise ValueError("function arguments must be JSON text")
            parsed = decode(argument)
            if not _matches(parsed, spec):
                raise ValueError("hold instruction violates schema or lacks required content")
            if parsed["verdict"] == "REVOKE" and not parsed["affected_conditions"]:
                raise ValueError("REVOKE hold instruction requires non-empty affected_conditions")
            unique[canonical(parsed)] = parsed
        except (KeyError, TypeError, ValueError, RecursionError) as exc:
            raise DeliveryError("INVALID_HOLD_INSTRUCTION", str(exc)) from exc
    verdicts = [unique[k] for k in sorted(unique)]
    choices = {v["verdict"] for v in verdicts}
    if len(choices) > 1:
        raise DeliveryError("CONFLICTING_HOLD_INSTRUCTIONS", "incompatible hold review verdicts")
    if incomplete_delivery:
        code = "OUTPUT_TRUNCATED" if (response.get("incomplete_details") or {}).get("reason") == "max_output_tokens" else "PROVIDER_INCOMPLETE"
        raise DeliveryError(code, "provider confirmed incomplete hold review delivery")
    first = verdicts[0]
    return first["verdict"], dict(first)

"""Request-scoped financial instruction. Only completed deliver_verdict calls carry authority."""
import hashlib
import http.client
import json
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit

try:
    from . import astra_player_condition_v1 as condition
except ImportError:
    import astra_player_condition_v1 as condition


INTERFACE = "financial-instruction@2"
FUNCTION = "deliver_verdict"


class DeliveryError(ValueError):
    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _unique(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError(f"duplicate field {name}")
        result[name] = value
    return result


def _invalid_number(value):
    raise ValueError(f"invalid JSON number {value}")


def decode(data):
    return json.loads(data, object_pairs_hook=_unique, parse_constant=_invalid_number)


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


def schema(catalog):
    text = {"type": "string"}
    branches = []
    if catalog:
        ard = {"anyOf": [
            _object(depends={"type": "boolean", "enum": [False]}),
            _object(depends={"type": "boolean", "enum": [True]}, responsibility=text, review_on=text),
        ]}
        m1 = dict(_enum(*sorted(condition.RULES)), description=" ".join(
            f"{rule}: {condition.RULES[rule]}" for rule in sorted(condition.RULES)))
        conditions = dict(text, description="独立持续承保条件 C。C 的容忍范围用于盘中复核，不能豁免已触发的 M1。")
        branches.append(_object(action=_enum("Accept"), candidate=_enum(*sorted(catalog)),
                                m1=m1, ard=ard, conditions=conditions,
                                strongest_counter=text, rationale=text))
    branches.extend([_object(action=_enum("Reject"), rationale=text),
                     _object(action=_enum("Unknown"), blocking_facts=text)])
    return _object(verdict={"anyOf": branches})


def _matches(value, spec):
    if "anyOf" in spec:
        return any(_matches(value, branch) for branch in spec["anyOf"])
    if spec["type"] == "object":
        props = spec["properties"]
        return type(value) is dict and value.keys() == props.keys() and all(
            _matches(value[key], child) for key, child in props.items())
    if spec["type"] == "boolean":
        return type(value) is bool and value in spec["enum"]
    return type(value) is str and bool(value.strip()) and ("enum" not in spec or value in spec["enum"])


def request_body(request):
    meta = request["metadata"]
    catalog = candidates(meta.get("contract_pair", {}), request["packet_hash"], meta["initial_context"]["hand_id"])
    return dict(model=request["model"], user=meta["initial_context"]["attempt_id"],
                instructions=request["messages"][0]["content"],
                input=request["messages"][1]["content"], reasoning={"effort":request["parameters"]["reasoning_effort"]},
                max_output_tokens=request["parameters"]["max_tokens"], stream=True,
                tools=[dict(type="function", name=FUNCTION, strict=True,
                            description="Deliver the final underwriting choice. The function records a decision only.",
                            parameters=schema(catalog))],
                tool_choice=dict(type="function", name=FUNCTION))


def responses_endpoint(endpoint):
    parts = urlsplit(endpoint)
    if (parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1"))
            or parts.username or parts.password or parts.query or parts.fragment):
        raise ValueError("invalid Responses endpoint")
    base = parts.path.rstrip("/").removesuffix("/chat/completions").removesuffix("/responses")
    return urlunsplit((parts.scheme, parts.netloc, base + "/responses", "", ""))


TERMINALS = {"response.completed": "completed", "response.incomplete": "incomplete", "response.failed": "failed"}


def post_response(request, key, timeout, idle_timeout, on_partial=None, *, receipt_clock=None):
    """One POST. The provider's final snapshot contains the full reasoning and output inventory."""
    body = request_body(request)
    parts = urlsplit(request["endpoint"])
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = cls(parts.hostname, parts.port, timeout=timeout)
    deadline = time.monotonic() + timeout
    wire = bytearray()
    completed_financial_item = False

    def archive_progress(completed=False):
        nonlocal completed_financial_item
        completed_financial_item = completed_financial_item or completed
        if on_partial is not None:
            on_partial(dict(text=wire.decode("utf-8", errors="replace"), partial_bytes=len(wire),
                            completed_financial_item=completed_financial_item))

    try:
        conn.request("POST", parts.path, canonical(body).encode(),
                     {"Authorization": "Bearer " + key, "Content-Type": "application/json", "Accept": "text/event-stream"})
        sock = conn.sock
        reply = conn.getresponse()
        if reply.status != 200:
            raise HTTPError(request["endpoint"], reply.status, reply.reason, reply.headers, None)
        buffer = bytearray()
        data = []
        response_id = None
        done = {}
        finished_arguments = {}
        observed = {}
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Responses delivery deadline expired")
            sock.settimeout(min(idle_timeout, remaining))
            chunk = reply.read1(65536)
            if not chunk:
                raise DeliveryError("DELIVERY_UNKNOWN", "stream ended before provider terminal")
            received_at_ms = receipt_clock() if receipt_clock is not None else None
            wire.extend(chunk)
            buffer.extend(chunk)
            while b"\n" in buffer:
                line, _, tail = buffer.partition(b"\n")
                buffer = bytearray(tail)
                line = line.rstrip(b"\r")
                if line.startswith(b"data:"):
                    data.append(bytes(line[5:]).removeprefix(b" "))
                if line or not data:
                    continue
                raw = b"\n".join(data)
                data.clear()
                event = decode(raw)
                kind = event["type"]
                if kind == "response.created":
                    rid = event["response"]["id"]
                    if response_id is not None and rid != response_id:
                        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "mixed response identities")
                    response_id = rid
                elif kind in ("response.output_item.added", "response.output_item.done"):
                    item = event["item"]
                    if item.get("type") == "function_call":
                        index = event["output_index"]
                        if observed.setdefault(index, item["id"]) != item["id"]:
                            raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "conflicting function identity")
                        if kind == "response.output_item.done":
                            if index in done and done[index] != item:
                                raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "conflicting completed item")
                            done[index] = item
                            if item.get("status") == "completed" and not completed_financial_item:
                                archive_progress(completed=True)
                elif kind in ("response.function_call_arguments.delta", "response.function_call_arguments.done"):
                    index = event["output_index"]
                    if observed.setdefault(index, event["item_id"]) != event["item_id"]:
                        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "mixed function argument streams")
                    if kind == "response.function_call_arguments.done":
                        arguments = event["arguments"]
                        if type(arguments) is not str or finished_arguments.setdefault(index, arguments) != arguments:
                            raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "conflicting finalized function arguments")
                        if not completed_financial_item:
                            archive_progress(completed=True)
                elif kind in TERMINALS:
                    final = event["response"]
                    if (not final.get("id") or response_id not in (None, final["id"])
                            or final.get("status") != TERMINALS[kind] or final.get("model") != request["model"]):
                        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "provider terminal identity mismatch")
                    output = final["output"]
                    if not completed_financial_item and has_completed_financial_item(final):
                        archive_progress(completed=True)
                    if any(type(i) != int or not 0 <= i < len(output) or output[i].get("id") != item_id
                           or output[i].get("type") != "function_call" for i, item_id in observed.items()):
                        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "terminal omits an observed function")
                    if any(type(i) != int or not 0 <= i < len(output) or item != output[i] for i, item in done.items()):
                        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "terminal differs from completed function item")
                    if any(output[i].get("arguments") != args for i, args in finished_arguments.items()):
                        raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "terminal differs from finalized function arguments")
                    incomplete = final.get("incomplete_details") or {}
                    return dict(text=raw.decode(), model=final["model"], http_status=200,
                                endpoint=request["endpoint"], usage=final.get("usage") or {},
                                received_at_ms=received_at_ms,
                                request_body_sha256=digest(body), request_identity=request["body_sha256"],
                                finish_reason="length" if incomplete.get("reason") == "max_output_tokens" else final["status"])
    except Exception as exc:
        if wire:
            archive_progress()
        if isinstance(exc, (ValueError, TypeError, AttributeError, KeyError, RecursionError)) and not isinstance(exc, DeliveryError):
            raise DeliveryError("DELIVERY_PROTOCOL_ERROR", "invalid Responses event structure") from exc
        raise
    finally:
        conn.close()


def has_completed_financial_item(response):
    return any(isinstance(item, dict) and item.get("type") == "function_call" and item.get("status") == "completed"
               for item in response["output"])


def reduce_response(response, catalog):
    """Reduce all declared authority, independent of stream order and transport item IDs."""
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
    spec = schema(catalog)
    unique = {}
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
            if not _matches(parsed, spec):
                raise ValueError("financial instruction violates the request schema or lacks required content")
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

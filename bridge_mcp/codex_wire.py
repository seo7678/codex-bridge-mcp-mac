"""Codex Responses 요청과 브리지 플래너 사이의 무상태 코덱."""
import base64
from dataclasses import dataclass
import hashlib
import json
import re
import time
import uuid

from jsonschema import Draft202012Validator, SchemaError, ValidationError
from referencing import Registry

from . import documents
from .errors import LaneError

_EMPTY_REGISTRY = Registry()


_CALLS = {"function_call": "function", "custom_tool_call": "custom"}
_SHELL_TOOLS = {"exec_command", "shell_command", "shell"}
_PERMISSION_FIELDS = {"sandbox_permissions", "additional_permissions", "prefix_rule", "justification"}
_SESSION_METADATA = {
    "item_reference", "compaction_trigger", "web_search_call",
    "file_search_call", "image_generation_call",
}
_INVALID = (KeyError, TypeError, ValueError, AttributeError, RecursionError, OverflowError)
_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")


def _require(valid):
    if not valid:
        raise ValueError


def _string(value):
    _require(isinstance(value, str) and not re.search(r"[\ud800-\udfff]", value))
    return value


def _call_id(value):
    _require(_ID.fullmatch(_string(value)))
    return value


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _id(prefix):
    return f"{prefix}_{uuid.uuid4().hex}"


def _alias(namespace, name):
    for label in (name,) if namespace is None else (namespace, name):
        _require(_string(label).strip() and not re.search(r"[\x00-\x1f\x7f]", label))
    if namespace is None and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) and not name.startswith("_cx_"):
        return name
    slug = re.sub(r"[^A-Za-z0-9_-]", "_", f"{namespace}__{name}" if namespace else name)
    digest = hashlib.sha256(_json([namespace, name]).encode()).hexdigest()[:16]
    return f"_cx_{slug[:43]}_{digest}"


@dataclass(frozen=True)
class _Tool:
    kind: str
    namespace: str | None
    name: str
    description: str
    schema: dict


def _declarations(items, namespace=None, context="", *, session_mode=False):
    _require(isinstance(items, list))
    for item in items:
        kind = item["type"]
        if kind == "namespace" and namespace is None:
            yield from _declarations(
                item["tools"], _string(item["name"]), item.get("description") or "",
                session_mode=session_mode,
            )
            continue
        if kind not in ("function", "custom"):
            continue
        name = item["name"]
        if not session_mode and name == "request_permissions":
            continue
        ns = namespace if namespace is not None else item.get("namespace")
        _require(item.get("namespace", ns) == ns)
        description = _string(item.get("description") or "")
        if ns is not None:
            description = f"{ns}.{name}: {context}\n{description}".strip()
        if kind == "custom":
            schema = {
                "type": "object", "properties": {"input": {"type": "string"}},
                "required": ["input"], "additionalProperties": False,
            }
            description += "\nPass the exact raw tool input in the input string."
            fmt = item.get("format") or {}
            if fmt.get("type") == "grammar":
                description += "\n" + _string(fmt["definition"])
        else:
            schema = item.get("parameters")
            if schema is None:
                schema = {"type": "object", "properties": {}}
            _require(isinstance(schema, dict) and schema.get("type", "object") == "object")
            if not session_mode and name in _SHELL_TOOLS:
                props = {k: v for k, v in schema.get("properties", {}).items()
                         if k not in _PERMISSION_FIELDS}
                schema = dict(schema, properties=props)
        yield _Tool(kind, ns, name, description, schema)


def _tools(body, *, session_mode=False):
    choice = body.get("tool_choice", "auto")
    if choice == "none":
        return {}
    tools = {}
    for tool in _declarations(body.get("tools") or [], session_mode=session_mode):
        if isinstance(choice, dict) and (choice.get("type"), choice.get("namespace"), choice.get("name")) != (
                tool.kind, tool.namespace, tool.name):
            continue
        alias = _alias(tool.namespace, tool.name)
        _require(alias not in tools)
        tools[alias] = tool
    _require(choice in (None, "auto") or (tools and (choice == "required" or isinstance(choice, dict))))
    return tools


def _image(part, *, session_mode=False):
    try:
        _require(part.get("file_id") is None)
        header, _, data = _string(part["image_url"]).partition(",")
        match = re.fullmatch(r"data:(image/(?:png|jpeg|webp|gif));base64", header.lower())
        _require(match and data)
        mime = match[1]
        blocks = documents.convert(base64.b64decode(data, validate=True), mime, "")
        if session_mode:
            _require(len(blocks) == 1 and blocks[0]["type"] == "image")
        else:
            _require(blocks == [{"type": "image", "source": {
                "type": "base64", "media_type": mime, "data": data,
            }}])
        return blocks[0]
    except (LaneError, *_INVALID):
        if not session_mode:
            raise
        return {"type": "text", "text": "[Unsupported image omitted]"}


def _blocks(content, *, images, session_mode=False, assistant=False):
    if isinstance(content, str):
        content = [{"type": "input_text", "text": content}]
    _require(isinstance(content, list))
    blocks = []
    for part in content:
        kind = part["type"]
        if kind in ("input_text", "output_text"):
            text = _string(part["text"])
        elif session_mode and assistant and kind == "refusal":
            text = _string(part.get("refusal", part.get("text")))
        elif images and kind == "input_image":
            blocks.append(_image(part, session_mode=session_mode))
            continue
        else:
            raise ValueError
        if text:
            blocks.append({"type": "text", "text": text})
    return blocks


def _session_items(items):
    # 구형 local_shell은 호출과 결과에 서로 다른 종류의 ID를 쓸 수 있다.
    # 짝이 있는 기록만 변환하며 현재 턴에 셸 도구를 새로 선언하지 않는다.
    shell_calls = {}
    for index, item in enumerate(items):
        if item.get("type") == "local_shell_call" and isinstance(item.get("action"), dict):
            for key in ("id", "call_id"):
                value = item.get(key)
                if isinstance(value, str) and value:
                    shell_calls[value] = index
    matches = {}
    results = {}
    for index, item in enumerate(items):
        if item.get("type") not in ("local_shell_call_output", "function_call_output"):
            continue
        for key in ("call_id", "id"):
            value = item.get(key)
            call = shell_calls.get(value) if isinstance(value, str) else None
            if call is not None and call < index and call not in matches:
                source = items[call]
                cid = source.get("call_id") or source.get("id")
                if not isinstance(cid, str) or not _ID.fullmatch(cid):
                    cid = _id("call")
                matches[call] = results[index] = cid
                break

    for index, item in enumerate(items):
        if index in matches:
            yield {"type": "function_call", "name": "local_shell", "call_id": matches[index],
                   "arguments": _json(item["action"])}
        elif index in results:
            yield {"type": "function_call_output", "call_id": results[index], "output": item["output"]}
        elif item.get("type") not in ("local_shell_call", "local_shell_call_output"):
            yield item


def _history(items, system, *, session_mode=False):
    if isinstance(items, str):
        items = [{"role": "user", "content": items}]
    _require(isinstance(items, list))
    messages, seen, pending, results = [], set(), {}, {}

    def append(role, blocks):
        if not messages or messages[-1]["role"] != role:
            messages.append({"role": role, "content": []})
        messages[-1]["content"].extend(blocks)

    for item in _session_items(items) if session_mode else items:
        kind = item.get("type", "message")
        if kind == "reasoning" or (session_mode and kind in _SESSION_METADATA):
            continue
        if session_mode and kind in ("compaction", "compaction_summary"):
            extracted = None
            for key in ("summary", "content"):
                value = item.get(key)
                if isinstance(value, str) and value.strip():
                    extracted = _string(value)
                    break
                if isinstance(value, list):
                    parts = [b["text"] for b in _blocks(value, images=False, session_mode=True) if b.get("text")]
                    if parts:
                        extracted = "\n".join(parts)
                        break
            if extracted is not None:
                system.append("Previous conversation summary:\n" + extracted)
            elif item.get("encrypted_content"):
                raise ValueError
            continue
        if kind == "message":
            role = item["role"]
            blocks = _blocks(item["content"], images=role == "user", assistant=role == "assistant",
                             session_mode=session_mode)
            if role in ("system", "developer"):
                system.extend(b["text"] for b in blocks)
            else:
                _require(role in ("user", "assistant") and (not pending or role == "assistant"))
                if blocks:
                    append(role, blocks)
        elif kind in _CALLS:
            cid = _call_id(item["call_id"])
            _require(cid not in seen)
            seen.add(cid)
            pending[cid] = item
            if kind == "custom_tool_call":
                args = {"input": _string(item["input"])}
            else:
                args = json.loads(_string(item["arguments"]), object_pairs_hook=_unique)
                _require(isinstance(args, dict))
                _json(args).encode()
            append("assistant", [{"type": "tool_use", "id": cid, "input": args,
                                  "name": _alias(item.get("namespace"), item["name"])}])
        elif kind in ("function_call_output", "custom_tool_call_output"):
            cid = _call_id(item["call_id"])
            call = pending[cid]
            _require(cid not in results and kind == call["type"] + "_output")
            for key in ("name", "namespace"):
                _require(item.get(key) is None or item[key] == call.get(key))
            output = item["output"]
            content = (_string(output) if isinstance(output, str)
                       else _blocks(output, images=True, session_mode=session_mode))
            results[cid] = {"type": "tool_result", "tool_use_id": cid, "content": content}
            if len(results) == len(pending):
                append("user", [results[key] for key in pending])
                pending.clear()
                results.clear()
        else:
            raise ValueError
    _require(messages and not pending)
    return messages


def decode(body: dict, *, session_mode: bool = False) -> dict:
    try:
        system = [_string(body["instructions"])] if body.get("instructions") else []
        messages = _history(body["input"], system, session_mode=session_mode)
        if session_mode:
            fmt = (body.get("text") or {}).get("format") or {}
            if fmt.get("type") == "json_object":
                system.append("Return only one valid JSON object, without Markdown or surrounding prose.")
            elif fmt.get("type") == "json_schema":
                schema = fmt["schema"]
                _require(isinstance(schema, (dict, bool)))
                system.append("Return only valid JSON matching this schema, without Markdown or "
                              "surrounding prose:\n" + _string(_json(schema)))
        tools = [{"name": alias, "description": tool.description, "input_schema": tool.schema}
                 for alias, tool in _tools(body, session_mode=session_mode).items()]
        return {"system": "\n\n".join(system), "messages": messages, "tools": tools}
    except _INVALID:
        raise LaneError("invalid_request", "Codex 메시지, 첨부 또는 도구 형식이 올바르지 않습니다.") from None


def _invalid_response():
    return LaneError("invalid_response", "Codex 응답 또는 도구 호출 형식이 올바르지 않습니다.")


def _validated_structured_text(body, text):
    fmt = (body.get("text") or {}).get("format") or {}
    kind = fmt.get("type")
    if kind not in ("json_object", "json_schema"):
        return text
    candidate = text.strip()
    if candidate.startswith("```") and candidate.endswith("```"):
        candidate = candidate[3:-3].strip()
        if candidate[:4].lower() == "json" and candidate[4:5].isspace():
            candidate = candidate[4:].strip()
    parsed = json.loads(candidate)
    if kind == "json_object":
        _require(isinstance(parsed, dict))
    else:
        schema = fmt["schema"]
        _require(isinstance(schema, (dict, bool)))
        Draft202012Validator(schema, registry=_EMPTY_REGISTRY).validate(parsed)
    return candidate


def _validate_tool_args(schema, args):
    try:
        Draft202012Validator(schema, registry=_EMPTY_REGISTRY).validate(args)
    except ValidationError:
        raise ValueError from None
    except SchemaError:
        pass


def encode_output(body: dict, plan: dict, *, session_mode: bool = False) -> list:
    try:
        tools = _tools(body, session_mode=session_mode)
        text, calls = _string(plan["text"]), plan["calls"]
        _require(isinstance(calls, list) and (text.strip() or calls))
        _require(calls or body.get("tool_choice") in (None, "auto", "none"))
        _require(len(calls) <= 1 or body.get("parallel_tool_calls", True) is True)
        if session_mode and not calls and text:
            text = _validated_structured_text(body, text)
        history = body.get("input", [])
        seen = set() if isinstance(history, str) else {item.get("call_id") for item in history}
        if session_mode and isinstance(history, list):
            seen.update(item.get("id") for item in history if item.get("type") == "local_shell_call")
        output = []
        if text:
            part = {"type": "output_text", "text": text, "annotations": [], "logprobs": []}
            output.append({"type": "message", "id": _id("msg"), "status": "completed", "role": "assistant",
                           "phase": "commentary" if calls else "final_answer", "content": [part]})
        for call in calls:
            _require(call.keys() == {"id", "name", "input"})
            cid, tool, args = call["id"], tools[call["name"]], call["input"]
            if session_mode and (not isinstance(cid, str) or not _ID.fullmatch(cid) or cid in seen):
                cid = _id("call")
                while cid in seen:
                    cid = _id("call")
            _require(_call_id(cid) not in seen and isinstance(args, dict))
            seen.add(cid)
            item = {"call_id": cid, "name": tool.name, "status": "completed"}
            if tool.namespace is not None:
                item["namespace"] = tool.namespace
            if tool.kind == "custom":
                _require(args.keys() == {"input"})
                item.update(type="custom_tool_call", id=_id("ctc"), input=_string(args["input"]))
            else:
                if not session_mode and tool.name in _SHELL_TOOLS:
                    _require(args.get("sandbox_permissions", "use_default") == "use_default")
                    _require(not (args.keys() & (_PERMISSION_FIELDS - {"sandbox_permissions"})))
                _validate_tool_args(tool.schema, args)
                arguments = _string(_json(args))
                _require(json.loads(arguments) == args)
                item.update(type="function_call", id=_id("fc"), arguments=arguments)
            output.append(item)
        return output
    except (*_INVALID, ValidationError):
        raise _invalid_response() from None


def _response(body, response_id, created_at, **fields):
    return {"object": "response", "id": _string(response_id), "created_at": created_at,
            "model": _string(body.get("model", "")), "error": None, "incomplete_details": None, **fields}


def _event(kind, sequence, **fields):
    data = _json({"type": kind, "sequence_number": sequence, **fields})
    return f"event: {kind}\ndata: {data}\n\n".encode("utf-8")


def encode_created_event(body, response_id: str, created_at: int) -> bytes:
    try:
        response = _response(body, response_id, created_at, status="in_progress", output=[])
        return _event("response.created", 0, response=response)
    except _INVALID:
        raise _invalid_response() from None


def encode_failed_events(body, response_id: str, created_at: int, error: LaneError) -> bytes:
    detail = {"code": error.code, "message": error.message}
    response = _response(body, response_id, created_at, status="failed", output=[], error=detail)
    return (_event("response.failed", 1, response=response)
            + _event("error", 2, **detail, param=None))


def _completed(body, plan, response_id, created_at, session_mode):
    output = encode_output(body, plan, session_mode=session_mode)
    return _response(body, response_id, created_at, status="completed", output=output, usage=None)


def encode_response_json(body, plan, response_id: str | None = None, created_at: int | None = None,
                         *, session_mode: bool = False) -> dict:
    try:
        rid = _id("resp") if response_id is None else response_id
        stamp = int(time.time()) if created_at is None else created_at
        return _completed(body, plan, rid, stamp, session_mode)
    except _INVALID:
        raise _invalid_response() from None


def encode_completion_events(body, plan, response_id: str, created_at: int, *,
                             session_mode: bool = False) -> bytes:
    try:
        response = _completed(body, plan, response_id, created_at, session_mode)
        events = []

        def emit(kind, **fields):
            events.append(_event(kind, 1 + len(events), **fields))

        for index, item in enumerate(response["output"]):
            ref = {"item_id": item["id"], "output_index": index}
            added = dict(item, status="in_progress")
            if item["type"] == "message":
                part, = item["content"]
                emit("response.output_item.added", output_index=index, item=dict(added, content=[]))
                emit("response.content_part.added", **ref, content_index=0, part=dict(part, text=""))
                emit("response.output_text.delta", **ref, content_index=0, delta=part["text"], logprobs=[])
                emit("response.output_text.done", **ref, content_index=0, text=part["text"], logprobs=[])
                emit("response.content_part.done", **ref, content_index=0, part=part)
            else:
                custom = item["type"] == "custom_tool_call"
                field = "input" if custom else "arguments"
                event = "response.custom_tool_call_input" if custom else "response.function_call_arguments"
                added[field] = ""
                emit("response.output_item.added", output_index=index, item=added)
                emit(event + ".delta", **ref, delta=item[field])
                emit(event + ".done", **ref, name=item["name"], **{field: item[field]})
            emit("response.output_item.done", output_index=index, item=item)
        emit("response.completed", response=response)
        return b"".join(events)
    except _INVALID:
        raise _invalid_response() from None


def encode(body: dict, plan: dict, *, session_mode: bool = False) -> bytes:
    response_id, created_at = _id("resp"), int(time.time())
    rest = encode_completion_events(body, plan, response_id, created_at, session_mode=session_mode)
    return encode_created_event(body, response_id, created_at) + rest

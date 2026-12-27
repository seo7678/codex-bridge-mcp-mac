"""Stateless Codex Responses <-> Anthropic blocks, inside the isolated worker.

The request, not the model or replayed history, supplies the tool registry.
Only Codex dispatches calls. This module never opens paths or resolves URLs.
"""
import base64
from dataclasses import dataclass
import hashlib
import json
import re
import time
import uuid

from . import documents
from .errors import LaneError


_CALLS = {"function_call": "function", "custom_tool_call": "custom"}
_SHELL_TOOLS = {"exec_command", "shell_command", "shell"}
_PERMISSION_FIELDS = {"sandbox_permissions", "additional_permissions", "prefix_rule", "justification"}
_INVALID = (KeyError, TypeError, ValueError, AttributeError, RecursionError, OverflowError)


def _require(valid):
    if not valid:
        raise ValueError


def _string(value):
    _require(isinstance(value, str) and not re.search(r"[\ud800-\udfff]", value))
    return value


def _call_id(value):
    _require(re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", _string(value)))
    return value


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _alias(namespace, name):
    for label in (name,) if namespace is None else (namespace, name):
        _require(_string(label).strip() and not re.search(r"[\x00-\x1f\x7f]", label))
    if namespace is None and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) and not name.startswith("_cx_"):
        return name
    # Reserve a disjoint prefix. Slug alone loses punctuation, namespace
    # boundaries and long suffixes. Derive the same alias for historical calls.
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


def _declarations(items, namespace=None, context=""):
    _require(isinstance(items, list))
    for item in items:
        kind = item["type"]
        if kind == "namespace" and namespace is None:
            yield from _declarations(item["tools"], _string(item["name"]), item.get("description") or "")
            continue
        if kind not in ("function", "custom") or item["name"] == "request_permissions":
            continue  # No hosted, approval or implicit tools.
        name = item["name"]
        ns = namespace if namespace is not None else item.get("namespace")
        _require(item.get("namespace", ns) == ns)
        description = _string(item.get("description") or "")
        if ns is not None:
            description = f"{ns}.{name}: {context}\n{description}".strip()
        if kind == "custom":
            schema = {"type": "object", "properties": {"input": {"type": "string"}},
                      "required": ["input"], "additionalProperties": False}
            description += "\nPass the exact raw tool input in the input string."
            fmt = item.get("format") or {}
            if fmt.get("type") == "grammar":
                description += "\n" + _string(fmt["definition"])
        else:
            schema = item.get("parameters")
            if schema is None:
                schema = {"type": "object", "properties": {}}
            _require(isinstance(schema, dict) and schema.get("type", "object") == "object")
            if name in _SHELL_TOOLS:
                # Codex can advertise approval overrides even in read-only mode.
                props = {k: v for k, v in schema.get("properties", {}).items() if k not in _PERMISSION_FIELDS}
                schema = dict(schema, properties=props)
        yield _Tool(kind, ns, name, description, schema)


def _tools(body):
    choice = body.get("tool_choice", "auto")
    if choice == "none":
        return {}
    tools = {}
    for tool in _declarations(body.get("tools") or []):
        if isinstance(choice, dict) and (choice.get("type"), choice.get("namespace"), choice.get("name")) != (
                tool.kind, tool.namespace, tool.name):
            continue
        alias = _alias(tool.namespace, tool.name)
        _require(alias not in tools)
        tools[alias] = tool
    _require(choice in (None, "auto") or (tools and (choice == "required" or isinstance(choice, dict))))
    return tools


def _image(part):
    _require(part.get("file_id") is None)
    header, _, data = _string(part["image_url"]).partition(",")
    match = re.fullmatch(r"data:(image/(?:png|jpeg|webp|gif));base64", header.lower())
    _require(match and data)
    mime = match[1]
    raw = base64.b64decode(data, validate=True)
    blocks = documents.convert(raw, mime, "")
    _require(blocks == [{"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}}])
    return blocks[0]


def _blocks(content, *, images):
    if isinstance(content, str):
        content = [{"type": "input_text", "text": content}]
    _require(isinstance(content, list))
    blocks = []
    for part in content:
        if part["type"] in ("input_text", "output_text"):
            text = _string(part["text"])
            if text:
                blocks.append({"type": "text", "text": text})
        elif images and part["type"] == "input_image":
            blocks.append(_image(part))
        else:
            raise ValueError  # Never substitute placeholders for unsupported media.
    return blocks


def _history(items, system):
    if isinstance(items, str):
        items = [{"role": "user", "content": items}]
    _require(isinstance(items, list))
    messages, seen, pending, results = [], set(), {}, {}

    def append(role, blocks):
        if not messages or messages[-1]["role"] != role:
            messages.append({"role": role, "content": []})
        messages[-1]["content"].extend(blocks)

    for item in items:
        kind = item.get("type", "message")
        if kind == "reasoning":
            continue  # Private reasoning metadata is neither text nor a tool.
        if kind == "message":
            role = item["role"]
            blocks = _blocks(item["content"], images=role == "user")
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
                _json(args).encode()  # Also reject overflow, NaN and escaped lone surrogates.
            append("assistant", [{"type": "tool_use", "id": cid, "input": args,
                                  "name": _alias(item.get("namespace"), item["name"])}])
        elif kind in ("function_call_output", "custom_tool_call_output"):
            cid = _call_id(item["call_id"])
            call = pending[cid]
            _require(cid not in results and kind == call["type"] + "_output")
            for key in ("name", "namespace"):
                _require(item.get(key) is None or item[key] == call.get(key))
            output = item["output"]
            content = _string(output) if isinstance(output, str) else _blocks(output, images=True)
            results[cid] = {"type": "tool_result", "tool_use_id": cid, "content": content}
            if len(results) == len(pending):
                # Parallel completions can arrive out of order. The provider
                # needs all results first in the next user turn, in call order.
                append("user", [results[key] for key in pending])
                pending.clear()
                results.clear()
        else:
            raise ValueError
    _require(messages and not pending)
    return messages


def decode(body: dict) -> dict:
    """Translate a full Codex request. No mutable cross-request registry."""
    try:
        system = [_string(body["instructions"])] if body.get("instructions") else []
        messages = _history(body["input"], system)
        tools = [{"name": alias, "description": tool.description, "input_schema": tool.schema}
                 for alias, tool in _tools(body).items()]
        return {"system": "\n\n".join(system), "messages": messages, "tools": tools}
    except _INVALID:
        raise LaneError("invalid_request", "Codex 메시지, 첨부 또는 도구 형식이 올바르지 않습니다.") from None


def _id(prefix):
    return f"{prefix}_{uuid.uuid4().hex}"


def _output(body, plan):
    tools = _tools(body)
    text, calls = _string(plan["text"]), plan["calls"]
    _require(isinstance(calls, list) and (text.strip() or calls))
    _require(calls or body.get("tool_choice") in (None, "auto", "none"))
    _require(len(calls) <= 1 or body.get("parallel_tool_calls", True) is True)
    history = body.get("input", [])
    seen = set() if isinstance(history, str) else {item.get("call_id") for item in history}
    output = []
    if text:
        part = {"type": "output_text", "text": text, "annotations": [], "logprobs": []}
        output.append({"type": "message", "id": _id("msg"), "status": "completed", "role": "assistant",
                       "phase": "commentary" if calls else "final_answer", "content": [part]})
    for call in calls:
        _require(call.keys() == {"id", "name", "input"})
        cid, tool, args = _call_id(call["id"]), tools[call["name"]], call["input"]
        _require(cid not in seen and isinstance(args, dict))
        seen.add(cid)
        item = {"call_id": cid, "name": tool.name, "status": "completed"}
        if tool.namespace is not None:
            item["namespace"] = tool.namespace
        if tool.kind == "custom":
            _require(args.keys() == {"input"})
            item.update(type="custom_tool_call", id=_id("ctc"), input=_string(args["input"]))
        else:
            if tool.name in _SHELL_TOOLS:
                _require(args.get("sandbox_permissions", "use_default") == "use_default")
                _require(not (args.keys() & (_PERMISSION_FIELDS - {"sandbox_permissions"})))
            arguments = _json(args)
            _require(json.loads(arguments) == args)  # No implicit key or container coercions.
            item.update(type="function_call", id=_id("fc"), arguments=arguments)
        output.append(item)
    return output


def encode(body: dict, plan: dict) -> bytes:
    """Validate the entire plan before returning a single UTF-8 SSE stream."""
    try:
        output = _output(body, plan)
        response = {"object": "response", "id": _id("resp"), "created_at": int(time.time()),
                    "model": _string(body.get("model", "")), "error": None, "incomplete_details": None}
        events = []

        def emit(event, **fields):
            data = _json({"type": event, "sequence_number": len(events), **fields})
            events.append(f"event: {event}\ndata: {data}\n\n")

        emit("response.created", response=dict(response, status="in_progress", output=[]))
        for index, item in enumerate(output):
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
        emit("response.completed", response=dict(response, status="completed", output=output, usage=None))
        return "".join(events).encode("utf-8")
    except _INVALID:
        raise LaneError("invalid_response", "Codex 응답 또는 도구 호출 형식이 올바르지 않습니다.") from None

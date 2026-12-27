# SPDX-License-Identifier: 0BSD
# ThreadService wire adapted from codex-bridge backends/dot_thread.py (85448d0)
# and dot_model.py, based on Azathothas/ToolKit dot_bridge @ 6325131 (0BSD).
"""One optional, turn-local read of an image already sent via AddUserMessage."""
from __future__ import annotations

from contextlib import closing, contextmanager, suppress
import http.client
import json
import re

from .errors import LaneError

_NAME = "read_attached_image"
_MAX_CALLS = 32
_MAX_IMAGE_BYTES = 32 * 1024 * 1024  # Cumulative ASCII data URLs, including repeat reads.
_MAX_STREAM = 32 * 1024 * 1024
_MAX_LINE = 4 * 1024 * 1024
_CONNECT_WAIT = 30.0
_IDLE_WAIT = 120.0
_SCOPE = {"threadId", "turnId", "clientUserMessageId"}


def _invalid(*_):
    raise LaneError("invalid_response", "Dot 이미지 도구 요청 또는 응답을 확인할 수 없습니다.") from None


def _unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            _invalid()
        obj[key] = value
    return obj


def _request_id(value):
    # This is the server pause ID, not the provider's execution callId.
    if isinstance(value, dict) and value.keys() == {"integer"}:
        number = value["integer"]
        if type(number) not in (str, int) or not re.fullmatch(r"0|[1-9][0-9]{0,18}", str(number)):
            _invalid()
        return str(number)
    if isinstance(value, dict) and value.keys() == {"string"}:
        value = value["string"]
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_:-]{1,128}", value):
        _invalid()
    return value


class _AttachedTurn:
    """Single-submission transport. Only the caller supplies the local dispatcher."""

    def __init__(self, hosted):
        # Bound by dot._backend after selecting the isolated profile and TLS factory.
        self.hosted = hosted

    @staticmethod
    def decode(raw):
        # Do not let the last of two identity or argument keys win.
        try:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            return json.loads(raw, object_pairs_hook=_unique, parse_constant=_invalid)
        except (ValueError, RecursionError):
            _invalid()

    @contextmanager
    def _attach(self, client, thread, deadline):
        hosted = self.hosted
        headers = dict(client._headers(), Accept="application/x-ndjson")
        body = json.dumps({"method": hosted.PREFIX + "Attach", "request": {"threadId": thread}}).encode()
        context = hosted.dot_refresh.https_context()
        timeout = min(_CONNECT_WAIT, hosted._remaining(deadline))
        with closing(http.client.HTTPSConnection(hosted.HOST, timeout=timeout, context=context)) as conn:
            conn.request("POST", "/grpc", body, headers)
            sock = conn.sock
            with conn.getresponse() as response:
                if response.status != 200:
                    raise hosted.backend.Unavailable(f"attach_http_{response.status}")
                if response.length == 0 or response.getheader("Content-Encoding", "identity") != "identity":
                    _invalid()
                # Headers first, then submit on the normal RPC connection. Early events stay
                # buffered until the admission is verified; no reader thread can outlive us.
                yield self._events(response, sock, deadline)

    def _events(self, response, sock, deadline):
        remaining = _MAX_STREAM
        partial = b""
        while remaining:
            sock.settimeout(min(_IDLE_WAIT, self.hosted._remaining(deadline)))
            # read1 returns available data even when the server is paused waiting for our RPC.
            chunk = response.read1(min(65536, remaining))
            if not chunk:
                _invalid()  # No replay or reconnect on a truncated stream.
            remaining -= len(chunk)
            lines = chunk.split(b"\n")
            lines[0] = partial + lines[0]
            partial = lines.pop()
            if len(partial) > _MAX_LINE:
                _invalid()
            for line in lines:
                self.hosted._remaining(deadline)
                if len(line) > _MAX_LINE:
                    _invalid()
                if line.strip():
                    yield self.decode(line)
        _invalid()

    def _call(self, server, thread, turn, message):
        if not isinstance(server, dict) or server.keys() != {"itemToolCall"}:
            _invalid()
        body = server["itemToolCall"]
        if not isinstance(body, dict) or body.keys() - _SCOPE - {"id", "params"}:
            _invalid()
        params = body.get("params")
        if not isinstance(params, dict) or params.keys() - _SCOPE - {"tool", "arguments", "callId"}:
            _invalid()
        tool = params.get("tool")
        if not {"threadId", "turnId"} <= body.keys() | params.keys() or not isinstance(tool, str):
            _invalid()
        for record in (body, params):
            self.hosted.fork._scope(record, thread, turn, message)
        rid = _request_id(body.get("id"))
        call = params.get("callId")
        if "callId" in params and (not isinstance(call, str) or not 0 < len(call) <= 256):
            _invalid()
        args = params.get("arguments")
        if isinstance(args, str):
            args = self.decode(args)
        if not isinstance(args, dict) or not 0 < len(tool) <= 128:
            _invalid()
        return rid, call, tool, args

    def _completed(self, notification, thread, turn, message):
        if not isinstance(notification, dict) or len(notification) != 1:
            _invalid()
        key, body = next(iter(notification.items()))
        if not isinstance(body, dict) or key in ("error", "threadArchived", "threadClosed", "threadDeleted"):
            _invalid()
        if key != "turnCompleted":
            return False
        params = body.get("params", body)
        if not isinstance(params, dict):
            _invalid()
        ended = self.hosted._id(params, "turn")
        if ended != turn:  # Attach can replay an older turnCompleted during the next turn.
            return False
        snapshot = params.get("turn", params)
        for record in (body, params, snapshot):
            self.hosted.fork._scope(record, thread, turn, message)
        if snapshot.get("status") not in ("TURN_STATUS_COMPLETED", "COMPLETED") or snapshot.get("error"):
            _invalid()
        return True

    def _serve(self, client, events, thread, turn, message, dispatch, deadline):
        seen = {}
        calls = 0
        for event in events:
            if not isinstance(event, dict) or event.keys() != {"result"}:
                _invalid()
            result = event["result"]
            if not isinstance(result, dict) or len(result) != 1:
                _invalid()
            if "notification" in result:
                if self._completed(result["notification"], thread, turn, message):
                    return
                continue
            calls += 1
            if calls > _MAX_CALLS:
                _invalid()
            rid, call, tool, args = self._call(result.get("serverRequest"), thread, turn, message)
            key = (call, tool, json.dumps(args, sort_keys=True, allow_nan=False))
            if rid in seen:
                if seen[rid] != key:
                    _invalid()
                continue  # Identical replay. Never resend even the refusal.
            if call is not None and any(previous[0] == call for previous in seen.values()):
                _invalid()
            seen[rid] = key
            success, item = dispatch(tool, args)
            reply = client._turn_rpc("RespondServerRequest", {
                "threadId": thread, "requestId": rid,
                "result": {"dynamicToolCallResponse": {"contentItems": {"values": [item]}, "success": success}},
            }, deadline)
            self.hosted.fork._scope(reply, thread, turn, message)
            if "turn" in reply and self.hosted._id(reply, "turn") != turn:
                _invalid()
            for name in ("requestId", "request_id"):
                if name in reply and _request_id(reply[name]) != rid:
                    _invalid()
        _invalid()

    def _run(self, client, request, deadline, dispatch):
        thread = request["threadId"]
        with self._attach(client, thread, deadline) as events:
            turn = client._submit(request, deadline)
            try:
                self._serve(client, events, thread, turn, request["clientUserMessageId"], dispatch, deadline)
            except BaseException:
                # Only an unambiguously admitted turn is ours to interrupt. No tool or turn retry.
                with suppress(Exception):
                    client.rpc("InterruptTurn", {"threadId": thread, "turnId": turn}, timeout=5)
                raise
        return turn  # Client.ask now verifies ListTurns and reads the final ListItems as usual.


class ImageTool(_AttachedTurn):
    @staticmethod
    def spec():
        return {"function": {
            "name": _NAME,
            "description": "Read one image from the current user message by zero-based image order, including PDF pages.",
            "inputSchema": {"type": "object", "additionalProperties": False, "required": ["index"],
                            "properties": {"index": {"type": "integer", "minimum": 0}}},
        }}

    def run(self, client, request, deadline):
        # Only this validated UserInput, never prompt text, filenames, a pool or history.
        images = tuple(v["image"]["image"]["url"] for v in request["input"]["values"] if "image" in v)
        budget = _MAX_IMAGE_BYTES

        def dispatch(tool, args):
            nonlocal budget
            if tool != _NAME or args.keys() != {"index"} or type(args["index"]) is not int:
                _invalid()
            index = args["index"]
            if not 0 <= index < len(images):
                return False, {"inputText": {"text": "No image at this index in the current message."}}
            url = images[index]
            budget -= len(url)
            if budget < 0:
                _invalid()
            return True, {"inputImage": {"imageUrl": url}}

        return self._run(client, request, deadline, dispatch)

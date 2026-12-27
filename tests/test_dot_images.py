"""Offline replay of the Dot ThreadService wire, including a live chunked HTTP pause."""
from __future__ import annotations

import http.client
import http.server
import io
import json
import os
from pathlib import Path
import ssl
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from bridge_mcp import dot, dot_images
from bridge_mcp.errors import LaneError

LANE = "dot_astra"
THREAD = "hosted-1"
STARTED = "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_STARTED"
TOOL = "read_attached_image"
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR42mNgAAAAAgAB5Sfe/AAAAABJRU5ErkJggg=="
GIF = "R0lGODdhAQABAIEAAAAAAAAAAAAAAAAAACwAAAAAAQABAAAIBAABBAQAOw=="
PAGE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}
PHOTO = {"type": "image", "source": {"type": "base64", "media_type": "image/gif", "data": GIF}}
PAGE_URL = "data:image/png;base64," + PNG
PHOTO_URL = "data:image/gif;base64," + GIF
BLOCKS = [PHOTO, {"type": "text", "text": "[Attachment: sample.pdf]"}, PAGE,
          {"type": "text", "text": "private prompt"}]


# Sanitized shape from codex-bridge backends/dot_thread.py and tests/test_dot_model.py (0BSD).
def call(rid="req-1", index=0, turn="turn-1", **changes):
    params = {"threadId": THREAD, "turnId": turn, "tool": TOOL, "callId": "exec-" + rid,
              "arguments": json.dumps({"index": index})}
    params.update(changes)
    return {"result": {"serverRequest": {"itemToolCall": {"id": {"string": rid}, "params": params}}}}


def completed(turn="turn-1", **changes):
    params = {"threadId": THREAD, "turn": {"id": turn, "status": "TURN_STATUS_COMPLETED"}}
    params.update(changes)
    return {"result": {"notification": {"turnCompleted": {"params": params}}}}


def ndjson(*events):
    return b"".join(json.dumps(event).encode() + b"\n" for event in events)


class DotImageTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, dict.fromkeys(
            ("BRIDGE_MCP_HOME", "HOME", "USERPROFILE", "CODEX_BRIDGE_HOME"), str(home))))
        vendor = Path(__file__).resolve().parents[1] / "vendor" / "bridge"
        self.enterContext(patch.object(sys, "path", [str(vendor), *sys.path]))
        self.enterContext(patch("http.client.HTTPSConnection", self.connection))
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.enterContext(patch.object(dot.tls, "context", return_value=self.context))
        self.hosted, login = self.enterContext(dot._backend(home / "dot"))
        login.profile().mkdir(parents=True)
        for filename in ("auth.json", "account.sha256"):
            (login.profile() / filename).touch()
        self.auth = Mock(return_value=("dummy-authorization", "dummy-account"))
        self.enterContext(patch.object(login, "authorize", return_value=self.auth))
        self.enterContext(patch.object(self.hosted.Client, "aeon_id", return_value="aeon"))
        self.clock = SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: None)
        self.enterContext(patch.object(self.hosted, "time", self.clock))
        self.history = []
        self.streams = []
        self.replies = {"Prewarm": {"threadId": THREAD}, "Resume": {}, "RespondServerRequest": {},
                        "InterruptTurn": {}, "ArchiveThread": {}}
        self.stage("turn-1", call())

    def stage(self, turn, *events):
        self.replies.update({
            "Attach": ndjson(*events, completed(turn)),
            "AddUserMessage": {"threadId": THREAD, "turn": {"id": turn}, "admissionOutcome": STARTED},
            "ListTurns": {"data": {"values": [{"id": turn, "status": "TURN_STATUS_COMPLETED"}]}},
            "ListItems": {"data": {"values": [{"turnId": turn, "agentMessage": {"text": "draft"}},
                                               {"turnId": turn, "item": {"agentMessage": {"text": "final"}}}]}},
        })

    def record(self, verb, path, body, headers):
        self.assertEqual((verb, path), ("POST", "/grpc"))
        payload = json.loads(body)
        self.assertTrue(payload["method"].startswith(self.hosted.PREFIX))
        method = payload["method"].removeprefix(self.hosted.PREFIX)
        self.assertEqual(headers["Authorization"], "dummy-authorization")
        self.assertEqual(headers["ChatGPT-Account-Id"], "dummy-account")
        self.assertEqual(headers["Accept"], "application/x-ndjson" if method == "Attach" else "application/json")
        self.history.append((method, payload["request"]))
        return method

    def connection(self, host, *, timeout, context):
        self.assertIs(context, self.context)
        self.assertEqual(host, self.hosted.HOST)
        self.assertTrue(0 < timeout <= 60)
        conn = Mock()

        def request(*args):
            method = self.record(*args)
            reply = self.replies[method]
            if isinstance(reply, Exception):
                conn.getresponse.side_effect = reply
                return
            status = reply if isinstance(reply, int) else 200
            raw = reply if isinstance(reply, bytes) else json.dumps({"response": reply}).encode()
            stream = io.BytesIO(raw)
            stream.status, stream.length = status, len(raw)
            stream.getheader = lambda key, default: default
            conn.getresponse.return_value = stream
            if method == "Attach":
                self.streams.append(stream)

        conn.request.side_effect = request
        return conn

    def requests(self, method):
        return [req for name, req in self.history if name == method]

    def methods(self):
        return [method for method, _ in self.history]

    def responses(self):
        return [req["result"]["dynamicToolCallResponse"] for req in self.requests("RespondServerRequest")]

    def test_real_streaming_loopback_http(self):
        # Run every RPC through real HTTPConnection sockets on loopback. Flush early NDJSON
        # before the admission reply; the server then blocks until the matching tool response.
        case = self
        added, pushed, answered, disconnected = (threading.Event() for _ in range(4))
        errors = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def push(self, data):
                self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
                self.wfile.flush()

            def do_POST(self):
                self.close_connection = True
                self.connection.settimeout(4)
                try:
                    body = self.rfile.read(int(self.headers["Content-Length"]))
                    method = case.record(self.command, self.path, body, self.headers)
                    self.send_response(200)
                    if method == "Attach":
                        self.send_header("Content-Type", "application/x-ndjson")
                        self.send_header("Transfer-Encoding", "chunked")
                        self.end_headers()
                        case.assertTrue(added.wait(4))
                        first = ndjson(completed("turn-old"), call(index=1))
                        self.push(b"\r\n" + first[:27])
                        self.push(first[27:-2])
                        self.push(first[-2:])
                        pushed.set()
                        case.assertTrue(answered.wait(4))
                        self.push(ndjson(completed()))
                        # Keep the stream open: the adapter must not buffer until EOF.
                        case.assertEqual(self.connection.recv(1), b"")
                        disconnected.set()
                        return
                    if method == "AddUserMessage":
                        added.set()
                        case.assertTrue(pushed.wait(4))
                    elif method == "RespondServerRequest":
                        answered.set()
                    payload = json.dumps({"response": case.replies[method]}).encode()
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except Exception as exc:
                    errors.append(type(exc).__name__)

        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            def local(host, *, timeout, context):
                self.assertEqual(host, self.hosted.HOST)
                self.assertIs(context, self.context)
                return http.client.HTTPConnection(*server.server_address, timeout=min(timeout, 4))

            worker = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            worker.start()
            try:
                with patch("http.client.HTTPSConnection", local), patch.object(dot_images, "_IDLE_WAIT", 4):
                    answer = dot.generate(LANE, BLOCKS, "max", image_tool=True)
                self.assertTrue(disconnected.wait(4))
                self.assertEqual(errors, [])
            finally:
                server.shutdown()
                worker.join(4)
        self.assertEqual(answer, "final")
        self.assertEqual(self.methods(), ["Prewarm", "Resume", "Attach", "AddUserMessage", "RespondServerRequest",
                                          "ListTurns", "ListItems", "ArchiveThread"])
        self.assertEqual(self.auth.call_count, len(self.history))
        prewarm = self.requests("Prewarm")[0]
        self.assertEqual(prewarm["sandbox"], "SANDBOX_MODE_READ_ONLY")
        self.assertIs(prewarm["config"]["features"]["flags"]["apps"], False)
        spec, = prewarm["dynamicTools"]["values"]
        self.assertEqual(spec["function"]["name"], TOOL)
        self.assertEqual(spec["function"]["inputSchema"], {
            "type": "object", "required": ["index"], "additionalProperties": False,
            "properties": {"index": {"type": "integer", "minimum": 0}},
        })
        self.assertEqual(self.requests("Attach"), [{"threadId": THREAD}])
        sent = self.requests("AddUserMessage")[0]
        self.assertEqual((sent["model"], sent["effort"]), (dot.MODEL, "max"))
        self.assertEqual(sent["input"]["values"], [
            {"image": {"image": {"url": PHOTO_URL, "detail": "IMAGE_DETAIL_AUTO"}}},
            {"text": {"text": "[Attachment: sample.pdf]"}},
            {"image": {"image": {"url": PAGE_URL, "detail": "IMAGE_DETAIL_AUTO"}}},
            {"text": {"text": "private prompt"}},
        ])
        self.assertEqual(self.requests("RespondServerRequest"), [{
            "threadId": THREAD, "requestId": "req-1", "result": {"dynamicToolCallResponse": {
                "success": True, "contentItems": {"values": [{"inputImage": {"imageUrl": PAGE_URL}}]},
            }},
        }])
        print("Loopback HTTP chunked NDJSON:", " -> ".join(self.methods()),
              "| direct=GIF,PNG index=1 reply=matching-PNG client-closed=True")

    def test_default_off_and_non_boolean_rejected(self):
        for prompt in ("text", BLOCKS):
            self.assertEqual(dot.generate(LANE, prompt), "final")
        self.assertTrue(all("dynamicTools" not in p for p in self.requests("Prewarm")))
        self.assertNotIn("Attach", self.methods())
        self.assertNotIn("RespondServerRequest", self.methods())
        self.history.clear()
        for flag in ("true", 1, {}, None):
            with self.assertRaises(LaneError):
                dot.generate(LANE, BLOCKS, image_tool=flag)
        with self.assertRaises(LaneError):
            dot.generate(LANE, [{"type": "image", "source": {"type": "url", "url": "https://invalid"}}],
                         image_tool=True)
        self.assertEqual(self.history, [])

    def test_session_rebinds_current_images_only_even_on_text_followup(self):
        first = dot.generate_session(LANE, BLOCKS, image_tool=True)
        self.assertEqual(first, {"thread_id": THREAD, "text": "final"})
        self.stage("turn-2", completed("turn-1"), call(turn="turn-2", arguments={"index": 0}),
                   call("r2", 1, "turn-2"), call("r3", -1, "turn-2"))
        dot.generate_session(LANE, [PAGE], thread_id=THREAD, image_tool=True)
        self.stage("turn-3", call(turn="turn-3"))
        dot.generate_session(LANE, "private prompt", thread_id=THREAD, image_tool=True)
        self.assertEqual(self.methods().count("Prewarm"), 1)
        self.assertEqual(self.methods().count("Attach"), 3)
        self.assertEqual(self.methods().count("AddUserMessage"), 3)
        self.assertNotIn("ArchiveThread", self.methods())
        self.assertEqual([r["success"] for r in self.responses()], [True, True, False, False, False])
        for reply, url in zip(self.responses(), (PHOTO_URL, PAGE_URL)):
            self.assertEqual(reply["contentItems"]["values"], [{"inputImage": {"imageUrl": url}}])
        for reply in self.responses()[2:]:
            self.assertNotIn("inputImage", json.dumps(reply))
            self.assertNotIn("private prompt", json.dumps(reply))
        self.assertTrue(all(stream.closed for stream in self.streams))

    def test_enabled_but_unused_no_extra_turn(self):
        self.stage("turn-1", completed("previous"))
        self.assertEqual(dot.generate(LANE, "plain", image_tool=True), "final")
        self.assertEqual(self.methods(), ["Prewarm", "Resume", "Attach", "AddUserMessage",
                                          "ListTurns", "ListItems", "ArchiveThread"])

    def test_replayed_request_responds_once_and_parallel_distinct_ids_work(self):
        second = call("r2", 1)
        second["result"]["serverRequest"]["itemToolCall"]["id"] = {"integer": 42}
        self.stage("turn-1", call(), call(), second)
        self.assertEqual(dot.generate(LANE, BLOCKS, image_tool=True), "final")
        self.assertEqual([r["requestId"] for r in self.requests("RespondServerRequest")], ["req-1", "42"])
        self.assertEqual([r["contentItems"]["values"][0]["inputImage"]["imageUrl"] for r in self.responses()],
                         [PHOTO_URL, PAGE_URL])

    def fail_turn(self, responses=0, *, existing=False):
        self.history.clear()
        with self.assertRaises(LaneError) as raised:
            dot.generate_session(LANE, BLOCKS, thread_id=THREAD if existing else None, image_tool=True)
        for marker in ("private", "dummy", PNG, GIF, THREAD):
            self.assertNotIn(marker, str(raised.exception))
        self.assertLessEqual(self.methods().count("AddUserMessage"), 1)
        self.assertEqual(len(self.responses()), responses)
        self.assertEqual(len(self.requests("ArchiveThread")), 0 if existing else 1)
        self.assertTrue(all(stream.closed for stream in self.streams))
        return raised.exception.code

    def test_invalid_scope_request_arguments_and_non_image_tools_stop(self):
        bad = [call(turn="turn-old"), call(threadId="other"), call(clientUserMessageId="other"),
               call(tool="exec_command"), call(tool="read_file"), call(arguments={"index": 0, "path": "private"}),
               call(arguments={"url": "https://invalid"}), call(arguments='{"index":0,"index":1}'),
               call(arguments="not-json"), call(arguments=[]), call(callId=None), call(requestId="other"),
               {"result": {"serverRequest": {"commandApproval": {}}}}, {"error": "private"},
               {"result": dict(call()["result"], **completed()["result"])}, completed(threadId="other")]
        bad.extend(call(index=value) for value in (False, True, "0", 0.0, None, {}, [], "private"))
        for value in (None, True, "", {"string": ""}, {"integer": False}, {"string": "ok", "integer": 1}):
            event = call()
            event["result"]["serverRequest"]["itemToolCall"]["id"] = value
            bad.append(event)
        for key in ("turnId", "threadId"):
            event = call()
            event["result"]["serverRequest"]["itemToolCall"]["params"].pop(key)
            bad.append(event)
            event = call()
            event["result"]["serverRequest"]["itemToolCall"][key] = "conflicting"
            bad.append(event)
        for event in bad:
            with self.subTest(event=event):
                self.stage("turn-1", event)
                self.fail_turn(existing=True)
                self.assertEqual(self.methods(), ["Resume", "Attach", "AddUserMessage", "InterruptTurn"])
                self.assertEqual(self.requests("InterruptTurn"), [{"threadId": THREAD, "turnId": "turn-1"}])

    def test_conflicting_replay_stops_before_second_response(self):
        for other in (call(index=1), call(callId="different"), call("new", callId="exec-req-1"), call(index=False)):
            with self.subTest(event=other):
                self.stage("turn-1", call(), other)
                self.fail_turn(1)
                self.assertEqual(self.methods()[-2:], ["InterruptTurn", "ArchiveThread"])

    def test_bad_admission_never_discloses_or_interrupts_unverified_turn(self):
        good = self.replies["AddUserMessage"]
        for reply in (503, {"turnId": "turn-1"}, dict(good, admissionOutcome="NOT_STARTED"),
                      dict(good, admissionOutcome=STARTED.replace("STARTED", "STEERED")),
                      dict(good, threadId="wrong"), dict(good, clientUserMessageId="other"),
                      dict(good, turnId="different"), dict(good, turn={"id": "turn-1", "threadId": "other"}),
                      b'{"response":{"turnId":"unknown","turnId":"turn-1","admissionOutcome":"' + STARTED.encode() + b'"}}',
                      json.dumps({"threadId": "other", "response": good}).encode()):
            with self.subTest(reply=reply), patch.dict(self.replies, AddUserMessage=reply):
                self.fail_turn()
                self.assertEqual(self.methods(), ["Prewarm", "Resume", "Attach", "AddUserMessage", "ArchiveThread"])

    def test_after_send_failure_never_resubmits_or_discloses_diagnostics(self):
        for reply in (503, http.client.RemoteDisconnected("private"), {"error": "private"}, {"success": False},
                      {"requestId": "wrong"}, {"turnId": "wrong"}, {"threadId": "wrong"}):
            with self.subTest(reply=reply), patch.dict(self.replies, RespondServerRequest=reply,
                                                       InterruptTurn=503, ArchiveThread=503):
                self.fail_turn(1)
                self.assertEqual(self.methods(), ["Prewarm", "Resume", "Attach", "AddUserMessage",
                                                  "RespondServerRequest", "InterruptTurn", "ArchiveThread"])
        with patch.dict(self.replies, ListItems={"data": {"values": [{"turnId": "old", "agentMessage": {}}]}}):
            self.fail_turn(1)
            self.assertEqual(self.methods()[-2:], ["ListItems", "ArchiveThread"])
        with patch.dict(self.replies, ListItems={"data": {"values": [{"agentMessage": {"text": "x" * 256001}}]}}):
            self.assertEqual(self.fail_turn(1), "answer_limit")

    def test_stream_errors_timeouts_and_limits(self):
        for reply, code in ((403, "access_denied"), (ssl.SSLCertVerificationError("private"), "tls_error"),
                            (TimeoutError("private"), "timeout")):
            with self.subTest(error=code), patch.dict(self.replies, Attach=reply):
                self.assertEqual(self.fail_turn(), code)
                self.assertEqual(self.methods(), ["Prewarm", "Resume", "Attach", "ArchiveThread"])
        for data in (b"{broken}\n", b"\xff\n", b"{\"result\":", b"\n", ndjson({"result": {}})):
            with self.subTest(data=data), patch.dict(self.replies, Attach=data):
                self.fail_turn()
                self.assertEqual(self.methods()[-2:], ["InterruptTurn", "ArchiveThread"])
        self.stage("turn-1", call(), call("r2"))
        for name, limit, replies in (("_MAX_LINE", 16, 0), ("_MAX_STREAM", 16, 0),
                                     ("_MAX_CALLS", 1, 1), ("_MAX_IMAGE_BYTES", len(PHOTO_URL), 1)):
            with self.subTest(limit=name), patch.object(dot_images, name, limit):
                self.fail_turn(replies)
                self.assertEqual(self.methods()[-2:], ["InterruptTurn", "ArchiveThread"])
        with patch.dict(self.replies, Attach=ndjson(call())):  # Truncated just after a successful tool reply.
            self.fail_turn(1)
            self.assertEqual(self.methods()[-2:], ["InterruptTurn", "ArchiveThread"])
        original = dot_images._AttachedTurn._events

        def idle(tool, response, sock, deadline):
            response.read1 = Mock(side_effect=TimeoutError("private"))
            yield from original(tool, response, sock, deadline)

        with patch.object(dot_images._AttachedTurn, "_events", idle):
            self.assertEqual(self.fail_turn(), "timeout")
            self.assertEqual(self.methods()[-3:], ["AddUserMessage", "InterruptTurn", "ArchiveThread"])

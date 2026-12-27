"""Offline AddUserMessage wire and parent-owned Dot session tests."""
import json
import os
from pathlib import Path
import ssl
import sys
import tempfile
import unittest
from unittest.mock import patch

from bridge_mcp import dot
from bridge_mcp.errors import LaneError


LANE = "dot_astra"
THREAD = "hosted-1"
# One pixel, encoded locally. No image library or filesystem attachment needed.
IMAGES = {
    "image/png": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR42mNgAAAAAgAB5Sfe/AAAAABJRU5ErkJggg==",
    "image/gif": "R0lGODdhAQABAIEAAAAAAAAAAAAAAAAAACwAAAAAAQABAAAIBAABBAQAOw==",
    "image/webp": "UklGRiQAAABXRUJQVlA4IBgAAAAwAQCdASoBAAEAAUAmJaQAA3AA/v02aAA=",
    "image/jpeg": ("/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwc"
                   "KDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAAAAAAAAAACP/EABQQAQAAAAAAAAAA"
                   "AAAAAAAAAAD/2gAIAQEAAD8AP7//2Q=="),
}


def text(value):
    return {"type": "text", "text": value}


def image(media_type="image/png", **changes):
    source = {"type": "base64", "media_type": media_type, "data": IMAGES.get(media_type, "YQ==")}
    return {"type": "image", "source": dict(source, **changes)}


def wire_image(media_type):
    url = f"data:{media_type};base64,{IMAGES[media_type]}"
    return {"image": {"image": {"url": url, "detail": "IMAGE_DETAIL_AUTO"}}}


class DotMediaTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        env = dict.fromkeys(("BRIDGE_MCP_HOME", "USERPROFILE", "HOME", "CODEX_BRIDGE_HOME"), str(home))
        vendor = Path(__file__).resolve().parents[1] / "vendor" / "bridge"
        self.enterContext(patch.dict(os.environ, env))
        self.enterContext(patch.object(sys, "path", [str(vendor), *sys.path]))
        self.enterContext(patch("http.client.HTTPSConnection", side_effect=AssertionError("network")))
        self.enterContext(patch("httpx.Client", side_effect=AssertionError("network")))
        self.root = home / "dot"
        self.hosted, login = self.enterContext(dot._backend(self.root))
        login.profile().mkdir(parents=True)
        for name in ("auth.json", "account.sha256"):
            (login.profile() / name).touch()
        self.authorize = self.enterContext(patch.object(login, "authorize", return_value=lambda: ("dummy", "dummy")))
        self.enterContext(patch.object(self.hosted.Client, "aeon_id", return_value="aeon"))
        self.enterContext(patch.object(self.hosted.Client, "_https", side_effect=self.transport))
        self.enterContext(patch.object(self.hosted.time, "sleep"))
        self.calls = []
        self.replies = {"Prewarm": {"threadId": THREAD}, "Resume": {}, "ArchiveThread": {}}
        self.reply("turn-1", "first\n")

    def reply(self, turn, answer):
        self.replies.update({
            "AddUserMessage": {"turnId": turn, "threadId": THREAD},
            "ListTurns": {"data": {"values": [{"id": turn, "status": "COMPLETED"}]}},
            "ListItems": {"data": {"values": [{"turnId": turn, "item": {"agentMessage": {"text": answer}}}]}},
        })

    def transport(self, body, headers, timeout):
        payload = json.loads(body)
        method = payload["method"].removeprefix(self.hosted.PREFIX)
        self.calls.append((method, payload["request"]))
        response = self.replies[method]
        if isinstance(response, Exception):
            raise response
        if isinstance(response, int):
            return response, b""
        return 200, json.dumps({"response": response}).encode()

    def methods(self):
        return [method for method, _ in self.calls]

    def test_session_wire(self):
        blocks = [text("  첫 줄\n"), text("second "), image(), text("between"), image("image/gif"), text("end")]
        first = dot.generate_session(LANE, blocks, "middle")
        self.assertEqual(first, {"text": "first\n", "thread_id": THREAD})
        self.reply("turn-2", "  follow-up  ")
        self.replies["ListTurns"]["data"]["values"].insert(0, {"id": "turn-1", "status": "FAILED"})
        result = dot.generate_session(LANE, " next\n", "high", thread_id=first["thread_id"])
        self.assertEqual(result, {"text": "  follow-up  ", "thread_id": THREAD})
        turn = ["Resume", "AddUserMessage", "ListTurns", "ListItems"]
        self.assertEqual(self.methods(), ["Prewarm"] + turn * 2)
        self.assertIsNone(dot.close_session(result["thread_id"]))
        self.assertEqual(self.methods(), ["Prewarm"] + turn * 2 + ["ArchiveThread"])
        self.assertEqual(self.calls[-1][1], {"threadId": THREAD})
        self.assertTrue(all(req["threadId"] == THREAD for _, req in self.calls[1:]))
        self.assertEqual([req["turnId"] for method, req in self.calls if method == "ListItems"], ["turn-1", "turn-2"])
        start, followup = [req for method, req in self.calls if method == "AddUserMessage"]
        self.assertNotEqual(start["clientUserMessageId"], followup["clientUserMessageId"])
        self.assertEqual([start["effort"], followup["effort"]], ["medium", "high"])
        for req in (self.calls[0][1], start, followup):
            self.assertEqual(req["model"], "gpt-6.2-astra")
        self.assertEqual(start["input"], {"values": [
            {"text": {"text": "  첫 줄\n\n\nsecond "}}, wire_image("image/png"), {"text": {"text": "between"}},
            wire_image("image/gif"), {"text": {"text": "end"}},
        ]})
        self.assertEqual(followup["input"], {"values": [{"text": {"text": " next\n"}}]})
        self.assertFalse((self.root / "hosted.sqlite").exists())

    def test_image_only_one_shot_and_direct_client(self):
        blocks = [image(media) for media in IMAGES]
        self.assertEqual(dot.generate(LANE, blocks), "first\n")
        self.assertEqual(self.methods(), ["Prewarm", "Resume", "AddUserMessage", "ListTurns", "ListItems", "ArchiveThread"])
        self.assertEqual(dict(self.calls)["AddUserMessage"]["input"]["values"], [wire_image(m) for m in IMAGES])
        self.calls.clear()
        self.assertEqual(self.hosted.Client().ask(THREAD, [image()], dot.MODEL, "low"), "first\n")
        self.assertEqual(dict(self.calls)["AddUserMessage"]["input"]["values"], [wire_image("image/png")])

    def test_invalid_input_never_authorizes_or_sends_even_partial_text(self):
        bad = [None, "x", {}, text(None), {"type": "document"}, {"type": "image"}, wire_image("image/png"),
               {"type": "image", "source": {"type": "url", "url": "https://invalid.example"}},
               image("image/svg+xml"), image("application/pdf"), image(path="/tmp/private"), image(type="file"),
               image(data=None), image(data=""), image(data="invalid!"), image(data="file:///private.png"),
               image(data="https://invalid.example"), image(data="data:image/png;base64,YQ==")]
        for prompt in [None, {}, [], [text("")]] + [[text("do not send"), block] for block in bad]:
            with self.subTest(prompt=prompt), self.assertRaises(LaneError) as raised:
                dot.generate(LANE, prompt)
            self.assertEqual(raised.exception.code, "invalid_prompt")
        with self.assertRaises(LaneError):
            dot.generate_session(LANE, [image(data="?")], thread_id=THREAD)
        self.authorize.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_invalid_session_never_creates_resumes_or_archives(self):
        for thread in ["", " ", " a", "a\n", "../a", "a/b", False, 0, {}, []]:
            with self.subTest(thread=thread):
                with self.assertRaises(LaneError):
                    dot.generate_session(LANE, "x", thread_id=thread)
                with self.assertRaises(LaneError):
                    dot.close_session(thread)
        with self.assertRaises(LaneError):
            dot.close_session(None)
        self.authorize.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_failed_continuation_never_replaces_or_archives_existing_thread(self):
        for response in (403, {"threadId": "other"}, {"thread": {"id": "other"}}, {"error": "private"}, {"error": {}}):
            self.calls.clear()
            self.replies["Resume"] = response
            with self.subTest(response=response), self.assertRaises(LaneError) as raised:
                dot.generate_session(LANE, [image()], thread_id=THREAD)
            self.assertNotIn(THREAD, str(raised.exception))
            self.assertEqual(self.methods(), ["Resume"])
        self.calls.clear()
        self.replies.update(Resume={}, AddUserMessage=503)
        with self.assertRaises(LaneError):
            dot.generate_session(LANE, "x", thread_id=THREAD)
        self.assertEqual(self.methods(), ["Resume", "AddUserMessage"])

    def test_failed_new_thread_archived_once_without_resubmission(self):
        for error in (503, ssl.SSLEOFError("private"), {"turnId": "one", "turn": {"id": "two"}}):
            self.calls.clear()
            self.replies.update(AddUserMessage=error, ArchiveThread=503)
            with self.subTest(error=error), self.assertRaises(LaneError) as raised:
                dot.generate_session(LANE, [text("x"), image()])
            self.assertNotIn("private", str(raised.exception))
            self.assertEqual(self.methods(), ["Prewarm", "Resume", "AddUserMessage", "ArchiveThread"])

    def test_ambiguous_or_non_text_replies_fail_closed(self):
        for method, response in [
            ("Prewarm", {"threadId": THREAD, "thread_id": "other"}),
            ("Prewarm", {"threadId": " "}),
            ("AddUserMessage", {"turnId": "turn-1", "threadId": "other"}),
            ("ListTurns", {"data": {"values": [{"id": "turn-1", "status": s} for s in ("COMPLETED", "FAILED")]}}),
            ("ListItems", {"data": {"values": [{"turnId": "previous", "agentMessage": {"text": "wrong"}}]}}),
            ("ListItems", {"data": {"values": [{"clientUserMessageId": "previous",
                                               "item": {"agentMessage": {"text": "wrong"}}}]}}),
            ("ListItems", {"data": {"values": [{"userMessage": {}, "agentMessage": {"text": "wrong"}}]}}),
            ("ListItems", {"data": {"values": [{"agentMessage": {"text": "draft"}},
                                               {"agentMessage": {"content": [{"type": "image"}]}}]}}),
            ("ListItems", {"data": {"values": [{"agentMessage": {"text": "one"},
                                                "item": {"agentMessage": {"text": "two"}}}]}}),
        ]:
            with self.subTest(method=method, response=response), patch.dict(self.replies, {method: response}):
                self.calls.clear()
                with self.assertRaises(LaneError) as raised:
                    dot.generate_session(LANE, [image()])
                self.assertEqual(raised.exception.code, "invalid_response")
                if method == "Prewarm":
                    self.assertEqual(self.methods(), ["Prewarm"])
                else:
                    self.assertEqual(self.methods().count("AddUserMessage"), 1)
                    self.assertEqual(self.methods()[-1], "ArchiveThread")

    def test_close_reports_failure_once_and_respects_login_guard(self):
        self.replies["ArchiveThread"] = 403
        with self.assertRaises(LaneError) as raised:
            dot.close_session(THREAD)
        self.assertEqual(raised.exception.code, "access_denied")
        self.assertEqual(self.methods(), ["ArchiveThread"])
        with patch.object(dot, "_ready", return_value=False):
            with self.assertRaises(LaneError) as raised:
                dot.close_session(THREAD)
            self.assertEqual(raised.exception.code, "auth_required")
            with self.assertRaises(LaneError):
                dot.generate_session(LANE, "x", thread_id=THREAD)
        self.assertEqual(self.methods(), ["ArchiveThread"])

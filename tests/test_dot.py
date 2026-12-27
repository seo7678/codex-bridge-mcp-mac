"""Offline contract tests. No credentials, browser, network or real jobs."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from bridge_mcp import dot
from bridge_mcp.errors import LaneError


class DotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.profile = self.home / "dot" / "login"
        vendor = Path(__file__).resolve().parents[1] / "vendor" / "bridge"
        env = dict.fromkeys(("BRIDGE_MCP_HOME", "USERPROFILE", "HOME", "CODEX_BRIDGE_HOME"), str(self.home))
        for manager in (patch.dict(os.environ, env), patch.object(sys, "path", [str(vendor), *sys.path]),
                        patch("http.client.HTTPSConnection", side_effect=AssertionError("network"))):
            manager.start()
            self.addCleanup(manager.stop)

    def configure(self):
        self.profile.mkdir(parents=True)
        for filename in ("account.sha256", "auth.json"):
            (self.profile / filename).touch()

    def test_status_and_missing_login_are_read_only(self):
        self.assertFalse(dot.status("dot_astra")["configured"])
        with self.assertRaises(LaneError) as raised:
            dot.generate("dot_astra", "test")
        self.assertEqual(raised.exception.code, "auth_required")
        self.assertEqual(list(self.home.iterdir()), [])
        self.configure()
        with patch.object(Path, "read_text", side_effect=AssertionError("credential read")):
            self.assertTrue(dot.status("dot_astra")["configured"])

    def test_invalid_lane_or_home(self):
        with self.assertRaises(LaneError):
            dot.generate("other", "prompt")
        with patch.dict(os.environ, {"BRIDGE_MCP_HOME": str(self.home / "elsewhere")}):
            self.assertFalse(dot.status("dot_astra")["configured"])
            with self.assertRaises(LaneError):
                dot.generate("dot_astra", "prompt")

    def test_hosted_wire(self):
        self.configure()
        prompt = "  한글\n두 번째 줄 "
        calls = []
        replies = {
            "Prewarm": {"threadId": "thread"},
            "Resume": {},
            "AddUserMessage": {"turnId": "turn"},
            "ListTurns": {"data": {"values": [{"id": "turn", "status": "COMPLETED"}]}},
            "ListItems": {"data": {"values": [{"item": {"agentMessage": {"text": "정답\n"}}}]}},
            "ArchiveThread": {},
        }

        def transport(_client, body, headers, timeout):
            payload = json.loads(body)
            method = payload["method"].split("/")[-1]
            calls.append((method, payload["request"]))
            return 200, json.dumps({"response": replies[method]}).encode()

        with dot._backend(self.home / "dot") as (hosted, login):
            self.assertEqual(login.profile(), self.profile)
            with (patch.object(login, "authorize", return_value=lambda: ("dummy", "dummy")),
                  patch.object(hosted.Client, "aeon_id", return_value="aeon"),
                  patch.object(hosted.Client, "_https", transport),
                  patch.object(hosted.time, "sleep")):
                self.assertEqual(dot.generate("dot_astra", prompt), "정답\n")
        self.assertEqual([method for method, _ in calls], list(replies))
        requests = dict(calls)
        self.assertNotIn("dynamicTools", requests["Prewarm"])
        self.assertFalse(requests["Prewarm"]["config"]["features"]["flags"]["apps"])
        for method in ("Prewarm", "AddUserMessage"):
            self.assertEqual(requests[method]["model"], "gpt-6.2-astra")
        self.assertEqual(requests["AddUserMessage"]["effort"], "medium")
        self.assertEqual(requests["AddUserMessage"]["input"]["values"], [{"text": {"text": prompt}}])
        self.assertEqual(requests["ArchiveThread"], {"threadId": "thread"})
        self.assertFalse((self.home / "dot" / "hosted.sqlite").exists())

    def test_archive_on_failure_and_no_fallback(self):
        self.configure()
        with dot._backend(self.home / "dot") as (hosted, _), patch.object(hosted, "Client") as factory:
            client = factory.return_value
            client.create.return_value = "thread"
            client.ask.side_effect = hosted.backend.Unavailable("private provider message")
            client.archive.side_effect = OSError("private archive message")
            with self.assertRaises(LaneError) as raised:
                dot.generate("dot_astra", "prompt")
            self.assertNotIn("private", str(raised.exception))
            client.create.assert_called_once()
            client.ask.assert_called_once()
            client.archive.assert_called_once_with("thread")

    def test_dot_levels_and_62_only(self):
        self.configure()
        with dot._backend(self.home / "dot") as (hosted, _), patch.object(hosted, "Client") as factory:
            self.assertEqual(set(hosted.MODELS.values()), {"gpt-6.2-astra"})
            client = factory.return_value
            client.create.return_value = "thread"
            client.ask.return_value = "ok"
            for level in ("low", "medium", "middle", "high", "xhigh", "max", "ultra"):
                with self.subTest(level=level):
                    self.assertEqual(dot.generate("dot_astra", "prompt", level), "ok")
                    client.create.assert_called_with("gpt-6.2-astra")
                    client.ask.assert_called_with("thread", "prompt", "gpt-6.2-astra",
                                                  "medium" if level == "middle" else level)
            with self.assertRaises(LaneError):
                dot.generate("dot_astra", "prompt", "persistent")
            self.assertEqual(client.create.call_count, 7)

"""Exercise the copied CLI JSON and Go SSE adapters without external requests."""
import asyncio
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from bridge_mcp import deepseek
from bridge_mcp.errors import LaneError


class DeepSeekTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = root
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(root), "USERPROFILE": str(root), "PATH": "",
            "BRIDGE_MCP_HOME": str(root), "CODEX_BRIDGE_HOME": str(root),
            "BRIDGE_MCP_OPENDESIGN_KEY": "test-secret",
            "BRIDGE_MCP_ALLOW_OPENDESIGN_GO": "1",
            "OPENCODE_API_KEY": "must-never-use",
        }, clear=True))
        vendor = Path(__file__).resolve().parents[1] / "vendor" / "bridge"
        self.enterContext(patch.object(sys, "path", [*sys.path, str(vendor)]))
        from backends import opencode, opencode_cli
        self.cli = opencode_cli
        self.http = self.enterContext(patch.object(opencode.client, "stream"))
        self.spawn = self.enterContext(patch.object(opencode_cli.subprocess, "Popen"))
        self.exe = root / "bin" / ("opencode.exe" if os.name == "nt" else "opencode")
        self.exe.parent.mkdir()
        self.exe.touch(mode=0o700)

    def fake_cli(self, cost=0, extra=()):
        rows = [
            {"type": "step_start"},
            {"type": "text", "part": {"text": "정답"}},
            *extra,
            {"type": "step_finish", "part": {"reason": "stop", "cost": cost}},
        ]
        self.cli_process(b"\n".join(json.dumps(r).encode() for r in rows))

    def cli_process(self, stdout, stderr=b"", status=0):
        process = MagicMock(stdout=io.BytesIO(stdout), stderr=io.BytesIO(stderr))
        process.wait.return_value = process.poll.return_value = status
        process.__enter__.return_value = process

        def launch(args, **kwargs):
            self.stdin = json.load(kwargs["stdin"])
            return process
        self.spawn.side_effect = launch

    def test_free_is_pinned_and_isolated(self):
        self.fake_cli()
        self.assertTrue(deepseek.status("opencode_free")["configured"])
        self.spawn.assert_not_called()
        self.assertEqual(deepseek.generate("opencode_free", "비공개 질문"), "정답")
        self.http.assert_not_called()
        self.spawn.assert_called_once()
        args, kwargs = self.spawn.call_args
        cmd = args[0]
        self.assertEqual(cmd[0], str(self.exe))
        self.assertEqual(cmd[cmd.index("--model")+1], "opencode/deepseek-v4.1-flash-free")
        self.assertEqual(cmd[cmd.index("--variant")+1], "max")
        self.assertIn("--pure", cmd)
        self.assertNotIn("비공개 질문", str(cmd))
        self.assertEqual(self.stdin["tools"], [])
        self.assertEqual(self.stdin["messages"], [{"role": "user", "content": "비공개 질문"}])
        env = kwargs["env"]
        self.assertNotIn("test-secret", str(env))
        self.assertNotIn("must-never-use", str(env))
        self.assertEqual(Path(env["HOME"]), kwargs["cwd"])
        self.assertNotEqual(Path(env["HOME"]), self.root)
        config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(config["enabled_providers"], ["opencode"])
        self.assertEqual(config["permission"]["*"], "deny")
        self.assertNotIn("allow", config["permission"].values())

    def test_free_never_falls_back(self):
        for cost, extra in [(1, ()), (None, ()), (0, [{"type": "tool_use", "part": {}}])]:
            with self.subTest(cost=cost):
                self.fake_cli(cost, extra)
                with self.assertRaises(LaneError):
                    deepseek.generate("opencode_free", "test")
        self.assertEqual(self.spawn.call_count, 3)
        self.http.assert_not_called()

    def test_missing_cli_or_changed_model(self):
        with patch.object(self.cli, "MODEL", "paid"):
            with self.assertRaises(LaneError):
                deepseek.generate("opencode_free", "test")
        self.exe.unlink()
        self.assertFalse(deepseek.status("opencode_free")["configured"])
        with self.assertRaises(LaneError):
            deepseek.generate("opencode_free", "test")
        self.spawn.assert_not_called()
        self.http.assert_not_called()

    def refusal_code(self, error, stdout=b""):
        stderr = b'message="stream error" error=' + error + b' test-secret\n' if error else b""
        self.cli_process(stdout, stderr, 1)
        with self.assertRaises(LaneError) as caught:
            deepseek.generate("opencode_free", "test")
        self.http.assert_not_called()
        self.assertNotIn("test-secret", str(caught.exception))
        return caught.exception.code

    def test_explicit_free_refusals_only(self):
        for line, code in [
            (b"FreeUsageLimitError", "free_quota"),
            (b"free usage limit reached status=429", "free_quota"),
            (b"prompt is too long", "free_context"),
            (b"context_length_exceeded", "free_context"),
            (b"Maximum context length exceeded", "free_context"),
            (b"Endpoint is unavailable", "free_outage"),
            (b"HTTP 503", "free_outage"),
            (b'{"statusCode":502}', "free_outage"),
        ]:
            with self.subTest(line=line):
                self.assertEqual(self.refusal_code(line), code)
                self.assertEqual(self.refusal_code(line, b'{"type":"step_start"}\n{"type":"error"}'), code)

    def test_ambiguous_or_denied_cli_failure_is_not_replayable(self):
        for line in [b"", b"socket reset", b"timed out", b"invalid JSON", b"context length",
                     b"forbidden", b"status=401 free usage limit", b"status=400 service unavailable",
                     b"HTTP 429", b"HTTP 403", b"unauthorized", b"invalid prompt"]:
            with self.subTest(line=line):
                self.assertNotIn(self.refusal_code(line), {"free_quota", "free_outage", "free_context"})

    def test_no_replay_after_partial_or_invalid_cli_output(self):
        for event in [b'{"type":"text","part":{"text":"partial"}}', b'{"type":"reasoning"}',
                      b'{"type":"tool_use","part":{"state":{"status":"error"}}}',
                      b'{"type":"tool_use"}', b'{"type":"step_finish"}', b'invalid']:
            with self.subTest(event=event):
                code = self.refusal_code(b"FreeUsageLimitError", b'{"type":"step_start"}\n' + event)
                self.assertNotIn(code, {"free_quota", "free_outage", "free_context"})

    def test_go_requires_both_flags(self):
        for name, value in [("BRIDGE_MCP_ALLOW_OPENDESIGN_GO", "true"),
                            ("BRIDGE_MCP_OPENDESIGN_KEY", ""),
                            ("BRIDGE_MCP_OPENDESIGN_KEY", "bad\nkey")]:
            with patch.dict(os.environ, {name: value}):
                self.assertFalse(deepseek.status("opendesign_go")["configured"])
                with self.assertRaises(LaneError):
                    deepseek.generate("opendesign_go", "test")
        self.http.assert_not_called()
        self.spawn.assert_not_called()

    def test_go_pinned_sse(self):
        response = self.http.return_value.__enter__.return_value
        response.status_code = 200
        response.iter_lines.return_value = iter([
            'data: {"choices":[{"delta":{"reasoning_content":"private"}}]}', "",
            'data: {"choices":[{"delta":{"content":"정"}}]}', "",
            'data: {"choices":[{"delta":{"content":"답"},"finish_reason":"stop"}]}',
            "", "data: [DONE]", "",
        ])
        self.assertEqual(deepseek.generate("opendesign_go", "질문"), "정답")
        self.spawn.assert_not_called()
        self.http.assert_called_once()
        args, kwargs = self.http.call_args
        self.assertEqual(args, ("POST", "https://amr-link.open-design.ai/v1/chat/completions"))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-secret")
        self.assertEqual(kwargs["json"]["model"], "deepseek-v4.1-flash-1214")
        self.assertEqual(kwargs["json"]["reasoning_effort"], "max")
        self.assertNotIn("tools", kwargs["json"])

    def test_effort_applies_on_both_transports(self):
        for level in ("low", "high", "max"):
            with self.subTest(level=level):
                prompt = "<codex-bridge-deepseek-think:high>\n질문"
                self.fake_cli()
                self.assertEqual(deepseek.generate("opencode_free", prompt, level), "정답")
                args = self.spawn.call_args.args[0]
                self.assertEqual(args[args.index("--variant") + 1], level)
                response = self.http.return_value.__enter__.return_value
                response.status_code = 200
                response.iter_lines.return_value = iter([
                    'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}',
                    "", "data: [DONE]", "",
                ])
                self.assertEqual(deepseek.generate("opendesign_go", prompt, level), "ok")
                body = self.http.call_args.kwargs["json"]
                self.assertEqual(body["reasoning_effort"], level)
                self.assertEqual(body["messages"], [{"role": "user", "content": prompt}])
                self.assertNotIn("thinking", body)

    def test_bad_effort_stops_before_any_call(self):
        for lane in ("opencode_free", "opendesign_go"):
            with self.assertRaises(LaneError) as raised:
                deepseek.generate(lane, "test", "ultra")
            self.assertEqual(raised.exception.code, "invalid_effort")
        self.http.assert_not_called()
        self.spawn.assert_not_called()

    def test_auto_through_real_cli_parser_and_go_sse(self):
        from bridge_mcp.jobs import Jobs
        self.cli_process(b'{"type":"error"}\n',
                         b'message="stream error" error=FreeUsageLimitError\n', 1)
        reply = self.http.return_value.__enter__.return_value
        reply.status_code = 200
        reply.iter_lines.return_value = iter([
            'data: {"choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}]}',
            "", "data: [DONE]", "",
        ])
        def dispatch(lane, action, prompt=None, effort=None):
            if action == "status":
                return deepseek.status(lane)
            return deepseek.generate(lane, prompt, effort)

        async def run():
            jobs = Jobs()
            start = await jobs.start("deepseek_auto", ["질문"], "low")
            return await jobs.result(start["job_ids"][0], 0, 5)

        with patch("bridge_mcp.jobs.invoke", side_effect=dispatch):
            result = asyncio.run(run())
        self.assertEqual(result["provider"], "opendesign_go")
        self.assertEqual(result["fallback_reason"], "free_quota")
        self.assertEqual(result["text"], "OK")
        self.assertEqual(result["effort"], "low")
        self.assertEqual(self.stdin["reasoning_effort"], "low")
        self.assertEqual(self.http.call_args.kwargs["json"]["reasoning_effort"], "low")
        self.spawn.assert_called_once()
        self.http.assert_called_once()
        self.assertEqual(self.http.call_args.kwargs["json"]["messages"], self.stdin["messages"])

    def test_go_no_retry_or_secret_disclosure(self):
        response = self.http.return_value.__enter__.return_value
        response.status_code = 429
        response.headers = {}
        response.read.return_value = b"test-secret"
        with self.assertRaises(LaneError) as caught:
            deepseek.generate("opendesign_go", "test")
        self.assertEqual(caught.exception.code, "rate_limited")
        self.assertNotIn("test-secret", str(caught.exception))
        self.http.assert_called_once()
        self.spawn.assert_not_called()

    def test_reject_incomplete_or_tool_answers(self):
        for tail in [[], [("tool_call", {})], [("done", {"stop_reason": "max_tokens"})]]:
            with self.assertRaises(LaneError):
                deepseek._answer([("text", "partial"), *tail])

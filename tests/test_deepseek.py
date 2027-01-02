"""Exercise the copied CLI JSON and Go SSE adapters without external requests."""
import asyncio
from contextlib import nullcontext
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from bridge_mcp import deepseek
from bridge_mcp.errors import LaneError


def choice(text="", reason=None):
    return {"choices": [{"delta": {"content": text}, "finish_reason": reason}]}


def sse(*frames, eol=b"\n"):
    data = [json.dumps(frame, ensure_ascii=False).encode("utf-8") for frame in frames]
    return b"".join(b"data: " + value + eol * 2 for value in [*data, b"[DONE]"])


def expired_timer(interval, callback):
    timer = MagicMock()
    timer.start.side_effect = callback
    return timer


class BackendTestCase(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = root
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(root), "USERPROFILE": str(root), "PATH": "",
            "BRIDGE_MCP_HOME": str(root), "CODEX_BRIDGE_HOME": str(root),
            "BRIDGE_MCP_CLI_TMP": str(root),
            "BRIDGE_MCP_OPENDESIGN_KEY": "test-secret",
            "BRIDGE_MCP_ALLOW_OPENDESIGN_GO": "1",
            "OPENCODE_API_KEY": "must-never-use",
        }, clear=True))
        vendor = Path(__file__).resolve().parents[1] / "vendor" / "bridge"
        self.enterContext(patch.object(sys, "path", [str(vendor), *sys.path]))
        from backends import opencode, opencode_cli, opendesign
        self.oc = opencode
        self.cli = opencode_cli
        self.design = opendesign
        self.http = self.enterContext(patch.object(opencode.client, "stream"))
        self.spawn = self.enterContext(patch.object(opencode_cli.subprocess, "Popen"))
        # A checkout containing TMPDIR is not part of the fake CLI filesystem.
        markers = (parent / ".git" for parent in root.parents)
        outer_git = {p for p in markers if p.exists() or p.is_symlink()}
        if outer_git:
            class FixturePath(type(root)):
                def lstat(self):
                    if self in outer_git:
                        raise FileNotFoundError(self)
                    return super().lstat()

            self.enterContext(patch.object(opencode_cli, "Path", FixturePath))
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
        return self.cli_process(b"\n".join(json.dumps(r).encode() for r in rows))

    def cli_process(self, stdout, stderr=b"", status=0):
        process = MagicMock(stdout=io.BytesIO(stdout), stderr=io.BytesIO(stderr))
        process.wait.return_value = process.poll.return_value = status
        process.__enter__.return_value = process

        def launch(args, **kwargs):
            self.stdin = json.load(kwargs["stdin"])
            return process
        self.spawn.side_effect = launch
        return process

    def go_response(self, data, status=200):
        response = MagicMock(status_code=status, headers={}, is_closed=True)
        response.iter_bytes.return_value = iter([data] if isinstance(data, bytes) else data)
        self.http.return_value.__enter__.return_value = response
        return response


class VendorTests(BackendTestCase):
    def cli_events(self, control=None, **kwargs):
        payload = {"messages": [{"role": "user", "content": "test"}], "tools": []}
        return list(self.cli._run(payload, control or MagicMock(), **kwargs))

    def go_events(self):
        body = {"model": self.design.MODEL, "messages": [{"role": "user", "content": "test"}]}
        auth = SimpleNamespace(get=lambda: {"api_key": "test-secret"})
        return list(self.design.events(body, auth))

    def test_cli_cost_must_be_numeric_zero(self):
        for cost in (False, True, None, "0", 1, -1, 0.01):
            with self.subTest(cost=cost), self.assertRaises(self.oc.OpencodeError):
                self.fake_cli(cost)
                self.cli_events()
        for cost in (0, 0.0):
            with self.subTest(cost=cost):
                self.fake_cli(cost, [{"type": "new_metadata"}])
                events = self.cli_events()
                self.assertIn(("text", "정답"), events)
                self.assertEqual(events[-1][0], "done")

    def test_cli_timeout_and_completion_race(self):
        with patch.object(self.cli.threading, "Timer", expired_timer):
            for output, status in [(b"", 1), (b'{"type":"step_start"}\n', 0)]:
                with self.subTest(status=status):
                    self.cli_process(output, status=status)
                    control = MagicMock()
                    with self.assertRaises(self.oc.OpencodeError) as raised:
                        self.cli_events(control)
                    self.assertEqual((raised.exception.status, raised.exception.kind), (504, "cli_timeout"))
                    self.assertEqual(str(raised.exception), "OpenCode client timed out")
                    self.assertGreaterEqual(control.cancel.call_count, 2)  # timeout and cleanup
            self.fake_cli()
            self.assertIn(("text", "정답"), self.cli_events())

    def test_cli_explicit_paths_and_environment(self):
        proc = self.fake_cli()
        control = MagicMock()

        def attached(child):
            self.assertIs(child, proc)
            self.assertEqual(child.stdout.tell(), 0)
            cwd = self.spawn.call_args.kwargs["cwd"]
            self.assertEqual(cwd.parent, self.root)
            self.assertTrue(cwd.name.startswith("oc-"))
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(cwd.stat().st_mode), 0o700)

        control.attach.side_effect = attached
        settings = {"SSL_CERT_FILE": "/ca.pem", "SSL_CERT_DIR": "/certs", "LC_ALL": "C"}
        with patch.object(self.cli, "_binary") as lookup, patch.dict(os.environ, settings):
            self.cli_events(control, exe=self.exe, temp_root=self.root)
        lookup.assert_not_called()
        control.attach.assert_called_once_with(proc)
        args, kwargs = self.spawn.call_args
        self.assertEqual(args[0][0], str(self.exe))
        self.assertFalse(kwargs.get("start_new_session"))
        self.assertFalse(kwargs["cwd"].exists())
        env = kwargs["env"]
        for key, value in settings.items():
            self.assertEqual(env[key], value)
        self.assertEqual(env["NODE_EXTRA_CA_CERTS"], settings["SSL_CERT_FILE"])
        self.assertNotIn("OPENCODE_API_KEY", env)
        with patch.object(os, "name", "posix"):
            self.assertEqual(self.cli._env(self.root)["LANG"], "en_US.UTF-8")
            with patch.dict(os.environ, {"LANG": "ko_KR.UTF-8"}):
                self.assertEqual(self.cli._env(self.root)["LANG"], "ko_KR.UTF-8")

    def test_cli_refuses_git_ancestor_before_launch(self):
        nested = self.root / "nested"
        nested.mkdir()
        # The same nested path must reach the mock before either marker is added.
        self.fake_cli()
        self.cli_events(exe=self.exe, temp_root=nested)
        self.spawn.assert_called_once()
        self.spawn.reset_mock()
        marker = self.root / ".git"
        marker.touch()
        with self.assertRaises(self.oc.OpencodeError):
            self.cli_events(exe=self.exe, temp_root=nested)
        marker.unlink()
        marker.mkdir()
        with self.assertRaises(self.oc.OpencodeError):
            self.cli_events(exe=self.exe, temp_root=nested)
        self.spawn.assert_not_called()
        self.assertEqual(list(nested.iterdir()), [])

    def test_cli_matches_http_403_only(self):
        for detail, status in [(b"2026-12-27T09:10:11.403Z session=abc4039 HTTP 503", 502),
                               (b"session=403", 502), (b"status_code: 403", 403),
                               (b'{"statusCode":403}', 403), (b"HTTP/1.1 403", 403),
                               (b"403 Forbidden", 403)]:
            with self.subTest(detail=detail):
                self.cli_process(b"", b'message="stream error" ' + detail + b"\n", 1)
                with self.assertRaises(self.oc.OpencodeError) as raised:
                    self.cli_events()
                self.assertEqual(raised.exception.status, status)

    def test_cli_only_accepts_refusals_for_the_pinned_stream(self):
        for tags, expected in [
            (b"providerID=opencode modelID=deepseek-v4.1-flash-free", (429, None)),
            (b"providerID=anthropic", (502, "cli_interrupted")),
            (b'{"modelID":"other-model"}', (502, "cli_interrupted")),
        ]:
            with self.subTest(tags=tags):
                self.cli_process(b"", b'message="stream error" ' + tags + b" FreeUsageLimitError\n", 1)
                with self.assertRaises(self.oc.OpencodeError) as raised:
                    self.cli_events()
                self.assertEqual((raised.exception.status, raised.exception.kind), expected)

    def test_cli_stderr_reads_are_bounded_and_discard_oversized_lines(self):
        proc = self.cli_process(b"", status=1)
        oversized = b'message="stream error" free usage limit'.ljust(2 * 65536, b"x")
        stderr = MagicMock(wraps=io.BytesIO(
            oversized + b'message="stream error" HTTP 403\n'
            b'message="stream error" context_length_exceeded\n'))
        proc.stderr = stderr
        with self.assertRaises(self.oc.OpencodeError) as raised:
            self.cli_events()
        self.assertEqual(raised.exception.status, 400)
        self.assertGreaterEqual(stderr.readline.call_count, 4)
        for call in stderr.readline.call_args_list:
            self.assertTrue(0 < call.args[0] <= 65536)
        stderr.read.assert_not_called()

    def test_design_stop_allows_empty_delta_and_accounting(self):
        self.go_response(sse(choice("OK", "stop"), {"choices": [{"delta": {}}]},
                             {"choices": [], "usage": {"completion_tokens": 5}}))
        events = self.go_events()
        self.assertIn(("text", "OK"), events)
        self.assertEqual(events[-1][0], "done")
        self.assertEqual(events[-1][1]["stop_reason"], "end_turn")
        self.assertEqual(events[-1][1]["usage"]["output_tokens"], 5)

    def test_design_rejects_non_stop_and_missing_finish(self):
        for reason in ("content_filter", "cancelled", "length", "error", "unknown_reason", "", False, None):
            with self.subTest(reason=reason):
                self.go_response(sse(choice("partial", reason)))
                with self.assertRaises(self.oc.OpencodeError) as raised:
                    self.go_events()
                self.assertEqual((raised.exception.status, raised.exception.kind), (502, "incomplete"))
        self.go_response(sse({"choices": [{"delta": {"content": "partial"}}]}))
        with self.assertRaises(self.oc.OpencodeError) as raised:
            self.go_events()
        self.assertEqual(raised.exception.kind, "incomplete")

    def test_design_rejects_contradictions_after_stop(self):
        for frame in (choice("more"), choice(reason="stop"), choice(reason="length"),
                      {"choices": [{"delta": {}}, {"finish_reason": "stop"}]}):
            with self.subTest(frame=frame):
                self.go_response(sse(choice("OK", "stop"), frame))
                with self.assertRaises(self.oc.OpencodeError) as raised:
                    self.go_events()
                self.assertEqual((raised.exception.status, raised.exception.kind), (502, "incomplete"))

    def test_design_requires_http_200(self):
        for status in (204, 206, 302):
            with self.subTest(status=status):
                response = self.go_response(sse(choice("OK", "stop")), status)
                with self.assertRaises(self.oc.OpencodeError) as raised:
                    self.go_events()
                self.assertEqual(raised.exception.status, status)
                response.iter_bytes.assert_not_called()
                response.iter_lines.assert_not_called()

    def test_design_frames_unicode_across_byte_boundaries(self):
        text = "한\u2028글\u0085끝"
        for eol in (b"\r", b"\n", b"\r\n"):
            with self.subTest(eol=eol):
                raw = sse(choice(text), choice(reason="stop"), eol=eol)
                response = self.go_response(raw[i:i+1] for i in range(len(raw)))
                self.assertIn(("text", text), self.go_events())
                response.iter_lines.assert_not_called()

    def test_design_never_reads_after_done(self):
        reads = []

        def chunks():
            yield sse(choice("OK", "stop")).removesuffix(b"\n")
            reads.append("after done")
            raise self.oc.httpx.ReadError("trailing reset")

        self.go_response(chunks())
        events = self.go_events()
        self.assertEqual(events[-1][0], "done")
        self.assertNotIn("observed_cost_usd", events[-1][1])
        self.assertEqual(reads, [])
        lines = iter(['data: {"choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}]}',
                      "", "data: [DONE]", "", 'data: {"cost":"0.25"}', ""])
        events = list(self.oc.parse_openai_events(lines, {"base_url": self.design.BASE_URL}))
        self.assertNotIn("observed_cost_usd", events[-1][1])
        self.assertIn('data: {"cost":"0.25"}', list(lines))

    def test_design_caps_unterminated_lines(self):
        def chunks():
            yield b"data: "
            for _ in range(16):
                yield b"x" * 65536
            raise AssertionError("reader continued past a 1 MiB line")

        self.go_response(chunks())
        with self.assertRaises(self.oc.OpencodeError) as raised:
            self.go_events()
        self.assertEqual(raised.exception.kind, "incomplete")

    def test_http_error_body_read_stops_at_64k(self):
        def chunks():
            yield b"x" * 32768
            yield b"y" * 32768
            raise AssertionError("read beyond the error body limit")

        response = self.go_response(chunks(), 400)
        with self.assertRaises(self.oc.OpencodeError) as raised:
            self.go_events()
        self.assertEqual(raised.exception.status, 400)
        response.iter_bytes.assert_called_once()
        response.read.assert_not_called()

    def test_design_legacy_line_and_read_only_responses(self):
        response = self.http.return_value.__enter__
        response.return_value = SimpleNamespace(
            status_code=200, iter_lines=lambda: iter(sse(choice("OK", "stop")).decode().split("\n")))
        self.assertIn(("text", "OK"), self.go_events())
        response.return_value = SimpleNamespace(status_code=400, headers={}, read=lambda: b"x" * 70000)
        with self.assertRaises(self.oc.OpencodeError) as raised:
            self.go_events()
        self.assertEqual(raised.exception.status, 400)

    def test_other_gateway_keeps_done_and_cost_handling(self):
        lines = ['data: {"choices":[{"delta":{"content":"OK"}}]}', "",
                 "data: [DONE]", "", 'data: {"choices":[],"cost":"0.25"}', ""]
        events = list(self.oc.parse_openai_events(lines, {}))
        self.assertEqual(events[-1][1]["observed_cost_usd"], 0.25)

    def test_pool_rejects_invalid_account_id_before_path_lookup(self):
        from backends import codex_pool
        with patch.object(codex_pool.CodexPool, "reload"):
            pool = codex_pool.CodexPool(None, None)
        with patch.object(codex_pool, "accounts_dir") as directory:
            for account_id in ("../evil", r"..\evil", "a.b", "a" * 129, ""):
                with self.subTest(account_id=account_id), patch.object(
                        codex_pool, "_identity_from_tokens", return_value=(account_id, "", "")):
                    with self.assertRaisesRegex(ValueError, "^invalid account_id$"):
                        pool.add_account({"account_id": account_id})
            directory.assert_not_called()

    def test_private_acl_handles_stat_without_windows_attributes(self):
        from backends import private_acl
        entry = SimpleNamespace(name="test-accounts", path="child", is_dir=MagicMock(return_value=True),
                                stat=MagicMock(return_value=SimpleNamespace()))
        with patch.object(os, "scandir", side_effect=[nullcontext([entry]), nullcontext([])]) as scandir:
            self.assertTrue(private_acl.private_json_children("root"))
        entry.stat.assert_called_once_with(follow_symlinks=False)
        self.assertEqual(scandir.call_count, 2)


class DeepSeekTests(BackendTestCase):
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
                self.assertEqual(self.refusal_code(line, b'{"type":"error"}'), code)
                after_start = self.refusal_code(line, b'{"type":"step_start"}\n{"type":"error"}')
                if code == "free_outage":
                    self.assertNotIn(after_start, {"free_quota", "free_context", "free_outage"})
                else:
                    self.assertEqual(after_start, code)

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
        self.go_response(sse(
            {"choices": [{"delta": {"reasoning_content": "private"}}]},
            choice("정"), choice("답", "stop")))
        self.assertEqual(deepseek.generate("opendesign_go", "질문"), "정답")
        self.spawn.assert_not_called()
        self.http.assert_called_once()
        args, kwargs = self.http.call_args
        self.assertEqual(args, ("POST", "https://amr-link.open-design.ai/v1/chat/completions"))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-secret")
        self.assertEqual(kwargs["json"]["model"], "deepseek-v4.1-flash-eco-1214")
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
                self.go_response(sse(choice("ok", "stop")))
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

    def assert_auto_fallback(self, stdout, diagnostic, expected):
        from bridge_mcp.jobs import Jobs
        self.spawn.reset_mock()
        self.http.reset_mock()
        self.cli_process(stdout, b'message="stream error" error=' + diagnostic + b"\n", 1)
        self.go_response(sse(choice("OK", "stop")))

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
        self.spawn.assert_called_once()
        if expected is None:
            self.http.assert_not_called()
            self.assertEqual(result["state"], "error")
            self.assertEqual(result["provider"], "opencode_free")
            self.assertNotIn("fallback_reason", result)
            self.assertNotIn(result["code"], {"free_quota", "free_context", "free_outage", "worker_failed"})
            return
        self.http.assert_called_once()
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["provider"], "opendesign_go")
        self.assertEqual(result["fallback_reason"], expected)
        self.assertEqual(result["text"], "OK")
        self.assertEqual(result["effort"], "low")
        self.assertEqual(self.stdin["reasoning_effort"], "low")
        self.assertEqual(self.http.call_args.kwargs["json"]["reasoning_effort"], "low")
        self.assertEqual(self.http.call_args.kwargs["json"]["messages"], self.stdin["messages"])

    def test_auto_through_real_cli_parser_and_go_sse(self):
        refusals = {"free_quota": b"FreeUsageLimitError", "free_context": b"context_length_exceeded",
                    "free_outage": b"HTTP 503"}
        started = b'{"type":"step_start"}\n'
        error = b'{"type":"error"}\n'
        limits = {"free_quota", "free_context"}
        for stdout, allowed in [
            (b"", set(refusals)), (error, set(refusals)), (started, limits), (started + error, limits),
            (started + b'{"type":"text","part":{"text":"partial"}}', set()),
            (started + b'{"type":"tool_use","part":{"state":{"status":"error"}}}', set()),
        ]:
            for code, diagnostic in refusals.items():
                with self.subTest(stdout=stdout, code=code):
                    self.assert_auto_fallback(stdout, diagnostic, code if code in allowed else None)

    def test_auto_blocks_conflicting_diagnostics(self):
        for diagnostic in [
            b"context length is 100 tokens; unrelated error",
            b"status 400 service unavailable",
            b"timed out free usage limit",
            b"status 401 upstream HTTP 503",
            b"provider=anthropic HTTP 503",
            b"model=other-model HTTP 503",
            b"providerID=anthropic HTTP 503",
            b"modelID=other-model HTTP 503",
        ]:
            with self.subTest(diagnostic=diagnostic):
                self.assert_auto_fallback(b"", diagnostic, None)
        auth_error = {"type": "error", "error": {"name": "APIError", "data": {
            "statusCode": 401, "message": "Unauthorized"}}}
        with self.subTest(stdout="401 Unauthorized", stderr="HTTP 503"):
            self.assert_auto_fallback(json.dumps(auth_error).encode(), b"HTTP 503", None)

    def test_cli_timeout_maps_to_timeout(self):
        self.cli_process(b"", status=1)
        with patch.object(self.cli.threading, "Timer", expired_timer), self.assertRaises(LaneError) as raised:
            deepseek.generate("opencode_free", "test")
        self.assertEqual(raised.exception.code, "timeout")
        self.http.assert_not_called()

    def test_incomplete_go_maps_to_invalid_response(self):
        self.go_response(sse(choice("partial", "content_filter")))
        with self.assertRaises(LaneError) as raised:
            deepseek.generate("opendesign_go", "test")
        self.assertEqual(raised.exception.code, "invalid_response")
        self.http.assert_called_once()

    def test_go_no_retry_or_secret_disclosure(self):
        self.go_response(b"test-secret", status=429)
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

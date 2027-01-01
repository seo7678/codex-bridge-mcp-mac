"""Offline SDK client/server tests over stdio and real loopback Streamable HTTP."""
import asyncio
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import call, patch
import warnings

from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from bridge_mcp import __main__ as cli, dot, runner, worker
from bridge_mcp.errors import LaneError
from bridge_mcp.server import create_server, http_app

ROOT = Path(__file__).resolve().parents[1]
TOOLS = {"bridge_status", "bridge_result", "deepseek_auto", "deepseek_free",
         "opendesign_go", "dot_astra", "dot_astra_parallel"}
LOGIN_URL = "https://auth.openai.com/authorize?state=private-test-value"


def data(result):
    assert not result.is_error, result
    return result.structured_content or json.loads(result.content[0].text)


class CommandTests(unittest.TestCase):
    def setUp(self):
        runner.accept_workers()
        self.addCleanup(runner.accept_workers)
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("BRIDGE_", "SSL_CERT_"))}
        env.update(BRIDGE_MCP_HOME=str(self.home), WEB_CONCURRENCY="2")
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.stdout = self.enterContext(patch("sys.stdout", new_callable=io.StringIO))
        self.stderr = self.enterContext(patch("sys.stderr", new_callable=io.StringIO))

    def command(self, *args):
        with patch.object(sys, "argv", ["bridge_mcp", *args]):
            try:
                return cli.main() or 0
            except SystemExit as exc:
                return exc.code

    def test_doctor_healthy_and_broken_lanes(self):
        for failed in (None, "dot_astra"):
            self.stdout.seek(0)
            self.stdout.truncate()
            with patch.object(runner, "invoke") as invoke, patch.object(cli.tls, "context") as context:
                invoke.side_effect = lambda lane, action: {"ok": lane != failed, "detail": lane}
                self.assertEqual(self.command("doctor"), int(failed is not None))
                result = json.loads(self.stdout.getvalue())
                self.assertEqual(result["ok"], failed is None)
                self.assertEqual(result["state_dir"], str(self.home))
                self.assertEqual(set(result["lanes"]), set(runner.LANES))
                self.assertEqual(invoke.call_args_list, [call(lane, "doctor") for lane in runner.LANES])
                context.assert_called_once_with()

    def test_doctor_reports_tls_failure_as_json(self):
        with patch.dict(os.environ, {"SSL_CERT_FILE": str(self.home / "absent.pem")}), \
                patch.object(runner, "invoke", return_value={"ok": True}):
            self.assertEqual(self.command("doctor"), 1)
        result = json.loads(self.stdout.getvalue())
        self.assertFalse(result["ok"])
        self.assertTrue(all(not lane["ok"] for lane in result["lanes"].values()))

    def login_worker(self, *messages):
        spawn = self.enterContext(patch.object(runner.subprocess, "Popen"))
        proc = spawn.return_value
        proc.stdout = io.BytesIO(b"".join(json.dumps(m).encode("ascii") + b"\n" for m in messages))
        proc.wait.return_value = 0
        self.kill = self.enterContext(patch.object(runner, "_kill_tree"))
        self.open = self.enterContext(patch.object(runner.browser_mod, "open_login", return_value=False))
        return proc

    def test_reauth_manual_login_uses_terminal_only(self):
        proc = self.login_worker({"event": "auth_url", "url": LOGIN_URL, "opened": False},
                                 {"value": "complete"})
        with patch.object(self.stderr, "isatty", return_value=True):
            self.assertEqual(self.command("dot-login", "--reauth", "--no-browser"), 0)
        self.assertEqual(self.stdout.getvalue(), "complete\n")
        self.assertIn(LOGIN_URL, self.stderr.getvalue())
        self.assertEqual(json.loads(proc.stdin.write.call_args.args[0]),
                         ["dot_astra", "login", "", None,
                          {"parent": os.getpid(), "reauth": True, "browser": False}])
        self.open.assert_not_called()
        self.kill.assert_not_called()

    def test_no_browser_or_failed_browser_requires_tty(self):
        for enabled in (True, False):
            proc = self.login_worker({"event": "auth_url", "url": LOGIN_URL})
            with self.assertRaises(LaneError) as error:
                runner.login(browser=enabled)
            self.assertEqual(error.exception.code, "browser_unavailable")
            self.assertNotIn(LOGIN_URL, str(error.exception))
            self.assertEqual(self.open.called, enabled)
            self.kill.assert_called_once_with(proc)
        self.assertEqual(self.stderr.getvalue() + self.stdout.getvalue(), "")

    def test_darwin_login_opens_from_parent(self):
        proc = self.login_worker({"event": "auth_url", "url": LOGIN_URL, "opened": False},
                                 {"value": "complete"})
        self.open.return_value = True
        with patch.object(sys, "platform", "darwin"):
            self.assertEqual(runner.login(), "complete")
        self.assertFalse(json.loads(proc.stdin.write.call_args.args[0])[4]["browser"])
        self.open.assert_called_once_with(LOGIN_URL)
        self.assertEqual(self.stderr.getvalue() + self.stdout.getvalue(), "")

    def test_browser_exception_is_private_and_falls_back_to_tty_check(self):
        proc = self.login_worker({"event": "auth_url", "url": LOGIN_URL})
        self.open.side_effect = RuntimeError(LOGIN_URL)
        with self.assertRaises(LaneError) as error:
            runner.login()
        self.assertEqual(error.exception.code, "browser_unavailable")
        self.assertNotIn(LOGIN_URL, str(error.exception))
        self.assertEqual(self.stderr.getvalue() + self.stdout.getvalue(), "")
        self.kill.assert_called_once_with(proc)

    def test_invalid_login_events_and_url_in_final_reply_are_never_echoed(self):
        for msg in ({"event": "auth_url", "url": "https://other.example/"},
                    {"event": "auth_url", "url": LOGIN_URL + "\n"},
                    {"value": LOGIN_URL}, {"error": "bad", "message": LOGIN_URL}):
            self.login_worker(msg)
            with self.assertRaises(LaneError) as error:
                runner.login()
            self.assertEqual(error.exception.code, "worker_failed")
            self.assertNotIn("https://", str(error.exception))
            self.open.assert_not_called()
        self.assertEqual(self.stderr.getvalue() + self.stdout.getvalue(), "")

    def test_worker_emits_login_before_callback_and_accepts_legacy_payload(self):
        def sign_in(*, reauth, opener):
            self.assertTrue(reauth)
            self.assertTrue(opener(LOGIN_URL))
            self.assertEqual(json.loads(self.stdout.getvalue()), {
                "event": "auth_url", "url": LOGIN_URL, "opened": False})
            print("diagnostic")
            return "complete"

        request = ["dot_astra", "login", "", None, {"reauth": True, "browser": False}]
        with patch.object(sys, "path", sys.path.copy()), patch.object(dot, "sign_in", side_effect=sign_in), \
                patch("sys.stdin", io.StringIO(json.dumps(request))):
            worker.main()
        self.assertEqual(json.loads(self.stdout.getvalue().splitlines()[-1]), {"value": "complete"})
        self.assertEqual(self.stderr.getvalue(), "diagnostic\n")
        with patch.object(sys, "path", sys.path.copy()), patch.object(dot, "doctor", return_value={"ok": True}), \
                patch("sys.stdin", io.StringIO('["dot_astra","doctor","",null]')):
            worker.main()
        self.assertEqual(json.loads(self.stdout.getvalue().splitlines()[-1]), {"value": {"ok": True}})

    def test_http_uses_one_worker_and_bounded_shutdown(self):
        with patch("uvicorn.run") as run, patch("bridge_mcp.server.http_app") as app:
            self.assertEqual(self.command("http"), 0)
            run.assert_called_once_with(app.return_value, host="127.0.0.1", port=8765, workers=1,
                                        timeout_graceful_shutdown=5, proxy_headers=False, access_log=False,
                                        log_level="warning")
        self.assertNotIn("WEB_CONCURRENCY", runner.worker_env("opendesign_go", self.home))

    def test_insecure_interrupted_or_empty_go_prompt_aborts(self):
        def insecure(prompt):
            warnings.warn("input echo", cli.GetPassWarning)
            return "never-use"

        with patch("sys.stdin") as stdin, patch("uvicorn.run") as run, patch.object(runner, "invoke") as invoke:
            stdin.isatty.return_value = True
            for effect in (insecure, EOFError, KeyboardInterrupt, lambda prompt: "  "):
                with patch.object(cli, "getpass", side_effect=effect):
                    self.assertEqual(self.command("http", "--with-go"), 2)
            self.assertNotIn("BRIDGE_MCP_OPENDESIGN_KEY", os.environ)
            invoke.assert_not_called()
            run.assert_not_called()


class MCPTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(runner.accept_workers)
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("BRIDGE_")}
        self.env.update(BRIDGE_MCP_HOME=str(home), PYTHONDONTWRITEBYTECODE="1", WEB_CONCURRENCY="2")
        self.script = str(ROOT / "run_mcp.py")

    async def exercise(self, target):
        async with Client(target) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            self.assertEqual(set(tools), TOOLS)
            self.assertTrue(tools["bridge_status"].annotations.read_only_hint)
            self.assertFalse(tools["deepseek_auto"].annotations.read_only_hint)
            status = data(await client.call_tool("bridge_status", {}))
            self.assertEqual(status["effort"]["dot_astra"]["model"], "gpt-6.2-astra")
            for name in ("deepseek_auto", "deepseek_free", "opendesign_go", "dot_astra", "dot_astra_parallel"):
                prop = tools[name].input_schema["properties"]["effort"]
                self.assertEqual(prop["default"], "middle" if name.startswith("dot_") else "max")
            self.assertFalse(status["deepseek_auto"]["fallback_enabled"])
            self.assertNotIn("billing", status["lanes"]["opendesign_go"])
            self.assertTrue(tools["bridge_status"].annotations.open_world_hint)
            quota = data(await client.call_tool("bridge_status", {"include_quota": True}))
            self.assertEqual(quota["lanes"]["opendesign_go"]["billing"], {"state": "unlinked"})
            self.assertFalse(quota["deepseek_auto"]["fallback_enabled"])
            for bad in ("true", 1, None):
                self.assertTrue((await client.call_tool("bridge_status", {"include_quota": bad})).is_error)
            self.assertEqual(status["max_parallel"], 4)
            paid = data(await client.call_tool("opendesign_go", {"prompt": "x", "confirm_paid": False}))
            self.assertEqual(paid["code"], "confirmation_required")
            missing = data(await client.call_tool("dot_astra", {"prompt": "x"}))
            self.assertEqual(missing["code"], "not_configured")
            invalid = await client.call_tool("deepseek_auto", {"prompt": ""})
            self.assertTrue(invalid.is_error)

    async def test_stdio(self):
        await self.exercise(StdioServerParameters(command=sys.executable,
                            args=["-B", self.script, "stdio"], env=self.env))

    async def test_shutdown_lifespan_for_client_and_http(self):
        with patch.object(runner, "accept_workers") as start, patch.object(runner, "terminate_all") as stop:
            async with Client(create_server()):
                start.assert_called_once()
                stop.assert_not_called()
            stop.assert_called_once()
            with patch.dict(os.environ, self.env, clear=True):
                app = http_app()
            messages = asyncio.Queue()
            await messages.put({"type": "lifespan.startup"})
            await messages.put({"type": "lifespan.shutdown"})
            sent = []

            async def send(message):
                sent.append(message["type"])

            await app({"type": "lifespan"}, messages.get, send)
            self.assertEqual(sent, ["lifespan.startup.complete", "lifespan.shutdown.complete"])
            self.assertEqual((start.call_count, stop.call_count), (2, 2))

    async def test_http(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            address = s.getsockname()
        proc = subprocess.Popen(
            [sys.executable, "-B", self.script, "http", "--port", str(address[1])],
            env=self.env, cwd=ROOT, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            for _ in range(400):
                if proc.poll() is not None:
                    self.fail("server did not start")
                try:
                    with await asyncio.to_thread(socket.create_connection, address, timeout=0.2):
                        break
                except OSError:
                    await asyncio.sleep(0.05)
            await self.exercise(f"http://127.0.0.1:{address[1]}/mcp")
        finally:
            proc.terminate()
            await asyncio.to_thread(proc.wait, timeout=10)

    async def test_schemas_and_auto_poll(self):
        calls = []
        def fake(lane, action, prompt=None, effort=None):
            if action == "status":
                return {"configured": True, "detail": ""}
            calls.append((lane, prompt))
            return "answer"
        with patch("bridge_mcp.jobs.invoke", side_effect=fake):
            server = create_server(oauth=True)
            tools = await server.list_tools()
            self.assertTrue(all(t.meta["securitySchemes"][0]["scopes"] == ["bridge:use"] for t in tools))
            async with Client(server) as client:
                job = data(await client.call_tool("deepseek_auto", {"prompt": "why"}))
                result = data(await client.call_tool("bridge_result", {"job_id": job["job_ids"][0]}))
                self.assertEqual(result["text"], "answer")
                invalid = await client.call_tool("dot_astra_parallel", {"prompts": ["x"] * 5})
                self.assertTrue(invalid.is_error)
                self.assertEqual(calls, [("opencode_free", "why")])

    async def test_parallel_effort_schema_and_batch_validation(self):
        calls = []
        def fake(lane, action, prompt=None, effort=None):
            if action == "status":
                return {"configured": True, "detail": ""}
            calls.append((prompt, effort))
            return f"{prompt}-{effort}"

        with patch("bridge_mcp.jobs.invoke", side_effect=fake):
            async with Client(create_server()) as client:
                prompts = ["one", "two", "three", "four"]
                async def submit(levels):
                    return data(await client.call_tool("dot_astra_parallel", {
                        "prompts": prompts, "effort": levels}))
                self.assertEqual((await submit(["low", "max"]))["code"], "invalid_effort")
                bad = await client.call_tool("dot_astra", {"prompt": "x", "effort": "persistent"})
                self.assertTrue(bad.is_error)
                self.assertEqual(calls, [])
                for selected, expected in [
                    (["low", "middle", "high", "ultra"], ["low", "medium", "high", "ultra"]),
                    ("max", ["max"] * 4),
                ]:
                    job = await submit(selected)
                    self.assertEqual(job["efforts"], expected)
                    for i, key in enumerate(job["job_ids"]):
                        result = data(await client.call_tool("bridge_result", {"job_id": key}))
                        self.assertEqual(result["model"], "gpt-6.2-astra")
                        self.assertEqual(result["effort"], expected[i])
                        self.assertEqual(result["text"], f"{prompts[i]}-{expected[i]}")
                self.assertEqual(len(calls), 8)

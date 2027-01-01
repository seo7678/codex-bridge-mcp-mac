"""Serial failover and bounded parallel work without a network or user state."""
import asyncio
import io
import json
from pathlib import Path
import os
import queue
import stat
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from bridge_mcp import runner
from bridge_mcp.errors import LaneError
from bridge_mcp.jobs import Jobs, AUTO, FALLBACK, PAGE, TTL
from bridge_mcp.runner import state_dir, worker_env, invoke
from bridge_mcp.server import create_server


class JobsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.jobs = Jobs()
        self.calls = []
        self.fail = {}
        self.allowed = True
        self.enterContext(patch("bridge_mcp.jobs.invoke", side_effect=self.fake))

    def fake(self, lane, action, prompt=None, effort=None):
        if action == "status":
            return {"configured": self.allowed or lane != "opendesign_go", "detail": "disabled"}
        self.calls.append((lane, prompt))
        if lane in self.fail:
            raise LaneError(self.fail[lane], "failed")
        return f"{lane}: {prompt}"

    async def ask(self, lane=AUTO):
        job = await self.jobs.start(lane, ["질문"])
        return await self.jobs.result(job["job_ids"][0], 0, 4)

    async def test_free_success_never_submits_to_paid(self):
        result = await self.ask()
        self.assertEqual(result["provider"], "opencode_free")
        self.assertNotIn("fallback_reason", result)
        self.assertEqual(self.calls, [("opencode_free", "질문")])

    async def test_serial_fallback_for_confirmed_refusals(self):
        for why in FALLBACK:
            self.calls.clear()
            self.fail["opencode_free"] = why
            result = await self.ask()
            self.assertEqual(result["provider"], "opendesign_go")
            self.assertEqual(result["fallback_reason"], why)
            self.assertEqual(result["text"], "opendesign_go: 질문")
            self.assertEqual(self.calls, [("opencode_free", "질문"), ("opendesign_go", "질문")])

    async def test_no_replay_for_ambiguous_failures_or_free_only(self):
        for why in ("upstream_error", "access_denied", "timeout", "invalid_response", "rate_limited"):
            self.fail["opencode_free"] = why
            self.assertEqual((await self.ask())["code"], why)
        self.fail["opencode_free"] = "free_quota"
        self.assertEqual((await self.ask("opencode_free"))["code"], "free_quota")
        self.allowed = False
        self.assertEqual((await self.ask())["code"], "fallback_unavailable")
        self.assertTrue(all(lane == "opencode_free" for lane, _ in self.calls))

    async def test_paid_rejection_stops_at_two_attempts(self):
        self.fail.update(opencode_free="free_quota", opendesign_go="access_denied")
        reply = await self.ask()
        self.assertEqual(reply["code"], "access_denied")
        self.assertEqual(reply["provider"], "opendesign_go")
        self.assertEqual(reply["fallback_reason"], "free_quota")
        self.assertEqual(len(self.calls), 2)

    async def test_concurrent_astra_batch_and_admission(self):
        ready = threading.Barrier(5, timeout=8)
        release = threading.Event()

        def slow(lane, action, prompt=None, effort=None):
            if action == "generate":
                ready.wait()
                release.wait(5)
            return self.fake(lane, action, prompt)

        with patch("bridge_mcp.jobs.invoke", side_effect=slow):
            prompts = ["가", "나", "다", "라"]
            batch = await self.jobs.start("dot_astra", prompts)
            ids = batch["job_ids"]
            try:
                await asyncio.to_thread(ready.wait)
                self.assertEqual(len(set(ids)), 4)
                self.assertEqual((await self.jobs.start(AUTO, ["five"]))["code"], "busy")
                self.assertEqual((await self.jobs.result(ids[0], 0, 0))["state"], "running")
            finally:
                release.set()
            results = await asyncio.gather(*(self.jobs.result(i, 0, 4) for i in ids))
            self.assertEqual([r["text"] for r in results], ["dot_astra: " + p for p in prompts])
            self.assertEqual(len(self.calls), 4)

    async def test_pages_and_expiry(self):
        job = await self.jobs.start(AUTO, ["a" * PAGE])
        key = job["job_ids"][0]
        first = await self.jobs.result(key, 0, 4)
        second = await self.jobs.result(key, first["next_offset"], 0)
        self.assertEqual(first["text"] + second["text"], "opencode_free: " + "a" * PAGE)
        self.assertIsNone(second["next_offset"])
        self.jobs._jobs[key].finished -= TTL + 1
        self.assertEqual((await self.jobs.result(key, 0, 0))["code"], "unknown_job")
        self.assertEqual(len(self.calls), 1)

    async def test_cancellation_before_and_after_start_releases_capacity(self):
        for started in (False, True):
            ready, release = threading.Event(), threading.Event()

            def blocking(lane, action, *args):
                if action == "generate":
                    ready.set()
                    release.wait(5)
                return self.fake(lane, action, *args)

            with self.subTest(started=started), patch("bridge_mcp.jobs.invoke", side_effect=blocking):
                key = (await self.jobs.start(AUTO, ["one"]))["job_ids"][0]
                task = self.jobs._jobs[key].task
                try:
                    if started:
                        self.assertTrue(await asyncio.to_thread(ready.wait, 4))
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    self.assertEqual(ready.is_set(), started)
                    self.assertEqual(self.jobs.running, 0)
                    self.assertIsNotNone(self.jobs._jobs[key].finished)
                    self.assertEqual((await self.jobs.result(key, 0, 0))["code"], "cancelled")
                finally:
                    release.set()

    async def test_status_coalesces_only_while_in_flight(self):
        server = create_server()
        ready, release = asyncio.Event(), asyncio.Event()

        async def probe(*, include_quota):
            self.assertIs(include_quota, False)
            ready.set()
            await release.wait()
            return {lane: {"configured": False, "detail": "offline"} for lane in runner.LANES}

        with patch("bridge_mcp.server.status", side_effect=probe) as check:
            calls = [asyncio.create_task(server.call_tool("bridge_status", {})) for _ in range(4)]
            await asyncio.wait_for(ready.wait(), 4)
            calls[0].cancel()
            with self.assertRaises(asyncio.CancelledError):
                await calls[0]
            release.set()
            await asyncio.gather(*calls[1:])
            self.assertEqual(check.await_count, 1)
            await server.call_tool("bridge_status", {})
            self.assertEqual(check.await_count, 2)


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        runner.accept_workers()
        self.addCleanup(runner.accept_workers)
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.base / "state"
        self.enterContext(patch.dict(os.environ, {"BRIDGE_MCP_HOME": str(self.home)}))

    def test_parent_alias_is_canonicalized_but_leaf_link_is_rejected(self):
        alias = self.base / "alias"
        real = self.base / "real"
        real.mkdir()
        try:
            alias.symlink_to(real, target_is_directory=True)
        except OSError:
            # Windows can restrict link creation to accounts with special privileges.
            resolve = Path.resolve
            self.enterContext(patch.object(Path, "resolve", lambda p: real if p == alias else resolve(p)))
            self.enterContext(patch.object(Path, "is_symlink", lambda p: p == alias))
        with patch.dict(os.environ, {"BRIDGE_MCP_HOME": str(alias / "new")}):
            self.assertEqual(state_dir(), real / "new")
            self.assertFalse((real / "new").exists())
        with patch.dict(os.environ, {"BRIDGE_MCP_HOME": str(alias)}), self.assertRaises(LaneError):
            state_dir()

    def test_protected_paths_and_samefile_aliases(self):
        for value in ("relative", self.home / ".." / "escape", self.home / ".CoDeX" / "child",
                      runner.ROOT.parent, Path.home(), runner.VENDOR / "child", self.home.anchor):
            with self.subTest(path=value), patch.dict(os.environ, {"BRIDGE_MCP_HOME": str(value)}), \
                    self.assertRaises(LaneError) as error:
                state_dir()
            self.assertEqual(error.exception.code, "configuration")
        self.home.mkdir()
        for protected, alias in ((Path.home().resolve(), self.home), (runner.ROOT, self.home),
                                 (runner.ROOT.parent, self.home), (runner.VENDOR, self.base)):
            with patch("os.path.samefile", side_effect=lambda a, b: a == alias and b == protected), \
                    self.assertRaises(LaneError):
                state_dir()
        self.assertTrue(runner._same_or_alias(self.base / "CAFÉ", self.base / "cafe\u0301"))

    def test_private_modes_and_ownership(self):
        self.home.mkdir()
        info = SimpleNamespace(st_uid=42, st_mode=stat.S_IFDIR | 0o777)
        with patch.object(runner.os, "name", "posix"), patch.object(runner.os, "geteuid", create=True,
                return_value=42), patch.object(Path, "lstat", return_value=info), patch("os.chmod") as chmod:
            for mode, owner, auto in ((0o777, 42, True), (0o755, 42, False), (0o700, 7, True)):
                info.st_mode, info.st_uid = stat.S_IFDIR | mode, owner
                with self.assertRaises(LaneError) as error:
                    runner.ensure_private_dir(self.home, auto_chmod=auto)
                self.assertEqual(error.exception.code, "configuration")
                if owner == 42:
                    self.assertIn(f"chmod 700 {self.home}", error.exception.message)
            chmod.assert_not_called()
            info.st_mode, info.st_uid = stat.S_IFDIR | 0o755, 42
            chmod.side_effect = lambda path, mode: setattr(info, "st_mode", stat.S_IFDIR | mode)
            self.assertEqual(runner.ensure_private_dir(self.home, auto_chmod=True), self.home)
            chmod.assert_called_once_with(self.home, 0o700)

    def test_status_does_not_create_state_and_rejects_existing_non_directory(self):
        self.assertFalse(invoke("dot_astra")["configured"])
        self.assertFalse(self.home.exists())
        self.home.touch()
        with self.assertRaises(LaneError) as error:
            invoke("dot_astra")
        self.assertEqual(error.exception.code, "configuration")

    def test_worker_reply_validation_and_active_cleanup(self):
        with patch.object(runner.subprocess, "Popen") as spawn, patch.object(runner, "_kill_tree"):
            proc = spawn.return_value
            proc.wait.return_value = 0
            for action, raw in (
                ("status", b'[]'), ("status", b'{}'), ("status", b'{"error":1,"message":"x"}'),
                ("status", b'{"error":"x","message":2}'), ("status", b'{"value":{"configured":true}}'),
                ("status", b'{"value":{"configured":1,"detail":""}}'), ("status", b'\xff'),
                ("doctor", b'{"value":{"ok":1}}'), ("generate", b'{"value":[] }'),
                ("generate", b'{"value":"answer","extra":1}'), ("generate", b'[' * 2000 + b']' * 2000),
                ("generate", b'{"value":"' + b'x' * (4 * 1024 * 1024) + b'"}'),
            ):
                proc.stdout = io.BytesIO(raw)
                with self.subTest(action=action, data=raw[:40]), self.assertRaises(LaneError) as error:
                    invoke("dot_astra", action)
                self.assertEqual(error.exception.code, "worker_failed")
                self.assertFalse(runner._ACTIVE)
            proc.stdout = io.BytesIO(b'{"value":"answer"}')
            self.assertEqual(invoke("dot_astra", "generate", "안녕", "low"), "answer")
            payload = proc.stdin.write.call_args.args[0]
            self.assertTrue(payload.isascii())
            self.assertEqual(json.loads(payload), ["dot_astra", "generate", "안녕", "low",
                             {"parent": os.getpid(), "reauth": False, "browser": True}])
            self.assertTrue(proc.stdout.closed)

    def test_worker_deadlines_kill_process_tree(self):
        with patch.object(runner.subprocess, "Popen") as spawn, patch.object(runner, "_kill_tree") as kill, \
                patch.object(runner.threading, "Thread"), patch.object(runner.queue, "SimpleQueue") as replies:
            replies.return_value.get.side_effect = queue.Empty
            for lane, action, seconds in (("opencode_free", "generate", 180), ("dot_astra", "generate", 1020),
                    ("opendesign_go", "generate", 600), ("dot_astra", "login", 360),
                    ("dot_astra", "doctor", 30), ("dot_astra", "status", 15)):
                with self.assertRaises(LaneError) as error:
                    runner.login() if action == "login" else invoke(lane, action)
                self.assertEqual(error.exception.code, "timeout")
                self.assertAlmostEqual(replies.return_value.get.call_args.kwargs["timeout"], seconds, delta=2)
                kill.assert_called_once_with(spawn.return_value)
                kill.reset_mock()
                self.assertFalse(runner._ACTIVE)

    def test_shutdown_rejects_new_workers_and_is_idempotent(self):
        active = [MagicMock(), MagicMock()]
        runner._ACTIVE.update(active)
        with (patch.object(runner, "_kill_tree") as kill, patch.object(runner, "_kill_windows_trees") as batch,
              patch.object(runner.subprocess, "Popen") as spawn):
            runner.terminate_all()
            runner.terminate_all()
            if os.name == "nt":
                batch.assert_called_once()
                self.assertCountEqual(batch.call_args.args[0], active)
                kill.assert_not_called()
            else:
                self.assertCountEqual([call.args[0] for call in kill.call_args_list], active)
                batch.assert_not_called()
            for submit in (lambda: invoke("dot_astra"), runner.login):
                with self.assertRaises(LaneError) as error:
                    submit()
                self.assertEqual(error.exception.code, "shutting_down")
            spawn.assert_not_called()

    def test_private_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            keys = {"BRIDGE_MCP_HOME": str(home), "BRIDGE_MCP_OPENDESIGN_KEY": "dummy",
                    "OPENAI_API_KEY": "unrelated", "ANTHROPIC_AUTH_TOKEN": "unrelated",
                    "BRIDGE_OAUTH_SUBJECT": "unrelated", "CODEX_HOME": "unrelated"}
            with patch.dict(os.environ, keys):
                for lane in ("opencode_free", "dot_astra", "opendesign_go"):
                    env = worker_env(lane, home)
                    self.assertNotIn("unrelated", env.values())
                    self.assertEqual("dummy" in env.values(), lane == "opendesign_go")
                    self.assertEqual(env["USERPROFILE"], str(home))
                    self.assertNotIn(".codex-bridge" + os.sep, env["PATH"].lower())
                self.assertFalse(invoke("dot_astra")["configured"])
                with patch.dict(os.environ, {"BRIDGE_MCP_HOME": str(home / ".codex-bridge")}):
                    with self.assertRaises(LaneError):
                        state_dir()

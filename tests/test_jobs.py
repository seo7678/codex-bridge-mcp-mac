"""Serial failover and bounded parallel work without a network or user state."""
import asyncio
from pathlib import Path
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from bridge_mcp.errors import LaneError
from bridge_mcp.jobs import Jobs, AUTO, FALLBACK, PAGE, TTL
from bridge_mcp.runner import state_dir, worker_env, invoke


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


class EnvironmentTests(unittest.TestCase):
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

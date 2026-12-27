"""Offline SDK client/server tests over stdio and real loopback Streamable HTTP."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from bridge_mcp.server import create_server

ROOT = Path(__file__).resolve().parents[1]
TOOLS = {"bridge_status", "bridge_result", "deepseek_auto", "deepseek_free",
         "opendesign_go", "dot_astra", "dot_astra_parallel"}


def data(result):
    assert not result.is_error, result
    return result.structured_content or json.loads(result.content[0].text)


class MCPTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("BRIDGE_")}
        self.env.update(BRIDGE_MCP_HOME=str(home), PYTHONDONTWRITEBYTECODE="1")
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
            for _ in range(200):
                if proc.poll() is not None:
                    self.fail("server did not start")
                try:
                    with socket.create_connection(address, timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.05)
            await self.exercise(f"http://127.0.0.1:{address[1]}/mcp")
        finally:
            proc.terminate()
            proc.wait(timeout=10)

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

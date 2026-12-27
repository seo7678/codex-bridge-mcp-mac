"""Offline MCP wire contract, stopping at the provider process boundary."""
import base64
import json
import os
from pathlib import Path
import random
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from bridge_mcp import runner
from bridge_mcp.server import create_server

ROOT = Path(__file__).resolve().parents[1]
SINGLES = {"deepseek_auto": "opencode_free", "deepseek_free": "opencode_free",
           "opendesign_go": "opendesign_go", "dot_astra": "dot_astra"}
PARALLEL = "dot_astra_parallel"
QUESTIONS = ["first?", "second?", "third?", "fourth?"]


def png(seed):
    """Identical RGB layout, no metadata; only the pixel samples vary."""
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    rng = random.Random(seed)
    rows = b"".join(b"\0" + rng.randbytes(16 * 3) for _ in range(16))
    raw = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))
    return {"name": f"frame-{seed}.png", "mime_type": "image/png", "data": base64.b64encode(raw).decode("ascii")}


def schema(root, node):
    # The SDK may inline an object or reference a Pydantic definition.
    if "anyOf" in node:
        node, = (part for part in node["anyOf"] if part.get("type") != "null")
    if "$ref" in node:
        node = root["$defs"][node["$ref"].split("/")[-1]]
    return node


def data(result):
    assert not result.is_error, result.content
    return result.structured_content or json.loads(result.content[0].text)


class MultimodalWireTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        profile = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH") if k in os.environ}
        env.update(HOME=str(profile), USERPROFILE=str(profile), BRIDGE_MCP_HOME=str(profile / "state"),
                   TMPDIR=str(profile), TMP=str(profile), TEMP=str(profile))
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.addCleanup(runner.accept_workers)
        self.sent = []

        def invoke(lane, action, prompt=None, effort=None):
            if action == "status":
                return {"configured": True, "detail": ""}
            self.sent.append(action)
            # Correlate by the polled answer, never by thread scheduling order.
            return json.dumps([lane, action, prompt, effort])

        self.enterContext(patch("bridge_mcp.jobs.invoke", invoke))

    async def test_stdio_seven_tools_and_file_schemas(self):
        target = StdioServerParameters(command=sys.executable, env=dict(os.environ),
            args=["-B", "-X", "utf8", str(ROOT / "run_mcp.py"), "stdio"])
        async with Client(target) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
        self.assertEqual(set(tools), {*SINGLES, PARALLEL, "bridge_status", "bridge_result"})
        for name in (*SINGLES, PARALLEL):
            with self.subTest(tool=name):
                tool = tools[name]
                self.assertEqual((tool.meta or {}).get("openai/fileParams"), ["files"])
                root = tool.input_schema
                props = root["properties"]
                for key, required, optional in [
                    ("files", {"download_url", "file_id"}, {"mime_type", "file_name"}),
                    ("inline_files", {"name", "mime_type", "data"}, set()),
                ]:
                    self.assertNotIn(key, root["required"])
                    array = schema(root, props[key])
                    self.assertEqual(array["type"], "array")
                    item = schema(root, array["items"])
                    self.assertEqual(item["type"], "object")
                    self.assertEqual(set(item["required"]), required)
                    for field in required | optional:
                        self.assertEqual(schema(root, item["properties"][field])["type"], "string")
                if name == PARALLEL:
                    self.assertNotIn("file_indices", root["required"])
                    indices = schema(root, props["file_indices"])
                    for _ in range(2):
                        self.assertEqual(indices["type"], "array")
                        indices = indices["items"]
                    self.assertEqual(indices["type"], "integer")

    async def deliveries(self, name, args, levels, lane="dot_astra"):
        before = len(self.sent)
        async with Client(create_server()) as client:
            job = data(await client.call_tool(name, args))
            results = [data(await client.call_tool("bridge_result", {"job_id": key}))
                       for key in job.get("job_ids", [])]
        self.assertEqual(job.get("efforts"), levels, job)
        self.assertEqual(len(set(job["job_ids"])), len(levels))
        self.assertEqual(self.sent[before:], ["generate"] * len(levels))
        prompts = []
        for result, level in zip(results, levels, strict=True):
            self.assertEqual(result["state"], "done", result)
            self.assertEqual(result["effort"], level)
            via, action, prompt, effort = json.loads(result["text"])
            self.assertEqual((via, action, effort), (lane, "generate", level))
            prompts.append(prompt)
        return prompts

    def assert_images(self, blocks, question, files):
        self.assertIsInstance(blocks, list)
        self.assertEqual([b for b in blocks if b["type"] != "image"], [{"type": "text", "text": question}])
        self.assertEqual([b for b in blocks if b["type"] == "image"], [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": f["data"]}}
            for f in files])

    async def test_four_private_pairs_in_submit_order(self):
        files = [png(i) for i in range(5)]
        self.assertEqual(len({f["data"] for f in files}), 5)
        indices = [[2, 4], [2, 0], [2, 3], [2, 1]]
        prompts = await self.deliveries(PARALLEL, {
            "prompts": QUESTIONS, "inline_files": files, "file_indices": indices,
            "effort": ["low", "middle", "high", "ultra"]}, ["low", "medium", "high", "ultra"])
        for blocks, question, pair in zip(prompts, QUESTIONS, indices, strict=True):
            self.assert_images(blocks, question, [files[i] for i in pair])

    async def test_parallel_defaults_to_all_shared(self):
        files = [png(5), png(6)]
        prompts = await self.deliveries(PARALLEL, {"prompts": QUESTIONS, "inline_files": files}, ["medium"] * 4)
        for blocks, question in zip(prompts, QUESTIONS, strict=True):
            self.assert_images(blocks, question, files)

    async def test_single_routes(self):
        for name, lane in SINGLES.items():
            with self.subTest(tool=name):
                args = {"prompt": "which?", "inline_files": [png(7)], "effort": "high"}
                if name == "opendesign_go":
                    args["confirm_paid"] = True
                blocks, = await self.deliveries(name, args, ["high"], lane)
                self.assert_images(blocks, "which?", args["inline_files"])

    async def test_legacy_text_stays_a_string(self):
        prompts = await self.deliveries("dot_astra", {"prompt": "plain"}, ["medium"])
        self.assertEqual(prompts, ["plain"])

    async def test_bad_last_selection_or_payload_rejects_whole_batch(self):
        files = [png(i) for i in range(4)]
        cases = [("short", [[0], [1], [2]], files)]
        for last in ([4], [-1], [3, 3]):
            cases.append((last, [[0], [1], [2], last], files))
        for bad in ("not!base64", "bm90IGEgcG5n"):
            cases.append((bad, [[0], [1], [2], [3]], [*files[:3], {**files[3], "data": bad}]))
        for label, indices, payload in cases:
            with self.subTest(invalid=label):
                # A mistakenly accepted batch must not make the next case fail as busy.
                self.sent.clear()
                async with Client(create_server()) as client:
                    response = await client.call_tool(PARALLEL, {
                        "prompts": QUESTIONS, "inline_files": payload, "file_indices": indices})
                self.assertEqual(self.sent, [])
                if not response.is_error:
                    failure = data(response)
                    self.assertEqual(failure.get("state"), "error", failure)
                    self.assertNotIn("job_ids", failure)

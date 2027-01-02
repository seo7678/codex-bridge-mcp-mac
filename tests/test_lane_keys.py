"""Tests for persistent opt-in lane keys, OpenDesign Eco/Media split, OpenCode Go, and 3-leg Auto."""
import asyncio
import base64
import io
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib

from bridge_mcp import deepseek, dot_plan, effort, jobs, lane_keys, runner
from bridge_mcp.errors import LaneError


def _png_b64(width=16, height=16):
    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    return base64.b64encode(png).decode("ascii")


def _sse(*payloads):
    lines = [f"data: {json.dumps(p, ensure_ascii=False)}" for p in payloads]
    lines.append("data: [DONE]")
    return lines


class _FakeStream:
    def __init__(self, lines, status_code=200):
        self.lines = lines
        self.status_code = status_code
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_bytes(self, chunk_size=16384):
        yield ("\n".join(self.lines) + "\n").encode("utf-8")

    def iter_lines(self):
        yield from self.lines

    def read(self):
        return b""


class LaneKeysAndDeepSeekParityTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {
            "BRIDGE_MCP_HOME": str(self.home),
            "CODEX_BRIDGE_HOME": str(self.home),
        }, clear=False))
        for k in ("BRIDGE_MCP_ALLOW_OPENDESIGN_GO", "BRIDGE_MCP_OPENDESIGN_KEY",
                  "BRIDGE_MCP_ALLOW_OPENCODE_GO", "BRIDGE_MCP_OPENCODE_GO_KEY"):
            self.enterContext(patch.dict(os.environ, {k: ""}))
            os.environ.pop(k, None)

    def test_store_save_toggle_clear_and_env_override(self):
        for lane in ("opendesign_go", "opencode_go"):
            meta0 = lane_keys.read_lane(lane, self.home)
            self.assertFalse(meta0["configured"])
            self.assertFalse(meta0["key_present"])
            self.assertEqual(meta0["source"], "none")

            saved = lane_keys.save_key(lane, "sk-test-12345678", enabled=True, home=self.home)
            self.assertTrue(saved["configured"])
            self.assertTrue(saved["enabled"])
            self.assertNotIn("api_key", saved)
            self.assertEqual(saved["fingerprint"], lane_keys.fingerprint("sk-test-12345678"))

            key, allowed, source = lane_keys.resolve_key(lane, self.home)
            self.assertEqual((key, allowed, source), ("sk-test-12345678", True, "store"))

            toggled = lane_keys.set_enabled(lane, False, home=self.home)
            self.assertFalse(toggled["configured"])
            self.assertFalse(toggled["enabled"])
            self.assertTrue(toggled["key_present"])
            self.assertEqual(lane_keys.resolve_key(lane, self.home), ("", False, "store"))

            lane_keys.set_enabled(lane, True, home=self.home)
            allow_env, _ = lane_keys.env_names(lane)
            with patch.dict(os.environ, {allow_env: "0"}):
                self.assertEqual(lane_keys.resolve_key(lane, self.home), ("", False, "env_disabled"))

            self.assertTrue(lane_keys.clear_key(lane, self.home))
            self.assertFalse(lane_keys.read_lane(lane, self.home)["key_present"])

    def test_free_cooldown_persists_and_clears(self):
        self.assertEqual(lane_keys.free_cooldown_remaining(self.home), 0.0)
        lane_keys.mark_free_cooldown("free_quota", seconds=120.0, home=self.home)
        rem = lane_keys.free_cooldown_remaining(self.home)
        self.assertGreater(rem, 100.0)
        lane_keys.clear_free_cooldown(self.home)
        self.assertEqual(lane_keys.free_cooldown_remaining(self.home), 0.0)

    def test_opendesign_eco_for_text_and_media_for_image(self):
        lane_keys.save_key("opendesign_go", "sk-od-test-9999", enabled=True, home=self.home)
        import sys
        if str(runner.VENDOR) not in sys.path:
            sys.path.insert(0, str(runner.VENDOR))
        from backends import opencode

        seen_models = []

        def fake_stream(self_client, method, url, headers=None, json=None):
            seen_models.append((url, json["model"]))
            return _FakeStream(_sse(
                {"model": json["model"], "choices": [{"delta": {"content": "OK"}, "finish_reason": "stop"}]},
            ))

        with patch.object(opencode.KeepaliveClient, "stream", fake_stream):
            self.assertEqual(deepseek.generate("opendesign_go", "텍스트 질문"), "OK")
            img_prompt = [
                {"type": "text", "text": "이미지 확인"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": _png_b64()}},
            ]
            self.assertEqual(deepseek.generate("opendesign_go", img_prompt), "OK")

        self.assertEqual(seen_models, [
            ("https://amr-link.open-design.ai/v1/chat/completions", "deepseek-v4.1-flash-eco-1214"),
            ("https://amr-link.open-design.ai/v1/chat/completions", "deepseek-v4.1-flash-1214"),
        ])

    def test_opencode_go_lane_uses_go_endpoint_and_model(self):
        lane_keys.save_key("opencode_go", "sk-oc-go-123456", enabled=True, home=self.home)
        import sys
        if str(runner.VENDOR) not in sys.path:
            sys.path.insert(0, str(runner.VENDOR))
        from backends import opencode

        seen = []

        def fake_stream(self_client, method, url, headers=None, json=None):
            seen.append((url, headers.get("Authorization"), json["model"]))
            return _FakeStream(_sse(
                {"model": "deepseek-v4.1-flash", "choices": [{"delta": {"content": "42"}, "finish_reason": "stop"}]},
            ))

        with patch.object(opencode.KeepaliveClient, "stream", fake_stream):
            self.assertEqual(deepseek.generate("opencode_go", "6*7?"), "42")
            res = deepseek.probe("opencode_go")
            self.assertTrue(res["ok"])
            self.assertEqual(res["model"], "deepseek-v4.1-flash")

        self.assertEqual(seen[0], ("https://opencode.ai/zen/go/v1/chat/completions", "Bearer sk-oc-go-123456", "deepseek-v4.1-flash"))

    def test_dot_plan_direct_text_mode_for_session_without_tools(self):
        req = {"system": "Return JSON title", "messages": [{"role": "user", "content": "hi"}], "tools": []}
        with patch("bridge_mcp.dot.generate", return_value='{"title":"Hello"}') as gen:
            res = dot_plan.plan("dot_astra", req, "high", model="gpt-6.3-astra", direct_text=True)
            self.assertEqual(res, {"text": '{"title":"Hello"}', "calls": []})
            self.assertEqual(gen.call_args.kwargs.get("model"), "gpt-6.3-astra")
        # Default strict mode (codex-workers) still enforces the JSON envelope.
        with patch("bridge_mcp.dot.generate", return_value='{"title":"Hello"}'):
            with self.assertRaises(LaneError):
                dot_plan.plan("dot_astra", req, "high")

    def test_three_leg_auto_order_in_jobs(self):
        lane_keys.save_key("opencode_go", "sk-oc-go-123456", enabled=True, home=self.home)
        calls = []

        def fake_invoke(lane, action="status", prompt="", effort=None):
            if action == "status":
                return {"configured": True, "detail": "ok"}
            calls.append(lane)
            if lane == "opencode_free":
                raise LaneError("free_quota", "quota")
            if lane == "opencode_go":
                raise LaneError("go_quota", "quota")
            return f"{lane}:done"

        async def run():
            j = jobs.Jobs()
            with patch.object(jobs, "invoke", side_effect=fake_invoke):
                started = await j.start(jobs.AUTO, ["hello"], "max")
                jid = started["job_ids"][0]
                res = await j.result(jid, 0, 5)
            return res

        res = asyncio.run(run())
        self.assertEqual(res["state"], "done")
        self.assertEqual(res["provider"], "opendesign_go")
        self.assertEqual(res["text"], "opendesign_go:done")
        self.assertEqual(res["fallback_reason"], "free_quota")
        self.assertEqual(calls, ["opencode_free", "opencode_go", "opendesign_go"])
        self.assertEqual(effort.DOT_MODELS, ("gpt-6.3-astra", "gpt-6.2-astra", "gpt-6-astra", "gpt-6.2-sol"))

    def test_auto_jobs_fall_back_when_free_unconfigured_or_status_fails(self):
        calls = []

        def fake_invoke(lane, action="status", prompt="", effort=None):
            if action == "status":
                if lane == "opencode_free":
                    raise LaneError("dependency_missing", "opencode cli missing")
                return {"configured": lane == "opendesign_go", "detail": "ok"}
            calls.append(lane)
            return f"{lane}:ok"

        async def run():
            j = jobs.Jobs()
            with patch.object(jobs, "invoke", side_effect=fake_invoke):
                started = await j.start(jobs.AUTO, ["hello"], "max")
                self.assertEqual(started["state"], "running")
                return await j.result(started["job_ids"][0], 0, 5)

        res = asyncio.run(run())
        self.assertEqual(res["state"], "done")
        self.assertEqual(res["provider"], "opendesign_go")
        self.assertEqual(res["fallback_reason"], "free_outage")
        self.assertEqual(calls, ["opendesign_go"])


if __name__ == "__main__":
    unittest.main()

"""Tests for the ChatGPT Mac App session model provider, wire session mode, daemon safety, and config registration."""
import json
import os
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from bridge_mcp import chatgpt_register, codex_wire, lane_keys, provider_daemon, runner, session_provider
from bridge_mcp.errors import LaneError


class SessionProviderTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.codex_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {
            "BRIDGE_MCP_HOME": str(self.home),
            "CODEX_BRIDGE_HOME": str(self.home),
            "CODEX_HOME": str(self.codex_home),
        }, clear=False))
        self.token = "test_session_bearer_token_abcdef0123456789"
        self.app = session_provider.build_app(port=8766, token=self.token)
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8766")

    def _auth(self):
        return {"Authorization": f"Bearer {self.token}"}

    def test_health_returns_non_secret_instance_and_never_leaks_token(self):
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["service"], provider_daemon.SERVICE)
        self.assertEqual(data["instance"], provider_daemon.health_instance(self.token))
        self.assertNotIn(self.token, r.text)

    def test_v1_models_auth_origin_and_all_8_models(self):
        self.assertEqual(self.client.get("/v1/models").status_code, 401)
        self.assertEqual(self.client.get("/v1/models", headers={**self._auth(), "Origin": "http://127.0.0.1:8766"}).status_code, 403)
        self.assertEqual(self.client.get("/v1/models", headers={**self._auth(), "X-Forwarded-For": "1.2.3.4"}).status_code, 403)
        r = self.client.get("/v1/models?client_version=0.179.0", headers=self._auth())
        self.assertEqual(r.status_code, 200)
        models = r.json()["models"]
        slugs = [m["slug"] for m in models]
        self.assertEqual(slugs, [
            "bridge-dot-gpt-6.3-astra",
            "bridge-dot-gpt-6.2-astra",
            "bridge-dot-gpt-6-astra",
            "bridge-dot-gpt-6.2-sol",
            "bridge-deepseek-auto",
            "bridge-deepseek-free",
            "bridge-opendesign-go",
            "bridge-opencode-go",
        ])
        for m in models:
            for req_key in ("slug", "display_name", "supported_reasoning_levels", "shell_type",
                            "visibility", "supported_in_api", "priority", "support_verbosity",
                            "truncation_policy", "experimental_supported_tools", "base_instructions"):
                self.assertIn(req_key, m)

    def test_unknown_model_returns_actionable_400(self):
        r = self.client.post("/v1/responses", headers=self._auth(), json={
            "model": "gpt-6.3-astra", "input": "hello", "stream": False,
        })
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"]["code"], "model_not_found")

    def test_streaming_and_non_streaming_dot_and_auto_failover(self):
        seen = []

        def fake_status(lane, action="status", *a, **kw):
            return {"configured": True, "detail": "ok"}

        def fake_plan(lane, req, eff, stop, *, model=None, direct_text=False):
            seen.append((lane, eff, model, direct_text, bool(req["tools"])))
            if lane == "opencode_free":
                raise LaneError("free_quota", "quota")
            if lane == "dot_astra":
                return {"text": '```json\n{"title":"ok"}\n```', "calls": []}
            return {"text": f"reply:{lane}:{model or ''}:{eff}", "calls": []}

        with patch.object(runner, "invoke", side_effect=fake_status), \
             patch.object(runner, "plan", side_effect=fake_plan):
            # 1) Non-streaming Dot 6.3 Astra without tools (direct_text=True, text.format supported & fence-stripped)
            r1 = self.client.post("/v1/responses", headers=self._auth(), json={
                "model": "bridge-dot-gpt-6.3-astra",
                "reasoning": {"effort": "xhigh"},
                "stream": False,
                "text": {"format": {"type": "json_object"}},
                "input": [{"type": "message", "role": "user", "content": "title"}],
            })
            self.assertEqual(r1.status_code, 200)
            body1 = r1.json()
            self.assertEqual(body1["status"], "completed")
            self.assertEqual(body1["output"][0]["content"][0]["text"], '{"title":"ok"}')

            # 2) Streaming DeepSeek Auto with medium->high mapping and Free->OpenCode Go failover
            r2 = self.client.post("/v1/responses", headers=self._auth(), json={
                "model": "bridge-deepseek-auto",
                "reasoning": {"effort": "medium"},
                "stream": True,
                "tools": [
                    {"type": "web_search"},
                    {"type": "function", "name": "exec_command", "description": "run",
                     "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}}},
                ],
                "input": [
                    {"type": "reasoning", "id": "rs_1", "summary": []},
                    {"type": "message", "role": "developer", "content": "be concise"},
                    {"type": "message", "role": "user", "content": "hello"},
                ],
            })
            self.assertEqual(r2.status_code, 200)
            self.assertIn("event: response.created\n", r2.text)
            self.assertIn("event: response.completed\n", r2.text)
            self.assertIn("reply:opencode_go::high", r2.text)

        self.assertEqual(seen[0], ("dot_astra", "xhigh", "gpt-6.3-astra", True, False))
        self.assertEqual(seen[1], ("opencode_free", "high", None, False, True))
        self.assertEqual(seen[2], ("opencode_go", "high", None, False, True))
        # Free cooldown was recorded after free_quota
        self.assertGreater(lane_keys.free_cooldown_remaining(self.home), 0.0)

    def test_codex_wire_session_mode_keeps_worker_mode_strict(self):
        body = {
            "model": "bridge-dot-gpt-6.2-astra",
            "tools": [
                {"type": "web_search"},
                {"type": "function", "name": "request_permissions", "description": "ask", "parameters": {"type": "object"}},
                {"type": "custom", "name": "apply_patch", "description": "patch"},
            ],
            "input": [
                {"type": "web_search_call", "id": "ws_1"},
                {"type": "compaction", "summary": "Earlier summary"},
                {"type": "message", "role": "user", "content": "continue"},
            ],
        }
        with self.assertRaises(LaneError):
            codex_wire.decode(body, session_mode=False)
        decoded = codex_wire.decode(body, session_mode=True)
        self.assertIn("Earlier summary", decoded["system"])
        self.assertEqual({t["name"] for t in decoded["tools"]}, {"request_permissions", "apply_patch"})

    def test_chatgpt_register_fresh_upgrade_and_conflict(self):
        cfg = self.codex_home / "config.toml"
        cfg.write_text('# keep me\nmodel = "gpt-6.3-astra"\nmodel_provider = "openai"\n', encoding="utf-8")
        res = chatgpt_register.apply_registration(self.home, port=8766)
        self.assertEqual(res["state"], "applied")
        parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
        # Top-level OpenAI selection is NEVER overwritten
        self.assertEqual(parsed["model"], "gpt-6.3-astra")
        self.assertEqual(parsed["model_provider"], "openai")
        self.assertIn("codex-bridge", parsed["mcp_servers"])
        self.assertIn("codex-bridge", parsed["model_providers"])
        self.assertEqual(parsed["model_providers"]["codex-bridge"]["model_catalog_url"], "http://127.0.0.1:8766/v1/models")
        self.assertNotIn("capabilities", parsed["model_providers"]["codex-bridge"])
        self.assertTrue(cfg.read_text(encoding="utf-8").startswith("# keep me\n"))

        # Re-applying is idempotent
        res2 = chatgpt_register.apply_registration(self.home, port=8766)
        self.assertEqual(res2["state"], "already_registered")

        # Unrelated third-party codex-bridge provider is refused cleanly
        cfg.write_text('[model_providers.codex-bridge]\nname = "Other"\nbase_url = "https://other.example/v1"\n', encoding="utf-8")
        with self.assertRaises(LaneError) as raised:
            chatgpt_register.apply_registration(self.home, port=8766)
        self.assertEqual(raised.exception.code, "config_conflict")

    def test_wire_hardening_structured_json_tool_schema_and_opaque_compaction(self):
        # OpenCode Go context window matches 1M vendor window
        models = {m["slug"]: m for m in session_provider.catalog_response()["models"]}
        self.assertEqual(models["bridge-opencode-go"]["context_window"], 1000000)

        # Opaque encrypted compaction raises invalid_request
        with self.assertRaises(LaneError) as exc:
            codex_wire.decode({
                "model": "bridge-dot-gpt-6.2-astra",
                "input": [
                    {"type": "compaction", "encrypted_content": "gAAAAAB..."},
                    {"type": "message", "role": "user", "content": "hi"},
                ],
            }, session_mode=True)
        self.assertEqual(exc.exception.code, "invalid_request")

        # Structured json_schema rejects invalid output & accepts valid output
        schema_body = {
            "model": "bridge-dot-gpt-6.2-astra",
            "text": {"format": {"type": "json_schema", "schema": {
                "type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}}},
            "input": [{"type": "message", "role": "user", "content": "title"}],
        }
        with self.assertRaises(LaneError):
            codex_wire.encode_output(schema_body, {"text": "not json", "calls": []}, session_mode=True)
        with self.assertRaises(LaneError):
            codex_wire.encode_output(schema_body, {"text": '{"wrong":1}', "calls": []}, session_mode=True)
        out = codex_wire.encode_output(schema_body, {"text": '{"title":"ok"}', "calls": []}, session_mode=True)
        self.assertEqual(out[0]["content"][0]["text"], '{"title":"ok"}')

        # Function tool call schema validation rejects missing required fields
        tool_body = {
            "model": "bridge-deepseek-free",
            "tools": [{"type": "function", "name": "exec_command", "description": "run",
                       "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}, "required": ["cmd"]}}],
            "input": [{"type": "message", "role": "user", "content": "run ls"}],
        }
        with self.assertRaises(LaneError):
            codex_wire.encode_output(tool_body, {"text": "", "calls": [{"id": "call_1", "name": "exec_command", "input": {}}]}, session_mode=True)

        # encode_response_json honors explicit response_id
        resp = codex_wire.encode_response_json(schema_body, {"text": '{"title":"ok"}', "calls": []},
                                               response_id="resp_fixed123", created_at=1700000000, session_mode=True)
        self.assertEqual(resp["id"], "resp_fixed123")
        self.assertEqual(resp["created_at"], 1700000000)

    def test_auto_no_replay_on_go_rate_limit_and_free_status_exception_fallback(self):
        # 1) OpenCode Go rate_limited must NOT replay to OpenDesign Go
        calls = []

        def fake_status(lane, action="status", *a, **kw):
            if lane == "opencode_free":
                raise LaneError("dependency_missing", "cli missing")
            return {"configured": True, "detail": "ok"}

        def fake_plan(lane, req, eff, stop, **kw):
            calls.append(lane)
            if lane == "opencode_go":
                raise LaneError("rate_limited", "midstream 429")
            return {"text": "should-not-run", "calls": []}

        with patch.object(runner, "invoke", side_effect=fake_status), \
             patch.object(runner, "plan", side_effect=fake_plan):
            r = self.client.post("/v1/responses", headers=self._auth(), json={
                "model": "bridge-deepseek-auto", "stream": False,
                "input": [{"type": "message", "role": "user", "content": "hi"}],
            })
        self.assertEqual(r.status_code, 503)
        self.assertEqual(calls, ["opencode_go"])  # skipped broken free, did not replay onto opendesign_go

    def test_chatgpt_register_preserves_extra_user_mcp_keys(self):
        cfg = self.codex_home / "config.toml"
        chatgpt_register.apply_registration(self.home, port=8766)
        raw = cfg.read_text(encoding="utf-8")
        # Inject user keys on our managed MCP table
        raw = raw.replace("startup_timeout_sec = 30", 'startup_timeout_sec = 30\nenabled = true\ndisabled_tools = ["opendesign_go"]')
        cfg.write_text(raw, encoding="utf-8")
        info = chatgpt_register.inspect_registration(self.home, port=8766)
        self.assertTrue(info["mcp_registered"])
        res = chatgpt_register.apply_registration(self.home, port=8767)
        self.assertEqual(res["state"], "upgraded")
        parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
        self.assertEqual(parsed["mcp_servers"]["codex-bridge"]["enabled"], True)
        self.assertEqual(parsed["mcp_servers"]["codex-bridge"]["disabled_tools"], ["opendesign_go"])


if __name__ == "__main__":
    unittest.main()

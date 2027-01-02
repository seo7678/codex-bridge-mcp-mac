"""Tests for the cloned 7-skin local dashboard frontend, assets, security boundaries, and management API."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from bridge_mcp import dashboard, lane_keys, runner, server, session_provider


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.codex_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {
            "BRIDGE_MCP_HOME": str(self.home),
            "CODEX_BRIDGE_HOME": str(self.home),
            "CODEX_HOME": str(self.codex_home),
        }, clear=False))
        self.token = "dashboard_test_bearer_token_0123456789abcdef"
        self.app = session_provider.build_app(
            port=8766, token=self.token, dashboard_routes=dashboard.routes(self.home, 8766)
        )
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8766")

    def _post_headers(self):
        return {
            "Origin": "http://127.0.0.1:8766",
            "X-Codex-Bridge-Dashboard": "1",
            "Content-Type": "application/json",
        }

    def test_all_37_assets_7_skins_18_binary_routes_and_unique_csp_nonce(self):
        r1 = self.client.get("/")
        r2 = self.client.get("/dashboard")
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        csp1 = r1.headers["content-security-policy"]
        csp2 = r2.headers["content-security-policy"]
        self.assertNotEqual(csp1, csp2)  # per-response random nonce
        self.assertIn("frame-ancestors 'none'", csp1)
        self.assertEqual(r1.headers["x-frame-options"], "DENY")
        self.assertEqual(r1.headers["cache-control"], "no-store")
        for marker in ("__NONCE__", "__BASE_CSS__", "__SKINS_CSS__", "__USAGE_CSS__",
                       "__OVERVIEW_CSS__", "__MODELS_CSS__", "__SKIN_IDS__", "__DEFAULT_SKIN__", "__SKIN_OPTIONS__"):
            self.assertNotIn(marker, r1.text)
        for skin_id, _ in dashboard.DASHBOARD_SKINS:
            self.assertIn(f'value="{skin_id}"', r1.text)
        self.assertNotIn(self.token, r1.text)

        self.assertEqual(len(dashboard.SKIN_ASSET_PATHS), 18)
        for path in sorted(dashboard.SKIN_ASSET_PATHS):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, path)
            self.assertGreater(len(resp.content), 100, path)
            expected_ct = "font/woff2" if path.endswith(".woff2") else "image/png"
            self.assertTrue(resp.headers["content-type"].startswith(expected_ct), (path, resp.headers["content-type"]))

    def test_security_guards_and_public_mcp_app_never_mounts_dashboard(self):
        # Cross-site or missing CSRF header rejected on POST
        self.assertEqual(self.client.post("/api/dashboard/setup/apply", json={}).status_code, 403)
        self.assertEqual(self.client.post(
            "/api/dashboard/setup/apply",
            headers={"Origin": "https://evil.example", "X-Codex-Bridge-Dashboard": "1"},
            json={},
        ).status_code, 403)
        self.assertEqual(self.client.get("/api/dashboard/status", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)
        self.assertEqual(self.client.get("/api/dashboard/status", headers={"X-Forwarded-For": "1.2.3.4"}).status_code, 403)

        # Public/HTTP MCP server NEVER serves dashboard HTML or management routes
        mcp_client = TestClient(server.http_app(), base_url="http://127.0.0.1:8765")
        self.assertNotEqual(mcp_client.get("/").status_code, 200)
        self.assertNotEqual(mcp_client.get("/dashboard").status_code, 200)
        self.assertNotEqual(mcp_client.get("/api/dashboard/status").status_code, 200)

    def test_dashboard_status_models_and_key_management_actions(self):
        r_status = self.client.get("/api/dashboard/status")
        self.assertEqual(r_status.status_code, 200)
        st = r_status.json()
        self.assertEqual(st["session_provider"]["model_count"], 8)
        self.assertEqual(st["deepseek"]["auto_order"], ["opencode_free", "opencode_go", "opendesign_go"])
        self.assertEqual(st["dot"]["models"], ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6-astra", "gpt-6.2-sol"])
        self.assertNotIn(self.token, r_status.text)

        r_models = self.client.get("/api/dashboard/models")
        self.assertEqual(r_models.status_code, 200)
        self.assertEqual(len(r_models.json()["models"]), 8)

        # Save OpenDesign Go key with mocked live probe -> never leaks raw key
        secret_key = "sk-od-super-secret-value-1234"
        with patch.object(runner, "probe", return_value={"ok": True, "lane": "opendesign_go", "model": "deepseek-v4.1-flash-eco-1214", "error_code": None, "detail": "ok"}):
            r_save = self.client.post(
                "/api/dashboard/deepseek/opendesign",
                headers=self._post_headers(),
                json={"api_key": secret_key, "verify": True},
            )
        self.assertEqual(r_save.status_code, 200, r_save.text)
        self.assertNotIn(secret_key, r_save.text)
        self.assertTrue(lane_keys.read_lane("opendesign_go", self.home)["configured"])

        # Toggle disable & clear
        r_dis = self.client.post(
            "/api/dashboard/deepseek/opendesign/enable",
            headers=self._post_headers(),
            json={"enabled": False},
        )
        self.assertEqual(r_dis.status_code, 200)
        self.assertFalse(lane_keys.read_lane("opendesign_go", self.home)["configured"])

        r_clr = self.client.post(
            "/api/dashboard/deepseek/opendesign/clear",
            headers=self._post_headers(),
            json={},
        )
        self.assertEqual(r_clr.status_code, 200)
        self.assertIs(r_clr.json()["removed"], True)
        self.assertFalse(lane_keys.read_lane("opendesign_go", self.home)["key_present"])

        # Setup apply registers ChatGPT Mac app provider cleanly
        r_apply = self.client.post("/api/dashboard/setup/apply", headers=self._post_headers(), json={})
        self.assertEqual(r_apply.status_code, 200, r_apply.text)
        self.assertEqual(r_apply.json()["state"], "applied")

    def test_operations_header_guard_status_redaction_and_by_provider_activity(self):
        from bridge_mcp import dashboard_state

        # Operation lookup requires X-Codex-Bridge-Dashboard header
        self.assertEqual(self.client.get("/api/dashboard/operations/abc123").status_code, 403)
        self.assertEqual(
            self.client.get("/api/dashboard/operations/abc123", headers={"X-Codex-Bridge-Dashboard": "1"}).status_code,
            404,
        )

        # Pending op auth_url/user_code/device_url are redacted in GET /api/dashboard/status
        dash = self.app.routes[-1].endpoint
        dash.operations["op123"] = {
            "id": "op123", "kind": "dot-login", "state": "pending",
            "auth_url": "https://auth.openai.com/oauth/authorize?state=secret",
        }
        st = self.client.get("/api/dashboard/status").json()
        self.assertEqual(st["dot"]["login_op"]["id"], "op123")
        self.assertNotIn("auth_url", st["dot"]["login_op"])
        op = self.client.get("/api/dashboard/operations/op123", headers={"X-Codex-Bridge-Dashboard": "1"}).json()
        self.assertIn("auth_url", op)

        # Activity tracks by_provider for Auto turns served by OpenDesign Go
        dashboard_state.record_start("req-auto-1", transport="session", model_id="bridge-deepseek-auto",
                                     lane="deepseek_auto", effort="max")
        dashboard_state.record_finish("req-auto-1", provider="opendesign_go", state="done",
                                      duration_ms=420, fallback_reason="free_quota")
        snap = dashboard_state.snapshot()
        self.assertEqual(snap["today"]["by_lane"]["deepseek_auto"], 1)
        self.assertEqual(snap["today"]["by_provider"]["opendesign_go"], 1)


if __name__ == "__main__":
    unittest.main()

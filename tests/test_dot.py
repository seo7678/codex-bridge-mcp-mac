"""Offline contract tests. No credentials, browser, network or real jobs."""
import base64
from concurrent.futures import ThreadPoolExecutor
import errno
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from bridge_mcp import dot
from bridge_mcp.errors import LaneError


class OfflineDotTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.profile = self.home / "dot" / "login"
        vendor = Path(__file__).resolve().parents[1] / "vendor" / "bridge"
        env = dict.fromkeys(("BRIDGE_MCP_HOME", "USERPROFILE", "HOME", "CODEX_BRIDGE_HOME"), str(self.home))
        for manager in (patch.dict(os.environ, env), patch.object(sys, "path", [str(vendor), *sys.path]),
                        patch("http.client.HTTPSConnection", side_effect=AssertionError("network")),
                        patch("httpx.Client", side_effect=AssertionError("network"))):
            manager.start()
            self.addCleanup(manager.stop)


class DotTests(OfflineDotTest):
    def configure(self):
        self.profile.mkdir(parents=True)
        for filename in ("account.sha256", "auth.json"):
            (self.profile / filename).touch()

    def test_status_and_missing_login_are_read_only(self):
        self.assertFalse(dot.status("dot_astra")["configured"])
        with self.assertRaises(LaneError) as raised:
            dot.generate("dot_astra", "test")
        self.assertEqual(raised.exception.code, "auth_required")
        self.assertEqual(list(self.home.iterdir()), [])
        self.configure()
        with patch.object(Path, "read_text", side_effect=AssertionError("credential read")):
            self.assertTrue(dot.status("dot_astra")["configured"])

    def test_invalid_lane_or_home(self):
        with self.assertRaises(LaneError):
            dot.generate("other", "prompt")
        with patch.dict(os.environ, {"BRIDGE_MCP_HOME": str(self.home / "elsewhere")}):
            self.assertFalse(dot.status("dot_astra")["configured"])
            with self.assertRaises(LaneError):
                dot.generate("dot_astra", "prompt")

    def test_hosted_wire(self):
        self.configure()
        prompt = "  한글\n두 번째 줄 "
        calls = []
        replies = {
            "Prewarm": {"threadId": "thread"},
            "Resume": {},
            "AddUserMessage": {"turnId": "turn"},
            "ListTurns": {"data": {"values": [{"id": "turn", "status": "COMPLETED"}]}},
            "ListItems": {"data": {"values": [{"item": {"agentMessage": {"text": "정답\n"}}}]}},
            "ArchiveThread": {},
        }

        def transport(_client, body, headers, timeout):
            payload = json.loads(body)
            method = payload["method"].split("/")[-1]
            calls.append((method, payload["request"]))
            return 200, json.dumps({"response": replies[method]}).encode()

        with dot._backend(self.home / "dot") as (hosted, login):
            self.assertEqual(login.profile(), self.profile)
            with (patch.object(login, "authorize", return_value=lambda: ("dummy", "dummy")),
                  patch.object(hosted.Client, "aeon_id", return_value="aeon"),
                  patch.object(hosted.Client, "_https", transport),
                  patch.object(hosted.time, "sleep")):
                self.assertEqual(dot.generate("dot_astra", prompt), "정답\n")
        self.assertEqual([method for method, _ in calls], list(replies))
        requests = dict(calls)
        self.assertNotIn("dynamicTools", requests["Prewarm"])
        self.assertFalse(requests["Prewarm"]["config"]["features"]["flags"]["apps"])
        for method in ("Prewarm", "AddUserMessage"):
            self.assertEqual(requests[method]["model"], "gpt-6.2-astra")
        self.assertEqual(requests["AddUserMessage"]["effort"], "medium")
        self.assertEqual(requests["AddUserMessage"]["input"]["values"], [{"text": {"text": prompt}}])
        self.assertEqual(requests["ArchiveThread"], {"threadId": "thread"})
        self.assertFalse((self.home / "dot" / "hosted.sqlite").exists())

    def test_archive_on_failure_and_no_fallback(self):
        self.configure()
        with dot._backend(self.home / "dot") as (hosted, _), patch.object(hosted, "Client") as factory:
            client = factory.return_value
            client.create.return_value = "thread"
            client.ask.side_effect = hosted.backend.Unavailable("private provider message")
            client.archive.side_effect = OSError("private archive message")
            with self.assertRaises(LaneError) as raised:
                dot.generate("dot_astra", "prompt")
            self.assertNotIn("private", str(raised.exception))
            client.create.assert_called_once()
            client.ask.assert_called_once()
            client.archive.assert_called_once_with("thread")

    def test_dot_levels_and_62_only(self):
        self.configure()
        with dot._backend(self.home / "dot") as (hosted, _), patch.object(hosted, "Client") as factory:
            self.assertEqual(set(hosted.MODELS.values()),
                             {"gpt-6.3-astra", "gpt-6.2-astra", "gpt-6-astra", "gpt-6.2-sol"})
            client = factory.return_value
            client.create.return_value = "thread"
            client.ask.return_value = "ok"
            for level in ("low", "medium", "middle", "high", "xhigh", "max", "ultra"):
                with self.subTest(level=level):
                    self.assertEqual(dot.generate("dot_astra", "prompt", level), "ok")
                    client.create.assert_called_with("gpt-6.2-astra")
                    client.ask.assert_called_with("thread", "prompt", "gpt-6.2-astra",
                                                  "medium" if level == "middle" else level)
            for model in ("gpt-6.3-astra", "gpt-6-astra", "gpt-6.2-sol"):
                with self.subTest(model=model):
                    self.assertEqual(dot.generate("dot_astra", "prompt", "high", model=model), "ok")
                    client.create.assert_called_with(model)
                    client.ask.assert_called_with("thread", "prompt", model, "high")
            with self.assertRaises(LaneError):
                dot.generate("dot_astra", "prompt", "persistent")
            with self.assertRaises(LaneError):
                dot.generate("dot_astra", "prompt", "high", model="gpt-9-unknown")
            self.assertEqual(client.create.call_count, 10)


class VendorTest(OfflineDotTest):
    def setUp(self):
        super().setUp()
        self.hosted, self.login = self.enterContext(dot._backend(self.profile.parent))
        self.refresh = self.login.dot_refresh
        self.unavailable = self.hosted.backend.Unavailable


class LoginTests(VendorTest):
    def setUp(self):
        super().setUp()
        self.now = self.enterContext(patch("time.time", return_value=1_800_000_000))
        self.auth = self.profile / "auth.json"
        self.pin = self.profile / "account.sha256"
        self.failed = self.profile / "refresh.failed"

    def candidate(self, account="A", ttl=3600, refresh="test-refresh"):
        claims = {"exp": self.now() + ttl, "https://api.openai.com/auth": {"chatgpt_account_id": account}}
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        token = f"test.{payload}.signature"
        return {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
                "tokens": {"account_id": account, "access_token": token, "id_token": token, "refresh_token": refresh}}

    def seed(self, ttl=-1):
        self.profile.mkdir(parents=True, exist_ok=True)
        data = self.candidate(ttl=ttl)
        self.auth.write_bytes(json.dumps(data).encode())
        self.pin.write_bytes(self.login._pin("A").encode())
        return data

    def test_wrong_account_preserves_expired_login_then_retry(self):
        self.seed()
        self.failed.write_bytes(b"old failure")
        before = self.auth.read_bytes(), self.pin.read_bytes()
        with patch.object(self.login, "_browser_login", side_effect=[self.candidate("B"), self.candidate()]):
            with self.assertRaisesRegex(self.unavailable, "^dot_account_changed$"):
                self.login.sign_in()
            self.assertEqual((self.auth.read_bytes(), self.pin.read_bytes()), before)
            self.assertEqual(self.failed.read_bytes(), b"old failure")
            self.login.sign_in()
        self.assertEqual(self.login.authorize()()[1], "A")
        self.assertEqual(self.pin.read_bytes(), before[1])
        self.assertFalse(self.failed.exists())

    def test_recover_mismatched_or_corrupt_login_with_valid_pin(self):
        self.seed()
        pin = self.pin.read_bytes()
        for bad in (json.dumps(self.candidate("B")).encode(), b"{", b'{"tokens": {}}'):
            with self.subTest(bad=bad), patch.object(self.login, "_browser_login", return_value=self.candidate()):
                self.auth.write_bytes(bad)
                self.login.sign_in()
                self.assertEqual(self.login.authorize()()[1], "A")
                self.assertEqual(self.pin.read_bytes(), pin)

    def test_existing_login_requires_reauth_and_preserves_binding(self):
        self.seed(ttl=3600)
        before = self.auth.read_bytes(), self.pin.read_bytes()
        opener = Mock()
        with patch.object(self.login, "_browser_login", side_effect=[self.candidate("B"), self.candidate()]) as browser:
            with self.assertRaisesRegex(self.unavailable, "^dot_login_exists$"):
                self.login.sign_in()
            browser.assert_not_called()
            with self.assertRaisesRegex(self.unavailable, "^dot_account_changed$"):
                self.login.sign_in(reauth=True)
            self.assertEqual((self.auth.read_bytes(), self.pin.read_bytes()), before)
            self.login.sign_in(reauth=True, opener=opener)
            browser.assert_called_with(self.profile, opener=opener)
        self.assertEqual(self.pin.read_bytes(), before[1])

    def test_invalid_binding_and_invalid_candidate_never_publish(self):
        self.seed()
        before = self.auth.read_bytes()
        with patch.object(self.login, "_browser_login") as browser:
            for bad in (b"truncated", b"g" * 64, b"\xff" * 64):
                self.pin.write_bytes(bad)
                with self.assertRaisesRegex(self.unavailable, "^invalid_dot_binding$"):
                    self.login.sign_in(reauth=True)
            browser.assert_not_called()
            self.pin.write_bytes(self.login._pin("A").encode())
            candidate = self.candidate()
            candidate["tokens"]["id_token"] = self.candidate("B")["tokens"]["id_token"]
            for invalid in (candidate, self.candidate(refresh=None), self.candidate(refresh=123)):
                browser.return_value = invalid
                with self.assertRaisesRegex(self.unavailable, "^dot_login_invalid$"):
                    self.login.sign_in()
                self.assertEqual(self.auth.read_bytes(), before)

    def test_duplicate_pool_or_other_account_never_published(self):
        self.seed(ttl=3600)
        for options in ({"name": "login-2"}, {"other": True}):
            with self.subTest(options=options), patch.object(self.login, "_browser_login", return_value=self.candidate()):
                with self.assertRaisesRegex(self.unavailable, "^same_dot_account$"):
                    self.login.sign_in(**options)
                home = self.login.profile(**options)
                self.assertFalse((home / "auth.json").exists())
                self.assertFalse((home / "account.sha256").exists())

    def simulate_callback(self):
        from backends import codex_login

        def callback(manager, server, login_id):
            state = manager._login["oauth_state"]
            manager._handle_callback(login_id, Mock(path=f"/auth/callback?state={state}&code=dummy"))

        bind = self.enterContext(patch.object(codex_login.LoginManager, "_bind_callback"))
        bind.return_value.server_address = ("127.0.0.1", 3210)
        self.enterContext(patch.object(codex_login.LoginManager, "_start_callback", autospec=True, side_effect=callback))
        return bind

    def test_sign_in_bad_ca_fails_before_browser_without_changing_credentials(self):
        bind = self.simulate_callback()
        opener = Mock()
        malformed = self.home / "private.pem"
        malformed.write_text("not a certificate", encoding="utf-8")
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("SSL_CERT_FILE", None)
        os.environ.pop("SSL_CERT_DIR", None)
        for reauth in (False, True):
            if reauth:
                self.seed(ttl=3600)
                before = self.auth.read_bytes(), self.pin.read_bytes()
            for key, path in (("SSL_CERT_FILE", self.home / "missing.pem"), ("SSL_CERT_FILE", malformed),
                              ("SSL_CERT_DIR", self.home / "missing-dir")):
                with self.subTest(reauth=reauth, path=path.name), patch.dict(os.environ, {key: str(path)}):
                    if reauth:
                        with self.assertRaises(LaneError) as existing:
                            dot.sign_in(opener=opener)
                        self.assertEqual(existing.exception.code, "already_configured")
                    with self.assertRaises(LaneError) as caught:
                        dot.sign_in(reauth=reauth, opener=opener)
                    self.assertEqual(caught.exception.code, "tls_error")
                    self.assertIn(key, caught.exception.message)
                    self.assertNotIn(str(path), caught.exception.message)
                    if reauth:
                        self.assertEqual((self.auth.read_bytes(), self.pin.read_bytes()), before)
                    else:
                        self.assertFalse(self.auth.exists() or self.pin.exists())
        bind.assert_not_called()
        opener.assert_not_called()

    def test_sign_in_certificate_failure_during_token_exchange(self):
        import httpcore
        import httpx

        self.simulate_callback()
        self.enterContext(patch.object(dot.tls, "context", return_value=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)))
        for reauth in (False, True):
            if reauth:
                self.seed(ttl=3600)
                before = self.auth.read_bytes(), self.pin.read_bytes()
            wrapped = httpx.ConnectError("private")
            wrapped.__cause__ = httpcore.ConnectError("private")
            wrapped.__cause__.__context__ = ssl.SSLCertVerificationError("private")
            transient = httpx.ConnectError("CERTIFICATE_VERIFY_FAILED")
            transient.__cause__ = ssl.SSLEOFError("private")
            transient.__cause__.__context__ = transient  # malformed chain must terminate
            for error, expected in ((ssl.SSLCertVerificationError("private"), "tls_error"),
                                    (wrapped, "tls_error"), (transient, "auth_required")):
                with self.subTest(reauth=reauth, error=error), patch("httpx.Client") as client:
                    client.return_value.post.side_effect = error
                    with self.assertRaises(LaneError) as caught:
                        dot.sign_in(reauth=reauth, opener=Mock())
                    self.assertEqual(caught.exception.code, expected)
                    self.assertNotIn("private", caught.exception.message)
                    client.return_value.post.assert_called_once()
                    client.return_value.close.assert_called_once()
                    if reauth:
                        self.assertEqual((self.auth.read_bytes(), self.pin.read_bytes()), before)
                    else:
                        self.assertFalse(self.auth.exists() or self.pin.exists())

    def test_sign_in_reuses_verified_context_for_callback_exchange(self):
        self.simulate_callback()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        with (patch.object(dot.tls, "context", return_value=context) as factory, patch("httpx.Client") as client):
            response = client.return_value.post.return_value
            response.status_code = 200
            response.json.return_value = self.candidate()["tokens"]
            dot.sign_in(opener=Mock())
            factory.assert_called_once_with()
            client.assert_called_once_with(timeout=30.0, verify=context)
            client.return_value.close.assert_called_once_with()

    def test_browser_returns_candidate_in_memory_and_uses_opener(self):
        from backends import codex_login

        opener = Mock()
        expected = self.candidate()
        with patch.object(codex_login, "LoginManager") as factory:
            manager = factory.return_value
            manager.begin.return_value = {"login_id": "id"}
            manager.poll.side_effect = lambda _: {
                "state": "done", "account": factory.call_args.kwargs["on_tokens"](expected["tokens"])}
            result = self.login._browser_login(self.profile, opener=opener)
            self.assertIs(factory.call_args.kwargs["opener"], opener)
            self.assertEqual(result, expected)
            self.assertFalse(self.auth.exists())

    def test_first_login_atomic_private_auth_then_pin(self):
        published = []
        replace = os.replace

        def inspect(source, target):
            source, target = Path(source), Path(target)
            self.assertEqual(source.parent, self.profile)
            self.assertFalse(target.exists())
            if target == self.pin:
                self.assertEqual(source.read_bytes(), hashlib.sha256(b"A").hexdigest().encode())
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o600)
            published.append(target)
            replace(source, target)

        with (patch.object(self.login, "_browser_login", return_value=self.candidate()),
              patch("os.replace", side_effect=inspect), patch("os.fsync", wraps=os.fsync) as sync):
            self.login.sign_in()
            self.assertEqual(sync.call_count, 2)
        self.assertEqual(published, [self.auth, self.pin])
        if os.name == "posix":
            for directory in (self.profile, self.profile.parent):
                self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((self.profile / "refresh.lock").stat().st_mode), 0o600)

    def test_posix_lock_deadline_and_nonblocking_sign_in(self):
        self.seed()
        # Simulate POSIX even on the Windows development host.
        posix = SimpleNamespace(**{**vars(os), "name": "posix", "fchmod": Mock()})
        fcntl = Mock(LOCK_EX=2, LOCK_NB=4)
        fcntl.flock.side_effect = BlockingIOError
        with (patch.object(self.refresh, "os", posix), patch.dict(sys.modules, fcntl=fcntl),
              patch.object(self.refresh, "LOCK_WAIT_S", 0.05), patch("time.sleep") as sleep,
              patch("time.monotonic", side_effect=[0, 0, 0.05, 1, 2])):
            with self.assertRaises(self.refresh.RefreshError) as caught, self.refresh.locked(self.profile):
                self.fail("lock unexpectedly acquired")
            self.assertEqual(caught.exception.reason, "busy")
            self.assertEqual(fcntl.flock.call_count, 2)
            self.assertEqual(fcntl.flock.call_args.args[1], fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError), self.refresh.locked(self.profile, wait=False):
                self.fail("lock unexpectedly acquired")
            with self.assertRaisesRegex(self.unavailable, "^dot_login_busy$"):
                self.login.sign_in()
            sleep.assert_called_once_with(0.05)

    def test_linked_refresh_files_cannot_redirect_reads_or_locks(self):
        self.seed()
        linked = Mock()
        linked.lstat.return_value.st_mode = stat.S_IFLNK
        self.assertFalse(self.refresh._cooling_down(linked, "digest"))
        linked.read_text.assert_not_called()
        with (patch.object(Path, "is_symlink", return_value=True), patch("os.open") as opened,
              self.assertRaises(PermissionError), self.refresh.locked(self.profile)):
            self.fail("symlink used as lock")
        opened.assert_not_called()

    def validate(self, data):
        return self.login._validate(data, refresh=True)[1]

    def test_cooldown_survives_fresh_module_and_clears_after_success(self):
        self.seed()
        with patch.object(self.refresh, "_exchange", side_effect=OSError("private failure")) as exchange:
            with self.assertRaises(self.refresh.RefreshError) as caught:
                self.refresh.current(self.profile, self.validate)
            self.assertEqual(caught.exception.reason, "network")
            exchange.assert_called_once()
        marker = json.loads(self.failed.read_bytes())
        self.assertEqual(marker, {"reason": "network", "failed_at": self.now(),
                                  "token_sha256": hashlib.sha256(b"test-refresh").hexdigest()})
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.failed.stat().st_mode), 0o600)
        spec = importlib.util.spec_from_file_location("fresh_refresh", self.refresh.__file__)
        fresh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fresh)
        with patch.object(fresh, "_exchange", return_value=self.candidate(refresh="rotated")["tokens"]) as exchange:
            self.now.return_value += fresh.FAILURE_HOLD_S - 1
            with self.assertRaises(fresh.RefreshError) as caught:
                fresh.current(self.profile, self.validate)
            self.assertEqual(caught.exception.reason, "cooldown")
            self.assertEqual(caught.exception.cause, "network")
            exchange.assert_not_called()
            self.now.return_value += 1
            with self.assertLogs(fresh.__name__):
                fresh.current(self.profile, self.validate)
            exchange.assert_called_once()
        self.assertFalse(self.failed.exists())
        self.assertEqual(json.loads(self.auth.read_bytes())["tokens"]["refresh_token"], "rotated")

    def test_skew_corrupt_or_different_refresh_marker_ignored(self):
        digest = hashlib.sha256(b"test-refresh").hexdigest()
        for marker in (b"{", b"null", {"token_sha256": digest, "failed_at": self.now() + 6, "reason": "network"},
                       {"token_sha256": digest, "failed_at": self.now(), "reason": "unknown"},
                       {"token_sha256": "other", "failed_at": self.now(), "reason": "tls"}):
            with self.subTest(marker=marker):
                self.seed()
                self.failed.write_bytes(marker if isinstance(marker, bytes) else json.dumps(marker).encode())
                with (patch.object(self.refresh, "_exchange", return_value=self.candidate()["tokens"]) as exchange,
                      self.assertLogs(self.refresh.__name__)):
                    self.refresh.current(self.profile, self.validate)
                    exchange.assert_called_once()
                self.assertFalse(self.failed.exists())

    def test_refresh_failure_classification_and_persistence(self):
        self.seed(ttl=120)
        before = self.auth.read_bytes()
        for status, body, reason in [
            (400, b"", "rejected"), (401, b"", "rejected"), (403, b"", "rejected"),
            (200, b"{", "invalid"), (200, b"{}", "invalid"),
            (200, json.dumps(self.candidate("B")["tokens"]).encode(), "invalid"),
            (200, json.dumps(dict(self.candidate("B")["tokens"], account_id="A")).encode(), "invalid"),
            (200, json.dumps(self.candidate()["tokens"]).encode(), "persist"),
        ]:
            with (self.subTest(status=status, reason=reason), patch("http.client.HTTPSConnection") as https,
                  patch.object(self.refresh, "https_context"), patch.object(self.refresh, "_save", side_effect=OSError)):
                self.failed.unlink(missing_ok=True)
                response = https.return_value.getresponse.return_value
                response.status, response.read.return_value = status, body
                with self.assertRaises(self.refresh.RefreshError) as caught:
                    self.refresh.current(self.profile, self.validate)
                self.assertEqual(caught.exception.reason, reason)
                self.assertEqual(json.loads(self.failed.read_bytes())["reason"], reason)
                self.assertEqual(self.auth.read_bytes(), before)

    def test_transient_fallback_requires_more_than_thirty_seconds(self):
        for error, reason in [(OSError(), "network"), (TimeoutError(), "network"),
                              (http.client.HTTPException(), "network"), (ssl.SSLError(), "tls"),
                              (self.refresh.RefreshError(reason="busy"), "busy")]:
            with self.subTest(reason=reason):
                original = self.seed(ttl=31)
                self.failed.unlink(missing_ok=True)
                method = "locked" if reason == "busy" else "_exchange"
                with patch.object(self.refresh, method, side_effect=error):
                    self.assertEqual(self.refresh.current(self.profile, self.validate), original)
                    if reason != "busy":
                        self.assertEqual(json.loads(self.failed.read_bytes())["reason"], reason)
                        self.assertEqual(self.refresh.current(self.profile, self.validate), original)
                    self.now.return_value += 1
                    if reason != "busy":
                        with self.assertRaises(self.refresh.RefreshError) as caught:
                            self.refresh.current(self.profile, self.validate)
                        self.assertEqual(caught.exception.reason, "cooldown")
                        self.failed.unlink()
                    with self.assertRaises(self.refresh.RefreshError) as caught:
                        self.refresh.current(self.profile, self.validate)
                    self.assertEqual(caught.exception.reason, reason)

    def test_refresh_cooldown_keeps_outage_reason_after_token_expires(self):
        for error, reason, code in [(OSError(), "dot_refresh_network", "network_error"),
                                    (ssl.SSLError(), "dot_refresh_tls", "tls_error")]:
            with (self.subTest(reason=reason), patch.object(self.refresh, "https_context"),
                  patch("http.client.HTTPSConnection") as https):
                self.failed.unlink(missing_ok=True)
                original = self.seed(ttl=31)
                conn = https.return_value
                conn.getresponse.side_effect = error
                authorize = self.login.authorize()
                self.assertEqual(authorize(), ("Bearer " + original["tokens"]["access_token"], "A"))
                self.now.return_value += 32
                with self.assertRaises(self.unavailable) as caught:
                    authorize()
                self.assertEqual(str(caught.exception), reason)
                self.assertEqual(dot._unavailable(str(caught.exception)).code, code)
                conn.request.assert_called_once()
                self.assertEqual(conn.request.call_args.args[:2], ("POST", "/oauth/token"))

    def test_refresh_context_factory_tls_error(self):
        self.seed()
        error = LaneError("tls_error", "private")
        with (patch.object(self.refresh, "context_factory", side_effect=error) as factory,
              self.assertRaisesRegex(self.unavailable, "^dot_refresh_tls$") as caught):
            self.login.authorize()
        factory.assert_called_once_with()
        self.assertEqual(json.loads(self.failed.read_bytes())["reason"], "tls")
        self.assertEqual(dot._unavailable(str(caught.exception)).code, "tls_error")

    def test_authorize_eager_then_refreshes_mid_turn(self):
        with self.assertRaisesRegex(self.unavailable, "^dot_login_required$"):
            self.login.authorize()
        initial = self.seed(ttl=self.refresh.MARGIN + 1)
        rotated = self.candidate(ttl=7200, refresh="rotated")["tokens"]
        with patch.object(self.refresh, "_exchange", return_value=rotated) as exchange:
            authorize = self.login.authorize()
            self.assertEqual(authorize(), ("Bearer " + initial["tokens"]["access_token"], "A"))
            exchange.assert_not_called()
            self.now.return_value += 1
            with self.assertLogs(self.refresh.__name__):
                self.assertEqual(authorize(), ("Bearer " + rotated["access_token"], "A"))
            self.assertEqual(authorize(), ("Bearer " + rotated["access_token"], "A"))
            exchange.assert_called_once_with("test-refresh")

    def test_authorize_picks_up_another_process_rotation(self):
        self.seed(ttl=self.refresh.MARGIN + 1)
        authorize = self.login.authorize()
        rotated = self.candidate(ttl=7200, refresh="rotated")
        self.auth.write_bytes(json.dumps(rotated).encode())
        self.now.return_value += 1
        with patch.object(self.refresh, "_exchange") as exchange:
            self.assertEqual(authorize(), ("Bearer " + rotated["tokens"]["access_token"], "A"))
            exchange.assert_not_called()

    def test_refresh_error_mapping(self):
        self.assertEqual(self.refresh.RefreshError().reason, "failed")
        for reason, expected in {"busy": "dot_refresh_busy", "network": "dot_refresh_network", "tls": "dot_refresh_tls",
                                 "invalid": "dot_login_invalid", "rejected": "dot_refresh_failed",
                                 "persist": "dot_refresh_failed", "cooldown": "dot_refresh_failed",
                                 "failed": "dot_refresh_failed"}.items():
            for error in (self.refresh.RefreshError(reason=reason),
                          self.refresh.RefreshError(reason="cooldown", cause=reason)):
                with (self.subTest(reason=error.reason, cause=error.cause),
                      patch.object(self.refresh, "current", side_effect=error),
                      self.assertRaisesRegex(self.unavailable, f"^{expected}$")):
                    self.login.authorize()


class OAuthTests(VendorTest):
    def setUp(self):
        super().setUp()
        from backends import codex_login, login_lifecycle

        self.lifecycle = login_lifecycle
        self.codex = codex_login
        self.manager = codex_login.LoginManager("client", "https://example.invalid/token", port=0)

    def test_darwin_and_windows_port_in_use_on_either_listener(self):
        lifecycle = self.lifecycle
        self.assertEqual(lifecycle._CallbackServer.allow_reuse_address, os.name != "nt")
        self.assertFalse(lifecycle._CallbackServer.allow_reuse_port)
        for number in (48, 10048):
            for busy in ("v4", "v6"):
                with (self.subTest(number=number, busy=busy), patch.object(errno, "EADDRINUSE", 48),
                      patch.object(lifecycle, "_CallbackServer") as v4, patch.object(lifecycle, "_CallbackServerV6") as v6):
                    v4.return_value.server_address = ("127.0.0.1", 3210)
                    (v4 if busy == "v4" else v6).side_effect = OSError(number, "in use")
                    with self.assertRaisesRegex(self.codex.LoginError, "already in use"):
                        self.manager.begin()
                    if busy == "v6":
                        v4.return_value.server_close.assert_called_once()
                    else:
                        v6.assert_not_called()

    def test_dual_stack_shared_handler_teardown_and_ipv4_fallback(self):
        for unavailable in (None, errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL, errno.EPROTONOSUPPORT):
            with (self.subTest(unavailable=unavailable), patch.object(self.lifecycle, "_CallbackServer") as v4,
                  patch.object(self.lifecycle, "_CallbackServerV6") as v6):
                v4.return_value.server_address = ("127.0.0.1", 3210)
                if unavailable is not None:
                    v6.side_effect = OSError(unavailable, "no IPv6")
                started = self.manager.begin()
                self.manager.cancel(started["login_id"])
                self.assertEqual(v4.call_args.args[0], ("127.0.0.1", 0))
                v6.assert_called_once_with(("::1", 3210), v4.call_args.args[1])
                for server in (v4, v6) if unavailable is None else (v4,):
                    server.return_value.shutdown.assert_called_once()
                    server.return_value.server_close.assert_called_once()

    def test_ipv6_listener_sets_v6only_before_bind(self):
        server = self.lifecycle._CallbackServerV6.__new__(self.lifecycle._CallbackServerV6)
        server.socket = Mock()
        self.assertEqual(server.address_family, socket.AF_INET6)
        with patch.object(self.lifecycle._CallbackServer, "server_bind") as bind:
            server.server_bind()
            server.socket.setsockopt.assert_called_once_with(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            bind.assert_called_once()

    def start_login(self):
        with patch.object(self.manager, "_bind_callback") as bind, patch.object(self.manager, "_start_callback"):
            bind.return_value.server_address = ("127.0.0.1", 3210)
            started = self.manager.begin()
        return started["login_id"], self.manager._login["oauth_state"]

    def test_stale_callback_does_not_end_active_login(self):
        login_id, state = self.start_login()
        stale = Mock(path="/auth/callback?state=stale&code=code")
        valid = Mock(path=f"/auth/callback?state={state}&code=code")
        with patch.object(self.manager, "_exchange", return_value={}) as exchange:
            self.manager._handle_callback(login_id, stale)
            stale.send_response.assert_called_once_with(400)
            self.assertIn(b"Invalid state", stale.wfile.write.call_args.args[0])
            self.assertEqual(self.manager.poll(login_id)["state"], "pending")
            exchange.assert_not_called()
            self.manager._handle_callback(login_id, valid)
            valid.send_response.assert_called_once_with(200)
            self.assertEqual(self.manager.poll(login_id)["state"], "done")
            exchange.assert_called_once()

    def test_concurrent_valid_callbacks_exchange_once(self):
        login_id, state = self.start_login()
        path = f"/auth/callback?state={state}&code=code"
        first, second = Mock(path=path), Mock(path=path)
        entered, release = threading.Event(), threading.Event()

        def block_exchange(*args):
            entered.set()
            self.assertTrue(release.wait(5))
            return {}

        with (patch.object(self.manager, "_exchange", side_effect=block_exchange) as exchange,
              ThreadPoolExecutor(max_workers=2) as workers):
            pending = workers.submit(self.manager._handle_callback, login_id, first)
            try:
                self.assertTrue(entered.wait(5))
                workers.submit(self.manager._handle_callback, login_id, second).result(timeout=5)
                self.assertIn(second.send_response.call_args.args[0], (409, 410))
                self.assertEqual(self.manager.poll(login_id)["state"], "pending")
            finally:
                release.set()
            pending.result(timeout=5)
            first.send_response.assert_called_once_with(200)
            self.assertEqual(self.manager.poll(login_id)["state"], "done")
            exchange.assert_called_once()

    def test_token_exchange_tls_override_or_default(self):
        for source in ("factory", "SSL_CERT_FILE", "SSL_CERT_DIR", None):
            factory = Mock() if source == "factory" else None
            with (self.subTest(source=source), patch.dict(os.environ, SSL_CERT_FILE="", SSL_CERT_DIR=""),
                  patch.object(self.refresh, "context_factory", factory),
                  patch.object(self.refresh, "https_context") as context, patch("httpx.Client") as client):
                if source in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
                    os.environ[source] = "test-trust"
                response = client.return_value.post.return_value
                response.status_code = 200
                response.json.return_value = {"access_token": "test", "refresh_token": "test"}
                self.manager._exchange("code", "verifier", "http://localhost/callback")
                if source is None:
                    client.assert_called_once_with(timeout=30.0)
                    context.assert_not_called()
                else:
                    context.assert_called_once()
                    client.assert_called_once_with(timeout=30.0, verify=context.return_value)
                client.return_value.close.assert_called_once()

    def test_macos_private_window_exit_and_timeout(self):
        from backends import claude_login

        url = "https://example.invalid/login"
        with (patch.object(sys, "platform", "darwin"), patch.object(Path, "is_dir", return_value=True),
              patch.object(subprocess, "Popen") as popen, patch.object(threading, "Thread") as thread):
            proc = popen.return_value
            proc.returncode = 1
            self.assertFalse(claude_login.open_private_window(url))
            self.assertEqual(popen.call_args.args[0],
                             ["/usr/bin/open", "-na", str(Path("/Applications/Google Chrome.app")),
                              "--args", "--incognito", "--new-window", url])
            proc.wait.assert_called_once_with(timeout=5)
            proc.returncode = 0
            self.assertTrue(claude_login.open_private_window(url))
            proc.wait.side_effect = subprocess.TimeoutExpired("open", 5)
            self.assertTrue(claude_login.open_private_window(url))
            thread.assert_called_once_with(target=proc.wait, daemon=True)
            thread.return_value.start.assert_called_once()


class HostedTests(VendorTest):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.authorize = Mock(return_value=("Bearer fake", "A"))
        self.sleep = self.enterContext(patch.object(self.hosted.time, "sleep"))
        self.replies = {
            "Resume": [{}],
            "AddUserMessage": [{"turnId": "turn"}],
            "ListTurns": [{"data": {"values": [{"id": "turn", "status": "COMPLETED"}]}}],
            "ListItems": [{"data": {"values": [{"agentMessage": {"text": "answer"}}]}}],
        }
        self.client = self.hosted.Client(self.authorize, self.transport)

    def transport(self, body, headers, timeout):
        payload = json.loads(body)
        method = payload["method"].split("/")[-1]
        self.calls.append((method, payload["request"], timeout))
        self.assertEqual(headers["User-Agent"], "Codex Desktop/26.1209.2770.0 (Windows; x86_64)")
        reply = self.replies[method].pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, int):
            return reply, b""
        return 200, json.dumps({"response": reply}).encode()

    def ask(self, timeout=900):
        return self.client.ask("thread", "prompt", "model", "medium", timeout=timeout)

    def methods(self):
        return [method for method, _, _ in self.calls]

    def use_mock_https(self):
        # Run the scripted replies through Client._https so its exception handling is exercised.
        self.enterContext(patch.object(self.refresh, "https_context"))
        https = self.enterContext(patch("http.client.HTTPSConnection"))
        response = https.return_value.getresponse.return_value

        def request(_verb, _path, body, headers):
            timeout = https.call_args.kwargs["timeout"]
            response.status, response.read.return_value = self.transport(body, headers, timeout)

        https.return_value.request.side_effect = request
        self.client = self.hosted.Client(self.authorize)

    def test_tls_eof_retries_both_reads_without_resubmitting(self):
        self.use_mock_https()
        self.replies["ListTurns"].insert(0, ssl.SSLEOFError())
        self.replies["ListItems"].insert(0, ssl.SSLEOFError())
        self.assertEqual(self.ask(), "answer")
        self.assertEqual(self.methods(), ["Resume", "AddUserMessage", "ListTurns", "ListTurns",
                                          "ListItems", "ListItems"])

    def test_certificate_verification_failure_never_retries_reads(self):
        self.use_mock_https()
        for method in ("ListTurns", "ListItems"):
            with self.subTest(method=method):
                self.calls.clear()
                self.replies["Resume"] = [{}]
                self.replies["AddUserMessage"] = [{"turnId": "turn"}]
                self.replies[method].insert(0, ssl.SSLCertVerificationError("private"))
                with self.assertRaisesRegex(self.unavailable, "^dot_refresh_tls$"):
                    self.ask()
                self.assertEqual(self.methods().count(method), 1)
                self.assertEqual(self.methods().count("AddUserMessage"), 1)

    def test_five_consecutive_read_retries_with_fresh_auth_only(self):
        self.replies["ListTurns"][:0] = [OSError(), 503, 429, 500, 502]
        self.replies["ListItems"][:0] = [TimeoutError(), 401, 504, 529, http.client.HTTPException()]
        self.assertEqual(self.ask(), "answer")
        self.assertEqual(self.methods(), ["Resume", "AddUserMessage"] + ["ListTurns"] * 6 + ["ListItems"] * 6)
        self.assertEqual(self.authorize.call_count, len(self.calls))
        self.assertEqual(self.sleep.call_args_list, [call(1.5)] + [call(i) for i in range(1, 6)] * 2)
        self.assertTrue(all(timeout == 60 for _, _, timeout in self.calls))

    def test_retry_limit_and_permanent_errors(self):
        for method in ("ListTurns", "ListItems"):
            for status, attempts in [(503, 6), (403, 1)]:
                with self.subTest(method=method, status=status):
                    self.calls.clear()
                    self.replies["Resume"] = [{}]
                    self.replies["AddUserMessage"] = [{"turnId": "turn"}]
                    self.replies["ListTurns"] = [{"data": {"values": [{"id": "turn", "status": "COMPLETED"}]}}]
                    self.replies[method] = [status] * attempts
                    with self.assertRaisesRegex(self.unavailable, f"^{method.lower()}_http_{status}$"):
                        self.ask()
                    self.assertEqual(self.methods().count(method), attempts)
                    self.assertEqual(self.methods().count("AddUserMessage"), 1)

    def test_never_retry_writes(self):
        self.use_mock_https()
        self.enterContext(patch.object(self.client, "aeon_id", return_value="primary"))
        for method in ("Prewarm", "Resume", "AddUserMessage"):
            for reply, expected in [
                (503, self.assertRaisesRegex(self.unavailable, f"^{method.lower()}_http_503$")),
                (ssl.SSLEOFError(), self.assertRaises(ssl.SSLEOFError)),
            ]:
                with self.subTest(method=method, reply=reply):
                    self.calls.clear()
                    self.replies["Resume"] = [{}]
                    self.replies[method] = [reply]
                    with expected:
                        if method == "Prewarm":
                            self.client.create("model")
                        else:
                            self.ask()
                    self.assertEqual(self.methods().count(method), 1)
        self.sleep.assert_not_called()

    def test_pagination_collects_all_items_and_retries_same_cursor(self):
        self.replies["ListItems"] = [
            {"data": {"values": [{"agentMessage": {"text": "draft"}}], "nextCursor": "second"}},
            429,
            {"data": {"values": [{"item": {"agentMessage": {"text": "final"}}}], "nextCursor": "last"}},
            {"data": {"nextCursor": ""}},
        ]
        self.assertEqual(self.ask(), "final")
        requests = [request for method, request, _ in self.calls if method == "ListItems"]
        self.assertNotIn("cursor", requests[0])
        self.assertEqual([request["cursor"] for request in requests[1:]], ["second", "second", "last"])
        self.assertEqual(self.methods().count("AddUserMessage"), 1)

    def test_five_pages_with_cursor_never_return_partial_answer(self):
        self.replies["ListItems"] = [
            {"data": {"values": [{"agentMessage": {"text": "partial"}}], "nextCursor": str(i)}} for i in range(5)]
        with self.assertRaisesRegex(self.unavailable, "^incomplete_answer$"):
            self.ask()
        self.assertEqual(self.methods().count("ListItems"), 5)

    def test_nested_error_and_oversize_response(self):
        self.replies["ListItems"] = [{"error": {"message": "private"}}]
        with self.assertRaisesRegex(self.unavailable, "^listitems_rejected$"):
            self.ask()
        for status in (200, 503):
            with (patch.object(self.hosted, "_MAX_BODY", 2),
                  patch.object(self.client, "transport", return_value=(status, b"abc")),
                  self.assertRaisesRegex(self.unavailable, "^dot_response_too_large$")):
                self.client.rpc("ListTurns", {})

    def test_one_deadline_for_submission_poll_retry_and_pagination(self):
        # Each transport call takes 0.25s. The last retry may sleep only the remaining budget.
        clock = Mock(return_value=0.0)

        def advance(seconds):
            clock.return_value += seconds

        def timed(*args):
            advance(0.25)
            return self.transport(*args)

        self.sleep.side_effect = advance
        self.replies["ListItems"] = [{"data": {"nextCursor": "more"}}, 503]
        with (patch.object(self.hosted.time, "monotonic", clock), patch.object(self.client, "transport", timed),
              self.assertRaisesRegex(self.unavailable, "^turn_timeout$")):
            self.ask(timeout=3)
        self.assertEqual(self.methods(), ["Resume", "AddUserMessage", "ListTurns", "ListItems", "ListItems"])
        self.assertEqual([timeout for _, _, timeout in self.calls], [3, 2.75, 1, 1, 1])
        self.assertEqual(self.sleep.call_args_list, [call(1.5), call(0.25)])
        self.assertEqual(clock(), 3)

    def test_deadline_stops_polling_and_late_answers(self):
        clock = Mock(return_value=0.0)
        with patch.object(self.hosted.time, "monotonic", clock):
            self.sleep.side_effect = lambda seconds: setattr(clock, "return_value", clock() + seconds)
            with self.assertRaisesRegex(self.unavailable, "^turn_timeout$"):
                self.ask(timeout=0.25)
            self.assertEqual(self.methods(), ["Resume", "AddUserMessage"])
            self.sleep.assert_called_once_with(0.25)
            self.replies["Resume"] = [{}]
            self.replies["AddUserMessage"] = [{"turnId": "turn"}]

            def late(*args):
                result = self.transport(*args)
                if self.calls[-1][0] == "ListItems":
                    clock.return_value += 1
                return result

            with patch.object(self.client, "transport", late), self.assertRaisesRegex(self.unavailable, "^turn_timeout$"):
                self.ask(timeout=2)

    def test_archive_default_and_custom_timeout(self):
        self.replies["ArchiveThread"] = [{}, {}]
        self.client.archive("thread")
        self.client.archive("thread", timeout=3)
        self.assertEqual(self.calls, [("ArchiveThread", {"threadId": "thread"}, value) for value in (10, 3)])

    def test_shared_context_factory_and_one_primary_get_with_tbo_id(self):
        client = self.hosted.Client(self.authorize)
        with (patch.object(self.refresh, "context_factory", Mock()) as factory,
              patch("http.client.HTTPSConnection") as https):
            response = https.return_value.getresponse.return_value
            response.status = 200
            response.read.side_effect = [b"{}", b'{"tbo_id":"primary-id"}', b"{}"]
            self.refresh._exchange("refresh")
            self.assertEqual(client.aeon_id(), "primary-id")
            client.rpc("ListTurns", {})
            self.assertEqual(factory.call_count, 3)
            self.assertEqual([c.args[0] for c in https.call_args_list],
                             ["auth.openai.com", "chatgpt.com", self.hosted.HOST])
            for connection in https.call_args_list:
                self.assertIs(connection.kwargs["context"], factory.return_value)
            self.assertEqual([c.args[:2] for c in https.return_value.request.call_args_list],
                             [("POST", "/oauth/token"), ("GET", "/backend-api/tbo/primary"), ("POST", "/grpc")])

    def test_default_context_and_tls_errors(self):
        with patch.object(self.refresh, "context_factory", None), patch("ssl.create_default_context") as create:
            self.assertIs(self.refresh.https_context(), create.return_value)
            create.return_value.set_alpn_protocols.assert_called_once_with(["http/1.1"])
        client = self.hosted.Client(self.authorize)
        with patch.object(self.refresh, "https_context"), patch("http.client.HTTPSConnection") as https:
            https.return_value.request.side_effect = ssl.SSLCertVerificationError("private")
            with self.assertRaisesRegex(self.unavailable, "^dot_refresh_tls$"):
                client.aeon_id()
            with self.assertRaisesRegex(self.unavailable, "^dot_refresh_tls$"):
                client.rpc("ListItems", {})
            self.assertEqual(https.return_value.close.call_count, 2)
            https.return_value.request.side_effect = ssl.SSLEOFError()
            with self.assertRaises(ssl.SSLEOFError):
                client.aeon_id()

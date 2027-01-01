"""Packaging and native process smoke checks, no remote provider calls."""
import hashlib
import io
import json
import os
from pathlib import Path
import ssl
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import call, Mock, patch
import zipfile

import certifi

from bridge_mcp import browser, deepseek, dot, runner, tls, worker
from bridge_mcp.errors import LaneError
from bridge_mcp.runner import ROOT, VENDOR, invoke, worker_env
from scripts import install_macos_cli as installer


class TLSTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(patch.object(sys, "platform", "darwin"))

    def test_verified_certifi_and_explicit_trust(self):
        ca = certifi.where()
        for options, expected in (
                ({}, {"cafile": ca}),
                ({"SSL_CERT_FILE": ca}, {"cafile": ca}),
                ({"SSL_CERT_DIR": str(self.home)}, {"capath": str(self.home)}),
                ({"SSL_CERT_FILE": ca, "SSL_CERT_DIR": str(self.home)},
                 {"cafile": ca, "capath": str(self.home)})):
            with self.subTest(options=options), patch.dict(os.environ, options), \
                    patch.object(ssl, "create_default_context", wraps=ssl.create_default_context) as create, \
                    patch.object(certifi, "where", return_value=ca) as bundle:
                ctx = tls.context()
                create.assert_called_once_with(**expected)
                self.assertEqual(bundle.called, not options)
                self.assertTrue(ctx.check_hostname)
                self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)

    def test_system_store_and_http_alpn(self):
        for platform in ("win32", "linux"):
            with patch.object(sys, "platform", platform), patch.object(ssl, "create_default_context") as create:
                tls.context()
                create.assert_called_once_with()
                create.return_value.set_alpn_protocols.assert_called_once_with(["http/1.1"])

    def test_bad_ca_never_falls_back(self):
        invalid = self.home / "invalid.pem"
        invalid.write_bytes(b"not a CA")
        for options in ({"SSL_CERT_FILE": ""}, {"SSL_CERT_DIR": ""},
                        {"SSL_CERT_FILE": str(invalid)}, {"SSL_CERT_FILE": str(self.home)},
                        {"SSL_CERT_DIR": str(invalid)}, {"SSL_CERT_FILE": str(self.home / "missing")},
                        {"SSL_CERT_DIR": str(self.home / "missing"), "SSL_CERT_FILE": certifi.where()}):
            with self.subTest(options=options), patch.dict(os.environ, options), \
                    patch.object(certifi, "where") as bundle, self.assertRaises(LaneError) as error:
                tls.context()
            self.assertEqual(error.exception.code, "tls_error")
            bundle.assert_not_called()
        for unavailable in (patch.dict(sys.modules, {"certifi": None}),
                            patch.object(certifi, "where", return_value=str(self.home / "missing")),
                            patch.object(os, "access", return_value=False),
                            patch.object(ssl, "create_default_context", side_effect=OSError)):
            with unavailable, self.assertRaises(LaneError) as error:
                tls.context()
            self.assertEqual(error.exception.code, "tls_error")


class DarwinTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(sys, "platform", "darwin"))
        self.enterContext(patch.dict(os.environ, {
            "BRIDGE_MCP_HOME": str(self.home), "CODEX_BRIDGE_HOME": str(self.home),
            "PATH": "", "USER": "tester",
        }, clear=True))
        self.enterContext(patch.dict(sys.modules, {"pwd": None}))

    def _cli_path(self):
        # Hide only checkout markers above the fixture, never those created inside it.
        markers = (parent / ".git" for parent in self.home.parents)
        outer_git = {p for p in markers if p.exists() or p.is_symlink()}
        if not outer_git:
            return Path

        class FixturePath(type(self.home)):
            def exists(self, **kwargs):
                return self not in outer_git and super().exists(**kwargs)

            def is_symlink(self):
                return self not in outer_git and super().is_symlink()

        return FixturePath

    def test_minimal_worker_allowlist_and_temp_root(self):
        values = {"SSL_CERT_FILE": "custom.pem", "SSL_CERT_DIR": "roots", "LC_ALL": "ko_KR.UTF-8"}
        os.environ.update(values, BRIDGE_MCP_ALLOW_PATH_OPENCODE="1", BRIDGE_MCP_CLI_TMP="untrusted",
                          BRIDGE_MCP_ALLOW_OPENDESIGN_GO="1", BRIDGE_MCP_OPENDESIGN_KEY="paid",
                          WEB_CONCURRENCY="2", GITHUB_TOKEN="other")
        with patch.object(runner, "Path", self._cli_path()), \
                patch.object(os, "confstr", create=True, return_value=str(self.home)) as confstr:
            for lane in runner.LANES:
                env = worker_env(lane, self.home)
                for key, value in values.items():
                    self.assertEqual(env[key], value)
                self.assertEqual(env["LANG"], "en_US.UTF-8")
                self.assertIn("/usr/local/bin", env["PATH"].split(os.pathsep))
                self.assertNotIn("untrusted", env.values())
                self.assertNotIn("WEB_CONCURRENCY", env)
                self.assertNotIn("GITHUB_TOKEN", env)
                self.assertEqual("BRIDGE_MCP_ALLOW_PATH_OPENCODE" in env, lane == "opencode_free")
                self.assertEqual("BRIDGE_MCP_ALLOW_OPENDESIGN_GO" in env, lane == "opendesign_go")
                self.assertEqual("BRIDGE_MCP_OPENDESIGN_KEY" in env, lane == "opendesign_go")
                self.assertEqual(env.get("BRIDGE_MCP_CLI_TMP"), str(self.home) if lane == "opencode_free" else None)
            confstr.assert_called_once_with(65537)

    def test_missing_confstr_and_git_ancestors(self):
        tmp, fallback = self.home / "source" / "tmp", self.home / "fallback"
        tmp.mkdir(parents=True)
        fallback.mkdir()
        path = self._cli_path()
        with patch.object(runner, "Path", lambda p: path(fallback if p == "/private/tmp" else p)):
            with patch.object(os, "confstr", None, create=True):
                self.assertEqual(runner.cli_temp_root(), fallback)
            with patch.object(os, "confstr", create=True, side_effect=ValueError):
                self.assertEqual(runner.cli_temp_root(), fallback)
            with patch.object(os, "confstr", create=True, return_value=str(tmp)):
                self.assertEqual(runner.cli_temp_root(), tmp)
                (tmp.parent / ".git").touch()
                self.assertEqual(runner.cli_temp_root(), fallback)
                (fallback / ".git").mkdir()
                self.assertIsNone(runner.cli_temp_root())

    def test_managed_files_only_and_safe_user(self):
        support = self.home / "Application Support" / "opencode"
        managed = self.home / "Managed Preferences"
        support.mkdir(parents=True)
        (managed / "tester").mkdir(parents=True)
        plist = "ai.opencode.managed.plist"
        locations = {"/Library/Application Support/opencode": support, "/Library/Managed Preferences": managed}
        with patch.object(deepseek, "Path", side_effect=locations.__getitem__):
            self.assertFalse(deepseek._managed_opencode_config())
            for path in (support / "opencode.json", support / "opencode.jsonc",
                         managed / plist, managed / "tester" / plist):
                path.touch()
                self.assertTrue(deepseek._managed_opencode_config())
                self.assertFalse(deepseek.status("opencode_free")["configured"])
                with self.assertRaises(LaneError) as error:
                    deepseek.generate("opencode_free", "test")
                self.assertEqual(error.exception.code, "managed_config")
                path.unlink()
            (self.home / plist).touch()
            with patch.dict(os.environ, {"USER": ".."}):
                self.assertFalse(deepseek._managed_opencode_config())
            with patch.object(Path, "is_symlink", lambda p: p == managed / plist):
                self.assertTrue(deepseek._managed_opencode_config())

    def test_path_opencode_opt_in_and_private_precedence(self):
        with patch.object(deepseek, "_managed_opencode_config", return_value=False), \
                patch.object(deepseek.shutil, "which", return_value=sys.executable) as which:
            self.assertFalse(deepseek.status("opencode_free")["configured"])
            which.assert_not_called()
            os.environ["BRIDGE_MCP_ALLOW_PATH_OPENCODE"] = "1"
            self.assertIn("미검증 PATH OpenCode 사용", deepseek.status("opencode_free")["detail"])
            which.assert_called_once_with("opencode")
            del os.environ["BRIDGE_MCP_ALLOW_PATH_OPENCODE"]
            with patch.object(sys, "platform", "win32" if os.name == "nt" else "linux"):
                self.assertEqual(deepseek._resolve_cli()[:2], (Path(sys.executable), True))
            exe = self.home / "bin" / ("opencode.exe" if os.name == "nt" else "opencode")
            exe.parent.mkdir(mode=0o700)
            exe.touch(mode=0o700)
            which.reset_mock()
            self.assertEqual(deepseek._resolve_cli()[:2], (exe, False))
            os.environ["BRIDGE_MCP_ALLOW_PATH_OPENCODE"] = "1"
            for bad in (exe, exe.parent):
                with patch.object(Path, "is_symlink", lambda p: p == bad):
                    self.assertIsNone(deepseek._resolve_cli()[0])
            which.assert_not_called()

    def test_posix_private_executable_requires_safe_file_and_bin(self):
        exe = self.home / "bin" / "opencode"
        exe.parent.mkdir(mode=0o700)
        exe.touch(mode=0o700)
        posix = SimpleNamespace(name="posix", environ=os.environ, X_OK=os.X_OK,
                                access=os.access, geteuid=lambda: 501)
        file = SimpleNamespace(st_mode=stat.S_IFREG | 0o700, st_nlink=1, st_uid=501)
        folder = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=501)
        original = Path.lstat

        def attributes(path):
            if path == exe:
                return file
            if path == exe.parent:
                return folder
            return original(path)

        with patch.object(deepseek, "os", posix), patch.object(Path, "lstat", attributes):
            self.assertEqual(deepseek._resolve_cli()[0], exe)
            for target, attr, value in ((file, "st_nlink", 2), (file, "st_uid", 0), (folder, "st_uid", 0),
                                        (file, "st_mode", stat.S_IFREG | 0o775),
                                        (folder, "st_mode", stat.S_IFDIR | 0o707)):
                with patch.object(target, attr, value):
                    self.assertIsNone(deepseek._resolve_cli()[0])

    def test_only_valid_login_urls_reach_private_browser(self):
        url = "https://auth.openai.com/authorize?state=private"
        edge = self.home / "Applications" / "Microsoft Edge.app"
        with patch.object(Path, "home", return_value=self.home), \
                patch.object(Path, "exists", lambda p: p == edge), patch.object(subprocess, "run") as run:
            run.return_value.returncode = 0
            for invalid in (None, "http://auth.openai.com/", "https://auth.openai.com.example/",
                            url + " ", url + "\x00", url + "\n", url + "한"):
                self.assertFalse(browser.open_login(invalid))
            run.assert_not_called()
            self.assertTrue(browser.open_login(url))
            run.assert_called_once_with(["/usr/bin/open", "-na", str(edge), "--args", "--inprivate",
                                         "--new-window", url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, timeout=5, check=False)
            run.side_effect = [subprocess.TimeoutExpired("open", 5), SimpleNamespace(returncode=1)]
            with patch.object(sys, "stderr", io.StringIO()) as stderr:
                self.assertFalse(browser.open_login(url))
                self.assertIn("기본 브라우저", stderr.getvalue())
                self.assertNotIn(url, stderr.getvalue())
            self.assertEqual(run.call_args.args[0], ["/usr/bin/open", url])


class WorkerBoundaryTests(unittest.TestCase):
    def test_cli_descendants_ignore_malformed_rows_duplicates_and_cycles(self):
        snapshot = (
            " 40  30\n20 10\n21 10\n30 20\n20 10\n10 40\n"
            "50 1\n51 50\n\n60\nbad 10\n61 bad\n62 10 extra\n0 10\n-1 10\n"
        )
        with patch.object(subprocess, "run") as run:
            run.return_value.stdout = snapshot
            self.assertCountEqual(deepseek._descendants(10), [20, 21, 30, 40])
        run.assert_called_once_with(["/bin/ps", "-axo", "pid=,ppid="], capture_output=True,
                                    text=True, timeout=2, check=True)

    def test_free_cancel_stops_cli_and_kills_descendants_before_cli(self):
        with patch.object(sys, "path", [str(VENDOR), *sys.path]):
            from backends import opencode_cli

            events = [("text", "ok"), ("done", {"stop_reason": "end_turn"})]
            with patch.object(opencode_cli, "_run", return_value=events) as run:
                deepseek._free({}, Path(sys.executable))
            control = run.call_args.args[1]

        actions = Mock()
        proc = Mock(pid=101, send_signal=actions.send_signal, kill=actions.kill_cli)
        proc.poll.return_value = None
        control.attach(proc)
        posix = SimpleNamespace(name="posix", kill=actions.kill)
        signals = SimpleNamespace(SIGSTOP=19, SIGKILL=9)
        actions.descendants.return_value = [102, 103, 104]
        actions.kill.side_effect = [None, ProcessLookupError, None]
        with patch.object(deepseek, "os", posix), patch.object(deepseek, "signal", signals), \
                patch.object(deepseek, "_descendants", actions.descendants):
            control.cancel()
        self.assertEqual(actions.mock_calls, [
            call.send_signal(19), call.descendants(101),
            call.kill(102, 9), call.kill(103, 9), call.kill(104, 9), call.kill_cli(),
        ])

    def test_dot_login_validates_url_and_prefers_private_window(self):
        with patch.object(sys, "path", [str(VENDOR), *sys.path]):
            from backends import claude_login

        def sign_in(*, reauth, opener):
            self.assertIs(opener(url), True)
            return "complete"

        valid = "https://auth.openai.com/authorize?state=private"
        invalid = "https://auth.openai.com.example/authorize"
        both = [call.private(valid), call.fallback(valid)]
        for url, enabled, private, fallback, expected, opened in (
            (valid, True, True, False, [call.private(valid)], True),
            (valid, True, False, True, both, True),
            (valid, True, RuntimeError(valid), True, both, True),
            (valid, True, False, RuntimeError(valid), both, False),
            (invalid, True, True, True, [], False),
            (valid, False, True, True, [], False),
        ):
            actions = Mock()
            actions.private.side_effect = [private]
            actions.fallback.side_effect = [fallback]
            request = ["dot_astra", "login", "", None, {"browser": enabled}]
            with self.subTest(url=url, enabled=enabled, private=private, fallback=fallback), \
                    patch.object(sys, "path", sys.path.copy()), patch.object(dot, "sign_in", sign_in), \
                    patch.object(claude_login, "open_private_window", actions.private), \
                    patch.object(browser, "open_login", actions.fallback), \
                    patch("sys.stdin", io.StringIO(json.dumps(request))), \
                    patch("sys.stdout", io.StringIO()) as stdout, patch("sys.stderr", io.StringIO()) as stderr:
                worker.main()
                self.assertEqual(actions.mock_calls, expected)
                self.assertEqual(stderr.getvalue(), "")
                self.assertEqual([json.loads(line) for line in stdout.getvalue().splitlines()], [
                    {"event": "auth_url", "url": url, "opened": opened}, {"value": "complete"},
                ])

    def test_process_group_cleanup_and_orphan_watchdog(self):
        posix = Mock(name="posix_os")
        posix.name = "posix"
        posix.getppid.side_effect = [101, 1]
        posix.getpgrp.return_value = posix.getpid.return_value = 202
        signals = Mock(SIGTERM=15, SIGKILL=9)
        proc = Mock(pid=202)
        proc.wait.side_effect = [subprocess.TimeoutExpired("worker", 1), 0]
        with patch.object(runner, "os", posix), patch.object(runner, "signal", signals):
            runner._kill_tree(proc)
        self.assertEqual(posix.killpg.call_args_list, [call(202, 15), call(202, 9)])
        self.assertEqual(proc.wait.call_args_list, [call(timeout=1), call(timeout=2)])
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            pipe.close.assert_called_once()
        posix.killpg.reset_mock()
        with patch.object(worker, "os", posix), patch.object(worker, "signal", signals), \
                patch.object(worker.time, "sleep") as sleep, patch.object(worker.threading, "Thread") as thread:
            worker._watch_parent(101)
            self.assertTrue(thread.call_args.kwargs["daemon"])
            thread.return_value.start.assert_called_once()
            thread.call_args.kwargs["target"]()
            self.assertEqual(sleep.call_args_list, [call(0.5), call(0.5)])
            self.assertEqual(posix.killpg.call_args_list, [call(202, 15), call(202, 9)])

    @unittest.skipUnless(os.name == 'nt', 'Windows job objects')
    def test_windows_archive_reaps_only_its_job_without_a_process_scan(self):
        creation = dict(creationflags=subprocess.CREATE_NO_WINDOW, stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        python = [sys.executable, '-I', '-B', '-c']
        child = 'import sys; sys.stdin.buffer.read()'
        archive = 'import sys; sys.stdin.buffer.read(1); print("ready", flush=True); sys.stdin.buffer.read()'
        with (subprocess.Popen([*python, child], **creation) as unrelated,
              subprocess.Popen([*python, archive], **creation) as proc):
            try:
                runner._track_windows_archive(proc)
                proc.stdin.write(b'x')
                proc.stdin.flush()
                self.assertEqual(proc.stdout.readline().strip(), b'ready')
                with patch.object(subprocess, 'run') as scan:
                    runner._kill_tree(proc)
                    scan.assert_not_called()
                self.assertIsNotNone(proc.poll())
                self.assertFalse(runner._close_archive_job(proc))
                self.assertIsNone(unrelated.poll())
            finally:
                runner._close_archive_job(proc)
                for owned in (proc, unrelated):
                    if owned.poll() is None:
                        owned.kill()
                    owned.wait(timeout=5)

    def test_windows_uncovered_venv_keeps_launcher_until_tree_scan(self):
        proc = Mock(pid=303)
        proc.poll.side_effect = [None, 0]
        handle = proc._bridge_archive_job = Mock()
        api = Mock()
        api.QueryInformationJobObject.return_value = {'ActiveProcesses': 1}
        def scan(cmd, **kwargs):
            handle.Close.assert_not_called()
            self.assertEqual(cmd, ['taskkill', '/PID', '303', '/T', '/F'])
        with (patch.dict(sys.modules, win32job=api, pywintypes=SimpleNamespace(error=OSError)),
              patch.object(sys, '_base_executable', 'base-python', create=True),
              patch.object(subprocess, 'run', side_effect=scan) as scanned):
            runner._kill_windows_trees((proc,))
        scanned.assert_called_once()
        handle.Close.assert_called_once()
        proc.kill.assert_not_called()

    def test_windows_shutdown_batches_only_live_owned_workers(self):
        for outcome in (subprocess.CompletedProcess([], 1), OSError(), subprocess.TimeoutExpired('taskkill', 5)):
            with self.subTest(outcome=outcome):
                late, survivor, exited = Mock(pid=101), Mock(pid=202), Mock(pid=303)
                late.poll.side_effect = [None, 0]
                survivor.poll.return_value = None
                exited.poll.return_value = 0
                workers = {late, survivor, exited}
                with (patch.object(runner, 'os', SimpleNamespace(name='nt')),
                      patch.object(runner, '_ACTIVE', workers.copy()), patch.object(runner, '_SHUTTING_DOWN', False),
                      patch.object(subprocess, 'run', side_effect=[outcome]) as run):
                    runner.terminate_all()
                    runner.terminate_all()
                    self.assertFalse(runner._ACTIVE)
                    run.assert_called_once()
                    args = run.call_args.args[0]
                    self.assertEqual(args[0], 'taskkill')
                    self.assertCountEqual(args[2:5:2], ['101', '202'])
                    self.assertEqual(args[1:5:2], ['/PID', '/PID'])
                    self.assertEqual(args[5:], ['/T', '/F'])
                    late.kill.assert_not_called()
                    exited.kill.assert_not_called()
                    survivor.kill.assert_called_once()
                    for proc in workers:
                        proc.wait.assert_called_once_with(timeout=2)
                        for pipe in (proc.stdin, proc.stdout, proc.stderr):
                            pipe.close.assert_called_once()

    def test_windows_shutdown_skips_exited_pids(self):
        exited = Mock(pid=101)
        exited.poll.return_value = 0
        with (patch.object(runner, 'os', SimpleNamespace(name='nt')),
              patch.object(subprocess, 'run') as run):
            runner._kill_tree(exited)
            run.assert_not_called()
            exited.kill.assert_not_called()
            exited.wait.assert_called_once_with(timeout=2)
            exited.stdout.close.assert_called_once()

    def test_windows_tree_cleanup_survives_taskkill_failure(self):
        proc = Mock(pid=202)
        proc.poll.return_value = None
        with patch.object(runner, "os", SimpleNamespace(name="nt")), \
                patch.object(subprocess, "run", side_effect=OSError) as run:
            runner._kill_tree(proc)
        run.assert_called_once_with(["taskkill", "/PID", "202", "/T", "/F"], stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=5,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        proc.kill.assert_called_once()
        proc.wait.assert_called_once_with(timeout=2)

    def test_refusal_evidence_must_be_unambiguous(self):
        for message in (b"status 400 HTTP 503", b"status=429 status_code=503 free usage limit",
                        b"HTTP 503 provider=other", b'"provider":"alternate" service unavailable',
                        b'status=502 "model":"another-model"', b"status 400 context length is 200 tokens",
                        b"status 401 free usage limit", b"HTTP 503 socket reset", b"HTTP 503 timed out",
                        b"HTTP 503 broken pipe", b"HTTP 503 aborted", b"HTTP 503 authentication_error"):
            with self.subTest(message=message):
                self.assertIsNone(deepseek._refusal(message))
        self.assertEqual(deepseek._refusal(b"status 422 context length exceeded"), "free_context")
        self.assertEqual(deepseek._refusal(b'status=429 "provider":"opencode" free usage limit'), "free_quota")
        self.assertEqual(deepseek._refusal(b"HTTP 503 model=opencode/deepseek-v4.1-flash-free"), "free_outage")

    def test_free_adapter_never_replays_started_outage_or_auth_error(self):
        class Error(Exception):
            pass

        class Relay:
            def attach(self, proc):
                proc.stdout.read()
                list(proc.stderr)

        def run(payload, control, *, exe, temp_root):
            self.assertEqual((exe, temp_root), (sys.executable, "isolated"))
            control.attach(SimpleNamespace(stdout=io.BytesIO(output),
                                           stderr=io.BytesIO(b'message="stream error" ' + diagnostic)))
            failure = Error("private")
            failure.kind, failure.status = kind, status
            raise failure

        cli = SimpleNamespace(MODEL=deepseek._FREE_MODEL, oc=SimpleNamespace(OpencodeError=Error), _run=run)
        backends = SimpleNamespace(opencode_cli=cli, opencode_free=SimpleNamespace(_RelayControl=Relay))
        started, outage = b'{"type":"step_start"}\n', b'HTTP 503'
        with patch.dict(sys.modules, {"backends": backends}), \
                patch.dict(os.environ, {"BRIDGE_MCP_CLI_TMP": "isolated"}):
            for output, diagnostic, status, kind, code in (
                (b"", outage, 502, None, "free_outage"),
                (started, outage, 502, None, "upstream_error"),
                (started, b"status=429 free usage limit", 429, None, "free_quota"),
                (started, b"status 400 prompt is too long", 400, None, "free_context"),
                (b'{"type":"error","status":403}', outage, 502, None, "access_denied"),
                (b'{"type":"error","name":"AuthenticationError"}', outage, 502, None, "access_denied"),
                (b"", outage, 502, "cli_timeout", "timeout"),
                (b"", outage, 502, "incomplete", "invalid_response"),
                (b"", outage, 502, "cli_interrupted", "upstream_error"),
                (started + b'{"type":"text"}', b"free usage limit", 429, None, "rate_limited"),
            ):
                with self.subTest(code=code, output=output), self.assertRaises(LaneError) as error:
                    deepseek._free({}, Path(sys.executable))
                self.assertEqual(error.exception.code, code)
                self.assertNotIn("private", error.exception.message)

    def test_answer_limit_stops_consuming_the_stream(self):
        def events():
            yield "text", "a" * 256000
            yield "text", "b"
            self.fail("read past the answer limit")

        with self.assertRaises(LaneError) as error:
            deepseek._answer(events())
        self.assertEqual(error.exception.code, "answer_limit")

    def test_dot_refresh_bindings_are_restored_on_failure(self):
        class Unavailable(Exception):
            pass

        original, context = object(), object()
        refresh = SimpleNamespace(profile_root=original, context_factory=context)
        modules = {
            "claude.skills.dot.scripts": SimpleNamespace(dot_refresh=refresh),
            "backends.otorii": SimpleNamespace(backend=SimpleNamespace(Unavailable=Unavailable),
                                               hosted=object(), login=object()),
        }
        with patch.dict(sys.modules, modules):
            for reason, code in (("dot_refresh_busy", "refresh_busy"), ("dot_refresh_network", "network_error"),
                                 ("dot_refresh_tls", "tls_error"), ("dot_refresh_failed", "auth_required"),
                                 ("dot_login_invalid", "invalid_credentials"), ("deadline", "timeout"),
                                 ("dot_login_http_403", "access_denied"), ("dot_login_http_429", "rate_limited"),
                                 ("dot_response_too_large", "invalid_response")):
                with self.assertRaises(LaneError) as error, dot._backend(ROOT):
                    self.assertIs(refresh.profile_root(), ROOT)
                    self.assertIs(refresh.context_factory, tls.context)
                    raise Unavailable(reason)
                self.assertEqual(error.exception.code, code)
                self.assertIs(refresh.profile_root, original)
                self.assertIs(refresh.context_factory, context)


class PortabilityTests(unittest.TestCase):
    def test_registry_is_valid_and_pins_one_dot_model(self):
        with patch.object(sys, "path", [str(VENDOR), *sys.path]):
            import model_registry
            data = json.loads((VENDOR / "model-registry.json").read_text(encoding="utf8"))
            model_registry.validate_registry(data)
        self.assertEqual([m["id"] for m in data["models"] if m["provider"] == "dot"],
                         ["gpt-6.2-astra"])

    def test_minimal_gui_path(self):
        with patch.object(sys, "platform", "darwin"), patch.dict(os.environ, {"PATH": "/usr/bin"}):
            env = worker_env("dot_astra", ROOT)
            self.assertIn("/opt/homebrew/bin", env["PATH"].split(os.pathsep))
            self.assertIn("/bin", env["PATH"].split(os.pathsep))

    def test_archive_hash_and_single_member(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            file = base / "cli.zip"
            with zipfile.ZipFile(file, "w") as z:
                z.writestr("opencode", "fixture")
                z.writestr("../stray", "ignore")
            target = base / "cli"
            with self.assertRaises(RuntimeError):
                installer.unpack(file, target)
            self.assertFalse(target.exists())
            with patch.object(installer, "SHA256", hashlib.sha256(file.read_bytes()).hexdigest()):
                installer.unpack(file, target)
            self.assertEqual(target.read_bytes(), b"fixture")
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)

    @unittest.skipUnless(os.name == "posix", "real POSIX process and chmod required")
    def test_posix_worker_unicode_path_and_effort(self):
        with tempfile.TemporaryDirectory(prefix="MCP 한글 ") as tmp:
            home = Path(tmp).resolve()
            exe = home / "bin" / "opencode"
            exe.parent.mkdir()
            exe.write_text("""#!/bin/sh
set -eu
variant=missing
while [ "$#" -gt 0 ]; do
    if [ "$1" = "--variant" ]; then variant="$2"; fi
    shift
done
cat >/dev/null
echo '{"type":"step_start"}'
printf '{"type":"text","part":{"text":"%s"}}\\n' "$variant"
echo '{"type":"step_finish","part":{"reason":"stop","cost":0}}'
""", encoding="utf8")
            exe.chmod(0o700)
            with patch.dict(os.environ, {"BRIDGE_MCP_HOME": str(home)}):
                self.assertTrue(invoke("opencode_free")["configured"])
                self.assertEqual(invoke("opencode_free", "generate", "검증"), "max")
                self.assertEqual(invoke("opencode_free", "generate", "검증", "low"), "low")
                self.assertFalse(invoke("dot_astra")["configured"])

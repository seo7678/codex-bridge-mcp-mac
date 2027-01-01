"""Offline checks for the macOS installer, entry point and packaging."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import install_macos_cli as installer

ROOT = Path(__file__).resolve().parents[1]
BINARY = b"fixture Mach-O"
MACHO = "Mach-O 64-bit executable arm64"


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.archive = base / "fixture.zip"
        self.binary = base / "opencode"

    def make_archive(self, names):
        with zipfile.ZipFile(self.archive, "w") as bundle:
            for name in names:
                bundle.writestr(name, BINARY)
        return sha256(self.archive.read_bytes()).hexdigest()

    def test_checksum_before_extraction(self):
        self.make_archive(["opencode"])
        with self.assertRaisesRegex(RuntimeError, "checksum"):
            installer.unpack(self.archive, self.binary)
        self.assertFalse(self.binary.exists())

    def test_missing_duplicate_and_oversized_members(self):
        for names, limit in [(["other"], 100), (["opencode", "sub/opencode"], 100),
                             (["opencode"], len(BINARY) - 1)]:
            with self.subTest(names=names, limit=limit), \
                    patch.object(installer, "SHA256", self.make_archive(names)), \
                    patch.object(installer, "MAX_BINARY_SIZE", limit):
                with self.assertRaisesRegex(RuntimeError, "archive"):
                    installer.unpack(self.archive, self.binary)
                self.assertFalse(self.binary.exists())

    def test_only_binary_is_extracted_and_never_overwritten(self):
        digest = self.make_archive(["elsewhere/opencode", "unrelated"])
        with patch.object(installer, "SHA256", digest):
            installer.unpack(self.archive, self.binary)
            self.assertEqual(self.binary.read_bytes(), BINARY)
            self.assertFalse((self.binary.parent / "unrelated").exists())
            with self.assertRaises(FileExistsError):
                installer.unpack(self.archive, self.binary)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.binary.stat().st_mode), 0o700)


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="한글 테스트 "))).resolve()
        self.directory = self.home / "bin"
        self.directory.mkdir(mode=0o700)
        self.target = self.directory / "opencode"
        self.manifest = self.directory / "opencode.manifest.json"
        self.env = {"HOME": str(self.home)}
        self.enterContext(patch.object(sys, "platform", "darwin"))
        self.enterContext(patch.object(installer.platform, "machine", return_value="arm64"))
        self.state = self.enterContext(patch.object(installer._runner, "ensure_state_dir",
                                                    create=True, return_value=self.home))
        self.private = self.enterContext(patch.object(installer._runner, "ensure_private_dir",
                                                      create=True, return_value=self.directory))
        self.worker = self.enterContext(patch.object(installer._runner, "worker_env",
                                                     create=True, return_value=self.env))
        archive = self.home / "fixture.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("opencode", BINARY)
        self.payload = archive.read_bytes()
        self.enterContext(patch.object(installer, "SHA256", sha256(self.payload).hexdigest()))
        self.curl = self.enterContext(patch.object(subprocess, "run", side_effect=self.download))
        self.check = self.enterContext(patch.object(subprocess, "check_output", side_effect=self.probe))
        self.versions = []
        if os.name == "nt":
            # Windows sandboxes may deny hard links. rename preserves the inode and
            # refuses an existing destination on Windows. Leave a name for unlink.
            def link(source, target):
                source.rename(target)
                source.touch()

            self.enterContext(patch.object(os, "link", side_effect=link))

    def download(self, args, *, check):
        self.assertTrue(check)
        self.assertEqual(args[:-2], ["/usr/bin/curl", "-q", "-fsSL", "--proto", "=https",
                                      "--proto-redir", "=https", "--connect-timeout", "15",
                                      "--max-time", "600", "--retry", "2", "--output"])
        self.assertEqual(args[-1], installer.URL)
        Path(args[-2]).write_bytes(self.payload)

    def probe(self, args, **kwargs):
        self.assertTrue(kwargs["text"])
        if args[0] == "/usr/bin/file":
            self.assertEqual(args[1], "-b")
            self.assertEqual(Path(args[2]).read_bytes(), BINARY)
            return MACHO
        binary = Path(args[0])
        self.assertEqual(args[1:], ["--version"])
        self.assertEqual(kwargs["timeout"], 60)
        self.assertEqual(kwargs["env"], self.env)
        if binary != self.target:
            self.assertEqual(binary.parent, kwargs["cwd"])
            self.assertEqual(binary.parent.parent, self.directory)
        self.assertEqual(binary.read_bytes(), BINARY)
        self.versions.append(binary)
        return installer.VERSION + "\n"

    def install(self, *args):
        with redirect_stdout(StringIO()) as output:
            installer.main(list(args))
        return output.getvalue().strip()

    def test_manifest_and_cached_install(self):
        self.install()
        self.state.assert_called_once_with()
        self.private.assert_called_once_with(self.directory)
        self.worker.assert_called_once_with("opencode_free", self.home)
        self.assertEqual(len(self.versions), 2)
        self.assertNotEqual(self.versions[0], self.target)
        self.assertEqual(self.versions[1], self.target)
        self.assertEqual(json.loads(self.manifest.read_text(encoding="utf-8")), {
            "version": installer.VERSION, "archive_sha256": installer.SHA256,
            "binary_sha256": sha256(BINARY).hexdigest(), "size": len(BINARY),
        })
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.manifest.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o700)
        self.check.reset_mock()
        self.assertEqual(self.install(), f"Verified OpenCode {installer.VERSION} (macOS arm64, cached)")
        self.assertEqual(self.check.call_count, 2)
        self.assertEqual(self.versions[2:], [self.target])
        self.assertEqual(self.curl.call_count, 1)

    def test_force_and_invalid_cache_redownload(self):
        self.install()
        self.install("--force")
        self.assertEqual(self.curl.call_count, 2)
        for key in ("version", "archive_sha256", "binary_sha256", "size"):
            with self.subTest(key=key):
                record = json.loads(self.manifest.read_text(encoding="utf-8"))
                record[key] = 0
                self.manifest.write_text(json.dumps(record), encoding="utf-8")
                self.curl.reset_mock()
                self.install()
                self.curl.assert_called_once()
        self.manifest.write_bytes(b"{")
        self.curl.reset_mock()
        self.install()
        self.curl.assert_called_once()

    def test_changed_binary_not_executed_or_overwritten(self):
        self.install()
        changed = b"x" * len(BINARY)
        self.target.write_bytes(changed)
        self.versions.clear()
        with self.assertRaisesRegex(SystemExit, "Another OpenCode version exists. Preserving"):
            self.install()
        self.assertNotIn(self.target, self.versions)
        self.assertEqual(self.target.read_bytes(), changed)

    def test_download_and_checksum_errors(self):
        self.curl.side_effect = subprocess.CalledProcessError(6, "curl")
        with self.assertRaisesRegex(SystemExit, "download.*network"):
            self.install()
        self.curl.side_effect = self.download
        self.payload = b"corrupt"
        with self.assertRaisesRegex(SystemExit, "checksum"):
            self.install()
        self.check.assert_not_called()
        self.assertFalse(self.target.exists())
        self.assertFalse(self.manifest.exists())

    def test_wrong_architecture_rejected_before_execution(self):
        self.check.side_effect = ["Mach-O x86_64"]
        with self.assertRaisesRegex(SystemExit, "arm64"):
            self.install()
        self.assertFalse(self.target.exists())

    def test_staged_failures_never_publish(self):
        for failure, diagnostic in [(PermissionError(), "Gatekeeper"),
                                    (subprocess.CalledProcessError(-9, "opencode"), "codesign"),
                                    (subprocess.TimeoutExpired("opencode", 60), "timed out"),
                                    ("0.0.1", "version mismatch")]:
            with self.subTest(failure=failure):
                self.check.side_effect = [MACHO, failure]
                with self.assertRaisesRegex(SystemExit, diagnostic):
                    self.install()
                self.assertNotEqual(self.check.call_args.args[0][0], str(self.target))
                self.assertFalse(self.target.exists())
                self.assertFalse(self.manifest.exists())

    def test_final_failure_removes_only_new_target(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    self.target.write_bytes(BINARY)
                self.check.side_effect = [MACHO, installer.VERSION, PermissionError()]
                with self.assertRaisesRegex(SystemExit, "Gatekeeper"):
                    self.install()
                self.assertEqual(self.check.call_args.args[0][0], str(self.target))
                self.assertEqual(self.target.exists(), existing)
                self.assertFalse(self.manifest.exists())

    def test_final_failure_leaves_replacement_inode_alone(self):
        def replace_on_final(args, **kwargs):
            if args[0] == str(self.target):
                replacement = self.directory / "replacement"
                replacement.write_bytes(b"replacement")
                os.replace(replacement, self.target)
                raise subprocess.TimeoutExpired(args, 60)
            return self.probe(args, **kwargs)

        self.check.side_effect = replace_on_final
        with self.assertRaisesRegex(SystemExit, "timed out"):
            self.install()
        self.assertEqual(self.target.read_bytes(), b"replacement")
        self.assertFalse(self.manifest.exists())

    def test_concurrent_publication_validates_winner(self):
        def race(source, target):
            target.write_bytes(b"other")
            raise FileExistsError()

        with patch.object(os, "link", side_effect=race), self.assertRaisesRegex(SystemExit, "Preserving"):
            self.install()
        self.assertEqual(self.target.read_bytes(), b"other")

    def test_no_hardlink_support(self):
        with patch.object(os, "link", side_effect=PermissionError()), self.assertRaisesRegex(SystemExit, "hard link"):
            self.install()
        self.assertFalse(self.target.exists())

    def test_bounded_lock_wait(self):
        lock = Mock(LOCK_EX=2, LOCK_NB=4)
        lock.flock.side_effect = BlockingIOError()
        with (
            patch.object(installer, "fcntl", lock),
            patch.object(os, "O_NOFOLLOW", 0, create=True),
            patch.object(installer.time, "monotonic", side_effect=[0, 1, 61]),
            patch.object(installer.time, "sleep") as sleep,
            self.assertRaisesRegex(SystemExit, "install.lock"),
        ):
            self.install()
        sleep.assert_called_once()
        self.curl.assert_not_called()

    def test_symlinks_refused_even_with_force(self):
        for path in (self.target, self.manifest):
            with self.subTest(path=path):
                if os.name == "posix":
                    path.symlink_to(self.home / "missing")
                    with self.assertRaisesRegex(SystemExit, "symlink"):
                        self.install("--force")
                    path.unlink()
                else:
                    # Windows symlink creation can require elevated privileges.
                    with (
                        patch.object(Path, "is_symlink", autospec=True, side_effect=path.__eq__),
                        self.assertRaisesRegex(SystemExit, "symlink"),
                    ):
                        self.install("--force")
        self.curl.assert_not_called()

    def test_only_private_standalone_files_are_trusted(self):
        with patch.object(installer, "os") as posix:
            posix.name = "posix"
            posix.getuid.return_value = 1000
            for mode, uid, links, valid in [
                (stat.S_IFREG | 0o700, 1000, 1, True),
                (stat.S_IFDIR | 0o700, 1000, 1, False),
                (stat.S_IFREG | 0o722, 1000, 1, False),
                (stat.S_IFREG | 0o700, 1001, 1, False),
                (stat.S_IFREG | 0o700, 1000, 2, False),
            ]:
                info = Mock(st_mode=mode, st_nlink=links, st_uid=uid)
                self.assertEqual(installer.private_file(info), valid)

    @unittest.skipUnless(os.name == "posix", "POSIX mode bits and links")
    def test_cache_permissions_and_hard_links(self):
        self.install()
        for path, mode in [(self.target, 0o777), (self.target, 0o600), (self.manifest, 0o644)]:
            path.chmod(mode)
            self.curl.reset_mock()
            self.install()
            self.curl.assert_called_once()
            self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(self.manifest.stat().st_mode), 0o600)
        os.link(self.target, self.home / "alias")
        with self.assertRaisesRegex(SystemExit, "standalone"):
            self.install()


class PackagingTests(unittest.TestCase):
    def test_isolated_help_from_another_directory(self):
        env = dict(os.environ, PYTHONSAFEPATH="1", PYTHONHOME="missing", PYTHONPATH="missing")
        result = subprocess.run([sys.executable, "-I", "-X", "utf8", "-B", str(ROOT / "run_mcp.py"),
                                 "--help"], cwd=ROOT / "docs", env=env, capture_output=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith(b"usage:"), result.stdout)
        self.assertIn(b"stdio", result.stdout)
        self.assertEqual(result.stderr, b"")

    def test_launchers(self):
        for name in ("setup-mac.sh", "bridge-mac.sh"):
            raw = (ROOT / "scripts" / name).read_bytes()
            self.assertNotIn(b"\r", raw)
            self.assertTrue(raw.startswith(b"#!/bin/bash\nset -euo pipefail\numask 077\nCDPATH=\n"))
            self.assertEqual(raw.rstrip(b"\n") + b"\n", raw)
            for fragment in (b"BASH_SOURCE[0]", b"/usr/bin/readlink", b"/usr/bin/dirname",
                             b'cd -P -- "$script_dir/.."', b"run_mcp.py"):
                self.assertIn(fragment, raw)
        launcher = (ROOT / "scripts/bridge-mac.sh").read_text(encoding="utf-8")
        self.assertIn('exec .venv/bin/python -I -X utf8 -B run_mcp.py "$@"', launcher)
        setup = (ROOT / "scripts/setup-mac.sh").read_text(encoding="utf-8")
        self.assertLess(setup.index("-L .venv"), setup.index("-e .venv"))
        self.assertLess(setup.index("-e .venv"), setup.index("BRIDGE_PYTHON"))
        self.assertLess(setup.index("-e .venv"), setup.index("command -v"))
        self.assertLess(setup.index("scripts/install_macos_cli.py"), setup.index("bash scripts/bridge-mac.sh doctor"))
        self.assertLess(setup.index("bash scripts/bridge-mac.sh doctor"), setup.index("설치 완료."))

    def test_private_state_ignored(self):
        paths = [".bridge-state-custom/dot/login/auth.json", ".bridge-state-custom/unknown",
                 "account.sha256", "refresh.failed", "opencode.manifest.json", "cache.db",
                 "custom-state/opendesign-quota/od-quota.json"]
        result = subprocess.run(["git", "check-ignore", "--no-index", "--", *paths], cwd=ROOT,
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.splitlines(), paths)

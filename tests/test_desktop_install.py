"""Exercise the same self-contained code that a user pastes, not an installer copy."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/install-chatgpt-mac.sh'
PASTE = SCRIPT.read_text(encoding='utf-8')
DRIVER = PASTE.split("<<'DESKTOP_PY'\n")[1].split('\nDESKTOP_PY\n')[0]


class DesktopInstallTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(tmp).resolve()
        self.config = self.base / 'host/config.toml'
        self.state = self.base / '지원 폴더' / 'MCP'
        self.d = {'__name__': 'desktop_test'}
        exec(compile(DRIVER, str(SCRIPT), 'exec'), self.d)
        self.d.update(BASE=self.base, ROOT=self.base / 'source')
        self.entry = self.d['settings'](self.state)
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(self.config.parent), BRIDGE_MCP_HOME=str(self.state)))

    def register(self):
        original = self.d['snapshot'](self.config)
        updated = self.d['change'](original, self.entry)
        self.d['save'](self.config, original, updated)

    def test_clean_install_keeps_paid_and_project_access_off(self):
        self.register()
        row = tomllib.loads(self.config.read_text(encoding='utf-8'))['mcp_servers']['codex-bridge']
        self.assertEqual(row, self.entry)
        self.assertEqual(row['command'], '/bin/bash')
        self.assertEqual(row['args'], [str(self.base / 'source/scripts/bridge-mac.sh'), 'stdio'])
        self.assertEqual(row['env'], {'BRIDGE_MCP_HOME': str(self.state), 'BRIDGE_MCP_ALLOW_OPENDESIGN_GO': '0'})
        self.assertFalse(list(self.base.glob('config-before-*')))
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)

    def test_reinstall_preserves_comments_bytes_permissions_and_backup(self):
        before = b'# local preferences\r\n[mcp_servers.keep]\r\ncommand = "unchanged"'
        self.config.parent.mkdir(mode=0o700)
        self.config.write_bytes(before)
        self.register()
        after = self.config.read_bytes()
        self.assertTrue(after.startswith(before))
        identity = self.config.stat().st_ino
        self.register()
        self.assertEqual(self.config.stat().st_ino, identity)
        self.assertEqual(self.config.read_bytes(), after)
        backup, = self.base.glob('config-before-*')
        self.assertEqual(backup.read_bytes(), before)
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)

    def test_bad_or_conflicting_toml_fails_before_setup(self):
        self.config.parent.mkdir(mode=0o700)
        for value in (b'[invalid', b'\xff', b'mcp_servers = 1', b'[mcp_servers."codex-bridge"]\ncommand="mine"',
                      b'mcp_servers = { keep = { command = "mine" } }', b'mcp_servers.codex-bridge.enabled=false'):
            with self.subTest(value=value):
                self.config.write_bytes(value)
                with self.assertRaises(SystemExit):
                    self.register()
                self.assertEqual(self.config.read_bytes(), value)
                self.assertFalse(list(self.base.glob('config-before-*')))

    def test_concurrent_edit_survives(self):
        for old in (None, b'# previous'):
            with self.subTest(old=old):
                self.config.parent.mkdir(mode=0o700, exist_ok=True)
                proposed = self.d['change'](old, self.entry)
                self.config.write_bytes(b'# updated elsewhere')
                with self.assertRaises(SystemExit):
                    self.d['save'](self.config, old, proposed)
                self.assertEqual(self.config.read_bytes(), b'# updated elsewhere')

    @unittest.skipUnless(os.name == 'posix', 'POSIX file ownership, links and mode')
    def test_unsafe_config_rejected(self):
        self.config.parent.mkdir(mode=0o700)
        target = self.base / 'other'
        target.write_bytes(b'# no changes')
        self.config.symlink_to(target)
        with self.assertRaises(SystemExit):
            self.register()
        self.config.unlink()
        os.link(target, self.config)
        with self.assertRaises(SystemExit):
            self.register()
        self.config.unlink()
        self.config.write_bytes(b'')
        self.config.chmod(0o666)
        with self.assertRaises(SystemExit):
            self.register()
        self.assertEqual(target.read_bytes(), b'# no changes')

    def test_cached_source_integrity_and_drift(self):
        archive = self.base / (self.d['REF'] + '.tar.gz')
        with tarfile.open(archive, 'w:gz') as out:
            file = tarfile.TarInfo('source/check.txt')
            file.size = 2
            out.addfile(file, io.BytesIO(b'OK'))
        with self.assertRaises(SystemExit):
            self.d['source']()
        self.assertFalse(self.d['ROOT'].exists())
        self.d['DIGEST'] = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.d['source']()
        self.d['source']()
        (self.d['ROOT'] / 'check.txt').write_bytes(b'NO')
        with self.assertRaises(SystemExit):
            self.d['source']()

    def test_archive_cannot_publish_links_or_escape(self):
        archive = self.base / (self.d['REF'] + '.tar.gz')
        for name, kind in [('source/link', tarfile.SYMTYPE), ('source/link', tarfile.LNKTYPE),
                           ('source/../other', tarfile.REGTYPE), ('unexpected/file', tarfile.REGTYPE)]:
            with self.subTest(name=name, kind=kind):
                with tarfile.open(archive, 'w:gz') as out:
                    item = tarfile.TarInfo(name)
                    item.type = kind
                    out.addfile(item)
                self.d['DIGEST'] = hashlib.sha256(archive.read_bytes()).hexdigest()
                with self.assertRaises(SystemExit):
                    self.d['source']()
                self.assertFalse((self.base / 'other').exists())

    def app(self, runner):
        with patch.object(sys, 'platform', 'darwin'), patch('platform.machine', return_value='arm64'), \
                patch.dict(self.d, source=lambda: None), patch.object(subprocess, 'run', side_effect=runner):
            self.d['install']('/Applications/ChatGPT.app')

    def test_launch_only_after_check_and_target_selected_bundle(self):
        calls = []

        def run(args, **kwargs):
            calls.append(args)
            if len(calls) < 3:
                self.assertFalse(self.config.exists())
            else:
                self.assertTrue(self.config.exists())
            return subprocess.CompletedProcess(args, 0)

        self.app(run)
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0], ['/bin/bash', 'scripts/setup-mac.sh'])
        self.assertEqual(json.loads(calls[1][-1]), self.entry)
        self.assertEqual(calls[2][:-1], ['/usr/bin/open', '-a', '/Applications/ChatGPT.app'])
        url = urlparse(calls[2][-1])
        self.assertEqual((url.scheme, url.netloc, url.path), ('codex', 'threads', '/new'))
        fields = parse_qs(url.query)
        self.assertEqual(set(fields), {'prompt'})
        self.assertIn('bridge_status', fields['prompt'][0])
        self.assertNotIn(str(self.state), fields['prompt'][0])

    def test_failed_probe_never_registers_or_launches(self):
        calls = [subprocess.CompletedProcess([], 0), subprocess.CalledProcessError(1, 'probe')]
        with self.assertRaises((SystemExit, subprocess.CalledProcessError)):
            self.app(calls)
        self.assertFalse(self.config.exists())

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS Bash and actual installed launcher')
    def test_apple_silicon_real_stdio(self):
        subprocess.run(['/bin/bash', '-n'], input=PASTE, text=True, check=True)
        inner = PASTE.split("<<'INSTALL_CHATGPT_BRIDGE'\n")[1].split('\nINSTALL_CHATGPT_BRIDGE')[0]
        subprocess.run(['/bin/bash', '-n'], input=inner, text=True, check=True)
        if not (ROOT / '.venv/bin/python').is_file() or not (ROOT / '.bridge-state/bin/opencode').is_file():
            self.skipTest('needs GitHub Actions setup-mac.sh layout')
        self.d['ROOT'] = ROOT
        entry = self.d['settings'](ROOT / '.bridge-state')
        subprocess.run([ROOT / '.venv/bin/python', '-I', '-X', 'utf8', '-B', '-c', self.d['PROBE'], json.dumps(entry)],
                       cwd='/', stdin=subprocess.DEVNULL, check=True, timeout=60)

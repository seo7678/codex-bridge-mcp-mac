"""Exercise the driver embedded in the actual Terminal paste."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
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
        self.d = {'__name__': 'desktop_test', '__file__': str(SCRIPT)}
        exec(compile(DRIVER, str(SCRIPT), 'exec'), self.d)
        self.d.update(BASE=self.base, ROOT=self.base / ('codex-bridge-mcp-mac-' + 'a' * 40))
        self.entry = self.d['settings'](self.state)
        self.provider = self.d['provider_settings'](self.entry)
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(self.config.parent), BRIDGE_MCP_HOME=str(self.state)))

    def register(self):
        old = self.d['snapshot'](self.config)
        self.d['save'](self.config, old, self.d['change'](old, self.entry))

    def test_clean_install(self):
        self.register()
        doc = tomllib.loads(self.config.read_text(encoding='utf-8'))
        mcp = doc['mcp_servers']['codex-bridge']
        provider = doc['model_providers']['codex-bridge']
        launcher = str(self.d['ROOT'] / 'scripts/bridge-mac.sh')
        self.assertEqual(mcp, {'command': '/bin/bash', 'args': [launcher, 'stdio'],
                               'env': {'BRIDGE_MCP_HOME': str(self.state)}, 'startup_timeout_sec': 30})
        self.assertEqual(provider, {
            'name': 'Codex Bridge', 'base_url': 'http://127.0.0.1:8766/v1',
            'model_catalog_url': 'http://127.0.0.1:8766/v1/models', 'wire_api': 'responses',
            'requires_openai_auth': False, 'supports_websockets': False, 'stream_idle_timeout_ms': 1080000,
            'auth': {'command': '/bin/bash', 'args': [launcher, 'provider-auth', '--home', str(self.state),
                                                      '--port', '8766'], 'timeout_ms': 15000,
                     'refresh_interval_ms': 300000},
        })
        self.assertEqual(set(doc), {'mcp_servers', 'model_providers'})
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

    def test_upgrade_old_pin_and_optional_provider(self):
        ref = 'fd9923f9a85f87999e8fe0f94ce3ad1d07df8658'
        launcher = str(self.base / ('codex-bridge-mcp-mac-' + ref) / 'scripts/bridge-mac.sh')
        prefix = ('# owner\r\nmodel = "previous"\r\nmodel_provider = "other"\r\n'
                  'note = """example\r\n[mcp_servers.codex-bridge]\r\n# literal data\r\n"""\r\n'
                  '[profiles.mine]\r\nmodel = "profile"\r\nthreshold = nan\r\n')
        mcp = ('[mcp_servers."codex-bridge"] # old desktop\r\ncommand = "/bin/bash"\r\n'
               f'args = {json.dumps([launcher, "stdio"])}\r\nstartup_timeout_sec = 30\r\n'
               '[mcp_servers.codex-bridge.env]\r\n'
               f'BRIDGE_MCP_HOME = {json.dumps(str(self.state), ensure_ascii=False)}\r\n'
               'BRIDGE_MCP_ALLOW_OPENDESIGN_GO = "0"\r\n')
        other = '[[examples]]\r\nname = "keep" # comment\r\n'
        provider = ('[model_providers.codex-bridge]\r\nname = "Old"\r\n'
                    '[model_providers.codex-bridge.auth]\r\ncommand = "/bin/bash"\r\n'
                    f'args = {json.dumps([launcher, "provider-auth", "--home", str(self.state)])}\r\n')
        for extra in ('', provider):
            with self.subTest(previous_provider=bool(extra)):
                before = (prefix + mcp + other + extra).encode('utf-8')
                after = self.d['change'](before, self.entry)
                self.assertIn(prefix.encode(), after)
                self.assertIn(other.encode(), after)
                self.assertIn(b'# old desktop\r\n', after)
                doc = tomllib.loads(after.decode())
                self.assertEqual(doc['mcp_servers']['codex-bridge'], self.entry)
                self.assertEqual(doc['model_providers']['codex-bridge'], self.provider)
                self.assertNotIn(ref.encode(), after)
                self.assertIsNone(self.d['change'](after, self.entry))
                with patch.dict(os.environ):
                    os.environ.pop('BRIDGE_MCP_HOME', None)
                    self.assertEqual(self.d['state_for'](before), self.state)

    def test_bad_or_conflicting_toml_fails_before_setup(self):
        self.config.parent.mkdir(mode=0o700)
        other = str(self.base / 'elsewhere' / ('codex-bridge-mcp-mac-' + 'b' * 40) / 'scripts/bridge-mac.sh')
        for value in (
            b'[invalid', b'\xff', b'mcp_servers = 1', b'model_providers = []',
            b'[mcp_servers."codex-bridge"]\ncommand="mine"', b'mcp_servers = { keep = { command = "mine" } }',
            b'mcp_servers.codex-bridge.enabled=false', b'[model_providers.codex-bridge]\nname="mine"',
            ('[model_providers.codex-bridge.auth]\ncommand="/bin/bash"\nargs='
             + json.dumps([other, 'provider-auth'])).encode(),
            ('[mcp_servers.codex-bridge]\ncommand="/bin/bash"\nargs=' + json.dumps([other, 'stdio'])).encode(),
        ):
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

    @unittest.skipUnless(sys.platform == 'darwin', 'APFS atomic exchange')
    def test_edit_between_final_check_and_exchange_survives(self):
        self.config.parent.mkdir(mode=0o700)
        old = b'# old'
        self.config.write_bytes(old)
        proposed = self.d['change'](old, self.entry)
        exchange = self.d['_swap_macos']
        calls = []

        def race(pending, config):
            if not calls:
                replacement = config.with_suffix('.editor')
                replacement.write_bytes(b'# editor won')
                os.replace(replacement, config)
            calls.append(1)
            exchange(pending, config)

        with patch.dict(self.d, _swap_macos=race), self.assertRaises(SystemExit):
            self.d['save'](self.config, old, proposed)
        self.assertEqual(self.config.read_bytes(), b'# editor won')
        self.assertEqual(len(calls), 2)

    @unittest.skipUnless(os.name == 'posix', 'POSIX ownership, links and mode')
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
        self.d['ROOT'] = self.base / 'source'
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
        # Restore valid file, then inject an unexpected extra file — must fail closed.
        (self.d['ROOT'] / 'check.txt').write_bytes(b'OK')
        self.d['source']()
        (self.d['ROOT'] / 'injected.py').write_bytes(b'print(1)')
        with self.assertRaises(SystemExit):
            self.d['source']()
        (self.d['ROOT'] / 'injected.py').unlink()

    def test_state_for_rejects_conflicting_env_home_and_change_preserves_user_keys(self):
        ref = 'fd9923f9a85f87999e8fe0f94ce3ad1d07df8658'
        launcher = str(self.base / ('codex-bridge-mcp-mac-' + ref) / 'scripts/bridge-mac.sh')
        before = (
            '[mcp_servers.codex-bridge]\n'
            'command = "/bin/bash"\n'
            f'args = {json.dumps([launcher, "stdio"])}\n'
            'startup_timeout_sec = 30\n'
            'enabled = true\n'
            'disabled_tools = ["opendesign_go"]\n'
            '[mcp_servers.codex-bridge.env]\n'
            f'BRIDGE_MCP_HOME = {json.dumps(str(self.state), ensure_ascii=False)}\n'
        ).encode('utf-8')
        with patch.dict(os.environ, {'BRIDGE_MCP_HOME': str(self.base / 'different-state')}):
            with self.assertRaises(SystemExit):
                self.d['state_for'](before)
        after = self.d['change'](before, self.entry)
        doc = tomllib.loads(after.decode('utf-8'))
        self.assertEqual(doc['mcp_servers']['codex-bridge']['enabled'], True)
        self.assertEqual(doc['mcp_servers']['codex-bridge']['disabled_tools'], ['opendesign_go'])
        self.assertEqual(doc['mcp_servers']['codex-bridge']['args'], self.entry['args'])

    def test_archive_cannot_publish_links_or_escape(self):
        self.d['ROOT'] = self.base / 'source'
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

    def finish_with_probes(self, *, fail=False):
        from bridge_mcp import macos_agent, runner

        calls = []

        def check_stdio(entry):
            self.assertFalse(self.config.exists())
            calls.append('stdio')
            return True  # A previously connected Go key is valid on upgrade.

        @contextlib.contextmanager
        def service(*args, **kwargs):
            self.assertFalse(self.config.exists())
            calls.append('start')
            try:
                yield {'mode': 'launchd'}
            finally:
                calls.append('leave')

        def check_http(entry):
            self.assertFalse(self.config.exists())
            calls.append('provider')
            if fail:
                raise SystemExit('probe failed')

        def opened(args, **kwargs):
            self.assertEqual(self.d['snapshot'](self.config), self.config.read_bytes())
            calls.append(args)
            return subprocess.CompletedProcess(args, 0)

        with (patch.object(runner, 'ensure_state_dir', return_value=self.state),
              patch.object(macos_agent, 'replacing_agent', service),
              patch.dict(self.d, probe_stdio=check_stdio, probe_provider=check_http),
              patch.object(subprocess, 'run', side_effect=opened), patch.object(sys, 'path', list(sys.path))):
            if fail:
                with self.assertRaises(SystemExit):
                    self.d['finish']('/Applications/ChatGPT.app', None)
            else:
                self.d['finish']('/Applications/ChatGPT.app', None)
        return calls

    def test_launch_only_after_both_probes_and_save(self):
        calls = self.finish_with_probes()
        self.assertEqual(calls[:4], ['stdio', 'start', 'provider', 'leave'])
        self.assertEqual(calls[4], ['/usr/bin/open', 'http://127.0.0.1:8766/'])
        self.assertEqual(calls[5][:-1], ['/usr/bin/open', '-a', '/Applications/ChatGPT.app'])
        url = urlparse(calls[5][-1])
        self.assertEqual((url.scheme, url.netloc, url.path), ('codex', 'threads', '/new'))
        fields = parse_qs(url.query)
        self.assertEqual(set(fields), {'prompt'})
        self.assertIn('bridge_status', fields['prompt'][0])
        self.assertNotIn(str(self.state), fields['prompt'][0])

    def test_failed_probe_never_registers_or_launches(self):
        self.assertEqual(self.finish_with_probes(fail=True), ['stdio', 'start', 'provider', 'leave'])
        self.assertFalse(self.config.exists())

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS Bash and actual installed launcher')
    def test_apple_silicon_real_stdio_and_provider(self):
        subprocess.run(['/bin/bash', '-n'], input=PASTE, text=True, check=True)
        inner = PASTE.split("<<'INSTALL_CHATGPT_BRIDGE'\n")[1].split('\nINSTALL_CHATGPT_BRIDGE')[0]
        subprocess.run(['/bin/bash', '-n'], input=inner, text=True, check=True)
        if not (ROOT / '.venv/bin/python').is_file() or not (ROOT / '.bridge-state/bin/opencode').is_file():
            self.skipTest('needs setup-mac.sh layout')
        self.d['ROOT'] = ROOT
        self.state.mkdir(parents=True, mode=0o700)
        directory = self.state / 'bin'
        directory.mkdir(mode=0o700)
        for name in ('opencode', 'opencode.manifest.json'):
            shutil.copy2(ROOT / '.bridge-state/bin' / name, directory / name)
        entry = self.d['settings'](self.state)
        sub_env = {**os.environ, 'HOME': str(self.base), 'BRIDGE_MCP_HOME': str(self.state)}
        with patch.dict(os.environ, HOME=str(self.base)):
            self.assertIs(self.d['probe_stdio'](entry), False)
            last_error = None
            for attempt in range(2):
                with socket.socket() as reservation:
                    reservation.bind(('127.0.0.1', 0))
                    port = reservation.getsockname()[1]
                try:
                    self.d['probe_provider'](entry, port)
                    last_error = None
                    break
                except (SystemExit, subprocess.CalledProcessError) as exc:
                    last_error = exc
                    if attempt == 1:
                        raise
                finally:
                    subprocess.run(['/bin/bash', entry['args'][0], 'provider-stop', '--port', str(port)],
                                   env=sub_env, check=False, timeout=35, stdout=subprocess.DEVNULL)
            if last_error is not None:
                raise last_error

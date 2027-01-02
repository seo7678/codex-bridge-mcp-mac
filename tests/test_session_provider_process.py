"""Real Codex, credential helper, provider, wire codec and worker; offline upstream."""
import asyncio
import json
import os
from pathlib import Path
import platform
import shlex
import socket
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = Path(__file__).resolve()
CODEX = os.environ.get('BRIDGE_TEST_CODEX')
MODELS = {
    'bridge-dot-gpt-6.3-astra', 'bridge-dot-gpt-6.2-astra', 'bridge-dot-gpt-6-astra',
    'bridge-dot-gpt-6.2-sol', 'bridge-deepseek-auto', 'bridge-deepseek-free',
    'bridge-opendesign-go', 'bridge-opencode-go',
}


def offline_opencode(args):
    if args == ['--version']:
        print('1.19.6')
        return
    if not args or args[0] != 'run' or 'opencode/deepseek-v4.1-flash-free' not in args:
        raise SystemExit(2)
    payload = None
    for line in sys.stdin:
        if line.startswith('{'):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and 'messages' in row and 'tools' in row:
                payload = row
    if payload is None or 'SESSION_INPUT_7349' not in json.dumps(payload['messages']):
        raise SystemExit(3)
    text = 'SESSION_OUTPUT_2947'
    if payload['tools']:
        text = json.dumps({'text': text, 'calls': []})
    for row in (
        {'type': 'step_start'},
        {'type': 'text', 'part': {'text': text}},
        {'type': 'step_finish', 'part': {'cost': 0, 'reason': 'stop'}},
    ):
        print(json.dumps(row))


@unittest.skipUnless(sys.platform == 'darwin' and CODEX, 'requires installed macOS BRIDGE_TEST_CODEX')
class SessionProviderProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_catalog_and_exec(self):
        self.assertEqual(platform.machine(), 'arm64')
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='session-provider '))).resolve()
        state = base / '상태 폴더'
        host = base / 'codex-home'
        project = base / 'project'
        for path in (state, host, project, state / 'bin'):
            path.mkdir(mode=0o700)
        cli = state / 'bin/opencode'
        cli.write_text('#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' -I -B -X utf8 '
                       + shlex.quote(str(SCRIPT)) + ' --offline-client "$@"\n', encoding='utf-8')
        cli.chmod(0o700)
        env = {k: os.environ[k] for k in ('PATH', 'LANG', 'LC_ALL') if k in os.environ}
        env.update(HOME=str(base), USERPROFILE=str(base), CODEX_HOME=str(host), BRIDGE_MCP_HOME=str(state),
                   TMPDIR=str(base), GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
        with socket.socket() as reservation:
            reservation.bind(('127.0.0.1', 0))
            port = str(reservation.getsockname()[1])
        launcher = ['/bin/bash', str(ROOT / 'scripts/bridge-mac.sh')]

        def run(args, timeout=30):
            return subprocess.run(args, cwd=project, env=env, stdin=subprocess.DEVNULL,
                                  capture_output=True, check=True, timeout=timeout)

        self.assertRegex(run([CODEX, '--version']).stdout, rb'\b0\.179\.0\b')
        # The user selects a provider in Settings. Only this disposable host
        # selects it at startup. Registration must preserve the selection.
        (host / 'config.toml').write_text('model_provider = "codex-bridge"\nmodel = "bridge-deepseek-free"\n'
                                          'model_reasoning_effort = "high"\n', encoding='utf-8')
        run([*launcher, 'register-chatgpt', '--port', port, '--no-launch-agent'])
        status = [*launcher, 'provider-status', '--port', port]
        self.assertEqual(json.loads(run(status).stdout)['state'], 'stopped')

        try:
            proc = await asyncio.create_subprocess_exec(
                CODEX, 'app-server', cwd=project, env=env, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024)

            async def send(message):
                proc.stdin.write(json.dumps({'jsonrpc': '2.0', **message}).encode() + b'\n')
                await proc.stdin.drain()

            async def rpc(number, method, params):
                await send({'id': number, 'method': method, 'params': params})
                async with asyncio.timeout(35):
                    while raw := await proc.stdout.readline():
                        response = json.loads(raw)
                        if response.get('id') == number:
                            self.assertNotIn('error', response, method)
                            return response['result']
                self.fail(f'app-server closed stdout during {method}')

            try:
                await rpc(1, 'initialize', {'clientInfo': {'name': 'bridge-mac-ci', 'version': '1'}})
                await send({'method': 'initialized'})
                catalog = await rpc(2, 'model/list', {})
                self.assertTrue(MODELS <= {item['id'] for item in catalog['data']}, 'model/list missing bridge models')
            finally:
                proc.stdin.close()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()

            self.assertEqual(json.loads(run(status).stdout)['state'], 'running')
            credential = run([*launcher, 'provider-auth', '--home', str(state), '--port', port, '--no-autostart'])
            # Avoid unittest assertions that include the actual bearer in a failure message.
            import re
            self.assertTrue(re.fullmatch(rb'[A-Za-z0-9._~+/-]+=*\n', credential.stdout) is not None,
                            'credential helper stdout must be exactly one bearer line')
            reply = run([CODEX, 'exec', '--json', '--skip-git-repo-check', '--sandbox', 'read-only',
                         '-m', 'bridge-deepseek-free', 'SESSION_INPUT_7349'], timeout=90)
            messages = [json.loads(line) for line in reply.stdout.splitlines() if line.strip()]
            texts = [event['item'].get('text') for event in messages if event.get('type') == 'item.completed'
                     and event.get('item', {}).get('type') == 'agent_message']
            self.assertIn('SESSION_OUTPUT_2947', texts)
        finally:
            run([*launcher, 'provider-stop', '--port', port], timeout=35)
        self.assertEqual(json.loads(run(status).stdout)['state'], 'stopped')
        print('Real macOS session provider: model/list returned all 8 models; exec received the offline worker answer.')


if __name__ == '__main__':
    if sys.argv[1:2] == ['--offline-client']:
        offline_opencode(sys.argv[2:])
    else:
        unittest.main()

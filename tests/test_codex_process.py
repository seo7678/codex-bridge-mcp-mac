"""Opt-in, offline real Codex through stdio; only the hosted planner is scripted."""
import asyncio
import base64
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = str(Path(__file__).resolve())
EXE = os.getenv('BRIDGE_TEST_CODEX')


def _offline_dot():
    sys.path[:0] = [str(ROOT), str(ROOT / 'vendor' / 'bridge')]
    from bridge_mcp import dot, worker

    def answer(lane, prompt, effort):
        assert lane == 'dot_astra' and effort == 'high'
        text = '\n'.join(p['text'] for p in prompt if p['type'] == 'text')
        assert 'BRIDGE_LOCAL_TOKEN' not in text and '<skills_instructions>' not in text
        assert 'exec_command' in text and 'view_image' in text
        images = [p['source'] for p in prompt if p['type'] == 'image']
        with Image.open(io.BytesIO(base64.b64decode(images[0]['data']))) as image:
            assert image.getpixel((2, 2))[:3] == (17, 51, 68)
        with Path('planner.log').open('a', encoding='utf-8') as log:
            log.write(f'{os.getpid()} images={len(images)}\n')
        if 'FORMAT_ERROR_TEST' in text and 'RECHECK_NOW' not in text:
            return 'not valid planner JSON'
        if 'RECHECK_NOW' in text:
            assert 'ROUND_ONE_VERIFIED' in text and 'FIRST_TASK' in text
            assert len(images) >= 2
            with Image.open(io.BytesIO(base64.b64decode(images[-1]['data']))) as image:
                assert image.getpixel((2, 2))[:3] == (100, 101, 102)
            return json.dumps({'text': 'ROUND_TWO_VERIFIED', 'calls': []})
        assert 'FIRST_TASK' in text
        if 'MAC_EDIT_TASK' in text:
            assert 'apply_patch' in text
            count = text.count('"end_tool_result":')
            actions = [('exec_command', {'cmd': 'python3 -B check.py'}),
                       ('apply_patch', {'input': '*** Begin Patch\n*** Update File: calc.py\n@@\n-def add(a, b): return a - b\n+def add(a, b): return a + b\n*** End Patch\n'}),
                       ('exec_command', {'cmd': 'python3 -B check.py'}),
                       ('view_image', {'path': 'result.png'})]
            if count >= 1:
                assert 'RED_WRONG_SUM' in text
            if count >= 3:
                assert 'CHECK_OK_42' in text
            if count < len(actions):
                name, args = actions[count]
                return json.dumps({'text': '', 'calls': [{'name': name, 'input': args}]})
            assert len(images) == 2
            with Image.open(io.BytesIO(base64.b64decode(images[-1]['data']))) as image:
                assert image.size == (400, 400)
        return json.dumps({'text': 'ROUND_ONE_VERIFIED', 'calls': []})

    with (patch.object(dot, 'generate', side_effect=answer),
          patch.object(socket.socket, 'connect', side_effect=AssertionError('offline'))):
        worker.main()


def _serve():
    # Install the package beside (never inside) the test project, including when
    # the suite itself runs with TMPDIR inside the source checkout.
    bridge = Path(os.environ['BRIDGE_MCP_HOME']).parent / 'bridge'
    shutil.copytree(ROOT / 'bridge_mcp', bridge / 'bridge_mcp', ignore=shutil.ignore_patterns('__pycache__'))
    sys.path.insert(0, str(bridge))
    from bridge_mcp import __main__ as cli, runner
    real = subprocess.Popen

    def launch(argv, **kwargs):
        if argv[-1] == str(bridge / 'bridge_mcp' / 'worker.py') and Path(kwargs['cwd']).name == 'state':
            argv = [*argv[:-1], SCRIPT, 'offline-dot']
        return real(argv, **kwargs)

    with patch.object(runner, 'subprocess', SimpleNamespace(**{**vars(subprocess), 'Popen': launch})):
        cli.main()


# No models, account state, or third-party packages inside the test project.
_CHECK = '''import os, struct, zlib, random, subprocess
from pathlib import Path
from calc import add
assert Path.home() == Path(os.environ['TMPDIR'])
assert 'BRIDGE_LOCAL_TOKEN' not in os.environ
(Path.home() / 'tool-cache').write_text('ok')
subprocess.run(['/usr/bin/git', 'status', '--short'], check=True)
assert add(20, 22) == 42, 'RED_WRONG_SUM'
def chunk(key, blob):
    return struct.pack('>I',len(blob)) + key + blob + struct.pack('>I',zlib.crc32(key+blob))
r = random.Random(123)
raw = b''.join(bytes([0]) + r.randbytes(1200) for _ in range(400))
Path('result.png').write_bytes(bytes.fromhex('89504e470d0a1a0a') + chunk(b'IHDR',struct.pack('>IIBBBBB',400,400,8,2,0,0,0)) + chunk(b'IDAT',zlib.compress(raw)) + chunk(b'IEND',b''))
print('CHECK_OK_42')
'''


@unittest.skipUnless(EXE, 'BRIDGE_TEST_CODEX must name the trusted local Codex executable')
class RealCodexTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, edit):
        from mcp.client import Client
        from mcp.client.stdio import StdioServerParameters
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        project = base / 'project with spaces'
        project.mkdir()
        state = base / 'state'
        state.mkdir(mode=0o700)
        Image.new('RGB', (64, 64), '#113344').save(project / 'input.png')
        (project / 'calc.py').write_text('def add(a, b): return a - b\n', encoding='utf-8')
        (project / 'check.py').write_text(_CHECK, encoding='utf-8')
        env = {k: v for k, v in os.environ.items() if k.upper() in
               ('PATH', 'WINDIR', 'SYSTEMROOT', 'COMSPEC', 'SYSTEMDRIVE', 'LANG', 'PATHEXT')}
        for key in ('HOME', 'USERPROFILE', 'TEMP', 'TMP', 'TMPDIR'):
            env[key] = str(base)
        env['BRIDGE_MCP_HOME'] = str(state)
        args = ['-I', '-B', '-X', 'utf8', SCRIPT, 'codex-workers', '--workspace', str(project), '--codex', EXE]
        if edit:
            subprocess.run(['/usr/bin/git', 'init', '--quiet'], cwd=project, check=True,
                           env={**env, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull})
            args.append('--allow-write')
        async with Client(StdioServerParameters(command=sys.executable, args=args, env=env)) as client:
            async def call(tool, **kw):
                result = await client.call_tool(tool, kw)
                self.assertFalse(result.is_error, result.content[0].text[:300])
                return json.loads(result.content[0].text)

            async def poll(job):
                for _ in range(12):
                    result = await call('worker_result', job_id=job, wait_seconds=10)
                    if result['state'] != 'running':
                        self.assertEqual(result['state'], 'done', result)
                        return result
                self.fail('Codex did not complete in 120s')

            job = await call('worker_start', lane='dot_astra', effort='high', paths=['input.png'],
                             write=edit, prompt='FIRST_TASK' + (' MAC_EDIT_TASK' if edit else ''))
            self.assertEqual(job['state'], 'running', job)
            key = job['job_id']
            result = await poll(key)
            self.assertEqual(result['text'], 'ROUND_ONE_VERIFIED')
            self.assertEqual(result['attachments'], [{'mode': 'image', 'images': 1}])
            if edit:
                diff = await call('worker_result', job_id=key, part='diff')
                self.assertIn('+def add(a, b): return a + b', diff['text'])
                events = (await call('worker_result', job_id=key, part='actions'))['actions']
                self.assertEqual([e['tool'] for e in events], ['exec_command', 'apply_patch', 'exec_command', 'view_image'])
                self.assertNotEqual(events[0]['exit_code'], 0)
                self.assertEqual(events[2]['exit_code'], 0)
                self.assertEqual(events[3]['images'], 1)
                files = [f['path'] for f in result['files']]
                artifact = await client.call_tool('worker_artifact', {'job_id': key, 'index': files.index('result.png')})
                image = (project / 'result.png').read_bytes()
                self.assertGreater(len(image), 192000)
                self.assertEqual(base64.b64decode(artifact.content[1].data), image)
                print('Real macOS Codex:', files, events[:3], len(image), 'bytes; reviewed by view_image.')
            else:
                self.assertEqual(result['files'], [])
                self.assertEqual(result['action_count'], 0)
                broken = await call('worker_continue', session_id=job['session_id'], prompt='FORMAT_ERROR_TEST')
                failure = await call('worker_result', job_id=broken['job_id'], wait_seconds=15)
                self.assertEqual(failure.get('code'), 'invalid_response', failure)
                self.assertTrue(failure.get('can_continue'), failure)
                self.assertEqual(failure['model_steps'], 1)
                print('Real CLI: invalid planner JSON stopped without retry; resuming saved thread explicitly.')
            Image.new('RGB', (64, 64), '#646566').save(project / 'second.png')
            again = await call('worker_continue', session_id=job['session_id'], prompt='RECHECK_NOW', paths=['second.png'])
            self.assertEqual(again['session_id'], job['session_id'])
            self.assertEqual((await poll(again['job_id']))['text'], 'ROUND_TWO_VERIFIED')
            self.assertEqual((await call('worker_close', session_id=job['session_id']))['state'], 'closed')
            expired = await call('worker_continue', session_id=job['session_id'], prompt='expired')
            self.assertEqual(expired['code'], 'unavailable_session')
            self.assertFalse(list(state.glob('codex-*')))
            calls = (state / 'planner.log').read_text(encoding='utf-8').splitlines()
            self.assertEqual(len(calls), 6 if edit else 3)
            print('Real Codex CLI + stdio + isolated Dot planner (hosted service scripted):',
                  calls, 'first image and assistant reply retained on resume; profile removed.')

    async def test_real_cli_resume_image(self):
        await self.exercise(False)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS sandbox acceptance scenario')
    async def test_real_mac_edit_test_generate_and_review(self):
        await self.exercise(True)


if __name__ == '__main__':
    if sys.argv[1:] == ['offline-dot']:
        _offline_dot()
    elif sys.argv[1:2] == ['codex-workers']:
        _serve()
    else:
        unittest.main()

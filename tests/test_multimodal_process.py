"""Real MCP server, decoder and Dot subprocesses. Only the two remote endpoints are fixtures."""
import asyncio
import base64
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = str(Path(__file__).resolve())


def _fixture_worker():
    sys.path[:0] = [str(ROOT), str(ROOT / 'vendor' / 'bridge')]
    from bridge_mcp import dot, worker
    from backends.otorii import hosted, login
    from PIL import Image

    def transport(body, headers, timeout):
        wire = json.loads(body)
        method = wire['method'].removeprefix(hosted.PREFIX)
        request = wire['request']
        thread = request.get('threadId')
        if method == 'Prewarm':
            reply = {'threadId': uuid4().hex}
        elif method == 'Resume':
            reply = {}
        elif method == 'ArchiveThread':
            if Path('slow-archive').exists():
                import time
                Path(f'{thread}.archiving').touch(exist_ok=False)
                time.sleep(10)  # Simulate a remote archive still pending at stdin EOF.
            Path(f'{thread}.archived').touch(exist_ok=False)
            reply = {}
        elif method == 'AddUserMessage':
            assert b'DO-NOT-FORWARD' not in body
            assert request['model'] == 'gpt-6.2-astra'
            values = request['input']['values']
            urls = [v['image']['image']['url'] for v in values if 'image' in v]
            pixels = []
            for url in urls:
                with Image.open(io.BytesIO(base64.b64decode(url.split(',')[1], validate=True))) as image:
                    pixels.append(image.getpixel((image.width // 4, image.height // 2)))
            labels = [v['text']['text'] for v in values if 'text' in v]
            summary = {'pixels': pixels, 'text': labels, 'effort': request['effort'], 'pid': os.getpid()}
            with Path(f'{thread}.jsonl').open('a', encoding='utf-8') as log:
                log.write(json.dumps(summary) + '\n')
            history = Path(f'{thread}.jsonl').read_text(encoding='utf-8').splitlines()
            reply = {'turnId': uuid4().hex}
            state.update(reply, answer=json.dumps([json.loads(line) for line in history]) + '\n' + urls[-1])
        elif method == 'ListTurns':
            reply = {'data': {'values': [{'id': state['turnId'], 'status': 'COMPLETED'}]}}
        elif method == 'ListItems':
            assert request['turnId'] == state['turnId']
            reply = {'data': {'values': [{'turnId': state['turnId'], 'agentMessage': {'text': state['answer']}}]}}
        else:
            raise AssertionError(method)
        return 200, json.dumps({'response': reply}).encode()

    state = {}
    with (patch.object(dot, '_ready', return_value=True),
          patch.object(login, 'authorize', return_value=lambda: ('fixture', 'fixture')),
          patch.object(hosted.Client, 'aeon_id', return_value='offline'),
          patch.object(hosted.Client, '_https', side_effect=transport),
          patch.object(socket.socket, 'connect', side_effect=AssertionError('offline'))):
        worker.main()


def _fixture_server():
    sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
    from bridge_mcp import __main__ as cli, file_transport, runner
    from test_documents import _mixed_pdf
    real_popen = subprocess.Popen

    def launch(command, *args, **kwargs):
        if command[-1] == str(ROOT / 'bridge_mcp' / 'worker.py') and Path(kwargs['cwd']).name == 'state':
            command = [*command[:-1], SCRIPT, 'offline-dot']
        return real_popen(command, *args, **kwargs)

    def download(host, target, remaining, deadline):
        assert (host, target) == ('files.oaiusercontent.com', '/test?DO-NOT-FORWARD')
        (Path(os.environ['BRIDGE_MCP_HOME']) / 'downloaded-once').touch(exist_ok=False)
        return _mixed_pdf(), 'application/pdf'

    # Only replace this runner's launch; MCP itself uses subprocess.Popen as a type.
    from types import SimpleNamespace
    processes = SimpleNamespace(**{**vars(subprocess), 'Popen': launch})
    with patch.object(runner, 'subprocess', processes), patch.object(file_transport, '_download', download):
        if sys.argv[1] == 'http':
            # Windows TerminateProcess skips lifespan. Use uvicorn's normal graceful shutdown
            # so the session archivers can release their process working directories.
            import uvicorn
            from bridge_mcp.server import http_app
            server = uvicorn.Server(uvicorn.Config(http_app(), host='127.0.0.1', port=int(sys.argv[-1]),
                workers=1, proxy_headers=False, access_log=False, log_level='warning'))
            async def serve_until_eof():
                task = asyncio.create_task(server.serve())
                await asyncio.to_thread(sys.stdin.buffer.read, 1)
                server.should_exit = True
                await task
            asyncio.run(serve_until_eof())
        else:
            cli.main()
            (Path(os.environ['BRIDGE_MCP_HOME']) / 'stdio-returned').touch()


class MultimodalProcessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.scratch / 'state'
        self.state.mkdir(mode=0o700)
        self.env = {k: v for k, v in os.environ.items() if k.upper() in ('PATH', 'SYSTEMROOT', 'WINDIR', 'LANG')}
        for key in ('TMP', 'TEMP', 'TMPDIR', 'USERPROFILE', 'HOME'):
            self.env[key] = str(self.scratch)
        self.env['BRIDGE_MCP_HOME'] = str(self.state)
        self.args = ['-I', '-B', '-X', 'utf8', SCRIPT]

    async def exercise(self, target):
        from mcp.client import Client
        from PIL import Image

        def picture(color):
            out = io.BytesIO()
            Image.new('RGB', (35, 17), color).save(out, 'PNG')
            return {'name': 'picture.png', 'mime_type': 'image/png', 'data': base64.b64encode(out.getvalue()).decode()}

        def read(result):
            self.assertFalse(result.is_error, result.content[0].text[:110])
            return json.loads(result.content[0].text)

        async with Client(target) as client:
            async def poll(key, mode):
                result = await client.call_tool('bridge_result', {'job_id': key, 'output': mode, 'wait_seconds': 15})
                payload = read(result)
                self.assertEqual(payload['state'], 'done', payload.get('code'))
                return payload, result.content[1]

            colors = [tuple(os.urandom(3)) for _ in range(5)]
            images = [picture(c) for c in colors]
            batch = read(await client.call_tool('dot_astra_parallel', {
                'prompts': ['inspect'] * 4, 'effort': ['low', 'middle', 'high', 'max'], 'keep_session': True,
                'files': [{'file_id': 'DO-NOT-FORWARD', 'download_url': 'https://files.oaiusercontent.com/test?DO-NOT-FORWARD'}],
                'inline_files': images[:4], 'file_indices': [[0, i] for i in (4, 2, 1, 3)]}))
            self.assertEqual(batch['state'], 'running', batch)
            jobs = batch['job_ids']
            ids = batch['session_ids']
            self.assertEqual(len(set(jobs + ids)), 8)
            pids = set()
            for i, pair in enumerate(batch['file_indices']):
                info, image = await poll(jobs[i], 'media')
                self.assertEqual(info['session_id'], ids[i])
                self.assertEqual(info['attachments'], [{'index': 0, 'mode': 'document', 'images': 2},
                                                       {'index': pair[1], 'mode': 'image', 'images': 1}])
                record, = json.loads(info['text'].splitlines()[0])
                self.assertEqual(record['effort'], ['low', 'medium', 'high', 'max'][i])
                self.assertEqual(len(record['pixels']), 3)
                self.assertGreater(record['pixels'][1][0], 240)
                self.assertLess(max(record['pixels'][1][1:]), 15)
                self.assertEqual(tuple(record['pixels'][2]), colors[pair[1] - 1])
                self.assertIn('[page 1]\nfirst', record['text'][0])
                self.assertIn('[page 2]', record['text'][1])
                self.assertEqual(image.type, 'image')
                self.assertEqual(image.data, images[pair[1] - 1]['data'])
                self.assertNotIn('base64', info['text'])
                pids.add(record['pid'])
            self.assertEqual(len(pids), 4)
            follow = read(await client.call_tool('dot_astra', {'prompt': 'compare', 'session_id': ids[2],
                           'inline_files': [images[-1]], 'end_session': True}))
            reply, attachment = await poll(follow['job_ids'][0], 'markdown')
            self.assertTrue(reply['session_closed'])
            self.assertEqual(base64.b64decode(attachment.resource.blob).decode(), reply['text'])
            old, new = json.loads(reply['text'].splitlines()[0])
            self.assertEqual(tuple(old['pixels'][-1]), colors[0])
            self.assertEqual(new['pixels'], [list(colors[-1])])
            self.assertEqual(new['text'], ['compare'])
            self.assertNotIn(new['pid'], pids)
            stale = read(await client.call_tool('dot_astra', {'prompt': 'again', 'session_id': ids[2]}))
            self.assertEqual(stale['code'], 'unknown_session')
            await poll(jobs[2], 'media')
            self.assertTrue((self.state / 'downloaded-once').exists())
            self.assertEqual(sorted(len(p.read_bytes().splitlines()) for p in self.state.glob('*.jsonl')), [1, 1, 1, 2])
            self.assertFalse(list(self.state.glob('decode-*')))
            if (self.state / 'slow-archive').exists():
                async with asyncio.timeout(5):
                    while not any(self.state.glob('*.archiving')):
                        await asyncio.sleep(0.02)
            print(f'Offline {"HTTP" if isinstance(target, str) else "stdio"}: 1 PDF download, 2 pages x 4, '
                  'scan pixels OK; 4 distinct worker PIDs; 4 private PNG echoes byte-identical; '
                  '1 same-thread follow-up in new process; Markdown exact; 5 sends after repeat polls.')

    async def exercise_stdio(self):
        from mcp.client import stdio
        params = stdio.StdioServerParameters(command=sys.executable, args=[*self.args, 'stdio'], env=self.env)
        # main() can return before interpreter shutdown finishes. Observe the real
        # SDK escalation path as well; do not extend the client's grace period.
        with patch.object(stdio, '_terminate_process_tree', wraps=stdio._terminate_process_tree) as forced:
            await self.exercise(params)
        forced.assert_not_awaited()
        self.assertTrue((self.state / 'stdio-returned').exists(), 'stdio server did not return normally')
        print('Stdio shutdown: normal return, no SDK escalation.')

    async def test_stdio(self):
        await self.exercise_stdio()

    async def test_stdio_slow_archive(self):
        (self.state / 'slow-archive').touch()
        await self.exercise_stdio()
        self.assertFalse(list(self.state.glob('*.archived')))

    async def test_http(self):
        with socket.socket() as reservation:
            reservation.bind(('127.0.0.1', 0))
            address = reservation.getsockname()
        proc = subprocess.Popen([sys.executable, *self.args, 'http', '--port', str(address[1])],
                                env=self.env, cwd=ROOT, stdin=subprocess.PIPE)
        try:
            for _ in range(240):
                self.assertIsNone(proc.poll())
                try:
                    with await asyncio.to_thread(socket.create_connection, address, timeout=0.2):
                        break
                except OSError:
                    await asyncio.sleep(0.05)
            else:
                self.fail('MCP HTTP server did not start')
            await self.exercise(f'http://127.0.0.1:{address[1]}/mcp')
        finally:
            proc.stdin.close()
            try:
                await asyncio.to_thread(proc.wait, timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise
        self.assertEqual(proc.returncode, 0)


if __name__ == '__main__':
    if sys.argv[1:] == ['offline-dot']:
        _fixture_worker()
    elif sys.argv[1:2] in (['http'], ['stdio']):
        _fixture_server()
    else:
        unittest.main()

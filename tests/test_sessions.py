"""Admission, bounded history, affinity and safe failure across MCP polls."""
import asyncio
import base64
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from mcp.client import Client

from bridge_mcp import runner, sessions
from bridge_mcp.attachments import Attachment, InlineFile
from bridge_mcp.errors import LaneError
from bridge_mcp.jobs import AUTO, Jobs, TTL
from bridge_mcp.server import create_server

DOT = 'dot_astra'
FREE = 'opencode_free'
GO = 'opendesign_go'
TEXT = InlineFile(name='a.txt', mime_type='text/plain', data='cHJpdmF0ZQ==')


class SessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.jobs = Jobs()
        self.calls = []
        self.archive = []
        self.errors = {}
        self.enterContext(patch('bridge_mcp.jobs.invoke', self.backend))
        self.addAsyncCleanup(self.jobs.sessions.shutdown)

    def backend(self, lane, action, prompt=None, effort=None):
        if action == 'status':
            return {'configured': True, 'detail': ''}
        if action == 'archive':
            self.archive.append(prompt)
            return True
        self.calls.append((lane, action, prompt))
        if lane in self.errors:
            raise LaneError(self.errors[lane], 'refusal')
        if action == 'session':
            return {'thread_id': prompt['thread_id'] or 'hidden-' + str(prompt['content']), 'text': 'ok'}
        return 'answer'

    async def collect(self, batch):
        self.assertEqual(batch['state'], 'running', batch)
        return await asyncio.gather(*(self.jobs.result(k, 0, 5) for k in batch['job_ids']))

    async def test_isolated_dot_handles_and_reordered_followups(self):
        batch = await self.jobs.start(DOT, list('abcd'), keep_session=True, image_tool=True)
        results = await self.collect(batch)
        ids = batch['session_ids']
        self.assertEqual([r['session_id'] for r in results], ids)
        self.assertEqual(len(set(ids + batch['job_ids'])), 8)
        self.assertNotIn('hidden-', str([batch, results]))
        for lane, prompts, keys, code in [(DOT, ['x'], [batch['job_ids'][0]], 'unknown_session'),
                                           (AUTO, ['x'], ids[:1], 'unknown_session'),
                                           (DOT, ['x', 'y'], ids[:1] * 2, 'invalid_session'),
                                           (DOT, ['x', 'y'], [ids[0], 'n' * 32], 'unknown_session')]:
            bad = await self.jobs.start(lane, prompts, session_ids=keys)
            self.assertEqual(bad['code'], code)
        self.assertFalse(any(s.active for s in self.jobs.sessions.items.values()))
        new = await self.jobs.start(DOT, ['X', 'Y'], session_ids=ids[2::-2], end_session=True)
        closed = await self.collect(new)
        self.assertTrue(all(r['session_closed'] for r in closed))
        self.assertEqual(len(self.calls), 6)
        self.assertEqual({p['content']: p['thread_id'] for _, _, p in self.calls[4:]},
                         {'X': 'hidden-c', 'Y': 'hidden-a'})
        self.assertTrue(all(p['image_tool'] for _, _, p in self.calls))
        self.assertEqual(set(self.jobs.sessions.items), {ids[1], ids[3]})
        self.jobs.sessions.items[ids[1]].used -= TTL + 1
        self.jobs.prune()
        self.assertEqual((await self.jobs.start(DOT, ['x'], session_ids=ids[1:2]))['code'], 'unknown_session')
        await self.jobs.sessions.shutdown()
        self.assertCountEqual(self.archive, ['hidden-' + c for c in 'abcd'])

    async def test_busy_reservation_and_cancelled_poll(self):
        started, release = threading.Event(), threading.Event()

        def block(lane, action, *args):
            if action == 'session':
                started.set()
                release.wait(5)
            return self.backend(lane, action, *args)

        with patch('bridge_mcp.jobs.invoke', block):
            batch = await self.jobs.start(DOT, ['a'], keep_session=True)
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 3))
                key, = batch['session_ids']
                s = self.jobs.sessions.items[key]
                s.used -= TTL + 10
                self.assertEqual((await self.jobs.start(DOT, ['x'], session_ids=[key]))['code'], 'session_busy')
                poll = asyncio.create_task(self.jobs.result(batch['job_ids'][0], 0, 5))
                await asyncio.sleep(0)
                poll.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await poll
                self.assertTrue(s.active)
            finally:
                release.set()
            result, = await self.collect(batch)
            self.assertEqual(result['text'], 'ok')
            self.assertEqual(len(self.calls), 1)

    async def test_preparation_failure_rolls_back_all_reservations(self):
        batch = await self.jobs.start(DOT, ['a', 'b'], keep_session=True)
        await self.collect(batch)
        with patch('bridge_mcp.jobs.attachments.prepare', side_effect=LaneError('invalid_file', 'bad')):
            for kwargs in ({'session_ids': batch['session_ids']}, {'keep_session': True}):
                rejected = await self.jobs.start(DOT, ['x', 'y'], inline_files=[TEXT], **kwargs)
                self.assertEqual(rejected['code'], 'invalid_file')
                self.assertEqual(self.jobs.running, 0)
                self.assertEqual(set(self.jobs.sessions.items), set(batch['session_ids']))
                self.assertFalse(any(s.active for s in self.jobs.sessions.items.values()))
        self.assertEqual(len(self.calls), 2)
        self.errors[DOT] = 'timeout'
        result, = await self.collect(await self.jobs.start(DOT, ['x'], session_ids=batch['session_ids'][:1]))
        self.assertEqual(result['code'], 'timeout')
        self.assertTrue(result['session_closed'])
        self.assertEqual(len(self.calls), 3)

    async def test_paid_transfer_requires_per_turn_consent_including_history(self):
        self.errors[FREE] = 'free_quota'
        attachment = Attachment([{'type': 'text', 'text': 'private'}], 38, 'text', 0)
        with patch('bridge_mcp.jobs.attachments.prepare', return_value=[attachment]):
            rejected, = await self.collect(await self.jobs.start(AUTO, ['one'], inline_files=[TEXT]))
            self.assertEqual(rejected['code'], 'free_quota')
            self.assertEqual([lane for lane, _, _ in self.calls], [FREE])
            job = await self.jobs.start(AUTO, ['two'], inline_files=[TEXT], allow_paid_files=True, keep_session=True)
            accepted, = await self.collect(job)
        self.assertEqual(accepted['provider'], GO)
        self.assertEqual(self.calls[1][2], self.calls[2][2])
        ids = job['session_ids']
        denied = await self.jobs.start(AUTO, ['next'], session_ids=ids)
        self.assertEqual(denied['code'], 'confirmation_required')
        self.assertEqual(len(self.calls), 3)
        session = self.jobs.sessions.items[ids[0]]
        await self.collect(await self.jobs.start(AUTO, ['next'], session_ids=ids, allow_paid_files=True, end_session=True))
        self.assertEqual([lane for lane, _, _ in self.calls], [FREE, FREE, GO, GO])
        self.assertEqual(self.calls[-1][2], {'messages': [
            {'role': 'user', 'content': self.calls[2][2]}, {'role': 'assistant', 'content': 'answer'},
            {'role': 'user', 'content': 'next'}]})
        self.assertFalse(session.history)
        self.assertFalse(self.jobs.sessions.items)

    async def test_history_caps_and_provider_affinity(self):
        job = await self.jobs.start(AUTO, ['prior'], keep_session=True)
        await self.collect(job)
        keys = job['session_ids']
        for cap in ('MAX_HISTORY', 'MAX_TOTAL', 'MAX_SESSIONS'):
            with patch.object(sessions, cap, 1):
                args = {'keep_session': True} if cap == 'MAX_SESSIONS' else {'session_ids': keys}
                self.assertEqual((await self.jobs.start(AUTO, ['new'], **args))['code'], 'session_limit')
                self.assertEqual(self.jobs.running, 0)
        self.errors[FREE] = 'free_quota'
        result, = await self.collect(await self.jobs.start(AUTO, ['more'], session_ids=keys, allow_paid_files=True))
        self.assertEqual(result['code'], 'free_quota')
        self.assertEqual([lane for lane, _, _ in self.calls], [FREE, FREE])
        self.assertTrue(result['session_closed'])


class ClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {'BRIDGE_MCP_HOME': str(self.home)}))
        self.addCleanup(runner.accept_workers)

    async def test_malformed_arguments_do_not_echo_inputs_or_default_to_sharing(self):
        marker = 'TEST_NO_LEAK_MARKER'
        with patch('bridge_mcp.jobs.invoke') as send, patch('bridge_mcp.file_transport.fetch') as fetch:
            async with Client(create_server(oauth=True)) as client:
                for bad in ({'file_indice': [[0], []]}, {'file_indices': 'null'}, {'file_indices': None},
                            {'files': [{'download_url': marker}]}, {'files': marker},
                            {'files': [{'download_url': marker, 'file_id': 'id', 'other': marker}]},
                            {'inline_files': [{'data': marker, 'name': 'a'}]}, {'file_indices': [[True], []]},
                            {'image_tool': 'true'}, {'session_ids': [marker, marker]}):
                    result = await client.call_tool('dot_astra_parallel', {'prompts': ['a', 'b'], **bad})
                    self.assertTrue(result.is_error)
                    self.assertNotIn(marker, str(result))
                for tool, flag in [('deepseek_auto', 'allow_paid_files'), ('opendesign_go', 'confirm_paid')]:
                    for value in ('true', 1, None):
                        self.assertTrue((await client.call_tool(tool, {'prompt': 'a', flag: value})).is_error)
                result = await client.call_tool(DOT, {'prompt': 'x', 'session_id': 'null' + ' ' * 28})
                self.assertTrue(result.is_error)
            send.assert_not_called()
            fetch.assert_not_called()

    async def test_shared_reference_fetched_once_and_full_markdown_polled_without_resubmit(self):
        sent = []
        answer = '# 검사\n' + '결과' * 7000

        def invoke(lane, action, prompt=None, effort=None):
            if action == 'status':
                return {'configured': True, 'detail': ''}
            sent.append(prompt)
            return answer

        marker = 'private-marker'
        ref = {'file_id': marker, 'download_url': 'https://files.oaiusercontent.com/a?' + marker}
        with patch('bridge_mcp.jobs.invoke', invoke), patch('bridge_mcp.file_transport.fetch',
                return_value=(b'FILE-TEXT', 'text/plain', 'a.txt')) as fetch:
            async with Client(create_server()) as client:
                batch = await client.call_tool('dot_astra_parallel', {'prompts': ['a', 'b', 'c', 'd'],
                    'files': [ref], 'inline_files': [TEXT.model_dump()], 'file_indices': [[0], [1, 0], [], [0]]})
                ids = json.loads(batch.content[0].text)['job_ids']
                for key in ids:
                    result = await client.call_tool('bridge_result', {'job_id': key, 'output': 'markdown'})
                    self.assertEqual(base64.b64decode(result.content[1].resource.blob).decode(), answer)
                    self.assertEqual(result.structured_content['next_offset'], 12000)
                    paged = await client.call_tool('bridge_result', {'job_id': key, 'offset': 12000})
                    self.assertEqual(json.loads(paged.content[0].text)['text'], answer[12000:])
        fetch.assert_called_once()
        self.assertEqual(len(sent), 4)
        self.assertIn('c', sent)
        self.assertEqual(sum('FILE-TEXT' in str(p) for p in sent), 3)
        self.assertEqual(sum('private' in str(p) for p in sent), 1)
        self.assertNotIn(marker, str(sent))
        self.assertEqual(list(self.home.iterdir()), [])

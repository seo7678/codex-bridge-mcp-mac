"""No credentials or network required. Exercise the isolated OpenDesign billing contract."""
import asyncio
import io
import json
import os
from pathlib import Path
import queue
import ssl
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

from bridge_mcp import runner, server
from bridge_mcp.errors import LaneError


WORKSPACE = 'test-workspace'
SECRET = 'synthetic-device-secret'
CONTROL = 'vela_ctrl_' + 'test-only'
DEVICE = {'deviceId': 'd-01', 'userCode': 'TEST12', 'deviceSecret': SECRET,
          'activationUrl': 'https://open-design.ai/ignored', 'pollIntervalSeconds': 2}
START = '2100-01-01T00:00:00Z'


def rows():
    return [{'durationSeconds': 604800, 'usedCredits': 25, 'limitCredits': '100', 'remainingCredits': 75},
            {'durationSeconds': 18000, 'usedCredits': '0', 'limitCredits': 40, 'resetsAt': START}]


def preflight():
    return {'workspaceId': WORKSPACE, 'balanceUsd': '0.00', 'workspaceMemberId': 'test-member',
            'codingPlan': {'eligible': True, 'tier': 'go', 'windows': rows()}}


class QuotaTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, 'path', [str(runner.VENDOR), *sys.path]))
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, BRIDGE_MCP_HOME=str(self.home), CODEX_BRIDGE_HOME=str(self.home)))
        from bridge_mcp import quota
        self.q = quota
        self.calls = self.enterContext(patch.object(quota.httpx, 'request'))
        self.enterContext(patch.object(quota, 'time', SimpleNamespace(time=lambda: 1900000000, sleep=lambda _: None)))
        self.enterContext(patch.object(quota.tls, 'context', return_value=ssl.create_default_context()))

    def test_pair_read_and_disconnect_never_grant_inference(self):
        self.assertEqual(self.q.lookup(), {'state': 'unlinked'})
        self.calls.assert_not_called()
        requests = []

        def request(method, url, **kwargs):
            requests.append(url)
            self.assertTrue(url.startswith('https://amr-api.open-design.ai/api/v1/'))
            self.assertFalse(kwargs['follow_redirects'] or kwargs['trust_env'])
            self.assertTrue(kwargs['verify'].check_hostname)
            self.assertNotIn('inference-placeholder', str(kwargs))
            self.assertNotIn('unused-runtime', str(kwargs))
            headers = kwargs['headers']
            if method == 'POST':
                self.assertNotIn('Authorization', headers)
                if url.endswith('/device-authorizations'):
                    body = DEVICE
                else:
                    self.assertTrue(url.endswith('/d-01/token'))
                    self.assertEqual(kwargs['json'], {'deviceSecret': SECRET})
                    body = {'status': 'pending'} if len(requests) == 2 else {
                        'controlKey': CONTROL, 'runtimeKey': 'unused-runtime'}
            else:
                self.assertEqual(headers['Authorization'], 'Bearer ' + CONTROL)
                if url.endswith('/current'):
                    body = {'activeWorkspaceId': WORKSPACE}
                else:
                    self.assertEqual(headers['X-Vela-Workspace-Id'], WORKSPACE)
                    self.assertIn('/workspaces/' + WORKSPACE + '/billing/', url)
                    if url.endswith('/preflight'):
                        body = preflight()
                        del body['workspaceId']
                    else:
                        self.assertTrue(url.endswith('/snapshot'))
                        body = {'workspaceId': WORKSPACE, 'wallet': {'expiresAt': '2100-05-03T01:00:00+01:00'},
                                'plan': {'currentPeriodEnd': '2100-02-01T00:00:00Z'}}
            return httpx.Response(200, json=body, request=httpx.Request(method, url))

        self.calls.side_effect = request
        events = []
        with patch.dict(os.environ, BRIDGE_MCP_OPENDESIGN_KEY='inference-placeholder', BRIDGE_MCP_ALLOW_OPENDESIGN_GO='1'):
            env = runner.worker_env('opendesign_quota', self.home)
            self.assertNotIn('BRIDGE_MCP_OPENDESIGN_KEY', env)
            self.assertNotIn('BRIDGE_MCP_ALLOW_OPENDESIGN_GO', env)
            self.assertTrue(self.q.pair(events.append))
            with self.assertRaisesRegex(LaneError, 'quota-disconnect'):
                self.q.pair(events.append)
            result = self.q.lookup()
            self.assertEqual(len(requests), 6)
            self.assertEqual(events, [{'event': 'quota_code', 'device': 'd-01', 'code': 'TEST12'}])
            self.assertEqual(result['state'], 'ok')
            self.assertEqual(result['balance_usd'], 0)
            self.assertEqual(result['period_end_at'], '2100-02-01T00:00:00Z')
            self.assertEqual(result['balance_expires_at'], '2100-05-03T00:00:00Z')
            session, weekly = result['windows']
            self.assertEqual((session['name'], session['reset_at'], session['remaining_credits']), ('session', START, 40))
            self.assertEqual((weekly['name'], weekly['reset_at'], weekly['used_percent']), ('weekly', None, 25))
            for secret in (SECRET, CONTROL, WORKSPACE, 'test-member', 'unused-runtime', 'inference-placeholder'):
                self.assertNotIn(secret, json.dumps([events, result]))
            self.assertTrue(self.q.disconnect())
            self.assertTrue(self.q.disconnect())
            self.assertEqual(self.q.lookup(), {'state': 'unlinked'})
            self.assertEqual(os.environ.get('BRIDGE_MCP_OPENDESIGN_KEY'), 'inference-placeholder')

    def test_usage_stats_keep_design_requests_distinct(self):
        from backends.stats import RequestStats
        stats = RequestStats()
        for count, backend in enumerate(('opencode', 'opencode-free', 'opendesign'), 1):
            stats.record(backend, 'done', model='demo', usage={'input_tokens': count})
        snap = stats.snapshot()
        self.assertEqual(snap['tokens']['opendesign']['input_tokens'], 3)
        self.assertEqual(snap['tokens']['opencode']['input_tokens'], 1)
        self.assertEqual(snap['tokens']['opencode-free']['input_tokens'], 2)
        self.assertEqual(snap['totals']['opendesign']['done'], 1)

    def test_malformed_unsupported_or_conflicting_fields(self):
        for change in ({'usedCredits': True}, {'usedCredits': 2**53}, {'usedCredits': '-1'},
                       {'remainingCredits': 74}, {'limitCredits': 0}, {'limitCredits': 'NaN'}):
            data = preflight()
            data['codingPlan']['windows'][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.q.parse_preflight(data, WORKSPACE)
        for change in ({'workspaceId': 'different'}, {'workspaceMemberId': 'different'},
                       {'eligible': False}, {'windows': rows() * 2}, {'windows': []}):
            data = preflight()
            data['codingPlan'].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.q.parse_preflight(data, WORKSPACE)
        data = preflight()
        data['codingPlan'].update(eligible=False, windows=[])
        self.assertEqual(self.q.parse_preflight(data, WORKSPACE)['windows'], [])

    def test_timeout_or_other_snapshot_does_not_destroy_valid_credits(self):
        self.q._ControlStore().add_account(CONTROL, label=WORKSPACE, account_id=self.q._SLOT)
        for meta in (httpx.ReadTimeout(SECRET), {'workspaceId': 'different', 'plan': {'currentPeriodEnd': START}},
                     {'workspaceId': WORKSPACE, 'workspaceMemberId': 'other', 'plan': {'currentPeriodEnd': START}}):
            with patch.object(self.q, '_request', side_effect=[preflight(), meta]):
                result = self.q.lookup()
                self.assertEqual(result['state'], 'ok')
                self.assertNotIn('period_end_at', result)
                self.assertNotIn(SECRET, str(result))

    def test_stale_or_replaced_reading_never_surfaces(self):
        self.q._ControlStore().add_account(CONTROL, label=WORKSPACE, account_id=self.q._SLOT)
        with patch.object(self.q, '_fetch', return_value={'windows': [{'reset_at': 10}]}):
            result = self.q.lookup()
            self.assertEqual(result['state'], 'expired')
            self.assertNotIn('windows', result)
        def concurrent_disconnect(*args):
            self.q.disconnect()
            return {'windows': []}
        with patch.object(self.q, '_fetch', side_effect=concurrent_disconnect):
            self.assertEqual(self.q.lookup(), {'state': 'unlinked'})

    def test_error_bodies_and_failed_approval_cannot_supply_a_key(self):
        req = httpx.Request('POST', 'https://example.invalid/')
        for code in (409, 401, 302, 410, 200):
            self.calls.side_effect = [httpx.Response(200, request=req, json=DEVICE),
                                      httpx.Response(code, request=req, json={'status': 'denied', 'controlKey': CONTROL})]
            with self.subTest(code=code), self.assertRaises(LaneError) as raised:
                self.q.pair(lambda _: None)
            self.assertNotIn(CONTROL, str(raised.exception))
            self.assertEqual(self.q.lookup(), {'state': 'unlinked'})
        self.q._ControlStore().add_account(CONTROL, label=WORKSPACE, account_id=self.q._SLOT)
        for code in (401, 403, 429, 502, 307):
            self.calls.side_effect = [httpx.Response(code, request=req, text=SECRET)]
            self.assertEqual(self.q.lookup(), {'state': 'auth' if code in (401, 403) else 'error', 'http_status': code})

    def test_terminal_only_and_fixed_activation_origin(self):
        with patch.object(runner, '_run') as run, patch('sys.stderr', io.StringIO()):
            with self.assertRaises(LaneError):
                runner.quota('quota-login')
            run.assert_not_called()
        for device, ok in [('device_1', True), ('a&url=other', False), ('../path', False)]:
            data = [{'event': 'quota_code', 'device': device, 'code': 'TEST12'}, {'value': True}]
            proc = SimpleNamespace(stdin=io.BytesIO(), stdout=io.BytesIO(b''.join(
                json.dumps(d).encode() + b'\n' for d in data)))
            replies = queue.SimpleQueue()
            with patch('sys.stderr', io.StringIO()) as err, patch.object(err, 'isatty', return_value=True):
                runner._exchange(proc, b'', 'quota-login', False, replies)
                if ok:
                    self.assertEqual(replies.get_nowait(), {'value': True})
                    self.assertIn('https://open-design.ai/cloud/cli/activate?deviceId=device_1&userCode=TEST12', err.getvalue())
                else:
                    self.assertIsInstance(replies.get_nowait(), LaneError)
                    self.assertFalse(err.getvalue())


class ConcurrentStatusTest(unittest.IsolatedAsyncioTestCase):
    async def test_no_billing_response_for_concurrent_offline_client(self):
        app = server.create_server()
        entered, release = threading.Event(), threading.Event()
        def lookup():
            entered.set()
            release.wait(5)
            return {'state': 'ok', 'windows': []}
        with patch.object(server, 'invoke', return_value={'configured': False, 'detail': 'offline'}), \
                patch.object(runner, 'quota', side_effect=lookup) as query:
            try:
                first = asyncio.create_task(app.call_tool('bridge_status', {'include_quota': True}))
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                other = asyncio.create_task(app.call_tool('bridge_status', {'include_quota': True}))
                local = await asyncio.wait_for(app.call_tool('bridge_status', {}), 2)
                self.assertFalse(local.is_error)
                self.assertNotIn('billing', json.loads(local.content[0].text)['lanes']['opendesign_go'])
            finally:
                release.set()
            for result in await asyncio.gather(first, other):
                self.assertFalse(result.is_error)
                self.assertEqual(json.loads(result.content[0].text)['lanes']['opendesign_go']['billing']['state'], 'ok')
            query.assert_called_once_with()

"""Local worker policy, protocol and lifecycle; no live model or global profiles."""
import asyncio
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx

from bridge_mcp import codex_exec, codex_workers, runner, server
from bridge_mcp.codex_provider import Turn
from bridge_mcp.errors import LaneError


def tool(name):
    return {'type': 'function', 'name': name, 'parameters': {'type': 'object', 'properties': {
        'cmd': {'type': 'string'}, 'path': {'type': 'string'}, 'sandbox_permissions': {'type': 'string'}}}}


def request(turn):
    return {'model': turn.model, 'stream': True,
            'input': [{'role': 'developer', 'content': [{'type': 'input_text', 'text': '<skills_instructions>PRIVATE'}]},
                      {'role': 'user', 'content': 'Inspect'}],
            'tools': [tool('exec_command'), tool('view_image'), tool('write_stdin'), tool('request_permissions'),
                      {'type': 'custom', 'name': 'apply_patch'},
                      {'type': 'namespace', 'name': 'other', 'tools': [tool('exec_command')]}]}


def step(name, args):
    return {'text': '', 'calls': [{'name': name, 'id': 'call_1', 'input': args}]}


class LocalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.state = base / 'project', base / 'state'
        self.root.mkdir()
        self.state.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, BRIDGE_MCP_HOME=str(self.state)))
        # The temporary project may live in the actual checkout's test scratch.
        bridge = base / 'bridge'
        (bridge / 'bridge_mcp').mkdir(parents=True)
        self.enterContext(patch.object(runner, 'ROOT', bridge))
        self.args = (str(self.root), sys.executable)
        self.workers = codex_workers.Workers(*self.args, True)
        self.addAsyncCleanup(self.workers.shutdown)

    async def test_disjoint_surfaces_and_validation(self):
        remote = server.create_server()
        local = codex_workers.create_workers(*self.args)
        local_names = {t.name for t in await local.list_tools()}
        self.assertEqual(local_names, {'worker_start', 'worker_result', 'worker_continue', 'worker_close',
                                       'worker_status', 'worker_artifact'})
        self.assertFalse(local_names.intersection(t.name for t in await remote.list_tools()))
        for params in ({'write': 'true'}, {'workspace': 'other'}, {'paths': '[]'}, {'lane': 'other'},
                       {'effort': 2}, {'confirm_paid': 'true'}):
            result = await local.call_tool('worker_start', {'lane': 'dot_astra', 'prompt': 'inspect', **params})
            self.assertTrue(result.is_error, params)
        for path in (str(self.state), str(self.state.parent), str(runner.ROOT), str(runner.ROOT / 'bridge_mcp'), 'relative'):
            with self.assertRaises(LaneError):
                codex_workers.Workers(path, sys.executable, True)

    async def test_worker_quota_is_opt_in_and_cannot_enable_go(self):
        local = codex_workers.create_workers(*self.args)
        with patch.object(server, 'invoke', return_value={'configured': False, 'detail': 'offline'}), \
                patch.object(runner, 'quota', return_value={'state': 'unlinked'}) as lookup:
            self.assertTrue((await local.call_tool('worker_status', {'include_quota': 'true'})).is_error)
            ordinary = await local.call_tool('worker_status', {})
            self.assertFalse(ordinary.is_error)
            self.assertNotIn('billing', json.loads(ordinary.content[0].text)['lanes']['opendesign_go'])
            lookup.assert_not_called()
            result = await local.call_tool('worker_status', {'include_quota': True})
            self.assertFalse(result.is_error)
            lane = json.loads(result.content[0].text)['lanes']['opendesign_go']
            self.assertEqual(lane['billing'], {'state': 'unlinked'})
            self.assertFalse(lane['configured'])
            lookup.assert_called_once_with()

    async def test_no_implicit_write_or_paid(self):
        w = codex_workers.Workers(*self.args, False)
        self.assertEqual(w.start('go', [], [], False, lane='dot_astra', write=True)['code'], 'read_only')
        self.assertEqual(w.start('go', [], [], False, lane='opendesign_go')['code'], 'paid_not_confirmed')
        self.assertEqual(w.start('go', [], [], False, lane='opencode_free', effort='ultra')['code'], 'invalid_effort')
        self.assertEqual(w.sessions, {})

    async def test_parallel_reader_writer_resume_and_real_diff(self):
        ready = asyncio.Event()
        ids = []
        async def fixture(exe, home, turn, thread, prompt, files):
            await ready.wait()
            if thread:
                self.assertEqual(ids[0], thread)
            if turn.write:
                (turn.root / 'example.py').write_text(prompt, encoding='utf-8')
                ids.append(thread or str(uuid4()))
                return ids[-1], 'edited'
            return str(uuid4()), 'read'

        with patch.object(codex_exec, 'execute', side_effect=fixture):
            w = self.workers
            first = w.start('x = 1', [], [], False, lane='dot_astra', write=True)
            kwargs = {'lane': 'opencode_free', 'write': True}
            self.assertEqual(w.start('no', [], [], False, **kwargs)['code'], 'writer_busy')
            other = codex_workers.Workers(*self.args, True)
            self.assertEqual(other.start('no', [], [], False, **kwargs)['code'], 'writer_busy')
            self.assertEqual(w.start('no', [], [], False, session_id=first['session_id'])['code'], 'unavailable_session')
            reads = [w.start('read', [], [], False, lane='opencode_free') for _ in range(3)]
            self.assertEqual(w.start('no', [], [], False, lane='opencode_free')['code'], 'busy')
            ready.set()
            for job in [first, *reads]:
                result = await w.result(job['job_id'], 4, 'diff', 0)
                self.assertEqual(result['state'], 'done', result)
                self.assertEqual(bool(result['files']), job['write'])
            (self.root / '.private').write_text('private content', encoding='utf-8')
            again = w.start('x = 42', [], [], False, session_id=first['session_id'])
            result = await w.result(again['job_id'], 4, 'diff', 0)
            self.assertEqual(result['excluded'], {'before': 1, 'after': 1})
            self.assertTrue(result['incomplete'] and result['needs_review'])
            self.assertNotIn('.private', json.dumps(result))
            self.assertIn('-x = 1', result['text'])
            self.assertIn('+x = 42', result['text'])
            self.assertEqual(result['files'][0]['path'], 'example.py')
            self.assertEqual(len(ids), 2)
            await w.shutdown()
            self.assertFalse(list(self.state.glob('codex-*')))

    async def test_stop_and_failure_leave_evidence_no_replay(self):
        active = asyncio.Event()
        async def interrupted(exe, home, turn, thread, prompt, files):
            (turn.root / 'partial.txt').write_text('partial', encoding='utf-8')
            active.set()
            await asyncio.Event().wait()
        w = self.workers
        with patch.object(codex_exec, 'execute', side_effect=interrupted) as dispatch:
            first = w.start('test', [], [], False, lane='dot_astra', write=True)
            await asyncio.wait_for(active.wait(), 3)
            await w.close(first['session_id'])
            result = await w.result(first['job_id'], 2, 'diff', 0)
            self.assertEqual(result['code'], 'cancelled')
            self.assertIn('partial.txt', result['text'])
            self.assertEqual(dispatch.await_count, 1)
            self.assertFalse(w.sessions)
            failed = w.start('deny', ['../outside'], [], False, lane='opencode_free')
            self.assertEqual((await w.result(failed['job_id'], 3, 'answer', 0))['state'], 'error')
            self.assertEqual(dispatch.await_count, 1)

    async def test_cancel_while_comparing_files_preserves_changes_and_lock(self):
        import threading
        w = self.workers
        entered, release = threading.Event(), threading.Event()
        compare = codex_workers.workspace.changes
        def paused(root, before):
            entered.set()
            if not release.wait(5):
                raise AssertionError('no release')
            return compare(root, before)
        async def edit(exe, home, turn, thread, prompt, files):
            (turn.root / 'example.py').write_text('value = 3', encoding='utf-8')
            return str(uuid4()), 'edited'
        with (patch.object(codex_exec, 'execute', side_effect=edit),
              patch.object(codex_workers.workspace, 'changes', side_effect=paused)):
            first = w.start('test', [], [], False, lane='dot_astra', write=True)
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            closing = asyncio.create_task(w.close(first['session_id']))
            try:
                await asyncio.sleep(0.04)
                still_locked = w.start('second', [], [], False, lane='dot_astra', write=True)
            finally:
                release.set()
                await closing
            self.assertEqual(still_locked.get('code'), 'writer_busy')
            result = await w.result(first['job_id'], 2, 'diff', 0)
            self.assertEqual(result['code'], 'cancelled')
            self.assertIn('+value = 3', result['text'])

    async def test_worker_close_stops_real_tool_process_before_unlock(self):
        import subprocess
        from types import SimpleNamespace
        # Stand in for the CLI only. Run a real child (a new session on POSIX)
        # which keeps writing until cancelled. A finite bound protects failed tests.
        child = ('from pathlib import Path\nimport time\n'
                 'for i in range(200):\n'
                 '    with Path("tick.txt").open("ab") as out: out.write(b".")\n'
                 '    time.sleep(.05)\n')
        parent = ('import os, subprocess, sys\n'
                  'subprocess.run([sys.executable, "-I", "-B", "-c", sys.argv[1]], '
                  'start_new_session=(os.name == "posix"))\n')
        proc = []
        def launch(argv, **kwargs):
            self.assertEqual(argv[1], 'exec')
            proc.append(subprocess.Popen([sys.executable, '-I', '-B', '-c', parent, child], **kwargs))
            return proc[-1]
        tick = self.root / 'tick.txt'
        w = self.workers
        with patch.object(codex_exec, 'subprocess', SimpleNamespace(**{**vars(subprocess), 'Popen': launch})):
            started = w.start('tick', [], [], False, lane='dot_astra', write=True)
            try:
                async with asyncio.timeout(5):
                    while not tick.exists() or tick.stat().st_size < 2:
                        await asyncio.sleep(.05)
            finally:
                await asyncio.wait_for(w.close(started['session_id']), 6)
        self.assertIsNotNone(proc[0].poll())
        result = await w.result(started['job_id'], 1, 'diff', 0)
        self.assertEqual(result['code'], 'cancelled')
        self.assertEqual(result['files'][0]['path'], 'tick.txt')
        size = tick.stat().st_size
        self.assertEqual(size, result['files'][0]['bytes'])
        await asyncio.sleep(.25)
        self.assertEqual(size, tick.stat().st_size)
        self.assertNotIn(proc[0], runner._ACTIVE)
        print(f'worker_close ({os.name}): real child writer stopped, {size} bytes unchanged after close.')

    @unittest.skipUnless(os.name == 'posix', 'real SIGTERM and SIGHUP delivery')
    def test_posix_shutdown_signal_releases_real_profiles(self):
        import signal
        import subprocess
        # Run each signal in our own disposable process, not the test host.
        script = '''
import asyncio, os, signal, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
from bridge_mcp import __main__ as cli, codex_exec, codex_workers, runner
runner.ROOT = Path(sys.argv[2])
os.environ['BRIDGE_MCP_HOME'] = sys.argv[3]
async def main():
    app = codex_workers.create_workers(sys.argv[4], sys.executable)
    async def running(exe, home, turn, thread, prompt, files):
        (home / 'synthetic-attachment').write_bytes(b'sample')
        print('profile-ready', flush=True)
        signal.raise_signal(getattr(signal, sys.argv[5]))
        await asyncio.Event().wait()
    with patch.object(codex_exec, 'execute', side_effect=running), cli._shutdown_signals(sys.argv[5], cleanup=app.workers.release_profiles):
        app.workers.start('fixture', [], [], False, lane='dot_astra')
        await asyncio.sleep(5)
asyncio.run(main())
'''
        checkout = str(Path(__file__).resolve().parents[1])
        for sig in ('SIGTERM', 'SIGHUP'):
            with self.subTest(sig=sig):
                proc = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', '-c', script,
                                       checkout, str(runner.ROOT), str(self.state), str(self.root), sig],
                                      capture_output=True, text=True, timeout=15)
                self.assertIn('profile-ready', proc.stdout, proc.stderr)
                self.assertEqual(proc.returncode, -getattr(signal, sig), proc.stderr)
                self.assertFalse(list(self.state.glob('codex-*')))

    async def test_signal_removes_only_owned_profiles_after_process_stop(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from bridge_mcp import __main__ as cli
        server = codex_workers.create_workers(*self.args)
        sibling = self.state / 'codex-another-server'
        sibling.mkdir()
        (sibling / 'keep').write_bytes(b'sibling')
        signals = Mock(SIGTERM=15, SIG_DFL=0)
        order = []
        active = asyncio.Event()
        async def fixture(exe, home, turn, thread, prompt, files):
            (home / 'local-history').write_text('only this server', encoding='utf-8')
            if prompt == 'active':
                active.set()
                await asyncio.Event().wait()
            return str(uuid4()), 'idle'
        def stop():
            self.assertEqual(len(list(self.state.glob('codex-*/local-history'))), 2)
            order.append('stop')
        def exit_signal(signum):
            self.assertEqual(list(self.state.glob('codex-*')), [sibling])
            self.assertEqual((sibling / 'keep').read_bytes(), b'sibling')
            order.append('exit')
        signals.raise_signal.side_effect = exit_signal
        with patch.object(codex_exec, 'execute', side_effect=fixture):
            w = server.workers
            self.addAsyncCleanup(w.shutdown)
            idle = w.start('idle', [], [], False, lane='dot_astra')
            self.assertEqual((await w.result(idle['job_id'], 3, 'answer', 0))['state'], 'done')
            running = w.start('active', [], [], False, lane='dot_astra')
            await asyncio.wait_for(active.wait(), 3)
            task = w.sessions[running['session_id']].active
            try:
                with (patch.object(cli, 'signal', signals), patch.object(cli, 'os', SimpleNamespace(name='posix')),
                      patch.object(runner, 'terminate_all', side_effect=stop),
                      cli._shutdown_signals('SIGTERM', cleanup=w.release_profiles)):
                    signals.signal.call_args.args[1](15, None)
                    await asyncio.sleep(0)
                    self.assertEqual(order, ['stop', 'exit'])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_termination_runs_outside_launch_lock(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from bridge_mcp import __main__ as cli
        signals = Mock(SIGTERM=15, SIG_DFL=0)
        locks = []
        with (patch.object(cli, 'signal', signals), patch.object(cli, 'os', SimpleNamespace(name='posix')),
              patch.object(runner, 'terminate_all', side_effect=lambda: locks.append(runner._LOCK.locked())),
              cli._shutdown_signals('SIGTERM')):
            handler = signals.signal.call_args.args[1]
            with runner._LOCK:
                handler(15, None)
            await asyncio.sleep(0)
            self.assertEqual(locks, [False])
            signals.raise_signal.assert_called_once_with(15)

    def test_shutdown_includes_detached_tool_descendants(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, call
        from bridge_mcp import deepseek
        actions = Mock()
        proc = Mock(pid=551, send_signal=actions.stop)
        proc.poll.return_value = None
        posix = SimpleNamespace(name='posix', killpg=actions.killpg, kill=actions.kill)
        signals = SimpleNamespace(SIGSTOP=19, SIGTERM=15, SIGKILL=9, SIGCONT=18)
        with (patch.object(runner, 'os', posix), patch.object(runner, 'signal', signals),
              patch.object(deepseek, '_descendants', return_value=[552, 553])):
            runner._kill_tree(proc)
        self.assertIn(call.kill(553, 9), actions.mock_calls)
        self.assertIn(call.kill(552, 9), actions.mock_calls)
        self.assertLess(actions.mock_calls.index(call.kill(553, 9)), actions.mock_calls.index(call.killpg(551, 15)))

    async def test_retryable_rejections_keep_verified_thread_without_replay(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        for code in ('rate_limited', 'free_quota', 'invalid_tool', 'tool_failed', 'access_denied'):
            with self.subTest(code=code):
                w = self.workers
                thread = str(uuid4())
                def launch(argv, **kwargs):
                    turn = next(job.turn for job in w.jobs.values() if not job.finished)
                    turn.error = LaneError(code, 'stopped')
                    home = Path(kwargs['env']['CODEX_HOME'])
                    (home / 'sessions').mkdir()
                    (home / 'sessions' / f'rollout-{thread}.jsonl').write_bytes(b'{}\n')
                    output = json.dumps({'type': 'thread.started', 'thread_id': thread}).encode()
                    proc = Mock(returncode=1)
                    proc.poll.return_value = 1
                    proc.communicate.return_value = (output, b'')
                    return proc
                spawn = Mock(side_effect=launch)
                with patch.object(codex_exec, 'subprocess', SimpleNamespace(**{**vars(codex_exec.subprocess), 'Popen': spawn})):
                    lane = 'opencode_free' if code == 'free_quota' else 'dot_astra'
                    job = w.start('start', [], [], False, lane=lane)
                    result = await w.result(job['job_id'], 3, 'answer', 0)
                    self.assertEqual(result['code'], code)
                    self.assertEqual(result['provider'], lane)
                    self.assertEqual(result['can_continue'], code in ('rate_limited', 'free_quota', 'invalid_tool'))
                    self.assertEqual(spawn.call_count, 1)
                    if result['can_continue']:
                        self.assertEqual(w.sessions[job['session_id']].thread, thread)
                        await w.close(job['session_id'])
                        self.assertFalse((await w.result(job['job_id'], 0, 'answer', 0))['can_continue'])
                    self.assertNotIn(job['session_id'], w.sessions)

    def test_resume_only_the_cli_confirmed_saved_thread(self):
        home = self.state / 'resume-session'
        thread = str(uuid4())
        output = json.dumps({'type': 'thread.started', 'thread_id': thread}).encode() + b'\n'
        self.assertIsNone(codex_exec._saved_thread(output, None, home))
        sessions = home / 'sessions' / '2026'
        sessions.mkdir(parents=True)
        (sessions / f'rollout-test-{thread}.jsonl').write_bytes(b'{}\n')
        self.assertIsNone(codex_exec._saved_thread(output, str(uuid4()), home))
        self.assertIsNone(codex_exec._saved_thread(output * 2, thread, home))
        self.assertEqual(codex_exec._saved_thread(output, None, home), thread)
        self.assertEqual(codex_exec._saved_thread(output, thread, home), thread)

    async def test_step_limit_keeps_last_result_and_stops_before_planning(self):
        turn = Turn(self.root, 'dot_astra', 'high', False)
        turn.steps = 64
        event = {'tool': 'exec_command', 'state': 'requested'}
        turn._pending['last'] = event
        body = request(turn)
        body['input'] += [{'type': 'function_call', 'name': 'exec_command', 'call_id': 'last', 'arguments': '{}'},
                          {'type': 'function_call_output', 'call_id': 'last', 'output': 'Process exited with code 0'}]
        with patch.object(runner, 'plan') as dispatch, self.assertRaises(LaneError) as ex:
            await turn.step(body)
        self.assertEqual(ex.exception.code, 'step_limit')
        self.assertEqual(event['exit_code'], 0)
        dispatch.assert_not_called()

    async def test_private_shell_home_and_temp_only_inside_session(self):
        turn = Turn(self.root, 'dot_astra', 'high', False)
        home = self.state / 'test-session'
        home.mkdir()
        async with turn:
            env = codex_exec._config(home, turn)
            cfg = tomllib.loads((home / 'config.toml').read_text(encoding='utf-8'))
            settings = cfg['shell_environment_policy']['set']
            self.assertEqual(settings['HOME'], settings['TMPDIR'])
            self.assertEqual(settings['TMPDIR'], env['TMPDIR'])
            self.assertNotEqual(settings['HOME'], env['CODEX_HOME'])
            args = {'path': str(Path(settings['TMPDIR']) / 'preview.png')}
            with patch.object(runner, 'plan', return_value=step('view_image', args)):
                await turn.step(request(turn))
            self.assertEqual(turn.events[0]['path'], args['path'])
            other = Turn(self.root, 'dot_astra', 'high', False)
            with patch.object(runner, 'plan', return_value=step('view_image', args)), self.assertRaises(LaneError):
                await other.step(request(other))
            with patch.object(runner, 'plan', return_value=step('view_image', {'path': str(home / 'config.toml')})), self.assertRaises(LaneError):
                body = request(turn)
                turn._pending.clear()
                body['input'].append({'role': 'user', 'content': 'more'})
                await turn.step(body)

    async def test_private_config_responses_http_tool_output_and_duplicate(self):
        turn = Turn(self.root, 'opencode_free', 'max', True)
        home = self.state / 'session'
        home.mkdir()
        with patch.dict(os.environ, {'BRIDGE_MCP_OPENDESIGN_KEY': 'not-for-codex', 'OPENAI_API_KEY': 'not-for-codex'}):
            async with turn, httpx.AsyncClient(trust_env=False) as client:
                env = codex_exec._config(home, turn)
                self.assertNotIn('not-for-codex', env.values())
                cfg = tomllib.loads((home / 'config.toml').read_text(encoding='utf-8'))
                self.assertEqual(cfg['approval_policy'], 'never')
                self.assertEqual(cfg['permissions']['worker']['filesystem'][':minimal'], 'read')
                self.assertNotIn(turn.token, str(cfg))
                url = cfg['model_providers']['bridge']['base_url'] + '/responses'
                payload = request(turn)
                headers = {'Authorization': 'Bearer ' + turn.token}
                with patch.object(runner, 'plan', side_effect=[step('exec_command', {'cmd': 'pytest'}),
                                                             {'text': 'verified', 'calls': []}]) as plan:
                    for bad in ({}, {**headers, 'Origin': 'https://example.invalid'}, {**headers, 'Host': 'example.invalid'}):
                        res = await client.post(url, json=payload, headers=bad)
                        self.assertEqual(res.status_code, 400)
                    self.assertEqual(plan.call_count, 0)
                    resp = await client.post(url, json=payload, headers=headers)
                    self.assertEqual(resp.status_code, 200)
                    result = [json.loads(line[6:]) for line in resp.text.splitlines() if line.startswith('data: ')][-1]
                    call, = result['response']['output']
                    self.assertFalse(json.loads(call['arguments'])['login'])
                    payload['input'] += [call, {'type': 'function_call_output', 'call_id': 'call_1',
                        'output': 'Process exited with code 0\nOutput:\n1 passed'}]
                    second = await client.post(url, json=payload, headers=headers)
                    self.assertIn('verified', second.text)
                    self.assertEqual(turn.events[0]['exit_code'], 0)
                    self.assertIn('1 passed', str(plan.call_args.args[1]))
                    self.assertNotIn('PRIVATE', str(plan.call_args.args[1]))
                    self.assertEqual((await client.post(url, json=payload, headers=headers)).status_code, 400)
                    self.assertEqual(plan.call_count, 2)

    async def test_reject_nonlocal_or_unsupported_before_execution(self):
        for name, args in [('apply_patch', {'input': 'wrong'}), ('exec_command', {'cmd': 'x', 'login': True}),
                           ('exec_command', {'cmd': 'x', 'sandbox_permissions': 'require_escalated'}),
                           ('view_image', {'path': str(self.state)}), ('MCP', {})]:
            turn = Turn(self.root, 'dot_astra', 'high', False)
            with self.subTest(name=name, args=args), patch.object(runner, 'plan', return_value=step(name, args)):
                with self.assertRaises(LaneError):
                    await turn.step(request(turn))
                self.assertFalse(turn.events)

    async def test_tool_failure_then_visual_result_and_normalized_ids(self):
        import base64
        import io
        from PIL import Image
        picture = io.BytesIO()
        exif = Image.Exif()
        exif[274] = 6
        Image.effect_noise((1250, 920), 88).convert('RGB').save(picture, 'JPEG', exif=exif, quality=95)
        self.assertGreater(picture.tell(), 192000)
        data = base64.b64encode(picture.getvalue()).decode()
        photo = {'type': 'input_image', 'image_url': 'data:image/jpeg;base64,' + data}
        for separate in (False, True):
            turn = Turn(self.root, 'opencode_free', 'max', False)
            body = request(turn)
            missing = step('view_image', {'path': 'not-yet.png'})
            retry = step('view_image', {'path': 'next.jpg'})
            retry['calls'][0]['id'] = 'provider:id/other'
            with patch.object(runner, 'plan', side_effect=[missing, retry, {'text': 'review', 'calls': []}]) as plan:
                await turn.step(copy.deepcopy(body))
                body['input'] += [{'type': 'function_call', 'call_id': 'call_1', 'name': 'view_image',
                                   'arguments': '{"path":"not-yet.png"}'},
                                  {'type': 'function_call_output', 'call_id': 'call_1',
                                   'output': 'unable to locate image at not-yet.png: No such file'}]
                stream = await turn.step(copy.deepcopy(body))
                self.assertNotIn(b'provider:id/other', stream)
                self.assertEqual(turn.events[0]['state'], 'failed')
                self.assertIn('No such file', str(plan.call_args.args[1]))
                cid = retry['calls'][0]['id']
                body['input'] += [{'type': 'function_call', 'name': 'view_image', 'call_id': cid,
                                   'arguments': '{"path":"next.jpg"}'},
                                  {'type': 'function_call_output', 'call_id': cid,
                                   'output': 'attached' if separate else [photo]}]
                if separate:
                    body['input'].append({'role': 'user', 'content': [photo]})
                await turn.step(body)
                self.assertEqual(turn.events[-1]['images'], 1)
                self.assertEqual(turn.final, 'review')
                self.assertIn(data, str(plan.call_args.args[1]))

    async def test_parallel_view_results_with_separate_labelled_pixels(self):
        from bridge_mcp.codex_wire import decode
        import base64
        import io
        from PIL import Image
        png = io.BytesIO()
        Image.new('RGB', (10, 10), 'green').save(png, format='PNG')
        photo = {'type': 'input_image', 'image_url': 'data:image/png;base64,' + base64.b64encode(png.getvalue()).decode()}
        label = {'type': 'input_text', 'text': 'attached local image:'}
        turn = Turn(self.root, 'dot_astra', 'high', False)
        body = request(turn)
        # Old user photos, embedded results, missing images and separate pixels must not mix.
        body['input'].append({'role': 'user', 'content': [photo]})
        calls = [('view_image', 'attached'), ('exec_command', 'Process exited with code 0'),
                 ('view_image', 'unable to locate image at missing.png'), ('view_image', [photo]),
                 ('view_image', 'attached')]
        for i, (name, _) in enumerate(calls):
            cid = f'id_{i}'
            turn._pending[cid] = {'state': 'requested', 'tool': name}
            body['input'].append({'type': 'function_call', 'name': name, 'arguments': '{}', 'call_id': cid})
        for i in reversed(range(len(calls))):
            body['input'].append({'type': 'function_call_output', 'call_id': f'id_{i}', 'output': calls[i][1]})
        body['input'].append({'role': 'user', 'content': [label, photo, label, photo]})
        events = list(turn._pending.values())
        turn._results(decode(body)['messages'])
        self.assertEqual([e['state'] for e in events], ['returned', 'returned', 'failed', 'returned', 'returned'])
        self.assertEqual([e.get('images', 0) for e in events], [1, 0, 0, 1, 1])
        self.assertEqual(events[1]['exit_code'], 0)

    def test_separate_image_not_counted_twice_or_taken_from_history(self):
        turn = Turn(self.root, 'dot_astra', 'high', False)
        turn._pending = {cid: {'tool': 'view_image'} for cid in ('one', 'two')}
        events = list(turn._pending.values())
        outputs = [{'type': 'tool_result', 'tool_use_id': cid, 'content': 'attached'} for cid in turn._pending]
        turn._results([{'role': 'user', 'content': [{'type': 'image'}]},
                       {'role': 'user', 'content': [*outputs, {'type': 'text', 'text': 'label'}, {'type': 'image'}]}])
        self.assertLessEqual(sum(e.get('images', 0) for e in events), 1)
        self.assertIn('failed', [e['state'] for e in events])

    async def test_cli_zero_exit_cannot_turn_denial_into_success(self):
        turn = Turn(self.root, 'dot_astra', 'high', True)
        body = request(turn)
        with patch.object(runner, 'plan', return_value=step('apply_patch', {'input': 'test'})) as plan:
            await turn.step(copy.deepcopy(body))
            body['input'] += [{'type': 'custom_tool_call', 'name': 'apply_patch', 'call_id': 'call_1', 'input': 'test'},
                              {'type': 'custom_tool_call_output', 'call_id': 'call_1', 'output': 'patch rejected: writing outside of the project'}]
            with self.assertRaises(LaneError) as exc:
                await turn.step(body)
            self.assertEqual(exc.exception.code, 'tool_failed')
            self.assertEqual(turn.events[0]['state'], 'failed')
            self.assertEqual(plan.call_count, 1)

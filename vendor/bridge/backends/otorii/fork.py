"""Opt-in Dot child fork. No parent turns, automatic seed, session scraping or fallback.

Experimental wire reference: ToolKit 70f5871, dot_bridge/{asb,wire,worker_plane}.py.
Not a public SDK contract. Only a trusted operator can supply a dedicated source
and an authorization provider for this service. Never called by warm dispatch.
"""
from contextlib import closing, contextmanager
import hashlib
import http.client
import json
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import uuid

from . import backend, broker, server

_HOST = 'codex-cloud-backend.chatgpt.com'
_PREFIX = '/oaiproto.codex_app_server_backend.ThreadService/'
_ORIGINS = ('orbit_cca', 'orbit_cca_web', 'orbit_cca_desktop', 'orbit_cca_mobile')
_STARTED = 'ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_STARTED'
_MAX_BODY = 1024 * 1024


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value):
        raise backend.Unavailable('invalid_identity')
    return value


def _identity(reply, kind):
    nested = reply.get(kind, {})
    if not isinstance(nested, dict):
        raise backend.Unavailable('invalid_identity')
    values = [v for v in (nested.get('id'), reply.get(kind+'Id'), reply.get(kind+'_id')) if v is not None]
    if not values or any(v != values[0] for v in values):
        raise backend.Unavailable('invalid_identity')
    return _id(values[0])


def _rpc(authorize, method, request, deadline):
    # Fixed authority and no redirects, transparent auth refresh or mutation retries.
    try:
        auth = authorize()
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json',
                   'User-Agent': 'LocalWorkerClient/1.0'}
        if isinstance(auth, tuple):
            auth, account = auth
            headers['chatgpt-account-id'] = _id(account)
        if not isinstance(auth, str) or not re.fullmatch(r'Bearer [!-~]+', auth):
            raise backend.Unavailable('authorization_unavailable')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise backend.Unavailable('deadline')
        body = json.dumps({'method': _PREFIX+method, 'request': request}).encode()
        conn = http.client.HTTPSConnection(_HOST, timeout=min(remaining, 30))
        try:
            headers['Authorization'] = auth
            conn.request('POST', '/grpc', body, headers)
            response = conn.getresponse()
            if response.status != 200:
                raise backend.Unavailable(f'provider_http_{response.status}')
            raw = response.read(_MAX_BODY+1)
        finally:
            conn.close()
        if len(raw) > _MAX_BODY:
            raise backend.Unavailable('response_too_large')
        data = json.loads(raw)
        for obj in (data, data.get('response', data)):
            if not isinstance(obj, dict) or 'error' in obj or obj.get('code') not in (None, 0, 'OK'):
                raise backend.Unavailable('provider_rejected')
        return data.get('response', data)
    except backend.Unavailable:
        raise
    except Exception:
        raise backend.Unavailable('provider_unavailable') from None


_MESSAGE_IDS = ('clientUserMessageId', 'client_user_message_id')
_THREAD_FIELDS = (('sessionId', 'session_id'), ('parentThreadId', 'parent_thread_id'),
                  ('forkedFromId', 'forked_from_id'), ('createdAt', 'created_at'),
                  ('threadSource', 'thread_source'), ('originator',))


def _scope(row, tid, turn=None, message_id=None):
    if not isinstance(row, dict):
        raise backend.Unavailable('invalid_record')
    for keys, expected in ((('threadId', 'thread_id'), tid), (('turnId', 'turn_id'), turn),
                           (_MESSAGE_IDS, message_id)):
        if expected is not None and any(row.get(key, expected) != expected for key in keys):
            raise backend.Unavailable('identity_mismatch')


def _consistent_thread(reply, row):
    """Every supplied identity field must agree with the authoritative nested snapshot."""
    tid = _id(row.get('id'))
    if _identity(reply, 'thread') != tid:
        raise backend.Unavailable('identity_mismatch')
    for obj in (reply, reply.get('thread', {})):
        _scope(obj, tid)
        for names in _THREAD_FIELDS:
            expected = next((row[k] for k in names if k in row), None)
            if any(obj.get(k, expected) != expected for k in names):
                raise backend.Unavailable('identity_mismatch')


def _dot_provenance(row):
    return (isinstance(row, dict) and row.get('originator') in _ORIGINS
            and 'aeon' not in (row.get('threadSource'), row.get('thread_source')))


def _dot_origin(row):
    return _dot_provenance(row) and row.get('archived', False) is False


def _thread(call, tid):
    reply = call('ReadThread', threadId=tid)
    if _identity(reply, 'thread') != tid:
        raise backend.Unavailable('identity_mismatch')
    row = reply.get('thread', {})
    _consistent_thread(reply, row)
    if not _dot_origin(row) or reply.get('archived', False) is not False:
        raise backend.Unavailable('not_dot_child')
    return row


def _require_direct_input(row):
    # The property is optional. A denial, even in one spelling, takes precedence;
    # absence alone never establishes admission (the provider must start the turn).
    for key in ('canAcceptDirectInput', 'can_accept_direct_input'):
        if key in row and row[key] is not True:
            raise backend.Unavailable('direct_input_unavailable')


_SEED_TASK = 'Reply only READY. Do not use tools, read files, or take any other action.'


def seed_task(marker=None):
    if marker is None:
        return _SEED_TASK
    if not isinstance(marker, str) or not re.fullmatch('[0-9a-f]{32}', marker):
        raise backend.Unavailable('invalid_seed_marker')
    return _SEED_TASK + ' Reference: ' + marker


def _page(reply, tid, turn=None, *, latest=False, message_id=None):
    _scope(reply, tid, turn, message_id)
    data = reply.get('data')
    _scope(data, tid, turn, message_id)
    rows = data.get('values')
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise backend.Unavailable('partial_page')
    if not latest and any(obj.get(k) for obj in (reply, data)
                          for k in ('nextCursor','next_cursor','backwardsCursor','backwards_cursor')):
        raise backend.Unavailable('partial_page')
    for obj in (reply, data):
        if any(obj.get(k, rows) != rows for k in ('turns', 'items')):
            raise backend.Unavailable('ambiguous_history')
    for row in rows:
        _scope(row, tid, turn, message_id)
    return rows


_META = {'id', 'threadId', 'thread_id', 'turnId', 'turn_id', 'startedAtMs', 'completedAtMs'}


def _item(row, tid, turn, message_id=None):
    # The hosted History ItemEntry wraps one item. A second variant at either
    # level is not metadata (e.g. a tool action alongside a text answer).
    metadata = _META.union(_MESSAGE_IDS) if message_id is not None else _META
    if 'item' in row:
        if set(row) - metadata != {'item'}:
            raise backend.Unavailable('ambiguous_item')
        row = row['item']
        _scope(row, tid, turn, message_id)
    keys = set(row) - metadata
    if len(keys) != 1 or not keys <= {'userMessage','agentMessage','reasoning'}:
        raise backend.Unavailable('unexpected_item')
    kind = keys.pop()
    value = row[kind]
    _scope(value, tid, turn, message_id)
    return kind, {k:v for k,v in value.items() if k not in metadata}


def _matches_input(value, text):
    return value in ({'text': text}, {'content': [{'text': text}]},
                     {'content': [{'type': 'text', 'text': text}]},
                     {'content': {'values':[{'text':{'text':text}}]}})


def _seed_turn(call, tid, *, source, marker=None, turn_hash=None):
    """Require a dedicated seed on the source. A fork may omit that seed, never add work."""
    rows = _page(call('ListTurns', threadId=tid, limit=2), tid)
    if not rows and not source:
        return None
    if len(rows) != 1 or rows[0].get('status') not in ('COMPLETED', 'TURN_STATUS_COMPLETED'):
        raise backend.Unavailable('invalid_seed_turn')
    turn = _id(rows[0].get('id'))
    _scope(rows[0], tid, turn)
    if turn_hash is not None and broker.digest(turn) != turn_hash:
        raise backend.Unavailable('seed_turn_changed')
    prompt = seed_task(marker)
    page = call('ListItems', threadId=tid, turnId=turn, limit=3)
    items = _page(page, tid, turn)
    if len(items) != 2:
        raise backend.Unavailable('invalid_seed_items')
    messages = dict(_item(row, tid, turn) for row in items)
    if not _matches_input(messages.get('userMessage'), prompt) or messages.get('agentMessage') != {'text': 'READY'}:
        raise backend.Unavailable('not_inert_seed')
    return turn


def _mcp(proc, method, **args):
    request = dict(jsonrpc='2.0', id=1, method='tools/call', params=dict(name=method, arguments=args))
    print(json.dumps(request), file=proc.stdin, flush=True)
    reply = json.loads(proc.stdout.readline())['result']
    if reply['isError']:
        raise backend.Unavailable('mcp_rejected')
    return json.loads(reply['content'][0]['text'])


class _Child:
    def __init__(self, authorize, tid, model, *, pin=None):
        self.authorize, self.tid, self.model = authorize, tid, model
        self.active_turn = None
        self.stop = threading.Event()
        self.turns = set()
        self.runner = None
        self.pin = pin
        self.identity_lost = False

    def current(self, deadline):
        # An inconsistent or lost read permanently quarantines this handle.
        # A later read cannot restore authority to interrupt or archive it.
        if self.identity_lost:
            raise backend.Unavailable('child_identity_lost')
        self.identity_lost = True
        reply = _rpc(self.authorize, 'ReadThread', {'threadId': self.tid}, deadline)
        row = self.pin.confirm_identity(reply)
        if reply.get('archived', False) is not False or not _dot_origin(row):
            raise backend.Unavailable('child_identity_lost')
        self.identity_lost = False
        return row

    def ask(self, text, deadline):
        def call(method, **params):
            if self.stop.is_set():
                raise backend.Unavailable('closed')
            return _rpc(self.authorize, method, dict(threadId=self.tid, **params), deadline)

        if self.pin and not self.pin.text_scope(self.tid, self.current(deadline)):
            raise backend.Unavailable('scope_unconfirmed')
        message_id = str(uuid.uuid4())
        added = call('AddUserMessage', clientUserMessageId=message_id, model=self.model,
                     mode='ADD_USER_MESSAGE_REQUEST_MODE_START_IF_IDLE',
                     input={'values': [{'text': {'text': text}}]}, environments={'values': []})
        if (_identity(added, 'thread') != self.tid or added.get('admissionOutcome') != _STARTED
                or not any(k in added for k in _MESSAGE_IDS)):
            raise backend.Unavailable('turn_unconfirmed')
        turn = _identity(added, 'turn')
        for obj in (added, added.get('turn', {}), added.get('thread', {})):
            _scope(obj, self.tid, turn, message_id)
        if turn in self.turns:
            raise backend.Unavailable('replayed_turn')
        self.turns.add(turn)
        self.active_turn = turn
        while True:
            try:
                rows = _page(call('ListTurns', limit=1), self.tid, turn, latest=True, message_id=message_id)
                if len(rows) != 1 or rows[0].get('id') != turn:
                    raise backend.Unavailable('unexpected_turn')
            except backend.Unavailable:
                # A contradictory turn is not ours to interrupt. The verified
                # child can still be closed after an independent identity read.
                if self.pin:
                    self.active_turn = None
                raise
            status = rows[0].get('status')
            if status in ('TURN_STATUS_COMPLETED', 'COMPLETED'):
                break
            if status not in ('TURN_STATUS_IN_PROGRESS', 'IN_PROGRESS') or self.stop.wait(.4):
                raise backend.Unavailable('turn_failed')
        self.active_turn = None
        page = call('ListItems', turnId=turn, limit=20)
        items = _page(page, self.tid, turn, message_id=message_id)
        answers = []
        input_seen = False
        for item in items:
            kind, value = _item(item, self.tid, turn, message_id)
            entry = item.get('item', item)
            if kind != 'reasoning' and not any(
                    obj.get(key) == turn for obj in (page, page['data'], item, entry, entry[kind])
                    for key in ('turnId', 'turn_id')):
                raise backend.Unavailable('unbound_item')
            if kind == 'userMessage':
                if input_seen or not _matches_input(value, text):
                    raise backend.Unavailable('input_mismatch')
                input_seen = True
            elif kind == 'agentMessage':
                if set(value) != {'text'}:
                    raise backend.Unavailable('unexpected_item')
                answers.append(value['text'])
        if len(answers) != 1 or not isinstance(answers[0], str) or not answers[0].strip():
            raise backend.Unavailable('ambiguous_result')
        return answers[0]

    def close(self):
        deadline = time.monotonic()+15
        try:
            if self.active_turn is not None:
                if self.pin:
                    self.current(deadline)
                _rpc(self.authorize, 'InterruptTurn', {'threadId': self.tid, 'turnId': self.active_turn}, deadline)
        finally:
            if self.pin:
                self.current(deadline+10)
            _rpc(self.authorize, 'ArchiveThread', {'threadId': self.tid}, deadline+10)
            # An accepted request (or a subsequent 404) does not prove closure.
            reply = _rpc(self.authorize, 'ReadThread', {'threadId': self.tid}, deadline+20)
            row = self.pin.confirm_identity(reply) if self.pin else reply.get('thread', {})
            _scope(row, self.tid)
            flags = [obj['archived'] for obj in (reply, row) if 'archived' in obj]
            if (_identity(reply, 'thread') != self.tid or not flags or any(v is not True for v in flags)):
                raise backend.Unavailable('archive_unconfirmed')

    def relay(self, launch, proc):
        # The provider never gets an MCP capability, database path or local tool access.
        try:
            token = _mcp(proc, 'register', invite=launch.invite, claim=secrets.token_hex(16))['token']
            while not self.stop.is_set():
                job = _mcp(proc, 'wait_task', token=token)
                if job.get('done') or self.stop.is_set():
                    return
                if job.get('pending'):
                    continue
                if job.get('operation') != 'text':
                    raise backend.Unavailable('not_text')
                answer = self.ask(job['prompt'], time.monotonic()+120)
                if not self.stop.is_set():
                    _mcp(proc, 'submit_text', token=token, task_id=job['task_id'], result=answer)
        except Exception:
            # Quarantine the whole session; never log remote data or try another worker.
            broker.status(launch.db, stop=True)

    @contextmanager
    def connected(self, launch):
        cmd = [sys.executable, '-X', 'utf8', '-B', server.__file__, 'stdio', '--db', str(launch.db)]
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding='utf8') as proc:
            self.runner = threading.Thread(target=self.relay, args=(launch, proc), daemon=True)
            self.runner.start()
            try:
                yield
            finally:
                self.stop.set()
                try:
                    broker.status(launch.db, stop=True)
                finally:
                    self.runner.join(timeout=3)
                    if self.runner.is_alive():
                        proc.terminate()
                        self.runner.join(timeout=31)
                    if self.runner.is_alive():
                        raise backend.Unavailable('cleanup_pending')


def _journal(launch, source, action, candidate=None):
    # One durable reservation per pinned source, even across processes sharing the root.
    # Unknown mutation outcomes require operator reconciliation, never a timed retry.
    key = hashlib.sha256(source.encode()).hexdigest()
    path = launch.db.parent / 'fork-journal.db'
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS pending(source TEXT PRIMARY KEY, launch TEXT, child TEXT)')
        if action == 'reserve':
            try:
                db.execute('INSERT INTO pending VALUES (?,?,NULL)', (key, launch.launch_id))
            except sqlite3.IntegrityError:
                raise backend.Unavailable('cleanup_pending') from None
        else:
            query = ('UPDATE pending SET child=? WHERE source=? AND launch=?' if action == 'bind'
                     else 'DELETE FROM pending WHERE source=? AND launch=?')
            args = (candidate,) if action == 'bind' else ()
            if db.execute(query, (*args, key, launch.launch_id)).rowcount != 1:
                raise backend.Unavailable('cleanup_pending')


class ForkLauncher:
    """One pinned, operator-owned READY seed; serialized launches per instance."""
    def __init__(self, *, authorize, source_id, model, verify_text_scope=None, managed_snapshot=None,
                 enrollment=None):
        if not callable(authorize):
            raise backend.Unavailable('authorization_unavailable')
        if not callable(verify_text_scope):
            raise backend.Unavailable('scope_verifier_unavailable')
        self._verify_text_scope = verify_text_scope
        self._enrollment = enrollment
        self._managed_snapshot = managed_snapshot
        self._authorize = authorize
        self._source = _id(source_id)
        if not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', model):
            raise backend.Unavailable('model_required')
        self._model = model  # requested, not proof of the model used
        self._lock = threading.Lock()
        self._seen = set()
        self._pending = None

    @property
    def cleanup_pending(self):
        return self._pending is not None

    def check_source(self, deadline):
        return self._preflight(deadline)[:3]

    def _preflight(self, deadline):
        def call(method, **params):
            return _rpc(self._authorize, method, params, deadline)

        bound, existing = None, ()
        if self._managed_snapshot is not None:
            bound, existing = self._managed_snapshot(self._authorize, self._source, deadline)
            _id(bound)
        source = _thread(call, self._source)
        parent = _id(source.get('parentThreadId'))
        if (parent == self._source or source.get('parent_thread_id', parent) != parent
                or (bound is not None and parent != bound)
                or source.get('forkedFromId') or source.get('forked_from_id')):
            raise backend.Unavailable('invalid_source')
        pin = self._enrollment
        if pin is not None:
            pin.check_source(source)
        turn = _seed_turn(call, self._source, source=True, marker=pin.marker if pin else None,
                          turn_hash=pin.turn_hash if pin else None)
        return source, parent, turn, existing

    @contextmanager
    def __call__(self, launch):
        def call(method, **params):
            return _rpc(self._authorize, method, params, launch.deadline)

        if not self._lock.acquire(blocking=False):
            raise backend.Unavailable('source_busy')
        child = None
        try:
            if self.cleanup_pending:
                raise backend.Unavailable('cleanup_pending')
            before = backend.status(launch.db)
            if before['state'] != 'empty' or before['active'] != 0 or before['ready']:
                raise backend.Unavailable('not_empty')
            source, parent, seed_id, existing = self._preflight(launch.deadline)
            self._pending = 'unknown'  # failed mutation is never retried, even after a lost reply
            _journal(launch, self._source, 'reserve')
            started = int(time.time())  # provider creation times can be whole seconds
            reply = call('Fork', threadId=self._source, lastTurnId=seed_id,
                         ephemeral=False, environments={'values': []})
            candidate = _identity(reply, 'thread')
            if candidate in (self._source, parent) or candidate in existing or candidate in self._seen:
                raise backend.Unavailable('not_new')
            self._seen.add(candidate)
            self._pending = candidate
            _journal(launch, self._source, 'bind', candidate)
            row = _thread(call, candidate)
            if (row.get('forkedFromId') != self._source or row.get('originator') != source['originator']
                    or row.get('parentThreadId') != parent or row.get('parent_thread_id', parent) != parent
                    or row.get('forked_from_id', self._source) != self._source):
                raise backend.Unavailable('unverified_lineage')
            pin = self._enrollment
            if pin is not None:
                # Before reading history or assuming authority to archive this ID,
                # confirm a fresh managed child independently of the Fork response.
                pin.check_child(launch, reply, row, started)
            child = _Child(self._authorize, candidate, self._model, pin=pin)
            _require_direct_input(row)
            if pin is not None and self._verify_text_scope(candidate, row) is not True:
                # Enrolled workers must already be text-only. Never adjust permissions.
                raise backend.Unavailable('scope_unconfirmed')
            inherited = _seed_turn(call, candidate, source=False, marker=pin.marker if pin else None)
            if inherited is not None:
                child.turns.add(inherited)
            scope = dict(sandbox='SANDBOX_MODE_READ_ONLY', dynamicTools={'values': []}, environments={'values': []})
            if pin is None:
                call('UpdateConfig', threadId=candidate, **scope)
                actual = _thread(call, candidate)
            else:
                actual = child.current(launch.deadline)
            _require_direct_input(actual)
            # Require authoritative provider evidence, not just prompt-level restrictions.
            if (self._verify_text_scope(candidate, actual) is not True
                    or any(actual.get(k) != value for k, value in scope.items())
                    or actual.get('originator') != source['originator']
                    or actual.get('forkedFromId') != self._source or actual.get('parentThreadId') != parent
                    or actual.get('forked_from_id', self._source) != self._source
                    or actual.get('parent_thread_id', parent) != parent):
                raise backend.Unavailable('scope_unconfirmed')
            nonce = secrets.token_hex(12)
            if child.ask('Reply with only '+nonce, launch.deadline) != nonce:
                raise backend.Unavailable('challenge_failed')
            with child.connected(launch):
                seeded = inherited is not None
                yield backend.Receipt('dot_worker', launch.launch_id, self._source, candidate,
                                      False, False, int(seeded), verified_seed=seeded)
        finally:
            try:
                try:
                    broker.status(launch.db, stop=True)
                finally:
                    if child and not (child.runner and child.runner.is_alive()):
                        child.close()
                        _journal(launch, self._source, 'release')
                        self._pending = None
            finally:
                self._lock.release()

    def session(self, root, *, timeout=90):
        return backend.session(root, self, timeout=timeout)

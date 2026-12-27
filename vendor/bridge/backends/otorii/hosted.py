"""Hosted Dot workers without the main Dot: Prewarm a history-free, Dot-labelled thread and talk to it directly.

Wire matches ToolKit dot_bridge 6325131 (prewarm_orbit + Resume/AddUserMessage). Verified on the real
account 2026-12-17: Prewarm -> READY, Fork, 2+2/3+3/4+4 with context, developer instructions, Sol and
Astra models, and a 5-minute idle follow-up with context intact. Codex quota was 0 during the run.

A slot is a local handle for one hosted thread. A job without a slot creates a new worker; a job with a
slot continues that worker's conversation. Text only: the worker has no local tools.
"""
from __future__ import annotations

from contextlib import closing
import http.client
import json
import secrets
import sqlite3
import ssl
import time
import uuid
from pathlib import Path

from claude.skills.dot.scripts import dot_refresh

from . import backend, direct, login

HOST = 'codex-cloud-backend.chatgpt.com'
PREFIX = '/oaiproto.codex_app_server_backend.ThreadService/'
HEADERS = {'X-OpenAI-Product-Sku': 'codex', 'originator': 'Codex Desktop',
           'User-Agent': 'Codex Desktop/26.1209.2770.0 (Windows; x86_64)',
           'Content-Type': 'application/json', 'Accept': 'application/json', 'Accept-Encoding': 'identity'}
MODELS = {'astra': 'gpt-6.2-astra', 'astra-6.2': 'gpt-6.2-astra'}
EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max', 'ultra')
DEFAULT_MODEL, DEFAULT_EFFORT = 'astra', 'medium'
RUNNING = ('TURN_STATUS_IN_PROGRESS', 'IN_PROGRESS', 'TURN_STATUS_QUEUED', 'QUEUED', None)
STORE = login.profile().parent / 'hosted.sqlite'  # next to the dedicated login, outside the repo
_MAX_BODY = 4 * 1024 * 1024
_RETRYABLE = tuple(f'_http_{status}' for status in (401, 429, 500, 502, 503, 504, 529))


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise backend.Unavailable('turn_timeout')
    return remaining


class Client:
    def __init__(self, authorize=None, transport=None):
        self.authorize = authorize or login.authorize()
        self.transport = transport or self._https

    def _https(self, body, headers, timeout):
        conn = None
        try:
            conn = http.client.HTTPSConnection(HOST, timeout=timeout, context=dot_refresh.https_context())
            conn.request('POST', '/grpc', body, headers)
            response = conn.getresponse()
            return response.status, response.read(_MAX_BODY + 1)
        except ssl.SSLCertVerificationError:
            raise backend.Unavailable('dot_refresh_tls') from None
        finally:
            if conn is not None:
                conn.close()

    def rpc(self, method, request, timeout=60):
        auth, account = self.authorize()
        headers = dict(HEADERS, Authorization=auth, **{'ChatGPT-Account-Id': account})
        status, raw = self.transport(json.dumps({'method': PREFIX + method, 'request': request}).encode(),
                                     headers, timeout)
        if len(raw) > _MAX_BODY:
            raise backend.Unavailable('dot_response_too_large')
        if status != 200:
            raise backend.Unavailable(f'{method.lower()}_http_{status}')
        try:
            data = json.loads(raw)
        except ValueError:
            raise backend.Unavailable(f'{method.lower()}_invalid_json') from None
        if not isinstance(data, dict) or 'error' in data:
            raise backend.Unavailable(f'{method.lower()}_rejected')
        inner = data.get('response', data)
        if isinstance(inner, dict) and inner.get('error'):
            raise backend.Unavailable(f'{method.lower()}_rejected')
        return inner

    def aeon_id(self):
        primary, _ = direct._primary_access(self.authorize, time.monotonic() + 30)
        return primary

    def create(self, model, developer=None):
        req = {'ephemeral': False, 'threadSource': 'aeon_child', 'model': model, 'deferredEnvironment': True,
               'enableTokenUsageProjection': True, 'sandbox': 'SANDBOX_MODE_READ_ONLY',
               'approvalPolicy': {'string': 'ASK_FOR_APPROVAL_STRING_ON_REQUEST'},
               'config': {'features': {'flags': {'apps': False}},
                          'responsesapi_client_metadata': {'values': {'aeon_kind': 'orbit'}}},
               'serviceName': 'orbit_cca_desktop', 'productMetadata': {'aeon': {'aeon_id': self.aeon_id()}}}
        if developer:
            req['developerInstructions'] = developer
        return _id(self.rpc('Prewarm', req), 'thread')

    def _turn_rpc(self, method, request, deadline):
        # Only reads are safe to repeat. Each attempt goes through rpc for fresh authorization.
        retries = 5 if method in ('ListTurns', 'ListItems') else 0
        for attempt in range(retries + 1):
            timeout = max(1.0, min(60.0, _remaining(deadline)))
            try:
                reply = self.rpc(method, request, timeout=timeout)
            except (OSError, http.client.HTTPException, backend.Unavailable) as exc:
                remaining = _remaining(deadline)
                if attempt == retries or (isinstance(exc, backend.Unavailable) and not str(exc).endswith(_RETRYABLE)):
                    raise
                time.sleep(min(attempt + 1.0, remaining))
            else:
                _remaining(deadline)
                return reply

    def ask(self, thread, text, model, effort, timeout=900):
        """One user turn. Returns the final agent message text of that turn."""
        deadline = time.monotonic() + timeout
        self._turn_rpc('Resume', {'threadId': thread, 'wait': True, 'sharedAccess': False}, deadline)
        added = self._turn_rpc('AddUserMessage', {'threadId': thread, 'clientUserMessageId': str(uuid.uuid4()),
                                                 'model': model, 'effort': effort,
                                                 'input': {'values': [{'text': {'text': text}}]}}, deadline)
        outcome = added.get('admissionOutcome')
        if outcome and not outcome.endswith(('_STARTED', '_QUEUED', '_STEERED')):
            raise backend.Unavailable('turn_refused')
        turn = _id(added, 'turn')
        while True:
            time.sleep(min(1.5, _remaining(deadline)))
            page = self._turn_rpc('ListTurns', {'threadId': thread, 'limit': 100}, deadline)
            rows = page.get('data', {}).get('values', [])
            mine = [r for r in rows if isinstance(r, dict) and r.get('id') == turn]
            status = mine[0].get('status') if mine else None
            if status not in RUNNING:
                break
        if status not in ('TURN_STATUS_COMPLETED', 'COMPLETED'):
            raise backend.Unavailable('turn_' + str(status).lower().replace('turn_status_', ''))
        items = []
        request = {'threadId': thread, 'turnId': turn, 'limit': 200}
        for _ in range(5):
            data = self._turn_rpc('ListItems', request, deadline).get('data', {})
            items.extend(data.get('values', []))
            cursor = data.get('nextCursor')
            if not isinstance(cursor, str) or not cursor:
                break
            request = dict(request, cursor=cursor)
        else:
            raise backend.Unavailable('incomplete_answer')
        texts = [e['agentMessage']['text'] for e in (i.get('item', i) for i in items if isinstance(i, dict))
                 if isinstance(e.get('agentMessage'), dict) and isinstance(e['agentMessage'].get('text'), str)
                 and e['agentMessage']['text'].strip()]
        if not texts:
            raise backend.Unavailable('empty_answer')
        return texts[-1]

    def archive(self, thread, timeout=10):
        self.rpc('ArchiveThread', {'threadId': thread}, timeout=timeout)


def _id(reply, kind):
    nested = reply.get(kind) if isinstance(reply.get(kind), dict) else {}
    values = {v for v in (nested.get('id'), reply.get(kind + 'Id'), reply.get(kind + '_id')) if isinstance(v, str) and v}
    if len(values) != 1:
        raise backend.Unavailable(f'no_{kind}_id')
    return values.pop()


def _db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript('''CREATE TABLE IF NOT EXISTS slots (slot TEXT PRIMARY KEY, thread TEXT UNIQUE NOT NULL,
            model TEXT NOT NULL, effort TEXT NOT NULL, created REAL NOT NULL, used REAL NOT NULL, archived REAL);
        CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, slot TEXT, state TEXT NOT NULL,
            result TEXT, started REAL NOT NULL, finished REAL);''')
    return db


def dispatch(prompt, *, request_id, slot=None, model=None, effort=None, developer=None, client=None, store=None):
    """Return {'task_id','slot','result'}. A repeated request_id returns the stored result, never re-sends."""
    store = Path(store or STORE)
    if model is not None and model not in MODELS:
        raise backend.Unavailable('unknown_model')
    if effort is not None and effort not in EFFORTS:
        raise backend.Unavailable('unknown_effort')
    with closing(_db(store)) as db, db:
        job = db.execute('SELECT * FROM jobs WHERE id=?', (request_id,)).fetchone()
        if job:
            if job['state'] == 'done':
                return {'task_id': request_id, 'slot': job['slot'], 'result': job['result']}
            raise backend.Unavailable('job_' + job['state'])
        if slot is not None:
            row = db.execute('SELECT * FROM slots WHERE slot=?', (slot,)).fetchone()
            if not row or row['archived']:
                raise backend.Unavailable('slot_unavailable')
            if db.execute("SELECT 1 FROM jobs WHERE slot=? AND state='running'", (slot,)).fetchone():
                raise backend.Unavailable('slot_busy')
        model = model or (row['model'] if slot is not None else DEFAULT_MODEL)
        effort = effort or (row['effort'] if slot is not None else DEFAULT_EFFORT)
        if effort not in EFFORTS or model not in MODELS:
            raise backend.Unavailable('unknown_effort')
        db.execute("INSERT INTO jobs(id,slot,state,started) VALUES (?,?,'running',?)", (request_id, slot, time.time()))
    client = client or Client()
    try:
        if slot is None:
            thread = client.create(MODELS[model], developer)
            slot = 'w' + secrets.token_hex(6)
            with closing(_db(store)) as db, db:
                db.execute('INSERT INTO slots VALUES (?,?,?,?,?,?,NULL)', (slot, thread, model, effort, time.time(), time.time()))
                db.execute('UPDATE jobs SET slot=? WHERE id=?', (slot, request_id))
        else:
            thread = row['thread']
        result = client.ask(thread, prompt, MODELS[model], effort)
    except BaseException as exc:
        with closing(_db(store)) as db, db:
            db.execute("UPDATE jobs SET state='failed',finished=? WHERE id=?", (time.time(), request_id))
        if isinstance(exc, backend.Unavailable):
            raise
        raise backend.Unavailable('provider_unavailable') from None
    with closing(_db(store)) as db, db:
        db.execute("UPDATE jobs SET state='done',result=?,finished=? WHERE id=?", (result, time.time(), request_id))
        db.execute('UPDATE slots SET used=? WHERE slot=?', (time.time(), slot))
    return {'task_id': request_id, 'slot': slot, 'result': result}


def release(slot, *, client=None, store=None):
    store = Path(store or STORE)
    with closing(_db(store)) as db:
        row = db.execute('SELECT * FROM slots WHERE slot=?', (slot,)).fetchone()
    if not row or row['archived']:
        raise backend.Unavailable('slot_unavailable')
    (client or Client()).archive(row['thread'])
    with closing(_db(store)) as db, db:
        db.execute('UPDATE slots SET archived=? WHERE slot=?', (time.time(), slot))

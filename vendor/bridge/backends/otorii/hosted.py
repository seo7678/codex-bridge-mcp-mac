"""Hosted Dot workers without the main Dot: Prewarm a history-free, Dot-labelled thread and talk to it directly.

Wire matches ToolKit dot_bridge 6325131 (prewarm_orbit + Resume/AddUserMessage). Verified on the real
account 2026-12-17: Prewarm -> READY, Fork, 2+2/3+3/4+4 with context, developer instructions, Sol and
Astra models, and a 5-minute idle follow-up with context intact. Codex quota was 0 during the run.

A slot is a local handle for one hosted thread. A job without a slot creates a new worker; a job with a
slot continues that worker's conversation. Text and inline image input, text output; no tools by default.
"""
from __future__ import annotations

import base64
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

from . import backend, direct, fork, login

HOST = 'codex-cloud-backend.chatgpt.com'
PREFIX = '/oaiproto.codex_app_server_backend.ThreadService/'
HEADERS = {'X-OpenAI-Product-Sku': 'codex', 'originator': 'Codex Desktop',
           'User-Agent': 'Codex Desktop/26.1209.2770.0 (Windows; x86_64)',
           'Content-Type': 'application/json', 'Accept': 'application/json', 'Accept-Encoding': 'identity'}
MODELS = {'sol': 'gpt-6.2-sol', 'astra': 'gpt-6.3-astra', 'astra-6.3': 'gpt-6.3-astra',
          'astra-6.2': 'gpt-6.2-astra', 'astra-6': 'gpt-6-astra'}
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


def _image_value(source):
    if (not isinstance(source, dict) or source.keys() != {'type', 'media_type', 'data'}
            or source['type'] != 'base64' or source['media_type'] not in
            ('image/png', 'image/jpeg', 'image/webp', 'image/gif')):
        raise backend.Unavailable('invalid_prompt')
    data = source['data']
    if not isinstance(data, str) or not data:
        raise backend.Unavailable('invalid_prompt')
    try:
        raw = base64.b64decode(data, validate=True)
    except ValueError:
        raise backend.Unavailable('invalid_prompt') from None
    if base64.b64encode(raw).decode('ascii') != data:
        raise backend.Unavailable('invalid_prompt')
    url = 'data:%s;base64,%s' % (source['media_type'], data)
    return {'image': {'image': {'url': url, 'detail': 'IMAGE_DETAIL_AUTO'}}}


class UserInput:
    """Prepare AddUserMessage once, before creating or resuming a remote thread."""
    def __init__(self, prompt):
        if isinstance(prompt, str):
            self.values = [{'text': {'text': prompt}}]
            return
        if not isinstance(prompt, list):
            raise backend.Unavailable('invalid_prompt')
        self.values = []
        texts = []

        def flush():
            if texts:
                self.values.append({'text': {'text': '\n\n'.join(texts)}})
                texts.clear()

        for block in prompt:
            if not isinstance(block, dict):
                raise backend.Unavailable('invalid_prompt')
            if block.keys() == {'type', 'text'} and block['type'] == 'text' and isinstance(block['text'], str):
                if block['text']:
                    texts.append(block['text'])
            elif block.keys() == {'type', 'source'} and block['type'] == 'image':
                flush()
                self.values.append(_image_value(block['source']))
            else:
                raise backend.Unavailable('invalid_prompt')
        flush()
        if not self.values:
            raise backend.Unavailable('invalid_prompt')


def check_thread_id(thread):
    # Same opaque ID grammar as the other ThreadService client, no network lookup.
    try:
        return fork._id(thread)
    except backend.Unavailable:
        raise backend.Unavailable('invalid_thread_id') from None


class Client:
    def __init__(self, authorize=None, transport=None, *, image_tool=None):
        self.authorize = authorize or login.authorize()
        self.transport = transport or self._https
        self.image_tool = image_tool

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

    def _headers(self):
        auth, account = self.authorize()
        return dict(HEADERS, Authorization=auth, **{'ChatGPT-Account-Id': account})

    def rpc(self, method, request, timeout=60):
        headers = self._headers()
        status, raw = self.transport(json.dumps({'method': PREFIX + method, 'request': request}).encode(),
                                     headers, timeout)
        if len(raw) > _MAX_BODY:
            raise backend.Unavailable('dot_response_too_large')
        if status != 200:
            raise backend.Unavailable(f'{method.lower()}_http_{status}')
        try:
            data = json.loads(raw) if self.image_tool is None else self.image_tool.decode(raw)
        except (ValueError, RecursionError):
            raise backend.Unavailable(f'{method.lower()}_invalid_json') from None
        if not isinstance(data, dict) or 'error' in data:
            raise backend.Unavailable(f'{method.lower()}_rejected')
        inner = data.get('response', data)
        if not isinstance(inner, dict) or inner.get('error') is not None:
            raise backend.Unavailable(f'{method.lower()}_rejected')
        if self.image_tool is not None:
            if any(obj.get('code') not in (None, 0, 'OK') or obj.get('success', True) is not True
                   for obj in (data, inner)):
                raise backend.Unavailable(f'{method.lower()}_rejected')
            # An envelope must not introduce a second set of identities.
            if inner is not data and data.keys() & {'thread', 'threadId', 'thread_id', 'turn', 'turnId', 'turn_id',
                                                    'clientUserMessageId', 'client_user_message_id', 'requestId', 'request_id'}:
                raise backend.Unavailable('identity_mismatch')
        if 'threadId' in request:
            thread = request['threadId']
            fork._scope(inner, thread, request.get('turnId'), request.get('clientUserMessageId'))
            if 'thread' in inner and _id(inner, 'thread') != thread:
                raise backend.Unavailable('identity_mismatch')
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
        if self.image_tool is not None:
            req['dynamicTools'] = {'values': [self.image_tool.spec()]}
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

    def _submit(self, request, deadline):
        added = self._turn_rpc('AddUserMessage', request, deadline)
        outcome = added.get('admissionOutcome', '')
        if not isinstance(outcome, str) or (outcome and not outcome.endswith(('_STARTED', '_QUEUED', '_STEERED'))):
            raise backend.Unavailable('turn_refused')
        turn = _id(added, 'turn')
        thread, message_id = request['threadId'], request['clientUserMessageId']
        fork._scope(added.get('turn', {}), thread, turn, message_id)
        if self.image_tool is not None:
            # A steer can target an older turn. Only bind the tool to a new, admitted turn.
            if outcome != fork._STARTED:
                raise backend.Unavailable('turn_refused')
            fork._scope(added, thread, turn, message_id)
            fork._scope(added.get('thread', {}), thread, turn, message_id)
        return turn

    def ask(self, thread, text, model, effort, timeout=900):
        """One user turn. Returns the final agent message text of that turn."""
        deadline = time.monotonic() + timeout
        check_thread_id(thread)
        prepared = text if isinstance(text, UserInput) else UserInput(text)
        self._turn_rpc('Resume', {'threadId': thread, 'wait': True, 'sharedAccess': False}, deadline)
        message_id = str(uuid.uuid4())
        request = {'threadId': thread, 'clientUserMessageId': message_id, 'model': model, 'effort': effort,
                   'input': {'values': prepared.values}}
        if self.image_tool is None:
            turn = self._submit(request, deadline)
        else:
            turn = self.image_tool.run(self, request, deadline)
        while True:
            time.sleep(min(1.5, _remaining(deadline)))
            page = self._turn_rpc('ListTurns', {'threadId': thread, 'limit': 100}, deadline)
            rows = _rows(page, thread)
            mine = [r for r in rows if r.get('id') == turn]
            if len(mine) > 1:
                raise backend.Unavailable('incomplete_answer')
            if mine:
                fork._scope(mine[0], thread, turn, message_id)
            status = mine[0].get('status') if mine else None
            if status not in RUNNING:
                break
        if status not in ('TURN_STATUS_COMPLETED', 'COMPLETED'):
            raise backend.Unavailable('turn_' + str(status).lower().replace('turn_status_', ''))
        answer = None
        request = {'threadId': thread, 'turnId': turn, 'limit': 200}
        for _ in range(5):
            page = self._turn_rpc('ListItems', request, deadline)
            for row in _rows(page, thread, turn, message_id):
                item = row.get('item', row)
                if 'item' in row:
                    fork._scope(item, thread, turn, message_id)
                    if 'agentMessage' in row:
                        raise backend.Unavailable('incomplete_answer')
                if 'agentMessage' in item:
                    if 'userMessage' in item or 'reasoning' in item:
                        raise backend.Unavailable('incomplete_answer')
                    message = item['agentMessage']
                    fork._scope(message, thread, turn, message_id)
                    # Keep the last agent text, never a draft in place of a malformed final message.
                    answer = message.get('text')
                    if not isinstance(answer, str) or not answer.strip():
                        raise backend.Unavailable('empty_answer')
            cursor = page['data'].get('nextCursor', '')
            if not isinstance(cursor, str):
                raise backend.Unavailable('incomplete_answer')
            if not cursor:
                break
            request = dict(request, cursor=cursor)
        else:
            raise backend.Unavailable('incomplete_answer')
        if answer is None:
            raise backend.Unavailable('empty_answer')
        return answer

    def archive(self, thread, timeout=10):
        self.rpc('ArchiveThread', {'threadId': check_thread_id(thread)}, timeout=timeout)


def _rows(page, thread, turn=None, message_id=None):
    data = page.get('data')
    fork._scope(data, thread, turn, message_id)
    rows = data.get('values', [])
    if not isinstance(rows, list):
        raise backend.Unavailable('incomplete_answer')
    for row in rows:
        fork._scope(row, thread, turn, message_id)
    return rows


def _id(reply, kind):
    try:
        return fork._identity(reply, kind)
    except backend.Unavailable:
        raise backend.Unavailable(f'no_{kind}_id') from None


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

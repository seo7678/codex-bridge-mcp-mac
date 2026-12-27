"""Local controller for bounded Dot worker experiments. No dependency on the assistant desk."""
from __future__ import annotations

import hashlib
import json
import math
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

if __package__:
    from . import textjobs
else:
    import textjobs

Rejected = textjobs.Rejected
SLOTS = ('A', 'B')
ROUNDS = 3


def mode(db):
    return dict(db.execute('SELECT * FROM trial').fetchone()).get('mode', 'sum')


def enqueue(path, slot, prompt, *, final=False):
    if slot not in SLOTS or not prompt.strip() or len(prompt) > textjobs.MAX_TEXT:
        raise Rejected('select A or B and supply 1..4096 characters on stdin')
    with transaction(path) as db:
        now = time.time()
        if mode(db) != 'text' or state(db, now) != 'active':
            raise Rejected('requires an active manual text trial')
        if db.execute('SELECT terminal FROM workers WHERE slot=?', (slot,)).fetchone()[0]:
            raise Rejected('slot closed')
        return textjobs.issue(db, slot, prompt, now, final=final)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def create(path: Path, lifetime: int | None = None, *, kind='sum', size=2) -> dict:
    if kind not in ('sum', 'idle', 'text', 'poll', 'pool'):
        raise Rejected('invalid trial mode')
    # A private conversation gets exactly one invitation. Other modes use A/B.
    if type(size) is not int or size not in (1, 2, 4, 6) or (size != 2 and kind != 'pool'):
        raise Rejected('only pool supports 1, 4 or 6 slots')
    if lifetime is None:
        lifetime = {'idle': 7200, 'pool': 5400}.get(kind, 1800)
    if not 1 <= lifetime <= {'idle': 7200, 'pool': 5400}.get(kind, 3600):
        raise Rejected('invalid lifetime')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=False)  # never overwrite another run
    invites = {slot: secrets.token_hex(16) for slot in 'ABCDEF'[:size]}
    expires = time.time() + lifetime
    with closing(sqlite3.connect(path)) as db, db:
        if kind == 'pool':
            db.execute('PRAGMA journal_mode=WAL')
        db.executescript('''
            CREATE TABLE trial (expires REAL NOT NULL, stopped INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE workers (slot TEXT PRIMARY KEY, invite TEXT UNIQUE NOT NULL,
                                  session TEXT UNIQUE, registered REAL, last_seen REAL);
            CREATE TABLE tasks (slot TEXT NOT NULL, seq INTEGER NOT NULL, task_id TEXT UNIQUE NOT NULL,
                                numbers TEXT NOT NULL, issued REAL NOT NULL, collected REAL,
                                answer INTEGER, accepted REAL, PRIMARY KEY(slot, seq));
        ''')
        if kind != 'sum':
            db.executescript('ALTER TABLE trial ADD COLUMN mode TEXT;' + textjobs.SCHEMA)
            db.execute('INSERT INTO trial(expires,mode) VALUES (?,?)', (expires, kind))
        else:
            db.execute('INSERT INTO trial(expires) VALUES (?)', (expires,))
        if kind == 'pool':
            db.executescript('''
                ALTER TABLE trial ADD COLUMN phase TEXT DEFAULT 'open';
                ALTER TABLE trial ADD COLUMN phase_at REAL DEFAULT 0;
                ALTER TABLE jobs ADD COLUMN batch TEXT;
                ALTER TABLE jobs ADD COLUMN expires REAL;
                ALTER TABLE jobs ADD COLUMN request_key TEXT;
                CREATE UNIQUE INDEX by_request ON jobs(request_key);
                ALTER TABLE jobs ADD COLUMN attempts INTEGER DEFAULT 0;
                ALTER TABLE jobs ADD COLUMN evaluating INTEGER DEFAULT 0;
                ALTER TABLE jobs ADD COLUMN tests INTEGER;
                ALTER TABLE jobs ADD COLUMN failed TEXT;
                CREATE INDEX slot_calls ON calls(slot,method,started);
            ''')
        db.executemany('INSERT INTO workers(slot, invite) VALUES (?, ?)',
                       [(slot, digest(ticket)) for slot, ticket in invites.items()])
    return {'expires': expires, 'invites': invites}


class LeaseExpired(Rejected):
    """A guarded write ran in time, but its transaction outlived the lease."""


@contextmanager
def transaction(path: Path):
    # A tunnel may spawn a fresh stdio process per connection. No state lives in the pipe.
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=3000')
        # BEGIN IMMEDIATE serializes writers, not time. Check the original
        # deadline inside the SQL statement and again before committing, even
        # if a trigger has already replaced that deadline in the database.
        commit_by = None

        def lease_live(deadline):
            nonlocal commit_by
            if not isinstance(deadline, (float, int)) or not math.isfinite(deadline) or time.time() >= deadline:
                return False
            commit_by = deadline if commit_by is None else min(commit_by, deadline)
            return True

        db.create_function('wall_now', 0, lambda: time.time())
        db.create_function('lease_live', 1, lease_live)
        db.execute('BEGIN IMMEDIATE')
        yield db
        if commit_by is not None and time.time() >= commit_by:
            raise LeaseExpired('lease expired before commit')


def state(db, now):
    trial = db.execute('SELECT * FROM trial').fetchone()
    if trial['stopped']:
        return 'stopped'
    if 'mode' in trial.keys():
        outcomes = [row[0] for row in db.execute('SELECT terminal FROM workers')]
        if all(outcomes):
            return 'complete' if set(outcomes) == {'complete'} else 'incomplete'
        return 'expired' if now >= trial['expires'] else 'active'
    count = db.execute('SELECT count(*) FROM tasks WHERE accepted IS NOT NULL').fetchone()[0]
    if count == len(SLOTS) * ROUNDS:
        return 'complete'
    return 'expired' if now >= trial['expires'] else 'active'


def advance(path: Path) -> str:
    """Only the local controller can issue work. Each slot advances independently."""
    with transaction(path) as db:
        now = time.time()
        phase = state(db, now)
        if phase != 'active':
            return phase
        kind = mode(db)
        if kind != 'sum':
            if kind in ('idle', 'poll'):
                textjobs.advance(db, now, kind)
            return phase
        for worker in db.execute('SELECT slot FROM workers WHERE registered IS NOT NULL'):
            slot = worker['slot']
            last = db.execute('SELECT seq, accepted FROM tasks WHERE slot=? ORDER BY seq DESC LIMIT 1',
                              (slot,)).fetchone()
            if last and (last['accepted'] is None or last['seq'] == ROUNDS):
                continue
            seq = last['seq'] + 1 if last else 1
            values = [secrets.randbelow(90) + 10 for _ in range(5)]
            db.execute('INSERT INTO tasks(slot,seq,task_id,numbers,issued) VALUES (?,?,?,?,?)',
                       (slot, seq, secrets.token_hex(8), json.dumps(values), now))
        return phase


def status(path: Path, *, stop=False) -> dict:
    with transaction(path) as db:
        if stop and state(db, time.time()) == 'active':
            db.execute('UPDATE trial SET stopped=1')
        kind = mode(db)
        if kind != 'sum':
            return {'mode': kind, 'state': state(db, time.time()),
                    'expires': db.execute('SELECT expires FROM trial').fetchone()[0], **textjobs.report(db)}
        tasks = [dict(r) for r in db.execute('SELECT * FROM tasks ORDER BY issued,slot')]
        for task in tasks:
            task['numbers'] = json.loads(task['numbers'])
        return {'state': state(db, time.time()),
                'expires': db.execute('SELECT expires FROM trial').fetchone()[0],
                'workers': [dict(r) for r in db.execute('SELECT slot,registered,last_seen FROM workers ORDER BY slot')],
                'tasks': tasks}


def _poll(path, args, cancel):
    """One durable audit row per remote request, never one per local database check."""
    with transaction(path) as db:
        kind = mode(db)
        if kind not in ('poll', 'pool'):
            return None
        now = time.time()
        session = digest(args['token'])
        worker = db.execute('SELECT * FROM workers WHERE session=?', (session,)).fetchone()
        if not worker:
            raise Rejected('invalid worker token')
        slot = worker['slot']
        if state(db, now) in ('expired', 'stopped'):
            raise Rejected('trial closed')
        if worker['terminal']:
            return {'slot': slot, 'done': True, 'reason': worker['terminal']}
        busy = db.execute("SELECT started FROM calls WHERE slot=? AND outcome='waiting'", (slot,)).fetchone()
        if busy:
            limit = _pool().wait_limit(db, busy['started']) if kind == 'pool' else textjobs.POLL_SECONDS
            if now - busy['started'] < limit + 5:
                raise Rejected('only one open wait per slot')
            db.execute("UPDATE calls SET outcome='abandoned',finished=? WHERE slot=? AND outcome='waiting'", (now, slot))
        seconds = textjobs.POLL_SECONDS
        if kind == 'pool':
            phase, since = db.execute('SELECT phase,phase_at FROM trial').fetchone()
            # 12-17: an idle open pool keeps its worker for the whole lease (was 30 waits, ~7.5 min).
            budget = {'open': 1_000_000, 'hold': 50, 'resume': 12}.get(phase, 12)
            if phase == 'open':
                seconds = _pool().OPEN_WAIT
                accepted = db.execute('SELECT max(accepted) FROM jobs WHERE slot=?', (slot,)).fetchone()[0]
                since = max(since, accepted or worker['registered'])
        else:
            baseline = db.execute('SELECT accepted FROM jobs WHERE slot=? AND seq=1', (slot,)).fetchone()
            since = baseline['accepted'] if baseline else None
            budget = textjobs.POLL_LIMIT if since else 2
        began = time.monotonic()
        deadline = began + seconds
        used = db.execute("SELECT count(*) FROM calls WHERE slot=? AND method='wait_task' AND started>=?",
                          (slot, since or 0)).fetchone()[0]
        if used >= budget:
            raise Rejected('wait budget exhausted')
        request = db.execute("INSERT INTO calls(slot,method,started,finished,outcome) VALUES(?, 'wait_task', ?, ?, 'waiting')",
                             (slot, now, now)).lastrowid
    while True:
        with transaction(path) as db:
            # A successor can take over while this transport sleeps outside
            # SQLite. Check ownership under the same write lock as pickup.
            owns_wait = db.execute('''SELECT 1 FROM calls c JOIN workers w USING(slot)
                WHERE c.id=? AND c.slot=? AND c.method='wait_task' AND c.outcome='waiting'
                AND w.session=?''', (request, slot, session)).fetchone()
            if not owns_wait:
                return {'slot': slot, 'done': True, 'reason': 'abandoned'}
            now = time.time()
            trial = db.execute('SELECT * FROM trial').fetchone()
            if trial['stopped'] or now >= trial['expires'] or (cancel and cancel.is_set()):
                reply = {'slot': slot, 'done': True, 'reason': 'cancelled' if cancel and cancel.is_set() else 'closed'}
            else:
                if kind == 'pool':
                    _pool().expire_jobs(db, now)
                reply = textjobs.dispatch(db, slot, 'wait_task', args, now, kind)
            remaining = deadline - time.monotonic()
            # The tunnel can serialize different slots. Yield a bystander's wait when a
            # queued pickup or answer needs the shared pipe, but don't burn its whole budget.
            if (kind == 'pool' and reply.get('pending') and remaining > 0 and used < budget // 2
                    and trial['phase'] == phase):
                delay = None
                if phase in ('handoff', 'relay_child') and slot == 'A':
                    # The invited child cannot even register behind A's long wait on a
                    # serialized tunnel. Leave the second half of A's poll budget intact.
                    delay = 1.0
                elif phase == 'relay_child':  # 12-17: early empty replies in open/resume made idle workers quit
                    other = db.execute('''SELECT min(collected IS NOT NULL) FROM jobs
                        WHERE slot<>? AND failed IS NULL AND accepted IS NULL''', (slot,)).fetchone()[0]
                    if other is not None:
                        delay = 0.6 if other else 0.15
                if delay is not None and time.monotonic() - began >= delay:
                    reply['yielded'] = True
                    remaining = 0
            if not reply.get('pending') or remaining <= 0:
                if reply.get('pending'):
                    left = budget - used - 1
                    if not left:
                        db.execute("UPDATE workers SET terminal='poll_limit' WHERE slot=?", (slot,))
                        reply = {'slot': slot, 'done': True, 'reason': 'poll_limit'}
                    else:
                        # 12-17: "once" made hosted workers stop after a single renewal (idle death ~30 s).
                        reply.update(remaining_calls=left, instruction='No task yet. Call wait_task again now with the '
                                     'same token, and keep renewing on every pending reply until done.')
                outcome = 'collected' if 'task_id' in reply else reply.get('reason', 'pending')
                if reply.get('yielded'):
                    outcome = 'yielded'
                finished = db.execute("UPDATE calls SET finished=?,outcome=? WHERE id=? AND outcome='waiting'",
                                      (now, outcome, request))
                if finished.rowcount != 1:
                    raise Rejected('wait no longer active')  # roll back pickup as well
                db.execute('UPDATE workers SET last_seen=? WHERE slot=?', (now, slot))
                return reply
        time.sleep(min(0.2, remaining))  # release SQLite before waiting; both slots share the same file


def _pool():
    if __package__:
        from . import pool
    else:
        import pool
    return pool


def call(path: Path, name: str, args: dict, cancel=None) -> dict:
    """Called only with schema-checked arguments. A slot is derived from a capability, never a label."""
    if name == 'submit_text':
        with transaction(path) as db:
            pooled = mode(db) == 'pool'
        if pooled:
            return _pool().submit(path, args)
    if name == 'wait_task':
        reply = _poll(path, args, cancel)
        if reply is not None:
            return reply
    with transaction(path) as db:
        now = time.time()
        trial = db.execute('SELECT expires, stopped FROM trial').fetchone()
        if trial['stopped'] or now >= trial['expires']:
            raise Rejected('trial closed')
        if name == 'register':
            # Identical retries recover a lost response; a second claimant cannot rebind a slot.
            invite = args['invite']
            token = digest(invite + ':' + args['claim'])
            worker = db.execute('SELECT * FROM workers WHERE invite=?', (digest(invite),)).fetchone()
            if not worker or worker['session'] not in (None, digest(token)):
                raise Rejected('invalid or already claimed invitation')
            db.execute('UPDATE workers SET session=?, registered=coalesce(registered,?), last_seen=? WHERE slot=?',
                       (digest(token), now, now, worker['slot']))
            kind = mode(db)
            if kind != 'sum':
                textjobs.record(db, worker['slot'], name, now, 'retry' if worker['session'] else 'registered')
                return {'slot': worker['slot'], 'token': token, 'mode': kind, 'reply_with': 'submit_text',
                        'rounds': 1 + len(textjobs.gaps(kind)) if kind in ('idle', 'poll') else None}
            return {'slot': worker['slot'], 'token': token, 'rounds': ROUNDS}

        worker = db.execute('SELECT slot FROM workers WHERE session=?', (digest(args['token']),)).fetchone()
        if not worker:
            raise Rejected('invalid worker token')
        slot = worker['slot']
        db.execute('UPDATE workers SET last_seen=? WHERE slot=?', (now, slot))
        kind = mode(db)
        if kind != 'sum':
            try:
                reply = textjobs.dispatch(db, slot, name, args, now, kind)
            except Rejected:
                # Record authenticated failures too: an early failed call breaks broker silence.
                textjobs.record(db, slot, name, now, 'rejected')
                db.commit()
                raise
            outcome = next((k for k in ('duplicate', 'pending', 'accepted', 'task_id', 'done') if reply.get(k)), 'ok')
            textjobs.record(db, slot, name, now, 'collected' if outcome == 'task_id' else outcome)
            return reply
        if name not in ('submit_result', 'wait_task', 'heartbeat'):
            raise Rejected('not available for sum trials')
        if name == 'submit_result':
            task = db.execute('SELECT * FROM tasks WHERE slot=? AND task_id=? AND collected IS NOT NULL',
                              (slot, args['task_id'])).fetchone()
            if not task:
                raise Rejected('unknown or uncollected task')
            if args['answer'] != sum(json.loads(task['numbers'])):
                raise Rejected('incorrect answer')
            if task['accepted'] is None:
                db.execute('UPDATE tasks SET answer=?, accepted=? WHERE task_id=?',
                           (args['answer'], now, task['task_id']))
            return {'slot': slot, 'round': task['seq'], 'accepted': True,
                    'duplicate': task['accepted'] is not None, 'done': task['seq'] == ROUNDS}

        completed = db.execute('SELECT count(*) FROM tasks WHERE slot=? AND accepted IS NOT NULL', (slot,)).fetchone()[0]
        progress = {'slot': slot, 'completed': completed, 'done': completed == ROUNDS}
        if name == 'heartbeat' or progress['done']:
            return progress
        task = db.execute('SELECT * FROM tasks WHERE slot=? AND accepted IS NULL', (slot,)).fetchone()
        if not task:
            return {**progress, 'pending': True}
        db.execute('UPDATE tasks SET collected=coalesce(collected,?) WHERE task_id=?', (now, task['task_id']))
        return {**progress, 'round': task['seq'], 'task_id': task['task_id'],
                'operation': 'sum', 'values': json.loads(task['numbers'])}

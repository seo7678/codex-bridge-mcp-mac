"""Local text dispatch and an optional, time-gated, synthetic residency probe."""
from __future__ import annotations

import math
import secrets
import time
from datetime import datetime, timezone


class Rejected(Exception):
    """Safe to return to a worker. Never include credentials or arbitrary input."""


GAPS = (300, 900, 1800)
POLL_GAPS = (300,)
# Two back-to-back 60s waits left no margin within the hosted tunnel deadline.
POLL_SECONDS = 45
POLL_LIMIT = 7  # post-baseline calls per slot, including delivery of the second job
INVITATIONS = ('A_delegate', 'relay_invite')
ONE_SHOT = INVITATIONS + ('release_A',)
PRIVATE_CONTROL = ONE_SHOT + ('relay_challenge', 'standby_check')


def gaps(kind):
    return POLL_GAPS if kind == 'poll' else GAPS
MAX_TEXT = 4096
SCHEMA = '''
    CREATE TABLE jobs (slot TEXT NOT NULL, seq INTEGER NOT NULL, task_id TEXT UNIQUE NOT NULL,
                       prompt TEXT NOT NULL, expected TEXT, due REAL NOT NULL, issued REAL NOT NULL,
                       collected REAL, result TEXT, accepted REAL, final INTEGER NOT NULL,
                       PRIMARY KEY(slot,seq));
    CREATE TABLE calls (id INTEGER PRIMARY KEY, slot TEXT NOT NULL, method TEXT NOT NULL,
                        started REAL NOT NULL, finished REAL NOT NULL, outcome TEXT NOT NULL);
    ALTER TABLE workers ADD COLUMN terminal TEXT;
'''


def issue(db, slot, prompt, now, *, final=False, expected=None, due=None):
    last = db.execute('SELECT * FROM jobs WHERE slot=? ORDER BY seq DESC LIMIT 1', (slot,)).fetchone()
    if last and (last['final'] or last['accepted'] is None):
        raise Rejected('slot finished or still busy')
    seq = last['seq'] + 1 if last else 1
    task_id = secrets.token_hex(8)
    db.execute('INSERT INTO jobs(slot,seq,task_id,prompt,expected,due,issued,final) VALUES(?,?,?,?,?,?,?,?)',
               (slot, seq, task_id, prompt, expected, now if due is None else due, now, int(final)))
    return {'slot': slot, 'round': seq, 'task_id': task_id}


def challenge(slot):
    # Nothing is generated or disclosed before a slot's deadline. No workspace content is used.
    tag = secrets.token_hex(6)
    if slot == 'A':
        words = [secrets.choice(pair) for pair in (('lime', 'pear'), ('kiwi', 'plum'), ('fig', 'date'))]
        return (f'Format these words in reverse order, uppercase and joined with /: {", ".join(words)}. '
                f'Prefix the line with {tag}: and return just that line, no spaces.',
                tag + ':' + '/'.join(reversed(words)).upper())
    items = ['blue', 'amber', 'teal']
    secrets.SystemRandom().shuffle(items)
    return (f'Extract the color at priority 1: 3={items[0]}, 1={items[1]}, 2={items[2]}. '
            f'Return exactly {tag}:color, replacing color with that lowercase name.', tag + ':' + items[1])


def advance(db, now, kind):
    delays = gaps(kind)
    for worker in db.execute('SELECT * FROM workers WHERE registered IS NOT NULL AND terminal IS NULL'):
        slot = worker['slot']
        last = db.execute('SELECT * FROM jobs WHERE slot=? ORDER BY seq DESC LIMIT 1', (slot,)).fetchone()
        if last and (last['final'] or last['accepted'] is None):
            continue
        due = last['accepted'] + delays[last['seq'] - 1] if last else worker['registered']
        if now >= due:
            prompt, expected = challenge(slot)
            issue(db, slot, prompt, now, final=bool(last and last['seq'] == len(delays)), expected=expected, due=due)


def wake(job, now, kind):
    if kind == 'pool' or job['expected'] is None or job['final']:
        return {}
    if kind == 'poll':
        return {'poll_seconds': POLL_SECONDS, 'max_calls': POLL_LIMIT,
                'instruction': 'Call wait_task immediately; on pending renew it until done or told to stop. No timer.'}
    due = job['accepted'] + GAPS[job['seq'] - 1]
    return {'resume_after_seconds': max(0, math.ceil(due-now)),
            'due_utc': datetime.fromtimestamp(due, timezone.utc).isoformat(),
            'instruction': 'Use your own one-shot wake, then wait_task once. No polling. If unavailable call retire.'}


def dispatch(db, slot, method, args, now, kind):
    worker = db.execute('SELECT terminal FROM workers WHERE slot=?', (slot,)).fetchone()
    last = db.execute('SELECT * FROM jobs WHERE slot=? ORDER BY seq DESC LIMIT 1', (slot,)).fetchone()
    if method == 'submit_text':
        job = db.execute('SELECT * FROM jobs WHERE slot=? AND task_id=? AND collected IS NOT NULL',
                         (slot, args['task_id'])).fetchone()
        if not job:
            raise Rejected('unknown or uncollected job')
        result = args['result']
        if not result.strip() or (job['expected'] is not None and job['expected'] != result):
            raise Rejected('empty or incorrect result')
        duplicate = job['accepted'] is not None
        if duplicate and job['result'] != result:
            raise Rejected('conflicting replay')
        if not duplicate:
            if worker['terminal']:
                raise Rejected('slot closed')
            db.execute('UPDATE jobs SET accepted=?, result=? WHERE task_id=?', (now, result, job['task_id']))
            if job['final']:
                db.execute("UPDATE workers SET terminal='complete' WHERE slot=?", (slot,))
        reply = {'slot': slot, 'round': job['seq'], 'accepted': True, 'duplicate': duplicate,
                 'done': bool(job['final'] or worker['terminal'])}
        if not reply['done'] and job['seq'] == last['seq']:
            reply.update(wake({**job, 'accepted': job['accepted'] or now}, now, kind))
        return reply
    if method == 'retire' and not worker['terminal']:
        db.execute('UPDATE workers SET terminal=? WHERE slot=?', (args['reason'], slot))
        if kind == 'pool':
            db.execute('UPDATE jobs SET failed=? WHERE slot=? AND accepted IS NULL AND failed IS NULL',
                       (args['reason'], slot))
        return {'slot': slot, 'done': True, 'reason': args['reason']}
    if worker['terminal'] or method == 'heartbeat':
        return {'slot': slot, 'done': bool(worker['terminal']), 'reason': worker['terminal']}
    if method != 'wait_task':
        raise Rejected('use submit_text for text jobs')
    if not last or last['accepted'] is not None:
        return {'slot': slot, 'pending': True, **(wake(last, now, kind) if last else {})}
    if kind == 'pool' and 'failed' in last.keys() and last['failed'] is not None:
        return {'slot': slot, 'pending': True}  # a timed-out job is closed, not redelivered; keep waiting
    if kind == 'pool' and last['batch'] in ONE_SHOT:
        # Actions, unlike ordinary text, cannot be repeated after a lost reply.
        invitation = last['batch'] in INVITATIONS
        if last['collected'] is not None:
            reason = 'invitation_already_delivered' if invitation else 'release_already_delivered'
            return {'slot': slot, 'done': True, 'reason': reason}
        marker = '[revoked trial invitation]' if invitation else '[consumed release]'
        db.execute('UPDATE jobs SET collected=?,prompt=? WHERE task_id=?', (now, marker, last['task_id']))
    else:
        db.execute('UPDATE jobs SET collected=coalesce(collected,?) WHERE task_id=?', (now, last['task_id']))
    tree = kind == 'pool' and last['batch'] == 'worktree'
    return {'slot': slot, 'round': last['seq'], 'task_id': last['task_id'],
            'operation': 'workspace' if tree else 'text', 'prompt': last['prompt'],
            'reply_with': 'workspace' if tree else 'submit_text', 'final': bool(last['final'])}


def record(db, slot, method, started, outcome):
    db.execute('INSERT INTO calls(slot,method,started,finished,outcome) VALUES(?,?,?,?,?)',
               (slot, method, started, time.time(), outcome))


def report(db):
    workers = [dict(w) for w in db.execute('SELECT slot,registered,last_seen,terminal FROM workers ORDER BY slot')]
    calls = [dict(c) for c in db.execute('SELECT * FROM calls ORDER BY id')]
    jobs = [dict(j) for j in db.execute('SELECT * FROM jobs ORDER BY slot,seq')]
    previous = {}
    for job in jobs:
        slot = job['slot']
        expected = job.pop('expected')
        job['verified'] = None if expected is None or job['accepted'] is None else job['result'] == expected
        if job.get('batch') in PRIVATE_CONTROL:
            # Status and stop must not disclose control payloads or echoed credentials.
            job['prompt'] = '[private invitation]' if job['batch'] in INVITATIONS else '[private control]'
            if job['result'] is not None:
                job['result'] = '[private reply]'
        if slot in previous and expected is not None:
            start = previous[slot]
            intervening = [c for c in calls if c['slot'] == slot and start < c['started'] < job['due']]
            job['early_calls'] = len(intervening)
            if job['collected'] is not None:
                job['gap_s'] = round(job['collected'] - start, 3)
                job['late_s'] = round(job['collected'] - job['due'], 3)
                job['quiet_resume'] = not intervening and job['collected'] >= job['due']
        previous[slot] = job['accepted']
    return {'workers': workers, 'tasks': jobs, 'calls': calls}

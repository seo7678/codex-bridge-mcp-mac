"""Local-only dispatch to authenticated, recently waiting Dot slots. No model fallback."""
from __future__ import annotations

import argparse
import json
import math
import secrets
import sqlite3
import sys
import time
from pathlib import Path

if __package__:
    from . import broker, textjobs
else:
    import broker, textjobs

FRESH = 100


def lab():
    if __package__:
        from . import sql_lab
    else:
        import sql_lab
    return sql_lab


def workspace(path):
    return path.with_name(path.name + '.workspaces')


def expire_jobs(db, now):
    # A late worker must not pick up another caller's job after an uncertain completion.
    # 12-17: close only the late job. Ending the worker too made every slow answer kill a live channel.
    db.execute("UPDATE jobs SET failed='timeout' WHERE accepted IS NULL AND failed IS NULL AND expires<=?", (now,))


def check(db, now, *, observe=False):
    if broker.mode(db) != 'pool' or broker.state(db, now) != 'active':
        raise RuntimeError('no active worker pool')
    # Observing a wait is safe, taking over a private controller is not.
    if db.execute('SELECT phase FROM trial').fetchone()[0] not in ('open', 'hold', 'resume'):
        if observe:
            return
        raise NoWorker('reserved')
    expire_jobs(db, now)


OPEN_WAIT = 45  # 12-17: fewer empty replies per minute; hosted workers quit after several in a row
STANDBY_LIVE = 'standby_live'


def wait_limit(db, started):
    phase, since = db.execute('SELECT phase, phase_at FROM trial').fetchone()
    return OPEN_WAIT if phase == 'open' and started >= since else textjobs.POLL_SECONDS


def ready(db, now, *, require_open=False):
    """Standby needs a live wait after the last answer, not a cached pending reply."""
    # A wait carries the limit from when it began, including across a phase change.
    stale = {slot for slot, started in db.execute("SELECT slot,started FROM calls WHERE outcome='waiting'")
             if now-started > wait_limit(db, started)}
    return [r[0] for r in db.execute('''
        SELECT w.slot FROM workers w WHERE w.terminal IS NULL AND w.registered IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.slot=w.slot AND j.accepted IS NULL AND j.failed IS NULL)
        AND EXISTS (SELECT 1 FROM calls c WHERE c.slot=w.slot AND c.method='wait_task'
            AND c.outcome IN ('pending','waiting','yielded') AND c.finished>=?
            AND c.started>=coalesce((SELECT max(accepted) FROM jobs j WHERE j.slot=w.slot),0)
            AND (NOT ? OR (c.outcome='waiting' AND c.id > coalesce((SELECT max(id) FROM calls a
                WHERE a.slot=w.slot AND a.method='submit_text' AND a.outcome='accepted'),0))))
        ORDER BY EXISTS (SELECT 1 FROM calls c WHERE c.slot=w.slot AND c.outcome='waiting') DESC,
                 w.last_seen DESC, w.slot''', (now-FRESH, require_open)) if r[0] not in stale]


class NoWorker(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__('no waiting worker for this request: ' + reason)


def availability(db, now, slot=None):
    """Use the same snapshot for routing and diagnostics. Never include job contents."""
    state = broker.state(db, now)
    workers = db.execute('SELECT slot,registered,terminal FROM workers').fetchall()
    active = [w['slot'] for w in workers if w['registered'] is not None and w['terminal'] is None]
    ready_slots = []
    if state == 'active':
        trial = db.execute('SELECT * FROM trial').fetchone()
        standby = 'standby_release' in trial.keys()
        if standby:
            # Only the explicit new-ledger handoff can expose this slot. A
            # generic phase change cannot promote either A or a pending B.
            eligible = (trial['phase'] == STANDBY_LIVE and trial['standby_release'] is not None
                        and db.execute("SELECT 1 FROM workers WHERE slot='A' AND session IS NULL "
                                       "AND terminal='complete'").fetchone()
                        and db.execute("SELECT 1 FROM relay_jobs WHERE slot='B' AND state='complete'").fetchone())
        else:
            eligible = trial['phase'] in ('open', 'resume')
        if not eligible:
            state = 'reserved'
        else:
            ready_slots = ready(db, now, require_open=standby)
            if standby:
                ready_slots = [s for s in ready_slots if s == 'B']
            if slot is not None and slot not in ready_slots:
                state = 'slot_unavailable'
            elif ready_slots:
                state = 'ready'
            else:
                state = 'not_waiting' if active else 'empty'
    return {'state': state, 'active': len(active), 'ready': ready_slots}


def _issue(db, slot, prompt, now, timeout, *, batch, key=None, expected=None, final=False):
    if not prompt.strip() or len(prompt) > textjobs.MAX_TEXT:
        raise RuntimeError('expected 1..4096 characters of text')
    row = textjobs.issue(db, slot, prompt, now, final=final, expected=expected)
    db.execute('UPDATE jobs SET batch=?,request_key=?,expires=? WHERE task_id=?',
               (batch, key, now+timeout, row['task_id']))
    return row


def batch(path, jobs, label, *, timeout=180, final=()):
    """Publish the full set or none. A test controller never occupies the worker pipe."""
    with broker.transaction(path) as db:
        now = time.time()
        check(db, now)
        if not jobs or not set(jobs).issubset(ready(db, now)):
            raise RuntimeError('batch worker missing or busy')
        return [_issue(db, slot, prompt, now, timeout, batch=label, expected=answer, final=slot in final)
                for slot, (prompt, answer) in jobs.items()]


def submit(path, args):
    """Validate a task-bound submission. SQL grading happens outside any write transaction."""
    started = time.time()
    task_id, result = args['task_id'], args['result']
    with broker.transaction(path) as db:
        job = db.execute('''SELECT j.*, w.terminal FROM jobs j JOIN workers w USING(slot)
                            WHERE w.session=? AND j.task_id=? AND j.collected IS NOT NULL''',
                         (broker.digest(args['token']), task_id)).fetchone()
        now = time.time()
        trial = db.execute('SELECT * FROM trial').fetchone()
        if not job or trial['stopped'] or now >= trial['expires'] or job['failed']:
            raise broker.Rejected('unknown or closed job')
        slot = job['slot']
        if job['accepted'] is not None:
            if job['result'] != result:
                raise broker.Rejected('conflicting replay')
            textjobs.record(db, slot, 'submit_text', started, 'duplicate')
            return {'slot': slot, 'accepted': True, 'duplicate': True, 'done': bool(job['terminal'])}
        if job['terminal'] or job['expires'] <= now or job['evaluating'] or not result.strip():
            raise broker.Rejected('closed, evaluating or empty submission')
        if job['batch'] == 'worktree':
            raise broker.Rejected('use workspace read, patch and test; only a passing disk test completes this job')
        if job['batch'] != 'sql':
            if job['expected'] is not None and result != job['expected']:
                raise broker.Rejected('incorrect answer')
            return _accept(db, job, result, started)
        db.execute('UPDATE jobs SET evaluating=1, attempts=attempts+1 WHERE task_id=?', (task_id,))

    try:
        grade = lab().evaluate(workspace(path), slot, result)
    except Exception:
        grade = {'tests': 0, 'passed': False, 'unavailable': True}
    with broker.transaction(path) as db:
        now = time.time()
        current = db.execute('SELECT * FROM jobs WHERE task_id=?', (task_id,)).fetchone()
        db.execute('UPDATE jobs SET evaluating=0, tests=? WHERE task_id=?', (grade['tests'], task_id))
        if (broker.state(db, now) != 'active' or current['failed'] or now >= current['expires'] or
                db.execute('SELECT terminal FROM workers WHERE slot=?', (slot,)).fetchone()[0]):
            db.commit()
            raise broker.Rejected('grading ended after job closed')
        if grade.get('unavailable'):
            db.execute("UPDATE jobs SET failed='evaluator', attempts=attempts-1 WHERE task_id=?", (task_id,))
            db.execute("UPDATE workers SET terminal='evaluator' WHERE slot=?", (slot,))
            textjobs.record(db, slot, 'submit_text', started, 'evaluator')
            return {'slot': slot, 'accepted': False, 'done': True, 'reason': 'evaluator'}
        if not grade['passed']:
            retry = current['attempts'] < 2
            textjobs.record(db, slot, 'submit_text', started, 'correction' if retry else 'failed')
            if not retry:
                db.execute("UPDATE jobs SET failed='test failure' WHERE task_id=?", (task_id,))
                db.execute("UPDATE workers SET terminal='failed' WHERE slot=?", (slot,))
            return {'slot': slot, 'accepted': False, 'done': not retry, 'retry_same_task': retry,
                    'feedback': grade['feedback'][:300]}
        return _accept(db, current, result, started)


def _accept(db, job, result, started):
    # A relay receipt can itself restore a longer lease via a trigger. Keep
    # the original job and trial deadlines in force through transaction exit.
    accepted = db.execute('''UPDATE jobs SET accepted=wall_now(), result=?
        WHERE task_id=? AND accepted IS NULL AND failed IS NULL
        AND lease_live(min(expires, (SELECT expires FROM trial WHERE stopped=0)))
        RETURNING accepted''', (result, job['task_id'])).fetchone()
    if not accepted:
        raise broker.Rejected('unknown or closed job')
    now = accepted[0]
    db.execute('UPDATE workers SET last_seen=?,terminal=? WHERE slot=?',
               (now, 'complete' if job['final'] else None, job['slot']))
    textjobs.record(db, job['slot'], 'submit_text', started, 'accepted')
    return {'slot': job['slot'], 'accepted': True, 'done': bool(job['final']),
            'instruction': 'Stop.' if job['final'] else 'Call wait_task again now using your same token.'}


def request(path: Path, prompt: str, *, slot: str | None = None, timeout: float = 120,
            request_id: str | None = None) -> dict:
    """Only explicit text goes to a warm worker; replay joins the original receipt."""
    if not isinstance(prompt, str) or not math.isfinite(timeout) or not 0 < timeout <= 300:
        raise RuntimeError('invalid text or deadline')
    if request_id is not None and (not isinstance(request_id, str) or not 1 <= len(request_id) <= 256):
        raise RuntimeError('invalid request key')
    key = broker.digest(request_id or secrets.token_hex(24))
    try:
        with broker.transaction(path) as db:
            if broker.mode(db) != 'pool':
                raise RuntimeError('not a worker pool')
            now = time.time()
            existing = db.execute('SELECT * FROM jobs WHERE request_key=?', (key,)).fetchone()
            if existing:
                if existing['prompt'] != prompt or (slot and existing['slot'] != slot):
                    raise RuntimeError('request key reused for different work')
                receipt = dict(existing)
            else:
                expire_jobs(db, now)
                admission = availability(db, now, slot)
                if admission['state'] != 'ready':
                    db.commit()  # retain any timeout quarantine even if no slot is available
                    raise NoWorker(admission['state'])
                receipt = _issue(db, slot or admission['ready'][0], prompt, now, timeout, batch='native', key=key)
        until = time.monotonic() + timeout
        while True:
            with broker.transaction(path) as db:
                now = time.time()
                expire_jobs(db, now)
                row = db.execute('SELECT * FROM jobs WHERE request_key=?', (key,)).fetchone()
                if row['failed']:
                    failure = row['failed']
                elif row['accepted'] is not None:
                    return {k: row[k] for k in ('task_id', 'slot', 'result')}
                elif broker.state(db, now) != 'active':
                    failure = 'pool closed'
                elif time.monotonic() >= until:
                    failure = 'timeout'
                else:
                    failure = None
            if failure:
                raise RuntimeError(f"{failure}: {receipt['task_id']}")
            time.sleep(0.15)
    except (sqlite3.Error, OSError) as exc:
        raise RuntimeError('worker pool unavailable') from exc


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db', type=Path, required=True)
    p.add_argument('--slot', choices=list('ABCDEF'))
    p.add_argument('--request-id')
    p.add_argument('--timeout', type=float, default=120)
    args = p.parse_args()
    try:
        print(json.dumps(request(args.db, sys.stdin.read(textjobs.MAX_TEXT+1), slot=args.slot,
                                 timeout=args.timeout, request_id=args.request_id)))
    except RuntimeError as exc:
        print(json.dumps({'error': str(exc)}), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

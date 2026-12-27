"""Bounded, opt-in worktree operations for the current authenticated job only."""
import sqlite3
import time

if __package__:
    from . import broker, textjobs, workspace
else:
    import broker, textjobs, workspace


MAX_ACTIONS = 14


def _job(db, args, now):
    if broker.mode(db) != 'pool' or broker.state(db, now) != 'active':
        raise broker.Rejected('no active workspace')
    row = db.execute('''SELECT j.* FROM jobs j JOIN workers w USING(slot)
                        WHERE w.session=? AND w.terminal IS NULL AND j.task_id=?
                        AND j.batch='worktree' AND j.collected IS NOT NULL AND j.accepted IS NULL
                        AND j.failed IS NULL AND j.expires>?''',
                     (broker.digest(args['token']), args['task_id'], now)).fetchone()
    if not row:
        raise broker.Rejected('no assigned workspace task')
    return row


def operate(path, args):
    action = args['action']
    method = 'workspace.' + action
    with broker.transaction(path) as db:
        job = _job(db, args, time.time())
        started = time.time()
        slot, task = job['slot'], job['task_id']
        if job['evaluating']:
            raise broker.Rejected('another operation in progress')
        used = db.execute("SELECT count(*) FROM calls WHERE slot=? AND method LIKE 'workspace.%' AND started>=?",
                          (slot, job['collected'])).fetchone()[0]
        if used >= MAX_ACTIONS or (action == 'patch' and job['attempts'] >= 2):
            raise broker.Rejected('workspace action budget exhausted')
        db.execute('UPDATE jobs SET evaluating=1 WHERE task_id=?', (task,))
    # The reservation excludes other operations on this slot without holding a DB lock
    # during file I/O or running a grader. Workers cannot name the slot or the test runner.
    try:
        result = workspace.operate(path, slot, action, args['arguments'])
    except (ValueError, OSError, sqlite3.Error):
        result = None
    with broker.transaction(path) as db:
        now = time.time()
        db.execute('UPDATE jobs SET evaluating=0 WHERE task_id=?', (task,))
        try:
            current = _job(db, args, now)
        except broker.Rejected:
            textjobs.record(db, slot, method, started, 'closed')
            db.commit()
            raise
        if result is None:
            textjobs.record(db, slot, method, started, 'rejected')
            return {'ok': False, 'reason': 'Invalid or unavailable workspace operation. Check arguments.'}
        if action == 'patch':
            db.execute('UPDATE jobs SET attempts=attempts+1 WHERE task_id=?', (task,))
        if action == 'test' and result.get('passed') and current['attempts']:
            # Closure is part of the same operation: only the tested disk snapshot can win.
            db.execute('UPDATE jobs SET result=?,tests=?,accepted=? WHERE task_id=?',
                       (result.pop('source'), result['tests'], now, task))
            db.execute('UPDATE workers SET last_seen=?,terminal=? WHERE slot=?',
                       (now, 'complete' if job['final'] else None, slot))
            result.update(accepted=True, done=bool(job['final']))
        result.pop('source', None)
        textjobs.record(db, slot, method, started, 'accepted' if result.get('accepted') else 'ok')
        return result

"""Private per-slot SQL repair exercise. Only the child executes submissions."""

import difflib
import os
from pathlib import Path
import random
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import uuid


_SCHEMA = """CREATE TABLE customers(id INTEGER PRIMARY KEY);
CREATE TABLE orders(id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id),
                    status TEXT NOT NULL, amount_cents INTEGER NOT NULL);"""
_BROKEN = """SELECT c.id, COUNT(DISTINCT o.amount_cents), SUM(DISTINCT o.amount_cents)
FROM customers c JOIN orders o ON o.customer_id = c.id
WHERE o.status = 'paid'
GROUP BY c.id ORDER BY 3 DESC, c.id DESC;
"""
_FUNCTIONS = ('coalesce', 'ifnull', 'count', 'sum', 'min', 'max')
_MAX_BYTES = 4096
_PROMPT = f"""Repair solution.sql for this synthetic SQLite schema:
{_SCHEMA}
Return exactly three integer columns: customer id, number of orders with status
exactly 'paid', and their total amount_cents. Include every customer once, even
with no paid orders (both aggregates zero). Count each order separately even
for identical amounts. Sort by total descending, then customer id ascending.
Submit only one plain ASCII SELECT (up to {_MAX_BYTES} bytes), no markdown,
comments, CTEs, compound statements or parameters. Allowed functions:
{', '.join(_FUNCTIONS)}. Current solution.sql:
{_BROKEN}"""

# Exit codes are the entire child protocol. Never forward SQLite diagnostics,
# rows, exception text or worker-supplied strings to the caller.
_PASS, _WRONG, _INVALID = 10, 11, 12
_FEEDBACK = {
    _PASS: 'All checks passed.',
    _WRONG: 'Incorrect rows. Check zero cases, duplicate amounts and tie ordering.',
    _INVALID: 'Use one permitted SELECT within the syntax and resource limits.',
}


def _fixtures(slot):
    rng = random.Random('orders-' + slot)
    ids = rng.sample(range(1, 1000), 12)
    unit = rng.randrange(10, 1000)
    a, b, c, d = ids[:4]
    yield [], []
    yield ids[:3], []
    yield ids[:5], [(a, 'paid', unit), (a, 'paid', unit), (b, 'paid', 2 * unit),
                    (b, 'cancelled', unit), (c, 'paid', 0), (d, 'PAID', unit)]
    yield ids, [(rng.choice(ids), rng.choice(('paid', 'paid', 'pending', 'refunded')),
                 rng.randrange(1, 9) * unit) for _ in range(75)]


def _expected(ids, orders):
    totals = {customer: [0, 0] for customer in ids}
    for customer, status, cents in orders:
        if status == 'paid':
            totals[customer][0] += 1
            totals[customer][1] += cents
    return sorted(((key, n, total) for key, (n, total) in totals.items()),
                  key=lambda row: (-row[2], row[0]))


def _authorize(action, table, arg, database, source):
    if source is None:
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ and table in ('customers', 'orders'):
            # SQLite also emits a database-less empty column for COUNT(*).
            if database == 'main' or (database is None and arg == ''):
                return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and arg in _FUNCTIONS:
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY  # includes SQLITE_RECURSIVE


def _restrict(db):
    if hasattr(db, 'enable_load_extension'):
        db.enable_load_extension(False)
    db.execute('PRAGMA query_only=ON')
    for limit, value in (
        (sqlite3.SQLITE_LIMIT_LENGTH, 8192), (sqlite3.SQLITE_LIMIT_SQL_LENGTH, _MAX_BYTES),
        (sqlite3.SQLITE_LIMIT_COLUMN, 16), (sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 32),
        (sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 1), (sqlite3.SQLITE_LIMIT_VDBE_OP, 10000),
        (sqlite3.SQLITE_LIMIT_FUNCTION_ARG, 8), (sqlite3.SQLITE_LIMIT_ATTACHED, 0),
        (sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 0), (sqlite3.SQLITE_LIMIT_WORKER_THREADS, 0),
    ):
        db.setlimit(limit, value)
    budget = iter(range(200))
    db.set_progress_handler(lambda: next(budget, None) is None, 1000)
    db.set_authorizer(_authorize)


def _child(slot, sql):
    correct = True
    for ids, orders in _fixtures(slot):
        db = sqlite3.connect(':memory:')
        try:
            # Process-global SQLite heap cap: never set this in the broker.
            if db.execute('PRAGMA hard_heap_limit=16777216').fetchone() != (16777216,):
                raise RuntimeError('heap limit unavailable')
            db.executescript('PRAGMA temp_store=MEMORY; PRAGMA trusted_schema=OFF;' + _SCHEMA)
            db.executemany('INSERT INTO customers VALUES (?)', ((i,) for i in ids))
            db.executemany('INSERT INTO orders VALUES (NULL, ?, ?, ?)', orders)
            expected = _expected(ids, orders)
            _restrict(db)
            try:
                rows = db.execute(sql).fetchmany(len(expected) + 1)
            except (sqlite3.Error, MemoryError, UnicodeError):
                return _INVALID
            if rows != expected or any(type(v) is not int for row in rows for v in row):
                correct = False
        finally:
            db.close()
    return _PASS if correct else _WRONG


def _run(path, slot, data):
    # Simple submission format guard; sqlite3.execute and the authorizer
    # enforce the actual statement and access policy.
    if (not re.fullmatch(rb'\s*SELECT\b[^;]*;?\s*', data, re.I)
            or re.search(rb'[^\t\r\n -~]|--|/\*|\bWITH\b', data, re.I)):
        return _INVALID
    env = {key: os.environ[key] for key in ('SystemRoot', 'WINDIR') if key in os.environ}
    env.update(TEMP=str(path.parent), TMP=str(path.parent), TMPDIR=str(path.parent))
    return subprocess.run(
        [sys.executable, '-I', '-B', '-S', str(Path(__file__).resolve()), slot],
        input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        cwd=path.parent, env=env, timeout=1.8,
    ).returncode


def _check(path, *, directory):
    info = path.lstat()
    if (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            or (not directory and info.st_nlink != 1)):
        raise ValueError('Unsafe workspace entry')


def _path(root, slot, *, create=False):
    if not isinstance(slot, str) or not re.fullmatch('[A-F]', slot):
        raise ValueError('Invalid slot')
    root = Path(root).absolute()
    _check(root, directory=True)
    folder = root / slot
    if create:
        folder.mkdir(mode=0o700)
    _check(folder, directory=True)
    return folder / 'solution.sql'


def _read(path):
    _check(path, directory=False)
    with path.open('rb') as f:
        data = f.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError('Source too long')
    return data


def read_source(root: Path, slot: str) -> str:
    return _read(_path(root, slot)).decode('utf-8')


def prepare(root: Path, slot: str) -> dict:
    path = _path(root, slot, create=True)
    with path.open('xb') as f:
        f.write(_BROKEN.encode('ascii'))
    data = _read(path)
    if _run(path, slot, data) != _WRONG:
        raise RuntimeError('SQL baseline check failed')
    return {'prompt': _PROMPT, 'source': data.decode('ascii'), 'baseline_failed': True}


def evaluate(root: Path, slot: str, sql: str) -> dict:
    failed = {'passed': False, 'feedback': 'Evaluation unavailable.', 'tests': 0, 'unavailable': True}
    if sys.version_info < (3, 11):
        return failed
    if not isinstance(sql, str) or len(sql) > _MAX_BYTES or not sql.isascii() or '\0' in sql:
        return {'passed': False, 'feedback': _FEEDBACK[_INVALID], 'tests': 0}
    try:
        path = _path(root, slot)
        previous = _read(path).decode('ascii')
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp.write(sql.encode('ascii'))
        os.replace(tmp.name, path)
        data = _read(path)
        diff = difflib.unified_diff(previous.splitlines(True), data.decode('ascii').splitlines(True),
                                    'a/solution.sql', 'b/solution.sql')
        with (path.parent / f'{uuid.uuid4().hex}.diff').open('x', encoding='ascii', newline='') as f:
            for line in diff:
                f.write(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n')
        status = _run(path, slot, data)
    except (ValueError, OSError, subprocess.SubprocessError):
        return failed
    if status not in _FEEDBACK:
        return failed
    return {'passed': status == _PASS, 'feedback': _FEEDBACK[status],
            'tests': 4 if status in (_PASS, _WRONG) else 0}


if __name__ == '__main__':
    sys.exit(_child(sys.argv[1], sys.stdin.buffer.read(_MAX_BYTES + 1).decode('ascii')))

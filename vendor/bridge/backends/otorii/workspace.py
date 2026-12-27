"""Opt-in SQL worktrees. Only trusted local setup invokes Git.

The broker authenticates the slot, limits calls and serializes that slot's
mutations. The registry is private local state, never a worker argument.
"""
from contextlib import closing
import difflib
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import subprocess
import tempfile

if __package__:
    from . import sql_lab as lab
else:
    import sql_lab as lab


_FILES = ('solution.sql', 'schema.sql')
_MAX = lab._MAX_BYTES
_UNAVAILABLE = 'Workspace unavailable'


def _slot(slot):
    if not isinstance(slot, str) or not re.fullmatch('[A-F]', slot):
        raise ValueError('Invalid slot')


def _directory(path):
    # Check each component before descending; resolve() alone follows junctions.
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError(_UNAVAILABLE)
    for parent in reversed(path.parents):
        lab._check(parent, directory=True)
    lab._check(path, directory=True)


def _identity(db_path, folder):
    # A copied DB or renamed replacement slot must not borrow the original grant.
    _directory(folder)
    db, slot = db_path.lstat(), folder.lstat()
    return f'{db.st_dev}:{db.st_ino}/{slot.st_dev}:{slot.st_ino}'


def _database(path, mode):
    _directory(path.parent)
    lab._check(path, directory=False)
    return closing(sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True, timeout=3))


def _read(path):
    lab._check(path, directory=False)
    before = path.lstat()
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.path.samestat(before, info):
            raise ValueError(_UNAVAILABLE)
        data = stream.read(_MAX + 1)
    if len(data) > _MAX:
        raise ValueError(_UNAVAILABLE)
    return data


def _git(repo, *args, data=b''):
    # No inherited Git overrides, global config, hook programs or lazy fetches.
    env = {k: os.environ[k] for k in ('PATH', 'SystemRoot', 'WINDIR', 'TEMP', 'TMP', 'TMPDIR')
           if k in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_LAZY_FETCH='1',
               GIT_NO_REPLACE_OBJECTS='1', GIT_TERMINAL_PROMPT='0')
    return subprocess.run(
        ['git', '-c', f'core.hooksPath={os.devnull}', '-c', 'core.fsmonitor=false',
         '-c', 'protocol.allow=never', '-c', 'worktree.useRelativePaths=false', *args],
        cwd=repo, env=env, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True, timeout=30,
    ).stdout


def _new_tree(repo, tree, checkpoint):
    # Never check out a blob: not even .gitattributes or a smudge filter.
    if os.path.lexists(tree):
        raise ValueError(_UNAVAILABLE)
    _git(repo, 'worktree', 'add', '--detach', '--no-checkout', str(tree), checkpoint)
    _directory(tree)
    # A no-checkout tree has an empty index (all tracked files look deleted).
    # Keep HEAD index-only so normal worktree hygiene sees no pending deletion.
    _git(tree, 'read-tree', '--no-sparse-checkout', checkpoint)
    paths = _git(tree, 'ls-files', '-z')
    if paths:
        _git(tree, 'update-index', '--skip-worktree', '-z', '--stdin', data=paths)
    return _git(tree, 'rev-parse', '--absolute-git-dir').decode('utf-8').strip()


def _ignored(path):
    path.mkdir(mode=0o700)
    with (path / '.gitignore').open('xb') as stream:
        stream.write(b'*\n')


def _folder(db_path, slot, repo, name, admin, checkpoint, identity):
    if not re.fullmatch(f'dot-sql-{slot}-[a-f0-9]{{24}}', name):
        raise ValueError(_UNAVAILABLE)
    tree = Path(repo) / '.claude' / 'worktrees' / name
    folder = tree / '.agent-work' / slot
    admin = Path(admin)
    _directory(admin)
    if (_identity(db_path, folder) != identity or admin.name != name
            or _read(admin / 'HEAD') != checkpoint.encode('ascii') + b'\n'
            or _read(tree / '.git') != f'gitdir: {admin.as_posix()}\n'.encode('utf-8')
            or Path(_read(admin / 'gitdir').decode('utf-8').strip()) != tree / '.git'):
        raise ValueError(_UNAVAILABLE)
    return folder


def provision(repo: Path, db_path: Path, slots: list[str]) -> dict:
    """Local only, once per existing DB. Pin the trusted checkout's current commit."""
    if not isinstance(slots, list) or not 1 <= len(slots) <= 6:
        raise ValueError('Invalid slots')
    for slot in slots:
        _slot(slot)
    if len(set(slots)) != len(slots):
        raise ValueError('Duplicate slots')
    repo, db_path = Path(repo).absolute(), Path(db_path).absolute()
    _directory(repo)
    if Path(_git(repo, 'rev-parse', '--show-toplevel').decode('utf-8').strip()) != repo:
        raise ValueError('Expected repository root')
    checkpoint = _git(repo, 'rev-parse', '--verify', 'HEAD^{commit}').decode('ascii').strip()
    if not re.fullmatch('[0-9a-f]{40}|[0-9a-f]{64}', checkpoint):
        raise ValueError('Expected commit')
    with _database(db_path, 'rw') as db, db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='sql_worktrees'").fetchone():
            raise ValueError('Already provisioned')
        db.execute('''CREATE TABLE sql_worktrees (
            slot TEXT PRIMARY KEY, repo TEXT, name TEXT, admin TEXT, checkpoint TEXT, identity TEXT)''')
        parent = repo / '.claude'
        parent.mkdir(mode=0o700, exist_ok=True)
        _directory(parent)
        base = parent / 'worktrees'
        if not base.exists():
            _ignored(base)
        _directory(base)
        for slot in slots:
            tree = base / f'dot-sql-{slot}-{secrets.token_hex(12)}'
            admin = _new_tree(repo, tree, checkpoint)
            root = tree / '.agent-work'
            _ignored(root)
            lab.prepare(root, slot)
            with (root / slot / 'schema.sql').open('xb') as stream:
                stream.write(lab._SCHEMA.encode('ascii'))
            row = (slot, str(repo), tree.name, admin, checkpoint, _identity(db_path, root / slot))
            _folder(db_path, *row)
            db.execute('INSERT INTO sql_worktrees VALUES (?,?,?,?,?,?)', row)
    return {'slots': slots.copy(), 'files': list(_FILES), 'count': len(slots)}


def _select(source):
    if (not 1 <= len(source) <= _MAX or not re.fullmatch(r'\s*SELECT\b[^;]*;?\s*', source, re.I)
            or re.search(r'[^\t\r\n -~]|--|/\*|\bWITH\b', source, re.I)):
        raise ValueError('Expected one plain ASCII SELECT')
    return source


def _open(db_path, slot):
    _slot(slot)
    db_path = Path(db_path).absolute()
    with _database(db_path, 'ro') as db:
        row = db.execute('SELECT slot,repo,name,admin,checkpoint,identity FROM sql_worktrees WHERE slot=?',
                         (slot,)).fetchone()
    if not row or row[0] != slot:
        raise ValueError(_UNAVAILABLE)
    folder = _folder(db_path, *row)
    solution, schema = (_read(folder / name).decode('ascii') for name in _FILES)
    if schema != lab._SCHEMA:
        raise ValueError(_UNAVAILABLE)
    return folder, {'solution.sql': _select(solution), 'schema.sql': schema}


def describe(db_path, slot) -> dict:
    try:
        _open(db_path, slot)
    except (ValueError, OSError, sqlite3.Error):
        raise ValueError(_UNAVAILABLE) from None
    return {'prompt': lab._PROMPT + '\nUse only workspace with your token and task_id. Read solution.sql, '
            'patch it (path, old, new), inspect diff, then test. Use arguments {} for diff and test. '
            'A passing test submits the file automatically; do not call submit_text. Max 2 patches, 14 calls.'}


def _patch(path, source, old, new):
    if (not 1 <= len(old) <= _MAX or len(new) > _MAX or old == new
            or source.find(old) < 0 or source.find(old) != source.rfind(old)):
        raise ValueError('Expected a single exact replacement')
    updated = _select(source.replace(old, new, 1)).encode('ascii')
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(updated)
    try:
        if _read(path) != source.encode('ascii') or _read(Path(tmp.name)) != updated:
            raise ValueError(_UNAVAILABLE)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return {'patched': True}


def _test(path, slot, source):
    # evaluate() writes the submission and a diff. Use its isolated runner
    # directly instead: inputs and successful receipt are the same disk bytes.
    status = lab._run(path, slot, source.encode('ascii'))
    if status not in lab._FEEDBACK or _read(path) != source.encode('ascii'):
        raise ValueError(_UNAVAILABLE)
    if status == lab._PASS:
        return {'passed': True, 'tests': 4, 'source': source}
    return {'passed': False, 'tests': 4 if status == lab._WRONG else 0,
            'feedback': lab._FEEDBACK[status]}


def operate(db_path, slot, action, arguments) -> dict:
    """Worker surface. Never accept a slot, a root or a program in arguments."""
    keys = {'list': set(), 'read': {'path'}, 'search': {'query'},
            'patch': {'path', 'old', 'new'}, 'test': set(), 'diff': set()}
    if (not isinstance(action, str) or not isinstance(arguments, dict)
            or keys.get(action) != arguments.keys()
            or not all(isinstance(v, str) for v in arguments.values())):
        raise ValueError('Invalid workspace request')
    try:
        folder, files = _open(db_path, slot)
        path = folder / 'solution.sql'
        source = files['solution.sql']
        if action == 'list':
            return {'files': list(_FILES)}
        if action == 'read' and arguments['path'] in files:
            return {'content': files[arguments['path']]}
        if action == 'search' and re.fullmatch('[ -~]{1,128}', arguments['query']):
            matches = [{'path': name, 'line': n, 'text': line[:200]}
                       for name, text in files.items() for n, line in enumerate(text.splitlines(), 1)
                       if arguments['query'] in line]
            return {'matches': matches[:20], 'truncated': len(matches) > 20}
        if action == 'patch' and arguments['path'] == 'solution.sql':
            return _patch(path, source, arguments['old'], arguments['new'])
        if action == 'test':
            return _test(path, slot, source)
        if action == 'diff':
            diff = difflib.unified_diff(lab._BROKEN.splitlines(True), source.splitlines(True),
                                        'a/solution.sql', 'b/solution.sql')
            text = ''.join(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n'
                           for line in diff)
            return {'diff': text[:8192], 'truncated': len(text) > 8192}
    except (OSError, sqlite3.Error, UnicodeError, subprocess.SubprocessError):
        raise ValueError(_UNAVAILABLE) from None
    raise ValueError('Invalid workspace request')

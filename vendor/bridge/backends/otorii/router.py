"""Route a fixed text-only stdio endpoint to explicitly published session ledgers."""
from contextlib import closing, contextmanager
from pathlib import Path
import re
import sqlite3
import stat
import time

if __package__:
    from . import broker
else:
    import broker


class SessionDirectory:
    # The directory belongs to the local controller. Remote calls can neither
    # choose paths nor publish sessions; the broker still authenticates each call.
    tools = ('register', 'wait_task', 'submit_text', 'retire', 'heartbeat')

    def __init__(self, root: Path):
        self.root = root.resolve(strict=True)
        if not self.root.is_dir():
            raise NotADirectoryError
        self.index = self.root / 'routes.sqlite'

    @staticmethod
    def _identity(path):
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise broker.Rejected('session unavailable')
        return f'{info.st_dev}:{info.st_ino}'

    @contextmanager
    def _connect(self, *, create=False, read=False):
        if create:
            try:
                self.index.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                pass
        self._identity(self.index)
        uri = self.index.as_uri() + ('?mode=ro' if read else '?mode=rw')
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db, db:
            if not read:
                db.execute('BEGIN IMMEDIATE')
            if create:
                db.execute('''CREATE TABLE IF NOT EXISTS routes (
                    launch TEXT PRIMARY KEY, identity TEXT NOT NULL, invite TEXT UNIQUE NOT NULL,
                    session TEXT UNIQUE, expires REAL NOT NULL)''')
                db.execute('DELETE FROM routes WHERE expires<=?', (time.time(),))
            yield db

    @contextmanager
    def publish(self, request, expires):
        if request.db != self.root / (request.launch_id+'.sqlite'):
            raise ValueError('session directory mismatch')
        with self._connect(create=True) as db:
            db.execute('INSERT INTO routes(launch,identity,invite,expires) VALUES (?,?,?,?)',
                       (request.launch_id, self._identity(request.db), broker.digest(request.invite), expires))
        try:
            yield
        finally:
            with self._connect() as db:
                db.execute('DELETE FROM routes WHERE launch=?', (request.launch_id,))

    def call(self, name, args, cancel=None):
        if name not in self.tools:
            raise broker.Rejected('unsupported session tool')
        register = name == 'register'
        column = 'invite' if register else 'session'
        digest = broker.digest(args['invite' if register else 'token'])
        try:
            with self._connect(read=True) as db:
                row = db.execute(f'SELECT launch, identity FROM routes WHERE {column}=? AND expires>?',
                                 (digest, time.time())).fetchone()
            if not row or not re.fullmatch('[0-9a-f]{32}', row[0]):
                raise broker.Rejected('session unavailable')
            path = self.root / (row[0]+'.sqlite')
            if self._identity(path) != row[1]:
                raise broker.Rejected('session unavailable')
            # No index transaction across a wait. Only a successful broker
            # registration can bind a token; a lost reply is safe to retry.
            reply = broker.call(path, name, args, cancel)
            if register:
                token = broker.digest(reply['token'])
                with self._connect() as db:
                    changed = db.execute('''UPDATE routes SET session=? WHERE launch=? AND invite=?
                        AND expires>? AND (session IS NULL OR session=?)''',
                                         (token, row[0], digest, time.time(), token)).rowcount
                    if changed != 1:
                        raise broker.Rejected('session unavailable')
            return reply
        except (OSError, sqlite3.Error):
            raise broker.Rejected('session unavailable') from None

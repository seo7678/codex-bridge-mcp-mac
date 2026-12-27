"""Separate warm dispatch from private, provider-owned conversations.

There is deliberately no default launcher. Only trusted local code can supply one;
no command, credential or provider selection comes from a message or an MCP tool.
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager, ExitStack
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from typing import Callable, ContextManager

from . import broker, pool


class Unavailable(RuntimeError):
    """Only fixed public reason codes may cross the bridge."""


@dataclass(frozen=True)
class Launch:
    launch_id: str
    db: Path = field(repr=False)
    invite: str = field(repr=False)
    deadline: float  # monotonic, includes provider startup and registration


@dataclass(frozen=True, repr=False)
class Receipt:
    # The adapter must verify these against provider evidence. MCP alone cannot
    # attest the worker's identity, model or billing account.
    route: str
    launch_id: str
    source_id: str
    worker_id: str
    parent_turn: bool
    fallback: bool
    inherited_turns: int
    verified_seed: bool = False

    def valid(self, launch_id):
        return (self.launch_id == launch_id and self.route in ('dot_worker', 'local_test')
                and self.parent_turn is False and self.fallback is False
                and type(self.inherited_turns) is int
                and ((self.inherited_turns == 0 and self.verified_seed is False)
                     or (self.route == 'dot_worker' and self.inherited_turns == 1 and self.verified_seed is True))
                and all(isinstance(x, str) and x and x == x.strip() for x in (self.worker_id, self.source_id))
                and self.worker_id != self.source_id)


Launcher = Callable[[Launch], ContextManager[Receipt]]


def status(path: Path | None):
    """One read-only snapshot. Do not return prompts, tokens, paths or thread IDs."""
    result = dict(cold_start=False, fallback=False, model=None, active=0, ready=[])
    if path is None:
        return dict(result, state='unconfigured')
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN')
            if broker.mode(db) != 'pool':
                return dict(result, state='not_pool')
            result.update(pool.availability(db, time.time()))
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return dict(result, state='unavailable')
    return result


def dispatch(path, prompt, *, request_id, slot=None):
    """The existing explicit Agent path never escalates into a new launch."""
    from .pool import request
    try:
        return request(path, prompt, slot=slot, request_id=request_id)
    except pool.NoWorker as exc:
        raise Unavailable(exc.reason) from None


def _deadline(timeout):
    if not math.isfinite(timeout) or not 0 < timeout <= 300:
        raise ValueError('invalid timeout')
    return time.monotonic()+timeout


class Conversation:
    def __init__(self, db, route):
        self.route = route
        self._db = db
        self._turn = threading.Lock()
        self._closed = False

    def send(self, prompt, *, request_id, timeout=120):
        if self._closed:
            raise Unavailable('session_closed')
        if not self._turn.acquire(blocking=False):
            raise Unavailable('turn_in_progress')
        try:
            deadline = _deadline(timeout)
            while True:
                remaining = deadline-time.monotonic()
                if remaining <= 0:
                    raise Unavailable('worker_not_waiting')
                try:
                    return pool.request(self._db, prompt, slot='A', request_id=request_id,
                                        timeout=min(timeout, remaining))
                except pool.NoWorker as exc:
                    # A follow-up can beat the worker's next wait. Only retry
                    # admission, never a published task or a different slot.
                    if exc.reason != 'slot_unavailable':
                        raise Unavailable(exc.reason) from None
                    time.sleep(min(.05, remaining))
                except (RuntimeError, ValueError, broker.Rejected):
                    raise Unavailable('turn_failed') from None
        finally:
            self._turn.release()


@contextmanager
def session(root: Path, launcher: Launcher | None = None, *, timeout=45, local_test=False, shared=False):
    """One new database per launch. The provider owns teardown, including on failure."""
    if launcher is None:
        raise Unavailable('launcher_unavailable')
    deadline = _deadline(timeout)
    launch_id = secrets.token_hex(16)
    path = root.resolve() / (launch_id+'.sqlite')
    trial = broker.create(path, kind='pool', size=1)
    request = Launch(launch_id, path, trial['invites']['A'], deadline)
    expected = 'local_test' if local_test else 'dot_worker'
    with ExitStack() as stack:
        # Stop the broker before the provider joins any outstanding wait. This
        # also runs if startup fails before the provider returns its receipt.
        try:
            if shared:
                from .router import SessionDirectory
                directory = SessionDirectory(path.parent)
                stack.enter_context(directory.publish(request, trial['expires']))
            receipt = stack.enter_context(launcher(request))
        except Exception:
            raise Unavailable('launch_failed') from None
        finally:
            stack.callback(broker.status, path, stop=True)
        if type(receipt) is not Receipt or receipt.route != expected or not receipt.valid(launch_id):
            raise Unavailable('unverified_launch')
        while time.monotonic() < deadline:
            snapshot = status(path)
            if snapshot['ready'] == ['A']:
                conversation = Conversation(path, receipt.route)
                try:
                    yield conversation
                finally:
                    conversation._closed = True
                return
            if snapshot['state'] not in ('empty', 'not_waiting'):
                raise Unavailable('startup_failed')
            time.sleep(.05)
        raise Unavailable('startup_timeout')


def main():
    parser = argparse.ArgumentParser(description='Read-only Dot Agent backend readiness')
    parser.add_argument('--db', type=Path)
    args = parser.parse_args()
    path = args.db or (Path(os.environ['DOT_NATIVE_DB']) if os.environ.get('DOT_NATIVE_DB') else None)
    report = status(path)
    print(json.dumps(report))
    return int(report['state'] in ('not_pool','unavailable'))


if __name__ == '__main__':
    raise SystemExit(main())

"""Operator-only Dot fork check. No Dot Bridge package, automatic login or fallback."""
import argparse
from datetime import datetime
import http.client
import json
from urllib.parse import quote, urlencode
import os
from pathlib import Path
import ssl
import time

from claude.skills.dot.scripts import dot_refresh

from . import backend, fork, login

_SESSION_ROOT = Path(__file__).resolve().parents[2] / '.agent-work' / 'dot-direct-sessions'
_MODEL = 'gpt-6.2-astra'


def _primary_access(authorize, deadline):
    auth, account = authorize()

    def get(path):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise backend.Unavailable('deadline')
        conn = None
        try:
            conn = http.client.HTTPSConnection('chatgpt.com', timeout=min(15, remaining),
                                               context=dot_refresh.https_context())
            conn.request('GET', '/backend-api/tbo/' + path, headers={
                'Authorization': auth, 'chatgpt-account-id': fork._id(account),
                'User-Agent': 'LocalWorkerClient/1.0', 'Accept': 'application/json'})
            response = conn.getresponse()
            if response.status != 200:
                raise backend.Unavailable(f'primary_http_{response.status}')
            raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise backend.Unavailable('response_too_large')
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get('error'):
                raise backend.Unavailable('invalid_primary_response')
            return data
        except ssl.SSLCertVerificationError:
            raise backend.Unavailable('dot_refresh_tls') from None
        finally:
            if conn is not None:
                conn.close()

    primary = get('primary')
    ids = {v for v in (primary.get('id'), primary.get('tbo_id'), (primary.get('profile') or {}).get('id'),
                       (primary.get('selection') or {}).get('aeon_id')) if v}
    if len(ids) != 1:
        raise backend.Unavailable('ambiguous_default_dot')
    dot = ids.pop()
    if not isinstance(dot, str) or len(dot) > 256 or dot in ('.', '..') or '/' in dot or '\\' in dot:
        raise backend.Unavailable('invalid_default_dot')
    return dot, get


def _primary_children(authorize, deadline, stats, start, *, existing_ids=None):
    dot, get = _primary_access(authorize, deadline)
    yield from _attached_children(dot, get, stats, start, existing_ids=existing_ids)


def _attached_children(dot, get, stats, start, *, existing_ids=None, metadata_only=False):
    path = quote(dot, safe='') + '/threads?'
    params = {'limit': 50, 'include_hidden': 'true'}
    seen = set()
    stats.update(primary_pages=0, primary_children=0, primary_rows=0, preview_fields=0,
                 recent_rows=0, recent_parents=0, recent_archived=0, recent_managed=0,
                 missing_attachment=0)
    for _ in range(12):
        page = get(path + urlencode(params))
        items = page.get('items')
        if not isinstance(items, list) or len(items) > 50:
            raise backend.Unavailable('invalid_primary_page')
        stats['primary_pages'] += 1
        for row in items:
            if not isinstance(row, dict):
                raise backend.Unavailable('invalid_primary_page')
            if metadata_only and (set(row) - {'thread_id', 'parent_thread_id', 'attached_at',
                                               'is_dot_managed', 'is_user_visible', 'archived'}):
                raise backend.Unavailable('unexpected_roster_fields')
            # Keep every prior ID (including roots) out of the new-child set.
            # Never put the snapshot in the public diagnostics.
            if existing_ids is not None:
                member = fork._id(row.get('thread_id'))
                if member in existing_ids:
                    raise backend.Unavailable('invalid_inventory')
                existing_ids.add(member)
            stats['primary_rows'] += 1
            stats['preview_fields'] += int('preview' in row)
            if row.get('attached_at'):
                if _in_window(start, row['attached_at']):
                    stats['recent_rows'] += 1
                    stats['recent_parents'] += int(bool(row.get('parent_thread_id')))
                    stats['recent_archived'] += int(bool(row.get('archived')))
                    stats['recent_managed'] += int(row.get('is_dot_managed') is True)
            else:
                stats['missing_attachment'] += 1
            if row.get('parent_thread_id') and row.get('thread_id') and not row.get('archived'):
                stats['primary_children'] += 1
                yield row
        cursor = page.get('cursor') or page.get('next_cursor')
        if not cursor:
            return
        if not isinstance(cursor, str) or cursor in seen or len(cursor) > 4096:
            raise backend.Unavailable('invalid_primary_cursor')
        seen.add(cursor)
        params['cursor'] = cursor
    raise backend.Unavailable('primary_scan_incomplete')


def _managed_snapshot(authorize, tid, deadline):
    """Require server-side Dot membership, not just a client-supplied originator."""
    existing_ids, parents = set(), set()
    bound = None
    for row in _primary_children(authorize, deadline, {}, datetime.now().astimezone(), existing_ids=existing_ids):
        parent = fork._id(row['parent_thread_id'])
        parents.add(parent)
        if row['thread_id'] == tid and row.get('is_dot_managed') is True:
            bound = parent
    if bound is None or bound == tid:
        raise backend.Unavailable('unmanaged_source')
    return bound, existing_ids | parents


def _in_window(start, timestamp):
    attached = datetime.fromisoformat(timestamp)
    if attached.tzinfo is None:
        raise backend.Unavailable('invalid_attachment_time')
    return start <= attached and attached.timestamp() <= min(time.time()+30, start.timestamp()+900)


def _recent_source(authorize, deadline, stats, since):
    # Bind this run to its one-time bootstrap. Older workers may hold private work.
    start = datetime.fromisoformat(since)
    if start.tzinfo is None or not 0 <= time.time() - start.timestamp() <= 86400:
        raise backend.Unavailable('invalid_seed_window')
    recent, matching, missing_preview = set(), set(), {}
    latest = None
    for row in _primary_children(authorize, deadline, stats, start):
        if row.get('is_dot_managed') is not True:
            continue
        attached = datetime.fromisoformat(row['attached_at'])
        if attached.tzinfo is None:
            raise backend.Unavailable('invalid_attachment_time')
        latest = max(attached, latest) if latest else attached
        if _in_window(start, row['attached_at']):
            tid = fork._id(row['thread_id'])
            if tid in recent:
                raise backend.Unavailable('invalid_inventory')
            recent.add(tid)
            if row.get('preview') == fork._SEED_TASK:
                matching.add(tid)
            elif 'preview' not in row:
                missing_preview[tid] = row.get('parent_thread_id')
            else:
                raise backend.Unavailable('unverified_seed_preview')
    stats.update(recent_children=len(recent), seed_previews=len(matching),
                 latest=latest.isoformat(timespec='seconds') if latest else None)
    if len(recent) > 1:
        raise backend.Unavailable('ambiguous_new_children')
    if not recent:
        # An attachment and a creation are different records. Accept a cloud-only
        # match only with independently dated creation, not recency or update.
        stats['cloud'] = {}
        return _find_source(authorize, deadline, stats['cloud'], created_since=start)
    if not matching and missing_preview:
        stats['cloud'] = {}
        try:
            matching.add(_find_source(authorize, deadline, stats['cloud']))
        except backend.Unavailable as exc:
            if str(exc) != 'no_seed_preview':
                raise
            # A hidden managed child can be missing from ListThreads even when
            # ReadThread serves metadata. Never widen this to older children.
            tid, parent = missing_preview.popitem()
            candidate = _match_metadata(authorize, deadline, {tid:fork._id(parent)}, stats)
            if candidate:
                matching.add(candidate)
    if matching != recent:
        raise backend.Unavailable('unverified_seed_preview')
    return matching.pop()


def _created_in_window(row, start):
    raw = row.get('createdAt', row.get('created_at'))
    if raw is None or row.get('created_at', raw) != raw:
        return False
    try:
        if isinstance(raw, str) and not raw.isdecimal():
            return _in_window(start, raw)
        ts = float(raw)
        if ts > 10**11:
            ts /= 1000
        return start.timestamp() <= ts <= min(time.time()+30, start.timestamp()+900)
    except (ValueError, TypeError, OverflowError, backend.Unavailable):
        return False


def _find_source(authorize, deadline, stats, *, created_since=None):
    # Stay origin-filtered across sparse pages. Never inspect arbitrary chat contents.
    request = {'limit': 50, 'originators': {'values': list(fork._ORIGINS)}}
    seen, candidates = set(), set()
    stats.update(pages=0, rows=0, dot_children=0, seed_previews=0)
    for _ in range(12):
        page = fork._rpc(authorize, 'ListThreads', request, deadline)
        data = page.get('data')
        threads = data.get('values') if isinstance(data, dict) else page.get('threads')
        if data == {} and 'threads' not in page:
            threads = []  # protobuf repeated field omitted on an empty result
        if not isinstance(threads, list) or len(threads) > 50:
            raise backend.Unavailable('invalid_source_page')
        stats['pages'] += 1
        stats['rows'] += len(threads)
        for row in threads:
            if (not fork._dot_origin(row) or not row.get('parentThreadId')
                    or row.get('parent_thread_id', row['parentThreadId']) != row['parentThreadId']
                    or row.get('forkedFromId') or row.get('forked_from_id')):
                continue
            stats['dot_children'] += 1
            if (row.get('preview') == fork._SEED_TASK
                    and (created_since is None or _created_in_window(row, created_since))):
                candidates.add(fork._id(row.get('id')))
                stats['seed_previews'] = len(candidates)
        cursor = page.get('nextCursor') or page.get('next_cursor')
        if not cursor:
            break
        if not isinstance(cursor, str) or len(cursor) > 4096 or cursor in seen:
            raise backend.Unavailable('invalid_source_cursor')
        seen.add(cursor)
        request['cursor'] = cursor
    else:
        raise backend.Unavailable('source_scan_incomplete')
    if not candidates:
        raise backend.Unavailable('no_seed_preview' if created_since is None else 'no_new_dot_child')
    if len(candidates) != 1:
        raise backend.Unavailable('explicit_source_required')
    return candidates.pop()


def _existing_source(authorize, deadline, stats, limit=100):
    """Read only managed child metadata, without assuming attachment == creation.

    Do not open turn history here. A candidate must be unique across the complete
    inventory, have the expected parent, and match the entire inert preview.
    """
    if not 1 <= limit <= 200:
        raise backend.Unavailable('invalid_inventory_limit')
    children = {}
    for row in _primary_children(authorize, deadline, stats, datetime.now().astimezone()):
        if row.get('is_dot_managed') is not True:
            continue
        tid, parent = fork._id(row['thread_id']), fork._id(row['parent_thread_id'])
        if tid == parent or tid in children:
            raise backend.Unavailable('invalid_inventory')
        children[tid] = parent
    if len(children) > limit:
        raise backend.Unavailable('inventory_too_large')
    candidate = _match_metadata(authorize, deadline, children, stats)
    if not candidate:
        raise backend.Unavailable('no_seed_preview')
    return candidate


def _match_metadata(authorize, deadline, children, stats):
    stats.update(metadata_scanned=0, metadata_missing=0, preview_available=0,
                 eligible_origins=0, seed_previews=0)
    matches = []
    for tid, parent in children.items():
        stats['metadata_scanned'] += 1
        try:
            reply = fork._rpc(authorize, 'ReadThread', {'threadId': tid}, deadline)
        except backend.Unavailable as exc:
            if str(exc) != 'provider_http_404':
                raise
            stats['metadata_missing'] += 1
            continue
        if fork._identity(reply, 'thread') != tid:
            raise backend.Unavailable('identity_mismatch')
        thread = reply.get('thread', {})
        fork._scope(thread, tid)
        stats['preview_available'] += int(isinstance(thread.get('preview'), str))
        if (not fork._dot_origin(thread) or reply.get('archived', False) is not False
                or thread.get('forkedFromId') or thread.get('forked_from_id')
                or thread.get('parentThreadId') != parent or thread.get('parent_thread_id', parent) != parent):
            continue
        stats['eligible_origins'] += 1
        if thread.get('preview') == fork._SEED_TASK:
            matches.append(tid)
            stats['seed_previews'] += 1
    if len(matches) > 1:
        raise backend.Unavailable('explicit_source_required')
    return matches[0] if matches else None


def _text_only(tid, row):
    # Missing evidence is not an empty capability list. This field is unconfirmed
    # on the hosted service; do not infer a safe scope from UpdateConfig success.
    return row.get('id') == tid and row.get('nativeTools') == {'values': []}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['login', 'login-status', 'check-source', 'probe', 'verify'],
                        help='probe runs one authorized cycle; verify needs two fresh children, no retries')
    profiles = parser.add_mutually_exclusive_group()
    profiles.add_argument('--dot-login', action='store_true',
                          help='Use the initial dedicated ChatGPT login. Never use the Codex pool.')
    profiles.add_argument('--other-login', action='store_true',
                          help='Use a separate profile that must differ from the initial Dot binding.')
    parser.add_argument('--existing', type=int, nargs='?', const=100, metavar='LIMIT',
                        help='Opt into a metadata-only scan of up to LIMIT managed children (default 100, max 200) '
                             'before verifying the one exact READY match. Never a room request.')
    parser.add_argument('--seed-since', help='ISO timestamp with offset of one authorized READY request; '
                       'only inspect the unique new managed child in its 15-minute window')
    args = parser.parse_args()
    stage = 'authorization'
    adapter = None
    completed = 0
    stats = {}
    try:
        token = os.environ.pop('OTORII_SERVICE_TOKEN', None)
        source = os.environ.pop('OTORII_SOURCE_ID', None)
        if args.action in ('login', 'login-status'):
            if token or source or args.dot_login or args.seed_since is not None or args.existing is not None:
                raise backend.Unavailable('conflicting_authorization')
            if args.action == 'login':
                login.sign_in(other=args.other_login)
            else:
                login.authorize(other=args.other_login)
            print(json.dumps({'profile': 'dot-other' if args.other_login else 'dot',
                              'signed_in': True, 'dot_access_verified': False}))
            return 0
        if args.dot_login or args.other_login:
            if token:
                raise backend.Unavailable('conflicting_authorization')
            authorize = login.authorize(other=args.other_login)
        elif token:
            def authorize():
                return 'Bearer ' + token
        else:
            raise backend.Unavailable('authorization_unavailable')

        stage = 'source'
        deadline = time.monotonic() + (240 if args.existing is not None else 45)
        if args.existing is not None:
            if source or args.seed_since is not None or not (args.dot_login or args.other_login):
                raise backend.Unavailable('invalid_seed_selection')
            tid = _existing_source(authorize, deadline, stats, args.existing)
        elif args.seed_since is not None:
            if source or not (args.dot_login or args.other_login):
                raise backend.Unavailable('invalid_seed_selection')
            tid = _recent_source(authorize, deadline, stats, args.seed_since)
        else:
            tid = fork._id(source) if source else _find_source(authorize, deadline, stats)
        adapter = fork.ForkLauncher(authorize=authorize, source_id=tid, model=_MODEL,
                                    verify_text_scope=_text_only,
                                    managed_snapshot=_managed_snapshot if args.dot_login or args.other_login else None)
        if args.action == 'check-source':
            adapter.check_source(deadline)
            print(json.dumps({'stage': stage, 'seed_verified': True, 'fork_requested': False, 'scan': stats}))
            return 0
        # Reuse only the launcher (and its duplicate-ID guard), never a child or
        # the local ledger. A failed or uncertain cycle aborts the entire check.
        for _ in range(2 if args.action == 'verify' else 1):
            stage = 'launch'
            with adapter.session(_SESSION_ROOT) as worker:
                stage = 'task'
                answer = worker.send('1+1', request_id='arithmetic')['result']
                if answer.strip() != '2':
                    raise backend.Unavailable('answer_mismatch')
                stage = 'close'
            if adapter.cleanup_pending:
                raise backend.Unavailable('cleanup_pending')
            completed += 1
        print(json.dumps({'answer': '2', 'closed': True, 'completed_cycles': completed,
                          'fallback': False, 'requested_model': _MODEL, 'verified_model': None}))
        return 0
    except Exception as exc:
        # Only fixed local reason codes. Never return remote bodies or identifiers.
        reason = str(exc) if isinstance(exc, backend.Unavailable) else 'unexpected_failure'
        if reason == 'launch_failed' and isinstance(exc.__context__, backend.Unavailable):
            reason = str(exc.__context__)
        print(json.dumps({'stage': stage, 'reason': reason, 'scan': stats,
                          'completed_cycles': completed, 'fallback': False,
                          'cleanup_pending': bool(adapter and adapter.cleanup_pending)}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

"""Owner-interactive ChatGPT login (private browser window) and pinned refresh in a dedicated CLI-shaped home."""
import contextlib
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import time

from claude.skills.dot.scripts import dot_refresh

from . import backend, fork


PRIMARY = 'login'
# Pool accounts after the first: login-2, login-3, ... (login-other stays the experiment profile).
_POOL_NAME = re.compile(r'^login-([2-9]|[1-9][0-9])$')


def _pool_name(name):
    return name == PRIMARY or bool(_POOL_NAME.fullmatch(name or ''))


def profile(*, other=False, name=None):
    if name is not None:
        if not _pool_name(name):
            raise backend.Unavailable('unsafe_dot_profile')
        return dot_refresh.profile_root() / name
    return dot_refresh.profile_root() / ('login-other' if other else PRIMARY)


def _order(name):
    return 1 if name == PRIMARY else int(name.split('-', 1)[1])


def accounts(root=None):
    """Pool profiles that finished sign-in (auth.json and the confirmed pin), in pool order."""
    root = dot_refresh.profile_root() if root is None else root
    try:
        names = [p.name for p in root.iterdir() if _pool_name(p.name) and p.is_dir()]
    except OSError:
        return []
    return sorted((n for n in names if (root / n / 'auth.json').is_file() and (root / n / 'account.sha256').is_file()),
                  key=_order)


def next_name():
    """The profile a new pool account signs in to: the lowest login-N without a confirmed pin."""
    root = dot_refresh.profile_root()
    if not (root / PRIMARY / 'account.sha256').exists():
        return PRIMARY   # the first login was removed: signing in again restores it, not a new login-N
    for n in range(2, 100):
        if not (root / ('login-%d' % n) / 'account.sha256').exists():
            return 'login-%d' % n
    raise backend.Unavailable('dot_pool_full')


def _check(home):
    # No alias into the default credentials, another profile or shared keyring.
    if ((home.name != 'login-other' and not _pool_name(home.name)) or
            home.resolve() != dot_refresh.profile_root().resolve() / home.name):
        raise backend.Unavailable('unsafe_dot_profile')
    for path in (home / 'auth.json', home / 'account.sha256'):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.resolve() != home.resolve() / path.name
                or info.st_size > 256 * 1024):
            raise backend.Unavailable('unsafe_dot_profile')


class ExpiringLogin(backend.Unavailable):
    """Preserve the countdown for the dashboard without returning a credential."""
    def __init__(self, expiry):
        super().__init__('dot_login_expiring')
        self.expiry = expiry if math.isfinite(expiry) else None


def _validate(data, *, refresh=False):
    """Validate the grant itself, including browser candidates that have never been on disk."""
    from .. import codex_login

    try:
        grant = data['tokens']
        account = fork._id(grant['account_id'])
        claims = codex_login._jwt_payload(grant['access_token'])
        expiry = claims['exp']
        if (data.get('auth_mode', 'chatgpt') != 'chatgpt'
                or claims.get(codex_login.AUTH_CLAIM, {}).get('chatgpt_account_id') != account
                or codex_login._identity(grant)['account_id'] != account
                or not math.isfinite(expiry)):
            raise ValueError
    except (backend.Unavailable, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        raise backend.Unavailable('dot_login_invalid') from None
    if expiry <= time.time() + dot_refresh.MARGIN and not (refresh and grant.get('refresh_token')):
        raise ExpiringLogin(expiry)
    return account, expiry


def _credentials(home, *, bound=False, other=False, refresh=False):
    def validate(data):
        nonlocal expiry
        account, expiry = _validate(data, refresh=refresh)
        if (bound or refresh) and _bound(home) != _pin(account):
            raise backend.Unavailable('dot_account_changed')
        if other:
            _require_other(account)
        return expiry

    expiry = None
    _check(home)
    try:
        if refresh:
            data = dot_refresh.current(home, validate)
        else:
            data = json.loads((home / 'auth.json').read_text(encoding='utf-8'))
            validate(data)
        grant = data['tokens']
        return ('Bearer ' + grant['access_token'], grant['account_id']), expiry
    except dot_refresh.RefreshError as exc:
        key = exc.cause if exc.reason == 'cooldown' and getattr(exc, 'cause', None) else exc.reason
        reason = {'busy': 'dot_refresh_busy', 'network': 'dot_refresh_network',
                  'tls': 'dot_refresh_tls', 'invalid': 'dot_login_invalid'}.get(key, 'dot_refresh_failed')
        raise backend.Unavailable(reason) from None
    except FileNotFoundError:
        raise backend.Unavailable('dot_login_required') from None
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        raise backend.Unavailable('dot_login_invalid') from None


def _pin(account):
    return hashlib.sha256(account.encode('ascii')).hexdigest()


def _bound(home):
    _check(home)
    try:
        bound = (home / 'account.sha256').read_text(encoding='ascii')
    except FileNotFoundError:
        raise backend.Unavailable('dot_login_unbound') from None
    except UnicodeError:
        raise backend.Unavailable('invalid_dot_binding') from None
    if len(bound) != 64 or any(c not in '0123456789abcdef' for c in bound):
        raise backend.Unavailable('invalid_dot_binding')
    return bound


def _require_other(account):
    # Compare against the original owner-confirmed pin, not the rotating Codex pool.
    if _pin(account) == _bound(profile()):
        raise backend.Unavailable('same_dot_account')


def _require_distinct(account, name):
    # One ChatGPT account per pool profile: a second copy would share the same usage limit.
    pin = _pin(account)
    for other in accounts():
        if other != name and _bound(profile(name=other)) == pin:
            raise backend.Unavailable('same_dot_account')


def authorize(*, other=False, name=None):
    home = profile(other=other, name=name)
    credentials, expiry = _credentials(home, bound=True, other=other, refresh=True)

    def get_auth():
        nonlocal credentials, expiry
        if expiry <= time.time() + dot_refresh.MARGIN:
            credentials, expiry = _credentials(home, bound=True, other=other, refresh=True)
        return credentials

    return get_auth


def email(name):
    """The signed-in address of a pool profile for the owner's dashboard (no refresh, no token returned)."""
    from .. import codex_login

    home = profile(name=name)
    _check(home)
    try:
        data = json.loads((home / 'auth.json').read_text(encoding='utf-8'))
        return codex_login._identity(data['tokens'])['email']
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


LOGIN_TIMEOUT_S = 300


def _browser_login(home, opener=None):
    """The Codex CLI's ChatGPT sign-in (same OAuth client, PKCE and localhost:1455 callback), opened in a
    private browser window like the dashboard's Codex/Claude account add: the browser's signed-in ChatGPT
    session must not pick the account. Return an in-memory candidate in the CLI's auth.json shape."""
    from .. import claude_login, codex_login

    grant = {}

    def on_tokens(tokens):
        grant.update(tokens)
        return codex_login._identity(tokens)

    def default_opener(url):
        if claude_login.open_private_window(url):
            return True
        import webbrowser   # no Chrome/Edge/Brave found: the default browser, as the CLI did
        return webbrowser.open(url)

    # Check the bridge's CA before opening the browser. The callback hides exchange errors.
    context = dot_refresh.https_context() if dot_refresh.context_factory is not None else None
    manager = codex_login.LoginManager(dot_refresh.CLIENT_ID, 'https://auth.openai.com/oauth/token',
                                       opener=opener if opener is not None else default_opener,
                                       on_tokens=on_tokens, timeout=LOGIN_TIMEOUT_S, tls_context=context)
    try:
        started = manager.begin()
    except codex_login.LoginError:
        raise backend.Unavailable('dot_login_port_busy') from None
    deadline = time.monotonic() + LOGIN_TIMEOUT_S + 5
    while True:
        state = manager.poll(started['login_id'])
        if state['state'] != 'pending':
            break
        if time.monotonic() > deadline:
            manager.cancel(started['login_id'])
            raise subprocess.TimeoutExpired('dot-login', LOGIN_TIMEOUT_S)
        time.sleep(0.25)
    if state['state'] != 'done' or not grant.get('access_token'):
        if state.get('error') == 'login timed out':
            raise subprocess.TimeoutExpired('dot-login', LOGIN_TIMEOUT_S)
        if state.get('error') == codex_login.TOKEN_CERTIFICATE_ERROR:
            raise backend.Unavailable('dot_refresh_tls')
        raise backend.Unavailable('dot_login_failed')
    tokens = {'id_token': grant.get('id_token'), 'access_token': grant['access_token'],
              'refresh_token': grant.get('refresh_token'),
              'account_id': codex_login._identity(grant)['account_id']}
    return {'auth_mode': 'chatgpt', 'OPENAI_API_KEY': None, 'tokens': tokens}


def sign_in(*, other=False, name=None, reauth=False, opener=None):
    if other:
        _bound(profile())
    home = profile(other=other, name=name)
    _check(home)
    home.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    home.mkdir(mode=0o700, exist_ok=True)
    lock = dot_refresh.locked(home, wait=False)
    try:
        lock.__enter__()
    except (BlockingIOError, PermissionError):
        raise backend.Unavailable('dot_login_busy') from None
    with contextlib.ExitStack() as held:
        held.push(lock)
        _sign_in(home, other, reauth=reauth, opener=opener)


def _sign_in(home, other, reauth=False, opener=None):
    pin = home / 'account.sha256'
    existing = _bound(home) if pin.exists() else None
    if existing is not None and (home / 'auth.json').exists() and not reauth:
        try:
            _credentials(home, bound=True, other=other)
        except backend.Unavailable as exc:
            if str(exc) not in ('dot_login_expiring', 'dot_account_changed', 'dot_login_invalid', 'dot_login_required'):
                raise
        else:
            raise backend.Unavailable('dot_login_exists')

    try:
        candidate = _browser_login(home, opener=opener)
    except subprocess.TimeoutExpired:
        raise backend.Unavailable('dot_login_timeout') from None
    account, _ = _validate(candidate)
    if existing is not None and _pin(account) != existing:
        raise backend.Unavailable('dot_account_changed')
    refresh_token = candidate['tokens'].get('refresh_token')
    if not isinstance(refresh_token, str) or not refresh_token:
        raise backend.Unavailable('dot_login_invalid')
    if other:
        _require_other(account)
    elif _pool_name(home.name):
        _require_distinct(account, home.name)

    # Publish only an owner-confirmed grant. A new pin is the last step of first sign-in.
    dot_refresh._save(home / 'auth.json', candidate)
    (home / 'refresh.failed').unlink(missing_ok=True)
    if existing is None:
        dot_refresh._atomic_write(pin, _pin(account))
    _credentials(home, bound=True, other=other)

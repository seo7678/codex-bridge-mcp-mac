"""OpenDesign Go: one separately keyed, opt-in DeepSeek Auto reserve."""
import os
from pathlib import Path
import re

from .opencode_auth import OpenCodeAccountStore, OpencodeAuthError

BASE_URL = 'https://amr-link.open-design.ai/v1'
MODEL = 'deepseek-v4.1-flash-1214'
ROUTE = 'opendesign-go'
ACCOUNT = 'od-go'


class Store(OpenCodeAccountStore):
    # Same locking, ACL and atomic rotation as the other gateways. No shared
    # key namespace, env override, OpenCode pool or background discovery.
    STORE_TYPE = 'opendesign-go-account-v1'
    LABEL = 'OpenDesign Go'
    ID_PREFIX = 'od-'
    ID_RE = re.compile(r'^od-go$')

    @classmethod
    def default_directory(cls):
        home = os.environ.get('CODEX_BRIDGE_HOME') or Path.home() / '.codex-bridge'
        return Path(home) / 'opendesign-accounts'

    def get(self, account_id=ACCOUNT):
        return super().get(account_id)

    def configured(self):
        return bool(self._read(ACCOUNT))

    def save(self, key):
        if not self.configured():
            return self.add_account(key, label=self.LABEL, account_id=ACCOUNT)
        return self.replace_key(ACCOUNT, key)


def events(body, auth):
    """The Chat Completions adapter is shared; only the destination owns auth."""
    from . import opencode
    try:
        yield from opencode.iter_events(body, auth, attempts=1,
                                        base_url=BASE_URL, wire_model=MODEL)
    except opencode.OpencodeError as exc:
        # Never forward gateway text that might echo a credential or user data.
        raise opencode.OpencodeError(exc.status, 'OpenDesign Go HTTP %s' % exc.status,
                                     kind=exc.kind, retry_after_s=exc.retry_after_s) from None
    except OpencodeAuthError:
        raise OpencodeAuthError('OpenDesign Go API key unavailable') from None

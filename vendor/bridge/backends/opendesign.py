"""OpenDesign Go: one separately keyed, opt-in DeepSeek Auto reserve."""
import os
from pathlib import Path
import re

from .opencode_auth import OpenCodeAccountStore, OpencodeAuthError

BASE_URL = 'https://amr-link.open-design.ai/v1'
MODEL = 'deepseek-v4.1-flash-eco-1214'
MEDIA_MODEL = 'deepseek-v4.1-flash-1214'
MODELS = (MODEL, MEDIA_MODEL)
ROUTE = 'opendesign-go'
ACCOUNT = 'od-go'
_TEXT_BLOCKS = frozenset(('text', 'thinking', 'redacted_thinking', 'tool_use', 'tool_result'))


def has_non_text_input(body):
    """True when ``body`` carries any non-text attachment (image, document, etc.)."""
    if not isinstance(body, dict):
        return False
    for msg in body.get('messages') or ():
        content = msg.get('content') if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get('type')
            if btype and btype not in _TEXT_BLOCKS:
                return True
            if btype == 'tool_result' and isinstance(block.get('content'), list):
                for sub in block['content']:
                    if (isinstance(sub, dict) and sub.get('type')
                            and sub.get('type') not in _TEXT_BLOCKS):
                        return True
    return False


def model_for_body(body):
    """Text-only turns ride Eco; turns with non-text attachments use the original multimodal build."""
    return MEDIA_MODEL if has_non_text_input(body) else MODEL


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


def events(body, auth, wire_model=None):
    """The Chat Completions adapter is shared; only the destination owns auth."""
    from . import opencode
    target = wire_model or model_for_body(body)
    try:
        yield from opencode.iter_events(body, auth, attempts=1,
                                        base_url=BASE_URL, wire_model=target)
    except opencode.OpencodeError as exc:
        # Never forward gateway text that might echo a credential or user data.
        raise opencode.OpencodeError(exc.status, 'OpenDesign Go HTTP %s' % exc.status,
                                     kind=exc.kind, retry_after_s=exc.retry_after_s) from None
    except OpencodeAuthError:
        raise OpencodeAuthError('OpenDesign Go API key unavailable') from None

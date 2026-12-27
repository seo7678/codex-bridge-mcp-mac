"""CommandCode: identity and route facts. The serving wire is NOT here yet.

This module exists so that a name the registry now carries cannot be answered
by the wrong wallet. Six ``commandcode`` rows are registered (2026-09-19) but
no leg serves them, and without a predicate that says "this name belongs to
CommandCode" every ``claude-commandcode-*`` alias resolved to ``passthrough``
-- which is the caller's own Anthropic credentials. A name that silently bills
somebody else's wallet is worse than a name that refuses, so the predicate
lands before the leg and the dispatcher refuses in between.

Why a prefix and not the bare wire id, for the same reason OpenCode does it
(see ``opencode.is_opencode_model``): this gateway's catalog carries names
other legs of this bridge already route -- Claude Opus 5, GPT-6 Astra, Gemini
Flash, and the same DeepSeek and Muse Spark ids the OpenCode leg sells. A
bare-name predicate would hijack that traffic the moment discovery learned
those ids. The prefix is the only thing that says the operator meant this
gateway, and the registry enforces the canonical spelling
(``model_registry._ROUTE_PREFIX``).

Wire facts, from CommandCode's own docs (2026-09-19, no key held, zero
requests made):

* base ``https://api.commandcode.ai/provider/v1``
* ``Authorization: Bearer <key>``, or ``x-api-key`` on the Anthropic route
* routes ``/chat/completions``, ``/responses``, ``/messages`` (Anthropic
  Messages compatible), plus ``GET /models``, whose ``supported_endpoints``
  field says which of them a given model answers on -- so a row's protocol is
  a discovered fact rather than a guess.
* ``x-cmd-zdr: 1`` opts one request out of retention. It is a routing FILTER,
  not a selector: with it set the request reaches only zero-retention
  upstreams and fails ``422 cmd_zdr_no_providers`` rather than quietly
  downgrading. Default OFF here -- it costs more, the amount is not knowable
  before the request, and it is the request's choice, not this module's.

The data boundary that comes with those facts is recorded on the registry rows
themselves (``disclosure.advisory_note``), because that is what the operator is
shown before acknowledging a row.
"""

BASE_URL = "https://api.commandcode.ai/provider/v1"

#: Bridge route prefix. A row's alias must be exactly this plus its lowercased
#: wire id; ``model_registry`` fails a row that spells it any other way.
ALIAS_PREFIX = "claude-commandcode-"

#: Request header that opts a single request out of retention. Never set by
#: default: see the module docstring.
RETENTION_HEADER = "x-cmd-zdr"

#: Route paths, keyed by the protocol name the registry uses for them.
ROUTES = {
    "openai-chat-completions": "/chat/completions",
    "openai-responses": "/responses",
    "anthropic-messages": "/messages",
}

CATALOG_PATH = "/models"


def is_commandcode_model(model):
    """Router predicate: the ``claude-commandcode-`` alias and NOTHING else.

    Bare wire ids are deliberately not matched -- see the module docstring for
    why that would hijack other legs' traffic.
    """
    if not isinstance(model, str):
        return False
    return model.strip().startswith(ALIAS_PREFIX)


def wire_model(model):
    """The gateway's own id for a bridge alias, or None if not ours."""
    if not is_commandcode_model(model):
        return None
    return model.strip()[len(ALIAS_PREFIX):] or None


def leg_installed():
    """Whether a serving leg exists for this provider.

    True since ``proxy._handle_commandcode`` landed. The dispatcher still asks
    rather than inferring from a branch's existence, so "no leg" stays an
    answer the code states -- and flipping this back is the kill switch if the
    leg ever has to be taken out of service without reverting it.
    """
    return True

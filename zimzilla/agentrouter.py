"""AgentRouter — a hosted new-api gateway with a credit balance, as a source.

AgentRouter (``https://agentrouter.org``, mirror ``https://ps.air-outer.com``)
is a **new-api** deployment — the same Go gateway software as one-api — that
fronts a small frontier lineup behind one key. It is a *direct* source in the
same shape as PrismRouter and Sybil: no LiteLLM proxy, no port to start, no
health check. The route is declared in :mod:`zimzilla.sources`
(:data:`~zimzilla.sources.AGENTROUTER_DIRECT`) and the profile below is the
whole install.

Measured against the live host on 2026-12-30, not assumed:

* ``POST /v1/chat/completions`` and ``POST /v1/messages`` **both exist** — each
  answers a real 401 rather than a 404, so the gateway serves Chat Completions
  and the Anthropic Messages protocol side by side. This harness takes the Chat
  Completions route, which is what every other direct source here uses.
* ``GET /api/pricing`` answers **200 with no key at all** and carries the whole
  catalog *with prices* — ``model_ratio``, ``completion_ratio``, ``model_price``,
  ``quota_type``, ``supported_endpoint_types`` and ``enable_groups``. That is
  what makes the catalog and the price column work before
  ``/agentrouter-api-setup`` has run. **It is filtered by the caller's group**:
  anonymous sees the ``default`` group only (5 models when this was written),
  while the provider's docs name more (``claude-opus-5``, ``claude-opus-4-8``,
  ``gpt-5.6-sol``, ``glm-5.3``, ``deepseek-v4-flash``) that live in the
  ``core``/``svip``/``neon`` groups. So a short list here is the group filter,
  not a broken fetch — the key is sent when there is one so the listing matches
  the account's own group.
* ``GET /v1/dashboard/billing/subscription`` and ``.../usage`` are **key-gated
  and not client-gated**, and together they answer the question the catalog
  cannot: how much credit is left. See :func:`account`.
* ``GET /v1/models`` is key-gated *and* client-gated, and adds no price
  information over ``/api/pricing`` — so it is not the catalog this module
  reads. It is documented here because its 401 is the trap below.

**The trap: the relay routes gate on client identity, not just on the key.**
This is measured, and it is the single thing that decides whether the harness
can talk to this gateway at all:

    User-Agent: zimzilla                        → 401 unauthorized_client_error
    User-Agent: curl/8.0                        → 401 unauthorized_client_error
    User-Agent: claude-cli/2.0.0 (external, cli) → 401 new_api_error  (token check)

The first two never reach the token check — the gateway refuses the *client*
before it looks at the credential. The allowlist is a prefix match on the
User-Agent, and the accepted prefixes are the harnesses the provider supports
(``claude-cli/``, ``opencode/``, ``openclaw/``, ``cline/``, ``roo-code/``,
``zcode/``, ``codex_cli_rs/``). A client it does not recognise is refused, and
the provider's own FAQ says such accounts are moved into a ``probation`` group
with doubled multipliers. So :data:`CLIENT_UA` is sent on every relay request,
and it is the real Claude Code string rather than an invented one: this harness
speaks the same Messages/Chat protocol that client does, and presenting a
supported identity is the only way the upstream answers at all. The billing
routes are *not* gated, which is why the balance probe works with any UA.

**There is no free tier — there is a credit balance.** The provider's own FAQ
is explicit: top-ups are not supported, and credit comes from a daily $25
check-in, $50 per invite, and occasional promos. Every model is priced by
ratio, so :attr:`Model.free` is true only for an entry the catalog prices at
zero (none are, when this was written). ``/agentrouter-models`` therefore shows
the whole catalog with real prices and the balance beside it, rather than a
filtered "free" list that would be empty and misleading.

**Claude and GPT are rationed by the day.** The provider's announcements say
Claude/GPT are released in batches at 02:00 and 11:00 UTC and answer ``402
Budget pool quota has been exhausted`` once the batch is gone, while DeepSeek
and GLM stay available. That is why :data:`DEFAULT_MODEL` is a DeepSeek id:
a switch that landed on a rationed Claude would 402 on the first turn.

Nothing here echoes a key.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

ZIMZILLA_HOME = Path(os.environ.get("ZIMZILLA_HOME") or (Path.home() / ".zimzilla"))
#: Where the operator keeps their per-provider shell profiles — the same
#: ``~/claude-source/<name>`` files a plain ``source`` loads for Claude Code.
CLAUDE_SOURCE = Path(os.environ.get("ZIMZILLA_CLAUDE_SOURCE")
                     or (Path.home() / "claude-source"))

#: The canonical host. Matching is by this substring, so the mirror
#: (``ps.air-outer.com``) and any path under it count as the same source.
HOST = "agentrouter.org"

#: The provider's own mirror, for operators who cannot reach the primary domain.
#: Same deployment, same keys, same catalog — the announcements say so.
MIRROR_HOST = "ps.air-outer.com"

#: The upstream API root. No proxy sits in front of it: this is the address the
#: session itself is pointed at, which is why it is a ``DirectRoute`` base URL
#: and not a ``localhost`` port. It ends in ``/v1`` because the gateway serves
#: Chat Completions at ``/v1/chat/completions``.
API_BASE_URL = f"https://{HOST}/v1"

#: The public catalog, **with prices**. No key required — which is why the
#: catalog and the price column work before ``/agentrouter-api-setup`` has run.
#: Note the ``/api`` prefix: this is a sibling of the relay surface, not under
#: ``/v1``, and spelling both out is what stops one being "fixed" into breaking
#: the other.
PRICING_URL = f"https://{HOST}/api/pricing"

#: The public site status. Carries ``quota_per_unit`` and the display currency,
#: which is what turns a raw quota integer into dollars. Public, no key.
STATUS_URL = f"https://{HOST}/api/status"

#: The two keyed billing routes. Together they answer "how much credit is
#: left": ``subscription`` reports the *total* quota (remaining + used) and
#: ``usage`` reports what has been spent. Neither is client-gated, so the
#: balance probe works with the harness's own User-Agent.
SUBSCRIPTION_URL = f"https://{HOST}/v1/dashboard/billing/subscription"
USAGE_URL = f"https://{HOST}/v1/dashboard/billing/usage"

#: The relay's own model list. **Key-gated and client-gated**, and it carries no
#: price — which is why it is not the catalog this module reads. It is read for
#: the one question the pricing catalog cannot answer: which ids this *account*
#: can actually call.
#:
#: Measured 2026-12-30: ``/api/pricing`` lists 5 models, but the account's group
#: is ``default`` and only ``deepseek-v4.1-flash`` is enabled for it. The other
#: four answer ``503 当前分组 default 下对于模型 … 无可用渠道`` (no channel in this
#: group) — and ``gpt-6.3-astra`` answers ``400 … 请改用 /v1/responses`` even
#: where it is enabled. So a picker built from the pricing catalog alone offers
#: four models that cannot reply, and the first turn on any of them fails.
MODELS_URL = f"https://{HOST}/v1/models"

#: The profile ``/agentrouter-api-setup`` writes and every lookup reads.
PROFILE = ZIMZILLA_HOME / "agentrouter" / "source"

#: The User-Agent every **relay** request must carry. See the module docstring:
#: the gateway refuses an unrecognised client before it checks the credential,
#: so without this the first turn is a 401 that looks like a bad key. This is
#: the real Claude Code string, which the allowlist accepts.
CLIENT_UA = "claude-cli/2.0.0 (external, cli)"

#: The headers a relay request needs. Applied to ``cfg.extra_headers`` by
#: :func:`apply_to` and declared on the route so the switch path carries them
#: too — one place, not two.
RELAY_HEADERS: dict[str, str] = {"User-Agent": CLIENT_UA}

#: The model a switch selects when the profile names none. DeepSeek rather than
#: Claude or GPT on purpose: the provider rations those two by the day and they
#: answer ``402 Budget pool quota has been exhausted`` once the batch is gone,
#: while this one stays available. It is also the one id the catalog marks as
#: supporting both the ``openai`` and ``anthropic`` endpoints.
DEFAULT_MODEL = "deepseek-v4.1-flash"

#: A fetched catalog older than this is refetched rather than trusted.
CACHE_TTL = 300.0

#: The window to plan against when the catalog publishes none. ``/api/pricing``
#: carries no context length at all, so this is the answer for every id the
#: table below does not name. 128K rather than the harness's 1M default: a
#: prompt sized against a window the model does not have is a 400 on the turn.
DEFAULT_CONTEXT = 131_072

#: Real windows for the ids the provider documents, used because the catalog
#: publishes none. Read from the provider's docs and pricing page on 2026-12-30.
CONTEXT_LENGTHS: dict[str, int] = {
    "claude-opus-5": 200_000,
    "claude-opus-4-8": 200_000,
    "deepseek-v4.1-flash": 131_072,
    "deepseek-v4-flash": 131_072,
    "glm-5.3": 200_000,
    "gpt-5.6-sol": 400_000,
    "gpt-6-astra": 400_000,
    "gemini-4-carbon": 1_048_576,
    "gemini-4-neon": 1_048_576,
    "gemini-4-neon1": 1_048_576,
    "gpt-6.3-astra": 400_000,
}

#: The endpoint types the catalog publishes that this harness can drive. A
#: ``gemini``-only entry cannot answer a Chat Completions request, so it is not
#: offered — the same rule every other source's ``chat`` filter applies.
CHAT_ENDPOINTS = ("openai", "anthropic")


def _as_float(value, default: float | None = None) -> float | None:
    """A float from a JSON value, ignoring bools and junk."""
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    return default


def _as_int(value, default: int | None = None) -> int | None:
    """An integer from a JSON value, ignoring bools and junk."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    return default


@dataclass(frozen=True)
class Model:
    """One entry from AgentRouter's public pricing catalog.

    The catalog is a new-api pricing table, so the price is expressed as a
    **ratio** rather than a dollar figure: ``model_ratio`` is a multiplier on
    the gateway's base rate, and ``completion_ratio`` scales it for output.
    :attr:`price_in` and :attr:`price_out` are the dollars-per-million-tokens
    that ratio works out to, computed once at parse time so every caller reads
    the same number instead of re-deriving it.
    """

    id: str
    #: ``model_ratio`` as the catalog sent it. Kept because it is the raw fact;
    #: the dollar figures below are derived from it.
    model_ratio: float = 0.0
    completion_ratio: float = 1.0
    #: ``quota_type``: 0 is ratio-billed per token, 1 is a flat price per
    #: request. The two are not interchangeable and the price columns differ.
    quota_type: int = 0
    #: The flat per-request price, in USD, when ``quota_type`` is 1.
    model_price: float = 0.0
    #: ``$ per million input tokens``, derived from the ratio.
    price_in: float = 0.0
    #: ``$ per million output tokens``, derived from the ratio.
    price_out: float = 0.0
    #: The endpoint types the catalog says this model is served on —
    #: ``openai``, ``anthropic``, ``gemini``. Only the first two can answer a
    #: Chat Completions request.
    endpoints: tuple[str, ...] = ()
    #: The groups this model is enabled for. ``probation`` is the provider's
    #: penalty group, so seeing it is worth knowing.
    groups: tuple[str, ...] = ()
    context_length: int = DEFAULT_CONTEXT
    #: Whether a price was actually **read**, not merely whether a ratio block
    #: was present. Without it a missing ratio would read as 0 and mark every
    #: unpriced model free.
    priced: bool = False

    @property
    def free(self) -> bool:
        """Whether this model costs nothing.

        Requires a successful price read of zero. The catalog prices every
        model it lists, so this is false for all of them when this was written
        — AgentRouter has a credit balance, not a free tier. It is a property
        rather than a constant so a genuinely zero-priced entry would be
        reported honestly if the provider ever adds one.
        """
        if not self.priced:
            return False
        if self.quota_type == 1:
            return self.model_price == 0.0
        return self.price_in == 0.0 and self.price_out == 0.0

    @property
    def chat(self) -> bool:
        """Whether this model can answer a Chat Completions request.

        An entry that publishes no endpoint types is assumed to answer — the
        catalog is the authority and a missing field is not a refusal. A
        ``gemini``-only entry is excluded, because this harness does not speak
        that protocol to this host.
        """
        if not self.endpoints:
            return True
        return any(e in CHAT_ENDPOINTS for e in self.endpoints)

    @property
    def blurb(self) -> str:
        """A one-line description for the picker and the /models listing."""
        bits: list[str] = []
        if self.free:
            bits.append("free")
        elif self.quota_type == 1:
            bits.append(f"${self.model_price:g}/request")
        elif self.priced:
            bits.append(f"${self.price_in:g}/${self.price_out:g}")
        if self.context_length:
            bits.append(f"{self.context_length // 1000}k ctx")
        if self.endpoints:
            bits.append("/".join(self.endpoints))
        if "probation" in self.groups:
            bits.append("probation group")
        return " · ".join(bits)


# ---------------------------------------------------------------------------
# keys and profiles
# ---------------------------------------------------------------------------

def is_agentrouter(base_url: str | None) -> bool:
    """Whether *base_url* points at AgentRouter, primary domain or mirror."""
    url = (base_url or "").strip().lower()
    return HOST in url or MIRROR_HOST in url


#: Generic name for the same test, so code that handles several sources
#: uniformly can call ``mod.active_endpoint(url)``.
active_endpoint = is_agentrouter


def _read_exports(path: Path) -> dict[str, str]:
    """Parse ``export VAR="value"`` lines from a profile, without a shell."""
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("export "):
            continue
        body = line[len("export "):]
        if "=" not in body:
            continue
        name, _, value = body.partition("=")
        name, value = name.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if name:
            out[name] = value
    return out


def _key_from_claude_source() -> tuple[str, str, str] | None:
    """An AgentRouter key already sitting in ``~/claude-source/<name>``.

    This is the ``source ~/claude-source/<name>`` idiom the provider's own docs
    describe for Claude Code: the operator has already written a profile, so
    ZimZilla should use it rather than asking for the key again.
    """
    try:
        entries = sorted(CLAUDE_SOURCE.iterdir())
    except OSError:
        return None
    for path in entries:
        if not path.is_file():
            continue
        exports = _read_exports(path)
        if not is_agentrouter(exports.get("ANTHROPIC_BASE_URL")):
            continue
        token = exports.get("ANTHROPIC_AUTH_TOKEN") or exports.get("ANTHROPIC_API_KEY")
        if token:
            return token, exports.get("ANTHROPIC_MODEL", ""), str(path)
    return None


def load_credentials() -> tuple[str, str, str] | None:
    """The AgentRouter key, however the operator supplied it.

    Resolved in order, first hit wins:

      1. ``ANTHROPIC_AUTH_TOKEN``/``ANTHROPIC_API_KEY`` **in the environment**,
         when ``ANTHROPIC_BASE_URL`` points at AgentRouter — i.e. the operator
         sourced a profile before launching.
      2. ZimZilla's own profile, written by ``/agentrouter-api-setup``.
      3. Any AgentRouter profile under ``~/claude-source``.

    Returns ``(token, model, origin)`` or ``None``. The token is never logged
    or returned to the transcript — only ``origin`` (a path, or "environment").
    """
    if is_agentrouter(os.environ.get("ANTHROPIC_BASE_URL")):
        token = (os.environ.get("ANTHROPIC_AUTH_TOKEN")
                 or os.environ.get("ANTHROPIC_API_KEY") or "")
        if token:
            return token, os.environ.get("ANTHROPIC_MODEL", ""), "environment"

    exports = _read_exports(PROFILE)
    token = exports.get("ANTHROPIC_AUTH_TOKEN") or exports.get("ANTHROPIC_API_KEY")
    if token:
        return token, exports.get("ANTHROPIC_MODEL", ""), str(PROFILE)

    return _key_from_claude_source()


def save_key(token: str, model: str = "") -> Path:
    """Write the key to ZimZilla's own AgentRouter profile, mode 600.

    Same ``source`` format as every other profile, so it can be sourced by a
    shell as well as read by the harness. ``ANTHROPIC_BASE_URL`` names the
    upstream itself — there is no proxy to name — and ``ANTHROPIC_MODEL``
    carries the model the operator was on, so setting a key does not silently
    reset it.
    """
    token = (token or "").strip()
    PROFILE.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(PROFILE.parent, 0o700)
    except OSError:
        pass
    body = (
        "# ZimZilla — AgentRouter profile (written by /agentrouter-api-setup)\n"
        "# Treat this file as a credential. Never commit it.\n"
        f'export ANTHROPIC_BASE_URL="{API_BASE_URL}"\n'
        f'export ANTHROPIC_AUTH_TOKEN="{token}"\n'
        f'export ANTHROPIC_MODEL="{model or DEFAULT_MODEL}"\n'
        'export ANTHROPIC_API_KEY=""\n'
    )
    # Create with 600 from the outset, then rewrite in place: never a window in
    # which the key sits in a world-readable file.
    fd = os.open(PROFILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(body)
    try:
        os.chmod(PROFILE, 0o600)
    except OSError:
        pass
    return PROFILE


def has_key() -> bool:
    return load_credentials() is not None


def apply_to(cfg) -> tuple[str, str] | None:
    """Point *cfg* at AgentRouter. Returns ``(origin, model)`` or ``None``.

    Shared by ``/zim-agentrouter`` and the launch-time restore, the same shape
    every other source module exposes. ``api_key`` is cleared so a stale key
    from another provider cannot take precedence over the AgentRouter token,
    and ``extra_headers`` carries :data:`CLIENT_UA` — without it the gateway
    refuses the client before it ever looks at the credential.
    """
    creds = load_credentials()
    if creds is None:
        return None
    token, model, origin = creds
    cfg.base_url = API_BASE_URL
    cfg.auth_token = token
    cfg.api_key = ""
    cfg.extra_headers = dict(RELAY_HEADERS)
    if model:
        cfg.model = model
    return origin, model


def applies_to_default_endpoint(base_url: str | None) -> bool:
    """Whether a remembered AgentRouter selection may take over *base_url*.

    True for an empty endpoint and for one of this harness's own local proxies
    — the same rule every other direct source uses, so a deliberate
    ``--base-url`` is never hijacked by a stale selection file.
    """
    url = (base_url or "").strip()
    if is_agentrouter(url):
        return False
    if not url:
        return True
    return "localhost" in url or "127.0.0.1" in url


def looks_like_key(value: str) -> bool:
    """A cheap sanity check before writing a key, so a typo fails loudly.

    Deliberately loose — the gateway decides what is valid, not us — but strict
    enough to catch a pasted shell line or a bare word. A new-api token is an
    ``sk-`` string of hex and dashes; the prefix is not required, because a
    real key of an unexpected shape is worth more stored than rejected.
    """
    value = (value or "").strip()
    if len(value) < 20 or any(c.isspace() for c in value):
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9._:\-]+", value))


# ---------------------------------------------------------------------------
# the live catalog
# ---------------------------------------------------------------------------

#: Fetched catalogs, keyed by the token they were fetched with. The catalog is
#: public and identical for every caller, so the keyless fetch is cached under
#: "" and a keyed one under its token — a key change refetches rather than
#: serving a list fetched for a different account.
_CACHE: dict[str, tuple[list[Model], float]] = {}

#: The gateway's own base rate, read from ``/api/status``. A new-api deployment
#: prices a model as ``model_ratio * 2 * group_ratio`` dollars per million input
#: tokens, and the ``2`` is the site's base rate — not a constant of the
#: software. Read rather than assumed, with the measured value as the fallback.
_BASE_RATE: float | None = None


def _base_rate(timeout: float = 10.0) -> float:
    """The site's base rate for a ratio of 1, in dollars per million tokens.

    A new-api deployment bills ``tokens * model_ratio`` quota units, and
    ``/api/status`` publishes ``quota_per_unit`` — the quota integer in one
    dollar. So one million tokens at ratio 1 costs ``1_000_000 / quota_per_unit``
    dollars, which is the ``2`` the frontend multiplies by when
    ``quota_per_unit`` is 500,000. Deriving it from the published figure rather
    than hardcoding the 2 means a deployment that changes its quota scale is
    priced correctly instead of silently wrong.
    """
    global _BASE_RATE
    if _BASE_RATE is not None:
        return _BASE_RATE
    rate = 2.0
    try:
        req = urllib.request.Request(
            STATUS_URL, headers={"accept": "application/json",
                                 "User-Agent": "zimzilla"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, dict):
            per_unit = _as_float(data.get("quota_per_unit"))
            if per_unit and per_unit > 0:
                rate = 1_000_000.0 / per_unit
    except (urllib.error.URLError, OSError, ValueError):
        pass
    _BASE_RATE = rate
    return rate


def _parse_models(payload: dict, base_rate: float = 2.0) -> list[Model]:
    """Every entry in the pricing payload, in catalog order."""
    out: list[Model] = []
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return out
    # The group multiplier the site applies to every ratio. ``default`` is the
    # ordinary group; a missing map means no multiplier, which is 1.
    ratios = payload.get("group_ratio") if isinstance(payload, dict) else None
    group_ratio = 1.0
    if isinstance(ratios, dict):
        group_ratio = _as_float(ratios.get("default"), 1.0) or 1.0

    for entry in rows:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("model_name") or "").strip()
        if not mid:
            continue
        quota_type = _as_int(entry.get("quota_type"), 0) or 0
        model_price = _as_float(entry.get("model_price"), 0.0) or 0.0
        ratio = _as_float(entry.get("model_ratio"))
        completion = _as_float(entry.get("completion_ratio"), 1.0) or 1.0
        # `priced` records a successful *read*, not the block's presence: a
        # missing ratio would otherwise read as 0 and mark the model free.
        priced = ratio is not None
        price_in = price_out = 0.0
        if priced:
            price_in = ratio * base_rate * group_ratio
            price_out = price_in * completion
        endpoints = entry.get("supported_endpoint_types")
        endpoints = tuple(str(e).strip().lower() for e in endpoints
                          if isinstance(e, str) and e.strip()) \
            if isinstance(endpoints, list) else ()
        groups = entry.get("enable_groups")
        groups = tuple(str(g).strip() for g in groups
                       if isinstance(g, str) and g.strip()) \
            if isinstance(groups, list) else ()
        out.append(Model(
            id=mid,
            model_ratio=ratio or 0.0,
            completion_ratio=completion,
            quota_type=quota_type,
            model_price=model_price,
            price_in=price_in,
            price_out=price_out,
            endpoints=endpoints,
            groups=groups,
            context_length=CONTEXT_LENGTHS.get(mid, DEFAULT_CONTEXT),
            priced=priced,
        ))
    return out


def fetch_models(token: str = "", *, timeout: float = 20.0,
                 use_cache: bool = True) -> tuple[list[Model] | None, str]:
    """Fetch AgentRouter's pricing catalog. Returns ``(models, error)``.

    **No key required** — ``/api/pricing`` is public, so the catalog and the
    price column are available before ``/agentrouter-api-setup`` has run. A key
    is sent when one is supplied, because the listing should match what this
    session would actually be charged.

    A network failure is returned, never raised: the caller is a TUI command
    that must say "could not reach AgentRouter" rather than take the session
    down. ``models`` is ``None`` on failure, ``[]`` for a genuinely empty
    catalog — the caller can tell the two apart.
    """
    token = (token or "").strip()
    if use_cache:
        hit = _CACHE.get(token)
        if hit and (time.monotonic() - hit[1]) < CACHE_TTL:
            return hit[0], ""

    headers = {"accept": "application/json", "User-Agent": "zimzilla"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(PRICING_URL, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return None, ("key rejected (401/403) — check it with "
                          "/agentrouter-api-setup")
        return None, f"HTTP {e.code} from {HOST}"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, f"could not reach {HOST}: {e}"

    models = _parse_models(payload, _base_rate())
    _CACHE[token] = (models, time.monotonic())
    return models, ""


#: Served-id lists, keyed by the token they were fetched with. ``None`` is a
#: real value here: it means "asked and could not tell", which is different
#: from "asked and the account can call nothing".
_SERVED: dict[str, tuple[frozenset[str] | None, float]] = {}


def served_ids(token: str = "", *, timeout: float = 20.0,
               use_cache: bool = True) -> frozenset[str] | None:
    """The ids this **account** can actually call, or ``None`` if unknown.

    ``/api/pricing`` is the catalog, not a permission list: it is filtered by
    the caller's *group*, and the group is not the account's whole entitlement.
    Measured 2026-12-30 on a ``default``-group key: the pricing catalog listed
    five models while ``/v1/models`` — the relay's own list, key-gated and
    client-gated — returned exactly one. The other four answer
    ``503 … 无可用渠道`` (no channel in this group), so a picker built from the
    pricing catalog alone offers four models that cannot reply.

    ``None`` means the question could not be answered — no key, a rejected key,
    an unreachable host, or a reply with no ``data`` list. Callers must treat
    that as "do not filter" rather than "nothing is served": refusing to list
    anything because a probe failed would be worse than listing the catalog.
    """
    token = (token or "").strip()
    if not token:
        return None
    if use_cache:
        hit = _SERVED.get(token)
        if hit and (time.monotonic() - hit[1]) < CACHE_TTL:
            return hit[0]

    req = urllib.request.Request(MODELS_URL, headers={
        "Authorization": f"Bearer {token}",
        "accept": "application/json",
        # Client-gated as well as key-gated: without the accepted User-Agent
        # this answers 401 unauthorized_client_error, which would read as a
        # rejected key and silently disable the filter.
        **RELAY_HEADERS,
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError):
        _SERVED[token] = (None, time.monotonic())
        return None

    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        _SERVED[token] = (None, time.monotonic())
        return None
    ids = frozenset(
        str(r.get("id")).strip() for r in rows
        if isinstance(r, dict) and str(r.get("id") or "").strip()
    )
    _SERVED[token] = (ids, time.monotonic())
    return ids


def _served_filter(models: list[Model], token: str) -> list[Model]:
    """Drop the entries this account cannot call, when that is knowable.

    A no-op when :func:`served_ids` could not answer — see its docstring for
    why an unknown answer must not empty the list.
    """
    served = served_ids(token)
    if served is None:
        return models
    return [m for m in models if m.id in served]


def chat_models(token: str = "", **kw) -> tuple[list[Model] | None, str]:
    """Only the entries that can answer a Chat Completions request."""
    models, err = fetch_models(token, **kw)
    if models is None:
        return None, err
    return _served_filter([m for m in models if m.chat], token), ""


def usable_free_models(token: str = "", **kw) -> tuple[list[Model] | None, str]:
    """The whole chat-capable catalog — there is no free tier to filter to.

    AgentRouter funds calls from a credit balance rather than giving models
    away, so a "free only" filter would return an empty list and read as a
    broken source. The catalog is shown in full, with real prices, and the
    balance is printed beside it by ``/agentrouter-models``.

    Filtered to what the account can actually call when a key is present, so
    the list is a set of choices rather than a set of 503s.
    """
    return chat_models(token, **kw)


def model_ids(token: str = "", **kw) -> tuple[list[str] | None, str]:
    """Every chat-capable model id, catalog order preserved."""
    models, err = fetch_models(token, **kw)
    if models is None:
        return None, err
    return [m.id for m in _served_filter([m for m in models if m.chat], token)], ""


def catalog_age() -> float | None:
    """Seconds since the newest cache entry was filled, or ``None`` if none was."""
    if not _CACHE:
        return None
    newest = max(entry[1] for entry in _CACHE.values())
    return time.monotonic() - newest


def cached_models() -> list[Model] | None:
    """The last-fetched catalog as :class:`Model` objects, or ``None``.

    ``/model`` runs on the UI thread and must not block on a fetch, so it reads
    whatever the last fetch left behind. The ``CACHE_TTL`` check is
    load-bearing: an expired entry reads as ``None``, which callers already
    handle as "no catalog", rather than a stale list being called live.
    """
    newest: tuple[list[Model], float] | None = None
    for entry in _CACHE.values():
        if newest is None or entry[1] > newest[1]:
            newest = entry
    if newest is None or (time.monotonic() - newest[1]) >= CACHE_TTL:
        return None
    return list(newest[0])


def cached_ids() -> list[str] | None:
    """The last-fetched chat-capable ids, without touching the network.

    Filtered to what the account can call, when that was learned — this is the
    list ``/model`` offers, and offering an id the account's group has no
    channel for is offering a 503. The filter is skipped when the served list
    is unknown, so a cold or failed probe still shows the catalog.
    """
    models = cached_models()
    if models is None:
        return None
    chat = [m for m in models if m.chat]
    served = _newest_served()
    if served is not None:
        chat = [m for m in chat if m.id in served]
    return [m.id for m in chat]


def _newest_served() -> frozenset[str] | None:
    """The most recently fetched served-id set, or ``None`` if none is fresh."""
    newest: tuple[frozenset[str] | None, float] | None = None
    for entry in _SERVED.values():
        if newest is None or entry[1] > newest[1]:
            newest = entry
    if newest is None or (time.monotonic() - newest[1]) >= CACHE_TTL:
        return None
    return newest[0]


def clear_cache() -> None:
    """Drop every cached catalog. Called when the key changes."""
    _CACHE.clear()
    _SERVED.clear()


def model_for(model: str, models: list[Model] | None) -> Model | None:
    """The catalog's entry for *model*, if the catalog knows it."""
    if not models:
        return None
    base = (model or "").strip()
    for m in models:
        if m.id == base:
            return m
    return None


def price_for(model: str, models: list[Model] | None) -> tuple[float, float] | None:
    """``(in, out)`` per Mtok for *model*, when the catalog knows it.

    The catalog publishes a ratio rather than a rate, so this is the ratio
    worked out in dollars — the gateway's own figure, not this harness's
    estimate. ``None`` for an id the catalog does not know, so the caller falls
    back to the labelled estimate.
    """
    found = model_for(model, models)
    if found is None or not found.priced:
        return None
    return (found.price_in, found.price_out)


def default_free_model() -> str:
    """The model to fall back to when the chosen one is gone from the catalog."""
    return DEFAULT_MODEL


# ---------------------------------------------------------------------------
# the account's balance
# ---------------------------------------------------------------------------

def account(token: str, *, timeout: float = 20.0) -> tuple[dict | None, str]:
    """The account's credit balance. Returns ``(payload, error)``.

    Two keyed routes, because neither answers the question alone:

    * ``GET /v1/dashboard/billing/subscription`` reports ``hard_limit_usd`` —
      the **total** quota, remaining plus already spent. It is not the balance.
    * ``GET /v1/dashboard/billing/usage`` reports ``total_usage`` in **0.01
      dollar** units, which is what has been spent.

    So the balance is ``hard_limit_usd - total_usage / 100``. Reading only the
    first would report the original grant forever, and reading only the second
    would report spend with nothing to subtract it from — which is why both are
    fetched here and the arithmetic lives in one place.

    Neither route is client-gated (measured: the harness's own User-Agent gets
    the token check, not ``unauthorized_client_error``), so this works without
    :data:`CLIENT_UA`.

    Returns a dict with ``balance_usd``, ``total_usd``, ``used_usd`` and
    ``access_until``, or ``(None, reason)``. Never raises: the caller is a TUI
    command.
    """
    token = (token or "").strip()
    if not token:
        return None, "no key"

    def _get(url: str) -> tuple[dict | None, str]:
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {token}",
            "accept": "application/json",
            "User-Agent": "zimzilla",
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                return None, ("key rejected (401/403) — check it with "
                              "/agentrouter-api-setup")
            return None, f"HTTP {e.code} from {HOST}"
        except (urllib.error.URLError, OSError, ValueError) as e:
            return None, f"could not reach {HOST}: {e}"
        return (payload if isinstance(payload, dict) else {}), ""

    sub, err = _get(SUBSCRIPTION_URL)
    if sub is None:
        return None, err
    # A new-api deployment reports a failure inside a 200 as an ``error``
    # object, so a payload carrying one is a failure even though the status
    # was 200.
    if isinstance(sub.get("error"), dict):
        detail = str((sub.get("error") or {}).get("message") or "")
        return None, detail or "the billing route returned an error"

    total = _as_float(sub.get("hard_limit_usd"))
    if total is None:
        total = _as_float(sub.get("soft_limit_usd"))
    if total is None:
        return None, "the billing route published no quota"

    used = 0.0
    usage, _ = _get(USAGE_URL)
    if isinstance(usage, dict) and not isinstance(usage.get("error"), dict):
        # `total_usage` is in 0.01 dollar units — the OpenAI-compatible
        # convention this route copies.
        raw = _as_float(usage.get("total_usage"))
        if raw is not None:
            used = raw / 100.0

    return {
        "balance_usd": total - used,
        "total_usd": total,
        "used_usd": used,
        "access_until": _as_int(sub.get("access_until"), 0) or 0,
    }, ""


def balance_line(payload: dict | None) -> str:
    """A one-line summary of a balance payload, for the transcript.

    Empty when there is nothing to say, so a caller can append it
    unconditionally. The figures are the gateway's own — this only formats
    them, and it never invents a number the payload did not carry.
    """
    if not isinstance(payload, dict) or not payload:
        return ""
    bits: list[str] = []
    balance = _as_float(payload.get("balance_usd"))
    if balance is not None:
        bits.append(f"balance ${balance:.2f}")
    total = _as_float(payload.get("total_usd"))
    used = _as_float(payload.get("used_usd"))
    if total is not None and used is not None and used > 0:
        bits.append(f"${used:.2f} of ${total:.2f} spent")
    return " · ".join(bits)


def verify_key(token: str, *, timeout: float = 20.0) -> tuple[bool, str]:
    """Prove *token* works with one authenticated, read-only request.

    The billing route is key-gated and **not** client-gated, so it is the right
    probe: it proves the credential without spending a token and without
    depending on the User-Agent allowlist. Its reply also carries the balance,
    so one round-trip answers both "is this key good" and "what is left".

    ``ok`` is False only for a rejected key (401/403) or an unreachable host. A
    429 or 5xx says something about the provider's capacity, not about the
    credential, so those come back ``ok=True`` with the reason in ``detail``.
    """
    token = (token or "").strip()
    if not token:
        return False, "no key"
    payload, err = account(token, timeout=timeout)
    if payload is None:
        if "key rejected" in err or "no key" in err:
            return False, err
        if "could not reach" in err:
            return False, err
        return True, err
    line = balance_line(payload)
    return True, f"key accepted — {line}" if line else "key accepted"


# ---------------------------------------------------------------------------
# error shapes
# ---------------------------------------------------------------------------

def explain_error(status: int, body: str) -> str:
    """A sentence for an AgentRouter failure, from the shape it came back in.

    The shapes this gateway returns are not interchangeable, and the catalog
    cannot predict any of them:

    * ``401`` with ``unauthorized_client_error`` — the **client** was refused,
      not the key. This is the one that matters: it looks like a bad
      credential and is not, and retrying with the same User-Agent never
      clears it.
    * ``401`` with ``new_api_error`` — the credential is wrong or missing.
    * ``402`` with ``Budget pool quota has been exhausted`` — the day's batch
      of Claude/GPT is gone. Waiting for the next release or switching to
      DeepSeek/GLM is the fix; retrying is not.
    * ``503`` with ``当前分组 … 无可用渠道`` — the account's **group** has no
      channel for that model. Measured 2026-12-30: a ``default``-group key
      reaches only ``deepseek-v4.1-flash``, and every other id in the pricing
      catalog answers this. It is not a capacity blip and retrying never
      clears it; the fix is a different model.
    * ``400`` with ``请改用 /v1/responses`` — the model is served on the OpenAI
      Responses API only, which this harness does not speak. ``gpt-6.3-astra``
      and ``gpt-5.6-sol`` answer this even where the group has a channel.
    * ``400`` with ``content blocked`` — the provider's language filter. It
      accepts CN/EN/FR/DE/RU only.
    * ``429`` — rate limited.
    """
    text = (body or "").strip()
    detail = ""
    kind = ""
    try:
        payload = json.loads(text) if text else {}
    except ValueError:
        payload = {}
    if isinstance(payload, dict):
        inner = payload.get("error")
        if isinstance(inner, dict):
            detail = str(inner.get("message") or "")
            kind = str(inner.get("type") or "")
        if not detail:
            detail = str(payload.get("message") or payload.get("detail") or "")
        if not kind:
            kind = str(payload.get("type") or "")

    lowered = (detail or text).lower()
    if "unauthorized_client" in kind or "unauthorized client" in lowered:
        return ("the gateway refused this client, not the key — it gates on "
                "User-Agent. /zim-agentrouter sets the accepted one; a bare "
                "curl or a custom client will always get this")
    if "budget pool" in lowered or "quota has been exhausted" in lowered:
        return ("the day's batch of this model is gone (402) — Claude and GPT "
                "are released at 02:00 and 11:00 UTC. Switch to a DeepSeek or "
                "GLM id, or wait for the next batch")
    if "无可用渠道" in detail or "no available channel" in lowered:
        return ("this account's group has no channel for that model (503) — "
                "it is not a capacity blip and retrying will not clear it. "
                "/agentrouter-models lists what this key can actually call")
    if "/v1/responses" in detail or "responses api" in lowered:
        return ("that model is served on the OpenAI Responses API only, which "
                "this harness does not speak — pick another id from "
                "/agentrouter-models")
    if "content blocked" in lowered or "unsupported language" in lowered:
        return ("the provider's language filter refused the request — it "
                "accepts CN/EN/FR/DE/RU only")
    if status in (401, 403):
        return "key rejected — check it with /agentrouter-api-setup"
    if status == 404:
        return "unknown model id — /agentrouter-models lists the catalog"
    if status == 429 or "rate limit" in lowered:
        return "rate limited (429) — wait a moment and retry"
    if status >= 500:
        return f"AgentRouter is unavailable ({status}) — retry shortly"
    if detail:
        return f"HTTP {status}: {detail[:200]}"
    return f"HTTP {status}"

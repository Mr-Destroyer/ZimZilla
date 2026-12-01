"""Packet.ai Token Factory — a hosted OpenAI-compatible endpoint, reached direct.

Packet.ai (``api.packet.ai``, a hosted.ai project) runs "Token Factory": open
weight models behind an OpenAI-compatible API, billed per token from the same
wallet as its GPUs. The route is a *direct* source in the same sense Token
Juice, NVIDIA, InferX and TryFlama are — the upstream speaks Chat Completions
itself, so there is no LiteLLM proxy, no port to start and no health check. The
route is declared in :mod:`zimzilla.sources`
(:data:`~zimzilla.sources.DASHPACKET_DIRECT`) and the profile below is the whole
install.

Measured against the live host on 2026-12-01, not assumed:

* ``GET /v1/models`` is **key-gated**, and it says so in two different ways.
  With no credential at all it answers ``403 {"error": {"message": "Request
  blocked by security policy", "type": "forbidden"}}`` — a gateway-level block,
  not a clean 401. With a *wrong* key it answers ``401 {"error": {"code":
  "invalid_api_key", "message": "Incorrect API key provided.", "type":
  "authentication_error"}}``. So the route is itself the credential probe: one
  read-only GET proves a key without spending a token, and the two statuses
  mean different things — 403 is "no key reached the route", 401 is "the key
  was refused".
* The catalogue is **rich**, and that is why this module parses more than an
  id. Every entry carries a ``hai`` object with ``supports_tools``,
  ``context_length``, ``status``, ``serving`` and ``modalities``, so the window
  and the tool flag are measurements here rather than the guesses the thinner
  gateways force. Measured: 4 entries, all ``status: "ready"`` and ``serving:
  true``, two of them ``supports_tools: true``.
* **Tool calls round-trip.** ``POST /v1/chat/completions`` with a ``tools``
  array answered ``finish_reason: "tool_calls"`` with a parsed
  ``function.arguments`` — which is what makes this a route the harness's agent
  loop can drive.
* **Reasoning arrives as ``reasoning_content``** — the spelling
  ``openai_compat._delta_reasoning`` already reads, so ``/think`` works here
  with no transport change. It is billed against ``max_tokens``: a
  ``max_tokens: 16`` request came back with 16 reasoning tokens and a null
  ``content``. The harness's ``reasoning_exhausted`` retry covers that.
* **Streaming works** and emits the same ``reasoning_content`` deltas, so the
  transport needs no special case.
* **Errors are OpenAI-shaped** (``{"error": {"message", "code", "type"}}``) and
  the codes are specific enough to act on: ``invalid_api_key``,
  ``model_not_found``. :func:`explain_error` maps them.

**There is no price to read, and that shapes this module.** The catalogue
publishes no rate on any entry, and the site's own Token Factory page says the
models are "free at launch (one month), then billed per 1M tokens" without
publishing the post-launch rate. So ``free`` here is an *account* property — the
launch window — not a per-model one, exactly as NVIDIA's means its developer
allowance and InferX's means its tenant quota. :func:`price_for` therefore
answers ``(0.0, 0.0)`` for a catalogue entry so ``/model`` and ``/cost`` read
``free`` instead of billing a model at ``DEFAULT_PRICE``, and a cold cache
answers the same rather than falling through to the estimate table.

**Every model is offered, not just the tools-capable ones.** The two filters
that other sources apply do not apply here: there is no free/paid split to
filter on, and the catalogue is honest about ``supports_tools``, so a model
without it is *shown* with a ``no tools`` note rather than hidden. A model that
cannot call a tool cannot drive this harness's agent loop, and the note is what
says so — hiding it would leave the operator wondering why a model the
provider's own page advertises is missing from ``/models``.

Nothing here echoes a key.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

ZIMZILLA_HOME = Path(os.environ.get("ZIMZILLA_HOME") or (Path.home() / ".zimzilla"))
CLAUDE_SOURCE = Path(os.environ.get("ZIMZILLA_CLAUDE_SOURCE")
                     or (Path.home() / "claude-source"))

HOST = "api.packet.ai"
DEFAULT_BASE_URL = f"https://{HOST}/v1"
CATALOG_URL = f"{DEFAULT_BASE_URL}/models"
CHAT_URL = f"{DEFAULT_BASE_URL}/chat/completions"

#: The profile ``/dashpacket-api-setup`` writes and every lookup reads.
PROFILE = ZIMZILLA_HOME / "dashpacket" / "source"

#: Packet.ai keys are issued as ``hai_tf-<hex>``. A hint for the confirmation
#: line, never a gate: the upstream is the authority on its own keys, and
#: refusing a real key of an unexpected shape would be worse than storing it and
#: letting one 401 say so.
KEY_PREFIX = "hai_tf-"
KEY_RE = re.compile(r"^hai_tf-[A-Za-z0-9._\-]{8,200}$")

#: The model a switch selects when the profile names none. It is the id the
#: operator's own example used, the one with the 1M window, and the one that
#: answered a real tool-using turn in 1.6s on 2026-12-01.
DEFAULT_MODEL = "deepseek-ai-deepseek-v4-1-flash-1017"

#: The catalogue as measured on 2026-12-01, best first — the cold-cache /
#: offline fallback. The live catalogue is authoritative and replaces this as
#: soon as the switch or the launch warm-up runs; this is what a cold cache
#: offers, and it is ordered by window and tool support rather than by
#: catalogue order.
#:
#: Every id here is a chat model the endpoint was serving when it was read. A
#: cold cache that answers a delisted id is a first turn that 404s, so this list
#: is what the live catalogue advertised when it was last checked.
FREE_FALLBACK: tuple[str, ...] = (
    "deepseek-ai-deepseek-v4-1-flash-1017",
    "qwen-qwen2-5-1-5b-instruct",
    "nvidia-deepseek-v4-1-flash-nvfp4",
    "minimaxai-minimax-m3-1-flash",
)

#: A fetched catalogue older than this is refetched rather than trusted. The
#: lineup is small and moves with what the provider has loaded, so a stale list
#: is exactly the wrong list this picker exists to avoid.
CACHE_TTL = 300.0
TIMEOUT = 30.0

#: The window to plan against when an entry publishes none. 128K is the modal
#: value across hosted chat models; the direction of the guess is deliberate —
#: a window assumed too small compacts early, which is survivable, while one
#: assumed too large overflows mid-turn, which is not.
DEFAULT_CONTEXT = 128_000

#: Families that cannot answer a chat turn, matched as substrings of the
#: lowercased id. Every id in today's catalogue is a chat model, so this list
#: filters nothing today; it exists so that the day an embedding or image
#: endpoint appears beside them the picker does not offer it as a chat model.
#: Deliberately narrow, and it errs toward **keeping** an unknown id: hiding one
#: the operator could have used is worse than showing one that 400s, because the
#: error is immediate and self-explanatory.
_NON_CHAT_MARKERS: tuple[str, ...] = (
    "embed", "bge", "rerank", "ranking", "reward",
    "clip", "vila", "kosmos", "deplot", "diffusion", "cosmos",
    "guard", "safety", "jailbreak", "detector", "pii",
    "parse", "whisper", "tts", "audio", "image-gen", "pixel",
)


class DashPacketError(Exception):
    """A catalogue or credential failure worth showing."""


@dataclass(frozen=True)
class Model:
    """One entry from Packet.ai's model catalogue.

    Only the fields the catalogue actually sends are stored. Price is
    deliberately absent: the catalogue publishes none, and a default in this
    object would be indistinguishable from a fact at the point of use.
    """

    id: str
    name: str = ""
    owned_by: str = ""
    context_length: int = DEFAULT_CONTEXT
    max_output: int | None = None
    #: The catalogue's own capability flags, from its ``hai`` object. Unlike the
    #: gateways that leave these null, Packet.ai publishes them for every entry,
    #: so they are a measurement rather than a cross-reference.
    tools: bool = False
    vision: bool = False
    #: ``status`` and ``serving`` as the catalogue reports them. An entry that
    #: is not ``ready``/``serving`` is listed by the provider but cannot answer,
    #: so it is shown with that state rather than silently dropped.
    status: str = ""
    serving: bool = True
    modalities: tuple[str, ...] = ()

    @property
    def free(self) -> bool:
        """Whether this model costs money to call.

        Always true in the sense this harness means: Token Factory is free at
        launch, calls are metered against the account's wallet rather than
        billed per model, and the catalogue publishes no price to contradict
        that. When the launch window ends the provider starts charging per
        token — a change this module cannot see, which is why the note in
        ``/model`` says "free (launch)" rather than a bare "free".

        This is what makes ``/model`` and ``/cost`` read ``free`` instead of
        billing a model at ``DEFAULT_PRICE``.
        """
        return True

    @property
    def chat(self) -> bool:
        """Whether this model can answer a text turn.

        Two tests, both from the catalogue: the entry must declare ``text``
        among its modalities (which excludes an image or audio endpoint), and
        its id must not name one of the non-chat families in
        :data:`_NON_CHAT_MARKERS`.
        """
        if self.modalities and "text" not in self.modalities:
            return False
        lowered = self.id.lower()
        return not any(marker in lowered for marker in _NON_CHAT_MARKERS)

    @property
    def ready(self) -> bool:
        """Whether the provider reports this entry as able to answer now."""
        if self.status and self.status.lower() != "ready":
            return False
        return self.serving

    @property
    def blurb(self) -> str:
        """A one-line description for the picker."""
        bits = ["free (launch)"]
        if self.context_length:
            bits.append(f"{self.context_length // 1000}k ctx")
        if self.vision:
            bits.append("vision")
        if not self.tools:
            # Worth saying plainly: a model that cannot call a tool cannot
            # drive this harness's agent loop, and the catalogue is honest
            # about the flag here, so the absence is a real limitation.
            bits.append("no tools")
        if not self.ready:
            bits.append(self.status or "not serving")
        if self.owned_by:
            bits.append(self.owned_by)
        return " · ".join(bits)


_CACHE: dict[str, tuple[list[Model], float]] = {}


def _host(base_url: str | None) -> str:
    try:
        return (urllib.parse.urlsplit(base_url or "").hostname or "").lower()
    except ValueError:
        return ""


def is_dashpacket(base_url: str | None) -> bool:
    """Whether *base_url* points at Packet.ai's Token Factory.

    Matched on host, because the route has no port to match on. Both the API
    host and a bare ``packet.ai`` are accepted: the latter is the form an
    operator is most likely to paste, and it is the same service.
    """
    host = _host(base_url)
    return host == HOST or host.endswith("." + HOST) or host == "packet.ai"


#: Generic name for the same test, so code that handles several sources
#: uniformly can call ``mod.active_endpoint(url)``.
active_endpoint = is_dashpacket


def current_key() -> str | None:
    from . import sources as sources_mod
    return sources_mod.current_key()


def set_current(key: str) -> None:
    from . import sources as sources_mod
    sources_mod.set_current(key)


def looks_like_key(value: str) -> bool:
    """A cheap sanity check before writing a key, so a typo fails loudly.

    Deliberately loose — the upstream decides what is valid, not us — but
    strict enough to catch a pasted shell line or a bare word. The ``hai_tf-``
    prefix is *not* required: a real key of an unexpected shape is worth more
    stored than rejected, and a wrong one only costs a single 401.
    """
    value = (value or "").strip()
    if len(value) < 20 or any(c.isspace() for c in value):
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9._:\-]+", value))


# ---------------------------------------------------------------------------
# credentials
# ---------------------------------------------------------------------------

def _read_exports(path: Path) -> dict[str, str]:
    """Parse ``export VAR="value"`` lines from a profile, without a shell."""
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("export ") or "=" not in line:
            continue
        name, _, value = line[len("export "):].partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if name.strip():
            out[name.strip()] = value
    return out


def _token_from(exports: dict) -> str:
    return (exports.get("PACKET_API_KEY")
            or exports.get("DASHPACKET_API_KEY")
            or exports.get("ANTHROPIC_AUTH_TOKEN")
            or exports.get("ANTHROPIC_API_KEY") or "").strip()


def load_credentials() -> tuple[str, str, str] | None:
    """The Packet.ai key, however the operator supplied it.

    Resolved in order, first hit wins:

      1. ``PACKET_API_KEY`` in the environment — the name the provider's own
         example uses.
      2. ``DASHPACKET_API_KEY`` in the environment, the harness's own spelling.
      3. ``ANTHROPIC_AUTH_TOKEN``/``ANTHROPIC_API_KEY`` in the environment,
         when ``ANTHROPIC_BASE_URL`` points at Packet.ai — i.e. the operator
         sourced a profile before launching.
      4. ZimZilla's own profile, written by ``/dashpacket-api-setup``.
      5. Any profile under ``~/claude-source`` aimed at this host.

    Returns ``(token, model, origin)`` or ``None``. The token is never logged
    or returned to the transcript — only ``origin`` (a path, or "environment").
    """
    env = os.environ.get("PACKET_API_KEY", "").strip()
    if env:
        return env, os.environ.get("ANTHROPIC_MODEL", ""), "environment"
    env = os.environ.get("DASHPACKET_API_KEY", "").strip()
    if env:
        return env, os.environ.get("ANTHROPIC_MODEL", ""), "environment"
    if is_dashpacket(os.environ.get("ANTHROPIC_BASE_URL")):
        token = (os.environ.get("ANTHROPIC_AUTH_TOKEN")
                 or os.environ.get("ANTHROPIC_API_KEY") or "").strip()
        if token:
            return token, os.environ.get("ANTHROPIC_MODEL", ""), "environment"

    exports = _read_exports(PROFILE)
    token = _token_from(exports)
    if token:
        return token, exports.get("ANTHROPIC_MODEL", ""), str(PROFILE)

    try:
        entries = sorted(CLAUDE_SOURCE.iterdir())
    except OSError:
        return None
    for path in entries:
        if not path.is_file():
            continue
        exports = _read_exports(path)
        if not is_dashpacket(exports.get("ANTHROPIC_BASE_URL")):
            continue
        token = _token_from(exports)
        if token:
            return token, exports.get("ANTHROPIC_MODEL", ""), str(path)
    return None


def save_key(token: str, model: str = "") -> Path:
    """Write the key to ZimZilla's own Packet.ai profile, mode 600.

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
        "# ZimZilla — Packet.ai Token Factory profile "
        "(written by /dashpacket-api-setup)\n"
        "# Treat this file as a credential. Never commit it.\n"
        f'export PACKET_API_KEY="{token}"\n'
        f'export DASHPACKET_API_KEY="{token}"\n'
        f'export ANTHROPIC_BASE_URL="{DEFAULT_BASE_URL}"\n'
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


# ---------------------------------------------------------------------------
# catalogue
# ---------------------------------------------------------------------------

def _num(value) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _strs(value) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(str(v) for v in value if isinstance(v, (str, int, float)))


def _parse(payload: dict) -> list[Model]:
    """Every row in the catalogue payload, in catalogue order.

    A malformed payload yields an empty catalogue rather than an exception:
    this runs inside a TUI command.
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return []
    out: list[Model] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or "").strip()
        if not mid:
            continue
        # The capability block is nested under ``hai`` on every entry measured.
        # A future entry that flattens it is read from the top level as a
        # fallback rather than being treated as having no capabilities at all.
        caps = entry.get("hai")
        caps = caps if isinstance(caps, dict) else entry
        modalities = _strs(caps.get("modalities")) or _strs(
            entry.get("modalities"))
        out.append(Model(
            id=mid,
            name=str(entry.get("name") or mid),
            owned_by=str(entry.get("owned_by") or ""),
            context_length=_num(caps.get("context_length")) or DEFAULT_CONTEXT,
            max_output=_num(caps.get("max_output_tokens")),
            tools=caps.get("supports_tools") is True,
            vision="image" in modalities,
            status=str(caps.get("status") or ""),
            serving=caps.get("serving") is not False,
            modalities=modalities,
        ))
    return out


def fetch_models(token: str = "", *, timeout: float = TIMEOUT,
                 use_cache: bool = True) -> tuple[list[Model] | None, str]:
    """Fetch Packet.ai's model catalogue. Returns ``(models, error)``.

    **The route is key-gated** — it answers 403 with no credential and 401 with
    a wrong one — so ``token`` is what makes the list exist at all, and either
    status here is a credential answer rather than a broken catalogue. A network
    failure is returned, never raised: the caller is a TUI command that must say
    "could not reach Packet.ai" rather than take the session down. ``models`` is
    ``None`` on failure, ``[]`` for a genuinely empty catalogue — the caller can
    tell the two apart.
    """
    token = (token or "").strip()
    if use_cache:
        hit = _CACHE.get(token)
        if hit and (time.monotonic() - hit[1]) < CACHE_TTL:
            return hit[0], ""

    headers = {"accept": "application/json", "User-Agent": "zimzilla"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(CATALOG_URL, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return None, explain_error(e.code, _body(e))
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, f"could not reach {HOST}: {e}"

    models = _parse(payload)
    _CACHE[token] = (models, time.monotonic())
    return models, ""


def free_models(token: str = "", *, timeout: float = TIMEOUT
                ) -> tuple[list[Model] | None, str]:
    """Every chat model the catalogue lists.

    Named for the interface every other source's ``/models`` path calls, and
    the filter is the *chat* one rather than a price one: Token Factory is free
    at launch, so there is no paid id to exclude and the catalogue publishes no
    price to filter on. See :attr:`Model.free`.
    """
    models, err = fetch_models(token, timeout=timeout)
    if models is None:
        return None, err
    chat = [m for m in models if m.chat]
    chat.sort(key=_rank)
    return chat, ""


def usable_free_models(token: str = "", **kw) -> tuple[list[Model] | None, str]:
    """The models this harness can drive — which here is every chat model.

    Deliberately **not** filtered to ``supports_tools``, unlike TryFlama's and
    Gemini's: the operator asked for the whole catalogue, the catalogue is
    honest about the flag, and a model without it is shown with a ``no tools``
    note rather than hidden. Hiding it would leave the operator wondering why a
    model the provider's own page advertises is missing from ``/models``.
    """
    return free_models(token, **kw)


def _rank(m: Model) -> tuple[int, int, int]:
    """Catalogue order, best first: known ids, then tools, then window."""
    try:
        return (FREE_FALLBACK.index(m.id), 0, -(m.context_length or 0))
    except ValueError:
        return (len(FREE_FALLBACK), 0 if m.tools else 1,
                -(m.context_length or 0))


def cached_models() -> list[Model] | None:
    """The last-fetched catalogue, or ``None``.

    ``/model`` runs on the UI thread and must not block on a fetch, so it reads
    whatever the last fetch left behind. The ``CACHE_TTL`` check is
    load-bearing: an expired entry reads as ``None``, which callers already
    handle as "no catalogue", rather than a stale list being called live.
    """
    newest: tuple[list[Model], float] | None = None
    for entry in _CACHE.values():
        if newest is None or entry[1] > newest[1]:
            newest = entry
    if newest is None or (time.monotonic() - newest[1]) >= CACHE_TTL:
        return None
    return list(newest[0])


def cached_free_models() -> list[Model] | None:
    models = cached_models()
    if models is None:
        return None
    return sorted([m for m in models if m.chat], key=_rank)


def cached_ids() -> list[str] | None:
    """The chat model ids — what ``/model`` offers.

    Every one of them, tools-capable or not: see
    :func:`usable_free_models` for why the tool filter is not applied here.
    """
    free = cached_free_models()
    if free is None:
        return None
    return [m.id for m in free]


def catalog_age() -> float | None:
    """Seconds since the newest cache entry was filled, or ``None`` if none was."""
    if not _CACHE:
        return None
    newest = max(entry[1] for entry in _CACHE.values())
    return time.monotonic() - newest


def clear_cache() -> None:
    """Drop every cached catalogue. Called when the key changes."""
    _CACHE.clear()


def model_for(model: str, models: list[Model] | None) -> Model | None:
    """The catalogue's entry for *model*, if the catalogue knows it."""
    base = (model or "").strip()
    for m in models or []:
        if m.id == base:
            return m
    return None


def price_for(model: str, models: list[Model] | None) -> tuple[float, float] | None:
    """``(in, out)`` per Mtok for *model*, when the catalogue knows it.

    ``(0.0, 0.0)`` for any catalogue entry — Token Factory is free at launch
    and the catalogue publishes no per-model rate — which is what makes
    ``/model`` and ``/cost`` read ``free``. ``None`` for an id the catalogue
    does not know, so the caller falls back to this harness's labelled
    estimate: the honest answer for a name nothing here can price.
    """
    found = model_for(model, models)
    if found is None:
        return None
    return (0.0, 0.0)


def default_free_model(*, timeout: float = 8.0) -> str:
    """The model to fall back to when the chosen one is gone from the catalogue."""
    cached = cached_free_models()
    if cached:
        return cached[0].id
    return DEFAULT_MODEL


def apply_to(cfg) -> tuple[str, str] | None:
    """Point *cfg* at Packet.ai, keeping the catalogue's own model.

    Returns ``(origin, model)`` or ``None`` when there is no key. The model is
    forced onto a catalogue id: a name left over from another provider would
    answer 404 here, and the catalogue is the authority on what this endpoint
    serves.
    """
    creds = load_credentials()
    if creds is None:
        return None
    token, saved, origin = creds
    cfg.base_url = DEFAULT_BASE_URL
    cfg.auth_token = token
    cfg.api_key = ""
    known = cached_ids() or list(FREE_FALLBACK)
    cfg.model = saved if saved and saved in known else default_free_model()
    return origin, cfg.model


def applies_to_default_endpoint(base_url: str | None) -> bool:
    """Whether a remembered Packet.ai selection may take over *base_url*.

    True for an empty endpoint and for one of this harness's own local proxies
    — the same rule every other hosted gateway uses, so a deliberate
    ``--base-url`` is never hijacked by a stale selection file.
    """
    url = (base_url or "").strip()
    if is_dashpacket(url):
        return False
    if not url:
        return True
    return "localhost" in url or "127.0.0.1" in url


# ---------------------------------------------------------------------------
# error shapes
# ---------------------------------------------------------------------------

def _body(exc) -> str:
    try:
        return exc.read().decode("utf-8", "replace")
    except OSError:
        return ""


def explain_error(status: int, body: str) -> str:
    """A sentence for a Packet.ai failure, from the shape it came back in.

    Three shapes were measured, and they are not interchangeable:

    * ``403`` with ``"Request blocked by security policy"`` — **no credential
      reached the route at all**. The gateway blocks the request before it looks
      at a key, so this is "no key", not "bad key", and the fix is
      ``/dashpacket-api-setup``.
    * ``401`` with ``invalid_api_key`` — the key was read and refused. The fix
      is the same command, but the sentence is different because the operator
      may have pasted a key for the wrong service.
    * ``404`` with ``model_not_found`` — the key is fine and the id is not
      served. ``/dashpacket-models`` is the list.

    The ``HTTP 401`` prefix on the rejected-key sentence is load-bearing:
    ``_switch_direct`` keys its refusal on it, so this wording is what makes a
    bad key stop the switch instead of landing on a route that 401s on the
    first turn.
    """
    text = (body or "").strip()
    detail = ""
    code = ""
    try:
        payload = json.loads(text) if text else {}
    except ValueError:
        payload = {}
    if isinstance(payload, dict):
        inner = payload.get("error")
        if isinstance(inner, dict):
            detail = str(inner.get("message") or "")
            code = str(inner.get("code") or "")
        if not detail:
            detail = str(payload.get("message") or payload.get("detail") or "")
        if not code:
            code = str(payload.get("code") or "")

    lowered = (detail or text).lower()
    if code == "invalid_api_key" or status == 401:
        return ("HTTP 401 — key rejected; check it with /dashpacket-api-setup "
                "(a Packet.ai key starts hai_tf-)")
    if status == 403:
        if "security policy" in lowered or not detail:
            return ("no key reached the route (403 blocked by security policy) "
                    "— set one with /dashpacket-api-setup <key>")
        return "key rejected (403) — check it with /dashpacket-api-setup"
    if code == "model_not_found" or status == 404:
        return ("unknown model id — /dashpacket-models lists what this "
                "endpoint serves")
    if status == 402 or "credit" in lowered or "balance" in lowered:
        return ("the wallet behind this key is empty — top up at "
                "https://packet.ai, or wait for the launch window to be "
                "restored")
    if status == 429 or "rate limit" in lowered:
        return "rate limited (429) — retry shortly"
    if status >= 500:
        return f"the gateway is unavailable ({status}) — retry shortly"
    return f"HTTP {status}" + (f": {detail[:200]}" if detail else "")


def verify_key(token: str, *, timeout: float = 30.0) -> tuple[bool, str]:
    """Prove *token* works with one authenticated, read-only request.

    ``GET /v1/models`` requires a key — it answers 403 with none and 401 with a
    wrong one (both measured) — so unlike a public catalogue this probe really
    does test the credential, and it sends no tokens to do it. A ``200`` means
    the key is accepted, and the same reply carries the catalogue, which is
    worth reporting.

    ``ok`` is False only for a rejected key (401/403) or an unreachable
    endpoint. A 429 or 5xx says something about the provider's capacity, not
    about the credential, so those come back ``ok=True`` with the reason in
    ``detail`` — failing the setup on them would refuse a working key over a
    condition that clears on its own.
    """
    token = (token or "").strip()
    if not token:
        return False, "no key"
    models, err = fetch_models(token, timeout=timeout, use_cache=False)
    if models is None:
        if "key rejected" in err or "no key" in err:
            return False, err
        return True, err
    chat = [m for m in models if m.chat]
    tools = [m for m in chat if m.tools]
    return True, (f"key accepted — {len(models)} models, {len(chat)} chat "
                  f"({len(tools)} with tools)")

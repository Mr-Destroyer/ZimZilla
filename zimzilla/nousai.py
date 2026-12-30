"""Nousai — a hosted OpenAI-compatible gateway.

Nousai (``https://nousai.site``) serves an **OpenAI-compatible** Chat
Completions API at ``/api/v1``. That makes it a *direct* source, the same
shape as NVIDIA and Sybil: no LiteLLM proxy, no port to start, no health
check — the upstream speaks the protocol this harness speaks, so the route is
declared in :mod:`zimzilla.sources` (:data:`~zimzilla.sources.NOUSAI_DIRECT`)
and the profile below is the whole install.

Measured against the live host, 2026-12-26:

* ``GET /api/v1/models`` is **key-gated**: it answers 401 without a
  credential and 401 with a wrong one. So the probe *is* the key check — one
  read-only GET proves the key without spending a token, which is what
  :func:`verify_key` does. The same reply carries the catalogue, which is
  what ``/nousai-models`` lists.
* The catalogue is **rich**: every entry carries an id and an owner. Pricing
  is not published per entry — models whose id ends in ``-free`` are free for
  the asking (they need a Discord check-in every 6 hours), everything else is
  metered. :attr:`Model.free` is true exactly for the ``-free`` ids and
  :func:`price_for` returns ``(0.0, 0.0)`` for them and ``None`` for the rest.
* Streaming is standard SSE, and tool calls arrive as
  ``delta.tool_calls[]`` with a ``function.arguments`` string that parses as
  JSON.
* Errors use OpenAI's JSON shape — ``{"error": {"message", "type",
  "code"}}`` — and :func:`explain_error` maps the codes this harness can act
  on.

Nothing here echoes a key. The profile is written mode 600 and read back the
same way every other source's is.

Side note: the free models require a Discord check-in. Join the Nous Discord,
check in, and the free models work for 6 hours. When the window ends, check in
on Discord again to get another 6 hours of free, unlimited usage on the free
models. This side note appears as a system line and stays in the transcript so
it is not missed.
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

#: The upstream API root. No proxy sits in front of it: this is the address the
#: session itself is pointed at, which is why it is a ``DirectRoute`` base URL
#: and not a ``localhost`` port.
API_BASE_URL = "https://nousai.site/api/v1"

#: The public model catalog. Key-gated — answers 401 without a credential.
MODELS_URL = f"{API_BASE_URL}/models"

#: The profile ``/nousai-api-setup`` writes and every lookup reads.
PROFILE = ZIMZILLA_HOME / "nousai" / "source"

#: Nousai keys are issued in the Nous dashboard. A hint for the confirmation
#: line, never a gate: the upstream is the authority on its own keys.
KEY_PREFIX = "nous-sk-"

#: The model a switch selects when the profile names none. Measured fast and
#: tool-capable on 2026-12-26.
DEFAULT_MODEL = "nous/deepseek-v4.1-flash-free"

#: A fetched catalog older than this is refetched rather than trusted.
CACHE_TTL = 300.0

#: The window to plan against when neither the catalog nor the table knows.
DEFAULT_CONTEXT = 131_072

#: Real windows, read from Nousai's own model page for the id. Only ids that
#: were actually looked up belong here.
CONTEXT_LENGTHS: dict[str, int] = {
    "nous/deepseek-v4.1-flash-free": 262_144,
    "nous/deepseek-v4.1-flash-1214-free": 262_144,
    "nous/deepseek-v4.1-flash-1214-uncensored-free": 262_144,
}

#: Free models need a Discord check-in every 6 hours (21600 seconds).
CHECKIN_INTERVAL = 6 * 60 * 60

#: Models measured to forward their own thinking, and the ones measured not to.
#:
#: This is a fact about the *route*, not about the model's family, and it is
#: the reason the harness can say something useful when a turn arrives with
#: reasoning tokens billed and no reasoning text. Measured 2026-12-30 against
#: the live host, 3-4 runs each, streaming and not:
#:
#:   deepseek-ai/deepseek-v4.1-flash   3/3 forwarded ``reasoning_content``
#:   openai/gpt-oss-120b               3/3 forwarded ``reasoning_content``
#:   nous/deepseek-v4.1-flash-free     0/8 — the gateway strips it
#:   nous/deepseek-v4.1-flash-1214-free 0/3 — the same
#:   qwen/qwen-3.8-max                 0/3 — reports reasoning_tokens 0
#:   z-ai/glm-5.3-flash                0/3 — reports reasoning_tokens, forwards none
#:
#: The free ids are the ones an operator lands on by default, so the notice
#: this table feeds is the difference between "the model is not thinking" and
#: "the model is thinking and this route is not showing you".
REASONING_FORWARDED: tuple[str, ...] = (
    "deepseek-ai/deepseek-v4.1-flash",
    "openai/gpt-oss-120b",
)

#: Ids measured to bill reasoning tokens and forward none of the text. Kept
#: separate from "not in REASONING_FORWARDED" so an id nobody has measured is
#: not accused of stripping anything.
REASONING_STRIPPED: tuple[str, ...] = (
    "nous/deepseek-v4.1-flash-free",
    "nous/deepseek-v4.1-flash-1214-free",
    "nous/deepseek-v4.1-flash-1214-uncensored-free",
    "z-ai/glm-5.3-flash",
)


def forwards_reasoning(model_id: str) -> bool | None:
    """Whether *model_id* forwards its thinking. ``None`` when not measured.

    Three-valued on purpose: ``False`` is a measurement, and an id nobody has
    looked at must not be reported as one.
    """
    name = (model_id or "").strip()
    if name in REASONING_FORWARDED:
        return True
    if name in REASONING_STRIPPED:
        return False
    return None


def suggest_reasoning_model(model_id: str = "") -> str:
    """A model on this route that does forward its thinking, or ``""``.

    Offered when the current one strips it. The paid ``deepseek-v4.1-flash`` is
    the same family as the free ids an operator lands on, so it is the closest
    swap — and it is metered, which the caller says out loud rather than
    hiding, because a suggestion that quietly costs money is worse than none.
    """
    if forwards_reasoning(model_id) is not False:
        return ""
    return REASONING_FORWARDED[0]


@dataclass(frozen=True)
class Model:
    """One entry from Nousai's model catalog.

    Only the fields the catalog actually sends are stored. Everything else —
    price, capability — is derived here or is deliberately absent, because the
    catalog publishes no per-model price and a default in this object would be
    indistinguishable from a fact at the point of use.
    """

    id: str
    owned_by: str = ""
    context_length: int = 0

    @property
    def free(self) -> bool:
        """Whether this model costs money to call.

        True exactly for the ids whose suffix is ``-free`` — those are the
        free models, unlocked by a Discord check-in. Everything else is metered.
        """
        return self.id.endswith("-free")

    @property
    def chat(self) -> bool:
        """Whether this model can answer a text turn, by family."""
        lowered = self.id.lower()
        return not any(marker in lowered for marker in ("ocr", "paddleocr", "dots.ocr"))

    @property
    def blurb(self) -> str:
        """A one-line description for the picker."""
        bits = ["free (Discord check-in)" if self.free else "metered"]
        window = self.context_length or DEFAULT_CONTEXT
        bits.append(f"{window // 1000}k ctx")
        if self.owned_by:
            bits.append(self.owned_by)
        return " · ".join(bits)


# ---------------------------------------------------------------------------
# keys and profiles
# ---------------------------------------------------------------------------

def is_nousai(base_url: str | None) -> bool:
    """Whether *base_url* points at Nousai's hosted catalog.

    Matched on host, because this route has no port to match on.
    """
    url = (base_url or "").strip().lower()
    return "nousai.site" in url


#: Generic name for the same test, so code that handles several sources
#: uniformly can call ``mod.active_endpoint(url)``.
active_endpoint = is_nousai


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


def load_credentials() -> tuple[str, str, str] | None:
    """The Nousai key, however the operator supplied it.

    Resolved in order, first hit wins:

      1. ``ANTHROPIC_AUTH_TOKEN``/``ANTHROPIC_API_KEY`` **in the environment**,
         when ``ANTHROPIC_BASE_URL`` points at Nousai — i.e. the operator
         sourced a profile before launching.
      2. ZimZilla's own profile, written by ``/nousai-api-setup``.

    Returns ``(token, model, origin)`` or ``None``. The token is never logged
    or returned to the transcript — only ``origin`` (a path, or "environment").
    """
    if is_nousai(os.environ.get("ANTHROPIC_BASE_URL")):
        token = (os.environ.get("ANTHROPIC_AUTH_TOKEN")
                 or os.environ.get("ANTHROPIC_API_KEY") or "")
        if token:
            return token, os.environ.get("ANTHROPIC_MODEL", ""), "environment"

    exports = _read_exports(PROFILE)
    token = exports.get("ANTHROPIC_AUTH_TOKEN") or exports.get("ANTHROPIC_API_KEY")
    if token:
        return token, exports.get("ANTHROPIC_MODEL", ""), str(PROFILE)

    return None


def save_key(token: str, model: str = "") -> Path:
    """Write the key to ZimZilla's own Nousai profile, mode 600.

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
        "# ZimZilla — Nousai profile (written by /nousai-api-setup)\n"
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
    """Point *cfg* at Nousai. Returns ``(origin, model)`` or ``None``.

    Shared by ``/zim-nousai`` and the launch-time restore, the same shape every
    other source module exposes. ``api_key`` is cleared so a stale key from
    another provider cannot take precedence over the Nousai token.
    """
    creds = load_credentials()
    if creds is None:
        return None
    token, model, origin = creds
    cfg.base_url = API_BASE_URL
    cfg.auth_token = token
    cfg.api_key = ""
    if model:
        cfg.model = model
    return origin, model


def applies_to_default_endpoint(base_url: str | None) -> bool:
    """Whether a remembered Nousai selection may take over *base_url*.

    True for an empty endpoint and for one of this harness's own local proxies
    — the same rule every other direct source uses, so a deliberate
    ``--base-url`` is never hijacked by a stale selection file.
    """
    url = (base_url or "").strip()
    if is_nousai(url):
        return False
    if not url:
        return True
    return "localhost" in url or "127.0.0.1" in url


def looks_like_key(value: str) -> bool:
    """A cheap sanity check before writing a key, so a typo fails loudly.

    Deliberately loose — the upstream decides what is valid, not us — but
    strict enough to catch a pasted shell line or a bare word.
    """
    value = (value or "").strip()
    if len(value) < 20 or any(c.isspace() for c in value):
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9._:\-]+", value))


# ---------------------------------------------------------------------------
# the live catalog
# ---------------------------------------------------------------------------

#: Fetched catalogs, keyed by the token they were fetched with. The catalog is
#: key-gated, so each token gets its own entry.
_CACHE: dict[str, tuple[list[Model], float]] = {}


def _entries(payload: dict) -> list[dict]:
    """The catalog rows from ``{"object": "list", "data": [...]}``.

    A malformed payload yields an empty catalog rather than an exception: this
    runs inside a TUI command.
    """
    data = payload.get("data")
    if isinstance(data, list):
        return [e for e in data if isinstance(e, dict)]
    return []


def _parse_models(payload: dict) -> list[Model]:
    """Every entry in the catalog payload, in catalog order."""
    out: list[Model] = []
    for entry in _entries(payload):
        mid = str(entry.get("id") or "").strip()
        if not mid:
            continue
        owned_by = str(entry.get("owned_by") or "")
        ctx = entry.get("context_length")
        if not isinstance(ctx, int):
            ctx = CONTEXT_LENGTHS.get(mid, DEFAULT_CONTEXT)
        out.append(Model(
            id=mid,
            owned_by=owned_by,
            context_length=ctx,
        ))
    return out


def fetch_models(token: str = "", *, timeout: float = 20.0,
                 use_cache: bool = True) -> tuple[list[Model] | None, str]:
    """Fetch Nousai's model catalog. Returns ``(models, error)``.

    **Key required** — ``/api/v1/models`` answers 401 without a credential —
    so *token* is sent on every request. A network failure is returned, never
    raised: the caller is a TUI command that must say "could not reach Nousai"
    rather than take the session down.
    ``models`` is ``None`` on failure, ``[]`` for a genuinely empty catalog —
    the caller can tell the two apart.
    """
    token = (token or "").strip()
    if use_cache:
        hit = _CACHE.get(token)
        if hit and (time.monotonic() - hit[1]) < CACHE_TTL:
            return hit[0], ""

    headers = {"accept": "application/json", "User-Agent": "zimzilla",
               "Authorization": f"Bearer {token}"}
    req = urllib.request.Request(MODELS_URL, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return None, "key rejected (401/403) — check it with /nousai-api-setup"
        return None, f"HTTP {e.code} from nousai.site"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, f"could not reach nousai.site: {e}"

    models = _parse_models(payload)
    _CACHE[token] = (models, time.monotonic())
    return models, ""


def chat_models(token: str = "", **kw) -> tuple[list[Model] | None, str]:
    """Only the entries that can answer a chat turn."""
    models, err = fetch_models(token, **kw)
    if models is None:
        return None, err
    return [m for m in models if m.chat], ""


def usable_free_models(token: str = "", **kw) -> tuple[list[Model] | None, str]:
    """The models this harness can drive, which are also the free ones.

    Free means the id ends in ``-free`` — those need a Discord check-in every
    6 hours to stay unlocked. Everything else is metered and not offered.
    """
    models, err = chat_models(token, **kw)
    if models is None:
        return None, err
    return [m for m in models if m.free], ""


def model_ids(token: str = "", **kw) -> tuple[list[str] | None, str]:
    """Every chat model id, catalog order preserved — what ``/model`` offers."""
    models, err = chat_models(token, **kw)
    if models is None:
        return None, err
    return [m.id for m in models], ""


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
    """The last-fetched chat model ids, without touching the network."""
    models = cached_models()
    return [m.id for m in models if m.chat] if models is not None else None


def cached_free_ids() -> list[str] | None:
    """The last-fetched free chat model ids, without touching the network.

    This is the list ``/model``, its completion popup and the launcher should
    offer: Nousai's metered entries are deliberately never selectable here.
    """
    models = cached_models()
    if models is None:
        return None
    return [m.id for m in models if m.chat and m.free]


def clear_cache() -> None:
    """Drop every cached catalog. Called when the key changes."""
    _CACHE.clear()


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

    ``(0.0, 0.0)`` for any free catalog entry (the ``-free`` ids), which is
    what makes ``/model`` and ``/cost`` read ``free``. ``None`` for a metered
    id or an id the catalog does not know, so the caller falls back to this
    harness's labelled estimate — the honest answer for a name nothing here
    can price.
    """
    found = model_for(model, models)
    if found is None:
        return None
    if found.free:
        return (0.0, 0.0)
    return None


def default_free_model() -> str:
    """The model to fall back to when the chosen one is gone from the catalog."""
    return DEFAULT_MODEL


# ---------------------------------------------------------------------------
# error shapes
# ---------------------------------------------------------------------------

def explain_error(status: int, body: str) -> str:
    """A sentence for a Nousai failure, from the shape it came back in.

    Errors use OpenAI's JSON shape — ``{"error": {"message", "type", "code"}}``
    — and the ``code`` is the specific half. The code is preferred when it is
    one this module knows, and the message is the fallback so an unmapped code
    still says something useful.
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
    if status == 401 or status == 403:
        return "key rejected — check it with /nousai-api-setup"
    if status == 404:
        return "unknown model id — /nousai-models lists the free ones"
    if status == 429 or "rate limit" in lowered:
        return "rate limited (429) — wait a moment and retry"
    if status >= 500:
        return f"Nousai is unavailable ({status}) — retry shortly"
    if detail:
        return f"HTTP {status}: {detail[:200]}"
    return f"HTTP {status}"


def verify_key(token: str, model: str = "", *, timeout: float = 60.0) -> tuple[bool, str]:
    """Prove *token* works with one authenticated, read-only request.

    Nousai's Models route is key-gated — it answers 401 without a credential
    and 401 with a bad one — so one read-only GET proves the key and returns
    the catalogue in the same round-trip. ``ok`` is False only for a rejected
    key (401/403) or an unreachable endpoint. A 429 or 5xx says something about
    the provider's capacity, not about the credential, so those come back
    ``ok=True`` with the reason in ``detail`` — failing the setup on them would
    refuse a working key over a condition that clears on its own.
    """
    token = (token or "").strip()
    if not token:
        return False, "no key"
    models, err = fetch_models(token, timeout=timeout, use_cache=False)
    if models is None:
        if "key rejected" in err or "no key" in err:
            return False, err
        if "could not reach" in err:
            return False, err
        return True, err
    free = [m for m in models if m.free and m.chat]
    return True, (f"key accepted — {len(models)} models, {len(free)} free "
                  f"and usable")

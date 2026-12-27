"""PrismRouter — a hosted OpenAI-compatible gateway with a free catalog.

PrismRouter (``https://claude.c00l.site``) serves an **OpenAI-compatible** Chat
Completions API at ``/v1``. That makes it a *direct* source, the same shape as
Sybil and Nousai: no LiteLLM proxy, no port to start, no health check — the
upstream speaks the protocol this harness speaks, so the route is declared in
:mod:`zimzilla.sources` (:data:`~zimzilla.sources.PRISMROUTER_DIRECT`) and the
profile below is the whole install.

Measured against the live host, 2026-12-27:

* ``GET /v1/models`` is **key-gated**: it answers 401 without a credential. So
  the probe *is* the key check — one read-only GET proves the key without
  spending a token, which is what :func:`verify_key` does. The same reply
  carries the catalogue, which is what ``/prismrouter-models`` lists.
* The catalogue is **rich**: every entry carries an id, and most carry a
  context window, max output tokens, input/output modalities, a tool-call flag
  and a reasoning flag. Some entries (the ``prism/auto*`` routers) publish no
  metadata at all; those are kept as router entries with safe defaults.
* **Every model is free.** The upstream publishes reference pricing in its
  catalogue metadata, but on this route all of it is covered — so
  :attr:`Model.free` is true for every entry and :func:`price_for` returns
  ``(0.0, 0.0)``. ``/prismrouter-models`` lists the entire catalogue, not a
  filtered subset, because there is no paid tier to hide.
* Streaming is standard SSE, and tool calls arrive as
  ``delta.tool_calls[]`` with a ``function.arguments`` string that parses as
  JSON. Reasoning is forwarded as ``reasoning_content`` — the spelling
  ``openai_compat._delta_reasoning`` already reads.
* Errors use OpenAI's JSON shape — ``{"error": {"message", "type", "code"}}``
  — and :func:`explain_error` maps the codes this harness can act on.

Nothing here echoes a key. The profile is written mode 600 and read back the
same way every other source's is.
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
CLAUDE_SOURCE = Path(os.environ.get("ZIMZILLA_CLAUDE_SOURCE")
                     or (Path.home() / "claude-source"))

#: The upstream API root. No proxy sits in front of it: this is the address the
#: session itself is pointed at, which is why it is a ``DirectRoute`` base URL
#: and not a ``localhost`` port.
API_BASE_URL = "https://claude.c00l.site/v1"

#: The model catalog. Key-gated — answers 401 without a credential.
MODELS_URL = f"{API_BASE_URL}/models"

#: The profile ``/prismrouter-api-setup`` writes and every lookup reads.
PROFILE = ZIMZILLA_HOME / "prismrouter" / "source"

#: PrismRouter keys start with ``sk-ant-`` in the live example. A hint for the
#: confirmation line, never a gate: the upstream is the authority on its own
#: keys.
KEY_PREFIX = "sk-ant-"

#: The model a switch selects when the profile names none. Measured
#: tool-capable, reasoning-capable and 1M-context on 2026-12-27.
DEFAULT_MODEL = "deepseek-v4.1-flash-1214"

#: A fetched catalog older than this is refetched rather than trusted.
CACHE_TTL = 300.0

#: The window to plan against when the catalog publishes none (the router
#: entries, or a malformed entry). Unknown ids get 128K, not the harness's 1M.
DEFAULT_CONTEXT = 131_072

#: Real windows for the ids that carry them, used only if a payload omits the
#: field. Read from the live catalog on 2026-12-27.
CONTEXT_LENGTHS: dict[str, int] = {
    "MiniMax-M3": 1_000_000,
    "MiniMax-M4": 1_000_000,
    "claude-opus-4-5": 200_000,
    "deepseek-v4.1-flash-1214": 1_048_576,
    "gemini-3.1-flash-lite-image": 65_536,
    "gemini-3.8-flash": 1_048_576,
    "gemini-4-carbon": 1_048_576,
    "gemini-4-helium": 1_048_576,
    "gemini-4-hydrogen": 1_048_576,
    "gpt-3.5-turbo": 16_384,
    "gpt-6-luna": 1_050_000,
    "gpt-oss-120b": 131_072,
    "gpt-oss-20b": 131_072,
    "grok-4.6": 524_288,
    "grok-4.7": 524_288,
    "kimi-k3": 1_048_576,
    "kimi-k3.1-pro": 1_048_576,
    "nano-banana-2.1": 131_072,
    "qwen3.8-27b": 131_072,
    "qwen4-35b-a3b": 1_000_000,
    "scary/use/for/rp/only/gpt-6.1-sol": 1_050_000,
    "z/glm-5.2": 1_000_000,
    "z/glm-5.3": 1_000_000,
    "z/glm-5.3-flash": 1_000_000,
    "z/glm-5.4": 1_000_000,
}


def _as_int(value, default: int = 0) -> int:
    """An integer from a JSON value, ignoring bools and junk."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    return default


def _modalities(entry: dict, metadata: dict) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(input, output)`` modality names from the top level or metadata."""
    raw = entry.get("modalities")
    if not isinstance(raw, dict):
        raw = metadata.get("modalities")
    if not isinstance(raw, dict):
        return (), ()

    def _names(key: str) -> tuple[str, ...]:
        values = raw.get(key)
        if not isinstance(values, list):
            return ()
        return tuple(str(v).strip().lower() for v in values
                     if isinstance(v, str) and v.strip())

    return _names("input"), _names("output")


@dataclass(frozen=True)
class Model:
    """One entry from PrismRouter's model catalog.

    The catalog publishes a window, output ceiling, modalities, a tool flag and
    a reasoning flag; all of those are carried here. Pricing is handled
    separately: every model on this route is free, so :attr:`free` is always
    true and :func:`price_for` always answers ``(0.0, 0.0)``.
    """

    id: str
    owned_by: str = ""
    context_length: int = 0
    max_output_tokens: int = 0
    input_modalities: tuple[str, ...] = ()
    output_modalities: tuple[str, ...] = ()
    reasoning: bool = False
    tool_call: bool = False
    name: str = ""
    description: str = ""

    @property
    def free(self) -> bool:
        """Whether this model costs money to call — always, on this route."""
        return True

    @property
    def chat(self) -> bool:
        """Whether this model can answer a text turn.

        Entries that publish no modalities (the ``prism/auto`` routers) are
        assumed to answer text. Image-only, audio-only and speech models are
        not chat models; they are still listed by ``/models`` because the whole
        catalogue is free.
        """
        if not self.output_modalities:
            return True
        return "text" in self.output_modalities

    @property
    def blurb(self) -> str:
        """A one-line description for the picker and the /models listing."""
        bits = ["free"]
        window = self.context_length
        if window > 0:
            bits.append(f"{window // 1000}k ctx")
        if self.tool_call:
            bits.append("tools")
        if self.reasoning:
            bits.append("reasoning")
        if self.output_modalities:
            extras = [m for m in self.output_modalities if m != "text"]
            if "text" not in self.output_modalities:
                bits.append(f"{'/'.join(self.output_modalities)} out")
            elif extras:
                bits.append(f"+{'/'.join(extras)} out")
        if self.name and self.name != self.id:
            bits.append(self.name)
        return " · ".join(bits)


# ---------------------------------------------------------------------------
# keys and profiles
# ---------------------------------------------------------------------------

def is_prismrouter(base_url: str | None) -> bool:
    """Whether *base_url* points at PrismRouter's hosted catalog.

    Matched on host, because this route has no port to match on.
    """
    url = (base_url or "").strip().lower()
    return "claude.c00l.site" in url


#: Generic name for the same test, so code that handles several sources
#: uniformly can call ``mod.active_endpoint(url)``.
active_endpoint = is_prismrouter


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
    """The PrismRouter key, however the operator supplied it.

    Resolved in order, first hit wins:

      1. ``ANTHROPIC_AUTH_TOKEN``/``ANTHROPIC_API_KEY`` **in the environment**,
         when ``ANTHROPIC_BASE_URL`` points at PrismRouter — i.e. the operator
         sourced a profile before launching.
      2. ZimZilla's own profile, written by ``/prismrouter-api-setup``.
      3. Any profile under ``~/claude-source`` aimed at this host.

    Returns ``(token, model, origin)`` or ``None``. The token is never logged
    or returned to the transcript — only ``origin`` (a path, or "environment").
    """
    if is_prismrouter(os.environ.get("ANTHROPIC_BASE_URL")):
        token = (os.environ.get("ANTHROPIC_AUTH_TOKEN")
                 or os.environ.get("ANTHROPIC_API_KEY") or "")
        if token:
            return token, os.environ.get("ANTHROPIC_MODEL", ""), "environment"

    exports = _read_exports(PROFILE)
    token = exports.get("ANTHROPIC_AUTH_TOKEN") or exports.get("ANTHROPIC_API_KEY")
    if token:
        return token, exports.get("ANTHROPIC_MODEL", ""), str(PROFILE)

    return _key_from_claude_source()


def _key_from_claude_source() -> tuple[str, str, str] | None:
    """A PrismRouter key already sitting in ``~/claude-source/<name>``."""
    try:
        entries = sorted(CLAUDE_SOURCE.iterdir())
    except OSError:
        return None
    for path in entries:
        if not path.is_file():
            continue
        exports = _read_exports(path)
        if not is_prismrouter(exports.get("ANTHROPIC_BASE_URL")):
            continue
        token = exports.get("ANTHROPIC_AUTH_TOKEN") or exports.get("ANTHROPIC_API_KEY")
        if token:
            return token, exports.get("ANTHROPIC_MODEL", ""), str(path)
    return None


def save_key(token: str, model: str = "") -> Path:
    """Write the key to ZimZilla's own PrismRouter profile, mode 600.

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
        "# ZimZilla — PrismRouter profile (written by /prismrouter-api-setup)\n"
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
    """Point *cfg* at PrismRouter. Returns ``(origin, model)`` or ``None``.

    Shared by ``/zim-prismrouter`` and the launch-time restore, the same shape
    every other source module exposes. ``api_key`` is cleared so a stale key
    from another provider cannot take precedence over the PrismRouter token.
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
    """Whether a remembered PrismRouter selection may take over *base_url*.

    True for an empty endpoint and for one of this harness's own local proxies
    — the same rule every other direct source uses, so a deliberate
    ``--base-url`` is never hijacked by a stale selection file.
    """
    url = (base_url or "").strip()
    if is_prismrouter(url):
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
        metadata = entry.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        owned_by = str(entry.get("owned_by") or "")
        inputs, outputs = _modalities(entry, metadata)
        ctx = entry.get("context_length")
        if not isinstance(ctx, int) or isinstance(ctx, bool):
            ctx = CONTEXT_LENGTHS.get(mid, DEFAULT_CONTEXT)
        # The live catalog sends 0 for audio/image models with no window. A
        # present 0 is a fact, not a missing field — keep it so the harness
        # does not plan a 128K prompt against a model that takes none.
        max_out = entry.get("max_output_tokens")
        if not isinstance(max_out, int) or isinstance(max_out, bool):
            max_out = _as_int(metadata.get("limit", {}).get("output")
                              if isinstance(metadata.get("limit"), dict) else None)
        reasoning = entry.get("reasoning")
        if not isinstance(reasoning, bool):
            reasoning = bool(metadata.get("reasoning"))
        tool_call = metadata.get("tool_call")
        if not isinstance(tool_call, bool):
            tool_call = bool(entry.get("tool_call"))
        name = metadata.get("name")
        description = metadata.get("description")
        out.append(Model(
            id=mid,
            owned_by=owned_by,
            context_length=ctx,
            max_output_tokens=max_out if max_out > 0 else 0,
            input_modalities=inputs,
            output_modalities=outputs,
            reasoning=reasoning,
            tool_call=tool_call,
            name=str(name) if isinstance(name, str) else "",
            description=str(description) if isinstance(description, str) else "",
        ))
    return out


def fetch_models(token: str = "", *, timeout: float = 20.0,
                 use_cache: bool = True) -> tuple[list[Model] | None, str]:
    """Fetch PrismRouter's model catalog. Returns ``(models, error)``.

    **Key required** — ``/v1/models`` answers 401 without a credential — so
    *token* is sent on every request. A network failure is returned, never
    raised: the caller is a TUI command that must say "could not reach
    PrismRouter" rather than take the session down.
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
            return None, (f"HTTP {e.code} from claude.c00l.site — key rejected; "
                          "check it with /prismrouter-api-setup")
        return None, f"HTTP {e.code} from claude.c00l.site"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, f"could not reach claude.c00l.site: {e}"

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
    """Every catalog entry — all of them are free on this route.

    Unlike the other gateways this deliberately does NOT filter to chat-only
    models: the operator asked for ``/models`` to show the complete catalogue
    because nothing here is metered. Image, audio and router entries are
    included alongside the text chat models; each entry's blurb says what it
    outputs.
    """
    return fetch_models(token, **kw)


def model_ids(token: str = "", **kw) -> tuple[list[str] | None, str]:
    """Every model id, catalog order preserved — what ``/model`` offers."""
    models, err = fetch_models(token, **kw)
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
    """The last-fetched catalog ids, without touching the network."""
    models = cached_models()
    return [m.id for m in models] if models is not None else None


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

    Every catalog entry is free on this route, so any known id is
    ``(0.0, 0.0)``, which is what makes ``/model`` and ``/cost`` read
    ``free``. ``None`` for an id the catalog does not know, so the caller
    falls back to this harness's labelled estimate — the honest answer for a
    name nothing here can price.
    """
    found = model_for(model, models)
    if found is None:
        return None
    return (0.0, 0.0)


def default_free_model() -> str:
    """The model to fall back to when the chosen one is gone from the catalog."""
    return DEFAULT_MODEL


# ---------------------------------------------------------------------------
# error shapes
# ---------------------------------------------------------------------------

def explain_error(status: int, body: str) -> str:
    """A sentence for a PrismRouter failure, from the shape it came back in.

    Errors use OpenAI's JSON shape — ``{"error": {"message", "type", "code"}}``
    — and the code is the specific half. The code is preferred when it is one
    this module knows, and the message is the fallback so an unmapped code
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
        return "key rejected — check it with /prismrouter-api-setup"
    if status == 404:
        return "unknown model id — /prismrouter-models lists every model"
    if status == 429 or "rate limit" in lowered:
        return "rate limited (429) — wait a moment and retry"
    if status >= 500:
        return f"PrismRouter is unavailable ({status}) — retry shortly"
    if detail:
        return f"HTTP {status}: {detail[:200]}"
    return f"HTTP {status}"


def verify_key(token: str, model: str = "", *, timeout: float = 60.0) -> tuple[bool, str]:
    """Prove *token* works with one authenticated, read-only request.

    PrismRouter's Models route is key-gated — it answers 401 without a
    credential — so one read-only GET proves the key and returns the catalogue
    in the same round-trip. ``ok`` is False only for a rejected key (401/403)
    or an unreachable endpoint. A 429 or 5xx says something about the
    provider's capacity, not about the credential, so those come back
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
    return True, (f"key accepted — {len(models)} models, all free")

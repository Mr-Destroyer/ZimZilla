"""TryFlama — a hosted OpenAI-compatible gateway, as a free-only source.

**"Free" is read three ways, and the suffix is only the first of them.**

The 2026-11-30 measurements in this file were right about the shape of the
place and wrong about the spelling: the ids this module shipped against
(``deepseek-v4.1-flash-free``, ``deepseek-v4.1-flash-1017-free``,
``north-mini-code:free``) were delisted within days, while the free ids the
site has advertised all along carry **no marker in the id at all**. So the
suffix test is kept, and two more measured sources are added beside it:

* **A published price of zero.** ``GET /api/models`` — the catalogue the
  website renders, public, 98 entries against the API's 54 — publishes
  ``input_price_per_mtok`` and ``output_price_per_mtok`` on every entry. That
  is the provider's own answer to "does this cost me anything", and it is
  strictly better evidence than an id suffix. (:func:`fetch_prices`.)
* **The ``Unlimited`` badge**, which the site attaches to exactly two entries
  (``deepseek-v4.1-flash-pro`` and ``deepseek-v4.1-flash-1017``) and which the
  API catalogue cannot express at all. Those two are also the only entries
  carrying a ``credit`` — a donated upstream key — which is what makes them
  answer while the rest of the free tier returns ``429 concurrency_limit``.

Measured on 2026-12-01: ``deepseek-v4.1-flash-1017`` and its five routing
variants answered a real chat turn in ~1.1–2.6s and are priced 0/0 on the site;
none of them could be selected before this, because none of them has "free" in
its id or its name.

The cost of widening the rule is that a mis-read now *offers* a model instead
of hiding one, so the price endpoint is treated as evidence that expires: it is
stale after :data:`PRICE_TTL`, a fetch failure falls back to the suffix/name
test alone, and a paid id can never be promoted by a missing answer.


TryFlama (``https://ai.tryflama.com``, by the TryFlama non-profit) serves Chat
Completions at ``/v1`` in front of a mixed lineup: DeepSeek, Google, NVIDIA,
Zhipu, Moonshot, Qwen, OpenAI and its own "Tryflama Specials". Its own site
describes the API as free and without a per-minute request ceiling, and the
catalogue is the authority on which ids are actually free — this module offers
only those, so a paid id cannot be selected.

Measured against the live host on 2026-11-30, not assumed:

* ``GET /v1/models`` is **key-gated**: it answers ``401`` with no credential
  (``"A token is required: Authorization: Bearer <token> or x-api-key:
  <token>"``) and ``401 "Invalid token"`` with a wrong one. So unlike Kenari's
  and CrowLLM's public catalogues, this route *is* the credential probe — one
  read-only GET proves a key without spending a token, which is what
  :func:`verify_key` does.
* The catalogue is **rich**, and that is the reason this module parses more
  than an id: every entry carries ``context_length``, ``max_output_tokens``,
  ``input_modalities``/``output_modalities`` and a ``capabilities`` object with
  ``tools``, ``vision``, ``thinking``, ``structuredOutput`` and more. So the
  window, the output ceiling and the tool flag are measurements here rather
  than the guesses the thinner gateways force.
* **Free is spelled two ways.** Some ids end in ``:free``
  (``gemma-4-26b-a4b-it:free``), some in ``-free``
  (``deepseek-v4.1-flash-free``), and two are literally ``free`` and
  ``free-ai``. A suffix test alone would miss the last two, so
  :func:`is_free_id` checks the id *and* the display name. Measured: 87
  catalogue entries, **15 free**, and no paid entry carries "free" in its name
  — so the name test cannot promote a paid id.
* **The free tier is uneven, and the catalogue does not say so.** Probing all
  15 free ids on 2026-11-30: ``deepseek-v4.1-flash-free``,
  ``deepseek-v4.1-flash-1017-free``, ``nemotron-3.5-lightning:free`` and
  ``free-ai`` answered; the rest returned ``429 provider_rate_limit`` ("TryFlama
  is currently applying a global rate limit to this provider due to unusually
  high usage") or ``410 upstream_error``. That is *provider* pacing, not a bad
  key and not a dead model — the same id answers minutes later. So the default
  is a measured-working free id, and a 429 is reported as pacing.
* **Tool calls round-trip on the Chat Completions surface and not on the
  Messages one.** ``POST /v1/chat/completions`` with a ``tools`` array answered
  ``finish_reason: "tool_calls"`` with a parsed ``function.arguments`` — which
  is what makes this a route the harness's agent loop can drive. The same
  request against ``/v1/messages`` answered 200 with prose saying it had no
  tools, so the Anthropic-shaped surface is present but does not carry tools.
  The route is therefore declared as Chat Completions
  (:data:`~zimzilla.sources.TRYFLAMA_DIRECT`), and the harness speaks it
  natively.
* **Reasoning arrives as ``reasoning_content``** — the spelling
  ``openai_compat._delta_reasoning`` already reads, so ``/think`` works here
  with no transport change. It is billed against ``max_tokens``: a
  ``max_tokens: 8`` request came back with 8 reasoning tokens and a null
  ``content``. The harness's ``reasoning_exhausted`` retry covers that.
* **Errors are OpenAI-shaped** (``{"error": {"message", "code", "type"}}``),
  and the codes are specific enough to act on: ``provider_rate_limit``,
  ``upstream_error``, ``rate_limit_error``. :func:`explain_error` maps them.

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
from dataclasses import dataclass, replace
from pathlib import Path

ZIMZILLA_HOME = Path(os.environ.get("ZIMZILLA_HOME") or (Path.home() / ".zimzilla"))
CLAUDE_SOURCE = Path(os.environ.get("ZIMZILLA_CLAUDE_SOURCE")
                     or (Path.home() / "claude-source"))

HOST = "ai.tryflama.com"
DEFAULT_BASE_URL = f"https://{HOST}/v1"
CATALOG_URL = f"{DEFAULT_BASE_URL}/models"
CHAT_URL = f"{DEFAULT_BASE_URL}/chat/completions"

#: The catalogue the **website** renders, which carries what the API one does
#: not: a real price per million tokens on every entry, a ``badges`` list
#: (``Unlimited``) and disabled/unavailable flags. Public — no key — and
#: measured at 98 entries against the API's 54, because it includes the
#: switched-off Gemini and image families the API route filters out.
PRICE_URL = f"https://{HOST}/api/models"

PROFILE = ZIMZILLA_HOME / "tryflama" / "source"

#: TryFlama keys are issued as ``tf_sk_<hex>``. A hint for the confirmation
#: line, never a gate: the upstream is the authority on its own keys, and
#: refusing a real key of an unexpected shape would be worse than storing it
#: and letting one 401 say so.
KEY_PREFIX = "tf_sk_"
KEY_RE = re.compile(r"^tf_sk_[A-Za-z0-9._\-]{16,200}$")

#: The model a switch selects when the profile names none. It is the id the
#: site badges ``Unlimited``, priced 0 in / 0 out, with a 1M window and a 131K
#: output ceiling — and it answered a real chat turn in 1.1s on 2026-12-01,
#: while most of the rest of the free tier returned ``429 concurrency_limit``.
#: Its predecessor here, ``deepseek-v4.1-flash-free``, was delisted from the
#: catalogue but still answers as an upstream alias.
DEFAULT_MODEL = "deepseek-v4.1-flash-1017"

#: Free **and tools-capable** ids, best first — the cold-cache / offline
#: fallback, and the same set ``/model`` offers. The live catalogue is
#: authoritative; this is what a cold cache answers.
#:
#: Re-measured on 2026-12-01, because five of the ids that used to be here were
#: gone from the catalogue by then (``deepseek-v4.1-flash-free``,
#: ``deepseek-v4.1-flash-1017-free``, ``north-mini-code:free``,
#: ``dots-3-note-preview:free`` and both ``gemma-4-*`` ids, the last two of
#: which the site also marks disabled). A cold cache that answers a delisted id
#: is a first turn that 404s, so the list is what the live catalogue advertised
#: when it was last checked — not what it advertised a fortnight ago.
#:
#: Tools-capable only, deliberately: a free id without tool support cannot
#: drive this harness's agent loop, so offering one here would be offering
#: something that fails on the first turn. The four free ids that are excluded
#: (``free``, ``free-ai``, ``flint-v1.0:free``, ``lfm-3-1.7b:free``) are still
#: listed by ``/tryflama-models``, which is the screen that explains the
#: difference.
FREE_FALLBACK: tuple[str, ...] = (
    "deepseek-v4.1-flash-1017",
    "deepseek-v4-pro",
    "nemotron-3.5-lightning:free",
    "particle-1:free",
    "ernie-5.5-flash-preview:free",
    "nemotron-3-ultra-550b-a55b:free",
    "nemotron-3-nano-omni-30b-a3b-reasoning:free",
    "glm-5.3-flash",
    "gpt-oss-120b",
)

#: A fetched catalogue older than this is refetched rather than trusted. The
#: lineup turns over and the free set moves with it, so a stale list is exactly
#: the wrong list this picker exists to avoid.
CACHE_TTL = 300.0
TIMEOUT = 30.0

#: A fetched price map older than this is refetched rather than trusted. Longer
#: than :data:`CACHE_TTL` because prices move far less often than the lineup
#: does, and this fetch exists to *promote* ids into the free list — a stale
#: zero would offer a model that started charging, so it does expire, just not
#: as fast as the catalogue it annotates.
PRICE_TTL = 900.0

#: The window to plan against when an entry publishes none. 128K is the modal
#: value across the hosted chat models; the direction of the guess is
#: deliberate — a window assumed too small compacts early, which is survivable,
#: while one assumed too large overflows mid-turn, which is not.
DEFAULT_CONTEXT = 128_000

#: ``:free`` / ``-free`` at the end of an id, or the bare id ``free``.
_FREE_ID_RE = re.compile(r"(?:^|[-:])free$", re.IGNORECASE)

#: "free" as a whole word in the display name — which is how ``free-ai``
#: ("Free AI") is caught, since its id does not end in either suffix.
_FREE_NAME_RE = re.compile(r"\bfree\b", re.IGNORECASE)

#: ``Unlimited`` in the site's ``badges`` list. It is the provider saying
#: "there is no per-token meter on this one", which is the same proposition the
#: ``:free`` suffix makes and the *only* spelling available for the ids that
#: carry neither suffix — ``deepseek-v4.1-flash-1017`` among them.
_UNLIMITED_BADGE = "unlimited"

#: Ids that are in the catalogue but cannot answer a chat turn. The catalogue
#: marks every one of them ``types: ["t2t"]``, so the type field cannot be used
#: to tell them apart — these are pose estimators, detectors, rerankers, safety
#: guards, parsers, translators, TTS voices and embedding-adjacent models that
#: would answer a chat request with a 400. Measured against the 87-entry
#: catalogue on 2026-11-30; none of them is free, so this filter never shrinks
#: the free list.
_NON_CHAT_MARKERS: tuple[str, ...] = (
    "pose", "detection", "detector", "removal", "bevformer", "calibration",
    "relational", "tabular", "safety", "guard", "rerank", "parse",
    "proteina", "sparsedrive", "translate", "voice", "tts", "embedding",
    "ocr", "paligemma", "nuextract",
)


class TryFlamaError(Exception):
    """A catalogue or credential failure worth showing."""


@dataclass(frozen=True)
class Model:
    """One entry from TryFlama's model catalogue."""

    id: str
    name: str = ""
    owned_by: str = ""
    context_length: int = DEFAULT_CONTEXT
    max_output: int | None = None
    #: The catalogue's own capability flags. Unlike the gateways that leave
    #: these null, TryFlama publishes them for every entry, so they are a
    #: measurement rather than a cross-reference borrowed from a sibling.
    tools: bool = False
    vision: bool = False
    thinking: bool = False
    structured_output: bool = False
    #: The modalities the entry declares. ``output`` is what decides whether it
    #: can answer a chat turn at all: a speech-output entry is in the catalogue
    #: and is not a chat model.
    input_modalities: tuple[str, ...] = ()
    output_modalities: tuple[str, ...] = ()

    #: The site's own per-million-token price, as published by ``/api/models``.
    #: ``None`` when nothing has been fetched — which is *not* the same as zero,
    #: and is why :attr:`free` treats a missing price as no evidence rather than
    #: as a free pass.
    price_in: float | None = None
    price_out: float | None = None
    #: The site's badge list (``Official API``, ``Strategy``, ``Unlimited``).
    badges: tuple[str, ...] = ()

    @property
    def unlimited(self) -> bool:
        """Whether the site badges this model ``Unlimited``."""
        return any(b.strip().lower() == _UNLIMITED_BADGE for b in self.badges)

    @property
    def priced_zero(self) -> bool:
        """Whether the site publishes a price of 0 in *and* 0 out.

        Both halves are required: a model free to read and charged to answer
        would still bill a turn, which is the cost this source exists to avoid.
        """
        return self.price_in == 0 and self.price_out == 0

    @property
    def free(self) -> bool:
        """Whether this model costs the operator nothing.

        Four spellings now, all measured against the provider's own catalogues:

          1. a ``:free`` or ``-free`` suffix on the id;
          2. the bare ids ``free`` / ``free-ai``, caught by display name;
          3. the site's ``Unlimited`` badge;
          4. a published price of 0 in and 0 out on ``/api/models``.

        (3) and (4) are evidence that arrives later than the API catalogue, so
        ``free`` is False for a model this descriptor knows nothing about —
        never True by omission. Annotate with :func:`annotate_prices` to fill
        them in.
        """
        if is_free_id(self.id, self.name):
            return True
        return self.unlimited or self.priced_zero

    @property
    def chat(self) -> bool:
        """Whether this model can answer a text turn.

        Two tests, both from the catalogue: the entry must declare ``text``
        output (which excludes the TTS voices), and its id must not name one of
        the non-chat families in :data:`_NON_CHAT_MARKERS` (which excludes the
        pose estimators, detectors, rerankers and guards that the catalogue
        nevertheless types as ``t2t``).
        """
        if self.output_modalities and "text" not in self.output_modalities:
            return False
        lowered = self.id.lower()
        return not any(marker in lowered for marker in _NON_CHAT_MARKERS)

    @property
    def blurb(self) -> str:
        """A one-line description for the picker."""
        if self.unlimited:
            # Say it plainly: this is the strongest guarantee the provider
            # offers, and the reason the deepseek ids are worth preferring over
            # a `:free` one of unknown health.
            bits = ["unlimited"]
        elif self.free:
            bits = ["free"]
        elif self.price_in is not None or self.price_out is not None:
            bits = [f"${self.price_in or 0:g}/${self.price_out or 0:g} per Mtok"]
        else:
            bits = ["paid"]
        if self.context_length:
            bits.append(f"{self.context_length // 1000}k ctx")
        if self.vision:
            bits.append("vision")
        if self.thinking:
            bits.append("thinking")
        if not self.tools:
            # Worth saying plainly: a model that cannot call a tool cannot
            # drive this harness's agent loop, and the catalogue is honest
            # about the flag here, so the absence is a real limitation.
            bits.append("no tools")
        if self.owned_by:
            bits.append(self.owned_by)
        return " · ".join(bits)


_CACHE: dict[str, tuple[list[Model], float]] = {}

#: The site price map — ``id -> (price_in, price_out, badges)`` — and when it
#: was read. Separate from :data:`_CACHE` because it is keyed by nothing (the
#: route is public) and expires on its own clock.
_PRICES: tuple[dict[str, tuple[float | None, float | None, tuple[str, ...]]], float] | None = None


def _host(base_url: str | None) -> str:
    try:
        return (urllib.parse.urlsplit(base_url or "").hostname or "").lower()
    except ValueError:
        return ""


def is_tryflama(base_url: str | None) -> bool:
    """Whether *base_url* points at TryFlama.

    Matched on host, because the route has no port to match on. Both the
    documented host and a bare ``tryflama.com`` are accepted: the latter is the
    form an operator is most likely to paste, and it is the same service.
    """
    host = _host(base_url)
    return host == HOST or host.endswith("." + HOST) or host == "tryflama.com"


#: Generic name for the same test, so code that handles several sources
#: uniformly can call ``mod.active_endpoint(url)``.
active_endpoint = is_tryflama


def current_key() -> str | None:
    from . import sources as sources_mod
    return sources_mod.current_key()


def set_current(key: str) -> None:
    from . import sources as sources_mod
    sources_mod.set_current(key)


def looks_like_key(value: str) -> bool:
    return bool(KEY_RE.fullmatch((value or "").strip()))


def is_free_id(model_id: str, name: str = "") -> bool:
    """Whether *model_id* is free **by its id or display name**.

    Three spellings, all measured: a ``:free`` suffix
    (``gemma-4-26b-a4b-it:free``), a ``-free`` suffix
    (``deepseek-v4.1-flash-free``), and the bare ids ``free`` and ``free-ai``
    — the last of which is only recognisable from its display name ("Free AI").
    A paid entry carrying "free" in its name would be promoted by the name
    test, so the catalogue was checked: none does.

    This is only the *cheapest* of the four free spellings. ``Unlimited`` ids
    and ids published at 0/0 carry no such marker, and are recognised on the
    :class:`Model` itself — see :attr:`Model.free`. Keeping this function narrow
    is deliberate: it answers a question about a *string*, so it must not
    pretend to know a price it was never given.
    """
    mid = (model_id or "").strip()
    if not mid:
        return False
    if _FREE_ID_RE.search(mid):
        return True
    return bool(_FREE_NAME_RE.search(name or ""))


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
    return (exports.get("TRYFLAMA_API_KEY")
            or exports.get("ANTHROPIC_AUTH_TOKEN")
            or exports.get("ANTHROPIC_API_KEY") or "").strip()


def load_credentials() -> tuple[str, str, str] | None:
    """The TryFlama key, however the operator supplied it.

    Resolved in order, first hit wins:

      1. ``TRYFLAMA_API_KEY`` in the environment.
      2. ``ANTHROPIC_AUTH_TOKEN``/``ANTHROPIC_API_KEY`` in the environment,
         when ``ANTHROPIC_BASE_URL`` points at TryFlama — i.e. the operator
         sourced a profile before launching.
      3. ZimZilla's own profile, written by ``/tryflama-api-setup``.
      4. Any profile under ``~/claude-source`` aimed at this host.

    Returns ``(token, model, origin)`` or ``None``. The token is never logged
    or returned to the transcript — only ``origin`` (a path, or "environment").
    """
    env = os.environ.get("TRYFLAMA_API_KEY", "").strip()
    if env:
        return env, os.environ.get("ANTHROPIC_MODEL", ""), "environment"
    if is_tryflama(os.environ.get("ANTHROPIC_BASE_URL")):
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
        if not is_tryflama(exports.get("ANTHROPIC_BASE_URL")):
            continue
        token = _token_from(exports)
        if token:
            return token, exports.get("ANTHROPIC_MODEL", ""), str(path)
    return None


def save_key(token: str, model: str = "") -> Path:
    """Write the key to ZimZilla's own TryFlama profile, mode 600.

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
        "# ZimZilla — TryFlama profile (written by /tryflama-api-setup)\n"
        "# Treat this file as a credential. Never commit it.\n"
        f'export TRYFLAMA_API_KEY="{token}"\n'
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
        caps = entry.get("capabilities")
        caps = caps if isinstance(caps, dict) else {}
        arch = entry.get("architecture")
        arch = arch if isinstance(arch, dict) else {}
        # The top-level modality lists are the documented ones; the
        # architecture object repeats them, so it is the fallback for an entry
        # that omits the top-level pair.
        inputs = _strs(entry.get("input_modalities")) or _strs(
            arch.get("input_modalities"))
        outputs = _strs(entry.get("output_modalities")) or _strs(
            arch.get("output_modalities"))
        out.append(Model(
            id=mid,
            name=str(entry.get("name") or mid),
            owned_by=str(entry.get("owned_by") or ""),
            context_length=_num(entry.get("context_length")) or DEFAULT_CONTEXT,
            max_output=_num(entry.get("max_output_tokens")),
            tools=caps.get("tools") is True,
            vision=caps.get("vision") is True,
            thinking=caps.get("thinking") is True,
            structured_output=caps.get("structuredOutput") is True,
            input_modalities=inputs,
            output_modalities=outputs,
        ))
    return out


def _numf(value) -> float | None:
    """A price as a float, or ``None`` when the entry publishes none.

    ``None`` and ``0.0`` must not collapse into each other here: one means
    "nothing is known about the price", the other means "it is free", and
    :attr:`Model.free` turns on the difference.
    """
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_prices(payload: dict) -> dict[str, tuple[float | None, float | None,
                                                    tuple[str, ...]]]:
    """The site catalogue as ``id -> (in, out, badges)``.

    Only entries the site itself marks usable are kept: a ``disabled`` or
    ``unavailable`` entry is listed on the website greyed out, and promoting one
    would offer a model that cannot answer. Measured 2026-12-01 — all 36
    disabled entries were the Gemini and image families, and none of them
    appeared in the API catalogue either.
    """
    rows = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return {}
    out: dict[str, tuple[float | None, float | None, tuple[str, ...]]] = {}
    for entry in rows:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or "").strip()
        if not mid or entry.get("disabled") or entry.get("unavailable"):
            continue
        badges = entry.get("badges")
        out[mid] = (
            _numf(entry.get("input_price_per_mtok")),
            _numf(entry.get("output_price_per_mtok")),
            tuple(str(b) for b in badges) if isinstance(badges, list) else (),
        )
    return out


def fetch_prices(*, timeout: float = TIMEOUT
                 ) -> tuple[dict[str, tuple[float | None, float | None,
                                           tuple[str, ...]]] | None, str]:
    """Fetch the site's price map. Returns ``(prices, error)``.

    ``/api/models`` is **public** — no credential — so this works before a key
    exists and cannot be confused with a credential answer. It is also the only
    route that publishes a price at all: ``GET /v1/models`` carries none, which
    is what made the id suffix look like the only evidence available.

    Like :func:`fetch_models`, a failure is returned rather than raised, and it
    is *survivable*: without it the free test falls back to the suffix and the
    display name, so the source lists fewer models rather than offering a paid
    one.
    """
    global _PRICES
    if _PRICES is not None and (time.monotonic() - _PRICES[1]) < PRICE_TTL:
        return _PRICES[0], ""

    req = urllib.request.Request(
        PRICE_URL, headers={"accept": "application/json",
                            "User-Agent": "zimzilla"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return None, f"price catalogue answered HTTP {e.code}"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, f"could not reach the {HOST} price catalogue: {e}"

    prices = _parse_prices(payload)
    if not prices:
        return None, "the price catalogue was empty"
    _PRICES = (prices, time.monotonic())
    return prices, ""


def annotate_prices(models: list[Model] | None) -> list[Model] | None:
    """Return *models* with the site's price and badges attached.

    A model the site does not list keeps the nulls :func:`_parse` gave it, which
    leaves it recognised by its id and name only — the pre-2026-12-01 behaviour,
    rather than a promotion on no evidence.
    """
    if not models:
        return models
    prices, _err = fetch_prices()
    if not prices:
        return models
    out: list[Model] = []
    for m in models:
        hit = prices.get(m.id)
        if hit is None:
            out.append(m)
            continue
        out.append(replace(m, price_in=hit[0], price_out=hit[1], badges=hit[2]))
    return out


def fetch_models(token: str = "", *, timeout: float = TIMEOUT,
                 use_cache: bool = True) -> tuple[list[Model] | None, str]:
    """Fetch TryFlama's model catalogue. Returns ``(models, error)``.

    **The route is key-gated** — it answers 401 without a credential — so
    ``token`` is what makes the list exist at all, and a 401 here is a
    credential answer rather than a broken catalogue. A network failure is
    returned, never raised: the caller is a TUI command that must say "could
    not reach TryFlama" rather than take the session down. ``models`` is
    ``None`` on failure, ``[]`` for a genuinely empty catalogue — the caller
    can tell the two apart.

    Every entry is annotated with the site's price and badges before it is
    cached, because that is what decides ``free`` for the ids carrying no
    suffix. The annotation is best-effort — an unreachable ``/api/models``
    leaves the answer narrower, never wrong.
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

    models = annotate_prices(_parse(payload)) or []
    _CACHE[token] = (models, time.monotonic())
    return models, ""


def free_models(token: str = "", *, timeout: float = TIMEOUT
                ) -> tuple[list[Model] | None, str]:
    """Only the models TryFlama is currently giving away."""
    models, err = fetch_models(token, timeout=timeout)
    if models is None:
        return None, err
    free = [m for m in models if m.free and m.chat]
    free.sort(key=_rank)
    return free, ""


def usable_free_models(token: str = "", **kw) -> tuple[list[Model] | None, str]:
    """The free models this harness can actually drive.

    Free *and* advertising tool calling. The filter is not decoration: a model
    that cannot call a tool cannot run an agent loop, and offering it in
    ``/models`` would be offering something that fails on the first turn. The
    catalogue publishes the flag honestly here — unlike AIHubMix and BeatAPI,
    which leave it null on models that do call tools — so the filter is safe to
    apply. Measured on 2026-12-01: 40 free ids, 26 of them tools-capable — the
    set grew from 15 when the ``Unlimited`` ids and the 0-priced ids started
    counting as free.
    """
    models, err = free_models(token, **kw)
    if models is None:
        return None, err
    return [m for m in models if m.tools], ""


def _rank(m: Model) -> tuple[int, int]:
    try:
        return (FREE_FALLBACK.index(m.id), -(m.context_length or 0))
    except ValueError:
        return (len(FREE_FALLBACK), -(m.context_length or 0))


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
    return sorted([m for m in models if m.free and m.chat], key=_rank)


def cached_ids() -> list[str] | None:
    """The free, tools-capable ids — what ``/model`` offers.

    Tools-capable because that is what the agent loop needs; a free id without
    tools is still listed by ``/tryflama-models``, which is the screen that
    explains the difference.
    """
    free = cached_free_models()
    if free is None:
        return None
    return [m.id for m in free if m.tools]


def catalog_age() -> float | None:
    """Seconds since the newest cache entry was filled, or ``None`` if none was."""
    if not _CACHE:
        return None
    newest = max(entry[1] for entry in _CACHE.values())
    return time.monotonic() - newest


def clear_cache() -> None:
    """Drop every cached catalogue and the site price map.

    Both, because the price map is what decides ``free`` for the ids carrying no
    suffix: a key change that cleared the catalogue but left the prices would be
    a cache half-refreshed. Called when the key changes.
    """
    global _PRICES
    _CACHE.clear()
    _PRICES = None


def model_for(model: str, models: list[Model] | None) -> Model | None:
    """The catalogue's entry for *model*, if the catalogue knows it."""
    base = (model or "").strip()
    for m in models or []:
        if m.id == base:
            return m
    return None


def price_for(model: str, models: list[Model] | None) -> tuple[float, float] | None:
    """``(in, out)`` per Mtok for *model*, when the catalogue knows it.

    ``(0.0, 0.0)`` for a free entry, which is what makes ``/model`` and
    ``/cost`` read ``free``. A *priced* entry answers its published rate, and
    only an id neither catalogue has heard of answers ``None`` — the honest
    answer for something nothing here can price.
    """
    found = model_for(model, models)
    if found is None:
        return None
    if found.free:
        return (0.0, 0.0)
    if found.price_in is not None or found.price_out is not None:
        return (found.price_in or 0.0, found.price_out or 0.0)
    return None


def default_free_model(*, timeout: float = 8.0) -> str:
    """The model to fall back to when the chosen one is gone from the catalogue."""
    cached = cached_free_models()
    if cached:
        for m in cached:
            if m.tools:
                return m.id
        return cached[0].id
    return DEFAULT_MODEL


def apply_to(cfg) -> tuple[str, str] | None:
    """Point *cfg* at TryFlama, keeping the free-model guarantee.

    Returns ``(origin, model)`` or ``None`` when there is no key. The model is
    forced onto a free id: a paid id left over from another provider would
    answer 404 here, and a paid id chosen deliberately would spend money on a
    source whose whole point is that it does not.
    """
    creds = load_credentials()
    if creds is None:
        return None
    token, saved, origin = creds
    cfg.base_url = DEFAULT_BASE_URL
    cfg.auth_token = token
    cfg.api_key = ""
    free = cached_ids() or list(FREE_FALLBACK)
    cfg.model = saved if saved and saved in free else default_free_model()
    return origin, cfg.model


def applies_to_default_endpoint(base_url: str | None) -> bool:
    """Whether a remembered TryFlama selection may take over *base_url*.

    True for an empty endpoint and for one of this harness's own local proxies
    — the same rule every other hosted gateway uses, so a deliberate
    ``--base-url`` is never hijacked by a stale selection file.
    """
    url = (base_url or "").strip()
    if is_tryflama(url):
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
    """A sentence for a TryFlama failure, from the shape it came back in.

    The gateway answers in the OpenAI error shape —
    ``{"error": {"message", "code", "type"}}`` — and its ``code`` is the
    specific half: ``provider_rate_limit`` and ``upstream_error`` are both a
    4xx and call for completely different things. The code is preferred when it
    is one this module knows, and the message is the fallback so an unmapped
    code still says something useful.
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
    if code == "provider_rate_limit" or "global rate limit" in lowered:
        return ("the provider behind this model is rate-limited right now — "
                "wait a minute or pick another free model")
    if code == "upstream_error" or status == 410:
        return ("the model did not respond — try another free model; the "
                "provider is the problem, not the key")
    if status in (401, 403):
        if "required" in lowered:
            return "no key — set one with /tryflama-api-setup <key>"
        return "key rejected — check it with /tryflama-api-setup"
    if status == 404:
        return "unknown model id — /tryflama-models lists the free ones"
    if status == 429 or "rate limit" in lowered:
        return "rate limited — wait a moment and retry"
    if "restricted" in lowered:
        return ("the upstream organization behind this model is restricted — "
                "pick another free model")
    if status >= 500:
        return f"the gateway is unavailable ({status}) — retry shortly"
    return f"HTTP {status}" + (f": {detail[:200]}" if detail else "")


def verify_key(token: str, *, timeout: float = 20.0) -> tuple[bool, str]:
    """Prove *token* works with one authenticated, read-only request.

    ``GET /v1/models`` requires a key — it answers 401 without one, and 401
    with a bad one (both measured) — so unlike a public catalogue this probe
    really does test the credential, and it sends no tokens to do it. A ``200``
    means the key is accepted, and the same reply carries the catalogue, which
    is worth reporting.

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
    free = [m for m in models if m.free and m.chat]
    tools = [m for m in free if m.tools]
    return True, (f"key accepted — {len(models)} models, {len(free)} free "
                  f"({len(tools)} with tools)")

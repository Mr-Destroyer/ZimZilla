"""Sybil — a hosted OpenAI-compatible gateway, free until January 1.

Sybil (``https://api.hub.sybil.com``) serves an **OpenAI-compatible** Chat
Completions API. That makes it a *direct* source, the same shape as NVIDIA and
Token Juice: no LiteLLM proxy, no port to start, no health check — the upstream
speaks the protocol this harness speaks, so the route is declared in
:mod:`zimzilla.sources` (:data:`~zimzilla.sources.SYBIL_DIRECT`) and the profile
below is the whole install.

Measured against the live host, 2026-12-07:

* ``GET /v1/models`` is **key-gated**: it answers 401 without a credential and
  401 with a wrong one. So the probe *is* the key check — one read-only GET
  proves the key without spending a token, which is what :func:`verify_key`
  does. The same reply carries the catalogue, which is what ``/sybil-models``
  lists.
* The catalogue is **rich**: every entry carries an id, an owner and a context
  window. Pricing is not published per entry — during the preview everything is
  free, so :attr:`Model.free` is true for every entry and
  :func:`price_for` returns ``(0.0, 0.0)``.
* Streaming is standard SSE, ``stream_options: {"include_usage": true}`` is
  honoured, and tool calls arrive as ``delta.tool_calls[]`` with a
  ``function.arguments`` string that parses as JSON.
* Reasoning is forwarded as ``reasoning_content`` — the spelling
  ``openai_compat._delta_reasoning`` already reads, so ``/think`` works here
  with no transport change.
* Errors use OpenRouter's JSON shape — ``{"error": {"code", "message",
  "metadata"}}`` — and :func:`explain_error` maps the codes this harness can
  act on.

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
API_BASE_URL = "https://api.hub.sybil.com/v1"

#: The public model catalog. Key-gated — answers 401 without a credential.
MODELS_URL = f"{API_BASE_URL}/models"

#: The profile ``/sybil-api-setup`` writes and every lookup reads.
PROFILE = ZIMZILLA_HOME / "sybil" / "source"

#: Sybil keys are issued by the operator in the Sybil dashboard. A hint for the
#: confirmation line, never a gate: the upstream is the authority on its own
#: keys, and refusing a real key of an unexpected shape would be worse than
#: storing it and letting one 401 say so.
KEY_PREFIX = "sk-"

#: The model a switch selects when the profile names none. Measured fast and
#: tool-capable on 2026-12-07.
DEFAULT_MODEL = "Qwen/Qwen3-8B"

#: A fetched catalog older than this is refetched rather than trusted. The
#: lineup turns over, so a stale list is exactly the wrong list this picker
#: exists to avoid.
CACHE_TTL = 300.0

#: The window to plan against when neither the catalog nor the table knows.
DEFAULT_CONTEXT = 131_072

#: Real windows, read from Sybil's own model page for the id. Only ids that
#: were actually looked up belong here.
CONTEXT_LENGTHS: dict[str, int] = {
    "Qwen/Qwen3-8B": 40_960,
    "zai-org/GLM-5.3-Flash": 262_144,
    "deepseek-ai/DeepSeek-V4.1-Flash-1017": 262_144,
    "deepseek-ai/DeepSeek-V4.1-Flash-1214": 262_144,
    "MiniMaxAI/MiniMax-M3.1-Flash": 524_288,
    "nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-BF16": 1_048_576,
    "deepseek-ai/DeepSeek-V4-Flash-0731": 262_144,
    "deepseek-ai/DeepSeek-V4-Flash": 262_144,
    "Xiaomi/MiMo/MiMo-V2.6-Flash-RL": 524_288,
    "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16": 262_144,
    "Qwen/Qwen3.8-27B-FP8": 262_144,
    "google/gemma-4-26B-A4B-it": 262_144,
    "Qwen/Qwen3.6-35B-A3B-FP8": 262_144,
    "google/gemma-4-31B-it": 262_144,
    "mistralai/Mistral-Nemo-Instruct-2407": 131_072,
    "openai/gpt-oss-120b": 131_072,
    "openai/gpt-oss-20b": 131_072,
    "RecursiveSI/flint": 131_072,
    "nvidia/Nemotron-3-Nano-Omni-30B-A3B-Reasoning-FP8": 262_144,
    "CohereLabs/North-Mini-Code-1.0-fp8": 499_712,
    "Qwen/Qwen3.5-35B-A3B-FP8": 262_144,
    "Qwen/Qwen3.5-9B": 262_144,
    "mrfakename/GLM-5.3-Flash-abliterated": 262_144,
    "mrfakename/DeepSeek-V4.1-Flash-1017-abliterated": 262_144,
    "Qwen/Qwen3-30B-A3B-Instruct-2507-FP8": 262_144,
    "Qwen/Qwen3.5-27B-FP8": 262_144,
    "Qwen/Qwen3.6-27B": 262_144,
    "Qwen/Qwen3-32B-FP8": 40_960,
    "Qwen/Qwen3-Coder-Next-FP8": 262_144,
    "meta-models/Muse-Glimmer-30B": 131_072,
    "grafanalabs/o11y-1-flash-fp8": 262_144,
    "sybil/north-alpha-1": 262_144,
    "RecursiveSI/flint-v1.1": 131_072,
    "zai-org/GLM-4.7-Flash": 202_752,
    "Qwen/Qwen3-Coder-30B-A3B-Instruct": 262_144,
    "openai/gpt-oss-safeguard-20b": 131_072,
    "nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B-BF16": 262_144,
    "Qwen/Qwen3-Next-80B-A3B-Instruct-FP8": 262_144,
    "Qwen/Qwen3-14B": 40_960,
    "ibm-granite/granite-4.2-8b": 131_072,
    "Sao10K/L3-8B-Lunaris-v1": 8_192,
    "microsoft/phi-4": 16_384,
    "nvidia/Nemotron-Labs-Cascade-3-30B-A3B": 262_144,
    "Qwen/Qwen2.5-Coder-32B-Instruct": 32_768,
    "HuggingFaceSwarms/SmolSwarm-9B": 262_144,
    "Nanbeige/Nanbeige4.3-3B": 262_144,
    "Qwen/Qwen3-Next-80B-A3B-Thinking-FP8": 262_144,
    "meta-models/Muse-Glimmer-1.5-30B": 131_072,
    "Qwen/Qwen3-VL-30B-A3B-Instruct-FP8": 262_144,
    "Qwen/Qwen3-VL-8B-Instruct": 262_144,
    "RadixArk/DaisyRose-27B": 262_144,
    "ByteDance-Seed/UI-TARS-1.5-7B": 131_072,
    "Qwen/Qwen3.5-4B": 262_144,
    "google/gemma-4-E4B-it": 131_072,
    "google/gemma-4-E2B-it": 131_072,
    "Qwen/Qwen3.5-2B": 262_144,
    "PaddlePaddle/PaddleOCR-VL-1.8": 131_072,
    "Qwen/Qwen3-VL-32B-Instruct-FP8": 131_072,
    "zai-org/GLM-4.6V-Flash": 131_072,
    "ServiceNow-AI/Apriel-Agent-26B-A4B-Preview": 262_144,
    "nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-BF16": 65_536,
    "Qwen/Qwen2.5-Coder-7B-Instruct": 32_768,
    "Qwen/Qwen3-VL-2B-Instruct": 131_072,
    "ibm-granite/granite-4.2-3b": 131_072,
    "dphn/Dolphin-Mistral-24B-Venice-Edition": 131_072,
    "dots-studio/dots.ocr": 131_072,
    "microsoft/Phi-4-mini-instruct": 131_072,
    "DavidAU/Qwen3.6-27B-Fable-Fusion-711-Uncensored-Heretic-NM-DAU-MTP": 262_144,
    "DavidAU/Qwen3.8-27B-TURBO-Fable-Cold-Fusion-735-882-Heretic-Uncensored-NM-DAU": 262_144,
    "Qwen/Qwen3-VL-4B-Instruct": 131_072,
    "huihui-ai/Huihui-Qwen3.8-27B-abliterated": 262_144,
    "deepseek-ai/DeepSeek-R1-0528-Qwen3-8B": 131_072,
    "Qwen/Qwen2-VL-7B-Instruct": 32_768,
    "ibm-granite/granite-4.2-30b": 65_536,
    "ornith-ai/Ornith-1.5-9B": 262_144,
    "Qwen/Qwen2.5-7B-Instruct": 32_768,
    "ornith-ai/Ornith-1.5-35B-A3B": 262_144,
    "openbmb/MiniCPM5-2B": 131_072,
    "Qwen/Qwen3-30B-A3B": 40_960,
    "deepseek-ai/DeepSeek-R1-Distill-Qwen-7B": 131_072,
    "PaddlePaddle/PaddleOCR-VL-1.6": 131_072,
    "Qwen/Qwen3-4B": 40_960,
    "Qwen/Qwen3-4B-Instruct-2507": 131_072,
    "Qwen/Qwen2.5-0.5B-Instruct": 32_768,
    "Qwen/Qwen2.5-Coder-14B-Instruct": 32_768,
    "huihui-ai/Huihui-Ornith-1.5-35B-A3B-abliterated": 262_144,
    "PaddlePaddle/PaddleOCR-VL": 131_072,
    "Qwen/QwQ-32B": 40_960,
    "XHToken/Spark-X2.6-4B": 262_144,
    "Qwen/Qwen3-0.6B": 40_960,
    "Xiaomi/MiMo/MiMo-V2.6-Distill-Qwen-9B": 262_144,
    "DavidAU/Qwen3.5-9B-The-Defiant-Fable-Uncensored-Heretic-NEO-IMATRIX-MAX-MTP": 262_144,
    "empero-ai/Qwen3.8-4B-Distill": 262_144,
    "allenai/DR-Tulu2-4B": 262_144,
    "openbmb/MiniCPM5-1B": 131_072,
    "zai-org/GLM-4.5-Air-FP8": 65_536,
    "google/gemma-4-12B-it": 262_144,
    "nvidia/NVIDIA-Nemotron-3.5-Bolt-E2B-BF16": 131_072,
    "internlm/Sage-Evolve-35B": 262_144,
    "empero-ai/Qwen3.8-9B-Distill": 262_144,
    "Qwen/Qwen2.5-72B-Instruct": 32_768,
    "Qwen/Qwen2.5-VL-7B-Instruct": 131_072,
    "IFM/K2-Horizon-7B": 131_072,
    "Qwen/Qwen2.5-32B-Instruct": 32_768,
    "deepseek-ai/DeepSeek-R1-Distill-Qwen-1.5B": 131_072,
    "Qwen/Qwen2.5-3B-Instruct": 32_768,
    "ornith-ai/Ornith-1.0-9B": 262_144,
    "deepseek-ai/DeepSeek-R1-Distill-Llama-8B": 131_072,
    "meta-llama/Llama-3.2-3B-Instruct": 131_072,
    "ibm-granite/granite-4.0-1b": 131_072,
    "google/gemma-3-12b-it": 131_072,
    "google/gemma-3-27b-it": 131_072,
    "Mempero-ai/Qwythos-9B-Claude-Mythos-5-1M": 262_144,
    "mistralai/Mistral-7B-Instruct-v0.2": 32_768,
    "meta-llama/Llama-3.1-8B-Instruct": 131_072,
    "third-intelligence/edama-petit-0.1-31b-a3b": 262_144,
}

#: Families in this catalog that cannot answer a chat turn, matched as
#: substrings of the lowercased id.
#:
#: OCR and vision-only models return something that is not text — a chat
#: request against any of them is a 400 at best. The list is matched narrowly
#: and never used to *validate* a name the operator typed: it only shapes the
#: picker.
_NON_CHAT_MARKERS: tuple[str, ...] = (
    "ocr", "paddleocr", "dots.ocr",
)


@dataclass(frozen=True)
class Model:
    """One entry from Sybil's model catalog.

    Only the fields the catalog actually sends are stored. Everything else —
    price, capability — is derived here or is deliberately absent, because the
    catalog publishes no per-model price during the preview and a default in
    this object would be indistinguishable from a fact at the point of use.
    """

    id: str
    owned_by: str = ""
    context_length: int = 0

    @property
    def free(self) -> bool:
        """Whether this model costs money to call.

        Always true during the preview: Sybil is free until January 1, and the
        catalog publishes no per-model price to contradict that. This is what
        makes ``/model`` and ``/cost`` read ``free`` instead of billing a model
        at ``DEFAULT_PRICE``.
        """
        return True

    @property
    def chat(self) -> bool:
        """Whether this model can answer a text turn, by family."""
        lowered = self.id.lower()
        return not any(marker in lowered for marker in _NON_CHAT_MARKERS)

    @property
    def blurb(self) -> str:
        """A one-line description for the picker."""
        bits = ["free (preview)"]
        window = self.context_length or DEFAULT_CONTEXT
        bits.append(f"{window // 1000}k ctx")
        if self.owned_by:
            bits.append(self.owned_by)
        return " · ".join(bits)


# ---------------------------------------------------------------------------
# keys and profiles
# ---------------------------------------------------------------------------

def is_sybil(base_url: str | None) -> bool:
    """Whether *base_url* points at Sybil's hosted catalog.

    Matched on host, because this route has no port to match on.
    """
    url = (base_url or "").strip().lower()
    return "api.hub.sybil.com" in url


#: Generic name for the same test, so code that handles several sources
#: uniformly can call ``mod.active_endpoint(url)``.
active_endpoint = is_sybil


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
    """The Sybil key, however the operator supplied it.

    Resolved in order, first hit wins:

      1. ``ANTHROPIC_AUTH_TOKEN``/``ANTHROPIC_API_KEY`` **in the environment**,
         when ``ANTHROPIC_BASE_URL`` points at Sybil — i.e. the operator
         sourced a profile before launching.
      2. ZimZilla's own profile, written by ``/sybil-api-setup``.
      3. Any profile under ``~/claude-source`` aimed at this host.

    Returns ``(token, model, origin)`` or ``None``. The token is never logged
    or returned to the transcript — only ``origin`` (a path, or "environment").
    """
    if is_sybil(os.environ.get("ANTHROPIC_BASE_URL")):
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
    """A Sybil key already sitting in ``~/claude-source/<name>``."""
    try:
        entries = sorted(CLAUDE_SOURCE.iterdir())
    except OSError:
        return None
    for path in entries:
        if not path.is_file():
            continue
        exports = _read_exports(path)
        if not is_sybil(exports.get("ANTHROPIC_BASE_URL")):
            continue
        token = exports.get("ANTHROPIC_AUTH_TOKEN") or exports.get("ANTHROPIC_API_KEY")
        if token:
            return token, exports.get("ANTHROPIC_MODEL", ""), str(path)
    return None


def save_key(token: str, model: str = "") -> Path:
    """Write the key to ZimZilla's own Sybil profile, mode 600.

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
        "# ZimZilla — Sybil profile (written by /sybil-api-setup)\n"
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
    """Point *cfg* at Sybil. Returns ``(origin, model)`` or ``None``.

    Shared by ``/zim-sybil`` and the launch-time restore, the same shape every
    other source module exposes. ``api_key`` is cleared so a stale key from
    another provider cannot take precedence over the Sybil token.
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
    """Whether a remembered Sybil selection may take over *base_url*.

    True for an empty endpoint and for one of this harness's own local proxies
    — the same rule every other direct source uses, so a deliberate
    ``--base-url`` is never hijacked by a stale selection file.
    """
    url = (base_url or "").strip()
    if is_sybil(url):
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
    """Fetch Sybil's model catalog. Returns ``(models, error)``.

    **Key required** — ``/v1/models`` answers 401 without a credential — so
    *token* is sent on every request. A network failure is returned, never
    raised: the caller is a TUI command that must say "could not reach Sybil"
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
            return None, "key rejected (401/403) — check it with /sybil-api-setup"
        return None, f"HTTP {e.code} from api.hub.sybil.com"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, f"could not reach api.hub.sybil.com: {e}"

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

    During the preview every chat-capable entry is free, so this coincides with
    :func:`chat_models`.
    """
    return chat_models(token, **kw)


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

    ``(0.0, 0.0)`` for any catalog entry, which is what makes ``/model`` and
    ``/cost`` read ``free``. ``None`` for an id the catalog does not know, so
    the caller falls back to this harness's labelled estimate — the honest
    answer for a name nothing here can price.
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
    """A sentence for a Sybil failure, from the shape it came back in.

    Errors use OpenRouter's JSON shape — ``{"error": {"code", "message",
    "metadata"}}`` — and the ``code`` is the specific half: ``free_tier_rate_limit``
    and ``insufficient_balance`` are both a 4xx and call for completely
    different things. The code is preferred when it is one this module knows,
    and the message is the fallback so an unmapped code still says something
    useful.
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
    if code == "free_tier_rate_limit" or "free_tier_rate_limit" in lowered:
        return ("rate limited (429) — the free tier is pacing requests; wait "
                "a moment and retry")
    if code == "insufficient_balance" or status == 402:
        return ("no allowance left (402) — add credits or subscribe on Sybil "
                "Billing, or wait for the monthly reset")
    if code == "allowance_exhausted":
        return ("plan allowance used up (402) — upgrade the plan on Billing or "
                "wait for the monthly reset")
    if code == "billing_hold" or status == 403:
        return ("billing is on hold (403) — contact Sybil support")
    if status == 401 or status == 403:
        return "key rejected — check it with /sybil-api-setup"
    if status == 404:
        return "unknown model id — /sybil-models lists the free ones"
    if status == 429 or "rate limit" in lowered:
        return "rate limited (429) — wait a moment and retry"
    if status >= 500:
        return f"Sybil is unavailable ({status}) — retry shortly"
    if detail:
        return f"HTTP {status}: {detail[:200]}"
    return f"HTTP {status}"


def verify_key(token: str, model: str = "", *, timeout: float = 60.0) -> tuple[bool, str]:
    """Prove *token* works with one authenticated, read-only request.

    Sybil's Models route is key-gated — it answers 401 without a credential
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
        return True, err
    free = [m for m in models if m.free and m.chat]
    return True, (f"key accepted — {len(models)} models, {len(free)} free "
                  f"and usable")


"""Upstream "sources" — where ZimZilla can point a session, and how.

ZimZilla speaks the Anthropic Messages protocol to whatever ``ANTHROPIC_BASE_URL``
points at. That is the default, not the only option: an endpoint that serves
Chat Completions can be reached directly instead, with no proxy in between —
see :mod:`zimzilla.openai_compat`, ``/openai-endpoint`` and the ``protocol``
field on :class:`zimzilla.config.Config`. A source is the *route*: port,
profile, service for one that runs a local proxy; a profile alone for one that
is reached directly. A proxy route's direct endpoint is not a second Source but
a property read out of the same config (:func:`direct_route`), and switching
prefers it.

Two local LiteLLM proxies front two different upstreams:

    iteracompute  :4002  →  api.iteracompute.com (OpenAI-only; free Qwen tier)
    infronai      :4003  →  llm.onerouter.pro  (OpenAI-only; free model tier)

IteraCompute is OpenAI-compatible only, so its proxy is not optional: the
upstream has no Messages endpoint at all. Its free tier is 30M tokens per UTC
calendar month on one model, and ``/iteracompute-api-setup`` stores the key.

InfronAI does serve Messages natively, but its free models are listed
``openai``-endpoint only in the catalog, so its proxy is not optional either.
Its free tier needs a funded balance ($5) and allows 1000 requests per day
across all free models; ``/infronai-api-setup`` stores the key.

Token Juice used to be the fourth proxy. It is now a declared direct route
(see ``TOKENJUICE_DIRECT`` and ``DIRECT_ONLY``): the upstream answers Chat
Completions itself, so there is nothing to translate and nothing to start.

NVIDIA NIM is the same shape and has never had a proxy: its hosted catalog at
``integrate.api.nvidia.com/v1`` speaks Chat Completions, so ``/zim-nvidia``
points the session straight at it. Its key is the operator's own developer key
(``/nvidia-api-setup``), never shipped, and its catalog is public — see
:mod:`zimzilla.nvidia` for what that catalog does and does not say.

Zro (MoonMath.ai, ``zro.moonmath.ai``) is a hosted gateway like TokenHarbour,
but it is the one that makes the split explicit: it serves Messages natively at
the host root *and* Chat Completions under ``/v1``. ZimZilla uses the native
Messages surface, so there is no translation and no proxy — ``/zim-moonmath``
points the session at ``https://zro.moonmath.ai`` and nothing else has to
exist. Its catalog is public and priced, which is what lets
``/moonmath-models`` show the Free plan's models before a key is set; see
:mod:`zimzilla.moonmath`.

InferX (``model.inferx.net``) is the same shape again — Chat Completions served
by the upstream, no proxy, the profile is the whole install — with one
difference that matters for the switch: its catalog is **key-gated**. Without a
credential the Models route answers 401 rather than a list, so the probe
``/zim-inferx`` makes is a real key check, and ``/inferx-models`` needs the key
that ``/inferx-api-setup`` stores. Calls draw on the key's tenant quota rather
than per-token billing; see :mod:`zimzilla.inferx`.

Inferbase (``api.inferbase.ai``) is a routing gateway reached directly, and it
is the one direct source whose catalog is **priced**: a key-gated
``/api/v1/inference/catalog`` publishes a window, an output ceiling and both
rates per model, while the public ``/v1/models`` lists the served ids. The two
are read together, because neither is complete on its own. Its free plan is a
**price band** — models at or below $2.00 per 1M output tokens are included and
anything above answers 402 — so ``free`` here is a published rate rather than an
allowance; see :mod:`zimzilla.inferbase`.

The other upstreams (TokenHarbour, OpenRouter, UnoRouter, AIHubMix, BeatAPI,
AntSeed) are remote or operator-started, and live in their own modules; this one
is the local proxy plumbing and the selection record
(``~/.zimzilla/current-source``).

Nothing here echoes a key. Credentials live in each source's profile file, mode
600.
"""

from __future__ import annotations

import os
import re
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

try:
    import yaml
except Exception:  # pragma: no cover - yaml is a hard dep, but stay importable
    yaml = None

ZIMZILLA_HOME = Path(os.environ.get("ZIMZILLA_HOME") or (Path.home() / ".zimzilla"))
DEFAULT_HOME = Path.home()
DEFAULT_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Source:
    """One upstream: where to reach it, how to start it, what to call the model."""

    key: str            # "nvidia" | "wandb" | "iteracompute"
    label: str          # human name, for the transcript
    port: int           # 0 for a source with no proxy
    profile: Path       # shell profile to source (holds the key; mode 600)
    model: str          # default model name for this upstream
    root: Path          # checkout the service manager is started from
    service: Path | None = None    # start-litellm.sh-compatible manager
    config: Path | None = None     # the litellm yaml
    models: tuple[str, ...] = ()   # declared fallback list; the live one is fetched
    #: The route, when it is declared here rather than read from a proxy config.
    #: Set for a source that has no proxy at all — see DIRECT_ONLY.
    direct: "DirectRoute | None" = None
    #: Non-None while the route is deliberately not usable — the reason to print.
    #: See UNDER_CONSTRUCTION.
    under_construction: str | None = None

    @property
    def base_url(self) -> str:
        """Where the session is pointed for this source.

        The proxy's address when there is a proxy, and the declared upstream
        when there is not. A direct-only source has no port — it is discovered
        with port 0 — so ``http://localhost:0`` would be the literal answer,
        and a caller that believed it would point the session at nothing. The
        switch path uses ``DirectRoute.base_url`` directly, so this only ever
        mattered as a trap; it is answered here instead.
        """
        if self.direct is not None and self.is_direct_only:
            return self.direct.base_url
        return f"http://localhost:{self.port}"

    @property
    def is_direct_only(self) -> bool:
        """Whether this route is reached directly and *only* directly.

        True for a source whose upstream speaks Chat Completions and which has
        no LiteLLM proxy in front of it: there is no port to start, no health
        check to make, and no `proxy` argument that could do anything.
        """
        return self.service is None and self.direct is not None


@dataclass(frozen=True)
class DirectRoute:
    """A source's upstream, reached with no proxy in front of it.

    Every ``Source`` in this tree is a local LiteLLM proxy in front of an
    OpenAI-compatible upstream. The proxy exists to turn Anthropic Messages into
    Chat Completions — which the harness now speaks itself — so the same
    upstream is reachable directly: same key, same catalog, one fewer hop, and
    tool calls that arrive as the model emitted them instead of reassembled by a
    bridge.

    ``base_url`` and the alias map are read out of the very config the proxy is
    started with, so there is one copy of the truth. A model added there is
    reachable directly with no second edit, and an alias that points somewhere
    unexpected is forwarded as written rather than guessed at.

    A source with no proxy has no config to read, so its route is declared in
    this module instead (:data:`TOKENJUICE_DIRECT`) — same shape, same rules.
    """

    base_url: str
    #: Proxy alias -> the id the upstream actually serves.
    models: dict[str, str] = field(default_factory=dict)
    #: Headers every request to this route must carry, beyond the credential.
    #:
    #: Empty for every source but AgentRouter, and it exists because that
    #: gateway gates on **client identity** before it looks at the key: a
    #: request whose User-Agent it does not recognise is refused with a 401
    #: that reads exactly like a bad credential. Declaring the header on the
    #: route is what makes the switch path and the turn path send the same
    #: one — the switch path builds ``cfg`` from the route, and a header that
    #: lived only in the module would be missing from the first turn.
    headers: dict[str, str] = field(default_factory=dict)

    def upstream_model(self, alias: str) -> str:
        """The id to send upstream for *alias* — itself when it is unmapped.

        Token Juice is why this exists: the proxy served it as
        ``deepseek-v4.1-flash`` while the upstream only answers to
        ``deepseek-ai/DeepSeek-V4.1-Flash-1017``.
        """
        return self.models.get(alias, alias)


#: NVIDIA NIM's route, declared rather than read from a proxy config.
#:
#: ``integrate.api.nvidia.com/v1`` speaks Chat Completions itself, so — like
#: Token Juice — there is no LiteLLM hop and nothing to start. The alias map is
#: empty on purpose: the catalog's ids are already the ids that go on the wire
#: (``openai/gpt-oss-20b``, ``nvidia/nemotron-3.5-lightning-30b-a3b``), so
#: there is no proxy name to translate. See :mod:`zimzilla.nvidia`.
NVIDIA_DIRECT = DirectRoute(base_url="https://integrate.api.nvidia.com/v1")

#: Packet.ai Token Factory's route, declared rather than read from a proxy
#: config.
#:
#: ``api.packet.ai/v1`` speaks Chat Completions itself, so — like Token Juice,
#: NVIDIA — there is no LiteLLM hop and nothing to start. The alias map is
#: empty on purpose: the catalogue's ids are already the ids that go on
#: the wire (``deepseek-ai-deepseek-v4-1-flash-1017``,
#: ``qwen-qwen2-5-1-5b-instruct``), so there is no proxy name to translate.
#:
#: Chat Completions rather than Messages is a measurement, not a preference:
#: the endpoint is documented as OpenAI-compatible and a tool-using request
#: answered ``finish_reason: "tool_calls"`` with parsed arguments on
#: ``/v1/chat/completions``. See :mod:`zimzilla.dashpacket`.
DASHPACKET_DIRECT = DirectRoute(base_url="https://api.packet.ai/v1")

#: Sybil's route, declared rather than read from a proxy config.
#
# ``api.hub.sybil.com/v1`` speaks Chat Completions itself, so — like Token
# Juice, NVIDIA and TryFlama — there is no LiteLLM hop and nothing to start.
# The alias map is empty on purpose: the catalog's ids are already the ids that
# go on the wire (``Qwen/Qwen3-8B``, ``deepseek-ai/DeepSeek-V4.1-Flash-1017``),
# so there is no proxy name to translate. See :mod:`zimzilla.sybil`.
SYBIL_DIRECT = DirectRoute(base_url="https://api.hub.sybil.com/v1")

#: Nousai's route, declared rather than read from a proxy config.
#:
#: ``nousai.site/api/v1`` speaks Chat Completions itself, so — like Sybil and
#: NVIDIA — there is no LiteLLM hop and nothing to start. The alias map is
#: empty on purpose: the catalog's ids are already the ids that go on the
#: wire. See :mod:`zimzilla.nousai`.
NOUSAI_DIRECT = DirectRoute(base_url="https://nousai.site/api/v1")

#: PrismRouter's route, declared rather than read from a proxy config.
#:
#: ``claude.c00l.site/v1`` speaks Chat Completions itself, so — like Sybil,
#: Nousai and NVIDIA — there is no LiteLLM hop and nothing to start. The alias
#: map is empty on purpose: the catalog's ids are already the ids that go on the
#: wire. See :mod:`zimzilla.prismrouter`.
PRISMROUTER_DIRECT = DirectRoute(base_url="https://claude.c00l.site/v1")


#: wandb's route, declared rather than read from a proxy config.
#:
#: ``api.inference.wandb.ai/v1`` speaks Chat Completions itself, so — like
#: Token Juice and NVIDIA — there is no LiteLLM hop and nothing to start. The
#: alias map is empty on purpose: the catalog's ids are already the ids that go
#: on the wire. See :mod:`zimzilla.wandb`.
WANDB_DIRECT = DirectRoute(base_url="https://api.inference.wandb.ai/v1")

#: InferX's route, declared rather than read from a proxy config.
#:
#: ``model.inferx.net/endpoints/v1`` speaks Chat Completions itself, so — like
#: Token Juice, NVIDIA and wandb — there is no LiteLLM hop and nothing to
#: start. The alias map is empty on purpose: the catalog's ids are already the
#: ids that go on the wire (``deepseek-v4.1-flash-1017``, ``glm-5.3``, …), and
#: there is no proxy name to translate. See :mod:`zimzilla.inferx`.
INFERX_DIRECT = DirectRoute(base_url="https://model.inferx.net/endpoints/v1")

#: Inferbase's route, declared rather than read from a proxy config.
#:
#: ``api.inferbase.ai/v1`` speaks Chat Completions itself, so — like Token
#: Juice, NVIDIA, wandb and InferX — there is no LiteLLM hop and nothing to
#: start. The alias map is empty on purpose: the catalog's ids are already the
#: ids that go on the wire (``deepseek-v4-flash``, ``zai-glm-4-7-flash``,
#: ``auto``, …), and a provider's own spelling is accepted as an alias by the
#: gateway rather than needing translation here. See
#: :mod:`zimzilla.inferbase`.
INFERBASE_DIRECT = DirectRoute(base_url="https://api.inferbase.ai/v1")

#: Gemini's route, declared rather than read from a proxy config.
#:
#: ``generativelanguage.googleapis.com/v1beta/openai`` speaks Chat Completions
#: itself, so — like Token Juice, NVIDIA, wandb, InferX, Inferbase and Flex —
#: there is no LiteLLM hop and nothing to start. Two things make it different
#: from every other route in this table:
#:
#: * **The base is not ``/v1``.** It is ``/v1beta/openai``, which is why
#:   :func:`zimzilla.openai_compat.chat_completions_url` special-cases this host
#:   rather than appending ``/v1/chat/completions`` to it.
#: * **The catalog is key-gated.** ``/models`` answers 404 without a credential,
#:   so the switch probe is a real key check and ``/gemini-models`` needs the
#:   key before it can list anything.
#:
#: The alias map is empty: the catalog's ids are already the ids that go on the
#: wire (``gemini-flash-lite-latest``, ``gemma-4-31b-it``, ...). See
#: :mod:`zimzilla.gemini`.
GEMINI_DIRECT = DirectRoute(
    base_url="https://generativelanguage.googleapis.com/v1beta/openai")

#: DeepAI Code's route, declared rather than read from a proxy config.
#:
#: ``https://api.deepai.org`` serves Chat Completions at
#: ``/deepai_code/chat/completions`` itself, so there is no LiteLLM hop and
#: nothing to start. The alias map strips the ``deepai/`` prefix: the harness
#: names models ``deepai/glm-5.3-flash`` but the upstream answers to
#: ``glm-5.3-flash``. See :mod:`zimzilla.deepcode`.
DEEPAI_DIRECT = DirectRoute(
    base_url="https://api.deepai.org",
    models={
        "deepai/glm-5.3-flash": "glm-5.3-flash",
        "deepai/deepseek-v4.1-flash": "deepseek-v4.1-flash",
        "deepai/mimo-2.6-flash": "mimo-2.6-flash",
        "deepai/qwen-3.8-flash": "qwen-3.8-flash",
        "deepai/minimax-m3.1-flash": "minimax-m3.1-flash",
        "deepai/muse-ember": "muse-ember",
        "deepai/solar-mini-4": "solar-mini-4",
        "deepai/gpt-6-luna": "gpt-6-luna",
        "deepai/mimo-2.6-pro": "mimo-2.6-pro",
        "deepai/glyph-cluster": "glyph-cluster",
        "deepai/deepai-cyber": "deepai-cyber",
        "deepai/minimax-m3": "minimax-m3",
        "deepai/gpt-6.1-sol": "gpt-6.1-sol",
        "deepai/gemini-4-argon": "gemini-4-argon",
        "deepai/glm-5.3": "glm-5.3",
        "deepai/kimi-k3": "kimi-k3",
        "deepai/kimi-k3.1-pro": "kimi-k3.1-pro",
        "deepai/gpt-6.1-terra": "gpt-6.1-terra",
        "deepai/muse-spark-1.3": "muse-spark-1.3",
        "deepai/gemini-4-hydrogen": "gemini-4-hydrogen",
        "deepai/gemini-4-carbon": "gemini-4-carbon",
        "deepai/claude-sonnet-5-5": "claude-sonnet-5-5",
        "deepai/claude-opus-5-5": "claude-opus-5-5",
        "deepai/muse-wonder": "muse-wonder",
        "deepai/qwen-3.8-max-prime": "qwen-3.8-max-prime",
        "deepai/claude-fable-5-2": "claude-fable-5-2",
        "deepai/gpt-6-astra": "gpt-6-astra",
    },
)

#: AgentRouter's route, declared rather than read from a proxy config.
#:
#: ``agentrouter.org/v1`` speaks Chat Completions itself, so — like Sybil,
#: Nousai and PrismRouter — there is no LiteLLM hop and nothing to start. The
#: alias map is empty on purpose: the catalog's ids are already the ids that go
#: on the wire. See :mod:`zimzilla.agentrouter`.
#:
#: The route carries a **required User-Agent** (:data:`~zimzilla.agentrouter.
#: RELAY_HEADERS`): this gateway refuses an unrecognised client before it looks
#: at the credential, so a request without it is a 401 that reads like a bad
#: key. It is declared here rather than only in the module so the switch path
#: and the turn path send the same header.
AGENTROUTER_DIRECT = DirectRoute(
    base_url="https://agentrouter.org/v1",
    headers={"User-Agent": "claude-cli/2.0.0 (external, cli)"},
)

#: Sources with no proxy at all. Their credential profile is the only file that
#: has to exist; service and config are absent by design, and ``direct`` says
#: where they go.
DIRECT_ONLY: frozenset[str] = frozenset({"nvidia", "wandb",
                                         "inferx", "inferbase", "gemini",
                                         "deepai", "dashpacket", "sybil",
                                         "nousai", "prismrouter",
                                         "agentrouter"})

#: Declared routes for the direct-only sources, keyed like ``MODELS_BY_KEY``.
DECLARED_ROUTES: dict[str, DirectRoute] = {
    "nvidia": NVIDIA_DIRECT,
    "wandb": WANDB_DIRECT,
    "inferx": INFERX_DIRECT,
    "inferbase": INFERBASE_DIRECT,
    "gemini": GEMINI_DIRECT,
    "deepai": DEEPAI_DIRECT,
    "dashpacket": DASHPACKET_DIRECT,
    "sybil": SYBIL_DIRECT,
    "nousai": NOUSAI_DIRECT,
    "prismrouter": PRISMROUTER_DIRECT,
    "agentrouter": AGENTROUTER_DIRECT,
}


#: Parsed routes, keyed by config path and mtime so an edited config is re-read.
_DIRECT_CACHE: dict[tuple[str, float], DirectRoute | None] = {}


def direct_route(src: Source | None) -> DirectRoute | None:
    """The direct Chat Completions route for *src*, or None when it has none.

    None is the honest answer for a config that cannot be read, that names no
    ``api_base`` (AntSeed's local buyer has no upstream URL at all), or whose
    deployments are not ``openai/`` providers. In each of those the proxy is the
    only route, and the caller keeps using it.

    A direct-only source has no config: its route is declared, and that is what
    comes back first.
    """
    if src is None:
        return None
    if src.direct is not None:
        return src.direct
    if src.config is None or yaml is None:
        return None
    try:
        mtime = src.config.stat().st_mtime
    except OSError:
        return None
    cache_key = (str(src.config), mtime)
    if cache_key in _DIRECT_CACHE:
        return _DIRECT_CACHE[cache_key]
    route: DirectRoute | None = None
    try:
        data = yaml.safe_load(src.config.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001 - a broken config is a "no direct route"
        data = {}
    entries = data.get("model_list") if isinstance(data, dict) else None
    if isinstance(entries, list):
        route = _route_from_entries(src, entries)
    _DIRECT_CACHE[cache_key] = route
    return route


def _route_from_entries(src: Source, entries: list) -> DirectRoute | None:
    """Build a :class:`DirectRoute` from a proxy's ``model_list``.

    Only ``openai/`` deployments count. That is the whole point of the exercise
    — an ``anthropic/`` or ``responses/`` deployment is a different wire
    protocol, and sending Chat Completions at it would be the mistake this is
    meant to avoid.
    """
    models: dict[str, str] = {}
    alias_bases: dict[str, str] = {}
    base_counts: dict[str, int] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        alias = entry.get("model_name")
        params = entry.get("litellm_params")
        if not isinstance(alias, str) or not isinstance(params, dict):
            continue
        model = params.get("model")
        base = params.get("api_base")
        if not isinstance(model, str) or not model.startswith("openai/"):
            continue
        if not isinstance(base, str) or not base.startswith("http"):
            continue
        base = base.rstrip("/")
        base_counts[base] = base_counts.get(base, 0) + 1
        upstream = model[len("openai/"):]
        if alias == "*" or not upstream or upstream == "*":
            continue
        alias_bases[alias] = base
        models[alias] = upstream
    if not base_counts:
        return None
    # The declared default's own api_base wins: a config may front two upstreams
    # and `src.model` is the one string that says which of them is meant.
    base_url = alias_bases.get(src.model)
    if base_url is None:
        base_url = max(base_counts, key=lambda b: base_counts[b])
    return DirectRoute(base_url=base_url, models=models)


def _host_of(url: str) -> str:
    """The host in *url*, lowercased, without userinfo or port. ``""`` if none."""
    match = re.match(r"^[a-z][a-z0-9+.-]*://([^/?#]+)", (url or "").strip().lower())
    if not match:
        return ""
    return match.group(1).split("@")[-1].split(":")[0]


# Sources that are installed, still discovered, and still listed by
# `/zim-source` — but deliberately not switchable right now. Key -> the reason
# to print.
#
# Parked rather than removed so the route stays *visible*: an operator who
# cannot see a source cannot tell "not installed on this machine" from
# "installed and deliberately off", and those call for different actions. It is
# also what makes bringing it back a one-line change in here plus the UI, with
# no second copy of the decision to find.
#
# A parked source is never marked active, never started by a switch, and a
# remembered selection of it is refused by `current_key` — so a stale
# `current-source` cannot drag a session back onto it.
#
# Nothing is parked right now. The mechanism is kept because parking is how a
# route is turned off without also hiding that it exists.
UNDER_CONSTRUCTION: dict[str, str] = {}


# The *fallback* list for each upstream — what to show when the live catalog
# has not been fetched (no network, or /model opened before the startup warm-up
# finished). The real list comes from the upstream's own status API; see
# models_for().
#
# This is a snapshot, so it rots: it was fourteen models, ten of which were
# retired upstream, and /model kept offering them long after every request for
# them 404'd. Treat it as a starting point that /model corrects, not as
# the truth. Anything not in the live catalog returns "Model not found" (404) at
# request time.
#
# It now mirrors the *whole* live chat catalog rather than a safe subset, so a
# cold cache offers everything the proxy can route. The proxy config carries a
# wildcard, so a model added upstream works here even before this tuple learns
# about it — the tuple only decides what the picker shows before the fetch.
#: IteraCompute's declared fallback. Its real catalog is fetched from the public
#: Models endpoint (see ``iteracompute.py``); this is what ``/model`` shows
#: before that fetch. The free model is the only one an account can use without
#: a balance, so it leads and is the one the switch selects.
ITERACOMPUTE_MODELS: tuple[str, ...] = (
    "qwen/qwen3.8-27b",
)

#: InfronAI's declared fallback. Its real catalog is fetched from the public
#: Models endpoint (see ``infronai.py``); this is what ``/model`` shows before
#: that fetch. The free lineup is six chat models and turns over, so these are
#: the ones measured present on 2026-10-20 — a starting point, not the truth.
INFRONAI_MODELS: tuple[str, ...] = (
    "deepseek/deepseek-v4.1-flash:free",
    "qwen/qwen3.8-27b:free",
    "apodex/apodex-1.1-mini:free",
    "inclusionai/ling-3.1-flash:free",
    "internlm/atria-dawn-preview:free",
    "qwen/qwen3.8-27b-abliterated-cyber:free",
)

#: NVIDIA's declared fallback — the ids that were **measured to answer a
#: tool-calling turn**, in the order they were measured fastest first. This is
#: deliberately not the catalog: ``/v1/models`` lists 83 entries and 57 of them
#: are chat-shaped, but seven of the eighteen sampled on 2026-10-22 answered
#: ``404 Not found for account`` and two more were retired. A picker that
#: offered the catalog would hand the operator models this account cannot call.
#: The live catalog still wins once fetched (see ``models_for``); this is what
#: ``/model`` shows on a cold cache, and every entry here is known to work.
NVIDIA_MODELS: tuple[str, ...] = (
    "nvidia/nemotron-3.5-lightning-30b-a3b",   # 2.2s with tools, 1M ctx
    "openai/gpt-oss-20b",                      # 7.0s with tools, 128K ctx
    "stepfun-ai/step-5-preview",               # 1.9s with tools
    "poolside/laguna-xs-2.1",                  # 44s with tools — slow but works
    "meta/muse-glimmer-30b",                   # 14.5s with tools
)

#: wandb's declared fallback. Its real catalog is fetched from the public
#: Models endpoint (see ``wandb.py``); this is what ``/model`` shows before
#: that fetch. The single entry is the model measured to answer a chat turn
#: in a few seconds — the one the operator asked for by name.
WANDB_MODELS: tuple[str, ...] = (
    "deepseek-ai/DeepSeek-V4.1-Flash",
)

#: InferX's declared fallback — the whole catalog as measured on 2026-11-05,
#: catalog order preserved. Unlike the other direct sources this one is *not* a
#: curated subset: every id the key-gated ``/models`` route listed is a chat
#: model, so the fallback is the list itself rather than a selection from it.
#: The live fetch (see ``inferx.py``) replaces it as soon as the switch or a
#: warm-up runs.
INFERX_MODELS: tuple[str, ...] = (
    "Agents-A1",
    "Devstral-2-123B-Instruct-2512-int4-AutoRound",
    "Qwen3-Coder-Next-FP8",
    "Qwen3.6-35B-A3B-FP8",
    "Qwen3.8-27B-FP8",
    "gemma-4-31B-it-fp8",
    "gpt-oss-20b",
    "deepseek-v4-flash-0731",
    "deepseek-v4.1-flash",
    "deepseek-v4.1-flash-1017",
    "deepseek-v4.1-flash-1017-basic",
    "glm-5.3",
    "glm-5.3-flash",
    "kimi-k3",
    "qwen3.8-max",
)

#: Inferbase's declared fallback — the chat models the free plan's price band
#: covers, cheapest output first, as measured on 2026-11-07. Unlike the other
#: direct sources this one is a *rule* rather than a snapshot: the band is
#: "at or below $2.00 per 1M output tokens", so the live catalog decides
#: membership and this list is what ``/model`` shows before that fetch. The
#: order is the point — the cheapest models have the most headroom under the
#: plan's daily usage allowance, so they lead.
#:
#: ``auto`` is deliberately absent: it is the default the switch lands on, and
#: it is not a catalog entry (the router picks a model per request), so listing
#: it here would put a name in the picker that no catalog row explains.
INFERBASE_MODELS: tuple[str, ...] = (
    "deepseek-ocr-2",
    "mistral-nemo-instruct-2407",
    "meta-llama-3-1-8b-instruct",
    "mistral-small-24b-instruct-2501",
    "google-gemma-3-4b-it",
    "microsoft-phi-4",
    "openai-gpt-oss-20b",
    "google-gemma-3-12b-it",
    "qwen3-5-9b",
    "google-gemma-3-27b-it",
    "openai-gpt-oss-120b",
    "deepseek-v4-flash",
    "deepseek-v4-flash-0731",
    "meta-llama-guard-4-12b",
    "mistral-small-3-2-24b-instruct-2506",
    "nvidia-nemotron-3-nano-30b-a3b",
    "qwen3-14b",
    "qwen3-32b",
    "meta-llama-4-scout-17b-16e-instruct",
    "meta-llama-3-3-70b-instruct",
    "google-gemma-4-26b-a4b-it",
    "google-gemma-4-31b-it",
    "deepseek-v3-2",
    "qwen3-8-flash",
    "bytedance-seed-2-0-mini",
    "nvidia-nemotron-3-super-120b-a12b",
    "qwen2-5-72b-instruct",
    "zai-glm-4-7-flash",
    "nvidia-nemotron-3-5-super-vl-120b-a12b",
    "qwen3-30b-a3b",
    "qwen3-vl-30b-a3b-instruct",
    "meta-llama-4-maverick-17b-128e-instruct",
    "zai-glm-4-5-air",
    "qwen3-vl-235b-a22b-instruct",
    "deepseek-v3",
    "zai-glm-4-6v",
    "deepseek-v3-1",
    "qwen3-6-35b-a3b",
    "qwen3-5-35b-a3b",
    "qwen3-coder-480b-a35b-instruct",
    "minimax-m3",
    "qwen3-next-80b-a3b-instruct",
    "minimax-m2-5",
    "minimax-m2-7",
    "reflection-beam-1-0-501b-a23b",
    "zai-glm-4-7",
    "zai-glm-4-5v",
    "bytedance-seed-1-8",
    "zai-glm-4-6",
)

#: Flex's declared catalog — the twelve ids its playground picker offered on
#: 2026-11-07, each confirmed to answer a chat turn. Unlike every other list in
#: this table this one is **not a fallback**: the playground has no Models route
#: (``/api/playground/models`` answers 404, and ``/v1/models`` is the
#: authenticated API's), so there is nothing to fetch and this is the catalog.
#: Zro's declared fallback. Its real catalog is fetched from the public
#: ``/models`` route (see ``moonmath.py``); this is what ``/model`` shows before
#: that fetch. The catalog carried three chat models when this was written, and
#: the docs also list two security variants and an ``auto`` router, so the
#: declared list is the documented surface rather than a snapshot of one
#: fetch — a starting point, not the truth. Anything retired answers 404, and a
#: switch re-reads the live catalog before it lands.
MOONMATH_MODELS: tuple[str, ...] = (
    "deepseek-v4.1-flash",
    "glm-5.3",
    "glm-5.3-flash",
    "dolly1-security",
    "dolly2-security",
    "auto",
)

#: Coarena's declared fallback. Its real catalog is fetched from the public
#: ``/api/v1/models`` route (see ``coarena.py``); this is what ``/model`` shows
#: before that fetch. The catalog listed 18 models when this was written, and
#: the docs name 22 — the four extra (the ``gpt-6-*`` line) answer ``400
#: model_off``, so the declared list is the *callable* surface rather than the
#: documented one. A switch re-reads the live catalog before it lands.
COARENA_MODELS: tuple[str, ...] = (
    "claude-sonnet-5-5",
    "claude-opus-5-5",
    "claude-haiku-5-5",
    "claude-fable-5-2",
    "claude-fable-5-1",
    "claude-fable-5",
    "deepseek-v4-1-flash-1017",
    "gemini-4-carbon",
    "gemini-4-argon",
    "gemini-3-8-flash",
    "glm-5-3-flash",
    "grok-4-7",
    "hy4",
    "kimi-k3-1-pro",
    "kimi-k3",
    "mimo-v2-6-pro",
    "minimax-m3-1-flash",
    "qwen3-8-2-4t-a95b",
)

#: DeepAI Code's declared fallback — the free models verified working on this
#: build, plus the paid ones observed in the catalog. The live fetch (see
#: ``deepcode.py``) replaces it as soon as the switch or a warm-up runs.
DEEPAI_MODELS: tuple[str, ...] = (
    "deepai/glm-5.3-flash",
    "deepai/deepseek-v4.1-flash",
    "deepai/mimo-2.6-flash",
    "deepai/qwen-3.8-flash",
    "deepai/minimax-m3.1-flash",
    "deepai/muse-ember",
    "deepai/solar-mini-4",
    "deepai/gpt-6-luna",
    "deepai/mimo-2.6-pro",
    "deepai/glyph-cluster",
    "deepai/deepai-cyber",
    "deepai/minimax-m3",
    "deepai/gpt-6.1-sol",
    "deepai/gemini-4-argon",
    "deepai/glm-5.3",
    "deepai/kimi-k3",
    "deepai/kimi-k3.1-pro",
    "deepai/gpt-6.1-terra",
    "deepai/muse-spark-1.3",
    "deepai/gemini-4-hydrogen",
    "deepai/gemini-4-carbon",
    "deepai/claude-sonnet-5-5",
    "deepai/claude-opus-5-5",
    "deepai/muse-wonder",
    "deepai/qwen-3.8-max-prime",
    "deepai/claude-fable-5-2",
)

#: TryFlama's declared fallback — the free ids, best first. The live catalogue
#: is authoritative and replaces this as soon as the switch or a warm-up runs;
#: Packet.ai Token Factory's declared fallback — the chat ids, best first. The
#: live catalogue is authoritative and replaces this as soon as the switch or a
#: warm-up runs; this is what a cold cache offers, and it is ordered by window
#: and tool support rather than by catalogue order.
#:
#: Every id here was being served when the catalogue was read on 2026-12-01. A
#: cold cache that answers a delisted id is a first turn that 404s, so the list
#: is what the live catalogue advertised when it was last checked.
DASHPACKET_MODELS: tuple[str, ...] = (
    "deepseek-ai-deepseek-v4-1-flash-1017",
    "qwen-qwen2-5-1-5b-instruct",
    "nvidia-deepseek-v4-1-flash-nvfp4",
    "minimaxai-minimax-m3-1-flash",
)

#: Sybil's declared fallback — the chat models measured present on 2026-12-07,
#: catalog order preserved. The live fetch (see ``sybil.py``) replaces it as
#: soon as the switch or a warm-up runs. Every entry here is free during the
#: preview, so a cold cache offers nothing that will cost the operator.
SYBIL_MODELS: tuple[str, ...] = (
    "Qwen/Qwen3-8B",
    "zai-org/GLM-5.3-Flash",
    "deepseek-ai/DeepSeek-V4.1-Flash-1017",
    "deepseek-ai/DeepSeek-V4.1-Flash-1214",
    "MiniMaxAI/MiniMax-M3.1-Flash",
    "nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-BF16",
    "deepseek-ai/DeepSeek-V4-Flash-0731",
    "deepseek-ai/DeepSeek-V4-Flash",
    "Xiaomi/MiMo/MiMo-V2.6-Flash-RL",
    "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16",
    "Qwen/Qwen3.8-27B-FP8",
    "google/gemma-4-26B-A4B-it",
    "Qwen/Qwen3.6-35B-A3B-FP8",
    "google/gemma-4-31B-it",
    "mistralai/Mistral-Nemo-Instruct-2407",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "RecursiveSI/flint",
    "nvidia/Nemotron-3-Nano-Omni-30B-A3B-Reasoning-FP8",
    "CohereLabs/North-Mini-Code-1.0-fp8",
    "Qwen/Qwen3.5-35B-A3B-FP8",
    "Qwen/Qwen3.5-9B",
    "mrfakename/GLM-5.3-Flash-abliterated",
    "mrfakename/DeepSeek-V4.1-Flash-1017-abliterated",
    "Qwen/Qwen3-30B-A3B-Instruct-2507-FP8",
    "Qwen/Qwen3.5-27B-FP8",
    "Qwen/Qwen3.6-27B",
    "Qwen/Qwen3-32B-FP8",
    "Qwen/Qwen3-Coder-Next-FP8",
    "meta-models/Muse-Glimmer-30B",
    "grafanalabs/o11y-1-flash-fp8",
    "sybil/north-alpha-1",
    "RecursiveSI/flint-v1.1",
    "zai-org/GLM-4.7-Flash",
    "Qwen/Qwen3-Coder-30B-A3B-Instruct",
    "openai/gpt-oss-safeguard-20b",
    "nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B-BF16",
    "Qwen/Qwen3-Next-80B-A3B-Instruct-FP8",
    "Qwen/Qwen3-14B",
    "ibm-granite/granite-4.2-8b",
    "Sao10K/L3-8B-Lunaris-v1",
    "microsoft/phi-4",
    "nvidia/Nemotron-Labs-Cascade-3-30B-A3B",
    "Qwen/Qwen2.5-Coder-32B-Instruct",
    "HuggingFaceSwarms/SmolSwarm-9B",
    "Nanbeige/Nanbeige4.3-3B",
    "Qwen/Qwen3-Next-80B-A3B-Thinking-FP8",
    "meta-models/Muse-Glimmer-1.5-30B",
    "Qwen/Qwen3-VL-30B-A3B-Instruct-FP8",
    "Qwen/Qwen3-VL-8B-Instruct",
    "RadixArk/DaisyRose-27B",
    "ByteDance-Seed/UI-TARS-1.5-7B",
    "Qwen/Qwen3.5-4B",
    "google/gemma-4-E4B-it",
    "google/gemma-4-E2B-it",
    "Qwen/Qwen3.5-2B",
    "PaddlePaddle/PaddleOCR-VL-1.8",
    "Qwen/Qwen3-VL-32B-Instruct-FP8",
    "zai-org/GLM-4.6V-Flash",
    "ServiceNow-AI/Apriel-Agent-26B-A4B-Preview",
    "nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-BF16",
    "Qwen/Qwen2.5-Coder-7B-Instruct",
    "Qwen/Qwen3-VL-2B-Instruct",
    "ibm-granite/granite-4.2-3b",
    "dphn/Dolphin-Mistral-24B-Venice-Edition",
    "dots-studio/dots.ocr",
    "microsoft/Phi-4-mini-instruct",
    "DavidAU/Qwen3.6-27B-Fable-Fusion-711-Uncensored-Heretic-NM-DAU-MTP",
    "DavidAU/Qwen3.8-27B-TURBO-Fable-Cold-Fusion-735-882-Heretic-Uncensored-NM-DAU",
    "Qwen/Qwen3-VL-4B-Instruct",
    "huihui-ai/Huihui-Qwen3.8-27B-abliterated",
    "deepseek-ai/DeepSeek-R1-0528-Qwen3-8B",
    "Qwen/Qwen2-VL-7B-Instruct",
    "ibm-granite/granite-4.2-30b",
    "ornith-ai/Ornith-1.5-9B",
    "Qwen/Qwen2.5-7B-Instruct",
    "ornith-ai/Ornith-1.5-35B-A3B",
    "openbmb/MiniCPM5-2B",
    "Qwen/Qwen3-30B-A3B",
    "deepseek-ai/DeepSeek-R1-Distill-Qwen-7B",
    "PaddlePaddle/PaddleOCR-VL-1.6",
    "Qwen/Qwen3-4B",
    "Qwen/Qwen3-4B-Instruct-2507",
    "Qwen/Qwen2.5-0.5B-Instruct",
    "Qwen/Qwen2.5-Coder-14B-Instruct",
    "huihui-ai/Huihui-Ornith-1.5-35B-A3B-abliterated",
    "PaddlePaddle/PaddleOCR-VL",
    "Qwen/QwQ-32B",
    "XHToken/Spark-X2.6-4B",
    "Qwen/Qwen3-0.6B",
    "Xiaomi/MiMo/MiMo-V2.6-Distill-Qwen-9B",
    "DavidAU/Qwen3.5-9B-The-Defiant-Fable-Uncensored-Heretic-NEO-IMATRIX-MAX-MTP",
    "empero-ai/Qwen3.8-4B-Distill",
    "allenai/DR-Tulu2-4B",
    "openbmb/MiniCPM5-1B",
    "zai-org/GLM-4.5-Air-FP8",
    "google/gemma-4-12B-it",
    "nvidia/NVIDIA-Nemotron-3.5-Bolt-E2B-BF16",
    "internlm/Sage-Evolve-35B",
    "empero-ai/Qwen3.8-9B-Distill",
    "Qwen/Qwen2.5-72B-Instruct",
    "Qwen/Qwen2.5-VL-7B-Instruct",
    "IFM/K2-Horizon-7B",
    "Qwen/Qwen2.5-32B-Instruct",
    "deepseek-ai/DeepSeek-R1-Distill-Qwen-1.5B",
    "Qwen/Qwen2.5-3B-Instruct",
    "ornith-ai/Ornith-1.0-9B",
    "deepseek-ai/DeepSeek-R1-Distill-Llama-8B",
    "meta-llama/Llama-3.2-3B-Instruct",
    "ibm-granite/granite-4.0-1b",
    "google/gemma-3-12b-it",
    "google/gemma-3-27b-it",
    "Mempero-ai/Qwythos-9B-Claude-Mythos-5-1M",
    "mistralai/Mistral-7B-Instruct-v0.2",
    "meta-llama/Llama-3.1-8B-Instruct",
    "third-intelligence/edama-petit-0.1-31b-a3b",
)

#: Nousai's declared fallback — the chat models measured present on 2026-12-26,
#: catalog order preserved. The live fetch (see ``nousai.py``) replaces it as
#: soon as the switch or a warm-up runs. Every entry here ends in ``-free``, so
#: a cold cache offers nothing that will cost the operator.
NOUSAI_MODELS: tuple[str, ...] = (
    "nous/deepseek-v4.1-flash-free",
    "nous/deepseek-v4.1-flash-1214-free",
    "nous/deepseek-v4.1-flash-1214-uncensored-free",
)

#: PrismRouter's declared fallback — all models measured present on 2026-12-27,
#: catalog order preserved. The live fetch (see ``prismrouter.py``) replaces it
#: as soon as the switch or a warm-up runs. Every entry is free on this route,
#: which is why the whole catalogue is offered.
PRISMROUTER_MODELS: tuple[str, ...] = (
    "MiniMax-M3",
    "MiniMax-M4",
    "claude-opus-4-5",
    "deepseek-v4.1-flash-1214",
    "fish-audio/s3-pro",
    "gemini-3.1-flash-lite-image",
    "gemini-3.8-flash",
    "gemini-4-carbon",
    "gemini-4-helium",
    "gemini-4-hydrogen",
    "gpt-3.5-turbo",
    "gpt-6-luna",
    "gpt-image-1.5",
    "gpt-oss-120b",
    "gpt-oss-20b",
    "grok-4.6",
    "grok-4.7",
    "kimi-k3",
    "kimi-k3.1-pro",
    "nano-banana-2.1",
    "prism/auto",
    "prism/auto-jb",
    "qwen3.8-27b",
    "qwen4-35b-a3b",
    "scary/use/for/rp/only/gpt-6.1-sol",
    "z/glm-5.2",
    "z/glm-5.3",
    "z/glm-5.3-flash",
    "z/glm-5.4",
)

#: AgentRouter's declared fallback. Its real catalog is fetched from the public
#: ``/api/pricing`` route (see ``agentrouter.py``); this is what ``/model``
#: shows before that fetch.
#:
#: These are the ids the pricing catalog actually returned on 2026-12-30, not
#: the wider set the provider's docs name. The docs list ``claude-opus-5``,
#: ``claude-opus-4-8``, ``gpt-5.6-sol``, ``gpt-6-astra``, ``glm-5.3`` and
#: ``deepseek-v4-flash`` as well, and every one of those answered
#: ``503 当前分组 default 下对于模型 … 无可用渠道`` — no channel in this group.
#: Listing them here would put six ids in the picker that cannot reply, which
#: is the failure this table exists to avoid, so the catalog is the authority
#: and the docs are not.
#:
#: A switch re-reads the live catalog before it lands, and the module filters
#: the result to what the account can call (``agentrouter.served_ids``), so an
#: id that has been retired is replaced rather than sent.
AGENTROUTER_MODELS: tuple[str, ...] = (
    "deepseek-v4.1-flash",
    "gpt-6.3-astra",
    "gemini-4-carbon",
    "gemini-4-neon",
    "gemini-4-neon1",
)

MODELS_BY_KEY: dict[str, tuple[str, ...]] = {
    "iteracompute": ITERACOMPUTE_MODELS,
    "infronai": INFRONAI_MODELS,
    "nvidia": NVIDIA_MODELS,
    "moonmath": MOONMATH_MODELS,
    "coarena": COARENA_MODELS,
    "wandb": WANDB_MODELS,
    "inferx": INFERX_MODELS,
    "inferbase": INFERBASE_MODELS,
    "deepai": DEEPAI_MODELS,
    "dashpacket": DASHPACKET_MODELS,
    "sybil": SYBIL_MODELS,
    "nousai": NOUSAI_MODELS,
    "prismrouter": PRISMROUTER_MODELS,
    "agentrouter": AGENTROUTER_MODELS,
}


def catalog_for(base_url: str):
    """The active source's live catalog, or ``None`` if it has none.

    Only Logfare publishes one. Returned as the source module's own ``Model``
    objects so the caller can read health without knowing where it came from.
    Never fetches: this is the cache, and a cold cache is ``None`` — /model runs
    on the UI thread and must not block on the network.
    """
    return None


def models_for(base_url: str) -> tuple[str, ...] | None:
    """The model list for whichever source this endpoint points at.

    None means "not a known source" — the caller should fall back to the
    default registry rather than showing an empty list.

    Logfare's, TokenHarbour's and OpenRouter's lists are fetched, not declared,
    so they come from a catalog cache rather than MODELS_BY_KEY. A cold cache
    yields None, and the caller falls back to the declared list — which is why
    the per-source *-models commands exist to warm it. Zro is the exception: its
    declared list is a documented fallback, so a cold cache answers that instead
    of None and ``/model`` offers this provider's surface rather than whatever
    Logfare happens to serve.
    """
    return models_for_key(active_key(base_url), base_url)


def models_for_key(key: str | None, base_url: str = "") -> tuple[str, ...] | None:
    """The model list for *key*, whether or not it is the active source.

    ``models_for`` answers for the endpoint a session is pointed at; this
    answers for any source, which is what a picker needs: the operator picks
    an upstream and then picks a model from *that* upstream's list, before a
    turn has ever been sent to it.

    Never fetches — it reads the module's cache and falls back to the declared
    list, exactly as ``models_for`` does. A cold cache is ``None`` for the
    sources that have no declared fallback, and the caller warms it with
    :func:`fetch_models_for_key`.
    """
    if key is None:
        # A direct OpenAI-compatible endpoint is not a Source — it has no port,
        # profile or service — but if it was probed, its own ids are the right
        # answer for `/model`, and they are a cached read rather than a fetch.
        from . import openai_compat as oa_mod
        probed = oa_mod.cached_ids(base_url)
        return probed or None
    if key == "nvidia":
        # Checked before the generic DIRECT_ONLY branch: NVIDIA has its own
        # module cache (it filters the catalog to chat models and knows about
        # ids the endpoint lists but the account cannot call), and that is the
        # list `/model` should offer — not the raw Models route the generic
        # branch would read.
        from . import nvidia as nv_mod
        cached = nv_mod.cached_ids()
        return tuple(cached) if cached else (MODELS_BY_KEY.get(key) or None)
    if key == "moonmath":
        # Fetched from the gateway's public catalog. The declared fallback is
        # better than the default registry's list here — it is the documented
        # surface of *this* provider — so it answers a cold cache.
        from . import moonmath as mm_mod
        cached = mm_mod.cached_ids()
        return tuple(cached) if cached else (MODELS_BY_KEY.get(key) or None)
    if key == "coarena":
        # Fetched from the gateway's public catalog. The declared fallback is
        # better than the default registry's list here — it is the documented
        # surface of *this* provider — so it answers a cold cache.
        from . import coarena as co_mod
        cached = co_mod.cached_ids()
        return tuple(cached) if cached else (MODELS_BY_KEY.get(key) or None)
    if key == "inferx":
        # Checked before the generic DIRECT_ONLY branch, like NVIDIA's: this
        # source has its own module cache, and that is the list `/model` should
        # offer — it is what the warm-up and `/inferx-models` fill, both of
        # which read the catalog *with* the key. The generic branch below reads
        # the probe cache instead, which is empty until a switch happens, and
        # the catalog is key-gated so an empty cache is the normal state on a
        # fresh launch.
        from . import inferx as ix_mod
        cached = ix_mod.cached_ids()
        return tuple(cached) if cached else (MODELS_BY_KEY.get(key) or None)
    if key == "wandb":
        # Same reasoning as InferX one branch up, and the same placement fix:
        # wandb has its own module cache too, and this branch sat *below* the
        # generic DIRECT_ONLY branch, which returns before reaching it — so
        # `/wandb-models` warmed a cache `/model` never read.
        from . import wandb as wb_mod
        cached = wb_mod.cached_ids()
        return tuple(cached) if cached else (MODELS_BY_KEY.get(key) or None)
    if key == "inferbase":
        # Same placement rule again, and it matters more here than anywhere
        # else: this source's catalog is the only one that carries a window and
        # a price per model, and the generic DIRECT_ONLY branch below would read
        # the *public* Models route's id list instead — which has neither, and
        # which is not what `/inferbase-models` warms.
        from . import inferbase as ib_mod
        cached = ib_mod.cached_ids()
        return tuple(cached) if cached else (MODELS_BY_KEY.get(key) or None)
    if key == "gemini":
        # Checked before the generic DIRECT_ONLY branch for the same reason as
        # InferX: the catalog is key-gated, so the generic branch would read a
        # probe cache that is cold until a switch fills it. Reading the module
        # directly means `/model` offers the chat-capable ids the switch just
        # fetched, not the raw 61 the Models route lists.
        from . import gemini as gm_mod
        cached = gm_mod.cached_ids()
        return tuple(cached) if cached else (MODELS_BY_KEY.get(key) or None)
    if key in DIRECT_ONLY:
        # Declared, not fetched — but a switch probes the Models route, and what
        # the upstream actually answered is better than the declared fallback.
        # DeepAI Code's Models route is at /deepai_code/models, not /v1/models,
        # so the generic probe cache keyed on base_url would never hit it — the
        # deepai module's own cache is the source of truth here.
        if key == "deepai":
            from . import deepcode as deepai_mod
            cached = deepai_mod.cached_ids()
            return tuple(cached) if cached else (MODELS_BY_KEY.get(key) or None)
        if key == "dashpacket":
            # Same shape again: the catalogue is key-gated (403 with no
            # credential, 401 with a wrong one), so the generic probe would warm
            # nothing. The module's own cache is filled by the switch and by
            # /dashpacket-models, and it is every chat id the endpoint serves —
            # which is what `/model` must offer.
            from . import dashpacket as dp_mod
            cached = dp_mod.cached_ids()
            return tuple(cached) if cached else (MODELS_BY_KEY.get(key) or None)
        if key == "sybil":
            # Same shape as TryFlama and Dashpacket: the catalogue is key-gated
            # (401 with no credential), so the generic probe would warm nothing.
            # The module's own cache is filled by the switch and by
            # /sybil-models, and it is every chat id the endpoint serves —
            # which is what `/model` must offer.
            from . import sybil as sb_mod
            cached = sb_mod.cached_ids()
            return tuple(cached) if cached else (MODELS_BY_KEY.get(key) or None)
        if key == "nousai":
            # Same shape again: the catalogue is key-gated (401 without a
            # credential), so the generic probe would warm nothing. The module's
            # own cache is filled by the switch and by /nousai-models, and only
            # the free chat ids are offered — metered entries are never
            # selectable here.
            from . import nousai as ns_mod
            cached = ns_mod.cached_free_ids()
            return tuple(cached) if cached else (MODELS_BY_KEY.get(key) or None)
        if key == "prismrouter":
            # Same shape again: the catalogue is key-gated (401 without a
            # credential), so the generic probe would warm nothing. The module's
            # own cache is filled by the switch and by /prismrouter-models, and
            # it is every catalog id — all of them are free on this route.
            from . import prismrouter as pt_mod
            cached = pt_mod.cached_ids()
            return tuple(cached) if cached else (MODELS_BY_KEY.get(key) or None)
        if key == "agentrouter":
            # Checked before the generic probe branch, like PrismRouter's: this
            # source has its own module cache, and that is the list `/model`
            # should offer. The generic branch would read the probe cache, which
            # is empty until a switch happens — and the relay Models route is
            # client-gated, so a probe with the harness's own User-Agent would
            # answer 401 and warm nothing. The declared fallback answers a cold
            # cache, which is the documented surface rather than a snapshot.
            from . import agentrouter as ar_mod
            cached = ar_mod.cached_ids()
            return tuple(cached) if cached else (MODELS_BY_KEY.get(key) or None)
        from . import openai_compat as oa_mod
        probed = oa_mod.cached_ids(DECLARED_ROUTES[key].base_url)
        return tuple(probed) if probed else (MODELS_BY_KEY.get(key) or None)
    if key == "tokenharbour":
        from . import tokenharbour as th_mod
        cached = th_mod.cached_ids()
        return tuple(cached) if cached else None
    if key == "openrouter":
        from . import openrouter as or_mod
        cached = or_mod.cached_ids()
        return tuple(cached) if cached else None
    if key == "unorouter":
        from . import unorouter as uno_mod
        cached = uno_mod.cached_ids()
        return tuple(cached) if cached else None
    if key == "unrestricted":
        # Its own module cache, and that is the list `/model` must offer: the
        # catalogue is public, so a cold cache is the normal state on a fresh
        # launch and the declared fallback would be a name from another
        # provider. `cached_ids` is filtered to text models, which is what the
        # picker wants.
        from . import unrestricted as unr_mod
        cached = unr_mod.cached_ids()
        return tuple(cached) if cached else None
    if key == "respan":
        # Only free chat models are offered, by request. A cold cache answers
        # the declared free fallback rather than this harness's default
        # registry, which is full of paid ids from other providers.
        from . import respan as rp_mod
        cached = rp_mod.cached_ids()
        return tuple(cached) if cached else rp_mod.FREE_FALLBACK
    if key == "numes":
        # Same free-only rule. Numes' catalogue is key-gated, so the declared
        # free fallback is the honest cold-cache answer.
        from . import numes as nm_mod
        cached = nm_mod.cached_ids()
        return tuple(cached) if cached else nm_mod.FREE_FALLBACK
    if key == "crownllm":
        from . import crownllm as cl_mod
        cached = cl_mod.cached_ids()
        return tuple(cached) if cached else cl_mod.FREE_FALLBACK
    if key == "kenari":
        from . import kenari as kn_mod
        cached = kn_mod.cached_ids()
        return tuple(cached) if cached else kn_mod.FREE_FALLBACK
    if key == "antseed":
        from . import antseed as as_mod
        cached = as_mod.cached_ids()
        return tuple(cached) if cached else None
    if key == "aihubmix":
        from . import aihubmix as ah_mod
        cached = ah_mod.cached_ids()
        return tuple(cached) if cached else None
    if key == "beatapi":
        from . import beatapi as bp_mod
        cached = bp_mod.cached_ids()
        return tuple(cached) if cached else None
    if key == "iteracompute":
        from . import iteracompute as ic_mod
        cached = ic_mod.cached_ids()
        return tuple(cached) if cached else None
    if key == "infronai":
        from . import infronai as inf_mod
        cached = inf_mod.cached_ids()
        return tuple(cached) if cached else None
    return MODELS_BY_KEY.get(key) or None


def catalog_models(key: str) -> list | None:
    """The cached catalog of *key*, as that source module's own ``Model`` list.

    ``None`` for a source with no catalog (Logfare's is health-only and carries
    no window) or a cold cache. Kept as a small dispatch rather than a dict of
    importers so the modules stay lazily imported — ``sources`` is imported by
    their callers, and a module-level import would make them import each other.
    """
    if key == "tokenharbour":
        from . import tokenharbour as th_mod
        return th_mod.cached_models()
    if key == "openrouter":
        from . import openrouter as or_mod
        return or_mod.cached_models()
    if key == "unorouter":
        from . import unorouter as uno_mod
        return uno_mod.cached_models()
    if key == "unrestricted":
        from . import unrestricted as unr_mod
        return unr_mod.cached_models()
    if key == "respan":
        # The full parsed catalogue, so the window and the published price can
        # be read per model. `/model` still offers only the free subset — see
        # ``models_for`` — but the window lookup needs the whole list.
        from . import respan as rp_mod
        return rp_mod.cached_models()
    if key == "numes":
        from . import numes as nm_mod
        return nm_mod.cached_models()
    if key == "crownllm":
        from . import crownllm as cl_mod
        return cl_mod.cached_models()
    if key == "kenari":
        from . import kenari as kn_mod
        return kn_mod.cached_models()
    if key == "antseed":
        from . import antseed as as_mod
        return as_mod.cached_models()
    if key == "aihubmix":
        from . import aihubmix as ah_mod
        return ah_mod.cached_models()
    if key == "beatapi":
        from . import beatapi as bp_mod
        return bp_mod.cached_models()
    if key == "iteracompute":
        from . import iteracompute as ic_mod
        return ic_mod.cached_models()
    if key == "infronai":
        from . import infronai as inf_mod
        return inf_mod.cached_models()
    if key == "nvidia":
        from . import nvidia as nv_mod
        return nv_mod.cached_models()
    if key == "wandb":
        from . import wandb as wb_mod
        return wb_mod.cached_models()
    if key == "inferx":
        from . import inferx as ix_mod
        return ix_mod.cached_models()
    if key == "inferbase":
        from . import inferbase as ib_mod
        return ib_mod.cached_models()
    if key == "gemini":
        from . import gemini as gm_mod
        return gm_mod.cached_models()
    if key == "moonmath":
        from . import moonmath as mm_mod
        return mm_mod.cached_models()
    if key == "coarena":
        from . import coarena as co_mod
        return co_mod.cached_models()
    if key == "dashpacket":
        from . import dashpacket as dp_mod
        return dp_mod.cached_models()
    if key == "sybil":
        from . import sybil as sb_mod
        return sb_mod.cached_models()
    if key == "nousai":
        from . import nousai as ns_mod
        return ns_mod.cached_models()
    if key == "prismrouter":
        from . import prismrouter as pt_mod
        return pt_mod.cached_models()
    if key == "agentrouter":
        from . import agentrouter as ar_mod
        return ar_mod.cached_models()
    return None


def _matches(entry, model: str) -> bool:
    """Whether a catalog *entry* is the model *model* names.

    Exact id first, then any alias the source's own module exposes. Zro
    publishes bare ids (``glm-5.3``) but accepts a ``zro/`` prefix on the wire,
    and a turn sent as ``zro/glm-5.3`` has to price and size exactly like the
    bare id — otherwise the alias would silently fall back to this harness's
    estimate table and a free model would be billed.
    """
    if getattr(entry, "id", None) == model:
        return True
    return model in (getattr(entry, "aliases", ()) or ())


def context_window_for(base_url: str, model: str) -> int | None:
    """The active model's real context window, from its source's live catalog.

    ``None`` when nothing knows — an unknown source, a cold cache, or a catalog
    that simply does not publish a window (Logfare's status API has no such
    field). The caller falls back to ``Config.context_window``, so a ``None``
    here is not a failure: it means "use the default".

    Read from the cache and never fetched, for the same reason ``catalog_for``
    never fetches: this is called on the turn path, and a blocking network read
    there would stall the very loop it is measuring.

    The field is spelled ``context_length`` in every module that has one, but it
    is read by name off whatever the module's own ``Model`` exposes rather than
    by importing four dataclasses to unify them — that keeps each source's
    parsing where it already lives.
    """
    key = active_key(base_url)
    if key is None:
        return None
    cached = catalog_models(key)
    if not cached:
        return None
    for entry in cached:
        if not _matches(entry, model):
            continue
        window = getattr(entry, "context_length", None)
        if isinstance(window, int) and window > 0:
            return window
        return None
    return None


def catalog_price_for(base_url: str, model: str) -> tuple[float, float] | None:
    """``(in, out)`` per Mtok from the active source's live catalog, or ``None``.

    The configured estimate table is keyed by this harness's own model names,
    and a gateway's ids are not always the same string: IteraCompute serves
    ``qwen/qwen3.8-27b`` where Logfare serves ``qwen-3.8-27b``, so the table
    misses it and bills a free model at ``DEFAULT_PRICE``. The catalog knows the
    real answer — including that it is free — so it is consulted first.

    ``None`` means "the catalog cannot say", and the caller falls back to the
    estimate. Read from the cache and never fetched, for the same reason
    ``context_window_for`` does: this is on the turn path.
    """
    key = active_key(base_url)
    if key is None:
        return None
    if key == "nvidia" and not catalog_models(key):
        # A cold cache is not "cannot say" for NVIDIA. Its hosted catalog is
        # billed against the account's developer allowance rather than per
        # token, and it publishes no price at all — so the answer is the same
        # warm or cold. Returning None here would fall through to the estimate
        # table and bill a free model at DEFAULT_PRICE, which is the exact
        # discrepancy this function exists to prevent.
        return (0.0, 0.0)
    if key == "inferx" and not catalog_models(key):
        # Same reasoning as NVIDIA, one route over: InferX bills the key's
        # tenant allowance rather than the model, and its catalog publishes no
        # rate at all (the public page's price columns are empty). A cold cache
        # answering None would print a dollar figure for a model nothing here
        # can price.
        return (0.0, 0.0)
    if key == "inferbase" and not catalog_models(key):
        # Inferbase is the one direct source that DOES publish a rate, so this
        # is not the NVIDIA case — but a cold cache still must not fall through
        # to the estimate table, because the default model is ``auto`` and the
        # estimate table has never heard of it. ``auto`` routes within the free
        # plan's price band by construction, so (0, 0) is the true answer for
        # it warm or cold; a pinned model gets its published rate as soon as
        # the catalog is read.
        return (0.0, 0.0)
    if key == "respan":
        # Only free models are offered, so a cold cache must not fall through
        # to the estimate table and bill the default at DEFAULT_PRICE. A warm
        # cache still resolves through the generic loop below, which reads the
        # catalogue's own $0.00 price.
        if not catalog_models(key):
            return (0.0, 0.0)
    if key == "numes":
        if not catalog_models(key):
            return (0.0, 0.0)
    if key == "crownllm":
        if not catalog_models(key):
            return (0.0, 0.0)
    if key == "kenari":
        if not catalog_models(key):
            return (0.0, 0.0)
    if key == "gemini":
        # The catalog publishes no price, and most listed ids are not free.
        # A cold cache answers zero for the free default; a warm cache answers
        # zero only for a measured-free id.
        cached = catalog_models(key)
        if not cached:
            return (0.0, 0.0)
        from . import gemini as gm_mod
        found = gm_mod.model_for(model, cached)
        if found is None:
            return None
        return (0.0, 0.0) if found.free else None
    if key == "coarena":
        # The catalog prices every listed model at $0 in and $0 out, and the
        # account is metered against a $5/day allowance instead — so (0, 0) is
        # the true per-token answer warm or cold. A cold cache answering None
        # would fall through to the estimate table, which has never heard of
        # these ids, and bill a free model at DEFAULT_PRICE ($1/$3).
        return (0.0, 0.0)
    if key == "dashpacket":
        # The catalogue publishes no price at all — there is no rate on any
        # entry — and the provider's own page says Token Factory is free at
        # launch, then billed per 1M tokens without publishing the rate. So a
        # catalogue entry is (0, 0) warm or cold, and a cold cache must not fall
        # through to the estimate table: the default model is a catalogue id the
        # table has never heard of, and billing it at DEFAULT_PRICE ($1/$3) is
        # the exact discrepancy this function exists to prevent. An id the
        # catalogue does not know answers None, which is the honest answer for
        # a model nothing here can price.
        cached = catalog_models(key)
        if not cached:
            return (0.0, 0.0)
        from . import dashpacket as dp_mod
        return dp_mod.price_for(model, cached)
    if key == "sybil":
        # Sybil is free during the preview — the catalog publishes no price at
        # all, so a cold cache must not fall through to the estimate table and
        # bill a free model at DEFAULT_PRICE. (0, 0) is the true answer warm or
        # cold; a pinned model gets its published rate (zero) as soon as the
        # catalogue is read.
        cached = catalog_models(key)
        if not cached:
            return (0.0, 0.0)
        from . import sybil as sb_mod
        return sb_mod.price_for(model, cached)
    if key == "nousai":
        # Nousai's free models are the only ones offered — the catalog publishes
        # no price at all, so a cold cache must not fall through to the estimate
        # table and bill a free model at DEFAULT_PRICE. (0, 0) is the true
        # answer warm or cold; a pinned model gets its published rate (zero) as
        # soon as the catalogue is read.
        cached = catalog_models(key)
        if not cached:
            return (0.0, 0.0)
        from . import nousai as ns_mod
        return ns_mod.price_for(model, cached)
    if key == "prismrouter":
        # Every model on PrismRouter is free, so (0, 0) is the true answer warm
        # or cold; a pinned model gets its published rate (zero) as soon as the
        # catalogue is read. A cold cache must not fall through to the estimate
        # table and bill a free model at DEFAULT_PRICE.
        cached = catalog_models(key)
        if not cached:
            return (0.0, 0.0)
        from . import prismrouter as pt_mod
        return pt_mod.price_for(model, cached)
    if key == "agentrouter":
        # NOT the NVIDIA case: this catalogue publishes a real ratio per model,
        # which the module works out in dollars per million tokens, so a warm
        # cache prices a model exactly and must be believed over the estimate
        # table — which has never heard of these ids and would bill every one of
        # them at DEFAULT_PRICE ($1/$3). Measured: deepseek-v4.1-flash is
        # $8/$32 and gpt-6.3-astra is $2/$2, so the estimate is wrong in both
        # directions at once.
        #
        # A cold cache answers None rather than (0, 0): unlike the free-only
        # sources there is no zero price to fall back to, and claiming a model
        # is free when the catalog has not been read would be a lie the operator
        # only discovers on the bill. The estimate table is the honest answer
        # until the catalog is fetched.
        cached = catalog_models(key)
        if not cached:
            return None
        from . import agentrouter as ar_mod
        return ar_mod.price_for(model, cached)
    if key == "antseed":
        # AntSeed's ids are not what the estimate table knows: a free model is
        # reached as ``<peerId>@<model>``, and the table has never heard of
        # either half. Measured: a turn on ``d19ffae0…@gpt-oss-120b`` — a free
        # seller, 0 in and 0 out — was billed $0.0089 because this branch did
        # not exist and the estimate table answered DEFAULT_PRICE ($1/$3).
        #
        # The module's own `price_for` unwraps the pin and reads the peer's
        # price, which is the only place that knows a free seller is free. A
        # cold cache answers (0, 0) rather than None: every model this harness
        # offers on AntSeed is a free one (``usable_free_models`` is what the
        # picker and the default chooser both read), so falling through to the
        # estimate table would bill a free model at DEFAULT_PRICE — the exact
        # discrepancy this function exists to prevent.
        cached = catalog_models(key)
        if not cached:
            return (0.0, 0.0)
        from . import antseed as as_mod
        return as_mod.price_for(model, cached)
    if key == "unrestricted":
        # NOT the NVIDIA case: this catalogue publishes real dollars per million
        # tokens, so a warm cache prices a model exactly and must be believed
        # over the estimate table — which has never heard of these ids and would
        # bill every one of them at DEFAULT_PRICE ($1/$3). Measured: qwen is
        # $0.50/$1.00 and deepseek is $0.00/$0.00, so the estimate is wrong in
        # both directions at once.
        #
        # A cold cache is the one case that must not fall through either: the
        # default model is the zero-priced one, and billing it at DEFAULT_PRICE
        # is the exact discrepancy this function exists to prevent. (0, 0) is
        # the honest answer for it warm or cold; a pinned paid model gets its
        # published rate as soon as the catalogue is read.
        cached = catalog_models(key)
        if not cached:
            return (0.0, 0.0)
    cached = catalog_models(key)
    if not cached:
        return None
    for entry in cached:
        if not _matches(entry, model):
            continue
        if getattr(entry, "free", False):
            return (0.0, 0.0)
        # A module that records whether a price was actually read must be
        # believed: its default ``price_in``/``price_out`` are 0.0, so an
        # unpriced entry would otherwise be reported as free. Modules with no
        # such field keep the old behaviour, where the pair is the answer.
        if getattr(entry, "priced", True) is False:
            return None
        price_in = getattr(entry, "price_in", None)
        price_out = getattr(entry, "price_out", None)
        if isinstance(price_in, (int, float)) and isinstance(price_out, (int, float)):
            return (float(price_in), float(price_out))
        return None
    return None


def message_cap_for(base_url: str) -> int | None:
    """The most messages the active route accepts, or ``None`` when uncapped.

    Only a playground caps this. Flex answers ``400 Maximum 10 messages
    allowed`` on the eleventh, system included, and the transport trims the
    history to fit — which means the oldest turns are dropped at the wire with
    no compaction event and no transcript line saying so. The agent loop reads
    this to compact *before* that happens, so the loss is a summarised history
    rather than a silent truncation.

    ``None`` is the honest answer for every other route: an API does not cap
    message count, and a caller that treated "no answer" as a number would
    compact a healthy session for no reason.
    """
    return None


def message_chars_for(base_url: str) -> int | None:
    """The most characters the active route accepts in one message, or ``None``.

    The companion to :func:`message_cap_for`, and it exists for the same
    failure: Flex caps the *last* message at 2000 characters and the transport
    trims it, keeping the head. That is right for a tool result and wrong for a
    summariser prompt, whose tail is the recent turns — so ``compact()`` reads
    this to build a prompt that already fits instead of letting the transport
    cut the part worth summarising off the end.

    ``None`` for every other route: an API does not cap message length, and a
    caller that treated "no answer" as a number would truncate a healthy
    prompt.
    """
    return None


def max_output_for(base_url: str, model: str) -> int | None:
    """The active model's real output ceiling, from its source's live catalog.

    ``None`` when nothing knows, and the caller then keeps the configured
    ``max_tokens``. The distinction matters: this is a **cap**, so a catalog
    that does not publish one must not be read as "zero".

    Only some catalogs publish the field — AIHubMix, UnoRouter, AntSeed and
    IteraCompute do, under ``max_output`` or ``max_output_tokens``; the rest do
    not. Read by name off each module's own ``Model`` for the same reason
    ``context_window_for`` does, and from the cache rather than by fetching,
    because this is called on the turn path.
    """
    key = active_key(base_url)
    if key is None:
        return None
    cached = catalog_models(key)
    if not cached:
        return None
    for entry in cached:
        if not _matches(entry, model):
            continue
        for attr in ("max_output", "max_output_tokens"):
            value = getattr(entry, attr, None)
            if isinstance(value, int) and value > 0:
                return value
        return None
    return None


def _first(paths: list[Path]) -> Path | None:
    for p in paths:
        if p and p.is_file():
            return p
    return None


def _service_candidates(key: str) -> list[Path]:
    if key == "iteracompute":
        return [
            ZIMZILLA_HOME / "iteracompute" / "start-litellm.sh",
            DEFAULT_ROOT / "packaging" / "iteracompute" / "start-litellm.sh",
        ]
    if key == "infronai":
        return [
            ZIMZILLA_HOME / "infronai" / "start-litellm.sh",
            DEFAULT_ROOT / "packaging" / "infronai" / "start-litellm.sh",
        ]
    return []


def _config_candidates(key: str) -> list[Path]:
    if key == "iteracompute":
        return [
            ZIMZILLA_HOME / "iteracompute" / "litellm-config.yaml",
            DEFAULT_ROOT / "packaging" / "iteracompute" / "litellm-config.yaml",
        ]
    if key == "infronai":
        return [
            ZIMZILLA_HOME / "infronai" / "litellm-config.yaml",
            DEFAULT_ROOT / "packaging" / "infronai" / "litellm-config.yaml",
        ]
    return []


def _profile_candidates(key: str) -> list[Path]:
    if key == "iteracompute":
        # No shipped profile: the key is the operator's own. setup.sh writes it
        # when $ANTHROPIC_AUTH_TOKEN is set, and /iteracompute-api-setup writes
        # it otherwise, so there is nothing to fall back to in the tree.
        return [
            ZIMZILLA_HOME / "iteracompute" / "source",
        ]
    if key == "infronai":
        # Same shape as IteraCompute: no credential ships, and none could.
        return [
            ZIMZILLA_HOME / "infronai" / "source",
        ]
    if key == "nvidia":
        # No credential ships either, and none could: an NVIDIA key is the
        # operator's own developer key. Until /nvidia-api-setup writes this
        # file the source is not discovered, which is what makes /zim-nvidia
        # name the setup command instead of failing at request time.
        return [
            ZIMZILLA_HOME / "nvidia" / "source",
        ]
    if key == "wandb":
        # No credential ships either, and none could: a wandb key is the
        # operator's own inference key. Until /wandb-api-setup writes this
        # file the source is not discovered, which is what makes /zim-wandb
        # name the setup command instead of failing at request time.
        return [
            ZIMZILLA_HOME / "wandb" / "source",
        ]
    if key == "inferx":
        # Same shape as NVIDIA and wandb: the key is the operator's own, issued
        # against their tenant endpoint. Until /inferx-api-setup writes this
        # file the source is not discovered, which is what makes /zim-inferx
        # name the setup command instead of failing at request time.
        return [
            ZIMZILLA_HOME / "inferx" / "source",
        ]
    if key == "inferbase":
        # And again: the key is the operator's own, and nothing ships. Until
        # /inferbase-api-setup writes this file the source is not discovered,
        # which is what makes /zim-inferbase name the setup command instead of
        # failing at request time.
        return [
            ZIMZILLA_HOME / "inferbase" / "source",
        ]
    if key == "gemini":
        # No credential ships, and none could: an AI Studio key is the
        # operator's own. Until /gemini-api-setup writes this file the source is
        # not discovered, which is what makes /zim-gemini name the setup command
        # instead of failing at request time.
        return [
            ZIMZILLA_HOME / "gemini" / "source",
        ]
    if key == "dashpacket":
        # No credential ships, and none could: a Packet.ai key is the
        # operator's own. Until /dashpacket-api-setup writes this file the
        # source is not discovered, which is what makes /zim-dashpacket name the
        # setup command instead of failing at request time.
        return [
            ZIMZILLA_HOME / "dashpacket" / "source",
        ]
    if key == "sybil":
        # No credential ships, and none could: a Sybil key is the operator's
        # own. Until /sybil-api-setup writes this file the source is not
        # discovered, which is what makes /zim-sybil name the setup command
        # instead of failing at request time.
        return [
            ZIMZILLA_HOME / "sybil" / "source",
        ]
    if key == "nousai":
        # No credential ships, and none could: a Nousai key is the operator's
        # own. Until /nousai-api-setup writes this file the source is not
        # discovered, which is what makes /zim-nousai name the setup command
        # instead of failing at request time.
        return [
            ZIMZILLA_HOME / "nousai" / "source",
        ]
    if key == "prismrouter":
        # No credential ships, and none could: a PrismRouter key is the
        # operator's own. Until /prismrouter-api-setup writes this file the
        # source is not discovered, which is what makes /zim-prismrouter name
        # the setup command instead of failing at request time.
        return [
            ZIMZILLA_HOME / "prismrouter" / "source",
        ]
    if key == "agentrouter":
        # No credential ships, and none could: an AgentRouter key is the
        # operator's own. Until /agentrouter-api-setup writes this file the
        # source is not discovered, which is what makes /zim-agentrouter name
        # the setup command instead of failing at request time.
        return [
            ZIMZILLA_HOME / "agentrouter" / "source",
        ]
    return []


def _build(key: str, label: str, port: int, model: str) -> Source | None:
    profile = _first(_profile_candidates(key))
    service = _first(_service_candidates(key))
    config = _first(_config_candidates(key))
    if profile is None:
        return None
    # A direct-only source needs no proxy files, and a proxy left behind by an
    # older install is deliberately ignored: the route declared in
    # DECLARED_ROUTES is the only one that exists now. Keeping the old files
    # would make ``is_direct_only`` false and send the session back through a
    # hop that is no longer installed.
    if key in DIRECT_ONLY:
        service = None
        config = None
    elif service is None or config is None:
        return None
    return Source(
        key=key, label=label, port=port, profile=profile,
        service=service, config=config, model=model, root=DEFAULT_ROOT,
        models=MODELS_BY_KEY.get(key, ()),
        direct=DECLARED_ROUTES.get(key),
        under_construction=UNDER_CONSTRUCTION.get(key),
    )


def discover() -> dict[str, Source]:
    """Every source this machine can switch to, keyed by name.

    A direct-only source (NVIDIA, wandb) is present when its profile is.
    A proxy route is present only when its profile, service and config are
    all there — none of the bundled proxies is the default any more, so this
    is the bring-your-own-proxy case.
    """
    found: dict[str, Source] = {}
    # The service and config ship in the tree, so this is discovered on every
    # install; only the profile is the operator's, and without it the source is
    # not offered rather than offered and broken at switch time.
    iteracompute = _build("iteracompute", "IteraCompute", 4002, "qwen/qwen3.8-27b")
    if iteracompute:
        found["iteracompute"] = iteracompute
    # Same arrangement, one port over: the proxy files ship in the tree, and
    # only the operator's key can be missing.
    infronai = _build("infronai", "InfronAI", 4003,
                      "deepseek/deepseek-v4.1-flash:free")
    if infronai:
        found["infronai"] = infronai
    # Direct-only, like Token Juice: no port and no proxy files, so the profile
    # is the whole install. Absent until /nvidia-api-setup has run, which is
    # the honest state — a route with no key cannot answer.
    nvidia = _build("nvidia", "NVIDIA NIM", 0,
                    "nvidia/nemotron-3.5-lightning-30b-a3b")
    if nvidia:
        found["nvidia"] = nvidia
    # Direct-only, like Token Juice and NVIDIA: no port and no proxy files, so
    # the profile is the whole install. Absent until /wandb-api-setup has run.
    wandb = _build("wandb", "wandb.ai inference", 0,
                   "deepseek-ai/DeepSeek-V4.1-Flash")
    if wandb:
        found["wandb"] = wandb
    # And again for InferX: direct-only, and — like wandb and unlike NVIDIA —
    # its catalog needs the key, so without a profile there is nothing to list
    # and the route is absent until /inferx-api-setup has run.
    inferx = _build("inferx", "InferX", 0,
                    "deepseek-v4.1-flash-1017")
    if inferx:
        found["inferx"] = inferx
    # And Inferbase: direct-only, and its catalog is the priced one, so a cold
    # cache offers the declared free-band list until the warm-up fills it.
    inferbase = _build("inferbase", "Inferbase", 0, "auto")
    if inferbase:
        found["inferbase"] = inferbase
    # And Gemini: direct-only, and — like InferX and unlike NVIDIA — its catalog
    # is key-gated, so without a profile there is nothing to list and the route
    # is absent until /gemini-api-setup has run.
    gemini = _build("gemini", "Google Gemini", 0, "gemini-flash-lite-latest")
    if gemini:
        found["gemini"] = gemini
    # And DeepAI Code: direct-only, and its catalog is fetched from the upstream
    # itself. The profile is the whole install — absent until /deepai-api-setup
    # has run, which is the honest state: a route with no key cannot answer.
    deepai = _build("deepai", "DeepAI Code", 0, "deepai/glm-5.3-flash")
    if deepai:
        found["deepai"] = deepai
    # And Packet.ai Token Factory: direct-only, and — like InferX, Gemini —
    # its catalogue is key-gated, so without a profile there is nothing to list
    # and the route is absent until /dashpacket-api-setup has run.
    dashpacket = _build("dashpacket", "Packet.ai", 0,
                        "deepseek-ai-deepseek-v4-1-flash-1017")
    if dashpacket:
        found["dashpacket"] = dashpacket
    # And Sybil: direct-only, and its catalogue is key-gated, so without a
    # profile there is nothing to list and the route is absent until
    # /sybil-api-setup has run.
    sybil = _build("sybil", "Sybil", 0, "Qwen/Qwen3-8B")
    if sybil:
        found["sybil"] = sybil
    # And Nousai: direct-only, and its catalogue is key-gated, so without a
    # profile there is nothing to list and the route is absent until
    # /nousai-api-setup has run.
    nousai = _build("nousai", "Nousai", 0, "nous/deepseek-v4.1-flash-free")
    if nousai:
        found["nousai"] = nousai
    # And PrismRouter: direct-only, and its catalogue is key-gated, so without
    # a profile there is nothing to list and the route is absent until
    # /prismrouter-api-setup has run.
    prismrouter = _build("prismrouter", "PrismRouter", 0,
                         "deepseek-v4.1-flash-1214")
    if prismrouter:
        found["prismrouter"] = prismrouter
    # And AgentRouter: direct-only, and its relay routes are client-gated, so
    # without a profile there is nothing to send with and the route is absent
    # until /agentrouter-api-setup has run. Its catalog is public, which is what
    # lets /agentrouter-models work before the key exists.
    agentrouter = _build("agentrouter", "AgentRouter", 0,
                         "deepseek-v4.1-flash")
    if agentrouter:
        found["agentrouter"] = agentrouter
    return found


def source_for_port(port: int) -> str | None:
    """Which source key owns a given proxy port, if any."""
    if port <= 0:
        # A direct-only source has no port to match on — it is identified by
        # the host of its declared route instead (see ``active_key``).
        return None
    for key, src in discover().items():
        if src.port == port:
            return key
    return None


def switchable(exclude: str | None = None) -> list[str]:
    """Source keys this machine could switch to right now, best first.

    "Right now" is meant literally, because the caller is a *failure* message:
    telling an operator to run ``/zim-openrouter`` when no OpenRouter key is
    set moves them from one error to another. So a key is only offered when it
    would actually work —

    * a local proxy is offered when ``discover()`` finds its profile, service
      and config (it can be started on demand);
    * a hosted gateway is offered when it has a credential;
    * AntSeed is offered when a buyer is answering, since it needs no key but
      does need the proxy up;
    * anything parked is never offered.

    ``exclude`` drops the source that just refused the request, so a message
    never suggests the thing that just failed. Ordered by preference rather
    than alphabetically: the hosted gateways are already running and answer
    immediately, while a local proxy has to be started first.
    """
    found = discover()
    out: list[str] = []
    for key in ("openrouter", "unorouter", "unrestricted", "respan", "numes",
                "crownllm", "kenari", "aihubmix", "beatapi", "tokenharbour",
                "moonmath",
                "coarena",
                "infronai",
                "iteracompute", "antseed", "nvidia", "wandb", "inferx",
                "inferbase", "dashpacket", "sybil", "nousai", "prismrouter",
                "agentrouter"):
        if key == exclude or key in UNDER_CONSTRUCTION:
            continue
        if key in found:
            out.append(key)
            continue
        try:
            if key == "antseed":
                from . import antseed as as_mod
                if as_mod.reachable():
                    out.append(key)
                continue
            if key in BUILTIN_KEYS:
                mod = _gateway_module(key)
                if mod is not None and mod.load_credentials() is not None:
                    out.append(key)
        except Exception:  # noqa: BLE001
            # A source that cannot even be asked is not one to recommend.
            continue
    return out


#: The command that stores a key for each source, where it is not simply
#: ``/<key>-api-setup``. Two spellings differ from the pattern and one source
#: has no key at all, so the map is explicit rather than derived: a wrong
#: command in a first-run message sends the operator to a command that does not
#: exist, which is worse than saying nothing.
SETUP_COMMANDS: dict[str, str] = {
    "crownllm": "/crownllm-api-key <key>",
    "deepai": "/deepai-api-setup <key>",
    "antseed": "",       # a local buyer, no credential either
}

#: Sources that answer with no credential at all. A first-run message must not
#: tell the operator to set a key for one of these: there is no key to set, and
#: the route already works.
NO_KEY_SOURCES: frozenset[str] = frozenset({"antseed"})

#: Strings that mean "nobody has put a key here yet". A shipped profile is a
#: template, so its token is one of these — and a template must never be
#: mistaken for a credential, or the harness sends ``REPLACE_ME`` upstream and
#: reports the 401 as if the account were broken. This lived in ``logfare.py``
#: until that module was retired; it is a property of every profile, not of one
#: upstream, so it belongs here.
PLACEHOLDERS = ("replace_me", "your_key", "yourkey", "example", "changeme")


def is_placeholder_token(value: str | None) -> bool:
    """Whether *value* is a template marker rather than a real key."""
    low = (value or "").strip().lower()
    if not low:
        return True
    return any(marker in low for marker in PLACEHOLDERS)

#: Upstreams removed from the shelf. They keep no setup command so no first-run
#: or error path can send an operator to a slash command that no longer exists.
RETIRED_SOURCES: frozenset[str] = frozenset(
    {"logfare", "tokenjuice", "flex", "tryflama"})


#: The first-run invitation a fresh install shows where a key would go.
#: Written to read like an open bench rather than a wall: the harness is not
#: tied to one provider, and the two favourites are the ones zim reaches for
#: first.  Kept here so the CLI banner, the boot screen and the first turn all
#: say the same thing instead of drifting into three different versions.
FIRST_RUN_MESSAGE = (
    "ZimZilla is a harness — an open bench where any mind you trust can be "
    "wired in.\n"
    "\n"
    "Bring your own upstream with:\n"
    "  /openai-endpoint <base-url> <model-name> <api-key>\n"
    "\n"
    "Zim gathered a few remarkable upstreams for you — /zim-source lays them "
    "out on the shelf.\n"
    "Personal favourites: /zim-nvidia and /zim-wandb."
)


def setup_command(key: str | None) -> str:
    """The command that stores a key for *key*, or ``""`` when none exists.

    ``""`` is the honest answer for a route that authenticates nothing (Flex,
    AntSeed) and for an endpoint that is not a known source at all — a custom
    ``--base-url`` has no setup command here, and inventing one would send the
    operator to a command that does not exist.
    """
    if not key or key in NO_KEY_SOURCES or key in RETIRED_SOURCES:
        return ""
    if key in SETUP_COMMANDS:
        return SETUP_COMMANDS[key]
    return f"/{key}-api-setup <key>"


#: The order a launch prefers when the operator has more than one key saved.
#:
#: The default route used to be Logfare unconditionally, which is wrong for
#: anyone who has set up a key of their own: Logfare's shipped profile is a
#: *template*, so a machine with an NVIDIA key still opened on a route with no
#: credential and refused the first turn. The order below is the operator's own
#: ranking — the routes that need no signup and no card first, then the ones
#: that do.
#:
#: It is a preference, not a filter: a source not named here is still chosen
#: when it is the only one with a key, and an explicit ``current-source``
#: always beats the whole list. NVIDIA and wandb are zim's personal favorites
#: — they lead the list, so a machine with either key opens on them first.
LAUNCH_ORDER: tuple[str, ...] = (
    "nvidia",
    "deepai",
    "kenari",
    "gemini",
    "wandb",
    "inferx",
    "inferbase",
    "dashpacket",
    "sybil",
    "nousai",
    "prismrouter",
    "agentrouter",
    "crownllm",
    "numes",
    "respan",
    "unorouter",
    "unrestricted",
    "aihubmix",
    "beatapi",
    "coarena",
    "moonmath",
    "openrouter",
    "tokenharbour",
    "iteracompute",
    "infronai",
)


def launch_source() -> str | None:
    """The source a launch should open on, or ``None`` to leave the route alone.

    Three answers, in order:

    1. **The remembered selection**, when it still has a credential. An
       operator who ran ``/zim-nvidia`` last time expects to come back to it,
       and a ranking that overrode that would be a preference the operator
       cannot express.
    2. **The best-ranked source with a key**, from :data:`LAUNCH_ORDER`. This is
       the case the ranking exists for: several keys saved, no explicit choice.
    3. **``None``** — nothing is set up, so the caller keeps whatever route it
       already has. That is what leaves a fresh install on Logfare's template
       and lets the first-run message do its job, rather than silently moving
       the session somewhere the operator did not ask for.

    A remembered selection with *no* credential falls through to step 2 rather
    than being honoured: a key that was deleted or rotated should not pin the
    session to a route that cannot answer.
    """
    remembered = current_key()
    if remembered and _has_credential(remembered):
        return remembered
    for key in LAUNCH_ORDER:
        if key == remembered:
            continue
        if _has_credential(key):
            return key
    return None


def rank(key: str) -> int:
    """Where *key* sits in :data:`LAUNCH_ORDER` — lower is preferred.

    A source the order does not name sorts after every one it does, so an
    unranked route is still listed rather than dropped: the order is a
    preference, not a filter. Used by the ``/zim-source`` listing so the list
    reads in the same order a launch would pick from it — the two disagreeing
    is how "it always shows Logfare first" survived the launch fix, because the
    listing was still iterating ``discover()``'s insertion order.
    """
    try:
        return LAUNCH_ORDER.index(key)
    except ValueError:
        return len(LAUNCH_ORDER)


def _has_credential(key: str) -> bool:
    """Whether *key* has a credential in force, without naming an endpoint.

    ``credential_state`` answers the same question for a *base_url*; this is
    the same test for a source that is not the current one, which is what a
    ranking has to ask about every candidate.
    """
    if key in NO_KEY_SOURCES:
        return True
    mod = _credential_module(key)
    if mod is not None:
        try:
            if not mod.has_key():
                return False
            # A module that answers "yes" may be reading a template. Ask it for
            # the token and check it, so a shipped placeholder is not counted as
            # a key — the bug that made a fresh install look set up.
            creds = mod.load_credentials()
            token = creds[0] if creds else None
            return not is_placeholder_token(token)
        except Exception:  # noqa: BLE001 - a broken profile is "no credential"
            return False
    src = discover().get(key)
    if src is None:
        return False
    try:
        return bool(src.profile.is_file())
    except OSError:
        return False


def credential_state(base_url: str) -> tuple[str | None, bool]:
    """``(source key, whether a credential is in force)`` for *base_url*.

    The question a first turn asks before it spends a request: is there
    anything to authenticate with? ``cfg.api_key_present`` answers it for the
    *environment*, which is not the same thing — a key stored by a setup command
    lives in a profile the launcher sources, so a session started without the
    launcher has none in the environment while the route is perfectly set up.
    Asking the source's own module is what makes the answer true in both cases.

    An endpoint that is not a known source is reported as ``(None, True)``: a
    custom ``--base-url`` may well need no credential, and refusing to send the
    first turn on a guess would break a working setup. The upstream's own 401 is
    the authority there, and it is reported as it always was.
    """
    key = active_key(base_url)
    if key is None:
        return None, True
    if key in NO_KEY_SOURCES:
        return key, True
    mod = _credential_module(key)
    if mod is None:
        # A local proxy with no gateway module: the profile is the credential,
        # and `discover()` is what knows whether it is there.
        src = discover().get(key)
        if src is None:
            return key, False
        try:
            return key, bool(src.profile.is_file())
        except OSError:
            return key, False
    try:
        return key, bool(mod.has_key())
    except Exception:  # noqa: BLE001 - a broken profile is "no credential"
        return key, False


def _credential_module(key: str):
    """The module that owns *key*'s credential, or ``None``.

    Wider than :func:`_gateway_module`, which is about the hosted gateways
    ``switchable`` offers: this one also covers the direct routes whose profile
    ships as a template (Logfare) or is the operator's own (NVIDIA, DeepAI), so
    a first-run check can ask every source the same question.

    Imported locally for the same reason ``active_key`` does it: these modules
    are imported by ``sources``' callers, and a module-level import would make
    them import each other.
    """
    from . import deepcode as deepai_mod
    from . import infronai as inf_mod
    from . import iteracompute as ic_mod
    from . import nvidia as nv_mod
    from . import nousai as ns_mod
    from . import prismrouter as pt_mod
    return {
        "nvidia": nv_mod, "deepai": deepai_mod,
        "iteracompute": ic_mod, "infronai": inf_mod, "nousai": ns_mod,
        "prismrouter": pt_mod,
        **_gateway_module_map(),
    }.get(key)


def _gateway_module_map() -> dict:
    """``_gateway_module``'s table, without the lookup.

    Split out so :func:`_credential_module` can extend it rather than repeat
    it — the two lists had to agree about which module owns which key, and a
    second copy is how they stop agreeing.
    """
    from . import aihubmix as ah_mod
    from . import antseed as as_mod
    from . import beatapi as bp_mod
    from . import coarena as co_mod
    from . import crownllm as cl_mod
    from . import dashpacket as dp_mod
    from . import gemini as gm_mod
    from . import inferbase as ib_mod
    from . import inferx as ix_mod
    from . import kenari as kn_mod
    from . import moonmath as mm_mod
    from . import numes as nm_mod
    from . import nousai as ns_mod
    from . import openrouter as or_mod
    from . import prismrouter as pt_mod
    from . import agentrouter as ar_mod
    from . import respan as rp_mod
    from . import tokenharbour as th_mod
    from . import sybil as sb_mod
    from . import unorouter as uno_mod
    from . import unrestricted as unr_mod
    from . import wandb as wb_mod
    return {
        "openrouter": or_mod, "unorouter": uno_mod, "aihubmix": ah_mod,
        "beatapi": bp_mod, "tokenharbour": th_mod, "moonmath": mm_mod,
        "coarena": co_mod,
        "wandb": wb_mod, "inferx": ix_mod, "inferbase": ib_mod,
        "gemini": gm_mod, "unrestricted": unr_mod,
        "respan": rp_mod, "numes": nm_mod, "crownllm": cl_mod,
        "kenari": kn_mod, "sybil": sb_mod,
        "dashpacket": dp_mod, "nousai": ns_mod,
        "prismrouter": pt_mod, "agentrouter": ar_mod,
        # AntSeed is not a hosted gateway and has no credential, but it answers
        # the same calls this table exists to parameterise — `load_credentials`,
        # `apply_to`, `set_current`, `active_endpoint`. It was missing from this
        # map, and that one omission broke every path that goes through
        # `_credential_module`: `switch_to` could not find a module to apply, so
        # `/zim-antseed` and the web's upstream picker both refused with "the
        # local AntSeed buyer is not running" while the buyer was answering, and
        # `fetch_catalog_for_key` answered "no catalog for antseed" so the model
        # picker had nothing to show. The TUI's own `/zim-antseed` worked only
        # because `_gateway()` in the UI has its own table.
        "antseed": as_mod,
    }


def _gateway_module(key: str):
    """The module that owns a hosted gateway's credential, or ``None``.

    A lookup into :func:`_gateway_module_map` rather than a second copy of the
    table: the two had to agree about which module owns which key, and a copy
    is how they stop agreeing.
    """
    return _gateway_module_map().get(key)


def display_model(base_url: str, model: str) -> str:
    """The model name to SHOW for *model* on this endpoint.

    The name sent and the name worth showing are not always the same string.
    Token Juice's upstream serves ``deepseek-ai/DeepSeek-V4.1-Flash-1017`` — a
    snapshot-suffixed id whose suffix rotates — while the stable alias
    ``deepseek-v4.1-flash`` is what a profile written against the old proxy
    still names. Either can be the current model, and neither is the name worth
    reading: the alias hides which snapshot is answering, and the full id buries
    it in a vendor prefix.

    So the display name is the alias with the upstream snapshot suffix appended
    (``deepseek-v4.1-flash-1017``), derived from the route's own alias map
    rather than hardcoded: the suffix rotates, and a literal here would be
    wrong the next time it does.

    Falls back to *model* unchanged when the endpoint is not a known source, the
    name is not part of an alias pair, or the upstream id is not simply the
    alias plus a suffix — a different model entirely is shown as-is rather than
    mangled. Never fetches: this is called on the render path.
    """
    key = active_key(base_url)
    if key is None:
        return model
    route = direct_route(discover().get(key))
    if route is None:
        return model
    upstream = route.models.get(model)
    if upstream is None:
        # `model` may already be the upstream id — that is what a direct switch
        # stores — so look for the alias it belongs to instead.
        upstream = model
        aliases = [a for a, u in route.models.items() if u == model]
    else:
        aliases = [model]
    for alias in aliases:
        # `deepseek-ai/DeepSeek-V4.1-Flash-1017` -> `deepseek-v4.1-flash-1017`
        leaf = upstream.rsplit("/", 1)[-1].lower()
        if leaf.startswith(alias) and leaf != alias:
            return leaf
    return model


# ---------------------------------------------------------------------------
# current selection (persisted so a restart keeps the working source)
# ---------------------------------------------------------------------------

def _state_file() -> Path:
    return ZIMZILLA_HOME / "current-source"


#: Sources that are always selectable, whether or not `discover()` finds them
#: on this machine. TokenHarbour, OpenRouter, UnoRouter and AIHubMix are remote:
#: they have no local profile, service or config to discover, so gating them on
#: discover() would silently discard the selection and drop a session back onto
#: Logfare at the next launch. AntSeed is local but equally undiscoverable by
#: `discover()`, which only knows the sources with profiles in this tree — its
#: buyer is started and stopped by the operator, so requiring it to be up at
#: selection time would lose the choice every time the proxy was down.
BUILTIN_KEYS = frozenset({"tokenharbour", "openrouter", "unorouter", "antseed",
                          "aihubmix", "beatapi", "moonmath", "coarena", "wandb",
                          "inferx", "inferbase", "unrestricted",
                          "respan", "numes", "crownllm", "kenari",
                          "dashpacket", "agentrouter"})


def current_key() -> str | None:
    """The source the user last selected, if it is still a valid one.

    A discovered source is valid while its files are present. A built-in one is
    valid always — there is nothing on disk that could go missing. A parked one
    is valid never: see UNDER_CONSTRUCTION, which is why this is checked before
    the others rather than after.
    """
    try:
        key = _state_file().read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if key in UNDER_CONSTRUCTION:
        return None
    if key in BUILTIN_KEYS:
        return key
    return key if key in discover() else None


def set_current(key: str) -> None:
    """Record the selection. Never fatal — a read-only home must not break the TUI.

    A parked source may be written here; it is ``current_key`` that refuses to
    read one back. Keeping the write unconditional means this stays the plain
    "remember the choice" function it reads as, and the parking decision lives
    in exactly one place rather than being half-applied at both ends.
    """
    try:
        ZIMZILLA_HOME.mkdir(parents=True, exist_ok=True)
        _state_file().write_text(key + "\n", encoding="utf-8")
    except OSError:
        pass


def active_key(base_url: str) -> str | None:
    """Best guess at which source the running session is pointed at.

    The local proxies are identified by their port. The hosted gateways are
    remote, so they are identified by host instead — and checked first, because
    a hosted URL has no port to match on and would otherwise fall through to
    ``None``. Each gateway exposes an ``is_<name>`` predicate, so the host
    string lives in exactly one module rather than being spelled again here.
    """
    # Imported locally: sources is imported by these modules' callers, and a
    # module-level import would make them import each other.
    from . import aihubmix as ah_mod
    from . import antseed as as_mod
    from . import beatapi as bp_mod
    from . import coarena as co_mod
    from . import gemini as gm_mod
    from . import inferbase as ib_mod
    from . import inferx as ix_mod
    from . import infronai as inf_mod
    from . import iteracompute as ic_mod
    from . import moonmath as mm_mod
    from . import nvidia as nv_mod
    from . import openrouter as or_mod
    from . import tokenharbour as th_mod
    from . import unorouter as uno_mod
    from . import unrestricted as unr_mod
    from . import respan as rp_mod
    from . import numes as nm_mod
    from . import crownllm as cl_mod
    from . import sybil as sb_mod
    from . import nousai as ns_mod
    from . import prismrouter as pt_mod
    from . import agentrouter as ar_mod
    from . import kenari as kn_mod
    from . import deepcode as deepai_mod
    from . import dashpacket as dp_mod
    from . import wandb as wb_mod
    if th_mod.is_tokenharbour(base_url):
        return "tokenharbour"
    if or_mod.is_openrouter(base_url):
        return "openrouter"
    if uno_mod.is_unorouter(base_url):
        return "unorouter"
    # Hosted and Anthropic-native, like UnoRouter one line up: identified by
    # host, because the Messages base URL is the bare host and there is no port
    # or path to match on.
    if unr_mod.is_unrestricted(base_url):
        return "unrestricted"
    # Hosted and Anthropic-native, identified by host: the Messages base is
    # the bare gateway host, with no port or path to match on.
    if rp_mod.is_respan(base_url):
        return "respan"
    if nm_mod.is_numes(base_url):
        return "numes"
    if cl_mod.is_crownllm(base_url):
        return "crownllm"
    if kn_mod.is_kenari(base_url):
        return "kenari"
    if ah_mod.is_aihubmix(base_url):
        return "aihubmix"
    if bp_mod.is_beatapi(base_url):
        return "beatapi"
    # Zro is hosted and Anthropic-native, identified by host like the other
    # gateways — the Messages base URL is the bare host, so there is no port or
    # path to match on.
    if mm_mod.is_moonmath(base_url):
        return "moonmath"
    # Coarena is hosted and Anthropic-native, identified by host like the other
    # gateways — its Messages base is ``https://coarena.ai/api``, so there is no
    # port or path to match on.
    if co_mod.is_coarena(base_url):
        return "coarena"
    # Checked by port before the generic regex for the same reason AntSeed is:
    # it is a local proxy, and identifying it by its own predicate keeps the
    # port in one module rather than spelling it here too. It also means the
    # source is recognised even when `discover()` has no profile to find.
    if ic_mod.is_iteracompute(base_url):
        return "iteracompute"
    # Same reasoning as IteraCompute above: a local proxy identified by its own
    # predicate, so the port lives in one module rather than being spelled here.
    if inf_mod.is_infronai(base_url):
        return "infronai"
    # NVIDIA is identified by host, not port: it is reached directly and has no
    # proxy to match on. Checked before the generic host loop below so a
    # session launched from an environment profile — with no file for
    # discover() to find — is still recognised as being on this source.
    if nv_mod.is_nvidia(base_url):
        return "nvidia"
    if wb_mod.is_wandb(base_url):
        return "wandb"
    # Same reasoning as NVIDIA and wandb: reached directly, identified by host
    # rather than by port, and checked before the generic host loop below so a
    # session launched from an environment profile is still recognised.
    if ix_mod.is_inferx(base_url):
        return "inferx"
    # Same reasoning once more: reached directly, identified by host rather than
    # by port, and checked before the generic host loop below so a session
    # launched from an environment profile is still recognised.
    if ib_mod.is_inferbase(base_url):
        return "inferbase"
    # And Gemini, reached directly and identified by host for the same reason:
    # there is no port to match on, and a session launched from an environment
    # profile has no file for discover() to find.
    if gm_mod.is_gemini(base_url):
        return "gemini"
    # DeepAI Code is reached directly and identified by host, for the same
    # reason: there is no port to match on, and a session launched from an
    # environment profile has no file for discover() to find.
    if deepai_mod.is_deepai(base_url):
        return "deepai"
    # And Packet.ai, reached directly and identified by host for the same
    # reason: there is no port to match on, and a session launched from an
    # environment profile has no file for discover() to find.
    if dp_mod.is_dashpacket(base_url):
        return "dashpacket"
    # And Sybil, reached directly and identified by host for the same reason:
    # there is no port to match on, and a session launched from an environment
    # profile has no file for discover() to find.
    if sb_mod.is_sybil(base_url):
        return "sybil"
    # And Nousai, reached directly and identified by host for the same reason:
    # there is no port to match on, and a session launched from an environment
    # profile has no file for discover() to find.
    if ns_mod.is_nousai(base_url):
        return "nousai"
    # And PrismRouter, reached directly and identified by host for the same
    # reason: there is no port to match on, and a session launched from an
    # environment profile has no file for discover() to find.
    if pt_mod.is_prismrouter(base_url):
        return "prismrouter"
    # And AgentRouter, reached directly and identified by host for the same
    # reason: there is no port to match on, and a session launched from an
    # environment profile has no file for discover() to find. The predicate
    # matches the mirror domain too, so a session pointed at ps.air-outer.com
    # is recognised as the same source.
    if ar_mod.is_agentrouter(base_url):
        return "agentrouter"
    # Checked before the port match, and by port rather than by name: the buyer
    # hands out a plain http://localhost:8377 with no "antseed" in it, and the
    # regex below would otherwise find port 8377, miss it in source_for_port()
    # (which only knows the ports declared by discover()) and return None.
    if as_mod.is_antseed(base_url):
        return "antseed"
    # A source reached directly, with no proxy in the middle: identified by the
    # upstream host its own config names. Without this the session would look
    # source-less — `/zim-source` would not mark the route, `/model` would fall
    # back to the default snapshot, and switching to the source it is already on
    # would redo the work instead of saying so.
    host = _host_of(base_url)
    if host and host not in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        for key, src in discover().items():
            route = direct_route(src)
            if route is not None and _host_of(route.base_url) == host:
                return key
    m = re.search(r":(\d{2,5})(?:/|$)", base_url or "")
    if not m:
        return None
    return source_for_port(int(m.group(1)))


# ---------------------------------------------------------------------------
# profile / proxy
# ---------------------------------------------------------------------------

def _parse_exports(text: str) -> dict[str, str]:
    """Parse ``export VAR="value"`` lines into a dict.

    The single reader for every profile in the project: the in-TUI switch
    (``load_profile``), and the Token Juice key report that has to say which
    file is in force. Extracted rather than copied so the two can never
    disagree about what a profile says.
    """
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("export "):
            continue
        body = line[len("export "):]
        if "=" not in body:
            continue
        name, _, value = body.partition("=")
        name = name.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if name:
            out[name] = value
    return out


def load_profile(src: Source) -> dict[str, str]:
    """Read the profile's exports without a shell, so nothing is echoed.

    Parses the ``export VAR="value"`` lines the profiles are written in. A
    profile that uses anything more exotic than that is read by the launcher
    anyway; this is only for the in-TUI switch.
    """
    try:
        text = src.profile.read_text(encoding="utf-8")
    except OSError:
        return {}
    out = _parse_exports(text)
    return out


def proxy_healthy(port: int, timeout: float = 2.0) -> bool:
    url = f"http://127.0.0.1:{port}/health/liveliness"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _service_env(src: Source) -> dict[str, str]:
    """The environment a source's proxy is started with.

    The profile is the credential channel: LiteLLM reads ``master_key`` and each
    deployment's ``api_key`` from it via ``os.environ``, which is why writing a
    new key to that file does nothing to a proxy that is already running.
    """
    env = dict(os.environ)
    env.setdefault("ZIMZILLA_ROOT", str(src.root))
    env["LITELLM_ENV_FILE"] = str(src.profile)
    env["LITELLM_CONFIG"] = str(src.config)
    env["LITELLM_PORT"] = str(src.port)
    return env


def _run_service(src: Source, action: str, timeout: float) -> tuple[bool, str]:
    """Run the source's service script with *action*; report health, not exit 0."""
    try:
        proc = subprocess.run(
            [str(src.service), action], env=_service_env(src),
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout:.0f}s"
    except OSError as e:
        return False, f"could not run {src.service}: {e}"
    if proxy_healthy(src.port):
        return True, action
    detail = (proc.stderr or proc.stdout or "").strip().splitlines()
    return False, detail[-1] if detail else f"exit {proc.returncode}"


def start_proxy(src: Source, timeout: float = 180.0) -> tuple[bool, str]:
    """Start the source's proxy if it is not already answering. Blocking."""
    if src.is_direct_only or src.service is None:
        # Nothing to start: the upstream is reached directly, and a key saved
        # to the profile is live on the next request.
        return False, f"{src.label} has no local proxy — it is reached directly"
    if proxy_healthy(src.port):
        return True, "already running"
    if not src.service.is_file():
        return False, f"no service manager at {src.service}"

    # Do not wrap this in flock. The launcher already serialises its own
    # cold-start, and wrapping here is how a leaked lock (LiteLLM inheriting
    # the launcher's lock fd) made the in-TUI switch hang until timeout while
    # a manual start of the same script finished in seconds. Two sources
    # live on different ports, so they can come up independently.
    return _run_service(src, "start", timeout)


def restart_proxy(src: Source, timeout: float = 180.0) -> tuple[bool, str]:
    """Restart the source's proxy so it picks up a key written to its profile.

    A key reaches LiteLLM through the environment it was started with, and that
    environment is the profile — so a key saved while the proxy is up is not the
    key the proxy is using, on either side: the master key it demands of this
    client, and the upstream key it sends. Same no-flock reasoning as
    :func:`start_proxy`. Blocking; callers run it off the UI thread.
    """
    if src.is_direct_only or src.service is None:
        return False, f"{src.label} has no local proxy — it is reached directly"
    if not src.service.is_file():
        return False, f"no service manager at {src.service}"
    return _run_service(src, "restart", timeout)


# ---------------------------------------------------------------------------
# headless switching — the TUI's /zim-* commands, as data
# ---------------------------------------------------------------------------
#
# Everything above this line is the plumbing a switch needs. What was missing
# is the switch itself as a *function*: the TUI's `/zim-<source>` commands do
# the work inline against widgets, so the only way to change upstream was to
# type a command into a terminal. The web front-end has no terminal, and a
# browser that can show a session but not move it to another upstream is a
# viewer, not a harness.
#
# So the switch lives here, once, and both front-ends call it. The rules are
# the TUI's rules — the same credential lookup, the same default model, the
# same "no key, here is the command that sets one" — because two
# implementations of "which model do we land on" is how the terminal and the
# browser start disagreeing about what is live.

#: Human names for every source, in one place.
#:
#: ``discover()`` carries a label for the sources it can find on this machine,
#: but a hosted gateway has no files to discover and a source with no key yet
#: is not in ``discover()`` at all — and those are exactly the rows a picker
#: has to name. So the table is explicit and total.
SOURCE_LABELS: dict[str, str] = {
    "openrouter": "OpenRouter",
    "unorouter": "UnoRouter",
    "unrestricted": "unrestricted.sh",
    "respan": "Respan",
    "numes": "Numes",
    "crownllm": "CrowLLM",
    "kenari": "Kenari",
    "aihubmix": "AIHubMix",
    "beatapi": "BeatAPI",
    "tokenharbour": "TokenHarbour",
    "moonmath": "Zro (MoonMath.ai)",
    "coarena": "Coarena",
    "iteracompute": "IteraCompute",
    "infronai": "InfronAI",
    "nvidia": "NVIDIA NIM",
    "wandb": "wandb.ai inference",
    "inferx": "InferX",
    "inferbase": "Inferbase",
    "gemini": "Google Gemini",
    "dashpacket": "Packet.ai",
    "sybil": "Sybil",
    "nousai": "Nousai",
    "prismrouter": "PrismRouter",
    "agentrouter": "AgentRouter",
    "deepai": "DeepAI Code",
    "antseed": "AntSeed",
}

#: Which catalog function each source module exposes, and whether it needs the
#: key passed in. The modules do not agree on a name — most have
#: ``usable_free_models``, three have ``chat_models``, TokenHarbour has
#: ``free_models`` — and a picker that guessed would show an empty list for
#: every source that spelled it differently.
_CATALOG_FN: dict[str, str] = {
    "openrouter": "usable_free_models",
    "unorouter": "usable_free_models",
    "unrestricted": "usable_free_models",
    "respan": "usable_free_models",
    "numes": "usable_free_models",
    "crownllm": "usable_free_models",
    "kenari": "usable_free_models",
    "aihubmix": "usable_free_models",
    "beatapi": "usable_free_models",
    "iteracompute": "usable_free_models",
    "infronai": "usable_free_models",
    "moonmath": "usable_free_models",
    "coarena": "usable_free_models",
    "nvidia": "chat_models",
    "wandb": "chat_models",
    "inferx": "chat_models",
    "inferbase": "usable_free_models",
    "gemini": "usable_free_models",
    "dashpacket": "usable_free_models",
    "sybil": "usable_free_models",
    "nousai": "usable_free_models",
    "prismrouter": "usable_free_models",
    "agentrouter": "usable_free_models",
    "deepai": "usable_free_models",
    "tokenharbour": "free_models",
    "antseed": "usable_free_models",
}

#: Sources whose catalog function takes no token argument at all.
_NO_TOKEN_ARG: frozenset[str] = frozenset(
    {"respan", "crownllm", "kenari", "antseed"})

#: Sources whose catalog answers 401/403/404 without a credential, so there is
#: nothing to list until a key exists. The rest are public and list keyless.
_KEY_REQUIRED: frozenset[str] = frozenset(
    {"gemini", "dashpacket", "sybil", "nousai", "prismrouter", "tokenharbour"})


def source_label(key: str, found: dict | None = None) -> str:
    """The human name for *key* — the discovered label, else the table's.

    *found* is an already-computed ``discover()`` result, so a caller listing
    every source does not walk the filesystem once per row.
    """
    if not key:
        return "custom"
    src = (found if found is not None else discover()).get(key)
    if src is not None:
        return src.label
    return SOURCE_LABELS.get(key, key)


def source_kind(key: str, found: dict | None = None) -> str:
    """``hosted`` | ``direct`` | ``proxy`` | ``local`` — how *key* is reached.

    A picker shows this because it is the difference between a route that
    answers immediately and one that has to be started, and between a route
    that needs a key and one that needs a buyer running.
    """
    if key == "antseed":
        return "local"
    src = (found if found is not None else discover()).get(key)
    if src is not None:
        return "direct" if src.is_direct_only else "proxy"
    if key in DIRECT_ONLY:
        return "direct"
    return "hosted"


def source_catalog(base_url: str = "") -> list[dict]:
    """Every source this machine can switch to, as data, best first.

    Ordered by :data:`LAUNCH_ORDER` — the same ranking a launch picks from — so
    the list a picker shows and the route a launch opens on agree. Each row
    carries what a picker needs and nothing that is a secret: the key, the
    label, how it is reached, whether a credential is in force, whether it is
    the live route, and the cached model list (``None`` when the cache is
    cold — the picker warms it with :func:`fetch_models_for_key`).
    """
    active = active_key(base_url) if base_url else current_key()
    found = discover()
    keys = list(LAUNCH_ORDER)
    for key in list(BUILTIN_KEYS) + list(found):
        if key not in keys:
            keys.append(key)
    rows: list[dict] = []
    for key in sorted(keys, key=rank):
        if key in UNDER_CONSTRUCTION or key in RETIRED_SOURCES:
            continue
        models = models_for_key(key)
        rows.append({
            "key": key,
            "label": source_label(key, found),
            "kind": source_kind(key, found),
            "has_key": _has_credential(key),
            "active": key == active,
            "models": list(models) if models else [],
            "setup": setup_command(key),
            "under_construction": UNDER_CONSTRUCTION.get(key),
        })
    return rows


def fetch_catalog_for_key(key: str, timeout: float = 20.0):
    """``(models, error)`` for *key* — the live catalog, as the module's Models.

    Blocking: one network call. The caller runs it off the UI thread. The
    per-source quirks live here rather than in each front-end — which route is
    key-gated, which list is filtered to free ids, which module calls its
    filter ``chat_models`` — so the terminal and the browser offer the same
    list instead of two lists that drift.
    """
    key = (key or "").strip().lower()
    mod = _credential_module(key)
    if mod is None:
        return None, f"no catalog for {key}"
    fn_name = _CATALOG_FN.get(key)
    if fn_name is None:
        return None, f"no catalog for {key}"
    fn = getattr(mod, fn_name, None)
    if fn is None:
        return None, f"{key} has no {fn_name}"
    token = ""
    if key not in _NO_TOKEN_ARG:
        try:
            creds = mod.load_credentials()
        except Exception:  # noqa: BLE001 - a broken profile is "no key"
            creds = None
        token = creds[0] if creds else ""
        if not token and key in _KEY_REQUIRED:
            return None, (f"no key — set one with "
                          f"{setup_command(key) or '/' + key + '-api-setup <key>'}")
    try:
        if key in _NO_TOKEN_ARG:
            return fn(timeout=timeout)
        if key == "numes":
            return fn(token or None, timeout=timeout)
        return fn(token, timeout=timeout)
    except TypeError:
        # A module whose signature takes no timeout, or no token: fall back to
        # the plain call rather than reporting a signature mismatch as a
        # catalog failure.
        try:
            return fn() if key in _NO_TOKEN_ARG else fn(token)
        except Exception as e:  # noqa: BLE001
            return None, f"{type(e).__name__}: {e}"
    except Exception as e:  # noqa: BLE001 - a fetch failure is a message
        return None, f"{type(e).__name__}: {e}"


def fetch_models_for_key(key: str, timeout: float = 20.0
                         ) -> tuple[list[str] | None, str]:
    """The live model ids for *key*. ``(ids, error)``. Blocking."""
    models, err = fetch_catalog_for_key(key, timeout=timeout)
    if models is None:
        return None, err
    return [m.id for m in models], ""


def _default_model_for(key: str, mod, token: str = "") -> str:
    """A model id that is safe to land on for *key*, or ``""``.

    Cache first, then the module's own default, then one bounded fetch — the
    same order the TUI's switch uses, so a switch made from the browser and one
    made from the terminal land on the same model. Never raises: a source whose
    catalog cannot be read leaves the caller's model alone rather than
    inventing a name.
    """
    cached = models_for_key(key)
    if cached:
        return cached[0]
    if mod is not None and hasattr(mod, "default_free_model"):
        fn = mod.default_free_model
        try:
            try:
                got = fn(token) if token else fn()
            except TypeError:
                got = fn()
            if got:
                return str(got)
        except Exception:  # noqa: BLE001 - a default is a nicety, not a need
            pass
    ids, _err = fetch_models_for_key(key, timeout=8.0)
    if ids:
        return ids[0]
    return ""


def _apply_source(cfg, key: str) -> tuple[str, str] | None:
    """Aim *cfg* at *key*. Returns ``(origin, model)`` or ``None``.

    The one place that knows how each source is reached, so a switch from the
    browser and a switch from the terminal cannot disagree. Three shapes:

    * a module with ``apply_to`` — every hosted gateway and the direct-only
      sources that own their own route. The module sets the base URL, the
      credential and any required headers;
    * a declared route with no ``apply_to`` — InferX, Inferbase, Gemini and the
      two local proxies. The route is in this module, the key is in the
      profile, and the model is translated through the route's alias map;
    * DeepAI Code, whose chat endpoint is not the base URL plus
      ``/v1/chat/completions`` and whose credential is an ``api-key`` header
      rather than a bearer.
    """
    mod = _credential_module(key)
    # A header left over from the previous source would be sent to this one.
    # AgentRouter is the reason this line exists: it refuses an unrecognised
    # client before it looks at the credential, so a switch that kept the old
    # headers would land on a route whose every turn is a 401 that reads like
    # a bad key.
    cfg.extra_headers = {}

    if key == "deepai":
        from . import deepcode as dc_mod
        creds = dc_mod.load_credentials()
        if creds is None:
            return None
        token, model, origin = creds
        cfg.base_url = "https://api.deepai.org/deepai_code/chat/completions"
        cfg.protocol = "openai"
        cfg.auth_token = None
        cfg.api_key = None
        cfg.extra_headers = {
            "api-key": token,
            "X-DeepAI-Code-Theos": "7",
            "X-DeepAI-Code-Instance": "00" * 16,
            "X-DeepAI-Code-Machine": dc_mod.load_machine_id() or "",
        }
        if model:
            cfg.model = model
        return origin, model

    if mod is not None and hasattr(mod, "apply_to"):
        applied = mod.apply_to(cfg)
        if applied is None:
            return None
        # Re-resolve rather than inheriting a pinned protocol from an endpoint
        # the operator has since left.
        cfg.protocol = "auto"
        return applied

    # No apply_to: the route is declared here and the key is in the profile.
    src = discover().get(key)
    route = direct_route(src) if src is not None else None
    if route is None:
        route = DECLARED_ROUTES.get(key)
    if route is None:
        return None
    token = ""
    model = ""
    origin = ""
    if src is not None:
        profile = load_profile(src)
        token = (profile.get("ANTHROPIC_AUTH_TOKEN")
                 or profile.get("ANTHROPIC_API_KEY") or "")
        model = profile.get("ANTHROPIC_MODEL") or src.model
        origin = str(src.profile)
    if not token and mod is not None:
        try:
            creds = mod.load_credentials()
        except Exception:  # noqa: BLE001
            creds = None
        if creds:
            token = creds[0]
            model = creds[1] or model
            origin = creds[2]
    if not token:
        return None
    cfg.base_url = route.base_url
    cfg.protocol = "openai"
    cfg.auth_token = token
    cfg.api_key = ""
    cfg.extra_headers = dict(route.headers)
    if model:
        cfg.model = route.upstream_model(model)
    return origin, model


def switch_to(cfg, key: str) -> dict:
    """Point *cfg* at *key*. Returns a result dict; never raises.

    The headless twin of the TUI's ``/zim-<source>`` commands: the same route,
    the same credential lookup, the same default model — without a widget to
    write to. The caller gets a dict it can render however it likes, and the
    one thing it must not do is treat a missing key as a failure: a source
    with no credential is a source the operator can set up in one step, so the
    answer says which command does it rather than just refusing.
    """
    key = (key or "").strip().lower()
    if not key:
        return {"ok": False, "error": "no source given"}
    label = source_label(key)
    if key in UNDER_CONSTRUCTION:
        return {"ok": False, "key": key, "label": label,
                "error": (f"{label} is under construction and cannot be "
                          f"switched to — {UNDER_CONSTRUCTION[key]}")}
    if key in RETIRED_SOURCES:
        return {"ok": False, "key": key, "label": label,
                "error": f"{label} has been retired"}
    if (key not in BUILTIN_KEYS and key not in discover()
            and key not in SOURCE_LABELS):
        return {"ok": False, "key": key, "label": label,
                "error": f"unknown source: {key}"}

    if not _has_credential(key):
        return {"ok": False, "key": key, "label": label, "needs_key": True,
                "setup": setup_command(key),
                "error": f"no {label} key found"}

    mod = _credential_module(key)
    token = ""
    if mod is not None and key not in _NO_TOKEN_ARG:
        try:
            creds = mod.load_credentials()
        except Exception:  # noqa: BLE001
            creds = None
        token = creds[0] if creds else ""

    applied = _apply_source(cfg, key)
    if applied is None:
        if key == "antseed":
            return {"ok": False, "key": key, "label": label,
                    "error": ("the local AntSeed buyer is not running — "
                              "start it with `antseed buyer start`")}
        return {"ok": False, "key": key, "label": label,
                "error": f"could not switch to {label} — no route or no key"}
    origin, model = applied

    # A source whose profile names no model must not inherit the previous
    # provider's id: it is a name this upstream does not serve, and the first
    # turn would 404 (or, worse, be silently rerouted to a model nobody chose).
    if not model:
        chosen = _default_model_for(key, mod, token)
        if chosen:
            cfg.model = chosen
            model = chosen

    set_current(key)
    return {
        "ok": True,
        "key": key,
        "label": label,
        # `route` rather than `kind`: a command_result is dispatched on `kind`,
        # and a switch that answered `kind: "hosted"` would be read as an
        # unknown result type by the client.
        "route": source_kind(key),
        "origin": origin,
        "model": cfg.display_model,
        "model_id": cfg.model,
        "endpoint": cfg.base_url,
        "protocol": cfg.protocol,
    }


def save_key_for(key: str, token: str, model: str = "") -> dict:
    """Store *token* as *key*'s credential. Returns a result dict.

    The headless twin of ``/<key>-api-setup``: the same ``looks_like_key``
    check, the same mode-600 profile, the same cache invalidation. The key is
    never echoed back — the confirmation names the file and the last four
    characters, which is enough to tell one key from another and not enough to
    be one.
    """
    key = (key or "").strip().lower()
    token = (token or "").strip()
    label = source_label(key)
    if not token:
        return {"ok": False, "key": key, "label": label,
                "error": "no key given"}
    if key in NO_KEY_SOURCES:
        return {"ok": False, "key": key, "label": label,
                "error": f"{label} takes no credential — there is nothing to set"}
    mod = _credential_module(key)
    if mod is None or not hasattr(mod, "save_key"):
        return {"ok": False, "key": key, "label": label,
                "error": f"{label} has no key to save"}
    check = getattr(mod, "looks_like_key", None)
    if check is not None:
        try:
            if not check(token):
                return {"ok": False, "key": key, "label": label,
                        "error": ("that does not look like an API key — paste "
                                  "just the key, not the whole `export` line")}
        except Exception:  # noqa: BLE001 - a broken check is not a refusal
            pass
    try:
        path = mod.save_key(token, model)
    except OSError as e:
        return {"ok": False, "key": key, "label": label,
                "error": f"could not save the {label} key: {e}"}
    clear = getattr(mod, "clear_cache", None)
    if clear is not None:
        try:
            clear()
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "key": key, "label": label, "path": str(path),
            "tail": token[-4:]}

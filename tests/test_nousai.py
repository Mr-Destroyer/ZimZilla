"""Regression suite for the Nousai source.

Run:  python tests/test_nousai.py   (from an activated venv)

Protects what is particular about this provider:

* **The Models route is key-gated.** ``/api/v1/models`` answers 401 without a
  credential and 401 with a wrong one — so the probe *is* the key check, and
  ``verify_key`` makes one read-only GET that proves the key without spending a
  token. A wrong key must fail setup, not reach the first turn.
* **Free is the only tier.** The catalog publishes no price; ids ending in
  ``-free`` are free (unlocked by a Discord check-in every 6 hours), everything
  else is metered and not offered. ``price_for`` returns ``(0.0, 0.0)`` for
  free ids and ``None`` for metered ones — even on a cold cache, so the
  estimate table never bills a free model at DEFAULT_PRICE.
* **Non-chat families are filtered by marker.** OCR/PaddleOCR/DotsOCR entries
  are not chat models and must not be offered.
* **``context_length`` is never None.** Measured ids carry their real window;
  unknown ids get DEFAULT_CONTEXT (128K), not the harness's 1M fallback.
* **The key never ships.** ``~/.zimzilla/nousai/source`` is written by
  ``/nousai-api-setup`` and nothing under ``packaging/`` contains a credential.

No test here touches the network: every fetch is served by a stub urlopen.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import sys
import tempfile
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    RESULTS.append((name, ok, extra))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {extra}")


#: Shaped like the live catalog: ``{"object": "list", "data": [...]}``, and
#: nothing else — no price, no context window, no capability flags. That
#: sparseness is the point; a fixture richer than the real payload would let a
#: test pass on data the endpoint never sends.
CATALOG = {
    "object": "list",
    "data": [
        {"id": "nous/deepseek-v4.1-flash-free", "object": "model",
         "created": 1760000000, "owned_by": "nous",
         "context_length": 262_144},
        {"id": "nous/deepseek-v4.1-flash-1214-free", "object": "model",
         "created": 1761000000, "owned_by": "nous",
         "context_length": 262_144},
        {"id": "nous/deepseek-v4.1-flash-1214-uncensored-free", "object": "model",
         "created": 1762000000, "owned_by": "nous",
         "context_length": 262_144},
        # --- non-chat families, one per marker shape ---------------------
        {"id": "nous/ocr-vision-1", "object": "model",
         "owned_by": "nous"},
        {"id": "nous/paddleocr-2", "object": "model", "owned_by": "nous"},
        {"id": "nous/dots.ocr-3", "object": "model", "owned_by": "nous"},
        # --- rows that must be dropped by the parser, not the filter -----
        "not-a-row",
        {"no_id": True},
        {"id": "   "},
    ],
}

#: Every chat-capable id, catalog order preserved.
CHAT = ["nous/deepseek-v4.1-flash-free",
        "nous/deepseek-v4.1-flash-1214-free",
        "nous/deepseek-v4.1-flash-1214-uncensored-free"]

#: The non-chat ids, each of which a marker-only filter must catch.
NON_CHAT = ["nous/ocr-vision-1", "nous/paddleocr-2", "nous/dots.ocr-3"]


class _Resp(io.BytesIO):
    """A urlopen() result: a context manager that also reports a status."""

    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _stub(payload=None, error=None):
    def _open(req, timeout=None):
        if error is not None:
            raise error
        return _Resp(json.dumps(payload if payload is not None else CATALOG).encode())
    return _open


def _capture(payload=None):
    """A stub that records the request, so the URL, method and headers can be asserted."""
    seen: dict = {}

    def _open(req, timeout=None):
        seen["url"] = req.full_url
        seen["method"] = req.get_method()
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        seen["body"] = req.data
        return _Resp(json.dumps(payload if payload is not None else CATALOG).encode())

    return seen, _open


def _http_error(code: int, body: str = "") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "u", code, "err", {}, io.BytesIO(body.encode()))


def _clean_env():
    """Context manager that hides any Nousai credential in the environment."""
    class _C:
        def __enter__(self):
            self.saved = {k: os.environ.pop(k, None) for k in
                          ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN",
                           "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL")}
            return self

        def __exit__(self, *exc):
            for k, v in self.saved.items():
                if v is not None:
                    os.environ[k] = v
            return False
    return _C()


# ---------------------------------------------------------------------------

def test_parser_drops_malformed_rows() -> None:
    from zimzilla import nousai as ns

    models = ns._parse_models(CATALOG)
    ids = [m.id for m in models]
    check("parse: every well-formed row kept", len(models) == 6, str(len(models)))
    check("parse: a bare string is dropped", "not-a-row" not in ids)
    check("parse: a row with no id is dropped", len(ids) == len(set(ids)))
    check("parse: a whitespace id is dropped", "   " not in ids)
    check("parse: owned_by is carried", models[0].owned_by == "nous",
          models[0].owned_by)
    check("parse: context_length is carried",
          models[0].context_length == 262_144, str(models[0].context_length))


def test_non_chat_families_are_filtered() -> None:
    """Marker-based, so a new OCR model needs no code change."""
    from zimzilla import nousai as ns

    by_id = {m.id: m for m in ns._parse_models(CATALOG)}
    check("chat: a text LLM is chat",
          by_id["nous/deepseek-v4.1-flash-free"].chat)
    for mid in NON_CHAT:
        check(f"chat: {mid} is not chat", not by_id[mid].chat)

    with mock.patch("urllib.request.urlopen", _stub()):
        ns.clear_cache()
        ids, err = ns.model_ids()
    check("chat: model_ids keeps exactly the chat set",
          ids is not None and ids == CHAT, str(ids))
    check("chat: model_ids reports no error", err == "", err)
    check("chat: an OCR model is not offered",
          ids is not None and "nous/ocr-vision-1" not in ids)


def test_free_is_the_only_tier() -> None:
    """The catalog publishes no price, so the suffix is the only true answer."""
    from zimzilla import nousai as ns
    from zimzilla import sources as s

    models = ns._parse_models(CATALOG)
    check("free: every chat entry is free",
          all(m.free for m in models if m.chat))
    check("price: price_for says (0, 0), not None",
          ns.price_for("nous/deepseek-v4.1-flash-free", models) == (0.0, 0.0),
          str(ns.price_for("nous/deepseek-v4.1-flash-free", models)))
    check("price: a metered id is None",
          ns.price_for("nous/deepseek-v4.1-metered", models) is None)
    check("price: an unknown id is still None",
          ns.price_for("nope", models) is None)

    with mock.patch("urllib.request.urlopen", _stub()):
        ns.clear_cache()
        ns.fetch_models("nous-sk-test-key-abcdefghijkl")
        warm = s.catalog_price_for(ns.API_BASE_URL, "nous/deepseek-v4.1-flash-free")
        # Load-bearing: the estimate table would bill this at $1.00/$3.00.
        cold_after_clear = None
        ns.clear_cache()
        cold_after_clear = s.catalog_price_for(ns.API_BASE_URL,
                                               "nous/deepseek-v4.1-flash-free")
    check("price: the registry reports a free model as free", warm == (0.0, 0.0),
          str(warm))
    check("price: and it does so on a COLD cache too", cold_after_clear == (0.0, 0.0),
          str(cold_after_clear))
    check("price: the estimate table agrees it is free",
          __import__("zimzilla.config", fromlist=["x"]).price_for(
              "nous/deepseek-v4.1-flash-free") == (0.0, 0.0))


def test_context_is_never_none() -> None:
    """Unknown ids get 128K, not the harness's 1M fallback."""
    from zimzilla import nousai as ns

    by_id = {m.id: m for m in ns._parse_models(CATALOG)}
    check("context: a measured id reports its page figure",
          by_id["nous/deepseek-v4.1-flash-free"].context_length == 262_144,
          str(by_id["nous/deepseek-v4.1-flash-free"].context_length))
    check("context: DEFAULT_CONTEXT is 128K, not 1M",
          ns.DEFAULT_CONTEXT == 131_072, str(ns.DEFAULT_CONTEXT))
    check("context: it is never None",
          all(isinstance(m.context_length, int) for m in by_id.values()))
    check("blurb: it names the tier and the window",
          "free (Discord check-in)" in by_id["nous/deepseek-v4.1-flash-free"].blurb
          and "ctx" in by_id["nous/deepseek-v4.1-flash-free"].blurb,
          by_id["nous/deepseek-v4.1-flash-free"].blurb)
    check("blurb: the window it prints is the one it plans against",
          f"{by_id['nous/deepseek-v4.1-flash-free'].context_length // 1000}k ctx"
          in by_id["nous/deepseek-v4.1-flash-free"].blurb,
          by_id["nous/deepseek-v4.1-flash-free"].blurb)


def test_catalog_requires_a_key_and_the_url_is_right() -> None:
    seen, opener = _capture()
    from zimzilla import nousai as ns

    with mock.patch("urllib.request.urlopen", opener):
        ns.clear_cache()
        models, err = ns.fetch_models("nous-sk-test-key-abcdefghijkl")

    check("catalog: a keyed fetch succeeds",
          models is not None and err == "", repr(err))
    check("catalog: the URL is the OpenAI-compatible Models endpoint",
          seen.get("url") == "https://nousai.site/api/v1/models",
          str(seen.get("url")))
    check("catalog: it is a GET", seen.get("method") == "GET")
    check("catalog: an Authorization header is sent",
          seen.get("headers", {}).get("authorization")
          == "Bearer nous-sk-test-key-abcdefghijkl",
          str(seen.get("headers")))
    check("catalog: a User-Agent is sent",
          seen.get("headers", {}).get("user-agent") == "zimzilla",
          str(seen.get("headers", {}).get("user-agent")))

    seen2, opener2 = _capture()
    with mock.patch("urllib.request.urlopen", opener2):
        ns.clear_cache()
        ns.fetch_models("nous-sk-test-key-abcdefghijkl")
    check("catalog: a supplied key is sent as a bearer token",
          seen2.get("headers", {}).get("authorization")
          == "Bearer nous-sk-test-key-abcdefghijkl", str(seen2.get("headers")))


def test_fetch_is_total() -> None:
    """A network failure is returned, never raised."""
    from zimzilla import nousai as ns

    with mock.patch("urllib.request.urlopen",
                    _stub(error=urllib.error.URLError("down"))):
        ns.clear_cache()
        models, err = ns.fetch_models("nous-sk-test-key-abcdefghijkl")
    check("fetch: a connection failure returns None and an error",
          models is None and "nousai.site" in err, repr(err))

    with mock.patch("urllib.request.urlopen", _stub(error=_http_error(401))):
        ns.clear_cache()
        models, err = ns.fetch_models("nous-sk-bad-key-abcdefghijkl")
    check("fetch: a 401 names the setup command",
          models is None and "/nousai-api-setup" in err, repr(err))

    with mock.patch("urllib.request.urlopen",
                    _stub(error=_http_error(503, "busy"))):
        ns.clear_cache()
        models, err = ns.fetch_models("nous-sk-test-key-abcdefghijkl")
    check("fetch: a 503 is reported with its status",
          models is None and "503" in err, repr(err))

    with mock.patch("urllib.request.urlopen", _stub(payload={"data": "junk"})):
        ns.clear_cache()
        models, err = ns.fetch_models("nous-sk-test-key-abcdefghijkl")
    check("fetch: a malformed payload is an empty catalog, not a crash",
          models == [] and err == "", repr(models))


def test_cache_is_keyed_and_expires() -> None:
    from zimzilla import nousai as ns

    with mock.patch("urllib.request.urlopen", _stub()):
        ns.clear_cache()
        check("cache: cold is None", ns.cached_models() is None)
        check("cache: cold has no age", ns.catalog_age() is None)
        ns.fetch_models("nous-sk-test-key-abcdefghijkl")
        check("cache: warm has models", ns.cached_models() is not None)
        check("cache: cached_ids filters non-chat entries",
              "nous/ocr-vision-1" not in (ns.cached_ids() or []))
        check("cache: cached_ids keeps chat entries",
              ns.cached_ids() == CHAT, str(ns.cached_ids()))

        # Keyed by the token the fetch used: the catalog is key-gated, so each
        # token gets its own entry.
        ns.fetch_models("other-token")
        check("cache: a keyed fetch is its own entry", len(ns._CACHE) == 2,
              str(len(ns._CACHE)))

        for k, (models, when) in list(ns._CACHE.items()):
            ns._CACHE[k] = (models, when - ns.CACHE_TTL - 1)
        check("cache: an expired entry reads as None", ns.cached_models() is None)
        check("cache: but the age is still reported",
              (ns.catalog_age() or 0) > ns.CACHE_TTL, str(ns.catalog_age()))
        ns.clear_cache()


def test_verify_key_proves_the_key() -> None:
    """The Models route is key-gated; one GET proves the credential."""
    from zimzilla import nousai as ns

    seen, opener = _capture()
    with mock.patch("urllib.request.urlopen", opener):
        ok, detail = ns.verify_key("nous-sk-test-key-abcdefghijkl")
    check("verify: a working key is accepted", ok, detail)
    check("verify: it GETs /api/v1/models, not POST /chat/completions",
          seen.get("method") == "GET"
          and seen.get("url") == "https://nousai.site/api/v1/models",
          f"{seen.get('method')} {seen.get('url')}")
    check("verify: it sends the bearer token",
          seen.get("headers", {}).get("authorization")
          == "Bearer nous-sk-test-key-abcdefghijkl")

    with mock.patch("urllib.request.urlopen", _stub(error=_http_error(401, ""))):
        ok, detail = ns.verify_key("nous-sk-bad-key-abcdefghijkl")
    check("verify: a 401 fails the key", not ok, detail)
    check("verify: and the message names the setup command",
          "/nousai-api-setup" in detail, detail)

    with mock.patch("urllib.request.urlopen", _stub(error=_http_error(403, ""))):
        ok, detail = ns.verify_key("nous-sk-bad-key-abcdefghijkl")
    check("verify: a 403 fails the key too", not ok, detail)

    with mock.patch("urllib.request.urlopen",
                    _stub(error=urllib.error.URLError("down"))):
        ok, detail = ns.verify_key("nous-sk-test-key-abcdefghijkl")
    check("verify: an unreachable endpoint fails it", not ok, detail)

    check("verify: an empty key is refused without a request",
          ns.verify_key("") == (False, "no key"))


def test_verify_key_does_not_fail_on_a_server_problem() -> None:
    """429/5xx say something about the provider's capacity, not the credential."""
    from zimzilla import nousai as ns

    cases = {
        429: '{"error": {"message": "rate limited", "type": "error", "code": "429"}}',
        500: '{"error": {"message": "internal error", "type": "error", "code": "500"}}',
        503: '{"error": {"message": "overloaded", "type": "error", "code": "503"}}',
    }
    for status, body in cases.items():
        with mock.patch("urllib.request.urlopen",
                        _stub(error=_http_error(status, body))):
            ok, detail = ns.verify_key("nous-sk-test-key-abcdefghijkl")
        check(f"verify: a {status} still accepts the key", ok, detail)
        check(f"verify: the {status} reason is explained", bool(detail), detail)


def test_explain_error_shapes() -> None:
    from zimzilla import nousai as ns

    check("explain: 401 blames the key",
          "/nousai-api-setup" in ns.explain_error(401, ""))
    check("explain: 403 blames the key too",
          "/nousai-api-setup" in ns.explain_error(403, ""))
    check("explain: 404 names the model, not the key",
          "unknown model id" in ns.explain_error(
              404, '{"error":{"message":"Not found","type":"error","code":"404"}}'))
    check("explain: 429 names the tier limit",
          "rate limited" in ns.explain_error(429, ""))
    check("explain: 503 says capacity",
          "unavailable" in ns.explain_error(503, ""))
    check("explain: 500 says capacity",
          "unavailable" in ns.explain_error(500, '{"detail":"boom"}'))
    check("explain: an empty body still answers",
          "unavailable" in ns.explain_error(500, ""), ns.explain_error(500, ""))


def test_looks_like_key() -> None:
    from zimzilla import nousai as ns

    check("key: a nous-sk- token passes",
          ns.looks_like_key("nous-sk-" + "a" * 50))
    check("key: the prefix is NOT required",
          ns.looks_like_key("a" * 40))
    check("key: a short string fails", not ns.looks_like_key("short"))
    check("key: whitespace fails", not ns.looks_like_key("two words here now"))
    check("key: a whole export line fails",
          not ns.looks_like_key('export ANTHROPIC_AUTH_TOKEN="abc"'))
    check("key: a provider/model id fails",
          not ns.looks_like_key("nous/deepseek-v4.1-flash-free"))


def test_is_nousai_matches_by_host() -> None:
    """No port to match on, so this is a host test."""
    from zimzilla import nousai as ns
    from zimzilla import sources as s

    check("endpoint: the documented host matches",
          ns.is_nousai("https://nousai.site/api/v1"))
    check("endpoint: a bare trailing slash matches",
          ns.is_nousai("https://nousai.site/api/v1/"))
    check("endpoint: another provider does not match",
          not ns.is_nousai("https://api.openai.com/v1"))
    check("endpoint: a local proxy does not match",
          not ns.is_nousai("http://localhost:4001"))
    check("endpoint: empty is not a match", not ns.is_nousai(""))
    check("endpoint: None is not a match", not ns.is_nousai(None))
    check("endpoint: the generic alias is the same test",
          ns.active_endpoint is ns.is_nousai)

    check("endpoint: sources identifies it by host",
          s.active_key("https://nousai.site/api/v1") == "nousai",
          str(s.active_key("https://nousai.site/api/v1")))
    check("endpoint: sources does not identify another provider",
          s.active_key("https://api.openai.com/v1") is None)


def test_profile_roundtrip(tmp: Path) -> None:
    from zimzilla import nousai as ns

    with _clean_env():
        path = ns.save_key("nous-sk-test-key-1234567890", "nous/deepseek-v4.1-flash-free")
        check("profile: written under ZIMZILLA_HOME",
              path == tmp / ".zimzilla" / "nousai" / "source", str(path))
        check("profile: mode 600", oct(path.stat().st_mode & 0o777) == "0o600",
              oct(path.stat().st_mode & 0o777))
        check("profile: parent is 700",
              oct(path.parent.stat().st_mode & 0o777) == "0o700",
              oct(path.parent.stat().st_mode & 0o777))
        text = path.read_text()
        check("profile: it points at the upstream itself, with no proxy",
              'ANTHROPIC_BASE_URL="https://nousai.site/api/v1"' in text,
              text.splitlines()[2] if len(text.splitlines()) > 2 else "")
        check("profile: the model is preserved",
              'ANTHROPIC_MODEL="nous/deepseek-v4.1-flash-free"' in text)

        creds = ns.load_credentials()
        check("profile: the key loads back",
              creds is not None and creds[0] == "nous-sk-test-key-1234567890")
        check("profile: the model loads back",
              creds is not None and creds[1] == "nous/deepseek-v4.1-flash-free")
        check("profile: the origin is the path",
              creds is not None and creds[2] == str(ns.PROFILE))
        check("profile: has_key agrees", ns.has_key())

        # A second save with no model must not blank the stored one.
        ns.save_key("nous-sk-test-key-1234567890")
        check("profile: no model argument falls back to DEFAULT_MODEL",
              'ANTHROPIC_MODEL="%s"' % ns.DEFAULT_MODEL in path.read_text())

        path.unlink()


def test_credential_precedence(tmp: Path) -> None:
    from zimzilla import nousai as ns

    with _clean_env():
        check("creds: nothing set is None", ns.load_credentials() is None)
        ns.save_key("nous_from_profile_0001")
        check("creds: the own profile is used",
              ns.load_credentials()[2] == str(ns.PROFILE),
              str(ns.load_credentials()[2]))

        os.environ["ANTHROPIC_BASE_URL"] = "https://nousai.site/api/v1"
        os.environ["ANTHROPIC_AUTH_TOKEN"] = "nous_from_env_0002"
        check("creds: the environment wins when aimed at Nousai",
              ns.load_credentials()[0] == "nous_from_env_0002")
        check("creds: and it is named as the environment",
              ns.load_credentials()[2] == "environment")

        # A token in the environment aimed elsewhere is not this source's.
        os.environ["ANTHROPIC_BASE_URL"] = "https://api.example.com"
        check("creds: a token for another endpoint is ignored",
              ns.load_credentials()[0] == "nous_from_profile_0001")
        os.environ.pop("ANTHROPIC_BASE_URL")
        os.environ.pop("ANTHROPIC_AUTH_TOKEN")

        ns.PROFILE.unlink()


def test_sources_registry_dispatch() -> None:
    from zimzilla import nousai as ns
    from zimzilla import sources as s

    check("registry: it is direct-only",
          "nousai" in s.DIRECT_ONLY, str(sorted(s.DIRECT_ONLY)))
    check("registry: it declares the upstream route",
          s.DECLARED_ROUTES["nousai"].base_url
          == "https://nousai.site/api/v1",
          s.DECLARED_ROUTES["nousai"].base_url)
    check("registry: the id goes on the wire unchanged",
          s.DECLARED_ROUTES["nousai"].upstream_model("nous/deepseek-v4.1-flash-free")
          == "nous/deepseek-v4.1-flash-free",
          s.DECLARED_ROUTES["nousai"].upstream_model("nous/deepseek-v4.1-flash-free"))
    check("registry: the curated fallback is offered",
          ns.DEFAULT_MODEL in s.NOUSAI_MODELS, str(s.NOUSAI_MODELS))

    with mock.patch("urllib.request.urlopen", _stub()):
        ns.clear_cache()
        cold = s.models_for(ns.API_BASE_URL)
        check("registry: a cold cache falls back to the curated list",
              cold is not None and ns.DEFAULT_MODEL in cold, str(cold))
        ns.fetch_models("nous-sk-test-key-abcdefghijkl")
        warm = s.models_for(ns.API_BASE_URL)
        check("registry: a warm cache gives the chat ids",
              warm is not None and tuple(warm) == tuple(CHAT), str(warm))
        check("registry: the non-chat entries are not offered",
              warm is not None and "nous/ocr-vision-1" not in warm)
        check("registry: catalog_models returns Model objects",
              len(s.catalog_models("nousai") or []) == 6)
        check("registry: an unknown key is still None",
              s.catalog_models("nope") is None)


def test_discovery_needs_a_profile() -> None:
    """Without the operator's key there is no route — that is what makes the
    switch name /nousai-api-setup instead of failing at request time."""
    from zimzilla import sources as s

    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / "home"
        zhome = Path(td) / "zimzilla"
        home.mkdir()
        zhome.mkdir()

        with mock.patch.object(s, "DEFAULT_HOME", home), \
             mock.patch.object(s, "ZIMZILLA_HOME", zhome):
            check("discovery: no profile means no source",
                  s.discover().get("nousai") is None)
            (zhome / "nousai").mkdir()
            (zhome / "nousai" / "source").write_text(
                'export ANTHROPIC_AUTH_TOKEN="x"\n')
            src = s.discover().get("nousai")
            check("discovery: with a profile it appears", src is not None)
            if src is not None:
                check("discovery: it owns no port", src.port == 0, str(src.port))
                check("discovery: its base URL is the upstream",
                      src.base_url == "https://nousai.site/api/v1",
                      src.base_url)
                check("discovery: its fallback names the measured default",
                      ns_default_in(src.models), str(src.models))
                check("discovery: it is direct-only", src.is_direct_only)
                check("discovery: it is not parked",
                      src.under_construction is None)


def ns_default_in(models) -> bool:
    from zimzilla import nousai as ns
    return ns.DEFAULT_MODEL in models


def test_tui_surfaces() -> None:
    app_src = (ROOT / "zimzilla" / "ui" / "app.py").read_text(encoding="utf-8")
    comp_src = (ROOT / "zimzilla" / "ui" / "complete.py").read_text(encoding="utf-8")
    main_src = (ROOT / "zimzilla" / "__main__.py").read_text(encoding="utf-8")

    for cmd in ("zim-nousai", "nousai-api-setup", "nousai-models"):
        check(f"tui: /{cmd} is dispatched", f'"{cmd}":' in app_src)
        check(f"tui: /{cmd} is offered by completion", f"/{cmd}" in comp_src)

    check("tui: the gateway table knows it",
          'return ns_mod, "Nousai"' in app_src)
    check("tui: the status pane lists it",
          '("nousai", ns_mod, "Nousai"' in app_src)
    check("tui: the status pane prints direct, not a port",
          "'direct'" in app_src)
    check("tui: the model picker knows it",
          'if active == "nousai" else None' in app_src)
    check("tui: /model refetches for it", 'elif active == "nousai":' in app_src)
    check("tui: /models accepts it", '"nousai"' in app_src)
    check("tui: /models dispatches to its chat list",
          'return ns_mod.usable_free_models(creds[0])' in app_src)
    check("tui: /models labels the listing", '("nousai", ns_mod, "Nousai"' in app_src)
    check("tui: the module is imported by the app",
          "from .. import nousai as ns_mod" in app_src)
    check("tui: /models completion offers it", '"nousai"' in comp_src,
          "the /models source list must offer nousai")
    check("tui: a 401 hint names the Nousai command, not Token Juice",
          "/nousai-api-setup" in app_src)

    # Nousai is direct-only, and it now has ``apply_to`` — the launch-time
    # restore loop needs it, because the ranking can pick Nousai on a machine
    # with several keys saved and no explicit choice.
    check("main: the restore loop lists it",
          '("nousai", ns_mod)' in main_src)
    from zimzilla import nousai as nousai_mod
    check("nousai: the module exposes apply_to",
          hasattr(nousai_mod, "apply_to"))
    check("nousai: and applies_to_default_endpoint",
          hasattr(nousai_mod, "applies_to_default_endpoint"))


def test_models_and_model_commands_show_all_free_models() -> None:
    """Typing /models on Nousai must list every free model, and /model must too.

    The live catalog also carries metered chat entries; those are not offered.
    This drives the real app against an offline stub so a missing free entry,
    a metered leak, or the old /model NameError regression is caught here.
    """
    from zimzilla import nousai as ns
    from zimzilla import sources as s
    from zimzilla.config import Config
    from zimzilla.ui.app import ZimZillaApp

    metered = "qwen/qwen-4-metered"
    payload = {"object": "list", "data": list(CATALOG["data"]) + [
        {"id": metered, "object": "model", "created": 1763000000,
         "owned_by": "Qwen"},
    ]}
    free_ids = CHAT

    async def _run() -> None:
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            cfg = Config.from_env(workdir=wd, api_key="x",
                                  base_url=ns.API_BASE_URL, boot_rain=False)
            cfg.state_dir = wd / "ui-state"
            cfg.model = ns.DEFAULT_MODEL
            app = ZimZillaApp(cfg)
            with mock.patch.object(
                    ns, "load_credentials",
                    lambda: ("nous-sk-test-key-abcdefghijkl", "", "test")), \
                 mock.patch("urllib.request.urlopen",
                            _stub(payload=payload)), \
                 mock.patch.object(ZimZillaApp,
                                   "_warm_nousai_catalog"):
                ns.clear_cache()
                async with app.run_test(size=(110, 40)) as pilot:
                    app.pop_screen()
                    await pilot.pause()

                    def transcript() -> str:
                        return "\n".join(
                            x.text for x in app.query_one("#transcript").lines)

                    app._handle_command("/models")
                    for _ in range(150):
                        await asyncio.sleep(0.02)
                        await pilot.pause()
                        if "NOUSAI — FREE MODELS" in transcript():
                            break
                    blob = transcript()
                    check("ui: /models lists every free Nousai model",
                          all(mid in blob for mid in free_ids), blob[-400:])
                    check("ui: /models does not list metered models",
                          metered not in blob, blob[-400:])

                    # /model must show the same free list and must not crash on
                    # the catalog note (the old ns_catalog NameError).
                    app._handle_command("/model")
                    await pilot.pause()
                    blob = transcript()
                    check("ui: /model lists every free Nousai model",
                          all(mid in blob for mid in free_ids), blob[-400:])
                    check("ui: /model prices them free, not unpriced",
                          "unpriced" not in blob, blob[-400:])

                    app._handle_command(
                        f"/model {free_ids[1]}")
                    await pilot.pause()
                    check("ui: a free Nousai model can be selected",
                          app.cfg.model == free_ids[1], app.cfg.model)

                    app._handle_command(f"/model {metered}")
                    await pilot.pause()
                    check("ui: a metered Nousai model is refused",
                          app.cfg.model == free_ids[1], app.cfg.model)

                    check("cache: cached_free_ids returns only free chat ids",
                          ns.cached_free_ids() == free_ids,
                          str(ns.cached_free_ids()))
                    check("sources: models_for offers only free chat ids",
                          s.models_for(ns.API_BASE_URL) == tuple(free_ids),
                          str(s.models_for(ns.API_BASE_URL)))
            ns.clear_cache()

    asyncio.run(_run())


def test_nothing_ships_a_credential() -> None:
    pkg = ROOT / "packaging"
    leaked = [str(p.relative_to(ROOT)) for p in pkg.rglob("*")
              if p.is_file() and "nous-sk-" in _safe_text(p)]
    check("packaging: no Nousai key ships in the tree", not leaked, str(leaked))
    check("packaging: no nousai profile ships",
          not (pkg / "nousai" / "source").exists())

    # And the module must not embed one either. The prefix appears in the
    # docstrings on purpose; what must not appear is a *key* — the prefix
    # followed by the length of token Nousai actually issues.
    ns_src = (ROOT / "zimzilla" / "nousai.py").read_text(encoding="utf-8")
    pasted = re.findall(r"nous-sk-[A-Za-z0-9_\-]{16,}", ns_src)
    check("module: no literal nous-sk- key in the source", not pasted,
          f"a key is pasted into zimzilla/nousai.py: {len(pasted)} match(es)")


def _safe_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="zim-nousai-test-"))
    # Pin the module's paths to the temp tree before anything imports it.
    os.environ["ZIMZILLA_HOME"] = str(tmp / ".zimzilla")
    for mod in [m for m in list(sys.modules) if m.startswith("zimzilla")]:
        del sys.modules[mod]

    saved = {k: os.environ.get(k) for k in
             ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY",
              "ANTHROPIC_MODEL")}
    for k in saved:
        os.environ.pop(k, None)
    try:
        test_parser_drops_malformed_rows()
        test_non_chat_families_are_filtered()
        test_free_is_the_only_tier()
        test_context_is_never_none()
        test_catalog_requires_a_key_and_the_url_is_right()
        test_fetch_is_total()
        test_cache_is_keyed_and_expires()
        test_verify_key_proves_the_key()
        test_verify_key_does_not_fail_on_a_server_problem()
        test_explain_error_shapes()
        test_looks_like_key()
        test_is_nousai_matches_by_host()
        test_profile_roundtrip(tmp)
        test_credential_precedence(tmp)
        test_sources_registry_dispatch()
        test_discovery_needs_a_profile()
        test_tui_surfaces()
        test_models_and_model_commands_show_all_free_models()
        test_nothing_ships_a_credential()
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v

    failed = [n for n, ok, _ in RESULTS if not ok]
    print()
    if failed:
        print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} passed — FAILED: "
              + ", ".join(failed))
        return 1
    print(f"{len(RESULTS)}/{len(RESULTS)} passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

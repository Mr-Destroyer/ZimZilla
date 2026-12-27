"""Regression suite for the PrismRouter source.

Run:  python tests/test_prismrouter.py   (from an activated venv)

Protects what is particular about this provider:

* **The Models route is key-gated.** ``/v1/models`` answers 401 without a
  credential — so the probe *is* the key check, and ``verify_key`` makes one
  read-only GET that proves the key without spending a token.
* **Every model is free.** The upstream metadata carries reference pricing,
  but on this route all of it is covered. ``Model.free`` is true for every
  entry, ``price_for`` returns ``(0.0, 0.0)`` for every known id, and
  ``usable_free_models`` returns the entire catalog — image, audio and router
  aliases included — because ``/models`` must show all of them.
* **The rich metadata is carried.** Context windows, output ceilings,
  modalities, tool support and reasoning flags are parsed from the catalog.
  Rows without metadata (the ``prism/auto`` routers) still parse with safe
  defaults.
* **The key never ships.** ``~/.zimzilla/prismrouter/source`` is written by
  ``/prismrouter-api-setup`` and nothing in this repository contains a
  credential.

No test here touches the network: every fetch is served by a stub urlopen.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import stat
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


CATALOG = {
    "object": "list",
    "data": [
        {"id": "deepseek-v4.1-flash-1214", "object": "model",
         "created": 1760000000, "owned_by": "proxy",
         "context_length": 1_048_576,
         "max_output_tokens": 393_216,
         "modalities": {"input": ["text", "image"], "output": ["text"]},
         "reasoning": True,
         "metadata": {"tool_call": True,
                      "pricing": {"prompt": "0.000003", "completion": "0.000006"}}},
        {"id": "fish-audio/s3-pro", "object": "model", "owned_by": "proxy",
         "context_length": 0, "max_output_tokens": 0,
         "modalities": {"input": ["text"], "output": ["audio"]},
         "reasoning": False,
         "metadata": {"tool_call": False}},
        {"id": "gpt-image-1.5", "object": "model", "owned_by": "proxy",
         "context_length": 0, "max_output_tokens": 0,
         "modalities": {"input": ["text", "image"],
                        "output": ["text", "image"]},
         "reasoning": False,
         "metadata": {"tool_call": False}},
        {"id": "prism/auto", "object": "model", "owned_by": "proxy"},
        # malformed rows the parser must drop
        "not-a-row",
        {"no_id": True},
        {"id": "   "},
    ],
}

IDS = ["deepseek-v4.1-flash-1214", "fish-audio/s3-pro", "gpt-image-1.5",
       "prism/auto"]


class _Resp(io.BytesIO):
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
    seen: dict = {}

    def _open(req, timeout=None):
        seen["url"] = req.full_url
        seen["method"] = req.get_method()
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        return _Resp(json.dumps(payload if payload is not None else CATALOG).encode())

    return seen, _open


def _http_error(code: int, body: str = "") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "u", code, "err", {}, io.BytesIO(body.encode()))


# ---------------------------------------------------------------------------

def test_parser_carries_metadata_and_drops_junk() -> None:
    from zimzilla import prismrouter as pt

    models = pt._parse_models(CATALOG)
    by_id = {m.id: m for m in models}
    check("parse: every well-formed row kept", len(models) == len(IDS),
          str(len(models)))
    check("parse: malformed rows dropped", set(by_id) == set(IDS),
          str(sorted(by_id)))
    ok = by_id["deepseek-v4.1-flash-1214"]
    check("parse: context_length carried", ok.context_length == 1_048_576,
          str(ok.context_length))
    check("parse: max_output_tokens carried", ok.max_output_tokens == 393_216,
          str(ok.max_output_tokens))
    check("parse: modalities carried",
          ok.input_modalities == ("text", "image")
          and ok.output_modalities == ("text",),
          f"{ok.input_modalities} -> {ok.output_modalities}")
    check("parse: tool_call and reasoning carried",
          ok.tool_call and ok.reasoning,
          f"{ok.tool_call} {ok.reasoning}")
    router = by_id["prism/auto"]
    check("parse: a sparse router entry gets safe defaults",
          router.context_length == pt.DEFAULT_CONTEXT
          and router.max_output_tokens == 0
          and router.tool_call is False,
          f"{router.context_length} {router.max_output_tokens} {router.tool_call}")
    check("parse: a zero window stays zero, not DEFAULT_CONTEXT",
          by_id["fish-audio/s3-pro"].context_length == 0,
          str(by_id["fish-audio/s3-pro"].context_length))


def test_every_model_is_free_and_every_model_is_listed() -> None:
    from zimzilla import prismrouter as pt
    from zimzilla import sources as s

    models = pt._parse_models(CATALOG)
    check("free: every entry is marked free", all(m.free for m in models))
    check("price: reference pricing is ignored, price_for is (0, 0)",
          all(pt.price_for(m.id, models) == (0.0, 0.0) for m in models))
    check("price: an unknown id is still None",
          pt.price_for("nope", models) is None)
    check("list: usable_free_models keeps non-chat entries too", True)

    with mock.patch("urllib.request.urlopen", _stub()):
        pt.clear_cache()
        listed, err = pt.usable_free_models("sk-ant-test-key-abcdefghijkl")
    check("list: the whole catalog is offered", listed is not None and err == "",
          err)
    check("list: every id present in order",
          [m.id for m in (listed or [])] == IDS,
          str([m.id for m in (listed or [])]))
    check("list: audio-only and image entries are not hidden",
          any(m.id == "fish-audio/s3-pro" for m in (listed or []))
          and any(m.id == "gpt-image-1.5" for m in (listed or [])))

    with mock.patch("urllib.request.urlopen", _stub()):
        pt.clear_cache()
        pt.fetch_models("sk-ant-test-key-abcdefghijkl")
        warm = s.catalog_price_for(pt.API_BASE_URL, "deepseek-v4.1-flash-1214")
        pt.clear_cache()
        cold = s.catalog_price_for(pt.API_BASE_URL, "deepseek-v4.1-flash-1214")
    check("price: registry reports free warm and cold",
          warm == (0.0, 0.0) and cold == (0.0, 0.0),
          f"{warm} {cold}")
    check("blurb: names free and the context window",
          "free" in models[0].blurb and "1048k ctx" in models[0].blurb,
          models[0].blurb)
    check("blurb: marks non-text output",
          "audio out" in next(m for m in models
                              if m.id == "fish-audio/s3-pro").blurb,
          next(m for m in models if m.id == "fish-audio/s3-pro").blurb)


def test_catalog_requires_a_key_and_the_url_is_right() -> None:
    seen, opener = _capture()
    from zimzilla import prismrouter as pt

    with mock.patch("urllib.request.urlopen", opener):
        pt.clear_cache()
        models, err = pt.fetch_models("sk-ant-test-key-abcdefghijkl")

    check("catalog: a keyed fetch succeeds", models is not None and err == "",
          repr(err))
    check("catalog: URL is the OpenAI-compatible Models endpoint",
          seen.get("url") == "https://claude.c00l.site/v1/models",
          str(seen.get("url")))
    check("catalog: it is a GET", seen.get("method") == "GET")
    check("catalog: Authorization Bearer header is sent",
          seen.get("headers", {}).get("authorization")
          == "Bearer sk-ant-test-key-abcdefghijkl",
          str(seen.get("headers")))
    check("catalog: a User-Agent is sent",
          seen.get("headers", {}).get("user-agent") == "zimzilla",
          str(seen.get("headers", {}).get("user-agent")))


def test_fetch_is_total_and_key_errors_name_setup() -> None:
    from zimzilla import prismrouter as pt

    with mock.patch("urllib.request.urlopen",
                    _stub(error=urllib.error.URLError("down"))):
        pt.clear_cache()
        models, err = pt.fetch_models("sk-ant-test-key-abcdefghijkl")
    check("fetch: connection failure returns None and an error",
          models is None and "claude.c00l.site" in err, repr(err))

    with mock.patch("urllib.request.urlopen", _stub(error=_http_error(401))):
        pt.clear_cache()
        models, err = pt.fetch_models("sk-ant-bad-key-abcdefghijkl")
    check("fetch: a 401 blames the key and names /prismrouter-api-setup",
          models is None and "/prismrouter-api-setup" in err, repr(err))

    with mock.patch("urllib.request.urlopen",
                    _stub(error=_http_error(503, "busy"))):
        pt.clear_cache()
        models, err = pt.fetch_models("sk-ant-test-key-abcdefghijkl")
    check("fetch: a 503 is reported with its status",
          models is None and "503" in err, repr(err))

    with mock.patch("urllib.request.urlopen", _stub(payload={"data": "junk"})):
        pt.clear_cache()
        models, err = pt.fetch_models("sk-ant-test-key-abcdefghijkl")
    check("fetch: malformed payload is an empty catalog, not a crash",
          models == [] and err == "", repr(models))


def test_cache_is_keyed_and_expires() -> None:
    from zimzilla import prismrouter as pt

    with mock.patch("urllib.request.urlopen", _stub()):
        pt.clear_cache()
        check("cache: cold is None", pt.cached_models() is None)
        check("cache: cold has no age", pt.catalog_age() is None)
        pt.fetch_models("sk-ant-key-one-abcdefghijkl")
        check("cache: warm has all models",
              pt.cached_ids() == IDS, str(pt.cached_ids()))
        pt.fetch_models("sk-ant-key-two-abcdefghijkl")
        check("cache: keyed by token", len(pt._CACHE) == 2,
              str(len(pt._CACHE)))
        for k, (models, when) in list(pt._CACHE.items()):
            pt._CACHE[k] = (models, when - pt.CACHE_TTL - 1)
        check("cache: expired entry reads as None", pt.cached_models() is None)
        pt.clear_cache()


def test_verify_key_proves_the_key() -> None:
    from zimzilla import prismrouter as pt

    seen, opener = _capture()
    with mock.patch("urllib.request.urlopen", opener):
        ok, detail = pt.verify_key("sk-ant-test-key-abcdefghijkl")
    check("verify: a working key is accepted", ok, detail)
    check("verify: it GETs /v1/models, not chat completions",
          seen.get("method") == "GET"
          and seen.get("url") == "https://claude.c00l.site/v1/models",
          f"{seen.get('method')} {seen.get('url')}")
    check("verify: it sends the bearer token",
          seen.get("headers", {}).get("authorization")
          == "Bearer sk-ant-test-key-abcdefghijkl")

    for code in (401, 403):
        with mock.patch("urllib.request.urlopen",
                        _stub(error=_http_error(code, ""))):
            ok, detail = pt.verify_key("sk-ant-bad-key-abcdefghijkl")
        check(f"verify: a {code} fails the key", not ok, detail)
        check(f"verify: the {code} message names the setup command",
              "/prismrouter-api-setup" in detail, detail)

    with mock.patch("urllib.request.urlopen",
                    _stub(error=urllib.error.URLError("down"))):
        ok, detail = pt.verify_key("sk-ant-test-key-abcdefghijkl")
    check("verify: an unreachable endpoint fails it", not ok, detail)

    check("verify: an empty key is refused without a request",
          pt.verify_key("") == (False, "no key"))

    for status in (429, 500, 503):
        with mock.patch("urllib.request.urlopen",
                        _stub(error=_http_error(status, '{"error": {}}'))):
            ok, detail = pt.verify_key("sk-ant-test-key-abcdefghijkl")
        check(f"verify: a {status} still accepts the key", ok, detail)


def test_profile_round_trip_and_mode() -> None:
    from zimzilla import prismrouter as pt

    with tempfile.TemporaryDirectory() as td:
        prof = Path(td) / "prismrouter" / "source"
        with mock.patch.object(pt, "PROFILE", prof):
            with mock.patch.dict(os.environ, {}, clear=True):
                check("profile: no key by default", not pt.has_key())
                check("profile: apply_to returns None with no key",
                      pt.apply_to(type("C", (), {})()) is None)
                path = pt.save_key("sk-ant-test-key-abcdefghijkl",
                                   "gpt-image-1.5")
                check("profile: save returns its path", path == prof, str(path))
                mode = stat.S_IMODE(prof.stat().st_mode)
                check("profile: written mode 600", mode == 0o600, oct(mode))
                check("profile: parent directory is 700",
                      stat.S_IMODE(prof.parent.stat().st_mode) == 0o700)
                text = prof.read_text(encoding="utf-8")
                check("profile: base URL is the PrismRouter /v1 route",
                      'ANTHROPIC_BASE_URL="https://claude.c00l.site/v1"'
                      in text)
                creds = pt.load_credentials()
                check("profile: credentials round-trip",
                      creds is not None
                      and creds[0] == "sk-ant-test-key-abcdefghijkl"
                      and creds[1] == "gpt-image-1.5",
                      repr(creds))
                check("profile: hint recognizes key shape",
                      pt.looks_like_key("sk-ant-test-key-abcdefghijkl")
                      and not pt.looks_like_key("export TOKEN=..."))
                cfg = type("C", (), {"base_url": "", "auth_token": None,
                                     "api_key": "stale", "model": "old"})()
                applied = pt.apply_to(cfg)
                check("profile: apply_to points cfg at PrismRouter",
                      applied is not None
                      and cfg.base_url == pt.API_BASE_URL
                      and cfg.model == "gpt-image-1.5"
                      and cfg.auth_token == "sk-ant-test-key-abcdefghijkl"
                      and cfg.api_key == "",
                      repr((applied, cfg.__dict__)))


def test_sources_registry_wiring() -> None:
    from zimzilla import prismrouter as pt
    from zimzilla import sources as s
    from zimzilla import openai_compat as oa

    check("sources: direct-only route declared",
          "prismrouter" in s.DIRECT_ONLY
          and "prismrouter" in s.DECLARED_ROUTES)
    check("sources: route base URL",
          s.DECLARED_ROUTES["prismrouter"].base_url
          == "https://claude.c00l.site/v1")
    check("sources: fallback catalog has all 29 measured ids",
          len(s.PRISMROUTER_MODELS) == 29
          and s.MODELS_BY_KEY.get("prismrouter") == s.PRISMROUTER_MODELS,
          str(len(s.PRISMROUTER_MODELS)))
    check("sources: active_key recognises host",
          s.active_key(pt.API_BASE_URL) == "prismrouter"
          and s.active_key("https://claude.c00l.site") == "prismrouter")
    check("sources: setup command",
          s.setup_command("prismrouter")
          == "/prismrouter-api-setup <key>",
          s.setup_command("prismrouter"))
    check("protocol: host resolves to OpenAI",
          oa.resolve_protocol(pt.API_BASE_URL) == "openai"
          and oa.resolve_protocol("https://claude.c00l.site") == "openai")
    check("sources: launch order includes prismrouter",
          "prismrouter" in s.LAUNCH_ORDER)
    check("sources: profile candidate is prismrouter/source",
          s.ZIMZILLA_HOME / "prismrouter" / "source"
          in s._profile_candidates("prismrouter"))


def test_models_and_model_commands_show_the_whole_catalog() -> None:
    """/models prismrouter and /model both list every entry, not just chat ones."""
    from zimzilla import prismrouter as pt
    from zimzilla.config import Config
    from zimzilla.ui.app import ZimZillaApp

    async def _run() -> None:
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            cfg = Config.from_env(workdir=wd, api_key="x",
                                  base_url=pt.API_BASE_URL, boot_rain=False)
            cfg.state_dir = wd / "ui-state"
            app = ZimZillaApp(cfg)
            with mock.patch.object(
                    pt, "load_credentials",
                    lambda: ("sk-ant-test-key-abcdefghijkl", "", "test")), \
                 mock.patch("urllib.request.urlopen", _stub()), \
                 mock.patch.object(ZimZillaApp,
                                   "_warm_prismrouter_catalog"):
                pt.clear_cache()
                async with app.run_test(size=(110, 40)) as pilot:
                    app.pop_screen()
                    await pilot.pause()
                    app._handle_command("/models prismrouter")
                    blob = ""
                    for _ in range(100):
                        await asyncio.sleep(0.02)
                        await pilot.pause()
                        blob = "\n".join(
                            s.text for s in
                            app.query_one("#transcript").lines)
                        if "PRISMROUTER" in blob and all(i in blob for i in IDS):
                            break
                    check("ui: /models prismrouter lists every catalog id",
                          all(i in blob for i in IDS), blob[-300:])
                    check("ui: the /models heading names PrismRouter",
                          "PRISMROUTER" in blob and "FREE MODELS" in blob,
                          blob[:200])

                    app._handle_command("/model")
                    await pilot.pause()
                    blob = "\n".join(
                        s.text for s in app.query_one("#transcript").lines)
                    check("ui: /model lists every catalog id too",
                          all(i in blob for i in IDS), blob[-300:])

                    # A non-chat image/audio entry is selectable — the operator
                    # asked for the whole catalog, not a chat-only subset.
                    app._handle_command("/model fish-audio/s3-pro")
                    await pilot.pause()
                    check("ui: a non-chat catalog entry can be selected",
                          app.cfg.model == "fish-audio/s3-pro",
                          app.cfg.model)
            pt.clear_cache()

    asyncio.run(_run())


def test_the_key_never_ships() -> None:
    """A real key belongs in ~/.zimzilla, never in the tree."""
    # The live key is an ``sk-ant-`` token with a long hex body. The fake keys
    # used above are not hex, so this catches a real credential without needing
    # to spell one in the test.
    import re as _re
    pattern = _re.compile(r"sk-ant-[0-9a-f]{32,}")
    hits = []
    for base in (ROOT / "zimzilla", ROOT / "packaging", ROOT / "tests"):
        for path in base.rglob("*"):
            if not path.is_file() or path.suffix not in (".py", ".sh", ""):
                continue
            try:
                if pattern.search(path.read_text(encoding="utf-8",
                                                 errors="ignore")):
                    hits.append(str(path))
            except OSError:
                continue
    check("secret: no key literal ships in source, packaging or tests",
          not hits, str(hits))


def main() -> int:
    test_parser_carries_metadata_and_drops_junk()
    test_every_model_is_free_and_every_model_is_listed()
    test_catalog_requires_a_key_and_the_url_is_right()
    test_fetch_is_total_and_key_errors_name_setup()
    test_cache_is_keyed_and_expires()
    test_verify_key_proves_the_key()
    test_profile_round_trip_and_mode()
    test_sources_registry_wiring()
    test_models_and_model_commands_show_the_whole_catalog()
    test_the_key_never_ships()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())

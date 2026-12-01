"""Regression suite for Packet.ai Token Factory — a direct, key-gated source.

Run:  python tests/test_dashpacket.py

Offline. The catalogue is a fixture shaped like the live one (measured
2026-12-01), and the properties under test are the ones that would cost money
or break a turn if they regressed:

* every chat model the catalogue lists is offered — the tool filter is
  deliberately NOT applied here, because the catalogue is honest about
  ``supports_tools`` and hiding a model the provider advertises would leave the
  operator guessing;
* the window and the tool flag come from the catalogue's ``hai`` block rather
  than from this harness's defaults;
* a catalogue entry prices at zero, warm or cold, so ``/model`` and ``/cost``
  read ``free (launch)`` instead of billing at ``DEFAULT_PRICE``;
* the two credential statuses are told apart: 403 is "no key reached the
  route", 401 is "the key was refused", and only the second fails a setup;
* a non-chat family (an embedding or image endpoint) is never offered as a
  chat model.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_HOME = Path(tempfile.mkdtemp(prefix="zim-dashpacket-home-"))
os.environ["ZIMZILLA_HOME"] = str(_HOME)
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from zimzilla import dashpacket as dp  # noqa: E402
from zimzilla import sources  # noqa: E402
from zimzilla.config import Config  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    RESULTS.append((name, ok, extra))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {extra}")


def _model(mid: str, *, name: str = "", owner: str = "hosted-ai",
           ctx: int = 131072, tools: bool = False, status: str = "ready",
           serving: bool = True, modalities: list[str] | None = None) -> dict:
    return {
        "id": mid,
        "name": name or mid,
        "object": "model",
        "created": 1794400436,
        "owned_by": owner,
        "hai": {
            "type": "base",
            "supports_lora": False,
            "supports_tools": tools,
            "context_length": ctx,
            "gpu_type": "",
            "serving_gpu_type": "",
            "status": status,
            "serving": serving,
            "modalities": modalities or ["text"],
            "model_id": "00000000-0000-0000-0000-000000000000",
        },
    }


#: The live catalogue as measured on 2026-12-01: four entries, two of them
#: tools-capable, one with a 1M window.
CATALOG = {
    "object": "list",
    "data": [
        _model("deepseek-ai-deepseek-v4-1-flash-1017",
               name="DeepSeek-V4.1-Flash-1017", ctx=1048576, tools=True),
        _model("nvidia-deepseek-v4-1-flash-nvfp4",
               name="DeepSeek-V4.1-Flash-NVFP4", ctx=131072, tools=False),
        _model("minimaxai-minimax-m3-1-flash",
               name="MiniMax-M3.1-Flash", ctx=131072, tools=False),
        _model("qwen-qwen2-5-1-5b-instruct",
               name="Qwen2.5-1.5B-Instruct", ctx=32768, tools=True),
    ],
}


class _Resp:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _open(payload: dict | None = None):
    """Patch urlopen so the catalogue answers *payload* (default: the fixture)."""
    body = CATALOG if payload is None else payload
    return mock.patch("urllib.request.urlopen", return_value=_Resp(body))


def _http_error(code: int, body: dict):
    raw = json.dumps(body).encode()

    def _raise(*_a, **_kw):
        raise urllib.error.HTTPError(dp.CATALOG_URL, code, "err", {},
                                     _Body(raw))

    return mock.patch("urllib.request.urlopen", side_effect=_raise)


class _Body:
    def __init__(self, raw: bytes) -> None:
        self._raw = raw

    def read(self) -> bytes:
        return self._raw

    def close(self) -> None:
        pass


def test_catalogue() -> None:
    dp.clear_cache()
    with _open():
        models, err = dp.fetch_models("hai_tf_test")
    check("catalogue: the fixture parses", models is not None and not err, err)
    check("catalogue: every entry is kept", len(models or []) == 4,
          str(len(models or [])))

    by_id = {m.id: m for m in models or []}
    deep = by_id.get("deepseek-ai-deepseek-v4-1-flash-1017")
    check("catalogue: the window comes from the hai block",
          deep is not None and deep.context_length == 1048576,
          str(getattr(deep, "context_length", None)))
    check("catalogue: the tool flag comes from the hai block",
          deep is not None and deep.tools is True)
    check("catalogue: a non-tool entry is not marked tools-capable",
          by_id.get("minimaxai-minimax-m3-1-flash") is not None
          and by_id["minimaxai-minimax-m3-1-flash"].tools is False)
    check("catalogue: the display name is kept",
          deep is not None and deep.name == "DeepSeek-V4.1-Flash-1017")
    check("catalogue: every entry is free at launch",
          all(m.free for m in models or []))
    check("catalogue: every entry is ready",
          all(m.ready for m in models or []))

    # The tool filter is deliberately NOT applied: the operator asked for the
    # whole catalogue, and a model without tool support is marked, not hidden.
    offered = dp.cached_ids() or []
    check("catalogue: /model offers every chat id, tools or not",
          set(offered) == {m.id for m in models or []}, str(offered))
    check("catalogue: a non-tool id is still offered",
          "minimaxai-minimax-m3-1-flash" in offered)
    check("catalogue: the tools-capable id leads the list",
          offered and offered[0] == "deepseek-ai-deepseek-v4-1-flash-1017",
          str(offered[:1]))

    # A non-chat family must never be offered as a chat model.
    dp.clear_cache()
    with _open({"object": "list", "data": [
        _model("some-embedding-v2", modalities=["text"]),
        _model("pixel-factory-image", modalities=["image"]),
        _model("deepseek-ai-deepseek-v4-1-flash-1017", tools=True),
    ]}):
        dp.fetch_models("hai_tf_test")
    ids = dp.cached_ids() or []
    check("catalogue: an embedding id is not offered",
          "some-embedding-v2" not in ids, str(ids))
    check("catalogue: an image-output id is not offered",
          "pixel-factory-image" not in ids, str(ids))
    check("catalogue: the chat id survives the filter",
          "deepseek-ai-deepseek-v4-1-flash-1017" in ids, str(ids))

    # A malformed payload is an empty catalogue, not an exception.
    dp.clear_cache()
    with _open({"object": "list", "data": "nope"}):
        models, err = dp.fetch_models("hai_tf_test")
    check("catalogue: a malformed payload is empty, not fatal",
          models == [] and not err, f"{models} {err}")


def test_pricing() -> None:
    dp.clear_cache()
    with _open():
        dp.fetch_models("hai_tf_test")
    cached = dp.cached_models()
    check("pricing: a catalogue entry prices at zero",
          dp.price_for(dp.DEFAULT_MODEL, cached) == (0.0, 0.0))
    check("pricing: an unknown id prices as unknown",
          dp.price_for("nope/nope", cached) is None)
    check("pricing: the registry prices the default at zero",
          sources.catalog_price_for(dp.DEFAULT_BASE_URL,
                                    dp.DEFAULT_MODEL) == (0.0, 0.0))
    check("pricing: the registry prices an unknown id as unknown",
          sources.catalog_price_for(dp.DEFAULT_BASE_URL, "nope/nope") is None)

    # A cold cache must not fall through to the estimate table: the default is
    # a catalogue id the table has never heard of, and billing it at
    # DEFAULT_PRICE ($1/$3) is the discrepancy this exists to prevent.
    dp.clear_cache()
    check("pricing: a cold cache still prices the default at zero",
          sources.catalog_price_for(dp.DEFAULT_BASE_URL,
                                    dp.DEFAULT_MODEL) == (0.0, 0.0))

    # The window is read from the catalogue, so a turn is sized correctly.
    dp.clear_cache()
    with _open():
        dp.fetch_models("hai_tf_test")
    check("pricing: the window is read from the catalogue",
          sources.context_window_for(dp.DEFAULT_BASE_URL,
                                     dp.DEFAULT_MODEL) == 1048576)
    check("pricing: a 32K model reports its own window",
          sources.context_window_for(dp.DEFAULT_BASE_URL,
                                     "qwen-qwen2-5-1-5b-instruct") == 32768)


def test_credentials() -> None:
    dp.clear_cache()
    check("credential: no key ships", dp.has_key() is False)

    path = dp.save_key("hai_tf-0123456789abcdef0123456789abcdef")
    check("credential: the profile is written", path.is_file())
    check("credential: the profile is mode 600",
          (path.stat().st_mode & 0o777) == 0o600,
          oct(path.stat().st_mode & 0o777))
    body = path.read_text()
    check("credential: the provider's own variable is written",
          'export PACKET_API_KEY="hai_tf-' in body)
    check("credential: the harness's spelling is written too",
          'export DASHPACKET_API_KEY="hai_tf-' in body)
    check("credential: the base URL is the upstream, not a proxy",
          f'export ANTHROPIC_BASE_URL="{dp.DEFAULT_BASE_URL}"' in body)
    check("credential: the key is not echoed by load_credentials",
          "hai_tf-0123456789abcdef0123456789abcdef"
          not in str(dp.load_credentials()[2]))

    creds = dp.load_credentials()
    check("credential: the profile is read back",
          creds is not None and creds[0].startswith("hai_tf-"))
    check("credential: the origin is the profile path",
          creds is not None and creds[2] == str(path))

    # The environment wins over the profile, and both spellings are accepted.
    with mock.patch.dict(os.environ, {"PACKET_API_KEY": "hai_tf_envkey0000000000"}):
        env = dp.load_credentials()
    check("credential: PACKET_API_KEY in the environment wins",
          env is not None and env[0] == "hai_tf_envkey0000000000"
          and env[2] == "environment")
    with mock.patch.dict(os.environ, {"DASHPACKET_API_KEY": "hai_tf_envkey1111111111"}):
        env = dp.load_credentials()
    check("credential: DASHPACKET_API_KEY is accepted too",
          env is not None and env[0] == "hai_tf_envkey1111111111")

    check("credential: a pasted shell line is refused",
          dp.looks_like_key('export PACKET_API_KEY="hai_tf-x"') is False)
    check("credential: a bare word is refused",
          dp.looks_like_key("hunter2") is False)
    check("credential: a real-shaped key is accepted",
          dp.looks_like_key("hai_tf-16cc2fe9ca8ff1f656918dee3d91090c") is True)

    # apply_to points the config at the upstream and keeps a catalogue model.
    cfg = Config()
    cfg.model = "some-other-provider-model"
    applied = dp.apply_to(cfg)
    check("credential: apply_to repoints the base URL",
          cfg.base_url == dp.DEFAULT_BASE_URL)
    check("credential: apply_to clears the api_key so the token wins",
          cfg.api_key == "")
    check("credential: apply_to lands on a catalogue model",
          applied is not None and applied[1] in dp.FREE_FALLBACK, str(applied))
    check("credential: apply_to does not keep a foreign model name",
          cfg.model != "some-other-provider-model")

    check("credential: a deliberate endpoint is not hijacked",
          dp.applies_to_default_endpoint("https://api.openai.com/v1") is False)
    check("credential: an empty endpoint may be taken over",
          dp.applies_to_default_endpoint("") is True)
    check("credential: a local proxy may be taken over",
          dp.applies_to_default_endpoint("http://localhost:4001") is True)


def test_errors() -> None:
    dp.clear_cache()
    # 403 with no credential: the gateway blocks before it reads a key.
    with _http_error(403, {"error": {"message": "Request blocked by security "
                                                "policy", "type": "forbidden"}}):
        models, err = dp.fetch_models("", use_cache=False)
    check("error: a keyless 403 is reported as no key",
          models is None and "no key" in err, err)

    # 401 with a wrong key: the key was read and refused.
    with _http_error(401, {"error": {"code": "invalid_api_key",
                                     "message": "Incorrect API key provided.",
                                     "type": "authentication_error"}}):
        models, err = dp.fetch_models("hai_tf_wrong", use_cache=False)
    check("error: a 401 is reported as a rejected key",
          models is None and "key rejected" in err, err)
    check("error: the 401 sentence carries the prefix the switch keys on",
          "HTTP 401" in err, err)

    # 404 model_not_found: the key is fine, the id is not served.
    check("error: a 404 names the catalogue command",
          "/dashpacket-models" in dp.explain_error(
              404, '{"error": {"code": "model_not_found"}}'))
    check("error: a 429 is pacing, not a bad key",
          "rate limited" in dp.explain_error(429, ""))
    check("error: a 5xx is the gateway, not the key",
          "unavailable" in dp.explain_error(503, ""))

    # verify_key: only a rejected key fails the setup.
    with _open():
        ok, detail = dp.verify_key("hai_tf_good")
    check("verify: a 200 accepts the key", ok is True, detail)
    check("verify: the reply counts the models and the tools",
          "models" in detail and "tools" in detail, detail)
    with _http_error(401, {"error": {"code": "invalid_api_key"}}):
        ok, detail = dp.verify_key("hai_tf_bad")
    check("verify: a 401 fails the setup", ok is False, detail)
    with _http_error(403, {"error": {"message": "Request blocked by security "
                                                "policy"}}):
        ok, detail = dp.verify_key("")
    check("verify: no key fails the setup", ok is False, detail)
    with _http_error(429, {"error": {"message": "rate limit"}}):
        ok, detail = dp.verify_key("hai_tf_busy")
    check("verify: a 429 does not fail a working key", ok is True, detail)


def test_registry() -> None:
    dp.clear_cache()
    with _open():
        dp.fetch_models("hai_tf_test")

    check("registry: the endpoint is recognised",
          sources.active_key(dp.DEFAULT_BASE_URL) == "dashpacket")
    check("registry: a bare host is recognised",
          sources.active_key("https://api.packet.ai") == "dashpacket")
    check("registry: the site host is recognised",
          sources.active_key("https://packet.ai") == "dashpacket")
    check("registry: another host is not",
          sources.active_key("https://example.com") is None)

    offered = sources.models_for(dp.DEFAULT_BASE_URL) or ()
    check("registry: /model offers the catalogue's ids",
          "deepseek-ai-deepseek-v4-1-flash-1017" in offered, str(offered))
    check("registry: /model offers a non-tool id too",
          "minimaxai-minimax-m3-1-flash" in offered, str(offered))

    # A cold cache answers the declared fallback, not the harness's default
    # registry — which is full of ids from other providers.
    dp.clear_cache()
    cold = sources.models_for(dp.DEFAULT_BASE_URL) or ()
    check("registry: a cold cache answers the declared list",
          cold == dp.FREE_FALLBACK, str(cold[:2]))
    check("registry: a cold cache prices the default at zero",
          sources.catalog_price_for(dp.DEFAULT_BASE_URL,
                                    dp.DEFAULT_MODEL) == (0.0, 0.0))

    check("registry: the route is declared direct",
          sources.DECLARED_ROUTES.get("dashpacket") is not None)
    check("registry: the route is direct-only",
          "dashpacket" in sources.DIRECT_ONLY)
    check("registry: the route is a builtin key",
          "dashpacket" in sources.BUILTIN_KEYS)
    check("registry: the route is not parked",
          "dashpacket" not in sources.UNDER_CONSTRUCTION)
    check("registry: the declared route is the upstream",
          sources.DECLARED_ROUTES["dashpacket"].base_url == dp.DEFAULT_BASE_URL)
    check("registry: the declared fallback matches the module's",
          sources.DASHPACKET_MODELS == dp.FREE_FALLBACK)


def test_wiring() -> None:
    app = (ROOT / "zimzilla" / "ui" / "app.py").read_text(encoding="utf-8")
    comp = (ROOT / "zimzilla" / "ui" / "complete.py").read_text(encoding="utf-8")
    main = (ROOT / "zimzilla" / "__main__.py").read_text(encoding="utf-8")
    agent = (ROOT / "zimzilla" / "agent.py").read_text(encoding="utf-8")
    oa = (ROOT / "zimzilla" / "openai_compat.py").read_text(encoding="utf-8")

    for cmd in ("zim-dashpacket", "dashpacket-api-setup", "dashpacket-models"):
        check(f"tui: /{cmd} is dispatched", f'"{cmd}":' in app)
        check(f"tui: /{cmd} is offered by completion", f"/{cmd}" in comp)
    check("tui: the gateway table knows it", 'if kind == "dashpacket":' in app)
    check("tui: the status pane lists it", '("dashpacket", dp_mod' in app)
    check("tui: /models accepts it", '"dashpacket"' in
          app.split('known = {"logfare"', 1)[-1].split("}", 1)[0])
    check("tui: /model refetches for it", 'elif active == "dashpacket":' in app)
    check("tui: the switch probes the key-gated catalogue",
          'elif src.key == "dashpacket":' in app)
    check("tui: the key is verified after it is stored",
          "_verify_dashpacket_key" in app)
    check("tui: the catalogue is warmed at launch",
          "_warm_dashpacket_catalog" in app)
    check("tui: the key is applied to the live session",
          "dp_mod.is_dashpacket(self.cfg.base_url)" in app)
    check("tui: the model column reads free (launch)",
          '"free (launch)"' in app)
    check("launch: the restore list knows it", '("dashpacket", dp_mod)' in main)
    check("prompt: the model is told where the key lives",
          '("dashpacket", "Packet.ai"' in agent)
    check("transport: the host is a known Chat Completions host",
          '"api.packet.ai"' in oa)
    check("credential: no Packet.ai key ships",
          not any("hai_tf-" in p.read_text(errors="replace")
                  for p in (ROOT / "packaging").rglob("*") if p.is_file()))


def main() -> int:
    test_catalogue()
    test_pricing()
    test_credentials()
    test_errors()
    test_registry()
    test_wiring()
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())

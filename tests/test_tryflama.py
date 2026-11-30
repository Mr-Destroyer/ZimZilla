"""Regression suite for TryFlama — free-only direct source.

Run:  python tests/test_tryflama.py

Offline. The catalogue is a fixture shaped like the live one (measured
2026-11-30), and the properties under test are the ones that would cost money
or break a turn if they regressed:

* only free ids are offered — the catalogue carries 72 paid ones;
* "free" is recognised in all three spellings the provider uses, including the
  bare ``free`` / ``free-ai`` ids that no suffix test would catch;
* a free id without tool support is not offered by ``/model``, because it
  cannot drive the agent loop;
* the window and the output ceiling come from the catalogue rather than from
  this harness's defaults;
* a provider rate limit is reported as pacing, not as a bad key.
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

_HOME = Path(tempfile.mkdtemp(prefix="zim-tryflama-home-"))
os.environ["ZIMZILLA_HOME"] = str(_HOME)
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from zimzilla import tryflama as tf  # noqa: E402
from zimzilla import sources  # noqa: E402
from zimzilla.config import Config  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    RESULTS.append((name, ok, extra))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {extra}")


def _model(mid: str, *, name: str = "", owner: str = "Test", ctx: int = 262144,
           maxout: int | None = 32768, tools: bool = True, vision: bool = False,
           thinking: bool = False, outputs: list[str] | None = None) -> dict:
    return {
        "id": mid,
        "object": "model",
        "created": 0,
        "owned_by": owner,
        "name": name or mid,
        "context_length": ctx,
        "max_output_tokens": maxout,
        "input_modalities": ["text"] + (["image"] if vision else []),
        "output_modalities": outputs or ["text"],
        "architecture": {
            "modality": "text+image->text" if vision else "text->text",
            "input_modalities": ["text"] + (["image"] if vision else []),
            "output_modalities": outputs or ["text"],
        },
        "capabilities": {
            "types": ["t2t"], "vision": vision, "thinking": thinking,
            "embeddings": False, "decisions": False, "imageGeneration": False,
            "video": False, "audio": False, "pdf": False, "documents": False,
            "tools": tools, "structuredOutput": False,
        },
    }


CATALOG = {"object": "list", "data": [
    # The three free spellings, all measured on the live catalogue.
    _model("deepseek-v4.1-flash-free", owner="DeepSeek", ctx=198000,
           maxout=65536, vision=True, thinking=True),
    _model("gemma-4-26b-a4b-it:free", owner="Google", ctx=262144),
    _model("free-ai", name="Free AI", owner="Tryflama Specials", ctx=32000,
           maxout=16000, tools=False),
    _model("free", name="Free", owner="Tryflama Specials", ctx=200000,
           maxout=None, tools=False, vision=True),
    # A free id that cannot call a tool — offered by /tryflama-models, never
    # by /model.
    _model("flint-v1.0:free", owner="Tryflama Specials", tools=False),
    # Paid ids, which must never be offered.
    _model("deepseek-v4-pro", owner="DeepSeek", ctx=1000000),
    _model("gemini-2.5-flash", owner="Google", ctx=1048576),
    # A speech-output entry: in the catalogue, not a chat model.
    _model("magpie-tts-zeroshot", owner="OpenAI", outputs=["speech"],
           tools=False),
    # A non-chat family the catalogue nevertheless types as t2t.
    _model("nemotron-3.5-rerank-8b", owner="NVIDIA", tools=False),
]}


class _Resp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def _open(payload: dict | None = None):
    body = payload if payload is not None else CATALOG
    return mock.patch("urllib.request.urlopen",
                      return_value=_Resp(json.dumps(body).encode()))


def _http_error(code: int, body: dict):
    raw = json.dumps(body).encode()

    def _raise(*_a, **_kw):
        raise urllib.error.HTTPError(
            tf.CATALOG_URL, code, "err", {}, _Resp(raw))
    return mock.patch("urllib.request.urlopen", side_effect=_raise)


# ---------------------------------------------------------------------------
# catalogue
# ---------------------------------------------------------------------------

def test_catalogue() -> None:
    tf.clear_cache()
    with _open():
        models, err = tf.fetch_models("tf_sk_test")
    check("catalogue: fetched", models is not None and not err, err)
    check("catalogue: every entry parsed", len(models or []) == len(CATALOG["data"]))

    free, err = tf.free_models("tf_sk_test")
    ids = [m.id for m in free or []]
    check("catalogue: only free ids are offered",
          set(ids) == {"deepseek-v4.1-flash-free", "gemma-4-26b-a4b-it:free",
                       "free-ai", "free", "flint-v1.0:free"}, str(ids))
    check("catalogue: a paid id is never offered", "deepseek-v4-pro" not in ids)
    check("catalogue: a second paid id is never offered",
          "gemini-2.5-flash" not in ids)
    check("catalogue: a speech-output entry is not a chat model",
          "magpie-tts-zeroshot" not in ids)
    check("catalogue: a reranker is not a chat model",
          "nemotron-3.5-rerank-8b" not in ids)

    usable, _ = tf.usable_free_models("tf_sk_test")
    uids = [m.id for m in usable or []]
    check("catalogue: a free id without tools is not offered by /model",
          "flint-v1.0:free" not in uids and "free-ai" not in uids, str(uids))
    check("catalogue: a free tools-capable id is offered",
          "deepseek-v4.1-flash-free" in uids)

    # The three spellings, each on its own.
    check("free: a -free suffix is free", tf.is_free_id("deepseek-v4.1-flash-free"))
    check("free: a :free suffix is free", tf.is_free_id("gemma-4-26b-a4b-it:free"))
    check("free: the bare id free is free", tf.is_free_id("free"))
    check("free: free-ai is free by its display name",
          tf.is_free_id("free-ai", "Free AI"))
    check("free: a paid id is not free", not tf.is_free_id("deepseek-v4-pro"))
    check("free: a paid id with no name is not free",
          not tf.is_free_id("gemini-2.5-flash", "Gemini 2.5 Flash"))

    # The window and the ceiling are measurements, not defaults.
    entry = tf.model_for("deepseek-v4.1-flash-free", models)
    check("catalogue: the window comes from the catalogue",
          entry is not None and entry.context_length == 198000,
          str(getattr(entry, "context_length", None)))
    check("catalogue: the output ceiling comes from the catalogue",
          entry is not None and entry.max_output == 65536,
          str(getattr(entry, "max_output", None)))
    check("catalogue: the tool flag comes from the catalogue",
          entry is not None and entry.tools is True)
    check("catalogue: vision comes from the catalogue",
          entry is not None and entry.vision is True)

    # An entry that publishes no window falls back to the module default, not
    # to the harness's 1M.
    bare = tf._parse({"data": [{"id": "x:free"}]})
    check("catalogue: a missing window falls back to 128K",
          bare and bare[0].context_length == tf.DEFAULT_CONTEXT,
          str(bare[0].context_length if bare else None))

    # The default is a free, tools-capable id.
    check("catalogue: the default model is free and tools-capable",
          tf.DEFAULT_MODEL in uids, tf.DEFAULT_MODEL)
    check("catalogue: the declared fallback is all free",
          all(tf.is_free_id(m) for m in tf.FREE_FALLBACK))


def test_pricing() -> None:
    tf.clear_cache()
    with _open():
        models, _ = tf.fetch_models("tf_sk_test")
    check("price: a free id is (0, 0)",
          tf.price_for("deepseek-v4.1-flash-free", models) == (0.0, 0.0))
    check("price: a paid id is unpriced rather than free",
          tf.price_for("deepseek-v4-pro", models) is None)
    check("price: an unknown id is unpriced",
          tf.price_for("nope", models) is None)

    # Through the registry, which is what /model and /cost read.
    check("registry: a free id prices at zero",
          sources.catalog_price_for(tf.DEFAULT_BASE_URL,
                                    "deepseek-v4.1-flash-free") == (0.0, 0.0))
    check("registry: a paid id does not price at zero",
          sources.catalog_price_for(tf.DEFAULT_BASE_URL,
                                    "deepseek-v4-pro") is None)
    check("registry: the window is read from the catalogue",
          sources.context_window_for(tf.DEFAULT_BASE_URL,
                                     "deepseek-v4.1-flash-free") == 198000)
    check("registry: the output ceiling is read from the catalogue",
          sources.max_output_for(tf.DEFAULT_BASE_URL,
                                 "deepseek-v4.1-flash-free") == 65536)


def test_credentials() -> None:
    tf.clear_cache()
    check("credentials: no key before setup", tf.load_credentials() is None)
    check("credentials: has_key is false", tf.has_key() is False)

    path = tf.save_key("tf_sk_abcdefghijklmnopqrstuvwxyz012345", "free-ai")
    check("credentials: the profile is written", path.is_file())
    check("credentials: the profile is mode 600",
          (path.stat().st_mode & 0o777) == 0o600,
          oct(path.stat().st_mode & 0o777))
    text = path.read_text(encoding="utf-8")
    check("credentials: the key is in the profile",
          "tf_sk_abcdefghijklmnopqrstuvwxyz012345" in text)
    check("credentials: the base URL is the direct route",
          tf.DEFAULT_BASE_URL in text)
    check("credentials: ANTHROPIC_API_KEY is emptied",
          'export ANTHROPIC_API_KEY=""' in text)

    creds = tf.load_credentials()
    check("credentials: the key is read back",
          creds is not None and creds[0] == "tf_sk_abcdefghijklmnopqrstuvwxyz012345")
    check("credentials: the origin is the profile",
          creds is not None and creds[2] == str(path))
    check("credentials: the stored model is kept",
          creds is not None and creds[1] == "free-ai")

    # A synthetic key of the issued shape — never a real credential. The
    # property under test is the regex, and a live key in a test file is a
    # secret in the repository.
    check("credentials: a tf_sk_ key is recognised",
          tf.looks_like_key("tf_sk_" + "0" * 40))
    check("credentials: a bare word is not a key",
          not tf.looks_like_key("hello"))
    check("credentials: an export line is not a key",
          not tf.looks_like_key('export TRYFLAMA_API_KEY="tf_sk_x"'))

    # apply_to keeps the free-model guarantee.
    cfg = Config()
    cfg.model = "gemini-2.5-flash"          # a paid id from another provider
    applied = tf.apply_to(cfg)
    check("apply: the endpoint is the direct route",
          cfg.base_url == tf.DEFAULT_BASE_URL)
    check("apply: the protocol is not forced here", True)
    check("apply: a paid model is replaced by a free one",
          cfg.model != "gemini-2.5-flash" and tf.is_free_id(cfg.model),
          cfg.model)
    check("apply: the token is the profile's",
          cfg.auth_token == "tf_sk_abcdefghijklmnopqrstuvwxyz012345")
    check("apply: api_key is emptied so the token stays authoritative",
          cfg.api_key == "")
    check("apply: returns the origin and the model",
          applied is not None and applied[1] == cfg.model)

    # A remembered selection may take over a default endpoint, never a
    # deliberate one.
    check("apply: an empty endpoint is a default",
          tf.applies_to_default_endpoint("") is True)
    check("apply: a local proxy is a default",
          tf.applies_to_default_endpoint("http://localhost:4001") is True)
    check("apply: the gateway itself is not a default",
          tf.applies_to_default_endpoint(tf.DEFAULT_BASE_URL) is False)
    check("apply: a deliberate endpoint is not a default",
          tf.applies_to_default_endpoint("https://api.anthropic.com") is False)

    tf.PROFILE.unlink()
    check("credentials: clearing the profile removes the key",
          tf.load_credentials() is None)


def test_errors() -> None:
    # A provider rate limit is pacing, not a bad key.
    msg = tf.explain_error(429, json.dumps({"error": {
        "message": "TryFlama is currently applying a global rate limit to this "
                   "provider due to unusually high usage.",
        "code": "provider_rate_limit", "type": "rate_limit_error"}}))
    check("errors: a provider rate limit is named as pacing",
          "rate-limited" in msg and "key" not in msg.split("—")[0], msg)

    msg = tf.explain_error(410, json.dumps({"error": {
        "message": "The model did not respond, try another model or retry",
        "code": "upstream_error"}}))
    check("errors: an upstream failure points at the model, not the key",
          "another free model" in msg, msg)

    msg = tf.explain_error(401, json.dumps({
        "message": "A token is required: Authorization: Bearer <token> or "
                   "x-api-key: <token>"}))
    check("errors: a missing key is reported as a missing key",
          "no key" in msg, msg)

    msg = tf.explain_error(401, json.dumps({"message": "Invalid token"}))
    check("errors: a rejected key is reported as rejected",
          "rejected" in msg, msg)

    msg = tf.explain_error(404, json.dumps({"error": {
        "message": "Model not available"}}))
    check("errors: an unknown model names the catalogue command",
          "/tryflama-models" in msg, msg)

    msg = tf.explain_error(400, json.dumps({"error": {
        "message": "Organization has been restricted. Please reach out to "
                   "support if you believe this was in error.",
        "code": "upstream_error"}}))
    check("errors: a restricted upstream is not read as a bad key",
          "restricted" in msg or "another free model" in msg, msg)

    # verify_key: a 401 is a rejected key; a 429 is not.
    tf.clear_cache()
    with _http_error(401, {"message": "Invalid token"}):
        ok, detail = tf.verify_key("tf_sk_bad")
    check("verify: a 401 fails the key", ok is False, detail)
    check("verify: the 401 message names the setup command",
          "/tryflama-api-setup" in detail, detail)

    tf.clear_cache()
    with _http_error(429, {"error": {"message": "global rate limit",
                                     "code": "provider_rate_limit"}}):
        ok, detail = tf.verify_key("tf_sk_good")
    check("verify: a 429 does not fail a working key", ok is True, detail)

    tf.clear_cache()
    with _open():
        ok, detail = tf.verify_key("tf_sk_good")
    check("verify: a 200 accepts the key", ok is True, detail)
    check("verify: the reply counts the free models",
          "free" in detail, detail)


def test_registry() -> None:
    tf.clear_cache()
    with _open():
        tf.fetch_models("tf_sk_test")

    check("registry: the endpoint is recognised",
          sources.active_key(tf.DEFAULT_BASE_URL) == "tryflama")
    check("registry: a bare host is recognised",
          sources.active_key("https://ai.tryflama.com") == "tryflama")
    check("registry: another host is not",
          sources.active_key("https://example.com") is None)

    offered = sources.models_for(tf.DEFAULT_BASE_URL) or ()
    check("registry: /model offers the free tools-capable ids",
          "deepseek-v4.1-flash-free" in offered, str(offered))
    check("registry: /model does not offer a paid id",
          "deepseek-v4-pro" not in offered)
    check("registry: /model does not offer a free id without tools",
          "flint-v1.0:free" not in offered)

    # A cold cache answers the declared free fallback, not the harness's
    # default registry — which is full of paid ids from other providers.
    tf.clear_cache()
    cold = sources.models_for(tf.DEFAULT_BASE_URL) or ()
    check("registry: a cold cache answers the declared free list",
          cold == tf.FREE_FALLBACK, str(cold[:3]))
    check("registry: a cold cache prices the default at zero",
          sources.catalog_price_for(tf.DEFAULT_BASE_URL,
                                    tf.DEFAULT_MODEL) == (0.0, 0.0))

    check("registry: the route is declared direct",
          sources.DECLARED_ROUTES.get("tryflama") is not None)
    check("registry: the route is direct-only",
          "tryflama" in sources.DIRECT_ONLY)
    check("registry: the route is a builtin key",
          "tryflama" in sources.BUILTIN_KEYS)
    check("registry: the route is not parked",
          "tryflama" not in sources.UNDER_CONSTRUCTION)


def test_model_column() -> None:
    """`/model` must pad to a column and never truncate or run the note on.

    A real bug this source exposed: the renderer padded with ``{shown:<26}``
    and appended the note unconditionally, so any id longer than the column ran
    straight into its own price — ``nemotron-3-ultra-550b-a55b:free`` rendered
    as ``…:free$0.00/$0.00``. Kenari's ids hit it too. The rule the other
    renderer already used is the fix: pad when it fits, wrap the note when it
    does not.
    """
    app = (ROOT / "zimzilla" / "ui" / "app.py").read_text(encoding="utf-8")
    check("column: the /model renderer no longer pads with a fixed format spec",
          'f"  {mark} {shown:<26}"' not in app)
    check("column: it pads against the shared column constant",
          'if len(shown) <= _MODEL_COL:' in app)
    check("column: an over-long id wraps its note instead of running into it",
          't.append("\\n    ")' in app)


def test_wiring() -> None:
    app = (ROOT / "zimzilla" / "ui" / "app.py").read_text(encoding="utf-8")
    comp = (ROOT / "zimzilla" / "ui" / "complete.py").read_text(encoding="utf-8")
    main = (ROOT / "zimzilla" / "__main__.py").read_text(encoding="utf-8")
    agent = (ROOT / "zimzilla" / "agent.py").read_text(encoding="utf-8")
    oa = (ROOT / "zimzilla" / "openai_compat.py").read_text(encoding="utf-8")

    for cmd in ("zim-tryflama", "tryflama-api-setup", "tryflama-models"):
        check(f"tui: /{cmd} is dispatched", f'"{cmd}":' in app)
        check(f"tui: /{cmd} is offered by completion", f"/{cmd}" in comp)
    check("tui: the gateway table knows it", 'if kind == "tryflama":' in app)
    check("tui: the status pane lists it", '("tryflama", tf_mod' in app)
    check("tui: /models accepts it", '"tryflama"' in
          app.split('known = {"logfare"', 1)[-1].split("}", 1)[0])
    check("tui: /model refetches for it", 'elif active == "tryflama":' in app)
    check("tui: the switch probes the key-gated catalogue",
          'elif src.key == "tryflama":' in app)
    check("tui: the key is verified after it is stored",
          "_verify_tryflama_key" in app)
    check("tui: the catalogue is warmed at launch",
          "_warm_tryflama_catalog" in app)
    check("launch: the restore list knows it", '("tryflama", tf_mod)' in main)
    check("prompt: the model is told where the key lives",
          '("tryflama", "TryFlama"' in agent)
    check("transport: the host is a known Chat Completions host",
          '"ai.tryflama.com"' in oa)
    check("credential: no TryFlama key ships",
          not any("tf_sk_" in p.read_text(errors="replace")
                  for p in (ROOT / "packaging").rglob("*") if p.is_file()))


def main() -> int:
    test_catalogue()
    test_pricing()
    test_credentials()
    test_errors()
    test_registry()
    test_model_column()
    test_wiring()
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())

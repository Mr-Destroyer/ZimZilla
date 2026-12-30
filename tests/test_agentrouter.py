"""Regression suite for the AgentRouter source.

Run:  python tests/test_agentrouter.py   (from an activated venv)

Protects what is particular about this provider, all of it measured against the
live host on 2026-12-30 rather than assumed:

* **The relay routes gate on client identity, not just the key.** A request
  whose ``User-Agent`` the gateway does not recognise is refused with a 401
  that reads exactly like a bad credential. ``RELAY_HEADERS`` carries the
  accepted string, and it is declared on the *route* as well as in the module
  so the switch path and the turn path send the same one — a header that lived
  only in the module was missing from the first turn, which is the bug this
  suite exists to keep fixed.
* **The pricing catalog is not a permission list.** ``/api/pricing`` is public
  and filtered by the caller's *group*; ``/v1/models`` is key-gated and
  client-gated and is the only route that says what this account can call.
  Measured: the catalog listed five models while the account could reach one.
  ``served_ids`` reads the second, and an unknown answer must not empty the
  list.
* **The price is a ratio, not a dollar figure.** ``model_ratio`` is a
  multiplier on the site's base rate, which ``/api/status`` publishes as
  ``quota_per_unit``. ``price_for`` returns the gateway's own dollars per
  million tokens, so ``/model`` bills at the real rate instead of this
  harness's estimate.
* **The balance is two routes, not one.** ``subscription`` reports the total
  quota and ``usage`` reports what has been spent; reading either alone gives
  the wrong number.
* **The error shapes are not interchangeable.** A 401 can mean "bad key" or
  "refused client", a 503 can mean "no channel in your group", and a 400 can
  mean "this model is Responses-only". Each has its own sentence.
* **The key never ships.** ``~/.zimzilla/agentrouter/source`` is written by
  ``/agentrouter-api-setup`` and nothing in this repository contains a
  credential.

No test here touches the network: every fetch is served by a stub urlopen.
"""

from __future__ import annotations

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


#: The pricing catalog as the live host returned it on 2026-12-30, trimmed to
#: the fields the parser reads. Note that four of the five entries are NOT
#: enabled for the ``default`` group — that is the whole point of the served
#: filter, and it is why this fixture is not "five usable models".
CATALOG = {
    "success": True,
    "group_ratio": {"default": 1},
    "usable_group": {"": "用户分组", "default": "默认分组"},
    "data": [
        {"model_name": "deepseek-v4.1-flash", "quota_type": 0,
         "model_ratio": 4, "model_price": 0, "completion_ratio": 4,
         "enable_groups": ["svip", "test", "core", "default", "probation"],
         "supported_endpoint_types": ["openai", "anthropic"]},
        {"model_name": "gemini-4-carbon", "quota_type": 0,
         "model_ratio": 2, "model_price": 0, "completion_ratio": 5,
         "enable_groups": ["neon", "svip", "test", "core", "core1"],
         "supported_endpoint_types": ["gemini", "openai"]},
        {"model_name": "gemini-4-neon", "quota_type": 0,
         "model_ratio": 2, "model_price": 0, "completion_ratio": 5,
         "enable_groups": ["core1", "neon", "svip", "test", "core"],
         "supported_endpoint_types": ["gemini", "openai"]},
        {"model_name": "gpt-6.3-astra", "quota_type": 0,
         "model_ratio": 1, "model_price": 0, "completion_ratio": 1,
         "enable_groups": ["core1", "svip", "test"],
         "supported_endpoint_types": ["openai"]},
        {"model_name": "gemini-4-neon1", "quota_type": 0,
         "model_ratio": 0.5, "model_price": 0, "completion_ratio": 1,
         "enable_groups": ["neon", "test"],
         "supported_endpoint_types": ["gemini", "openai"]},
        # malformed rows the parser must drop
        "not-a-row",
        {"no_name": True},
        {"model_name": "   "},
    ],
}

#: What ``/v1/models`` returned for the ``default``-group key: one id, not five.
SERVED = {"success": True, "data": [
    {"id": "deepseek-v4.1-flash", "object": "model", "owned_by": "custom",
     "supported_endpoint_types": ["openai", "anthropic"]},
]}

STATUS = {"data": {"quota_per_unit": 500_000, "display_in_currency": True,
                   "price": 7.3, "usd_exchange_rate": 7.12}}

SUBSCRIPTION = {"object": "billing_subscription", "has_payment_method": True,
                "soft_limit_usd": 1, "hard_limit_usd": 1,
                "system_hard_limit_usd": 1, "access_until": 0}

USAGE = {"object": "list", "total_usage": 0}

IDS = ["deepseek-v4.1-flash", "gemini-4-carbon", "gemini-4-neon",
       "gpt-6.3-astra", "gemini-4-neon1"]


class _Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _router(pricing=None, served=None, status=None, sub=None, usage=None,
            error=None, served_error=None):
    """A urlopen stub that answers each route with its own payload.

    Routing by URL rather than returning one body for everything is what lets a
    test assert that the *right* route was read — the served filter and the
    price column come from different endpoints, and a stub that answered both
    with the same body would pass while the code read the wrong one.

    ``served_error`` fails only the ``/v1/models`` route, which is how a test
    says "the catalog is fine but the permission probe is not" — the case where
    the filter must be skipped rather than emptying the list.
    """
    def _open(req, timeout=None):
        if error is not None:
            raise error
        url = req.full_url
        if url.endswith("/api/pricing"):
            return _Resp(json.dumps(pricing if pricing is not None
                                    else CATALOG).encode())
        if url.endswith("/v1/models"):
            if served_error is not None:
                raise served_error
            return _Resp(json.dumps(served if served is not None
                                    else SERVED).encode())
        if url.endswith("/api/status"):
            return _Resp(json.dumps(status if status is not None
                                    else STATUS).encode())
        if url.endswith("/billing/subscription"):
            return _Resp(json.dumps(sub if sub is not None
                                    else SUBSCRIPTION).encode())
        if url.endswith("/billing/usage"):
            return _Resp(json.dumps(usage if usage is not None
                                    else USAGE).encode())
        raise AssertionError(f"unexpected URL: {url}")
    return _open


def _capture(pricing=None, served=None):
    """A stub that records every request it was asked to make."""
    seen: list[dict] = []

    def _open(req, timeout=None):
        seen.append({
            "url": req.full_url,
            "method": req.get_method(),
            "headers": {k.lower(): v for k, v in req.header_items()},
        })
        url = req.full_url
        if url.endswith("/v1/models"):
            body = served if served is not None else SERVED
        elif url.endswith("/api/status"):
            body = STATUS
        else:
            body = pricing if pricing is not None else CATALOG
        return _Resp(json.dumps(body).encode())

    return seen, _open


def _http_error(code: int, body: str = "") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "u", code, "err", {}, io.BytesIO(body.encode()))


def _reset(mod) -> None:
    mod.clear_cache()
    mod._BASE_RATE = None


# ---------------------------------------------------------------------------

def test_parser_reads_the_ratio_and_drops_junk() -> None:
    from zimzilla import agentrouter as ar

    models = ar._parse_models(CATALOG, base_rate=2.0)
    by_id = {m.id: m for m in models}
    check("parse: every well-formed row kept", len(models) == len(IDS),
          str(len(models)))
    check("parse: malformed rows dropped", set(by_id) == set(IDS),
          str(sorted(by_id)))

    ds = by_id["deepseek-v4.1-flash"]
    check("parse: model_ratio carried", ds.model_ratio == 4.0,
          str(ds.model_ratio))
    check("parse: completion_ratio carried", ds.completion_ratio == 4.0,
          str(ds.completion_ratio))
    # ratio 4 * base rate 2 * group ratio 1 = $8 in, * completion 4 = $32 out.
    check("parse: price_in is the ratio in dollars", ds.price_in == 8.0,
          str(ds.price_in))
    check("parse: price_out applies completion_ratio", ds.price_out == 32.0,
          str(ds.price_out))
    check("parse: endpoints carried",
          ds.endpoints == ("openai", "anthropic"), str(ds.endpoints))
    check("parse: groups carried", "default" in ds.groups, str(ds.groups))
    check("parse: priced is true when a ratio was read", ds.priced)

    # A missing ratio must not read as zero and mark the model free.
    sparse = ar._parse_models({"data": [{"model_name": "x"}]}, base_rate=2.0)
    check("parse: a missing ratio is not a zero price",
          sparse and not sparse[0].priced and not sparse[0].free,
          str(sparse[0].priced if sparse else None))

    check("parse: no entry is free — there is no free tier",
          not any(m.free for m in models))
    check("blurb: names the price and the window",
          "$8/$32" in ds.blurb and "131k ctx" in ds.blurb, ds.blurb)
    check("blurb: marks the probation group",
          "probation group" in ar._parse_models(
              {"data": [{"model_name": "p", "model_ratio": 1,
                         "enable_groups": ["probation"]}]})[0].blurb)


def test_base_rate_comes_from_the_status_route() -> None:
    from zimzilla import agentrouter as ar

    _reset(ar)
    with mock.patch("urllib.request.urlopen", _router()):
        rate = ar._base_rate()
    # quota_per_unit 500_000 -> 1_000_000 / 500_000 = 2 dollars per Mtok.
    check("rate: derived from quota_per_unit", rate == 2.0, str(rate))

    _reset(ar)
    with mock.patch("urllib.request.urlopen",
                    _router(status={"data": {"quota_per_unit": 250_000}})):
        rate = ar._base_rate()
    check("rate: a different quota scale is priced correctly", rate == 4.0,
          str(rate))

    _reset(ar)
    with mock.patch("urllib.request.urlopen",
                    _router(error=urllib.error.URLError("down"))):
        rate = ar._base_rate()
    check("rate: an unreachable status route falls back to 2.0", rate == 2.0,
          str(rate))


def test_catalog_is_public_and_the_url_is_right() -> None:
    from zimzilla import agentrouter as ar

    seen, opener = _capture()
    _reset(ar)
    with mock.patch("urllib.request.urlopen", opener):
        models, err = ar.fetch_models("")
    check("catalog: works with no key at all", models is not None and err == "",
          err)
    check("catalog: reads /api/pricing, not /v1/models",
          seen and seen[0]["url"] == "https://agentrouter.org/api/pricing",
          seen[0]["url"] if seen else "no request")
    check("catalog: no Authorization header without a key",
          "authorization" not in seen[0]["headers"],
          str(sorted(seen[0]["headers"])))

    seen, opener = _capture()
    _reset(ar)
    with mock.patch("urllib.request.urlopen", opener):
        ar.fetch_models("sk-test-key-abcdefghijklmnop")
    check("catalog: the key is sent when there is one",
          seen[0]["headers"].get("authorization")
          == "Bearer sk-test-key-abcdefghijklmnop",
          str(seen[0]["headers"].get("authorization")))


def test_served_filter_is_what_the_account_can_call() -> None:
    from zimzilla import agentrouter as ar

    _reset(ar)
    with mock.patch("urllib.request.urlopen", _router()):
        served = ar.served_ids("sk-test-key-abcdefghijklmnop")
    check("served: read from /v1/models", served == frozenset(
        {"deepseek-v4.1-flash"}), str(served))

    _reset(ar)
    with mock.patch("urllib.request.urlopen", _router()):
        models, err = ar.chat_models("sk-test-key-abcdefghijklmnop")
    check("served: the catalog is filtered to the reachable ids",
          [m.id for m in (models or [])] == ["deepseek-v4.1-flash"],
          str([m.id for m in (models or [])]))
    check("served: the four unreachable ids are gone",
          not any(m.id in ("gemini-4-carbon", "gemini-4-neon",
                           "gpt-6.3-astra", "gemini-4-neon1")
                  for m in (models or [])))

    # No key: the question cannot be answered, so the catalog is shown whole.
    _reset(ar)
    with mock.patch("urllib.request.urlopen", _router()):
        models, _ = ar.chat_models("")
    check("served: no key means no filter, not an empty list",
          [m.id for m in (models or [])] == IDS,
          str([m.id for m in (models or [])]))

    # A failed probe must not empty the list either.
    _reset(ar)
    with mock.patch("urllib.request.urlopen",
                    _router(served={"success": False})):
        models, _ = ar.chat_models("sk-test-key-abcdefghijklmnop")
    check("served: an unreadable reply means no filter",
          [m.id for m in (models or [])] == IDS,
          str([m.id for m in (models or [])]))

    _reset(ar)
    with mock.patch("urllib.request.urlopen",
                    _router(served_error=urllib.error.URLError("down"))):
        models, _ = ar.chat_models("sk-test-key-abcdefghijklmnop")
    check("served: an unreachable host means no filter",
          [m.id for m in (models or [])] == IDS,
          str([m.id for m in (models or [])]))


def test_served_request_carries_the_client_user_agent() -> None:
    """The served probe is client-gated too — without the UA it 401s."""
    from zimzilla import agentrouter as ar

    seen, opener = _capture()
    _reset(ar)
    with mock.patch("urllib.request.urlopen", opener):
        ar.served_ids("sk-test-key-abcdefghijklmnop")
    models_req = next((r for r in seen if r["url"].endswith("/v1/models")),
                      None)
    check("served: the request was made", models_req is not None)
    check("served: carries the accepted User-Agent",
          models_req is not None
          and models_req["headers"].get("user-agent") == ar.CLIENT_UA,
          str(models_req["headers"].get("user-agent") if models_req else None))


def test_price_for_is_the_gateways_own_rate() -> None:
    from zimzilla import agentrouter as ar
    from zimzilla import sources as s

    _reset(ar)
    with mock.patch("urllib.request.urlopen", _router()):
        models, _ = ar.fetch_models("")
    check("price: deepseek is $8/$32 per Mtok",
          ar.price_for("deepseek-v4.1-flash", models) == (8.0, 32.0),
          str(ar.price_for("deepseek-v4.1-flash", models)))
    check("price: gpt-6.3-astra is $2/$2",
          ar.price_for("gpt-6.3-astra", models) == (2.0, 2.0),
          str(ar.price_for("gpt-6.3-astra", models)))
    check("price: an unknown id is None",
          ar.price_for("nope", models) is None)

    # The registry must prefer the gateway's rate over the estimate table,
    # which has never heard of these ids and would bill them at DEFAULT_PRICE.
    warm = s.catalog_price_for(ar.API_BASE_URL, "deepseek-v4.1-flash")
    check("price: the registry reports the gateway's rate",
          warm == (8.0, 32.0), str(warm))
    _reset(ar)
    cold = s.catalog_price_for(ar.API_BASE_URL, "deepseek-v4.1-flash")
    check("price: a cold cache falls back rather than inventing a rate",
          cold is None or cold != (8.0, 32.0), str(cold))


def test_balance_is_two_routes() -> None:
    from zimzilla import agentrouter as ar

    _reset(ar)
    with mock.patch("urllib.request.urlopen", _router()):
        payload, err = ar.account("sk-test-key-abcdefghijklmnop")
    check("balance: read without error", payload is not None and err == "", err)
    check("balance: total comes from subscription",
          payload and payload["total_usd"] == 1.0, str(payload))
    check("balance: used comes from usage, in 0.01 dollar units",
          payload and payload["used_usd"] == 0.0, str(payload))
    check("balance: the balance is total minus used",
          payload and payload["balance_usd"] == 1.0, str(payload))

    # `total_usage` is in 0.01 dollar units — the OpenAI-compatible convention
    # this route copies. 12.16 is $0.1216 spent, not $12.16.
    _reset(ar)
    with mock.patch("urllib.request.urlopen",
                    _router(usage={"object": "list", "total_usage": 12.16})):
        payload, _ = ar.account("sk-test-key-abcdefghijklmnop")
    check("balance: a spent account reports the remainder",
          payload and abs(payload["balance_usd"] - 0.8784) < 1e-9,
          str(payload))
    check("balance: the line names both figures",
          "balance $0.88" in ar.balance_line(payload)
          and "spent" in ar.balance_line(payload),
          ar.balance_line(payload))

    _reset(ar)
    with mock.patch("urllib.request.urlopen",
                    _router(sub={"error": {"message": "no quota"}})):
        payload, err = ar.account("sk-test-key-abcdefghijklmnop")
    check("balance: an error inside a 200 is a failure",
          payload is None and "no quota" in err, err)

    check("balance: no key is reported, not raised",
          ar.account("") == (None, "no key"))


def test_verify_key_proves_the_credential() -> None:
    from zimzilla import agentrouter as ar

    _reset(ar)
    with mock.patch("urllib.request.urlopen", _router()):
        ok, detail = ar.verify_key("sk-test-key-abcdefghijklmnop")
    check("verify: a good key is accepted", ok, detail)
    check("verify: the balance is in the detail", "balance $1.00" in detail,
          detail)

    _reset(ar)
    with mock.patch("urllib.request.urlopen",
                    _router(error=_http_error(401, '{"error":{}}'))):
        ok, detail = ar.verify_key("sk-bogus")
    check("verify: a rejected key is False", not ok, detail)
    check("verify: the detail says 'key rejected' — the switch guard reads it",
          "key rejected" in detail, detail)

    _reset(ar)
    with mock.patch("urllib.request.urlopen",
                    _router(error=urllib.error.URLError("down"))):
        ok, detail = ar.verify_key("sk-test-key-abcdefghijklmnop")
    check("verify: an unreachable host is False", not ok, detail)

    check("verify: no key is False", ar.verify_key("") == (False, "no key"))


def test_error_shapes_are_distinguished() -> None:
    from zimzilla import agentrouter as ar

    client = ar.explain_error(401, json.dumps({
        "error": {"message": "unauthorized client detected"},
        "type": "unauthorized_client_error"}))
    check("error: a refused client is not called a bad key",
          "refused this client" in client and "User-Agent" in client, client)

    key = ar.explain_error(401, json.dumps({
        "error": {"message": "无效的令牌", "type": "new_api_error"}}))
    check("error: a bad key is called a bad key", "key rejected" in key, key)

    nochan = ar.explain_error(503, json.dumps({
        "error": {"message": "当前分组 default 下对于模型 gemini-4-carbon "
                             "无可用渠道 (request id: x)",
                  "type": "new_api_error"}}))
    check("error: a group with no channel is named as such",
          "no channel" in nochan and "retrying will not clear it" in nochan,
          nochan)

    resp = ar.explain_error(400, json.dumps({
        "error": {"message": "模型 gpt-6.3-astra 不支持 /v1/chat/completions "
                             "接口，请改用 /v1/responses（OpenAI Responses API）。",
                  "type": "new_api_error"}}))
    check("error: a Responses-only model is named as such",
          "Responses API only" in resp, resp)

    budget = ar.explain_error(402, json.dumps({
        "error": {"message": "Budget pool quota has been exhausted"}}))
    check("error: a spent daily batch names the release times",
          "02:00 and 11:00 UTC" in budget, budget)

    check("error: a 429 is a rate limit",
          "rate limited" in ar.explain_error(429, ""))
    check("error: a 404 is an unknown model id",
          "unknown model id" in ar.explain_error(404, ""))


def test_profile_round_trip_and_mode() -> None:
    from zimzilla import agentrouter as ar

    with tempfile.TemporaryDirectory() as tmp:
        profile = Path(tmp) / "agentrouter" / "source"
        with mock.patch.object(ar, "PROFILE", profile):
            path = ar.save_key("sk-test-key-abcdefghijklmnop", "deepseek-v4.1-flash")
            check("profile: written where expected", path == profile, str(path))
            mode = stat.S_IMODE(os.stat(profile).st_mode)
            check("profile: mode 600", mode == 0o600, oct(mode))
            text = profile.read_text()
            check("profile: carries the key", "sk-test-key" in text)
            check("profile: names the upstream, not a proxy",
                  'ANTHROPIC_BASE_URL="https://agentrouter.org/v1"' in text,
                  text.splitlines()[2] if len(text.splitlines()) > 2 else "")
            check("profile: keeps the model", "deepseek-v4.1-flash" in text)

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ANTHROPIC_BASE_URL", None)
                os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
                os.environ.pop("ANTHROPIC_API_KEY", None)
                with mock.patch.object(ar, "CLAUDE_SOURCE",
                                       Path(tmp) / "nope"):
                    creds = ar.load_credentials()
            check("profile: reads back", creds is not None
                  and creds[0] == "sk-test-key-abcdefghijklmnop", str(creds))
            check("profile: the origin is the path, never the key",
                  creds is not None and creds[2] == str(profile),
                  creds[2] if creds else "")


def test_apply_to_sets_the_required_headers() -> None:
    """The turn path must carry the User-Agent, or every turn is a 401."""
    from zimzilla import agentrouter as ar
    from zimzilla.config import Config

    with tempfile.TemporaryDirectory() as tmp:
        profile = Path(tmp) / "agentrouter" / "source"
        with mock.patch.object(ar, "PROFILE", profile), \
                mock.patch.object(ar, "CLAUDE_SOURCE", Path(tmp) / "nope"), \
                mock.patch.dict(os.environ, {}, clear=False):
            for var in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN",
                        "ANTHROPIC_API_KEY"):
                os.environ.pop(var, None)
            ar.save_key("sk-test-key-abcdefghijklmnop", "deepseek-v4.1-flash")
            cfg = Config()
            cfg.api_key = "stale-key-from-another-provider"
            applied = ar.apply_to(cfg)
            check("apply: returns the origin and model", applied is not None,
                  str(applied))
            check("apply: points at the upstream",
                  cfg.base_url == ar.API_BASE_URL, cfg.base_url)
            check("apply: carries the token", cfg.auth_token
                  == "sk-test-key-abcdefghijklmnop")
            check("apply: clears a stale api_key", cfg.api_key == "")
            check("apply: sets the required User-Agent",
                  cfg.extra_headers.get("User-Agent") == ar.CLIENT_UA,
                  str(cfg.extra_headers))
            check("apply: lands on the DeepSeek default",
                  cfg.model == "deepseek-v4.1-flash", cfg.model)


def test_the_route_declares_the_headers() -> None:
    """The switch path builds cfg from the route, so the route must carry them."""
    from zimzilla import agentrouter as ar
    from zimzilla import sources as s

    route = s.DECLARED_ROUTES.get("agentrouter")
    check("route: declared", route is not None)
    check("route: base URL is the /v1 relay",
          route is not None and route.base_url == ar.API_BASE_URL,
          route.base_url if route else "")
    check("route: carries the required User-Agent",
          route is not None
          and route.headers.get("User-Agent") == ar.CLIENT_UA,
          str(route.headers if route else None))
    check("route: the module and the route agree",
          route is not None and route.headers == ar.RELAY_HEADERS,
          f"{route.headers if route else None} vs {ar.RELAY_HEADERS}")


def test_sources_registry_wiring() -> None:
    from zimzilla import agentrouter as ar
    from zimzilla import sources as s

    check("registry: direct-only", "agentrouter" in s.DIRECT_ONLY)
    check("registry: has a declared route",
          "agentrouter" in s.DECLARED_ROUTES)
    check("registry: has a declared model list",
          "agentrouter" in s.MODELS_BY_KEY)
    check("registry: is a launch candidate",
          "agentrouter" in s.LAUNCH_ORDER)
    # `switchable` only offers a source that has a credential, so the test has
    # to supply one — asserting it without a key would be asserting that the
    # machine happens to have one, which is not a property of the code.
    with mock.patch.object(ar, "load_credentials",
                           return_value=("sk-test-key-abcdefghijklmnop",
                                         ar.DEFAULT_MODEL, "test")):
        check("registry: is switchable once a key exists",
              "agentrouter" in s.switchable())
    check("registry: is a builtin key", "agentrouter" in s.BUILTIN_KEYS)
    check("registry: identified by host",
          s.active_key(ar.API_BASE_URL) == "agentrouter",
          str(s.active_key(ar.API_BASE_URL)))
    check("registry: the mirror is the same source",
          s.active_key("https://ps.air-outer.com/v1") == "agentrouter",
          str(s.active_key("https://ps.air-outer.com/v1")))
    check("registry: a foreign host is not this source",
          s.active_key("https://api.openai.com/v1") != "agentrouter")

    # The declared fallback must not name ids the gateway does not serve: the
    # docs list six more, and every one of them answers 503 no-channel.
    declared = s.MODELS_BY_KEY["agentrouter"]
    check("registry: the declared list is the catalog's, not the docs'",
          "claude-opus-5" not in declared
          and "gpt-5.6-sol" not in declared
          and "glm-5.3" not in declared
          and "deepseek-v4-flash" not in declared,
          str(declared))
    check("registry: the default model is in the declared list",
          ar.DEFAULT_MODEL in declared, ar.DEFAULT_MODEL)


def test_the_key_never_ships() -> None:
    """A real key belongs in ~/.zimzilla, never in the tree."""
    import re as _re
    # An AgentRouter token is ``sk-`` followed by a long alphanumeric body.
    pattern = _re.compile(r"sk-[A-Za-z0-9]{40,}")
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
    test_parser_reads_the_ratio_and_drops_junk()
    test_base_rate_comes_from_the_status_route()
    test_catalog_is_public_and_the_url_is_right()
    test_served_filter_is_what_the_account_can_call()
    test_served_request_carries_the_client_user_agent()
    test_price_for_is_the_gateways_own_rate()
    test_balance_is_two_routes()
    test_verify_key_proves_the_credential()
    test_error_shapes_are_distinguished()
    test_profile_round_trip_and_mode()
    test_apply_to_sets_the_required_headers()
    test_the_route_declares_the_headers()
    test_sources_registry_wiring()
    test_the_key_never_ships()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())

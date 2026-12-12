"""Regression suite for the first run — what a new operator meets with no key.

Run:  .venv/bin/python tests/test_first_run.py

The operator asked for the no-key first turn to be fixed. What was wrong was
not that the turn failed — it cannot succeed — but *what it said*:

    authentication failed — check ANTHROPIC_AUTH_TOKEN / ANTHROPIC_API_KEY
    (or OPENAI_API_KEY).

Every word of that is true and none of it is useful. A person who has just run
the installer has exported neither variable, has never heard of either, and the
command that actually fixes it — ``/logfare-api-setup`` — is not mentioned. It
also reads as a *rejected* key rather than an absent one, which sends them to
re-check a credential that does not exist.

What this pins:

1. **The question is asked of the source, not the environment.**
   ``cfg.api_key_present`` reads ``ANTHROPIC_AUTH_TOKEN``/``ANTHROPIC_API_KEY``.
   A key stored by ``/logfare-api-setup`` lives in a profile the *launcher*
   sources, so a session started without the launcher has none in the
   environment while the route is perfectly set up. ``credential_state`` asks
   the module that owns the credential, and both cases are asserted here —
   because getting this wrong in the other direction (refusing a working route)
   is worse than the bug being fixed.

2. **The message names the command.** For every source that has one, the
   first-run text contains the exact command that stores its key, and the two
   routes that need no key at all are offered as the way to start immediately.

3. **A turn with no credential spends nothing.** No request is made, the turn
   is not counted, and the user message is not appended — so the history keeps
   its alternation and the prompt is not lost.

4. **A route that needs no key is never refused.** Flex and AntSeed answer with
   no credential; a preflight that blocked them would break two working routes.

5. **An unknown endpoint is left alone.** A custom ``--base-url`` may need no
   credential, and refusing to send on that guess would break a working setup.
   The upstream's own 401 is the authority there.

6. **The 401 message names the command too.** A key that is present but wrong
   is a different state from one that is absent, and both used to produce the
   same useless sentence.

No network: every case is decided from files and environment variables, and the
turn test asserts that nothing was sent.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from zimzilla import sources as sources_mod  # noqa: E402
from zimzilla.agent import Agent  # noqa: E402
from zimzilla.config import Config  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    RESULTS.append((name, ok, extra))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {extra}")


#: Every variable the credential readers consult. Cleared for the whole run, not
#: per case: the SDK and the profile readers both fall back to these, so a
#: developer's own exported key would make "no credential" untestable.
_ENV_VARS = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
             "OPENAI_API_KEY", "OPENAI_BASE_URL", "ZIMZILLA_HOME")


def _clean_env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _ENV_VARS}
    env["ZIMZILLA_HOME"] = str(home)
    return env


def _cfg(tmp: Path, base_url: str = "https://logfare.ai/v1",
         token: str | None = None) -> Config:
    cfg = Config.from_env(workdir=tmp, base_url=base_url, auth_token=token)
    cfg.state_dir = tmp / "state"
    return cfg


# ---------------------------------------------------------------------------
# 1 — the question is asked of the source
# ---------------------------------------------------------------------------

def test_credential_state_reads_the_profile_not_the_environment() -> None:
    """A key in a profile counts, even with nothing exported.

    This is the case the old check got wrong: ``api_key_present`` is False for
    a session started without the launcher, so the boot screen said MISSING for
    a route that was set up and the first turn was refused before it was sent.
    """
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / "home"
        home.mkdir()
        profile = home / "logfare" / "source"
        profile.parent.mkdir(parents=True)
        profile.write_text(
            'export ANTHROPIC_BASE_URL="https://logfare.ai/v1"\n'
            'export ANTHROPIC_AUTH_TOKEN="lfu_testkey1234567890"\n',
            encoding="utf-8")

        with mock.patch.dict(os.environ, _clean_env(home), clear=True):
            key, present = sources_mod.credential_state("https://logfare.ai/v1")
            check("state: the source is identified", key == "logfare", str(key))
            check("state: a key in the profile counts as present", present)

            # And the environment-only check disagrees, which is the whole
            # reason this function exists.
            cfg = _cfg(Path(td), token=None)
            check("state: cfg.api_key_present is False for the same route",
                  not cfg.api_key_present)

            agent = Agent(cfg)
            check("state: so the preflight stays quiet",
                  agent.missing_credential() == "",
                  agent.missing_credential()[:60])


def test_credential_state_reports_a_missing_key() -> None:
    """No profile, nothing exported: the route has no credential."""
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / "home"
        home.mkdir()
        with mock.patch.dict(os.environ, _clean_env(home), clear=True):
            # The shipped Logfare profile is a template, so it must not count.
            key, present = sources_mod.credential_state("https://logfare.ai/v1")
            check("state: the source is still identified", key == "logfare", str(key))
            check("state: a template profile is not a credential", not present)


def test_credential_state_never_refuses_a_keyless_route() -> None:
    """Flex and AntSeed answer with no credential; they must not be blocked."""
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / "home"
        home.mkdir()
        with mock.patch.dict(os.environ, _clean_env(home), clear=True):
            for url, name in (
                ("https://eu.api.flex.ai/api/playground/chat", "flex"),
                ("http://localhost:8377", "antseed"),
            ):
                key, present = sources_mod.credential_state(url)
                check(f"keyless: {name} is recognised", key == name, str(key))
                check(f"keyless: {name} is never reported as missing", present)


def test_credential_state_leaves_an_unknown_endpoint_alone() -> None:
    """A custom --base-url may need no credential; the upstream decides."""
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / "home"
        home.mkdir()
        with mock.patch.dict(os.environ, _clean_env(home), clear=True):
            key, present = sources_mod.credential_state("https://custom.example/v1")
            check("unknown: no source is claimed", key is None, str(key))
            check("unknown: the turn is not refused on a guess", present)


# ---------------------------------------------------------------------------
# 2 — the message names the command
# ---------------------------------------------------------------------------

def test_setup_command_covers_every_source() -> None:
    """The command in the message must be one that exists.

    Two sources spell it differently from the ``/<key>-api-setup`` pattern and
    two have no key at all, so the table is explicit. A wrong command here
    sends a new operator to a command that does not exist, which is worse than
    saying nothing.
    """
    check("setup: logfare", sources_mod.setup_command("logfare")
          == "/logfare-api-setup <key>", sources_mod.setup_command("logfare"))
    check("setup: tokenjuice", sources_mod.setup_command("tokenjuice")
          == "/tokenjuice-api-setup <key>", sources_mod.setup_command("tokenjuice"))
    check("setup: crownllm uses its own spelling",
          sources_mod.setup_command("crownllm") == "/crownllm-api-key <key>",
          sources_mod.setup_command("crownllm"))
    check("setup: deepai uses its own spelling",
          sources_mod.setup_command("deepai") == "/deepai-api-setup <key>",
          sources_mod.setup_command("deepai"))
    check("setup: flex has no key to set",
          sources_mod.setup_command("flex") == "", sources_mod.setup_command("flex"))
    check("setup: antseed has no key to set",
          sources_mod.setup_command("antseed") == "",
          sources_mod.setup_command("antseed"))
    check("setup: an unknown endpoint invents nothing",
          sources_mod.setup_command(None) == "", sources_mod.setup_command(None))


def test_the_first_run_message_names_the_command_and_the_free_routes() -> None:
    """The message a new operator reads must be actionable."""
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / "home"
        home.mkdir()
        with mock.patch.dict(os.environ, _clean_env(home), clear=True):
            agent = Agent(_cfg(Path(td)))
            msg = agent.missing_credential()
            check("message: it is not empty", bool(msg), msg[:60])
            check("message: it names the setup command",
                  "/logfare-api-setup <key>" in msg, msg)
            check("message: it says where to get a key",
                  "logfare.ai" in msg, msg)
            check("message: it offers a route that needs no key",
                  "/zim-flex" in msg and "/zim-tokenjuice" in msg, msg)
            check("message: it does not read as a rejected key",
                  "rejected" not in msg.lower(), msg)
            check("message: it does not name a bare environment variable",
                  "ANTHROPIC_AUTH_TOKEN" not in msg, msg)


def test_the_message_names_the_route_that_is_actually_configured() -> None:
    """A session on another source must not be told to set a Logfare key."""
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / "home"
        home.mkdir()
        with mock.patch.dict(os.environ, _clean_env(home), clear=True):
            agent = Agent(_cfg(Path(td), base_url="https://api.inference.wandb.ai/v1"))
            msg = agent.missing_credential()
            check("route: the wandb command is named",
                  "/wandb-api-setup <key>" in msg, msg)
            check("route: the Logfare command is not",
                  "/logfare-api-setup" not in msg, msg)


# ---------------------------------------------------------------------------
# 3 — a turn with no credential spends nothing
# ---------------------------------------------------------------------------

def test_a_turn_with_no_credential_sends_nothing() -> None:
    """No request, no turn counted, no user message left dangling."""
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / "home"
        home.mkdir()
        with mock.patch.dict(os.environ, _clean_env(home), clear=True):
            agent = Agent(_cfg(Path(td)))

            async def run() -> list[dict]:
                return [ev async for ev in agent.run_turn("hello")]

            events = asyncio.run(run())
            check("turn: exactly one event", len(events) == 1, str(events))
            check("turn: it is an error", events[0].get("type") == "error",
                  str(events[0].get("type")))
            check("turn: it is flagged as setup, not a failure",
                  events[0].get("setup") is True, str(events[0].get("setup")))
            check("turn: the message names the command",
                  "/logfare-api-setup" in events[0].get("message", ""),
                  events[0].get("message", "")[:60])
            check("turn: the turn is not counted", agent.turn_count == 0,
                  str(agent.turn_count))
            check("turn: the user message is not appended",
                  agent.messages == [], str(agent.messages))


def test_a_turn_on_a_keyless_route_is_not_refused() -> None:
    """Flex answers with no credential, so the preflight must let it through."""
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / "home"
        home.mkdir()
        with mock.patch.dict(os.environ, _clean_env(home), clear=True):
            agent = Agent(_cfg(
                Path(td), base_url="https://eu.api.flex.ai/api/playground/chat"))
            check("keyless turn: the preflight is quiet",
                  agent.missing_credential() == "",
                  agent.missing_credential()[:60])


# ---------------------------------------------------------------------------
# 4 — the 401 message names the command too
# ---------------------------------------------------------------------------

def test_a_rejected_key_names_the_command_for_that_route() -> None:
    """A present-but-wrong key is a different state, and used to read the same."""
    import anthropic

    err = anthropic.AuthenticationError.__new__(anthropic.AuthenticationError)
    msg = Agent._friendly_error(err, "https://logfare.ai/v1", "openai")
    check("401: the command is named", "/logfare-api-setup <key>" in msg, msg)
    check("401: it still reads as an auth failure",
          "authentication failed" in msg, msg)

    # Token Juice keeps its own wording: the shared key rotating is the likely
    # cause there, and "replace it" is the right advice for a different reason.
    tj = Agent._friendly_error(err, "https://api.tokenjuice.ai/v1", "openai")
    check("401: Token Juice keeps its own sentence",
          "/zim-tokenjuice" in tj, tj)

    # An endpoint with no setup command keeps the generic sentence rather than
    # being told to run a command that does not exist.
    custom = Agent._friendly_error(err, "https://custom.example/v1", "openai")
    check("401: an unknown endpoint gets no invented command",
          "/logfare-api-setup" not in custom, custom)


# ---------------------------------------------------------------------------
# 5 — the surfaces agree
# ---------------------------------------------------------------------------

def test_the_boot_screen_and_the_turn_agree() -> None:
    """The boot check and the first turn must not disagree about the key.

    They are two views of one question, and the boot screen is the one a new
    operator reads first — so it carries the command too, not just the word
    MISSING.
    """
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / "home"
        home.mkdir()
        with mock.patch.dict(os.environ, _clean_env(home), clear=True):
            from zimzilla.ui.app import ZimZillaApp

            app = ZimZillaApp(_cfg(Path(td)))
            checks = {label: (value, ok) for label, value, ok in app._boot_checks()}
            value, ok = checks["API KEY"]
            check("boot: the key is reported missing", not ok, str(ok))
            check("boot: the command is in the line",
                  "/logfare-api-setup <key>" in value, value)
            check("boot: it agrees with the turn",
                  bool(app.agent.missing_credential()), value)


def main() -> int:
    test_credential_state_reads_the_profile_not_the_environment()
    test_credential_state_reports_a_missing_key()
    test_credential_state_never_refuses_a_keyless_route()
    test_credential_state_leaves_an_unknown_endpoint_alone()
    test_setup_command_covers_every_source()
    test_the_first_run_message_names_the_command_and_the_free_routes()
    test_the_message_names_the_route_that_is_actually_configured()
    test_a_turn_with_no_credential_sends_nothing()
    test_a_turn_on_a_keyless_route_is_not_refused()
    test_a_rejected_key_names_the_command_for_that_route()
    test_the_boot_screen_and_the_turn_agree()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())

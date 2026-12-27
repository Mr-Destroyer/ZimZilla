"""Regression suite for upstream source discovery and proxy start.

Run:  python tests/test_sources.py   (from an activated venv)

Protects source discovery and proxy start. The retired upstreams (logfare,
tokenjuice, flex, tryflama) are gone, so what is asserted here is that a
leftover profile or `current-source` naming one does not resolve to a route.
Also protects start_proxy, which must not wrap the service in flock: a leaked
flock on /tmp/zimzilla-proxy.lock is what made the in-TUI switch hang until
timeout while a manual start of the same script finished in seconds.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from zimzilla import sources  # noqa: E402
# Imported for the ``switchable`` suite: ``sources`` reaches for AntSeed inside
# the function rather than at module level (to avoid a circular import), so the
# module has to be patched where it actually lives.
from zimzilla import antseed  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    RESULTS.append((name, ok, extra))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {extra}")


def _touch(path: Path, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# test\n", encoding="utf-8")
    path.chmod(mode)
    return path


def test_start_proxy_does_not_flock() -> None:
    with tempfile.TemporaryDirectory() as td:
        svc = _touch(Path(td) / "start-litellm.sh", 0o755)
        # A proxy source, whatever its name: start_proxy is only ever reached
        # for one of those.
        src = sources.Source(
            key="iteracompute",
            label="IteraCompute",
            port=3999,
            profile=Path(td) / "source",
            service=svc,
            config=Path(td) / "config.yaml",
            model="deepseek-v4.1-flash",
            root=Path(td),
        )
        captured: dict[str, object] = {}

        def fake_run(argv, **kwargs):
            captured["argv"] = list(argv)

            class _P:
                returncode = 0
                stdout = ""
                stderr = "boom"

            return _P()

        with mock.patch.object(sources, "proxy_healthy", return_value=False), \
             mock.patch.object(sources.subprocess, "run", side_effect=fake_run):
            ok, detail = sources.start_proxy(src, timeout=5)

        argv = captured.get("argv") or []
        check("start_proxy invokes the service directly",
              argv[:2] == [str(svc), "start"], str(argv))
        check("start_proxy does not wrap the start in flock",
              "flock" not in argv, str(argv))
        check("start_proxy reports the service failure, not a hang",
              ok is False and detail == "boom", f"{ok!r} {detail!r}")


def test_remote_gateways_are_identified_by_host() -> None:
    """The hosted gateways have no port to match on.

    Logfare and Token Juice are local proxies, found by the port in their URL.
    TokenHarbour and OpenRouter are remote, so ``active_key`` has to recognise
    them by host instead — and it must check them *before* the port regex, or a
    hosted URL falls through to ``None`` and the session is reported as pointing
    at nothing.
    """
    check("host: tokenharbour is recognised",
          sources.active_key("https://tokenharbor.ai") == "tokenharbour")
    check("host: openrouter is recognised",
          sources.active_key("https://openrouter.ai/api/v1") == "openrouter")

    # The two must not be confused for one another, whatever order the checks
    # happen to run in.
    keys = {
        sources.active_key("https://tokenharbor.ai"),
        sources.active_key("https://openrouter.ai/api/v1"),
    }
    check("host: the two gateways are distinct", len(keys) == 2, str(sorted(keys)))

    check("host: an unknown host is still unknown",
          sources.active_key("https://api.example.com") is None)
    check("host: an empty endpoint is still unknown",
          sources.active_key("") is None)


def test_builtin_keys_survive_a_restart() -> None:
    """A remote selection must not be discarded for having nothing on disk.

    ``current_key`` validates a *discovered* source by checking its files are
    present. The remote gateways have no profile, service or config to discover
    — so gating them the same way would silently drop the selection and put the
    next launch back on Logfare.
    """
    check("builtin: both remote gateways are listed",
          {"tokenharbour", "openrouter"} <= sources.BUILTIN_KEYS,
          str(sorted(sources.BUILTIN_KEYS)))

    with tempfile.TemporaryDirectory() as td:
        zhome = Path(td) / "zimzilla"
        zhome.mkdir()
        # BOTH homes are pinned to the empty temp tree. Patching only
        # ZIMZILLA_HOME would leave the real $HOME in play, and a box with the
        # legacy $HOME/start-litellm.sh layout would legitimately discover
        # tokenjuice — making the "absent source is discarded" check below fail
        # for a reason that has nothing to do with the code under test.
        empty_home = Path(td) / "home"
        empty_home.mkdir()
        # The checkout is pinned away for the same reason: the shared Token
        # Juice profile ships in the tree, so a real DEFAULT_ROOT would
        # discover the route on any machine and make the same check vacuous.
        empty_root = Path(td) / "root"
        empty_root.mkdir()
        with mock.patch.object(sources, "ZIMZILLA_HOME", zhome), \
             mock.patch.object(sources, "DEFAULT_HOME", empty_home), \
             mock.patch.object(sources, "DEFAULT_ROOT", empty_root):
            for key in ("tokenharbour", "openrouter"):
                sources.set_current(key)
                check(f"builtin: {key} survives a restart",
                      sources.current_key() == key, str(sources.current_key()))

            # A discovered source that is NOT present must still be dropped —
            # the builtin exemption must not have loosened that. A retired name
            # is the strongest form of "not present": its module is gone.
            sources.set_current("tokenjuice")
            check("builtin: an absent local source is still discarded",
                  sources.current_key() is None, str(sources.current_key()))


def test_models_for_reads_the_remote_catalogs() -> None:
    """models_for returns None on a cold cache, never an empty tuple.

    ``None`` means "no live catalog, use your fallback"; ``()`` would mean
    "this source serves nothing", and the two must not be confused or /model
    would show an empty list on a cold start instead of the declared one.
    """
    from zimzilla import openrouter as or_mod
    from zimzilla import tokenharbour as th_mod

    for key, mod, url in (
        ("tokenharbour", th_mod, "https://tokenharbor.ai"),
        ("openrouter", or_mod, "https://openrouter.ai/api/v1"),
    ):
        mod.clear_cache()
        check(f"models_for: {key} yields None on a cold cache",
              sources.models_for(url) is None, repr(sources.models_for(url)))

        with mock.patch.object(mod, "cached_ids", return_value=["m-one", "m-two"]):
            check(f"models_for: {key} reads its module's cache",
                  sources.models_for(url) == ("m-one", "m-two"),
                  repr(sources.models_for(url)))

    check("models_for: an unknown source is still None",
          sources.models_for("https://api.example.com") is None)


def test_nothing_ships_parked() -> None:
    """A parked route stays visible but is never selectable.

    Token Juice was the last thing parked, and it is a working direct route
    now. The mechanism is still the way a route is turned off without also
    hiding that it exists, so it is asserted directly rather than left to the
    next route that needs it.
    """
    check("park: nothing is parked in the shipped tree",
          sources.UNDER_CONSTRUCTION == {}, str(sources.UNDER_CONSTRUCTION))

    with tempfile.TemporaryDirectory() as td:
        zhome = Path(td) / "zimzilla"
        zhome.mkdir()
        empty_home = Path(td) / "home"
        empty_home.mkdir()
        with mock.patch.object(sources, "ZIMZILLA_HOME", zhome), \
             mock.patch.object(sources, "DEFAULT_HOME", empty_home), \
             mock.patch.dict(sources.UNDER_CONSTRUCTION, {"nvidia": "test"}):
            sources.set_current("nvidia")
            check("park: a remembered selection of a parked source is dropped",
                  sources.current_key() is None, str(sources.current_key()))


def test_switchable_names_only_what_would_work() -> None:
    """``switchable`` answers "where can this session go next?" honestly.

    It exists because the 429 message used to hardcode four hosted gateways.
    On a box with none of them configured, that sentence moved the operator
    from one error to the next; on this box it never mentioned the local
    proxies, which were the sources actually set up. The caller is a *failure*
    message, so a wrong answer is worse than a short one.

    Fully stubbed: ``discover`` and the gateway modules are replaced, so this
    asserts the policy without reading the real ~/.zimzilla or the network.
    """
    class _Cred:
        """Stands in for a gateway module; ``key`` is what it holds, if any."""

        def __init__(self, key: str | None):
            self.key = key

        def load_credentials(self):
            return None if self.key is None else (self.key, "m", "test")

    def run(found: dict, creds: dict, exclude: str | None = None) -> list[str]:
        """``switchable`` for a given discovery result and credential map."""
        def fake_module(name: str):
            return _Cred(creds.get(name))
        with mock.patch.object(sources, "discover", lambda: found), \
             mock.patch.object(sources, "_gateway_module", fake_module), \
             mock.patch.object(antseed, "reachable", lambda: False):
            return list(sources.switchable(exclude=exclude))

    # Nothing configured anywhere: the message must not invent a source. The
    # empty list is what makes _friendly_error fall back to /zim-source.
    check("switchable: an empty machine offers nothing",
          run({}, {}) == [], str(run({}, {})))

    # A gateway with no key is not offered — this is the bug the function was
    # written for.
    check("switchable: a gateway with no credential is omitted",
          run({}, {"openrouter": None}) == [], str(run({}, {"openrouter": None})))
    check("switchable: a gateway with a credential is offered",
          run({}, {"openrouter": "sk-x"}) == ["openrouter"],
          str(run({}, {"openrouter": "sk-x"})))

    # The source that just refused must never be recommended again.
    check("switchable: exclude drops the failing source",
          run({}, {"openrouter": "sk-x", "unorouter": "u"}, exclude="openrouter")
          == ["unorouter"],
          str(run({}, {"openrouter": "sk-x", "unorouter": "u"},
                  exclude="openrouter")))

    # A discovered local proxy is offered without asking any module: its
    # files are the proof it can be started.
    fake = sources.Source(
        key="infronai", label="InfronAI", port=4003,
        profile=Path("/nope"), service=Path("/nope"), config=Path("/nope"),
        model="m", root=Path("/nope"), models=(), under_construction=None)
    check("switchable: a discovered local proxy is offered",
          "infronai" in run({"infronai": fake}, {}),
          str(run({"infronai": fake}, {})))

    # Parked sources are never offered, discovered or not. Nothing ships parked
    # today, so this parks a key the preference loop does reach and checks that
    # the guard still works.
    with mock.patch.dict(sources.UNDER_CONSTRUCTION, {"openrouter": "test"}):
        check("switchable: a parked source is never offered",
              "openrouter" not in run({}, {"openrouter": "sk-x"}),
              str(run({}, {"openrouter": "sk-x"})))

    # A source whose module raises is dropped, not propagated: this runs
    # inside an error handler, and a raise here would replace the real 429
    # with a traceback about the hint.
    class _Boom:
        def load_credentials(self):
            raise RuntimeError("unreadable profile")

    with mock.patch.object(sources, "discover", lambda: {}), \
         mock.patch.object(sources, "_gateway_module", lambda n: _Boom()):
        try:
            got = sources.switchable()
            ok = "openrouter" not in got
        except Exception as exc:  # noqa: BLE001
            ok, got = False, f"raised {exc!r}"
    check("switchable: a gateway that raises is dropped", ok, str(got))

    # Nothing ships a profile any more, so an empty machine offers nothing.
    # This is the check that used to assert Logfare was always on offer.
    with mock.patch.object(sources, "discover", lambda: {}), \
         mock.patch.object(sources, "_gateway_module", lambda n: _Cred(None)), \
         mock.patch.object(antseed, "reachable", lambda: False):
        raw = sources.switchable()
    check("switchable: an empty machine offers nothing at all",
          raw == [], str(raw))


def main() -> int:
    test_start_proxy_does_not_flock()
    test_remote_gateways_are_identified_by_host()
    test_builtin_keys_survive_a_restart()
    test_models_for_reads_the_remote_catalogs()
    test_nothing_ships_parked()
    test_switchable_names_only_what_would_work()
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

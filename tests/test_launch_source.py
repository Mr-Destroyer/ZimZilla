"""Regression suite for the launch-time source ranking.

Run:  .venv/bin/python tests/test_launch_source.py

The operator asked for two things:

    "it always shows logfare first when the user loads up zimzilla ... make
     sure the upstream should be a saved key one, if the user has multiple
     saved upstream then rank it, nvidia, tryflama, deepai/zim-zimthegoat,
     kenari"

Both halves are the same bug. Logfare's shipped profile was a *template* — its
token was ``lfu_REPLACE_ME`` — so a machine with an NVIDIA key saved still came
up on a route with no credential, and the first turn was refused while a
working key sat on disk. The default was "Logfare" rather than "whatever the
operator actually set up".

Logfare and TryFlama are now retired outright, so the order starts nvidia,
deepai, kenari and there is no shipped template to be fooled by.

What this pins:

1. **A remembered selection wins.** An operator who ran ``/zim-kenari`` last
   time expects to come back to it. A ranking that overrode that would be a
   preference the operator cannot express.

2. **A remembered selection with no credential does not.** A key that was
   deleted or rotated must not pin the session to a route that cannot answer.

3. **With several keys and no choice, the ranking decides** — nvidia, deepai,
   kenari, in that order.

4. **A template is not a credential.** A profile carrying a placeholder token
   is not a key; counting it as one is what made the old default look set up
   when it was not.

5. **Nothing set up means nothing is changed.** ``launch_source`` returns
   ``None`` and the caller keeps the route the launcher gave it. With no
   default upstream any more, that means the route stays unset and the
   first-run invitation does its job.

6. **The launcher and the harness agree.** ``packaging/zimzilla`` cannot import
   Python, so it repeats the order in shell. The two lists are compared here —
   a ranking that exists in one and not the other is a launch that disagrees
   with itself.

No network, and no real home directory: every case builds its own tree.
"""

from __future__ import annotations

import contextlib
import os
import re
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from zimzilla import sources as sources_mod  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    RESULTS.append((name, ok, extra))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {extra}")


#: Every variable the credential readers consult. Cleared for the whole run so
#: a developer's own exported key cannot make "nothing is set up" untestable.
_ENV_VARS = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
             "OPENAI_API_KEY", "OPENAI_BASE_URL", "ZIMZILLA_HOME")


def _home(tmp: Path, keys: dict[str, str], current: str | None = None) -> Path:
    """Build a fake ``~/.zimzilla`` with one profile per entry in *keys*.

    Both credential spellings are written, because the sources do not agree on
    one: every gateway reads ``ANTHROPIC_AUTH_TOKEN``, while DeepAI's profile
    carries ``DEEPAI_API_KEY``. A profile with only the first would make DeepAI
    look unset up in a test that had just given it a key.
    """
    home = tmp / "home"
    home.mkdir(parents=True, exist_ok=True)
    for name, token in keys.items():
        profile = home / name / "source"
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text(
            f'export ANTHROPIC_AUTH_TOKEN="{token}"\n'
            f'export DEEPAI_API_KEY="{token}"\n'
            f'export ANTHROPIC_MODEL="test-model"\n',
            encoding="utf-8")
    if current is not None:
        (home / "current-source").write_text(current + "\n", encoding="utf-8")
    return home


def _env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _ENV_VARS}
    env["ZIMZILLA_HOME"] = str(home)
    return env


@contextlib.contextmanager
def _with_home(home: Path):
    """Point every source module at *home* for the duration of the block.

    ``ZIMZILLA_HOME`` is read once, at import, into ``sources.ZIMZILLA_HOME``
    and into each source module's ``PROFILE`` constant — so patching the
    environment after the import moves nothing. The module attributes are
    patched instead, which is what the code actually reads.
    """
    from zimzilla import (crownllm, dashpacket, deepcode, gemini, inferbase,
                          inferx, kenari, nvidia, wandb)

    patches = [
        mock.patch.object(sources_mod, "ZIMZILLA_HOME", home),
        mock.patch.dict(os.environ, _env(home), clear=True),
        # DeepAI resolves a key from the installed DeepAI Code app's saved
        # secret as its last resort, and that path is outside ZIMZILLA_HOME.
        # On a box where the app is installed, every ranking case below would
        # find a real DeepAI key and answer "deepai" regardless of the fake
        # home — which is a test that passes or fails on what the operator
        # happens to have installed. Pinned to a path that cannot exist.
        mock.patch.object(deepcode, "SECRETS_PATH",
                          home / "no-such-deepai-app" / "secrets.bin"),
    ]
    for mod in (nvidia, kenari, gemini, wandb, inferx,
                inferbase, dashpacket, crownllm):
        if hasattr(mod, "PROFILE"):
            patches.append(mock.patch.object(
                mod, "PROFILE",
                home / mod.__name__.rsplit(".", 1)[-1] / "source"))
    # DeepAI resolves its profile through `sources.ZIMZILLA_HOME` at call time,
    # so the first patch already covers it.
    for p in patches:
        p.start()
    try:
        yield
    finally:
        for p in reversed(patches):
            p.stop()


def _launch(home: Path) -> str | None:
    with _with_home(home):
        return sources_mod.launch_source()


# ---------------------------------------------------------------------------
# 1/2 — the remembered selection
# ---------------------------------------------------------------------------

def test_a_remembered_selection_wins() -> None:
    """An explicit choice beats the ranking, even when it ranks last."""
    with tempfile.TemporaryDirectory() as td:
        home = _home(Path(td),
                     {"nvidia": "nvapi-real", "kenari": "kn_real"},
                     current="kenari")
        check("remembered: the explicit choice is honoured",
              _launch(home) == "kenari", str(_launch(home)))


def test_a_remembered_selection_without_a_key_does_not_win() -> None:
    """A deleted or rotated key must not pin the session to a dead route."""
    with tempfile.TemporaryDirectory() as td:
        # `kenari` is remembered but has no profile at all.
        home = _home(Path(td), {"nvidia": "nvapi-real"}, current="kenari")
        check("remembered: a selection with no key falls through",
              _launch(home) == "nvidia", str(_launch(home)))


# ---------------------------------------------------------------------------
# 3 — the ranking
# ---------------------------------------------------------------------------

def test_the_ranking_is_the_one_that_was_asked_for() -> None:
    """nvidia, deepai, kenari — in that order."""
    order = list(sources_mod.LAUNCH_ORDER)
    head = order[:3]
    check("ranking: nvidia is first", head[0] == "nvidia", str(head))
    check("ranking: deepai is second", head[1] == "deepai", str(head))
    check("ranking: kenari is third", head[2] == "kenari", str(head))
    check("ranking: no retired source is ranked",
          not ({"logfare", "tryflama", "tokenjuice", "flex"}
               & set(order)),
          str({"logfare", "tryflama", "tokenjuice", "flex"} & set(order)))
    check("ranking: no source is listed twice",
          len(order) == len(set(order)),
          str([k for k in set(order) if order.count(k) > 1]))


def test_every_ranked_source_is_a_real_one() -> None:
    """A typo in the order would silently skip a source forever."""
    known = set(sources_mod.BUILTIN_KEYS) | set(sources_mod.DIRECT_ONLY) | {
        "iteracompute", "infronai", "antseed",
        "deepai", "nvidia", "wandb", "gemini", "kenari",
        "dashpacket", "crownllm", "numes", "respan", "unorouter",
        "unrestricted", "aihubmix", "beatapi", "coarena", "moonmath",
        "openrouter", "tokenharbour", "inferx", "inferbase",
    }
    unknown = [k for k in sources_mod.LAUNCH_ORDER if k not in known]
    check("ranking: every entry names a real source", not unknown, str(unknown))


def test_the_ranking_picks_the_best_key_that_exists() -> None:
    """With several keys saved and no choice, the order decides."""
    cases = [
        ({"nvidia": "nvapi", "deepai": "dp", "kenari": "kn"}, "nvidia"),
        ({"deepai": "dp", "kenari": "kn"}, "deepai"),
        ({"kenari": "kn", "gemini": "gm"}, "kenari"),
        ({"gemini": "gm", "wandb": "wb"}, "gemini"),
        ({"wandb": "wb", "inferx": "ix"}, "wandb"),
        ({"inferx": "ix", "inferbase": "ib"}, "inferx"),
    ]
    for keys, want in cases:
        with tempfile.TemporaryDirectory() as td:
            home = _home(Path(td), keys)
            got = _launch(home)
            check(f"ranking: {sorted(keys)} -> {want}", got == want, str(got))


# ---------------------------------------------------------------------------
# 4 — a template is not a credential
# ---------------------------------------------------------------------------

def test_a_template_profile_is_not_a_credential() -> None:
    """A profile carrying a placeholder is not a key.

    Counting it as one is exactly what made the old default look set up when it
    was not — the session opened on a route with no credential, the boot screen
    said the key was present, and the first turn was refused. Logfare's shipped
    template is gone, but a hand-written profile can still carry one.
    """
    with tempfile.TemporaryDirectory() as td:
        home = _home(Path(td), {"nvidia": "nvapi_REPLACE_ME"})
        with _with_home(home):
            check("template: it is not counted as a key",
                  not sources_mod._has_credential("nvidia"))
            # And a real key on another source still wins.
            (home / "nvidia" / "source").write_text(
                'export ANTHROPIC_AUTH_TOKEN="nvapi-real"\n', encoding="utf-8")
            check("template: a real key elsewhere is preferred",
                  sources_mod.launch_source() == "nvidia",
                  str(sources_mod.launch_source()))


# ---------------------------------------------------------------------------
# 5 — nothing set up
# ---------------------------------------------------------------------------

def test_nothing_set_up_leaves_the_route_alone() -> None:
    """``None`` means "keep what the launcher gave you", not "pick something"."""
    with tempfile.TemporaryDirectory() as td:
        home = _home(Path(td), {})
        with _with_home(home):
            # Nothing ships a profile any more, so an empty home has no
            # credential anywhere and the answer must be None — the caller
            # keeps the (unset) route and the first-run invitation fires.
            got = sources_mod.launch_source()
            check("empty: nothing set up means None", got is None, str(got))


# ---------------------------------------------------------------------------
# 6 — the launcher and the harness agree
# ---------------------------------------------------------------------------

def test_the_launcher_repeats_the_same_order() -> None:
    """``packaging/zimzilla`` cannot import Python, so it repeats the list.

    A ranking that exists in one and not the other is a launch that disagrees
    with itself: the launcher would source one profile and the harness would
    immediately re-point the session at another.
    """
    launcher = (ROOT / "packaging" / "zimzilla").read_text(encoding="utf-8")
    # The candidate loop, as written in shell.
    match = re.search(
        r"for _candidate in ([a-z0-9 \\\n]+?); do", launcher)
    check("launcher: the ranking loop is present", match is not None)
    if match is None:
        return
    shell_order = match.group(1).replace("\\", " ").split()
    check("launcher: the order matches LAUNCH_ORDER",
          shell_order == list(sources_mod.LAUNCH_ORDER),
          f"shell={shell_order} python={list(sources_mod.LAUNCH_ORDER)}")


def test_the_launcher_skips_a_template_profile() -> None:
    """The shell has to make the same "a template is not a key" call."""
    launcher = (ROOT / "packaging" / "zimzilla").read_text(encoding="utf-8")
    check("launcher: it filters placeholder tokens",
          "REPLACE_ME" in launcher and "grep -qiE" in launcher)


def test_setup_reports_the_route_a_launch_will_use() -> None:
    """The installer's closing message must not claim a route unconditionally."""
    setup = (ROOT / "setup.sh").read_text(encoding="utf-8")
    check("setup: it computes the launch route",
          "_launch_route" in setup)
    check("setup: it does not print a bare default route",
          'printf \'  Route:  %s\\n\' "$DIRECT_BASE_URL"' not in setup)


# ---------------------------------------------------------------------------
# 7 — the listing agrees with the launch
# ---------------------------------------------------------------------------

def test_the_listing_is_sorted_by_the_ranking() -> None:
    """``/zim-source`` must not put Logfare at the top of a machine on NVIDIA.

    The launch fix alone was not enough: the listing iterated ``discover()``'s
    insertion order, which builds Logfare first, so the screen still said
    "Logfare" at the top of a session that would actually open on NVIDIA. The
    operator reads that list to find out what is live, and it was answering a
    different question from the one the launcher asks.
    """
    order = list(sources_mod.LAUNCH_ORDER)
    check("listing: rank() follows LAUNCH_ORDER",
          [sources_mod.rank(k) for k in order] == list(range(len(order))),
          str([sources_mod.rank(k) for k in order[:4]]))
    check("listing: an unranked source sorts last, not first",
          sources_mod.rank("not-a-real-source") == len(order),
          str(sources_mod.rank("not-a-real-source")))
    check("listing: nvidia sorts before infronai",
          sources_mod.rank("nvidia") < sources_mod.rank("infronai"))
    check("listing: infronai is the last ranked source",
          sources_mod.rank("infronai") == len(order) - 1,
          str(sources_mod.rank("infronai")))

    # The screen itself: the two loops that build it must both sort.
    app = (ROOT / "zimzilla" / "ui" / "app.py").read_text(encoding="utf-8")
    check("listing: the discover() rows are sorted by rank",
          "sorted(found.items(),\n                                 key=lambda kv: sources_mod.rank(kv[0]))"
          in app)
    check("listing: the hand-written rows are sorted by rank",
          "key=lambda row: sources_mod.rank(row[0])" in app)


def main() -> int:
    test_a_remembered_selection_wins()
    test_a_remembered_selection_without_a_key_does_not_win()
    test_the_ranking_is_the_one_that_was_asked_for()
    test_every_ranked_source_is_a_real_one()
    test_the_ranking_picks_the_best_key_that_exists()
    test_a_template_profile_is_not_a_credential()
    test_nothing_set_up_leaves_the_route_alone()
    test_the_launcher_repeats_the_same_order()
    test_the_launcher_skips_a_template_profile()
    test_setup_reports_the_route_a_launch_will_use()
    test_the_listing_is_sorted_by_the_ranking()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())

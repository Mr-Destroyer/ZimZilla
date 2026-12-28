"""Regression suite for multiple sessions in one harness.

Run:  ./.venv/bin/python tests/test_sessions.py

ZimZilla used to be one conversation: one ``Agent``, one transcript, one busy
flag, one hunt. ``/new-session`` makes that a list. What this pins:

1. **The book.** Sessions are created, named, found by row number and by name,
   activated, and closed — and the last one cannot be closed, because a harness
   with no session has no agent to talk to.

2. **The isolation.** Two sessions have two configs, two agents, two scope
   guards, two busy flags and two sets of buffers. A turn in one must not move
   the other's numbers, and a ``/mode`` in one must not re-arm the other.

3. **The context.** ``sessions.CURRENT`` is what makes ``self.agent`` mean "the
   session this task belongs to". A worker spawned from session 2 reads session
   2's agent even while session 1 is on screen — and the UI's own callbacks
   keep reading the active one. This is the whole mechanism, so it is tested
   directly rather than only through a turn.

4. **The widgets.** Each session gets its own transcript, loop rail, todo rail,
   telemetry rail and status bar. Only the active set is on screen; the others
   keep their content. A background write lands in the background transcript
   and nowhere else.

5. **The rail.** The session list under the telemetry column shows one row per
   session, marks the active one, and a click on a row switches to it.

6. **The commands.** ``/new-session``, ``/sessions``, ``/session``,
   ``/rename-session`` and ``/close-session`` are wired, documented in
   ``/help`` and offered by the completion popup — the parity the help suite
   already enforces for every other command.

No network: the agents are stubs that yield canned events.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_HOME = Path(tempfile.mkdtemp(prefix="zim-sessions-home-"))
os.environ["ZIMZILLA_HOME"] = str(_HOME)

from zimzilla import sessions as sessions_mod  # noqa: E402
from zimzilla.config import Config  # noqa: E402
from zimzilla.ui.app import HELP_GROUPS, ZimZillaApp  # noqa: E402
from zimzilla.ui.complete import SLASH_COMMANDS  # noqa: E402
from zimzilla.ui.rails import (LoopRail, SessionRail, TelemetryRail,  # noqa: E402
                               TodoRail)
from zimzilla.ui.widgets import ChatPane, HeaderBar, StatusBar  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    RESULTS.append((name, ok, extra))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {extra}")


def _cfg(tmp: Path) -> Config:
    cfg = Config.from_env(workdir=tmp, base_url="https://logfare.ai/v1",
                          api_key="test")
    cfg.state_dir = tmp / "state"
    cfg.boot_rain = False
    return cfg


class FakeAgent:
    """A stand-in for Agent: canned events, no network, no tools."""

    def __init__(self, tag: str = "fake", delay: float = 0.0) -> None:
        self.tag = tag
        self.delay = delay
        self.messages: list[dict] = []
        self.turn_count = 0
        self.session_input_tokens = 0
        self.session_output_tokens = 0
        self.session_cost = 0.0
        self.last_turn_cost = 0.0
        self.todos: list[dict] = []
        self.memory_note = ""
        self.skills_note = ""
        self.cancelled = False

    # ---- the surface the app touches --------------------------------------
    def context_window(self) -> int:
        return 100_000

    def compact_threshold(self, window: int) -> int:
        return 80_000

    def output_ceiling(self) -> int:
        return 4096

    def set_mode(self, mode: str) -> None:
        self.mode = mode

    def set_model(self, model: str) -> None:
        self.model = model

    def clear(self) -> None:
        self.messages.clear()

    def cancel_turn(self) -> None:
        self.cancelled = True

    def notice(self, text: str) -> None:
        pass

    async def run_turn(self, text, **kw):
        self.turn_count += 1
        self.messages.append({"role": "user", "content": text})
        for i in range(3):
            if self.delay:
                await asyncio.sleep(self.delay)
            yield {"type": "text_delta", "text": f"{self.tag}-{i} "}
        self.session_output_tokens += 5
        self.session_cost += 0.001
        yield {"type": "turn_end", "input": 10, "output": 5,
               "cost": 0.001, "model": "fake"}


# ---------------------------------------------------------------------------
# 1 — the book, on its own
# ---------------------------------------------------------------------------

def test_book(tmp: Path) -> None:
    book = sessions_mod.SessionBook()
    a = book.new(_cfg(tmp), name="alpha")
    b = book.new(_cfg(tmp), name="beta")
    c = book.new(_cfg(tmp))

    check("book: sessions get distinct uids", len({a.uid, b.uid, c.uid}) == 3,
          f"{a.uid} {b.uid} {c.uid}")
    check("book: an unnamed session names itself",
          c.name == f"session {c.uid}", c.name)
    check("book: the first session is active", book.current() is a)
    check("book: by_name finds a name", book.by_name("beta") is b)
    check("book: by_name finds a row number", book.by_name("3") is c)
    check("book: by_name is case-insensitive", book.by_name("ALPHA") is a)
    check("book: by_name refuses an unknown name", book.by_name("nope") is None)
    check("book: by_name refuses a row past the end", book.by_name("9") is None)
    check("book: position is 1-based", book.position(b) == 2, str(book.position(b)))

    check("book: activate moves the pointer", book.activate(b) and book.current() is b)
    check("book: closing a session removes it", book.close(b) and len(book) == 2)
    check("book: closing the active one falls back",
          book.current() in (a, c), book.current().label)
    check("book: the last session cannot be closed",
          book.close(a) and not book.close(c) and len(book) == 1)

    # The group is what makes `exclusive=True` per-session rather than global.
    check("book: each session has its own worker group",
          a.group != c.group and a.group == f"sess{a.uid}", a.group)

    # ---- fork_config ------------------------------------------------------
    base = _cfg(tmp)
    base._scope = object()          # what Agent.__init__ attaches
    base._rce_manager = object()
    base.model = "some-model"
    base.mode = "zim"
    fork = sessions_mod.fork_config(base)
    check("fork: the route is inherited", fork.base_url == base.base_url)
    check("fork: the model is inherited", fork.model == "some-model")
    check("fork: the mode is inherited", fork.mode == "zim")
    check("fork: the scope guard is NOT shared",
          not hasattr(fork, "_scope"), repr(getattr(fork, "_scope", None)))
    check("fork: the rce manager is NOT shared",
          not hasattr(fork, "_rce_manager"))
    check("fork: the original keeps its own",
          hasattr(base, "_scope") and hasattr(base, "_rce_manager"))
    check("fork: an override wins",
          sessions_mod.fork_config(base, mode="plan").mode == "plan")


# ---------------------------------------------------------------------------
# 2 — the context variable, which is the whole mechanism
# ---------------------------------------------------------------------------

async def test_context(tmp: Path) -> None:
    book = sessions_mod.SessionBook()
    one = book.new(_cfg(tmp), name="one")
    two = book.new(_cfg(tmp), name="two")
    book.activate(one)

    check("context: with no scope set, current is the active session",
          book.current() is one)

    seen: dict[str, object] = {}

    async def worker(uid: int, key: str) -> None:
        with sessions_mod.in_session(uid):
            seen[key] = book.current()
            await asyncio.sleep(0.01)
            # Still the same session after an await — the context is per-task.
            seen[key + "-after"] = book.current()

    await asyncio.gather(worker(two.uid, "two"), worker(one.uid, "one"))
    check("context: a scoped task sees its own session",
          seen["one"] is one and seen["two"] is two,
          f"{seen['one'].label} {seen['two'].label}")
    check("context: and keeps it across an await",
          seen["one-after"] is one and seen["two-after"] is two)
    check("context: the UI's own context is untouched", book.current() is one)

    # A uid that no longer exists must not raise — a worker outliving its
    # session falls back to the active one rather than crashing.
    with sessions_mod.in_session(9999):
        check("context: an unknown uid falls back to the active session",
              book.current() is one)


# ---------------------------------------------------------------------------
# 3 — the app: creation, isolation, widgets
# ---------------------------------------------------------------------------

async def test_app(tmp: Path) -> None:
    app = ZimZillaApp(_cfg(tmp))
    async with app.run_test(size=(150, 40)) as pilot:
        app.pop_screen()
        await pilot.pause()

        check("app: one session at boot", len(app.book) == 1, str(len(app.book)))
        check("app: one transcript at boot", len(app.query(ChatPane)) == 1)
        check("app: one telemetry rail at boot", len(app.query(TelemetryRail)) == 1)
        check("app: the session rail is mounted",
              app.query_one("#session-rail", SessionRail) is not None)
        check("app: the session rail sits under the telemetry rail",
              app.query_one("#session-rail", SessionRail).region.y
              >= app.query_one(TelemetryRail).region.bottom - 1,
              f"{app.query_one('#session-rail', SessionRail).region} vs "
              f"{app.query_one(TelemetryRail).region}")

        first = app.book.current()
        first.agent = FakeAgent("ONE")

        # ---- create a second session --------------------------------------
        app._cmd_new_session(["hunt"])
        await pilot.pause()
        await pilot.pause()
        check("app: /new-session adds one", len(app.book) == 2, str(len(app.book)))
        second = app.book.current()
        check("app: /new-session switches to it", second is not first)
        check("app: it is named", second.label == "hunt", second.label)
        check("app: it has its own agent", second.agent is not first.agent)
        check("app: it has its own config", second.cfg is not first.cfg)
        check("app: it has its own scope guard",
              getattr(second.cfg, "_scope", None)
              is not getattr(first.cfg, "_scope", None))
        check("app: it inherits the route",
              second.cfg.base_url == first.cfg.base_url)
        check("app: it inherits the model",
              second.cfg.model == first.cfg.model)

        # ---- the widgets ---------------------------------------------------
        check("app: a second transcript is mounted", len(app.query(ChatPane)) == 2)
        check("app: a second telemetry rail is mounted",
              len(app.query(TelemetryRail)) == 2)
        check("app: a second loop rail is mounted", len(app.query(LoopRail)) == 2)
        check("app: a second todo rail is mounted", len(app.query(TodoRail)) == 2)
        check("app: a second status bar is mounted", len(app.query(StatusBar)) == 2)
        check("app: only the active transcript is on screen",
              [c for c in app.query(ChatPane) if c.display] == [second.chat],
              str([c.display for c in app.query(ChatPane)]))
        check("app: the header names the session",
              app.query_one(HeaderBar).session == "hunt",
              app.query_one(HeaderBar).session)

        # ---- a background write lands in the background transcript ---------
        first.chat.write_block("only in the first session")
        await pilot.pause()
        one_text = "".join(l.text for l in
                           first.chat.query_one("#transcript").lines)
        two_text = "".join(l.text for l in
                           second.chat.query_one("#transcript").lines)
        check("app: a write to a hidden session lands there",
              "only in the first session" in one_text)
        check("app: and not in the visible one",
              "only in the first session" not in two_text)

        # ---- switching -----------------------------------------------------
        app._cmd_session(["1"])
        await pilot.pause()
        await pilot.pause()
        check("app: /session 1 switches back", app.book.current() is first)
        check("app: the first transcript is on screen again",
              first.chat.display is True and second.chat.display is False)
        check("app: the header follows the switch",
              app.query_one(HeaderBar).session == "main",
              app.query_one(HeaderBar).session)

        # ---- the rail ------------------------------------------------------
        rail = app.query_one("#session-rail", SessionRail)
        check("rail: one row per session", len(rail.rows) == 2, str(len(rail.rows)))
        check("rail: the active session is marked",
              rail.active_uid == first.uid, str(rail.active_uid))
        rail_text = "".join(s.text for s in rail._lines)
        check("rail: both names are drawn",
              "main" in rail_text and "hunt" in rail_text, rail_text[:80])
        check("rail: the heading counts them", "SESSIONS  2" in rail_text,
              rail_text[:40])

        # A click on the second row switches to the second session.
        row = rail._row_at(type("O", (), {"y": 3})())
        check("rail: a click on row 3 maps to the second session", row == 1,
              str(row))
        rail.post_message(SessionRail.Selected(second))
        await pilot.pause()
        await pilot.pause()
        check("rail: clicking a row switches session",
              app.book.current() is second, app.book.current().label)

        # ---- rename --------------------------------------------------------
        app._cmd_rename_session(["recon", "run"])
        await pilot.pause()
        check("app: /rename-session renames", second.label == "recon run",
              second.label)
        check("app: the rail picks the new name up",
              "recon run" in "".join(s.text for s in rail._lines))

        # ---- close ---------------------------------------------------------
        app._cmd_close_session(["1"])
        await pilot.pause()
        await pilot.pause()
        check("app: /close-session removes it", len(app.book) == 1,
              str(len(app.book)))
        check("app: the surviving session is the one left",
              app.book.current() is second)
        check("app: its widgets are still mounted",
              len(app.query(ChatPane)) == 1 and second.chat is not None)
        check("app: the header drops the session name when alone",
              app.query_one(HeaderBar).session == "",
              app.query_one(HeaderBar).session)

        # The last session cannot be closed.
        app._cmd_close_session([])
        await pilot.pause()
        check("app: the last session cannot be closed", len(app.book) == 1)


# ---------------------------------------------------------------------------
# 4 — two turns at once, each in its own session
# ---------------------------------------------------------------------------

async def test_concurrent(tmp: Path) -> None:
    app = ZimZillaApp(_cfg(tmp))
    async with app.run_test(size=(150, 40)) as pilot:
        app.pop_screen()
        await pilot.pause()
        app._cmd_new_session(["second"])
        await pilot.pause()
        await pilot.pause()

        one, two = app.book.sessions[0], app.book.sessions[1]
        one.agent = FakeAgent("ONE", delay=0.05)
        two.agent = FakeAgent("TWO", delay=0.05)

        # Start a turn in session 1, switch away, start one in session 2.
        app.book.activate(one)
        app._run_turn("first prompt")
        await asyncio.sleep(0.02)
        app.book.activate(two)
        app._run_turn("second prompt")
        await asyncio.sleep(0.02)

        check("concurrent: both sessions are busy", one.busy and two.busy,
              f"{one.busy} {two.busy}")
        await asyncio.sleep(1.2)
        check("concurrent: both finish", not one.busy and not two.busy,
              f"{one.busy} {two.busy}")

        one_text = "".join(l.text for l in
                           one.chat.query_one("#transcript").lines)
        two_text = "".join(l.text for l in
                           two.chat.query_one("#transcript").lines)
        check("concurrent: session 1 got its own answer",
              "ONE-2" in one_text, one_text[-120:])
        check("concurrent: session 1 did not get session 2's answer",
              "TWO-" not in one_text)
        check("concurrent: session 2 got its own answer",
              "TWO-2" in two_text, two_text[-120:])
        check("concurrent: session 2 did not get session 1's answer",
              "ONE-" not in two_text)
        check("concurrent: each agent counted its own turn",
              one.agent.turn_count == 1 and two.agent.turn_count == 1,
              f"{one.agent.turn_count} {two.agent.turn_count}")
        check("concurrent: each agent kept its own spend",
              abs(one.agent.session_cost - 0.001) < 1e-9
              and abs(two.agent.session_cost - 0.001) < 1e-9,
              f"{one.agent.session_cost} {two.agent.session_cost}")

        # ---- Ctrl+C stops the session on screen, not the other one --------
        one.agent = FakeAgent("ONE", delay=0.4)
        two.agent = FakeAgent("TWO", delay=0.4)
        app.book.activate(one)
        app._run_turn("long one")
        await asyncio.sleep(0.02)
        app.book.activate(two)
        app._run_turn("long two")
        await asyncio.sleep(0.05)
        app.action_interrupt()
        await asyncio.sleep(0.05)
        check("interrupt: the visible session is cancelled", two.cancelled is True)
        check("interrupt: the background session is not", one.cancelled is False,
              str(one.cancelled))
        await asyncio.sleep(1.6)


# ---------------------------------------------------------------------------
# 5 — the commands are wired, documented and offered
# ---------------------------------------------------------------------------

def test_commands() -> None:
    # The reference writes a command with its arguments (`/session <n|name>`),
    # so the name is the first word — the same split test_help uses.
    documented = {cmd.split()[0] for _, _, _, rows in HELP_GROUPS
                  for cmd, _ in rows}
    offered = {cmd for cmd, _ in SLASH_COMMANDS}
    for cmd in ("/new-session", "/sessions", "/session", "/rename-session",
                "/close-session"):
        check(f"commands: {cmd} is documented", cmd in documented)
        check(f"commands: {cmd} is offered by the popup", cmd in offered)

    # The session commands have to work while a turn is running — that is how
    # the operator escapes a busy session.
    busy_ok = ZimZillaApp.BUSY_OK
    for cmd in ("sessions", "session", "new-session", "rename-session",
                "close-session"):
        check(f"commands: /{cmd} answers while busy", cmd in busy_ok)


# ---------------------------------------------------------------------------
# 6 — the rail on its own
# ---------------------------------------------------------------------------

async def test_rail() -> None:
    """The rail's content and geometry, inside a real app.

    A ``ScrollView`` renders its strips through ``self.app.console``, so it
    cannot be exercised outside a running app — the same reason the todo rail's
    suite drives the real widget rather than a bare instance.
    """
    from zimzilla.theme import get_palette

    book = sessions_mod.SessionBook()
    a = book.new(_cfg(Path(tempfile.mkdtemp())), name="alpha")
    b = book.new(_cfg(Path(tempfile.mkdtemp())), name="beta")
    a.agent = FakeAgent("A")
    b.agent = FakeAgent("B")
    b.busy = True

    app = ZimZillaApp(_cfg(Path(tempfile.mkdtemp())))
    async with app.run_test(size=(150, 40)) as pilot:
        app.pop_screen()
        await pilot.pause()
        rail = app.query_one("#session-rail", SessionRail)
        rail.set_sessions(list(book), a.uid)
        await pilot.pause()
        text = "".join(s.text for s in rail._lines)
        check("rail: the heading is there", "SESSIONS" in text, text[:40])
        check("rail: the count is there", "SESSIONS  2" in text, text[:40])
        check("rail: the active row is marked", "▌" in text)
        check("rail: a busy session shows its own glyph", "▸" in text, text)
        check("rail: an idle session shows the idle glyph", "·" in text)

        # A campaign outranks busy: the wave is the more useful number.
        class Run:
            wave = 3
            target = "x.test"

        b.hunt_run = Run()
        rail.set_sessions(list(book), a.uid)
        await pilot.pause()
        text = "".join(s.text for s in rail._lines)
        check("rail: a campaign shows its wave", "w3" in text, text)
        check("rail: and the state reads hacking", b.state() == "hacking",
              b.state())

        # Row geometry: the heading and the blank line are not rows.
        check("rail: the heading is not a clickable row",
              rail._row_of_line[0] == -1)
        check("rail: the first session is row 0", rail._row_of_line[2] == 0)
        check("rail: the second session is row 1", rail._row_of_line[3] == 1)

        # An empty book still renders rather than raising.
        rail.set_sessions([], -1)
        await pilot.pause()
        check("rail: an empty list renders", "(none)" in
              "".join(s.text for s in rail._lines))


# ---------------------------------------------------------------------------
# 7 — the switch is a UI fact, not a task fact
# ---------------------------------------------------------------------------

async def test_switch_is_ui_global(tmp: Path) -> None:
    """``/new-session`` must switch the *screen*, not the worker's own session.

    ``_mount_and_show`` is a ``@session_work`` worker, so it runs with
    ``sessions.CURRENT`` set to the session that spawned it. Every "which
    session" question inside the switch therefore has to be asked of the book's
    active index (``book.shown()``) rather than of ``book.current()``, which
    answers through ``CURRENT``.

    Getting this wrong is silent, which is why it is pinned here: the guard in
    ``_switch_session`` compared the target against itself, returned early, and
    the operator was left looking at the old transcript while the book said the
    new session was active. The rail lit the wrong row for the same reason, and
    the confirmation line was written into the transcript being left.
    """
    app = ZimZillaApp(_cfg(tmp))
    async with app.run_test(size=(150, 40)) as pilot:
        app.pop_screen()
        await pilot.pause()
        first = app.book.current()
        first.agent = FakeAgent("ONE")

        app._cmd_new_session(["second"])
        await pilot.pause()
        await pilot.pause()

        second = app.book.sessions[1]
        check("switch: the book made the new session active",
              app.book.shown() is second, app.book.shown().label)
        check("switch: the new transcript is the one on screen",
              second.chat.display is True and first.chat.display is False,
              f"{first.chat.display} {second.chat.display}")
        check("switch: the header names the new session",
              app.query_one(HeaderBar).session == "second",
              app.query_one(HeaderBar).session)

        # The rail marks the row that is on screen, not the worker's session.
        rail = app.query_one("#session-rail", SessionRail)
        check("switch: the rail marks the session on screen",
              rail.active_uid == second.uid,
              f"rail={rail.active_uid} shown={second.uid}")

        # The confirmation belongs in the transcript the operator is now in.
        one_text = "".join(l.text for l in
                           first.chat.query_one("#transcript").lines)
        two_text = "".join(l.text for l in
                           second.chat.query_one("#transcript").lines)
        check("switch: the confirmation landed in the new transcript",
              "session 2" in two_text, two_text[-120:])
        check("switch: and not in the one being left",
              "session 2 — second" not in one_text, one_text[-120:])

        # `--stay` creates without switching, and still reports in the new one.
        app._cmd_new_session(["--stay", "third"])
        await pilot.pause()
        await pilot.pause()
        third = app.book.sessions[2]
        check("switch: --stay leaves the screen where it was",
              app.book.shown() is second, app.book.shown().label)
        # A pane that was never on screen has no width, so its strips are empty
        # until it is shown — the write is deferred, not lost. Switch to it and
        # read what the operator would actually see.
        app._cmd_session(["3"])
        await pilot.pause()
        await pilot.pause()
        third_text = "".join(l.text for l in
                             third.chat.query_one("#transcript").lines)
        check("switch: --stay reports in the session it created",
              "session 3 created" in third_text, third_text[-120:])
        check("switch: and the screen went there when asked",
              app.book.shown() is third, app.book.shown().label)

        # Closing the session on screen re-shows the survivor and says so there.
        app._cmd_close_session([])
        await pilot.pause()
        await pilot.pause()
        survivor = app.book.shown()
        check("switch: closing the shown session leaves a shown one",
              survivor.chat is not None and survivor.chat.display is True)
        survivor_text = "".join(l.text for l in
                                survivor.chat.query_one("#transcript").lines)
        check("switch: the close is reported in the surviving transcript",
              "session closed" in survivor_text, survivor_text[-120:])


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

async def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="zim-sessions-"))
    test_book(tmp)
    await test_context(tmp)
    await test_app(tmp)
    await test_concurrent(tmp)
    test_commands()
    await test_rail()
    await test_switch_is_ui_global(tmp)

    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    for name in failed:
        print(f"  FAILED: {name}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

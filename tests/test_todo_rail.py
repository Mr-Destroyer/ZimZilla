"""Regression suite for the model-owned todo list reaching the rail.

Run:  ./.venv/bin/python tests/test_todo_rail.py

The operator reported:

    "it says it set 3 todo, but in the todo panel it shows nothing"

The tool ran, the transcript said ``todo list set: 3 item(s)``, and the rail
kept saying ``(none)``. The cause is an ordering bug in ``Agent.run_turn``:

    yield {"type": "tool_result", ...}      # <- the UI paints the rail HERE
    ...
    if call.name == "todo_set":
        self.todos = meta.get("todos", [])  # <- the list is stored AFTER

``ZimZillaApp._handle_event`` refreshes the rail on the ``tool_result`` event
by reading ``self.agent.todos``. At that moment the agent has not yet stored
the list, so the rail is handed the *previous* list — empty on the first
``todo_set`` of a session. Nothing repaints it afterwards, so the panel stays
empty until some later todo tool happens to land, and even then it shows the
list from one call ago.

Three behaviours are pinned here:

1. ``agent.todos`` is already updated when the ``tool_result`` event for
   ``todo_set`` is yielded — the event the UI paints from.
2. The same holds for ``todo_note``, so a note shows up on the call that
   added it rather than the next one.
3. The rail, driven through the real app event handler, shows the items.

No network: ``_stream_once`` is stubbed with canned messages, exactly as
``test_agent_limits`` does.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_HOME = Path(tempfile.mkdtemp(prefix="zim-todo-home-"))
os.environ["ZIMZILLA_HOME"] = str(_HOME)

from zimzilla.agent import Agent  # noqa: E402
from zimzilla.config import Config  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    RESULTS.append((name, ok, extra))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {extra}")


class _Blk:
    def __init__(self, **k):
        self.__dict__.update(k)

    def model_dump(self, exclude_none: bool = False) -> dict:
        return {k: v for k, v in self.__dict__.items()
                if not (exclude_none and v is None)}


class _Usage:
    def __init__(self, inp: int = 10, out: int = 10):
        self.input_tokens = inp
        self.output_tokens = out


class _Msg:
    def __init__(self, content, stop_reason=None, usage=None):
        self.content = content
        self.stop_reason = stop_reason
        self.usage = usage


def _cfg(workdir: Path, **kw) -> Config:
    return Config.from_env(workdir=workdir, api_key="x",
                           base_url="http://localhost:4001", **kw)


def _call(name: str, inp: dict, cid: str) -> _Msg:
    return _Msg([_Blk(type="tool_use", id=cid, name=name, input=inp)],
                stop_reason="tool_use")


def _done(msg: str = "Done.") -> _Msg:
    return _Msg([_Blk(type="text", text=msg)], stop_reason="end_turn")


def _stub(agent: Agent, messages: list[_Msg]) -> dict:
    state = {"n": 0}

    async def fake_stream(max_tokens=None):
        i = state["n"]
        state["n"] += 1
        msg = messages[min(i, len(messages) - 1)]
        if msg.usage is None:
            msg.usage = _Usage()
        yield (None, msg)

    agent._stream_once = fake_stream  # type: ignore[assignment]
    return state


async def _drive(agent: Agent, text: str = "go"):
    events = []
    async for ev in agent.run_turn(text):
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# 1 — the list is stored before the event the UI paints from
# ---------------------------------------------------------------------------

async def test_todos_are_live_at_tool_result(tmp: Path) -> None:
    """The exact bug: at ``tool_result`` the agent must already hold the list."""
    agent = Agent(_cfg(tmp))
    items = [
        {"id": "a", "todo": "read the project", "status": "pending"},
        {"id": "b", "todo": "find the bug", "status": "pending"},
        {"id": "c", "todo": "fix it", "status": "pending"},
    ]
    _stub(agent, [
        _call("todo_set", {"items": items}, "t1"),
        _done(),
    ])

    seen_at_result: list[list[dict]] = []
    async for ev in agent.run_turn("go"):
        if ev["type"] == "tool_result" and ev["name"] == "todo_set":
            # This is the moment ZimZillaApp._handle_event reads agent.todos.
            seen_at_result.append(list(agent.todos))

    check("todo_set: the tool ran", len(seen_at_result) == 1,
          f"{len(seen_at_result)} tool_result event(s)")
    if seen_at_result:
        got = seen_at_result[0]
        check("todo_set: the list is stored when the event is yielded",
              len(got) == 3, f"{len(got)} item(s) at tool_result")
        check("todo_set: the items are the ones the model set",
              [i.get("id") for i in got] == ["a", "b", "c"],
              str([i.get("id") for i in got]))
    check("todo_set: the agent holds the list after the turn",
          len(agent.todos) == 3, f"{len(agent.todos)} item(s)")


# ---------------------------------------------------------------------------
# 2 — a note is on the item by the time its event is yielded
# ---------------------------------------------------------------------------

async def test_note_is_live_at_tool_result(tmp: Path) -> None:
    agent = Agent(_cfg(tmp))
    items = [{"id": "a", "todo": "read the project", "status": "pending"}]
    _stub(agent, [
        _call("todo_set", {"items": items}, "t1"),
        _call("todo_note", {"id": "a", "note": "5404 files"}, "t2"),
        _done(),
    ])

    seen_at_note: list[list[dict]] = []
    async for ev in agent.run_turn("go"):
        if ev["type"] == "tool_result" and ev["name"] == "todo_note":
            seen_at_note.append([dict(i) for i in agent.todos])

    check("todo_note: the tool ran", len(seen_at_note) == 1,
          f"{len(seen_at_note)} tool_result event(s)")
    if seen_at_note:
        note = seen_at_note[0][0].get("note") if seen_at_note[0] else None
        check("todo_note: the note is on the item when the event is yielded",
              note == "5404 files", repr(note))


# ---------------------------------------------------------------------------
# 3 — the rail itself, driven through the app's real event handler
# ---------------------------------------------------------------------------

async def test_rail_shows_the_items(tmp: Path) -> None:
    from zimzilla.ui.app import ZimZillaApp
    from zimzilla.ui.rails import TodoRail

    cfg = _cfg(tmp)
    cfg.state_dir = tmp / "state"
    cfg.boot_rain = False
    app = ZimZillaApp(cfg)
    async with app.run_test(size=(141, 35)) as pilot:
        app.pop_screen()
        await pilot.pause()

        items = [
            {"id": "a", "todo": "read the project", "status": "pending"},
            {"id": "b", "todo": "find the bug", "status": "pending"},
            {"id": "c", "todo": "fix it", "status": "pending"},
        ]
        _stub(app.agent, [
            _call("todo_set", {"items": items}, "t1"),
            _done(),
        ])

        async for ev in app.agent.run_turn("go"):
            await app._handle_event(ev)
        await pilot.pause()

        rail = app.query_one(TodoRail)
        check("rail: the rail holds the items", len(rail.todos) == 3,
              f"{len(rail.todos)} item(s)")
        check("rail: the rail is not empty", bool(rail.todos),
              str(rail.todos))


async def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="zim-todo-"))
    await test_todos_are_live_at_tool_result(tmp)
    await test_note_is_live_at_tool_result(tmp)
    await test_rail_shows_the_items(tmp)

    failed = [r for r in RESULTS if not r[1]]
    print()
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    if failed:
        print("FAILED:")
        for name, _, extra in failed:
            print(f"  - {name}  {extra}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

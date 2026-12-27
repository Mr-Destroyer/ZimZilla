"""Regression suite for the stacked left rails.

Run:  python tests/test_rails_layout.py

The loop rail and the todo rail share one column on the left. That column is
the thing that has to hold together, and it broke twice in ways a screenshot
would have caught and a unit test would not:

  * the loop rail was ``height: 100%`` inside the column, so it claimed the
    whole height and pushed the todo rail below the screen — the todo section
    was simply not there;
  * the rails were given ``width: 1fr`` inside an auto-width column, which
    resolves against the *screen*, so they took the whole terminal and pushed
    the transcript off the right edge.

So this suite asserts geometry, not wiring: both rails inside the main area,
sharing one width, the todo rail below the loop rail, and the transcript still
holding the rest of the row. It also pins the two ways the column is put away —
narrow terminals and focus mode — because hiding the rails but not the column
leaves an empty gutter eating the transcript's width.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_HOME = Path(tempfile.mkdtemp(prefix="zim-rails-home-"))
os.environ["ZIMZILLA_HOME"] = str(_HOME)

from textual.events import MouseMove  # noqa: E402

from zimzilla.config import Config  # noqa: E402
from zimzilla.ui.app import ZimZillaApp  # noqa: E402
from zimzilla.ui.rails import LoopRail, TelemetryRail, TodoRail  # noqa: E402
from zimzilla.ui.widgets import ChatPane  # noqa: E402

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


async def test_stack(tmp: Path) -> None:
    app = ZimZillaApp(_cfg(tmp))
    async with app.run_test(size=(141, 35)) as pilot:
        app.pop_screen()
        await pilot.pause()

        loop = app.query_one(LoopRail)
        todo = app.query_one(TodoRail)
        chat = app.query_one(ChatPane)
        main = app.query_one("#main")

        # ---- both rails are on screen, in the main area ---------------------
        check("stack: the loop rail is visible", loop.display is True)
        check("stack: the todo rail is visible", todo.display is True)
        check("stack: the todo rail is inside the main area",
              main.region.contains_region(todo.region),
              f"{todo.region} in {main.region}")
        check("stack: the todo rail has real height", todo.region.height > 0,
              str(todo.region))

        # ---- one column, one width -----------------------------------------
        check("stack: the rails share a width",
              loop.region.width == todo.region.width,
              f"{loop.region.width} vs {todo.region.width}")
        check("stack: the rails share a left edge",
              loop.region.x == todo.region.x,
              f"{loop.region.x} vs {todo.region.x}")
        check("stack: the todo rail sits below the loop rail",
              todo.region.y >= loop.region.bottom,
              f"loop bottom {loop.region.bottom}, todo top {todo.region.y}")
        check("stack: the column is not the whole terminal",
              loop.region.width < app.size.width // 2,
              f"{loop.region.width} of {app.size.width}")

        # ---- the transcript keeps the rest of the row ----------------------
        check("stack: the transcript starts at the column's right edge",
              chat.region.x == loop.region.right,
              f"{chat.region.x} vs {loop.region.right}")
        check("stack: the transcript is the widest pane",
              chat.region.width > loop.region.width,
              f"{chat.region.width} vs {loop.region.width}")
        check("stack: the transcript reaches the telemetry rail",
              chat.region.right == app.query_one(TelemetryRail).region.x,
              f"{chat.region.right} vs "
              f"{app.query_one(TelemetryRail).region.x}")

        # ---- the todo rail is the half that grows --------------------------
        check("stack: the loop rail is only as tall as its diagram",
              loop.region.height < main.region.height,
              f"{loop.region.height} of {main.region.height}")
        check("stack: the todo rail takes the remaining height",
              todo.region.bottom == main.region.bottom,
              f"{todo.region.bottom} vs {main.region.bottom}")

        # ---- a drag on either rail resizes the shared column ---------------
        start = loop.region.width
        await pilot.mouse_down(loop, (start - 1, 3))
        await pilot._post_mouse_events([MouseMove], loop, (start + 9, 3), button=1)
        await pilot.pause()
        await pilot.mouse_up(loop, (start + 9, 3))
        await pilot.pause()
        check("stack: dragging the loop rail widens the column",
              loop.region.width > start, f"{start} -> {loop.region.width}")
        check("stack: the todo rail follows the drag",
              todo.region.width == loop.region.width,
              f"{todo.region.width} vs {loop.region.width}")
        check("stack: the transcript gives up the width",
              chat.region.x == loop.region.right,
              f"{chat.region.x} vs {loop.region.right}")

        start = todo.region.width
        await pilot.mouse_down(todo, (start - 1, 3))
        await pilot._post_mouse_events([MouseMove], todo, (start + 5, 3), button=1)
        await pilot.pause()
        await pilot.mouse_up(todo, (start + 5, 3))
        await pilot.pause()
        check("stack: dragging the todo rail widens the column too",
              todo.region.width > start, f"{start} -> {todo.region.width}")
        check("stack: the loop rail follows that drag",
              loop.region.width == todo.region.width,
              f"{loop.region.width} vs {todo.region.width}")

        # ---- narrow: the column goes, not just the rails -------------------
        await pilot.resize_terminal(90, 30)
        await pilot.pause()
        check("narrow: the loop rail is hidden", loop.display is False)
        check("narrow: the todo rail is hidden", todo.display is False)
        check("narrow: the transcript takes the whole width",
              chat.region.x == 0 and chat.region.width == 90,
              str(chat.region))

        await pilot.resize_terminal(141, 35)
        await pilot.pause()
        check("wide: the loop rail comes back", loop.display is True)
        check("wide: the todo rail comes back", todo.display is True)
        check("wide: the rails are still one width",
              loop.region.width == todo.region.width,
              f"{loop.region.width} vs {todo.region.width}")

        # ---- focus mode: same, and the width is handed over ----------------
        await pilot.click("#focus-toggle")
        await pilot.pause()
        check("focus: the todo rail is hidden", todo.display is False)
        check("focus: the transcript takes the whole width",
              chat.region.x == 0 and chat.region.width == 141,
              str(chat.region))

        await pilot.click("#focus-toggle")
        await pilot.pause()
        check("unfocus: the todo rail returns", todo.display is True)
        check("unfocus: the rails are still one width",
              loop.region.width == todo.region.width,
              f"{loop.region.width} vs {todo.region.width}")


async def test_todo_content(tmp: Path) -> None:
    """The rail paints what the model set, and repaints on a palette change."""
    app = ZimZillaApp(_cfg(tmp))
    async with app.run_test(size=(141, 35)) as pilot:
        app.pop_screen()
        await pilot.pause()
        todo = app.query_one(TodoRail)

        check("content: an empty list says so",
              "(none)" in str(todo.render()), str(todo.render())[:60])

        todo.set_todos([
            {"id": "a", "todo": "read the commit", "status": "done"},
            {"id": "b", "todo": "fix the rail", "status": "pending",
             "note": "height was 100%"},
        ])
        await pilot.pause()
        painted = str(todo.render())
        check("content: a done item is ticked", "✔" in painted, painted[:80])
        check("content: a pending item is not", "○" in painted, painted[:80])
        check("content: the id is shown", "[a]" in painted, painted[:80])
        check("content: the task is shown", "read the commit" in painted,
              painted[:80])
        check("content: the note is shown", "height was 100%" in painted,
              painted[:80])

        # A palette change must repaint, or /theme leaves the rail stale.
        todo.apply_palette(app.palette)
        await pilot.pause()
        check("content: a palette change keeps the list",
              "read the commit" in str(todo.render()))


def test_wiring() -> None:
    rails = (ROOT / "zimzilla" / "ui" / "rails.py").read_text()
    app = (ROOT / "zimzilla" / "ui" / "app.py").read_text()
    check("wiring: the loop rail sizes to its content",
          "height: auto;" in rails.split("class LoopRail")[1].split("class ")[0])
    check("wiring: the todo rail takes the rest",
          "height: 1fr;" in rails.split("class TodoRail")[1].split("class ")[0])
    check("wiring: the column owns the width",
          "#left-rails {" in app and "width: 26;" in app)
    check("wiring: the rails fill the column, not the screen",
          "#left-rails > LoopRail, #left-rails > TodoRail" in app
          and "width: 100%;" in app)
    check("wiring: narrow hides the column",
          "Screen.narrow #left-rails" in app)
    check("wiring: focus mode hides the column",
          "Screen.focus-mode #left-rails" in app)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="zim-rails-") as td:
        asyncio.run(test_stack(Path(td)))
        asyncio.run(test_todo_content(Path(td)))
    test_wiring()
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 0 if not failed else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    finally:
        shutil.rmtree(_HOME, ignore_errors=True)

"""Mission Control rails: the loop state machine and the telemetry column.

These sit either side of the transcript and are the difference between a log
viewer and an instrument panel. Both are plain ``Static`` widgets that
``update()`` a Rich ``Text`` — the same pattern ``HeaderBar``/``StatusBar``
already use in ``widgets.py`` — so they add no rendering machinery.

Deliberately *not* rain-aware: ``RainRichLog`` paints rain inside its own blank
cells because Textual's compositor does not blend widgets across layers, so a
lower layer would simply be hidden. The rails are crisp instead, which also
keeps the numbers legible.

The loop rail is comprehension, not information. It tells the operator nothing
they could not read off the transcript; its job is to make the agent's cycle
legible at a glance.
"""

from __future__ import annotations

from collections import deque

from rich.text import Text
from textual.events import MouseDown, MouseMove, MouseUp
from textual.geometry import Offset
from textual.widgets import Static

from ..theme import Palette

# The cycle, in order. `idle` is the resting state between turns.
#
# `hacking` is the one stage that is not part of a turn. A `/bug-hunt` campaign
# is not a turn — it is a run of its own that outlives any single one, and it
# drives its workers itself rather than streaming them through the main agent.
# Without a stage of its own the rail had nothing to show for it and sat on
# IDLE for the whole engagement, which reads as "nothing is happening" while
# ten agents are in fact attacking the target. While it is lit, the per-call
# nodes below are dark — and that is the honest reading: the main agent's cycle
# is genuinely not the thing running.
STAGES: tuple[str, ...] = ("thinking", "calling", "observing", "hacking", "idle")
STAGE_LABEL = {
    "thinking": "THINK",
    "calling": "CALL",
    "observing": "OBSERVE",
    "hacking": "HACK",
    "idle": "IDLE",
}

# Block glyphs, low to high. Index = intensity.
_SPARK = " ▁▂▃▄▅▆▇█"
# Fill glyphs for the context gauge.
_FULL, _EMPTY = "▓", "░"


class RailResizeMixin:
    """Drag a rail's inner border to resize it with the mouse.

    Mixed into both side rails so either edge of the transcript can be dragged.
    ``RESIZE_EDGE`` names the border carrying the handle: ``"right"`` for a rail
    on the left of the layout, ``"left"`` for one on the right. Subclasses call
    ``_init_resize()`` from their own ``__init__``.
    """

    RESIZE_EDGE = "right"
    MIN_WIDTH = 12
    MAX_WIDTH = 48
    DEFAULT_WIDTH = 14
    #: Columns along the inner edge that start a drag.
    RESIZE_GUTTER = 2

    def _init_resize(self) -> None:
        self._rail_width = self.DEFAULT_WIDTH
        self._rail_dragging = False
        self._rail_origin_x = 0
        self._rail_origin_width = self.DEFAULT_WIDTH

    def _rail_handle_at(self, offset: Offset) -> bool:
        """Is *offset* on the draggable edge of this rail?"""
        width = self.size.width or self._rail_width
        if self.RESIZE_EDGE == "right":
            return offset.x >= width - self.RESIZE_GUTTER
        return offset.x < self.RESIZE_GUTTER

    def _apply_rail_width(self, width: int) -> None:
        width = max(self.MIN_WIDTH, min(self.MAX_WIDTH, int(width)))
        self._rail_width = width
        self._resize_target().styles.width = width

    def _resize_target(self):
        """The widget whose width a drag on this rail actually sets.

        The left rails are stacked in one column, so dragging either edge has
        to resize the *column*: setting only the rail's own width would leave
        the two rails at different widths and put a ragged edge against the
        transcript. A rail that is not in a column resizes itself.
        """
        parent = self.parent
        if parent is not None and parent.has_class("-rail-column"):
            return parent
        return self

    def on_mouse_down(self, event: MouseDown) -> None:
        if event.button != 1 or not self._rail_handle_at(event.offset):
            return
        event.stop()
        # The screen arms a text selection on mouse-down *before* the widget
        # sees the event, so without this a resize drag would end in a
        # TextSelected that copies the whole rail to the clipboard.
        self.screen.clear_selection()
        self._rail_dragging = True
        self._rail_origin_x = event.screen_x
        self._rail_origin_width = self.size.width or self._rail_width
        self.add_class("-resizing")
        self.capture_mouse()

    def on_mouse_move(self, event: MouseMove) -> None:
        if not self._rail_dragging:
            return
        event.stop()
        delta = event.screen_x - self._rail_origin_x
        if self.RESIZE_EDGE == "left":
            delta = -delta
        self._apply_rail_width(self._rail_origin_width + delta)

    def on_mouse_up(self, event: MouseUp) -> None:
        if not self._rail_dragging:
            return
        event.stop()
        self._rail_dragging = False
        self.remove_class("-resizing")
        self.release_mouse()


def _fmt_k(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


class LoopRail(RailResizeMixin, Static):
    """The agent's cycle as a four-node state machine, with the active node lit."""

    RESIZE_EDGE = "right"
    MIN_WIDTH = 12
    MAX_WIDTH = 44
    DEFAULT_WIDTH = 14

    DEFAULT_CSS = """
    LoopRail {
        width: 14;
        /* `auto`, not 100%: the loop rail is the top half of the left column
           and must be exactly as tall as its cycle diagram. At 100% it claims
           the whole column and pushes the todo rail out of the layout
           entirely — the todo rail then renders below the screen and is
           invisible, which is what "I can't see the todo section" was. */
        height: auto;
        padding: 0 1;
        border-right: heavy $secondary;
    }
    /* Light the edge while it is being dragged, so the handle is discoverable. */
    LoopRail.-resizing {
        border-right: heavy $accent;
    }
    """

    def __init__(self, palette: Palette, **kwargs) -> None:
        super().__init__(**kwargs)
        self.palette = palette
        self.stage = "idle"
        self.turn = 0
        self.iteration = 0
        self.pulse = False
        #: Live campaign progress, while one is running. ``None`` when no hunt
        #: is up, which is what makes the counter block fall back to turn/iter.
        self.hunt: dict | None = None
        #: Last few stages, newest last — a short breadcrumb of the cycle.
        self.trail: deque[str] = deque(maxlen=6)
        #: Set when the turn stopped at a round cap rather than finishing. A
        #: capped turn and a finished one both end with the stage at ``idle``,
        #: so without this they render identically — which is how a long task
        #: that ran out of rounds looked exactly like one that was done. Held
        #: as a dict so the rail can say which cap and how far it got.
        self.cap: dict | None = None
        self._init_resize()

    def set_stage(self, stage: str) -> None:
        if stage not in STAGE_LABEL:
            return
        if stage != self.stage:
            self.trail.append(stage)
        self.stage = stage
        self.render_rail()

    def set_capped(self, rounds: int, limit: int, hard: bool = False) -> None:
        """Record that the turn stopped at a round cap, and repaint.

        Deliberately *not* cleared by ``set_stage("idle")``: the whole point is
        to outlive the idle transition, so the rail still says the turn was cut
        short after it has gone quiet. Cleared at the start of the next turn.
        """
        self.cap = {"rounds": rounds, "limit": limit, "hard": hard}
        self.render_rail()

    def clear_cap(self) -> None:
        """Forget a previous turn's cap — called when a new turn starts."""
        if self.cap is not None:
            self.cap = None
            self.render_rail()

    def set_counters(self, turn: int, iteration: int) -> None:
        self.turn = turn
        self.iteration = iteration
        self.render_rail()

    def set_hunt(self, wave: int | None = 0, agents: int = 0,
                 done: int = 0) -> None:
        """Show live campaign progress, or clear it by passing ``wave=None``.

        A hunt has no turn and no iteration to report — those belong to the main
        agent, which is not the thing running. What the operator wants from the
        rail mid-campaign is how far in it is and how many agents are working.
        """
        if wave is None:
            self.hunt = None
        else:
            self.hunt = {"wave": wave, "agents": agents, "done": done}
        self.render_rail()

    def tick_pulse(self) -> None:
        """Called on a timer; makes the active node breathe."""
        self.pulse = not self.pulse
        self.render_rail()

    def render_rail(self) -> None:
        self.update(self.rail_text())

    def rail_text(self) -> Text:
        """Build the rail's content, without touching the widget.

        Split out of :meth:`render_rail` so the layout can be asserted without
        a running app: ``update()`` reaches for ``self.app.console``, which
        raises ``NoActiveAppError`` outside one, and the stage list is exactly
        the thing worth testing.
        """
        p = self.palette
        t = Text()
        t.append("LOOP\n\n", style=f"bold {p.accent}")

        for i, stage in enumerate(STAGES):
            active = stage == self.stage
            last = i == len(STAGES) - 1
            # A capped turn is sitting at `idle` but is NOT finished, so the
            # idle node must not read as the resting state. Rendered amber with
            # its own label rather than the dim IDLE, because the two are
            # otherwise indistinguishable — the failure this exists to fix.
            capped_idle = stage == "idle" and self.cap is not None
            if capped_idle:
                mark = "◼"
                style = f"bold {p.amber}"
            elif active:
                # The lit node alternates between two marks so it reads as alive
                # without needing a colour Textual would blend off-palette.
                mark = "◉" if self.pulse else "◎"
                style = f"bold {p.accent}"
            else:
                mark = "○"
                style = p.dim
            t.append(f" {mark} ", style=style)
            t.append("CAPPED" if capped_idle else STAGE_LABEL[stage], style=style)
            t.append("\n")
            if not last:
                # Connector: bright only up to the active node.
                below = STAGES[i + 1] == self.stage
                t.append("  │\n", style=p.accent if below else p.dim)

        t.append("\n")
        if self.hunt is None:
            t.append("turn ", style=p.dim)
            t.append(f"{self.turn}\n", style=p.primary)
            if self.cap is not None:
                # The round count replaces the iteration readout: after a cap
                # the iteration number is the same thing, and what matters is
                # that it hit a limit. `/continue` is named because that is the
                # command that picks the work back up.
                t.append("rounds ", style=p.dim)
                t.append(f"{self.cap['rounds']}\n", style=f"bold {p.amber}")
                t.append("cap ", style=p.dim)
                t.append(f"{self.cap['limit']}\n", style=f"bold {p.amber}")
            else:
                t.append("iter ", style=p.dim)
                t.append(f"{self.iteration}\n", style=p.primary)
        else:
            # A campaign has no turn or iteration to report, so showing the
            # main agent's would be a lie about what is running. Wave and agent
            # count are what is actually moving.
            wave = self.hunt.get("wave") or 0
            agents = self.hunt.get("agents") or 0
            done = self.hunt.get("done") or 0
            t.append("wave ", style=p.dim)
            t.append(f"{wave}\n", style=f"bold {p.accent}")
            t.append("agent ", style=p.dim)
            t.append(f"{done}/{agents}\n" if agents else "-\n", style=p.primary)

        if self.trail:
            t.append("\n")
            t.append("│", style=p.dim)
            t.append("".join(_glyph_for(s) for s in self.trail), style=p.dim)

        return t

    def apply_palette(self, palette: Palette) -> None:
        self.palette = palette
        self.render_rail()

    def on_mount(self) -> None:
        self.render_rail()


class TodoRail(RailResizeMixin, Static):
    """The model's todo list, beside the loop rail's turn/iter readout.

    The model sets, recalls and notes items through the todo_* tools; the
    harness stores them on the agent and this rail paints them so a long task
    never reads as "stopped with no progress". Each item shows its id, the
    task, and any note the model attached — done items are ticked.
    """

    RESIZE_EDGE = "right"
    MIN_WIDTH = 14
    MAX_WIDTH = 60
    DEFAULT_WIDTH = 26

    DEFAULT_CSS = """
    TodoRail {
        width: 26;
        /* The todo rail takes whatever height the loop rail leaves in the
           left column. It is the half that grows: a long list scrolls here
           rather than pushing the loop rail off the top. */
        height: 1fr;
        padding: 0 1;
        border-right: heavy $secondary;
        /* The two rails share a column, so without a rule between them the
           loop's trail glyphs run straight into the TODOS heading and the
           stack reads as one panel. */
        border-top: heavy $secondary;
    }
    TodoRail.-resizing {
        border-right: heavy $accent;
    }
    """

    def __init__(self, palette: Palette, **kwargs) -> None:
        super().__init__(**kwargs)
        self.palette = palette
        self.todos: list[dict] = []
        self._init_resize()

    def set_todos(self, todos: list[dict]) -> None:
        self.todos = list(todos or [])
        self.render_todos()

    def render_todos(self) -> None:
        p = self.palette
        t = Text()
        t.append("TODOS\n\n", style=f"bold {p.accent}")
        if not self.todos:
            t.append("(none)\n", style=p.dim)
        else:
            for item in self.todos:
                mark = "✔" if item.get("status") == "done" else "○"
                style = p.accent if item.get("status") == "done" else p.primary
                t.append(f" {mark} ", style=style)
                t.append(f"[{item.get('id', '?')}] ", style=f"bold {p.dim}")
                t.append(item.get("todo", ""), style=style)
                if item.get("note"):
                    t.append(f" — {item['note']}", style=p.dim)
                t.append("\n")
        self.update(t)

    def apply_palette(self, palette: Palette) -> None:
        self.palette = palette
        self.render_todos()

    def on_mount(self) -> None:
        self.render_todos()


def _glyph_for(stage: str) -> str:
    return {"thinking": "▪", "calling": "▸", "observing": "▪",
            "hacking": "◈", "idle": "·"}.get(stage, "·")


class Waveform(Static):
    """Throughput as a scrolling signal — dense while streaming, flat when idle."""

    DEFAULT_CSS = """
    Waveform {
        height: 3;
        padding: 0 1;
    }
    """

    def __init__(self, palette: Palette, width: int = 26, **kwargs) -> None:
        super().__init__(**kwargs)
        self.palette = palette
        self.width = width
        self.samples: deque[float] = deque([0.0] * width, maxlen=width)
        #: The newest sample, kept so the caption can name the live rate.
        self.latest = 0.0

    def push(self, sample: float) -> None:
        self.latest = max(0.0, float(sample))
        self.samples.append(self.latest)
        self.render_wave()

    def render_wave(self) -> None:
        p = self.palette
        peak = max(self.samples) or 1.0
        t = Text()
        for v in self.samples:
            level = int(round((v / peak) * (len(_SPARK) - 1)))
            t.append(_SPARK[level], style=p.accent if level > 2 else p.dim)
        # Name the signal: an unlabelled graph reads as decoration. The number
        # is the newest sample, which is the same thing the rightmost glyph
        # shows, said in digits.
        t.append("\n")
        t.append("tok/s ", style=p.dim)
        t.append(f"{self.latest:5.1f}", style=f"bold {p.accent}" if self.latest else p.dim)
        t.append("  peak ", style=p.dim)
        t.append(f"{peak:5.1f}", style=p.primary)
        self.update(t)

    def apply_palette(self, palette: Palette) -> None:
        self.palette = palette
        self.render_wave()

    def on_resize(self, event) -> None:
        # The rail is mouse-resizable, so the graph follows its column rather
        # than stranding a fixed-width signal in a wider rail.
        self.set_window(max(8, self.content_size.width or event.size.width - 2))

    def set_window(self, width: int) -> None:
        """Re-scale the sample window to *width* cells."""
        width = max(8, int(width))
        if width == self.width:
            return
        # Keep the newest samples and pad the left with idle ones, so the live
        # edge of the signal stays anchored to the right.
        self.width = width
        self.samples = deque(self.samples, maxlen=width)
        self.samples.extendleft([0.0] * max(0, width - len(self.samples)))
        self.render_wave()

    def on_mount(self) -> None:
        self.render_wave()


class ContextGauge(Static):
    """How full the model's context window is, and where compaction trips."""

    DEFAULT_CSS = """
    ContextGauge {
        height: 4;
        padding: 0 1;
    }
    """

    def __init__(self, palette: Palette, total: int = 128_000, width: int = 10, **kwargs) -> None:
        super().__init__(**kwargs)
        self.palette = palette
        self.total = max(1, total)
        self.width = width
        self.used = 0
        #: The token count the agent will compact at, or 0 when unknown. Drawn
        #: as a marker on the bar and named underneath, so the operator can see
        #: the wall before hitting it rather than reading "400 bad request".
        self.threshold = 0
        #: Set while a compaction is running: the bar then animates a folding
        #: sweep instead of sitting still, because the one thing the rail must
        #: not do during a compaction is look like nothing is happening.
        self.compacting = False
        self._frame = 0

    def set(self, used: int, total: int | None = None,
            threshold: int | None = None) -> None:
        self.used = max(0, int(used))
        if total:
            self.total = max(1, int(total))
        if threshold is not None:
            self.threshold = max(0, int(threshold))
        self.render_gauge()

    def set_compacting(self, active: bool) -> None:
        self.compacting = bool(active)
        self._frame = 0
        self.render_gauge()

    def tick(self) -> None:
        """Advance the folding sweep one frame (only paints while compacting)."""
        if not self.compacting:
            return
        self._frame += 1
        self.render_gauge()

    @property
    def ratio(self) -> float:
        return min(1.0, self.used / self.total)

    def gauge_text(self) -> Text:
        """Build the gauge's content without touching the widget.

        Split out of :meth:`render_gauge` for the same reason ``rail_text`` is
        split out of ``LoopRail``: the layout is worth asserting without a
        running app, and ``update()`` needs one.
        """
        p = self.palette
        ratio = self.ratio
        filled = int(round(ratio * self.width))
        # Amber past 70%, red past 90% — the same escalation the modes use.
        if ratio >= 0.9:
            bar_style = f"bold {p.red}"
        elif ratio >= 0.7:
            bar_style = f"bold {p.amber}"
        else:
            bar_style = p.accent

        # Where the compaction trips, in cells. Clamped into the bar so a
        # threshold outside the window still marks an edge rather than vanishing.
        mark = -1
        if self.threshold and self.total:
            mark = min(self.width - 1, max(0, int(round(
                min(1.0, self.threshold / self.total) * self.width))))

        # The folding sweep: a cursor travelling left to right, with the cells
        # behind it drawn as already-folded. It loops rather than completing,
        # because compaction reports no progress and a bar that finished would
        # be inventing some.
        cursor = (self._frame * 2) % (self.width + 6) if self.compacting else -1

        t = Text()
        t.append("context", style=p.dim)
        if self.compacting:
            t.append(" ⟲ folding", style=f"bold {p.amber}")
        t.append("\n")
        for i in range(self.width):
            if i == mark:
                t.append("┊", style=f"bold {p.amber}")
            elif self.compacting and i < cursor:
                t.append("▒", style=p.dim)
            elif self.compacting and i == cursor:
                t.append("▸", style=f"bold {p.accent}")
            elif i < filled:
                t.append(_FULL, style=bar_style)
            else:
                t.append(_EMPTY, style=p.dim)
        t.append(f" {int(ratio * 100)}%\n", style=bar_style)
        t.append(f"{_fmt_k(self.used)} / {_fmt_k(self.total)}", style=p.dim)
        t.append("\n")
        if self.threshold:
            t.append("⟲ ", style=p.dim)
            t.append(f"compacts at {_fmt_k(self.threshold)}", style=p.dim)
        return t

    def render_gauge(self) -> None:
        # Tolerates being called outside a running app, like the telemetry
        # rail's cost line does: `update()` needs ``app.console``, and the
        # gauge's arithmetic is worth testing (and worth setting) without one.
        try:
            self.update(self.gauge_text())
        except Exception:  # noqa: BLE001 - no active app
            pass

    def apply_palette(self, palette: Palette) -> None:
        self.palette = palette
        self.render_gauge()

    def on_resize(self, event) -> None:
        # The rail is mouse-resizable; widen the bar to match, keeping the
        # " NN%" suffix that shares the bar's line inside the column.
        width = self.content_size.width or event.size.width - 2
        self.set_width(max(8, width - 5))

    def set_width(self, width: int) -> None:
        """Re-scale the bar to *width* cells."""
        width = max(8, int(width))
        if width == self.width:
            return
        self.width = width
        self.render_gauge()

    def on_mount(self) -> None:
        self.render_gauge()


class FileRiver(Static):
    """Files touched this session, with a bar per file showing how often."""

    DEFAULT_CSS = """
    FileRiver {
        height: auto;
        max-height: 14;
        padding: 0 1;
    }
    """

    MAX_ROWS = 10

    def __init__(self, palette: Palette, **kwargs) -> None:
        super().__init__(**kwargs)
        self.palette = palette
        #: path -> touch count, in first-seen order.
        self.touched: dict[str, int] = {}

    def touch(self, path: str) -> None:
        if not path:
            return
        self.touched[path] = self.touched.get(path, 0) + 1
        self.render_river()

    def clear(self) -> None:
        self.touched.clear()
        self.render_river()

    def render_river(self) -> None:
        p = self.palette
        t = Text()
        t.append("FILES\n", style=f"bold {p.accent}")
        if not self.touched:
            t.append("(none yet)\n", style=p.dim)
            self.update(t)
            return

        # Newest first, capped — the rail is a live view, not a full audit.
        items = list(self.touched.items())[-self.MAX_ROWS:]
        width = max(len(_short(path)) for path, _ in items)
        # Bars are absolute (one per touch, capped at 4), not normalised to the
        # busiest file: a lone touch is one bar, not a full gauge. A relative
        # scale would draw a single edit as if the file were hot.
        for path, count in reversed(items):
            bars = min(count, 4)
            t.append("▎" * bars + " " * (4 - bars + 1),
                     style=p.accent if count > 1 else p.dim)
            t.append(_short(path).ljust(width) + " ", style=p.primary)
            if count > 1:
                t.append(f"×{count}", style=p.dim)
            t.append("\n")
        self.update(t)

    def apply_palette(self, palette: Palette) -> None:
        self.palette = palette
        self.render_river()

    def on_mount(self) -> None:
        self.render_river()


def _short(path: str, limit: int = 18) -> str:
    """A path short enough for the rail: basename, prefixed if ambiguous."""
    name = path.rstrip("/").rsplit("/", 1)[-1]
    if len(name) > limit:
        return name[: limit - 1] + "…"
    return name


class CallStrip(Static):
    """The last few tool calls, newest first, with their outcome.

    The file river only knows about paths, so a session spent in bash would
    leave the rail blank. This is the condensed call log the old ActivityPane
    carried — the full output still lives in the transcript, where it belongs.
    """

    DEFAULT_CSS = """
    CallStrip {
        height: auto;
        max-height: 7;
        padding: 0 1;
    }
    """

    MAX_ROWS = 6
    #: glyph per outcome
    _MARK = {"run": ("⟳", "accent"), "ok": ("✔", "accent"), "fail": ("✖", "red")}

    def __init__(self, palette: Palette, **kwargs) -> None:
        super().__init__(**kwargs)
        self.palette = palette
        #: (name, outcome) newest last; outcome ∈ run | ok | fail
        self.calls: deque[tuple[str, str]] = deque(maxlen=self.MAX_ROWS)

    def note_call(self, name: str) -> None:
        """A tool just started."""
        self.calls.append((name, "run"))
        self.render_calls()

    def note_result(self, name: str, ok: bool) -> None:
        """The newest still-running call for *name* finished."""
        for i in range(len(self.calls) - 1, -1, -1):
            if self.calls[i] == (name, "run"):
                self.calls[i] = (name, "ok" if ok else "fail")
                break
        self.render_calls()

    def clear(self) -> None:
        self.calls.clear()
        self.render_calls()

    def render_calls(self) -> None:
        p = self.palette
        t = Text()
        t.append("RECENT\n", style=f"bold {p.accent}")
        if not self.calls:
            t.append("(none yet)\n", style=p.dim)
            self.update(t)
            return
        for name, outcome in reversed(self.calls):
            glyph, colour = self._MARK.get(outcome, ("·", "dim"))
            t.append(f" {glyph} ", style=f"bold {getattr(p, colour)}")
            t.append(name, style=p.primary if outcome != "fail" else p.red)
            t.append("\n")
        self.update(t)

    def apply_palette(self, palette: Palette) -> None:
        self.palette = palette
        self.render_calls()

    def on_mount(self) -> None:
        self.render_calls()


class TelemetryRail(RailResizeMixin, Static):
    """The right-hand column: throughput, context, cost, files.

    Composes the sub-widgets rather than drawing them itself, so each can be
    updated independently and the rail stays cheap to refresh.
    """

    RESIZE_EDGE = "left"
    MIN_WIDTH = 24
    MAX_WIDTH = 72
    DEFAULT_WIDTH = 32

    DEFAULT_CSS = """
    TelemetryRail {
        width: 32;
        height: 100%;
        border-left: heavy $secondary;
        /* Pack the sections from the top. Without this the last child absorbs
           the leftover height and FILES drifts to the bottom of the column,
           disconnected from the readout it belongs to. */
        align: left top;
    }
    /* Light the edge while it is being dragged, so the handle is discoverable. */
    TelemetryRail.-resizing {
        border-left: heavy $accent;
    }
    TelemetryRail #tel-title {
        height: 1;
        padding: 0 1;
    }
    TelemetryRail #tel-cost {
        height: 1;
        padding: 0 1;
    }
    """

    def __init__(self, palette: Palette, total_context: int = 128_000, **kwargs) -> None:
        super().__init__(**kwargs)
        self.palette = palette
        self.total_context = total_context
        self._init_resize()

    def compose(self):
        yield Static(id="tel-title")
        yield Waveform(self.palette, id="tel-wave")
        yield ContextGauge(self.palette, total=self.total_context, id="tel-gauge")
        yield Static(id="tel-cost")
        yield CallStrip(self.palette, id="tel-calls")
        yield FileRiver(self.palette, id="tel-files")

    def on_mount(self) -> None:
        self._render_title()
        self._render_cost()

    def _render_title(self) -> None:
        p = self.palette
        t = Text()
        t.append("⚡ TELEMETRY", style=f"bold {p.accent}")
        self.query_one("#tel-title", Static).update(t)

    def set_cost(self, cost: float, tok_in: int, tok_out: int) -> None:
        self._cost = (cost, tok_in, tok_out)
        self._render_cost()

    def _render_cost(self) -> None:
        p = self.palette
        cost, tok_in, tok_out = getattr(self, "_cost", (0.0, 0, 0))
        t = Text()
        t.append("$ ", style=p.dim)
        t.append(f"{cost:.4f}", style=f"bold {p.accent}")
        t.append("   ", style=p.dim)
        t.append(f"↑{_fmt_k(tok_in)}", style=p.primary)
        t.append(" ", style=p.dim)
        t.append(f"↓{_fmt_k(tok_out)}", style=p.accent)
        try:
            self.query_one("#tel-cost", Static).update(t)
        except Exception:
            pass

    # ---- pass-throughs ----------------------------------------------------
    def push_wave(self, sample: float) -> None:
        self.query_one("#tel-wave", Waveform).push(sample)

    def set_context(self, used: int, total: int | None = None,
                    threshold: int | None = None) -> None:
        """Set the gauge's reading, the window it is a share of, and the wall.

        ``total`` is passed when the active model's real window is known (the
        live catalog's figure, resolved in ``agent.context_window``) so the
        percentage is a share of *that* model's window rather than of the
        configured fallback. Omitted, the gauge keeps the total it was built
        with — which is what the boot and resize paths want, since they have no
        model reading to offer.

        ``threshold`` is ``agent.compact_threshold(window)``: the same number the
        loop compacts at, drawn as a marker so the operator can see the wall
        coming. Pass ``0`` to clear it.
        """
        gauge = self.query_one("#tel-gauge", ContextGauge)
        gauge.set(used, total, threshold)
        # Keep the rail's own copy in step, so a later `set_context(used)` with
        # no total does not snap the gauge back to the boot-time value.
        self.total_context = gauge.total

    def set_compacting(self, active: bool) -> None:
        """Put the gauge into (or out of) its folding animation."""
        try:
            self.query_one("#tel-gauge", ContextGauge).set_compacting(active)
        except Exception:  # noqa: BLE001 - a rail tick must not raise
            pass

    def tick_context(self) -> None:
        """Advance the gauge's compaction animation by one frame."""
        try:
            self.query_one("#tel-gauge", ContextGauge).tick()
        except Exception:  # noqa: BLE001
            pass

    def touch_file(self, path: str) -> None:
        if path:
            self.query_one("#tel-files", FileRiver).touch(path)

    def clear_files(self) -> None:
        self.query_one("#tel-files", FileRiver).clear()
        self.query_one("#tel-calls", CallStrip).clear()

    def note_call(self, name: str) -> None:
        self.query_one("#tel-calls", CallStrip).note_call(name)

    def note_result(self, name: str, ok: bool) -> None:
        self.query_one("#tel-calls", CallStrip).note_result(name, ok)

    def apply_palette(self, palette: Palette) -> None:
        self.palette = palette
        for w in self.query(Waveform):
            w.apply_palette(palette)
        for w in self.query(ContextGauge):
            w.apply_palette(palette)
        for w in self.query(FileRiver):
            w.apply_palette(palette)
        for w in self.query(CallStrip):
            w.apply_palette(palette)
        self.styles.border_left = ("heavy", palette.dim)
        self._render_title()
        self._render_cost()

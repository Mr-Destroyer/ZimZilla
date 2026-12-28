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

from rich.segment import Segment
from rich.text import Text
from textual.events import MouseDown, MouseMove, MouseUp
from textual.message import Message
from textual.geometry import Offset, Size
from textual.scroll_view import ScrollView
from textual.strip import Strip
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
        """Is *offset* on the draggable edge of this rail?

        Measured in the widget's *outer* coordinates, because that is what a
        mouse event's ``offset`` is: ``size`` excludes the border and padding,
        so using it put the handle two columns left of where the operator sees
        the edge.

        A rail that scrolls draws its scrollbar in the same columns the drag
        handle wants, so the scrollbar wins there: dragging the bar is how the
        operator moves the list, and a resize that started instead would be
        maddening. The handle is the columns just inside the bar.
        """
        width = self.outer_size.width or self._rail_width
        bar = self._scrollbar_columns()
        if self.RESIZE_EDGE == "right":
            edge = width - bar
            return edge - self.RESIZE_GUTTER <= offset.x < edge
        return bar <= offset.x < bar + self.RESIZE_GUTTER

    def _scrollbar_columns(self) -> int:
        """Columns the vertical scrollbar occupies, 0 when it is not shown."""
        try:
            if self.show_vertical_scrollbar:
                return max(1, self.scrollbar_size_vertical)
        except Exception:
            pass
        return 0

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


class TodoRail(RailResizeMixin, ScrollView):
    """The model's todo list, beside the loop rail's turn/iter readout.

    The model sets, recalls and notes items through the todo_* tools; the
    harness stores them on the agent and this rail paints them so a long task
    never reads as "stopped with no progress".

    Two things make it a list rather than a paragraph:

    * **A tick box per item.** ``[x]`` for done, ``[ ]`` for pending, drawn as
      a real box so the state is legible at a glance instead of being carried
      by a glyph's colour. The box is the first thing on the line, which is
      what makes a column of them read as a checklist.
    * **It scrolls.** A campaign can set thirty items and the rail is a dozen
      rows tall; without scrolling the tail was simply unreachable. This is a
      ``ScrollView`` — it renders its own lines and owns its scrollbar — so the
      wheel, the scrollbar and the keyboard all move the same list.

    ``ScrollView`` rather than ``VerticalScroll`` because the list is one
    renderable, not a stack of child widgets: a ``Static`` per item would mean
    a widget tree to rebuild on every ``todo_set`` and a focus target per row.
    Here the whole list is a list of ``Strip``s and ``render_line`` hands back
    the one the viewport is asking for.
    """

    RESIZE_EDGE = "right"
    MIN_WIDTH = 14
    MAX_WIDTH = 60
    DEFAULT_WIDTH = 26

    #: The tick box, by state. A real box, not a bullet: the operator asked for
    #: a checklist and a checklist is read by its boxes.
    BOX_DONE = "[x]"
    BOX_TODO = "[ ]"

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
        /* The list is longer than the rail as soon as a real task is set, so
           the scrollbar is the affordance that says so. One column wide, in
           the palette's own colour, on a transparent track — the same
           treatment the transcript and the completion popup use. */
        overflow-y: auto;
        overflow-x: hidden;
        scrollbar-size-vertical: 1;
        scrollbar-color: $secondary;
        scrollbar-color-hover: $accent;
        scrollbar-color-active: $accent;
        scrollbar-background: transparent;
    }
    TodoRail.-resizing {
        border-right: heavy $accent;
    }
    /* The rail is a scroll target, not a text field: it takes focus so the
       wheel and the keyboard reach it, but it must not paint a focus border
       over the column's own rule. */
    TodoRail:focus {
        border-right: heavy $accent;
    }
    """

    def __init__(self, palette: Palette, **kwargs) -> None:
        super().__init__(**kwargs)
        self.palette = palette
        self.todos: list[dict] = []
        #: The rendered list, one ``Strip`` per row. Rebuilt by
        #: ``render_todos`` and read by ``render_line``; ``virtual_size`` is
        #: set from its length so the scrollbar knows how far the list runs.
        self._lines: list[Strip] = []
        self._init_resize()

    # ---- content ----------------------------------------------------------
    def set_todos(self, todos: list[dict]) -> None:
        self.todos = list(todos or [])
        self.render_todos()

    def render_todos(self) -> None:
        """Rebuild the list and repaint.

        The heading is the first line and scrolls with the list rather than
        being pinned: a pinned heading would cost a row of a rail that is
        already short, and the rail's own border already says what it is.
        """
        p = self.palette
        lines: list[Text] = []

        head = Text()
        head.append("TODOS", style=f"bold {p.accent}")
        if self.todos:
            done = sum(1 for i in self.todos if i.get("status") == "done")
            head.append(f"  {done}/{len(self.todos)}", style=p.dim)
        lines.append(head)
        lines.append(Text())

        if not self.todos:
            empty = Text()
            empty.append("(none)", style=p.dim)
            lines.append(empty)
        else:
            for item in self.todos:
                lines.append(self._item_text(item))

        self._lines = [self._to_strip(t) for t in lines]
        self.virtual_size = Size(self._content_width(), len(self._lines))
        self.refresh()

    def _item_text(self, item: dict) -> Text:
        """One item as a checklist row: box, id, task, note."""
        p = self.palette
        done = item.get("status") == "done"
        t = Text()
        t.append(self.BOX_DONE if done else self.BOX_TODO,
                 style=f"bold {p.accent}" if done else p.dim)
        t.append(" ")
        t.append(f"[{item.get('id', '?')}] ", style=f"bold {p.dim}")
        # A done item is dimmed rather than struck through: the box already
        # carries the state, and a strike over a narrow rail's text is noise.
        t.append(item.get("todo", ""), style=p.dim if done else p.primary)
        if item.get("note"):
            t.append(f" — {item['note']}", style=p.dim)
        return t

    def _content_width(self) -> int:
        """The widest line, so the virtual width matches what is drawn."""
        return max((s.cell_length for s in self._lines), default=0)

    def _to_strip(self, text: Text) -> Strip:
        """Render one ``Text`` to a ``Strip`` at the rail's inner width.

        Rendered through the app's console, the way ``RichLog`` does it: a
        widget has no console of its own, and ``Text.render`` needs one to
        resolve styles. ``crop_extend`` then pads to the width so every row is
        the same length — without it a short row would leave the previous
        frame's cells behind when the list shrinks.
        """
        width = max(1, self.scrollable_content_region.width or self.size.width or 1)
        console = self.app.console
        options = console.options.update(overflow="ignore", no_wrap=True)
        options = options.update_width(width)
        segments = console.render(text, options)
        lines = list(Segment.split_lines(segments))
        strip = Strip.from_lines(lines)[0] if lines else Strip.blank(width)
        return strip.crop_extend(0, width, self.rich_style)

    # ---- rendering --------------------------------------------------------
    def render_line(self, y: int) -> Strip:
        """The row the viewport is asking for, offset by the scroll position."""
        scroll_x, scroll_y = self.scroll_offset
        index = scroll_y + y
        width = self.scrollable_content_region.width or self.size.width or 1
        if index < 0 or index >= len(self._lines):
            return Strip.blank(width, self.rich_style)
        return self._lines[index].crop_extend(scroll_x, scroll_x + width,
                                              self.rich_style)

    def on_resize(self, event) -> None:
        # The strips are padded to the inner width, so a resize has to rebuild
        # them or the list keeps the old width's padding.
        self.render_todos()

    # ---- scrolling --------------------------------------------------------
    def on_mouse_scroll_up(self, event) -> None:
        """The wheel scrolls the list, and does not bubble to the transcript.

        Without ``stop()`` the wheel over the rail would also scroll whatever
        is behind it, which is the transcript — the operator would move two
        things at once and neither predictably.
        """
        event.stop()
        self.scroll_up(animate=False)

    def on_mouse_scroll_down(self, event) -> None:
        event.stop()
        self.scroll_down(animate=False)

    def on_click(self, event) -> None:
        """Clicking the rail focuses it, so the keyboard can scroll it."""
        event.stop()
        self.focus()

    def key_up(self) -> None:
        self.scroll_up(animate=False)

    def key_down(self) -> None:
        self.scroll_down(animate=False)

    def key_pageup(self) -> None:
        self.scroll_page_up(animate=False)

    def key_pagedown(self) -> None:
        self.scroll_page_down(animate=False)

    def key_home(self) -> None:
        self.scroll_home(animate=False)

    def key_end(self) -> None:
        self.scroll_end(animate=False)

    # ---- palette ----------------------------------------------------------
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


class SessionRail(ScrollView):
    """The session list, under the telemetry column.

    One row per session: a state glyph, the name, and the two numbers that say
    whether it is doing anything — turns and cost. The active session is lit
    and marked; a session with a campaign running shows the campaign's wave
    instead of its turn count, because that is the thing that is moving.

    It is a ``ScrollView`` for the same reason the todo rail is: the list is one
    renderable, not a stack of child widgets, so a session appearing or a state
    changing is a re-render rather than a widget tree to rebuild. It also means
    the wheel and the scrollbar work without a focus target per row.

    Clicking a row activates that session. The row geometry is computed from the
    same list the renderer walks, so a click cannot land on the wrong session
    after a scroll — see :meth:`_row_at`.
    """

    #: Rows the rail will show before it scrolls. The rail is docked under the
    #: telemetry column, which is already tall; this keeps a long list from
    #: eating the telemetry it sits beneath.
    MAX_ROWS = 8

    DEFAULT_CSS = """
    SessionRail {
        width: 100%;
        height: auto;
        max-height: 10;
        padding: 0 1;
        border-top: heavy $secondary;
        overflow-y: auto;
        overflow-x: hidden;
        scrollbar-size-vertical: 1;
        scrollbar-color: $secondary;
        scrollbar-color-hover: $accent;
        scrollbar-color-active: $accent;
        scrollbar-background: transparent;
    }
    SessionRail:focus {
        border-top: heavy $accent;
    }
    """

    def __init__(self, palette: Palette, **kwargs) -> None:
        super().__init__(**kwargs)
        self.palette = palette
        #: The sessions to draw, in order. Set by the app on every change.
        self.rows: list = []
        #: The uid of the session on screen, or -1.
        self.active_uid: int = -1
        #: The rendered list, one ``Strip`` per row, and the row index each
        #: strip belongs to — the heading and blank rows map to -1 so a click
        #: on them does nothing.
        self._lines: list[Strip] = []
        self._row_of_line: list[int] = []

    # ---- content ----------------------------------------------------------
    def set_sessions(self, rows: list, active_uid: int) -> None:
        """Replace the list and repaint. *rows* are ``Session`` objects."""
        self.rows = list(rows or [])
        self.active_uid = int(active_uid)
        self.render_sessions()

    def render_sessions(self) -> None:
        p = self.palette
        lines: list[Text] = []
        row_of: list[int] = []

        head = Text()
        head.append("SESSIONS", style=f"bold {p.accent}")
        if self.rows:
            head.append(f"  {len(self.rows)}", style=p.dim)
        lines.append(head)
        row_of.append(-1)
        lines.append(Text())
        row_of.append(-1)

        if not self.rows:
            empty = Text()
            empty.append("(none)", style=p.dim)
            lines.append(empty)
            row_of.append(-1)
        else:
            for index, session in enumerate(self.rows):
                lines.append(self._row_text(index, session))
                row_of.append(index)

        self._lines = [self._to_strip(t) for t in lines]
        self._row_of_line = row_of
        self.virtual_size = Size(self._content_width(), len(self._lines))
        self.refresh()

    def _row_text(self, index: int, session) -> Text:
        """One session as a row: glyph, position, name, and its live numbers."""
        p = self.palette
        active = session.uid == self.active_uid
        state = session.state()
        glyph = session.glyph()
        colour = {"hacking": p.accent, "busy": p.primary,
                  "idle": p.dim}.get(state, p.dim)

        t = Text()
        # The active marker is a filled bar in the first column, so the eye
        # finds the session it is typing into without reading the names.
        t.append("▌" if active else " ", style=f"bold {p.accent}")
        t.append(f"{glyph} ", style=f"bold {colour}")
        t.append(f"{index + 1} ", style=f"bold {p.dim}" if not active else f"bold {p.accent}")
        name = session.label
        # The rail is narrow; a long name is cut rather than wrapped, because a
        # wrapped row would break the one-row-per-session reading.
        limit = max(6, (self._content_width() or 30) - 12)
        if len(name) > limit:
            name = name[: limit - 1] + "…"
        t.append(name, style=f"bold {p.accent}" if active else p.primary)

        # The numbers. A campaign's wave is more informative than a turn count
        # while it is running, and the two never both apply.
        t.append("  ")
        if session.hunt_run is not None:
            t.append(f"w{getattr(session.hunt_run, 'wave', 0)}", style=p.accent)
        else:
            t.append(f"t{session.turns()}", style=p.dim)
        if session.busy and session.hunt_run is None:
            t.append(" ⟳", style=f"bold {p.accent}")
        return t

    # ---- geometry ---------------------------------------------------------
    def _content_width(self) -> int:
        """The widest line, so the virtual width matches what is drawn."""
        return max((s.cell_length for s in self._lines), default=0)

    def _to_strip(self, text: Text) -> Strip:
        """Render one ``Text`` to a ``Strip`` at the rail's inner width.

        Same treatment as the todo rail's: rendered through the app's console
        (a widget has no console of its own and ``Text.render`` needs one to
        resolve styles), then padded to the width so a short row cannot leave
        the previous frame's cells behind when the list shrinks.
        """
        width = max(1, self.scrollable_content_region.width or self.size.width or 1)
        console = self.app.console
        options = console.options.update(overflow="ignore", no_wrap=True)
        options = options.update_width(width)
        segments = console.render(text, options)
        lines = list(Segment.split_lines(segments))
        strip = Strip.from_lines(lines)[0] if lines else Strip.blank(width)
        return strip.crop_extend(0, width, self.rich_style)

    def render_line(self, y: int) -> Strip:
        """The row the viewport is asking for, offset by the scroll position."""
        scroll_x, scroll_y = self.scroll_offset
        index = scroll_y + y
        width = self.scrollable_content_region.width or self.size.width or 1
        if index < 0 or index >= len(self._lines):
            return Strip.blank(width, self.rich_style)
        return self._lines[index].crop_extend(scroll_x, scroll_x + width,
                                              self.rich_style)

    def on_resize(self, event) -> None:
        # The strips are padded to the inner width, so a resize has to rebuild
        # them or the list keeps the old width's padding.
        self.render_sessions()

    # ---- interaction ------------------------------------------------------
    def _row_at(self, offset: Offset) -> int:
        """Which session row a click at *offset* lands on, or -1.

        Measured against the scroll offset, so a click after scrolling picks the
        row the operator is actually looking at rather than the one that was
        there before the scroll.
        """
        _, scroll_y = self.scroll_offset
        index = scroll_y + offset.y
        if 0 <= index < len(self._row_of_line):
            return self._row_of_line[index]
        return -1

    def on_click(self, event) -> None:
        """A click on a row activates that session; a click elsewhere focuses.

        Both are useful and they are not the same gesture: the row is the
        switch, and the empty space below the list is how the operator gives
        the rail the keyboard so the wheel and the arrows reach it.
        """
        event.stop()
        row = self._row_at(event.offset)
        if 0 <= row < len(self.rows):
            self.post_message(self.Selected(self.rows[row]))
            return
        self.focus()

    def on_mouse_scroll_up(self, event) -> None:
        event.stop()
        self.scroll_up(animate=False)

    def on_mouse_scroll_down(self, event) -> None:
        event.stop()
        self.scroll_down(animate=False)

    def key_up(self) -> None:
        self.scroll_up(animate=False)

    def key_down(self) -> None:
        self.scroll_down(animate=False)

    def key_home(self) -> None:
        self.scroll_home(animate=False)

    def key_end(self) -> None:
        self.scroll_end(animate=False)

    class Selected(Message):
        """A session row was clicked."""

        def __init__(self, session) -> None:
            super().__init__()
            self.session = session

    def apply_palette(self, palette: Palette) -> None:
        self.palette = palette
        self.render_sessions()

    def on_mount(self) -> None:
        self.render_sessions()

"""The RCE pane: one remote shell that the operator and the model both drive.

The pane owns no session state and no transport. It is a *view* onto
:class:`zimzilla.rce.RCEManager`, the same object the five ``rce_*`` tools
call, so a command typed here and a command the model issues land in one
journal, in one order, with one exit status each.

That sharing is the whole point, and it is why this widget renders only what
the manager records:

* the operator types into the input row → the app submits the line to the
  manager → ``execute`` journals a ``command`` and a ``result`` event → the
  subscription hands both to the pane, which paints them.
* the model calls ``rce_exec`` → the same three events, the same paint.

Neither side is told what the other did except through the journal, so the
two can never disagree about what was run.

Transports are blocking (urllib, sockets). Nothing here calls them: the app
runs them on a worker thread and the ``RCEEvent`` stream arriving through
:meth:`note_event` is the only thing that reaches the UI thread.
"""

from __future__ import annotations

import time

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.events import Click, MouseDown, MouseMove, MouseUp
from textual.message import Message
from textual.widgets import Input, RichLog, Static

from ..theme import Palette

#: Glyph per event kind, so a journal read top to bottom is scannable before a
#: single word of it is read. The model's commands and the operator's carry the
#: same glyph and are told apart by the trailing source tag, because they are
#: the same kind of event.
_KIND_GLYPH = {
    "command": "❯",
    "result": "‹",
    "probe": "‹",
    "output": "·",
    "session": "◈",
    "error": "✗",
}


def _exit_badge(event: dict) -> str:
    """``exit 0`` / ``exit 1`` / ``interactive`` for an event's status."""
    if event.get("exit") is None:
        return "interactive"
    return f"exit {event['exit']}"


class RCEPane(Vertical):
    """A resizable remote shell, shared with the model through one journal."""

    can_focus = True

    DEFAULT_CSS = """
    RCEPane {
        display: none;
        width: 56;
        min-width: 30;
        max-width: 160;
        height: 100%;
        border-left: heavy $secondary;
        background: $background;
    }
    RCEPane.visible { display: block; }
    RCEPane.-resizing { border-left: heavy $accent; }
    RCEPane:focus { border-left: heavy $accent; }
    RCEPane #rce-header {
        height: 1;
        width: 100%;
        padding: 0 1;
        background: $background;
    }
    RCEPane #rce-log {
        height: 1fr;
        width: 100%;
        padding: 0 1;
        background: $background;
        scrollbar-size-vertical: 1;
        scrollbar-color: $secondary;
        scrollbar-color-hover: $accent;
        scrollbar-color-active: $accent;
        scrollbar-background: transparent;
    }
    /* `auto`, not `1fr`: the input takes a row and the log takes the rest.
       The global `Input:focus` rule would otherwise give this field a border,
       and a one-row field with a border has no content area at all — the same
       trap `#pal-query` documents in the app CSS. */
    RCEPane #rce-input, RCEPane #rce-input:focus {
        height: 1;
        border: none;
        background: $background;
        color: $primary;
        padding: 0 1;
        background-tint: transparent;
    }
    RCEPane #rce-input > .input--placeholder {
        color: $secondary;
        background: $background;
    }
    RCEPane #rce-input > .input--cursor {
        color: $background;
        background: $accent;
    }
    RCEPane #rce-input > .input--selection {
        background: $secondary;
        color: $primary;
    }
    RCEPane #rce-footer {
        height: 1;
        width: 100%;
        padding: 0 1;
        background: $background;
    }
    """

    BINDINGS = [
        Binding("left_square_bracket", "narrower", "narrower", show=False),
        Binding("right_square_bracket", "wider", "wider", show=False),
        Binding("ctrl+l", "clear", "clear", show=False),
        Binding("escape", "close", "close", show=False),
    ]

    MIN_WIDTH = 30
    MAX_WIDTH = 160
    DEFAULT_WIDTH = 56
    #: Columns on the left edge that start a resize drag.
    RESIZE_GUTTER = 2
    #: Journal lines kept on screen. The manager keeps five thousand; the pane
    #: keeps enough to scroll back through the current engagement.
    MAX_LINES = 2000

    class Submitted(Message):
        """The operator typed a command into the pane and pressed enter.

        A message rather than a direct call into the manager so the widget
        stays a view: the app decides whether it runs here or on a worker
        thread, and refuses it if there is no session to run it in.
        """

        def __init__(self, command: str) -> None:
            super().__init__()
            self.command = command

    def __init__(self, palette: Palette, **kwargs) -> None:
        super().__init__(**kwargs)
        self.palette = palette
        #: The session the pane is showing, as the manager's ``public()`` dict.
        self.session: dict = {}
        #: Every event painted, so a test can assert on the journal without
        #: reading the rendered strips.
        self.events: list[dict] = []
        self._width = self.DEFAULT_WIDTH
        self._dragging = False
        self._drag_origin_x = 0
        self._drag_origin_width = self.DEFAULT_WIDTH
        self._header = None
        self._log = None
        self._input = None
        self._footer = None

    # ---- composition ------------------------------------------------------
    def compose(self) -> ComposeResult:
        self._header = Static(id="rce-header")
        self._log = RichLog(id="rce-log", max_lines=self.MAX_LINES, wrap=True,
                            min_width=1, markup=False, auto_scroll=True)
        self._input = Input(id="rce-input",
                            placeholder="remote command — enter to run")
        self._footer = Static(id="rce-footer")
        yield self._header
        yield self._log
        yield self._input
        yield self._footer

    def on_mount(self) -> None:
        self._paint_header()
        self._paint_footer()
        self._paint_placeholder()

    # ---- showing and hiding ------------------------------------------------
    def show(self, session: dict | None = None, *, history: list[dict] | None = None,
             width: int | None = None) -> None:
        """Make the pane visible, optionally on *session*, with *history*."""
        if session:
            self.session = dict(session)
        self.add_class("visible")
        if width:
            self._apply_width(width)
        else:
            self._apply_width(self._width or self.DEFAULT_WIDTH)
        if history is not None:
            self.events = []
            self._clear_log()
            for event in history:
                self.note_event(event)
        self._paint_header()
        self._paint_footer()
        try:
            self.focus()
        except Exception:  # noqa: BLE001 - a pane shown before mounting
            pass

    def hide(self) -> None:
        self.remove_class("visible")
        self.remove_class("-resizing")
        self._dragging = False

    def refresh_journal(self, history: list[dict] | None = None) -> None:
        """Repaint the journal without changing whether the pane is showing."""
        if history is None:
            return
        self.events = []
        self._clear_log()
        for event in history:
            self.note_event(event)
        self._paint_header()

    def action_close(self) -> None:
        self.hide()
        try:
            self.app.query_one("#input", Input).focus()
        except Exception:  # noqa: BLE001
            pass

    def action_clear(self) -> None:
        self._clear_log()
        self.events = []

    # ---- the journal ------------------------------------------------------
    def note_event(self, event: dict) -> None:
        """Paint one manager event. Called on the UI thread only."""
        if not event:
            return
        self.events.append(event)
        if len(self.events) > self.MAX_LINES:
            self.events = self.events[-self.MAX_LINES:]
        if self._log is None:
            return
        for line in self.render_event(event):
            self._log.write(line, expand=True, shrink=True)

    def set_session(self, session: dict) -> None:
        """Point the pane at a session (``rce_sessions select``)."""
        self.session = dict(session or {})
        self._paint_header()

    def render_event(self, event: dict) -> list[Text]:
        """One journal event as the lines the pane paints for it."""
        p = self.palette
        kind = event.get("kind") or ""
        source = event.get("source") or ""
        text = event.get("text") or ""
        glyph = _KIND_GLYPH.get(kind, "·")
        lines: list[Text] = []

        if kind == "command":
            # The command line as it was sent. Accent-coloured because it is
            # the thing the operator is scanning for, and tagged with whoever
            # sent it — the model and the operator share this journal.
            t = Text()
            t.append(f"{glyph} ", style=f"bold {p.accent}")
            t.append(text, style=f"bold {p.primary}")
            t.append(f"  {source}", style=p.dim)
            return [t]

        if kind == "error":
            t = Text()
            t.append(f"{glyph} ", style=f"bold {p.red}")
            t.append(text, style=p.red)
            return [t]

        if kind in ("result", "probe", "output"):
            failed = bool(event.get("error")) or bool(event.get("exit"))
            style = p.red if failed else p.primary
            body = text.splitlines() or [""]
            for line in body:
                t = Text()
                t.append("  ")
                t.append(line, style=style)
                lines.append(t)
            if kind != "output":
                # A raw reverse shell has no exit channel, so only the wrapped
                # transports get a badge — saying "exit None" there would be a
                # number the transport never had.
                badge = Text()
                badge.append("  ")
                badge.append(f"{glyph} ", style=p.dim)
                badge.append(_exit_badge(event), style=p.dim)
                lines.append(badge)
            return lines

        # session / anything else: a one-line note, dim.
        t = Text()
        t.append(f"{glyph} ", style=p.accent)
        t.append(text, style=p.dim)
        lines.append(t)
        if source and source not in ("model", "operator", "system"):
            lines[0].append(f"  {source}", style=p.dim)
        return lines

    # ---- painting ---------------------------------------------------------
    def _paint_placeholder(self) -> None:
        if self._log is None:
            return
        t = Text()
        t.append("RCE PANE\n", style=f"bold {self.palette.accent}")
        t.append("no session yet — the model opens one with rce_connect, or "
                 "point a listener at a reverse shell with rce_listen.\n",
                 style=self.palette.dim)
        self._log.write(t, expand=True, shrink=True)

    def _clear_log(self) -> None:
        if self._log is None:
            return
        self._log.clear()

    def header_text(self) -> str:
        """The header line as plain text — for tests and for the transcript."""
        try:
            return str(self._header.content)
        except Exception:  # noqa: BLE001 - not mounted yet
            return ""

    def _paint_header(self) -> None:
        if self._header is None:
            return
        p = self.palette
        t = Text()
        t.append("RCE ", style=f"bold {p.accent}")
        if not self.session:
            t.append("no session", style=p.dim)
            self._header.update(t)
            return
        sid = self.session.get("id") or "?"
        kind = self.session.get("kind") or "http"
        target = self.session.get("target") or ""
        alive = self.session.get("active")
        t.append(f"{sid}", style=f"bold {p.primary}")
        t.append(f"  {kind}", style=p.dim)
        if target:
            # Long URLs are the normal case for a webshell. The head is the
            # part that identifies the host; the tail is the parameter.
            shown = target if len(target) <= 44 else target[:41] + "…"
            t.append(f"  {shown}", style=p.primary)
        t.append("  ●" if alive else "  ○", style=p.glow if alive else p.red)
        cwd = self.session.get("cwd") or ""
        if cwd:
            t.append(f"  {cwd}", style=p.dim)
        self._header.update(t)

    def _paint_footer(self) -> None:
        if self._footer is None:
            return
        p = self.palette
        t = Text()
        t.append("enter run · [ ] width · ctrl+l clear · esc close", style=p.dim)
        self._footer.update(t)

    # ---- width / mouse ----------------------------------------------------
    def action_wider(self) -> None:
        self._apply_width((self.size.width or self._width) + 4)

    def action_narrower(self) -> None:
        self._apply_width((self.size.width or self._width) - 4)

    def _apply_width(self, value: int) -> None:
        limit = self.MAX_WIDTH
        try:
            limit = min(limit, max(self.MIN_WIDTH, self.screen.size.width - 40))
        except Exception:  # noqa: BLE001 - before the screen exists
            pass
        width = max(self.MIN_WIDTH, min(limit, int(value)))
        self._width = width
        self.styles.width = width

    def on_click(self, event: Click) -> None:
        event.stop()
        self.focus()

    def on_mouse_down(self, event: MouseDown) -> None:
        if event.button != 1:
            return
        if event.offset.x > self.RESIZE_GUTTER:
            return
        event.stop()
        self.screen.clear_selection()
        self._dragging = True
        self._drag_origin_x = event.screen_x
        self._drag_origin_width = self.size.width or self._width
        self.add_class("-resizing")
        self.capture_mouse()

    def on_mouse_move(self, event: MouseMove) -> None:
        if not self._dragging:
            return
        event.stop()
        # The pane sits on the right of the transcript: dragging its left edge
        # leftward grows it, the same gesture as the image pane.
        delta = self._drag_origin_x - event.screen_x
        self._apply_width(self._drag_origin_width + delta)

    def on_mouse_up(self, event: MouseUp) -> None:
        if not self._dragging:
            return
        event.stop()
        self._dragging = False
        self.remove_class("-resizing")
        self.release_mouse()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Enter in the pane's field — hand the line to the app."""
        event.stop()
        command = (event.value or "").strip()
        if self._input is not None:
            self._input.value = ""
        if not command:
            return
        self.post_message(self.Submitted(command))

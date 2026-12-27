"""The video pane: a player docked beside the transcript.

Two renderers, chosen once at mount:

* **Kitty graphics** (``TGPWriter``) — the picture is a real image in the
  terminal, updated with animation frames. This is the one that looks like
  video. Measured at 10-22 fps on this host, which is the terminal's write
  bandwidth, not the decoder's.
* **Half blocks** — the same fallback the image pane uses, for a terminal with
  no graphics protocol. Legible, deliberately low resolution, and it keeps the
  feature working over ssh into anything.

The pane owns no decode logic. It polls a :class:`~zimzilla.video.Player` on a
timer and paints whatever is newest, which is what keeps a slow terminal from
backing up the decoder: the player keeps one frame, not a queue.
"""

from __future__ import annotations

import time

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.events import Click, MouseDown, MouseMove, MouseUp
from textual.widgets import Static

from ..theme import Palette
from ..video import (Player, TGPWriter, VideoInfo, fit_cells, human_time,
                     progress_bar, tgp_supported)
from .imageview import halfblocks

#: How often the pane looks for a new frame. 20 Hz is above the decode rate, so
#: the pane is never the thing limiting playback, and cheap enough that an idle
#: pane costs nothing.
TICK = 0.05

#: How often the chrome (clock, bar) is repainted. The picture updates at TICK;
#: the text does not need to, and repainting it every frame is wasted work.
CHROME_TICK = 0.25


class VideoPane(Vertical):
    """A resizable video player, driven by ``/play`` or the model.

    Focus is deliberate, like the image pane: click the picture to give the
    player the keyboard, click the prompt to type again.
    """

    can_focus = True

    DEFAULT_CSS = """
    VideoPane {
        display: none;
        width: 64;
        min-width: 30;
        max-width: 160;
        height: 100%;
        border-left: heavy $secondary;
        background: $background;
    }
    VideoPane.visible { display: block; }
    VideoPane.-resizing { border-left: heavy $accent; }
    VideoPane:focus { border-left: heavy $accent; }
    VideoPane #video-header, VideoPane #video-footer {
        height: 1;
        width: 100%;
        padding: 0 1;
        background: $background;
    }
    VideoPane #video-body {
        height: 1fr;
        width: 100%;
        background: $background;
    }
    """

    BINDINGS = [
        Binding("space", "toggle_pause", "pause", show=False),
        Binding("p", "toggle_pause", "pause", show=False),
        Binding("left", "seek_back", "back 10s", show=False),
        Binding("right", "seek_forward", "forward 10s", show=False),
        Binding("shift+left", "seek_back_big", "back 60s", show=False),
        Binding("shift+right", "seek_forward_big", "forward 60s", show=False),
        Binding("up", "volume_up", "volume +", show=False),
        Binding("down", "volume_down", "volume -", show=False),
        Binding("m", "mute", "mute", show=False),
        Binding("left_square_bracket", "narrower", "narrower", show=False),
        Binding("right_square_bracket", "wider", "wider", show=False),
        Binding("q", "close", "close", show=False),
        Binding("escape", "close", "close", show=False),
    ]

    MIN_WIDTH = 30
    MAX_WIDTH = 160
    DEFAULT_WIDTH = 64
    #: Columns on the left edge that start a resize drag.
    RESIZE_GUTTER = 2

    def __init__(self, palette: Palette, **kwargs) -> None:
        super().__init__(**kwargs)
        self.palette = palette
        self.player: Player | None = None
        self.info: VideoInfo | None = None
        self.caption = ""
        self._width = self.DEFAULT_WIDTH
        self._dragging = False
        self._drag_origin_x = 0
        self._drag_origin_width = self.DEFAULT_WIDTH
        self._body = None
        self._header = None
        self._footer = None
        #: The Kitty writer, or None when this terminal has no graphics
        #: protocol and the half-block fallback is in use.
        self._tgp: TGPWriter | None = None
        self._last_seq = -1
        self._last_chrome = 0.0
        self._grid = (0, 0)
        self._muted_at: int | None = None
        self._timer = None

    # ---- composition ------------------------------------------------------
    def compose(self) -> ComposeResult:
        self._header = Static(id="video-header")
        self._footer = Static(id="video-footer")
        yield self._header
        self._body = Static(id="video-body")
        yield self._body
        yield self._footer

    def on_mount(self) -> None:
        self._timer = self.set_interval(TICK, self._tick)
        if self.has_class("visible"):
            self._paint_chrome()

    # ---- content ----------------------------------------------------------
    def play(self, info: VideoInfo, *, at: float = 0.0, caption: str = "",
             width: int | None = None, volume: int = 100) -> None:
        """Open the pane and start *info* playing."""
        self.close_player()
        self.info = info
        self.caption = caption or ""
        self.add_class("visible")
        self._apply_width(width or self._width or self.DEFAULT_WIDTH)

        if tgp_supported():
            self._tgp = TGPWriter()
        else:
            self._tgp = None

        # The decode size follows the pane: a 64-column pane is ~512 px wide,
        # so decoding 1280 px would be paid for and thrown away.
        cols, rows = self._grid_for_pane()
        height = max(120, min(720, rows * 16))
        self.player = Player(info, height=height, volume=volume)
        self.player.start(at)
        self._last_seq = -1
        self._grid = (0, 0)
        self._paint_chrome()
        try:
            self.focus()
        except Exception:  # noqa: BLE001 - a pane shown before mounting
            pass

    def close_player(self) -> None:
        """Stop playback and release the terminal image."""
        if self.player is not None:
            try:
                self.player.stop()
            except Exception:  # noqa: BLE001
                pass
            self.player = None
        if self._tgp is not None:
            try:
                self._tgp.delete()
            except Exception:  # noqa: BLE001
                pass
            self._tgp = None
        self._last_seq = -1
        self._grid = (0, 0)

    def hide(self) -> None:
        """Hide the pane and stop the decode."""
        self.close_player()
        self.remove_class("visible")
        self.remove_class("-resizing")
        self._dragging = False
        if self._body is not None:
            self._body.update(Text(""))

    def action_close(self) -> None:
        self.hide()
        try:
            from textual.widgets import Input
            self.app.query_one("#input", Input).focus()
        except Exception:  # noqa: BLE001
            pass

    # ---- the frame loop ---------------------------------------------------
    def _grid_for_pane(self) -> tuple[int, int]:
        """The cell rect the picture occupies, inside the body's own size."""
        if self._body is None:
            return (0, 0)
        size = self._body.size
        aspect = self.info.aspect if self.info is not None else 16 / 9
        return fit_cells(size.width, size.height, aspect)

    def _tick(self) -> None:
        """Poll the player for a new frame and paint it."""
        if not self.has_class("visible") or self.player is None:
            return
        got = self.player.take()
        if got is not None:
            image, seq = got
            if seq != self._last_seq:
                self._last_seq = seq
                self._paint_frame(image)
        now = time.monotonic()
        if now - self._last_chrome >= CHROME_TICK:
            self._last_chrome = now
            self._paint_chrome()

    def _paint_frame(self, image) -> None:
        if self._body is None:
            return
        if self._tgp is not None:
            cols, rows = self._grid_for_pane()
            if cols < 1 or rows < 1:
                return
            if (cols, rows) != self._grid:
                # A resize invalidates the placement: re-place, then the
                # placeholder grid has to be re-rendered at the new size.
                self._grid = (cols, rows)
                self._tgp.show_root(image)
                self._tgp.place(cols, rows)
                self._body.update(self._tgp.placeholder_text(cols, rows))
                return
            self._tgp.show_frame(image)
            return
        # Half-block fallback: the picture is text, so it is re-rendered.
        size = self._body.size
        cols = max(10, size.width)
        rows = max(1, size.height)
        self._body.update(halfblocks(image, cols, rows))

    # ---- chrome -----------------------------------------------------------
    def _paint_chrome(self) -> None:
        p = self.palette
        cols = max(10, (self.size.width or self._width) - 2)
        state = self.player.state() if self.player is not None else None

        if self._header is not None:
            header = Text()
            header.append("▶ VIDEO  ", style=f"bold {p.accent}")
            title = self.info.label if self.info is not None else "nothing loaded"
            header.append(title, style=f"bold {p.primary}")
            if state is not None and state.fps:
                header.append(f"  {state.fps:.0f}fps", style=p.dim)
            if self._tgp is None and self.player is not None:
                header.append("  half-block", style=p.dim)
            header.truncate(cols)
            self._header.update(header)

        if self._footer is not None:
            footer = Text()
            if state is None:
                footer.append("no video — /play <url>", style=p.dim)
            else:
                icon = "❚❚" if state.paused else "▶"
                footer.append(f"{icon} ", style=f"bold {p.accent}")
                footer.append(human_time(state.position), style=p.primary)
                footer.append(" / ", style=p.dim)
                footer.append(human_time(state.duration), style=p.dim)
                bar_w = max(6, cols - 30)
                footer.append("  " + progress_bar(state.position,
                                                  state.duration, bar_w),
                              style=p.accent)
                footer.append(f"  vol {state.volume}", style=p.dim)
                if state.error:
                    footer.append("  ⚠ " + state.error[:40], style=p.amber)
                elif state.ended:
                    footer.append("  ended", style=p.amber)
            footer.truncate(cols)
            self._footer.update(footer)

    def render_pane(self) -> None:
        """Compatibility name used by the app's palette refresh."""
        self._paint_chrome()

    # ---- controls ---------------------------------------------------------
    def action_toggle_pause(self) -> None:
        if self.player is not None:
            self.player.toggle()
            self._paint_chrome()

    def action_seek_back(self) -> None:
        if self.player is not None:
            self.player.seek(-10)
            self._last_seq = -1

    def action_seek_forward(self) -> None:
        if self.player is not None:
            self.player.seek(10)
            self._last_seq = -1

    def action_seek_back_big(self) -> None:
        if self.player is not None:
            self.player.seek(-60)
            self._last_seq = -1

    def action_seek_forward_big(self) -> None:
        if self.player is not None:
            self.player.seek(60)
            self._last_seq = -1

    def action_volume_up(self) -> None:
        if self.player is not None:
            self.player.set_volume(self.player.volume + 10)
            self._paint_chrome()

    def action_volume_down(self) -> None:
        if self.player is not None:
            self.player.set_volume(self.player.volume - 10)
            self._paint_chrome()

    def action_mute(self) -> None:
        if self.player is None:
            return
        if self._muted_at is None:
            self._muted_at = self.player.volume
            self.player.set_volume(0)
        else:
            self.player.set_volume(self._muted_at)
            self._muted_at = None
        self._paint_chrome()

    def action_wider(self) -> None:
        self._apply_width((self.size.width or self._width) + 6)

    def action_narrower(self) -> None:
        self._apply_width((self.size.width or self._width) - 6)

    def _apply_width(self, value: int) -> None:
        limit = self.MAX_WIDTH
        try:
            limit = min(limit, max(self.MIN_WIDTH, self.screen.size.width - 40))
        except Exception:  # noqa: BLE001 - before the screen exists
            pass
        width = max(self.MIN_WIDTH, min(limit, int(value)))
        self._width = width
        self.styles.width = width
        if not self._dragging:
            self._paint_chrome()

    # ---- resize -----------------------------------------------------------
    def on_resize(self, _event) -> None:
        if self.has_class("visible"):
            self._paint_chrome()
            # A new size means a new grid: force a re-place on the next frame.
            self._grid = (0, 0)

    # ---- mouse ------------------------------------------------------------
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
        # leftward grows it, the same gesture as the image pane and the rails.
        delta = self._drag_origin_x - event.screen_x
        self._apply_width(self._drag_origin_width + delta)

    def on_mouse_up(self, event: MouseUp) -> None:
        if not self._dragging:
            return
        event.stop()
        self._dragging = False
        self.remove_class("-resizing")
        self.release_mouse()
        self._paint_chrome()

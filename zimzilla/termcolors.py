"""Ask the terminal for its whole palette, not just its background.

``termbg.py`` asks one question — OSC 11, "what is your background?" — because
that is all the fixed palettes needed: they know their own colours and only
want the padding to match. A *system* theme needs the opposite: the terminal's
colours are the theme, and the harness should adopt them.

Themes like omarchy's ``aether`` generate a full scheme from a wallpaper and
install it as the terminal's palette, so the terminal is the single place the
current colours can be read from. Three queries cover it:

===================  ==========================  =========================
OSC 11               ``]11;rgb:1010/1313/1515``  the background
OSC 10               ``]10;rgb:...``             the foreground
OSC 4;N  (N=0..15)   ``]4;N;rgb:...``            each ANSI slot
===================  ==========================  =========================

All three are answered by the terminals omarchy drives (kitty, alacritty,
ghostty, wezterm), and all three are sent in **one** raw-mode session — see
``termbg.query``, which owns the tty handling and takes a terminator count.

Everything here is best-effort in the same way ``termbg`` is: a terminal that
answers nothing yields ``None``, and a terminal that answers only some slots
yields those, leaving the rest for the caller to fall back on.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .termbg import _scale, is_dark, query

#: OSC code, optional per-slot index, then the colour in either form a
#: terminal sends it. One pattern for all three queries rather than three,
#: because the only difference between them is the OSC number in group 1.
_OSC_RGB = re.compile(
    rb"\](\d+)(?:;(\d+))?;rgb:([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})"
)
_OSC_HASH = re.compile(rb"\](\d+)(?:;(\d+))?;#([0-9a-fA-F]{6})")

#: How many ANSI slots to ask for. 0-15 is the whole standard palette — 0-7
#: normal, 8-15 bright — and is what a theme generator writes.
ANSI_SLOTS = 16


@dataclass(frozen=True)
class TerminalColors:
    """What the terminal reported. Any field may be missing."""

    bg: str | None = None
    fg: str | None = None
    ansi: dict[int, str] = field(default_factory=dict)

    @property
    def dark_bg(self) -> str | None:
        """The background, but only if it is dark enough for the fixed palettes.

        The three neon palettes refuse a light background (see
        ``termbg.is_dark``); a system palette does not, because its colours come
        from the terminal and are readable on whatever it paints. So the filter
        lives here as an opt-in property rather than being applied on the way
        in — ``system`` reads ``.bg`` directly, everything else reads this.
        """
        return self.bg if self.bg and is_dark(self.bg) else None

    def any(self) -> bool:
        """Whether the terminal told us anything at all."""
        return bool(self.bg or self.fg or self.ansi)


def _hex_of_rgb(m: re.Match) -> str:
    return "#%02x%02x%02x" % tuple(_scale(m.group(i)) for i in (3, 4, 5))


def parse_colors(reply: bytes) -> TerminalColors:
    """Turn a batch of OSC replies into a :class:`TerminalColors`.

    Pure — no tty, no I/O — so the suite can test it against captured replies.
    A reply for a slot that was not asked about, or a malformed one, is simply
    absent from the result.
    """
    found: dict[tuple[str, str | None], str] = {}

    for m in _OSC_RGB.finditer(reply):
        found[(m.group(1).decode(), m.group(2).decode() if m.group(2) else None)] = _hex_of_rgb(m)
    # The #rrggbb form. rgb: wins where both are present for a slot, which
    # cannot happen from a single terminal but keeps the precedence defined.
    for m in _OSC_HASH.finditer(reply):
        found.setdefault(
            (m.group(1).decode(), m.group(2).decode() if m.group(2) else None),
            "#" + m.group(3).decode().lower(),
        )

    ansi: dict[int, str] = {}
    for (code, index), color in found.items():
        if code == "4" and index is not None:
            try:
                slot = int(index)
            except ValueError:
                continue
            if 0 <= slot < ANSI_SLOTS:
                ansi[slot] = color

    return TerminalColors(bg=found.get(("11", None)), fg=found.get(("10", None)), ansi=ansi)


def _payload() -> bytes:
    """The three queries, batched into one escape sequence."""
    parts = [b"\x1b]11;?\x1b\\", b"\x1b]10;?\x1b\\"]
    parts += [b"\x1b]4;%d;?\x1b\\" % i for i in range(ANSI_SLOTS)]
    return b"".join(parts)


def detect_colors(timeout: float = 0.4) -> TerminalColors | None:
    """Ask the terminal for its palette. None when it tells us nothing.

    One round-trip for all eighteen queries, so a terminal that does not
    implement OSC 4 costs one timeout rather than eighteen. The timeout is
    slightly longer than ``termbg``'s single-query one because there is more
    to send and more to read back.
    """
    colors = parse_colors(query(_payload(), timeout=timeout))
    return colors if colors.any() else None


# ---------------------------------------------------------------------------
# the same palette, read from disk — for a front-end with no terminal
# ---------------------------------------------------------------------------
#
# `detect_colors` asks the tty, which is the right answer for the TUI: the
# terminal is the thing painting the colours, so it is the authority. The web
# front-end has no tty at all — it is a browser talking to a server — so the
# OSC query returns nothing and `system` would silently fall back to green.
#
# The colours are still on disk. omarchy's `aether` writes the generated scheme
# to `~/.local/state/omarchy/current/theme/colors.toml` and then renders it into
# every terminal's config, so the file is the same palette the terminal is
# using. Reading it is what makes `system` mean the same thing in the browser
# as it does in the TUI.

#: Where omarchy keeps the active theme. `current` is a symlink to the theme
#: directory, so this follows a theme switch with no restart.
_OMARCHY_THEME = Path.home() / ".local" / "state" / "omarchy" / "current" / "theme"

#: The scheme file, in the order they are tried. `colors.toml` is the source
#: aether generates from; the terminal configs are the rendered copies, and are
#: read only if the source is missing — a hand-edited terminal config is still
#: a better answer than green.
_SCHEME_FILES = ("colors.toml", "alacritty.toml", "ghostty.conf", "kitty.conf")

#: `colors.toml` key -> ANSI slot. The eight normal slots, then the eight
#: bright ones. `black`/`white` are slots 0 and 7, not the background and
#: foreground — those are their own keys.
_TOML_SLOTS = {
    "black": 0, "red": 1, "green": 2, "yellow": 3,
    "blue": 4, "magenta": 5, "cyan": 6, "white": 7,
    "bright_black": 8, "bright_red": 9, "bright_green": 10,
    "bright_yellow": 11, "bright_blue": 12, "bright_magenta": 13,
    "bright_cyan": 14, "bright_white": 15,
}

#: `key = "#rrggbb"` in a TOML file, and `key #rrggbb` in a kitty/ghostty one.
#: One pattern for both: the `=` is optional and the quotes are stripped after.
_KV = re.compile(r"^\s*([a-z_0-9]+)\s*=?\s*[\"']?#([0-9a-fA-F]{6})[\"']?\s*$")

#: ghostty's `palette = 3=#cdf5ff` — the slot index is part of the value, so it
#: needs its own pattern rather than a key in `_TOML_SLOTS`.
_GHOSTTY_SLOT = re.compile(r"^\s*palette\s*=\s*(\d+)\s*=\s*#([0-9a-fA-F]{6})\s*$")


def _parse_scheme(text: str) -> TerminalColors:
    """Pull a :class:`TerminalColors` out of a theme file's text.

    Pure, so the suite can test it against a captured file. Unknown keys are
    ignored rather than rejected: a theme file carries far more than the
    palette (selection colours, cursor, borders) and none of it is an error.
    """
    found: dict[str, str] = {}
    ansi: dict[int, str] = {}
    for line in text.splitlines():
        m = _GHOSTTY_SLOT.match(line)
        if m:
            slot = int(m.group(1))
            if 0 <= slot < ANSI_SLOTS:
                ansi.setdefault(slot, "#" + m.group(2).lower())
            continue
        m = _KV.match(line)
        if m:
            found.setdefault(m.group(1).lower(), "#" + m.group(2).lower())

    for key, slot in _TOML_SLOTS.items():
        if key in found:
            ansi.setdefault(slot, found[key])
    # alacritty/kitty spell the bright slots `color8`..`color15` or
    # `bright0`..`bright7`; ghostty spells them `palette = N=#rrggbb`.
    for i in range(8):
        for key in (f"color{i + 8}", f"bright{i}"):
            if key in found and (i + 8) not in ansi:
                ansi[i + 8] = found[key]
    for i in range(8):
        for key in (f"color{i}", f"regular{i}"):
            if key in found and i not in ansi:
                ansi[i] = found[key]

    return TerminalColors(bg=found.get("background"),
                          fg=found.get("foreground"), ansi=ansi)


def desktop_colors(theme_dir: Path | None = None) -> TerminalColors | None:
    """The desktop's current palette, read from disk. None when there is none.

    This is the web front-end's stand-in for :func:`detect_colors`: the same
    colours, from the same place the terminal got them, without a tty to ask.
    Best-effort in exactly the same way — a machine with no omarchy theme, an
    unreadable file, or a file with no colours in it all yield ``None``, and
    the caller falls back to the default palette.

    The files are *merged*, not first-one-wins: `colors.toml` is the generated
    source and carries the semantic keys, but it has no `black`/`white`/
    `bright_black`/`bright_white` — it spells those `background`,
    `foreground`, `muted` and `bright_foreground`. The rendered terminal configs
    have all sixteen slots. Reading only the first file that answers would leave
    four slots to fall back on green, which is a palette that is half one theme
    and half another.
    """
    base = theme_dir or _OMARCHY_THEME
    bg: str | None = None
    fg: str | None = None
    ansi: dict[int, str] = {}
    for name in _SCHEME_FILES:
        try:
            text = (base / name).read_text(encoding="utf-8")
        except OSError:
            continue
        colors = _parse_scheme(text)
        bg = bg or colors.bg
        fg = fg or colors.fg
        for slot, color in colors.ansi.items():
            ansi.setdefault(slot, color)
        if bg and fg and len(ansi) >= ANSI_SLOTS:
            break
    if not (bg or fg or ansi):
        return None
    return TerminalColors(bg=bg, fg=fg, ansi=ansi)

"""Hacker themes for the TUI.

Three fixed variants, each a tight palette so the whole UI reads as one neon
system — no stray colors anywhere. Plus ``system``, which has no colours of its
own: it takes the terminal's. Plus *any colour at all*: ``/theme purple``,
``/theme red``, ``/theme #a020f0``, ``/theme rgb(160,32,240)`` — the rest of the
palette is derived from the one colour named, so a custom theme is a whole neon
system rather than a recoloured primary on somebody else's chrome. See
``custom_palette`` for the derivation.

The background is the terminal's own rather than a hardcoded black. A terminal
paints its padding in its own background colour, and a TUI can only paint inside
the text grid, so a hardcoded black leaves a frame of the terminal's colour
around the whole interface — clearest at the corners, where the terminal's own
rounding curves it. `__main__` asks the terminal what colour that is (OSC 11)
and hands it to `get_palette`; the black below is the fallback for terminals
that do not answer.

``system`` goes further and adopts the terminal's whole palette — background,
foreground and the sixteen ANSI slots — so a scheme generator that re-themes
the terminal (omarchy's ``aether``, which derives a scheme from each wallpaper)
re-themes ZimZilla with it. See ``termcolors.py`` for how those are read. A slot
the terminal does not report falls back to the green palette's value, so a
partial answer degrades to something readable rather than to a hole.
"""

from __future__ import annotations

import dataclasses
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps the import graph flat
    from .termcolors import TerminalColors

#: Where the last-picked theme is remembered. Mirrors the ``current-source``
#: file the upstream selection uses (``sources.py``), for the same reason: the
#: choice should survive a restart without a config file to edit.
ZIMZILLA_HOME = Path(os.environ.get("ZIMZILLA_HOME") or (Path.home() / ".zimzilla"))


@dataclass(frozen=True)
class Palette:
    name: str
    bg: str
    primary: str
    dim: str
    accent: str
    red: str
    amber: str
    glow: str

    def rich_theme(self):
        """Build a Textual Theme from this palette."""
        from textual.theme import Theme

        return Theme(
            name=self.name,
            primary=self.primary,
            secondary=self.dim,
            accent=self.accent,
            foreground=self.primary,
            background=self.bg,
            success=self.accent,
            warning=self.amber,
            error=self.red,
            surface=self.bg,
            panel=self.bg,
            dark=True,
        )


PALETTES: dict[str, Palette] = {
    "green": Palette(
        name="zim-green",
        bg="#000000",
        primary="#00ff41",
        dim="#0b6e2a",
        accent="#00ffaa",
        red="#ff2d2d",
        amber="#ffb000",
        glow="#00ff41",
    ),
    "amber": Palette(
        name="zim-amber",
        bg="#000000",
        primary="#ffb000",
        dim="#7a5200",
        accent="#ffd166",
        red="#ff2d2d",
        amber="#ffe08a",
        glow="#ffb000",
    ),
    "cyan": Palette(
        name="zim-cyan",
        bg="#000000",
        primary="#00ffd5",
        dim="#00706a",
        accent="#7dfff0",
        red="#ff2d2d",
        amber="#ffb000",
        glow="#00ffd5",
    ),
}

DEFAULT_THEME = "green"

#: The theme that takes its colours from the terminal rather than declaring
#: them. It is not a key in ``PALETTES`` because there is nothing to look up —
#: see ``system_palette``.
SYSTEM_THEME = "system"

#: Every *named* theme, in the order they are offered. The single source of
#: truth for the curated palettes: the CLI's ``--theme`` help, ``/theme``'s
#: validation and help, the completion popup and the palette menu all read this,
#: because the names had already been written out in six places and drifted.
#:
#: This is no longer the whole story — ``/theme`` also accepts any colour at all
#: (``purple``, ``#a020f0``, ``rgb(160,32,240)``), which cannot be enumerated
#: here. Use ``resolve_theme`` to turn what the operator typed into a palette;
#: use this list only for "what should the menu offer".
THEME_NAMES: list[str] = [*PALETTES, SYSTEM_THEME]

#: What ``/theme`` accepts, for the usage line and the help text. Kept next to
#: the list it describes so the two cannot drift.
THEME_HELP = (
    " | ".join(THEME_NAMES)
    + " | any colour (purple, red, #a020f0, rgb(160,32,240))"
)

#: Colours worth offering in the completion popup and the ctrl+k menu. Not a
#: whitelist — ``/theme`` takes anything Textual can parse — just the ones
#: someone is likely to want, so the popup is a shortcut rather than a blank.
#: Ordered by hue so the list reads as a spectrum.
THEME_SUGGESTIONS: list[str] = [
    "red", "orange", "amber", "yellow", "lime", "green", "teal", "cyan",
    "blue", "indigo", "violet", "purple", "magenta", "pink", "white",
]


def theme_choices() -> list[str]:
    """Everything worth offering: the curated themes, then the colours.

    Deduplicated, because ``green``, ``amber`` and ``cyan`` are both a curated
    theme and a colour name — the curated one wins (see ``is_custom``), so
    offering it twice would be a lie about what the second entry does.
    """
    out = list(THEME_NAMES)
    for name in THEME_SUGGESTIONS:
        if name not in out:
            out.append(name)
    return out


# ---------------------------------------------------------------------------
# any colour at all
# ---------------------------------------------------------------------------
#
# The three curated palettes are hand-tuned: every role was picked so the whole
# UI reads as one neon system. A colour the operator names cannot be hand-tuned
# at the moment they name it, so the rest of the palette is *derived* from it —
# one hue, spread across the roles the UI actually uses. That is what makes
# `/theme purple` a theme rather than a recoloured primary sitting on green
# chrome.
#
# The derivation is deliberately in HSL, not RGB: hue is the thing the operator
# chose, and every other role is that hue at a different lightness. Saturation
# and lightness are clamped so a colour that is too dark to read on black
# (``navy``) or too pale to read at all (``#eeeeee``) still produces a legible
# palette instead of an unreadable one.

#: The lightness band a derived ``primary`` is pulled into. The curated
#: palettes all sit around 0.5 (``#00ff41``, ``#ffb000``, ``#00ffd5``), which is
#: what makes them read as neon on black; a named colour is lifted or pulled
#: down into the same band so it reads the same way.
_PRIMARY_L_MIN = 0.55
_PRIMARY_L_MAX = 0.80

#: ``dim`` is the resting/secondary colour — the curated palettes use ~0.30.
_DIM_L = 0.30

#: How far ``accent`` is rotated from the primary's hue, and how much lighter it
#: is. A small rotation keeps the accent recognisably part of the same family
#: (the green palette's accent is a cyan-shifted green) while still being
#: distinguishable from the primary at a glance.
_ACCENT_HUE_SHIFT = 28.0 / 360.0
_ACCENT_L_LIFT = 0.18
_ACCENT_L_MAX = 0.88

#: A colour with less saturation than this is a grey, and rotating its hue does
#: nothing. Greys get a grey accent instead of a muddy one.
_GREY_SAT = 0.05

#: ``#rrggbb``, the only form the rest of the module deals in.
_HEX6 = re.compile(r"^#[0-9a-fA-F]{6}$")


def parse_color(spec: str) -> str | None:
    """Normalise any colour the operator might type to ``#rrggbb``.

    Accepts everything Textual's own parser accepts — CSS names (``purple``,
    ``rebeccapurple``, ``hotpink``), ``#rgb``/``#rrggbb``/``#rrggbbaa``, and the
    ``rgb()``/``hsl()`` function forms — because that is the vocabulary someone
    naming a colour already has in their head, and inventing a narrower one here
    would mean ``/theme purple`` working while ``/theme rebeccapurple`` did not.

    Returns ``None`` for anything that is not a concrete, opaque colour: a
    typo, an empty string, ``transparent``, or an ANSI slot name (``ansi_red``),
    which names a *slot* rather than a colour and would render differently on
    every terminal. ``None`` is the signal to fall through to "unknown theme".

    Textual is imported here rather than at module scope: this module is
    imported by ``__main__`` before the UI exists, and a one-shot like
    ``--list-models`` should not pay for the TUI's import graph.
    """
    text = (spec or "").strip().lower()
    if not text:
        return None
    try:
        from textual.color import Color

        color = Color.parse(text)
    except Exception:  # noqa: BLE001 - any parse failure means "not a colour"
        return None
    # ``ansi_red`` parses to a slot, not a triplet, and its ``.hex`` is the
    # literal string "ansi_red". Requiring a real hex is what rejects it.
    if color.a < 1.0 or not _HEX6.match(color.hex):
        return None
    return color.hex.lower()


def is_custom(name: str) -> bool:
    """Whether ``name`` is a colour rather than one of the curated themes.

    A curated name always wins: ``/theme green`` is the hand-tuned green, not a
    derived one, even though ``green`` is also a CSS colour. The curated
    palettes are better than anything derived, so they get first refusal.
    """
    return name not in THEME_NAMES and parse_color(name) is not None


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def custom_palette(spec: str, bg: str | None = None) -> Palette:
    """A whole palette derived from the one colour the operator named.

    ``primary`` is the named colour, lifted into the neon band so it reads on
    black. ``accent`` is the same hue rotated slightly and lightened, ``dim`` is
    the same hue at resting lightness, and ``glow`` follows ``primary`` exactly
    as the curated palettes' does.

    ``red`` and ``amber`` are *not* derived. They are semantic — an error has to
    read as an error whatever the theme — and the three curated palettes already
    hold them fixed for the same reason. A red theme therefore has a primary
    that is nearly its error colour, which is honest: the operator asked for
    red.

    ``bg`` is the terminal's own background when it reported a dark one, exactly
    as ``get_palette`` treats the curated palettes; otherwise black.
    """
    from textual.color import Color

    hex6 = parse_color(spec) or PALETTES[DEFAULT_THEME].primary
    base = Color.parse(hex6)
    hue = base.hsl.h
    sat = base.hsl.s
    light = base.hsl.l

    # A grey has no hue to spread, so it stays grey — rotating it would invent a
    # colour the operator did not ask for.
    if sat < _GREY_SAT:
        primary = Color.from_hsl(hue, sat, _clamp(light, _PRIMARY_L_MIN, 0.85))
        accent = Color.from_hsl(hue, sat, _clamp(light + 0.25, 0.0, 0.95))
        dim = Color.from_hsl(hue, sat, _DIM_L)
    else:
        primary = Color.from_hsl(
            hue, _clamp(sat, 0.55, 0.95),
            _clamp(light, _PRIMARY_L_MIN, _PRIMARY_L_MAX))
        accent = Color.from_hsl(
            (hue + _ACCENT_HUE_SHIFT) % 1.0,
            _clamp(sat + 0.05, 0.0, 1.0),
            _clamp(primary.hsl.l + _ACCENT_L_LIFT, 0.0, _ACCENT_L_MAX))
        dim = Color.from_hsl(hue, _clamp(sat * 0.85, 0.0, 1.0), _DIM_L)

    return Palette(
        # The Textual theme id is derived from the resolved colour, not from
        # what was typed, so `purple`, `#800080` and `rgb(128,0,128)` are one
        # theme rather than three — and re-applying the same colour re-registers
        # the same id, which `_apply_palette` already handles.
        name=f"zim-custom-{hex6.lstrip('#')}",
        bg=bg or PALETTES[DEFAULT_THEME].bg,
        primary=primary.hex,
        dim=dim.hex,
        accent=accent.hex,
        red=PALETTES[DEFAULT_THEME].red,
        amber=PALETTES[DEFAULT_THEME].amber,
        glow=primary.hex,
    )


def resolve_theme(name: str, bg: str | None = None, *,
                  colors: "TerminalColors | None" = None) -> Palette:
    """The palette for whatever the operator typed — curated, system, or colour.

    This is the one entry point ``/theme`` and ``--theme`` should use. It never
    fails: an unrecognised name falls back to the default palette, which is what
    ``get_palette`` has always done, so a stale ``current-theme`` file or a typo
    on the command line cannot leave the UI without a palette.
    """
    if is_custom(name):
        return custom_palette(name, bg)
    return get_palette(name, bg, colors=colors)



def system_palette(colors: "TerminalColors | None" = None) -> Palette:
    """A palette built from the terminal's own colours.

    The role mapping is the conventional one, so a scheme generator's intent
    comes through: the foreground becomes ``primary``, ANSI 8 (bright black) is
    the natural ``dim``, cyan and yellow are ``accent`` and ``amber``, and red
    is ``red``. ``glow`` follows ``primary`` exactly as the green palette's does.

    Every slot falls back to the green palette's value independently, so a
    terminal that answers only some of the sixteen degrades field by field
    rather than all at once — and a terminal that answers nothing gives exactly
    the green palette, which is the honest default and not a broken one.
    """
    base = PALETTES[DEFAULT_THEME]
    if colors is None:
        return base

    primary = colors.fg or base.primary
    return Palette(
        name="zim-system",
        # ``.bg``, not ``.dark_bg``: a system palette is readable on a light
        # terminal because its text colour came from the same place. The three
        # fixed palettes are the ones that must refuse light, and they still do.
        bg=colors.bg or base.bg,
        primary=primary,
        dim=colors.ansi.get(8) or base.dim,
        accent=colors.ansi.get(6) or colors.ansi.get(4) or base.accent,
        red=colors.ansi.get(1) or base.red,
        amber=colors.ansi.get(3) or base.amber,
        glow=primary,
    )


def get_palette(name: str, bg: str | None = None, *,
                colors: "TerminalColors | None" = None) -> Palette:
    """The palette for ``name``, on ``bg`` if given.

    ``name`` is a curated theme, ``system``, or any colour at all — a colour is
    derived into a full palette by ``custom_palette``. Anything unrecognised
    falls back to the default palette, so this never fails.

    ``bg`` comes from the terminal itself (see the module docstring). Omitting it
    — or passing None — keeps the palette's own black, which is what happens on
    a terminal that does not answer OSC 11.

    ``colors`` is the full terminal palette, used only by ``system``. It is
    keyword-only and optional so every existing caller — and every test that
    calls ``get_palette("green", "#101315")`` — keeps its exact meaning.
    """
    if name == SYSTEM_THEME:
        return system_palette(colors)
    if is_custom(name):
        return custom_palette(name, bg)
    palette = PALETTES.get(name, PALETTES[DEFAULT_THEME])
    return dataclasses.replace(palette, bg=bg) if bg else palette


# ---------------------------------------------------------------------------
# the remembered theme (persisted so a restart keeps the last choice)
# ---------------------------------------------------------------------------

def _theme_file() -> Path:
    return ZIMZILLA_HOME / "current-theme"


def current_theme() -> str | None:
    """The theme last selected, if it is still one we can render.

    ``None`` when nothing was ever saved, when the file cannot be read, or when
    it names something that is neither a curated theme nor a colour — an unknown
    name is ignored rather than obeyed, so a file left by an older or newer
    build cannot put the UI into a state it has no palette for.

    A saved *colour* is accepted: ``/theme purple`` persists ``purple``, and the
    next launch has to come back purple rather than silently to green.
    """
    try:
        name = _theme_file().read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not name:
        return None
    return name if (name in THEME_NAMES or is_custom(name)) else None


def set_current_theme(name: str) -> None:
    """Record the choice. Never fatal — a read-only home must not break the TUI."""
    if name not in THEME_NAMES and not is_custom(name):
        return
    try:
        ZIMZILLA_HOME.mkdir(parents=True, exist_ok=True)
        _theme_file().write_text(name + "\n", encoding="utf-8")
    except OSError:
        pass


# Hacker verbs cycled by the "thinking" spinner.
THINKING_VERBS = [
    "decrypting",
    "probing",
    "injecting",
    "enumerating",
    "sniffing",
    "triangulating",
    "fuzzing",
    "exfiltrating",
    "obfuscating",
    "handshaking",
    "compiling",
    "negotiating",
    "tracing",
    "resolving",
    "mutating",
    "hashing",
]

# One colour per team worker, assigned by roster position so a worker keeps the
# same colour for its whole run. `/team` interleaves every worker into a single
# transcript, and the colour is what tells them apart at a glance.
#
# These are deliberately NOT drawn from the active palette: with three workers
# on screen the point is that they differ from each other, and a palette's own
# primary/accent/dim are already spoken for by the surrounding chrome. Each is
# bright enough to read on any of the palettes' backgrounds.
AGENT_COLORS = [
    "#00ffaa",  # aqua
    "#ffb000",  # amber
    "#7dfff0",  # ice
    "#ff8fd0",  # rose
    "#b6ff6b",  # lime
    "#ff6b6b",  # red
]


def agent_color(index: int, palette: Palette | None = None) -> str:
    """The colour for worker ``index``. Wraps, so any roster size is covered."""
    return AGENT_COLORS[index % len(AGENT_COLORS)]


# Icons per tool, for panel headers.
TOOL_ICONS = {
    "bash": "▚",
    "read_file": "≡",
    "write_file": "✎",
    "edit_file": "±",
    "glob": "✳",
    "grep": "⌕",
    "list_dir": "▤",
    "search_web": "⌕",
    "web_fetch": "⇣",
    "generate_image": "▦",
}

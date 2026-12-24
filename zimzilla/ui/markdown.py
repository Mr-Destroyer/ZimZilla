"""Assistant markdown, rendered as the thing it describes.

A model answers in markdown whether or not anything asked it to: `#` for a
heading, `**` for emphasis, a dash and a space for a bullet, a fenced block for
code, a pipe grid for a table. ``agent_text`` handled exactly one of those —
inline backticks — so everything else reached the transcript as its own source
text. A finding read ``**Asset:**`` where the operator wanted **Asset**, and a
list read ``- item`` down a column of dashes.

This module renders the markdown instead of showing it. The parse is
``markdown-it-py``'s, not a regex of ours, and that is the load-bearing choice:

* A regex that pairs ``**`` sees the asterisks in ``26*26**5*100`` — mask
  syntax, and the sort of thing a pentest answer is full of — and eats them.
  CommonMark resolves emphasis by flanking rules and leaves them alone.
* The same applies to ``**/*.py``: a glob inside backticks must stay a glob,
  and only a parser that knows about code spans can promise that.

``markdown-it-py`` is not a new *install*: rich and textual both require it, so
it is already in every environment that can run ZimZilla. It is nonetheless
listed in ``requirements.txt`` now, because ZimZilla imports it directly and a
transitive dependency it does not declare is one an upstream release can take
away without anything here noticing until import time. The same is true of
``mdit-py-plugins``, which textual already pulls in and which supplies the four
extensions below.

Why not ``rich.markdown.Markdown`` itself: it is a ``__rich_console__``
renderable that only exists while it is being printed. The transcript keeps its
renderables and re-renders them on every resize (``RainRichLog._blocks``), and
the live streaming line needs the text form of a half-arrived answer to hand to
``Static.update``. So this module returns ``rich.text.Text`` — which is what
``agent_text`` always returned, and what ``write_block``, ``set_stream`` and
``agent_line`` already accept.

Two entry points, because the streaming path cannot afford the other one:

``markdown_text(text, palette)``
    A flat ``Text``. Called once per ``text_delta``, so it is the cheap path:
    parse and build, no layout. At 1.4 KB that is ~2 ms, against ~0.08 ms for
    the regex it replaces — the price of reading markdown, and the reason this
    is only wired to the assistant's own prose and not to every line a hunt
    worker emits.

``markdown_renderable(text, palette)``
    The same parse, but fenced code comes back as a ``Syntax`` (highlighted
    with the same theme tool output uses, so code in an answer and code in a
    tool panel read alike), tables as a real ``rich.table.Table``, and alerts as
    a bordered ``Panel``. A ``Group`` when the answer has more than one block.
    Called once per turn, when the answer is finished and handed to the
    transcript.

A table is a ``Table`` rather than an aligned ``Text`` for one reason: Rich
cannot wrap a ``Text`` cell to the terminal width, so a table with a long cell
would push the transcript sideways on a narrow terminal. ``Table`` wraps.

The vocabulary is deliberately wider than CommonMark's, because a model writes
more than CommonMark and the transcript should meet it where it is:

===================  ====================================================
``> [!WARNING]``     a bordered alert panel, coloured by severity
``- [x]``            a real checkbox, not the literal ``[x]``
``Term`` / ``: def`` a definition list, term in accent, body indented
``[^1]``             a footnote marker, with the bodies collected at the end
``$x^2$``            inline math, shown as math rather than as dollars
``| a | b |``        a bordered table that honours ``:--``/``--:``/``:-:``
```` ```diagram ````  ASCII art kept byte-exact, with a figure gutter
===================  ====================================================

The diagram case is the one that is not cosmetic. A model draws a box diagram
out of ``┌─┐`` and ``│``, and syntax highlighting re-colours the box characters
as operators and punctuation, which breaks the drawing. A fence tagged
``diagram`` (or ``ascii``, ``flow``, ``graph``, ``tree``) is therefore never
handed to pygments: it is emitted verbatim, in one colour, behind a gutter that
marks it as a figure. Alignment is the whole point of a diagram, so nothing
here may reflow it.
"""

from __future__ import annotations

import copy
import re

from markdown_it import MarkdownIt
from rich import box as rich_box
from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from ..theme import Palette
from . import structures as structures_mod

#: ``commonmark`` for the spec, plus the extensions a model actually uses.
#: ``table`` is a GitHub extension rather than CommonMark proper, and answers
#: are full of them; ``strikethrough`` costs nothing and a model that writes
#: ``~~retired~~`` means it.
#:
#: The four plugins are all from ``mdit-py-plugins``, which textual already
#: depends on. Each is guarded: a stripped-down environment that somehow lacks
#: the package still renders CommonMark rather than failing to import the UI.
_PARSER = MarkdownIt("commonmark").enable("table").enable("strikethrough")

try:  # pragma: no cover - exercised by the import, not by a branch
    from mdit_py_plugins.deflist import deflist_plugin
    from mdit_py_plugins.dollarmath import dollarmath_plugin
    from mdit_py_plugins.footnote import footnote_plugin
    from mdit_py_plugins.tasklists import tasklists_plugin

    _PARSER = (_PARSER
               .use(tasklists_plugin, enabled=True)
               .use(deflist_plugin)
               .use(footnote_plugin)
               .use(dollarmath_plugin))
    _PLUGINS = True
except Exception:  # noqa: BLE001 - degrade to plain CommonMark
    _PLUGINS = False

#: Bare URLs become links. Guarded separately because it needs ``linkify-it-py``
#: rather than ``mdit-py-plugins``, and a pentest answer is full of URLs that
#: are worth being able to see as targets.
try:  # pragma: no cover - exercised by the import
    _PARSER = _PARSER.enable("linkify")
    _LINKIFY = True
except Exception:  # noqa: BLE001
    _LINKIFY = False

#: A fence's info string, first word only: ```python title="x" is python.
_INFO_RE = re.compile(r"^\s*([\w+.#-]*)")

#: Rules under a heading. A fixed run rather than the heading's own length:
#: a heading is short and the rule is a separator, not an underline, so it
#: should read the same under every heading on the page.
_RULE_WIDTH = 44

#: Fence languages that are a *drawing* rather than code. Never highlighted:
#: pygments would recolour the box characters and break the alignment that is
#: the entire content of the block.
_DIAGRAM_LANGS = frozenset({
    "diagram", "ascii", "asciiart", "art", "flow", "flowchart", "graph",
    "tree", "boxes", "box", "figure", "topology", "network",
} | structures_mod.STRUCTURE_LANGS)

#: GitHub's alert syntax, which models emit unprompted. The colour is the
#: palette attribute, so an alert reads as urgent in every theme — including a
#: custom one, where `red` and `amber` are held fixed for exactly this reason.
_ALERTS: dict[str, tuple[str, str]] = {
    "NOTE": ("◆", "accent"),
    "TIP": ("✦", "accent"),
    "IMPORTANT": ("▲", "amber"),
    "WARNING": ("⚠", "amber"),
    "CAUTION": ("✖", "red"),
}

_ALERT_RE = re.compile(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*", re.I)

#: The checkbox the tasklists plugin injects, and whether it is ticked.
_CHECKBOX_RE = re.compile(r"<input[^>]*task-list-item-checkbox[^>]*>", re.I)


# ---------------------------------------------------------------------------
# Inline: emphasis, code, links, math, footnotes
# ---------------------------------------------------------------------------
def _inline(children, palette: Palette, *, base: str = "") -> Text:
    """The token stream of one inline run, as styled text.

    Style is carried on a stack rather than recomputed per token, so nested
    markup composes — ``**bold with `code` inside**`` keeps the code span's own
    colour and inherits nothing that would fight it.
    """
    t = Text()
    stack: list[str] = []
    #: Hrefs of the links currently open, innermost last. The href lives on
    #: ``link_open`` and the closing token carries nothing, so it has to be
    #: held from the open until the close to be emitted after the label.
    hrefs: list[str] = []
    #: Where each open link's label started, so a link whose label *is* its
    #: target — which is what linkify produces for a bare URL — does not print
    #: the URL twice.
    link_starts: list[int] = []

    def style() -> str:
        parts = [*stack]
        if base:
            parts.append(base)
        return " ".join(parts) if parts else palette.primary

    for tok in children or []:
        kind = tok.type
        if kind == "text":
            t.append(tok.content, style=style())
        elif kind == "code_inline":
            # Its own style, and deliberately not the inherited one: a code
            # span inside bold should still read as a code span.
            t.append(tok.content, style=f"bold {palette.accent}")
        elif kind in ("strong_open", "em_open", "s_open"):
            stack.append({"strong_open": "bold", "em_open": "italic",
                          "s_open": "strike"}[kind])
        elif kind in ("strong_close", "em_close", "s_close"):
            if stack:
                stack.pop()
        elif kind == "link_open":
            stack.append(f"underline {palette.accent}")
            hrefs.append(dict(tok.attrs or {}).get("href", ""))
            link_starts.append(len(t.plain))
        elif kind == "link_close":
            if stack:
                stack.pop()
            # The href is the reason a link is worth having in a pentest
            # report, and it is invisible once the label is all that shows.
            # Read from the *open* — ``link_close`` carries no attrs at all,
            # which is how the first draft of this dropped every target.
            href = hrefs.pop() if hrefs else ""
            start = link_starts.pop() if link_starts else 0
            label = t.plain[start:]
            # A bare URL linkified by the parser has the URL as its own label;
            # printing `<href>` after it would show the same string twice.
            if href and label.strip() != href.strip():
                t.append(f" <{href}>", style=palette.dim)
        elif kind == "softbreak":
            t.append(" ", style=style())
        elif kind == "hardbreak":
            t.append("\n", style=style())
        elif kind == "image":
            # No image protocol here; name it so the operator knows one was
            # there rather than silently dropping it.
            src = dict(tok.attrs or {}).get("src", "")
            alt = "".join(c.content for c in (tok.children or []))
            t.append(f"[image: {alt or src}]", style=palette.dim)
        elif kind == "html_inline":
            # The tasklists plugin injects a real <input> for `- [x]`. Showing
            # that as text would be worse than the `[x]` it replaced, so it
            # becomes the checkbox it was always meant to be.
            if _CHECKBOX_RE.search(tok.content or ""):
                ticked = "checked" in (tok.content or "").lower()
                t.append("☑ " if ticked else "☐ ", style=f"bold {palette.accent}")
            else:
                t.append(tok.content, style=palette.dim)
        elif kind == "math_inline":
            # No LaTeX engine in a terminal, and pretending otherwise would be
            # a lie. The expression is shown as the expression, in the accent
            # colour, so it reads as math rather than as stray dollars.
            t.append(tok.content, style=f"italic {palette.accent}")
        elif kind == "footnote_ref":
            label = str((tok.meta or {}).get("label", "") or "")
            if label:
                t.append(f"[{label}]", style=f"bold {palette.accent}")
    return t


# ---------------------------------------------------------------------------
# Blocks
# ---------------------------------------------------------------------------
def _heading(level: int, body: Text, palette: Palette) -> Text:
    """A heading, sized by level the only way a terminal can size anything."""
    t = Text()
    if level == 1:
        t.append("▌ ", style=f"bold {palette.accent}")
        t.append(str(body).upper(), style=f"bold {palette.accent}")
        t.append("\n")
        t.append("─" * _RULE_WIDTH, style=palette.dim)
    elif level == 2:
        t.append(str(body), style=f"bold {palette.accent}")
        t.append("\n")
        t.append("─" * _RULE_WIDTH, style=palette.dim)
    else:
        # h3 and deeper are structure inside a section, not a new section —
        # a marker keeps them findable without competing with the h1/h2 rule.
        t.append("#" * level + " ", style=palette.dim)
        t.append(str(body), style=f"bold {palette.primary}")
    return t


def _quote(body: Text, palette: Palette, depth: int = 1) -> Text:
    """A blockquote: a bar down the left, the same bar the transcript uses.

    ``depth`` repeats the bar, so a quote inside a quote reads as nested rather
    than as one flat block — which is what a model means when it nests them.
    """
    bar = "▌ " * max(1, depth)
    t = Text()
    for n, line in enumerate(body.split("\n")):
        if n:
            t.append("\n")
        t.append(bar, style=palette.dim)
        t.append_text(line)
    return t


def _alert(kind: str, body: Text, palette: Palette, *, rich: bool):
    """A GitHub alert: a bordered panel, or a bar-marked block when streaming.

    The panel is the one place in an answer that gets a border. Prose is not
    boxed — that would bury it — but an alert is a *different kind of thing*
    from the prose around it, and the border is what says so at a glance.
    """
    icon, attr = _ALERTS.get(kind, ("◆", "accent"))
    colour = getattr(palette, attr, palette.accent)
    if not rich:
        t = Text()
        t.append(f"{icon} {kind}", style=f"bold {colour}")
        for line in body.split("\n"):
            t.append("\n")
            t.append("▌ ", style=colour)
            t.append_text(line)
        return t
    return Panel(
        body,
        title=f"{icon} {kind}",
        title_align="left",
        border_style=colour,
        box=rich_box.ROUNDED,
        padding=(0, 1),
    )


def _mono_theme(palette: Palette):
    """The syntax theme ``renderers.hacker_syntax`` uses, for fenced code.

    Duplicated deliberately rather than imported: ``renderers`` imports this
    module, so importing back would be a cycle. The two must stay in step —
    a fenced block in an answer and a tool's output should read the same.
    """
    from pygments.style import Style as PygStyle
    from pygments.token import (
        Comment, Error, Generic, Keyword, Name, Number, Operator, String, Token,
    )

    p, dim, accent, red, amber = (
        palette.primary, palette.dim, palette.accent, palette.red, palette.amber,
    )

    class Mono(PygStyle):
        background_color = palette.bg
        styles = {
            Token: p,
            Comment: dim,
            Keyword: f"bold {accent}",
            Operator: p,
            Name: p,
            Name.Builtin: accent,
            Name.Function: f"bold {p}",
            Name.Class: f"bold {accent}",
            String: amber,
            Number: accent,
            Generic: p,
            Generic.Deleted: red,
            Generic.Inserted: accent,
            Error: red,
        }

    return Mono


def _diagram(code: str, palette: Palette) -> Text:
    """ASCII art, byte-exact, behind a figure gutter.

    Nothing is highlighted and nothing is reflowed: the alignment of the box
    characters *is* the content. The gutter is what marks it as a figure rather
    than as a code block that failed to highlight.
    """
    t = Text()
    for n, line in enumerate(code.rstrip("\n").split("\n")):
        if n:
            t.append("\n")
        t.append("│ ", style=palette.dim)
        t.append(line, style=palette.accent)
    return t


def _code_block(code: str, info: str, palette: Palette, *, rich: bool):
    """A fenced block: highlighted as code, or flattened to plain text."""
    lang = (_INFO_RE.match(info or "").group(1) or "text")
    code = code.rstrip("\n")
    # A structure fence (```tree, ```galaxy, …) draws the body inside a named
    # shape instead of highlighting it as code. Aliases are resolved first.
    structure = structures_mod.STRUCTURES.get(
        structures_mod.STRUCTURE_ALIASES.get(lang.lower(), lang.lower()))
    if structure is not None:
        return structure(code.split("\n"), palette)
    if lang.lower() in _DIAGRAM_LANGS:
        return _diagram(code, palette)
    if rich:
        # Syntax, not a Panel: the answer is prose, and boxing every snippet
        # would bury it. Same highlight theme as a tool panel either way.
        return Syntax(code, lang, theme=_mono_theme(palette), line_numbers=False,
                      word_wrap=True, background_color=palette.bg)
    t = Text()
    for n, line in enumerate(code.split("\n")):
        if n:
            t.append("\n")
        t.append(line, style=palette.primary)
    return t


def _table(header: list[Text], rows: list[list[Text]], palette: Palette,
           *, rich: bool, aligns: list[str] | None = None):
    """A pipe table. A real ``Table`` when it is going to be printed.

    ``Table`` is the only one of the two that wraps a cell to the width it is
    given; an aligned ``Text`` would overflow the pane on a narrow terminal.

    ``aligns`` is the per-column alignment the markdown asked for with
    ``:--``/``--:``/``:-:``. Honouring it is what makes a table of numbers read
    as a table of numbers rather than as a list of strings.
    """
    aligns = aligns or []
    if not rich:
        t = Text()
        for n, cell in enumerate(header):
            if n:
                t.append("  ", style=palette.dim)
            t.append(str(cell), style=f"bold {palette.accent}")
        for row in rows:
            t.append("\n")
            for n, cell in enumerate(row):
                if n:
                    t.append("  ", style=palette.dim)
                t.append(str(cell), style=palette.primary)
        return t

    tbl = Table(
        # A header rule and nothing else: the grid lines of a full box would
        # fight the transcript's own borders, but a table with no rule at all
        # reads as two paragraphs that happen to line up.
        box=rich_box.SIMPLE_HEAD,
        show_header=bool(header),
        header_style=f"bold {palette.accent}",
        border_style=palette.dim,
        pad_edge=False,
        padding=(0, 1),
        show_edge=False,
    )
    for n, cell in enumerate(header):
        justify = aligns[n] if n < len(aligns) else "left"
        tbl.add_column(cell, justify=justify, overflow="fold")
    width = len(header) or 1
    for row in rows:
        # Ragged rows are legal markdown and common in a streamed answer; pad
        # and trim so ``add_row`` is never handed the wrong arity.
        cells = (row + [Text("")] * width)[:width]
        tbl.add_row(*cells)
    return tbl


def _deflist(pairs: list[tuple[Text, list[Text]]], palette: Palette) -> Text:
    """A definition list: the term in accent, its bodies indented under it."""
    t = Text()
    for n, (term, defs) in enumerate(pairs):
        if n:
            t.append("\n")
        t.append("▸ ", style=palette.dim)
        t.append_text(term)
        for body in defs:
            for line in body.split("\n"):
                t.append("\n")
                t.append("   ", style=palette.dim)
                t.append_text(line)
    return t


def _footnotes(notes: list[tuple[str, Text]], palette: Palette) -> Text:
    """The collected footnote bodies, under a rule, at the end of the answer."""
    t = Text()
    t.append("─" * _RULE_WIDTH, style=palette.dim)
    for label, body in notes:
        t.append("\n")
        t.append(f"[{label}] ", style=f"bold {palette.accent}")
        t.append_text(body)
    return t


def _alert_kind(inline_tok) -> tuple[str, int] | None:
    """``(KIND, chars_to_strip)`` when this inline opens a GitHub alert."""
    kids = getattr(inline_tok, "children", None) or []
    if not kids or kids[0].type != "text":
        return None
    m = _ALERT_RE.match(kids[0].content or "")
    if not m:
        return None
    return m.group(1).upper(), m.end()


def _strip_alert_marker(inline_tok, cut: int):
    """A copy of ``inline_tok`` with the ``[!KIND]`` prefix removed."""
    kids = list(inline_tok.children or [])
    first = copy.copy(kids[0])
    first.content = (kids[0].content or "")[cut:]
    return [first, *kids[1:]]


def _parse(text: str, palette: Palette, *, rich: bool) -> list:
    """The token stream, as a list of renderables — one per block."""
    blocks: list = []
    #: Open lists. Each frame collects ``(marker, body)`` so the list is
    #: assembled once, at its close, when its depth is finally known.
    lists: list[dict] = []
    #: >0 while inside a list item, so the item's own paragraph is captured
    #: into the list rather than also emitted as a standalone block.
    item_depth = 0
    quote_depth = 0

    def quoted(body: Text) -> Text:
        return _quote(body, palette, quote_depth) if quote_depth else body

    tokens = _PARSER.parse(text)
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        kind = tok.type

        if kind == "heading_open":
            level = int(tok.tag[1:])
            body = _inline(tokens[i + 1].children, palette)
            blocks.append(_heading(level, body, palette))
            i += 3
            continue

        if kind == "hr":
            blocks.append(Text("─" * _RULE_WIDTH, style=palette.dim))
            i += 1
            continue

        if kind in ("fence", "code_block"):
            blocks.append(_code_block(tok.content, tok.info, palette, rich=rich))
            i += 1
            continue

        if kind == "math_block":
            # Display math: centred-ish, in the accent colour, on its own line.
            t = Text()
            t.append("  ", style=palette.dim)
            t.append(tok.content.strip(), style=f"italic {palette.accent}")
            blocks.append(t)
            i += 1
            continue

        if kind == "blockquote_open":
            # A GitHub alert is a blockquote whose first inline opens with
            # `[!KIND]`. It is consumed whole here, so the plain-quote path
            # below never sees it.
            j = i + 1
            depth = 1
            inlines = []
            while j < len(tokens):
                inner = tokens[j].type
                if inner == "blockquote_open":
                    depth += 1
                elif inner == "blockquote_close":
                    depth -= 1
                    if depth == 0:
                        break
                elif inner == "inline":
                    inlines.append(tokens[j])
                j += 1
            found = _alert_kind(inlines[0]) if inlines else None
            if found is not None:
                alert_kind, cut = found
                body = Text()
                for n, inline_tok in enumerate(inlines):
                    if n:
                        body.append("\n")
                    kids = (_strip_alert_marker(inline_tok, cut) if n == 0
                            else inline_tok.children)
                    body.append_text(_inline(kids, palette))
                blocks.append(_alert(alert_kind, body, palette, rich=rich))
                i = j + 1
                continue
            quote_depth += 1
            i += 1
            continue

        if kind == "blockquote_close":
            quote_depth = max(0, quote_depth - 1)
            i += 1
            continue

        if kind in ("bullet_list_open", "ordered_list_open"):
            lists.append({
                "ordered": kind.startswith("ordered"),
                "n": int(dict(tok.attrs or {}).get("start", 1) or 1),
                "items": [],
            })
            i += 1
            continue

        if kind in ("bullet_list_close", "ordered_list_close"):
            frame = lists.pop()
            depth = len(lists)
            body = Text()
            for n, (marker, item) in enumerate(frame["items"]):
                if n:
                    body.append("\n")
                body.append("  " * depth, style=palette.dim)
                # A task item already carries its own marker — the checkbox —
                # so a bullet in front of it would read as two list items.
                if not str(item).lstrip().startswith(("☑", "☐")):
                    body.append(marker, style=palette.accent)
                body.append_text(item)
            if lists:
                # A nested list belongs to the item it sits under. Emitting it
                # as its own block would strand it above the parent list, which
                # is what the first draft of this did.
                if lists[-1]["items"]:
                    parent = lists[-1]["items"][-1][1]
                    for line in body.split("\n"):
                        parent.append("\n")
                        parent.append_text(line)
            else:
                blocks.append(quoted(body))
            i += 1
            continue

        if kind == "list_item_open":
            item_depth += 1
            i += 1
            continue

        if kind == "list_item_close":
            item_depth -= 1
            i += 1
            continue

        if kind == "table_open":
            header: list[Text] = []
            rows: list[list[Text]] = []
            aligns: list[str] = []
            row: list[Text] = []
            in_head = False
            j = i + 1
            while j < len(tokens) and tokens[j].type != "table_close":
                inner = tokens[j].type
                if inner == "thead_open":
                    in_head = True
                elif inner == "thead_close":
                    in_head = False
                elif inner in ("th_open", "td_open") and in_head:
                    # The alignment lives on the header cell's style attribute;
                    # the body cells repeat it, but the header is where it is
                    # declared and where a column's identity is fixed.
                    style = str(dict(tokens[j].attrs or {}).get("style", ""))
                    if "right" in style:
                        aligns.append("right")
                    elif "center" in style:
                        aligns.append("center")
                    else:
                        aligns.append("left")
                elif inner == "inline":
                    cell = _inline(tokens[j].children, palette)
                    if in_head:
                        header.append(cell)
                    else:
                        row.append(cell)
                elif inner == "tr_close" and not in_head:
                    rows.append(row)
                    row = []
                j += 1
            if row:
                rows.append(row)
            blocks.append(_table(header, rows, palette, rich=rich, aligns=aligns))
            i = j + 1
            continue

        if kind == "dl_open":
            pairs: list[tuple[Text, list[Text]]] = []
            term: Text | None = None
            defs: list[Text] = []
            j = i + 1
            while j < len(tokens) and tokens[j].type != "dl_close":
                inner = tokens[j].type
                if inner == "dt_open":
                    if term is not None:
                        pairs.append((term, defs))
                    term, defs = Text(), []
                elif inner == "inline":
                    body = _inline(tokens[j].children, palette)
                    if term is not None and not defs and not str(term):
                        term = body
                    else:
                        defs.append(body)
                j += 1
            if term is not None:
                pairs.append((term, defs))
            if pairs:
                blocks.append(_deflist(pairs, palette))
            i = j + 1
            continue

        if kind == "footnote_block_open":
            notes: list[tuple[str, Text]] = []
            label = ""
            body = Text()
            j = i + 1
            while j < len(tokens) and tokens[j].type != "footnote_block_close":
                inner = tokens[j].type
                if inner == "footnote_open":
                    label = str((tokens[j].meta or {}).get("label", "") or "")
                    body = Text()
                elif inner == "inline":
                    if str(body):
                        body.append("\n")
                    body.append_text(_inline(tokens[j].children, palette))
                elif inner == "footnote_close":
                    notes.append((label, body))
                j += 1
            if notes:
                blocks.append(_footnotes(notes, palette))
            i = j + 1
            continue

        if kind == "inline":
            if item_depth:
                # Inside a list item: capture it as the item's text. The list
                # frame is what emits it, at list close.
                if lists:
                    frame = lists[-1]
                    marker = "• " if not frame["ordered"] else f"{frame['n']}. "
                    if frame["ordered"]:
                        frame["n"] += 1
                    frame["items"].append(
                        (marker, _inline(tok.children, palette)))
                i += 1
                continue
            blocks.append(quoted(_inline(tok.children, palette)))
            i += 1
            continue

        i += 1

    return blocks


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------
def markdown_text(text: str, palette: Palette) -> Text:
    """Assistant prose as a flat ``Text``, markdown resolved.

    The streaming path: called on every delta, so it stops at the ``Text`` and
    never builds a ``Table``, a ``Syntax`` or a ``Panel``.
    """
    blocks = _parse(text, palette, rich=False)
    if not blocks:
        return Text()
    if len(blocks) == 1:
        return blocks[0]
    out = Text()
    for n, block in enumerate(blocks):
        if n:
            out.append("\n\n")
        out.append_text(block)
    return out


def markdown_renderable(text: str, palette: Palette) -> RenderableType:
    """Assistant prose for the transcript: tables, code and alerts included.

    Returns a ``Text`` for the common case — most answers are one block — and a
    ``Group`` when the answer has more than one, so a ``Table``, a ``Syntax`` or
    an alert ``Panel`` can sit between the prose rather than being flattened
    into it.
    """
    blocks = _parse(text, palette, rich=True)
    if not blocks:
        return Text()
    if len(blocks) == 1:
        return blocks[0]
    out: list[RenderableType] = []
    for n, block in enumerate(blocks):
        if n:
            out.append(Text(""))
        out.append(block)
    return Group(*out)


def markdown_line(text: str, palette: Palette) -> Text:
    """Markdown flattened onto *one* line, for a prefixed worker line.

    ``agent_line`` puts a ``[name]`` tag in front of a worker's prose, and a
    tag only means anything if the text it labels starts where the tag ends.
    A multi-line renderable there would put the tag on its own line and the
    body under it. Blank lines collapse and line breaks become separators, so
    a worker's markdown reads as the one-line brief it is.
    """
    t = markdown_text(text, palette)
    out = Text()
    written = 0
    for line in t.split("\n"):
        if not str(line).strip():
            # Blank lines collapse rather than becoming a gap. A worker's
            # markdown is a brief, not a document, and an empty line here
            # would be a break the tag above it does not label.
            continue
        if written:
            out.append("  ", style=palette.dim)
        out.append_text(line)
        written += 1
    return out

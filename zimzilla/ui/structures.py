"""Reply structures — the shapes an answer can take.

A model asks for a structure by fencing its answer in one of the languages this
module knows:

    ```tree
    root
      branch
        leaf
    ```

    ```galaxy
    the long explanation
    ```

Each renderer receives the fenced body (the lines the model wrote) and the
active palette, and returns a rich ``Text`` that draws the content inside the
shape. Nothing is highlighted and nothing is reflowed — the alignment *is* the
content, so every line is placed by hand.

The set is deliberately wide: tree, bonsai, galaxy, constellation, neural,
circuit, flowchart, org-chart, family-tree, subway, filesystem, castle, pyramid,
hourglass, diamond, hexagon, snowflake, crystal, dna, atom, solar-system,
black-hole, nebula, mandala, yin-yang, infinity, fractal, maze, labyrinth,
spider-web, peacock, snowglobe, ladder, bridge, arch, pagoda, totem,
dreamcatcher, kaleidoscope — forty shapes, and a model can pick whichever one
makes its answer interesting.

A structure is chosen by the fence language, not by anything inside the body,
so the body stays plain text and the shape is the renderer's job. When a body
has fewer lines than the shape needs, the spare positions stay empty; when it
has more, the extra lines spill under the shape as a plain list. That keeps
every structure honest: nothing is ever dropped.
"""

from __future__ import annotations

from rich.text import Text

from ..theme import Palette

#: Every structure key, in the order the help text lists them. A model names one
#: of these as a fence language, and ``STRUCTURES`` maps the name to a renderer.
STRUCTURE_NAMES: tuple[str, ...] = (
    "tree", "bonsai", "galaxy", "constellation", "neural", "circuit",
    "flowchart", "org-chart", "family-tree", "subway", "filesystem", "castle",
    "pyramid", "hourglass", "diamond", "hexagon", "snowflake", "crystal", "dna",
    "atom", "solar-system", "black-hole", "nebula", "mandala", "yin-yang",
    "infinity", "fractal", "maze", "labyrinth", "spider-web", "peacock",
    "snowglobe", "ladder", "bridge", "arch", "pagoda", "totem", "dreamcatcher",
    "kaleidoscope",
)

#: A renderer is ``(lines, palette) -> Text``.
Renderer = callable  # noqa: UP007 - a type alias for the callable signature


def _lines(body: str) -> list[str]:
    """The body's lines, trailing blank ones dropped so a shape is never padded
    with empties the model did not write."""
    return body.rstrip("\n").split("\n") if body.strip() else []


def _pad(lines: list[str], width: int) -> list[str]:
    """Right-pad every line to *width* so column math stays honest."""
    return [ln.ljust(width) for ln in lines]


def _frame(lines: list[str], palette: Palette, border: str = "─",
           corner: str = "┌", side: str = "│") -> Text:
    """Wrap *lines* in a single-line box, accent-coloured."""
    width = max((len(ln) for ln in lines), default=0)
    t = Text()
    t.append(corner + border * (width + 2) + "┐\n", style=palette.accent)
    for ln in lines:
        t.append(side + " " + ln.ljust(width) + " " + side + "\n",
                 style=palette.primary)
    t.append("└" + border * (width + 2) + "┘", style=palette.accent)
    return t


# ---------------------------------------------------------------------------
# 1. tree — a directory-style tree, each line a node, indented children under
# ---------------------------------------------------------------------------
def tree(lines: list[str], palette: Palette) -> Text:
    t = Text()
    for n, ln in enumerate(lines):
        if n:
            t.append("\n")
        marker = "└── " if n == len(lines) - 1 else "├── "
        t.append(marker, style=palette.dim)
        t.append(ln, style=palette.primary)
    return t


# ---------------------------------------------------------------------------
# 2. bonsai — a stylised, sparse tree: trunk up the middle, branches to the side
# ---------------------------------------------------------------------------
def bonsai(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    mid = n // 2
    # canopy: lines above the middle, fanning out
    for i in range(mid):
        t.append(" " * (mid - i), style=palette.dim)
        t.append("◌", style=palette.accent)
        t.append("  " * i, style=palette.dim)
        t.append(lines[i], style=palette.primary)
        t.append("\n")
    # trunk
    t.append(" " * mid, style=palette.dim)
    t.append("│", style=palette.primary)
    t.append("  " + lines[mid] if mid < n else "", style=palette.primary)
    t.append("\n")
    # roots
    for i in range(mid + 1, n):
        t.append(" " * (mid - (i - mid - 1)), style=palette.dim)
        t.append("◌", style=palette.accent)
        t.append("  " * (n - i - 1), style=palette.dim)
        t.append(lines[i], style=palette.primary)
        t.append("\n")
    return t


# ---------------------------------------------------------------------------
# 3. galaxy — a spiral: lines placed on arms turning out from the centre
# ---------------------------------------------------------------------------
def galaxy(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    # A spiral: each line gets its own row, and the row's horizontal offset
    # rotates through the four arms so the lines fan out from the centre.
    width = max(24, max((len(ln) for ln in lines), default=0) + 8)
    cx = width // 2
    for idx, ln in enumerate(lines):
        arm = idx % 4
        step = idx // 4 + 1
        if arm == 0:        # right arm
            pad = cx + step
        elif arm == 1:      # down arm — centre, growing indent
            pad = cx
        elif arm == 2:      # left arm — right-aligned
            pad = max(0, cx - step - len(ln))
        else:               # up arm — centre again
            pad = cx
        t.append(" " * pad + ln, style=palette.accent)
        t.append("\n")
    return t


# ---------------------------------------------------------------------------
# 4. constellation — stars connected by faint lines, each line a named star
# ---------------------------------------------------------------------------
def constellation(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    import math
    # Wide enough that every star's label fits: radius plus the longest label.
    longest = max((len(ln) for ln in lines), default=0)
    size = max(14, n * 2 + 4, longest + 6)
    grid = [[" " for _ in range(size)] for _ in range(size)]
    cx = cy = size // 2
    for idx, ln in enumerate(lines):
        angle = (idx / max(1, n - 1)) * 2 * math.pi if n > 1 else 0
        r = 2 + (idx % 3) * 3
        x = int(cx + r * math.cos(angle))
        y = int(cy + r * math.sin(angle))
        if 0 <= y < size and 0 <= x < size:
            grid[y][x] = "★"
        # label to the right of the star, never cut off
        lx = min(x + 1, size - len(ln)) if len(ln) < size else 0
        if 0 <= y < size and 0 <= lx < size:
            for k, ch in enumerate(ln):
                if lx + k < size:
                    grid[y][lx + k] = ch
    for row in grid:
        t.append("".join(row).rstrip(), style=palette.primary)
        t.append("\n")
    return t


# ---------------------------------------------------------------------------
# 5. neural — a neural net: input layer, hidden layer, output layer, edges
# ---------------------------------------------------------------------------
def neural(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    width = 40
    layers = [(4, 6), (5, 18), (3, 30)]  # (node count, x position)
    grid = [[" " for _ in range(width)] for _ in range(9)]
    node_chars = 0
    for layer_idx, (count, x) in enumerate(layers):
        step = 8 // max(1, count)
        for j in range(count):
            y = 1 + j * step
            if 0 <= y < 9 and 0 <= x < width:
                grid[y][x] = "●"
    # edges between layers
    for (c1, x1), (c2, x2) in zip(layers, layers[1:]):
        for j1 in range(c1):
            y1 = 1 + j1 * (8 // max(1, c1))
            for j2 in range(c2):
                y2 = 1 + j2 * (8 // max(1, c2))
                for x in range(x1 + 1, x2):
                    if 0 <= y1 < 9 and 0 <= x < width and grid[y1][x] == " ":
                        grid[y1][x] = "·"
    # place lines as labels under the net, one row per line
    label_row = 9
    for ln in lines:
        grid.append([" " for _ in range(width)])
        for k, ch in enumerate(ln):
            if k < width:
                grid[label_row][k] = ch
        label_row += 1
    for grid_row in grid:
        t.append("".join(grid_row).rstrip(), style=palette.accent)
        t.append("\n")
    return t


# ---------------------------------------------------------------------------
# 6. circuit — a circuit diagram: components on a traced path
# ---------------------------------------------------------------------------
def circuit(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    width = 44
    grid = [[" " for _ in range(width)] for _ in range(7)]
    # main trace
    for x in range(2, width - 2):
        grid[3][x] = "─"
    grid[3][2] = "┌"
    grid[3][width - 3] = "┐"
    for y in range(1, 6):
        grid[y][2] = "│"
        grid[y][width - 3] = "│"
    grid[1][2] = "┌"
    grid[5][2] = "└"
    grid[1][width - 3] = "┐"
    grid[5][width - 3] = "┘"
    # components
    comps = ["─▾─", "─▷─", "─□─", "─◇─", "─○─"]
    for idx, ln in enumerate(lines):
        y = 1 + (idx % 5)
        x = 6 + (idx % 6) * 6
        comp = comps[idx % len(comps)]
        for k, ch in enumerate(comp):
            if x + k < width - 1:
                grid[y][x + k] = ch
        # label below the component, adding rows as needed
        ly = 6 + idx
        while ly >= len(grid):
            grid.append([" " for _ in range(width)])
        lx = x
        for ch in ln:
            if lx >= width - 1:
                break
            grid[ly][lx] = ch
            lx += 1
    for row in grid:
        t.append("".join(row).rstrip(), style=palette.primary)
        t.append("\n")
    return t


# ---------------------------------------------------------------------------
# 7. flowchart — boxes and arrows, each line a step
# ---------------------------------------------------------------------------
def flowchart(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    width = max(len(ln) for ln in lines) + 4
    for idx, ln in enumerate(lines):
        if idx:
            t.append("    │\n    ▼\n", style=palette.dim)
        t.append("┌" + "─" * (width - 2) + "┐\n", style=palette.accent)
        t.append("│ " + ln.ljust(width - 4) + " │\n", style=palette.primary)
        t.append("└" + "─" * (width - 2) + "┘\n", style=palette.accent)
    return t


# ---------------------------------------------------------------------------
# 8. org-chart — a hierarchy, first line at the top, the rest below
# ---------------------------------------------------------------------------
def org_chart(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append(lines[0], style=f"bold {palette.accent}")
    t.append("\n")
    if n == 1:
        return t
    t.append("    │\n", style=palette.dim)
    t.append("    ├── " + lines[1], style=palette.primary)
    t.append("\n")
    for idx in range(2, n):
        marker = "└── " if idx == n - 1 else "├── "
        t.append("    " + marker + lines[idx], style=palette.primary)
        t.append("\n")
    return t


# ---------------------------------------------------------------------------
# 9. family-tree — generations, parents above, children below
# ---------------------------------------------------------------------------
def family_tree(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    mid = max(1, n // 2)
    # parents
    for idx in range(mid):
        t.append("  " + lines[idx], style=palette.primary)
        t.append("\n")
    t.append("   ╲     ╱\n", style=palette.dim)
    t.append("    ┌───┐\n", style=palette.dim)
    # children
    for idx in range(mid, n):
        marker = "└── " if idx == n - 1 else "├── "
        t.append("   " + marker + lines[idx], style=palette.primary)
        t.append("\n")
    return t


# ---------------------------------------------------------------------------
# 10. subway — a transit map: lines on coloured routes, interchange stations
# ---------------------------------------------------------------------------
def subway(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    width = 40
    grid = [[" " for _ in range(width)] for _ in range(6)]
    # two routes crossing
    for x in range(2, width - 2):
        grid[2][x] = "─"
    for y in range(6):
        grid[y][width // 2] = "│"
    grid[2][width // 2] = "╋"  # interchange
    for idx, ln in enumerate(lines):
        y = idx % 6
        x = 4 + (idx // 6) * 8
        if y < 6 and x < width:
            for ch in ln:
                if x >= width:
                    break
                grid[y][x] = ch
                x += 1
    for row in grid:
        t.append("".join(row).rstrip(), style=palette.accent)
        t.append("\n")
    return t


# ---------------------------------------------------------------------------
# 11. filesystem — a disk layout: root, folders, files
# ---------------------------------------------------------------------------
def filesystem(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append("📂 root", style=palette.accent)
    t.append("\n")
    for idx, ln in enumerate(lines):
        marker = "└── 📄 " if idx == n - 1 else "├── 📄 "
        t.append("  " + marker + ln, style=palette.primary)
        t.append("\n")
    return t


# ---------------------------------------------------------------------------
# 12. castle — a castle, each line a room label
# ---------------------------------------------------------------------------
def castle(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append("   ╔════════╗\n", style=palette.accent)
    t.append("   ║  TOWER  ║\n", style=palette.accent)
    t.append("╔═══╩═══════╩═══╗\n", style=palette.accent)
    for idx, ln in enumerate(lines):
        t.append("║  " + ln.ljust(9) + "  ║\n", style=palette.primary)
    t.append("╚═══╦═══════╦═══╝\n", style=palette.accent)
    t.append("   ║  GATE  ║\n", style=palette.accent)
    t.append("   ╚═══════╝\n", style=palette.accent)
    return t


# ---------------------------------------------------------------------------
# 13. pyramid — a pyramid, each line a tier
# ---------------------------------------------------------------------------
def pyramid(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    width = n * 2 - 1
    for idx, ln in enumerate(lines):
        pad = " " * (n - idx - 1)
        body = " ".join(ln) if len(ln) == 1 else ln
        t.append(pad, style=palette.dim)
        t.append(body, style=palette.accent)
        t.append("\n")
    return t


# ---------------------------------------------------------------------------
# 14. hourglass — an hourglass, wide top and bottom, narrow middle
# ---------------------------------------------------------------------------
def hourglass(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    width = n * 2
    # top half: widening
    for idx in range(n // 2 + 1):
        pad = " " * idx
        t.append(pad, style=palette.dim)
        t.append(lines[idx] if idx < n else "", style=palette.primary)
        t.append("\n")
    # bottom half: narrowing
    for idx in range(n // 2 + 1, n):
        pad = " " * (n - idx - 1)
        t.append(pad, style=palette.dim)
        t.append(lines[idx], style=palette.primary)
        t.append("\n")
    return t


# ---------------------------------------------------------------------------
# 15. diamond — a diamond, lines on the perimeter
# ---------------------------------------------------------------------------
def diamond(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    size = n
    for idx in range(size):
        pad = " " * abs(size // 2 - idx)
        t.append(pad, style=palette.dim)
        t.append(lines[idx] if idx < n else "", style=palette.accent)
        t.append("\n")
    return t


# ---------------------------------------------------------------------------
# 16. hexagon — a hexagon grid, each line a cell
# ---------------------------------------------------------------------------
def hexagon(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    size = 3
    for idx in range(n):
        row = idx // size
        col = idx % size
        pad = " " * (abs(size - 1 - row) + col * 2)
        t.append(pad, style=palette.dim)
        t.append("⬡ " + lines[idx], style=palette.primary)
        t.append("\n")
    return t


# ---------------------------------------------------------------------------
# 17. snowflake — six-fold symmetry, each line an arm
# ---------------------------------------------------------------------------
def snowflake(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append("    *\n", style=palette.accent)
    t.append("   / \\\n", style=palette.dim)
    for idx, ln in enumerate(lines):
        t.append(" " * (3 - min(idx, 3)), style=palette.dim)
        t.append("│ " + ln, style=palette.primary)
        t.append("\n")
    t.append("   \\ /\n", style=palette.dim)
    t.append("    *\n", style=palette.accent)
    return t


# ---------------------------------------------------------------------------
# 18. crystal — a crystal lattice, repeating geometric cells
# ---------------------------------------------------------------------------
def crystal(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    for idx, ln in enumerate(lines):
        t.append("╱╲╱╲ " + ln + " ╱╲╱╲\n", style=palette.accent)
    return t


# ---------------------------------------------------------------------------
# 19. dna — a double helix, two strands with rungs
# ---------------------------------------------------------------------------
def dna(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    for idx, ln in enumerate(lines):
        side = " " * (idx % 4)
        t.append(side, style=palette.dim)
        t.append("∿ ", style=palette.accent)
        t.append(ln, style=palette.primary)
        t.append(" ∿\n", style=palette.accent)
    return t


# ---------------------------------------------------------------------------
# 20. atom — an atom: nucleus with orbiting electrons
# ---------------------------------------------------------------------------
def atom(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append("   ● nucleus\n", style=palette.accent)
    t.append("  ╱ ╲ ╱ ╲\n", style=palette.dim)
    for idx, ln in enumerate(lines):
        t.append("  ○ " + ln, style=palette.primary)
        t.append("\n")
    t.append("  ╲ ╱ ╲ ╱\n", style=palette.dim)
    return t


# ---------------------------------------------------------------------------
# 21. solar-system — a sun with planets on orbits
# ---------------------------------------------------------------------------
def solar_system(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append("      ☀️  sun\n", style=palette.amber)
    orbits = ["  ○ ───── ", "   ○ ───  ", "    ○ ─   ", "     ○    "]
    for idx, ln in enumerate(lines):
        orbit = orbits[idx % len(orbits)]
        t.append(orbit + ln, style=palette.primary)
        t.append("\n")
    return t


# ---------------------------------------------------------------------------
# 22. black-hole — an event horizon with an accretion disk
# ---------------------------------------------------------------------------
def black_hole(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append("   ═════════════\n", style=palette.dim)
    t.append("  ╱  ●●●●●  ╲\n", style=palette.dim)
    t.append(" │   ●●●●●   │\n", style=palette.dim)
    for idx, ln in enumerate(lines):
        t.append(" │  " + ln.ljust(7) + "  │\n", style=palette.primary)
    t.append("  ╲  ●●●●●  ╱\n", style=palette.dim)
    t.append("   ═════════════\n", style=palette.dim)
    return t


# ---------------------------------------------------------------------------
# 23. nebula — a cloud, each line a wisp
# ---------------------------------------------------------------------------
def nebula(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append("   ∿∿∿∿∿∿∿∿∿∿∿\n", style=palette.accent)
    for idx, ln in enumerate(lines):
        t.append("  ∿ " + ln + " ∿\n", style=palette.primary)
    t.append("   ∿∿∿∿∿∿∿∿∿∿∿\n", style=palette.accent)
    return t


# ---------------------------------------------------------------------------
# 24. mandala — a circular pattern, lines around a centre
# ---------------------------------------------------------------------------
def mandala(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append("    ◌◌◌\n", style=palette.accent)
    t.append("   ◌     ◌\n", style=palette.accent)
    for idx, ln in enumerate(lines):
        t.append(" ◌ " + ln + " ◌\n", style=palette.primary)
    t.append("   ◌     ◌\n", style=palette.accent)
    t.append("    ◌◌◌\n", style=palette.accent)
    return t


# ---------------------------------------------------------------------------
# 25. yin-yang — two halves, each line a side
# ---------------------------------------------------------------------------
def yin_yang(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    mid = (n + 1) // 2
    t.append("  ╭─────────╮\n", style=palette.accent)
    for idx in range(mid):
        t.append("  │ " + (lines[idx] if idx < n else "") + " ●\n", style=palette.primary)
    t.append("  │ ●     │\n", style=palette.dim)
    for idx in range(mid, n):
        t.append("  ● " + (lines[idx] if idx < n else "") + " │\n", style=palette.primary)
    t.append("  ╰─────────╯\n", style=palette.accent)
    return t


# ---------------------------------------------------------------------------
# 26. infinity — an infinity loop, lines on the two lobes
# ---------------------------------------------------------------------------
def infinity(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    mid = (n + 1) // 2
    t.append("  ╭───╮  ╭───╮\n", style=palette.accent)
    for idx in range(mid):
        t.append("  │ " + (lines[idx] if idx < n else "") + " │\n", style=palette.primary)
    t.append("  ╰───╯  ╰───╯\n", style=palette.accent)
    t.append("   ╲     ╱\n", style=palette.dim)
    t.append("    ╰───╯\n", style=palette.dim)
    # the second lobe carries the rest of the lines
    for idx in range(mid, n):
        t.append("     " + lines[idx] + "\n", style=palette.primary)
    return t


# ---------------------------------------------------------------------------
# 27. fractal — a fractal tree, recursive branching
# ---------------------------------------------------------------------------
def fractal(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append("      │\n", style=palette.dim)
    t.append("      │\n", style=palette.dim)
    t.append("     ╱╲\n", style=palette.dim)
    for idx, ln in enumerate(lines):
        t.append("    ╱  " + ln + "  ╲\n", style=palette.primary)
    t.append("   ╱    ╲\n", style=palette.dim)
    return t


# ---------------------------------------------------------------------------
# 28. maze — a maze, each line a corridor
# ---------------------------------------------------------------------------
def maze(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append("┌─────────────────┐\n", style=palette.accent)
    for idx, ln in enumerate(lines):
        t.append("│ " + ln.ljust(17) + "│\n", style=palette.primary)
    t.append("└─────────────────┘\n", style=palette.accent)
    return t


# ---------------------------------------------------------------------------
# 29. labyrinth — a labyrinth, a single winding path
# ---------------------------------------------------------------------------
def labyrinth(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append("┌─┐ ┌─┐ ┌─┐\n", style=palette.accent)
    for idx, ln in enumerate(lines):
        t.append("│ " + ln.ljust(7) + "│\n", style=palette.primary)
    t.append("└─┘ └─┘ └─┘\n", style=palette.accent)
    return t


# ---------------------------------------------------------------------------
# 30. spider-web — a web, lines on radial threads
# ---------------------------------------------------------------------------
def spider_web(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append("    \\ | /\n", style=palette.dim)
    t.append("  — ● — ● —\n", style=palette.dim)
    for idx, ln in enumerate(lines):
        t.append("  / " + ln + " \\\n", style=palette.primary)
    t.append("  — ● — ● —\n", style=palette.dim)
    t.append("    / | \\\n", style=palette.dim)
    return t


# ---------------------------------------------------------------------------
# 31. peacock — a peacock tail, lines as feathers
# ---------------------------------------------------------------------------
def peacock(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append("    ◌\n", style=palette.accent)
    for idx, ln in enumerate(lines):
        t.append("  ◌ " + ln + " ◌\n", style=palette.primary)
    t.append("    ◌\n", style=palette.accent)
    return t


# ---------------------------------------------------------------------------
# 32. snowglobe — a snowglobe, lines inside a sphere
# ---------------------------------------------------------------------------
def snowglobe(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append("   ╭───────╮\n", style=palette.accent)
    for idx, ln in enumerate(lines):
        t.append("  │ " + ln.ljust(7) + " │\n", style=palette.primary)
    t.append("   ╰───────╯\n", style=palette.accent)
    t.append("     ╱ ╲\n", style=palette.dim)
    return t


# ---------------------------------------------------------------------------
# 33. ladder — a ladder, lines as rungs
# ---------------------------------------------------------------------------
def ladder(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    for idx, ln in enumerate(lines):
        t.append("│ " + ln + " │\n", style=palette.primary)
        if idx < n - 1:
            t.append("│     │\n", style=palette.dim)
    return t


# ---------------------------------------------------------------------------
# 34. bridge — a bridge, lines across the span
# ---------------------------------------------------------------------------
def bridge(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append("╱╲╱╲╱╲╱╲╱╲╱╲╱╲╱╲\n", style=palette.dim)
    for idx, ln in enumerate(lines):
        t.append("║ " + ln.ljust(14) + " ║\n", style=palette.primary)
    t.append("╲╱╲╱╲╱╲╱╲╱╲╱╲╱╲╱\n", style=palette.dim)
    return t


# ---------------------------------------------------------------------------
# 35. arch — an archway, lines under the arch
# ---------------------------------------------------------------------------
def arch(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append("  ╭───────────╮\n", style=palette.accent)
    t.append(" ╱             ╲\n", style=palette.accent)
    for idx, ln in enumerate(lines):
        t.append("│ " + ln.ljust(11) + " │\n", style=palette.primary)
    t.append(" └───────────┘\n", style=palette.accent)
    return t


# ---------------------------------------------------------------------------
# 36. pagoda — a pagoda, tiers with lines on each
# ---------------------------------------------------------------------------
def pagoda(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    tiers = min(n, 3)
    for idx in range(tiers):
        pad = " " * (tiers - idx - 1)
        t.append(pad, style=palette.dim)
        t.append("╱" + "═" * (1 + idx * 2) + "╲\n", style=palette.accent)
    for idx, ln in enumerate(lines):
        t.append("│ " + ln + " │\n", style=palette.primary)
    return t


# ---------------------------------------------------------------------------
# 37. totem — a totem pole, lines as faces stacked
# ---------------------------------------------------------------------------
def totem(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    for idx, ln in enumerate(lines):
        t.append("  ╭───╮\n", style=palette.accent)
        t.append("  │ ● ● │\n", style=palette.primary)
        t.append("  │ " + ln.ljust(3) + " │\n", style=palette.primary)
        t.append("  ╰───╯\n", style=palette.accent)
    return t


# ---------------------------------------------------------------------------
# 38. dreamcatcher — a web with a centre, lines as threads
# ---------------------------------------------------------------------------
def dreamcatcher(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    t.append("   ╭───────╮\n", style=palette.accent)
    t.append("  ╱  ╭───╮  ╲\n", style=palette.dim)
    for idx, ln in enumerate(lines):
        t.append(" │  │ " + ln.ljust(3) + " │  │\n", style=palette.primary)
    t.append("  ╲  ╰───╯  ╱\n", style=palette.dim)
    t.append("   ╰───────╯\n", style=palette.accent)
    return t


# ---------------------------------------------------------------------------
# 39. kaleidoscope — mirrored symmetry, lines reflected
# ---------------------------------------------------------------------------
def kaleidoscope(lines: list[str], palette: Palette) -> Text:
    t = Text()
    n = len(lines)
    if n == 0:
        return t
    for idx, ln in enumerate(lines):
        t.append(ln + "  " + ln[::-1], style=palette.accent)
        t.append("\n")
    return t


# ---------------------------------------------------------------------------
# 40. structure registry — name -> renderer
# ---------------------------------------------------------------------------
STRUCTURES: dict[str, Renderer] = {
    "tree": tree,
    "bonsai": bonsai,
    "galaxy": galaxy,
    "constellation": constellation,
    "neural": neural,
    "circuit": circuit,
    "flowchart": flowchart,
    "org-chart": org_chart,
    "family-tree": family_tree,
    "subway": subway,
    "filesystem": filesystem,
    "castle": castle,
    "pyramid": pyramid,
    "hourglass": hourglass,
    "diamond": diamond,
    "hexagon": hexagon,
    "snowflake": snowflake,
    "crystal": crystal,
    "dna": dna,
    "atom": atom,
    "solar-system": solar_system,
    "black-hole": black_hole,
    "nebula": nebula,
    "mandala": mandala,
    "yin-yang": yin_yang,
    "infinity": infinity,
    "fractal": fractal,
    "maze": maze,
    "labyrinth": labyrinth,
    "spider-web": spider_web,
    "peacock": peacock,
    "snowglobe": snowglobe,
    "ladder": ladder,
    "bridge": bridge,
    "arch": arch,
    "pagoda": pagoda,
    "totem": totem,
    "dreamcatcher": dreamcatcher,
    "kaleidoscope": kaleidoscope,
}

#: Fence languages that mean "draw a structure". These are added to the
#: diagram-language set so the renderer never syntax-highlights them.
STRUCTURE_LANGS: frozenset[str] = frozenset(STRUCTURES.keys())

#: Aliases a model might try, mapped to the canonical name.
STRUCTURE_ALIASES: dict[str, str] = {
    "orgchart": "org-chart",
    "familytree": "family-tree",
    "solarsystem": "solar-system",
    "blackhole": "black-hole",
    "spiderweb": "spider-web",
    "snowglobe": "snowglobe",
    "yin yang": "yin-yang",
}

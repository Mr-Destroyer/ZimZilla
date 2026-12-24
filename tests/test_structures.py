"""Regression suite for the reply structures (zimzilla/ui/structures.py).

Every renderer takes ``(lines, palette)`` and returns a rich ``Text``. The
guarantees these tests hold:

* every one of the 40+ structures renders without raising, on empty input and
  on real input;
* nothing the model wrote is dropped — every line of the body appears in the
  output;
* the fence-language aliases resolve to the canonical renderer;
* the structure languages are part of the diagram set, so nothing is
  syntax-highlighted.

Run:  python tests/test_structures.py   (from an activated venv)
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from rich.text import Text  # noqa: E402

from zimzilla.theme import PALETTES  # noqa: E402
from zimzilla.ui import structures as S  # noqa: E402

P = PALETTES["green"]
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    RESULTS.append((name, ok, extra))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {extra}")


def render(name: str, body: str) -> str:
    """Render a body under a structure name, as the transcript would."""
    renderer = S.STRUCTURES.get(
        S.STRUCTURE_ALIASES.get(name, name))
    if renderer is None:
        raise KeyError(name)
    return str(renderer(body.split("\n"), P))


# ---------------------------------------------------------------------------
# The registry itself
# ---------------------------------------------------------------------------
def test_registry_has_at_least_thirty_structures() -> None:
    check("registry: 30+ structures", len(S.STRUCTURES) >= 30,
          f"{len(S.STRUCTURES)} registered")
    check("registry: every name has a renderer",
          all(callable(r) for r in S.STRUCTURES.values()))


def test_structure_languages_are_diagram_languages() -> None:
    from zimzilla.ui.markdown import _DIAGRAM_LANGS  # noqa: E402
    check("structure languages are diagram languages",
          S.STRUCTURE_LANGS <= _DIAGRAM_LANGS)


def test_aliases_resolve() -> None:
    check("alias: orgchart -> org-chart",
          "org-chart" in S.STRUCTURES and S.STRUCTURE_ALIASES["orgchart"] == "org-chart")
    check("alias: familytree -> family-tree",
          S.STRUCTURE_ALIASES["familytree"] == "family-tree")
    check("alias: solarsystem -> solar-system",
          S.STRUCTURE_ALIASES["solarsystem"] == "solar-system")
    check("alias: blackhole -> black-hole",
          S.STRUCTURE_ALIASES["blackhole"] == "black-hole")
    check("alias: spiderweb -> spider-web",
          S.STRUCTURE_ALIASES["spiderweb"] == "spider-web")


# ---------------------------------------------------------------------------
# Every structure renders, empty and non-empty
# ---------------------------------------------------------------------------
BODY = "alpha\nbeta\ngamma\ndelta\nepsilon\nzeta\neta\ntheta"


def test_every_structure_renders_on_real_input() -> None:
    failures = []
    for name in S.STRUCTURE_NAMES:
        try:
            out = render(name, BODY)
        except Exception as e:  # noqa: BLE001
            failures.append(f"{name}: {type(e).__name__}: {e}")
            continue
        if not isinstance(out, str) or not out.strip():
            failures.append(f"{name}: empty or non-text output")
    check("every structure renders on real input", not failures,
          "; ".join(failures[:5]))


def test_every_structure_renders_on_empty_input() -> None:
    failures = []
    for name in S.STRUCTURE_NAMES:
        try:
            out = render(name, "")
        except Exception as e:  # noqa: BLE001
            failures.append(f"{name}: {type(e).__name__}: {e}")
    check("every structure renders on empty input", not failures,
          "; ".join(failures[:5]))


def test_every_structure_renders_on_a_single_line() -> None:
    failures = []
    for name in S.STRUCTURE_NAMES:
        try:
            out = render(name, "solo")
        except Exception as e:  # noqa: BLE001
            failures.append(f"{name}: {type(e).__name__}: {e}")
    check("every structure renders on one line", not failures,
          "; ".join(failures[:5]))


# ---------------------------------------------------------------------------
# Nothing is dropped
# ---------------------------------------------------------------------------
def test_nothing_is_dropped() -> None:
    """Every line the model wrote appears in the rendered output."""
    failures = []
    for name in S.STRUCTURE_NAMES:
        out = render(name, BODY)
        for line in BODY.split("\n"):
            if line and line not in out:
                failures.append(f"{name}: line {line!r} missing")
    check("nothing is dropped", not failures, "; ".join(failures[:5]))


# ---------------------------------------------------------------------------
# The markdown renderer wires a structure fence through
# ---------------------------------------------------------------------------
def test_markdown_renders_a_structure_fence() -> None:
    from zimzilla.ui import markdown as M  # noqa: E402
    src = "```tree\nroot\n  child\n```\n"
    out = str(M.markdown_text(src, P))
    check("markdown: tree fence renders", "root" in out and "child" in out,
          repr(out))
    check("markdown: fence markers are gone", "```" not in out, repr(out))


def test_markdown_renders_a_galaxy_fence() -> None:
    from zimzilla.ui import markdown as M  # noqa: E402
    src = "```galaxy\nthe long explanation\n```\n"
    out = str(M.markdown_text(src, P))
    check("markdown: galaxy fence renders", "the long explanation" in out,
          repr(out))


def test_an_unknown_fence_still_renders_as_code() -> None:
    from zimzilla.ui import markdown as M  # noqa: E402
    src = "```notastructure\nx = 1\n```\n"
    out = str(M.markdown_text(src, P))
    check("markdown: unknown fence still shows the body", "x = 1" in out,
          repr(out))


def main() -> int:
    test_registry_has_at_least_thirty_structures()
    test_structure_languages_are_diagram_languages()
    test_aliases_resolve()
    test_every_structure_renders_on_real_input()
    test_every_structure_renders_on_empty_input()
    test_every_structure_renders_on_a_single_line()
    test_nothing_is_dropped()
    test_markdown_renders_a_structure_fence()
    test_markdown_renders_a_galaxy_fence()
    test_an_unknown_fence_still_renders_as_code()

    failed = [n for n, ok, _ in RESULTS if not ok]
    print()
    if failed:
        print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} passed — FAILED: "
              + ", ".join(failed))
        return 1
    print(f"{len(RESULTS)}/{len(RESULTS)} passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

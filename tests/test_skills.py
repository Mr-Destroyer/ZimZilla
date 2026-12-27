"""Regression suite for `/skills` — installed skills, progressive disclosure.

Run:  python tests/test_skills.py

Offline. Covers the Agent Skills format as read off disk, the precedence order,
the persisted selection and its permissions, the prompt note (discovery vs
pinned), the skill_load tool, and the TUI wiring for /skills.

Every path is pinned to a throwaway tree: the suite must not see the operator's
own ~/.claude/skills, or a machine with a well-stocked skills directory would
make the "no skills" cases pass or fail by accident.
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

_HOME = Path(tempfile.mkdtemp(prefix="zim-skillhome-"))
os.environ["ZIMZILLA_HOME"] = str(_HOME)

# HOME too, not just ZIMZILLA_HOME. Discovery deliberately reads the
# cross-tool directories under the *user's* home (~/.claude/skills,
# ~/.agents/skills), so a machine with a well-stocked skills directory would
# otherwise leak its skills into every case here — and "no skills installed"
# would pass or fail by accident depending on whose box ran the suite.
_OLD_HOME = os.environ.get("HOME", "")
os.environ["HOME"] = str(_HOME)

from zimzilla import skills as sk  # noqa: E402
from zimzilla import tools as tools_mod  # noqa: E402
from zimzilla.config import Config  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    RESULTS.append((name, ok, extra))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {extra}")


SAMPLE = """---
name: pdf-processing
description: Extract PDF text, fill forms, merge files. Use when handling PDFs.
license: Apache-2.0
compatibility: Requires python3
allowed-tools: Bash(git:*) Read
---

## Workflow

1. Run `scripts/extract.py`.
2. Check references/FORMS.md.
"""

FLAT = """---
name: Git Release
description: Prepare release notes and a version bump.
---

Body of the flat skill.
"""


def _tree() -> tuple[Path, Path, Path, Path]:
    """A workdir, state dir, user home and config home, all throwaway."""
    base = Path(tempfile.mkdtemp(prefix="zim-skills-"))
    work = base / "proj"
    work.mkdir()
    state = base / "state"
    user = base / "user"
    user.mkdir()
    config = base / "config"
    config.mkdir()
    return work, state, user, config


def _install_project(work: Path, name: str, text: str, *, flat: bool = False) -> Path:
    """Put a skill in <work>/.zimzilla/skills. Returns its file."""
    root = work / ".zimzilla" / "skills"
    if flat:
        root.mkdir(parents=True, exist_ok=True)
        path = root / f"{name}.md"
        path.write_text(text, encoding="utf-8")
        return path
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    path = d / "SKILL.md"
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1 — the format
# ---------------------------------------------------------------------------

def test_format() -> None:
    work, state, user, config = _tree()
    path = _install_project(work, "pdf-processing", SAMPLE)
    d = path.parent
    (d / "scripts").mkdir()
    (d / "scripts" / "extract.py").write_text("print(1)\n", encoding="utf-8")
    (d / "references").mkdir()
    (d / "references" / "FORMS.md").write_text("# forms\n", encoding="utf-8")

    found = sk.discover(work, state, user, config)
    check("format: a folder with SKILL.md is one skill",
          [s.name for s in found] == ["pdf-processing"], str([s.name for s in found]))
    skill = found[0]
    check("format: the name comes from the frontmatter", skill.name == "pdf-processing")
    check("format: the description is read",
          "Extract PDF text" in skill.description, skill.description)
    check("format: the body excludes the frontmatter",
          "## Workflow" in skill.body() and "allowed-tools" not in skill.body(),
          skill.body()[:80])
    check("format: license is carried", skill.license == "Apache-2.0", skill.license)
    check("format: compatibility is carried",
          skill.compatibility == "Requires python3", skill.compatibility)
    check("format: allowed-tools is carried, not enforced",
          "Bash(git:*)" in skill.allowed_tools, skill.allowed_tools)
    check("format: root is the skill folder", skill.root == d, str(skill.root))

    files = skill.files()
    check("format: bundled files are listed",
          "scripts/extract.py" in files and "references/FORMS.md" in files, str(files))
    check("format: the SKILL.md is not listed as its own attachment",
          all("SKILL.md" not in f for f in files), str(files))

    # The flat shape, and the bug that came with it: a root-level .md shares
    # its directory with every other flat skill, so a naive walk reported its
    # neighbours as its own bundled files.
    _install_project(work, "review", FLAT, flat=True)
    found = sk.discover(work, state, user, config)
    flat = next((s for s in found if s.path and s.path.name == "review.md"), None)
    check("format: a root-level .md is a skill too", flat is not None,
          str([s.name for s in found]))
    if flat is not None:
        check("format: a non-slug frontmatter name is slugged",
              flat.name == "git-release", flat.name)
        check("format: a flat skill claims no bundled files", flat.files() == [],
              str(flat.files()))
        check("format: a flat skill is marked flat", flat.flat)

    # No frontmatter, no description: still a skill, named for its folder.
    d2 = work / ".zimzilla" / "skills" / "bare-skill"
    d2.mkdir(parents=True)
    (d2 / "SKILL.md").write_text("Just instructions, no frontmatter.\n", encoding="utf-8")
    found = sk.discover(work, state, user, config)
    bare = next((s for s in found if s.name == "bare-skill"), None)
    check("format: a bare markdown file is still a skill", bare is not None)
    if bare is not None:
        check("format: a missing description is empty, not invented",
              bare.description == "", repr(bare.description))
        check("format: the whole file is the body",
              "Just instructions" in bare.body(), bare.body()[:60])

    # A folder that holds no SKILL.md is not a skill.
    (work / ".zimzilla" / "skills" / "not-a-skill").mkdir()
    (work / ".zimzilla" / "skills" / "not-a-skill" / "notes.md").write_text(
        "x\n", encoding="utf-8")
    found = sk.discover(work, state, user, config)
    check("format: a folder without SKILL.md is not a skill",
          all(s.name != "not-a-skill" for s in found),
          str([s.name for s in found]))

    # A skill's own references/ must not be descended into for more skills.
    nested = work / ".zimzilla" / "skills" / "outer"
    (nested / "references").mkdir(parents=True)
    (nested / "SKILL.md").write_text("---\nname: outer\ndescription: d\n---\nbody\n",
                                    encoding="utf-8")
    (nested / "references" / "SKILL.md").write_text(
        "---\nname: inner\ndescription: d\n---\nbody\n", encoding="utf-8")
    found = sk.discover(work, state, user, config)
    check("format: a skill folder is not searched for more skills",
          all(s.name != "inner" for s in found), str([s.name for s in found]))


# ---------------------------------------------------------------------------
# 2 — precedence
# ---------------------------------------------------------------------------

def test_precedence() -> None:
    work, state, user, config = _tree()
    # The same name, in three places. The project wins; the rest are shadowed.
    _install_project(work, "dup", "---\nname: dup\ndescription: from the project\n---\nP\n")
    g = state / "skills" / "dup"
    g.mkdir(parents=True)
    (g / "SKILL.md").write_text(
        "---\nname: dup\ndescription: from the state dir\n---\nS\n", encoding="utf-8")
    c = user / ".claude" / "skills" / "dup"
    c.mkdir(parents=True)
    (c / "SKILL.md").write_text(
        "---\nname: dup\ndescription: from the user\n---\nU\n", encoding="utf-8")

    found = sk.discover(work, state, user, config)
    dups = [s for s in found if s.name == "dup"]
    check("precedence: a shadowed name appears once", len(dups) == 1, str(len(dups)))
    check("precedence: the project's own skill wins",
          "project" in dups[0].description, dups[0].description)

    # Every documented location is searched, including the compatibility ones.
    _, _, dirs = None, None, sk.source_dirs(work, state, user, config)
    labels = [label for _scope, label, _d in dirs]
    for wanted in (".zimzilla/skills", ".opencode/skills", ".claude/skills",
                   ".agents/skills", "opencode/skills"):
        check(f"precedence: {wanted} is searched", wanted in labels, str(labels))
    check("precedence: project sources come before global ones",
          all(scope == "project" for scope, _l, _d in dirs[:4]),
          str([s for s, _l, _d in dirs]))

    # The cross-tool directories work: a skill in .opencode/skills is found.
    o = work / ".opencode" / "skills" / "from-opencode"
    o.mkdir(parents=True)
    (o / "SKILL.md").write_text(
        "---\nname: from-opencode\ndescription: lives in opencode's dir\n---\nB\n",
        encoding="utf-8")
    found = sk.discover(work, state, user, config)
    check("precedence: .opencode/skills is read",
          any(s.name == "from-opencode" for s in found),
          str([s.name for s in found]))


# ---------------------------------------------------------------------------
# 3 — the tool: progressive disclosure
# ---------------------------------------------------------------------------

def _cfg(work: Path, state: Path) -> Config:
    cfg = Config.from_env(workdir=work, base_url="https://example.invalid/v1",
                          auth_token="t")
    cfg.state_dir = state
    return cfg


def test_tool() -> None:
    work, state, user, config = _tree()
    _install_project(work, "pdf-processing", SAMPLE)
    cfg = _cfg(work, state)

    r = tools_mod.execute("skill_load", {"name": "pdf-processing"}, cfg)
    check("tool: skill_load returns the instructions", not r.is_error, r.output[:80])
    check("tool: the body is in the result", "## Workflow" in r.output, r.output[:120])
    check("tool: the root is named so relative paths resolve",
          str(r.meta.get("skill_root", "")) in r.output
          or "# root:" in r.output, r.output[:200])
    check("tool: the load is recorded",
          any(e["name"] == "pdf-processing"
              for e in sk.Selection(state_dir=state).recent),
          str(sk.Selection(state_dir=state).recent))

    r = tools_mod.execute("skill_load", {"name": "does-not-exist"}, cfg)
    check("tool: an unknown skill is an error", r.is_error)
    check("tool: an unknown skill names what does exist",
          "pdf-processing" in r.output, r.output[:160])

    # A unique prefix resolves; an ambiguous one is refused by name.
    r = tools_mod.execute("skill_load", {"name": "pdf"}, cfg)
    check("tool: a unique prefix resolves", not r.is_error
          and r.meta.get("skill") == "pdf-processing", r.output[:80])
    _install_project(work, "pdf-forms", "---\nname: pdf-forms\ndescription: d\n---\nx\n")
    r = tools_mod.execute("skill_load", {"name": "pdf"}, cfg)
    check("tool: an ambiguous prefix is refused", r.is_error, r.output[:120])
    check("tool: the ambiguity lists both", "pdf-processing" in r.output
          and "pdf-forms" in r.output, r.output[:160])

    r = tools_mod.execute("skill_load", {"name": ""}, cfg)
    check("tool: an empty name is refused", r.is_error)

    # skill_list reads at call time.
    r = tools_mod.execute("skill_list", {}, cfg)
    check("tool: skill_list lists the skills", not r.is_error
          and "pdf-processing" in r.output and "pdf-forms" in r.output, r.output[:160])

    # Disabled skills are not loadable, and the refusal says whose call it was.
    sel = sk.Selection(state_dir=state)
    sel.disable("pdf-processing")
    r = tools_mod.execute("skill_load", {"name": "pdf-processing"}, cfg)
    check("tool: a disabled skill is refused", r.is_error)
    check("tool: the refusal blames the operator",
          "operator" in r.output, r.output[:120])

    # The alias: a model that sends `skill` instead of `name` still loads.
    check("tool: the argument alias is wired",
          tools_mod.coerce_args("skill_load", {"skill": "x"}) == {"name": "x"},
          str(tools_mod.coerce_args("skill_load", {"skill": "x"})))
    check("tool: the schema is advertised",
          "skill_load" in tools_mod.TOOL_NAMES
          and "skill_list" in tools_mod.TOOL_NAMES)
    check("tool: the summary names the skill",
          "pdf-processing" in tools_mod.summarise_call(
              "skill_load", {"name": "pdf-processing"}, cfg))

    # The truncation path: a skill bigger than the cap is cut, and says so.
    big = "x" * (sk.MAX_BODY + 500)
    _install_project(work, "big-skill", f"---\nname: big-skill\ndescription: d\n---\n{big}\n")
    found = sk.discover(work, state, user, config)
    big_skill = sk.find(found, "big-skill")
    body, cut = big_skill.truncated_body(100)
    check("tool: an oversized skill is cut", cut and len(body) <= 100, str(len(body)))
    result = sk.load_result(big_skill)
    check("tool: the cut is announced", "cut at" in result, result[-200:])


# ---------------------------------------------------------------------------
# 4 — the prompt note
# ---------------------------------------------------------------------------

def test_prompt() -> None:
    work, state, user, config = _tree()
    _install_project(work, "pdf-processing", SAMPLE)
    found = sk.discover(work, state, user, config)
    sel = sk.Selection(path=state / "skills.json")

    note = sk.note_for(found, sel)
    check("prompt: the discovery menu names the skill",
          "pdf-processing" in note, note[:200])
    check("prompt: the menu carries the description, not the body",
          "Extract PDF text" in note and "## Workflow" not in note, note[:300])
    check("prompt: the menu says how to load one", "skill_load" in note, note[-200:])
    check("prompt: the menu labels itself", "SKILLS" in note)

    # Pinning: the body goes in, and the menu stops offering it again.
    sel.enable("pdf-processing")
    note = sk.note_for(found, sel)
    check("prompt: a pinned skill's body is in the prompt",
          "## Workflow" in note, note[:300])
    check("prompt: a pinned skill is marked as the operator's choice",
          "PINNED" in note, note[:200])
    check("prompt: a pinned skill is not offered in the menu twice",
          note.count("pdf-processing") == note.count("PROCESSING")
          or "call skill_load" not in note, note[-200:])

    # Disabling: it is out of the menu entirely.
    sel.disable("pdf-processing")
    note = sk.note_for(found, sel)
    check("prompt: a disabled skill is not offered", "pdf-processing" not in note,
          note[:200])

    # No skills at all: no section, so the prompt is byte-identical to before.
    empty = sk.note_for([], sk.Selection(path=state / "empty.json"))
    check("prompt: no skills adds nothing", empty == "", repr(empty[:40]))

    # The tool being withheld is said in the menu, so the model does not
    # promise to follow a skill it cannot load.
    _install_project(work, "second", "---\nname: second\ndescription: d2\n---\nx\n")
    found = sk.discover(work, state, user, config)
    bare_sel = sk.Selection(path=state / "fresh.json")
    note = sk.note_for(found, bare_sel, tool_available=False)
    check("prompt: a withheld tool is stated, not implied",
          "withheld" in note, note[-260:])

    # A long description must shorten, not push later skills out of the menu.
    # Descriptions in the wild run to a thousand characters; listed in full,
    # twenty of them overflow the cap and the tail is cut — skills the model
    # was never told about, which can therefore never be loaded.
    many = sk.Selection(path=state / "many.json")
    for i in range(30):
        _install_project(work, f"bulky-{i:02d}",
                         "---\nname: bulky-%02d\ndescription: %s\n---\nx\n"
                         % (i, "word " * 400))
    found = sk.discover(work, state, user, config)
    note = sk.note_for(found, many)
    check("prompt: a long menu stays inside the cap",
          len(note) <= sk.MAX_SKILLS_HINT + 200, str(len(note)))
    hidden_ones = [s.name for s in found
                   if not s.hidden and s.name not in many.enabled
                   and s.name not in note]
    check("prompt: no skill is dropped from a long menu",
          not hidden_ones, str(hidden_ones))
    check("prompt: descriptions are shortened, not the list",
          "word word word word word word word word word word word word "
          "word word word word word word word word word word word word "
          "word word word word word word" not in note)

    # A skill the frontmatter hides is not offered, but the operator may pin it.
    _install_project(work, "quiet",
                     "---\nname: quiet\ndescription: d3\ndisable-model-invocation: true\n---\nQ\n")
    found = sk.discover(work, state, user, config)
    quiet = sk.find(found, "quiet")
    check("prompt: the opt-out flag is read", quiet is not None and quiet.hidden)
    note = sk.note_for(found, sk.Selection(path=state / "fresh.json"))
    check("prompt: a hidden skill is not advertised", "quiet" not in note, note[-200:])
    sel2 = sk.Selection(path=state / "pinned.json")
    sel2.enable("quiet")
    note = sk.note_for(found, sel2)
    check("prompt: the operator can still pin a hidden skill",
          "Q" in note and "PINNED" in note, note[:200])


# ---------------------------------------------------------------------------
# 5 — selection: persistence and permissions
# ---------------------------------------------------------------------------

def test_selection() -> None:
    work, state, user, config = _tree()
    path = state / "skills.json"
    sel = sk.Selection(path=path)
    check("selection: nothing pinned to start with", sel.enabled == [])

    changed, name = sel.enable("pdf-processing")
    check("selection: enable pins the skill", changed and name == "pdf-processing")
    check("selection: enabling twice is not a change",
          sel.enable("pdf-processing")[0] is False)

    reloaded = sk.Selection(path=path)
    check("selection: the pin survives a restart",
          reloaded.enabled == ["pdf-processing"], str(reloaded.enabled))
    check("selection: the file is mode 600",
          oct(path.stat().st_mode & 0o777) == "0o600",
          oct(path.stat().st_mode & 0o777))

    # on/off are opposites, and a file edited by hand cannot land in both.
    sel.enable("other")
    sel.disable("pdf-processing")
    check("selection: disabling unpins", "pdf-processing" not in sel.enabled)
    check("selection: disabling records it as disabled",
          "pdf-processing" in sel.disabled)
    payload = __import__("json").loads(path.read_text())
    payload["enabled"] = ["pdf-processing", "other"]
    payload["disabled"] = ["pdf-processing"]
    path.write_text(__import__("json").dumps(payload))
    hand = sk.Selection(path=path)
    check("selection: a hand-edited file cannot be both enabled and disabled",
          "pdf-processing" not in hand.enabled and
          "pdf-processing" in hand.disabled, str(hand.enabled))

    changed, _ = sel.forget("pdf-processing")
    check("selection: forget drops it from every list",
          changed and "pdf-processing" not in sel.enabled
          and "pdf-processing" not in sel.disabled)

    sel.note_load("pdf-processing")
    sel.note_load("pdf-processing")
    entry = next(e for e in sel.recent if e["name"] == "pdf-processing")
    check("selection: repeated loads are counted", entry["count"] == 2, str(entry))
    check("selection: the load is persisted",
          any(e["name"] == "pdf-processing"
              for e in sk.Selection(path=path).recent))

    sel.clear()
    check("selection: clear empties everything",
          not sel.enabled and not sel.disabled and not sel.recent)

    # A malformed file is reported, not fatal — and does not erase pins.
    path.write_text("{not json")
    broken = sk.Selection(path=path)
    check("selection: a broken file reports itself", bool(broken.load_error),
          broken.load_error)
    check("selection: a broken file still yields an empty selection",
          broken.enabled == [])

    # Ordering: enabled first, then most recent, then alphabetical.
    _install_project(work, "alpha", "---\nname: alpha\ndescription: d\n---\nx\n")
    _install_project(work, "beta", "---\nname: beta\ndescription: d\n---\nx\n")
    _install_project(work, "gamma", "---\nname: gamma\ndescription: d\n---\nx\n")
    found = sk.discover(work, state, user, config)
    s = sk.Selection(path=state / "order.json")
    s.enable("gamma")
    s.note_load("beta")
    order = [x.name for x in s.order(found)]
    check("selection: pinned sorts first", order[0] == "gamma", str(order))
    check("selection: then most recently loaded", order[1] == "beta", str(order))
    check("selection: then alphabetical", order[2:] == ["alpha"], str(order))


# ---------------------------------------------------------------------------
# 6 — the agent wiring
# ---------------------------------------------------------------------------

def test_agent() -> None:
    work, state, user, config = _tree()
    _install_project(work, "pdf-processing", SAMPLE)
    cfg = _cfg(work, state)
    from zimzilla.agent import Agent

    a = Agent(cfg)
    a.skills_note = sk.note_for(sk.discover(work, state), sk.Selection(state_dir=state))
    prompt = a.system_prompt()
    check("agent: the skills menu is in the system prompt",
          "pdf-processing" in prompt, prompt[-220:])
    check("agent: the menu sits after the harness environment note",
          prompt.index("ENVIRONMENT") < prompt.index("SKILLS"),
          str(prompt.index("SKILLS")))
    a.skills_note = ""
    check("agent: no skills note leaves the prompt untouched",
          "SKILLS — reusable" not in a.system_prompt())

    names = [t["name"] for t in a.tool_schemas()]
    check("agent: skill_load is advertised when a skill exists",
          "skill_load" in names, str(names))

    # With nothing installed, the tool is withheld and the denial explains why.
    work2, state2, _u, _c = _tree()
    cfg2 = _cfg(work2, state2)
    b = Agent(cfg2)
    orig = sk.has_skills
    sk.has_skills = lambda *a, **k: False
    try:
        names2 = [t["name"] for t in b.tool_schemas()]
        check("agent: skill_load is withheld when no skill exists",
              "skill_load" not in names2 and "skill_list" not in names2, str(names2))
        check("agent: the denial explains what a skill is",
              "SKILL.md" in (b._denied("skill_load") or ""),
              str(b._denied("skill_load")))
    finally:
        sk.has_skills = orig

    # With a skill installed the denial is gone.
    _install_project(work2, "now-there",
                     "---\nname: now-there\ndescription: d\n---\nx\n")
    check("agent: the denial clears once a skill exists",
          Agent(cfg2)._denied("skill_load") is None)


# ---------------------------------------------------------------------------
# 7 — the TUI
# ---------------------------------------------------------------------------

def test_wiring() -> None:
    app = (ROOT / "zimzilla" / "ui" / "app.py").read_text(encoding="utf-8")
    comp = (ROOT / "zimzilla" / "ui" / "complete.py").read_text(encoding="utf-8")
    check("tui: /skills is dispatched", '"skills": lambda a:' in app)
    check("tui: /skills is completed", '"/skills"' in comp)
    check("tui: /skills has sub-argument completion", '"skills": [' in comp)
    check("tui: /skills is safe mid-turn", '"skills",\n' in app)
    check("tui: /skills is in the palette", "(\"/skills\"," in app)
    check("tui: the skills module is imported", "from .. import skills as skills_mod" in app)
    check("tui: the prompt is refreshed on a skills change",
          "self.agent.skills_note = skills_mod.note_for(" in app)


async def test_live() -> None:
    work, state, user, config = _tree()
    _install_project(work, "release-check",
                     "---\nname: release-check\ndescription: Verify a release.\n---\n\n"
                     "## Steps\n1. Run the tests.\n")
    cfg = _cfg(work, state)
    from zimzilla.ui.app import ZimZillaApp

    app = ZimZillaApp(cfg)
    async with app.run_test(size=(140, 44)) as pilot:
        app.pop_screen()
        await pilot.pause()
        names = [s.name for s in app._skills]
        check("live: the skill is discovered at launch",
              "release-check" in names, str(names))
        check("live: the menu reaches the prompt",
              "release-check" in app.agent.system_prompt())

        def clear() -> None:
            app.query_one("#transcript").clear()

        def transcript() -> str:
            return "\n".join(s.text for s in app.query_one("#transcript").lines)

        clear()
        app._handle_command("/skills")
        await pilot.pause()
        blob = transcript()
        check("live: /skills shows the sections",
              all(k in blob for k in ("PINNED", "AVAILABLE", "SEARCH PATH")),
              blob[:200])
        check("live: /skills lists the skill", "release-check" in blob)

        clear()
        app._handle_command("/skills on release-check")
        await pilot.pause()
        check("live: pinning puts the body in the prompt",
              "1. Run the tests." in app.agent.system_prompt())
        check("live: the pin is written to disk",
              (state / "skills.json").is_file()
              and "release-check" in (state / "skills.json").read_text())

        clear()
        app._handle_command("/skills inspect release-check")
        await pilot.pause()
        blob = transcript()
        check("live: inspect shows the frontmatter and body",
              "description" in blob and "Run the tests" in blob, blob[:200])

        clear()
        app._handle_command("/skills off release-check")
        await pilot.pause()
        check("live: unpinning takes the body back out",
              "1. Run the tests." not in app.agent.system_prompt())
        check("live: unpinning disables it", "release-check" in app.skills.disabled)

        clear()
        app._handle_command("/skills on nope")
        await pilot.pause()
        check("live: an unknown name is refused",
              "no skill named nope" in transcript(), transcript()[-120:])

        clear()
        app._handle_command("/skills on release-check")
        await pilot.pause()
        clear()
        app._handle_command("/skills clear")
        await pilot.pause()
        check("live: clear empties the selection",
              not app.skills.enabled and not app.skills.disabled)
        check("live: clear empties the prompt note of the pin",
              "1. Run the tests." not in app.agent.system_prompt())

        clear()
        app._handle_command("/skills nonsense-arg")
        await pilot.pause()
        check("live: an unknown argument is refused",
              "unknown /skills argument" in transcript(), transcript()[-140:])


def main() -> int:
    test_format()
    test_precedence()
    test_tool()
    test_prompt()
    test_selection()
    test_agent()
    test_wiring()
    asyncio.run(test_live())

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} passed")
    if _OLD_HOME:
        os.environ["HOME"] = _OLD_HOME
    shutil.rmtree(_HOME, ignore_errors=True)
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())

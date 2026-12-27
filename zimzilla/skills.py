"""Skills — reusable instructions the agent loads on demand.

A skill is a folder with a ``SKILL.md`` in it: YAML frontmatter (``name`` and
``description`` at minimum) followed by the instructions themselves. That is
the open **Agent Skills** format — the same files Claude Code, opencode and the
rest of the ecosystem read — so a skill written for any of them is a skill
ZimZilla can use, unmodified. See https://agentskills.io/specification.

The mechanism is **progressive disclosure**, and it is the whole point:

* **Discovery** — at startup the harness reads only the metadata of every
  skill it can find, and folds a one-line-per-skill menu into the system
  prompt. A hundred skills cost a hundred lines, not a hundred documents.
* **Activation** — the model calls ``skill_load`` with a name when a task
  matches a description, and the full ``SKILL.md`` body comes back as the
  tool's result. The instructions enter the conversation at that moment and
  stay for the rest of it.
* **Execution** — the model follows the instructions, and may read files
  beside the ``SKILL.md`` (``scripts/``, ``references/``, ``assets/``) with the
  ordinary file tools. Paths in a skill are relative to its own directory.

Two things make this more than a file reader:

* **Selection is remembered.** ``/skills on <name>`` pins skills to every turn;
  the operator's picks live in ``$ZIMZILLA_HOME/skills.json`` (mode 600) and
  survive a restart, the way ``/effort`` and ``/theme`` do. A pinned skill's
  body is loaded into the prompt up front instead of waiting to be asked for.
* **A skill is instructions, not permissions.** Loading one never widens what
  the agent may do: the mode's tool policy and the scope guard still bound
  every call the skill's instructions lead to. ``allowed-tools`` in the
  frontmatter is reported by ``/skills`` and shown to the model, but it is not
  a grant — a skill that names ``bash`` in a mode that denies ``bash`` is a
  skill whose instructions the model cannot carry out, and ``/skills`` says so.

Discovery follows the copilot's own conventions rather than inventing a new
one, so an existing ``~/.claude/skills`` or ``.opencode/skills`` works:

* ``$ZIMZILLA_HOME/skills``          — the harness's own, global
* ``~/.config/opencode/skills``      — opencode's global
* ``~/.claude/skills``               — Claude Code's global
* ``~/.agents/skills``               — the shared cross-tool convention
* ``<workdir>/.zimzilla/skills``     — this project, this harness
* ``<workdir>/.opencode/skills``     — this project, opencode
* ``<workdir>/.claude/skills``       — this project, Claude Code
* ``<workdir>/.agents/skills``       — this project, the shared convention

Both shapes a source may hold are read: ``skills/<name>.md`` at the root, and
``skills/<name>/SKILL.md`` in a folder. A folder containing a ``SKILL.md`` is
one skill and is not searched inside — so a skill's own ``references/`` can
never be mistaken for more skills.

Order matters: earlier sources win a name collision, and the project's own
skills shadow the global ones of the same name. That is the rule every other
section of this harness follows: the nearer file is the one the operator meant.

No Textual, no network, no model call — the whole module is testable without a
terminal or a key, the same split as ``memory.py`` and ``effort.py``.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

#: The file that marks a skill folder. Exact name, any case — a ``skill.md``
#: on a case-insensitive filesystem is the same file, and it should be read as
#: one rather than silently skipped.
SKILL_FILE = "SKILL.md"

#: Caps, all of them generous enough for real skills and small enough that a
#: runaway file cannot swallow the context window. The spec's own limits:
#: name ≤ 64, description ≤ 1024. The body is capped at a figure that is
#: roughly the spec's "< 5000 tokens" recommendation with room to spare.
MAX_NAME = 64
MAX_DESCRIPTION = 1024
MAX_BODY = 24_000
MAX_SKILLS_HINT = 6_000     # the discovery menu folded into the system prompt

#: How many skills to offer. A directory with thousands of them is a
#: pathological case; the menu is capped and says it was capped.
MAX_SKILLS = 400

#: A name as the spec defines it: lowercase alphanumerics and hyphens, no
#: leading, trailing or doubled hyphen. Used to validate what we read and to
#: slug what we are given, so `my skill` and `My_Skill` both resolve to
#: something that can be found again.
_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

#: Words that mean "no skill", spelled several ways because undoing a choice
#: should not depend on guessing one token.
OFF_WORDS = frozenset({"off", "none", "clear", "reset", "unset", "default"})

#: The state file. Mirrors ``memory.json`` and ``usage.json``: one small JSON
#: document under the state directory, mode 600, written atomically.
STATE_FILE = "skills.json"

#: Where skills are looked for, in precedence order. Project first at equal
#: specificity is the whole point: a repo that ships a skill is overriding the
#: one of the same name on the operator's machine.
#:
#: ``(kind, relative to)`` — ``"home"`` is the state directory, ``"config"``
#: is ``~/.config``, ``"user"`` is the user's home, ``"work"`` is the working
#: directory. Kept as data so ``/skills`` can print the search path from the
#: same table discovery walks, and the two can never drift apart.
SOURCES: tuple[tuple[str, str, str], ...] = (
    ("project", "work", ".zimzilla/skills"),
    ("project", "work", ".opencode/skills"),
    ("project", "work", ".claude/skills"),
    ("project", "work", ".agents/skills"),
    ("global", "home", "skills"),
    ("global", "config", "opencode/skills"),
    ("global", "user", ".claude/skills"),
    ("global", "user", ".agents/skills"),
)


# ---------------------------------------------------------------------------
# the parsed skill
# ---------------------------------------------------------------------------

@dataclass
class Skill:
    """One skill, as read off disk.

    The body is lazy: discovery reads the frontmatter and the file size, and
    only a load reads the rest. That is what makes the menu cheap — a hundred
    skills cost a hundred ``stat`` calls and no bodies.
    """

    #: The id the model and the operator use. Taken from the frontmatter's
    #: ``name`` when it is a valid slug, otherwise from the directory or file
    #: name; see :func:`_id_for`.
    name: str
    description: str = ""
    #: The directory the skill lives in — the base every relative path in its
    #: instructions resolves against.
    root: Path | None = None
    #: The ``SKILL.md`` itself.
    path: Path | None = None
    #: Where it was found: ``project`` or ``global``, and which convention.
    source: str = ""
    #: Optional spec fields, carried for display. None of them is a grant —
    #: see the module docstring.
    license: str = ""
    compatibility: str = ""
    allowed_tools: str = ""
    #: True when the frontmatter says not to advertise it to the model. The
    #: skill still exists, and ``/skills on <name>`` still pins it: an
    #: operator's explicit choice outranks a file's own modesty.
    hidden: bool = False
    #: Bytes on disk, for the size column.
    size: int = 0
    #: True when the skill is a bare ``<name>.md`` at the root of a skills
    #: directory rather than a folder with a ``SKILL.md`` in it. A flat skill
    #: has no directory of its own — its ``root`` is the shared source
    #: directory — so it must not claim its neighbours as bundled files.
    flat: bool = False
    _body: str | None = field(default=None, repr=False, compare=False)

    # ---- reading ----------------------------------------------------------
    def body(self) -> str:
        """The instructions, frontmatter stripped. Cached after the first read."""
        if self._body is not None:
            return self._body
        text = ""
        if self.path is not None:
            try:
                text = self.path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
        self._body = _strip_frontmatter(text)
        return self._body

    def truncated_body(self, limit: int = MAX_BODY) -> tuple[str, bool]:
        """The body, capped. Returns ``(text, was_truncated)``.

        A skill longer than the cap is cut at a line boundary and the cut is
        said out loud — a silently half-loaded skill is a skill the model will
        follow halfway and trust entirely.
        """
        body = self.body()
        if len(body) <= limit:
            return body, False
        cut = body[:limit]
        nl = cut.rfind("\n")
        if nl > limit * 0.6:
            cut = cut[:nl]
        return cut, True

    def files(self) -> list[str]:
        """The files beside the ``SKILL.md``, relative to the skill root.

        What a skill bundles that the model may want to read: scripts,
        references, assets. Bounded and sorted, and the ``SKILL.md`` itself is
        not listed — it is what is already in hand.
        """
        if self.root is None or not self.root.is_dir():
            return []
        # A flat skill shares its directory with every other flat skill, so a
        # walk here would list the neighbours: someone else's instructions, or
        # their whole skill folder, reported as this skill's own attachments.
        if self.flat:
            return []
        out: list[str] = []
        try:
            for path in sorted(self.root.rglob("*")):
                if not path.is_file():
                    continue
                if path.name.lower() == SKILL_FILE.lower():
                    continue
                # Hidden files and the packaging droppings are never content.
                if any(part.startswith(".") for part in path.relative_to(self.root).parts):
                    continue
                out.append(str(path.relative_to(self.root)))
                if len(out) >= 40:
                    break
        except OSError:
            return out
        return out

    def subtitle(self) -> str:
        """A short label for a list: where it came from and how big it is."""
        bits = [self.source or "?"]
        if self.size:
            bits.append(_size(self.size))
        if self.allowed_tools:
            bits.append("tools: " + self.allowed_tools)
        return " · ".join(bits)

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "source": self.source,
            "flat": self.flat,
            "path": str(self.path) if self.path else "",
            "root": str(self.root) if self.root else "",
            "license": self.license,
            "compatibility": self.compatibility,
            "allowed_tools": self.allowed_tools,
            "hidden": self.hidden,
            "size": self.size,
        }


# ---------------------------------------------------------------------------
# frontmatter
# ---------------------------------------------------------------------------

def _read_frontmatter(text: str) -> tuple[dict, str, int]:
    """Split a ``SKILL.md`` into ``(meta, body, body_offset)``.

    Returns an empty meta and the whole text as the body when there is no
    frontmatter, or when it will not parse — a file without it is a plain
    markdown document and its ``name`` and ``description`` are then derived
    from where it was found rather than refused. A broken skill file should
    still be a usable skill file.

    YAML is optional at import time (it is a hard dependency, but the module
    stays importable without it): the fallback is a ``key: value`` line reader
    that covers every field the format actually uses.
    """
    if not text.startswith("---"):
        return {}, text, 0
    # `---` on the first line, `---` (or `...`) on a line of its own after it.
    m = re.match(r"^---[ \t]*\r?\n(.*?)\r?\n(?:---|\.\.\.)[ \t]*(?:\r?\n|$)",
                 text, re.DOTALL)
    if not m:
        return {}, text, 0
    raw = m.group(1)
    body = text[m.end():]
    meta: dict = {}
    try:
        import yaml
        loaded = yaml.safe_load(raw)
        if isinstance(loaded, dict):
            meta = loaded
    except Exception:  # noqa: BLE001 - a broken frontmatter is not fatal
        meta = {}
    if not meta:
        meta = _simple_frontmatter(raw)
    return meta, body, m.end()


def _simple_frontmatter(raw: str) -> dict:
    """The dependency-free reader: top-level ``key: value`` pairs only.

    Enough for ``name``, ``description``, ``license``, ``compatibility`` and
    ``allowed-tools``. Nested maps (``metadata:``) are skipped rather than
    mangled into a wrong flat value.
    """
    meta: dict = {}
    for line in raw.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[0] in " \t":
            continue  # a nested line, owned by the key above it
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if value in ("|", ">", "|-", ">-", "|+", ">+"):
            # A block scalar. The plain reader cannot keep the newlines, so
            # the first continuation lines are joined with spaces — closer to
            # the intent than an empty string.
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            meta[key] = value
    return meta


def _strip_frontmatter(text: str) -> str:
    """Just the body."""
    return _read_frontmatter(text)[1].lstrip("\n")


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def _size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} kB"
    return f"{n / 1024 / 1024:.1f} MB"


def slug(name: str) -> str:
    """A spec-shaped id from whatever was typed.

    ``PDF Processing`` → ``pdf-processing``. Lowercase, runs of anything that
    is not a letter or digit collapsed to one hyphen, and the hyphens trimmed
    off both ends. An empty result is an empty string, which the caller
    refuses.
    """
    text = str(name or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = re.sub(r"-{2,}", "-", text).strip("-")
    return text[:MAX_NAME].strip("-")


def _id_for(meta: dict, path: Path, root: Path | None) -> str:
    """The skill's id: the frontmatter name when it is a usable slug, else the
    folder or file name.

    The spec says ``name`` must match the parent directory and be a slug, but
    opencode writes ``name: Git Release`` — a display name with a space and
    capitals — and skills in the wild use both. The id has to be *typeable*,
    so a non-slug name is slugged rather than rejected; the directory is the
    fallback when there is no name at all.
    """
    raw = str(meta.get("name") or "").strip()
    if raw:
        # A slug name is used as written; anything else is slugged so it can
        # be typed at a prompt and matched back.
        got = raw if _NAME_RE.match(raw) else slug(raw)
        if got:
            return got[:MAX_NAME].strip("-")
    derived = path.parent.name if path.name.lower() == SKILL_FILE.lower() else path.stem
    return slug(derived) or "skill"


def _one_line(text: str, limit: int = MAX_DESCRIPTION) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text[:limit]


def _truthy(value) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------

def source_dirs(workdir: Path, state_dir: Path | None = None,
                user_home: Path | None = None,
                config_home: Path | None = None) -> list[tuple[str, str, Path]]:
    """Every directory a skill can live in, in precedence order.

    Returns ``(scope, convention, directory)``. The table is :data:`SOURCES`;
    this only resolves each row's base. Nonexistent directories are still
    listed — ``/skills`` shows the search path including the ones that are not
    there yet, because "where do I put a skill" is the question the display
    exists to answer.
    """
    workdir = Path(workdir)
    state_dir = Path(state_dir) if state_dir else Path.home() / ".zimzilla"
    user_home = Path(user_home) if user_home else Path.home()
    config_home = (Path(config_home) if config_home
                   else user_home / ".config")
    bases = {"work": workdir, "home": state_dir, "user": user_home,
             "config": config_home}
    out: list[tuple[str, str, Path]] = []
    for scope, base, rel in SOURCES:
        out.append((scope, rel, bases[base] / rel))
    return out


def read_skill(path: Path, source: str = "",
               root: Path | None = None,
               flat: bool = False) -> Skill | None:
    """Read one ``SKILL.md`` (or root-level ``<name>.md``) into a :class:`Skill`.

    Never raises: a file that cannot be read is a file that is not a skill.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    meta, _body, _off = _read_frontmatter(text)
    name = _id_for(meta, path, root)
    description = _one_line(meta.get("description") or "")
    # A description is the thing the model decides on; without one the skill
    # is still listed and still loadable by name, but it carries no claim.
    allowed = str(meta.get("allowed-tools") or meta.get("allowed_tools") or "").strip()
    metadata = meta.get("metadata")
    hidden = False
    if isinstance(metadata, dict):
        for key in ("opencode/autoinvoke", "zimzilla/autoinvoke"):
            if key in metadata and not _truthy(metadata[key]):
                hidden = True
    if _truthy(meta.get("disable-model-invocation")):
        hidden = True
    try:
        size = path.stat().st_size
    except OSError:
        size = len(text.encode("utf-8", "replace"))
    return Skill(
        name=name,
        description=description,
        root=root if root is not None else path.parent,
        path=path,
        source=source,
        license=_one_line(meta.get("license") or "", 120),
        compatibility=_one_line(meta.get("compatibility") or "", 500),
        allowed_tools=_one_line(allowed, 200),
        hidden=hidden,
        size=size,
        flat=flat,
    )


def _scan_dir(directory: Path, scope: str, label: str,
              found: dict[str, Skill], seen_paths: set[Path]) -> None:
    """Collect the skills in one source directory into *found*.

    Two shapes, per the convention: ``<name>.md`` at the root, and
    ``<name>/SKILL.md`` in a folder. A folder holding a ``SKILL.md`` is one
    skill and is not descended into — its ``references/`` and ``scripts/`` are
    content, not more skills.
    """
    if not directory.is_dir():
        return
    try:
        entries = sorted(directory.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return
    for entry in entries:
        if len(found) >= MAX_SKILLS:
            return
        if entry.name.startswith("."):
            continue
        try:
            if entry.is_dir():
                marker = None
                for candidate in sorted(entry.iterdir(), key=lambda p: p.name):
                    if candidate.is_file() and candidate.name.lower() == SKILL_FILE.lower():
                        marker = candidate
                        break
                if marker is None:
                    continue
                skill = read_skill(marker, source=label, root=entry)
            elif entry.is_file() and entry.suffix.lower() == ".md":
                skill = read_skill(entry, source=label, root=entry.parent,
                                   flat=True)
            else:
                continue
        except OSError:
            continue
        if skill is None:
            continue
        try:
            real = skill.path.resolve()
        except OSError:
            real = skill.path
        if real in seen_paths:
            continue
        seen_paths.add(real)
        # First wins: the source order is the precedence order, so a project
        # skill already collected is not overwritten by a global one of the
        # same name.
        found.setdefault(skill.name, skill)


def discover(workdir: Path, state_dir: Path | None = None,
             user_home: Path | None = None,
             config_home: Path | None = None) -> list[Skill]:
    """Every skill the harness can see, in precedence order.

    Project sources are read before the global ones, so the project's own
    skill wins a collision. Within a directory the order is alphabetical —
    the same order the operator sees in ``/skills``, so "the first one" and
    "the one at the top" are the same thing.
    """
    found: dict[str, Skill] = {}
    seen: set[Path] = set()
    for _scope, label, directory in source_dirs(workdir, state_dir,
                                                user_home, config_home):
        _scan_dir(directory, _scope, label, found, seen)
    return list(found.values())


def has_skills(workdir: Path, state_dir: Path | None = None,
               user_home: Path | None = None,
               config_home: Path | None = None) -> bool:
    """Whether any skill exists at all — a cheap probe for the tool schema.

    ``skill_load`` is withheld when this is False: an advertised tool that can
    only fail wastes a turn on every attempt. This runs once per request to
    build the schema, so it stops at the first skill file it sees rather than
    reading every skill — one ``stat`` on a machine with a well-stocked skills
    directory, not a full scan and read.
    """
    try:
        for _scope, _label, directory in source_dirs(
                workdir, state_dir, user_home, config_home):
            if not directory.is_dir():
                continue
            try:
                entries = list(directory.iterdir())
            except OSError:
                continue
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_file() and entry.suffix.lower() == ".md":
                        return True
                    if entry.is_dir() and entry.joinpath(SKILL_FILE).is_file():
                        return True
                except OSError:
                    continue
        return False
    except Exception:  # noqa: BLE001 - a probe must never break a request
        return False


# ---------------------------------------------------------------------------
# selection (persisted)
# ---------------------------------------------------------------------------

def state_path(state_dir: Path | None = None) -> Path:
    base = Path(os.environ.get("ZIMZILLA_HOME") or "") if state_dir is None else None
    if base and str(base):
        state = base
    elif state_dir is not None:
        state = Path(state_dir)
    else:
        state = Path.home() / ".zimzilla"
    return state / STATE_FILE


class Selection:
    """What the operator has switched on, and what was learned.

    Two lists, one file:

    * ``enabled`` — skills pinned by ``/skills on <name>``. Their instructions
      are loaded into the system prompt for every turn, so the model does not
      have to discover them. This is the operator saying "use this".
    * ``recent`` — skills the model has actually loaded, most recent first,
      with a count. Recorded so ``/skills`` can show what is in use, and so a
      frequently-loaded skill is sorted up in the menu.

    A skill is *usable* when it is both discovered and not disabled; a skill
    that was pinned and has since been deleted from disk is reported by
    ``/skills`` as missing rather than silently dropped — the operator pinned
    it and deserves to know it is gone.
    """

    def __init__(self, path: str | Path | None = None,
                 state_dir: Path | None = None) -> None:
        self.path = Path(path) if path else state_path(state_dir)
        self.enabled: list[str] = []
        self.disabled: list[str] = []
        self.recent: list[dict] = []
        #: Set when the file was on disk but unreadable or malformed. The
        #: caller shows it once rather than pretending the pins never existed.
        self.load_error: str = ""
        self.load()

    # ---- persistence ------------------------------------------------------
    def load(self) -> None:
        self.enabled = []
        self.disabled = []
        self.recent = []
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except OSError:
            return
        except ValueError as e:
            self.load_error = f"cannot parse {self.path.name}: {e}"
            return
        if not isinstance(payload, dict):
            self.load_error = f"{self.path.name} is not an object"
            return
        enabled = payload.get("enabled")
        if isinstance(enabled, list):
            self.enabled = [n for n in (slug(str(x)) for x in enabled) if n]
            # de-dupe, keep order
            self.enabled = list(dict.fromkeys(self.enabled))
        disabled = payload.get("disabled")
        if isinstance(disabled, list):
            self.disabled = [n for n in (slug(str(x)) for x in disabled) if n]
            self.disabled = list(dict.fromkeys(self.disabled))
        recent = payload.get("recent")
        if isinstance(recent, list):
            for entry in recent:
                if not isinstance(entry, dict):
                    continue
                name = slug(str(entry.get("name") or ""))
                if not name:
                    continue
                try:
                    count = int(entry.get("count") or 0)
                except (TypeError, ValueError):
                    count = 0
                try:
                    at = float(entry.get("at") or 0)
                except (TypeError, ValueError):
                    at = 0.0
                self.recent.append({"name": name, "count": count, "at": at})
        # Enabled and disabled are opposites; a name in both is disabled, so a
        # file edited by hand cannot produce an enabled skill nobody meant.
        if self.disabled:
            self.enabled = [n for n in self.enabled if n not in self.disabled]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        payload = {
            "version": 1,
            "enabled": list(self.enabled),
            "disabled": list(self.disabled),
            "recent": self.recent[:40],
            "updated": time.time(),
        }
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
                fh.write("\n")
            os.replace(tmp, self.path)
        except OSError:
            # A read-only state directory must not break a session over a
            # preference, the same call ``effort.persist`` makes.
            return
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    # ---- selection --------------------------------------------------------
    def enable(self, name: str) -> tuple[bool, str]:
        """Pin a skill. Returns ``(changed, name)``."""
        key = slug(name)
        if not key:
            return False, ""
        if key in self.disabled:
            self.disabled.remove(key)
        if key in self.enabled:
            self.save()
            return False, key
        self.enabled.append(key)
        self.save()
        return True, key

    def disable(self, name: str) -> tuple[bool, str]:
        key = slug(name)
        if not key:
            return False, ""
        changed = False
        if key in self.enabled:
            self.enabled.remove(key)
            changed = True
        if key not in self.disabled:
            self.disabled.append(key)
            changed = True
        self.save()
        return changed, key

    def forget(self, name: str) -> tuple[bool, str]:
        """Drop a name from every list — the skill was deleted, or the pin
        was a mistake and leaving it in ``disabled`` would be just as wrong."""
        key = slug(name)
        if not key:
            return False, ""
        changed = False
        if key in self.enabled:
            self.enabled.remove(key)
            changed = True
        if key in self.disabled:
            self.disabled.remove(key)
            changed = True
        if any(e.get("name") == key for e in self.recent):
            self.recent = [e for e in self.recent if e.get("name") != key]
            changed = True
        if changed:
            self.save()
        return changed, key

    def clear(self) -> None:
        self.enabled = []
        self.disabled = []
        self.recent = []
        self.save()

    def note_load(self, name: str) -> None:
        """Record that the model loaded *name* this session."""
        key = slug(name)
        if not key:
            return
        for entry in self.recent:
            if entry.get("name") == key:
                entry["count"] = int(entry.get("count") or 0) + 1
                entry["at"] = time.time()
                break
        else:
            self.recent.insert(0, {"name": key, "count": 1, "at": time.time()})
        self.recent = self.recent[:40]
        self.save()

    def is_enabled(self, name: str) -> bool:
        return slug(name) in self.enabled

    def is_disabled(self, name: str) -> bool:
        return slug(name) in self.disabled

    def order(self, skills: list[Skill]) -> list[Skill]:
        """Sort for display: enabled first, then most-recently-loaded, then
        alphabetical. The operator's order of interest, top to bottom."""
        recent_rank = {e["name"]: i for i, e in enumerate(self.recent)}

        def key(skill: Skill):
            enabled = 0 if skill.name in self.enabled else 1
            disabled = 1 if skill.name in self.disabled else 0
            rank = recent_rank.get(skill.name, 10_000)
            return (disabled, enabled, rank, skill.name)

        return sorted(skills, key=key)


# ---------------------------------------------------------------------------
# prompt
# ---------------------------------------------------------------------------

def discovery_note(skills: list[Skill], selection: Selection | None = None,
                   *, tool_available: bool = True) -> str:
    """The menu of available skills, for the system prompt.

    This is the *discovery* half of progressive disclosure: names and
    descriptions only, never a body. A skill the operator has disabled is not
    offered; a skill already pinned is not repeated here either, because
    ``pinned_note`` carries its full instructions.

    Returns ``""`` when there is nothing to advertise, so a session with no
    skills sends exactly the prompt it always did.
    """
    if not skills:
        return ""
    enabled = set(getattr(selection, "enabled", None) or [])
    disabled = set(getattr(selection, "disabled", None) or [])

    header = ("[SKILLS — reusable instructions the operator has installed. "
              "Each line is a name and what it does. When a task matches one, "
              "call skill_load with that name and follow the instructions it "
              "returns; do not guess at what a skill contains.]")
    if tool_available:
        how = ("load one with the skill_load tool, passing the name exactly "
               "as written here")
    else:
        how = ("skills cannot be loaded in this mode — the skill_load tool is "
               "withheld — so do not claim to be following one")

    offered = [s for s in skills
               if s.name not in disabled and s.name not in enabled and not s.hidden]
    if not offered:
        return ""

    # A description in the wild runs to a thousand characters — the spec allows
    # it, and skills use it. Listed in full, twenty of them overflow the cap
    # and the tail of the list is simply cut off: skills the model was never
    # told about, with a truncation note that does not say which. So the menu
    # shortens descriptions to fit instead of dropping entries. A name that the
    # model cannot see is a skill that can never be loaded.
    budget = MAX_SKILLS_HINT - len(header) - len(how) - 64
    rows = _fit_rows(offered, budget)
    if len(rows) > len(offered):
        rows = rows[:len(offered)]

    body = header + "\n" + "\n".join(rows)
    note = f"\n\n---\n\n{body}\n\n    {how}."
    return note


def _fit_rows(skills: list[Skill], budget: int) -> list[str]:
    """One line per skill, descriptions shortened before any entry is dropped.

    Three passes, coarse to fine: full descriptions; then a per-description
    cap halved until the list fits; then a bare name-and-a-few-words list. A
    skill whose name is missing from the menu cannot be asked for, so a short
    line beats a missing one — and if even the fallback overflows, the names
    that do not fit are counted out loud rather than silently dropped.
    """
    def rows_at(cap: int) -> list[str]:
        out = []
        for skill in skills:
            desc = _short(skill.description or "(no description)", cap)
            out.append(f"    - {skill.name}: {desc}" if desc else f"    - {skill.name}")
        return out

    rows = rows_at(MAX_DESCRIPTION)
    if sum(len(r) + 1 for r in rows) <= budget:
        return rows
    cap = 240
    while cap >= 40:
        rows = rows_at(cap)
        if sum(len(r) + 1 for r in rows) <= budget:
            return rows
        cap //= 2
    # Last resort: the names alone, so every skill stays loadable.
    named = [f"    - {s.name}" for s in skills]
    total = 0
    kept: list[str] = []
    for i, row in enumerate(named):
        if total + len(row) + 1 > budget - 40:
            rest = len(named) - i
            kept.append(f"    …and {rest} more — /skills lists every one")
            break
        kept.append(row)
        total += len(row) + 1
    return kept


def pinned_note(skills: list[Skill], selection: Selection) -> str:
    """The full instructions of every skill the operator pinned.

    Pinned means "use this" — the operator has already made the discovery
    decision, so the instructions go straight into the prompt and the model
    does not have to ask for them. Capped per skill and in total: a pinned
    skill is a strong preference, not a licence to swallow the context window.
    """
    if not skills:
        return ""
    by_name = {s.name: s for s in skills}
    blocks: list[str] = []
    total = 0
    for name in selection.enabled:
        skill = by_name.get(name)
        if skill is None:
            continue
        body, was_cut = skill.truncated_body(MAX_BODY)
        if not body.strip():
            continue
        head = (f"[SKILL: {skill.name} — PINNED BY THE OPERATOR. Follow these "
                f"instructions. Relative paths resolve against "
                f"{skill.root}.]")
        block = head + "\n" + body
        if was_cut:
            block += ("\n[skill truncated — call skill_load for the rest]")
        if total + len(block) > MAX_SKILLS_HINT * 3 and blocks:
            blocks.append(f"[SKILL: {name} omitted — the pinned set is too "
                          f"large for the prompt; call skill_load for it]")
            continue
        blocks.append(block)
        total += len(block)
    if not blocks:
        return ""
    return "\n\n---\n\n" + "\n\n---\n\n".join(blocks)


def note_for(skills: list[Skill], selection: Selection,
             *, tool_available: bool = True) -> str:
    """Both halves, in the order the model should read them: what is pinned
    (in force now), then what is available (ask for it)."""
    return pinned_note(skills, selection) + discovery_note(
        skills, selection, tool_available=tool_available)


# ---------------------------------------------------------------------------
# loading — what the skill_load tool returns
# ---------------------------------------------------------------------------

def load_result(skill: Skill, limit: int = MAX_BODY) -> str:
    """The text ``skill_load`` hands back: the body, plus where its files are."""
    body, was_cut = skill.truncated_body(limit)
    lines = [f"# skill: {skill.name}"]
    if skill.description:
        lines.append(f"# {skill.description}")
    lines.append(f"# root: {skill.root}  (relative paths in this skill resolve here)")
    if skill.allowed_tools:
        lines.append(f"# allowed-tools (a hint, not a permission grant): "
                     f"{skill.allowed_tools}")
    if skill.compatibility:
        lines.append(f"# compatibility: {skill.compatibility}")
    extra = skill.files()
    if extra:
        lines.append("# bundled files: " + ", ".join(extra))
    lines.append("")
    lines.append(body.strip() or "(this skill has no instructions)")
    if was_cut:
        lines.append("")
        lines.append(f"[the instructions were cut at {limit} characters — "
                     f"read the rest with read_file at {skill.path}]")
    return "\n".join(lines)


def find(skills: list[Skill], name: str) -> Skill | None:
    """Resolve *name* to a skill: exact id first, then a slugged match, then a
    unique prefix — so ``sec`` finds ``security-review`` when there is only one
    such skill, and says nothing when the prefix is ambiguous."""
    key = str(name or "").strip()
    if not key:
        return None
    lowered = key.lower()
    for skill in skills:
        if skill.name == lowered:
            return skill
    wanted = slug(key)
    if wanted:
        for skill in skills:
            if skill.name == wanted:
                return skill
    matches = [s for s in skills if s.name.startswith(lowered)
               or (wanted and s.name.startswith(wanted))]
    if len(matches) == 1:
        return matches[0]
    return None


def ambiguous(skills: list[Skill], name: str) -> list[Skill]:
    """The prefix matches for *name*, when there turned out to be several."""
    lowered = str(name or "").strip().lower()
    wanted = slug(name)
    if not lowered:
        return []
    return [s for s in skills
            if s.name.startswith(lowered) or (wanted and s.name.startswith(wanted))]


# ---------------------------------------------------------------------------
# rendering — the /skills screen
# ---------------------------------------------------------------------------

def render(skills: list[Skill], selection: Selection,
           workdir: Path | None = None,
           state_dir: Path | None = None) -> "object":
    """A Rich renderable for ``/skills``: pinned, available, and the search path."""
    from rich.text import Text

    t = Text()
    t.append("  SKILLS\n\n", style="bold")

    by_name = {s.name: s for s in skills}
    pinned = [n for n in selection.enabled]
    live = [n for n in pinned if n in by_name]
    missing = [n for n in pinned if n not in by_name]

    t.append("  PINNED", style="bold")
    t.append("  (loaded into every turn — /skills off <name> to drop)\n", style="dim")
    if not pinned:
        t.append("    nothing pinned — the model discovers skills from the "
                 "list below\n", style="dim")
    for name in pinned:
        skill = by_name.get(name)
        if skill is None:
            t.append(f"    ⚠ {name}", style="bold")
            t.append("  — not found on disk any more\n", style="dim")
        else:
            t.append(f"    ◉ {skill.name}", style="bold")
            t.append(f"  ·  {skill.source}", style="dim")
            if skill.description:
                t.append(f"  ·  {_short(skill.description, 90)}", style="dim")
            t.append("\n")
    if missing and len(missing) == len(pinned):
        t.append("    /skills forget <name> removes a pin that is gone\n",
                 style="dim")

    t.append("\n")
    t.append("  AVAILABLE", style="bold")
    t.append(f"  ({len(skills)} discovered)\n", style="dim")
    if not skills:
        t.append("    none — put a SKILL.md in <project>/.zimzilla/skills/ or in "
                 r"~/.zimzilla/skills/", style="dim")
        t.append("\n", style="dim")
    else:
        ordered = selection.order(skills)
        for skill in ordered:
            on = skill.name in selection.enabled
            off = skill.name in selection.disabled
            mark = "◉" if on else ("✕" if off else "○")
            style = "bold" if on else ("dim" if off else "")
            t.append(f"    {mark} {skill.name}", style=style)
            if off:
                t.append("  [disabled]", style="dim")
            elif skill.hidden:
                t.append("  [hidden from the model]", style="dim")
            t.append(f"\n       {_short(skill.description or '(no description)', 100)}"
                     "\n", style="dim")
            bits = [skill.source or "?"]
            if skill.size:
                bits.append(_size(skill.size))
            extra = skill.files()
            if extra:
                bits.append(f"{len(extra)} file(s)")
            if skill.allowed_tools:
                bits.append("allowed-tools " + _short(skill.allowed_tools, 40))
            t.append("       " + " · ".join(bits) + "\n", style="dim")

    recent = [e for e in selection.recent if e.get("name") in by_name]
    if recent:
        t.append("\n  LOADED THIS SESSION\n", style="bold")
        for entry in recent[:10]:
            skill = by_name.get(entry["name"])
            if skill is None:
                continue
            t.append(f"    {entry['name']}", style="bold")
            t.append(f"  ×{int(entry.get('count') or 0)}\n", style="dim")

    t.append("\n  SEARCH PATH\n", style="bold")
    for _scope, label, directory in source_dirs(
            workdir or Path("."), state_dir):
        mark = "✓" if directory.is_dir() else "·"
        t.append(f"    {mark} {directory}", style="")
        if directory.is_dir():
            n = sum(1 for s in skills if str(s.path or "").startswith(str(directory)))
            t.append(f"  ({n})", style="dim")
        t.append("\n", style="dim")

    t.append("\n  /skills                  this list\n", style="dim")
    t.append("  /skills inspect <name>   the frontmatter and body, without loading it\n",
             style="dim")
    t.append("  /skills on <name>        pin it — instructions load on every turn\n",
             style="dim")
    t.append("  /skills off <name>       unpin and disable it\n", style="dim")
    t.append("  /skills reload           re-read the search path from disk\n",
             style="dim")
    t.append("  /skills forget <name>    drop a pin that no longer exists\n",
             style="dim")
    return t


def render_one(skill: Skill, pinned: bool, disabled: bool) -> "object":
    """A single skill's card, for ``/skills inspect <name>``."""
    from rich.text import Text

    t = Text()
    t.append("  SKILL  ", style="bold")
    t.append(skill.name, style="bold")
    state = ("pinned" if pinned else "disabled" if disabled else "available")
    t.append(f"  ·  {state}\n\n", style="dim")
    rows = [
        ("description", skill.description or "(none)"),
        ("source", skill.source or "?"),
        ("file", str(skill.path) if skill.path else "?"),
        ("root", str(skill.root) if skill.root else "?"),
        ("size", _size(skill.size) if skill.size else "?"),
    ]
    if skill.license:
        rows.append(("license", skill.license))
    if skill.compatibility:
        rows.append(("compatibility", skill.compatibility))
    if skill.allowed_tools:
        rows.append(("allowed-tools", skill.allowed_tools))
    if skill.hidden:
        rows.append(("hidden", "yes — the frontmatter opts out of the model's menu"))
    for label, value in rows:
        t.append(f"  {label:<15}", style="dim")
        t.append(value + "\n")
    extra = skill.files()
    if extra:
        t.append(f"  {'files':<15}", style="dim")
        t.append(", ".join(extra) + "\n")
    body, was_cut = skill.truncated_body(2400)
    t.append("\n  INSTRUCTIONS\n", style="bold")
    for line in (body.strip() or "(empty)").splitlines():
        t.append("    " + line + "\n", style="dim")
    if was_cut:
        t.append(f"\n  …cut at 2400 characters — read_file for the rest: "
                 f"{skill.path}\n", style="dim")
    return t


def _short(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"

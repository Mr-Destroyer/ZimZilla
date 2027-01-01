"""Reading the campaign store for the web front-end's hunt console.

``/bug-hunt`` writes everything it learns to ``<state_dir>/hunts/<scope>/``:
one directory per scope, reused, holding ``recon-<stamp>.md``, one
``wave-<n>/`` per wave with its ``plan.md`` and its ``findings/``, and the
occasional ``summary-<stamp>.md``. That layout is the engine's and this module
does not change it — it only reads it back, in the shape the console's report
panel paints.

**Why a module of its own.** ``hunt.load_run`` rebuilds a ``HuntRun`` for the
*engine*: it wants the digest, the wave history and the findings as dataclasses
so a planner or a summary prompt can be built from them. The console wants
something different — every campaign on disk at a glance, and one campaign's
waves with their rosters and their findings grouped by wave, as plain JSON. Two
readers, two shapes; putting the second one in ``harness.py`` would bury it in a
file that is already the largest in the package.

**Nothing here is expensive enough to need a cache, and nothing here is allowed
to raise.** A campaign directory is operator data: a half-written file, a
hand-edited plan, a finding with no frontmatter. Every read is guarded, because
a report panel that 500s on one malformed file hides the other forty findings
that are perfectly fine.
"""

from __future__ import annotations

from pathlib import Path

from .. import hunt as hunt_mod

#: The severity ladder, worst first. The same order ``hunt.SEVERITY_ORDER``
#: uses, spelled out here so the JSON carries a stable list the client can
#: iterate without importing the engine's constants.
SEVERITIES = ("critical", "high", "medium", "low", "info")

#: How much of a wave's planner summary the report panel carries. A summary is
#: a paragraph; a campaign with 278 waves would otherwise ship a megabyte of
#: prose the panel shows three lines of.
SUMMARY_MAX = 700


def _severity_of(path: Path) -> str:
    """The severity a finding file is named for.

    ``write_report`` names a finding ``<severity>-<slug>.md``, so the prefix
    before the first dash is the severity — no file read needed to count a
    campaign's findings by rung. Anything unrecognised counts as ``info``, which
    is the same bucket ``normalise_severity`` puts an unlabelled finding in.
    """
    head = path.name.split("-", 1)[0].strip().lower()
    return head if head in SEVERITIES else "info"


def _newest(directory: Path) -> float:
    """The mtime of the most recently written file under *directory*.

    The directory's own mtime is not usable: writing a file into a directory
    does not touch it, and the boot migration moving files *into* one bumps it
    to now. The artefacts' mtimes survive the move, so they are what orders the
    campaign list — the same reasoning as ``tools._campaign_dirs``.
    """
    latest = 0.0
    for path in directory.rglob("*"):
        if not path.is_file():
            continue
        try:
            latest = max(latest, path.stat().st_mtime)
        except OSError:
            continue
    return latest


def _target_of(directory: Path) -> str:
    """What the operator typed as the target, or the directory's own name.

    The directory name is the *scope* — a slug — while the frontmatter holds
    the target as it was given (``*.robi.com.bd``, ``https://x/login``). The
    report panel shows the target, because that is what the operator
    recognises.
    """
    for path in sorted(directory.glob("recon-*.md"), reverse=True):
        try:
            meta = hunt_mod._read_frontmatter(
                path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if meta.get("target"):
            return meta["target"]
    for path in hunt_mod._finding_files(directory):
        try:
            meta = hunt_mod._read_frontmatter(
                path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if meta.get("target"):
            return meta["target"]
    return directory.name


def _roster(text: str) -> list[str]:
    """The agent names a plan's ``## Roster`` section lists.

    ``write_plan`` writes one ``### <name>`` per worker under that heading, so
    the names are recoverable without re-parsing the whole brief. This is what
    lets the console draw a finished wave's web: the roster is the only record
    of which ten agents went out.
    """
    names: list[str] = []
    in_roster = False
    for line in text.splitlines():
        if line.startswith("## "):
            in_roster = line.strip().lower() == "## roster"
            continue
        if in_roster and line.startswith("### "):
            name = line[4:].strip()
            if name:
                names.append(name)
    return names


def _counts(findings: list[dict]) -> dict[str, int]:
    out = {s: 0 for s in SEVERITIES}
    for f in findings:
        sev = str(f.get("severity") or "info").lower()
        out[sev if sev in out else "info"] += 1
    return out


def campaigns(state_dir) -> list[dict]:
    """Every campaign on disk, newest first.

    One row per scope directory: what it is called, what it was aimed at, how
    many waves and findings it holds and how they split across the severity
    ladder. Counts come off the filenames, so listing a campaign with 278 waves
    and 31 findings reads one directory and no file bodies.
    """
    root = Path(state_dir) / "hunts"
    if not root.is_dir():
        return []
    out: list[dict] = []
    for directory in root.iterdir():
        if not directory.is_dir():
            continue
        try:
            waves = hunt_mod.wave_dirs(directory)
            files = hunt_mod._finding_files(directory)
        except OSError:
            continue
        counts = {s: 0 for s in SEVERITIES}
        for path in files:
            counts[_severity_of(path)] += 1
        out.append({
            "scope": directory.name,
            "target": _target_of(directory),
            "directory": str(directory),
            "waves": len(waves),
            "findings": len(files),
            "counts": counts,
            "updated": _newest(directory),
            "has_recon": bool(list(directory.glob("recon-*.md"))),
        })
    out.sort(key=lambda c: c["updated"], reverse=True)
    return out


def campaign(state_dir, scope: str) -> dict | None:
    """One campaign in full: its recon, its waves and its findings.

    The waves carry their roster and their planner summary, and the findings
    are grouped under the wave that produced them — which is the shape the
    report panel reads top to bottom: what the wave aimed at, then what it
    found. Findings whose wave has no directory (a legacy campaign reorganised
    from the flat layout) still get a wave row of their own rather than being
    dropped.
    """
    root = Path(state_dir) / "hunts"
    if not scope or Path(scope).name != scope or scope in (".", ".."):
        return None
    directory = root / scope
    if not directory.is_dir():
        return None

    run = hunt_mod.load_run(directory)
    findings: list[dict] = []
    if run is not None:
        for f in run.ranked():
            row = hunt_mod._finding_dict(f)
            row["carried"] = bool(f.carried)
            findings.append(row)

    by_wave: dict[int, list[dict]] = {}
    for f in findings:
        try:
            number = int(f.get("wave") or 0)
        except (TypeError, ValueError):
            number = 0
        by_wave.setdefault(number, []).append(f)

    waves: list[dict] = []
    for number, wdir in hunt_mod.wave_dirs(directory):
        plans = sorted(wdir.glob("plan*.md"))
        plan = plans[-1] if plans else None
        summary = ""
        roster: list[str] = []
        agents = 0
        fell_back = False
        stamp = ""
        if plan is not None:
            try:
                text = plan.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            if text:
                meta = hunt_mod._read_frontmatter(text)
                summary = hunt_mod._plan_summary(text)
                roster = _roster(text)
                agents = hunt_mod._as_int(meta.get("agents"), len(roster))
                fell_back = meta.get("fell_back", "").strip().lower() == "true"
                stamp = meta.get("timestamp", "")
        if len(summary) > SUMMARY_MAX:
            summary = summary[:SUMMARY_MAX].rstrip() + "…"
        waves.append({
            "number": number,
            "agents": agents or len(roster),
            "roster": roster,
            "summary": summary,
            "fell_back": fell_back,
            "stamp": stamp,
            "findings": by_wave.get(number, []),
        })

    seen = {w["number"] for w in waves}
    for number in sorted(by_wave):
        if number in seen:
            continue
        waves.append({
            "number": number, "agents": 0, "roster": [], "summary": "",
            "fell_back": False, "stamp": "", "findings": by_wave[number],
        })
    waves.sort(key=lambda w: w["number"])

    recon = ""
    if run is not None and run.recon:
        recon = run.recon
    else:
        note = hunt_mod.find_recon(directory)
        if note is not None:
            recon = note.text

    summary_text = ""
    summary_path = ""
    summaries = sorted(directory.glob("summary-*.md"))
    if summaries:
        newest = summaries[-1]
        summary_path = str(newest)
        try:
            body = newest.read_text(encoding="utf-8", errors="replace")
            summary_text = hunt_mod._recon_body(body)
        except OSError:
            summary_text = ""

    return {
        "scope": directory.name,
        "target": _target_of(directory),
        "directory": str(directory),
        # The doctrine that produced this campaign — "hunt" or "ad". Named
        # ``doctrine`` and not ``kind``: every result the web protocol sends
        # carries a ``kind`` that is the *discriminator* the client switches
        # on, and a campaign whose doctrine is "hunt" would otherwise answer
        # with the same word the snapshot does and be painted as one.
        "doctrine": (run.kind if run is not None else "hunt"),
        "recon": recon,
        "waves": waves,
        "findings": findings,
        "counts": _counts(findings),
        "summary": summary_text,
        "summary_path": summary_path,
        "updated": _newest(directory),
    }

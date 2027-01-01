"""Multiple sessions in one harness.

ZimZilla used to be one conversation: one ``Agent``, one transcript, one busy
flag, one hunt. That is the right shape for a single engagement and the wrong
one for an operator who wants a ``/bug-hunt`` campaign running against one
target while they drive ``/zim-suite`` against another, or who wants to keep a
long conversation open while they ask a quick question somewhere else.

A :class:`Session` is everything that belongs to *one* conversation:

* its own :class:`~zimzilla.config.Config` — so its own route, model, mode and
  scope guard. Two sessions can be on two different upstreams, and a
  ``/zim-source`` in one does not move the other;
* its own :class:`~zimzilla.agent.Agent` — so its own message history, its own
  token accounting, its own todo list, its own compaction;
* its own busy flag, cancellation flag and streaming buffers — so a turn in one
  session neither blocks nor corrupts a turn in another;
* its own campaign state (``/bug-hunt``, ``/ad``) — so two campaigns can run at
  once against two targets;
* its own widgets: a transcript pane, a loop rail, a todo rail, a telemetry
  rail and a status bar. Only the active session's are on screen; the others
  keep their content and their clocks running.

What is *not* per-session, deliberately: the memory file, the usage ledger, the
voice, the Discord presence, the skills selection and the MCP registry. Those
describe the operator and the machine, not the conversation.

The book
--------

:class:`SessionBook` owns the list, the active index and the context variable
that says which session a piece of work belongs to. That variable is the whole
trick: the app's ``self.agent`` / ``self.busy`` / ``self.cfg`` are properties
that resolve through it, so a turn running in session 2 reads and writes
session 2's state even while session 1 is the one on screen. Without it, two
concurrent turns would share one set of attributes and the second would clobber
the first.

``ContextVar`` rather than a plain attribute because it is per-task: a worker
sets it once at the top and every ``await`` inside that worker keeps it, while
the UI's own callbacks keep seeing the active session. ``asyncio`` copies the
context into ``run_coroutine_threadsafe``, so a ``call_from_thread`` callback
posted by a thread worker also lands in the right session.
"""

from __future__ import annotations

import contextvars
import dataclasses
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: Which session the current task belongs to, by ``Session.uid``. ``-1`` means
#: "whatever is on screen" — the state the UI's own callbacks run in.
CURRENT: contextvars.ContextVar[int] = contextvars.ContextVar(
    "zimzilla_session", default=-1)

#: The most sessions one harness will hold. Not a technical limit — a rail is
#: only so tall, and a hundred sessions is a list nobody can read. The operator
#: can close one to make room.
MAX_SESSIONS = 24


@dataclass
class Session:
    """One conversation: its config, its agent, its state, its widgets."""

    uid: int
    name: str
    cfg: Any
    agent: Any = None

    # ---- turn state -------------------------------------------------------
    #: True while a turn, a campaign or a long command is running *in this
    #: session*. Per-session is the point: a hunt in session 1 must not make
    #: session 2 refuse a prompt.
    busy: bool = False
    #: Set by Ctrl+C. Read by the turn loop, which unwinds at the next event.
    cancelled: bool = False
    #: The answer and the reasoning as they stream. Held per session because
    #: two turns can be streaming at once into two different transcripts.
    stream_buf: str = ""
    reason_buf: str = ""
    #: The prompt size of this session's most recent call — how full *its*
    #: context window is. The cumulative input total is not that number.
    last_call_input: int = 0
    #: Output tokens at the last throughput sample, for the waveform's delta.
    last_output_tokens: int = 0
    #: /team workers' usage, carried on top of this session's own totals.
    team_tokens: tuple[int, int, float] = (0, 0, 0.0)
    #: /bug-hunt's usage, same contract.
    hunt_tokens: tuple[int, int, float] = (0, 0, 0.0)

    # ---- campaign state ---------------------------------------------------
    #: The stop flag for this session's campaign. Created once and reused so
    #: /stop-hunt can set it from the prompt while the wave is mid-flight.
    hunt_stop: Any = None
    #: The live campaign, or None when idle.
    hunt_run: Any = None
    #: Set by /summary-hunt mid-run; the summary runs at the next wave boundary.
    hunt_summary_queued: bool = False
    #: The campaign directory of the last hunt *this session* started, kept
    #: after ``hunt_run`` is cleared so /summary-hunt and /findings can find it.
    hunt_dir: Path | None = None
    #: The target of the campaign in flight, kept past the run's clearing.
    hunt_target: str = ""
    #: Set the moment the operator asks for a stop, so the console can say
    #: "stopping…" while the wave unwinds rather than looking like a button
    #: that did nothing. Cleared when the campaign closes.
    hunt_stopping: bool = False
    #: The findings window, while it is open in this session.
    findings_panel: Any = None

    # ---- accounting -------------------------------------------------------
    #: When the current turn started, for the voice recap's duration.
    turn_started: float = 0.0
    #: This session's totals before the current turn, so the usage ledger can
    #: record the delta rather than the running total.
    usage_before: tuple[int, int, int, float] | None = None
    #: Which upstream the turn spent against, for the ledger.
    usage_source: str = "custom"
    #: Facts buffered for the voice recap.
    voice_facts: dict = field(default_factory=lambda: {"tools": [], "files": [],
                                                      "errors": 0})
    voice_error: str = ""

    # ---- widgets (set by the app once they are mounted) -------------------
    view: Any = None
    chat: Any = None
    bar: Any = None
    loop: Any = None
    todo: Any = None
    tele: Any = None

    #: Wall-clock creation time, for the rail's ordering and for a stable
    #: tie-break when two sessions are created in the same tick.
    created: float = field(default_factory=time.monotonic)

    # ---- derived ----------------------------------------------------------
    @property
    def group(self) -> str:
        """The worker group this session's work runs in.

        Every worker the app spawns is tagged with it, so ``exclusive=True``
        cancels the previous worker *in this session* rather than in whichever
        session happened to be on screen. That is what lets two turns run at
        once without one cancelling the other.
        """
        return f"sess{self.uid}"

    @property
    def label(self) -> str:
        """How the rail and the header name this session."""
        return self.name or f"session {self.uid}"

    def state(self) -> str:
        """One word for what this session is doing, for the rail.

        ``hacking`` outranks ``busy``: a campaign is the more specific and more
        interesting fact, and a hunt also sets ``busy``.
        """
        if self.hunt_run is not None:
            return "hacking"
        if self.busy:
            return "busy"
        return "idle"

    def glyph(self) -> str:
        return {"hacking": "◈", "busy": "▸", "idle": "·"}.get(self.state(), "·")

    def turns(self) -> int:
        return int(getattr(self.agent, "turn_count", 0) or 0)

    def cost(self) -> float:
        return float(getattr(self.agent, "session_cost", 0.0) or 0.0)

    def messages(self) -> int:
        return len(getattr(self.agent, "messages", ()) or ())

    def summary(self) -> str:
        """A one-line description, for ``/sessions``."""
        bits = [self.state()]
        if self.agent is not None:
            bits.append(f"{self.turns()} turn(s)")
            bits.append(f"{self.messages()} msg")
            bits.append(f"${self.cost():.4f}")
        if self.hunt_run is not None:
            bits.append(f"wave {getattr(self.hunt_run, 'wave', 0)}")
        return " · ".join(bits)


class SessionBook:
    """The list of sessions, which one is active, and the lookup by uid."""

    def __init__(self) -> None:
        self.sessions: list[Session] = []
        self.active: int = 0
        self._next_uid: int = 1

    # ---- creation ---------------------------------------------------------
    def new(self, cfg: Any, name: str = "") -> Session:
        """Append a session and return it. Does not make it active."""
        uid = self._next_uid
        self._next_uid += 1
        session = Session(uid=uid, name=name or f"session {uid}", cfg=cfg)
        self.sessions.append(session)
        return session

    # ---- lookup -----------------------------------------------------------
    def current(self) -> Session:
        """The session the *calling task* belongs to.

        A worker that set :data:`CURRENT` gets its own session even while a
        different one is on screen; everything else — the UI's timers, the
        command handlers, the operator's keystrokes — gets the active one.
        """
        uid = CURRENT.get()
        if uid >= 0:
            found = self.by_uid(uid)
            if found is not None:
                return found
        return self.sessions[self.active]

    def shown(self) -> Session:
        """The session whose widgets are on screen — the *active* one.

        Deliberately not :meth:`current`. ``current()`` answers "which session
        does the calling task belong to", which is the right question for a
        turn, a tool call or a rail update. It is the wrong question for
        anything that moves the UI: a worker spawned by session 1 that switches
        the screen to session 2 still has ``CURRENT == 1``, so asking
        ``current()`` there would answer 1 and the switch would be a no-op
        against itself.

        "What is on screen" is a property of the harness, not of the task, so
        it is read from the book's own index and never through the context
        variable.
        """
        return self.sessions[self.active]

    def by_uid(self, uid: int) -> Session | None:
        for session in self.sessions:
            if session.uid == uid:
                return session
        return None

    def by_name(self, name: str) -> Session | None:
        """Find a session by name, or by its 1-based position in the rail.

        Position is accepted because that is what the rail shows and what the
        operator types: ``/session 2`` means the second row, not uid 2.
        """
        wanted = (name or "").strip().lower()
        if not wanted:
            return None
        for session in self.sessions:
            if session.name.lower() == wanted:
                return session
        if wanted.isdigit():
            index = int(wanted) - 1
            if 0 <= index < len(self.sessions):
                return self.sessions[index]
        return None

    def index_of(self, session: Session) -> int:
        try:
            return self.sessions.index(session)
        except ValueError:
            return -1

    def position(self, session: Session) -> int:
        """The 1-based row this session occupies in the rail."""
        return self.index_of(session) + 1

    # ---- mutation ---------------------------------------------------------
    def activate(self, session: Session) -> bool:
        index = self.index_of(session)
        if index < 0:
            return False
        self.active = index
        return True

    def close(self, session: Session) -> bool:
        """Remove a session. The last one cannot be closed.

        Returns False when the session is unknown or is the only one left —
        a harness with no session has no agent, no config and no transcript,
        which is not a state the app can render.
        """
        if len(self.sessions) <= 1:
            return False
        index = self.index_of(session)
        if index < 0:
            return False
        self.sessions.pop(index)
        if self.active >= len(self.sessions):
            self.active = len(self.sessions) - 1
        elif index < self.active:
            self.active -= 1
        return True

    def full(self) -> bool:
        return len(self.sessions) >= MAX_SESSIONS

    def __len__(self) -> int:
        return len(self.sessions)

    def __iter__(self):
        return iter(self.sessions)


def in_session(uid: int):
    """Set :data:`CURRENT` for the duration of a block.

    Used by the app's worker spawner, which is the one place that knows which
    session a piece of work was started from.
    """
    return _SessionScope(uid)


def fork_config(cfg: Any, **overrides) -> Any:
    """A new session's config: a copy of *cfg*, with its own mutable state.

    ``dataclasses.replace`` is not enough on its own. It copies the dataclass
    fields, but the two things that must not be shared are *not* fields:

    * ``cfg._scope`` — the scope guard, attached by ``Agent.__init__``. Two
      sessions sharing one guard would share one ``_always_allowed`` set, so an
      approval in one would silently approve the same call in the other.
    * ``cfg._rce_manager`` / ``cfg._pentest_session`` — the shared remote shell
      and the shared browser. Those are per-session by design: a session
      hunting one target must not have its webshell hijacked by another.

    Everything else — the route, the model, the mode, the workdir, the limits —
    is inherited, so a new session starts where the operator already is rather
    than at a default nobody chose.
    """
    fresh = dataclasses.replace(cfg, **overrides)
    for key in list(vars(fresh)):
        if key.startswith("_"):
            try:
                delattr(fresh, key)
            except AttributeError:  # pragma: no cover - defensive
                pass
    return fresh


class _SessionScope:
    __slots__ = ("uid", "token")

    def __init__(self, uid: int) -> None:
        self.uid = uid
        self.token = None

    def __enter__(self) -> "_SessionScope":
        self.token = CURRENT.set(self.uid)
        return self

    def __exit__(self, *exc) -> bool:
        if self.token is not None:
            CURRENT.reset(self.token)
            self.token = None
        return False

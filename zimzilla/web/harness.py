"""The web harness: the engine, wired to a bus instead of a terminal.

This is the piece that makes ``--web`` a front-end rather than a fork. It owns
the same objects the TUI owns — a ``SessionBook``, one ``Agent`` per session,
the operator's ``Memory``, the installed ``skills`` — and it drives them the
same way. What it does *not* do is render anything: every event the engine
yields is published to the bus, and the browser decides what that looks like.

Concurrency
-----------
One asyncio task per session. A turn in session 1 and a turn in session 2 are
two independent tasks on the same event loop, so a slow ``bash`` in one cannot
stall the other — which is the whole point of the tabbed UI. The engine already
does its blocking work off the loop (``asyncio.to_thread`` in ``agent.py``), so
there is nothing here that needs a thread pool of its own.

Permissions
-----------
``Agent`` takes a ``permission_handler`` that returns a decision string. In the
TUI that pushes a modal and awaits a future. Here it publishes a ``permission``
event to the bus and awaits a future that the WebSocket handler resolves when
the operator clicks. Same contract, different transport — and the future is
keyed by a random id so two sessions asking at once cannot answer each other's
prompt.
"""

from __future__ import annotations

import asyncio
import dataclasses
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .. import effort as effort_mod
from .. import memory as memory_mod
from .. import sessions as sessions_mod
from .. import skills as skills_mod
from .. import sources as sources_mod
from .. import theme as theme_mod
from ..agent import Agent
from ..config import MODES, Config
from ..termcolors import desktop_colors
from ..theme import Palette, get_palette, is_custom, set_current_theme
from .bus import EventBus

#: How long a permission prompt waits before it is auto-denied. A tab that was
#: closed mid-prompt would otherwise leave the turn hanging forever, and a
#: hanging turn holds the session's task open.
PERMISSION_TIMEOUT = 300.0

#: How many finished shells a session keeps for the terminal pane. A turn can
#: run dozens of commands; the pane shows the newest few and the rest are
#: history the operator has already read.
SHELL_HISTORY = 12

#: The most output one shell keeps in memory for a replay. A command that
#: prints a hundred megabytes is a command whose tail is the only part anyone
#: reads, and an unbounded buffer is a memory leak with a slow fuse.
SHELL_BUFFER_CHARS = 200_000


class ShellStream:
    """One ``bash`` call, as the terminal pane sees it.

    The tool layer calls :meth:`feed` from its reader threads as the command
    prints. This object turns that into bus events — coalesced by the bus, so
    a command that prints a line every millisecond does not become a thousand
    WebSocket frames a second.

    It is also the *record*: the pane replays from :meth:`public` when a tab
    opens mid-command, so a reload does not lose the scan that is running.
    """

    def __init__(self, ident: str, command: str, session, harness) -> None:
        self.id = ident
        self.command = command
        self.session = session
        self.harness = harness
        self.started = time.time()
        self.finished = 0.0
        self.exit: int | None = None
        self.timed_out = False
        self.denied = False
        self.cancelled = False
        self.running = True
        #: stream name -> the text so far, for the replay
        self.buffers: dict[str, list[str]] = {"stdout": [], "stderr": []}
        self._sizes = {"stdout": 0, "stderr": 0}
        self._lock = threading.Lock()

    # ---- the tool layer's side -------------------------------------------
    def feed(self, stream: str, text: str) -> None:
        """One chunk of output, from a reader thread."""
        if not text:
            return
        with self._lock:
            if not self.running:
                return
            self.buffers.setdefault(stream, []).append(text)
            self._sizes[stream] = self._sizes.get(stream, 0) + len(text)
            # Trim from the front once the buffer is over the cap. The tail is
            # what the operator is reading; the head is what they scrolled
            # past. Dropping it here rather than at the end is what keeps a
            # long scan from growing without bound while it runs.
            while self._sizes[stream] > SHELL_BUFFER_CHARS and len(
                    self.buffers[stream]) > 1:
                dropped = self.buffers[stream].pop(0)
                self._sizes[stream] -= len(dropped)
        self.harness.publish(self.session, {
            "type": "shell_output", "id": self.id, "stream": stream,
            "text": text,
        })

    def finish(self, exit_code: int | None, timed_out: bool = False,
               denied: bool = False, cancelled: bool = False) -> None:
        """The command is over. One event, and the pane stops its spinner."""
        with self._lock:
            if not self.running:
                return
            self.running = False
            self.exit = exit_code
            self.timed_out = bool(timed_out)
            self.denied = bool(denied)
            self.cancelled = bool(cancelled)
            self.finished = time.time()
        self.harness.publish(self.session, {
            "type": "shell_done", "id": self.id, "exit": exit_code,
            "timeout": bool(timed_out), "denied": bool(denied),
            "cancelled": bool(cancelled),
            "seconds": round(self.finished - self.started, 2),
        })

    # ---- the pane's side --------------------------------------------------
    def public(self) -> dict:
        """The shell as data, for a pane that is opening or reloading."""
        with self._lock:
            return {
                "id": self.id,
                "command": self.command,
                "running": self.running,
                "exit": self.exit,
                "timeout": self.timed_out,
                "denied": self.denied,
                "cancelled": self.cancelled,
                "started": self.started,
                "seconds": (round(self.finished - self.started, 2)
                            if self.finished else 0.0),
                "stdout": "".join(self.buffers.get("stdout", ())),
                "stderr": "".join(self.buffers.get("stderr", ())),
            }


def palette_dict(p: Palette) -> dict:
    """A palette as JSON. The client turns these into CSS custom properties."""
    return {
        "name": p.name,
        "bg": p.bg,
        "primary": p.primary,
        "dim": p.dim,
        "accent": p.accent,
        "red": p.red,
        "amber": p.amber,
        "glow": p.glow,
    }


def _preview_dict(preview) -> dict | None:
    if preview is None:
        return None
    return {
        "kind": getattr(preview, "kind", "text"),
        "title": getattr(preview, "title", ""),
        "body": getattr(preview, "body", ""),
    }


class WebHarness:
    """The engine behind the web front-end."""

    def __init__(self, cfg: Config, bus: EventBus) -> None:
        self.cfg = cfg
        self.bus = bus
        self.book = sessions_mod.SessionBook()
        self.memory = memory_mod.Memory(Path(cfg.state_dir) / "memory.json")
        self.skills = skills_mod.Selection(state_dir=Path(cfg.state_dir))
        self._skills: list = []
        self.theme_name = cfg.theme
        # The web has no tty, so `detect_colors` — the TUI's OSC query — has
        # nothing to ask. `desktop_colors` reads the same palette off disk
        # instead, which is what makes `system` mean the same thing in the
        # browser as it does in the terminal. Without it `system` silently
        # fell back to green, because `get_palette` with no colours returns
        # the default palette.
        self.term_colors = desktop_colors()
        self.palette = get_palette(cfg.theme, colors=self.term_colors)
        #: permission id -> future resolved by the WS handler
        self._perms: dict[str, asyncio.Future] = {}
        #: uid -> the task running that session's turn
        self._tasks: dict[int, asyncio.Task] = {}
        #: uid -> the stop event for a running hunt
        self._hunt_stops: dict[int, asyncio.Event] = {}
        self._boot()

    # ---- boot -------------------------------------------------------------
    def _boot(self) -> None:
        session = self.book.new(self.cfg, name="main")
        session.hunt_stop = asyncio.Event()
        session.agent = self._make_agent(self.cfg)
        self._refresh_notes(session)
        self.book.activate(session)

    def _make_agent(self, cfg: Config) -> Agent:
        agent = Agent(cfg, permission_handler=self.request_permission)
        agent.memory_note = self.memory.prompt_note()
        agent.skills_note = self._skills_note()
        agent.set_mode(cfg.mode)
        return agent

    def _skills_note(self) -> str:
        try:
            self._skills = skills_mod.discover(self.cfg.workdir,
                                               self.cfg.state_dir)
        except Exception:  # noqa: BLE001 - a broken skills dir must not stop us
            self._skills = []
        try:
            return skills_mod.note_for(
                self._skills, self.skills,
                tool_available=skills_mod.has_skills(self.cfg.workdir,
                                                     self.cfg.state_dir))
        except Exception:  # noqa: BLE001
            return ""

    def _refresh_notes(self, session) -> None:
        if session.agent is None:
            return
        session.agent.memory_note = self.memory.prompt_note()
        session.agent.skills_note = self._skills_note()

    # ---- session access ---------------------------------------------------
    def session(self, uid: int | None = None):
        if uid is None:
            return self.book.shown()
        found = self.book.by_uid(int(uid))
        return found or self.book.shown()

    def session_dict(self, session) -> dict:
        return {
            "uid": session.uid,
            "name": session.label,
            "state": session.state(),
            "model": session.cfg.display_model,
            "mode": session.cfg.mode,
            "turns": session.turns(),
            "messages": session.messages(),
            "cost": session.cost(),
            "busy": bool(session.busy),
            "hunt": (getattr(session.hunt_run, "target", "")
                     if session.hunt_run is not None else ""),
        }

    def sessions_payload(self) -> list[dict]:
        return [self.session_dict(s) for s in self.book]

    def transcript_payload(self, session) -> list[dict]:
        """The conversation so far, in the shape the transcript pane paints.

        A reload is not a new conversation: the agent still holds every message
        it has exchanged, and the browser is the only thing that forgot. Without
        this the operator refreshes the tab and watches their whole session
        vanish while the model keeps answering as if it were still there — the
        worst possible version of the bug, because the state is *not* lost, it
        is just not sent.

        ``panes.transcript_of`` is the same walk the TUI's ``/panes`` relaunch
        uses, so a replayed answer looks like the answer did: prose only, tool
        traffic dropped (the tool cards are live progress, and a wall of them
        for work already finished would bury the conversation).
        """
        from .. import panes as _panes

        if session.agent is None:
            return []
        try:
            pairs = _panes.transcript_of(session.agent.messages)
        except Exception:  # noqa: BLE001 - a malformed history must not 500
            return []
        return [{"role": role, "text": text} for role, text in pairs]

    def usage_payload(self, session) -> dict:
        """The telemetry counters, so a reload does not zero the rail.

        The client accumulates these from ``usage`` and ``turn_done`` events,
        which is right for a live turn and wrong for a cold start: a fresh tab
        has seen no events, so it would show 0 turns and $0.0000 spent on a
        session that has done both.
        """
        agent = session.agent
        if agent is None:
            return {"turns": 0, "input": 0, "output": 0, "cost": 0.0,
                    "context": 0}
        return {
            "turns": int(getattr(agent, "turn_count", 0) or 0),
            "input": int(getattr(agent, "session_input_tokens", 0) or 0),
            "output": int(getattr(agent, "session_output_tokens", 0) or 0),
            "cost": float(getattr(agent, "session_cost", 0.0) or 0.0),
            "context": int(getattr(session, "last_call_input", 0) or 0),
        }

    def state_payload(self) -> dict:
        """The full snapshot a client needs to paint itself from cold."""
        active = self.book.shown()
        agent = active.agent
        window = agent.context_window() if agent else 0
        return {
            "transcript": self.transcript_payload(active),
            "usage": self.usage_payload(active),
            "sessions": self.sessions_payload(),
            "active": active.uid,
            "palette": palette_dict(self.palette),
            "theme": self.theme_name,
            "themes": list(theme_mod.THEME_NAMES),
            "theme_suggestions": list(theme_mod.THEME_SUGGESTIONS),
            # What the `system` swatch should be painted. The panel offers
            # `system` as a theme, and a swatch that is a guess is worse than
            # no swatch: this is the desktop palette's foreground, which is
            # exactly what `system` uses as its primary.
            "system_swatch": self.system_swatch(),
            "modes": {k: {"label": v["label"], "blurb": v["blurb"]}
                      for k, v in MODES.items()},
            "mode": active.cfg.mode,
            "model": active.cfg.display_model,
            "model_id": active.cfg.model,
            "effort": active.cfg.reasoning_effort,
            "effort_levels": list(effort_mod.LEVEL_ORDER),
            "workdir": str(active.cfg.workdir),
            "endpoint": active.cfg.redacted_endpoint(),
            "source": sources_mod.active_key(active.cfg.base_url) or "custom",
            "source_label": sources_mod.source_label(
                sources_mod.active_key(active.cfg.base_url) or ""),
            "sources": sources_mod.source_catalog(active.cfg.base_url),
            "context_window": window,
            "compact_threshold": (agent.compact_threshold(window)
                                  if agent else 0),
            "show_thinking": bool(active.cfg.show_thinking),
            "unsafe": bool(active.cfg.unsafe),
            "scope_armed": bool(getattr(agent, "scope", None)
                                and agent.scope.armed),
            "todos": list(getattr(agent, "todos", []) or []),
            "version": _version(),
            # The panes, so a tab that opens mid-engagement paints the browser
            # and the shell that are already running rather than an empty
            # drawer. Both are cheap: neither touches Playwright or a socket.
            "pentest": self.pentest_snapshot(active),
            "rce": self.rce_snapshot(active),
            # The live terminal: every bash call this session has run, with
            # its output so far. A tab that opens mid-scan paints the scan.
            "shells": self.shells_snapshot(active),
            # The bug-hunt console: the campaign in flight (if any) and the
            # campaigns already on disk. A tab that opens mid-wave paints the
            # web and the tracker rather than an empty panel.
            "hunt": self.hunt_snapshot(active),
        }

    # ---- publishing -------------------------------------------------------
    def publish(self, session, event: dict) -> None:
        self.bus.publish(session.uid, event)

    def sys(self, session, text: str, *, level: str = "info") -> None:
        """A system line — the harness talking, not the model."""
        self.publish(session, {"type": "sys", "text": text, "level": level})

    def broadcast_sessions(self) -> None:
        """Tell every tab the session list changed."""
        payload = {"type": "sessions", "sessions": self.sessions_payload(),
                   "active": self.book.shown().uid}
        for uid in list(self.bus._subs):  # noqa: SLF001 - same package
            self.bus.publish(uid, payload)

    def system_swatch(self) -> str:
        """The colour the `system` swatch is painted, or "" when there is none.

        The desktop palette's foreground, which is what `system_palette` uses
        as its primary — so the swatch is the theme, not a guess at it. Empty
        when the desktop reported nothing, and the client falls back to the
        active palette's primary.
        """
        colors = self.term_colors
        if colors is None:
            return ""
        return colors.fg or colors.ansi.get(7) or ""

    def broadcast_theme(self) -> None:
        payload = {"type": "theme", "palette": palette_dict(self.palette),
                   "name": self.theme_name,
                   "system_swatch": self.system_swatch()}
        for uid in list(self.bus._subs):  # noqa: SLF001
            self.bus.publish(uid, payload)

    # ---- permissions ------------------------------------------------------
    async def request_permission(self, name: str, args: dict, preview) -> str:
        """Ask the browser. Returns ``yes`` | ``always`` | ``no``."""
        pid = uuid.uuid4().hex[:12]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._perms[pid] = fut
        # Which session asked? The turn runs inside ``in_session``, so the
        # context variable is the authority — not whichever tab is on screen.
        session = self.book.current()
        self.publish(session, {
            "type": "permission",
            "id": pid,
            "name": name,
            "args": args,
            "preview": _preview_dict(preview),
            "radius": self._blast_radius(session, name, args),
        })
        try:
            decision = await asyncio.wait_for(fut, timeout=PERMISSION_TIMEOUT)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            decision = "no"
        finally:
            self._perms.pop(pid, None)
        return decision or "no"

    def resolve_permission(self, pid: str, decision: str) -> bool:
        fut = self._perms.get(pid)
        if fut is None or fut.done():
            return False
        fut.set_result(decision)
        return True

    def _blast_radius(self, session, name: str, args: dict) -> str:
        """One line naming what a gated call would touch."""
        from ..sandbox import SandboxError, resolve_in_jail

        args = args or {}
        if name == "bash":
            command = args.get("command", "")
            try:
                targets = session.agent.scope.extract_targets(command)
            except Exception:  # noqa: BLE001
                targets = []
            if targets:
                return "targets: " + ", ".join(dict.fromkeys(targets))
            return "no network targets named"
        path = str(args.get("path", "") or "")
        if not path:
            return ""
        try:
            resolved = resolve_in_jail(session.cfg.workdir, path,
                                       session.cfg.unsafe)
        except SandboxError as e:
            return f"REFUSED — {e}"
        exists = "exists" if resolved.exists() else "new file"
        return f"{resolved}  ({exists})"

    # ---- turns ------------------------------------------------------------
    def busy(self, session) -> bool:
        task = self._tasks.get(session.uid)
        return bool(session.busy or (task is not None and not task.done()))

    def start_turn(self, session, text: str) -> bool:
        """Kick off a turn. Returns False if one is already running."""
        if self.busy(session):
            self.sys(session, "harness is busy — cancel first", level="warn")
            return False
        task = asyncio.create_task(self._run_turn(session, text),
                                   name=f"zim-turn-{session.uid}")
        self._tasks[session.uid] = task
        return True

    async def _run_turn(self, session, text: str) -> None:
        session.busy = True
        session.cancelled = False
        started = time.monotonic()
        # The pentest browser and the RCE manager record their journals on
        # worker threads. Attaching here — before the first tool call — is what
        # makes a ``pb_act`` or an ``rce_exec`` visible in the browser while it
        # is happening rather than after the turn ends.
        self.attach_panes(session)
        self.attach_shell(session)
        self.publish(session, {"type": "turn_start",
                               "turn": session.agent.turn_count + 1,
                               "text": text})
        self.broadcast_sessions()
        try:
            with sessions_mod.in_session(session.uid):
                async for ev in session.agent.run_turn(text):
                    if session.cancelled:
                        break
                    self._note_event(session, ev)
                    self.publish(session, ev)
        except asyncio.CancelledError:
            session.agent.cancel_turn()
            self.sys(session, "turn interrupted", level="warn")
            raise
        except Exception as e:  # noqa: BLE001
            self.publish(session, {"type": "error",
                                   "message": f"{type(e).__name__}: {e}"})
        finally:
            session.busy = False
            self._tasks.pop(session.uid, None)
            self.publish(session, {
                "type": "turn_done",
                "seconds": round(time.monotonic() - started, 2),
                "turns": session.agent.turn_count,
                "input_tokens": session.agent.session_input_tokens,
                "output_tokens": session.agent.session_output_tokens,
                "cost": session.agent.session_cost,
            })
            self.broadcast_sessions()

    def _note_event(self, session, ev: dict) -> None:
        """Bookkeeping the client should not have to do."""
        etype = ev.get("type")
        if etype == "usage":
            session.last_call_input = int(ev.get("context") or 0)
        elif etype == "tool_call" and ev.get("name") == "bash":
            # The command is about to run. Opening the stream here — before the
            # tool executes — is what makes the terminal pane show the command
            # while it is running rather than after it finished.
            args = ev.get("args") or {}
            self.shell_begin(session, str(args.get("command") or ""))
        elif etype == "tool_result" and ev.get("name") == "bash":
            # The command is over. The exit code is the tool's own, so the pane
            # and the model agree about whether it worked. A call that never
            # ran — denied, mode-blocked, refused by the scope guard — still
            # gets its shell closed, or the pane would spin for ever on a
            # command that is not running.
            meta = ev.get("meta") or {}
            stream = self._live_shell(session)
            if stream is not None:
                denied = bool(meta.get("denied") or meta.get("mode_denied")
                              or meta.get("blocked"))
                self.shell_finish(session, stream, meta.get("exit"),
                                  bool(meta.get("timeout")), denied)
        elif etype == "tool_result" and ev.get("name") in (
                "todo_set", "todo_note", "todo_recall"):
            self.publish(session, {"type": "todos",
                                   "todos": list(session.agent.todos)})

    def _live_shell(self, session) -> ShellStream | None:
        """The shell that is still running, if there is one."""
        shells = getattr(session, "shells", None) or []
        for stream in reversed(shells):
            if stream.running:
                return stream
        return None

    def cancel_turn(self, session) -> None:
        session.cancelled = True
        task = self._tasks.get(session.uid)
        if task is not None and not task.done():
            task.cancel()
        stop = self._hunt_stops.get(session.uid)
        if stop is not None:
            stop.set()
        # A cancelled turn never delivers the tool_result of the command it was
        # in the middle of, so the terminal would spin on a command that is no
        # longer running. Close the stream here — the same reason the TUI
        # abandons its running tool card on a cancel.
        stream = self._live_shell(session)
        if stream is not None:
            self.shell_finish(session, stream, None, timed_out=False,
                              denied=False, cancelled=True)

    # ---- sessions ---------------------------------------------------------
    def new_session(self, name: str = "") -> dict:
        if self.book.full():
            return {"ok": False, "error": f"{sessions_mod.MAX_SESSIONS} "
                                          "sessions is the limit"}
        parent = self.book.shown()
        cfg = sessions_mod.fork_config(parent.cfg)
        session = self.book.new(cfg, name=name or "")
        session.hunt_stop = asyncio.Event()
        session.agent = self._make_agent(cfg)
        self._refresh_notes(session)
        # Created *and* switched to, the same as the TUI's /new-session: the
        # reason to open another conversation is almost always to work in it.
        # It also keeps the snapshot honest — the tab is re-subscribed to the
        # new uid, so a snapshot that still named the old session as active
        # would paint the previous conversation under the new tab's name.
        self.book.activate(session)
        self.broadcast_sessions()
        return {"ok": True, "session": self.session_dict(session),
                "state": self.state_payload()}

    def switch_session(self, uid: int) -> dict:
        session = self.book.by_uid(int(uid))
        if session is None:
            return {"ok": False, "error": "no such session"}
        self.book.activate(session)
        self.broadcast_sessions()
        return {"ok": True, "session": self.session_dict(session),
                "state": self.state_payload()}

    def close_session(self, uid: int) -> dict:
        session = self.book.by_uid(int(uid))
        if session is None:
            return {"ok": False, "error": "no such session"}
        if len(self.book) <= 1:
            return {"ok": False, "error": "the last session cannot be closed"}
        self.cancel_turn(session)
        self.book.close(session)
        self.broadcast_sessions()
        # Closing the session on screen moves the tab to another one, so the
        # reply carries that session's snapshot for the same reason a switch
        # does: the tab is re-subscribed, and the view has to follow it.
        return {"ok": True, "active": self.book.shown().uid,
                "state": self.state_payload()}

    def rename_session(self, uid: int, name: str) -> dict:
        session = self.book.by_uid(int(uid))
        if session is None:
            return {"ok": False, "error": "no such session"}
        session.name = name.strip() or session.name
        self.broadcast_sessions()
        return {"ok": True}

    # ---- settings ---------------------------------------------------------
    def set_theme(self, name: str) -> dict:
        name = (name or "").strip().lower()
        if name not in theme_mod.THEME_NAMES and not is_custom(name):
            return {"ok": False, "error": f"unknown theme: {name}"}
        self.theme_name = name
        # Re-read the desktop palette on every switch rather than caching it
        # from boot: a theme generator re-themes the desktop while the server
        # is running, and `system` is supposed to follow it. It is one small
        # file read, and only on a switch.
        if name == theme_mod.SYSTEM_THEME:
            self.term_colors = desktop_colors()
        self.palette = get_palette(name, colors=self.term_colors)
        set_current_theme(name)
        self.broadcast_theme()
        return {"ok": True, "palette": palette_dict(self.palette),
                "name": name, "system_swatch": self.system_swatch()}

    def set_mode(self, session, mode: str) -> dict:
        mode = (mode or "").strip().lower()
        if mode not in MODES:
            return {"ok": False, "error": f"unknown mode: {mode}"}
        session.cfg.mode = mode
        session.agent.set_mode(mode)
        self.broadcast_sessions()
        return {"ok": True, "mode": mode,
                "label": MODES[mode]["label"],
                "blurb": MODES[mode]["blurb"]}

    def set_model(self, session, model: str) -> dict:
        model = (model or "").strip()
        if not model:
            return {"ok": False, "error": "no model given"}
        session.agent.set_model(model)
        self.broadcast_sessions()
        # Both names: `model` is what the chip shows, `model_id` is the wire id
        # the picker's list is keyed by. An aliased source spells them
        # differently, and the picker marks the active row by id.
        return {"ok": True, "model": session.cfg.display_model,
                "model_id": session.cfg.model}

    # ---- the upstream -----------------------------------------------------
    def set_source(self, session, key: str) -> dict:
        """Move this session to another upstream. Returns a result dict.

        The switch itself is :func:`sources.switch_to` — the same function the
        TUI's ``/zim-<source>`` commands are built on, so a switch made from
        the browser and one made from the terminal land on the same route with
        the same model. What lives here is the part that is the *harness's*:
        dropping the cached client so the next turn rebuilds against the new
        host, and telling every tab the session list changed.

        A source with no credential is not an error to swallow: the answer
        carries ``needs_key`` and the command that sets one, and the client
        turns that into a key prompt rather than a dead end.
        """
        key = (key or "").strip().lower()
        if not key:
            return {"ok": False, "error": "no source given"}
        if self.busy(session):
            return {"ok": False, "error": "a turn is running — cancel first"}
        result = sources_mod.switch_to(session.cfg, key)
        if not result.get("ok"):
            return result
        # The client is built lazily from cfg, so dropping it is the whole
        # switch: the next turn constructs one against the new base URL, the
        # new credential and the new headers.
        session.agent._client = None  # noqa: SLF001 - same package
        session.agent.set_model(session.cfg.model)
        self.broadcast_sessions()
        result["source"] = key
        result["source_label"] = result.get("label") or key
        result["sources"] = sources_mod.source_catalog(session.cfg.base_url)
        result["endpoint"] = session.cfg.redacted_endpoint()
        result["model"] = session.cfg.display_model
        result["model_id"] = session.cfg.model
        result["kind"] = "source_switched"
        return result

    def source_key_saved(self, key: str) -> dict:
        """The catalog after a key was stored, so the picker can repaint."""
        return {"ok": True, "kind": "source_key_saved", "key": key,
                "label": sources_mod.source_label(key),
                "sources": sources_mod.source_catalog()}

    def source_models(self, session, key: str) -> dict:
        """The cached model list for *key* — no network, for the picker.

        A cold cache answers the declared fallback, which is what makes the
        panel paint immediately on a click. The live list is a separate call
        (:meth:`warm_source_models`) because it is a network round-trip and a
        click must not wait on one.
        """
        key = (key or "").strip().lower()
        if not key:
            return {"ok": False, "error": "no source given"}
        models = sources_mod.models_for_key(key)
        return {"ok": True, "kind": "source_models", "key": key,
                "label": sources_mod.source_label(key),
                "models": list(models) if models else [],
                "current": (session.cfg.model
                            if sources_mod.active_key(session.cfg.base_url) == key
                            else "")}

    def warm_source_models(self, key: str) -> dict:
        """Fetch *key*'s live catalog. Blocking — call it off the loop."""
        key = (key or "").strip().lower()
        if not key:
            return {"ok": False, "error": "no source given"}
        ids, err = sources_mod.fetch_models_for_key(key)
        if ids is None:
            return {"ok": False, "kind": "source_models_live", "key": key,
                    "label": sources_mod.source_label(key),
                    "error": err or "no catalog"}
        return {"ok": True, "kind": "source_models_live", "key": key,
                "label": sources_mod.source_label(key), "models": ids}

    def free_models_for(self, key: str) -> dict:
        """`/models <key>` — the free models of an upstream. Blocking.

        The TUI's ``/models`` answers this for every source; the web front-end
        had no equivalent, so the only list it could show was the model panel's,
        which is not filtered to free. This is the same fetch the TUI makes
        (``sources.fetch_catalog_for_key``), so the two front-ends offer the same
        list rather than two that drift.

        Filtered on each model's own ``free`` flag, which every source module
        that publishes prices defines. A module with no such flag is taken at
        its word — its catalog function is already the free list (AntSeed's
        ``usable_free_models``, Respan's free-only catalog).

        Returns ``kind: "models"`` — the shape the client already renders — with
        the free ids only. A source whose catalog cannot be read answers the
        error rather than an empty list, because "nothing is free" and "the
        gateway did not answer" are different facts.
        """
        key = (key or "").strip().lower()
        if not key:
            return {"ok": False, "error": "no source given"}
        models, err = sources_mod.fetch_catalog_for_key(key)
        if models is None:
            return {"ok": False, "kind": "models", "key": key,
                    "label": sources_mod.source_label(key),
                    "error": err or "no catalog"}
        free = [m.id for m in models if getattr(m, "free", True)]
        return {"ok": True, "kind": "models", "key": key,
                "label": sources_mod.source_label(key),
                "current": "", "models": free}

    def save_source_key(self, key: str, token: str) -> dict:
        """Store a credential for *key*. Returns a result dict.

        The key is never echoed: the answer carries the last four characters
        and the path, which is enough to tell one key from another and not
        enough to be one.
        """
        return sources_mod.save_key_for(key, token)

    def set_effort(self, session, level: str) -> dict:
        ok, message = effort_mod.validate(str(level))
        if not ok:
            return {"ok": False, "error": message}
        value = effort_mod.normalise(str(level))
        session.cfg.reasoning_effort = value
        effort_mod.persist(value)
        return {"ok": True, "effort": value}

    # ---- the panes --------------------------------------------------------
    #
    # The TUI has a pentest pane and an RCE pane: live views onto the same
    # objects the model's tools drive, so the operator watches the browser and
    # the shell while the model works. The web front-end had neither — a
    # ``pb_open`` ran in the background and the operator saw a tool card and
    # nothing else, which is the difference between watching an engagement and
    # reading about one afterwards.
    #
    # What lives here is the *data*: a snapshot of each session, and a
    # subscription that turns the session's own journal into bus events. The
    # browser decides what that looks like, exactly as it does for a turn.

    def _pentest(self, session):
        """The pentest session for *session*, or None if it cannot load."""
        try:
            from .. import pentest as pb_mod
            return pb_mod.manager_for(session.cfg)
        except Exception:  # noqa: BLE001 - a broken pane must not kill a turn
            return None

    def _rce(self, session):
        """The RCE manager for *session*, or None if it cannot load."""
        try:
            from .. import rce as rce_mod
            return rce_mod.manager_for(session.cfg)
        except Exception:  # noqa: BLE001
            return None

    def pentest_snapshot(self, session) -> dict:
        """The pentest browser as data, for a pane that is opening."""
        pb = self._pentest(session)
        if pb is None:
            return {"ok": True, "kind": "pentest", "alive": False,
                    "url": "", "shot": "", "events": [], "rules": [],
                    "marks": 0, "seq": 0}
        try:
            snap = pb.snapshot()
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "kind": "pentest",
                    "error": f"{type(e).__name__}: {e}"}
        return {"ok": True, "kind": "pentest", **snap}

    def rce_snapshot(self, session) -> dict:
        """The shared remote shell as data, for a pane that is opening."""
        manager = self._rce(session)
        if manager is None:
            return {"ok": True, "kind": "rce", "sessions": [], "current": "",
                    "events": [], "seq": 0}
        try:
            snap = manager.snapshot()
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "kind": "rce",
                    "error": f"{type(e).__name__}: {e}"}
        return {"ok": True, "kind": "rce", **snap}

    def attach_panes(self, session) -> None:
        """Route the pentest and RCE journals onto the bus, once per session.

        Both journals are written on worker threads — a ``pb_act`` runs on the
        browser thread, an ``rce_exec`` on a worker — so the callback must not
        touch the socket. It publishes to the bus, which hands the event to the
        loop; the pump does the rest.

        Idempotent: ``subscribe`` is on the session, not the pane, and a second
        attach would paint every event twice.
        """
        pb = self._pentest(session)
        if pb is not None and not getattr(pb, "_web_hooked", False):
            setattr(pb, "_web_hooked", True)

            def on_pb(event) -> None:
                payload = (event.to_dict() if hasattr(event, "to_dict")
                           else dict(event))
                self.publish(session, {"type": "pentest_event",
                                       "event": payload})

            try:
                pb.subscribe(on_pb)
            except Exception:  # noqa: BLE001
                setattr(pb, "_web_hooked", False)

        manager = self._rce(session)
        if manager is not None and not getattr(manager, "_web_hooked", False):
            setattr(manager, "_web_hooked", True)

            def on_rce(event) -> None:
                payload = (event.to_dict() if hasattr(event, "to_dict")
                           else dict(event))
                self.publish(session, {"type": "rce_event", "event": payload})

            try:
                manager.subscribe(on_rce)
            except Exception:  # noqa: BLE001
                setattr(manager, "_web_hooked", False)

    # ---- the live terminal ------------------------------------------------
    #
    # The model runs `feroxbuster` and the operator wants to watch it, not read
    # about it afterwards. The tool layer reads the command's pipes as they
    # fill and hands each chunk to a sink; this is the sink. It turns the chunk
    # into a bus event, so the browser paints the line the moment the command
    # printed it — the same contract the pentest and RCE journals have, for the
    # same reason.

    def attach_shell(self, session) -> None:
        """Make sure *session* has a shell list and a sink slot.

        Idempotent. The sink itself is installed by :meth:`shell_begin` — it is
        the running command's own ``feed`` method, so there is no ambiguity
        about which stream a chunk belongs to even if two commands somehow
        overlapped.
        """
        if getattr(session, "shells", None) is None:
            session.shells = []
        if not hasattr(session, "shell_lock"):
            session.shell_lock = threading.Lock()

    def shell_begin(self, session, command: str) -> ShellStream:
        """A ``bash`` call is starting. Returns the stream the sink feeds."""
        self.attach_shell(session)
        ident = uuid.uuid4().hex[:8]
        stream = ShellStream(ident, command, session, self)
        with session.shell_lock:
            session.shells.append(stream)
            # Keep the tail: a long engagement runs hundreds of commands and
            # the pane shows the newest few.
            while len(session.shells) > SHELL_HISTORY:
                session.shells.pop(0)
        # The tool layer reads this at the moment the command runs, so a
        # session that has never had a turn has no sink and behaves exactly as
        # it did before this existed.
        session.cfg._shell_sink = stream.feed  # type: ignore[attr-defined]
        self.publish(session, {"type": "shell_start", "id": ident,
                               "command": command,
                               "started": stream.started})
        return stream

    def shell_finish(self, session, stream: ShellStream, exit_code,
                     timed_out: bool = False, denied: bool = False,
                     cancelled: bool = False) -> None:
        """The command is over. Detach the sink and tell the pane."""
        stream.finish(exit_code, timed_out, denied, cancelled)
        if getattr(session.cfg, "_shell_sink", None) == stream.feed:
            session.cfg._shell_sink = None  # type: ignore[attr-defined]

    def shells_snapshot(self, session) -> list[dict]:
        """Every shell this session has run, newest last, for a cold tab."""
        shells = getattr(session, "shells", None) or []
        return [s.public() for s in shells]

    # ---- the bug-hunt console ---------------------------------------------
    #
    # `/bug-hunt` is the one command in the TUI that is not a turn: it runs its
    # own agents, its own planner and its own recon, and it streams a whole
    # vocabulary of `hunt_*` events that the web front-end had no arm for. The
    # console is the web's answer to the TUI's wave view — a target form, a
    # spider web of the ten agents, a tracker, and the campaign store on disk.
    #
    # What lives here is the *engine* half: starting a campaign, stopping it,
    # and the snapshot a cold tab paints from. The events themselves are the
    # engine's own and are published verbatim, exactly as a turn's are.

    def _hunt_mod(self):
        """The hunt engine, or None if it cannot load."""
        try:
            from .. import hunt as hunt_mod
            return hunt_mod
        except Exception:  # noqa: BLE001 - a broken import must not kill the UI
            return None

    def _hunt_agent_factory(self, cfg, **kw):
        """Build a hunt agent. The seam tests replace to stub the model."""
        return Agent(cfg, permission_handler=self.request_permission, **kw)

    def hunt_snapshot(self, session) -> dict:
        """The console's cold-start state: the live campaign and the store.

        ``live`` is the campaign in flight for *this* session, or None. It is
        read off the session's own ``hunt_run``, so a tab that opens mid-wave
        paints the wave that is actually running rather than an empty panel —
        the same contract the pentest and RCE snapshots have.
        """
        from . import huntview

        live = None
        run = getattr(session, "hunt_run", None)
        if run is not None:
            live = {
                "target": getattr(run, "target", ""),
                "directory": str(getattr(run, "directory", "")),
                "wave": int(getattr(run, "wave", 0) or 0),
                "stopping": bool(getattr(session, "hunt_stopping", False)),
                "findings": [self._hunt_finding_dict(f)
                             for f in getattr(run, "findings", []) or []],
            }
        try:
            store = huntview.campaigns(session.cfg.state_dir)
        except Exception:  # noqa: BLE001 - a broken store must not 500 the tab
            store = []
        return {"ok": True, "kind": "hunt", "live": live, "campaigns": store}

    def _hunt_finding_dict(self, f) -> dict:
        """One finding as the console's JSON, from a ``hunt.Finding``."""
        return {
            "wave": int(getattr(f, "wave", 0) or 0),
            "agent": str(getattr(f, "agent", "") or ""),
            "title": str(getattr(f, "title", "") or ""),
            "severity": str(getattr(f, "severity", "info") or "info"),
            "asset": str(getattr(f, "asset", "") or ""),
            "summary": str(getattr(f, "summary", "") or ""),
            "evidence": str(getattr(f, "evidence", "") or ""),
            "remediation": str(getattr(f, "remediation", "") or ""),
            "carried": bool(getattr(f, "carried", False)),
        }

    def hunt_campaign(self, session, scope: str) -> dict:
        """One campaign off disk, for the report panel. Blocking — off the loop."""
        from . import huntview

        try:
            found = huntview.campaign(session.cfg.state_dir, scope)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "kind": "hunt_campaign",
                    "error": f"{type(e).__name__}: {e}"}
        if found is None:
            return {"ok": False, "kind": "hunt_campaign",
                    "error": f"no campaign called {scope!r}"}
        return {"ok": True, "kind": "hunt_campaign", **found}

    def hunt_start(self, session, target: str, *, fresh: bool = False,
                   loop: bool = False, wave: int | None = None) -> dict:
        """Start a ``/bug-hunt`` campaign in *session*. Returns a result dict.

        The same engine call the TUI's ``/bug-hunt`` makes — ``hunt.run_hunt``
        with the session's own stop event and run object — so a campaign
        started from the browser and one started from the terminal are the same
        campaign, in the same directory, with the same events.

        Refused while the session is busy, for the same reason the TUI refuses
        it: a hunt streams into the same transcript a turn does, and two
        streams in one transcript is a transcript nobody can read.
        """
        hunt_mod = self._hunt_mod()
        if hunt_mod is None:
            return {"ok": False, "error": "the hunt engine is not available"}
        target = (target or "").strip()
        if not target:
            return {"ok": False, "error": "a target is required"}
        if self.busy(session):
            return {"ok": False, "error": "harness is busy — cancel first"}
        try:
            directory = hunt_mod.case_dir(session.cfg, target)
        except ValueError as e:
            return {"ok": False, "error": str(e)}

        # The run object is built here and handed to `run_hunt` rather than
        # built inside it, so `/stop-hunt` and the snapshot have something to
        # act on *while* the campaign is running — `run_hunt` returns only when
        # it is over, which is far too late to be told to stop.
        run = hunt_mod.HuntRun(target=target, directory=directory)
        session.hunt_run = run
        session.hunt_target = target
        session.hunt_dir = directory
        session.hunt_stopping = False
        session.hunt_tokens = (0, 0, 0.0)
        session.hunt_summary_queued = False
        stop = asyncio.Event()
        session.hunt_stop = stop
        self._hunt_stops[session.uid] = stop

        task = asyncio.create_task(
            self._run_hunt(session, run, target, stop,
                           fresh=fresh, loop=loop, wave=wave),
            name=f"zim-hunt-{session.uid}")
        self._tasks[session.uid] = task
        self.broadcast_sessions()
        return {"ok": True, "kind": "hunt_started", "target": target,
                "directory": str(directory),
                "wave": hunt_mod.next_wave_number(directory)}

    async def _run_hunt(self, session, run, target: str, stop,
                        *, fresh: bool = False, loop: bool = False,
                        wave: int | None = None) -> None:
        """The campaign worker: recon, then wave(s), then the closing notice.

        Shaped like ``_run_turn`` — busy flag, an event sink, a finally that
        restores idle state — because the console treats a campaign as a long
        turn: the transcript shows its findings, the rail says HACKING, and the
        stop button ends it.
        """
        hunt_mod = self._hunt_mod()
        session.busy = True
        session.cancelled = False
        started = time.monotonic()
        self.attach_panes(session)
        self.attach_shell(session)
        self.publish(session, {"type": "hunt_begin", "target": target,
                               "directory": str(run.directory),
                               "wave": hunt_mod.next_wave_number(run.directory)
                               if hunt_mod else 0})
        self.broadcast_sessions()

        async def on_event(ev: dict) -> None:
            if session.cancelled:
                return
            self._note_hunt_event(session, ev)
            self.publish(session, ev)

        try:
            with sessions_mod.in_session(session.uid):
                await hunt_mod.run_hunt(
                    session.cfg, target,
                    on_event=on_event,
                    agent_factory=self._hunt_agent_factory,
                    stop=stop,
                    summary_flag=lambda: bool(session.hunt_summary_queued),
                    run=run,
                    fresh=fresh,
                    wave_number=wave,
                    loop=loop,
                )
        except asyncio.CancelledError:
            self.sys(session, "hunt interrupted", level="warn")
            raise
        except Exception as e:  # noqa: BLE001
            self.publish(session, {"type": "error",
                                   "message": f"hunt failed: {type(e).__name__}: {e}"})
        finally:
            session.busy = False
            session.hunt_run = None
            session.hunt_stopping = False
            self._hunt_stops.pop(session.uid, None)
            self._tasks.pop(session.uid, None)
            self.publish(session, {
                "type": "hunt_closed",
                "target": target,
                "directory": str(run.directory),
                "seconds": round(time.monotonic() - started, 2),
                "findings": len([f for f in run.findings if not f.carried]),
                "carried": len([f for f in run.findings if f.carried]),
                "waves": len(run.wave_records) or run.wave,
            })
            self.broadcast_sessions()

    def _note_hunt_event(self, session, ev: dict) -> None:
        """Bookkeeping the client should not have to do."""
        etype = ev.get("type")
        if etype == "hunt_wave_end":
            tokens = getattr(session, "hunt_tokens", (0, 0, 0.0))
            session.hunt_tokens = (
                tokens[0] + int(ev.get("input") or 0),
                tokens[1] + int(ev.get("output") or 0),
                tokens[2] + float(ev.get("cost") or 0.0),
            )
        elif etype == "hunt_end":
            # The campaign is over. Tell the main agent where it landed, the
            # same notice the TUI's `_register_hunt` buffers — a hunt runs on
            # its own agents, so without this "save the findings" reaches an
            # agent with no idea a campaign happened.
            directory = ev.get("directory") or ""
            if directory and session.agent is not None:
                try:
                    session.agent.notice(
                        f"[hunt] A /{ev.get('command') or 'bug-hunt'} campaign "
                        f"just ended against {getattr(session, 'hunt_target', '') or 'the target'}.\n"
                        f"directory: {directory}\n"
                        f"waves: {ev.get('wave', 0)} · findings: "
                        f"{ev.get('findings', 0)} · reports saved: "
                        f"{ev.get('saved', 0)}\n"
                        "Everything the campaign recorded — the findings, the "
                        "recon notes and each wave's plan — is in that "
                        "directory. Use the hunt_findings tool, or read_file on "
                        "a path under it, before saying nothing was found.")
                except Exception:  # noqa: BLE001
                    pass

    def hunt_stop(self, session) -> dict:
        """End this session's campaign. Works while the wave is mid-flight.

        The stop event is the engine's own: ``run_hunt`` races it against the
        wave, so the in-flight agents are cancelled rather than waited out.
        """
        stop = self._hunt_stops.get(session.uid)
        run = getattr(session, "hunt_run", None)
        if stop is None and run is None:
            return {"ok": False, "error": "no hunt is running"}
        if stop is not None:
            stop.set()
        session.hunt_stopping = True
        self.publish(session, {"type": "hunt_stopping",
                               "target": getattr(run, "target", "")})
        return {"ok": True, "kind": "hunt_stopping"}

    def hunt_summary(self, session) -> dict:
        """Ask for the closing report. Queued mid-wave, written when idle.

        Mid-campaign this only sets the flag ``run_hunt`` polls at the next
        wave boundary — a second turn streaming into the same transcript would
        corrupt the one already running. With no campaign live it writes the
        report straight from the archived findings.
        """
        hunt_mod = self._hunt_mod()
        if hunt_mod is None:
            return {"ok": False, "error": "the hunt engine is not available"}
        if getattr(session, "hunt_run", None) is not None:
            session.hunt_summary_queued = True
            return {"ok": True, "kind": "hunt_summary_queued",
                    "wave": int(getattr(session.hunt_run, "wave", 0) or 0)}
        directory = getattr(session, "hunt_dir", None)
        if directory is None or not Path(directory).is_dir():
            return {"ok": False, "error": "no hunt has run in this session yet"}
        run = hunt_mod.load_run(Path(directory))
        if run is None:
            return {"ok": False, "error": f"no findings archived in {directory}"}
        return {"ok": True, "kind": "hunt_summary_ready",
                "directory": str(directory),
                "findings": len(run.findings),
                "waves": len(run.wave_records) or run.wave}

    def pentest_act(self, session, action: str, **kw) -> dict:
        """An operator action on the shared browser — a click, a goto, a reload.

        Blocking: it is a browser round-trip. The caller runs it off the loop.
        The journal event it records reaches the pane through the subscription,
        so nothing is painted here.
        """
        pb = self._pentest(session)
        if pb is None:
            return {"ok": False, "error": "the pentest browser is not available"}
        action = (action or "").strip().lower()
        if not action:
            return {"ok": False, "error": "no action given"}
        try:
            if action == "goto":
                url = str(kw.get("url") or "").strip()
                if not url:
                    return {"ok": False, "error": "a url is required"}
                pb.open(url, wait_ms=600)
            else:
                pb.act(action, x=kw.get("x"), y=kw.get("y"),
                       mark=kw.get("mark"), text=str(kw.get("text") or ""),
                       key=str(kw.get("key") or ""), dy=int(kw.get("dy") or 0),
                       source="operator")
        except Exception as e:  # noqa: BLE001 - a failed click must not kill the pane
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        # The picture is the pane's input device, so a click that changed the
        # page has to change the picture. The model's own `pb_see` refreshes
        # it; an operator click does not go through `pb_see`, so the pane asks
        # for a fresh shot here. Nothing is recorded — this is a repaint, not
        # an action, and a journal full of `see:` lines the operator never
        # asked for is a journal that hides the model's.
        shot = ""
        try:
            shot = pb.refresh_shot() or ""
        except Exception:  # noqa: BLE001 - a failed repaint must not kill the pane
            shot = ""
        return {"ok": True, "kind": "pentest_acted", "action": action,
                "shot": shot}

    def pentest_close(self, session) -> dict:
        """Close the shared browser. The journal is kept."""
        pb = self._pentest(session)
        if pb is None:
            return {"ok": False, "error": "the pentest browser is not available"}
        try:
            pb.close()
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        return {"ok": True, "kind": "pentest_closed"}

    def rce_exec(self, session, command: str, session_id: str = "",
                 timeout: int = 30) -> dict:
        """Run a command on the target through the shared RCE session.

        Blocking — a webshell round-trip or a reverse-shell read. The caller
        runs it off the loop. The journal event reaches the pane through the
        subscription, so the operator sees the same output the model would.
        """
        manager = self._rce(session)
        if manager is None:
            return {"ok": False, "error": "the RCE manager is not available"}
        command = (command or "").strip()
        if not command:
            return {"ok": False, "error": "no command given"}
        try:
            result = manager.execute(session.cfg, command,
                                     session_id=session_id,
                                     timeout=timeout, source="operator")
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        return {"ok": True, "kind": "rce_ran", "session": result.session,
                "exit": result.exit, "output": result.output,
                "error": bool(result.error)}

    def rce_select(self, session, session_id: str) -> dict:
        """Make *session_id* the current RCE session."""
        manager = self._rce(session)
        if manager is None:
            return {"ok": False, "error": "the RCE manager is not available"}
        try:
            found = manager.select(session_id)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        return {"ok": True, "kind": "rce_selected", "session": found}

    def rce_close(self, session, session_id: str = "") -> dict:
        """Close one RCE session (or the current one)."""
        manager = self._rce(session)
        if manager is None:
            return {"ok": False, "error": "the RCE manager is not available"}
        try:
            manager.close(session_id, source="operator")
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        return {"ok": True, "kind": "rce_closed", "session_id": session_id}

    def set_think(self, session, on: bool) -> dict:
        session.cfg.show_thinking = bool(on)
        return {"ok": True, "show_thinking": bool(on)}

    def clear(self, session) -> dict:
        session.agent.clear()
        self.publish(session, {"type": "cleared"})
        return {"ok": True}

    async def compact(self, session) -> dict:
        ok, note = await session.agent.compact()
        self.publish(session, {"type": "compacted", "ok": ok, "note": note})
        return {"ok": ok, "note": note}

    # ---- slash commands ---------------------------------------------------
    def command(self, session, text: str) -> dict:
        """Run a slash command. Returns a payload the client renders.

        Deliberately a small, honest set: the commands that make sense without
        a terminal. Anything that needs a pane (``/rce``, ``/pentest-browser``,
        ``/zimsuite``) is answered with a pointer rather than a silent no-op,
        because a command that appears to work and does nothing is worse than
        one that says where it lives.
        """
        parts = text[1:].split()
        cmd = parts[0].lower() if parts else "help"
        args = parts[1:]

        if cmd == "help":
            return {"ok": True, "kind": "help", "groups": _help_groups()}
        if cmd == "clear":
            return self.clear(session)
        if cmd == "mode":
            if not args:
                return {"ok": True, "kind": "modes",
                        "current": session.cfg.mode,
                        "modes": {k: {"label": v["label"],
                                      "blurb": v["blurb"]}
                                  for k, v in MODES.items()}}
            return self.set_mode(session, args[0])
        if cmd == "model":
            if not args:
                models = sources_mod.models_for(session.cfg.base_url) or ()
                return {"ok": True, "kind": "models",
                        "current": session.cfg.model,
                        "models": list(models)}
            return self.set_model(session, args[0])
        if cmd == "models":
            # `/models [source]` — the free models of an upstream, fetched
            # live. The TUI has had this command for every source; the web
            # front-end did not, so the only way to see what an upstream
            # actually offers for nothing was to open the model panel and read
            # a list that is not filtered to free.
            #
            # The fetch is a network round-trip, so this answers a *pending*
            # kind and the server runs the fetch off the event loop — the same
            # shape `/compact` uses. `models_pending` is what the server
            # dispatches on; the answer that follows is `kind: "models"`, which
            # the client already knows how to render.
            key = args[0].strip().lower() if args else ""
            if not key:
                key = sources_mod.active_key(session.cfg.base_url) or ""
            if not key:
                return {"ok": False, "error": (
                    "this endpoint is not a known upstream — /source lists "
                    "them, or name one: /models antseed")}
            key = {"zro-moonmath": "moonmath", "zro-moonmatch": "moonmath",
                   "zro": "moonmath"}.get(key, key)
            if key not in sources_mod.BUILTIN_KEYS and key not in sources_mod.SOURCE_LABELS:
                return {"ok": False, "error": f"unknown upstream: {key}"}
            return {"ok": True, "kind": "models_pending", "key": key}
        if cmd == "source":
            if not args:
                return {"ok": True, "kind": "sources",
                        "current": (sources_mod.active_key(session.cfg.base_url)
                                    or "custom"),
                        "sources": sources_mod.source_catalog(
                            session.cfg.base_url)}
            return self.set_source(session, args[0])
        if cmd == "effort":
            if not args:
                return {"ok": True, "kind": "effort",
                        "current": session.cfg.reasoning_effort,
                        "levels": list(effort_mod.LEVEL_ORDER)}
            return self.set_effort(session, args[0])
        if cmd == "theme":
            if not args:
                return {"ok": True, "kind": "themes",
                        "current": self.theme_name,
                        "themes": list(theme_mod.THEME_NAMES),
                        "suggestions": list(theme_mod.THEME_SUGGESTIONS)}
            return self.set_theme(" ".join(args))
        if cmd == "think":
            return self.set_think(session, not session.cfg.show_thinking)
        if cmd == "cost":
            a = session.agent
            return {"ok": True, "kind": "cost", "data": {
                "model": session.cfg.display_model,
                "turns": a.turn_count,
                "input_tokens": a.session_input_tokens,
                "output_tokens": a.session_output_tokens,
                "cost": a.session_cost,
                "last_turn": a.last_turn_cost,
            }}
        if cmd == "todos":
            return {"ok": True, "kind": "todos",
                    "todos": list(session.agent.todos)}
        if cmd == "sessions":
            return {"ok": True, "kind": "sessions",
                    "sessions": self.sessions_payload(),
                    "active": self.book.shown().uid}
        if cmd == "new-session":
            return self.new_session(" ".join(args))
        if cmd == "session":
            if not args:
                return {"ok": True, "kind": "sessions",
                        "sessions": self.sessions_payload(),
                        "active": self.book.shown().uid}
            found = self.book.by_name(" ".join(args))
            if found is None:
                return {"ok": False, "error": f"no session called {args[0]!r}"}
            return self.switch_session(found.uid)
        if cmd == "rename-session":
            return self.rename_session(session.uid, " ".join(args))
        if cmd == "close-session":
            target = session
            if args:
                found = self.book.by_name(" ".join(args))
                if found is None:
                    return {"ok": False, "error": f"no session called {args[0]!r}"}
                target = found
            return self.close_session(target.uid)
        if cmd == "scope":
            scope = getattr(session.agent, "scope", None)
            return {"ok": True, "kind": "scope", "data": {
                "armed": bool(scope and scope.armed),
                "allow": str(session.cfg.allow_path or ""),
                "deny": str(session.cfg.deny_path or ""),
            }}
        if cmd == "limits":
            a = session.agent
            window = a.context_window()
            return {"ok": True, "kind": "limits", "data": {
                "context_window": window,
                "compact_threshold": a.compact_threshold(window),
                "output_ceiling": a.output_ceiling(),
                "protocol": a.protocol,
                "endpoint": session.cfg.redacted_endpoint(),
            }}
        if cmd == "memory":
            if args and args[0] == "add":
                fact = self.memory.add("note", " ".join(args[1:]))
                self.memory.save()
                self._refresh_notes(session)
                return {"ok": bool(fact), "kind": "memory",
                        "facts": [f.text for f in self.memory.facts]}
            if args and args[0] == "clear":
                self.memory.clear()
                self.memory.save()
                self._refresh_notes(session)
                return {"ok": True, "kind": "memory", "facts": []}
            return {"ok": True, "kind": "memory",
                    "facts": [f.text for f in self.memory.facts]}
        if cmd == "skills":
            return {"ok": True, "kind": "skills",
                    "skills": [{"name": s.name, "description": s.description}
                               for s in self._skills],
                    "enabled": list(self.skills.enabled)}
        if cmd == "compact":
            return {"ok": True, "kind": "compact_pending"}
        if cmd == "pentest-browser":
            # The pane is a view onto the session the tools drive, so the
            # command opens the drawer and hands back the snapshot. With a URL
            # it also navigates — the same gesture the TUI's command makes.
            self.attach_panes(session)
            url = " ".join(args).strip()
            if url:
                result = self.pentest_act(session, "goto", url=url)
                if not result.get("ok"):
                    return result
            return {"ok": True, "kind": "pentest", **self.pentest_snapshot(session)}
        if cmd == "rce":
            self.attach_panes(session)
            return {"ok": True, "kind": "rce", **self.rce_snapshot(session)}
        if cmd == "bug-hunt":
            # The console's own command. Typed at the prompt it does exactly
            # what the panel's HACK button does — the two are one function, so
            # a campaign started from the keyboard and one started from the
            # form cannot drift apart.
            fresh = any(a in ("--fresh", "-f") for a in args)
            loop = any(a == "--loop" for a in args)
            rest = [a for a in args if a not in ("--fresh", "-f", "--loop")]
            wave: int | None = None
            stripped: list[str] = []
            i = 0
            while i < len(rest):
                arg = rest[i]
                if arg == "--wave" or arg.startswith("--wave="):
                    value = (arg.partition("=")[2] if "=" in arg
                             else (rest[i + 1] if i + 1 < len(rest) else ""))
                    if "=" not in arg:
                        i += 1
                    if not value.isdigit() or int(value) < 1:
                        return {"ok": False, "error": (
                            "--wave takes a wave number of 1 or more — wave 0 "
                            "is recon and has no briefs to run")}
                    wave = int(value)
                else:
                    stripped.append(arg)
                i += 1
            target = " ".join(stripped).strip()
            if not target:
                return {"ok": False, "error": (
                    "/bug-hunt <target> — recon, then the next wave of 10 "
                    "agents. Flags: --fresh, --wave N, --loop")}
            return self.hunt_start(session, target, fresh=fresh, loop=loop,
                                   wave=wave)
        if cmd == "stop-hunt":
            return self.hunt_stop(session)
        if cmd == "summary-hunt":
            return self.hunt_summary(session)
        if cmd == "findings":
            return {"ok": True, "kind": "hunt", **self.hunt_snapshot(session)}
        if cmd in ("zimsuite", "osint",
                   "leadgen", "shodan-search", "ad", "crack", "payload",
                   "phish", "reverse-engineer", "image-gen", "clip",
                   "obfuscate", "scope-validator", "report-bug-hunt", "usage",
                   "update", "mcp", "connect", "voice", "discord-rpc", "rain",
                   "panes", "save", "load", "exit"):
            return {"ok": False, "error": (
                f"/{cmd} is not wired into the web front-end yet — it needs a "
                "pane or a terminal. The TUI has it: run `zimzilla` without "
                "--web.")}
        return {"ok": False, "error": f"unknown command: /{cmd}"}

    # ---- shutdown ---------------------------------------------------------
    async def shutdown(self) -> None:
        for session in list(self.book):
            self.cancel_turn(session)
        for task in list(self._tasks.values()):
            if not task.done():
                task.cancel()
        for fut in list(self._perms.values()):
            if not fut.done():
                fut.set_result("no")
        self._perms.clear()


def _version() -> str:
    try:
        from .. import __version__
        return __version__
    except Exception:  # noqa: BLE001
        return "?"


def _help_groups() -> list[dict]:
    """The command reference, as data.

    A trimmed copy of the TUI's ``HELP_GROUPS`` — the commands that actually
    work here, so the reference never promises something the web front-end
    cannot do.
    """
    return [
        {"key": "session", "label": "SESSION", "blurb": "the session itself",
         "rows": [
             ["/help", "this reference"],
             ["/clear", "wipe the transcript and conversation history"],
             ["/mode [name]", "switch mode: auto | edits | plan | zim | "
                              "danger | uncensored | blackhat"],
             ["/sessions", "list the open sessions"],
             ["/new-session [name]", "open another conversation"],
             ["/session <n|name>", "switch to a session"],
             ["/rename-session <name>", "name the session you are in"],
             ["/close-session [n]", "close a session"],
             ["/scope", "show allow.yaml / out-of-scope.yaml status"],
         ]},
        {"key": "model", "label": "MODEL & THINKING",
         "blurb": "which model answers · and how hard it thinks",
         "rows": [
             ["/model [name]", "show or switch the model"],
             ["/source [name]", "show or switch the upstream"],
             ["/effort [low|medium|high|off]", "how hard the model thinks"],
             ["/think", "toggle showing the model's own reasoning"],
             ["/limits", "context window, round caps, timeouts"],
             ["/compact", "summarise history to free context"],
             ["/cost", "session token and cost breakdown"],
             ["/todos", "the model's todo list"],
             ["/memory [add|clear]", "what ZimZilla remembers about you"],
             ["/skills", "installed skills"],
         ]},
        {"key": "look", "label": "LOOK", "blurb": "the interface",
         "rows": [
             ["/theme [name|colour]", "green | amber | cyan | any colour"],
         ]},
    ]

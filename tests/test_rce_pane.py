"""Regression suite for the RCE pane and the shared remote-command session.

Run:  python tests/test_rce_pane.py

What this pins:

1. **The journal.** ``RCEManager`` records what a webshell answers, tracks the
   working directory, and hands both the operator's and the model's commands
   back through one ordered event stream.
2. **The pane.** It renders that journal, opens on ``show``, refreshes without
   re-opening, resizes, closes, and — the point of the whole feature — paints
   an event that came from the *model* and one that came from the *operator*
   through the same path.
3. **The sharing.** The model's ``rce_exec`` reaches the pane through the
   subscription the app attaches, and the operator's command reaches the model
   through ``Agent._rce_context``. Neither is told what the other did except
   through the manager, so the two can never disagree.
4. **The tools.** ``rce_connect`` / ``rce_exec`` / ``rce_sessions`` /
   ``rce_history`` return the ``meta["rce_pane"]`` descriptor the UI opens on,
   and the acting three are gated exactly as ``bash`` is.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_HOME = Path(tempfile.mkdtemp(prefix="zim-rce-pane-home-"))
os.environ["ZIMZILLA_HOME"] = str(_HOME)

from zimzilla import rce as rce_mod  # noqa: E402
from zimzilla import tools  # noqa: E402
from zimzilla.config import MODES, Config  # noqa: E402
from zimzilla.ui.rcepane import RCEPane  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    RESULTS.append((name, ok, extra))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {extra}")


def _cfg(tmp: Path) -> Config:
    cfg = Config.from_env(workdir=tmp, base_url="https://logfare.ai/v1",
                          api_key="test")
    cfg.state_dir = tmp / "state"
    return cfg


# ---------------------------------------------------------------------------
# A webshell, for real — the manager's transports are blocking HTTP, so a
# stubbed urllib would test the stub. This is a real server on a random port
# that runs the command it is given and prints it the way a webshell does.
# ---------------------------------------------------------------------------

class _Shell(BaseHTTPRequestHandler):
    def log_message(self, *a):  # keep the test output readable
        pass

    def do_GET(self):
        query = parse_qs(urlparse(self.path).query)
        cmd = (query.get("cmd") or [""])[0]
        out = ""
        if cmd:
            import subprocess
            proc = subprocess.run(["/bin/sh", "-c", cmd],
                                  capture_output=True, text=True, timeout=10)
            out = proc.stdout + proc.stderr
        body = ("<html><body><pre>" + out + "</pre></body></html>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _Server:
    """A webshell on 127.0.0.1:<random> for the duration of a `with` block."""

    def __enter__(self):
        self.httpd = HTTPServer(("127.0.0.1", 0), _Shell)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}/shell.php"

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


# ---------------------------------------------------------------------------
# 1 — the manager: journal, cwd, sharing
# ---------------------------------------------------------------------------

def test_manager(tmp: Path) -> None:
    cfg = _cfg(tmp)
    manager = rce_mod.manager_for(cfg)

    check("manager: no session until one is opened", not manager.current)

    with _Server() as shell:
        session = manager.connect_http(cfg, url=shell.url, source="model")
        check("manager: connect opens a session", bool(session.get("id")),
              str(session))
        check("manager: the session is the current one",
              manager.current == session["id"])
        check("manager: the id probe ran and journalled an event",
              any(e.kind == "probe" for e in manager.events))

        out = manager.execute(cfg, "echo zz-ok", source="model")
        check("manager: a command comes back with its output",
              "zz-ok" in out.output, out.output[:120])
        check("manager: the exit status is the remote one", out.exit == 0,
              str(out.exit))

        fail = manager.execute(cfg, "exit 3", source="model")
        check("manager: a non-zero exit is reported", fail.exit == 3,
              str(fail.exit))
        check("manager: a non-zero exit is flagged as an error", fail.error)

        # A standalone `cd` persists for the next HTTP request; a compound one
        # deliberately does not mutate the recorded cwd.
        manager.execute(cfg, f"cd {tmp}", source="model")
        here = manager.execute(cfg, "pwd", source="model")
        check("manager: cd persists across requests",
              str(tmp) in here.output, here.output[:120])
        manager.execute(cfg, "cd /tmp && echo moved", source="model")
        after = manager.execute(cfg, "pwd", source="model")
        check("manager: a compound cd does not move the recorded cwd",
              str(tmp) in after.output, after.output[:120])

        # The operator's command is journalled under its own source, which is
        # what makes it distinguishable from the model's when the model reads
        # the journal back.
        manager.execute(cfg, "echo from-operator", source="operator")
        sources = {e.source for e in manager.events if e.kind == "command"}
        check("manager: operator and model commands are told apart",
              {"model", "operator"} <= sources, str(sources))

    sessions = manager.list_sessions()
    check("manager: the session survives the server going away",
          len(sessions) == 1, str(sessions))
    manager.close(source="model")
    check("manager: close marks it inactive",
          not manager.list_sessions()[0]["active"])


def test_context_polling(tmp: Path) -> None:
    """The model's reader must not re-send what it has already read."""
    cfg = _cfg(tmp)
    manager = rce_mod.manager_for(cfg)

    with _Server() as shell:
        manager.connect_http(cfg, url=shell.url, source="model")
        manager.execute(cfg, "echo one", source="model")
        manager.execute(cfg, "echo two", source="operator")

        # First read: after=0 gets everything, including the sessions header.
        text, newest = manager.context(after=0)
        check("context: the first read carries the journal",
              "echo two" in text and "RCE PANE" in text, text[:200])
        check("context: it returns a sequence to poll from", newest > 0,
              str(newest))

        # Nothing new and a non-zero cursor: empty, not the header again.
        again, newest2 = manager.context(after=newest)
        check("context: a poll with nothing new is empty", again == "",
              again[:120])
        check("context: the cursor does not move on an empty poll",
              newest2 == newest, f"{newest2} vs {newest}")

        # The model reads its own tail after an rce_exec: its own events are
        # filtered out, but the cursor still advances past them — otherwise
        # every later poll would re-send them.
        manager.execute(cfg, "echo model-only", source="model")
        before = newest
        text2, newest3 = manager.context(
            after=before, sources={"operator", "remote"})
        check("context: a source filter drops the model's own events",
              "model-only" not in text2, text2[:200])
        check("context: the cursor advances past filtered events",
              newest3 > before, f"{newest3} vs {before}")
        again2, _ = manager.context(after=newest3,
                                    sources={"operator", "remote"})
        check("context: the next filtered poll is empty", again2 == "",
              again2[:120])

        # A new operator command does arrive through the filter.
        manager.execute(cfg, "echo op-again", source="operator")
        text3, newest4 = manager.context(after=newest3,
                                        sources={"operator", "remote"})
        check("context: an operator command passes the filter",
              "op-again" in text3, text3[:200])
        manager.close(source="model")


# ---------------------------------------------------------------------------
# 2 — the tools
# ---------------------------------------------------------------------------

def test_tools(tmp: Path) -> None:
    names = {s["name"] for s in tools.TOOL_SCHEMAS}
    for name in ("rce_connect", "rce_listen", "rce_exec", "rce_sessions",
                 "rce_history"):
        check(f"tool: {name} is advertised", name in names)
        check(f"tool: {name} is dispatched", name in tools._DISPATCH)

    cfg = _cfg(tmp)

    # A bad URL is refused before any network happens.
    bad = tools.execute("rce_connect", {"url": "not-a-url"}, cfg)
    check("tool: connect refuses a non-URL", bad.is_error, bad.output)
    check("tool: a refused connect still asks for the pane",
          (bad.meta.get("rce_pane") or {}).get("action") == "show",
          str(bad.meta))

    with _Server() as shell:
        got = tools.execute("rce_connect", {"url": shell.url,
                                            "session_id": "t-shell"}, cfg)
        check("tool: connect succeeds against a real webshell",
              not got.is_error, got.output[:200])
        pane = got.meta.get("rce_pane") or {}
        check("tool: connect returns a show descriptor",
              pane.get("action") == "show", str(pane))
        check("tool: the descriptor carries the session",
              (pane.get("session") or {}).get("id") == "t-shell",
              str(pane.get("session")))

        ran = tools.execute("rce_exec", {"command": "echo tool-ok"}, cfg)
        check("tool: exec runs on the target", "tool-ok" in ran.output,
              ran.output[:200])
        check("tool: exec reports its exit in meta", ran.meta.get("exit") == 0,
              str(ran.meta.get("exit")))
        check("tool: exec asks for the pane",
              (ran.meta.get("rce_pane") or {}).get("action") == "show")

        listed = tools.execute("rce_sessions", {"action": "list"}, cfg)
        check("tool: sessions lists the open one", "t-shell" in listed.output,
              listed.output[:200])
        check("tool: a list only refreshes the pane",
              (listed.meta.get("rce_pane") or {}).get("action") == "refresh",
              str(listed.meta))

        hist = tools.execute("rce_history", {"limit": 50}, cfg)
        check("tool: history returns the journal", "tool-ok" in hist.output,
              hist.output[:200])

        closed = tools.execute("rce_sessions", {"action": "close",
                                                "session_id": "t-shell"}, cfg)
        check("tool: close succeeds", not closed.is_error, closed.output)

    # The gate. The three that act on a target are gated like bash; the two
    # that only read are not, for the same reason grep and list_dir are not.
    for name in ("rce_connect", "rce_listen", "rce_exec"):
        check(f"gate: {name} needs permission", tools.needs_permission(name))
    for name in ("rce_sessions", "rce_history"):
        check(f"gate: {name} is ungated", not tools.needs_permission(name))

    # No shipped mode leaves an acting rce tool merely gated: each mode either
    # auto-approves it or denies it outright. A permission modal per remote
    # command would make the pane unusable — the same invariant pinned for
    # bash in test_phase4.
    for mode, policy in MODES.items():
        auto = policy.get("auto", set())
        deny = policy.get("deny", set())
        unclassified = ({"rce_connect", "rce_listen", "rce_exec"}
                        - auto - deny)
        check(f"gate: {mode} mode classifies every acting rce tool",
              not unclassified, str(sorted(unclassified)))
    check("gate: plan denies the rce tools",
          {"rce_connect", "rce_listen", "rce_exec"} <= MODES["plan"]["deny"])
    check("gate: auto auto-approves them",
          {"rce_connect", "rce_exec"} <= MODES["auto"]["auto"])

    # The preview the modal would show names the command, not a JSON dump.
    prev = tools.build_preview("rce_exec", {"command": "id"}, cfg)
    check("gate: the exec preview is a command preview",
          prev.kind == "command" and "id" in prev.body, f"{prev.kind} {prev.body}")
    prev2 = tools.build_preview("rce_connect", {"url": "http://x/y.php"}, cfg)
    check("gate: the connect preview shows the url",
          "http://x/y.php" in prev2.body, prev2.body)


# ---------------------------------------------------------------------------
# 3 — the pane widget
# ---------------------------------------------------------------------------

async def test_pane(tmp: Path) -> None:
    from zimzilla.ui.app import ZimZillaApp

    cfg = _cfg(tmp)
    cfg.boot_rain = False
    app = ZimZillaApp(cfg)
    async with app.run_test(size=(150, 45)) as pilot:
        app.pop_screen()
        await pilot.pause()
        pane = app.query_one(RCEPane)
        check("pane: it starts hidden", not pane.has_class("visible"))

        session = {"id": "p1", "kind": "http", "target": "http://t/shell.php",
                   "cwd": "/var/www", "active": True}
        pane.show(session)
        await pilot.pause()
        check("pane: show makes it visible", pane.has_class("visible"))
        check("pane: the header carries the session id",
              "p1" in pane.header_text(), pane.header_text())

        # Both sources land through the same path — that is the feature.
        pane.note_event({"seq": 1, "session": "p1", "kind": "command",
                         "source": "operator", "text": "whoami", "exit": None})
        pane.note_event({"seq": 2, "session": "p1", "kind": "result",
                         "source": "operator", "text": "www-data", "exit": 0})
        pane.note_event({"seq": 3, "session": "p1", "kind": "command",
                         "source": "model", "text": "id", "exit": None})
        pane.note_event({"seq": 4, "session": "p1", "kind": "result",
                         "source": "model", "text": "uid=33(www-data)", "exit": 0})
        await pilot.pause()
        painted = "\n".join(str(l.plain) for ev in pane.events
                            for l in pane.render_event(ev))
        check("pane: the operator's command is painted", "whoami" in painted,
              painted[:200])
        check("pane: the model's command is painted", "id" in painted)
        check("pane: an operator entry is tagged as the operator's",
              "operator" in painted, painted[:200])
        check("pane: a model entry is tagged as the model's",
              "model" in painted)
        check("pane: the output is painted, not just the command",
              "www-data" in painted)
        check("pane: the exit status is shown", "exit 0" in painted,
              painted[:300])

        # A non-zero exit is painted in the error colour, which is how a
        # failed remote command is legible without reading the number.
        t = pane.render_event({"kind": "result", "source": "model",
                               "text": "boom", "exit": 2, "error": True})
        check("pane: a failed command renders", any("boom" in str(l.plain)
                                                   for l in t))
        check("pane: a failed command shows its exit", "exit 2" in
              "".join(str(l.plain) for l in t))

        # A reverse shell has no exit channel: the badge must not invent one.
        t2 = pane.render_event({"kind": "output", "source": "remote",
                                "text": "asynchronous output"})
        blob = "".join(str(l.plain) for l in t2)
        check("pane: async reverse-shell output renders", "asynchronous" in blob)
        check("pane: reverse output has no invented exit status",
              "exit" not in blob, blob)

        # Resize and close.
        before = pane._width
        pane.action_wider()
        check("pane: it can grow", pane._width > before, str(pane._width))
        pane.action_narrower()
        check("pane: it clamps at the minimum",
              pane._width >= RCEPane.MIN_WIDTH, str(pane._width))
        pane.action_close()
        await pilot.pause()
        check("pane: close hides it", not pane.has_class("visible"))

        # The model's route: the actual tool_result event branch. A tool result
        # carrying meta["rce_pane"] must reopen the pane and repaint its
        # journal from the manager — not just from the meta.
        manager = rce_mod.manager_for(cfg)
        manager._record("p1", "command", "operator", "ls -la", command="ls -la")
        await app._handle_event({
            "type": "tool_result", "name": "rce_connect",
            "args": {"url": "http://t/shell.php"}, "id": "t1",
            "output": "session opened", "is_error": False,
            "meta": {"rce_pane": {"action": "show", "session": session}},
            "diff": None,
        })
        await pilot.pause()
        check("pane: a tool result opens it", pane.has_class("visible"))
        check("pane: the tool's session is shown",
              pane.session.get("id") == "p1", str(pane.session))
        out = "\n".join(s.text for s in app.query_one("#transcript").lines)
        check("pane: the transcript says the session opened",
              "rce session p1" in out, out[-300:])

        # A refresh-only result must not re-open the pane the operator closed.
        pane.action_close()
        await pilot.pause()
        await app._handle_event({
            "type": "tool_result", "name": "rce_sessions",
            "args": {"action": "list"}, "id": "t2",
            "output": "[]", "is_error": False,
            "meta": {"rce_pane": {"action": "refresh"}}, "diff": None,
        })
        await pilot.pause()
        check("pane: a refresh does not undo the operator closing it",
              not pane.has_class("visible"))

        # The operator typing into the pane posts the message the app handles.
        received: list[str] = []
        original_post = pane.post_message

        def capture(event) -> None:
            if isinstance(event, RCEPane.Submitted):
                received.append(event.command)
            original_post(event)

        pane.post_message = capture  # type: ignore[assignment]
        from textual.widgets import Input
        field = pane.query_one("#rce-input", Input)
        field.value = "  uptime  "
        pane.on_input_submitted(Input.Submitted(field, "  uptime  "))
        await pilot.pause()
        check("pane: enter posts a Submitted message",
              received == ["uptime"], str(received))
        check("pane: the field is cleared after enter", field.value == "")


# ---------------------------------------------------------------------------
# 4 — the sharing: model → pane, operator → model
# ---------------------------------------------------------------------------

def test_operator_command_reaches_model(tmp: Path) -> None:
    """The operator's command must arrive in the model's next prompt."""
    from zimzilla.agent import Agent

    cfg = _cfg(tmp)
    manager = rce_mod.manager_for(cfg)
    manager._record("s1", "command", "operator", "whoami", command="whoami")
    manager._record("s1", "result", "operator", "www-data", command="whoami",
                    exit=0)

    agent = Agent(cfg)
    text = agent._rce_context()
    check("share: the model is told what the operator ran",
          "whoami" in text and "www-data" in text, text[:200])
    check("share: the model is told whose command it was",
          "source=operator" in text, text[:200])
    check("share: the block names the pane",
          "RCE PANE" in text, text[:80])

    # Read once, not twice: a second read with nothing new is empty.
    check("share: the journal is read once", agent._rce_context() == "")

    # The model's own rce_exec output must not come back through this channel.
    manager._record("s1", "command", "model", "id", command="id")
    manager._record("s1", "result", "model", "uid=33", command="id", exit=0)
    agent._rce_mark_seen()
    check("share: the model's own command is not re-sent",
          agent._rce_context() == "")

    # ...but a fresh operator command after that still arrives.
    manager._record("s1", "command", "operator", "hostname", command="hostname")
    manager._record("s1", "result", "operator", "box1", command="hostname",
                    exit=0)
    text2 = agent._rce_context()
    check("share: a later operator command still arrives",
          "hostname" in text2 and "box1" in text2, text2[:200])


def test_pane_sees_tool_events(tmp: Path) -> None:
    """The app's subscription paints what the model's tool just did."""
    cfg = _cfg(tmp)
    manager = rce_mod.manager_for(cfg)
    seen: list[dict] = []
    manager.subscribe(lambda e: seen.append(e.to_dict()))

    with _Server() as shell:
        manager.connect_http(cfg, url=shell.url, source="model")
        manager.execute(cfg, "echo painted", source="model")
        manager.close(source="model")

    kinds = [e["kind"] for e in seen]
    check("share: every journal event reaches a subscriber",
          "session" in kinds and "command" in kinds and "result" in kinds,
          str(kinds))
    check("share: the output is in the stream",
          any("painted" in (e.get("text") or "") for e in seen),
          str([e.get("text") for e in seen])[:200])


# ---------------------------------------------------------------------------
# 5 — wiring
# ---------------------------------------------------------------------------

def test_wiring() -> None:
    app = (ROOT / "zimzilla" / "ui" / "app.py").read_text(encoding="utf-8")
    pane = (ROOT / "zimzilla" / "ui" / "rcepane.py").read_text(encoding="utf-8")
    agent = (ROOT / "zimzilla" / "agent.py").read_text(encoding="utf-8")
    check("wiring: the pane is in the layout",
          "yield RCEPane(self.palette)" in app)
    check("wiring: a tool result can open it", "rce_pane" in app)
    check("wiring: the operator's submit is handled",
          "on_rce_pane_submitted" in app)
    check("wiring: the subscription is attached", "_rce_attach_subscription" in app)
    check("wiring: /rce is a command", '"rce": lambda a: self._cmd_rce(a)' in app)
    check("wiring: /rce is in /help", "/rce [sessions]" in app)
    check("wiring: the widget has an input row", 'id="rce-input"' in pane)
    check("wiring: the widget can resize", "action_wider" in pane)
    check("wiring: dragging the edge resizes", "RESIZE_GUTTER" in pane)
    check("wiring: the model reads the journal", "_rce_context" in agent)
    check("wiring: the model's tool output is marked read",
          "_rce_mark_seen" in agent)
    check("wiring: the prompt tells the model the pane is shared",
          "RCE_PROMPT" in agent and "shared" in agent)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="zim-rce-pane-") as td:
        tmp = Path(td)
        test_manager(tmp)
        test_context_polling(tmp)
        test_tools(tmp)
        asyncio.run(test_pane(tmp))
        test_operator_command_reaches_model(tmp)
        test_pane_sees_tool_events(tmp)
        test_wiring()
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())

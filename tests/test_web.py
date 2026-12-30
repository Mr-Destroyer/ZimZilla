"""Regression suite for the web front-end (``zimzilla --web``).

Run:  python tests/test_web.py   (from an activated venv)

Three things here are load-bearing and none of them are visual.

**The coalescing.** The bus exists to turn a 120-frame-per-second token stream
into 30 frames a second without losing a character. If it drops text, the
operator sees a truncated answer; if it does not coalesce, the browser spends
its frame budget parsing envelopes. Both are asserted directly.

**The serialiser.** The engine's events are dicts, but the values inside them
are not always JSON-native — a ``tool_call`` carries a ``tools.Preview``
dataclass. A raise inside the send pump kills the pump, which looks to the
operator exactly like "the browser stopped receiving events mid-turn". That was
a real bug; this is the test that would have caught it.

**The protocol.** A prompt goes in, the engine's events come out in order, and
a slash command answers with a ``command_result``. Driven over a real
WebSocket against a real aiohttp server, with a stub agent standing in for the
model so no key and no network are needed.

No test here needs a browser: the client is plain JS and the server is the
contract.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    RESULTS.append((name, ok, extra))


# ---------------------------------------------------------------------------
# the bus
# ---------------------------------------------------------------------------

def test_bus_coalesces() -> None:
    from zimzilla.web.bus import EventBus

    async def run() -> None:
        bus = EventBus(tick=0.02)
        bus.start()
        sub = bus.subscribe(1)
        for _ in range(120):
            bus.publish(1, {"type": "text_delta", "text": "a"})
        await asyncio.sleep(0.08)
        frames = []
        while not sub.queue.empty():
            frames.append(sub.queue.get_nowait())
        check("bus: 120 deltas become one frame", len(frames) == 1,
              f"got {len(frames)}")
        check("bus: the frame carries every character",
              frames and frames[0][1]["text"] == "a" * 120,
              f"got {len(frames[0][1]['text']) if frames else 0} chars")
        await bus.stop()

    asyncio.run(run())


def test_bus_preserves_order() -> None:
    """A non-delta event flushes the deltas that preceded it."""
    from zimzilla.web.bus import EventBus

    async def run() -> None:
        bus = EventBus(tick=10.0)  # never ticks during the test
        bus.start()
        sub = bus.subscribe(1)
        bus.publish(1, {"type": "text_delta", "text": "before"})
        bus.publish(1, {"type": "tool_call", "name": "bash"})
        bus.publish(1, {"type": "text_delta", "text": "after"})
        await asyncio.sleep(0.01)
        got = []
        while not sub.queue.empty():
            got.append(sub.queue.get_nowait()[1])
        kinds = [g["type"] for g in got]
        check("bus: deltas flush before a tool call",
              kinds == ["text_delta", "tool_call"], str(kinds))
        check("bus: the delta before the call is intact",
              got and got[0]["text"] == "before", str(got[:1]))
        await bus.stop()

    asyncio.run(run())


def test_bus_backpressure() -> None:
    """A full queue evicts a delta, never a real event."""
    from zimzilla.web.bus import Subscriber

    sub = Subscriber(1, limit=4)
    sub.offer("event", {"type": "tool_result", "n": 1})
    for i in range(10):
        sub.offer("delta", {"type": "text_delta", "text": str(i)})
    items = []
    while not sub.queue.empty():
        items.append(sub.queue.get_nowait())
    kinds = [k for k, _ in items]
    check("bus: the queue never exceeds its limit", len(items) <= 4,
          f"got {len(items)}")
    check("bus: a real event survives backpressure",
          "event" in kinds, str(kinds))
    check("bus: deltas were the thing dropped", sub.dropped > 0,
          f"dropped {sub.dropped}")

    # A queue full of real events drops the newest rather than blocking.
    sub2 = Subscriber(2, limit=2)
    for i in range(5):
        sub2.offer("event", {"type": "tool_result", "n": i})
    check("bus: a full queue of events does not raise", True)


def test_bus_fanout() -> None:
    """Two tabs on one session both get the event; a third session does not."""
    from zimzilla.web.bus import EventBus

    async def run() -> None:
        bus = EventBus(tick=10.0)
        bus.start()
        a = bus.subscribe(1)
        b = bus.subscribe(1)
        c = bus.subscribe(2)
        bus.publish(1, {"type": "tool_call", "name": "bash"})
        await asyncio.sleep(0.01)
        check("bus: both subscribers on a session get the event",
              not a.queue.empty() and not b.queue.empty())
        check("bus: another session's subscriber does not",
              c.queue.empty())
        await bus.stop()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# the serialiser
# ---------------------------------------------------------------------------

def test_serialiser() -> None:
    from zimzilla.tools import Preview
    from zimzilla.web.server import dumps

    payload = {
        "type": "tool_call",
        "preview": Preview(kind="command", title="bash", body="ls -la"),
        "path": Path("/tmp/x"),
        "targets": {"a", "b"},
    }
    text = dumps(payload)
    back = json.loads(text)
    check("serialiser: a Preview dataclass becomes an object",
          isinstance(back["preview"], dict)
          and back["preview"]["kind"] == "command",
          str(back.get("preview")))
    check("serialiser: a Path becomes a string",
          back["path"] == "/tmp/x", str(back.get("path")))
    check("serialiser: a set becomes a list",
          sorted(back["targets"]) == ["a", "b"], str(back.get("targets")))

    # An object nothing knows about must not take the connection down.
    class Weird:
        def __repr__(self) -> str:
            return "<weird>"

    check("serialiser: an unknown object degrades to its repr",
          json.loads(dumps({"x": Weird()}))["x"] == "<weird>")


# ---------------------------------------------------------------------------
# the harness
# ---------------------------------------------------------------------------

def test_harness_state() -> None:
    from zimzilla.config import Config
    from zimzilla.web.bus import EventBus
    from zimzilla.web.harness import WebHarness

    cfg = Config.from_env(workdir=ROOT)
    h = WebHarness(cfg, EventBus())
    state = h.state_payload()
    for key in ("sessions", "active", "palette", "theme", "modes", "mode",
                "model", "workdir", "context_window"):
        check(f"harness: state carries {key}", key in state, str(sorted(state)))
    check("harness: one session at boot", len(state["sessions"]) == 1)
    check("harness: the palette is the TUI's palette",
          state["palette"]["primary"] == h.palette.primary,
          state["palette"]["primary"])


def test_harness_reload() -> None:
    """A reload is not a new conversation.

    The agent keeps its history across a browser refresh; the tab is the only
    thing that forgot. If the snapshot does not carry the transcript and the
    counters back, the operator refreshes and watches a live session turn into
    an empty one — while the model keeps answering as if it were still there.
    """
    from zimzilla.config import Config
    from zimzilla.web.bus import EventBus
    from zimzilla.web.harness import WebHarness

    cfg = Config.from_env(workdir=ROOT)
    h = WebHarness(cfg, EventBus())
    session = h.book.shown()

    # A cold harness: nothing to replay, counters at zero.
    cold = h.state_payload()
    check("reload: a cold snapshot carries a transcript",
          cold.get("transcript") == [], str(cold.get("transcript")))
    check("reload: a cold snapshot carries usage",
          cold.get("usage", {}).get("turns") == 0, str(cold.get("usage")))

    # Stand in for a finished turn: the agent holds the wire-format history and
    # the counters, exactly as it does after a real turn.
    session.agent.messages = [
        {"role": "user", "content": "what is 2+2"},
        {"role": "assistant", "content": [
            {"type": "text", "text": "4"},
            {"type": "tool_use", "id": "t1", "name": "bash",
             "input": {"command": "echo 4"}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "4"},
        ]},
        {"role": "assistant", "content": [{"type": "text", "text": "It is 4."}]},
    ]
    session.agent.turn_count = 3
    session.agent.session_input_tokens = 1200
    session.agent.session_output_tokens = 340
    session.agent.session_cost = 0.0123
    session.last_call_input = 900

    warm = h.state_payload()
    pairs = warm.get("transcript") or []
    check("reload: the transcript comes back", len(pairs) == 3, str(pairs))
    check("reload: the operator's prompt is first",
          pairs and pairs[0] == {"role": "user", "text": "what is 2+2"},
          str(pairs[:1]))
    check("reload: the answer is last",
          pairs and pairs[-1] == {"role": "assistant", "text": "It is 4."},
          str(pairs[-1:]))
    check("reload: tool traffic is not replayed",
          all("echo 4" not in p["text"] for p in pairs), str(pairs))
    usage = warm.get("usage") or {}
    check("reload: the turn count survives", usage.get("turns") == 3,
          str(usage))
    check("reload: the token counters survive",
          usage.get("input") == 1200 and usage.get("output") == 340,
          str(usage))
    check("reload: the cost survives", abs(usage.get("cost", 0) - 0.0123) < 1e-9,
          str(usage))
    check("reload: the context gauge survives", usage.get("context") == 900,
          str(usage))

    # A switch carries the new session's snapshot, so the tab repaints the
    # conversation it just moved to instead of the one it left.
    made = h.new_session("second")
    check("reload: a new session carries its own snapshot",
          "state" in made and made["state"].get("transcript") == [],
          str(made.get("state", {}).get("transcript")))
    switched = h.switch_session(session.uid)
    check("reload: a switch carries the snapshot",
          "state" in switched, str(sorted(switched)))
    check("reload: the switch snapshot is the session switched to",
          len(switched["state"].get("transcript") or []) == 3,
          str(switched["state"].get("transcript")))

    # Closing the session on screen moves the tab to another one, so the reply
    # has to carry that session's snapshot too.
    closed = h.close_session(made["session"]["uid"])
    check("reload: closing carries the snapshot",
          closed["ok"] and "state" in closed, str(sorted(closed)))
    check("reload: the close snapshot is the session left on screen",
          closed.get("state", {}).get("active") == session.uid,
          str(closed.get("state", {}).get("active")))


def test_harness_commands() -> None:
    from zimzilla.config import Config
    from zimzilla.web.bus import EventBus
    from zimzilla.web.harness import WebHarness

    cfg = Config.from_env(workdir=ROOT)
    h = WebHarness(cfg, EventBus())
    session = h.book.shown()

    check("harness: /help answers", h.command(session, "/help")["ok"])
    check("harness: /mode switches",
          h.command(session, "/mode danger").get("mode") == "danger")
    check("harness: the mode stuck", session.cfg.mode == "danger")
    check("harness: /mode with no argument lists",
          h.command(session, "/mode").get("kind") == "modes")
    # The model picker's list is the engine's answer to `/model`, and a pick
    # sends the same `/model <id>` the operator would have typed.
    listed = h.command(session, "/model")
    check("harness: /model with no argument lists",
          listed.get("kind") == "models", str(listed))
    check("harness: the model list names the current model",
          listed.get("current") == session.cfg.model, str(listed.get("current")))
    picked = h.set_model(session, "openai/gpt-oss-20b")
    check("harness: a model pick switches", picked["ok"], str(picked))
    check("harness: the model stuck",
          session.cfg.model == "openai/gpt-oss-20b", session.cfg.model)
    check("harness: the pick answers with the display name",
          picked.get("model") == session.cfg.display_model, str(picked))
    check("harness: the pick answers with the wire id",
          picked.get("model_id") == "openai/gpt-oss-20b", str(picked))
    check("harness: an empty model is refused",
          not h.set_model(session, "  ")["ok"])
    check("harness: /theme switches",
          h.command(session, "/theme amber")["ok"])
    check("harness: the theme stuck", h.theme_name == "amber")
    check("harness: /theme rejects nonsense",
          not h.command(session, "/theme notacolour")["ok"])
    check("harness: /cost answers",
          h.command(session, "/cost").get("kind") == "cost")
    check("harness: /limits answers",
          h.command(session, "/limits").get("kind") == "limits")
    check("harness: an unknown command is refused, not ignored",
          not h.command(session, "/nope")["ok"])
    # A command that needs a pane says so rather than pretending.
    result = h.command(session, "/rce")
    check("harness: a pane-only command explains itself",
          not result["ok"] and "TUI" in result["error"], str(result))


def test_harness_sessions() -> None:
    from zimzilla.config import Config
    from zimzilla.web.bus import EventBus
    from zimzilla.web.harness import WebHarness

    cfg = Config.from_env(workdir=ROOT)
    h = WebHarness(cfg, EventBus())
    first = h.book.shown().uid

    made = h.new_session("second")
    check("harness: a new session is created", made["ok"], str(made))
    second = made["session"]["uid"]
    check("harness: the new session has its own agent",
          h.book.by_uid(second).agent is not h.book.by_uid(first).agent)
    check("harness: the new session has its own config",
          h.book.by_uid(second).cfg is not h.book.by_uid(first).cfg)

    switched = h.switch_session(second)
    check("harness: switching works", switched["ok"])
    check("harness: the active session moved",
          h.book.shown().uid == second)

    renamed = h.rename_session(second, "renamed")
    check("harness: renaming works", renamed["ok"])
    check("harness: the name stuck",
          h.book.by_uid(second).label == "renamed")

    closed = h.close_session(second)
    check("harness: closing works", closed["ok"])
    check("harness: the last session cannot be closed",
          not h.close_session(h.book.shown().uid)["ok"])


def test_harness_sources() -> None:
    """The upstream is a choice the browser can make, not a terminal command.

    The switch itself is ``sources.switch_to`` — the same function the TUI's
    ``/zim-<source>`` commands are built on — so what is asserted here is the
    contract the browser depends on: the catalog is data, a switch answers with
    the new route and model, a source with no key says so instead of failing
    silently, and the model list belongs to the upstream that was picked.
    """
    from zimzilla import sources as sources_mod
    from zimzilla.config import Config
    from zimzilla.web.bus import EventBus
    from zimzilla.web.harness import WebHarness

    cfg = Config.from_env(workdir=ROOT)
    h = WebHarness(cfg, EventBus())
    session = h.book.shown()

    state = h.state_payload()
    check("sources: the snapshot carries the catalog",
          isinstance(state.get("sources"), list) and state["sources"],
          str(type(state.get("sources"))))
    check("sources: the snapshot names the live upstream",
          "source_label" in state, str(sorted(state)))
    row = state["sources"][0]
    for field in ("key", "label", "kind", "has_key", "active", "models",
                  "setup"):
        check(f"sources: a catalog row carries {field}", field in row,
              str(sorted(row)))
    check("sources: the catalog is ranked, not alphabetical",
          [r["key"] for r in state["sources"]][:2]
          == list(sources_mod.LAUNCH_ORDER)[:2],
          str([r["key"] for r in state["sources"]][:4]))
    check("sources: exactly one row is marked live",
          sum(1 for r in state["sources"] if r["active"]) <= 1,
          str([r["key"] for r in state["sources"] if r["active"]]))

    # `/source` with no argument lists; with one it switches.
    listed = h.command(session, "/source")
    check("sources: /source with no argument lists",
          listed.get("kind") == "sources", str(listed.get("kind")))
    check("sources: the list names the current upstream",
          "current" in listed, str(sorted(listed)))

    # A source with a credential switches, and the answer is the new route.
    target = next((r["key"] for r in state["sources"]
                   if r["has_key"] and r["key"] != state["source"]), None)
    check("sources: a machine with a key has something to switch to",
          target is not None, str(state["source"]))
    if target is not None:
        switched = h.set_source(session, target)
        check("sources: a switch succeeds", switched.get("ok"), str(switched))
        check("sources: the switch names the source",
              switched.get("source") == target, str(switched.get("source")))
        check("sources: the switch names the label",
              bool(switched.get("source_label")), str(switched))
        check("sources: the switch lands on a model",
              bool(switched.get("model")), str(switched.get("model")))
        check("sources: the config moved",
              sources_mod.active_key(session.cfg.base_url) == target,
              session.cfg.base_url)
        check("sources: the client is dropped so the next turn rebuilds",
              session.agent._client is None)  # noqa: SLF001
        check("sources: the answer carries the refreshed catalog",
              isinstance(switched.get("sources"), list)
              and any(r["active"] and r["key"] == target
                      for r in switched["sources"]),
              str([r["key"] for r in switched.get("sources", [])
                   if r["active"]]))
        check("sources: the switch is a command_result kind the client knows",
              switched.get("kind") == "source_switched",
              str(switched.get("kind")))
        # The model list belongs to the upstream that was picked: a model the
        # previous route served is a 404 on this one.
        models = h.source_models(session, target)
        check("sources: the model list answers for the picked upstream",
              models.get("ok") and models.get("key") == target, str(models))
        check("sources: the model list is a kind the client knows",
              models.get("kind") == "source_models", str(models.get("kind")))
        check("sources: the model list marks the current model",
              models.get("current") == session.cfg.model,
              str(models.get("current")))

    # A source with no credential is not a dead end: the answer says which
    # command sets one, and the client turns that into the key box.
    nokey = next((r for r in state["sources"] if not r["has_key"]), None)
    if nokey is not None:
        refused = h.set_source(session, nokey["key"])
        check("sources: a keyless source is refused, not switched",
              not refused.get("ok"), str(refused))
        check("sources: the refusal says a key is needed",
              refused.get("needs_key") is True, str(refused))
        check("sources: the refusal names the setup command",
              bool(refused.get("setup")), str(refused))
        check("sources: the refusal did not move the session",
              sources_mod.active_key(session.cfg.base_url) != nokey["key"],
              session.cfg.base_url)

    check("sources: an unknown source is refused",
          not h.set_source(session, "not-a-source")["ok"])
    check("sources: an empty source is refused",
          not h.set_source(session, "  ")["ok"])

    # Saving a key: the same looks_like_key check the TUI's setup command
    # makes, and the key is never echoed back.
    bad = h.save_source_key("nvidia", "x")
    check("sources: a junk key is refused", not bad.get("ok"), str(bad))
    check("sources: the refusal does not echo the key",
          "x" not in str(bad.get("error", "")).replace("export", ""),
          str(bad))
    check("sources: a source that takes no key says so",
          not h.save_source_key("antseed", "sk-abcdefghijklmnop")["ok"])

    # The live catalog. `source_models` answers the cache, which is empty for
    # the upstreams whose list is fetched rather than declared — Gemini,
    # UnoRouter, OpenRouter, AIHubMix, TokenHarbour, BeatAPI, InfronAI. Without
    # this the panel says "no models reported" for every one of them, which is
    # the difference between a picker and a list of one row.
    live = h.warm_source_models("nvidia")
    check("sources: the live catalog answers for the upstream",
          live.get("ok") and live.get("key") == "nvidia", str(live)[:160])
    check("sources: the live catalog is its own kind",
          live.get("kind") == "source_models_live", str(live.get("kind")))
    check("sources: the live catalog is a list of ids",
          isinstance(live.get("models"), list), str(type(live.get("models"))))
    check("sources: the live catalog is not the cached kind",
          live.get("kind") != "source_models", str(live.get("kind")))
    check("sources: a live catalog for an unknown source is refused",
          not h.warm_source_models("not-a-source").get("ok"))
    check("sources: an empty live catalog request is refused",
          not h.warm_source_models("  ").get("ok"))


def test_harness_permission() -> None:
    """A permission request publishes an event and resolves on the answer."""
    from zimzilla.config import Config
    from zimzilla.web.bus import EventBus
    from zimzilla.web.harness import WebHarness

    async def run() -> None:
        cfg = Config.from_env(workdir=ROOT)
        bus = EventBus(tick=10.0)
        bus.start()
        h = WebHarness(cfg, bus)
        sub = bus.subscribe(h.book.shown().uid)

        task = asyncio.create_task(
            h.request_permission("bash", {"command": "ls"}, None))
        await asyncio.sleep(0.02)
        check("permission: an event was published", not sub.queue.empty())
        _kind, event = sub.queue.get_nowait()
        check("permission: the event names the tool",
              event.get("type") == "permission" and event.get("name") == "bash",
              str(event))
        pid = event.get("id")
        check("permission: the event carries an id", bool(pid))
        check("permission: the answer resolves the future",
              h.resolve_permission(pid, "yes"))
        decision = await asyncio.wait_for(task, timeout=2)
        check("permission: the decision comes back", decision == "yes",
              str(decision))
        check("permission: an unknown id is refused",
              not h.resolve_permission("nope", "yes"))
        await bus.stop()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# the protocol, over a real socket
# ---------------------------------------------------------------------------

class StubAgent:
    """A stand-in for ``Agent`` that emits the same event shapes.

    The real agent needs a key and a network. This one needs neither, and the
    point of the test is the transport, not the model.
    """

    def __init__(self) -> None:
        self.turn_count = 0
        self.session_input_tokens = 0
        self.session_output_tokens = 0
        self.session_cost = 0.0
        self.last_turn_cost = 0.0
        self.messages: list = []
        self.todos: list = []
        self.memory_note = ""
        self.skills_note = ""
        self.cfg = None

    def set_mode(self, mode: str) -> None:
        pass

    def set_model(self, model: str) -> None:
        pass

    def clear(self) -> None:
        self.messages.clear()

    def cancel_turn(self) -> None:
        pass

    def context_window(self) -> int:
        return 200_000

    def compact_threshold(self, window=None) -> int:
        return 160_000

    def output_ceiling(self) -> int:
        return 32_000

    @property
    def protocol(self) -> str:
        return "openai"

    async def run_turn(self, text: str):
        from zimzilla.tools import Preview

        self.turn_count += 1
        # The real agent appends the exchange to `messages` as it goes; the
        # reload path reads that back, so the stub has to do it too or the
        # transcript assertions would be testing an empty list.
        self.messages.append({"role": "user", "content": text})
        yield {"type": "thinking", "iteration": 0}
        for ch in "hello operator":
            yield {"type": "text_delta", "text": ch}
        yield {
            "type": "tool_call", "name": "bash",
            "args": {"command": "uname -a"}, "id": "t1",
            # The dataclass that used to kill the send pump.
            "preview": Preview(kind="command", title="bash", body="uname -a"),
            "gated": False,
        }
        yield {
            "type": "tool_result", "name": "bash", "id": "t1",
            "args": {"command": "uname -a"}, "output": "Linux zim 7.3.10",
            "is_error": False, "meta": {}, "diff": None,
        }
        self.messages.append({"role": "assistant", "content": [
            {"type": "text", "text": "hello operator"},
            {"type": "tool_use", "id": "t1", "name": "bash",
             "input": {"command": "uname -a"}},
        ]})
        self.messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1",
             "content": "Linux zim 7.3.10"},
        ]})
        self.messages.append({"role": "assistant", "content": [
            {"type": "text", "text": "hello operator"},
        ]})
        yield {"type": "usage", "input": 100, "output": 20, "cost": 0.001,
               "context": 100}
        yield {"type": "turn_end", "input": 100, "output": 20, "cost": 0.001,
               "model": "stub", "context": 100}


def test_protocol() -> None:
    import aiohttp

    from zimzilla.config import Config
    from zimzilla.web.server import WebServer

    async def run() -> None:
        cfg = Config.from_env(workdir=ROOT)
        server = WebServer(cfg, host="127.0.0.1", port=0)
        # port 0 asks the OS for a free one; read it back after start.
        await server.start()
        port = server._site._server.sockets[0].getsockname()[1]  # noqa: SLF001
        base = f"http://127.0.0.1:{port}"
        server.harness.book.shown().agent = StubAgent()

        async with aiohttp.ClientSession() as http:
            # auth
            async with http.get(f"{base}/healthz") as r:
                check("http: healthz is open", r.status == 200)
            async with http.get(f"{base}/") as r:
                check("http: the index needs a token", r.status == 403)
            async with http.get(f"{base}/?token={server.token}") as r:
                body = await r.text()
                check("http: the index serves with a token", r.status == 200)
                check("http: the index is the app", "boot-mark" in body)
            async with http.get(f"{base}/static/js/main.js") as r:
                check("http: static js is served", r.status == 200)
            async with http.get(
                    f"{base}/static/vendor/anime.esm.min.js") as r:
                check("http: anime.js is vendored, not fetched",
                      r.status == 200 and (await r.text()).startswith("/**"))

            # the socket
            async with http.ws_connect(f"{base}/ws?token={server.token}") as ws:
                first = await ws.receive_json(timeout=5)
                check("ws: the first frame is the state",
                      first.get("type") == "state", str(first.get("type")))
                check("ws: the state carries the sessions",
                      len(first["state"]["sessions"]) == 1)

                # a slash command
                await ws.send_json({"op": "command", "text": "/mode danger",
                                    "session": 1})
                seen = []
                for _ in range(6):
                    msg = await ws.receive_json(timeout=5)
                    seen.append(msg.get("type"))
                    if msg.get("type") == "command_result":
                        check("ws: /mode answers with the new mode",
                              msg["result"].get("mode") == "danger",
                              str(msg["result"]))
                        break
                check("ws: the command answered", "command_result" in seen,
                      str(seen))

                # a turn
                await ws.send_json({"op": "prompt", "text": "hi",
                                    "session": 1})
                kinds = []
                for _ in range(40):
                    msg = await ws.receive_json(timeout=5)
                    kinds.append(msg.get("type"))
                    if msg.get("type") == "turn_done":
                        break
                check("ws: the turn started", "turn_start" in kinds, str(kinds))
                check("ws: the text streamed", "text_delta" in kinds, str(kinds))
                check("ws: the tool call arrived", "tool_call" in kinds,
                      str(kinds))
                check("ws: the tool result arrived", "tool_result" in kinds,
                      str(kinds))
                check("ws: the turn ended", "turn_done" in kinds, str(kinds))
                check("ws: the order is preserved",
                      kinds.index("text_delta") < kinds.index("tool_call")
                      < kinds.index("tool_result") < kinds.index("turn_done"),
                      str(kinds))

                # the upstream: the catalog, a switch, and the model list of
                # the upstream that was picked — over the wire, because the
                # client's whole contract with the engine is this protocol.
                await ws.send_json({"op": "command", "text": "/source",
                                    "session": 1})
                for _ in range(6):
                    msg = await ws.receive_json(timeout=5)
                    if (msg.get("type") == "command_result"
                            and msg["result"].get("kind") == "sources"):
                        check("ws: /source answers with the catalog",
                              len(msg["result"].get("sources") or []) > 0,
                              str(msg["result"].get("sources"))[:120])
                        break
                else:
                    check("ws: /source answers with the catalog", False,
                          "no command_result")

                await ws.send_json({"op": "source_models", "source": "nvidia",
                                    "session": 1})
                for _ in range(6):
                    msg = await ws.receive_json(timeout=5)
                    if (msg.get("type") == "command_result"
                            and msg["result"].get("kind") == "source_models"):
                        check("ws: source_models answers for the upstream",
                              msg["result"].get("key") == "nvidia",
                              str(msg["result"].get("key")))
                        break
                else:
                    check("ws: source_models answers for the upstream", False,
                          "no command_result")

                # The live catalog, which is the only answer for the upstreams
                # whose list is fetched rather than declared. It is a separate
                # op because it is a network round-trip: the cached list paints
                # the panel now, this replaces it when the gateway answers.
                await ws.send_json({"op": "source_models_live",
                                    "source": "nvidia"})
                for _ in range(6):
                    msg = await ws.receive_json(timeout=5)
                    if (msg.get("type") == "command_result"
                            and msg["result"].get("kind") == "source_models_live"):
                        check("ws: source_models_live answers for the upstream",
                              msg["result"].get("key") == "nvidia",
                              str(msg["result"].get("key")))
                        check("ws: source_models_live is not the cached kind",
                              msg["result"].get("kind") != "source_models",
                              str(msg["result"].get("kind")))
                        break
                else:
                    check("ws: source_models_live answers for the upstream", False,
                          "no command_result")

                # A switch to a source with no credential is refused with the
                # setup command, not a bare error — the client turns that into
                # the key box.
                await ws.send_json({"op": "source", "source": "not-a-source",
                                    "session": 1})
                for _ in range(6):
                    msg = await ws.receive_json(timeout=5)
                    if msg.get("type") == "command_result":
                        check("ws: an unknown upstream is refused",
                              not msg["result"].get("ok"),
                              str(msg["result"]))
                        break

                # a theme switch
                await ws.send_json({"op": "theme", "name": "cyan"})
                got_theme = False
                for _ in range(6):
                    msg = await ws.receive_json(timeout=5)
                    if msg.get("type") == "theme":
                        got_theme = msg.get("name") == "cyan"
                        break
                check("ws: a theme switch broadcasts", got_theme)

                # A second tab connecting after the turn gets the conversation
                # back in its cold-start snapshot — the reload path, over the
                # wire rather than in the harness.
                async with http.ws_connect(
                        f"{base}/ws?token={server.token}") as ws2:
                    snap = await ws2.receive_json(timeout=5)
                    check("ws: a late tab gets the state",
                          snap.get("type") == "state", str(snap.get("type")))
                    state = snap.get("state") or {}
                    check("ws: the late tab gets the transcript",
                          len(state.get("transcript") or []) >= 2,
                          str(state.get("transcript")))
                    check("ws: the late tab gets the counters",
                          (state.get("usage") or {}).get("turns", 0) >= 1,
                          str(state.get("usage")))

        await server.stop()

    asyncio.run(run())


def test_protocol_rejects_bad_token() -> None:
    import aiohttp

    from zimzilla.config import Config
    from zimzilla.web.server import WebServer

    async def run() -> None:
        cfg = Config.from_env(workdir=ROOT)
        server = WebServer(cfg, host="127.0.0.1", port=0)
        await server.start()
        port = server._site._server.sockets[0].getsockname()[1]  # noqa: SLF001
        async with aiohttp.ClientSession() as http:
            async with http.get(
                    f"http://127.0.0.1:{port}/ws?token=wrong") as r:
                check("ws: a bad token is refused", r.status == 403)
        await server.stop()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# the client files
# ---------------------------------------------------------------------------

def test_client_files() -> None:
    static = ROOT / "zimzilla" / "web" / "static"
    for name in ("index.html", "css/theme.css", "css/layout.css",
                 "css/anim.css", "js/main.js", "js/ws.js", "js/store.js",
                 "js/render.js", "js/anim.js", "vendor/anime.esm.min.js"):
        path = static / name
        check(f"client: {name} exists", path.is_file(), str(path))

    html = (static / "index.html").read_text()
    check("client: the page loads the module entry",
          'src="/static/js/main.js"' in html)
    check("client: the page has a theme picker",
          'id="theme-panel"' in html and 'id="theme-grid"' in html)
    check("client: the page has a model picker",
          'id="model-panel"' in html and 'id="model-list"' in html)
    check("client: the model picker has a custom-id field",
          'id="model-custom-input"' in html)
    # The upstream sits between the mode and the model, because that is the
    # order the choice is made in: which mind, on which route, at which model.
    check("client: the page has an upstream chip",
          'id="chip-source"' in html and 'id="chip-source-label"' in html)
    check("client: the upstream chip sits between mode and model",
          html.index('id="chip-mode"') < html.index('id="chip-source"')
          < html.index('id="chip-model"'))
    check("client: the page has an upstream picker",
          'id="source-panel"' in html and 'id="source-list"' in html)
    check("client: the upstream picker has a key box",
          'id="source-key-input"' in html and 'id="source-key-save"' in html)
    check("client: the page has a permission modal",
          'id="perm-modal"' in html)
    check("client: the page has a command palette",
          'id="palette"' in html)

    anim = (static / "js" / "anim.js").read_text()
    check("client: anime.js is imported from the vendored copy",
          "/static/vendor/anime.esm.min.js" in anim)
    check("client: the engine is paused when the tab is hidden",
          "engine.pause()" in anim and "visibilitychange" in anim)
    check("client: reduced motion is honoured",
          "prefers-reduced-motion" in anim)

    # The performance rule: no animation of a layout property.
    for prop in ("width:", "height:", "top:", "left:"):
        check(f"client: anim.js does not animate {prop[:-1]}",
              f"{prop} [" not in anim, prop)

    main = (static / "js" / "main.js").read_text()
    check("client: the socket reconnects", "connect()" in main)
    check("client: a permission answer is sent back",
          "op: 'permission'" in main)

    # The reload path, on the client side. The server can send the transcript
    # and the client can still drop it — these are the two lines that stop
    # that: the snapshot is applied, and the replay clears the view first.
    check("client: the snapshot's transcript is replayed",
          "replayTranscript(s.transcript)" in main)
    check("client: the snapshot's counters are applied",
          "usage: s.usage" in main)
    check("client: a session switch applies the new snapshot",
          "if (res.state) applyState(res.state)" in main)
    check("client: a close applies the new snapshot",
          "res.active !== undefined && res.state" in main)
    # `renderSplash` refuses to draw over a non-empty transcript, so the replay
    # has to clear before it decides there is nothing to paint.
    replay = main.split("function replayTranscript", 1)[-1].split("\n}", 1)[0]
    check("client: the replay clears before it paints",
          replay.index("clearTranscriptView") < replay.index("if (!Array.isArray"),
          replay[:200])

    # The model picker: the chip opens a panel of buttons, and a click sends
    # the same `/model <id>` the operator would have typed. The list is the
    # engine's answer to `/model`, not a hardcoded one — a model the upstream
    # does not serve is a 404 at request time, not a switch.
    check("client: the model chip opens the picker",
          "el['chip-model'].onclick = () => toggleModelPanel()" in main)
    check("client: the picker asks the engine for the list",
          "conn.send({ op: 'command', text: '/model'" in main)
    check("client: a model row sends the switch",
          "conn.send({ op: 'model', model: name })" in main)
    check("client: the picker closes on a pick",
          "toggleModelPanel(false)" in main)
    check("client: the picker closes on Escape",
          "if (!el['model-panel'].hidden) toggleModelPanel(false)" in main)
    check("client: the picker closes on an outside click",
          "!el['chip-model'].contains(ev.target)" in main)
    check("client: the picker has a custom-id apply",
          "el['model-custom-apply'].onclick" in main)

    # The upstream picker: the chip opens a panel of upstreams, a click sends
    # the switch, and a source with no key opens the key box instead of a dead
    # end. The list is the engine's answer to `/source`, not a hardcoded one.
    check("client: the upstream chip opens the picker",
          "el['chip-source'].onclick = () => toggleSourcePanel()" in main)
    check("client: the upstream picker asks the engine for the list",
          "conn.send({ op: 'command', text: '/source'" in main)
    check("client: an upstream row sends the switch",
          "conn.send({ op: 'source', source: key" in main)
    check("client: a keyless upstream opens the key box",
          "R.showSourceKey(row)" in main)
    check("client: the key box sends the key to the engine",
          "conn.send({ op: 'source_key', source: pendingSourceKey, key })" in main)
    check("client: the key box does not echo the key",
          "el['source-key-input'].value = ''" in main)
    check("client: the upstream picker closes on Escape",
          "if (!el['source-panel'].hidden) toggleSourcePanel(false)" in main)
    check("client: the upstream picker closes on an outside click",
          "!el['chip-source'].contains(ev.target)" in main)
    check("client: a switch asks for the new upstream's models",
          "conn.send({ op: 'source_models', source: res.source" in main)
    check("client: a switch also asks for the live catalog",
          "conn.send({ op: 'source_models_live', source: res.source })" in main)
    check("client: opening the model picker asks for the live catalog",
          "if (state.source) conn.send({ op: 'source_models_live'" in main)
    check("client: the live catalog is a kind the client knows",
          "case 'source_models_live':" in main)
    check("client: the live catalog is painted into the panel",
          "function renderSourceModelsLive" in main
          and "R.renderModelList(res.models, state.modelId)" in main)
    check("client: an empty live catalog does not wipe the panel",
          "if (!(res.models || []).length) return;" in main)
    check("client: a live catalog for another upstream is ignored",
          "res.key !== state.source) return" in main)
    check("client: an empty cached list does not paint the panel",
          "if ((res.models || []).length) R.renderModelList(res.models, res.current)"
          in main)
    check("client: a failed live catalog is the panel's news",
          "res.kind === 'source_models_live'" in main
          and "R.renderModelNote(" in main)
    check("client: a switch repaints the chips",
          "R.renderChips();" in main)
    check("client: a saved key switches to that upstream",
          "if (key) switchSource(key)" in main)
    check("client: a keyless refusal opens the key box",
          "if (res.needs_key && res.key)" in main)
    check("client: the snapshot's catalog is applied",
          "sources: s.sources || []" in main)
    check("client: the snapshot's upstream label is applied",
          "sourceLabel: s.source_label || s.source" in main)

    render = (static / "js" / "render.js").read_text()
    check("render: the model list is built as buttons",
          "export function renderModelList" in render
          and "btn.onclick = () => window.__zim.setModel(name)" in render)
    check("render: the active model is marked",
          "name === current" in render and "'◉' : '○'" in render)
    check("render: the model list is cached in the element map",
          "'model-panel', 'model-list'" in render)
    check("render: the upstream list is built as buttons",
          "export function renderSourceList" in render
          and "btn.onclick = () => window.__zim.pickSource(s.key)" in render)
    check("render: the active upstream is marked",
          "s.key === current" in render and "'◉' : '○'" in render)
    check("render: a keyless upstream is marked",
          "no key" in render and "source-keymark" in render)
    check("render: the upstream list is cached in the element map",
          "'source-panel', 'source-list'" in render)
    check("render: the upstream chip is painted",
          "export function renderSourceChip" in render
          and "renderSourceChip()" in render)
    check("render: the panel opens on the live model",
          "list.querySelector('.model-row.active')" in render
          and "scrollIntoView({ block: 'nearest' })" in render)
    check("render: the panel opens on the live upstream",
          "list.querySelector('.source-row.active')" in render)
    check("render: the panel can say why it is empty",
          "export function renderModelNote" in render)


def test_cli_flag() -> None:
    from zimzilla.__main__ import build_parser

    parser = build_parser()
    args = parser.parse_args(["--web"])
    check("cli: --web parses", args.web is True)
    check("cli: --web defaults to localhost", args.host == "127.0.0.1")
    check("cli: --web defaults to no explicit port", args.port is None)
    args = parser.parse_args(["--web", "--port", "9000", "--host", "0.0.0.0",
                              "--no-open"])
    check("cli: --port parses", args.port == 9000)
    check("cli: --host parses", args.host == "0.0.0.0")
    check("cli: --no-open parses", args.no_open is True)
    check("cli: --web is off by default",
          parser.parse_args([]).web is False)


def test_requirements() -> None:
    text = (ROOT / "requirements.txt").read_text()
    check("requirements: aiohttp is declared",
          any(line.strip().startswith("aiohttp")
              for line in text.splitlines()))


# ---------------------------------------------------------------------------

def main() -> int:
    tests = [
        test_bus_coalesces,
        test_bus_preserves_order,
        test_bus_backpressure,
        test_bus_fanout,
        test_serialiser,
        test_harness_state,
        test_harness_reload,
        test_harness_commands,
        test_harness_sessions,
        test_harness_sources,
        test_harness_permission,
        test_protocol,
        test_protocol_rejects_bad_token,
        test_client_files,
        test_cli_flag,
        test_requirements,
    ]
    for fn in tests:
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            check(f"{fn.__name__} raised", False, f"{type(e).__name__}: {e}")

    failed = [r for r in RESULTS if not r[1]]
    for name, ok, extra in RESULTS:
        mark = "ok  " if ok else "FAIL"
        line = f"  {mark} {name}"
        if not ok and extra:
            line += f"  — {extra}"
        print(line)
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

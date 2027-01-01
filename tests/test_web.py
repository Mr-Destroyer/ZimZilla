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


def test_bus_coalesces_shell_output() -> None:
    """A command's output coalesces like a text delta — but per stream.

    A feroxbuster scan prints a line every few milliseconds. Sending one frame
    per line is the same mistake as one frame per token, and the fix is the
    same: buffer and flush on the tick. The difference is that a shell has two
    pipes and a session can have more than one command, so the buffer key has
    to carry both — merging a command's stderr into its stdout would lose the
    only thing that tells them apart.
    """
    from zimzilla.web.bus import EventBus, coalesce_key

    check("bus: shell_output has a coalesce key",
          coalesce_key({"type": "shell_output", "id": "a", "stream": "stdout"})
          == "shell_output:a:stdout")
    check("bus: stdout and stderr do not share a key",
          coalesce_key({"type": "shell_output", "id": "a", "stream": "stdout"})
          != coalesce_key({"type": "shell_output", "id": "a",
                           "stream": "stderr"}))
    check("bus: two commands do not share a key",
          coalesce_key({"type": "shell_output", "id": "a", "stream": "stdout"})
          != coalesce_key({"type": "shell_output", "id": "b",
                           "stream": "stdout"}))
    check("bus: a shell_done is not coalesced",
          coalesce_key({"type": "shell_done", "id": "a"}) is None)

    async def run() -> None:
        bus = EventBus(tick=0.02)
        bus.start()
        sub = bus.subscribe(1)
        for i in range(200):
            bus.publish(1, {"type": "shell_output", "id": "s1",
                            "stream": "stdout", "text": f"line {i}\n"})
        await asyncio.sleep(0.08)
        frames = []
        while not sub.queue.empty():
            frames.append(sub.queue.get_nowait())
        check("bus: 200 shell chunks become one frame", len(frames) == 1,
              f"got {len(frames)}")
        payload = frames[0][1] if frames else {}
        check("bus: the frame carries every line",
              payload.get("text", "").count("\n") == 200,
              f"got {payload.get('text', '').count(chr(10))} lines")
        check("bus: the frame keeps the shell id",
              payload.get("id") == "s1", str(payload.get("id")))
        check("bus: the frame keeps the stream name",
              payload.get("stream") == "stdout", str(payload.get("stream")))
        check("bus: the frame is typed shell_output",
              payload.get("type") == "shell_output", str(payload.get("type")))

        # Two streams interleaved stay two frames, each with its own text.
        bus.publish(1, {"type": "shell_output", "id": "s2",
                        "stream": "stdout", "text": "out\n"})
        bus.publish(1, {"type": "shell_output", "id": "s2",
                        "stream": "stderr", "text": "err\n"})
        await asyncio.sleep(0.08)
        frames = []
        while not sub.queue.empty():
            frames.append(sub.queue.get_nowait()[1])
        by_stream = {f.get("stream"): f.get("text") for f in frames}
        check("bus: stdout and stderr arrive as separate frames",
              by_stream.get("stdout") == "out\n"
              and by_stream.get("stderr") == "err\n", str(by_stream))

        # A shell_done flushes the output that preceded it, so the pane never
        # paints the exit badge above the last line of output.
        bus.publish(1, {"type": "shell_output", "id": "s3",
                        "stream": "stdout", "text": "last\n"})
        bus.publish(1, {"type": "shell_done", "id": "s3", "exit": 0})
        await asyncio.sleep(0.01)
        order = []
        while not sub.queue.empty():
            order.append(sub.queue.get_nowait()[1].get("type"))
        check("bus: shell_done flushes the output before it",
              order == ["shell_output", "shell_done"], str(order))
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
    # The pane commands answer with a snapshot now: the web front-end has the
    # panes, so `/rce` and `/pentest-browser` open the drawer rather than
    # pointing at the TUI.
    result = h.command(session, "/rce")
    check("harness: /rce answers with a snapshot",
          result["ok"] and result.get("kind") == "rce", str(result)[:200])
    result = h.command(session, "/pentest-browser")
    check("harness: /pentest-browser answers with a snapshot",
          result["ok"] and result.get("kind") == "pentest", str(result)[:200])
    # A command that still needs a terminal says so rather than pretending.
    result = h.command(session, "/ad")
    check("harness: a terminal-only command explains itself",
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
# the live terminal: bash output, streamed
# ---------------------------------------------------------------------------

def test_bash_streams() -> None:
    """A command's output reaches the sink while the command is still running.

    This is the whole feature. ``subprocess.run(capture_output=True)`` buffers
    everything until the process exits, so a two-minute feroxbuster scan is two
    minutes of a blank screen. The test proves the difference by timing: the
    first chunk has to arrive well before the command finishes.
    """
    import time

    from zimzilla import tools
    from zimzilla.config import Config

    cfg = Config.from_env(workdir=ROOT)
    seen: list[tuple[float, str, str]] = []
    started = time.monotonic()

    def sink(stream: str, text: str) -> None:
        seen.append((time.monotonic() - started, stream, text))

    cfg._shell_sink = sink  # type: ignore[attr-defined]
    result = tools.execute(
        "bash",
        {"command": "echo one; sleep 0.6; echo two; sleep 0.6; echo three"},
        cfg)
    elapsed = time.monotonic() - started

    check("bash: the command still returns its whole output",
          "one" in result.output and "three" in result.output, result.output)
    check("bash: the exit code is still reported",
          result.meta.get("exit") == 0, str(result.meta))
    check("bash: the sink saw the output", len(seen) >= 3, str(len(seen)))
    if seen:
        first = seen[0][0]
        check("bash: the first chunk arrived before the command finished",
              first < elapsed - 0.5,
              f"first chunk at {first:.2f}s, command took {elapsed:.2f}s")
        check("bash: the chunks are in order",
              "".join(t for _, _, t in seen).strip()
              == "one\ntwo\nthree", repr("".join(t for _, _, t in seen)))
        check("bash: stdout is tagged stdout",
              all(s == "stdout" for _, s, _ in seen),
              str({s for _, s, _ in seen}))

    # stderr is a separate stream, and it is not merged into stdout.
    seen.clear()
    cfg._shell_sink = sink  # type: ignore[attr-defined]
    result = tools.execute(
        "bash", {"command": "echo out; echo err >&2"}, cfg)
    streams = {s for _, s, _ in seen}
    check("bash: stderr is tagged stderr", "stderr" in streams, str(streams))
    check("bash: the tool result still merges both",
          "out" in result.output and "err" in result.output, result.output)

    # No sink is the TUI's case: the command behaves exactly as it did.
    cfg._shell_sink = None  # type: ignore[attr-defined]
    plain = tools.execute("bash", {"command": "echo plain"}, cfg)
    check("bash: a command with no sink still works",
          plain.output.strip() == "plain" and not plain.is_error,
          plain.output)


def test_bash_timeout_kills_the_group() -> None:
    """A timed-out command is killed with its children, not just its shell.

    ``proc.kill()`` signals the shell and leaves a ``feroxbuster`` started
    through ``sh -c`` running — and holding the pipe open, which is how a
    timed-out command becomes a hung reader thread.
    """
    import time

    from zimzilla import tools
    from zimzilla.config import Config

    cfg = Config.from_env(workdir=ROOT)
    started = time.monotonic()
    result = tools.execute(
        "bash",
        {"command": "echo started; sleep 30 & sleep 30 & sleep 30", "timeout": 2},
        cfg)
    elapsed = time.monotonic() - started
    check("bash: a timeout is reported as one",
          result.meta.get("timeout") is True, str(result.meta))
    check("bash: a timeout is an error", result.is_error is True)
    check("bash: the timeout is honoured, not waited out",
          elapsed < 8, f"took {elapsed:.1f}s")
    check("bash: the partial output is kept",
          "started" in result.output, result.output[:80])
    check("bash: the timeout is named in the output",
          "[timeout after 2s]" in result.output, result.output[:80])


def test_shell_stream_events() -> None:
    """The harness turns a bash call into shell_start / shell_output / shell_done.

    Driven through the real ``_note_event`` path, so what is asserted is the
    contract the browser relies on: the pane opens on the command, the output
    arrives while it runs, and the exit code is the tool's own.
    """
    from zimzilla import tools
    from zimzilla.config import Config
    from zimzilla.web.bus import EventBus
    from zimzilla.web.harness import WebHarness

    async def run() -> None:
        cfg = Config.from_env(workdir=ROOT)
        bus = EventBus(tick=0.02)
        bus.start()
        harness = WebHarness(cfg, bus)
        session = harness.session()
        sub = bus.subscribe(session.uid)
        harness.attach_shell(session)

        command = "echo alpha; sleep 0.3; echo beta"
        harness._note_event(session, {  # noqa: SLF001 - the contract under test
            "type": "tool_call", "name": "bash",
            "args": {"command": command}, "id": "t1",
        })
        result = await asyncio.to_thread(
            tools.execute, "bash", {"command": command}, session.cfg)
        harness._note_event(session, {  # noqa: SLF001
            "type": "tool_result", "name": "bash", "id": "t1",
            "args": {"command": command}, "output": result.output,
            "is_error": result.is_error, "meta": result.meta, "diff": None,
        })
        await asyncio.sleep(0.1)

        frames = []
        while not sub.queue.empty():
            frames.append(sub.queue.get_nowait()[1])
        types = [f.get("type") for f in frames]
        check("shell: a bash call opens a stream", "shell_start" in types,
              str(types))
        check("shell: the output arrives as shell_output",
              "shell_output" in types, str(types))
        check("shell: the command closes with shell_done",
              "shell_done" in types, str(types))
        check("shell: the order is start, output, done",
              types.index("shell_start") < types.index("shell_output")
              < types.index("shell_done"), str(types))

        start = next(f for f in frames if f.get("type") == "shell_start")
        check("shell: the start event carries the command",
              start.get("command") == command, str(start.get("command")))
        check("shell: the start event carries an id", bool(start.get("id")))

        text = "".join(f.get("text", "") for f in frames
                       if f.get("type") == "shell_output")
        check("shell: every line of output reached the bus",
              "alpha" in text and "beta" in text, repr(text))

        done = next(f for f in frames if f.get("type") == "shell_done")
        check("shell: the done event carries the exit code",
              done.get("exit") == 0, str(done.get("exit")))
        check("shell: the done event carries the duration",
              isinstance(done.get("seconds"), (int, float)),
              str(done.get("seconds")))

        # The snapshot is what a tab paints itself from when it opens mid-scan.
        snap = harness.shells_snapshot(session)
        check("shell: the snapshot has the shell", len(snap) == 1, str(len(snap)))
        if snap:
            check("shell: the snapshot carries the command",
                  snap[0].get("command") == command)
            check("shell: the snapshot carries the output",
                  "alpha" in snap[0].get("stdout", ""), snap[0].get("stdout", ""))
            check("shell: the snapshot says it is finished",
                  snap[0].get("running") is False)
            check("shell: the snapshot carries the exit code",
                  snap[0].get("exit") == 0, str(snap[0].get("exit")))

        # The state payload carries the shells, so a cold tab paints them.
        payload = harness.state_payload()
        check("shell: the state payload carries the shells",
              isinstance(payload.get("shells"), list)
              and len(payload["shells"]) == 1,
              str(len(payload.get("shells") or [])))

        # A denied call still closes its stream: the pane must not spin for
        # ever on a command that never ran.
        harness._note_event(session, {  # noqa: SLF001
            "type": "tool_call", "name": "bash",
            "args": {"command": "rm -rf /"}, "id": "t2",
        })
        harness._note_event(session, {  # noqa: SLF001
            "type": "tool_result", "name": "bash", "id": "t2",
            "args": {"command": "rm -rf /"}, "output": "denied",
            "is_error": True, "meta": {"denied": True}, "diff": None,
        })
        await asyncio.sleep(0.05)
        frames = []
        while not sub.queue.empty():
            frames.append(sub.queue.get_nowait()[1])
        done = [f for f in frames if f.get("type") == "shell_done"]
        check("shell: a denied call still closes its stream", bool(done),
              str([f.get("type") for f in frames]))
        check("shell: a denied call is marked denied",
              bool(done) and done[-1].get("denied") is True,
              str(done[-1] if done else None))
        check("shell: a denied call leaves no live stream",
              harness._live_shell(session) is None)  # noqa: SLF001

        # The sink is detached when the command ends, so a later bash call
        # cannot feed a finished stream.
        check("shell: the sink is detached after the command",
              getattr(session.cfg, "_shell_sink", None) is None,
              str(getattr(session.cfg, "_shell_sink", None)))

        # A cancelled turn never delivers the tool_result of the command it
        # was in the middle of, so the pane would spin for ever. The cancel
        # closes the stream itself.
        harness._note_event(session, {  # noqa: SLF001
            "type": "tool_call", "name": "bash",
            "args": {"command": "sleep 60"}, "id": "t3",
        })
        check("shell: a running command is live before the cancel",
              harness._live_shell(session) is not None)  # noqa: SLF001
        harness.cancel_turn(session)
        await asyncio.sleep(0.05)
        frames = []
        while not sub.queue.empty():
            frames.append(sub.queue.get_nowait()[1])
        done = [f for f in frames if f.get("type") == "shell_done"]
        check("shell: a cancel closes the running stream", bool(done),
              str([f.get("type") for f in frames]))
        check("shell: a cancelled stream is marked cancelled",
              bool(done) and done[-1].get("cancelled") is True,
              str(done[-1] if done else None))
        check("shell: a cancel leaves no live stream",
              harness._live_shell(session) is None)  # noqa: SLF001

        await bus.stop()

    asyncio.run(run())


def test_shell_history_is_bounded() -> None:
    """A long engagement does not grow the shell list without bound."""
    from zimzilla.config import Config
    from zimzilla.web.bus import EventBus
    from zimzilla.web.harness import SHELL_HISTORY, WebHarness

    cfg = Config.from_env(workdir=ROOT)
    harness = WebHarness(cfg, EventBus())
    session = harness.session()
    harness.attach_shell(session)
    for i in range(SHELL_HISTORY + 8):
        stream = harness.shell_begin(session, f"echo {i}")
        harness.shell_finish(session, stream, 0)
    snap = harness.shells_snapshot(session)
    check("shell: the history is capped", len(snap) == SHELL_HISTORY,
          f"got {len(snap)}")
    check("shell: the newest shell is kept",
          snap and snap[-1]["command"] == f"echo {SHELL_HISTORY + 7}",
          snap[-1]["command"] if snap else "")


# ---------------------------------------------------------------------------
# the workbench: the pentest browser and the RCE shell
# ---------------------------------------------------------------------------

def test_pane_snapshots() -> None:
    """Both panes answer a snapshot without touching a browser or a socket.

    The snapshot is what a tab paints itself from when it opens mid-engagement,
    and it is called from the event loop while the model may be mid-``pb_act``.
    So the contract is: no Playwright, no transport, no raise.
    """
    from zimzilla.config import Config
    from zimzilla import pentest as pb_mod
    from zimzilla import rce as rce_mod

    cfg = Config.from_env(workdir=ROOT)
    pb = pb_mod.manager_for(cfg)
    snap = pb.snapshot()
    for key in ("alive", "url", "status", "mime", "shot", "marks", "seq",
                "events", "rules", "viewport"):
        check(f"pentest snapshot: has {key}", key in snap, str(sorted(snap)))
    check("pentest snapshot: a closed browser is not alive",
          snap["alive"] is False)
    check("pentest snapshot: the viewport is the one the browser launches at",
          snap["viewport"].get("width") == 1280
          and snap["viewport"].get("height") == 800, str(snap["viewport"]))
    check("pentest snapshot: the journal is a list", isinstance(snap["events"], list))

    manager = rce_mod.manager_for(cfg)
    rsnap = manager.snapshot()
    for key in ("sessions", "current", "seq", "events"):
        check(f"rce snapshot: has {key}", key in rsnap, str(sorted(rsnap)))
    check("rce snapshot: sessions is a list",
          isinstance(rsnap["sessions"], list))
    check("rce snapshot: events is a list", isinstance(rsnap["events"], list))


def test_pane_ops() -> None:
    """The harness answers the pane ops, and refuses them honestly."""
    from zimzilla.config import Config
    from zimzilla.web.harness import WebHarness

    from zimzilla.web.bus import EventBus

    cfg = Config.from_env(workdir=ROOT)
    harness = WebHarness(cfg, EventBus())
    session = harness.session()

    snap = harness.pentest_snapshot(session)
    check("harness: pentest_snapshot answers ok", snap.get("ok") is True, str(snap))
    check("harness: pentest_snapshot is a pentest kind",
          snap.get("kind") == "pentest")
    rsnap = harness.rce_snapshot(session)
    check("harness: rce_snapshot answers ok", rsnap.get("ok") is True, str(rsnap))
    check("harness: rce_snapshot is an rce kind", rsnap.get("kind") == "rce")

    # An operator action with no action is a refusal, not a crash. (A click
    # with no browser is *not* refused: `act` restarts the browser, which is
    # the same thing `pb_open` does — so the test must not use one, or it
    # launches Playwright.)
    acted = harness.pentest_act(session, "   ")
    check("harness: pentest_act with no action refuses",
          acted.get("ok") is False and "error" in acted, str(acted))
    # A goto with no url is refused before the browser is touched.
    gone = harness.pentest_act(session, "goto", url="")
    check("harness: pentest_act goto needs a url",
          gone.get("ok") is False, str(gone))
    # An empty command is refused before the transport is touched.
    ran = harness.rce_exec(session, "   ")
    check("harness: rce_exec needs a command",
          ran.get("ok") is False, str(ran))

    # The state payload carries both panes, so a cold tab paints them.
    payload = harness.state_payload()
    check("harness: the state payload carries the pentest pane",
          "pentest" in payload and payload["pentest"].get("kind") == "pentest")
    check("harness: the state payload carries the rce pane",
          "rce" in payload and payload["rce"].get("kind") == "rce")


def test_pane_events_reach_the_bus() -> None:
    """A journal event recorded on a worker thread reaches the socket.

    This is the whole point of the workbench: a ``pb_act`` runs on the browser
    thread and an ``rce_exec`` on a worker, and the operator has to see it
    while it is happening. The bus is the only path from that thread to the
    socket, and an ``asyncio.Queue`` is not thread-safe — so the publish has to
    hand off to the loop.
    """
    import threading

    from zimzilla.config import Config
    from zimzilla.web.bus import EventBus
    from zimzilla.web.harness import WebHarness

    async def run() -> None:
        cfg = Config.from_env(workdir=ROOT)
        bus = EventBus(tick=0.02)
        bus.start()
        harness = WebHarness(cfg, bus)
        session = harness.session()
        sub = bus.subscribe(session.uid)
        harness.attach_panes(session)

        pb = harness._pentest(session)  # noqa: SLF001 - same package
        check("panes: the pentest session is attached", pb is not None)
        if pb is not None:
            # Record from a worker thread, the way the browser thread does.
            done = threading.Event()

            def worker() -> None:
                pb._record(kind="net", source="page", method="GET",  # noqa: SLF001
                           url="http://example.test/api", status=200)
                done.set()

            thread = threading.Thread(target=worker)
            thread.start()
            thread.join(timeout=5)
            await asyncio.sleep(0.12)

            seen = []
            while not sub.queue.empty():
                kind, payload = sub.queue.get_nowait()
                if kind == "event":
                    seen.append(payload)
            check("panes: a worker-thread journal event reaches the bus",
                  any(e.get("type") == "pentest_event" for e in seen),
                  str([e.get("type") for e in seen]))
            check("panes: the event carries the journal record",
                  any((e.get("event") or {}).get("kind") == "net"
                      for e in seen if e.get("type") == "pentest_event"))

        manager = harness._rce(session)  # noqa: SLF001
        check("panes: the rce manager is attached", manager is not None)
        if manager is not None:
            done = threading.Event()

            def worker2() -> None:
                manager._record("rce-1", "command", "model", "id")  # noqa: SLF001
                done.set()

            thread = threading.Thread(target=worker2)
            thread.start()
            thread.join(timeout=5)
            await asyncio.sleep(0.12)
            seen = []
            while not sub.queue.empty():
                kind, payload = sub.queue.get_nowait()
                if kind == "event":
                    seen.append(payload)
            check("panes: a worker-thread rce event reaches the bus",
                  any(e.get("type") == "rce_event" for e in seen),
                  str([e.get("type") for e in seen]))

        # Attaching twice must not double-publish: `subscribe` is on the
        # session, not the pane.
        harness.attach_panes(session)
        if pb is not None:
            before = len(pb.subscribers)
            harness.attach_panes(session)
            check("panes: attach_panes is idempotent",
                  len(pb.subscribers) == before,
                  f"{before} -> {len(pb.subscribers)}")

        await bus.stop()

    asyncio.run(run())


def test_shot_route() -> None:
    """`/api/shot` serves the session's own screenshot and nothing else.

    The path is never taken from the query string: a route that serves any file
    a caller names is a file-read hole with a token in front of it.
    """
    from aiohttp import web as aiohttp_web

    from zimzilla.config import Config
    from zimzilla.web.server import WebServer

    async def run() -> None:
        cfg = Config.from_env(workdir=ROOT)
        server = WebServer(cfg, host="127.0.0.1", port=0)
        await server.start()
        port = server._site._server.sockets[0].getsockname()[1]  # noqa: SLF001
        base = f"http://127.0.0.1:{port}"
        import aiohttp

        async with aiohttp.ClientSession() as http:
            async with http.get(f"{base}/api/shot") as r:
                check("shot: a request with no token is refused", r.status == 403)
            async with http.get(
                    f"{base}/api/shot?token={server.token}") as r:
                # No screenshot has been taken in this process.
                check("shot: no screenshot yet is a 404", r.status == 404,
                      str(r.status))
            # A caller-supplied path is not a parameter this route reads.
            async with http.get(
                    f"{base}/api/shot?token={server.token}&path=/etc/passwd") as r:
                check("shot: a caller-supplied path is ignored", r.status == 404,
                      str(r.status))
        await server.stop()

    asyncio.run(run())


def test_workbench_client() -> None:
    """The client half of the workbench: the drawer, the stop button, the modes.

    These are the lines that were missing — the backend had the ops and the
    CSS had the rules, and the pentest browser was invisible because nothing
    ever opened the drawer or painted the journal.
    """
    static = ROOT / "zimzilla" / "web" / "static"
    html = (static / "index.html").read_text()
    main = (static / "js" / "main.js").read_text()
    render = (static / "js" / "render.js").read_text()
    panes = (static / "js" / "panes.js").read_text()
    layout = (static / "css" / "layout.css").read_text()
    anim = (static / "css" / "anim.css").read_text()

    # The stop button: in the composer, hidden until a turn runs, and the same
    # function as Ctrl+C.
    check("client: the composer has a stop button",
          'id="btn-stop"' in html and 'class="stop-btn"' in html)
    check("client: the stop button starts hidden",
          'id="btn-stop"' in html and 'hidden' in html.split('id="btn-stop"')[1][:200])
    check("client: the stop button is wired to stopTurn",
          "el['btn-stop'].onclick = stopTurn" in main)
    check("client: the cancel button is the same function",
          "el['btn-cancel'].onclick = stopTurn" in main)
    check("client: stop sends the cancel op",
          "conn.send({ op: 'cancel', session: state.active })" in main)
    check("client: Ctrl+C stops a running turn",
          "ev.key.toLowerCase() === 'c'" in main and "stopTurn()" in main)
    check("client: Ctrl+C does not kill a turn while text is selected",
          "getSelection()" in main and "selecting" in main)
    check("client: the stop button shows only while busy",
          "el['btn-stop'].hidden = !busy" in render)
    check("client: the composer is marked busy",
          "el.composer.classList.toggle('busy', busy)" in render)
    check("client: the send button steps aside while busy",
          ".composer.busy .send-btn { display: none; }" in layout)

    # The mode picker: the chip opens a panel of buttons, a click sends the
    # same `/mode <name>` the operator would have typed.
    check("client: the page has a mode picker",
          'id="mode-panel"' in html and 'id="mode-list"' in html)
    check("client: the mode chip opens the picker",
          "el['chip-mode'].onclick = () => toggleModePanel()" in main)
    check("client: the mode picker asks the engine for the list",
          "conn.send({ op: 'command', text: '/mode'" in main)
    check("client: a mode row sends the switch",
          "conn.send({ op: 'mode', mode: name" in main)
    check("client: the mode picker closes on a pick",
          "toggleModePanel(false)" in main)
    check("client: the mode picker closes on Escape",
          "if (!el['mode-panel'].hidden) toggleModePanel(false)" in main)
    check("client: the mode picker closes on an outside click",
          "!el['chip-mode'].contains(ev.target)" in main)
    check("render: the mode list is built as buttons",
          "export function renderModeList" in render
          and "btn.onclick = () => window.__zim.setMode(name)" in render)
    check("render: the active mode is marked",
          "name === current" in render and "'◉' : '○'" in render)
    check("render: the loud modes are marked",
          "LOUD_MODES" in render and "blackhat" in render)
    check("render: the mode list is cached in the element map",
          "'mode-panel', 'mode-list'" in render)

    # The workbench: the drawer, the two panes, and the events that paint them.
    check("client: the page has a workbench drawer",
          'id="workbench"' in html and 'id="wb-pane-pentest"' in html
          and 'id="wb-pane-rce"' in html)
    check("client: the workbench has a screenshot element",
          'id="pb-img"' in html and 'id="pb-journal"' in html)
    check("client: the workbench has an rce journal and command line",
          'id="rce-journal"' in html and 'id="rce-cmd"' in html)
    check("client: the workbench module is loaded",
          "import * as P from './panes.js'" in main)
    check("client: the pane elements are cached",
          "P.cachePaneElements()" in main)
    check("client: the workbench button toggles the drawer",
          "P.toggleWorkbench()" in main)
    check("client: opening the workbench asks for a fresh snapshot",
          "conn.send({ op: 'pentest', session: state.active })" in main
          and "conn.send({ op: 'rce', session: state.active })" in main)
    check("client: the pentest journal event is handled",
          "case 'pentest_event':" in main and "P.pentestEvent(msg.event)" in main)
    check("client: the rce journal event is handled",
          "case 'rce_event':" in main and "P.rceEvent(msg.event)" in main)
    check("client: a pb_* tool call opens the pentest pane",
          "function openPaneForTool" in main
          and "name.startsWith('pb_')" in main)
    check("client: an rce_* tool call opens the rce pane",
          "name.startsWith('rce_')" in main)
    check("client: the tool's own meta drives the pane",
          "function applyPaneMeta" in main
          and "meta.pentest_pane" in main and "meta.rce_pane" in main)
    check("client: a pb_close hides the drawer",
          "if (action === 'hide')" in main and "P.closeWorkbench()" in main)
    check("client: the snapshot's panes are applied",
          "if (s.pentest) P.renderPentest(s.pentest)" in main
          and "if (s.rce) P.renderRce(s.rce)" in main)
    check("client: a session switch clears the pane journals",
          "P.resetPanes()" in main)
    check("client: the screenshot is fetched from the shot route",
          "/api/shot?session=" in panes)
    check("client: the screenshot is cache-busted",
          "&t=${Date.now()}" in panes)
    check("client: a click on the picture is a click on the page",
          "export function shotClick" in panes
          and "window.__zim.pentestAct({ action: 'click', x, y })" in panes)
    check("client: the click is scaled by the viewport",
          "vp.width / rect.width" in panes and "vp.height / rect.height" in panes)
    check("client: the viewport comes from the snapshot",
          "pentestViewport" in main and "s.pentest && s.pentest.viewport" in main)
    check("client: the rce command line sends rce_exec",
          "window.__zim.rceExec(command)" in main
          and "conn.send({ op: 'rce_exec', command" in main)
    check("client: the pentest url bar sends a goto",
          "window.__zim.pentestGoto(url)" in main
          and "op: 'pentest_act', action: 'goto'" in main)
    check("client: the pane ops are on the public API",
          "pentestAct(payload)" in main and "rceExec(command)" in main)
    check("client: the pane journal is capped",
          "box.children.length > 600" in panes)
    check("client: the pane journal is append-only",
          "box.appendChild(pbLine(ev))" in panes)
    check("client: a pane event is not appended twice",
          "if (seq && seq <= pbSeq) return;" in panes)

    # The `hidden` attribute has to actually hide. Every one of these elements
    # sets `display`, which beats the UA stylesheet's `[hidden]` rule — so
    # without the author rule the workbench is "hidden" and still on screen.
    check("css: [hidden] actually hides",
          "[hidden] { display: none !important; }" in layout)
    check("css: the workbench is docked, not floating over the composer",
          "margin-right: var(--wb-w, 0px)" in layout
          and ":root.wb-open { --wb-w:" in layout)
    check("css: the right rail steps aside for the drawer",
          ":root.wb-open .rail-right { display: none; }" in layout)
    check("css: the stop button has its keyframe",
          "@keyframes stop-in" in anim)
    check("css: the workbench has its keyframe",
          "@keyframes wb-in" in anim)

    # The todo panel: a card per item, a checkbox, the note, a progress bar.
    check("client: the todo panel has a count and a bar",
          'id="todo-count"' in html and 'id="todo-bar-fill"' in html)
    check("render: a todo is a card with a checkbox",
          "li.className = 'todo-item'" in render
          and "box_.className = 'todo-box'" in render)
    check("render: a done todo is ticked",
          "box_.textContent = isDone ? '✓' : ''" in render)
    check("render: the note is painted",
          "note.className = 'todo-note'" in render)
    check("render: the first pending item is the active one",
          "const isActive = !isDone && !activeSeen;" in render)
    check("render: the progress bar is a width",
          "bar.style.width = total ?" in render)
    check("render: the count is done/total",
          "`<b>${done}</b>/${total}`" in render)

    # A cancelled turn leaves its last tool card saying RUNNING for ever.
    check("render: a running tool card can be abandoned",
          "export function abandonRunningTools" in render)
    check("client: a finished turn abandons running tool cards",
          "R.abandonRunningTools()" in main)
    check("css: an abandoned tool card is dimmed, not reddened",
          ".tool-card.abandoned" in layout)


def test_terminal_client() -> None:
    """The client half of the live terminal.

    The backend streams a bash call's output; this is the half that has to
    paint it. The assertions are the load-bearing lines: the pop-up exists, the
    three events are handled, the output is written as text and never as HTML,
    and the snapshot replays so a tab that opens mid-scan shows the scan.
    """
    static = ROOT / "zimzilla" / "web" / "static"
    html = (static / "index.html").read_text()
    main = (static / "js" / "main.js").read_text()
    term = (static / "js" / "term.js").read_text()
    layout = (static / "css" / "layout.css").read_text()
    anim = (static / "css" / "anim.css").read_text()

    check("client: the terminal module exists", (static / "js" / "term.js").is_file())
    check("client: the page has the terminal pop-up",
          'id="term"' in html and 'id="term-body"' in html)
    check("client: the terminal has a title, a count and a footer",
          'id="term-label"' in html and 'id="term-count"' in html
          and 'id="term-foot"' in html)
    check("client: the terminal can be minimised and closed",
          'id="term-min"' in html and 'id="term-close"' in html)
    check("client: the topbar has a terminal button",
          'id="btn-term"' in html)
    check("client: the terminal button is cached in the element map",
          "'btn-term'" in (static / "js" / "render.js").read_text())

    check("client: the terminal module is loaded",
          "import * as T from './term.js'" in main)
    check("client: the terminal elements are cached",
          "T.cacheTermElements()" in main)
    check("client: the shell_start event is handled",
          "case 'shell_start':" in main and "T.shellStart(msg)" in main)
    check("client: the shell_output event is handled",
          "case 'shell_output':" in main and "T.shellOutput(msg)" in main)
    check("client: the shell_done event is handled",
          "case 'shell_done':" in main and "T.shellDone(msg)" in main)
    check("client: the snapshot's shells are replayed",
          "if (s.shells) T.renderShells(s.shells)" in main)
    check("client: a session switch clears the terminal",
          "T.resetTerm()" in main)
    check("client: the terminal button toggles the pop-up",
          "T.toggleTerm()" in main)
    check("client: the minimise button is wired",
          "T.getTermEl('term-min').onclick" in main)
    check("client: the close button is wired",
          "T.getTermEl('term-close').onclick" in main)

    # The output is arbitrary bytes from a target. `innerHTML` on it is an XSS
    # with the operator's own session behind it.
    check("term: the output is written as a text node",
          "document.createTextNode(text)" in term)
    check("term: the output is never written as HTML",
          "innerHTML = text" not in term and "innerHTML += text" not in term)
    check("term: the output box is a <pre>",
          "document.createElement('pre')" in term)
    check("term: the box is capped at the tail",
          "MAX_LINES" in term and "out.removeChild(first)" in term)
    check("term: the pane opens on a new command",
          "export function shellStart" in term and "openTerm()" in term)
    check("term: the pane follows the tail only when already at the bottom",
          "scrollHeight - body.scrollTop - body.clientHeight" in term)
    check("term: the exit code is shown as a badge",
          "exit ${code}" in term)
    check("term: a failed command is marked",
          "term-badge" in term and "failed" in term)
    check("term: a denied command is marked",
          "denied" in term and "not run" in term)
    check("term: a timeout is marked",
          "timeout" in term)
    check("term: a cancelled command is marked",
          "cancelled" in term and "shell.cancelled" in term)
    check("term: the tab strip is built per command",
          "export function showShell" in term and "term-tab" in term)
    check("term: the tab strip is hidden for a single command",
          "if (list.length < 2)" in term)
    check("term: the snapshot replays the output",
          "export function renderShells" in term
          and "appendText(entry, shell.stdout)" in term)
    check("term: the snapshot replays stderr too",
          "appendText(entry, shell.stderr)" in term)
    check("term: a running snapshot opens the pane",
          "if (anyRunning) openTerm()" in term)
    check("term: a session switch clears the shells",
          "export function resetTerm" in term and "shells.clear()" in term)
    check("term: minimise keeps the command running",
          "export function minimiseTerm" in term
          and "classList.toggle('min')" in term)

    # The CSS: a pop-up, not a drawer — it must not take the transcript's
    # width the way the workbench does.
    check("css: the terminal is a floating pop-up",
          ".term {" in layout and "position: fixed" in layout)
    check("css: the terminal is centred",
          "transform: translateX(-50%)" in layout)
    check("css: the terminal does not dock the body",
          ".term-open" not in layout or "margin-right" not in
          layout.split(".term {")[1].split("}")[0])
    check("css: a minimised terminal is a title bar",
          ".term.min { max-height: 34px; }" in layout)
    check("css: the output wraps rather than scrolling sideways",
          "white-space: pre-wrap" in layout)
    check("css: the terminal has its keyframe",
          "@keyframes term-in" in anim)
    check("css: the keyframe carries the centring transform",
          "translate(-50%, 16px)" in anim)

    # The pop-up is the operator's to place: drag the title bar to move it,
    # drag the corner grip to resize it, and the placement is remembered.
    check("client: the title bar and the grip are cached",
          "'term-head'" in term and "'term-grip'" in term)
    check("client: the page has a resize grip",
          'id="term-grip"' in html)
    check("client: the drag is wired up",
          "T.initTermDrag()" in main)
    check("term: the title bar moves the pop-up",
          "beginDrag(ev, 'move')" in term)
    check("term: the grip resizes the pop-up",
          "beginDrag(ev, 'resize')" in term)
    check("term: the drag uses pointer capture",
          "setPointerCapture" in term and "releasePointerCapture" in term)
    check("term: a drag on a button is a click, not a move",
          "ev.target.closest('button')" in term)
    check("term: the placement is remembered",
          "localStorage.setItem(GEOM_KEY" in term
          and "localStorage.getItem(GEOM_KEY)" in term)
    check("term: a corrupt placement is not fatal",
          "catch (e)" in term and "return null" in term)
    check("term: the placement is clamped to the viewport",
          "function clampGeom" in term and "vp.w - 80" in term)
    check("term: the pop-up cannot be resized below a usable size",
          "MIN_W" in term and "MIN_H" in term)
    check("term: a window resize re-clamps the placement",
          "window.addEventListener('resize'" in term)
    check("css: a placed pop-up uses its own geometry",
          ".term.placed {" in layout and "transform: none" in layout)
    check("css: a placed pop-up drops the centring animation",
          "animation: none" in layout)
    check("css: the title bar is a grab handle",
          "cursor: grab" in layout)
    check("css: the grip is a resize handle",
          ".term-grip {" in layout and "nwse-resize" in layout)
    check("css: a minimised pop-up has no grip",
          ".term.min .term-grip { display: none; }" in layout)


def test_hunt_console() -> None:
    """The bug-hunt console: the store reader, the ops, and the client half.

    `/bug-hunt` is the one command in ZimZilla that is not a turn. It runs its
    own recon agent, its own planner and ten concurrent workers, and it streams
    a whole vocabulary of `hunt_*` events. The console is the web's answer to
    the TUI's wave view: a target form, a spider web of the ten agents with
    ZIM-TRACK at the hub, a tracker, and the campaign store on disk.

    Three things have to hold or the panel is a picture of a feature:

    * **The store reader reads the engine's own layout.** `huntview` is a
      second reader of `<state_dir>/hunts/<scope>/` — the same files the TUI's
      `/findings` reads — and it must not raise on a half-written campaign.
    * **The ops are the engine's own.** `hunt_start` calls `hunt.run_hunt` with
      the session's own stop event, so a campaign started from the browser and
      one started from the terminal are the same campaign.
    * **The client is wired.** The events reach the console, the snapshot
      paints a cold tab, and the stop button sets the engine's stop event.
    """
    import asyncio
    import tempfile

    from zimzilla import hunt as hunt_mod
    from zimzilla.config import Config
    from zimzilla.web import huntview
    from zimzilla.web.bus import EventBus
    from zimzilla.web.harness import WebHarness

    static = ROOT / "zimzilla" / "web" / "static"
    html = (static / "index.html").read_text()
    main = (static / "js" / "main.js").read_text()
    hunt_js = (static / "js" / "hunt.js").read_text()
    layout = (static / "css" / "layout.css").read_text()

    # ---- the store reader -------------------------------------------------
    # A campaign directory written by the engine's own writers, read back.
    with tempfile.TemporaryDirectory(prefix="zim-huntview-") as tmp:
        state_dir = Path(tmp)
        cfg = Config.from_env(workdir=ROOT, api_key="x",
                              base_url="http://localhost:4001")
        cfg.state_dir = state_dir
        directory = hunt_mod.case_dir(cfg, "example.test")
        run = hunt_mod.HuntRun(target="example.test", directory=directory)
        run.recon = "the target is a Next.js app behind a WAF"
        hunt_mod.write_recon(run, run.recon)
        roster = hunt_mod.fallback_roster(1, 3)
        hunt_mod.write_plan(run, 1, roster, "the planner's own words", False)
        f = hunt_mod.Finding(wave=1, agent="access-control",
                             title="IDOR on /api/users/{id}", severity="high",
                             asset="api.example.test",
                             summary="any user readable",
                             evidence="GET /api/users/2 returned user 1",
                             remediation="check ownership")
        run.add_finding(f)
        hunt_mod.write_report(run, f)

        listed = huntview.campaigns(state_dir)
        check("huntview: a campaign on disk is listed",
              len(listed) == 1 and listed[0]["scope"] == "example.test",
              str(listed))
        check("huntview: the target is read from the recon frontmatter",
              listed[0]["target"] == "example.test", listed[0]["target"])
        check("huntview: the wave count is the wave directories",
              listed[0]["waves"] == 1, str(listed[0]["waves"]))
        check("huntview: the finding count is the finding files",
              listed[0]["findings"] == 1, str(listed[0]["findings"]))
        check("huntview: the severity ladder is counted off the filenames",
              listed[0]["counts"]["high"] == 1
              and listed[0]["counts"]["critical"] == 0,
              str(listed[0]["counts"]))
        check("huntview: a campaign with recon says so",
              listed[0]["has_recon"] is True)

        camp = huntview.campaign(state_dir, "example.test")
        check("huntview: one campaign carries its recon",
              "Next.js app" in camp["recon"], camp["recon"][:60])
        check("huntview: one campaign carries its waves",
              len(camp["waves"]) == 1, str(len(camp["waves"])))
        check("huntview: a wave carries its roster",
              len(camp["waves"][0]["roster"]) == 3,
              str(camp["waves"][0]["roster"]))
        check("huntview: a wave carries its planner summary",
              "planner" in camp["waves"][0]["summary"],
              camp["waves"][0]["summary"][:60])
        check("huntview: the findings are grouped under their wave",
              len(camp["waves"][0]["findings"]) == 1
              and camp["waves"][0]["findings"][0]["title"]
              == "IDOR on /api/users/{id}",
              str(camp["waves"][0]["findings"]))
        check("huntview: a finding carries its evidence and remediation",
              "returned user 1" in camp["findings"][0]["evidence"]
              and "ownership" in camp["findings"][0]["remediation"])
        check("huntview: the campaign's doctrine is not the protocol's kind",
              camp.get("doctrine") == "hunt" and "kind" not in camp,
              str(sorted(camp)))

        # A scope that is not a directory name is refused, not joined.
        check("huntview: a traversal scope is refused",
              huntview.campaign(state_dir, "../etc") is None)
        check("huntview: an unknown scope is None",
              huntview.campaign(state_dir, "nope.test") is None)
        check("huntview: an empty store lists nothing",
              huntview.campaigns(state_dir / "nothing") == [])

        # A malformed file must not take the whole panel down with it.
        (directory / "wave-1" / "findings" / "high-broken.md").write_text(
            "no frontmatter at all\n", encoding="utf-8")
        broken = huntview.campaign(state_dir, "example.test")
        check("huntview: a malformed finding does not raise",
              broken is not None and len(broken["findings"]) >= 1,
              str(broken and len(broken["findings"])))

    # ---- the ops ----------------------------------------------------------
    with tempfile.TemporaryDirectory(prefix="zim-huntops-") as tmp:
        cfg = Config.from_env(workdir=ROOT, api_key="x",
                              base_url="http://localhost:4001")
        cfg.state_dir = Path(tmp)
        h = WebHarness(cfg, EventBus())
        session = h.book.shown()

        snap = h.hunt_snapshot(session)
        check("hunt: the snapshot carries the store",
              snap["ok"] and snap["kind"] == "hunt"
              and isinstance(snap["campaigns"], list), str(sorted(snap)))
        check("hunt: a cold session has no live campaign",
              snap["live"] is None, str(snap["live"]))
        check("hunt: the state payload carries the console",
              "hunt" in h.state_payload())

        check("hunt: a target is required",
              h.hunt_start(session, "  ")["ok"] is False)
        check("hunt: stopping with nothing running says so",
              h.hunt_stop(session)["ok"] is False)
        check("hunt: a summary with no campaign says so",
              h.hunt_summary(session)["ok"] is False)
        check("hunt: an unknown campaign is an error",
              h.hunt_campaign(session, "nope.test")["ok"] is False)

        # `/bug-hunt` typed at the prompt is the same function as the button.
        res = h.command(session, "/bug-hunt")
        check("hunt: /bug-hunt with no target explains itself",
              res["ok"] is False and "target" in res["error"], str(res))
        res = h.command(session, "/bug-hunt x.test --wave 0")
        check("hunt: --wave 0 is refused",
              res["ok"] is False and "wave" in res["error"], str(res))

        # A wave with nothing to follow is refused by the engine, not by the
        # console: `hunt_start` accepts it and `run_hunt` emits `hunt_refused`.
        # That needs a loop, because the campaign is a task.
        async def _refused_wave() -> dict:
            out = h.command(session, "/bug-hunt x.test --wave 9")
            task = h._tasks.get(session.uid)
            if task is not None:
                try:
                    await asyncio.wait_for(task, timeout=5)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    task.cancel()
            return out

        res = asyncio.run(_refused_wave())
        check("hunt: --wave 9 on a fresh scope is accepted, then refused",
              res["ok"] is True and res["kind"] == "hunt_started", str(res))
        session.hunt_run = None
        session.hunt_stopping = False
        h._hunt_stops.pop(session.uid, None)

        # The stop event is the engine's own: `hunt_stop` sets the same
        # `asyncio.Event` `run_hunt` races the wave against.
        async def _stop_path() -> dict:
            stop = asyncio.Event()
            h._hunt_stops[session.uid] = stop
            session.hunt_run = hunt_mod.HuntRun(
                target="x.test", directory=Path(tmp) / "hunts" / "x.test")
            out = h.hunt_stop(session)
            return {"result": out, "set": stop.is_set(),
                    "stopping": session.hunt_stopping}

        got = asyncio.run(_stop_path())
        check("hunt: the stop button sets the engine's stop event",
              got["result"]["ok"] and got["set"], str(got))
        check("hunt: the session says it is stopping",
              got["stopping"] is True)
        session.hunt_run = None
        session.hunt_stopping = False
        h._hunt_stops.pop(session.uid, None)

        # `/summary-hunt` mid-campaign queues rather than streaming a second
        # turn into the transcript the campaign is already writing to.
        session.hunt_run = hunt_mod.HuntRun(
            target="x.test", directory=Path(tmp) / "hunts" / "x.test")
        session.hunt_run.wave = 3
        queued = h.hunt_summary(session)
        check("hunt: a mid-campaign summary is queued, not run",
              queued["ok"] and queued["kind"] == "hunt_summary_queued"
              and queued["wave"] == 3, str(queued))
        check("hunt: the queue flag is what run_hunt polls",
              session.hunt_summary_queued is True)
        session.hunt_run = None
        session.hunt_summary_queued = False

    # ---- the client half --------------------------------------------------
    check("client: the hunt module exists", (static / "js" / "hunt.js").is_file())
    check("client: the page has the console drawer",
          'id="hunt"' in html and 'id="hunt-target"' in html)
    check("client: the page has the HACK and stop buttons",
          'id="hunt-go"' in html and 'id="hunt-stop"' in html)
    check("client: the page has the web, the tracker and the tabs",
          'id="hunt-web"' in html and 'id="hunt-track"' in html
          and 'id="hunt-tab-recon"' in html and 'id="hunt-tab-report"' in html
          and 'id="hunt-tab-findings"' in html)
    check("client: the page has the campaign list and the detail drawer",
          'id="hunt-campaigns"' in html and 'id="hunt-detail"' in html)
    check("client: the topbar has a bug-hunt button", 'id="btn-hunt"' in html)

    check("client: the hunt module is loaded",
          "import * as H from './hunt.js'" in main)
    check("client: the hunt elements are cached",
          "H.cacheHuntElements()" in main)
    check("client: the hunt events are handled",
          "case 'hunt_begin':" in main and "H.huntEvent(msg)" in main)
    check("client: the finding event is handled",
          "case 'hunt_finding':" in main)
    check("client: the wave events are handled",
          "case 'hunt_wave_start':" in main and "case 'hunt_plan':" in main)
    check("client: the agent events are handled",
          "case 'hunt_agent_start':" in main
          and "case 'hunt_agent_tool':" in main
          and "case 'hunt_agent_done':" in main)
    check("client: the closing events are handled",
          "case 'hunt_end':" in main and "case 'hunt_closed':" in main)
    check("client: the snapshot's hunt state is applied",
          "if (s.hunt) H.renderHunt(s.hunt)" in main)
    check("client: a session switch clears the console",
          "H.resetHunt()" in main)
    check("client: the hunt button toggles the drawer",
          "H.toggleHunt()" in main)
    check("client: opening the console asks for a fresh snapshot",
          "conn.send({ op: 'hunt', session: state.active })" in main)
    check("client: the HACK button starts a campaign",
          "H.getHuntEl('hunt-go').onclick = () => H.startHunt()" in main)
    check("client: the stop button stops it",
          "H.getHuntEl('hunt-stop').onclick = () => H.stopHunt()" in main)
    check("client: the tabs are wired",
          "H.getHuntEl(`hunt-tab-${tab}`).onclick" in main)
    check("client: the detail drawer closes",
          "H.getHuntEl('hunt-detail-close').onclick" in main)
    check("client: the web can be collapsed",
          "H.getHuntEl('hunt-web-toggle').onclick" in main)
    check("client: the console redraws on resize",
          "H.bindHuntResize()" in main)
    check("client: Escape backs out of the console",
          "H.isDetailOpen()" in main and "H.closeHunt()" in main)

    check("client: the hunt ops are on the public API",
          "huntStart(payload)" in main and "huntStop()" in main
          and "huntCampaign(scope)" in main and "huntRefresh()" in main)
    check("client: the start op carries the target and the flags",
          "op: 'hunt_start'" in main and "fresh: !!el['hunt-fresh'].checked" in hunt_js
          and "loop: !!el['hunt-loop'].checked" in hunt_js)
    check("client: the stop op is the engine's own",
          "op: 'hunt_stop'" in main)
    check("client: a campaign is read back by scope",
          "op: 'hunt_campaign', scope" in main)

    check("hunt: the target form refuses an empty target",
          "a target is required" in hunt_js)
    check("hunt: the target form refuses a second campaign",
          "a campaign is already running" in hunt_js)
    check("hunt: the stop button says it is stopping",
          "stopping — cancelling the wave" in hunt_js)
    check("hunt: the web is drawn as SVG",
          "xmlns=\"http://www.w3.org/2000/svg\"" in hunt_js)
    check("hunt: ZIM-TRACK is the hub of the web",
          "ZIM-TRACK" in hunt_js and "hunt-hub" in hunt_js)
    check("hunt: the severity ring is drawn on the hub",
          "hunt-ring-seg" in hunt_js and "stroke-dasharray" in hunt_js)
    check("hunt: a node is one agent",
          "hunt-node" in hunt_js and "data-agent" in hunt_js)
    check("hunt: a thread is one agent's life",
          "hunt-thread" in hunt_js)
    check("hunt: a finding lands on the tracker",
          "function renderTracker" in hunt_js
          and "hunt-lane" in hunt_js)
    check("hunt: a severity lane filters the findings",
          "renderFindings(sev)" in hunt_js)
    check("hunt: a finding opens in the detail drawer",
          "export function openFindingDetail" in hunt_js
          and "EVIDENCE" in hunt_js and "REMEDIATION" in hunt_js)
    check("hunt: the report panel lists the campaigns on disk",
          "function renderCampaigns" in hunt_js
          and "CAMPAIGNS ON DISK" in html)
    check("hunt: a campaign opens into its waves",
          "export function renderCampaign" in hunt_js
          and "hunt-wave" in hunt_js)
    check("hunt: the recon tab paints the recon",
          "function renderRecon" in hunt_js)
    check("hunt: the tracker falls back to the open campaign",
          "openCampaign ? openCampaign.findings : []" in hunt_js)
    check("hunt: the recon falls back to the open campaign",
          "openCampaign ? openCampaign.recon : ''" in hunt_js)
    check("hunt: the newest campaign opens on a cold tab",
          "window.__zim.huntCampaign(campaigns[0].scope)" in hunt_js)
    check("hunt: the web collapses for the report tabs",
          "setWebCollapsed(true)" in hunt_js)
    check("hunt: a new wave opens the web again",
          "setWebCollapsed(false)" in hunt_js)
    check("hunt: the console escapes what it paints",
          "function esc(text)" in hunt_js)

    # The CSS: the console is a workspace, not a drawer. The web needs a square
    # to be a web, the tracker needs a rail and the report needs a column —
    # none of that fits in a 52vw drawer beside a transcript nobody is reading
    # while a campaign runs. It takes the screen, and the operator minimises it
    # to the side when they want the transcript back.
    check("css: the console is a fixed overlay",
          ".hunt {" in layout and "position: fixed" in layout)
    check("css: the console takes the whole screen",
          "left: 0;" in layout and "width: 100%;" in layout)
    check("css: the console does not squeeze the body",
          ":root.hunt-open { --hunt-w: 0px; }" in layout)
    check("css: the right rail steps aside for the console",
          ":root.hunt-open .rail-right { display: none; }" in layout)
    check("css: the console wins over the workbench",
          ":root.hunt-open .workbench { display: none; }" in layout)
    check("css: the console minimises to a strip",
          ":root.hunt-open.hunt-min { --hunt-w: 34px; }" in layout
          and ":root.hunt-min .hunt {" in layout)
    check("css: a minimised console hides everything but its head",
          ":root.hunt-min .hunt > :not(.hunt-head) { display: none; }" in layout)
    check("css: a minimised console gives the body its width back",
          ":root.hunt-min .hunt {" in layout and "width: 34px;" in layout)
    check("css: a minimised console turns its label on its side",
          "writing-mode: vertical-rl;" in layout)
    check("css: the tracker is a strip, not a column",
          "grid-template-columns: repeat(5, minmax(0, 1fr))" in layout)
    check("css: the web can collapse to a strip",
          ".hunt-web.collapsed {" in layout)
    check("css: the web's thread animates while an agent runs",
          "@keyframes hunt-flow" in layout)
    check("css: the hub pulses",
          "@keyframes hunt-pulse" in layout)
    check("css: a finding node flashes",
          "@keyframes hunt-node-flash" in layout)

    # The console is fullscreen, so it does not narrow — but the web is the one
    # part of it that is a fixed height, and on a short screen it has to give
    # height back or the report below it has no room to be read in.
    narrow = layout[layout.index("@media (max-width: 1100px)"):]
    check("css: the web gives back height on a small screen",
          ".hunt-web { max-height: min(260px, 34vh); }" in narrow)
    check("css: the web gives back more height below 900px",
          "@media (max-width: 900px)" in narrow
          and ".hunt-web { max-height: min(220px, 30vh); }" in narrow)
    check("css: the target field gets its own row on a phone",
          '.hunt-form input[type="text"] { flex: 1 1 100%; }' in narrow)

    # The client half of the minimise: the button exists, it is wired, and the
    # state is a class on :root so the CSS and the JS cannot drift apart.
    check("client: the console has a minimise button",
          'id="hunt-min"' in html)
    check("client: the minimise button is wired",
          "H.getHuntEl('hunt-min').onclick" in main)
    check("client: minimising is a class on the root",
          "classList.toggle('hunt-min'" in hunt_js)
    check("client: opening the console un-minimises it",
          "setMinimised(false)" in hunt_js)
    check("client: closing the console clears the minimise",
          "classList.remove('hunt-min')" in hunt_js)


def test_legibility() -> None:
    """The interface has to be readable, and that is a number, not an opinion.

    The complaint was "it looks too dark". It was measurable: the two dim text
    steps were 45% and 22% alpha, which on a black page is 3.6:1 and 1.6:1 —
    the faint step was effectively invisible and the dim step failed WCAG AA.
    The ambient layers made it worse: scanlines alone took the page's mean
    luminance from 5.90 to 2.89, more than the background colour itself.

    These pin the fix. The contrast maths is done here rather than in a browser
    so the test needs no browser, and it is done against the *worst* of the
    three curated themes — amber, whose yellow is the darkest on a dark page —
    so a theme that passes cannot be one that only passes on cyan.
    """
    static = ROOT / "zimzilla" / "web" / "static"
    theme = (static / "css" / "theme.css").read_text()
    layout = (static / "css" / "layout.css").read_text()

    def _lum(rgb):
        def f(v):
            v /= 255
            return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
        r, g, b = rgb
        return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)

    def _ratio(fg, bg):
        l1, l2 = _lum(fg), _lum(bg)
        hi, lo = max(l1, l2), min(l1, l2)
        return (hi + 0.05) / (lo + 0.05)

    def _mix(a, b, pct):
        return tuple(a[i] * pct + b[i] * (1 - pct) for i in range(3))

    # The alphas the stylesheet actually declares, read out of it rather than
    # duplicated here — a test that hardcodes its own copy passes after the
    # stylesheet drifts.
    import re
    def _alpha(var: str) -> float:
        m = re.search(rf"--{var}: color-mix\(in srgb, var\(--primary\) (\d+)%",
                      theme)
        return int(m.group(1)) / 100 if m else 0.0

    dim_a = _alpha("text-dim")
    faint_a = _alpha("text-faint")
    check("legibility: the dim step is declared as an alpha",
          dim_a > 0, str(dim_a))
    check("legibility: the faint step is declared as an alpha",
          faint_a > 0, str(faint_a))

    # The page is lifted off pure black, and the lift is a variable so a theme
    # switch moves it too.
    check("legibility: the page is not pure black",
          "--page: color-mix(in srgb, var(--primary)" in theme)
    check("legibility: the body paints the lifted page",
          "background: var(--page);" in theme)
    check("legibility: the rails paint the lifted page",
          "background: var(--page);" in layout)

    # The lift is read out of the stylesheet, not duplicated here: a test that
    # hardcodes its own copy keeps passing after the stylesheet drifts.
    m = re.search(r"--page: color-mix\(in srgb, var\(--primary\) (\d+)%", theme)
    page_a = int(m.group(1)) / 100 if m else 0.0
    check("legibility: the page lift is declared", page_a > 0, str(page_a))

    # Every curated theme, against the page it actually renders on.
    themes = {"green": (0, 255, 65), "amber": (255, 176, 0),
              "cyan": (0, 255, 213)}
    for name, primary in themes.items():
        page = _mix(primary, (0, 0, 0), page_a)
        dim = _ratio(_mix(primary, page, dim_a), page)
        faint = _ratio(_mix(primary, page, faint_a), page)
        check(f"legibility: {name} dim text clears WCAG AA",
              dim >= 4.5, f"{dim:.2f}:1")
        check(f"legibility: {name} faint text clears WCAG AA",
              faint >= 4.5, f"{faint:.2f}:1")
        # The steps still have to be steps: a faint that is as bright as the
        # dim is a hierarchy that has been flattened to pass a test.
        check(f"legibility: {name} faint is quieter than dim",
              faint < dim, f"{faint:.2f} vs {dim:.2f}")

    # Surfaces sit ON the page, not under it. Every panel used to be painted
    # from `--bg` — pure black — at 2–4% primary, which after the page was
    # lifted made every panel a darker hole than the page it sat on. The
    # hierarchy was inverted: the background was brighter than the cards.
    #
    # The second half of that bug was subtler and survived the first fix:
    # `--surface` was declared *identically* to `--page` (both 10% primary), so
    # every card, tool output and modal body was painted the exact colour of
    # the page behind it. The panels were not translucent — they were invisible,
    # and the interface read as one flat sheet. The three steps have to be three
    # different colours, and they have to be in order.
    def _surface_alpha(var: str) -> float:
        m = re.search(rf"--{var}: color-mix\(in srgb, var\(--primary\) (\d+)%",
                      theme)
        return int(m.group(1)) / 100 if m else 0.0

    surf_a = _surface_alpha("surface")
    surf2_a = _surface_alpha("surface-2")
    check("legibility: the surface is a step above the page",
          surf_a > page_a, f"surface {surf_a} vs page {page_a}")
    check("legibility: the second surface is a step above the first",
          surf2_a > surf_a, f"surface-2 {surf2_a} vs surface {surf_a}")
    # And the step has to be big enough to see. 13% -> 20% is a 1.2:1 luminance
    # ratio on the worst theme; anything under 1.1:1 is a step that is only
    # there in the stylesheet.
    for name, primary in themes.items():
        page = _mix(primary, (0, 0, 0), page_a)
        surf = _mix(primary, (0, 0, 0), surf_a)
        check(f"legibility: {name} the surface is visibly above the page",
              _ratio(surf, page) >= 1.1, f"{_ratio(surf, page):.2f}:1")

    # Every panel is painted from the surface variables, not from an ad-hoc
    # mix. The ad-hoc mixes were where the transparency came from: a
    # `color-mix(in srgb, A 88%, B 4%)` sums to 92%, and CSS reads the missing
    # 8% as alpha — so the top bar, the composer, the picker panels and the
    # modal card were all literally see-through, and the matrix rain showed
    # through them.
    adhoc = [ln.strip() for ln in layout.splitlines()
             if "background: color-mix(in srgb, var(--page)" in ln]
    check("legibility: no panel is painted from an ad-hoc page mix",
          not adhoc, f"{len(adhoc)}: {adhoc[:3]}")
    # A `color-mix` whose two percentages do not sum to 100 is a translucent
    # surface by accident. Nothing in the stylesheet should be one.
    import re as _re
    translucent = []
    for fname in ("layout.css", "theme.css"):
        for i, ln in enumerate((static / "css" / fname).read_text().splitlines(), 1):
            for m in _re.finditer(r"color-mix\(in srgb, ([^;]+)\)", ln):
                body = m.group(1)
                if "transparent" in body:
                    continue
                pcts = [int(x) for x in _re.findall(r"(\d+)%", body)]
                if len(pcts) == 2 and sum(pcts) != 100:
                    translucent.append(f"{fname}:{i} {ln.strip()}")
    check("legibility: no surface is accidentally translucent",
          not translucent, f"{len(translucent)}: {translucent[:3]}")

    # The two remaining `--bg` surfaces are deliberate dark backdrops, not
    # panels: the modal scrim (which has to dim the page behind it) and the
    # screenshot well (which has to be darker than the picture it frames).
    # Anything else painted from pure black is the inversion coming back.
    bg_surfaces = [ln.strip() for ln in layout.splitlines()
                   if "background: color-mix(in srgb, var(--bg) " in ln]
    check("legibility: only the scrim and the shot well are painted from black",
          len(bg_surfaces) == 2, f"{len(bg_surfaces)}: {bg_surfaces}")

    # The ambient layers are atmosphere, not a veil. Scanlines were the single
    # biggest darkener in the interface.
    check("legibility: the scanlines are a hint, not a veil",
          "opacity: 0.07;" in theme)
    check("legibility: the scanline stripe is lighter",
          "color-mix(in srgb, var(--bg) 22%, transparent) 3px" in theme)
    check("legibility: the vignette does not swallow the edges",
          "color-mix(in srgb, var(--bg) 24%, transparent) 100%" in theme)


def test_web_system_theme() -> None:
    """`system` has to work in the browser, not just in the terminal.

    The TUI asks the terminal for its palette over OSC 4/10/11 — the terminal
    is the thing painting the colours, so it is the authority. The web
    front-end has no tty at all: it is a browser talking to a server, so the
    OSC query returns nothing and `get_palette("system")` with no colours
    silently returned the *green* palette. The theme was offered in the picker
    and did nothing.

    The colours are still on disk — omarchy's aether writes the generated
    scheme to `~/.local/state/omarchy/current/theme/colors.toml` and renders it
    into every terminal's config — so the fix is to read them from there. These
    pin the reader, the merge, and the wiring into the harness.
    """
    from unittest import mock

    from zimzilla import theme as theme_mod
    from zimzilla.termcolors import (ANSI_SLOTS, _parse_scheme, desktop_colors,
                                     parse_colors)
    from zimzilla.theme import SYSTEM_THEME, get_palette

    # ---- the parser, against a captured colors.toml ------------------------
    # The real file, verbatim in shape: semantic keys, no `black`/`white`.
    toml = (
        'mode = "dark"\n'
        'accent = "#757c96"\n'
        'background = "#040615"\n'
        'foreground = "#eff3ff"\n'
        'red = "#988ea5"\n'
        'yellow = "#cdf5ff"\n'
        'green = "#a7c4da"\n'
        'cyan = "#bfd9fc"\n'
        'blue = "#757c96"\n'
        'magenta = "#a7a5c6"\n'
        'bright_red = "#aea2bf"\n'
        'bright_cyan = "#d0f1ff"\n'
    )
    c = _parse_scheme(toml)
    check("system-web: the background parses", c.bg == "#040615", repr(c.bg))
    check("system-web: the foreground parses", c.fg == "#eff3ff", repr(c.fg))
    check("system-web: the ANSI slots land on their own indices",
          c.ansi.get(1) == "#988ea5" and c.ansi.get(6) == "#bfd9fc",
          repr(c.ansi))
    check("system-web: the bright slots land on 8..15",
          c.ansi.get(9) == "#aea2bf" and c.ansi.get(14) == "#d0f1ff",
          repr(c.ansi))
    check("system-web: a key that is not a colour is ignored",
          "mode" not in c.ansi and c.bg == "#040615")
    check("system-web: garbage yields nothing rather than raising",
          not _parse_scheme("not a theme file at all").any())

    # ---- the terminal-config spellings ------------------------------------
    # alacritty/kitty spell the slots `color0`..`color15`; ghostty spells them
    # `palette = N=#rrggbb`. A theme directory has all of them, and the reader
    # has to understand each or it silently drops half the palette.
    kitty = "color0 #040615\ncolor1 #988ea5\ncolor8 #5c5d63\ncolor15 #f3f6ff\n"
    k = _parse_scheme(kitty)
    check("system-web: kitty's colorN spelling parses",
          k.ansi.get(0) == "#040615" and k.ansi.get(8) == "#5c5d63"
          and k.ansi.get(15) == "#f3f6ff", repr(k.ansi))
    # A full sixteen-slot terminal config, which is what a theme directory
    # actually holds — the merge test below needs all of them.
    full_kitty = "".join(
        f"color{i} #{'%02x' % (i * 16)}{'%02x' % (i * 16)}{'%02x' % (i * 16)}\n"
        for i in range(16))
    ghostty = "palette = 0=#040615\npalette = 3=#cdf5ff\npalette = 15=#f3f6ff\n"
    g = _parse_scheme(ghostty)
    check("system-web: ghostty's palette = N= spelling parses",
          g.ansi.get(0) == "#040615" and g.ansi.get(3) == "#cdf5ff"
          and g.ansi.get(15) == "#f3f6ff", repr(g.ansi))

    # ---- the merge --------------------------------------------------------
    # `colors.toml` has no `black`/`white`/`bright_black`/`bright_white` — it
    # spells those `background`/`foreground`/`muted`/`bright_foreground`. The
    # rendered terminal configs have all sixteen. Reading only the first file
    # that answers leaves four slots to fall back on green, which is a palette
    # that is half one theme and half another.
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        (d / "colors.toml").write_text(toml)
        (d / "kitty.conf").write_text(full_kitty)
        merged = desktop_colors(d)
        check("system-web: the files are merged, not first-one-wins",
              merged is not None and len(merged.ansi) == ANSI_SLOTS,
              f"{len(merged.ansi) if merged else 0} slots")
        check("system-web: the merge keeps the source's semantic keys",
              merged.bg == "#040615" and merged.fg == "#eff3ff")
        check("system-web: the merge fills the slots the source lacks",
              merged.ansi.get(0) == "#000000" and merged.ansi.get(8) == "#808080",
              repr(merged.ansi))
        # The source wins where both have a slot: `colors.toml` is the
        # generated scheme, the terminal config is a rendered copy of it.
        check("system-web: the source wins over the rendered copy",
              merged.ansi.get(1) == "#988ea5", repr(merged.ansi.get(1)))
    # A directory with no theme in it is not an error, it is "no answer".
    with tempfile.TemporaryDirectory() as td:
        check("system-web: an empty theme dir yields None",
              desktop_colors(Path(td)) is None)
    check("system-web: a missing theme dir yields None",
          desktop_colors(Path("/nonexistent/theme/dir")) is None)

    # ---- the palette it produces ------------------------------------------
    # The same mapping the TUI's `system_palette` uses, so the two front-ends
    # agree on what `system` means.
    colors = parse_colors(
        b"\x1b]11;rgb:0404/0606/1515\x1b\\"
        b"\x1b]10;rgb:efef/f3f3/ffff\x1b\\"
        b"\x1b]4;1;rgb:9898/8e8e/a5a5\x1b\\"
        b"\x1b]4;3;rgb:cdcd/f5f5/ffff\x1b\\"
        b"\x1b]4;6;rgb:bfbf/d9d9/fcfc\x1b\\"
        b"\x1b]4;8;rgb:5c5c/5d5d/6363\x1b\\")
    pal = get_palette(SYSTEM_THEME, colors=colors)
    check("system-web: the palette takes the terminal's background",
          pal.bg == "#040615", pal.bg)
    check("system-web: the palette takes the terminal's foreground",
          pal.primary == "#eff3ff", pal.primary)
    check("system-web: the palette takes the terminal's accent",
          pal.accent == "#bfd9fc", pal.accent)
    check("system-web: the palette takes the terminal's dim",
          pal.dim == "#5c5d63", pal.dim)
    # With no colours at all it still degrades to green rather than to a hole.
    check("system-web: no colours degrades to the default palette",
          get_palette(SYSTEM_THEME).primary == "#00ff41")

    # ---- the wiring -------------------------------------------------------
    # The harness has to *pass* the colours. `get_palette(cfg.theme)` with no
    # `colors` is exactly the bug: `system` silently became green.
    harness_src = (ROOT / "zimzilla" / "web" / "harness.py").read_text()
    check("system-web: the harness reads the desktop palette",
          "desktop_colors()" in harness_src)
    check("system-web: the harness passes the colours to get_palette",
          "get_palette(cfg.theme, colors=self.term_colors)" in harness_src)
    check("system-web: a switch re-reads the desktop palette",
          "if name == theme_mod.SYSTEM_THEME:" in harness_src)

    # And the picker has to offer it. It was filtered out of the grid, so the
    # one theme that is not a fixed palette was the one theme you could not
    # click.
    render = (ROOT / "zimzilla" / "web" / "static" / "js" / "render.js").read_text()
    check("system-web: the picker offers system",
          "state.themes.includes('system')" in render)
    check("system-web: the system swatch is painted from the real palette",
          "state.systemSwatch" in render)
    check("system-web: the swatch colour travels in the state payload",
          '"system_swatch"' in harness_src)
    main_js = (ROOT / "zimzilla" / "web" / "static" / "js" / "main.js").read_text()
    check("system-web: the client stores the swatch colour",
          "systemSwatch: s.system_swatch" in main_js)
    check("system-web: /theme system is in the palette menu",
          "'/theme system'" in main_js)

    # ---- end to end, through the harness ----------------------------------
    from zimzilla.config import Config
    from zimzilla.web.bus import EventBus
    from zimzilla.web.harness import WebHarness

    cfg = Config(api_key="test", model="stub", workdir=ROOT)
    with mock.patch("zimzilla.web.harness.desktop_colors", return_value=colors):
        h = WebHarness(cfg, EventBus())
        res = h.set_theme("system")
        check("system-web: switching to system succeeds", res["ok"], str(res))
        check("system-web: the harness palette is the desktop's",
              h.palette.primary == "#eff3ff", h.palette.primary)
        check("system-web: the state payload carries the swatch",
              h.state_payload().get("system_swatch") == "#eff3ff",
              str(h.state_payload().get("system_swatch")))
        # And switching away and back re-reads it, so a theme generator that
        # re-themes the desktop while the server runs is followed.
        h.set_theme("green")
        check("system-web: switching away restores the curated palette",
              h.palette.primary == "#00ff41", h.palette.primary)
        h.set_theme("system")
        check("system-web: switching back re-reads the desktop palette",
              h.palette.primary == "#eff3ff", h.palette.primary)


def test_first_turn_warmup() -> None:
    """The first turn of a session must not pay the SDK import.

    The complaint was "the first request of the model takes like 10 seconds to
    load on both web and zimzilla". It was two costs, serialized:

    1. ``import anthropic`` — measured 2.2–5.7s on this machine, done lazily
       inside ``_stream_once``, so it landed after the operator pressed send.
    2. The launch-time update check — a ``git fetch`` that measured 3.2–8.0s.
       It ran *before* the warm-up thread was started, so the import did not
       even begin until the fetch was over and the two added up.

    The fix is ordering: start the warm-up at the top of ``main``, before the
    update check, so the two overlap. These pin that ordering, because it is
    invisible in the code and trivially undone by moving one line.
    """
    import re

    main_src = (ROOT / "zimzilla" / "__main__.py").read_text()
    agent_src = (ROOT / "zimzilla" / "agent.py").read_text()
    server_src = (ROOT / "zimzilla" / "web" / "server.py").read_text()

    # The warm-up is started before the update check, not after it. Both
    # markers must exist, and the warm-up must come first.
    warm_at = main_src.find("agent_mod.start_warm_imports()")
    update_at = main_src.find("update_mod.run(")
    check("warmup: main starts the warm-up", warm_at != -1)
    check("warmup: main runs the update check", update_at != -1)
    check("warmup: the warm-up starts before the update check",
          warm_at != -1 and update_at != -1 and warm_at < update_at,
          f"warm at {warm_at}, update at {update_at}")

    # The warm-up is idempotent, so the front-ends can call it again without
    # spawning a second thread — and so a launch that went through `main` does
    # not pay for two.
    check("warmup: start_warm_imports is guarded by a lock",
          "_WARM_LOCK" in agent_src and "with _WARM_LOCK:" in agent_src)
    check("warmup: start_warm_imports is idempotent",
          "_WARM_STARTED" in agent_src)

    # Both front-ends still call it, so a session that never went through
    # `main` (a test, an embedder) is warmed too.
    check("warmup: the web server starts the warm-up",
          "start_warm_imports()" in server_src)
    check("warmup: the TUI starts the warm-up",
          "start_warm_imports()" in main_src)

    # The transport under the SDK is warmed too. Building the client imports
    # httpcore2, which measured 0.15–0.26s and used to land on the first turn
    # because `Agent.client` is a lazy property.
    check("warmup: the HTTP transport is warmed with the SDK",
          "import httpcore2" in agent_src)

    # And the warm-up must never be able to break a launch.
    warm_body = agent_src[agent_src.find("def warm_imports"):]
    warm_body = warm_body[:warm_body.find("\n_WARM_STARTED")]
    check("warmup: a failed import cannot break startup",
          "except Exception:" in warm_body)


# ---------------------------------------------------------------------------

def main() -> int:
    tests = [
        test_bus_coalesces,
        test_bus_preserves_order,
        test_bus_backpressure,
        test_bus_fanout,
        test_bus_coalesces_shell_output,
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
        test_bash_streams,
        test_bash_timeout_kills_the_group,
        test_shell_stream_events,
        test_shell_history_is_bounded,
        test_pane_snapshots,
        test_pane_ops,
        test_pane_events_reach_the_bus,
        test_shot_route,
        test_workbench_client,
        test_terminal_client,
        test_hunt_console,
        test_legibility,
        test_web_system_theme,
        test_first_turn_warmup,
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

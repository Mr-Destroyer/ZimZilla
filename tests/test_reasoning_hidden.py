"""Regression suite for "the model thinks and the harness shows nothing".

Run:  ./.venv/bin/python tests/test_reasoning_hidden.py

The operator asked:

    "also I think the issue is I'm using nousai model rn , when the model
     thinks it doesn't show in the harness , why is that ? fix that too"

The answer, measured against the live host on 2026-12-30, is that this is not
a harness bug. The harness forwards reasoning correctly — ``openai/gpt-oss-120b``
on the same key paints a reasoning block in the web UI, and
``deepseek-ai/deepseek-v4.1-flash`` forwards ``reasoning_content`` 3/3. What
happens on the free ids an operator lands on by default is that Nousai's
*primary* route strips the reasoning out of the response:

    nous/deepseek-v4.1-flash-free        0/8 runs forwarded reasoning_content
    nous/deepseek-v4.1-flash-1214-free   0/3
    deepseek-ai/deepseek-v4.1-flash      3/3   (same key, same protocol)
    openai/gpt-oss-120b                  3/3

and every run that came back on ``x-nous-route: fallback`` did forward it. The
route also strips ``completion_tokens_details.reasoning_tokens`` on the primary
path, so the usage block cannot be used as evidence there either.

So the fix is not "make the thinking appear" — it cannot, the bytes never
arrive. The fix is that the harness must stop being silent about it: a turn
that took a minute and produced three lines is indistinguishable, from the
operator's seat, from a model that simply did not reason. What is pinned here:

1. **The evidence is read.** ``openai_compat.Usage`` carries
   ``reasoning_tokens`` from ``completion_tokens_details`` (and the flat
   spelling), so a route that bills thinking and forwards none of it can be
   told apart from one that did not think.
2. **The notice fires, once.** ``reasoning_hidden`` is emitted when reasoning
   was billed and no reasoning delta arrived, or when the model id is in the
   measured table of ids that strip it. Once per session, re-armed by
   ``set_model`` — it is a property of the route, not of the turn.
3. **It does not fire on a route that forwards.** A model that streams
   ``reasoning_delta`` never gets the notice, and an id nobody has measured is
   not accused of anything.
4. **The notice names the swap.** A line that only says "your thinking is
   hidden" leaves the operator with nothing to do; the suggestion is a model on
   the same key that does forward it.

No network: the stream is faked, as ``test_reasoning.py`` does.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from zimzilla import nousai as ns  # noqa: E402
from zimzilla import openai_compat as oa  # noqa: E402
from zimzilla.agent import Agent  # noqa: E402
from zimzilla.config import Config  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    RESULTS.append((name, ok, extra))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {extra}")


# ---------------------------------------------------------------------------
# Fakes — the shape `_stream_once` reads
# ---------------------------------------------------------------------------

class _Delta:
    def __init__(self, dtype: str, **fields):
        self.type = dtype
        self.__dict__.update(fields)


class _Event:
    def __init__(self, etype: str, delta=None):
        self.type = etype
        self.delta = delta


class _Blk:
    def __init__(self, **k):
        self.__dict__.update(k)

    def model_dump(self, exclude_none: bool = False) -> dict:
        return {k: v for k, v in self.__dict__.items()
                if not (exclude_none and v is None)}


class _Usage:
    def __init__(self, input_tokens=0, output_tokens=0, reasoning_tokens=0):
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.reasoning_tokens = reasoning_tokens


class _Msg:
    def __init__(self, content, stop_reason="end_turn", usage=None):
        self.content = content
        self.stop_reason = stop_reason
        self.usage = usage


class _Stream:
    def __init__(self, events, final):
        self._events = events
        self._final = final

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def __aiter__(self):
        for e in self._events:
            yield e

    async def get_final_message(self):
        return self._final


class _Messages:
    def __init__(self, stream):
        self._stream = stream

    def stream(self, **kwargs):
        return self._stream


class _Client:
    def __init__(self, stream):
        self.messages = _Messages(stream)


def _cfg(workdir: Path, **kw) -> Config:
    # The Nousai host, because the measured table is keyed on the source and
    # `active_key` matches by host. No request is ever made: the client is
    # replaced below.
    return Config.from_env(workdir=workdir, api_key="x",
                           base_url="https://nousai.site/api/v1", **kw)


def _agent_with(stream, tmp: Path, **kw) -> Agent:
    agent = Agent(_cfg(tmp, **kw))
    agent._client = _Client(stream)
    return agent


def _turn(agent: Agent, text: str = "hi") -> list[dict]:
    """Run one real turn and collect every event it yields."""
    async def run():
        out = []
        async for ev in agent.run_turn(text):
            out.append(ev)
        return out
    return asyncio.run(run())


def _kinds(events: list[dict]) -> list[str]:
    return [e.get("type") for e in events]


# ---------------------------------------------------------------------------
# 1 — the usage block's reasoning count is read
# ---------------------------------------------------------------------------

def test_usage_reads_reasoning_tokens() -> None:
    """`completion_tokens_details.reasoning_tokens` must survive the parse."""
    u = oa._usage_from({
        "prompt_tokens": 43, "completion_tokens": 1500,
        "completion_tokens_details": {"reasoning_tokens": 1054},
    })
    check("usage: nested reasoning_tokens is read",
          u.reasoning_tokens == 1054, f"got {u.reasoning_tokens}")
    check("usage: the billed counts are unchanged",
          (u.input_tokens, u.output_tokens) == (43, 1500),
          f"got {(u.input_tokens, u.output_tokens)}")

    flat = oa._usage_from({"prompt_tokens": 1, "completion_tokens": 2,
                           "reasoning_tokens": 7})
    check("usage: the flat spelling is read too",
          flat.reasoning_tokens == 7, f"got {flat.reasoning_tokens}")

    none = oa._usage_from({"prompt_tokens": 1, "completion_tokens": 2})
    check("usage: absent details is 0, not an error",
          none.reasoning_tokens == 0, f"got {none.reasoning_tokens}")

    check("usage: a non-dict is still an empty Usage",
          oa._usage_from(None).reasoning_tokens == 0)


# ---------------------------------------------------------------------------
# 2 — the notice fires when reasoning was billed and not forwarded
# ---------------------------------------------------------------------------

def test_notice_fires_on_billed_but_unforwarded(tmp: Path) -> None:
    """The direct evidence: tokens billed, no reasoning delta arrived."""
    stream = _Stream(
        [_Event("content_block_delta", _Delta("text_delta", text="391"))],
        _Msg([_Blk(type="text", text="391")],
             usage=_Usage(10, 500, reasoning_tokens=420)),
    )
    # An id nobody has measured, so only the usage evidence can speak.
    agent = _agent_with(stream, tmp, model="some/unmeasured-model")
    events = _turn(agent)

    hidden = [e for e in events if e.get("type") == "reasoning_hidden"]
    check("notice: fires when reasoning was billed and not forwarded",
          len(hidden) == 1, f"got {len(hidden)}")
    if hidden:
        check("notice: carries the billed token count",
              hidden[0].get("tokens") == 420, str(hidden[0]))
        check("notice: names the model",
              hidden[0].get("model") == "some/unmeasured-model", str(hidden[0]))


# ---------------------------------------------------------------------------
# 3 — it does NOT fire when the thinking arrives
# ---------------------------------------------------------------------------

def test_no_notice_when_reasoning_arrives(tmp: Path) -> None:
    """A route that forwards its thinking must never be accused."""
    stream = _Stream(
        [
            _Event("content_block_delta",
                   _Delta("thinking_delta", thinking="Let me work it out.")),
            _Event("content_block_delta", _Delta("text_delta", text="391")),
        ],
        _Msg([_Blk(type="text", text="391")],
             usage=_Usage(10, 500, reasoning_tokens=420)),
    )
    agent = _agent_with(stream, tmp, model="some/unmeasured-model")
    events = _turn(agent)

    check("notice: silent when reasoning_delta arrived",
          "reasoning_hidden" not in _kinds(events), str(_kinds(events)))
    check("notice: the reasoning itself still reaches the UI",
          "reasoning_delta" in _kinds(events), str(_kinds(events)))


def test_no_notice_without_evidence(tmp: Path) -> None:
    """No usage block and an unmeasured id: nothing to say, so say nothing."""
    stream = _Stream(
        [_Event("content_block_delta", _Delta("text_delta", text="391"))],
        _Msg([_Blk(type="text", text="391")], usage=None),
    )
    agent = _agent_with(stream, tmp, model="some/unmeasured-model")
    events = _turn(agent)

    check("notice: silent with no usage block and no measurement",
          "reasoning_hidden" not in _kinds(events), str(_kinds(events)))


# ---------------------------------------------------------------------------
# 4 — the measured table speaks when the usage block cannot
# ---------------------------------------------------------------------------

def test_measured_table_fires_without_usage_evidence(tmp: Path) -> None:
    """Nousai's primary route strips the usage detail too — the table is the
    only thing that can speak for the free ids an operator lands on."""
    stream = _Stream(
        [_Event("content_block_delta", _Delta("text_delta", text="391"))],
        _Msg([_Blk(type="text", text="391")],
             usage=_Usage(17, 604, reasoning_tokens=0)),
    )
    agent = _agent_with(stream, tmp, model="nous/deepseek-v4.1-flash-free")
    events = _turn(agent)

    hidden = [e for e in events if e.get("type") == "reasoning_hidden"]
    check("table: fires for a measured stripping id with no usage evidence",
          len(hidden) == 1, f"got {len(hidden)}")
    if hidden:
        check("table: marked as measured rather than billed",
              hidden[0].get("measured") is True, str(hidden[0]))
        check("table: suggests a model that forwards it",
              hidden[0].get("suggestion") == "deepseek-ai/deepseek-v4.1-flash",
              str(hidden[0].get("suggestion")))


def test_measured_table_is_silent_for_a_forwarding_id(tmp: Path) -> None:
    """A measured-forwarding id must not be accused even with no deltas."""
    stream = _Stream(
        [_Event("content_block_delta", _Delta("text_delta", text="391"))],
        _Msg([_Blk(type="text", text="391")],
             usage=_Usage(43, 1500, reasoning_tokens=0)),
    )
    agent = _agent_with(stream, tmp, model="deepseek-ai/deepseek-v4.1-flash")
    events = _turn(agent)

    check("table: silent for a measured forwarding id",
          "reasoning_hidden" not in _kinds(events), str(_kinds(events)))


# ---------------------------------------------------------------------------
# 5 — once per session, re-armed by a model switch
# ---------------------------------------------------------------------------

def test_notice_is_once_per_session(tmp: Path) -> None:
    """A line repeated on every reply is noise the operator scrolls past."""
    def stream():
        return _Stream(
            [_Event("content_block_delta", _Delta("text_delta", text="ok"))],
            _Msg([_Blk(type="text", text="ok")],
                 usage=_Usage(10, 100, reasoning_tokens=50)),
        )

    agent = _agent_with(stream(), tmp, model="some/unmeasured-model")
    first = _turn(agent)
    check("once: fires on the first turn",
          "reasoning_hidden" in _kinds(first), str(_kinds(first)))

    agent._client = _Client(stream())
    second = _turn(agent)
    check("once: silent on the second turn",
          "reasoning_hidden" not in _kinds(second), str(_kinds(second)))

    # A different model on the same route may well forward its thinking, so
    # the notice has to be able to speak again.
    agent.set_model("some/unmeasured-model")
    agent._client = _Client(stream())
    third = _turn(agent)
    check("once: re-armed by set_model",
          "reasoning_hidden" in _kinds(third), str(_kinds(third)))


# ---------------------------------------------------------------------------
# 6 — the measured table itself
# ---------------------------------------------------------------------------

def test_measured_table() -> None:
    """Three-valued: False is a measurement, None is "nobody looked"."""
    check("table: a measured forwarding id is True",
          ns.forwards_reasoning("deepseek-ai/deepseek-v4.1-flash") is True)
    check("table: a measured stripping id is False",
          ns.forwards_reasoning("nous/deepseek-v4.1-flash-free") is False)
    check("table: an unmeasured id is None, not False",
          ns.forwards_reasoning("some/never-looked-at-this") is None)
    check("table: empty is None", ns.forwards_reasoning("") is None)

    check("table: a suggestion is offered for a stripping id",
          ns.suggest_reasoning_model("nous/deepseek-v4.1-flash-free")
          == "deepseek-ai/deepseek-v4.1-flash")
    check("table: no suggestion for a forwarding id",
          ns.suggest_reasoning_model("deepseek-ai/deepseek-v4.1-flash") == "")
    check("table: no suggestion for an unmeasured id",
          ns.suggest_reasoning_model("some/never-looked-at-this") == "")

    # The suggestion must be a model the table itself says forwards it, or the
    # notice would point the operator at another silent route.
    for stripped in ns.REASONING_STRIPPED:
        swap = ns.suggest_reasoning_model(stripped)
        check(f"table: the swap for {stripped} forwards reasoning",
              ns.forwards_reasoning(swap) is True, swap)


# ---------------------------------------------------------------------------
# 7 — the notice is not emitted for a non-Nousai route
# ---------------------------------------------------------------------------

def test_table_is_nousai_only(tmp: Path) -> None:
    """The table is a measurement of one host; it must not speak for another."""
    stream = _Stream(
        [_Event("content_block_delta", _Delta("text_delta", text="ok"))],
        _Msg([_Blk(type="text", text="ok")],
             usage=_Usage(10, 100, reasoning_tokens=0)),
    )
    agent = Agent(Config.from_env(workdir=tmp, api_key="x",
                                  base_url="http://localhost:4001",
                                  model="nous/deepseek-v4.1-flash-free"))
    agent._client = _Client(stream)
    events = _turn(agent)

    check("table: silent on a route that is not Nousai",
          "reasoning_hidden" not in _kinds(events), str(_kinds(events)))


# ---------------------------------------------------------------------------
# 8 — the web client and the TUI both handle the event
# ---------------------------------------------------------------------------

def test_clients_handle_the_event() -> None:
    """An event the front-ends do not know is an event nobody sees."""
    web = (ROOT / "zimzilla" / "web" / "static" / "js" / "main.js").read_text(
        encoding="utf-8")
    check("web: the event has a case arm",
          "case 'reasoning_hidden'" in web)
    check("web: the arm names the swap",
          "msg.suggestion" in web and "/model " in web)

    tui = (ROOT / "zimzilla" / "ui" / "app.py").read_text(encoding="utf-8")
    check("tui: the event has a branch",
          'etype == "reasoning_hidden"' in tui)
    check("tui: the branch names the swap",
          "ev.get(\"suggestion\")" in tui or "ev['suggestion']" in tui)


def main() -> int:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        test_usage_reads_reasoning_tokens()
        test_notice_fires_on_billed_but_unforwarded(tmp)
        test_no_notice_when_reasoning_arrives(tmp)
        test_no_notice_without_evidence(tmp)
        test_measured_table_fires_without_usage_evidence(tmp)
        test_measured_table_is_silent_for_a_forwarding_id(tmp)
        test_notice_is_once_per_session(tmp)
        test_measured_table()
        test_table_is_nousai_only(tmp)
        test_clients_handle_the_event()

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

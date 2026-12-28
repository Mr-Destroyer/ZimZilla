"""Regression suite for operator memory and the persistent /usage ledger.

Run:  python tests/test_memory_usage.py

Offline. Covers what gets remembered, what deliberately does not, persistence
and permissions, usage aggregation/ranking/days, and the TUI wiring.
"""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_HOME = Path(tempfile.mkdtemp(prefix="zim-memhome-"))
os.environ["ZIMZILLA_HOME"] = str(_HOME)
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from zimzilla import memory as mem  # noqa: E402
from zimzilla import usage as usg  # noqa: E402
from zimzilla.config import Config  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    RESULTS.append((name, ok, extra))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {extra}")


def test_memory(tmp: Path) -> None:
    path = tmp / "memory.json"
    m = mem.Memory(path)
    text = ("My name is Zim and I like dark terminals, fast cars. "
            "I hate light mode. I always use short answers. "
            "My favourite editor is Neovim. Remember that this project is ZimZilla.")
    learned = m.learn(text)
    kinds = [(f.kind, f.text) for f in learned]
    check("memory: the name is learned", ("identity", "Zim") in kinds, str(kinds))
    check("memory: likes are learned", any(k == "like" for k, _ in kinds), str(kinds))
    check("memory: dislikes are learned",
          any(k == "dislike" for k, _ in kinds), str(kinds))
    check("memory: preferences are learned",
          any(k == "preference" for k, _ in kinds), str(kinds))
    check("memory: explicit notes are learned",
          any(k == "note" and "ZimZilla" in v for k, v in kinds), str(kinds))
    check("memory: it does not treat 'I am tired' as identity",
          not any(v == "tired" for k, v in kinds))
    note = m.prompt_note()
    check("memory: the prompt carries the name", "Zim" in note, note[:200])
    check("memory: the prompt labels itself",
          "OPERATOR MEMORY" in note and "current request" in note.lower(), note[:200])
    check("memory: facts deduplicate", len(m.learn("my name is Zim")) == 1 and
          len([f for f in m.facts if f.text == "Zim"]) == 1)

    reloaded = mem.Memory(path)
    check("memory: it persists", any(f.text == "Zim" for f in reloaded.facts))
    check("memory: mode 600", oct(path.stat().st_mode & 0o777) == "0o600",
          oct(path.stat().st_mode & 0o777))
    check("memory: forget removes a match", m.forget("light mode") == 1)
    check("memory: forget is gone", "light mode" not in m.prompt_note())
    m.clear()
    check("memory: clear empties it", not m.facts and not m.prompt_note())

    secret = m.learn("remember that my key is sk-abcdefghijklmnopqrstuvwxyz")
    check("memory: credentials are redacted",
          all("sk-abcdef" not in f.text for f in secret), str(secret))


def test_usage(tmp: Path) -> None:
    path = tmp / "usage.json"
    u = usg.UsageStats(path)
    now = time.time()
    u.record("gpt-4o:free", "crowllm", 1200, 300, 0.0, when=now - 86400 * 2)
    u.record("gpt-4o:free", "crowllm", 1000, 200, 0.0, when=now - 86400)
    u.record("deepseek:free", "numes", 800, 100, 0.001, when=now)
    totals = u.data["totals"]
    check("usage: turns aggregate", totals["turns"] == 3, str(totals))
    check("usage: input aggregates", totals["input"] == 3000, str(totals))
    check("usage: output aggregates", totals["output"] == 600, str(totals))
    check("usage: cost aggregates", abs(totals["cost"] - 0.001) < 1e-9, str(totals))
    # Keys are canonical: the `:free` marker is a route's price tag, not part
    # of the model's identity, so it is stripped on the way in.
    check("usage: top model is by turns", u.top("models")[0] == "gpt-4o",
          str(u.top("models")))
    check("usage: top source is by turns", u.top("sources")[0] == "crowllm",
          str(u.top("sources")))
    check("usage: model ranking", [m for m, _ in u.ranked("models")] ==
          ["gpt-4o", "deepseek"])
    check("usage: token formatting", usg.format_tokens(1_250_000) == "1.25M",
          usg.format_tokens(1_250_000))
    days = dict(u.recent_days(14))
    check("usage: the daily graph has 14 entries", len(days) == 14, str(len(days)))
    check("usage: today has a turn", list(days.values())[-1] == 1, str(days))
    check("usage: it persists",
          usg.UsageStats(path).data["totals"]["turns"] == 3)
    check("usage: mode 600", oct(path.stat().st_mode & 0o777) == "0o600",
          oct(path.stat().st_mode & 0o777))
    u.reset()
    check("usage: reset clears totals", u.data["totals"]["turns"] == 0)


def test_canonical_model(tmp: Path) -> None:
    """One model, one row — the same weights under different route names.

    The operator's own ledger held ten rows for DeepSeek alone, because the
    same model arrives as ``deepseek-ai/DeepSeek-V4.1-Flash-1017`` from a direct
    upstream, ``deepseek-v4.1-flash-1214`` from a gateway alias, and
    ``nous/deepseek-v4.1-flash-1214-free`` from a free tier. Recorded verbatim
    that is three rows for one model, and "how much have I spent on this model"
    has no single answer.
    """
    same = [
        "deepseek-ai/DeepSeek-V4.1-Flash-1017",
        "deepseek-v4.1-flash-1017",
        "DeepSeek-V4.1-Flash-1017",
    ]
    keys = {usg.canonical_model(m) for m in same}
    check("canonical: one model, one key", len(keys) == 1, str(keys))
    check("canonical: the snapshot number is kept",
          keys == {"deepseek-v4.1-flash-1017"}, str(keys))

    # The free marker and the vendor prefix are route facts, not identity.
    check("canonical: the free marker is stripped",
          usg.canonical_model("nous/deepseek-v4.1-flash-1214-free")
          == "deepseek-v4.1-flash-1214")
    check("canonical: stacked suffixes are stripped",
          usg.canonical_model("baidu/ernie-5.5-flash-preview:free")
          == "ernie-5.5-flash")
    # A real variant is NOT merged away — different weights.
    check("canonical: a real variant is kept",
          usg.canonical_model("nous/deepseek-v4.1-flash-1214-uncensored-free")
          == "deepseek-v4.1-flash-1214-uncensored")
    # Different snapshots stay apart.
    check("canonical: different snapshots stay apart",
          usg.canonical_model("deepseek-v4.1-flash-1017")
          != usg.canonical_model("deepseek-v4.1-flash-1214"))
    # An id it does not understand is left alone.
    check("canonical: an unknown id is untouched",
          usg.canonical_model("some-local-model") == "some-local-model")
    check("canonical: empty becomes unknown", usg.canonical_model("") == "unknown")
    # Idempotent, or the merge would depend on how often the ledger loaded.
    for m in ("baidu/ernie-5.5-flash-preview:free",
              "nous/deepseek-v4.1-flash-1214-free",
              "deepseek-ai/DeepSeek-V4.1-Flash-1017"):
        once = usg.canonical_model(m)
        check(f"canonical: idempotent for {m[:28]}",
              usg.canonical_model(once) == once, once)

    # ---- the migration folds an old ledger's rows together ----------------
    tmp.mkdir(parents=True, exist_ok=True)
    path = tmp / "old-usage.json"
    old = {
        "version": 1,
        "totals": {"turns": 3, "input": 3000, "output": 600, "cost": 0.0},
        "models": {
            "deepseek-ai/DeepSeek-V4.1-Flash-1017":
                {"turns": 1, "input": 1000, "output": 200, "cost": 0.0, "last": 100.0},
            "deepseek-v4.1-flash-1017":
                {"turns": 2, "input": 2000, "output": 400, "cost": 0.0, "last": 300.0},
        },
        "sources": {}, "days": {}, "first": 100.0, "last": 300.0,
    }
    path.write_text(json.dumps(old), encoding="utf-8")
    merged = usg.UsageStats(path)
    check("migration: the two spellings became one row",
          list(merged.data["models"]) == ["deepseek-v4.1-flash-1017"],
          str(list(merged.data["models"])))
    row = merged.data["models"]["deepseek-v4.1-flash-1017"]
    check("migration: turns added", row["turns"] == 3, str(row))
    check("migration: input added", row["input"] == 3000, str(row))
    check("migration: output added", row["output"] == 600, str(row))
    check("migration: last-used is the later one", row["last"] == 300.0, str(row))
    check("migration: the ledger totals are untouched",
          merged.data["totals"]["input"] == 3000, str(merged.data["totals"]))
    # And it is idempotent: saving and reloading changes nothing.
    merged.save()
    again = usg.UsageStats(path)
    check("migration: idempotent", again.data["models"] == merged.data["models"])


def test_agent_prompt() -> None:
    cfg = Config.from_env(workdir=_HOME, base_url="https://logfare.ai/v1",
                          api_key="test")
    cfg.state_dir = _HOME / "state"
    from zimzilla.agent import Agent
    a = Agent(cfg)
    a.memory_note = "[OPERATOR MEMORY]\nIdentity: Zim"
    check("prompt: memory is appended", "Identity: Zim" in a.system_prompt())
    a.memory_note = ""
    check("prompt: no memory adds no section", "OPERATOR MEMORY" not in a.system_prompt())


def test_wiring() -> None:
    app = (ROOT / "zimzilla" / "ui" / "app.py").read_text(encoding="utf-8")
    comp = (ROOT / "zimzilla" / "ui" / "complete.py").read_text(encoding="utf-8")
    for cmd in ("usage", "memory"):
        check(f"tui: /{cmd} is dispatched", f'"{cmd}": lambda a:' in app)
        check(f"tui: /{cmd} is completed", f'"/{cmd}"' in comp)
    check("tui: /usage has the graph paths", "LAST 14 DAYS" in app and
          "_usage_bar" in app)
    check("tui: memory is learned on a turn", "self.memory.learn(text" in app)
    # The call now carries the turn_end event, which is how a route that
    # reports no usage block still records the prompt it sent.
    check("tui: usage is recorded on a turn",
          "self._record_usage(" in app and "_last_turn_end" in app)
    check("tui: a campaign's spend is recorded",
          "_record_extra_usage(self._hunt_tokens" in app)
    check("tui: a team's spend is recorded",
          "_record_extra_usage(self._team_tokens" in app)
    check("tui: /memory edits the prompt", "agent.memory_note = self.memory.prompt_note()" in app)


async def test_recording_paths(tmp: Path) -> None:
    """Every kind of spend reaches the ledger, not just a plain turn.

    The ledger used to record only what came through the main agent's turn.
    ``/bug-hunt`` and ``/team`` run their own agents and carry their usage on
    ``_hunt_tokens`` / ``_team_tokens``; the status bar added those in, so the
    number on screen was right while ``/usage`` showed nothing. A campaign that
    burned millions of tokens left no trace.

    A route that sends no usage block was the other hole: ``input`` is 0 there
    by design (nothing was billed), so the delta was 0 and the turn recorded as
    an empty row. The prompt was still sent, and its size is what the operator
    means by "I spent 30M tokens".
    """
    from zimzilla.ui.app import ZimZillaApp

    class FakeAgent:
        def __init__(self, *, billed=True, prompt=12_000):
            self.messages = []
            self.turn_count = 0
            self.session_input_tokens = 0
            self.session_output_tokens = 0
            self.session_cost = 0.0
            self.last_turn_cost = 0.0
            self.todos = []
            self.memory_note = ""
            self.skills_note = ""
            self.cancelled = False
            self.billed = billed
            self.prompt = prompt

        def context_window(self):
            return 100_000

        def compact_threshold(self, w):
            return 80_000

        def output_ceiling(self):
            return 4096

        def set_mode(self, m):
            self.mode = m

        def set_model(self, m):
            self.model = m

        def clear(self):
            self.messages.clear()

        def cancel_turn(self):
            pass

        def notice(self, t):
            pass

        async def run_turn(self, text, **kw):
            self.turn_count += 1
            if self.billed:
                self.session_input_tokens += 1000
                self.session_output_tokens += 100
                yield {"type": "usage", "input": 1000, "output": 100,
                       "cost": 0.0, "context": 1000}
                yield {"type": "turn_end", "input": 1000, "output": 100,
                       "cost": 0.0, "model": "f", "context": 1000,
                       "estimated": False}
            else:
                # A playground route: no usage block, so nothing is billed.
                yield {"type": "usage", "input": 0, "output": 0, "cost": 0.0,
                       "context": self.prompt}
                yield {"type": "turn_end", "input": 0, "output": 0, "cost": 0.0,
                       "model": "f", "context": self.prompt, "estimated": True}

    cfg = Config.from_env(workdir=tmp, base_url="https://nousai.site/api/v1",
                          api_key="test")
    cfg.state_dir = tmp / "state"
    cfg.boot_rain = False
    app = ZimZillaApp(cfg)
    async with app.run_test(size=(150, 45)) as pilot:
        app.pop_screen()
        await pilot.pause()

        # ---- a plain turn --------------------------------------------------
        app.book.current().agent = FakeAgent()
        before = dict(app.usage.data["totals"])
        app._submit_text("hello")
        for _ in range(10):
            await pilot.pause()
            await asyncio.sleep(0.05)
        after = app.usage.data["totals"]
        check("record: a plain turn is banked", after["turns"] > before["turns"],
              f"{before['turns']} -> {after['turns']}")
        check("record: its tokens are banked",
              after["input"] - before["input"] == 1000,
              f"{before['input']} -> {after['input']}")

        # ---- a campaign's spend -------------------------------------------
        before = dict(app.usage.data["totals"])
        app._record_extra_usage((4_000_000, 40_000, 0.0), "hunt")
        after = app.usage.data["totals"]
        check("record: a campaign's spend is banked",
              after["input"] - before["input"] == 4_000_000,
              f"{before['input']} -> {after['input']}")
        check("record: and its output",
              after["output"] - before["output"] == 40_000)

        # ---- a team's spend -----------------------------------------------
        before = dict(app.usage.data["totals"])
        app._record_extra_usage((3_000_000, 30_000, 0.0), "team")
        after = app.usage.data["totals"]
        check("record: a team's spend is banked",
              after["input"] - before["input"] == 3_000_000)

        # ---- zero spend banks nothing -------------------------------------
        before = dict(app.usage.data["totals"])
        app._record_extra_usage((0, 0, 0.0), "hunt")
        after = app.usage.data["totals"]
        check("record: zero spend banks nothing",
              after["turns"] == before["turns"])

        # ---- a route that reports no usage --------------------------------
        app.book.current().agent = FakeAgent(billed=False, prompt=12_000)
        before = dict(app.usage.data["totals"])
        app._submit_text("hello again")
        for _ in range(10):
            await pilot.pause()
            await asyncio.sleep(0.05)
        after = app.usage.data["totals"]
        check("record: an unbilled turn is still banked",
              after["turns"] > before["turns"],
              f"{before['turns']} -> {after['turns']}")
        check("record: its prompt size is banked as an estimate",
              after["input"] - before["input"] == 12_000,
              f"{before['input']} -> {after['input']}")
        check("record: no cost is invented for it",
              after["cost"] == before["cost"],
              f"{before['cost']} -> {after['cost']}")

        # ---- the ledger groups by canonical model -------------------------
        keys = list(app.usage.data["models"])
        check("record: no route prefix in a model key",
              not any("/" in k for k in keys), str(keys))
        check("record: no free marker in a model key",
              not any(":free" in k or k.endswith("-free") for k in keys), str(keys))


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="zim-mem-") as td:
        base = Path(td)
        test_memory(base / "memory")
        test_usage(base / "usage")
        test_canonical_model(base / "canon")
        asyncio.run(test_recording_paths(base / "rec"))
    test_agent_prompt()
    test_wiring()
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())

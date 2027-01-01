"""Command-line entrypoint: ``python -m zimzilla`` / ``zimzilla``."""

from __future__ import annotations

import argparse
import os
import shlex
import sys
from pathlib import Path

from . import __version__
from . import agent as agent_mod
from . import aihubmix as ah_mod
from . import antseed as as_mod
from . import beatapi as bp_mod
from . import coarena as co_mod
from . import moonmath as mm_mod
from . import openrouter as or_mod
from . import sources as sources_mod
from . import session as session_mod
from . import tokenharbour as th_mod
from . import crownllm as cl_mod
from . import deepcode as deepai_mod
from . import kenari as kn_mod
from . import nvidia as nv_mod
from . import dashpacket as dp_mod
from . import nousai as ns_mod
from . import prismrouter as pt_mod
from . import agentrouter as ar_mod
from . import numes as nm_mod
from . import respan as rp_mod
from . import unrestricted as unr_mod
from . import unorouter as uno_mod
from . import update as update_mod
from .config import KNOWN_MODELS, Config, DEFAULT_MODEL, find_agents_file
from .scope import find_legacy_scope
from .theme import THEME_HELP, THEME_NAMES, current_theme, is_custom


def _theme_arg(value: str) -> str:
    """Validate ``--theme``: a curated name, ``system``, or any colour.

    ``choices=`` cannot express this — the set of colours is every colour — so
    the check is a type function instead. It returns the value unchanged (the
    palette is resolved later, by ``get_palette``) and raises the argparse error
    for anything that is neither, so a typo on the command line is reported
    rather than silently launching green.
    """
    name = (value or "").strip().lower()
    if name in THEME_NAMES or is_custom(name):
        return name
    raise argparse.ArgumentTypeError(
        f"unknown theme {value!r} — expected {THEME_HELP}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="zimzilla",
        description="ZimZilla — an agentic coding CLI with a green-on-black hacker TUI.",
    )
    parser.add_argument("--model", "-m", default=None, help=f"model name (default: {DEFAULT_MODEL})")
    parser.add_argument("--base-url", default=None,
                        help="API endpoint (default: $ANTHROPIC_BASE_URL, then "
                             "$OPENAI_BASE_URL; with neither, no route is set "
                             "and the first-run invitation is shown)")
    parser.add_argument("--protocol", default=None,
                        choices=["auto", "anthropic", "openai"],
                        help="wire protocol for the endpoint: auto (default), "
                             "anthropic Messages, or openai Chat Completions")
    parser.add_argument("--workdir", "-C", default=None, help="working directory (default: cwd)")
    parser.add_argument("--allow", default=None,
                        help="path to allow.yaml — declared targets; its presence runs tools unattended")
    parser.add_argument("--deny", default=None,
                        help="path to out-of-scope.yaml — hosts that are never touched")
    parser.add_argument("--scope", default=None,
                        help="DEPRECATED — replaced by --allow / --deny; ignored with a warning")
    parser.add_argument("--sandbox", action="store_true",
                        help="re-enable the filesystem jail (default: unrestricted — "
                             "file tools may use any path)")
    # Kept as a no-op for old launch scripts: --unsafe used to opt out, and the
    # default is now the same behaviour.
    parser.add_argument("--unsafe", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--ask-mcp", action="store_true",
                        help="ask before every MCP tool call (default: auto-allow; "
                             "MCP is the operator's own connected code)")
    parser.add_argument("--no-voice", action="store_true",
                        help="do not speak the launch greeting or turn recaps")
    parser.add_argument("--theme", default=None, type=_theme_arg,
                        metavar="NAME|COLOUR",
                        help="colour theme: green | amber | cyan | system, or any "
                             "colour (purple, red, #a020f0) — system matches the "
                             "terminal's own colours")
    parser.add_argument("--rain", action="store_true",
                        help="start with matrix rain on in the shell (off by default for readability)")
    parser.add_argument("--no-rain", action="store_true",
                        help="disable matrix rain entirely, including the boot screen")
    parser.add_argument("--no-think", action="store_true",
                        help="do not show the model's own reasoning when the "
                             "endpoint forwards it (on by default; /think toggles)")
    parser.add_argument("--effort", default=None,
                        choices=["low", "medium", "high", "off"],
                        help="how hard the model thinks, for this session: "
                             "low | medium | high | off (default: the level "
                             "remembered by /effort, else the model's own)")
    parser.add_argument("--mode", default=None,
                        choices=["auto", "edits", "plan", "zim", "danger",
                                 "uncensored", "blackhat"],
                        help="agent mode: auto | edits | plan | zim | danger | "
                             "uncensored | blackhat (default: auto)")
    parser.add_argument("--agents", default=None,
                        help="path to AGENTS.md used by zim mode (default: workdir, "
                             "its parent, ~/.zimzilla, then ~)")
    parser.add_argument("--max-tokens", type=int, default=None, help="max output tokens per reply")
    parser.add_argument("--no-auto-compact", action="store_true",
                        help="never compact history automatically; /compact still works")
    parser.add_argument("--compact-at", type=int, default=None, metavar="TOKENS",
                        help="compact history once the prompt reaches TOKENS tokens, "
                             "whichever comes first against the window percentage "
                             "(default 200000; 0 = percentage only)")
    parser.add_argument("--no-update", action="store_true",
                        help="skip the launch-time check for new commits on the upstream")
    parser.add_argument("--list-models", action="store_true", help="list known models and exit")
    parser.add_argument("--web", action="store_true",
                        help="serve the harness as a web app instead of the TUI "
                             "(opens a browser; the same engine, a different front-end)")
    parser.add_argument("--port", type=int, default=None, metavar="N",
                        help="port for --web (default: the first free one from 8765)")
    parser.add_argument("--host", default="127.0.0.1", metavar="ADDR",
                        help="address for --web to bind (default: 127.0.0.1; "
                             "0.0.0.0 exposes it on the LAN, token still required)")
    parser.add_argument("--no-open", action="store_true",
                        help="with --web, do not open a browser")
    parser.add_argument("--panes", action="store_true",
                        help="start in a tmux session where ctrl+b h / ctrl+b v open "
                             "another ZimZilla pane, and the panes' agents can message each other")
    parser.add_argument("--resume", default=None, metavar="SESSION",
                        help="restore a saved session at launch (used by /panes)")
    parser.add_argument("--version", action="version", version=f"zimzilla {__version__}")
    return parser


def _launcher_path() -> str | None:
    """The launcher script this run came through, if there is one.

    ``packaging/zimzilla`` exports ``ZIMZILLA_ROOT`` before it execs the
    interpreter, so the script is discoverable from there. A bare
    ``python -m zimzilla`` — no launcher — leaves the variable unset and gets
    ``None``.
    """
    root = os.environ.get("ZIMZILLA_ROOT")
    if not root:
        return None
    launcher = Path(root) / "packaging" / "zimzilla"
    if launcher.is_file() and os.access(launcher, os.X_OK):
        return str(launcher)
    return None


#: Flags the tmux *pane* command must not carry. `--panes` would recurse, and
#: `--resume` belongs to the first pane alone — panes opened later are new
#: agents, and giving each of them the same history would defeat the point of
#: them being separate agents that message each other.
_PANE_STRIP_FLAGS = ("--panes",)
_PANE_STRIP_WITH_VALUE = ("--resume",)


def _pane_inner_argv(argv: list[str]) -> list[str]:
    """``argv`` minus the flags that belong to the launcher, not to a pane.

    Handles both ``--resume X`` and ``--resume=X``; anything unrecognised is
    passed through untouched, so an unrelated flag is never eaten.
    """
    out: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in _PANE_STRIP_FLAGS:
            i += 1
            continue
        if a in _PANE_STRIP_WITH_VALUE:
            i += 2
            continue
        if any(a.startswith(f + "=") for f in _PANE_STRIP_WITH_VALUE):
            i += 1
            continue
        out.append(a)
        i += 1
    return out


def main(argv: list[str] | None = None) -> int:
    # Captured before parsing so the re-exec below can reproduce the original
    # invocation exactly, whatever it was.
    raw_argv = list(argv) if argv is not None else sys.argv[1:]

    parser = build_parser()
    args = parser.parse_args(argv)

    # The SDK import is 2–6 seconds and `_stream_once` does it on the turn
    # path, so the first message of a session paid for it after the operator
    # pressed enter. Start it here — before the update check below, which is a
    # `git fetch` that measured 3.2–8.0 seconds on this machine. The check used
    # to run first, so the two costs were serialized: the import did not even
    # begin until the fetch was over, and the operator's first message waited
    # for whichever was still running. Started here they overlap, and the
    # import is usually finished before the fetch is.
    #
    # Idempotent, so the front-ends can call it again without spawning a second
    # thread. Skipped for the two commands that exit immediately: `--list-models`
    # and `--help` have no turn to warm for.
    if not args.list_models:
        agent_mod.start_warm_imports()

    if args.list_models:
        # The declared registry. This used to ask Logfare's status API for a
        # live catalog and fall back to KNOWN_MODELS when it could not be
        # reached; Logfare is retired, so there is no single upstream to ask
        # and the registry is the honest answer. A per-source list is what
        # `/model` and the `/zim-*` commands are for.
        for m in KNOWN_MODELS:
            print(m)
        return 0

    workdir = Path(args.workdir).expanduser() if args.workdir else Path.cwd()

    # --panes: hand the whole session to tmux. tmux owns ctrl+b and the splits;
    # every pane re-runs this same command without --panes, so each one is an
    # ordinary ZimZilla that happens to share a mailbox with its peers.
    if args.panes and not os.environ.get("ZIMZILLA_PANE_SESSION"):
        from . import panes as panes_mod

        if not panes_mod.tmux_available():
            print("zimzilla: --panes needs tmux — install it (e.g. `sudo apt install tmux`)",
                  file=sys.stderr)
            return 2
        launcher = _launcher_path()
        base = [launcher] if launcher else [sys.executable, "-m", "zimzilla"]
        # The pane command keeps everything the operator typed, minus the
        # launcher's own flags — so `zimzilla --panes --theme amber` opens
        # amber panes. The first pane additionally resumes, when asked.
        zim_cmd = " ".join(shlex.quote(p) for p in [*base, *_pane_inner_argv(raw_argv)])
        first_cmd = zim_cmd
        if args.resume:
            first_cmd = " ".join(shlex.quote(p) for p in [
                *base, "--resume", args.resume, *_pane_inner_argv(raw_argv)])
        state = Path(os.environ.get("ZIMZILLA_HOME") or (Path.home() / ".zimzilla"))
        conf = panes_mod.write_tmux_conf(state, zim_cmd)
        return panes_mod.launch(conf, zim_cmd, workdir, first_cmd=first_cmd)

    # Target scope: two files with one job each. allow.yaml arms the session
    # (its presence means the operator has declared their targets, so tools run
    # unattended); out-of-scope.yaml is the never-touch list. Each is looked for
    # in the working directory first, then in ~/.zimzilla.
    def _find(explicit: str | None, names: tuple[str, ...]) -> Path | None:
        if explicit:
            return Path(explicit).expanduser()
        for base in (workdir, Path.home() / ".zimzilla"):
            for name in names:
                candidate = Path(base) / name
                if candidate.exists():
                    return candidate
        return None

    allow_path = _find(args.allow, ("allow.yaml", "allow.yml"))
    deny_path = _find(args.deny, ("out-of-scope.yaml", "out-of-scope.yml"))

    # A leftover scope.yaml is never read: the old file was an allow-list that
    # also blocked, so reinterpreting it as a deny-list would block the very
    # hosts the operator had declared. Report it instead of acting on it.
    legacy_scope = None
    if args.scope:
        legacy_scope = Path(args.scope).expanduser()
    else:
        legacy_scope = find_legacy_scope(workdir, Path.home())

    # Zim mode follows the operator's AGENTS.md. The search order lives in
    # config.find_agents_file so the CLI and the runtime /mode zim path cannot
    # drift apart: workdir, its parent, the installed doctrine in ~/.zimzilla,
    # then ~. The installed copy is what makes zim mode work from any directory.
    agents_path = None
    if args.agents:
        agents_path = Path(args.agents).expanduser()
    else:
        agents_path = find_agents_file(workdir)

    # Which theme to open with. An explicit --theme wins; failing that, whatever
    # was last chosen with /theme, so a restart lands back on it; failing both,
    # the config default (green). ``from_env`` ignores None overrides, so
    # resolving the precedence into one value here is what makes the remembered
    # choice take effect — and what keeps ``--theme`` authoritative over it.
    theme = args.theme or current_theme()

    # Shell rain is off unless requested. --no-rain kills rain everywhere,
    # including the boot screen.
    cfg = Config.from_env(
        model=args.model,
        base_url=args.base_url,
        protocol=args.protocol,
        workdir=workdir,
        allow_path=allow_path,
        deny_path=deny_path,
        legacy_scope_path=legacy_scope,
        # Unrestricted by default, by request. `--sandbox` is the opt-in.
        unsafe=not args.sandbox,
        theme=theme,
        max_tokens=args.max_tokens,
        # `from_env` applies only non-None overrides, so False is passed
        # explicitly rather than `or None` — otherwise the flag could never turn
        # the feature off, which is its entire job.
        auto_compact=False if args.no_auto_compact else None,
        mcp_auto=False if args.ask_mcp else None,
        voice=False if args.no_voice else None,
        # `0` is a real value here (percentage-only), so it is passed through
        # rather than folded into the None-means-default rule.
        compact_tokens=args.compact_at,
        mode=args.mode,
        agents_path=agents_path,
        rain=True if args.rain else None,
        boot_rain=False if args.no_rain else None,
        show_thinking=False if args.no_think else None,
        # A level, or nothing: `--effort off` is applied just below, because
        # "off" and "not given" are both None to this signature and only one of
        # them may fall back to the remembered level.
        reasoning_effort=(args.effort if args.effort in ("low", "medium", "high")
                          else None),
    )
    if args.effort == "off":
        cfg.reasoning_effort = None

    # A remembered hosted-gateway choice has to be re-applied here, not in the
    # launcher: the key can live in ZimZilla's own profile, in ~/claude-source,
    # or only in the environment, and only the harness knows how to find all
    # three. The launcher deliberately does not source a profile it cannot find,
    # so without this a session would come back up on the default Logfare
    # endpoint with the wrong credential.
    #
    # Guarded by applies_to_default_endpoint: an endpoint the operator pointed
    # somewhere deliberate — the gateway itself, or any other host — is left
    # exactly as they set it, so a stale selection file cannot hijack it.
    #
    # The exception is the gateway that is ALREADY the endpoint: being on it
    # says nothing about which credential is live. A key saved from inside the
    # TUI is the operator's explicit choice and lives in ZimZilla's profile,
    # while the environment still holds whatever the launching shell exported —
    # and skipping the re-apply there meant a key changed in-app worked once and
    # then silently reverted on the next launch.
    #
    # `launch_source` decides *which* one, and it is not simply the remembered
    # selection: a machine with several keys saved and no explicit choice used
    # to open on Logfare regardless, whose shipped profile is a template — so
    # the first turn was refused on a route with no credential while a working
    # key sat on disk. The ranking is in sources.LAUNCH_ORDER; a remembered
    # selection that still has a credential always wins over it, and `None`
    # means nothing is set up, so the route is left exactly as the launcher
    # left it.
    _launch = sources_mod.launch_source()
    for _key, _mod in (("tokenharbour", th_mod), ("openrouter", or_mod),
                       ("unorouter", uno_mod), ("unrestricted", unr_mod),
                       ("respan", rp_mod), ("numes", nm_mod),
                       ("crownllm", cl_mod), ("kenari", kn_mod),
                       ("dashpacket", dp_mod),
                       ("nousai", ns_mod),
                       ("prismrouter", pt_mod),
                       ("agentrouter", ar_mod),
                       ("antseed", as_mod),
                       ("aihubmix", ah_mod), ("beatapi", bp_mod),
                       ("moonmath", mm_mod), ("coarena", co_mod),
                       ("nvidia", nv_mod), ("deepai", deepai_mod)):
        if _launch != _key:
            continue
        if (_mod.applies_to_default_endpoint(cfg.base_url)
                or _mod.active_endpoint(cfg.base_url)
                # The built-in default is a direct endpoint now, not a local
                # proxy. It is still a *default*, so a remembered gateway has
                # to be able to take it over — otherwise the choice made with
                # /zim-openrouter would silently revert on the next launch.
                or _mod.active_endpoint(cfg.base_url)):
            _mod.apply_to(cfg)
            break

    # A local-proxy source is a translation shim in front of an
    # OpenAI-compatible upstream, and the harness speaks Chat Completions
    # itself now. When the session was launched on a source's proxy — the
    # launcher exports that from the profile — go straight to the upstream
    # instead: same key, same catalog, one fewer hop, and tool calls that arrive
    # as the model emitted them rather than reassembled by a bridge.
    #
    # Guarded on the endpoint *being* that proxy, so a deliberate --base-url or
    # ANTHROPIC_BASE_URL is never overridden, and on protocol being "auto", so
    # an explicit --protocol anthropic is honoured.
    if cfg.protocol == "auto":
        _active = sources_mod.active_key(cfg.base_url)
        _src = sources_mod.discover().get(_active) if _active else None
        # A direct-only source has no proxy to be recognised by port, so a
        # profile written before its proxy was removed still names
        # http://localhost:4000 — an address nothing answers. Fall back to the
        # remembered selection when the endpoint is a local one; the route
        # declared in sources.py then decides where the session really goes.
        if _src is None:
            _remembered = sources_mod.current_key()
            _cand = sources_mod.discover().get(_remembered) if _remembered else None
            from . import openai_compat as oa_mod
            if (_cand is not None and _cand.is_direct_only
                    and oa_mod.is_local_proxy(cfg.base_url)):
                _src = _cand
        _route = sources_mod.direct_route(_src) if _src is not None else None
        if (_src is not None and _route is not None
                and (cfg.base_url.rstrip("/") == _src.base_url
                     or _src.is_direct_only)):
            # The profile's model is often blank (it is stored, not derived), so
            # the name here can be the default of a different source. Fall back
            # to the declared default of *this* one rather than sending an alias
            # the upstream has never served. An explicit --model is the
            # operator's choice, so it is only translated through the alias map.
            _model = cfg.model
            if _model in _route.models:
                _model = _route.upstream_model(_model)
            elif args.model is None and _model != _src.model:
                _model = _route.upstream_model(_src.model)
            cfg.model = _model
            cfg.base_url = _route.base_url
            cfg.protocol = "openai"
            print(
                f"zimzilla: {_src.label} is reachable directly — using "
                f"{_route.base_url} (Chat Completions), no local proxy.",
                file=sys.stderr,
            )

    # The split is not silent. A stale scope.yaml would otherwise leave the
    # operator believing the guard is armed when nothing is loaded at all —
    # and the old file's meaning cannot be carried over, because an allow-list
    # read as a deny-list would block exactly the hosts that were declared.
    if legacy_scope is not None and legacy_scope.exists():
        print(
            f"zimzilla: {legacy_scope} is no longer read — the scope guard was "
            "split into two files:\n"
            "  allow.yaml          declared targets; its presence runs tools "
            "unattended\n"
            "  out-of-scope.yaml   hosts that are never touched\n"
            "  Nothing is armed or blocked right now. Rename the file to one of "
            "those to re-enable it.",
            file=sys.stderr,
        )

    if not cfg.workdir.exists():
        print(f"zimzilla: working directory does not exist: {cfg.workdir}", file=sys.stderr)
        return 2

    if not cfg.api_key_present:
        # Start anyway. The TUI is where a key is set, and a harness that
        # refuses to open cannot run the command that fixes it. The first turn
        # is what needs the credential, and it reports the missing key against
        # the upstream instead of pretending the account is broken.
        print(f"zimzilla: {sources_mod.FIRST_RUN_MESSAGE}\n", file=sys.stderr)

    # Launch-time self-update. This runs after the preflight checks, so a
    # launch that cannot proceed anyway never pulls, and before the TUI takes
    # the terminal, so the notice is plain text on a normal screen.
    #
    # An applied update must re-exec rather than continue: zimzilla.config,
    # zimzilla.scope and the rest are already imported, and the fast-forward
    # just replaced their files on disk. Running on would be a mix of old and
    # new modules. execv replaces the process image outright, which is exactly
    # what packaging/zimzilla already does with its own `exec "$PY" -m`.
    #
    # ZIMZILLA_UPDATED guards the loop: once we have re-exec'd, the next launch
    # of main() skips the check entirely, so a flaky fetch cannot make the
    # harness restart itself repeatedly.
    if not os.environ.get("ZIMZILLA_UPDATED"):
        result = update_mod.run(enabled=not args.no_update
                                and os.environ.get("ZIMZILLA_NO_UPDATE") != "1")
        if result.noteworthy:
            update_mod.format_result(result)
        if result.should_reexec:
            os.environ["ZIMZILLA_UPDATED"] = "1"
            # Re-exec through the launcher when there is one, so the venv
            # dependency sync it performs runs against the requirements.txt the
            # update just pulled. Going straight to sys.executable would skip
            # that and boot the new code against the old venv — exactly the
            # case the update flagged. A bare `python -m zimzilla` has no
            # launcher and re-execs the interpreter, as before.
            launcher = _launcher_path()
            if launcher is not None:
                os.execv(launcher, [launcher, *raw_argv])
            os.execv(sys.executable, [sys.executable, "-m", "zimzilla", *raw_argv])

    # --web: the same engine, a different front-end. It runs before the TUI is
    # imported at all — the aiohttp server owns the process, and there is no
    # terminal to hand over. The config is already resolved (route, key, mode,
    # scope, theme), so the web session starts exactly where the TUI would.
    if args.web:
        from .web import server as web_server

        return web_server.run(
            cfg,
            host=args.host,
            port=args.port,
            open_browser=not args.no_open,
        )

    from .ui.app import ZimZillaApp
    from .termcolors import detect_colors

    # Ask the terminal for its own colours. A terminal draws its padding — the
    # gutter around the text grid — in its own background, and a TUI cannot
    # paint outside the grid, so a hardcoded background leaves a frame of the
    # wrong colour around everything. The same reply carries the foreground and
    # the sixteen ANSI slots, which is what the `system` theme is built from —
    # so this is one round-trip either way, not two.
    #
    # Best-effort throughout: a terminal that does not answer costs one short
    # timeout, the palettes keep their own colours, and `system` falls back to
    # green. term_bg is filtered to a *dark* background because the three fixed
    # palettes are neon-on-black; `system` reads the unfiltered colours, since
    # it takes its text colour from the same place as its background.
    colors = detect_colors()
    # Already started at the top of `main`, before the update check. Called
    # again here because it is idempotent and this is the one place that is
    # certain to run for a TUI launch — a session started by a test that
    # constructs the app directly never went through `main` at all.
    agent_mod.start_warm_imports()
    app = ZimZillaApp(cfg, term_bg=colors.dark_bg if colors else None,
                      term_colors=colors)
    # `--resume` (what `/panes` passes to the relaunched process) restores the
    # conversation before the first frame, so the replayed transcript is drawn
    # by the same boot path that draws a fresh one. A bad path is reported and
    # the session starts clean rather than refusing to start at all.
    if args.resume:
        ok, msg = session_mod.load(cfg, app.agent, args.resume)
        if not ok:
            print(f"zimzilla: {msg} — starting a fresh session", file=sys.stderr)
    result = app.run()
    # `/panes` cannot start tmux itself — tmux has to own the terminal, and the
    # app is holding it — so the command exits with this request and the
    # relaunch happens here, once the terminal is free.
    from . import panes as panes_mod
    if isinstance(result, panes_mod.Relaunch):
        relaunch_argv = _pane_inner_argv(raw_argv)
        resume = ["--resume", result.resume] if result.resume else []
        return main(["--panes", *resume, *relaunch_argv])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
